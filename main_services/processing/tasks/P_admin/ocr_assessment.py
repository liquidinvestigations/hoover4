"""Count the historical OCR recovery work of a collection without changing anything.

`main.py assess-ocr-recovery` calls `assess`. The command reads ClickHouse rows, object
metadata and, when asked, a bounded number of saved raster PDFs in a temporary folder. It
gives the evidence of each file to `tasks.ocr_recovery.classify_file`, the classifier that
the OCR processing update uses, and adds up the decisions.

The command writes no row, object, schema, operation or capability cache, and it sends no
OCR or detection request. `ReadOnlyClient` refuses each statement that is not a `SELECT`,
and `ReadOnlyObjects` gives only `stat_object` and a download into the temporary folder.

The command accepts two contracts.

* `upgrade` (the default) does not accept an applied automatic plan only because its
  marker matches. A page stays current when its applied pass is the pass the planner
  chooses now for the same detection and source revision. This is the workload after a
  stage version change.
* `current` accepts an applied plan whose policy and capability identity equal the current
  ones, as the `ocr` update step does now.

Historical schemas: the command reads `system.columns` first. A missing table gives no
evidence of its kind. A missing column takes the default of the migration that added it.
"""

import json
import logging
import os
import tempfile
from collections import Counter, defaultdict
from dataclasses import replace

from tasks import ocr_recovery as recovery

log = logging.getLogger(__name__)

#: The tables that the command reads, with the columns that later migrations added and
#: the value that an earlier row has for each.
COLUMN_DEFAULTS = {
    "ocr_detection": {"model": "''", "cause": "''", "size_limit": "''"},
    "pdf_ocr_parts": {"text_layer": "toUInt8(1)", "waived_pages": "CAST([], 'Array(UInt32)')"},
    "pdf_ocr_results": {"source_kind": "'original'", "form": "'raster'", "part_count": "toUInt16(1)",
                        "text_complete": "toUInt8(0)"},
    "pdf_metadata": {"defect": "NULL"},
}
TABLES = ("vfs_files", "blobs", "image", "pdf_metadata", "pdf_previews", "pdf_parts", "ocr_page_needs",
          "ocr_detection", "processing_errors", "raw_ocr_results", "pdf_ocr_results", "pdf_ocr_parts",
          "automatic_ocr_plans", "automatic_ocr_output", "text_content", "ocr_repair_marks")
DETECTION_ERROR_TASK = "detect_ocr_text"
#: Plan states whose output was published by a plan that is still current.
CURRENT_PLAN_STATES = ("published", "applied")


class ReadOnlyClient:
    """A ClickHouse client that runs only `SELECT` statements."""

    def __init__(self, client):
        self._client = client

    def query(self, sql: str, parameters: dict | None = None):
        body = sql.lstrip()
        if body.startswith("/*"):
            body = body.split("*/", 1)[1].lstrip()
        if not body.upper().startswith(("SELECT", "WITH")):
            raise PermissionError("The OCR assessment runs only SELECT statements")
        return self._client.query(sql, parameters=parameters or {})


class ReadOnlyObjects:
    """Object metadata reads and downloads into one temporary folder."""

    def __init__(self, objects, folder: str):
        self._objects = objects
        self._folder = os.path.realpath(folder)

    def stat_object(self, bucket: str, key: str):
        return self._objects.stat_object(bucket, key)

    def fget_object(self, bucket: str, key: str, path: str):
        if not os.path.realpath(path).startswith(self._folder + os.sep):
            raise PermissionError("The OCR assessment downloads only into its temporary folder")
        return self._objects.fget_object(bucket, key, path)


class Schema:
    """The tables and columns of one collection database."""

    def __init__(self, client):
        self.columns = defaultdict(set)
        for table, name in client.query(
                "/* schema */ SELECT table, name FROM system.columns WHERE database = currentDatabase() "
                "AND table IN {tables:Array(String)}", {"tables": list(TABLES)}).result_rows:
            self.columns[table].add(name)

    def has(self, table: str) -> bool:
        return table in self.columns

    def column(self, table: str, name: str) -> str:
        """The column, or its earlier default under the same name."""
        if name in self.columns.get(table, ()):
            return name
        return f"{COLUMN_DEFAULTS[table][name]} AS {name}"

    def report(self) -> dict:
        return {table: ("present" if self.has(table) else "missing") if not COLUMN_DEFAULTS.get(table) else
                ("missing" if not self.has(table) else
                 sorted(name for name in COLUMN_DEFAULTS[table] if name not in self.columns[table]) or "present")
                for table in TABLES}


def _rows(client, sql, parameters):
    return client.query(sql, parameters).result_rows


def list_datasets(client, schema: Schema) -> list[str]:
    if not schema.has("vfs_files"):
        return []
    return [row[0] for row in _rows(client, "/* datasets */ SELECT DISTINCT collection_dataset FROM vfs_files "
                                    "ORDER BY collection_dataset", {})]


