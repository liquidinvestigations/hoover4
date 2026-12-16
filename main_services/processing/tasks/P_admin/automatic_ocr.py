"""Select automatic OCR replacements and verify their dependent publication."""

import json
import os
import tempfile
from dataclasses import dataclass, field

from temporalio import activity

from tasks.automatic_ocr import (POLICY_VERSION, accepted_capability_digests, capability_digest, capability_view,
                                 installed_models, waiting_engines)
from tasks.heartbeat import with_heartbeat
from tasks.remote_busy_retry import with_remote_outage_retry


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


def hash_sql():
    """Select live OCR sources without a matching applied automatic manifest.

    An applied plan matches when its policy is current and its capability digest is the
    current digest or the digest of a compatible earlier plan version
    (`COMPATIBLE_PLAN_VERSIONS`). A file without an applied plan stays selected, which
    includes historical OCR output and an incomplete reconciliation.
    """
    return ("SELECT hash FROM vfs_files FINAL WHERE collection_dataset = {cd:String} AND is_deleted = 0 "
        "AND (hash IN (SELECT image_hash FROM image WHERE collection_dataset = {cd:String}) "
        "OR hash IN (SELECT hash FROM pdf_metadata WHERE collection_dataset = {cd:String} AND ifNull(defect, '') = '') "
        "OR hash IN (SELECT hash FROM pdf_previews WHERE collection_dataset = {cd:String})) "
        "AND hash NOT IN (SELECT hash FROM automatic_ocr_plans FINAL WHERE collection_dataset = {cd:String} "
        "GROUP BY hash HAVING argMax(state, revision) = 'applied' AND argMax(policy_version, revision) = {policy:UInt16} "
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


def selection_rows(client, params, hashes=None):
    """The `(hash, source_kind)` rows of the complete selection generation of a scoped run.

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
        return client.query("SELECT hash, source_kind FROM automatic_ocr_selection FINAL "
            "WHERE collection_dataset = {cd:String} AND generation_id = {g:String} AND hash IN {hashes:Array(String)} "
            "ORDER BY hash, source_kind", parameters=values | {"hashes": list(hashes)}).result_rows
    return client.query("SELECT hash, source_kind FROM automatic_ocr_selection FINAL "
        "WHERE collection_dataset = {cd:String} AND generation_id = {g:String} AND state = 'pending' "
        "AND (hash, source_kind) > ({after:String}, {kind:String}) ORDER BY hash, source_kind LIMIT 32",
        parameters=values | {"after": params.after, "kind": params.after_kind}).result_rows


def selection_descriptors(client, params, rows):
    """Source descriptors of selection rows. `kind` is the selection source kind."""
    result = []
    for h, kind in rows:
        size, path = client.query("SELECT any(blob_size_bytes), any(s3_path) FROM blobs "
            "WHERE collection_dataset = {cd:String} AND blob_hash = {h:String}",
            parameters={"cd": params.collection_dataset, "h": h}).result_rows[0]
        result.append(dict(item_hash=h, file_size_bytes=int(size), s3_url=path, kind=kind,
                           routes=["image"] if kind == "image" else [],
                           source_kind="original" if kind == "image" else kind))
    return result


def mark_selection(client, params, h, source_kind, state):
    """Replace the state of one selection row of a scoped run. A missing row stays missing."""
    from database.clickhouse import insert_durable
    import time
    rows = client.query("SELECT reasons, revision FROM automatic_ocr_selection FINAL "
        "WHERE collection_dataset = {cd:String} AND generation_id = {g:String} AND hash = {h:String} "
        "AND source_kind = {k:String}", parameters={"cd": params.collection_dataset,
        "g": params.selection["generation_id"], "h": h, "k": source_kind}).result_rows
    if not rows:
        return
    reasons, revision = rows[0]
    insert_durable(client, "automatic_ocr_selection", [[params.collection_dataset, params.selection["generation_id"],
        h, source_kind, list(reasons), state, max(time.time_ns() // 1000, int(revision) + 1)]],
        column_names=["collection_dataset", "generation_id", "hash", "source_kind", "reasons", "state", "revision"])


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
    `{hash: {source_kind: {outcome, digest, epoch}}}`, one entry for each source.
    With a `selection`, the hashes name rows of the selection generation.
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
            with ocr_phases.phase(params.op_id, file.item_hash, "prepare"):
                if file.routes:
                    from tasks.P3_parse_files.image_preview import make_image_preview, ImagePreviewParams
                    from tasks.P3_parse_files.batch_runner import try_budget_seconds
                    make_image_preview(ImagePreviewParams(params.collectionname, params.collection_dataset, file.item_hash,
                        file.file_path, [], ["image"], try_budget_seconds("make_image_preview_batch", file.file_size_bytes)))
                else:
                    prepare_pdf(scope, file, compact=True, automatic=True)
            result = execute_file(scope, file, params.selection, params.contract)
            if params.contract == 2:
                completed.setdefault(file.item_hash, {})[item.get("kind") or
                    ("image" if file.routes else file.source_kind)] = result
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
            rows = client.query("SELECT plan_json, state, has_ocr_output FROM automatic_ocr_plans FINAL "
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
