"""Reconcile the stored OCR output of one source before automatic OCR requests recognition.

`reconcile_plan` runs before a new page plan is claimed. It reads the stored evidence of
the file with the reader of the read-only assessment (`tasks.P_admin.ocr_assessment`),
calls `tasks.ocr_recovery.classify_file`, and writes the decision into the page plan.
The claim then pins the decision, so a retry uses the same candidates.

The plan of `ocr_plan` version 2 has these additions.

* A page with accepted earlier text has an `adopted` list, and `passes` keeps only the
  required passes without an adopted candidate. Each entry names the candidate, its form,
  its engine, its original language set, the published language set (`languages`), the
  text source, the reason and the remaining work. Since recovery policy 2 the published
  language set equals the original set, because only a candidate equal to a required pass
  is adopted.
* Each page has a `recovery` record with the classifier action and reason.
* `reconciliation` records the recovery policy version and the identity of each adopted
  candidate: form, record, engine, languages, source kind, content digest, source plan and
  artifacts.
* `reconciliation_diagnostics` records the decision digest, the rejected candidates, and
  for each page the replaced, duplicate and retired compatible candidates. A retired
  compatible result is reported and not restored. The plan digest excludes this record,
  so the same output decisions give the same plan identity after other history changes.
* `output_contract` records the stage versions of the stored output without the
  installed models. A later stage change makes the output of this plan stale.
* A page with retained earlier text has a `retained` list in place of `adopted`. Each
  entry names the published pass and holds `retained`: the original engine, languages,
  candidate, page and text digest. Retained text is not a recognition result of the pass.
* `repair` names the open repair marks of the file and the epoch of the failed publication
  (`ocr_repair_marks.repair_identity`). It is in the plan digest, so a second failure of the
  same part gets a new plan identity, and a retry of one repair keeps it.
* `diagnostics` gets `previous_plan_digest`, `previous_state` and `selection_reason` from
  the newest earlier plan row of the file (`selection_diagnostics`). The plan digest
  excludes `diagnostics`.

Execution reads the evidence with these changes to the assessment.

* The applied plan does not count as proof. Its output is a candidate like the others, so
  each kept page has an accepted entry with its text.
* Output of an earlier plan with another source revision or output contract is retired
  (`source_changed`, `stage_contract_changed`).
* A historical result outside automatic plans is retired when the recognition stages
  differ from `RECOVERY_STAGES`, the versions that recovery policy 1 accepts.
* A preview result with a page after the last page of the current preview is retired.
* A searchable PDF part of an automatic plan with another source revision is retired
  (`source_changed`). Its object key names the plan.
* Each page that did not render for detection (`render_failed`) is passed to the classifier.
* Artifact objects of live candidates get a metadata check before classification.

Adoption output is staged as automatic output with its own identity (`adoption_jobs`).
Recognition output and adoption output have separate identities, so a retry of an
artifact build repeats no recognition.
"""

import base64
import json
import os
import tempfile
from dataclasses import replace

from tasks import ocr_recovery as recovery

#: The recognition stage versions under which recovery policy 1 accepts a historical result.
RECOVERY_STAGES = {"ocr_image": 2, "ocr_pdf": 2, "image_pdf": 2}
#: Saved raster PDFs that one file reads at most.
RASTER_READS = 64
#: Retired values that execution adds to the assessment values.
SOURCE_CHANGED = "source_changed"
STAGE_CONTRACT_CHANGED = "stage_contract_changed"
#: The `unresolved` reasons for which `apply_decision` raises `OcrRecoveryUnresolved`. Each one
#: says that the page identity or the source of the earlier text cannot be verified, so the
#: previous publication stays. A defective or missing searchable page gets new OCR
#: and is not in this list. An `unresolved` reason of the planner (`planner_*`) does not raise.
UNRESOLVED_REASONS = (
    "raw_json_unreadable", "engine_identity_mismatch", "raster_not_read", "raster_without_object", "raster_missing",
    "raster_unreadable", "raster_page_count_mismatch", "overlay_without_page_text", "retained_text_unverified",
    recovery.RENDER_FAILED, *recovery.REJECTED_REASONS.values())


def bounded_ranges(stored: list[dict]) -> list[tuple[int, int]]:
    """The physical page ranges of the automatic artifact parts, as `bounded_source_parts` creates them."""
    from tasks.automatic_ocr import PAGE_BATCH
    if all(part["last_page"] - part["first_page"] + 1 <= PAGE_BATCH for part in stored):
        return [(part["first_page"], part["last_page"]) for part in stored]
    last = stored[-1]["last_page"]
    return [(first, min(last, first + PAGE_BATCH - 1)) for first in range(1, last + 1, PAGE_BATCH)]


