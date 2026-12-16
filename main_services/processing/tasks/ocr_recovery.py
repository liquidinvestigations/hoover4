"""Classify historical OCR evidence of one source file without reading storage.

The OCR processing update and the read-only assessment command call `classify_file` with
the same evidence, so the assessment counts the work that execution does. The caller reads
the rows and objects. This module only compares values.

The evidence of one file has these parts.

* `FileEvidence` names the dataset, the content hash, the source kind and the source
  revision. The source kind is `image`, `original` or `preview`.
* `eligible` lists the one-based physical pages that automatic OCR examines. It is `None`
  when the source has no prepared page list, because then no physical page identity exists.
* `Detection` is the stored detection result of one eligible page. Its state is `current`,
  `missing`, `outdated` or `failed`.
* `Candidate` is one stored recognition result. Its form is a `raw_ocr_results` row, a
  `pdf_ocr_parts` variant, a saved raster PDF, an overlay PDF without page text, or
  automatic plan output.
* A candidate keeps the engine and the exact language string of its execution. It also
  keeps the physical pages that it completed, a digest of each page text, and its artifacts.
* `retired` is not empty when a later publication already replaced the result.
* `AppliedPlan` is the newest published or applied automatic plan of the file.
* `Contract` holds the captured installed models and the requested policy and capability
  identity. It also tells whether searchable PDFs are required.

`classify_file` returns a `FileDecision`. Each eligible page has one primary action:

| Action | Meaning |
|---|---|
| `keep_current` | The current publication satisfies the contract. No work. |
| `reuse_text` | Accepted historical text needs publication under its canonical identity. |
| `artifact_only` | The text is published. Only a searchable PDF needs reconstruction. |
| `no_text` | Detection found no text and no historical text exists. |
| `no_text_replace` | Detection found no text. Historical text is replaced by the empty result. |
| `new_ocr` | No historical result is compatible. The automatic planner selects the pass. |
| `require_detection` | Current detection is missing, outdated or failed. |
| `unresolved` | A page identity or a source cannot be verified. The previous publication stays. |

A page with accepted text lists the extra work in `work`. One page can need text
publication and PDF reconstruction together. The file action is the page action with the
highest rank in `ACTION_ORDER`.

These identity rules apply.

* `classify_file` computes the decision of the file once (`automatic_ocr.file_decision`).
  Every page with text has the passes of that decision: the required passes.
* A candidate is accepted for a required pass only when its engine and its sorted language
  set equal the pass. Adoption never relabels another pass, so a historical `eng+deu` or
  `deu` result for a required `eng` pass is replaced. The language set of a page is its
  original set through its adoption ancestry (`Candidate.relabelled`): policy 1 stored
  adopted `eng+deu` text as `deu`, and that text does not match a `deu` pass.
* Each required pass is decided alone. A page can adopt one pass and need new OCR for
  another.
* When more than one candidate matches one pass, `FORM_RANK` breaks the tie, then the
  candidate identity. The other candidates stay in `duplicates`.
* A candidate identity includes a digest of its page texts. A candidate whose pages do not
  match its recorded digest, or whose stored page arrays are not one text for each unique
  page of its part (`invalid`), is rejected.
* An accepted candidate whose searchable PDF is missing, defective, marked for repair
  (`Artifact.marked`) or waived for the page is not adopted. The page gets new OCR for that
  pass.
* A page whose current detection is negative (`model = undecodable`) or that does not render
  (`FileEvidence.render_failed`) keeps usable earlier text. The earlier candidate of the
  same source kind and physical page is chosen: an exact match of the required pass first,
  then a verified current publication, then `FORM_RANK` and the candidate identity. Its text
  goes into the base pass of a ready file decision, also the `Latin` fallback of a document
  without votes. Only a file decision without a pass leaves the text under its own identity.
  The accepted entry holds `retained`: the original engine, languages, candidate, page and
  text digest. A later adoption keeps the first `retained` identity (`Candidate.ancestry`).
  Without a valid searchable page the part keeps the source page (`WORK_WAIVE`). When the
  source or the page identity of the earlier text cannot be verified, the page is
  `unresolved` and the previous publication stays.
* A negative page without earlier text has no text (`detected_undecodable`). When its
  detection row names a typed cause of the service (`Detection.cause`), the page is
  `unresolved` with the reason `rejected_undecodable` or `rejected_too_large`, and the file
  ends with a terminal error.
* Retained text is not a recognition result. A candidate page with retained ancestry of
  another identity is never accepted for a required pass.

The rules by recovery policy version:

| Version | Rule |
|---|---|
| 1 | Each page chose its pass. A candidate with the detected language in its language set was adopted under that language. An unknown language kept each result under its original identity. |
| 2 | One decision for each file. A candidate must equal a required pass. Unknown pages keep no original identity. A defective, missing or marked artifact gives new OCR. Undecodable and unrendered pages keep earlier text with its provenance. A page language set is its original set through adoption ancestry. |
"""