def list_files(client, schema: Schema, cd: str, after: str, limit: int) -> list[tuple]:
    """Live images, PDFs and Office previews after `after`, as `(hash, source_kind, bytes)`."""
    if not schema.has("vfs_files"):
        return []
    sources = []
    if schema.has("image"):
        sources.append("hash IN (SELECT image_hash FROM image WHERE collection_dataset = {cd:String})")
    if schema.has("pdf_metadata"):
        defect = "" if "defect" not in schema.columns["pdf_metadata"] else " AND ifNull(defect, '') = ''"
        sources.append(f"hash IN (SELECT hash FROM pdf_metadata WHERE collection_dataset = {{cd:String}}{defect})")
    if schema.has("pdf_previews"):
        sources.append("hash IN (SELECT hash FROM pdf_previews WHERE collection_dataset = {cd:String})")
    if not sources:
        return []
    hashes = [row[0] for row in _rows(client,
        "/* files */ SELECT DISTINCT hash FROM vfs_files FINAL WHERE collection_dataset = {cd:String} "
        f"AND is_deleted = 0 AND hash > {{after:String}} AND ({' OR '.join(sources)}) ORDER BY hash LIMIT {{n:UInt32}}",
        {"cd": cd, "after": after, "n": limit})]
    if not hashes:
        return []
    p = {"cd": cd, "h": hashes}
    images = {row[0] for row in _rows(client, "/* images */ SELECT DISTINCT image_hash FROM image "
              "WHERE collection_dataset = {cd:String} AND image_hash IN {h:Array(String)}", p)} if schema.has("image") else set()
    previews = {row[0] for row in _rows(client, "/* previews */ SELECT DISTINCT hash FROM pdf_previews "
                "WHERE collection_dataset = {cd:String} AND hash IN {h:Array(String)}", p)} if schema.has("pdf_previews") else set()
    sizes = dict(_rows(client, "/* sizes */ SELECT blob_hash, any(blob_size_bytes) FROM blobs "
                 "WHERE collection_dataset = {cd:String} AND blob_hash IN {h:Array(String)} GROUP BY blob_hash", p)) \
        if schema.has("blobs") else {}
    return [(h, "image" if h in images else "preview" if h in previews else "original", int(sizes.get(h) or 0))
            for h in hashes]


def _owned(cd: str, file_hash: str, key: str) -> bool:
    return key.startswith("derived/") and f"/{cd}/{file_hash}/" in key


def _artifact(bucket, cd, h, key, first, last, size, text_layer=0, marked="", waived=()) -> recovery.Artifact:
    state = recovery.ARTIFACT_UNCHECKED if _owned(cd, h, key) else recovery.ARTIFACT_WRONG_OWNER
    return recovery.Artifact(bucket, key, int(first), int(last), int(size or 0), state, int(text_layer or 0),
                             marked, tuple(sorted(int(page) for page in waived)))


def part_problem(part: dict, source_last: int) -> str:
    """The reason that the stored page arrays of one searchable part are not one text for each of its pages.

    `source_last` is the last page of the current source, or 0 when it is not known.
    """
    numbers = [int(number) for number in part["page_numbers"]]
    if len(numbers) != len(part["page_texts"]):
        return "page_arrays_unequal"
    if len(set(numbers)) != len(numbers):
        return "duplicate_page_identity"
    if any(not part["first_page"] <= number <= part["last_page"] for number in numbers):
        return "page_outside_part"
    if source_last and part["last_page"] > source_last:
        return "part_outside_source"
    return ""


