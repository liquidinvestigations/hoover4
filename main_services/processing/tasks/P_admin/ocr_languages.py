"""The `change_ocr_languages` apply job: settings, re-run, purge, in that order.

What an admin changes on the dataset page is one string per engine. What that means to
the pipeline is a **set of variants**: `extracted_by = ocr_tesseract_eng+ron` is a
different variant from `ocr_tesseract_eng`, with its own `text_content`, `entity_hit`,
`nlp_processed`, `text_chunks`, `text_chunk_vectors`, `pdf_ocr_results`, Manticore rows
and derived PDF. Adding a language creates a variant; removing one leaves an orphan.

The order below is not interchangeable:

1. **Write `dataset_settings` first.** `tasks/dataset_config.py` re-reads per activity
   with a 10 s cache, which is exactly what makes activities *already in flight* pick the
   change up. Writing later would race the re-run against its own configuration.
2. **Reopen plans, then re-run.** `ExecutePlans` skips plans in
   `processing_plan_finished`, so deleting the finished marker is what puts the work back
   in front of the pipeline. The plan is the unit of work and every stage is idempotent.
   Re-running one costs time, not correctness.
3. **Purge dropped variants after the re-run, never before.** A purge that runs first
   deletes rows the re-run has not replaced yet, and a crash in between leaves the
   dataset with neither the old variant nor the new one.
4. **ClickHouse, then Manticore, then Garage.** Manticore is disposable and rebuilt from
   ClickHouse, so it is deleted from rather than reconciled. Garage is last because it is
   the only store with no index of its own: `pdf_ocr_results` and `pdf_ocr_parts` are the
   only record that a derived PDF exists, so the rows must survive until the object is
   gone. Deleting the rows first orphans the object permanently. Several pairs and plans
   can name one object, so an object is removed only when no other row names it.

**One change at a time per dataset**, and it is the operations lock that refuses the
second: this runs as the `change_ocr_languages` operation, whose non-terminal row holds
the dataset. The disabled button is UI courtesy; two admins in two browsers are stopped
by the row.
"""

import json
import logging
from dataclasses import dataclass, field
from typing import Dict, List, Tuple

from temporalio import activity

from tasks.dataset_config import (
    KEY_EASYOCR_LANGUAGES,
    KEY_TESSERACT_LANGUAGES,
    invalidate,
)
from tasks.heartbeat import HeartbeatClock, with_heartbeat
from tasks.text_sources import (
    ENGINE_EASYOCR,
    ENGINE_TESSERACT,
    easyocr_language_groups,
    join_languages,
    ocr_extracted_by,
    split_languages,
)

log = logging.getLogger(__name__)

#: The operation kind this module implements. Registered in `database/operations.py`,
#: which is what makes the lock and the destructive flag agree across the CLI and the
#: admin page.
OPERATION_KIND = "change_ocr_languages"

#: Collection tables whose rows are keyed by `extracted_by` and therefore have to be
#: purged variant by variant. Named explicitly rather than discovered by column, because
#: this list is the contract: a table added later that carries `extracted_by` and is not
#: added here leaks rows on every language removal, silently.
EXTRACTED_BY_TABLES = (
    "text_content",
    "entity_hit",
    "nlp_processed",
    "regex_entity_hit",
    "regex_scanned",
    "signal_hit",
    "signal_scanned",
    "signal_cluster",
    "text_chunks",
    "text_chunk_vectors",
    "ocr_indexed_text",
)

#: Manticore shard tables carry `extracted_by` on the pages and vectors tables. `meta` is
#: per document and has no variant, so it is deliberately absent.
MANTICORE_VARIANT_SUFFIXES = ("_pages", "_vectors")


@dataclass
class ApplyOcrLanguagesParams:
    collectionname: str
    collection_dataset: str
    #: The operation this runs under. Its row is where the stages are reported and where
    #: the terminal state is written, so the workflow needs no state table of its own.
    op_id: str
    tesseract_languages: str
    easyocr_languages: str


