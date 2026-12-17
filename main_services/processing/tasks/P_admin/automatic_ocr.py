"""Select automatic OCR replacements and verify their dependent publication."""

import json
import logging
import os
import tempfile
from dataclasses import dataclass, field

from temporalio import activity

from tasks.automatic_ocr import (ACCEPTED_POLICY_VERSIONS, POLICY_VERSION, accepted_capability_digests,
                                 capability_digest, capability_view, digest, installed_models, waiting_engines)
from tasks.heartbeat import with_heartbeat
from tasks.remote_busy_retry import with_remote_outage_retry

log = logging.getLogger(__name__)


@dataclass
class AutomaticOcrScope:
    collectionname: str
    collection_dataset: str
    op_id: str = ""
    after: str = ""
    hashes: list[str] | None = None
    plans: dict[str, str] = field(default_factory=dict)
    #: Verify only the publication of an OCR-track run: text, regex results and search
    #: rows. NER and vectors follow in their own tracks.
    separated: bool = False
    #: A scoped run: `{generation_id, mode, origin_mode}`. The listing reads only the rows of
    #: that complete selection generation, and the claims are bound to it.
    selection: dict | None = None
    #: The source kind of the listing cursor of a scoped run. The cursor is `(after, after_kind)`.
    after_kind: str = ""
    #: 2: `run_automatic_ocr_files` returns `{hash: {source_kind: completion}}`.
    contract: int = 0
    #: With `contract = 2` and a `selection`: a terminal cause returns the outcome `terminal`
    #: with a disposition and a file error, in place of a raised error (`terminal_cause`).
    terminal: bool = False


#: The live OCR sources of a dataset: images, PDFs without a defect, and PDF previews.
OCR_SOURCES_SQL = (
    "SELECT hash FROM vfs_files FINAL WHERE collection_dataset = {cd:String} AND is_deleted = 0 "
    "AND (hash IN (SELECT image_hash FROM image WHERE collection_dataset = {cd:String}) "
    "OR hash IN (SELECT hash FROM pdf_metadata WHERE collection_dataset = {cd:String} AND ifNull(defect, '') = '') "
    "OR hash IN (SELECT hash FROM pdf_previews WHERE collection_dataset = {cd:String}))")
#: The OCR source kind of a hash, as the listing of an unscoped run gives it.
SOURCE_KIND_SQL = (
    "multiIf(hash IN (SELECT image_hash FROM image WHERE collection_dataset = {cd:String}), 'image', "
    "hash IN (SELECT hash FROM pdf_previews WHERE collection_dataset = {cd:String}), 'preview', 'original')")


def hash_sql():
    """Select live OCR sources without a matching applied automatic manifest.

    An applied plan matches when its policy is in `ACCEPTED_POLICY_VERSIONS` and its capability digest is the current digest or the digest of a
    compatible earlier plan version (`COMPATIBLE_PLAN_VERSIONS`). A file without an applied
    plan stays selected, which includes historical OCR output and an incomplete
    reconciliation.
    """
    return (OCR_SOURCES_SQL + " "
        "AND hash NOT IN (SELECT hash FROM automatic_ocr_plans FINAL WHERE collection_dataset = {cd:String} "
        "GROUP BY hash HAVING argMax(state, revision) = 'applied' "
        f"AND argMax(policy_version, revision) IN ({', '.join(map(str, ACCEPTED_POLICY_VERSIONS))}) "
        "AND argMax(capability_digest, revision) IN {caps:Array(String)})")


def target():
    """The policy, detector and capability identity of the `ocr` step.

    The capability identity holds the engine model lists only, so an engine outage with a
    stored observation keeps the target. While a configured engine has no stored
    observation and does not answer (`unknown`), the target names it in `waits_for` and has
    no capability identity, and the step selects nothing.
    """
    from tasks.P3_parse_files.ocr_detection import OCR_DETECTION_VERSION
    view = capability_view()
    waiting = waiting_engines(view)
    if waiting:
        return dict(policy=POLICY_VERSION, detector=OCR_DETECTION_VERSION, waits_for=waiting)
    installed = installed_models(view)
    return dict(policy=POLICY_VERSION, cap=capability_digest(installed), caps=accepted_capability_digests(installed),
                detector=OCR_DETECTION_VERSION)


# ---- selection generations ----------------------------------------------------------------
#
# The `ocr` step counts its work in a selection generation. `select_generation` builds one
# for the current target and input revision when none is complete, and the scoped run of
# the step reads it. A reader never reads a `building` generation. A crash leaves
# `building`, and the next count builds a new one.

#: The reasons of a base selection row.
NO_ACCEPTED_PLAN = "no_accepted_plan"
DUPLICATE_LABELS = "duplicate_labels"
DUPLICATE_RESULTS = "duplicate_results"
DUPLICATE_PARTS = "duplicate_parts"
DECISION_CHANGED = "decision_changed"
#: Rows written in one insert.
SELECTION_INSERT_ROWS = 10_000
#: Files whose detection one query of the decision check reads.
DECISION_BATCH = 500


class _Reader:
    """Run selection queries and add up the bytes that they read."""

    def __init__(self, client):
        self.client, self.read_bytes = client, 0

    def rows(self, sql, parameters):
        result = self.client.query(sql, parameters=parameters)
        summary = getattr(result, "summary", None) or {}
        self.read_bytes += int(summary.get("read_bytes") or 0)
        return result.result_rows


#: The reason of a selection row of a repair: an open repair mark, or an earlier recovery that
#: stopped with `OcrRecoveryUnresolved` and has no applied plan after it.
REPAIR = "repair"


def repair_revision(client, cd: str) -> str:
    """The revision of the newest repair mark whose newest row is `open`, or an empty string.

    The newest row of each mark is resolved first (FINAL), so a merge of the table does not
    change the value. A new mark raises it. A resolution of the newest open mark lowers it,
    which starts one more count of the `ocr` step. That count selects no repaired mark.
    """
    rows = client.query("SELECT max(revision) FROM ocr_repair_marks FINAL WHERE collection_dataset = {cd:String} "
                        "AND state = 'open'", parameters={"cd": cd}).result_rows
    return str(rows[0][0]) if rows and rows[0][0] else ""


def repair_rows(reader, cd: str) -> list:
    """The `(hash, source_kind, REPAIR)` rows of live OCR sources with an open repair mark or an unresolved recovery.

    The source kind is the OCR source kind of the hash (`SOURCE_KIND_SQL`).
    """
    marked = ("SELECT hash FROM ocr_repair_marks FINAL WHERE collection_dataset = {cd:String} AND state = 'open'")
    unresolved = ("SELECT e.hash FROM (SELECT hash, max(toUInt64(toUnixTimestamp(timestamp)) * 1000000) AS failed "
                  "FROM processing_errors FINAL WHERE collection_dataset = {cd:String} "
                  "AND task_name = 'run_automatic_ocr_files' AND position(error_logs, 'OcrRecoveryUnresolved') > 0 "
                  "GROUP BY hash) AS e LEFT JOIN (SELECT hash, max(revision) AS applied FROM automatic_ocr_plans FINAL "
                  "WHERE collection_dataset = {cd:String} AND state = 'applied' GROUP BY hash) AS p ON p.hash = e.hash "
                  "WHERE e.failed > p.applied")
    return [(h, kind, REPAIR) for h, kind in reader.rows(
        f"SELECT hash, {SOURCE_KIND_SQL} FROM ({OCR_SOURCES_SQL}) "
        f"WHERE hash IN ({marked}) OR hash IN ({unresolved}) ORDER BY hash", {"cd": cd})]