class Batch:
    """The stored evidence of one page of files, read with one query for each table."""

    def __init__(self, client, schema: Schema, collectionname: str, cd: str, files: list[tuple]):
        from database.s3 import collection_bucket
        from tasks.P3_parse_files.ocr_detection import OCR_DETECTION_VERSION
        from tasks.text_sources import PDF_SEGMENTATION_VERSION
        self.cd, self.files = cd, files
        self.bucket = collection_bucket(collectionname)
        self.detector_version = OCR_DETECTION_VERSION
        hashes = [h for h, _, _ in files]
        p = {"cd": cd, "h": hashes}
        has = schema.has
        self.needs = {(h, k): (int(c), list(pages)) for h, k, c, pages in _rows(client,
            "/* needs */ SELECT hash, source_kind, page_count, ocr_pages FROM ocr_page_needs FINAL "
            "WHERE collection_dataset = {cd:String} AND hash IN {h:Array(String)}", p)} if has("ocr_page_needs") else {}
        self.parts = defaultdict(list)
        if has("pdf_parts"):
            for h, k, index, first, last, path, size in _rows(client,
                    "/* parts */ SELECT hash, source_kind, part_index, first_page, last_page, s3_path, size_bytes "
                    "FROM pdf_parts FINAL WHERE collection_dataset = {cd:String} AND hash IN {h:Array(String)} "
                    "AND segmentation = {s:UInt16} ORDER BY hash, source_kind, part_index", {**p, "s": PDF_SEGMENTATION_VERSION}):
                self.parts[(h, k)].append(dict(part_index=int(index), first_page=int(first), last_page=int(last),
                                               s3_path=path, size_bytes=int(size)))
        self.detection = defaultdict(dict)
        if has("ocr_detection"):
            for h, k, page, version, text, script, language, model, boxes, cause, size_limit in _rows(client,
                    "/* detection */ SELECT hash, source_kind, page_id, detector_version, has_text, script, language, "
                    f"{schema.column('ocr_detection', 'model')}, box_count, {schema.column('ocr_detection', 'cause')}, "
                    f"{schema.column('ocr_detection', 'size_limit')} FROM ocr_detection FINAL "
                    "WHERE collection_dataset = {cd:String} AND hash IN {h:Array(String)}", p):
                self.detection[(h, k)][int(page)] = (int(version), bool(text), script, language, model, int(boxes),
                                                     cause, size_limit)
        self.detection_errors = {row[0] for row in _rows(client,
            "/* errors */ SELECT DISTINCT hash FROM processing_errors FINAL WHERE collection_dataset = {cd:String} "
            "AND hash IN {h:Array(String)} AND task_name = {t:String}", {**p, "t": DETECTION_ERROR_TASK})} \
            if has("processing_errors") else set()
        #: The size of the earlier OCR output that this batch loaded: raw results, stored
        #: part texts and staged automatic outputs.
        self.payload_count, self.payload_bytes = 0, 0
        self.raw = defaultdict(list)
        if has("raw_ocr_results"):
            for h, engine, languages, payload in _rows(client,
                    "/* raw */ SELECT image_hash, engine, languages, raw_json FROM raw_ocr_results FINAL "
                    "WHERE collection_dataset = {cd:String} AND image_hash IN {h:Array(String)}", p):
                self.raw[h].append((engine, languages, payload))
                self._count_payload(payload)
        self.results = defaultdict(list)
        if has("pdf_ocr_results"):
            c = schema.column
            for h, engine, languages, latest in _rows(client,
                    "/* results */ SELECT pdf_hash, engine, languages, argMax(tuple(blob_key, size_bytes, page_count, "
                    f"source_kind, form, part_count, text_complete, is_deleted, toUnixTimestamp64Micro(updated_at)), "
                    "updated_at) FROM (SELECT pdf_hash, engine, "
                    f"languages, blob_key, size_bytes, page_count, {c('pdf_ocr_results', 'source_kind')}, "
                    f"{c('pdf_ocr_results', 'form')}, {c('pdf_ocr_results', 'part_count')}, "
                    f"{c('pdf_ocr_results', 'text_complete')}, is_deleted, updated_at FROM pdf_ocr_results "
                    "WHERE collection_dataset = {cd:String} AND pdf_hash IN {h:Array(String)}) "
                    "GROUP BY pdf_hash, engine, languages", p):
                self.results[h].append(dict(engine=engine, languages=languages, **dict(zip(
                    ("blob_key", "size_bytes", "page_count", "source_kind", "form", "part_count", "text_complete",
                     "is_deleted", "written_us"), latest))))
        self.ocr_parts = defaultdict(list)
        if has("pdf_ocr_parts"):
            layer = schema.column("pdf_ocr_parts", "text_layer")
            for h, k, engine, languages, segmentation, index, latest in _rows(client,
                    "/* ocr_parts */ SELECT hash, source_kind, engine, languages, segmentation, part_index, "
                    "argMax(tuple(first_page, last_page, blob_key, size_bytes, page_numbers, page_texts, borrows_source, "
                    "text_layer, is_deleted, waived_pages, toUnixTimestamp64Micro(updated_at)), updated_at) FROM ("
                    "SELECT hash, source_kind, engine, languages, segmentation, "
                    f"part_index, first_page, last_page, blob_key, size_bytes, page_numbers, page_texts, borrows_source, "
                    f"{layer}, is_deleted, {schema.column('pdf_ocr_parts', 'waived_pages')}, updated_at "
                    "FROM pdf_ocr_parts WHERE collection_dataset = {cd:String} "
                    "AND hash IN {h:Array(String)}) GROUP BY hash, source_kind, engine, languages, segmentation, part_index", p):
                self._count_payload(*latest[5])
                self.ocr_parts[h].append(dict(source_kind=k, engine=engine, languages=languages,
                    segmentation=int(segmentation), part_index=int(index), **dict(zip(
                        ("first_page", "last_page", "blob_key", "size_bytes", "page_numbers", "page_texts",
                         "borrows_source", "text_layer", "is_deleted", "waived_pages", "written_us"), latest))))
        #: The open repair marks of each file (`ocr_repair_marks.COLUMNS`).
        self.marks = defaultdict(list)
        if has("ocr_repair_marks"):
            from tasks.ocr_repair_marks import COLUMNS
            for row in _rows(client,
                    "/* marks */ SELECT " + ", ".join(COLUMNS[:-2]) + " FROM ocr_repair_marks FINAL "
                    "WHERE collection_dataset = {cd:String} AND hash IN {h:Array(String)} AND state = 'open'", p):
                mark = dict(zip(COLUMNS[:-2], row))
                self.marks[mark["hash"]].append(mark)
        #: The `updated_at` in microseconds of each Office preview.
        self.previews = dict(_rows(client,
            "/* preview_times */ SELECT hash, toUnixTimestamp64Micro(max(updated_at)) FROM pdf_previews "
            "WHERE collection_dataset = {cd:String} AND hash IN {h:Array(String)} GROUP BY hash", p)) \
            if has("pdf_previews") else {}
        self.plans = defaultdict(list)
        if has("automatic_ocr_plans"):
            for h, plan_digest, state, policy, capability, revision, plan_json, order in _rows(client,
                    "/* plans */ SELECT hash, plan_digest, state, policy_version, capability_digest, source_revision, "
                    "plan_json, revision FROM automatic_ocr_plans FINAL WHERE collection_dataset = {cd:String} "
                    "AND hash IN {h:Array(String)}", p):
                self.plans[h].append(dict(plan_digest=plan_digest, state=state, policy_version=int(policy),
                                          capability_digest=capability, source_revision=revision,
                                          plan=json.loads(plan_json), revision=int(order)))
        self.outputs = defaultdict(list)
        if has("automatic_ocr_output"):
            for h, plan_digest, output_id, payload in _rows(client,
                    "/* outputs */ SELECT hash, plan_digest, output_id, payload FROM automatic_ocr_output FINAL "
                    "WHERE collection_dataset = {cd:String} AND hash IN {h:Array(String)} "
                    "AND output_id != 'publication-metadata'", p):
                self._count_payload(payload)
                self.outputs[(h, plan_digest)].append((output_id, json.loads(payload)))
        self.published = defaultdict(set)
        if has("text_content"):
            for h, sources in _rows(client,
                    "/* published */ SELECT file_hash, groupUniqArray(extracted_by) FROM text_content "
                    "WHERE collection_dataset = {cd:String} AND file_hash IN {h:Array(String)} "
                    "AND (startsWith(extracted_by, 'ocr_') OR startsWith(extracted_by, 'pdfocr_')) GROUP BY file_hash", p):
                self.published[h] = set(sources)

    def _output_artifacts(self, h: str, source_kind: str, outputs: list) -> list:
        """The one artifact of each part of the automatic outputs of one pass.

        The rule of `artifact_rows` of publication: the assembled output of a part, else its
        recognition output. The order of the output identities does not change the result.
        """
        from tasks.P3_parse_files.automatic_ocr import artifact_rows, part_waivers
        result = []
        usable = [output for output in outputs if source_kind == "image" or output.get("part")]
        waivers = part_waivers(source_kind, usable)
        for value, part, _ in artifact_rows(source_kind, usable):
            if not value.get("blob_key"):
                continue
            layer = next((item["text_layer"] for item in self.ocr_parts.get(h, [])
                          if item["blob_key"] == value["blob_key"]), 0)
            result.append(self._artifact(h, value["blob_key"], part["first_page"], part["last_page"],
                                         value.get("size_bytes"), layer, waivers.get(int(part["part_index"]), ())))
        return result

    def _artifact(self, h, key, first, last, size, text_layer=0, waived=()) -> recovery.Artifact:
        """An artifact of the file, with the reason of an open repair mark of its object."""
        marked = next((mark["reason"] for mark in self.marks.get(h, []) if mark["blob_key"] == key), "")
        return _artifact(self.bucket, self.cd, h, key, first, last, size, text_layer, marked, waived)

    def _count_payload(self, *texts) -> None:
        self.payload_count += 1
        self.payload_bytes += sum(len((text or "").encode()) for text in texts)

    # ---- evidence -------------------------------------------------------------------------

    def current_plan(self, h):
        plans = [plan for plan in self.plans[h] if plan["state"] in CURRENT_PLAN_STATES]
        return max(plans, key=lambda plan: plan["revision"]) if plans else None

    def evidence(self, h: str, kind: str, raster_reader=None, payloads: dict | None = None,
                 read_retired: bool = True) -> tuple:
        """Return the file evidence and a description of each candidate for the report.

        When `payloads` is a dict, it receives `candidate_id -> dict(pages, words)` with the
        recovered page texts and the stored word boxes. Reconciliation publishes these values.
        With `read_retired` false, a retired saved raster PDF is not downloaded.
        """
        from tasks.P3_parse_files.pdf_parts import source_digest
        detection_kind = kind
        parts = self.parts.get((h, kind), [])
        if kind == "image":
            eligible, revision, ranges = (1,), h, ((1, 1),)
        else:
            need = self.needs.get((h, kind))
            if need is None or not parts:
                eligible, revision = None, ""
            else:
                eligible = tuple(need[1])
                revision = source_digest(parts, parts[-1]["last_page"], need[1])
            ranges = tuple((part["first_page"], part["last_page"]) for part in parts)
        detections, render_failed = [], []
        for page in (eligible or ()):
            stored = self.detection[(h, detection_kind)].get(page)
            if stored is None:
                state = recovery.DETECTION_FAILED if h in self.detection_errors else recovery.DETECTION_MISSING
                detections.append(recovery.Detection(page, state))
                continue
            version, text, script, language, model, boxes, cause, size_limit = stored
            if model == recovery.RENDER_FAILED and version == self.detector_version:
                # A stored page that did not render has no detection. Recovery reads it as a
                # render failure.
                detections.append(recovery.Detection(page, recovery.DETECTION_MISSING))
                render_failed.append(page)
                continue
            state = recovery.DETECTION_CURRENT if version == self.detector_version else recovery.DETECTION_OUTDATED
            detections.append(recovery.Detection(page, state, text, script or "", model or "", language or "und", version,
                                                 boxes, cause or "", size_limit or ""))
        current = self.current_plan(h)
        applied = None
        if current is not None:
            plan = current["plan"]
            applied = recovery.AppliedPlan(current["plan_digest"], current["state"], current["policy_version"],
                current["capability_digest"], current["source_revision"],
                {int(page["page_id"]): (page.get("detector_digest", ""), page.get("status", ""),
                                        tuple((item["engine"], item["languages"]) for item in page.get("passes", [])))
                 for page in plan.get("pages", [])})
        candidates, described = [], {}

        def add(candidate, texts=None, words=None, **extra):
            if payloads is not None:
                payloads[candidate.candidate_id] = dict(pages=dict(texts or {}), words=words)
            candidates.append(candidate)
            described[candidate.candidate_id] = dict(form=candidate.form, record=candidate.record,
                engine=candidate.engine, languages=candidate.languages, retired=candidate.retired,
                recovery=candidate.recovery, **extra)

        superseded_by_automatic = "superseded_by_automatic" if current is not None else ""
        image_artifacts = defaultdict(list)
        for row in self.results.get(h, []):
            if row["source_kind"] == "image" and row["blob_key"]:
                layer = next((part["text_layer"] for part in self.ocr_parts.get(h, [])
                              if part["blob_key"] == row["blob_key"]), 0)
                image_artifacts[(row["engine"], row["languages"])].append(
                    self._artifact(h, row["blob_key"], 1, 1, row["size_bytes"], layer))
        for engine, languages, payload in sorted(self.raw.get(h, [])) if kind == "image" else ():
            try:
                raw = json.loads(payload)
            except ValueError:
                raw = None
            problem = ""
            if not isinstance(raw, dict):
                problem, raw = "raw_json_unreadable", {}
            elif (raw.get("engine") or engine) != engine or (raw.get("languages") or languages) != languages:
                problem = "engine_identity_mismatch"
            add(recovery.make_candidate(form=recovery.FORM_RAW_IMAGE, record=f"raw_ocr_results|{engine}|{languages}",
                engine=engine, languages=languages, source_kind="image",
                pages=[] if problem else [recovery.PageText.of(1, raw.get("text") or "")],
                retired=superseded_by_automatic, word_boxes=isinstance(raw.get("words"), list) and bool(raw.get("words")),
                artifacts=tuple(image_artifacts.get((engine, languages), ())), recovery=problem),
                texts={} if problem else {1: raw.get("text") or ""},
                words=raw.get("words") if isinstance(raw.get("words"), list) else None)
        variants = defaultdict(list)
        for part in self.ocr_parts.get(h, []):
            variants[(part["source_kind"], part["engine"], part["languages"], part["segmentation"],
                      int(part["is_deleted"]))].append(part)
        part_identities = set()
        for (source_kind, engine, languages, segmentation, deleted), members in sorted(variants.items()):
            part_identities.add((source_kind, engine, languages))
            pages, artifacts, texts = {}, [], {}
            source = self.parts.get((h, source_kind), [])
            invalid = ""
            for part in sorted(members, key=lambda item: item["part_index"]):
                # Pages are paired with their texts only after the arrays are checked.
                invalid = invalid or part_problem(part, source[-1]["last_page"] if source else 0)
                if invalid:
                    continue
                for number, text in zip(part["page_numbers"], part["page_texts"]):
                    if int(number) in pages:
                        invalid = "duplicate_page_identity"
                    pages[int(number)] = recovery.PageText.of(int(number), text)
                    texts[int(number)] = text
                if part["blob_key"]:
                    artifacts.append(self._artifact(h, part["blob_key"], part["first_page"], part["last_page"],
                                                    part["size_bytes"], part["text_layer"], part.get("waived_pages") or ()))
            if source_kind == "image":
                continue
            retired = "tombstone" if deleted else self._preview_binding(h, source_kind, members)
            add(recovery.make_candidate(form=recovery.FORM_PDF_PARTS,
                record=f"pdf_ocr_parts|{segmentation}|{'tombstone' if deleted else 'live'}",
                engine=engine, languages=languages, source_kind=source_kind, pages=list(pages.values()),
                retired=retired, artifacts=tuple(artifacts), invalid=invalid), texts=texts)
        for row in self.results.get(h, []):
            if row["source_kind"] == "image" or row["form"] != "raster" and \
                    (row["source_kind"], row["engine"], row["languages"]) in part_identities:
                continue
            retired = "tombstone" if row["is_deleted"] else self._preview_binding(h, row["source_kind"], [row])
            artifact = self._artifact(h, row["blob_key"], 1, max(1, int(row["page_count"] or 1)),
                                      row["size_bytes"]) if row["blob_key"] else None
            if row["form"] == "raster":
                pages, problem, texts = [], "raster_not_read", None
                if artifact is not None and raster_reader is not None and (read_retired or not retired):
                    texts, problem = raster_reader(self.bucket, row["blob_key"], self.needs.get((h, row["source_kind"])))
                    pages = [recovery.PageText.of(index, text) for index, text in enumerate(texts or [], 1)]
                    if texts is not None and artifact is not None:
                        artifact = replace(artifact, last_page=max(1, len(texts)), state=recovery.ARTIFACT_PRESENT)
                elif artifact is None:
                    problem = "raster_without_object"
                add(recovery.make_candidate(form=recovery.FORM_RASTER_PDF, record="pdf_ocr_results|raster",
                    engine=row["engine"], languages=row["languages"], source_kind=row["source_kind"], pages=pages,
                    retired=retired, artifacts=(artifact,) if artifact else (), recovery=problem),
                    texts={index: text for index, text in enumerate(texts or [], 1)} if not problem else {})
            else:
                add(recovery.make_candidate(form=recovery.FORM_OVERLAY_PDF, record="pdf_ocr_results|overlay",
                    engine=row["engine"], languages=row["languages"], source_kind=row["source_kind"],
                    retired=retired, artifacts=(artifact,) if artifact else (), recovery="overlay_without_page_text"))
        for plan in self.plans.get(h, []):
            if plan["state"] in CURRENT_PLAN_STATES:
                retired = "" if current is not None and plan["plan_digest"] == current["plan_digest"] else "superseded"
            else:
                retired = "superseded" if plan["state"] == "superseded" else ""
            by_identity = defaultdict(lambda: dict(pages={}, outputs=[], words=False, texts={}, boxes=None, invalid=""))
            for _, output in sorted(self.outputs.get((h, plan["plan_digest"]), []), key=lambda item: item[0]):
                if "engine" not in output or "languages" not in output:
                    continue
                entry = by_identity[(output["engine"], output["languages"])]
                entry["outputs"].append(output)
                for number, text in output.get("pages") or []:
                    if int(number) in entry["pages"]:
                        entry["invalid"] = "duplicate_page_identity"
                    entry["pages"][int(number)] = recovery.PageText.of(int(number), text)
                    entry["texts"][int(number)] = text
                if output.get("raw_json"):
                    try:
                        boxes = json.loads(output["raw_json"]).get("words")
                        entry["words"] = isinstance(boxes, list)
                        entry["boxes"] = boxes if isinstance(boxes, list) else None
                    except (ValueError, AttributeError):
                        pass
            source_kind = plan["plan"].get("source_kind", kind)
            for (engine, languages), entry in sorted(by_identity.items()):
                entry["artifacts"] = self._output_artifacts(h, source_kind, entry["outputs"])
                add(recovery.make_candidate(form=recovery.FORM_AUTOMATIC,
                    record=f"automatic_ocr_output|{plan['plan_digest']}", engine=engine,
                    languages=languages, source_kind=source_kind, pages=list(entry["pages"].values()),
                    retired=retired, word_boxes=entry["words"], artifacts=tuple(entry["artifacts"]),
                    plan_digest=plan["plan_digest"], invalid=entry["invalid"]), texts=entry["texts"], words=entry["boxes"], plan_state=plan["state"])
        ancestry = self._ancestry(h)
        if ancestry:
            candidates = [replace(item, ancestry=tuple(sorted(
                ancestry[(item.engine, item.languages, page.page_id, page.digest)] for page in item.pages
                if (item.engine, item.languages, page.page_id, page.digest) in ancestry))) for item in candidates]
        relabelled = self._relabelled(h)
        if relabelled:
            candidates = [replace(item, relabelled=tuple(sorted(
                (page.page_id, relabelled[(item.engine, item.languages, page.page_id, page.digest)]) for page in item.pages
                if (item.engine, item.languages, page.page_id, page.digest) in relabelled))) for item in candidates]
        evidence = recovery.FileEvidence(self.cd, h, kind, revision, eligible, tuple(detections), tuple(candidates),
                                         applied, tuple(sorted(self.published.get(h, ()))), ranges,
                                         render_failed=tuple(render_failed), marks=tuple(mark for mark in self.marks.get(h, [])
                                                     if mark["source_kind"] == kind))
        return evidence, described

    def _preview_binding(self, h: str, source_kind: str, rows: list) -> str:
        """`source_unverified` for earlier preview output written before the current preview, else empty.

        A preview is written once. Output of an earlier preview of the same file cannot be bound
        to the pages of the current one.
        """
        if source_kind != "preview":
            return ""
        written = self.previews.get(h)
        if written is None or any(int(row.get("written_us") or 0) < int(written) for row in rows):
            return "source_unverified"
        return ""

    def _ancestry(self, h: str) -> dict:
        """The first origin of retained text, by `(engine, languages, page_id, text_digest)` of the published page.

        It reads the `retained` entries of the stored plans of the file, so a part candidate
        and an automatic output candidate with the same published text keep the same origin.
        """
        found = {}
        for plan in self.plans.get(h, []):
            for page in plan["plan"].get("pages", []):
                for entry in page.get("retained", []):
                    origin = entry.get("retained") or {}
                    if origin:
                        found[(entry["engine"], entry["languages"], int(page["page_id"]), origin["text_digest"])] = (
                            int(page["page_id"]), origin["engine"], origin["languages"], origin["candidate_id"],
                            origin["text_digest"])
        return found


    def _relabelled(self, h: str) -> dict:
        """The original language set of adopted text stored under another set, by `(engine, languages, page_id, text_digest)`.

        Recovery policy 1 adopted a candidate under the detected language, so `eng+deu` text
        has `deu` output, parts and results. The `adopted` entries of the stored outputs keep
        `original_languages`. A chain of such adoptions resolves to the first set.
        """
        found = {}
        for plan in self.plans.get(h, []):
            for _, output in self.outputs.get((h, plan["plan_digest"]), []):
                if "engine" not in output or "languages" not in output:
                    continue
                texts = {int(number): text for number, text in output.get("pages") or []}
                for entry in output.get("adopted") or []:
                    original, page = entry.get("original_languages") or "", int(entry.get("page") or 0)
                    if not original or page not in texts or \
                            recovery.language_set(original) == recovery.language_set(output["languages"]):
                        continue
                    found[(output["engine"], output["languages"], page, recovery.text_digest(texts[page]))] = original
        for key in found:
            engine, _, page, text = key
            seen = {key}
            while (engine, found[key], page, text) in found and (engine, found[key], page, text) not in seen:
                seen.add((engine, found[key], page, text))
                found[key] = found[(engine, found[key], page, text)]
        return found