def _legacy_stale() -> bool:
    from tasks.stage_versions import STAGE_VERSIONS
    return any(STAGE_VERSIONS[stage] != version for stage, version in RECOVERY_STAGES.items())


def _preview_pages(client, cd: str, h: str) -> int:
    rows = client.query("SELECT page_count FROM pdf_previews FINAL WHERE collection_dataset = {cd:String} "
                        "AND hash = {h:String}", parameters={"cd": cd, "h": h}).result_rows
    return int(rows[0][0]) if rows else 0


def _key_plans(candidate) -> set:
    """The plan digests that the object keys of an automatic searchable part name."""
    digests = set()
    for artifact in candidate.artifacts:
        parts = artifact.key.split("/")
        if len(parts) > 4 and parts[0] == "derived" and parts[1] == "automatic-ocr":
            digests.add(parts[4])
    return digests


def _stale_reason(candidate, plans: dict, revision: str, current_contract: str, legacy_stale: bool,
                  preview_pages: int) -> str:
    from tasks.automatic_ocr import plan_output_contract
    if candidate.form == recovery.FORM_PDF_PARTS:
        # A part of a plan that fails the source revision check is not an independent candidate.
        if any(plans[name]["source_revision"] != revision for name in _key_plans(candidate) if name in plans):
            return SOURCE_CHANGED
    if candidate.form == recovery.FORM_AUTOMATIC:
        plan = plans.get(candidate.plan_digest)
        if plan is None or plan["source_revision"] != revision:
            return SOURCE_CHANGED
        if plan_output_contract(plan["plan"]) != current_contract:
            return STAGE_CONTRACT_CHANGED
        return ""
    if legacy_stale:
        return STAGE_CONTRACT_CHANGED
    if candidate.source_kind == "preview" and any(page.page_id > preview_pages for page in candidate.pages):
        return SOURCE_CHANGED
    return ""


def read_evidence(client, collectionname: str, cd: str, h: str, kind: str, revision: str,
                  eligible: list[int], ranges: list[tuple[int, int]], folder: str, op_id: str = "",
                  plan_rows: list | None = None, render_failed: tuple = ()) -> tuple:
    """Return `(evidence, described, payloads)` for execution. See the module docstring.

    When `plan_rows` is a list, the stored plan rows of the file are added to it.
    `render_failed` lists the eligible pages that did not render for detection.

    The `history` phase line times the load of the stored earlier output, with its bytes and
    payload count. The `evidence` phase line times the raster reads and the artifact checks.
    """
    from database.s3 import get_s3_client
    from tasks import ocr_phases
    from tasks.automatic_ocr import output_contract
    from tasks.P_admin.ocr_assessment import Batch, Schema, raster_reader_for, stat_states, with_states
    objects = get_s3_client()
    with ocr_phases.phase(op_id, h, "history") as record:
        batch = Batch(client, Schema(client), collectionname, cd, [(h, kind, 0)])
        record.extra.update(bytes=batch.payload_bytes, payloads=batch.payload_count)
    with ocr_phases.phase(op_id, h, "evidence") as record:
        payloads = {}
        evidence, described = batch.evidence(h, kind, raster_reader_for(objects, folder, RASTER_READS), payloads,
                                             read_retired=False)
        plans = {plan["plan_digest"]: plan for plan in batch.plans.get(h, [])}
        if plan_rows is not None:
            plan_rows.extend(batch.plans.get(h, []))
        contract, legacy = output_contract(), _legacy_stale()
        preview = _preview_pages(client, cd, h) if kind == "preview" else 0
        candidates = []
        for candidate in evidence.candidates:
            reason = "" if candidate.retired else _stale_reason(candidate, plans, revision, contract, legacy, preview)
            candidates.append(replace(candidate, retired=reason) if reason else candidate)
            if reason:
                described[candidate.candidate_id]["retired"] = reason
        evidence = replace(evidence, applied=None, source_revision=revision, eligible=tuple(eligible),
                           source_ranges=tuple(ranges), candidates=tuple(candidates),
                           render_failed=tuple(sorted(render_failed)))
        artifacts = [artifact for candidate in candidates if not candidate.retired for artifact in candidate.artifacts]
        states, _ = stat_states(objects, artifacts, len(artifacts))
        record.extra.update(candidates=len(candidates), artifact_checks=len(artifacts))
    return with_states(evidence, states), described, payloads