def input_revision(client, cd: str) -> str:
    """The input revision of the selection: the newest detection row time and the newest repair mark revision.

    A new detection, a new upload with OCR content or a new repair mark changes it, and the
    `ocr` step counts again.
    """
    detected = client.query("SELECT toString(max(updated_at)) FROM ocr_detection WHERE collection_dataset = {cd:String}",
                            parameters={"cd": cd}).result_rows
    revision = f"detection={detected[0][0] if detected else ''}|marks={repair_revision(client, cd)}"
    stale = stale_limits(client, cd)
    return revision + (f"|stale_limits={','.join(stale)}" if stale else "")


def stale_limits(client, cd: str) -> list[str]:
    """The stored limits of `rejected_too_large` dispositions that their service no longer reports.

    A changed limit changes the input revision, so the next count builds a new generation and
    selects the file again.
    """
    from tasks.automatic_ocr import limit_current
    stored = [row[0] for row in client.query("SELECT DISTINCT size_limit FROM automatic_ocr_dispositions FINAL "
        "WHERE collection_dataset = {cd:String} AND size_limit != ''", parameters={"cd": cd}).result_rows]
    if not stored:
        return []
    return sorted(limit for limit in stored if not limit_current(limit))


def target_digest(wanted: dict) -> str:
    """The identity of the target of a generation, without its input revision."""
    return digest({key: value for key, value in wanted.items() if key != "input"})


def _duplicate_sql() -> list:
    """`(reason, SQL)` of the three duplicate counts. Each SQL gives `hash` of a live OCR source."""
    labels = ("SELECT file_hash AS hash FROM (SELECT DISTINCT file_hash, extracted_by FROM text_content "
              "WHERE collection_dataset = {cd:String} "
              "AND (startsWith(extracted_by, 'ocr_') OR startsWith(extracted_by, 'pdfocr_'))) "
              "GROUP BY file_hash, splitByChar('_', extracted_by)[1], splitByChar('_', extracted_by)[2] "
              "HAVING count() > 1")
    results = ("SELECT pdf_hash AS hash FROM pdf_ocr_results FINAL WHERE collection_dataset = {cd:String} "
               "AND is_deleted = 0 GROUP BY pdf_hash, source_kind, engine HAVING count() > 1")
    parts = ("SELECT hash FROM pdf_ocr_parts FINAL WHERE collection_dataset = {cd:String} AND is_deleted = 0 "
             "GROUP BY hash, source_kind, engine HAVING uniqExact(languages, segmentation) > 1")
    return [(DUPLICATE_LABELS, labels), (DUPLICATE_RESULTS, results), (DUPLICATE_PARTS, parts)]


def duplicate_hashes(reader, cd: str) -> dict:
    """The live OCR sources with more than one live entry of one engine and source kind, by reason.

    Text labels, result rows and part sets are counted apart, so a result row without its
    own text label still counts.
    """
    found = {}
    for reason, sql in _duplicate_sql():
        for (h,) in reader.rows(f"SELECT DISTINCT hash FROM ({sql}) WHERE hash IN ({OCR_SOURCES_SQL})", {"cd": cd}):
            found.setdefault(h, set()).add(reason)
    return found


class SourceKindConflict(RuntimeError):
    """A file has live OCR output under two source kinds, so the OCR selection cannot select it."""


def require_one_source_kind(reader, cd: str) -> None:
    """Raise `SourceKindConflict` on the first hash with live OCR output under two source kinds in the dataset.

    The result key and the listing cursor hold no source kind, so such a hash cannot be
    selected correctly. `build_generation` checks this before it writes a generation row.
    """
    for table, column, live in (("pdf_ocr_results", "pdf_hash", "AND is_deleted = 0 "),
                                ("pdf_ocr_parts", "hash", "AND is_deleted = 0 "), ("ocr_detection", "hash", "")):
        rows = reader.rows(f"SELECT {column} FROM {table} FINAL WHERE collection_dataset = {{cd:String}} {live}"
                           f"GROUP BY {column} HAVING uniqExact(source_kind) > 1 ORDER BY {column} LIMIT 1", {"cd": cd})
        if rows:
            raise SourceKindConflict(f"File {rows[0][0]} has OCR output of the original file and of its preview "
                                     f"in {table}. The OCR step cannot select the files of this dataset.")


def _applied_plans(reader, cd: str, wanted: dict) -> list:
    """`(hash, source_kind, policy, decision identity, passes)` of each newest accepted applied plan."""
    pairs = ("arrayDistinct(arrayFlatten(arrayMap(p -> arrayConcat("
             "arrayMap(x -> concat(JSONExtractString(x, 'engine'), '|', JSONExtractString(x, 'languages')), "
             "JSONExtractArrayRaw(p, 'passes')), "
             "arrayMap(x -> concat(JSONExtractString(x, 'engine'), '|', JSONExtractString(x, 'languages')), "
             "JSONExtractArrayRaw(p, 'adopted'))), JSONExtractArrayRaw(plan_json, 'pages'))))")
    return reader.rows(
        "SELECT hash, JSONExtractString(plan_json, 'source_kind'), policy_version, "
        "JSONExtractString(plan_json, 'document_decision', 'decision_identity'), "
        f"if(JSONHas(plan_json, 'document_decision'), [], {pairs}) "
        "FROM automatic_ocr_plans FINAL WHERE collection_dataset = {cd:String} AND state = 'applied' "
        f"AND policy_version IN ({', '.join(map(str, ACCEPTED_POLICY_VERSIONS))}) "
        "AND capability_digest IN {caps:Array(String)} "
        "AND (hash, revision) IN (SELECT hash, max(revision) FROM automatic_ocr_plans FINAL "
        "WHERE collection_dataset = {cd:String} GROUP BY hash) "
        f"AND hash IN ({OCR_SOURCES_SQL}) ORDER BY hash",
        {"cd": cd, "caps": list(wanted["caps"])})


def changed_decisions(reader, cd: str, wanted: dict, installed: dict) -> list:
    """The `(hash, source_kind)` of applied plans whose document decision differs from the current one.

    A policy 3 plan compares its stored `decision_identity`. A policy 2 plan has no stored
    decision, so its published passes are compared with the passes of the current decision.
    A file whose detection does not cover its eligible pages, or whose decision is not
    ready, is left to the other steps.
    """
    from tasks.automatic_ocr import file_decision
    from tasks.P3_parse_files.ocr_detection import OCR_DETECTION_VERSION
    plans = _applied_plans(reader, cd, wanted)
    changed = []
    for start in range(0, len(plans), DECISION_BATCH):
        batch = plans[start:start + DECISION_BATCH]
        hashes = [row[0] for row in batch]
        needs = {(h, k): [int(page) for page in pages] for h, k, pages in reader.rows(
            "SELECT hash, source_kind, ocr_pages FROM ocr_page_needs FINAL WHERE collection_dataset = {cd:String} "
            "AND hash IN {h:Array(String)}", {"cd": cd, "h": hashes})}
        detections = {}
        for h, k, page, text, script, language, version, model, boxes in reader.rows(
                "SELECT hash, source_kind, page_id, has_text, script, language, detector_version, model, box_count "
                "FROM ocr_detection FINAL WHERE collection_dataset = {cd:String} AND hash IN {h:Array(String)} "
                "AND detector_version = {v:UInt16} ORDER BY hash, source_kind, page_id",
                {"cd": cd, "h": hashes, "v": OCR_DETECTION_VERSION}):
            detections.setdefault((h, k), []).append(dict(page_id=int(page), has_text=int(text), script=script,
                language=language, detector_version=int(version), model=model, boxes=int(boxes)))
        for h, kind, policy, identity, pairs in batch:
            eligible = [1] if kind == "image" else needs.get((h, kind), [])
            rows = [row for row in detections.get((h, kind), []) if row["page_id"] in set(eligible)]
            if not eligible or [row["page_id"] for row in rows] != sorted(eligible):
                continue
            decision = file_decision(kind, rows, installed)
            if int(policy) >= 3:
                if identity != decision["decision_identity"]:
                    changed.append((h, kind))
                continue
            if decision["status"] not in ("ready", "no_text"):
                continue
            wanted_pairs = sorted({f"{item['engine']}|{item['languages']}" for item in decision["passes"]})
            if sorted(set(pairs)) != wanted_pairs:
                changed.append((h, kind))
    return changed