def stat_states(objects, artifacts, limit: int) -> tuple[dict, int]:
    """Object states by `(bucket, key)` for at most `limit` artifacts, and the unchecked count."""
    states, unchecked = {}, 0
    for artifact in artifacts:
        name = (artifact.bucket, artifact.key)
        if name in states or artifact.state != recovery.ARTIFACT_UNCHECKED:
            continue
        if len(states) >= limit:
            unchecked += 1
            continue
        try:
            stored = objects.stat_object(artifact.bucket, artifact.key)
        except Exception as exc:  # noqa: BLE001 -- the code names the missing object
            states[name] = (recovery.ARTIFACT_MISSING if getattr(exc, "code", "") in ("NoSuchKey", "NoSuchBucket")
                            else recovery.ARTIFACT_UNCHECKED)
            continue
        size = int(getattr(stored, "size", 0) or 0)
        states[name] = recovery.ARTIFACT_PRESENT if size > 0 and (not artifact.size_bytes or size == artifact.size_bytes) \
            else recovery.ARTIFACT_TRUNCATED
    return states, unchecked


def with_states(evidence, states: dict):
    def update(artifact):
        state = states.get((artifact.bucket, artifact.key))
        return replace(artifact, state=state) if state else artifact
    return replace(evidence, candidates=tuple(
        replace(item, artifacts=tuple(update(artifact) for artifact in item.artifacts)) for item in evidence.candidates))