@dataclass
class OcrLanguageDiff:
    """What the change means in variants, computed once and carried through the job."""

    changed_engines: List[str] = field(default_factory=list)
    added_variants: List[str] = field(default_factory=list)
    removed_variants: List[str] = field(default_factory=list)
    #: `(engine, languages)` pairs of the removed variants, for `pdf_ocr_results` and the
    #: derived objects, which are keyed by the pair rather than by the joined label.
    removed_pairs: List[List[str]] = field(default_factory=list)


@dataclass
class ReopenParams:
    collectionname: str
    collection_dataset: str
    engines: List[str]


@dataclass
class PurgeVariantsParams:
    collectionname: str
    collection_dataset: str
    variants: List[str]
    removed_pairs: List[List[str]]


@dataclass
class OcrStageParams:
    #: Carried even though the operations table is GLOBAL and this write needs no
    #: collection client. `collectionname` travels with `collection_dataset` through every
    #: params dataclass in this codebase, resolved once at the workflow entry point and
    #: never re-derived inside an activity -- `tests/unit/test_params_carry_collection.py`
    #: enforces it, because a half-done conversion is exactly the kind of thing that only
    #: shows up in the one activity that was missed.
    collectionname: str
    collection_dataset: str
    op_id: str
    stage: str
    #: A JSON object merged into the row's `detail` beside the stage name.
    detail: str = ""


def _variants_for(engine: str, languages: str) -> List[str]:
    """Every `extracted_by` one engine produces for one language string.

    Tesseract takes `eng+ron` in a single pass and produces one variant. EasyOCR cannot
    mix scripts, so it produces one variant per script group, which is why adding an
    EasyOCR language in a new script is a full extra pass plus a complete set of
    downstream rows, and adding a Tesseract one is nearly free. The admin form says so.
    """
    if engine == ENGINE_TESSERACT:
        joined = join_languages(split_languages(languages))
        return [ocr_extracted_by(engine, joined)] if joined else []
    if engine == ENGINE_EASYOCR:
        return [ocr_extracted_by(engine, group) for group in easyocr_language_groups(languages)]
    raise ValueError(f"unknown OCR engine {engine!r}")


def compute_diff(current: Dict[str, str], requested: Dict[str, str]) -> OcrLanguageDiff:
    """The variant-level difference between two language settings.

    Pure, and tested as such: this is where "add `ron`" becomes "one new variant, no
    removals" and where "swap `en` for `ru`" becomes "one added, one removed", and the
    removal is what the purge acts on, so getting it wrong either leaks rows forever or
    deletes a variant that is still in use.
    """
    diff = OcrLanguageDiff()
    for engine in (ENGINE_TESSERACT, ENGINE_EASYOCR):
        before = _variants_for(engine, current.get(engine, ""))
        after = _variants_for(engine, requested.get(engine, ""))
        if before == after:
            continue
        diff.changed_engines.append(engine)
        for variant in after:
            if variant not in before:
                diff.added_variants.append(variant)
        for variant in before:
            if variant not in after:
                diff.removed_variants.append(variant)
                # `ocr_<engine>_<languages>` -> `(engine, languages)`; the storage keys
                # for pdf_ocr_results and the derived objects are the pair.
                _, _, languages = variant.split("_", 2)
                diff.removed_pairs.append([engine, languages])
    return diff


def _report_stage(params: OcrStageParams) -> None:
    """Merge this stage, and whatever it counted, into the operation row's `detail`.

    Merged rather than written over: `detail` also carries the languages the operation
    was dispatched with, and the progress sampler's own counters. The row's *state* is
    not touched here -- the operation workflow owns it, and writing a terminal state
    from inside the child would release the lock while the child was still running.
    """
    from database.operations import merge_detail

    extra = {}
    if params.detail:
        try:
            loaded = json.loads(params.detail)
        except ValueError:
            loaded = {}
        if isinstance(loaded, dict):
            extra = loaded
    merge_detail(params.op_id, stage=params.stage, **extra)