def selection_reasons(reader, cd: str, wanted: dict, installed: dict) -> dict:
    """The reasons of each `(hash, source_kind)` of a base generation.

    The source kind is the OCR source kind of the hash (`SOURCE_KIND_SQL`).
    """
    parameters = {"cd": cd, "caps": list(wanted["caps"])}
    reasons = {}
    for h, kind in reader.rows(f"SELECT hash, {SOURCE_KIND_SQL} FROM ({hash_sql()})", parameters):
        reasons.setdefault((h, kind), set()).add(NO_ACCEPTED_PLAN)
    from database.clickhouse import in_slices
    duplicates = duplicate_hashes(reader, cd)
    for hashes in in_slices(sorted(duplicates)):
        for h, kind in reader.rows(f"SELECT hash, {SOURCE_KIND_SQL} FROM ({OCR_SOURCES_SQL}) "
                                   "WHERE hash IN {h:Array(String)}", {"cd": cd, "h": hashes}):
            reasons.setdefault((h, kind), set()).update(duplicates[h])
    for h, kind in changed_decisions(reader, cd, wanted, installed):
        reasons.setdefault((h, kind), set()).add(DECISION_CHANGED)
    for h, kind, reason in repair_rows(reader, cd):
        reasons.setdefault((h, kind), set()).add(reason)
    return reasons


def _now_us() -> int:
    import time
    return time.time_ns() // 1000


def write_generation(client, cd: str, generation_id: str, mode: str, target: str, revision: str, state: str,
                     rows: int, created_at) -> None:
    from database.clickhouse import insert_durable
    insert_durable(client, "automatic_ocr_selection_generations",
                   [[cd, generation_id, mode, target, revision, state, rows, created_at, _now_us()]],
                   column_names=["collection_dataset", "generation_id", "mode", "target_digest", "input_revision",
                                 "state", "rows", "created_at", "revision"])


def complete_generation(client, cd: str, mode: str, target: str, revision: str) -> str:
    """The newest `complete` generation of the mode, target and input revision, or an empty string."""
    rows = client.query("SELECT generation_id FROM automatic_ocr_selection_generations FINAL "
        "WHERE collection_dataset = {cd:String} AND mode = {m:String} AND target_digest = {t:String} "
        "AND input_revision = {r:String} AND state = 'complete' ORDER BY created_at DESC LIMIT 1",
        parameters={"cd": cd, "m": mode, "t": target, "r": revision}).result_rows
    return rows[0][0] if rows else ""


def build_generation(client, cd: str, wanted: dict, revision: str, installed: dict) -> dict:
    """Write a base generation: `building`, then one row for each source, then `complete`.

    Returns `{generation_id, rows, read_bytes, reasons}`. `reasons` counts the rows of each
    reason. A source with a valid base disposition (`valid_dispositions`) gets the state
    `terminal`, and the other rows get `pending`. A file with output under two source kinds raises `SourceKindConflict` before the
    `building` row, so a repeated check of the same failure writes no generation row.
    """
    from datetime import datetime, timezone
    from database.clickhouse import insert_durable
    target = target_digest(wanted)
    created = datetime.now(timezone.utc).replace(tzinfo=None)
    generation_id = f"{digest([cd, 'base', target, revision])[:16]}-{_now_us()}"
    reader = _Reader(client)
    require_one_source_kind(reader, cd)
    write_generation(client, cd, generation_id, "base", target, revision, "building", 0, created)
    reasons = selection_reasons(reader, cd, wanted, installed)
    # A source with a valid base disposition gets the row `terminal`, so the run does not
    # select it again. Its reasons stay in the row.
    terminal = valid_dispositions(reader, cd, "base", target) if reasons else set()
    rows = [[cd, generation_id, h, kind, sorted(found), "terminal" if (h, kind) in terminal else "pending", _now_us()]
            for (h, kind), found in sorted(reasons.items())]
    for start in range(0, len(rows), SELECTION_INSERT_ROWS):
        insert_durable(client, "automatic_ocr_selection", rows[start:start + SELECTION_INSERT_ROWS],
                       column_names=["collection_dataset", "generation_id", "hash", "source_kind", "reasons",
                                     "state", "revision"])
    write_generation(client, cd, generation_id, "base", target, revision, "complete", len(rows), created)
    counts = {}
    for found in reasons.values():
        for reason in found:
            counts[reason] = counts.get(reason, 0) + 1
    log.info("[updates] OCR selection %s of %s: %d rows, %d bytes read, reasons %s",
             generation_id, cd, len(rows), reader.read_bytes, json.dumps(counts, sort_keys=True))
    return dict(generation_id=generation_id, rows=len(rows), read_bytes=reader.read_bytes, reasons=counts)


def select_generation(client, cd: str, wanted: dict, revision: str) -> dict:
    """The complete base generation of the target and input revision. It is built when none exists.

    Returns `{generation_id, built, ...}`.
    """
    existing = complete_generation(client, cd, "base", target_digest(wanted), revision)
    if existing:
        return dict(generation_id=existing, built=False)
    installed = installed_models(capability_view())
    return dict(build_generation(client, cd, wanted, revision, installed), built=True)


def pending_sql() -> str:
    """The `pending` rows of one generation (`g`), as a subquery with one column `hash`."""
    return ("SELECT hash FROM automatic_ocr_selection FINAL WHERE collection_dataset = {cd:String} "
            "AND generation_id = {g:String} AND state = 'pending'")


def set_selection_state(client, cd: str, generation_id: str, h: str, source_kind: str, state: str) -> None:
    """Replace the state of one selection row. A missing row stays missing."""
    from database.clickhouse import insert_durable
    rows = client.query("SELECT reasons, revision FROM automatic_ocr_selection FINAL "
        "WHERE collection_dataset = {cd:String} AND generation_id = {g:String} AND hash = {h:String} "
        "AND source_kind = {k:String}", parameters={"cd": cd, "g": generation_id, "h": h, "k": source_kind}).result_rows
    if not rows:
        return
    reasons, revision = rows[0]
    insert_durable(client, "automatic_ocr_selection", [[cd, generation_id, h, source_kind, list(reasons), state,
                                                        max(_now_us(), int(revision) + 1)]],
                   column_names=["collection_dataset", "generation_id", "hash", "source_kind", "reasons", "state",
                                 "revision"])