def execution_contract(plan: dict) -> recovery.Contract:
    from tasks.automatic_ocr import POLICY_VERSION
    from tasks.ocr_pdf_client import service_configured
    return recovery.Contract(plan["capabilities"], plan["capability_digest"], POLICY_VERSION, service_configured())


def reconcile_plan(client, params, file, kind: str, plan: dict, ranges: list[tuple[int, int]],
                   render_failed: tuple = ()) -> dict:
    """Classify the stored evidence of the file and record the decision in the unclaimed plan."""
    eligible = [page["page_id"] for page in plan["pages"]]
    rows = []
    with tempfile.TemporaryDirectory(prefix="hoover4-ocr-reconcile-") as folder:
        evidence, described, _ = read_evidence(client, params.collectionname, params.collection_dataset,
                                               file.item_hash, kind, plan["source_revision"], eligible, ranges, folder,
                                               op_id=params.op_id, plan_rows=rows, render_failed=render_failed)
    found = selection_diagnostics(rows, plan)
    if plan.get("diagnostics", {}).get("selection_reason"):
        # A scoped run records the reasons of its selection row.
        found.pop("selection_reason")
    plan.setdefault("diagnostics", {}).update(found)
    from tasks import ocr_phases
    with ocr_phases.phase(params.op_id, file.item_hash, "classify"):
        decision = recovery.classify_file(evidence, execution_contract(plan))
        return apply_decision(plan, decision, evidence)


def selection_diagnostics(rows: list[dict], plan: dict) -> dict:
    """The newest earlier plan row of the file and the reason that the file is planned again.

    `rows` are stored plan rows (`Batch.plans`). The newest row has the highest revision. The
    reason compares it with the selector of the `ocr` step (`P_admin/automatic_ocr.hash_sql`):

    * `no_plan`: the file has no plan row;
    * `newest_plan_<state>`: the newest row is not `applied`;
    * `policy_changed`, `capability_changed`, `source_changed`: the newest applied plan has
      another policy, a capability digest that the plan does not accept, or another source;
    * `no_accepted_plan`: the newest applied plan matches. Another path planned the file,
      for example ingestion.
    """
    from tasks.automatic_ocr import accepted_capability_digests
    if not rows:
        return dict(previous_plan_digest="", previous_state="", selection_reason="no_plan")
    newest = max(rows, key=lambda row: row["revision"])
    found = dict(previous_plan_digest=newest["plan_digest"], previous_state=newest["state"])
    if newest["state"] != "applied":
        reason = "newest_plan_" + newest["state"]
    elif newest["policy_version"] != plan["policy_version"]:
        reason = "policy_changed"
    elif newest["capability_digest"] not in accepted_capability_digests(plan["capabilities"]):
        reason = "capability_changed"
    elif newest["source_revision"] != plan["source_revision"]:
        reason = "source_changed"
    else:
        reason = "no_accepted_plan"
    return dict(found, selection_reason=reason)