import dataclasses
import hashlib
from dataclasses import dataclass, field
from typing import Iterable, Optional

from tasks.automatic_ocr import POLICY_VERSION, digest, file_decision
from tasks.text_sources import ocr_extracted_by, pdf_ocr_extracted_by, split_languages

#: The version of the classification rules. A manifest records it with each adoption.
RECOVERY_POLICY_VERSION = 2

DETECTION_CURRENT = "current"
DETECTION_MISSING = "missing"
DETECTION_OUTDATED = "outdated"
DETECTION_FAILED = "failed"

#: Stored historical forms, in the order that breaks a tie between equal candidates.
FORM_AUTOMATIC = "automatic"
FORM_PDF_PARTS = "pdf_parts"
FORM_RAW_IMAGE = "raw_image"
FORM_RASTER_PDF = "raster_pdf"
FORM_OVERLAY_PDF = "overlay_pdf"
FORM_RANK = {FORM_AUTOMATIC: 0, FORM_PDF_PARTS: 1, FORM_RAW_IMAGE: 2, FORM_RASTER_PDF: 3, FORM_OVERLAY_PDF: 4}

KEEP_CURRENT = "keep_current"
REUSE_TEXT = "reuse_text"
ARTIFACT_ONLY = "artifact_only"
NO_TEXT = "no_text"
NO_TEXT_REPLACE = "no_text_replace"
NEW_OCR = "new_ocr"
REQUIRE_DETECTION = "require_detection"
UNRESOLVED = "unresolved"
#: File actions by rank. The highest page action names the file action.
ACTION_ORDER = (REQUIRE_DETECTION, UNRESOLVED, NEW_OCR, NO_TEXT_REPLACE, REUSE_TEXT, ARTIFACT_ONLY,
                NO_TEXT, KEEP_CURRENT)

WORK_TEXT = "text_publication"
WORK_INDEX = "dependent_indexing"
WORK_PDF_WORDS = "pdf_from_word_boxes"
WORK_PDF_PAGES = "pdf_from_saved_pages"
#: Retained text without a valid searchable page. The part keeps the source page and records it as waived.
WORK_WAIVE = "waived_searchable_page"

ARTIFACT_PRESENT = "present"
ARTIFACT_UNCHECKED = "unchecked"
ARTIFACT_MISSING = "missing"
ARTIFACT_TRUNCATED = "truncated"
ARTIFACT_WRONG_OWNER = "wrong_owner"

#: The `model` of a detection row for an image that the service cannot decode.
UNDECODABLE = "undecodable"
#: The `unresolved` reason of a refused page without earlier text, for each typed cause of the
#: detection row. A refusal without a typed cause gives `no_text`.
REJECTED_REASONS = {"undecodable_image": "rejected_undecodable", "image_too_large": "rejected_too_large"}
#: The character that text layer version 1 wrote for a letter outside Windows-1252.
BLACK_SQUARE = "■"
#: The text layer version that keeps every character.
CURRENT_TEXT_LAYER = 2
#: An image PDF needs at least this many qualifying words, as in automatic image output.
IMAGE_PDF_MIN_WORDS = 5
#: Retired values that say the source of a candidate cannot be verified. Retained earlier text
#: of such a candidate keeps the previous publication. It is never replaced by an empty page.
RETIRED_UNVERIFIED = ("source_changed", "stage_contract_changed", "source_unverified")
#: The detection `model` that execution gives a PDF page that does not render. The page has
#: no stored detection row.
RENDER_FAILED = "render_failed"