def repair_applied_rows(client, cd: str, generation_id: str) -> int:
    """Mark `applied` the pending rows whose plan, claimed by a run of this generation, is applied.

    A crash between the apply command and the row update leaves such a row.
    """
    rows = client.query(
        "SELECT hash, source_kind FROM automatic_ocr_selection FINAL "
        "WHERE collection_dataset = {cd:String} AND generation_id = {g:String} AND state = 'pending' "
        "AND (hash, source_kind) IN (SELECT file_hash, splitByChar('/', fingerprint)[4] "
        "FROM processing_output_receipts WHERE collection_dataset = {cd:String} AND output_kind = 'automatic_ocr' "
        "AND stage = 'planned' AND endsWith(fingerprint, concat('/', {g:String})) "
        "AND (file_hash, output_identity) IN (SELECT hash, plan_digest FROM automatic_ocr_plans FINAL "
        "WHERE collection_dataset = {cd:String} AND state = 'applied'))",
        parameters={"cd": cd, "g": generation_id}).result_rows
    for h, kind in rows:
        set_selection_state(client, cd, generation_id, h, kind, "applied")
    return len(rows)


def unrepaired_marks(client, cd: str, generation_id: str) -> list:
    """The hashes with an open repair mark that the generation selected, written before the generation.

    A mark written while the step runs is not in this count. It changes the input revision,
    so the coordinator counts the next `ocr` run. A file with a `terminal` or `dropped` row
    is left out.
    """
    return [row[0] for row in client.query(
        "SELECT DISTINCT hash FROM ocr_repair_marks FINAL WHERE collection_dataset = {cd:String} AND state = 'open' "
        "AND revision < (SELECT min(revision) FROM automatic_ocr_selection_generations "
        "WHERE collection_dataset = {cd:String} AND generation_id = {g:String}) "
        "AND (hash, source_kind) IN (SELECT hash, source_kind "
        "FROM automatic_ocr_selection FINAL WHERE collection_dataset = {cd:String} AND generation_id = {g:String} "
        "AND state NOT IN ('terminal', 'dropped')) ORDER BY hash",
        parameters={"cd": cd, "g": generation_id}).result_rows]


def retained_text_files(client, cd: str, generation_id: str) -> list:
    """The hashes with an `applied` row of the generation whose applied plan keeps earlier text on a page."""
    return [row[0] for row in client.query(
        "SELECT DISTINCT hash FROM automatic_ocr_plans FINAL WHERE collection_dataset = {cd:String} AND state = 'applied' "
        "AND hash IN (SELECT hash FROM automatic_ocr_selection FINAL WHERE collection_dataset = {cd:String} "
        "AND generation_id = {g:String} AND state = 'applied') "
        "AND arrayExists(page -> JSONLength(page, 'retained') > 0, JSONExtractArrayRaw(plan_json, 'pages')) "
        "ORDER BY hash", parameters={"cd": cd, "g": generation_id}).result_rows]


def regex_retry_files(client, cd: str, generation_id: str) -> int:
    """The `pending` rows of the generation whose file has a pattern scan error.

    The text of such a file is above the request limit of the pattern scanner. Its OCR plan
    stays `published`, and the failed files step scans the text again and applies the plan
    (`verify_retried_automatic_ocr`).
    """
    return int(client.query(
        "SELECT count() FROM automatic_ocr_selection FINAL WHERE collection_dataset = {cd:String} "
        "AND generation_id = {g:String} AND state = 'pending' AND hash IN (SELECT hash FROM processing_errors FINAL "
        "WHERE collection_dataset = {cd:String} AND task_name = 'P4_ScanRegexEntities')",
        parameters={"cd": cd, "g": generation_id}).result_rows[0][0])


def settle_generation(client, cd: str, generation_id: str) -> tuple:
    """The settlement of the `ocr` step: `(settled, message)`.

    It first repairs rows of plans that were applied before their row update. The step
    settles when the generation has no `pending` row, no live file has more than one
    text label, result row or part set of one engine and source kind, and no selected file
    keeps an open repair mark that was written before the generation (`unrepaired_marks`). A
    file with a `terminal` row keeps its earlier entries and is reported apart. The message
    counts the pending files that wait for a pattern scan retry (`regex_retry_files`) apart from
    the other pending files. It counts the terminal errors and the retained exceptions separately: the terminal files
    that keep more than one entry, and the applied files that keep earlier text
    (`retained_text_files`).
    """
    repair_applied_rows(client, cd, generation_id)
    states = dict(client.query("SELECT state, count() FROM automatic_ocr_selection FINAL "
        "WHERE collection_dataset = {cd:String} AND generation_id = {g:String} GROUP BY state",
        parameters={"cd": cd, "g": generation_id}).result_rows)
    terminal = {row[0] for row in client.query("SELECT hash FROM automatic_ocr_selection FINAL "
        "WHERE collection_dataset = {cd:String} AND generation_id = {g:String} AND state = 'terminal'",
        parameters={"cd": cd, "g": generation_id}).result_rows}
    duplicates = duplicate_hashes(_Reader(client), cd)
    retained = sorted(h for h in duplicates if h in terminal)
    remaining = sorted(h for h in duplicates if h not in terminal)
    pending = int(states.get("pending", 0))
    scan_wait = regex_retry_files(client, cd, generation_id) if pending else 0
    marked = unrepaired_marks(client, cd, generation_id)
    kept = retained_text_files(client, cd, generation_id)
    message = (f"{pending - scan_wait} files wait for automatic OCR. {scan_wait} files have published OCR text "
               f"that waits for the failed files step to scan it for patterns again. {len(remaining)} files have more than one OCR "
               f"entry of one engine. {len(marked)} files have a searchable PDF that still needs a repair. "
               f"{len(retained)} files with a terminal error keep their earlier entries. "
               f"{len(terminal)} files have a terminal error. "
               f"{len(kept)} files keep earlier text on pages that cannot be read again.")
    if remaining or marked:
        message += f" For example {', '.join((remaining + marked)[:5])}."
    return pending == 0 and not remaining and not marked, message


def selection_rows(client, params, hashes=None):
    """The `(hash, source_kind, reasons)` rows of the complete selection generation of a scoped run.

    Without `hashes`, at most 32 `pending` rows after the cursor `(after, after_kind)`.
    With `hashes`, the rows of those hashes in any state, for an activity retry.
    A generation that is not `complete` raises.
    """
    selection = params.selection
    state = client.query("SELECT argMax(state, revision) FROM automatic_ocr_selection_generations "
        "WHERE collection_dataset = {cd:String} AND generation_id = {g:String}",
        parameters={"cd": params.collection_dataset, "g": selection["generation_id"]}).result_rows
    if not state or state[0][0] != "complete":
        raise RuntimeError("The automatic OCR selection generation is not complete")
    values = {"cd": params.collection_dataset, "g": selection["generation_id"]}
    if hashes is not None:
        return client.query("SELECT hash, source_kind, reasons FROM automatic_ocr_selection FINAL "
            "WHERE collection_dataset = {cd:String} AND generation_id = {g:String} AND hash IN {hashes:Array(String)} "
            "ORDER BY hash, source_kind", parameters=values | {"hashes": list(hashes)}).result_rows
    return client.query("SELECT hash, source_kind, reasons FROM automatic_ocr_selection FINAL "
        "WHERE collection_dataset = {cd:String} AND generation_id = {g:String} AND state = 'pending' "
        "AND (hash, source_kind) > ({after:String}, {kind:String}) ORDER BY hash, source_kind LIMIT 32",
        parameters=values | {"after": params.after, "kind": params.after_kind}).result_rows