@activity.defn
@with_heartbeat
def begin_ocr_language_job(params: ApplyOcrLanguagesParams) -> OcrLanguageDiff:
    """Write the settings, report the first stage, and return what changed.

    Settings first, see the module docstring. The diff is computed against what was
    stored *before* the write, so an operation dispatched twice with the same values
    reports no changed engines and the workflow finishes without touching the corpus.
    """
    from tasks.dataset_config import get_dataset_settings, set_dataset_setting

    before = get_dataset_settings(params.collection_dataset)
    current = {
        ENGINE_TESSERACT: before.get(KEY_TESSERACT_LANGUAGES, ""),
        ENGINE_EASYOCR: before.get(KEY_EASYOCR_LANGUAGES, ""),
    }
    requested = {
        ENGINE_TESSERACT: join_languages(split_languages(params.tesseract_languages)),
        ENGINE_EASYOCR: join_languages(split_languages(params.easyocr_languages)),
    }
    diff = compute_diff(current, requested)

    set_dataset_setting(params.collection_dataset, KEY_TESSERACT_LANGUAGES,
                        requested[ENGINE_TESSERACT])
    set_dataset_setting(params.collection_dataset, KEY_EASYOCR_LANGUAGES,
                        requested[ENGINE_EASYOCR])
    invalidate(params.collection_dataset)

    _report_stage(OcrStageParams(
        collectionname=params.collectionname,
        collection_dataset=params.collection_dataset,
        op_id=params.op_id,
        stage="settings written",
        detail=json.dumps({
            "tesseract": requested[ENGINE_TESSERACT],
            "easyocr": requested[ENGINE_EASYOCR],
            "added": diff.added_variants,
            "removed": diff.removed_variants,
        }),
    ))
    log.info("[P_admin] %s: changed %s, +%s -%s", params.collection_dataset,
             diff.changed_engines, diff.added_variants, diff.removed_variants)
    return diff


@activity.defn
@with_heartbeat
def report_ocr_language_progress(params: OcrStageParams) -> str:
    _report_stage(params)
    return params.stage


@activity.defn
@with_heartbeat
def reopen_plans_for_ocr_change(params: ReopenParams) -> int:
    """Delete the finished markers of every plan holding an OCR candidate.

    An OCR candidate is a document that already has an OCR result of any engine, or a
    PDF. That is deliberately the *union* rather than a per-engine set: an engine that
    has never run on this dataset has no rows to select on, and it is precisely the
    newly-enabled engine whose documents must be reopened.

    Coarse, like every retry in this system: the plan is a batch and re-running one costs
    time rather than correctness. `engines` is carried for the log line and for the early
    exit when nothing changed.
    """
    from database.clickhouse import get_collection_client

    if not params.engines:
        return 0

    with get_collection_client(params.collectionname) as client:
        from tasks.P_admin.ocr_rerun import _plan_items
        from tasks.ocr_targets import stored_routes
        candidates = sorted({h for _, items in _plan_items(client, params.collection_dataset) for h in items})
        routes = stored_routes(client, params.collection_dataset, candidates)
        hashes = [h for h, route in routes.items() if set(route.routes) & {"image", "pdf", "office_preview"}]

        if not hashes:
            log.info("[P_admin] %s has no OCR candidates, nothing to reopen",
                     params.collection_dataset)
            return 0

        plan_hashes = [row[0] for row in client.query(
            "SELECT DISTINCT plan_hash FROM processing_plan_hits FINAL "
            "WHERE collection_dataset = {cd:String} AND item_hash IN {hs:Array(String)}",
            parameters={"cd": params.collection_dataset, "hs": hashes},
        ).result_rows if row and row[0]]

        if not plan_hashes:
            return 0

        client.command(
            "ALTER TABLE processing_plan_finished DELETE "
            "WHERE collection_dataset = {cd:String} AND plan_hash IN {ph:Array(String)}",
            parameters={"cd": params.collection_dataset, "ph": plan_hashes},
        )

    log.info("[P_admin] %s: reopened %d plan(s) for %s",
             params.collection_dataset, len(plan_hashes), params.engines)
    return len(plan_hashes)