def text_digest(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _qualifying_words(text: str) -> int:
    from tasks.P3_parse_files.image_pdf import qualifying_words
    return qualifying_words(text)


@dataclass(frozen=True)
class PageText:
    """Properties of one recovered physical page text. The text itself stays with the caller."""
    page_id: int
    digest: str
    chars: int = 0
    words: int = 0
    squares: bool = False
    cp1252: bool = True

    @classmethod
    def of(cls, page_id: int, text: str) -> "PageText":
        text = text or ""
        try:
            text.encode("cp1252")
            cp1252 = True
        except UnicodeEncodeError:
            cp1252 = False
        return cls(int(page_id), text_digest(text), len("".join(text.split())), _qualifying_words(text),
                   BLACK_SQUARE in text, cp1252)


@dataclass(frozen=True)
class Artifact:
    """A stored searchable PDF that covers physical pages `first_page` to `last_page`."""
    bucket: str
    key: str
    first_page: int
    last_page: int
    size_bytes: int = 0
    state: str = ARTIFACT_UNCHECKED
    #: 0 when the record does not store the version.
    text_layer: int = 0
    #: The reason of an open repair mark of this object, or empty.
    marked: str = ""
    #: The pages of the part that keep the source page without a text layer.
    waived: tuple = ()


@dataclass(frozen=True)
class Candidate:
    form: str
    #: The stored record identity without its content, for example `pdf_ocr_parts|1|3`.
    record: str
    engine: str
    languages: str
    source_kind: str
    pages: tuple = ()
    content_digest: str = ""
    retired: str = ""
    word_boxes: bool = False
    artifacts: tuple = ()
    #: The reason that the page texts are not recovered, for example `raster_not_read`. It is empty after recovery.
    recovery: str = ""
    plan_digest: str = ""
    #: The reason that the stored record is rejected, for example `page_arrays_unequal`.
    invalid: str = ""
    #: `(page_id, engine, languages, candidate_id, text_digest)` of each page that holds
    #: retained earlier text. The values name the first origin of the text.
    ancestry: tuple = ()
    #: `(page_id, original_languages)` of each page that an earlier adoption stored under
    #: another language set, for example `eng+deu` text stored as `deu`.
    relabelled: tuple = ()

    @property
    def candidate_id(self) -> str:
        return digest([self.form, self.record, self.source_kind, self.engine, self.languages,
                       self.content_digest])[:32]

    def page(self, page_id: int) -> Optional[PageText]:
        return next((page for page in self.pages if page.page_id == page_id), None)

    def origin(self, page_id: int) -> Optional[dict]:
        """The retained origin of the text of a page, or None when the text is this candidate's own."""
        found = next((item for item in self.ancestry if item[0] == page_id), None)
        if found is None:
            return None
        return dict(engine=found[1], languages=found[2], candidate_id=found[3], page_id=found[0], text_digest=found[4])

    def page_languages(self, page_id: Optional[int]) -> str:
        """The original language set of the text of a page, through its adoption ancestry."""
        return next((languages for page, languages in self.relabelled if page == page_id), self.languages)


def pages_digest(pages: Iterable[PageText]) -> str:
    """The content digest of a candidate: its physical pages and their text digests."""
    return digest(sorted([page.page_id, page.digest] for page in pages))


def make_candidate(**values) -> Candidate:
    """Build a candidate and record the digest of the supplied page texts."""
    pages = tuple(sorted(values.pop("pages", ()), key=lambda page: page.page_id))
    return Candidate(pages=pages, content_digest=pages_digest(pages), **values)


@dataclass(frozen=True)
class Detection:
    page_id: int
    state: str = DETECTION_CURRENT
    has_text: bool = False
    script: str = ""
    model: str = ""
    language: str = "und"
    detector_version: int = 0
    #: The detection box count. `None` when unknown. The document vote raises for a page
    #: with text and a resolved script without it.
    boxes: Optional[int] = None
    #: The typed cause of a refused image (`undecodable_image` or `image_too_large`), and the
    #: limit of `image_too_large`. Empty for an untyped refusal. Outside the detector digest.
    cause: str = ""
    size_limit: str = ""

    def row(self) -> dict:
        """The six detection fields of the `detector_digest` of a plan page."""
        return dict(page_id=self.page_id, has_text=int(self.has_text), script=self.script,
                    language=self.language, detector_version=self.detector_version, model=self.model)

    def vote_row(self) -> dict:
        """The detection fields with `boxes`, in the shape that the document vote reads."""
        return dict(self.row(), boxes=self.boxes)

    @property
    def digest(self) -> str:
        return digest(self.row())


@dataclass(frozen=True)
class AppliedPlan:
    plan_digest: str
    state: str
    policy_version: int
    capability_digest: str
    source_revision: str
    #: page_id -> (detector digest, status, ((engine, languages), ...))
    pages: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Contract:
    capabilities: dict
    #: The requested capability identity. Empty when an applied marker cannot prove that its
    #: output satisfies the requested contract, as after a stage version change.
    capability_digest: str = ""
    policy_version: int = POLICY_VERSION
    searchable_pdf: bool = True


@dataclass(frozen=True)
class FileEvidence:
    collection_dataset: str
    file_hash: str
    source_kind: str
    source_revision: str
    eligible: Optional[tuple] = None
    detections: tuple = ()
    candidates: tuple = ()
    applied: Optional[AppliedPlan] = None
    #: The OCR `extracted_by` values of the file that `text_content` holds now.
    published: tuple = ()
    #: The current source ranges as `(first_page, last_page)`.
    source_ranges: tuple = ()
    #: The eligible pages that did not render for detection in this execution.
    render_failed: tuple = ()
    #: The open repair marks of the file (`ocr_repair_marks.open_marks`).
    marks: tuple = ()


@dataclass
class Accepted:
    candidate_id: str
    form: str
    engine: str
    original_languages: str
    canonical_languages: str
    extracted_by: str
    reason: str
    empty: bool = False
    work: list = field(default_factory=list)
    missing: list = field(default_factory=list)
    #: The origin of retained earlier text, or empty for an adopted result.
    retained: dict = field(default_factory=dict)


@dataclass
class PageDecision:
    page_id: int
    action: str
    reason: str
    detection: str
    accepted: list = field(default_factory=list)
    duplicates: list = field(default_factory=list)
    replaced: list = field(default_factory=list)
    retained: list = field(default_factory=list)
    retired_compatible: list = field(default_factory=list)
    planned: list = field(default_factory=list)
    work: list = field(default_factory=list)
    missing: list = field(default_factory=list)
    #: `[candidate_id, reason]` of matching candidates that are not adopted, because their
    #: searchable PDF needs a repair or their text is retained text of another identity.
    defective: list = field(default_factory=list)


@dataclass
class FileDecision:
    collection_dataset: str
    file_hash: str
    source_kind: str
    source_revision: str
    policy_version: int
    action: str
    reason: str
    pages: list = field(default_factory=list)
    rejected: list = field(default_factory=list)
    #: Historical text on pages outside the eligible list, as page counts by candidate.
    outside_eligible: dict = field(default_factory=dict)
    decision_digest: str = ""

    def as_dict(self) -> dict:
        return dataclasses.asdict(self)


def _extractor(source_kind: str):
    return ocr_extracted_by if source_kind == "image" else pdf_ocr_extracted_by


def _usable(candidate: Candidate, page_id: int) -> Optional[str]:
    """Return the reason the candidate cannot supply this page, or None."""
    if candidate.recovery:
        return candidate.recovery
    page = candidate.page(page_id)
    if page is None:
        return "page_not_covered"
    if page.squares:
        return "text_has_black_squares"
    return None


def _artifact_for(candidate: Candidate, page_id: int) -> Optional[Artifact]:
    return next((item for item in candidate.artifacts if item.first_page <= page_id <= item.last_page and item.key), None)


def _artifact_problem(candidate: Candidate, page: PageText, artifact: Optional[Artifact]) -> Optional[str]:
    """The reason that the searchable page of `artifact` cannot be kept for this page text, or None."""
    if artifact is None:
        return "artifact_missing"
    if artifact.marked:
        return "artifact_marked"
    if page.page_id in artifact.waived:
        return "artifact_waived"
    if artifact.state not in (ARTIFACT_PRESENT, ARTIFACT_UNCHECKED):
        return "artifact_" + artifact.state
    if artifact.text_layer < CURRENT_TEXT_LAYER and not page.cp1252:
        return "text_layer_defective"
    return None


def _artifact_work(evidence: FileEvidence, contract: Contract, candidate: Candidate, accepted: Accepted, page_id: int,
                   retain: bool = False):
    """Add the searchable PDF work and missing evidence of one accepted page.

    With `retain` (earlier text of a page without usable detection), a page without a valid
    searchable page is waived (`WORK_WAIVE`) and is not missing.
    """
    if not contract.searchable_pdf:
        return
    page = candidate.page(page_id)
    if evidence.source_kind == "image" and page.words < IMAGE_PDF_MIN_WORDS:
        return
    if evidence.source_kind != "image" and page.chars == 0:
        return
    artifact = _artifact_for(candidate, page_id)
    problem = _artifact_problem(candidate, page, artifact)
    if evidence.source_kind == "image":
        if problem is None and candidate.retired == "":
            return
        if candidate.word_boxes:
            accepted.work.append(WORK_PDF_WORDS)
        elif retain:
            accepted.work.append(WORK_WAIVE)
        elif problem is not None and artifact is not None:
            accepted.missing.append(problem)
        else:
            accepted.missing.append("word_boxes_missing")
        return
    if problem is not None:
        if retain:
            accepted.work.append(WORK_WAIVE)
        else:
            accepted.missing.append(problem)
    elif (candidate.retired or candidate.engine != accepted.engine
          or candidate.languages != accepted.canonical_languages
          or (artifact.first_page, artifact.last_page) not in evidence.source_ranges):
        accepted.work.append(WORK_PDF_PAGES)


def _accept(evidence, contract, candidate, page_id, canonical, reason, engine: str = "", retained: dict | None = None
            ) -> Accepted:
    """The accepted entry of one candidate page under `(engine, canonical)`. `engine` defaults to the candidate's."""
    page = candidate.page(page_id)
    engine = engine or candidate.engine
    extracted_by = _extractor(evidence.source_kind)(engine, canonical)
    accepted = Accepted(candidate.candidate_id, candidate.form, engine, candidate.page_languages(page_id),
                        canonical, extracted_by, reason, empty=page.chars == 0, retained=dict(retained or {}))
    if extracted_by not in evidence.published or candidate.retired:
        accepted.work += [WORK_TEXT, WORK_INDEX]
    _artifact_work(evidence, contract, candidate, accepted, page_id, retain=bool(retained))
    return accepted


def language_set(languages: str) -> tuple:
    """The sorted language codes of a stored language string."""
    return tuple(sorted(split_languages(languages)))


def matching_pass(candidate: Candidate, required: list, page_id: Optional[int] = None) -> Optional[tuple]:
    """The required `(engine, languages)` pass whose engine and sorted language set equal the candidate's, or None.

    With `page_id`, the language set is the original set of that page (`Candidate.page_languages`).
    """
    for engine, languages in required:
        if candidate.engine == engine and language_set(candidate.page_languages(page_id)) == language_set(languages):
            return engine, languages
    return None


def page_passes(decision: dict, found: Detection) -> dict:
    """The planned status, reason and passes of one page under the file decision."""
    if not found.has_text:
        return dict(status="no_text", reason="detected_no_text", passes=[])
    return dict(status=decision["status"], reason=decision["pass_reason"], passes=list(decision["passes"]))


def _applied_page(evidence: FileEvidence, contract: Contract, found: Detection, planned: dict) -> Optional[str]:
    """The reason the applied automatic plan already satisfies this page, or None."""
    applied = evidence.applied
    if applied is None or applied.source_revision != evidence.source_revision:
        return None
    stored = applied.pages.get(found.page_id)
    if stored is None or stored[0] != found.digest:
        return None
    if (applied.state == "applied" and contract.capability_digest
            and applied.capability_digest == contract.capability_digest
            and applied.policy_version == contract.policy_version):
        return "applied_plan_current"
    passes = tuple(tuple(item) for item in stored[2])
    wanted = tuple((item["engine"], item["languages"]) for item in planned.get("passes", []))
    if stored[1] == planned.get("status") and passes == wanted:
        return "applied_pass_matches_plan"
    return None


def _retain(evidence: FileEvidence, contract: Contract, found: Detection, candidates: list, decision: dict,
            result: PageDecision, cause: str) -> bool:
    """Keep earlier text of a page without usable current detection. Return False when no earlier text exists.

    `cause` is `undecodable` or `render_failed`. See the module docstring.
    """
    page_id = found.page_id
    usable = [item for item in candidates if not item.retired and _usable(item, page_id) is None
              and item.page(page_id).chars > 0]
    blocked = sorted(item.candidate_id for item in candidates if not usable and (
        item.recovery or (item.page(page_id) is not None and item.page(page_id).chars > 0
                          and (item.retired in RETIRED_UNVERIFIED or item.page(page_id).squares))))
    if not usable:
        if not blocked:
            return False
        # The earlier text cannot be verified, so the previous publication stays.
        result.action, result.reason = UNRESOLVED, "retained_text_unverified"
        result.retained = blocked
        return True
    # The base pass of a ready decision holds the text, also the `Latin` fallback of a document
    # without votes, so the file keeps one Tesseract label. Without a pass the text keeps its own identity.
    required = ([(item["engine"], item["languages"]) for item in decision.get("passes", [])]
                if decision.get("status") == "ready" else [])
    extractor = _extractor(evidence.source_kind)

    def origin(item):
        return item.origin(page_id) or dict(engine=item.engine, languages=item.page_languages(page_id),
                                            candidate_id=item.candidate_id, page_id=page_id,
                                            text_digest=item.page(page_id).digest)

    def rank(item):
        first = origin(item)
        exact = any(first["engine"] == engine and language_set(first["languages"]) == language_set(languages)
                    for engine, languages in required)
        return (0 if exact else 1, 0 if extractor(item.engine, item.languages) in evidence.published else 1,
                FORM_RANK.get(item.form, 9), item.candidate_id)

    usable.sort(key=rank)
    chosen = usable[0]
    # The base pass: the Tesseract pass of the decision when it has one.
    engine, languages = (sorted(required, key=lambda item: (item[0] != "tesseract", item))[0] if required
                         else (chosen.engine, chosen.languages))
    accepted = _accept(evidence, contract, chosen, page_id, languages, "retained_" + cause, engine=engine,
                       retained=origin(chosen))
    result.accepted.append(accepted)
    result.retained = [chosen.candidate_id]
    result.duplicates = [item.candidate_id for item in usable[1:]]
    result.work = list(accepted.work)
    result.action = (REUSE_TEXT if WORK_TEXT in accepted.work else ARTIFACT_ONLY if accepted.work else KEEP_CURRENT)
    result.reason = "retained_" + cause
    return True


def classify_page(evidence: FileEvidence, contract: Contract, found: Detection,
                  candidates: list, decision: dict) -> PageDecision:
    """Decide one eligible page. `candidates` holds valid candidates of the file's source kind.

    `decision` is the file decision (`automatic_ocr.file_decision`). Its passes are the
    required passes of each page with text.
    """
    detection = found.state
    if found.state == DETECTION_CURRENT:
        detection = ("current_no_text" if not found.has_text else
                     "current_unknown_language" if (found.language or "und") == "und" else "current_text")
    result = PageDecision(found.page_id, "", "", detection)
    live = [item for item in candidates if not item.retired and _usable(item, found.page_id) is None]
    with_text = [item for item in live if item.page(found.page_id).chars > 0]
    if found.state != DETECTION_CURRENT:
        if found.state == DETECTION_MISSING and found.page_id in evidence.render_failed:
            if _retain(evidence, contract, found, candidates, decision, result, RENDER_FAILED):
                return result
            result.action, result.reason = UNRESOLVED, RENDER_FAILED
            return result
        result.action, result.reason = REQUIRE_DETECTION, "detection_" + found.state
        result.retained = sorted(item.candidate_id for item in live)
        return result
    if found.model == UNDECODABLE and not found.has_text:
        if not _retain(evidence, contract, found, candidates, decision, result, UNDECODABLE):
            if found.cause in REJECTED_REASONS:
                # The service named a cause that belongs to the image, so the file ends with a terminal error.
                result.action, result.reason = UNRESOLVED, REJECTED_REASONS[found.cause]
            else:
                result.action, result.reason = NO_TEXT, "detected_undecodable"
        return result
    planned = page_passes(decision, found)
    required = [(item["engine"], item["languages"]) for item in planned["passes"]] if planned["status"] == "ready" else []
    current = _applied_page(evidence, contract, found, planned)
    if current:
        result.action, result.reason = KEEP_CURRENT, current
        _note_retired(result, candidates, found, required)
        return result
    if not found.has_text:
        if with_text:
            result.action, result.reason = NO_TEXT_REPLACE, "detected_no_text_replaces_history"
            result.replaced = sorted(item.candidate_id for item in with_text)
        else:
            result.action, result.reason = NO_TEXT, "detected_no_text"
        return result
    groups = {}
    for candidate in live:
        matched = matching_pass(candidate, required, found.page_id)
        if matched:
            groups.setdefault(matched, []).append(candidate)
    adopted = set()
    for (engine, languages), members in sorted(groups.items()):
        members.sort(key=lambda member: (FORM_RANK.get(member.form, 9), member.candidate_id))
        chosen = None
        for member in members:
            first = member.origin(found.page_id)
            if first and (first["engine"], language_set(first["languages"])) != (engine, language_set(languages)):
                # Retained text of another identity is no recognition result of this pass.
                result.defective.append([member.candidate_id, "retained_text"])
                continue
            accepted = _accept(evidence, contract, member, found.page_id, languages, "required_pass")
            if accepted.missing:
                # A defective, missing or marked searchable page gets new OCR for this pass.
                result.defective.append([member.candidate_id, accepted.missing[0]])
                continue
            chosen = accepted
            break
        if chosen is None:
            continue
        adopted.add((engine, languages))
        result.accepted.append(chosen)
        refused = {item[0] for item in result.defective}
        result.duplicates += [member.candidate_id for member in members
                              if member.candidate_id != chosen.candidate_id and member.candidate_id not in refused]
    defective = {item[0] for item in result.defective}
    accepted_ids = {item.candidate_id for item in result.accepted} | set(result.duplicates)
    result.replaced = sorted(item.candidate_id for item in with_text
                             if item.candidate_id not in accepted_ids or item.candidate_id in defective)
    _note_retired(result, candidates, found, required)
    missing = [item for item in required if item not in adopted]
    for item in result.accepted:
        result.work += [work for work in item.work if work not in result.work]
        result.missing += [reason for reason in item.missing if reason not in result.missing]
    if not result.accepted or missing:
        unverified = sorted((item.recovery, item.candidate_id) for item in candidates
                            if not item.retired and item.recovery and matching_pass(item, missing, found.page_id))
        if unverified:
            result.action, result.reason = UNRESOLVED, unverified[0][0]
            result.retained = [candidate_id for _, candidate_id in unverified]
            result.missing = sorted(set(result.missing) | {reason for reason, _ in unverified})
        elif planned.get("status") != "ready":
            result.action, result.reason = UNRESOLVED, "planner_" + planned.get("reason", "unavailable")
        else:
            result.action = NEW_OCR
            result.reason = result.defective[0][1] if result.defective else "no_compatible_history"
            result.planned = [dict(engine=engine, languages=languages) for engine, languages in missing]
        return result
    if result.missing:
        result.action, result.reason = UNRESOLVED, result.missing[0]
    elif WORK_TEXT in result.work:
        result.action, result.reason = REUSE_TEXT, result.accepted[0].reason
    elif result.work:
        result.action, result.reason = ARTIFACT_ONLY, result.accepted[0].reason
    else:
        result.action, result.reason = KEEP_CURRENT, "historical_result_published"
    return result


def _note_retired(decision: PageDecision, candidates: list, found: Detection, required: list) -> None:
    """List retired results that equal a required pass. A later publication already replaced them."""
    for item in candidates:
        if not item.retired or _usable(item, found.page_id) is not None:
            continue
        if item.page(found.page_id).chars == 0:
            continue
        if matching_pass(item, required, found.page_id):
            decision.retired_compatible.append(item.candidate_id)
    decision.retired_compatible.sort()


def _validate(evidence: FileEvidence, candidate: Candidate) -> Optional[str]:
    if candidate.invalid:
        return candidate.invalid
    if candidate.source_kind != evidence.source_kind:
        return "source_kind_mismatch"
    if candidate.content_digest != pages_digest(candidate.pages):
        return "content_digest_mismatch"
    if len({page.page_id for page in candidate.pages}) != len(candidate.pages):
        return "duplicate_page_identity"
    return None


def classify_file(evidence: FileEvidence, contract: Contract) -> FileDecision:
    """Classify every eligible page of one source. The result does not depend on input order."""
    decision = FileDecision(evidence.collection_dataset, evidence.file_hash, evidence.source_kind,
                            evidence.source_revision, RECOVERY_POLICY_VERSION, "", "")
    candidates = []
    for candidate in sorted(evidence.candidates, key=lambda item: item.candidate_id):
        problem = _validate(evidence, candidate)
        if problem:
            decision.rejected.append([candidate.candidate_id, problem])
        else:
            candidates.append(candidate)
    if evidence.eligible is None:
        decision.action, decision.reason = REQUIRE_DETECTION, "source_not_prepared"
    else:
        eligible = sorted(set(evidence.eligible))
        found = {item.page_id: item for item in evidence.detections}
        current = [found[page_id].vote_row() for page_id in eligible
                   if page_id in found and found[page_id].state == DETECTION_CURRENT]
        planned = file_decision(evidence.source_kind, current, contract.capabilities)
        for page_id in eligible:
            decision.pages.append(classify_page(evidence, contract, found.get(page_id, Detection(page_id, DETECTION_MISSING)),
                                                candidates, planned))
        for candidate in candidates:
            outside = [page.page_id for page in candidate.pages if page.page_id not in eligible and page.chars > 0]
            if outside:
                decision.outside_eligible[candidate.candidate_id] = len(outside)
        actions = [page.action for page in decision.pages]
        if not actions:
            decision.action, decision.reason = KEEP_CURRENT, "no_eligible_pages"
        else:
            decision.action = next(action for action in ACTION_ORDER if action in actions)
            decision.reason = next(page.reason for page in decision.pages if page.action == decision.action)
    decision.decision_digest = digest({key: value for key, value in decision.as_dict().items() if key != "decision_digest"})
    return decision