def selection_descriptors(client, params, rows):
    """Source descriptors of selection rows. `kind` is the selection source kind, `reasons` its reasons."""
    result = []
    for h, kind, *rest in rows:
        size, path = client.query("SELECT any(blob_size_bytes), any(s3_path) FROM blobs "
            "WHERE collection_dataset = {cd:String} AND blob_hash = {h:String}",
            parameters={"cd": params.collection_dataset, "h": h}).result_rows[0]
        result.append(dict(item_hash=h, file_size_bytes=int(size), s3_url=path, kind=kind,
                           routes=["image"] if kind == "image" else [],
                           source_kind="original" if kind == "image" else kind,
                           reasons=sorted(rest[0]) if rest else []))
    return result


def mark_selection(client, params, h, source_kind, state):
    """Replace the state of one selection row of a scoped run. A missing row stays missing."""
    set_selection_state(client, params.collection_dataset, params.selection["generation_id"], h, source_kind, state)


# ---- terminal errors -----------------------------------------------------------------------
#
# A terminal cause belongs to the file, so another attempt with the same inputs gives the same
# result. These causes are terminal: a page that `pdftoppm` does not render and that has no
# earlier text, a PDF whose page counts differ (`PdfPageMismatch`), the reasons of
# `OcrRecoveryUnresolved`, and a typed file cause of an OCR service (`ocr_client.FILE_CAUSES`):
# `rejected_undecodable`, and `rejected_too_large` with the limit of the service. Every other
# service answer, an untyped answer of an earlier service, a timeout, a connection error, an
# outage, a cancellation and a failure of publication, indexing or verification is not
# terminal, so it fails the operation.

RECOVERY_UNRESOLVED = "OcrRecoveryUnresolved"


def terminal_cause(exc: BaseException) -> dict | None:
    """`{cause, stage, page, attempt_plan_digest, size_limit}` of a terminal error, or None."""
    from temporalio.exceptions import ApplicationError
    from tasks.ocr_client import FILE_CAUSES, SERVICE_REJECTED
    from tasks.P3_parse_files.ocr_reconciliation import UNRESOLVED_REASONS
    from tasks.P3_parse_files.pdf_parts import PDF_PAGE_MISMATCH
    if not isinstance(exc, ApplicationError):
        return None
    details = list(exc.details or ())
    if exc.type == RECOVERY_UNRESOLVED and details and details[0] in UNRESOLVED_REASONS:
        reason = str(details[0])
        size_limit = str(details[3]) if len(details) > 3 else ""
        if reason == FILE_CAUSES["image_too_large"] and not size_limit:
            return None
        # A refused detection row is a typed cause of the detection service.
        return dict(cause=reason, stage="detect" if reason in FILE_CAUSES.values() else "recovery",
                    page=int(details[1]) if len(details) > 1 else 0,
                    attempt_plan_digest=str(details[2]) if len(details) > 2 else "", size_limit=size_limit)
    if exc.type == PDF_PAGE_MISMATCH:
        return dict(cause="pdf_page_mismatch", stage="prepare", page=0, attempt_plan_digest="", size_limit="")
    if exc.type == SERVICE_REJECTED and details and isinstance(details[0], dict):
        found = details[0]
        cause = FILE_CAUSES.get(found.get("cause"))
        if cause is None or (cause == FILE_CAUSES["image_too_large"] and not found.get("limit")):
            return None
        return dict(cause=cause, stage=str(found.get("stage") or "ocr"), page=int(found.get("page") or 0),
                    attempt_plan_digest=str(found.get("plan_digest") or ""), size_limit=str(found.get("limit") or ""))
    return None


def _applied_epoch_sql(filtered: bool) -> str:
    hashes = " AND file_hash IN {hashes:Array(String)}" if filtered else ""
    return ("SELECT file_hash AS hash, max(receipt_version) AS epoch FROM processing_output_receipts FINAL "
            "WHERE collection_dataset = {cd:String} AND output_kind = 'automatic_ocr' AND stage = 'published'"
            + hashes + " AND (file_hash, output_identity) IN (SELECT hash, plan_digest FROM automatic_ocr_plans FINAL "
            "WHERE collection_dataset = {cd:String} AND state = 'applied') GROUP BY file_hash")


def applied_epochs(client, cd: str, hashes: list) -> dict:
    """The publication epoch of the newest applied plan of each hash. A hash without one is absent.

    A publication that is not verified does not change the value, so a retry that stops
    before its verification keeps the disposition of the earlier attempt.
    """
    return {h: int(epoch) for h, epoch in client.query(
        _applied_epoch_sql(True), parameters={"cd": cd, "hashes": list(hashes)}).result_rows}


def generation_target(client, cd: str, generation_id: str) -> str:
    rows = client.query("SELECT argMax(target_digest, revision) FROM automatic_ocr_selection_generations "
        "WHERE collection_dataset = {cd:String} AND generation_id = {g:String}",
        parameters={"cd": cd, "g": generation_id}).result_rows
    return rows[0][0] if rows else ""


def valid_dispositions_sql() -> str:
    """The `(hash, source_kind)` with a valid disposition of the mode `m` and the target `t`.

    A disposition is valid while the newest applied publication epoch of the file equals the
    epoch that its attempt observed. A file without an applied plan has the epoch 0. A
    disposition with a `size_limit` is valid while the limit is in `limits` (the current limits)
    or its engine is not in `known` (the engines that report their limits).
    """
    return ("SELECT d.hash, d.source_kind FROM (SELECT DISTINCT hash, source_kind, observed_publication_epoch "
            "FROM automatic_ocr_dispositions FINAL WHERE collection_dataset = {cd:String} AND mode = {m:String} "
            "AND target_digest = {t:String} AND (size_limit = '' OR has({limits:Array(String)}, size_limit) "
            "OR NOT has({known:Array(String)}, splitByChar('/', size_limit)[1]))) AS d "
            f"LEFT JOIN ({_applied_epoch_sql(False)}) AS a ON a.hash = d.hash "
            "WHERE d.observed_publication_epoch = a.epoch")


def valid_dispositions(reader, cd: str, mode: str, target: str, limits: dict | None = None) -> set:
    """See `valid_dispositions_sql`. `limits` defaults to `service_limits()`."""
    from tasks.automatic_ocr import service_limits
    limits = service_limits() if limits is None else limits
    return {(h, kind) for h, kind in reader.rows(valid_dispositions_sql(), {
        "cd": cd, "m": mode, "t": target, "limits": sorted(value for found in limits.values() for value in found),
        "known": sorted(limits)})}


def record_terminal(params, scope, file, kind: str, exc: BaseException, found: dict, observed: int) -> dict:
    """Store a terminal outcome: the disposition, a file error and the selection row `terminal`.

    The error row has a stable identity for the operation, the generation and the source, so
    an activity retry writes the same row. Returns the contract 2 entry with the outcome `terminal`.
    """
    from database.clickhouse import get_collection_client, insert_durable
    from tasks.P2_execute_plan.activities import RecordProcessingErrorsParams, record_processing_errors
    from tasks.P3_parse_files.parse_common import error_identity, format_temporal_exception_chain
    from tasks.P3_parse_files.automatic_ocr import source_state
    cd, h, generation = params.collection_dataset, file.item_hash, params.selection["generation_id"]
    try:
        attempt = activity.info().attempt
    except RuntimeError:
        attempt = 1
    with get_collection_client(params.collectionname) as client:
        try:
            revision = source_state(client, cd, h, kind, file)[2]
        except Exception:  # noqa: BLE001 -- a source without prepared parts has no revision
            revision = ""
        insert_durable(client, "automatic_ocr_dispositions", [[cd, h, kind, params.selection["mode"],
            generation_target(client, cd, generation), revision, found["attempt_plan_digest"], int(observed),
            params.op_id, found["cause"], found["stage"], int(found["page"]), int(attempt), _now_us(),
            found.get("size_limit", "")]],
            column_names=["collection_dataset", "hash", "source_kind", "mode", "target_digest", "source_revision",
                          "attempt_plan_digest", "observed_publication_epoch", "op_id", "cause", "stage", "page",
                          "attempts", "revision", "size_limit"])
        # The function body, without the heartbeat wrapper of the activity that runs this code.
        getattr(record_processing_errors, "__wrapped__", record_processing_errors)(RecordProcessingErrorsParams(params.collectionname, [dict(
            collection_dataset=cd, hash=h, task_name="run_automatic_ocr_files",
            error_logs=format_temporal_exception_chain(exc), op_id=params.op_id,
            error_identity=error_identity(f"{params.op_id}/terminal/{generation}/{kind}", "run_automatic_ocr_files",
                                          cd, h))]))
        mark_selection(client, params, h, kind, "terminal")
    log.warning("[updates] automatic OCR of %s ends with the terminal cause %s (stage %s, page %s)",
                h, found["cause"], found["stage"], found["page"])
    return dict(outcome="terminal", digest=found["attempt_plan_digest"], epoch=int(observed))