def raster_reader_for(objects, folder: str, limit: int):
    """Read the page texts of at most `limit` saved raster PDFs. Return `(texts, problem)`.

    An absent object or bucket gives `raster_missing`. A fetched object that `qpdf` or `pdftotext`
    cannot read gives `raster_unreadable`. Every other store error raises, so an outage of the
    object store leaves the file pending and does not give a terminal reason.
    """
    used = [0]

    def read(bucket, key, need):
        from tasks.P3_parse_files.parse_pdf import _pdftotext_pages, _qpdf_show_npages
        if used[0] >= limit:
            return None, "raster_not_read"
        used[0] += 1
        path = os.path.join(folder, f"raster-{used[0]}.pdf")
        try:
            objects.fget_object(bucket, key, path)
        except Exception as exc:  # noqa: BLE001 -- a missing object is evidence. A store error raises.
            if getattr(exc, "code", "") not in ("NoSuchKey", "NoSuchBucket"):
                raise
            return None, "raster_missing"
        try:
            count = _qpdf_show_npages(path, key)
            texts = _pdftotext_pages(path)
        except Exception:  # noqa: BLE001 -- an unreadable saved PDF is evidence
            return None, "raster_unreadable"
        finally:
            os.remove(path)
        if len(texts) < count:
            texts = texts + [""] * (count - len(texts))
        if len(texts) != count or (need is not None and need[0] != count):
            return None, "raster_page_count_mismatch"
        return texts, ""
    return read