def apply_decision(plan: dict, decision: recovery.FileDecision, evidence: recovery.FileEvidence) -> dict:
    """Write page adoptions, retained text and recovery records into the plan, then seal it.

    It raises `OcrRecoveryUnresolved` for a page whose reason is in `UNRESOLVED_REASONS`. The
    details of the error are the reason, the page, the digest of the unsealed plan and the size
    limit of the detection row (empty for every reason except `rejected_too_large`).
    """
    from temporalio.exceptions import ApplicationError
    from tasks.automatic_ocr import output_contract, seal_plan
    from tasks.ocr_repair_marks import repair_identity
    pages = {page["page_id"]: page for page in plan["pages"]}
    candidates = {candidate.candidate_id: candidate for candidate in evidence.candidates}
    used, diagnostics = set(), {}
    for item in decision.pages:
        if item.action == recovery.REQUIRE_DETECTION:
            raise RuntimeError("Automatic OCR detection is not current for every eligible page")
        if item.action == recovery.UNRESOLVED and not item.reason.startswith("planner_"):
            if item.reason not in UNRESOLVED_REASONS:
                raise RuntimeError(f"Automatic OCR recovery has no rule for the reason {item.reason}")
            detected = next((found for found in evidence.detections if found.page_id == item.page_id), None)
            raise ApplicationError(f"Earlier OCR output cannot be verified, so the previous publication stays: "
                                   f"{item.reason}", item.reason, item.page_id, plan.get("plan_digest", ""),
                                   detected.size_limit if detected is not None else "",
                                   type="OcrRecoveryUnresolved", non_retryable=True)
        page = pages[item.page_id]
        page["recovery"] = dict(action=item.action, reason=item.reason)
        notes = {name: sorted(getattr(item, name)) for name in ("replaced", "duplicates", "retired_compatible",
                                                                 "defective") if getattr(item, name)}
        if notes:
            diagnostics[str(item.page_id)] = notes
        retained = [accepted for accepted in item.accepted if accepted.retained]
        if retained:
            # Earlier text of a page without usable detection. The page keeps its status.
            page["retained"] = [dict(
                candidate_id=accepted.candidate_id, form=accepted.form, engine=accepted.engine,
                original_languages=accepted.original_languages, languages=accepted.canonical_languages,
                extracted_by=accepted.extracted_by, reason=accepted.reason, work=sorted(accepted.work),
                retained=accepted.retained) for accepted in retained]
            used.update(accepted.candidate_id for accepted in retained)
        elif item.accepted:
            # Each required pass is decided alone. A pass without an adopted candidate stays.
            adopted = {(accepted.engine, accepted.canonical_languages) for accepted in item.accepted}
            page.update(status="ready", passes=[entry for entry in page["passes"]
                                                if (entry["engine"], entry["languages"]) not in adopted], adopted=[dict(
                candidate_id=accepted.candidate_id, form=accepted.form, engine=accepted.engine,
                original_languages=accepted.original_languages, languages=accepted.canonical_languages,
                extracted_by=accepted.extracted_by, reason=accepted.reason, work=sorted(accepted.work))
                for accepted in sorted(item.accepted, key=lambda value: (value.engine, value.canonical_languages))])
            used.update(accepted.candidate_id for accepted in item.accepted)
    plan["reconciliation"] = dict(
        policy_version=recovery.RECOVERY_POLICY_VERSION, action=decision.action, reason=decision.reason,
        candidates={candidate_id: _identity(candidates[candidate_id]) for candidate_id in sorted(used)})
    plan["reconciliation_diagnostics"] = dict(decision_digest=decision.decision_digest,
                                              rejected=sorted(decision.rejected), pages=diagnostics)
    plan["output_contract"] = output_contract()
    repair = repair_identity(list(evidence.marks))
    if repair:
        plan["repair"] = repair
    return seal_plan(plan)


def _identity(candidate: recovery.Candidate) -> dict:
    return dict(form=candidate.form, record=candidate.record, engine=candidate.engine, languages=candidate.languages,
                source_kind=candidate.source_kind, content_digest=candidate.content_digest,
                plan_digest=candidate.plan_digest,
                artifacts=[[item.bucket, item.key, item.first_page, item.last_page, item.size_bytes, item.state,
                            item.text_layer] for item in candidate.artifacts])


def adoption_jobs(plan: dict, parts: list[dict], recognition: list) -> list[dict]:
    """Return one deterministic adoption request for each adopted `(engine, languages)` pair and part.

    A pair without new recognition gets a request for every part, so its downloadable PDF
    covers the file. A pair that also has a recognition request gets a request only for
    the parts with adopted pages. That request merges its pages into the recognition
    artifact of the same part (`merge`).
    """
    from tasks.automatic_ocr import digest
    recognized = {(engine, languages, part["part_index"]): identity
                  for identity, engine, languages, part, _ in recognition}
    groups = {}
    for page in plan["pages"]:
        for entry in page.get("adopted", []) + page.get("retained", []):
            groups.setdefault((entry["engine"], entry["languages"]), {})[page["page_id"]] = entry
    jobs = []
    for (engine, languages), entries in sorted(groups.items()):
        for part in parts:
            pages = sorted(page for page in entries if part["first_page"] <= page <= part["last_page"])
            merge = recognized.get((engine, languages, part["part_index"]), "")
            if merge and not pages:
                continue
            sources = [[page, entries[page]["candidate_id"]] for page in pages]
            jobs.append(dict(identity=digest(["adopt", engine, languages, part["part_index"], sources, merge]),
                             engine=engine, languages=languages, part=part, pages=pages,
                             entries={page: entries[page] for page in pages}, merge=merge))
    return jobs