def base_changed(exc: BaseException) -> bool:
    """Whether the error or one of its causes is `AdvancedBaseChanged`.

    The base of an advanced source changed after its selection. The publication command
    raises the error in its own activity, so `send_command` receives it as the cause of a
    `WorkflowFailureError` and an `ActivityError`.
    """
    from temporalio.exceptions import ApplicationError
    from tasks.P3_parse_files.automatic_ocr import ADVANCED_BASE_CHANGED
    seen = set()
    current = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ApplicationError) and current.type == ADVANCED_BASE_CHANGED:
            return True
        current = getattr(current, "cause", None) or current.__cause__
    return False


def superseded(params, h: str, kind: str, exc: BaseException) -> dict:
    """The outcome `superseded` of an advanced source whose base changed, with the selection row `superseded`.

    The base change writes a base publication record, so the next count of the
    `advanced_ocr` step selects the source again against its new base.
    """
    from database.clickhouse import get_collection_client
    with get_collection_client(params.collectionname) as client:
        mark_selection(client, params, h, kind, "superseded")
    log.info("[updates] advanced OCR of %s waits for the next count: %s", h, exc)
    return dict(outcome="superseded", digest="", epoch=0)


#: The mode of the original attempt of a retry. Only the `ocr` step (`base`) writes the
#: errors that the failed files step retries now.
RETRY_ORIGIN_MODE = "base"


def build_retry_generation(client, cd: str, op_id: str, hashes: list) -> dict:
    """Write the `retry` generation of one failed files operation for the live OCR sources of `hashes`.

    The generation id depends on the dataset and the operation, so an activity retry finds
    the complete generation and writes nothing. Returns `{generation_id, rows}`, or
    `{rows: 0}` when no hash is a live OCR source.
    """
    from datetime import datetime, timezone
    from database.clickhouse import insert_durable
    from temporalio.exceptions import ApplicationError
    generation_id = f"{digest([cd, 'retry', op_id])[:16]}-retry"
    rows = client.query("SELECT argMax(state, revision), argMax(rows, revision) FROM automatic_ocr_selection_generations "
        "WHERE collection_dataset = {cd:String} AND generation_id = {g:String}",
        parameters={"cd": cd, "g": generation_id}).result_rows
    if rows and rows[0][0] == "complete":
        return dict(generation_id=generation_id, rows=int(rows[0][1]), origin_mode=RETRY_ORIGIN_MODE)
    wanted = target()
    if "waits_for" in wanted:
        raise ApplicationError(f"The OCR retry waits for the first capability observation of "
                               f"{', '.join(wanted['waits_for'])}", type="OcrCapabilityUnknown")
    # One query parameter holds about 1,795 hashes after URL encoding.
    sources = sorted({(h, kind) for start in range(0, len(hashes), 1000)
                      for h, kind in client.query(f"SELECT hash, {SOURCE_KIND_SQL} FROM ({OCR_SOURCES_SQL}) "
                          "WHERE hash IN {h:Array(String)}",
                          parameters={"cd": cd, "h": hashes[start:start + 1000]}).result_rows})
    if not sources:
        return dict(rows=0)
    target_value = target_digest(wanted)
    created = datetime.now(timezone.utc).replace(tzinfo=None)
    write_generation(client, cd, generation_id, "retry", target_value, op_id, "building", 0, created)
    values = [[cd, generation_id, h, kind, ["retry"], "pending", _now_us()] for h, kind in sources]
    for start in range(0, len(values), SELECTION_INSERT_ROWS):
        insert_durable(client, "automatic_ocr_selection", values[start:start + SELECTION_INSERT_ROWS],
                       column_names=["collection_dataset", "generation_id", "hash", "source_kind", "reasons",
                                     "state", "revision"])
    write_generation(client, cd, generation_id, "retry", target_value, op_id, "complete", len(values), created)
    log.info("[updates] OCR retry selection %s of %s: %d rows", generation_id, cd, len(values))
    return dict(generation_id=generation_id, rows=len(values), origin_mode=RETRY_ORIGIN_MODE)


@activity.defn
@with_heartbeat
def select_automatic_ocr_retry(params: dict) -> dict:
    """The `retry` generation of the automatic OCR errors that a failed files operation selected.

    `params` holds `op_id`, `collectionname` and `collection_dataset`. The hashes are the
    files of the `selected` error events of the operation whose stage is `ocr_plan`.
    """
    from database.clickhouse import get_collection_client
    from database.operation_ledger import pairs_with_event
    from tasks.P_admin.rerun_selection import is_automatic_ocr
    cd = params["collection_dataset"]
    hashes = sorted({h for h, task_name in pairs_with_event(params["collectionname"], params["op_id"], cd, "selected")
                     if h and is_automatic_ocr(task_name)})
    if not hashes:
        return dict(rows=0)
    with get_collection_client(params["collectionname"]) as client:
        return build_retry_generation(client, cd, params["op_id"], hashes)


@activity.defn
@with_heartbeat
def list_automatic_ocr_files(params: AutomaticOcrScope) -> list[dict]:
    """Read at most 32 source descriptors after the supplied content hash.

    With a `selection` it reads the `pending` rows of that complete generation after the
    cursor `(after, after_kind)`, and each descriptor holds the selection source kind as
    `kind`.
    """
    from database.clickhouse import get_collection_client
    if params.selection:
        with get_collection_client(params.collectionname) as client:
            return selection_descriptors(client, params, selection_rows(client, params))
    wanted = target()
    if "waits_for" in wanted:
        return []
    with get_collection_client(params.collectionname) as client:
        rows = client.query(
            "SELECT blob_hash, any(blob_size_bytes), any(s3_path) FROM blobs "
            "WHERE collection_dataset = {cd:String} AND blob_hash > {after:String} "
            f"AND blob_hash IN ({hash_sql()}) GROUP BY blob_hash ORDER BY blob_hash LIMIT 32",
            parameters={"cd": params.collection_dataset, "after": params.after, **wanted}).result_rows
        result = []
        for h, size, path in rows:
            image = client.query("SELECT count() FROM image WHERE collection_dataset = {cd:String} AND image_hash = {h:String}",
                                 parameters={"cd": params.collection_dataset, "h": h}).result_rows[0][0]
            preview = client.query("SELECT count() FROM pdf_previews WHERE collection_dataset = {cd:String} AND hash = {h:String}",
                                   parameters={"cd": params.collection_dataset, "h": h}).result_rows[0][0]
            result.append(dict(item_hash=h, file_size_bytes=int(size), s3_url=path,
                               routes=["image"] if image else [], source_kind="preview" if preview else "original"))
        return result