@activity.defn
@with_heartbeat
def purge_dropped_ocr_variants(params: PurgeVariantsParams) -> Dict[str, int]:
    """Delete every trace of the removed variants: ClickHouse, then Manticore.

    `pdf_ocr_results` and `pdf_ocr_parts` get tombstones, because the objects they name are
    still there. The result tombstone and the part tombstones of one file have the same
    `updated_at`, which identifies the retired generation. `delete_orphaned_derived_pdfs`
    reads the tombstones, removes the objects that nothing else names, and then deletes the
    rows of that generation. That is why the two steps are separate activities.
    """
    from database.clickhouse import get_collection_client
    from database.manticore import client_for_table, list_shard_tables

    from tasks.text_sources import pdf_ocr_extracted_by
    expanded = list(params.variants)
    for engine, languages in params.removed_pairs:
        for variant in (ocr_extracted_by(engine, languages), pdf_ocr_extracted_by(engine, languages)):
            if variant not in expanded:
                expanded.append(variant)
    params.variants = expanded
    if not params.variants:
        return {"clickhouse_tables": 0, "manticore_tables": 0, "pdf_rows": 0}

    heartbeat = HeartbeatClock()
    purged_tables = 0

    with get_collection_client(params.collectionname) as client:
        existing = {row[0] for row in client.query("SHOW TABLES").result_rows}
        for table in EXTRACTED_BY_TABLES:
            if table not in existing:
                continue
            heartbeat.beat(f"purge {table}")
            client.command(
                f"DELETE FROM `{table}` WHERE collection_dataset = {{cd:String}} "
                "AND extracted_by IN {vs:Array(String)}",
                parameters={"cd": params.collection_dataset, "vs": params.variants},
            )
            purged_tables += 1

        pdf_rows = 0
        if params.removed_pairs and "pdf_ocr_results" in existing:
            heartbeat.beat("tombstone pdf_ocr_results")
            for engine, languages in params.removed_pairs:
                values = {"cd": params.collection_dataset, "en": engine, "la": languages}
                # The tombstone keeps every column of the live row, so blob_key stays the
                # record of the object until the sweep removes the object.
                client.command(
                    "INSERT INTO pdf_ocr_results SELECT * REPLACE (1 AS is_deleted, "
                    "fromUnixTimestamp64Micro({t:Int64}) AS updated_at) FROM pdf_ocr_results FINAL "
                    "WHERE collection_dataset = {cd:String} AND engine = {en:String} "
                    "AND languages = {la:String} AND is_deleted = 0",
                    parameters=values | {"t": _retirement_time(client, values)},
                )
                tombstone_retired_parts(client, values, retired_results(client, values))
                pdf_rows += 1

    manticore_tables = 0
    tables = [t for t in list_shard_tables(params.collectionname)
              if t.endswith(MANTICORE_VARIANT_SUFFIXES)]
    if tables:
        # Manticore rows are keyed per (dataset, file, extracted_by, page), and the P6
        # writers only REPLACE. A reindex therefore never removes a dropped variant's
        # rows. Deleting them here is the only thing that does.
        placeholders = ", ".join(["%s"] * len(params.variants))
        for table in tables:
            with client_for_table(table) as cnx:
                cursor = cnx.cursor()
                heartbeat.beat(f"purge {table}")
                cursor.execute(
                    f"DELETE FROM {table} WHERE collection_dataset = %s "
                    f"AND extracted_by IN ({placeholders})",
                    (params.collection_dataset, *params.variants),
                )
                cnx.commit()
                manticore_tables += 1

    log.info("[P_admin] %s: purged %s from %d ClickHouse and %d Manticore tables",
             params.collection_dataset, params.variants, purged_tables, manticore_tables)
    return {
        "clickhouse_tables": purged_tables,
        "manticore_tables": manticore_tables,
        "pdf_rows": pdf_rows,
    }