class Totals:
    """The aggregate report. Primary actions do not overlap. Work and evidence counts can."""

    def __init__(self, samples: int):
        self.samples_limit = samples
        self.files = Counter()
        self.file_bytes = Counter()
        self.file_reasons = Counter()
        self.pages = Counter()
        self.page_reasons = Counter()
        self.overlap = Counter()
        self.groups = Counter()
        self.candidates = Counter()
        self.rejected = Counter()
        self.missing = Counter()
        #: Pages whose matching earlier result is not adopted, by reason: a searchable page to repair
        #: with new OCR, or retained text of another identity.
        self.repairs = Counter()
        self.unknown = Counter()
        #: Pages with a retired compatible result, by source kind, form and engine.
        self.retired = Counter()
        self.samples = defaultdict(list)

    def add(self, decision, described: dict, size: int):
        self.files[decision.action] += 1
        self.file_bytes[decision.action] += size
        self.file_reasons[f"{decision.action}:{decision.reason}"] += 1
        if decision.reason == "source_not_prepared":
            self.unknown["files_without_page_identity"] += 1
            self.unknown["bytes_without_page_identity"] += size
        for candidate_id, problem in decision.rejected:
            self.rejected[problem] += 1
        for item in described.values():
            self.candidates["|".join([decision.source_kind, item["form"], item["engine"], item["languages"],
                                      item["retired"] or "live", item["recovery"] or "recoverable"])] += 1
        outside = Counter()
        for candidate_id, count in decision.outside_eligible.items():
            outside["retired" if described[candidate_id]["retired"] else "live"] += count
        for state, count in outside.items():
            self.overlap[f"files_with_{state}_history_outside_eligible_pages"] += 1
            self.overlap[f"{state}_history_pages_outside_eligible_pages"] += count
        for page in decision.pages:
            self.pages[page.action] += 1
            self.page_reasons[f"{page.action}:{page.reason}"] += 1
            for work in page.work:
                self.overlap["pages_" + work] += 1
            for missing in page.missing:
                self.missing[missing] += 1
            for _, reason in page.defective:
                self.repairs[reason] += 1
            if page.duplicates:
                self.overlap["pages_with_duplicate_candidates"] += 1
            if page.retired_compatible:
                self.overlap["pages_with_retired_compatible_history"] += 1
                for name in sorted({"|".join([described[cid]["form"], described[cid]["engine"]])
                                    for cid in page.retired_compatible}):
                    self.retired["|".join([decision.source_kind, name])] += 1
            if page.replaced:
                self.overlap["pages_replacing_historical_text"] += 1
            if len({item.engine for item in page.accepted}) > 1:
                self.overlap["pages_with_several_engines_accepted"] += 1
            if any(item.empty for item in page.accepted):
                self.overlap["pages_reusing_empty_text"] += 1
            if page.accepted:
                engine, form = page.accepted[0].engine, page.accepted[0].form
            elif page.planned:
                engine, form = page.planned[0]["engine"], "new"
            else:
                engine, form = "-", "-"
            self.groups["|".join([decision.source_kind, engine, form, page.detection, page.action])] += 1
            key = f"{page.action}:{page.reason}"
            if len(self.samples[key]) < self.samples_limit:
                self.samples[key].append(dict(
                    dataset=decision.collection_dataset, hash=decision.file_hash, source_kind=decision.source_kind,
                    page_id=page.page_id, detection=page.detection,
                    accepted=[dict(form=item.form, engine=item.engine, original=item.original_languages,
                                   canonical=item.canonical_languages, reason=item.reason, work=item.work,
                                   missing=item.missing) for item in page.accepted],
                    planned=page.planned, duplicates=len(page.duplicates), replaced=len(page.replaced),
                    retired_compatible=[dict(described.get(cid, {}), id=cid) for cid in page.retired_compatible[:3]]))

    def report(self) -> dict:
        def table(counter, keys):
            return [dict(zip(keys, name.split("|")), count=count) for name, count in sorted(counter.items())]
        return dict(
            files=dict(total=sum(self.files.values()), by_action=dict(sorted(self.files.items())),
                       bytes_by_action=dict(sorted(self.file_bytes.items())),
                       by_reason=dict(sorted(self.file_reasons.items()))),
            pages=dict(eligible=sum(self.pages.values()), by_action=dict(sorted(self.pages.items())),
                       by_reason=dict(sorted(self.page_reasons.items()))),
            overlapping=dict(sorted(self.overlap.items())),
            missing_evidence=dict(sorted(self.missing.items())),
            repairs=dict(sorted(self.repairs.items())),
            unknown=dict(sorted(self.unknown.items())),
            groups=table(self.groups, ("source_kind", "engine", "form", "detection", "action")),
            candidates=table(self.candidates, ("source_kind", "form", "engine", "languages", "retired", "recovery")),
            rejected=dict(sorted(self.rejected.items())),
            retired_compatible=table(self.retired, ("source_kind", "form", "engine")),
            samples={key: value for key, value in sorted(self.samples.items())})