@activity.defn
@with_remote_outage_retry
@with_heartbeat
def run_automatic_ocr_files(params: AutomaticOcrScope) -> dict:
    """Download a bounded source page into one private activity directory.

    An engine that does not answer raises `RemoteOutage`, and the wrapper waits for it
    within its outage budget. The workflow schedules the activity with unlimited Temporal
    attempts behind `AUTOMATIC_OCR_OUTAGE_PATCH`.

    It returns `{hash: plan digest}`. With `contract = 2` it returns
    `{hash: {source_kind: {outcome, digest, epoch}}}`, one entry for each source, and a
    source whose applied publication matches the current inputs gets the outcome `reused`.
    An advanced source whose base changed after its selection gets the outcome `superseded`.
    With a `selection`, the hashes name rows of the selection generation, and a `reused`
    source sets its row `reused`.
    """
    from tasks.P2_execute_plan.activities import write_blob_files
    from tasks.P3_parse_files.automatic_ocr import execute_file
    from tasks.P3_parse_files.batch_runner import BatchFile, StageBatchParams
    from tasks.P3_parse_files.pdf_parts import prepare_pdf
    files = list_automatic_ocr_files(params) if params.hashes is None else []
    # Hashes pin the descriptor page across activity retries.
    if params.hashes is not None and params.selection:
        from database.clickhouse import get_collection_client
        with get_collection_client(params.collectionname) as client:
            files = selection_descriptors(client, params, selection_rows(client, params, params.hashes))
    elif params.hashes is not None:
        from database.clickhouse import get_collection_client
        with get_collection_client(params.collectionname) as client:
            files = []
            for h in params.hashes:
                row = client.query("SELECT any(blob_size_bytes), any(s3_path) FROM blobs WHERE collection_dataset = {cd:String} AND blob_hash = {h:String}",
                    parameters={"cd": params.collection_dataset, "h": h}).result_rows[0]
                image = client.query("SELECT count() FROM image WHERE collection_dataset = {cd:String} AND image_hash = {h:String}",
                    parameters={"cd": params.collection_dataset, "h": h}).result_rows[0][0]
                preview = client.query("SELECT count() FROM pdf_previews WHERE collection_dataset = {cd:String} AND hash = {h:String}",
                    parameters={"cd": params.collection_dataset, "h": h}).result_rows[0][0]
                files.append(dict(item_hash=h, file_size_bytes=int(row[0]), s3_url=row[1], routes=["image"] if image else [], source_kind="preview" if preview else "original"))
    from tasks import ocr_phases
    completed = {}
    from tasks.P3_parse_files.pdf_parts import BatchLive
    live = BatchLive(params.collection_dataset, [item["item_hash"] for item in files])
    if params.selection and files:
        # A deleted file of a scoped run ends as `dropped`, without a result entry.
        from database.clickhouse import get_collection_client
        with get_collection_client(params.collectionname) as client:
            kept = [item for item in files if live.has(client, item["item_hash"])]
            for item in files:
                if item not in kept:
                    mark_selection(client, params, item["item_hash"], item["kind"], "dropped")
        files = kept
        if not files:
            return completed
    with tempfile.TemporaryDirectory(prefix="hoover4-automatic-ocr-") as folder:
        for item in files:
            item["path"] = os.path.join(folder, item["item_hash"])
        # One download for the files of the activity: one line, with scope=group for more than one file.
        with ocr_phases.phase(params.op_id, files[0]["item_hash"] if len(files) == 1 else "", "download",
                              scope=ocr_phases.group_scope(len(files)), files=len(files),
                              bytes=sum(item["file_size_bytes"] for item in files)):
            write_blob_files(params.collectionname, params.collection_dataset, files, context=params.op_id)
        for item in files:
            file = BatchFile(item_hash=item["item_hash"], file_path=item["path"], file_size_bytes=item["file_size_bytes"],
                             routes=item["routes"], source_kind=item["source_kind"])
            scope = StageBatchParams(params.collectionname, params.collection_dataset, "", [file], params.op_id)
            if file.routes:
                with ocr_phases.phase(params.op_id, file.item_hash, "prepare"):
                    from tasks.P3_parse_files.image_preview import make_image_preview, ImagePreviewParams
                    from tasks.P3_parse_files.batch_runner import try_budget_seconds
                    make_image_preview(ImagePreviewParams(params.collectionname, params.collection_dataset, file.item_hash,
                        file.file_path, [], ["image"], try_budget_seconds("make_image_preview_batch", file.file_size_bytes)))
            selection = dict(params.selection, reasons=item.get("reasons") or []) if params.selection else None
            kind = item.get("kind") or ("image" if file.routes else file.source_kind)
            terminal = params.contract == 2 and params.terminal and bool(params.selection)
            if terminal:
                from database.clickhouse import get_collection_client
                with get_collection_client(params.collectionname) as client:
                    observed = applied_epochs(client, params.collection_dataset, [file.item_hash]).get(file.item_hash, 0)
            try:
                if not file.routes:
                    with ocr_phases.phase(params.op_id, file.item_hash, "prepare"):
                        prepare_pdf(scope, file, compact=True, automatic=True, live=live)
                result = execute_file(scope, file, selection, params.contract, live=live)
            except Exception as exc:  # noqa: BLE001 -- only a terminal cause or a changed base is returned
                found = terminal_cause(exc) if terminal else None
                if found is None and params.contract == 2 and params.selection and base_changed(exc):
                    result = superseded(params, file.item_hash, kind, exc)
                elif found is None:
                    raise
                else:
                    result = record_terminal(params, scope, file, kind, exc, found, observed)
            if params.contract == 2:
                completed.setdefault(file.item_hash, {})[kind] = result
                if params.selection and result["outcome"] == "reused":
                    from database.clickhouse import get_collection_client
                    with get_collection_client(params.collectionname) as client:
                        mark_selection(client, params, file.item_hash, kind, "reused")
            else:
                completed[file.item_hash] = result
    return completed