def load_payloads(client, params, file, plan: dict, folder: str) -> tuple[dict, dict]:
    """Read the texts of the pinned candidates again. Return `(payloads, candidates)`."""
    eligible = [page["page_id"] for page in plan["pages"]]
    ranges = [(part["first_page"], part["last_page"]) for part in plan["source_parts"]]
    evidence, _, payloads = read_evidence(client, params.collectionname, params.collection_dataset, file.item_hash,
                                          plan["source_kind"], plan["source_revision"], eligible, ranges, folder,
                                          op_id=params.op_id)
    return payloads, {candidate.candidate_id: candidate for candidate in evidence.candidates}


def _changed(reason: str):
    from temporalio.exceptions import ApplicationError
    return ApplicationError(f"A pinned earlier OCR result changed after its plan was claimed: {reason}",
                            type="OcrRecoveryChanged", non_retryable=True)


def adoption_output(client, params, file, plan: dict, job: dict, payloads: dict, candidates: dict,
                    outputs: dict, folder: str) -> dict:
    """Stage the text of adopted and retained pages and their searchable PDF without an OCR request.

    A retained page without a valid searchable page (`WORK_WAIVE`) keeps the source page in
    the part, and the output lists it in `waived`.
    """
    texts, adopted = [], []
    for page in job["pages"]:
        entry = job["entries"][page]
        payload = payloads.get(entry["candidate_id"])
        if payload is None or page not in payload["pages"] or entry["candidate_id"] not in candidates:
            raise _changed(entry["candidate_id"])
        texts.append((page, payload["pages"][page] or ""))
        adopted.append(dict(page=page, candidate_id=entry["candidate_id"], form=entry["form"],
                            original_languages=entry["original_languages"], reason=entry["reason"],
                            **({"retained": entry["retained"]} if entry.get("retained") else {})))
    output = dict(engine=job["engine"], languages=job["languages"], pages=texts, adopted=adopted,
                  recovery_policy=plan["reconciliation"]["policy_version"])
    waived = sorted(page for page in job["pages"] if recovery.WORK_WAIVE in job["entries"][page]["work"])
    if waived:
        output["waived"] = waived
    if plan["source_kind"] == "image":
        return _image_artifact(client, params, file, plan, job, payloads, candidates, output)
    output.update(part=job["part"], borrowed=False)
    # A waived page keeps the base page of the part, as a page without text does.
    with_text = [page for page, text in texts if "".join(text.split()) and page not in waived]
    if not with_text:
        if not job["merge"]:
            output.update(blob_key=job["part"]["s3_path"].split("/", 3)[-1], size_bytes=job["part"]["size_bytes"])
        return output
    reused = _reusable_artifact(job, with_text, candidates)
    if reused is not None:
        output.update(blob_key=reused.key, size_bytes=reused.size_bytes)
        return output
    key, size = assemble_part(client, params, file, plan, job, with_text, candidates,
                              outputs.get(job["merge"]) if job["merge"] else None, folder)
    output.update(blob_key=key, size_bytes=size, assembled=True)
    return output


def _artifact_for(candidate, page: int):
    return next((item for item in candidate.artifacts if item.key and item.first_page <= page <= item.last_page
                 and item.state in (recovery.ARTIFACT_PRESENT, recovery.ARTIFACT_UNCHECKED)), None)


def _reusable_artifact(job: dict, with_text: list[int], candidates: dict):
    """One stored part of one candidate that covers this part exactly and needs no rebuild."""
    if job["merge"]:
        return None
    entries = [job["entries"][page] for page in with_text]
    if len({entry["candidate_id"] for entry in entries}) != 1 or any(recovery.WORK_PDF_PAGES in entry["work"]
                                                                      for entry in entries):
        return None
    candidate = candidates[entries[0]["candidate_id"]]
    found = {_artifact_for(candidate, page) for page in with_text}
    if len(found) != 1 or None in found:
        return None
    artifact = found.pop()
    if (artifact.first_page, artifact.last_page) != (job["part"]["first_page"], job["part"]["last_page"]):
        return None
    # An equal range is not enough. The stored part must have OCR text on the same pages, so a
    # page that is no longer eligible, or no longer adopted, makes the part be built again.
    stored = {page.page_id for page in candidate.pages
              if page.chars > 0 and artifact.first_page <= page.page_id <= artifact.last_page}
    if stored != set(with_text):
        return None
    return artifact