def assess(collectionname: str, datasets: list[str] | None = None, *, after: str = "", page_size: int = 100,
           max_files: int | None = None, contract: str = "upgrade", capabilities: dict | None = None,
           check_objects: int = 0, read_raster: int = 0, samples: int = 5, client=None, objects=None) -> dict:
    """Classify the live OCR sources of a collection and return the aggregate report."""
    from tasks.automatic_ocr import ENGINES, UNKNOWN, POLICY_VERSION, capability_digest, observe_engine
    from tasks.ocr_pdf_client import service_configured
    if contract not in ("upgrade", "current"):
        raise ValueError("contract is upgrade or current")
    engine_states = {}
    if capabilities is None:
        # The models come from the health answer, or from the stored observation while the
        # engine does not answer, as for the planner. The command stores no observation.
        capabilities = {}
        for engine in ENGINES:
            found = observe_engine(engine, store=False)
            engine_states[engine] = found["state"]
            capabilities[engine] = found["models"]
            if found["state"] == UNKNOWN:
                capabilities[engine + "_unavailable"] = True
    requested = recovery.Contract(capabilities, capability_digest(capabilities) if contract == "current" else "",
                                  POLICY_VERSION, service_configured())
    if client is None:
        from database.clickhouse import get_collection_client
        with get_collection_client(collectionname) as pooled:
            report = assess(collectionname, datasets, after=after, page_size=page_size, max_files=max_files,
                            contract=contract, capabilities=capabilities, check_objects=check_objects,
                            read_raster=read_raster, samples=samples, client=pooled, objects=objects)
        report["capability_states"] = engine_states
        return report
    if objects is None and (check_objects or read_raster):
        from database.s3 import get_s3_client
        objects = get_s3_client()
    client = ReadOnlyClient(client)
    schema = Schema(client)
    totals = Totals(samples)
    scopes, examined, unchecked, complete = [], 0, 0, True
    with tempfile.TemporaryDirectory(prefix="hoover4-ocr-assessment-") as folder:
        guarded = ReadOnlyObjects(objects, folder) if objects is not None else None
        reader = raster_reader_for(guarded, folder, read_raster) if guarded is not None and read_raster else None
        checks_left = check_objects
        for cd in (datasets or list_datasets(client, schema)):
            cursor, files_in_scope = after, 0
            while True:
                limit = page_size if max_files is None else min(page_size, max_files - examined)
                if limit <= 0:
                    complete = False
                    break
                files = list_files(client, schema, cd, cursor, limit)
                if not files:
                    break
                batch = Batch(client, schema, collectionname, cd, files)
                for h, kind, size in files:
                    evidence, described = batch.evidence(h, kind, reader)
                    decision = recovery.classify_file(evidence, requested)
                    if guarded is not None and checks_left > 0:
                        accepted = {item.candidate_id for page in decision.pages for item in page.accepted}
                        artifacts = [artifact for candidate in evidence.candidates for artifact in candidate.artifacts
                                     if candidate.candidate_id in accepted
                                     or (evidence.applied and candidate.plan_digest == evidence.applied.plan_digest)]
                        states, skipped = stat_states(guarded, artifacts, checks_left)
                        checks_left -= len(states)
                        unchecked += skipped
                        if states:
                            evidence = with_states(evidence, states)
                            decision = recovery.classify_file(evidence, requested)
                            for candidate in evidence.candidates:
                                if evidence.applied and candidate.plan_digest == evidence.applied.plan_digest:
                                    for artifact in candidate.artifacts:
                                        totals.overlap["current_artifacts_" + artifact.state] += 1
                    totals.add(decision, described, size)
                examined += len(files)
                files_in_scope += len(files)
                cursor = files[-1][0]
                if len(files) < limit:
                    break
            scopes.append(dict(dataset=cd, files=files_in_scope, next_after=cursor if not complete else ""))
            if not complete:
                break
    report = dict(tool="assess-ocr-recovery", recovery_policy_version=recovery.RECOVERY_POLICY_VERSION,
                  contract=contract, ocr_policy_version=POLICY_VERSION, capabilities=capabilities,
                  capability_states=engine_states,
                  capability_digest=capability_digest(capabilities), searchable_pdf=requested.searchable_pdf,
                  collection=collectionname, schema=schema.report(), scopes=scopes, complete=complete,
                  files_examined=examined, object_checks=dict(limit=check_objects, unchecked=unchecked),
                  raster_reads=read_raster)
    report.update(totals.report())
    return report