@activity.defn
@with_heartbeat
def verify_automatic_ocr_files(params: AutomaticOcrScope) -> None:
    """Verify durable dependencies and pin the exact completed automatic plan.

    With a `selection`, the apply command names the scoped claim, and the selection row of
    the file becomes `applied` after the apply command.
    """
    from database.clickhouse import get_collection_client
    from tasks.P3_parse_files.automatic_ocr import (write_plan, read_outputs, publication_rows,
        verify_text_publication, verify_artifacts, plan_sources)
    from tasks.P_admin.updates.table_receipts import TableReceiptParams, verify_stages
    from tasks.ocr_targets import _index_states
    from tasks.text_sources import ocr_extracted_by, pdf_ocr_extracted_by
    from tasks.P_admin.updates.table_receipts import verify_vector_index
    from tasks import ocr_phases
    hashes = params.hashes or []
    # One line for the files that the activity verifies, with scope=group for more than one file.
    with ocr_phases.phase(params.op_id, hashes[0] if len(hashes) == 1 else "", "verify",
                          scope=ocr_phases.group_scope(len(hashes)), files=len(hashes)), \
            get_collection_client(params.collectionname) as client:
        for h in hashes:
            rows = client.query("SELECT plan_json, state, has_ocr_output FROM automatic_ocr_plans "
                "WHERE collection_dataset = {cd:String} AND hash = {h:String} AND plan_digest = {p:String} "
                "ORDER BY revision DESC LIMIT 1",
                parameters={"cd": params.collection_dataset, "h": h, "p": params.plans.get(h, "")}).result_rows
            if not rows or rows[0][1] not in ("published", "applied"):
                raise RuntimeError("Automatic OCR publication changed or has no complete replacement")
            plan = json.loads(rows[0][0])
            if params.plans.get(h) != plan["plan_digest"]:
                raise RuntimeError("Automatic OCR publication changed during dependent processing")
            if len(plan["pages"]) != plan["expected_pages"]:
                raise RuntimeError("Automatic OCR plan has incomplete page coverage")
            from tasks.P3_parse_files.automatic_ocr import require_current_claim
            publication_epoch = require_current_claim(client, plan)
            state = _index_states(client, params.collection_dataset, [h])[h]
            if state.segments and (not state.indexed or any(state.receipts.get(key) != version for key, version in state.segments.items())):
                raise RuntimeError("Automatic OCR has incomplete exact page indexing")
            from tasks.P6_index_data.location_refresh import load_indexed_ids
            shards = client.query("SELECT shard_name FROM index_state FINAL WHERE collection_dataset = {cd:String} "
                "AND file_hash = {h:String}", parameters={"cd": params.collection_dataset, "h": h}).result_rows
            if not shards:
                raise RuntimeError("Automatic OCR has no stored document index publication")
            from database.manticore import shard_table_from_name, table_has_column
            if not table_has_column(shard_table_from_name(shards[0][0]), "has_ocr_output"):
                raise RuntimeError("Automatic OCR requires the current search schema before settlement")
            indexed = load_indexed_ids(params.collectionname, params.collection_dataset, {h: shards[0][0]})
            if any(values.get(h) == frozenset({-1}) for values in indexed):
                raise RuntimeError("Automatic OCR has incomplete indexed page coverage or attributes")
            extractor = ocr_extracted_by if plan["source_kind"] == "image" else pdf_ocr_extracted_by
            sources = plan_sources(plan)
            output = read_outputs(client, plan)
            bodies = {}
            for item in output.values():
                bodies.setdefault(extractor(item["engine"], item["languages"]), []).extend(item["pages"])
            bodies = publication_rows(client, params.collection_dataset, h, plan["source_kind"], bodies)
            verify_text_publication(client, params, h, bodies)
            verify_artifacts(params.collectionname, output.values())
            if not params.separated:
                verify_vector_index(client, TableReceiptParams(params.collectionname, params.collection_dataset, params.op_id, [h]))
            stages = (["regex", "index_text"] if params.separated
                      else ["entities", "regex", "embed", "index_text", "index_vectors"])
            for source in sources:
                verify_stages(client, TableReceiptParams(params.collectionname, params.collection_dataset,
                    params.op_id, [h], stages, text_source=source))
            from tasks.P3_parse_files.table_generations import GenerationCommand, send_command
            from tasks.P3_parse_files.automatic_ocr import claim_field, claim_identity
            claim = claim_identity(params.op_id, params.selection, plan["source_kind"]) if params.selection else None
            send_command(GenerationCommand(params.collectionname, h, "apply_ocr_plan", owner_op=params.op_id,
                manifest=json.dumps(dict(dataset=params.collection_dataset, plan_digest=plan["plan_digest"], publication_epoch=publication_epoch,
                                         **claim_field(claim))).encode()))
            if params.selection:
                mark_selection(client, params, h, plan["source_kind"], "applied")


@activity.defn
@with_heartbeat
def verify_retried_automatic_ocr(params: dict) -> dict:
    """Apply the published automatic OCR plans of the files that a failed files operation retried.

    `params` holds `op_id`, `collectionname` and `collection_dataset`. The files are those of
    the `selected` error events of the operation. A file whose newest plan is `published` was
    not verified, for example because its text was above the pattern scanner request limit.
    For each such file, `verify_automatic_ocr_files` runs with the owner operation and the
    claim of the plan. It applies the plan and marks the selection row of the claim `applied`.
    A file that fails the verification keeps its published plan and is counted in
    `ocr_unverified`.
    """
    from database.clickhouse import get_collection_client
    from database.operation_ledger import pairs_with_event
    from temporalio.exceptions import ApplicationError
    from tasks.P3_parse_files.automatic_ocr import claim_identity
    from tasks.P_admin.failed_file_retry import chunked
    cn, cd = params["collectionname"], params["collection_dataset"]
    hashes = sorted({h for h, _task in pairs_with_event(cn, params["op_id"], cd, "selected") if h})
    published = []
    with get_collection_client(cn) as client:
        for values in chunked(hashes):
            published += [row for row in client.query(
                "SELECT hash, argMax(plan_digest, revision), argMax(state, revision), argMax(plan_json, revision) "
                "FROM automatic_ocr_plans FINAL WHERE collection_dataset = {cd:String} AND hash IN {hashes:Array(String)} "
                "GROUP BY hash ORDER BY hash", parameters={"cd": cd, "hashes": values}).result_rows
                if row[2] == "published"]
    applied = unverified = 0
    for h, plan_digest, _state, plan_json in published:
        activity.heartbeat(h)
        plan = json.loads(plan_json)
        owner, claim, selection = plan.get("owner_op", ""), plan.get("claim") or "", None
        if claim:
            parts = claim.split("/")
            selection = dict(generation_id=parts[-1], mode=parts[2], origin_mode="") if len(parts) == 5 else None
            if selection is None or claim_identity(owner, selection, plan["source_kind"]) != claim:
                log.warning("[updates] automatic OCR plan of %s has an unknown claim %s", h, claim)
                unverified += 1
                continue
        scope = AutomaticOcrScope(cn, cd, owner, hashes=[h], plans={h: plan_digest}, separated=True,
                                  selection=selection)
        try:
            verify_automatic_ocr_files(scope)
        except (RuntimeError, ApplicationError) as exc:
            log.warning("[updates] automatic OCR plan of %s stays published: %s", h, exc)
            unverified += 1
        else:
            applied += 1
    return dict(ocr_applied=applied, ocr_unverified=unverified)


@activity.defn
@with_heartbeat
def verify_ingested_automatic_ocr(params: AutomaticOcrScope) -> None:
    """Apply only the exact automatic publications prepared by this ingestion operation.

    A plan of 1,000 files can need more than one attempt. A retry skips the files whose
    prepared plan an earlier attempt applied, so each attempt continues the work.
    """
    from database.clickhouse import get_collection_client
    with get_collection_client(params.collectionname) as client:
        rows = client.query("SELECT file_hash, argMax(output_identity, receipt_version) FROM processing_output_receipts "
            "WHERE collection_dataset = {cd:String} AND file_hash IN {hashes:Array(String)} AND output_kind = 'automatic_ocr' "
            "AND fingerprint = {op:String} AND stage = 'prepared' GROUP BY file_hash",
            parameters={"cd": params.collection_dataset, "hashes": params.hashes or [], "op": params.op_id}).result_rows
        applied = set(client.query(
            "SELECT hash, plan_digest FROM automatic_ocr_plans FINAL WHERE collection_dataset = {cd:String} "
            "AND hash IN {hashes:Array(String)} AND state = 'applied'",
            parameters={"cd": params.collection_dataset, "hashes": [h for h, _ in rows]}).result_rows) if rows else set()
    pending = [(h, plan) for h, plan in rows if (h, plan) not in applied]
    params.hashes = [h for h, _ in pending]
    params.plans = dict(pending)
    verify_automatic_ocr_files(params)