#: Key prefixes of source copies. The sweep never removes an object under them, because
#: several variants and later plans read the same source copy.
SOURCE_PREFIXES = ("derived/pdf-parts/", "derived/pdf-preview/", "derived/automatic-ocr-source/")
#: Object keys that one `remove_retired_ocr_objects` command names. A file with more keys
#: sends several commands, so the size of a command does not depend on the parts of the file.
REMOVAL_KEYS = 200


def _retirement_time(client, values: dict) -> int:
    """A tombstone time in microseconds that is later than every row of the pair."""
    import time
    newest = 0
    for table in ("pdf_ocr_results", "pdf_ocr_parts"):
        rows = client.query(
            f"SELECT max(toUnixTimestamp64Micro(updated_at)) FROM {table} "
            "WHERE collection_dataset = {cd:String} AND engine = {en:String} AND languages = {la:String}",
            parameters=values).result_rows
        newest = max(newest, int(rows[0][0] or 0) if rows else 0)
    return max(time.time_ns() // 1000, newest + 1)


def retired_results(client, values: dict) -> Dict[str, tuple]:
    """`{pdf_hash: (blob_key, tombstone time)}` of the files whose newest result row of the pair is a tombstone.

    The newest row of each file is resolved first, and only then is its deletion state
    read. A file whose pair was published again after the tombstone has a live newest
    row and is not retired.
    """
    rows = client.query(
        "SELECT pdf_hash, latest.1, latest.3 FROM (SELECT pdf_hash, "
        "argMax((blob_key, is_deleted, toUnixTimestamp64Micro(updated_at)), updated_at) AS latest "
        "FROM pdf_ocr_results WHERE collection_dataset = {cd:String} AND engine = {en:String} "
        "AND languages = {la:String} GROUP BY pdf_hash) WHERE latest.2 = 1",
        parameters=values).result_rows
    return {pdf_hash: (key, int(retired_at)) for pdf_hash, key, retired_at in rows}


def _by_time(retired: Dict[str, tuple]) -> List[Tuple[int, List[str]]]:
    """`(tombstone time, hashes)` groups, with at most `HASHES_PER_PARAMETER` hashes in a group."""
    from database.clickhouse import in_slices
    groups: Dict[int, List[str]] = {}
    for pdf_hash, (_, retired_at) in sorted(retired.items()):
        groups.setdefault(retired_at, []).append(pdf_hash)
    return [(retired_at, part) for retired_at, hashes in sorted(groups.items()) for part in in_slices(hashes)]


def tombstone_retired_parts(client, values: dict, retired: Dict[str, tuple]) -> None:
    """Give each live part row of a retired file the time of its result tombstone.

    A purge of an earlier version wrote no part tombstones, so the sweep runs this too. A
    part row that is newer than the result tombstone belongs to a later publication and
    stays live.
    """
    for retired_at, hashes in _by_time(retired):
        client.command(
            "INSERT INTO pdf_ocr_parts SELECT * REPLACE (1 AS is_deleted, "
            "fromUnixTimestamp64Micro({t:Int64}) AS updated_at) FROM pdf_ocr_parts FINAL "
            "WHERE collection_dataset = {cd:String} AND engine = {en:String} AND languages = {la:String} "
            "AND hash IN {hs:Array(String)} AND is_deleted = 0 AND toUnixTimestamp64Micro(updated_at) < {t:Int64}",
            parameters=values | {"t": retired_at, "hs": hashes})


def retired_objects(client, values: dict, retired: Dict[str, tuple]) -> Dict[str, set]:
    """`{pdf_hash: keys}` that the retired generation of each file names.

    A part key counts when the newest row of the part is the tombstone with the time of the
    result tombstone. A borrowed part names a source object and does not count.
    """
    objects = {pdf_hash: {key} for pdf_hash, (key, _) in retired.items() if key}
    for retired_at, hashes in _by_time(retired):
        rows = client.query(
            "SELECT hash, latest.1 FROM (SELECT hash, "
            "argMax((blob_key, is_deleted, toUnixTimestamp64Micro(updated_at), borrows_source), updated_at) AS latest "
            "FROM pdf_ocr_parts WHERE collection_dataset = {cd:String} AND engine = {en:String} "
            "AND languages = {la:String} AND hash IN {hs:Array(String)} "
            "GROUP BY hash, source_kind, segmentation, part_index) "
            "WHERE latest.2 = 1 AND latest.3 = {t:Int64} AND latest.4 = 0 AND latest.1 != ''",
            parameters=values | {"t": retired_at, "hs": hashes}).result_rows
        for pdf_hash, key in rows:
            objects.setdefault(pdf_hash, set()).add(key)
    return objects


def owned_keys(client, file_hash: str, bucket: str, keys: set) -> set:
    """The keys of `keys` that a current row, a source, a claim or staged output of the file names.

    The rows of every dataset and every pair of the file count. Each derived key holds the
    file hash, so only rows of the same file can name it.
    """
    from tasks.P3_parse_files.pdf_parts import stored_path
    owned = {key for key in keys if not key.startswith("derived/") or key.startswith(SOURCE_PREFIXES)}
    tables = {row[0] for row in client.query("SHOW TABLES").result_rows}

    def rows(sql):
        return client.query(sql, parameters={"h": file_hash}).result_rows

    if "pdf_ocr_parts" in tables:
        owned.update(key for key, in rows(
            "SELECT blob_key FROM pdf_ocr_parts FINAL WHERE hash = {h:String} AND is_deleted = 0"))
    if "pdf_ocr_results" in tables:
        owned.update(key for key, in rows(
            "SELECT blob_key FROM pdf_ocr_results FINAL WHERE pdf_hash = {h:String} AND is_deleted = 0"))
    for table in ("pdf_parts", "pdf_previews"):
        if table in tables:
            for path, in rows(f"SELECT s3_path FROM {table} FINAL WHERE hash = {{h:String}}"):
                source_bucket, key = stored_path(path)
                if source_bucket == bucket:
                    owned.add(key)
    if "ocr_repair_marks" in tables:
        owned.update(key for key, in rows(
            "SELECT blob_key FROM ocr_repair_marks FINAL WHERE hash = {h:String} AND state = 'open'"))
    if "automatic_ocr_output" in tables:
        for payload, in rows("SELECT payload FROM automatic_ocr_output FINAL WHERE hash = {h:String}"):
            value = json.loads(payload)
            if isinstance(value, dict) and value.get("blob_key"):
                owned.add(value["blob_key"])
    if "automatic_ocr_plans" in tables:
        for raw, in rows("SELECT plan_json FROM automatic_ocr_plans FINAL WHERE hash = {h:String}"):
            plan = json.loads(raw)
            for part in plan.get("source_parts") or []:
                source_bucket, key = stored_path(part.get("s3_path", ""))
                if source_bucket == bucket:
                    owned.add(key)
            candidates = (plan.get("reconciliation") or {}).get("candidates") or {}
            for candidate in candidates.values():
                for artifact in candidate.get("artifacts") or []:
                    if artifact[0] == bucket:
                        owned.add(artifact[1])
    if "processing_output_receipts" in tables:
        # A claimed plan writes its staged output under its own digest.
        claimed = {digest for digest, in rows(
            "SELECT output_identity FROM processing_output_receipts FINAL WHERE file_hash = {h:String} "
            "AND output_kind = 'automatic_ocr' AND stage = 'planned'")}
        for key in keys:
            parts = key.split("/")
            if len(parts) > 4 and parts[1] == "automatic-ocr" and parts[4] in claimed:
                owned.add(key)
    return owned & keys


def remove_unowned_objects(client, command) -> int:
    """Remove the retired objects of one file that nothing else names. Return the count of removals.

    The metadata coordinator runs this, so no claim, publication or reuse of the same file
    runs between the check and the removal. An object that is already gone counts as removed.
    """
    from database.s3 import get_s3_client
    values = json.loads(command.manifest)
    bucket, keys = values["bucket"], set(values["keys"])
    storage = get_s3_client()
    removed = 0
    for key in sorted(keys - owned_keys(client, command.file_hash, bucket, keys)):
        try:
            storage.remove_object(bucket, key)
        except Exception as exc:
            if getattr(exc, "code", "") != "NoSuchKey":
                raise
        removed += 1
    return removed


def delete_retired_rows(client, values: dict, retired: Dict[str, tuple]) -> None:
    """Delete the result and part rows of each retired generation: the tombstones and the older rows."""
    for retired_at, hashes in _by_time(retired):
        for table, column in (("pdf_ocr_parts", "hash"), ("pdf_ocr_results", "pdf_hash")):
            client.command(
                f"ALTER TABLE {table} DELETE WHERE collection_dataset = {{cd:String}} "
                f"AND engine = {{en:String}} AND languages = {{la:String}} AND {column} IN {{hs:Array(String)}} "
                "AND toUnixTimestamp64Micro(updated_at) <= {t:Int64} SETTINGS mutations_sync = 2",
                parameters=values | {"t": retired_at, "hs": hashes})


@activity.defn
@with_heartbeat
def delete_orphaned_derived_pdfs(params: PurgeVariantsParams) -> int:
    """Remove the objects of the retired generation of each removed pair, then its rows.

    Objects before rows, the reverse of the write path and for the same reason: the row
    is the sole index of the object, so a row deleted first leaves bytes nothing knows
    about. The metadata coordinator of each file removes only the objects that no other
    row, source, claim or staged output names (`owned_keys`), in commands of at most
    `REMOVAL_KEYS` keys. The files go in slices of
    `HASHES_PER_PARAMETER`, and the rows of a slice are deleted after its objects. A run after
    a crash finds the tombstones of the slices that are not done, and an object that is already
    gone counts as removed, so it converges.
    """
    from database.clickhouse import get_collection_client, in_slices
    from database.s3 import collection_bucket
    from tasks.P3_parse_files.table_generations import GenerationCommand, send_command

    if not params.removed_pairs:
        return 0

    heartbeat = HeartbeatClock()
    bucket = collection_bucket(params.collectionname)
    removed = 0

    for engine, languages in params.removed_pairs:
        values = {"cd": params.collection_dataset, "en": engine, "la": languages}
        with get_collection_client(params.collectionname) as client:
            retired = retired_results(client, values)
        for hashes in in_slices(sorted(retired)):
            files = {pdf_hash: retired[pdf_hash] for pdf_hash in hashes}
            with get_collection_client(params.collectionname) as client:
                tombstone_retired_parts(client, values, files)
                objects = retired_objects(client, values, files)
            for pdf_hash, keys in sorted(objects.items()):
                keys = sorted(keys)
                for start in range(0, len(keys), REMOVAL_KEYS):
                    heartbeat.beat(f"delete {engine}+{languages}")
                    removed += send_command(GenerationCommand(
                        params.collectionname, pdf_hash, "remove_retired_ocr_objects",
                        manifest=json.dumps(dict(bucket=bucket, keys=keys[start:start + REMOVAL_KEYS])).encode()))
            # The rows of each slice go after its objects, so a retry starts at the next slice.
            with get_collection_client(params.collectionname) as client:
                delete_retired_rows(client, values, files)

    log.info("[P_admin] %s: removed %d derived PDF(s)", params.collection_dataset, removed)
    return removed