def _image_artifact(client, params, file, plan, job, payloads, candidates, output):
    from tasks.ocr_pdf_client import build_ocr_pdf, service_configured
    from tasks.P3_parse_files.image_pdf import qualifying_words
    from tasks.P3_parse_files.ocr_detection import read_image
    if not job["pages"]:
        return output
    entry = job["entries"][1]
    text = output["pages"][0][1]
    words = payloads[entry["candidate_id"]].get("words")
    if isinstance(words, list):
        output["raw_json"] = json.dumps(dict(text=text, words=words), sort_keys=True)
    if not service_configured() or qualifying_words(text) < recovery.IMAGE_PDF_MIN_WORDS:
        return output
    if recovery.WORK_WAIVE in entry["work"]:
        # No valid searchable page and no word boxes: the image keeps no searchable PDF.
        output["waived"] = [1]
        return output
    if recovery.WORK_PDF_WORDS not in entry["work"]:
        artifact = _artifact_for(candidates[entry["candidate_id"]], 1)
        if artifact is None:
            raise _changed("artifact")
        output.update(blob_key=artifact.key, size_bytes=artifact.size_bytes)
        return output
    if not isinstance(words, list):
        raise _changed("word boxes")
    image = read_image(client, params.collection_dataset, file.item_hash, file.file_path)
    pdf = build_ocr_pdf(collectionname=params.collectionname, collection_dataset=params.collection_dataset,
        pdf_hash=file.item_hash, engine=job["engine"], languages=job["languages"], mode="image", words=words,
        source_b64=base64.b64encode(image).decode(),
        dest_key=f"derived/automatic-ocr/{params.collection_dataset}/{file.item_hash}/{plan['plan_digest']}/"
                 f"{job['engine']}+{job['languages']}.reconciled.pdf")
    output.update(blob_key=pdf.dest_key, size_bytes=pdf.size_bytes, blob_hash=pdf.blob_hash, assembled=True)
    return output


def assemble_part(client, params, file, plan, job, with_text, candidates, merged, folder) -> tuple[str, int]:
    """Build one part PDF from the source or the recognition artifact, with adopted pages from their artifacts.

    No OCR runs. A page without adopted text keeps the base page, so native text and
    pages without OCR stay in the download. Returns the object key and size.
    """
    from database.s3 import collection_bucket, get_s3_client
    from tasks.P3_parse_files.parse_pdf import _qpdf_show_npages, _qpdf_succeeded, qpdf_copy_pages
    from tasks.P3_parse_files.pdf_parts import source_file
    part = job["part"]
    bucket = collection_bucket(params.collectionname)
    objects = get_s3_client()
    downloads = {}

    def fetch(source_bucket, key):
        if (source_bucket, key) not in downloads:
            path = os.path.join(folder, f"artifact-{len(downloads)}.pdf")
            objects.fget_object(source_bucket, key, path)
            downloads[(source_bucket, key)] = path
        return downloads[(source_bucket, key)]

    with source_file(client, params, file) as source:
        if merged is not None:
            if not merged.get("blob_key"):
                raise RuntimeError("Automatic OCR merge requires the recognition artifact")
            base, base_first = fetch(bucket, merged["blob_key"]), part["first_page"]
        else:
            base, base_first = source, 1
        selection = []
        for page in range(part["first_page"], part["last_page"] + 1):
            if page in with_text:
                candidate = candidates[job["entries"][page]["candidate_id"]]
                artifact = _artifact_for(candidate, page)
                if artifact is None:
                    raise _changed("artifact")
                selection.append((fetch(artifact.bucket, artifact.key), page - artifact.first_page + 1))
            else:
                selection.append((base, page - base_first + 1))
        arguments = []
        for path, number in selection:
            if arguments and arguments[-2] == path and arguments[-1].rsplit("-", 1)[-1] == str(number - 1):
                arguments[-1] = f"{arguments[-1].split('-')[0]}-{number}"
            else:
                arguments += [path, str(number)]
        destination = os.path.join(folder, f"part-{part['part_index']}.pdf")
        result = qpdf_copy_pages(["--warning-exit-0"], arguments, destination, file.item_hash,
                                 part["last_page"] - part["first_page"] + 1)
    if not _qpdf_succeeded(result):
        raise RuntimeError(f"Automatic OCR part assembly failed: {result.stderr[:200]!r}")
    if _qpdf_show_npages(destination, file.item_hash) != part["last_page"] - part["first_page"] + 1:
        raise RuntimeError("Automatic OCR assembled part has incomplete page coverage")
    key = (f"derived/automatic-ocr/{params.collection_dataset}/{file.item_hash}/{plan['plan_digest']}/"
           f"{job['engine']}+{job['languages']}/{part['part_index']}.reconciled.pdf")
    objects.fput_object(bucket, key, destination, content_type="application/pdf")
    return key, os.path.getsize(destination)
