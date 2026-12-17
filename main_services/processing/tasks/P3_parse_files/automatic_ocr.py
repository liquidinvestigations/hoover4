"""Execute pinned page plans and publish complete OCR replacements."""

import base64
import dataclasses
import json
import time

from temporalio import activity

from tasks.automatic_ocr import (ACCEPTED_POLICY_VERSIONS, UNAVAILABLE, UNKNOWN, accepted_capability_digests,
                                 availability, capability_view, digest, file_decision, installed_models, make_plan,
                                 waiting_engines)
from tasks.heartbeat import HeartbeatClock, with_heartbeat
from tasks.P3_parse_files.batch_runner import BatchResult, StageBatchParams, run_batch


def write_plan(client, plan, state, reason="", presence=0):
    from database.clickhouse import insert_durable
    maximum = client.query("SELECT max(revision) FROM automatic_ocr_plans WHERE collection_dataset = {cd:String} AND hash = {h:String}",
        parameters={"cd": plan["dataset"], "h": plan["file_hash"]}).result_rows[0][0]
    revision = 0 if state == "candidate" else max(time.time_ns() // 1000, int(maximum) + 1)
    insert_durable(client, "automatic_ocr_plans", [[plan["dataset"], plan["file_hash"], plan["plan_digest"],
        plan["source_revision"], plan["capability_digest"], plan["policy_version"], plan["expected_pages"],
        json.dumps(plan, sort_keys=True), state, reason, presence, revision]],
        column_names=["collection_dataset", "hash", "plan_digest", "source_revision", "capability_digest",
                      "policy_version", "expected_pages", "plan_json", "state", "reason", "has_ocr_output", "revision"])


def read_outputs(client, plan):
    """Every staged output of the plan, each the newest row of its `output_id` by `revision`."""
    return {identity: json.loads(payload) for identity, payload in client.query(
        "SELECT output_id, argMax(payload, revision) FROM automatic_ocr_output WHERE collection_dataset = {cd:String} "
        "AND hash = {h:String} AND plan_digest = {p:String} AND output_id != 'publication-metadata' GROUP BY output_id",
        parameters={"cd": plan["dataset"], "h": plan["file_hash"], "p": plan["plan_digest"]}).result_rows}


def save_output(client, plan, identity, value):
    from database.clickhouse import insert_durable
    insert_durable(client, "automatic_ocr_output", [[plan["dataset"], plan["file_hash"], plan["plan_digest"],
        identity, json.dumps(value, sort_keys=True), time.time_ns() // 1000]],
        column_names=["collection_dataset", "hash", "plan_digest", "output_id", "payload", "revision"])


def plan_origin(params, selection: dict | None = None) -> str:
    """The `origin` of a new plan in its `diagnostics`.

    A scoped run gives the mode of its selection. A scope with an `origin` field gives that
    field. The other paths give none, so the origin is `automatic`.
    """
    if selection:
        return selection["mode"]
    return getattr(params, "origin", "") or "automatic"


#: The update step of each selection mode. A scoped claim names it.
SELECTION_STEPS = {"base": "ocr", "repair": "ocr", "retry": "failed_files", "advanced": "advanced_ocr"}


def claim_identity(op_id: str, selection: dict | None, source_kind: str) -> str:
    """The `fingerprint` of the claim receipts of one run.

    Without a selection it is the operation, as in earlier histories. With a selection it
    also holds the step, the mode, the source kind and the generation. So a base run and an
    advanced run of one operation each get their own claim of one file.
    """
    if not selection:
        return op_id
    mode = selection["mode"]
    if mode not in SELECTION_STEPS:
        raise ValueError(f"Unknown automatic OCR selection mode {mode!r}")
    return "/".join([op_id, SELECTION_STEPS[mode], mode, source_kind, selection["generation_id"]])


def _utc_now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def require_observed(view):
    """Raise `RemoteOutage` while a configured engine has no observation (`unknown`).

    The capability identity of a new plan needs the model list of every configured engine.
    `with_remote_outage_retry` on the activity waits for the engine.
    """
    from tasks.remote import RemoteOutage
    waiting = waiting_engines(view)
    if waiting:
        raise RemoteOutage(f"Automatic OCR waits for the first capability observation of {', '.join(waiting)}")


def require_engines(jobs, outputs, kind, view):
    """Raise `RemoteOutage` before any request to an engine that does not answer.

    A job with stored output, and a PDF job without pages, sends no request.
    """
    from tasks.remote import RemoteOutage
    for identity, engine, _languages, _part, pages in jobs:
        if identity in outputs or (kind != "image" and not pages):
            continue
        if view.get(engine, {}).get("state") in (UNAVAILABLE, UNKNOWN):
            raise RemoteOutage(f"Automatic OCR waits for the {engine} service")


def detection_rows(client, cd, h, kind, eligible=None):
    """The current detection rows of the eligible pages of one source, with `boxes`.

    A page that did not render has a row with `model` `render_failed` and no text.

    `eligible` lists the eligible pages. A row of another page is ignored, so a page that
    is no longer eligible does not fail the coverage check. `None` keeps every row.
    """
    from tasks.P3_parse_files.ocr_detection import OCR_DETECTION_VERSION
    rows = [dict(zip(("page_id", "has_text", "script", "language", "detector_version", "model", "boxes"), row))
            for row in client.query(
                "SELECT page_id, has_text, script, language, detector_version, model, box_count FROM ocr_detection FINAL "
                "WHERE collection_dataset = {cd:String} AND hash = {h:String} AND source_kind = {k:String} "
                "AND detector_version = {v:UInt16} ORDER BY page_id",
                parameters={"cd": cd, "h": h, "k": kind, "v": OCR_DETECTION_VERSION}).result_rows]
    if eligible is None:
        return rows
    wanted = set(eligible)
    return [row for row in rows if row["page_id"] in wanted]


def expected_outputs(plan, parts):
    """Return deterministic bounded request identities and selected page sets.

    An advanced plan gives only its EasyOCR pass (`advanced_ocr.execution_view`).
    """
    from tasks.advanced_ocr import execution_view
    plan = execution_view(plan)
    pairs = sorted({(item["engine"], item["languages"]) for page in plan["pages"] for item in page["passes"]})
    jobs = []
    for engine, languages in pairs:
        selected = {page["page_id"] for page in plan["pages"]
                    if any(item["engine"] == engine and item["languages"] == languages for item in page["passes"])}
        for part in parts:
            pages = sorted(page for page in selected if part["first_page"] <= page <= part["last_page"])
            identity = digest([engine, languages, part["part_index"], pages])
            jobs.append((identity, engine, languages, part, pages))
    return jobs


def expected_identities(plan, parts):
    """The identities of every staged output that a complete publication of the plan needs."""
    from tasks.advanced_ocr import execution_view
    from tasks.P3_parse_files.ocr_reconciliation import adoption_jobs
    plan = execution_view(plan)
    recognition = expected_outputs(plan, parts)
    return {job[0] for job in recognition} | {job["identity"] for job in adoption_jobs(plan, parts, recognition)}


def plan_sources(plan):
    """The OCR text sources that the plan publishes: new recognition passes and adopted results.

    An advanced plan publishes only its EasyOCR source.
    """
    from tasks.advanced_ocr import execution_view
    from tasks.text_sources import ocr_extracted_by, pdf_ocr_extracted_by
    plan = execution_view(plan)
    extractor = ocr_extracted_by if plan["source_kind"] == "image" else pdf_ocr_extracted_by
    return ({extractor(item["engine"], item["languages"]) for page in plan["pages"] for item in page["passes"]}
            | {extractor(item["engine"], item["languages"]) for page in plan["pages"]
               for item in page.get("adopted", []) + page.get("retained", [])})


def pinned_plan(client, dataset, h, op_id, claim=None):
    """Read the first executable plan claim of the operation, or of the scoped `claim`.

    `claim` is the `claim_identity` of a scoped run. The plan then holds it as `claim`.
    """
    receipts = client.query("SELECT output_identity, max(receipt_version) FROM processing_output_receipts "
        "WHERE collection_dataset = {cd:String} AND file_hash = {h:String} AND fingerprint = {op:String} "
        "AND output_kind = 'automatic_ocr' AND stage = 'planned' GROUP BY output_identity LIMIT 1",
        parameters={"cd": dataset, "h": h, "op": claim or op_id}).result_rows
    if not receipts:
        return None
    identity, epoch = receipts[0]
    rows = client.query("SELECT plan_json FROM automatic_ocr_plans WHERE collection_dataset = {cd:String} "
        "AND hash = {h:String} AND plan_digest = {p:String} ORDER BY revision DESC LIMIT 1",
        parameters={"cd": dataset, "h": h, "p": identity}).result_rows
    if not rows:
        raise RuntimeError("The claimed automatic OCR plan is absent")
    plan = json.loads(rows[0][0])
    plan.update(claim_version=int(epoch), owner_op=op_id)
    plan.pop("claim", None)
    if claim:
        plan["claim"] = claim
    return plan


def claim_automatic_plan(client, command):
    """Claim one executable candidate under the single-consumer metadata coordinator.

    A new claim stores the `diagnostics` of the manifest in the planned row. The candidate
    row can hold an earlier selection, because a stored candidate of the same digest is not
    written again. A manifest `claim` (scoped run) is the receipt `fingerprint`.
    """
    from database.clickhouse import insert_durable
    from temporalio.exceptions import ApplicationError
    values = json.loads(command.manifest)
    claim = values.get("claim")
    current = pinned_plan(client, values["dataset"], command.file_hash, command.owner_op, claim)
    claimed = current is None
    if current is None:
        found = client.query("SELECT plan_json FROM automatic_ocr_plans WHERE collection_dataset = {cd:String} "
            "AND hash = {h:String} AND plan_digest = {p:String} ORDER BY revision DESC LIMIT 1",
            parameters={"cd": values["dataset"], "h": command.file_hash, "p": values["plan_digest"]}).result_rows
        if not found:
            raise RuntimeError("Automatic OCR candidate is absent")
        candidate = json.loads(found[0][0])
        if any(page["status"] not in ("ready", "no_text") for page in candidate["pages"]):
            raise ApplicationError("Automatic OCR candidate is not executable", non_retryable=True)
        epoch = int(client.query("SELECT max(receipt_version) FROM processing_output_receipts "
            "WHERE collection_dataset = {cd:String} AND file_hash = {h:String} AND output_kind = 'automatic_ocr' "
            "AND stage = 'planned'", parameters={"cd": values["dataset"], "h": command.file_hash}).result_rows[0][0]) + 1
        insert_durable(client, "processing_output_receipts", [[values["dataset"], command.file_hash,
            "automatic_ocr", values["plan_digest"], claim or command.owner_op, "planned", command.owner_op, epoch]],
            column_names=["collection_dataset", "file_hash", "output_kind", "output_identity", "fingerprint", "stage", "op_id", "receipt_version"])
    plan = pinned_plan(client, values["dataset"], command.file_hash, command.owner_op, claim)
    if claimed and values.get("diagnostics") is not None:
        plan["diagnostics"] = values["diagnostics"]
    if require_current_claim(client, plan) <= plan["claim_version"]:
        states = client.query("SELECT state FROM automatic_ocr_plans WHERE collection_dataset = {cd:String} "
            "AND hash = {h:String} AND plan_digest = {p:String} ORDER BY revision DESC LIMIT 1",
            parameters={"cd": values["dataset"], "h": command.file_hash, "p": plan["plan_digest"]}).result_rows
        if states[0][0] not in ("published", "applied"):
            write_plan(client, plan, "planned")
    return 1


def require_current_claim(client, plan):
    """Return the highest durable published epoch and reject older different plans."""
    rows = client.query("SELECT output_identity, receipt_version FROM processing_output_receipts "
        "WHERE collection_dataset = {cd:String} AND file_hash = {h:String} "
        "AND output_kind = 'automatic_ocr' AND stage = 'published' ORDER BY receipt_version DESC LIMIT 1",
        parameters={"cd": plan["dataset"], "h": plan["file_hash"]}).result_rows
    if not rows:
        return 0
    identity, epoch = rows[0]
    if int(epoch) > plan["claim_version"] and identity != plan["plan_digest"]:
        from temporalio.exceptions import ApplicationError
        raise ApplicationError("A later automatic OCR plan is already published", type="OcrPlanSuperseded", non_retryable=True)
    return int(epoch)


def record_published_claim(client, plan):
    """Keep immutable published epochs independent of replaceable plan metadata."""
    from database.clickhouse import insert_durable
    insert_durable(client, "processing_output_receipts", [[plan["dataset"], plan["file_hash"], "automatic_ocr",
        plan["plan_digest"], plan.get("claim") or plan["owner_op"], "published", plan["owner_op"], plan["claim_version"]]],
        column_names=["collection_dataset", "file_hash", "output_kind", "output_identity", "fingerprint", "stage", "op_id", "receipt_version"])


def source_state(client, cd, h, kind, file):
    """`(eligible pages, source parts, source revision)` of one OCR source.

    An image has page 1, one part and its hash as the revision. A PDF without prepared
    source parts raises.
    """
    from tasks.P3_parse_files import ocr_detection
    from tasks.P3_parse_files.pdf_parts import source_parts, source_digest
    if kind == "image":
        return [1], [dict(part_index=1, first_page=1, last_page=1, s3_path="", size_bytes=file.file_size_bytes)], h
    expected = ocr_detection.stored_pdf_pages(client, cd, h, kind)
    parts = source_parts(client, cd, h, kind)
    if not parts:
        raise RuntimeError("Automatic OCR requires prepared PDF source parts")
    return expected, parts, source_digest(parts, parts[-1]["last_page"], expected)


def _execute_file(params, file, total, selection=None, reuse=False, live=None):
    """Plan, recognize and publish one OCR source. Return its `completion` entry.

    With `reuse`, a source without a claim of the run first compares its applied
    publication with the current inputs (`reuse_publication`). A verified reuse returns the
    outcome `reused` and writes no plan, no claim and no staged output.

    `live` is the batch read of the live hashes (`BatchLive`). The publication reads the
    current state of the file again, because a rescan can remove it during recognition.
    """
    from database.clickhouse import get_collection_client
    from tasks import ocr_phases
    from tasks.P3_parse_files import ocr_detection
    from tasks.P3_parse_files.pdf_parts import is_live, still_live
    from tasks.P3_parse_files.table_generations import GenerationCommand, send_command
    from tasks.text_sources import PDF_SEGMENTATION_VERSION
    cd, h = params.collection_dataset, file.item_hash
    kind = "image" if "image" in file.routes else file.source_kind
    claim = claim_identity(params.op_id, selection, kind) if selection else None
    with get_collection_client(params.collectionname) as client:
        if not is_live(client, cd, h, live):
            raise RuntimeError("Automatic OCR source is no longer live")
        plan = pinned_plan(client, cd, h, params.op_id, claim)
        was_pinned = plan is not None
        view = capability_view()
        render_failed = []
        expected, parts, revision = source_state(client, cd, h, kind, file)
        retry = (selection or {}).get("mode") == RETRY_MODE
        if plan is None and (selection or {}).get("mode") == ADVANCED_MODE:
            # An advanced run plans from the applied base publication and runs no detection.
            plan, applied, epoch = plan_advanced_file(client, params, h, kind, expected, view)
            if plan is None:
                return completion(dict(applied, claim_version=epoch), "reused")
            if not client.query("SELECT count() FROM automatic_ocr_plans WHERE collection_dataset = {cd:String} "
                                "AND hash = {h:String} AND plan_digest = {p:String}",
                                parameters={"cd": cd, "h": h, "p": plan["plan_digest"]}).result_rows[0][0]:
                write_plan(client, plan, "candidate")
            send_command(GenerationCommand(params.collectionname, h, "claim_ocr_plan", owner_op=params.op_id,
                manifest=json.dumps(dict(dataset=cd, plan_digest=plan["plan_digest"], **claim_field(claim))).encode()))
            plan = pinned_plan(client, cd, h, params.op_id, claim)
            if plan is None:
                raise RuntimeError("Automatic OCR executable plan claim is absent")
        if plan is None and retry:
            # An explicit retry examines the pages that did not render or that the service
            # refused again before anything else. The other detection rows stay.
            require_observed(view)
            with ocr_phases.phase(params.op_id, h, "detection", parent=total):
                ocr_detection._detect_file(params, file, again=True)
        if plan is None and reuse and not waiting_engines(view):
            current = reuse_publication(client, params, h, kind, expected, revision, view, selection, total)
            if current is not None:
                return completion(current, "reused")
        if plan is None:
            require_observed(view)
            if not retry:
                with ocr_phases.phase(params.op_id, h, "detection", parent=total):
                    ocr_detection._detect_file(params, file)
        if plan is None:
            rows = detection_rows(client, cd, h, kind, expected)
            if sorted(row["page_id"] for row in rows) != sorted(expected):
                raise RuntimeError("Automatic OCR detection does not cover every eligible page")
            # A page that does not render keeps its earlier text, or ends the file with
            # `OcrRecoveryUnresolved`, a terminal cause.
            render_failed = sorted(row["page_id"] for row in rows if row["model"] == ocr_detection.RENDER_FAILED)
            rows = [render_failed_row(row["page_id"]) if row["page_id"] in render_failed else row for row in rows]
            plan = make_plan(cd, h, revision, kind, rows, installed_models(view), PDF_SEGMENTATION_VERSION,
                             diagnostics=dict(availability=availability(view), origin=plan_origin(params, selection),
                                              first_owner_op=params.op_id, selected_at=_utc_now(),
                                              **selection_reason(selection)))
            from tasks.P3_parse_files.ocr_reconciliation import bounded_ranges, reconcile_plan
            # Earlier output is classified before any recognition request, so a capability
            # failure blocks only the pages without an accepted earlier result.
            plan = reconcile_plan(client, params, file, kind, plan, [(1, 1)] if kind == "image" else bounded_ranges(parts),
                                  render_failed=tuple(render_failed))
            blocked = [page for page in plan["pages"] if page["status"] in ("incomplete", "unsupported", "failed")]
            if blocked:
                write_plan(client, plan, blocked[0]["status"], blocked[0]["reason"])
                if blocked[0]["status"] == "failed":
                    raise RuntimeError("Automatic OCR capability discovery is temporarily unavailable")
                from temporalio.exceptions import ApplicationError
                raise ApplicationError("Automatic OCR has incomplete script coverage", type="OcrCoverageUnavailable", non_retryable=True)
            if kind != "image":
                with ocr_phases.phase(params.op_id, h, "split", parent=total) as record:
                    parts = bounded_source_parts(client, params, file, parts, revision)
                    record.extra["parts"] = len(parts)
            plan["source_parts"] = parts
            stored = client.query("SELECT count() FROM automatic_ocr_plans WHERE collection_dataset = {cd:String} "
                "AND hash = {h:String} AND plan_digest = {p:String}", parameters={"cd": cd, "h": h, "p": plan["plan_digest"]}).result_rows
            if not stored[0][0]:
                write_plan(client, plan, "candidate")
            send_command(GenerationCommand(params.collectionname, h, "claim_ocr_plan", owner_op=params.op_id,
                manifest=json.dumps(dict(dataset=cd, plan_digest=plan["plan_digest"],
                                         diagnostics=plan.get("diagnostics"), **claim_field(claim))).encode()))
            plan = pinned_plan(client, cd, h, params.op_id, claim)
            if plan is None:
                raise RuntimeError("Automatic OCR executable plan claim is absent")
        if plan["source_revision"] != revision or plan["source_kind"] != kind:
            raise RuntimeError("Automatic OCR source changed after its plan was claimed")
        parts = plan["source_parts"]
        if was_pinned:
            send_command(GenerationCommand(params.collectionname, h, "claim_ocr_plan", owner_op=params.op_id,
                manifest=json.dumps(dict(dataset=cd, plan_digest=plan["plan_digest"], **claim_field(claim))).encode()))
        if require_current_claim(client, plan) > plan["claim_version"]:
            return completion(plan)
        outputs = reusable_outputs(client, params.collectionname, plan, read_outputs(client, plan))
        if retry:
            # An explicit retry requests a staged skip of an image again.
            outputs = {identity: output for identity, output in outputs.items() if not output.get("skipped")}
        jobs = expected_outputs(plan, parts)
        from tasks.advanced_ocr import execution_view
        from tasks.P3_parse_files.ocr_reconciliation import adoption_jobs
        adoptions = adoption_jobs(execution_view(plan), parts, jobs)
        require_engines(jobs, outputs, kind, view)
        clock = HeartbeatClock()
        for identity, engine, languages, part, pages in jobs:
            clock.beat(f"Automatic OCR {h[:8]} {part['part_index']}")
            with ocr_phases.phase(params.op_id, h, "recognize", engine=engine, parent=total,
                                  part=part["part_index"]) as record:
                if identity in outputs:
                    record.result, record.reused = "reused", 1
                    continue
                # The counts are set before the request, so a failed request is counted.
                if kind == "image":
                    record.requests, record.engine_requests = 1, 1
                    output = image_output(params, file, engine, languages, plan)
                    record.requests += int(bool(output.get("blob_key")))
                elif pages:
                    record.requests, record.engine_requests = 1, len(pages)
                    output = pdf_output(params, file, engine, languages, part, pages, plan)
                else:
                    output = dict(engine=engine, languages=languages, part=part, pages=[], borrowed=False,
                                  blob_key=part["s3_path"].split("/", 3)[-1], size_bytes=part["size_bytes"])
                save_output(client, plan, identity, output)
                outputs[identity] = output
        pending = [job for job in adoptions if job["identity"] not in outputs]
        if adoptions:
            with ocr_phases.phase(params.op_id, h, "adopt", parent=total) as record:
                record.reused, record.adopted = len(adoptions) - len(pending), len(pending)
                if pending:
                    stage_adoptions(client, params, file, plan, pending, outputs, clock)
                else:
                    record.result = "reused"
        if set(outputs) != {job[0] for job in jobs} | {job["identity"] for job in adoptions}:
            raise RuntimeError("Automatic OCR staged output does not cover the pinned plan")
        if not still_live(client, cd, h):
            raise RuntimeError("Automatic OCR source is no longer live")
        publish(client, params, file, plan, outputs)
    return completion(plan)


def render_failed_row(page: int) -> dict:
    """The plan row of a page that did not render. It has no text, so it gets no pass and does not vote."""
    from tasks.ocr_recovery import RENDER_FAILED
    from tasks.P3_parse_files.ocr_detection import OCR_DETECTION_VERSION
    return dict(page_id=page, has_text=0, script="", language="und", detector_version=OCR_DETECTION_VERSION,
                model=RENDER_FAILED, boxes=0)


#: The error type of an advanced source whose base publication changed after its selection.
#: The run gives the source the outcome `superseded`, and the next count selects it again.
ADVANCED_BASE_CHANGED = "AdvancedBaseChanged"


def base_changed(message: str):
    from temporalio.exceptions import ApplicationError
    return ApplicationError(message, type=ADVANCED_BASE_CHANGED, non_retryable=True)


def advanced_decision(client, cd: str, h: str, kind: str, base: dict, expected, installed: dict) -> dict:
    """The document decision of a base plan. A plan without one gets the decision of the current detection."""
    if base.get("document_decision"):
        return base["document_decision"]
    return file_decision(kind, detection_rows(client, cd, h, kind, expected), installed)


def plan_advanced_file(client, params, h: str, kind: str, expected, view) -> tuple:
    """`(plan, applied plan, its epoch)` of an advanced run of one source. `plan` is None when nothing changes.

    The base is the applied plan, or for an applied advanced plan its base plan. Its newest
    base publication record must name that base. The desired EasyOCR output
    (`advanced_ocr.make_section`, with the Python form of the gate) is compared with the
    output that the applied plan names. A new advanced plan is a copy of the base plan with
    the desired `advanced` section, and the applied plan and its epoch as the previous
    publication. A changed base raises `AdvancedBaseChanged`.
    """
    from tasks.advanced_ocr import (ELIGIBLE, RUN_FIELDS, advanced_pass, base_pairs, is_advanced, make_section,
                                    page_eligible, read_base_texts, retained_pages, stored_coverage)
    from tasks.automatic_ocr import DIGEST_EXCLUDED
    from tasks.P3_parse_files.base_publications import newest_records
    cd = params.collection_dataset
    require_observed(view)
    found = current_applied_plan(client, cd, h)
    if found is None:
        raise base_changed("The source has no applied base plan")
    applied = found[0]
    epoch = published_epoch(client, cd, h, applied["plan_digest"])
    if epoch is None:
        raise base_changed("The applied plan of the source is not its newest publication")
    base = load_plan(client, cd, h, applied["advanced"]["base_plan_digest"]) if is_advanced(applied) else applied
    record = newest_records(client, cd, [h]).get((h, kind))
    if base is None or record is None or record["base_plan_digest"] != base["plan_digest"]:
        raise base_changed("The base publication of the source has no current record")
    installed = installed_models(view)
    decision = advanced_decision(client, cd, h, kind, base, expected, installed)
    pairs = base_pairs(base)
    chosen = advanced_pass(decision, pairs, view["easyocr"].get("available") or [])
    eligible = ([page for page, text in read_base_texts(client, cd, h, kind, pairs).items() if page_eligible(text)]
                if chosen["status"] == ELIGIBLE else [])
    section = make_section(base["plan_digest"], record, chosen, eligible, retained_pages(base))
    if section["coverage"] == stored_coverage(applied):
        return None, applied, epoch
    plan = {key: value for key, value in base.items() if key not in RUN_FIELDS}
    plan["advanced"] = dict(section, previous_plan_digest=applied["plan_digest"], previous_epoch=epoch)
    plan["advanced_coverage"] = [section["coverage"]] if section["coverage"] else []
    plan["plan_digest"] = digest({key: value for key, value in plan.items() if key not in DIGEST_EXCLUDED})
    return plan, applied, epoch


def reusable_outputs(client, collectionname: str, plan: dict, outputs: dict) -> dict:
    """The staged outputs that a retry can reuse.

    An output whose object is absent, or whose object has an open repair mark, is staged
    again, even when its text matches.
    """
    from database.s3 import collection_bucket, get_s3_client
    from tasks.ocr_repair_marks import open_marks
    keys = {output["blob_key"] for output in outputs.values() if output.get("blob_key")}
    if not keys:
        return outputs
    marked = {mark["blob_key"] for mark in open_marks(client, plan["dataset"], [plan["file_hash"]])}
    bucket, objects, absent = collection_bucket(collectionname), get_s3_client(), set()
    for key in sorted(keys):
        if key in marked:
            absent.add(key)
            continue
        try:
            objects.stat_object(bucket, key)
        except Exception as exc:  # noqa: BLE001 -- only an absent object is staged again
            if getattr(exc, "code", "") not in ("NoSuchKey", "NoSuchBucket"):
                raise
            absent.add(key)
    return {identity: output for identity, output in outputs.items() if output.get("blob_key") not in absent}


def selection_reason(selection: dict | None) -> dict:
    """The `selection_reason` of a scoped run: the reasons of the selection row, joined by commas.

    A run without selection reasons gives none, and reconciliation reads the reason from
    the earlier plan rows (`selection_diagnostics`).
    """
    reasons = (selection or {}).get("reasons") or []
    return dict(selection_reason=",".join(sorted(reasons))) if reasons else {}


def claim_field(claim):
    """The manifest field that names a scoped claim. An unscoped manifest has none."""
    return dict(claim=claim) if claim else {}


def completion(plan, outcome="published"):
    """The contract 2 entry of one source: `outcome`, plan `digest` and claim `epoch`.

    `outcome` is `published`, `reused`, `terminal` or `superseded`.
    """
    return dict(outcome=outcome, digest=plan["plan_digest"], epoch=int(plan["claim_version"]))


# ---- reuse of the applied publication ------------------------------------------------------
#
# A source that is processed again (an upload of a dataset, the `unfinished` update, a
# selection row) keeps its applied publication when nothing that decides the output changed.
# `reuse_publication` compares, and the `reuse_ocr_plan` command of the metadata coordinator
# completes the reuse only while the publication epoch is unchanged.

#: The mode of an advanced selection. Its coverage comes from the advanced settings.
ADVANCED_MODE = "advanced"
#: The mode of an explicit retry of the failed files step.
RETRY_MODE = "retry"


class ReuseRefused(Exception):
    """The applied publication of a source cannot be reused. The message is the reason."""


def wanted_advanced(selection: dict | None, plan: dict) -> list | None:
    """The advanced coverage that a run requires of the applied `plan`, or None when the run cannot reuse.

    A base, repair or retry run does not decide the EasyOCR output of Advanced OCR. Its
    publication keeps that output (`kept_advanced`), and the `advanced_ocr` step selects the
    file again when the output is stale. So it requires the coverage that the plan has. An
    advanced run compares its coverage itself (`plan_advanced_file`) and reuses nothing here.
    """
    if (selection or {}).get("mode") == ADVANCED_MODE:
        return None
    return plan_advanced(plan)


def plan_advanced(plan: dict) -> list:
    """The advanced coverage of the live EasyOCR output that a stored plan names. A plan without one has none."""
    from tasks.advanced_ocr import stored_coverage
    found = stored_coverage(plan)
    return [found] if found else []


def plan_page_pairs(plan: dict) -> tuple[dict, set]:
    """`({(engine, languages): pages}, retained pages)` of the output of a plan.

    The pairs come from the recognition passes and the adopted entries, so a plan of policy
    2 without `document_decision`, whose pages hold only adopted entries, gives the engines
    of its effective output too. Retained text is listed apart.
    """
    pairs, retained = {}, set()
    for page in plan["pages"]:
        for item in page.get("passes", []) + page.get("adopted", []):
            pairs.setdefault((item["engine"], item["languages"]), set()).add(int(page["page_id"]))
        if page.get("retained"):
            retained.add(int(page["page_id"]))
    return pairs, retained


def compare_decision(plan: dict, rows: list[dict], expected: list[int], installed: dict) -> None:
    """Raise `ReuseRefused` when the current decision of the source differs from the plan.

    `rows` are the current detection rows. They must cover the eligible pages `expected`.
    A plan with `document_decision` must have the current `decision_identity`, so a change of
    the box counts alone refuses the reuse. Every plan must give the required passes of the
    decision to exactly the pages with text. Retained text is allowed on pages without text.
    """
    if sorted(row["page_id"] for row in rows) != sorted(expected):
        raise ReuseRefused("detection_incomplete")
    if sorted(int(page["page_id"]) for page in plan["pages"]) != sorted(expected):
        raise ReuseRefused("pages_changed")
    decision = file_decision(plan["source_kind"], rows, installed)
    if decision["status"] not in ("ready", "no_text"):
        raise ReuseRefused("decision_not_ready")
    stored = plan.get("document_decision")
    if stored is not None and stored.get("decision_identity") != decision["decision_identity"]:
        raise ReuseRefused("decision_changed")
    text = {int(row["page_id"]) for row in rows if row["has_text"]}
    required = {(item["engine"], item["languages"]) for item in decision["passes"]} if text else set()
    pairs, retained = plan_page_pairs(plan)
    if set(pairs) != required:
        raise ReuseRefused("passes_changed")
    if any(pages != text for pages in pairs.values()):
        raise ReuseRefused("page_set_changed")
    if retained & text:
        raise ReuseRefused("retained_text_page")


def open_repair(client, cd: str, h: str, applied_revision: int) -> str:
    """The reason of an outstanding repair of the source, or an empty string.

    An open repair mark, or an `OcrRecoveryUnresolved` error after the applied plan, is
    outstanding.
    """
    from tasks.ocr_repair_marks import open_marks
    if open_marks(client, cd, [h]):
        return "repair_mark_open"
    failed = client.query(
        "SELECT count() FROM processing_errors FINAL WHERE collection_dataset = {cd:String} AND hash = {h:String} "
        "AND task_name = 'run_automatic_ocr_files' AND position(error_logs, 'OcrRecoveryUnresolved') > 0 "
        "AND toUInt64(toUnixTimestamp(timestamp)) * 1000000 > {r:UInt64}",
        parameters={"cd": cd, "h": h, "r": int(applied_revision)}).result_rows
    return "repair_pending" if failed and failed[0][0] else ""


def current_applied_plan(client, cd: str, h: str):
    """`(plan, revision)` of the newest plan row of the source when its state is `applied`, else None."""
    rows = client.query("SELECT plan_json, state, revision FROM automatic_ocr_plans "
        "WHERE collection_dataset = {cd:String} AND hash = {h:String} ORDER BY revision DESC LIMIT 1",
        parameters={"cd": cd, "h": h}).result_rows
    if not rows or rows[0][1] != "applied":
        return None
    return json.loads(rows[0][0]), int(rows[0][2])


def published_epoch(client, cd: str, h: str, plan_digest: str) -> int | None:
    """The epoch of the newest `published` receipt of the source when it names `plan_digest`, else None."""
    rows = client.query("SELECT output_identity, receipt_version FROM processing_output_receipts "
        "WHERE collection_dataset = {cd:String} AND file_hash = {h:String} "
        "AND output_kind = 'automatic_ocr' AND stage = 'published' ORDER BY receipt_version DESC LIMIT 1",
        parameters={"cd": cd, "h": h}).result_rows
    if not rows or rows[0][0] != plan_digest:
        return None
    return int(rows[0][1])


def load_plan(client, cd: str, h: str, plan_digest: str) -> dict | None:
    """The newest stored row of one plan of the source, or None."""
    rows = client.query("SELECT plan_json FROM automatic_ocr_plans WHERE collection_dataset = {cd:String} "
        "AND hash = {h:String} AND plan_digest = {p:String} ORDER BY revision DESC LIMIT 1",
        parameters={"cd": cd, "h": h, "p": plan_digest}).result_rows
    return json.loads(rows[0][0]) if rows else None


def current_applied_plan_digest(client, cd: str, h: str) -> str:
    """The digest of the newest plan row of the source when its state is `applied`, else an empty string."""
    rows = client.query("SELECT plan_digest, state FROM automatic_ocr_plans WHERE collection_dataset = {cd:String} "
        "AND hash = {h:String} ORDER BY revision DESC LIMIT 1", parameters={"cd": cd, "h": h}).result_rows
    return rows[0][0] if rows and rows[0][1] == "applied" else ""


def publication_components(client, plan: dict) -> list:
    """`[(plan view, staged outputs)]` of the live output that a plan names.

    The first component is the base output: the plan, or for an advanced plan its base plan.
    The second one, when it exists, is the live EasyOCR output of Advanced OCR
    (`advanced_ocr.live_advanced`), with the outputs of the advanced plan that staged it.
    A plan that is no longer stored raises `ReuseRefused`.
    """
    from tasks.advanced_ocr import execution_view, is_advanced, live_advanced
    cd, h = plan["dataset"], plan["file_hash"]
    base = plan
    if is_advanced(plan):
        base = load_plan(client, cd, h, plan["advanced"]["base_plan_digest"])
        if base is None:
            raise ReuseRefused("base_plan_missing")
    components = [(base, read_outputs(client, base))]
    found = live_advanced(plan)
    if found:
        staged = plan if found["plan_digest"] == plan["plan_digest"] else load_plan(client, cd, h, found["plan_digest"])
        if staged is None:
            raise ReuseRefused("advanced_plan_missing")
        components.append((execution_view(staged), read_outputs(client, staged)))
    return components


def verify_current_publication(client, params, h: str, plan: dict) -> int:
    """Return the publication epoch of the applied `plan` when the live output is its output.

    The newest `published` receipt must name the plan. For each component of the live
    output (`publication_components`): the staged outputs must cover the component
    (`verify_coverage`), its labels must hold the stored text, and its live part and result
    rows must be its rows (`verify_live_publication`). The live OCR labels must be the labels
    of the components, and no other pair may have a live result or part. Any difference
    raises `ReuseRefused`.
    """
    cd, kind = params.collection_dataset, plan["source_kind"]
    epoch = published_epoch(client, cd, h, plan["plan_digest"])
    if epoch is None:
        raise ReuseRefused("publication_changed")
    sources, layout = {}, set()
    for component, outputs in publication_components(client, plan):
        if set(outputs) != expected_identities(component, component.get("source_parts") or []):
            raise ReuseRefused("staged_output_incomplete")
        try:
            verify_coverage(component, outputs)
        except RuntimeError as exc:
            raise ReuseRefused("coverage_changed") from exc
        found = publication_sources(component, outputs)
        sources.update(found)
        groups = {}
        for output in outputs.values():
            groups.setdefault((output["engine"], output["languages"]), []).append(output)
        try:
            verify_text_publication(client, params, h, publication_rows(client, cd, h, kind, found))
            verify_live_publication(client, params, h, kind, groups)
        except RuntimeError as exc:
            raise ReuseRefused("publication_differs") from exc
        layout |= set(part_layout(kind, groups))
    labels = {row[0] for row in client.query(
        "SELECT DISTINCT extracted_by FROM text_content WHERE collection_dataset = {cd:String} AND file_hash = {h:String} "
        "AND (startsWith(extracted_by, 'ocr_') OR startsWith(extracted_by, 'pdfocr_'))",
        parameters={"cd": cd, "h": h}).result_rows}
    if not labels <= set(sources):
        raise ReuseRefused("labels_changed")
    results = {tuple(row) for row in client.query(
        "SELECT DISTINCT engine, languages FROM pdf_ocr_results FINAL WHERE collection_dataset = {cd:String} "
        "AND pdf_hash = {h:String} AND is_deleted = 0", parameters={"cd": cd, "h": h}).result_rows}
    parts = {tuple(row) for row in client.query(
        "SELECT DISTINCT engine, languages FROM pdf_ocr_parts FINAL WHERE collection_dataset = {cd:String} "
        "AND hash = {h:String} AND is_deleted = 0", parameters={"cd": cd, "h": h}).result_rows}
    if results != layout or not parts <= layout:
        raise ReuseRefused("results_changed")
    return epoch


def verify_live_objects(collectionname: str, plan: dict, outputs: dict) -> None:
    """Raise `ReuseRefused` when an object of a live part is absent or has another size.

    A store error other than an absent object raises, because it proves nothing about the object.
    """
    from database.s3 import collection_bucket, get_s3_client
    groups = {}
    for output in outputs.values():
        groups.setdefault((output["engine"], output["languages"]), []).append(output)
    bucket, objects = collection_bucket(collectionname), get_s3_client()
    for values in groups.values():
        for value, _, _ in artifact_rows(plan["source_kind"], values):
            if not value.get("blob_key"):
                continue
            try:
                stored = objects.stat_object(bucket, value["blob_key"])
            except Exception as exc:  # noqa: BLE001 -- only an absent object refuses the reuse
                if getattr(exc, "code", "") in ("NoSuchKey", "NoSuchBucket"):
                    raise ReuseRefused("object_missing") from exc
                raise
            if stored.size != value["size_bytes"] or stored.size <= 0:
                raise ReuseRefused("object_changed")


def compare_publication(client, params, h, kind, expected, revision, view, selection) -> tuple[dict, int]:
    """Return `(plan, epoch)` of the applied publication that the run can reuse. Raise `ReuseRefused` otherwise.

    Every one of these must match: the applied plan of the source with an accepted policy
    and capability digest, the source kind and revision, the mode and the advanced coverage
    (`wanted_advanced`), the repair state (`open_repair`), the decision and its page sets
    (`compare_decision`), and the live publication (`verify_current_publication`,
    `verify_live_objects`).
    """
    cd = params.collection_dataset
    found = current_applied_plan(client, cd, h)
    if found is None:
        raise ReuseRefused("no_applied_plan")
    plan, applied_revision = found
    installed = installed_models(view)
    if int(plan.get("policy_version", 0)) not in ACCEPTED_POLICY_VERSIONS:
        raise ReuseRefused("policy_changed")
    if plan.get("capability_digest") not in accepted_capability_digests(installed):
        raise ReuseRefused("capability_changed")
    if plan.get("source_kind") != kind or plan.get("source_revision") != revision:
        raise ReuseRefused("source_changed")
    wanted = wanted_advanced(selection, plan)
    if wanted is None or plan_advanced(plan) != sorted(wanted):
        raise ReuseRefused("advanced_coverage_changed")
    repair = open_repair(client, cd, h, applied_revision)
    if repair:
        raise ReuseRefused(repair)
    compare_decision(plan, detection_rows(client, cd, h, kind, expected), expected, installed)
    epoch = verify_current_publication(client, params, h, plan)
    for component, outputs in publication_components(client, plan):
        verify_live_objects(params.collectionname, component, outputs)
    return plan, epoch


def reuse_publication(client, params, h, kind, expected, revision, view, selection, total):
    """Reuse the applied publication of a source, or return None.

    It compares (`compare_publication`), then completes the reuse through the `reuse_ocr_plan`
    command of the metadata coordinator. The command compares again what a competing writer
    changes: the newest plan row, the open repair marks and the publication epoch. So a
    publication between the comparison and the command refuses the reuse. The `reuse` phase
    line holds the result `reused` or `refused` and the `reason`.
    """
    from tasks import ocr_phases
    from tasks.P3_parse_files.table_generations import GenerationCommand, send_command
    with ocr_phases.phase(params.op_id, h, "reuse", parent=total) as record:
        try:
            plan, epoch = compare_publication(client, params, h, kind, expected, revision, view, selection)
        except ReuseRefused as exc:
            record.result, record.extra["reason"] = "refused", str(exc)
            return None
        from tasks.advanced_ocr import is_advanced
        base = {}
        if not is_advanced(plan):
            # Only the content digest goes into the manifest. The command reads the page
            # digests from the stored output, so the payload size does not depend on the pages.
            # A coordinator of the earlier code ignores the field and writes no record.
            content, _ = base_publication_content(client, plan)
            base = dict(base_content_digest=content)
        done = send_command(GenerationCommand(params.collectionname, h, "reuse_ocr_plan", owner_op=params.op_id,
            manifest=json.dumps(dict(dataset=params.collection_dataset, plan_digest=plan["plan_digest"],
                                     publication_epoch=epoch, **base)).encode()))
        if not done:
            record.result, record.extra["reason"] = "refused", "publication_changed"
            return None
        record.result, record.reused = "reused", 1
        return dict(plan, claim_version=epoch)


def reuse_automatic_plan(client, command) -> int:
    """Complete a reuse under the single-consumer metadata coordinator: 1 when it holds, else 0.

    The newest plan row of the source must still be the applied plan of the manifest, no
    repair mark may be open, and the newest `published` receipt must still name the plan with
    the epoch of the manifest. A competing OCR publication changes the plan row or the epoch,
    so the command does not read the live output again. The activity compared it before the
    command (`verify_current_publication`). A reuse of a base plan writes its base publication
    record when the newest record differs (`base_publications.write_stored_record`). The
    manifest holds the content digest only (`base_content_digest`). The command reads the
    page digests from the stored output of the plan, and refuses the reuse when that output
    gives another content digest. A manifest of an earlier activity holds `base_content`
    with the page digests, and the command uses them. The command writes nothing else.
    """
    from tasks.ocr_repair_marks import open_marks
    values = json.loads(command.manifest)
    cd = values["dataset"]
    found = current_applied_plan(client, cd, command.file_hash)
    if found is None or found[0]["plan_digest"] != values["plan_digest"]:
        return 0
    if open_marks(client, cd, [command.file_hash]):
        return 0
    epoch = published_epoch(client, cd, command.file_hash, values["plan_digest"])
    if epoch is None or epoch != int(values["publication_epoch"]):
        return 0
    if values.get("base_content"):
        from tasks.P3_parse_files.base_publications import write_record
        write_record(client, cd, command.file_hash, found[0]["source_kind"], values["plan_digest"], epoch,
                     values["base_content"]["digest"], values["base_content"]["pages"])
    elif values.get("base_content_digest"):
        from tasks.P3_parse_files.base_publications import write_stored_record
        if write_stored_record(client, found[0], epoch, values["base_content_digest"]) is None:
            return 0
    return 1


def stage_adoptions(client, params, file, plan, pending, outputs, clock):
    """Stage adopted earlier results after recognition output. No OCR request runs."""
    import tempfile
    from tasks.P3_parse_files.ocr_reconciliation import adoption_output, load_payloads
    with tempfile.TemporaryDirectory(prefix="hoover4-ocr-adoption-") as folder:
        payloads, candidates = load_payloads(client, params, file, plan, folder)
        for job in pending:
            clock.beat(f"Automatic OCR adoption {file.item_hash[:8]} {job['part']['part_index']}")
            output = adoption_output(client, params, file, plan, job, payloads, candidates, outputs, folder)
            save_output(client, plan, job["identity"], output)
            outputs[job["identity"]] = output


def execute_file(params, file, selection: dict | None = None, contract: int = 0, reuse: bool | None = None,
                 live=None):
    """Retain failure provenance while transport failures remain retryable.

    The `file` phase line holds the time of the whole file and the sum of its request
    counts. Its result is `reused` when the file made no OCR request and used staged or
    adopted output, or reused the applied publication.

    It returns the plan digest. With `contract = 2` it returns the `completion` entry. A
    `selection` binds the claim to the run (`claim_identity`). `reuse` allows the reuse of
    the applied publication (`reuse_publication`). It defaults to `contract == 2`. The
    outcome `reused` writes no `prepared` receipt, so the ingestion verification does not
    apply the plan again. `live` is the batch read of the live hashes (`BatchLive`).
    """
    from tasks import ocr_phases
    claim = (claim_identity(params.op_id, selection, "image" if "image" in file.routes else file.source_kind)
             if selection else None)
    try:
        with ocr_phases.phase(params.op_id, file.item_hash, "file") as total:
            entry = _execute_file(params, file, total, selection, contract == 2 if reuse is None else reuse, live=live)
            if entry["outcome"] != "reused":
                from database.clickhouse import get_collection_client, insert_durable
                with get_collection_client(params.collectionname) as client:
                    insert_durable(client, "processing_output_receipts", [[params.collection_dataset, file.item_hash,
                        "automatic_ocr", entry["digest"], claim or params.op_id, "prepared", params.op_id]],
                        column_names=["collection_dataset", "file_hash", "output_kind", "output_identity", "fingerprint", "stage", "op_id"])
            if not total.requests and (total.reused or total.adopted):
                total.result = "reused"
        return entry if contract == 2 else entry["digest"]
    except Exception as exc:
        from tasks.P3_parse_files.table_generations import GenerationCommand, send_command
        try:
            send_command(GenerationCommand(params.collectionname, file.item_hash, "fail_ocr_plan", owner_op=params.op_id,
                manifest=json.dumps(dict(dataset=params.collection_dataset, error_type=getattr(exc, "type", None) or type(exc).__name__,
                                         **claim_field(claim))).encode()))
        except Exception:
            import logging
            logging.getLogger(__name__).warning("Automatic OCR failure state could not be stored", exc_info=True)
        raise


def bounded_source_parts(client, params, file, stored, revision):
    """Create automatic artifact ranges with at most 32 source pages each."""
    import os
    import tempfile
    from database.s3 import collection_bucket, get_s3_client
    from tasks.automatic_ocr import PAGE_BATCH
    from tasks.P3_parse_files.pdf_parts import source_file, split_pdf
    if all(part["last_page"] - part["first_page"] + 1 <= PAGE_BATCH for part in stored):
        return stored
    bucket = collection_bucket(params.collectionname)
    result = []
    with source_file(client, params, file) as source, tempfile.TemporaryDirectory(prefix="hoover4-automatic-parts-") as folder:
        for index, first in enumerate(range(1, stored[-1]["last_page"] + 1, PAGE_BATCH), 1):
            last = min(stored[-1]["last_page"], first + PAGE_BATCH - 1)
            path = os.path.join(folder, f"{index}.pdf")
            split_pdf(source, path, first, last, file_hash=file.item_hash,
                      page_count=stored[-1]["last_page"])
            key = f"derived/automatic-ocr-source/{params.collection_dataset}/{file.item_hash}/{revision}/{first}-{last}.pdf"
            get_s3_client().fput_object(bucket, key, path, content_type="application/pdf")
            result.append(dict(part_index=index, first_page=first, last_page=last,
                               s3_path=f"s3://{bucket}/{key}", size_bytes=os.path.getsize(path)))
    return result


def image_output(params, file, engine, languages, plan):
    from database.clickhouse import get_collection_client
    from tasks.ocr_client import run_ocr
    from tasks.ocr_pdf_client import service_configured, build_ocr_pdf
    from tasks.P3_parse_files.ocr_detection import read_image
    with get_collection_client(params.collectionname) as client:
        image = read_image(client, params.collection_dataset, file.item_hash, file.file_path)
    # Every service status fails the request. A typed answer raises with its cause
    # (`service_error`), so a file cause can end the file with a terminal error and the
    # earlier publication stays. An untyped answer of an earlier service raises unchanged.
    import requests
    from tasks.ocr_client import service_error
    try:
        outcome = run_ocr(engine, languages, image)
    except requests.HTTPError as exc:
        raise service_error(exc, engine, plan_digest=plan.get("plan_digest", "")) from exc
    if outcome.engine != engine or outcome.languages != languages:
        raise RuntimeError("OCR service changed the pinned pass identity")
    result = dict(engine=engine, languages=languages, pages=[(1, outcome.text)], raw_json=outcome.raw_json)
    from tasks.P3_parse_files.image_pdf import qualifying_words
    raw = json.loads(outcome.raw_json)
    if service_configured() and qualifying_words(outcome.text) >= 5:
        if not isinstance(raw.get("words"), list):
            raise RuntimeError("Image PDF requires stored OCR word boxes")
        pdf = build_ocr_pdf(collectionname=params.collectionname, collection_dataset=params.collection_dataset,
            pdf_hash=file.item_hash, engine=engine, languages=languages, mode="image", words=raw["words"],
            source_b64=base64.b64encode(image).decode(),
            dest_key=f"derived/automatic-ocr/{params.collection_dataset}/{file.item_hash}/{plan['plan_digest']}/{engine}+{languages}.pdf")
        result.update(blob_key=pdf.dest_key, size_bytes=pdf.size_bytes, blob_hash=pdf.blob_hash)
    return result


def pdf_output(params, file, engine, languages, part, pages, plan):
    from tasks.ocr_pdf_client import build_ocr_pdf, service_configured
    from tasks.P3_parse_files.pdf_parts import stored_path
    from tasks.P3_parse_files.parse_ocr_pdf import MAX_INLINE_PDF_BYTES
    if not service_configured():
        raise RuntimeError("Automatic PDF OCR requires the searchable PDF service")
    bucket, key = stored_path(part["s3_path"])
    inline = ""
    if not key:
        with open(file.file_path, "rb") as handle:
            data = handle.read(MAX_INLINE_PDF_BYTES + 1)
        if len(data) > MAX_INLINE_PDF_BYTES:
            raise RuntimeError("PDF inline source exceeds its input limit")
        inline = base64.b64encode(data).decode()
    selected = [page - part["first_page"] + 1 for page in pages]
    import requests
    from tasks.ocr_client import service_error
    try:
        outcome = build_ocr_pdf(collectionname=params.collectionname, collection_dataset=params.collection_dataset,
            pdf_hash=file.item_hash, engine=engine, languages=languages, source_key=key, source_bucket=bucket,
            source_b64=inline, ocr_pages=selected,
            dest_key=f"derived/automatic-ocr/{params.collection_dataset}/{file.item_hash}/{plan['plan_digest']}/{engine}+{languages}/{part['part_index']}.pdf")
    except requests.HTTPError as exc:
        # The service numbers the pages of the part from one.
        raise service_error(exc, engine, part["first_page"], plan["plan_digest"], default_page=0) from exc
    if outcome.engine != engine or outcome.languages != languages or [int(page["page"]) for page in outcome.pages] != selected:
        raise RuntimeError("PDF OCR returned incomplete pinned page identities")
    # The service reports the engine and the languages that ran for each page. An earlier
    # service reports them only for the whole PDF.
    if any(page.get("engine", engine) != engine or page.get("languages", languages) != languages
           for page in outcome.pages):
        raise RuntimeError("PDF OCR ran another engine or other languages than the pinned pass")
    return dict(engine=engine, languages=languages, part=part, borrowed=False, blob_key=outcome.dest_key,
                size_bytes=outcome.size_bytes, pages=[(part["first_page"] + int(page["page"]) - 1, page["text"]) for page in outcome.pages])


def publication_sources(plan, outputs):
    from tasks.text_sources import ocr_extracted_by, pdf_ocr_extracted_by
    extractor = ocr_extracted_by if plan["source_kind"] == "image" else pdf_ocr_extracted_by
    sources = {}
    for output in outputs.values():
        sources.setdefault(extractor(output["engine"], output["languages"]), []).extend(output["pages"])
    return {source: sorted((int(page), text) for page, text in pages) for source, pages in sources.items()}


def publish(client, params, file, plan, outputs):
    """Verify artifacts and stage language results before the serialized storage command.

    The metadata of a base plan holds its `base_content` for the base publication record.
    """
    from tasks.advanced_ocr import base_content, is_advanced
    from tasks.document_language import source_language
    from tasks.P3_parse_files.table_generations import GenerationCommand, send_command
    from tasks import ocr_phases
    with ocr_phases.phase(params.op_id, file.item_hash, "stage_publication") as record:
        verify_coverage(plan, outputs)
        verify_artifacts(params.collectionname, outputs.values())
        record.extra["artifact_checks"] = sum(1 for item in outputs.values() if item.get("blob_key"))
        sources = publication_sources(plan, outputs)
        languages = {source: source_language(pages) for source, pages in sources.items()}
        output_digest = digest(dict(outputs=outputs, languages=languages))
        metadata = dict(languages=languages, output_digest=output_digest)
        if not is_advanced(plan):
            content, pages = base_content(sources)
            metadata["base_content"] = dict(digest=content, pages=pages)
        save_output(client, plan, "publication-metadata", metadata)
    send_command(GenerationCommand(params.collectionname, file.item_hash, "publish_ocr_plan", owner_op=params.op_id,
        manifest=json.dumps(dict(dataset=params.collection_dataset, plan_digest=plan["plan_digest"], output_digest=output_digest,
                                 **claim_field(plan.get("claim")))).encode()))


def apply_automatic_state_command(client, command):
    """Fence publication, failure, and settlement mutations through the metadata coordinator."""
    from tasks.P3_parse_files.batch_runner import BatchFile, StageBatchParams
    values = json.loads(command.manifest)
    plan = pinned_plan(client, values["dataset"], command.file_hash, command.owner_op, values.get("claim"))
    if plan is None:
        if command.action == "fail_ocr_plan":
            return 0
        raise RuntimeError("The automatic OCR command has no executable plan claim")
    try:
        epoch = require_current_claim(client, plan)
    except Exception as exc:
        from temporalio.exceptions import ApplicationError
        if command.action == "fail_ocr_plan" and isinstance(exc, ApplicationError) and exc.type == "OcrPlanSuperseded":
            return 0
        raise
    if epoch > plan["claim_version"]:
        return 1
    parameters = {"cd": values["dataset"], "h": command.file_hash, "p": plan["plan_digest"]}
    if command.action == "fail_ocr_plan":
        rows = client.query("SELECT state FROM automatic_ocr_plans WHERE collection_dataset = {cd:String} "
            "AND hash = {h:String} AND plan_digest = {p:String} ORDER BY revision DESC LIMIT 1", parameters=parameters).result_rows
        if rows and rows[0][0] in ("planned", "failed"):
            write_plan(client, plan, "failed", values["error_type"])
            from tasks.advanced_ocr import is_advanced
            if is_advanced(plan):
                restore_live_plan(client, plan)
        return 1
    if values["plan_digest"] != plan["plan_digest"]:
        raise RuntimeError("The automatic OCR command changed its claimed plan")
    if command.action == "apply_ocr_plan":
        if epoch != int(values["publication_epoch"]):
            raise RuntimeError("Automatic OCR publication changed during verification")
        rows = client.query("SELECT plan_json, has_ocr_output FROM automatic_ocr_plans "
            "WHERE collection_dataset = {cd:String} AND hash = {h:String} AND plan_digest = {p:String} "
            "ORDER BY revision DESC LIMIT 1", parameters=parameters).result_rows
        applied = json.loads(rows[0][0])
        write_plan(client, applied, "applied", presence=int(rows[0][1]))
        record_base_publication(client, applied, epoch)
        return 1
    metadata = client.query("SELECT payload FROM automatic_ocr_output WHERE collection_dataset = {cd:String} "
        "AND hash = {h:String} AND plan_digest = {p:String} AND output_id = 'publication-metadata' "
        "ORDER BY revision DESC LIMIT 1", parameters=parameters).result_rows
    if not metadata:
        raise RuntimeError("Automatic OCR publication metadata is absent")
    metadata = json.loads(metadata[0][0])
    outputs = read_outputs(client, plan)
    if set(outputs) != expected_identities(plan, plan["source_parts"]):
        raise RuntimeError("Automatic OCR publication has incomplete staged requests")
    if metadata["output_digest"] != values["output_digest"] or digest(dict(outputs=outputs, languages=metadata["languages"])) != values["output_digest"]:
        raise RuntimeError("Automatic OCR staged output changed before publication")
    params = StageBatchParams(command.collectionname, values["dataset"], "", op_id=command.owner_op)
    _publish_serialized(client, params, BatchFile(command.file_hash, "", source_kind=plan["source_kind"]), plan, outputs, metadata["languages"])
    return 1


def restore_live_plan(client, plan: dict) -> None:
    """Write the live plan of the source again as its newest row, after a failed advanced plan.

    A failed advanced attempt leaves the base publication live. The newest plan row of a
    source names its live output for the `ocr` step, the reuse and the search attribute, so
    the plan of the newest `published` receipt gets a new row with its state.
    """
    rows = client.query("SELECT output_identity FROM processing_output_receipts "
        "WHERE collection_dataset = {cd:String} AND file_hash = {h:String} AND output_kind = 'automatic_ocr' "
        "AND stage = 'published' ORDER BY receipt_version DESC LIMIT 1",
        parameters={"cd": plan["dataset"], "h": plan["file_hash"]}).result_rows
    if not rows or rows[0][0] == plan["plan_digest"]:
        return
    found = client.query("SELECT plan_json, state, has_ocr_output FROM automatic_ocr_plans "
        "WHERE collection_dataset = {cd:String} AND hash = {h:String} AND plan_digest = {p:String} "
        "ORDER BY revision DESC LIMIT 1", parameters={"cd": plan["dataset"], "h": plan["file_hash"], "p": rows[0][0]}).result_rows
    if found and found[0][1] in ("published", "applied"):
        write_plan(client, json.loads(found[0][0]), found[0][1], presence=int(found[0][2]))


def base_publication_content(client, plan: dict) -> tuple[str, list]:
    """`(base_content_digest, page_digests)` of the base output of a plan (`advanced_ocr.base_content`).

    The publication metadata holds them. A publication staged before they existed gets them
    from its staged outputs.
    """
    from tasks.advanced_ocr import base_content
    metadata = client.query("SELECT payload FROM automatic_ocr_output WHERE collection_dataset = {cd:String} "
        "AND hash = {h:String} AND plan_digest = {p:String} AND output_id = 'publication-metadata' "
        "ORDER BY revision DESC LIMIT 1",
        parameters={"cd": plan["dataset"], "h": plan["file_hash"], "p": plan["plan_digest"]}).result_rows
    found = json.loads(metadata[0][0]).get("base_content") if metadata else None
    if found:
        return found["digest"], found["pages"]
    return base_content(publication_sources(plan, read_outputs(client, plan)))


def record_base_publication(client, plan: dict, epoch: int) -> int:
    """Write the base publication record of an applied base plan. An advanced plan writes none."""
    from tasks.advanced_ocr import is_advanced
    from tasks.P3_parse_files.base_publications import write_record
    if is_advanced(plan):
        return 0
    content, pages = base_publication_content(client, plan)
    return write_record(client, plan["dataset"], plan["file_hash"], plan["source_kind"], plan["plan_digest"],
                        int(epoch), content, pages)


def publication_rows(client, dataset, file_hash, source_kind, sources):
    """The `text_content` rows of each OCR source: the pages of an image, or one row for each PDF part."""
    if source_kind == "image":
        return sources
    from tasks.P3_parse_files.parse_common import pdf_text_rows
    from tasks.P3_parse_files.pdf_parts import source_parts, source_ranges
    ranges = [(part["first_page"], part["last_page"]) for part in source_parts(client, dataset, file_hash, source_kind)]
    ranges = ranges or source_ranges(max((int(page) for pages in sources.values() for page, _ in pages), default=0), 1)
    return {source: pdf_text_rows(pages, ranges) for source, pages in sources.items()}


def _publish_serialized(client, params, file, plan, outputs, source_languages):
    """Publish complete text and PDF manifests before retiring obsolete normal variants.

    The write order: the current text, each part, the result row, the dependent deletes,
    the published receipt. Then `verify_live_publication` checks the live part and result
    rows against the plan, and only then `retire_superseded` removes the other labels and the
    surplus parts, and `resolve_marks` resolves the repair marks of the file. A retry of the
    same claimed plan writes the same staged output, so an interrupted publication reaches
    the same end state. A retry that finds the text current writes the part rows again when
    they differ from the plan.

    The EasyOCR output of Advanced OCR is kept (`kept_output`). An advanced plan writes
    only its EasyOCR source, runs the dependent deletes only for it, and keeps the base
    output untouched. It publishes only while its base is still the current publication
    (`require_current_base`). It resolves no repair mark.
    """
    from database.s3 import collection_bucket
    from tasks.advanced_ocr import is_advanced
    from tasks.ocr_repair_marks import resolve_marks
    from tasks.P3_parse_files.parse_common import insert_text_sources
    from tasks.P3_parse_files.insert_batch import current_batch
    from tasks.text_sources import ocr_extracted_by, pdf_ocr_extracted_by
    if require_current_claim(client, plan) > plan["claim_version"]:
        return
    advanced = is_advanced(plan)
    if advanced:
        require_current_base(client, plan)
    keep_sources, keep_pairs = kept_output(client, plan)
    groups = {}
    for output in outputs.values():
        groups.setdefault((output["engine"], output["languages"]), []).append(output)
    sources = {}
    for (engine, languages), values in groups.items():
        extractor = ocr_extracted_by if plan["source_kind"] == "image" else pdf_ocr_extracted_by
        sources[extractor(engine, languages)] = sorted((int(page), text) for value in values for page, text in value["pages"])
    sources = publication_rows(client, params.collection_dataset, file.item_hash, plan["source_kind"], sources)
    layout = part_layout(plan["source_kind"], groups)
    states = client.query("SELECT state, has_ocr_output FROM automatic_ocr_plans WHERE collection_dataset = {cd:String} "
        "AND hash = {h:String} AND plan_digest = {p:String} ORDER BY revision DESC LIMIT 1",
        parameters={"cd": params.collection_dataset, "h": file.item_hash, "p": plan["plan_digest"]}).result_rows
    if states and states[0][0] in ("published", "applied"):
        try:
            verify_text_publication(client, params, file.item_hash, sources)
        except RuntimeError:
            pass
        else:
            try:
                verify_live_publication(client, params, file.item_hash, plan["source_kind"], groups)
            except RuntimeError:
                # The text is current. The part rows, for example of a repaired part, are written again.
                write_parts(client, params, file, plan, groups)
                verify_live_publication(client, params, file.item_hash, plan["source_kind"], groups)
            record_published_claim(client, plan)
            retire_superseded(client, params, file.item_hash, set(sources) | keep_sources, layout, keep_pairs)
            if not advanced:
                resolve_marks(client, params.collection_dataset, file.item_hash, bucket=collection_bucket(params.collectionname))
            supersede_prior_plans(client, plan)
            write_plan(client, plan, states[0][0], presence=int(states[0][1]))
            return
    insert_text_sources(params.collectionname, params.collection_dataset, file.item_hash, sources, languages=source_languages)
    if current_batch() is not None:
        batch = current_batch()
        batch.flush()
        if batch.index in batch.errors:
            raise batch.errors[batch.index]
        batch.finish_file(batch.index)
    verify_text_publication(client, params, file.item_hash, sources)
    write_parts(client, params, file, plan, groups)
    from tasks.P_admin.ocr_languages import EXTRACTED_BY_TABLES
    for table in EXTRACTED_BY_TABLES:
        if table != "text_content":
            client.command(f"DELETE FROM `{table}` WHERE collection_dataset = {{cd:String}} AND file_hash = {{h:String}} "
                "AND extracted_by IN {sources:Array(String)} SETTINGS mutations_sync = 2",
                parameters={"cd": params.collection_dataset, "h": file.item_hash, "sources": sorted(sources)})
    from tasks.P3_parse_files.parse_common import stored_page_bodies
    presence = int(any(bool(list(stored_page_bodies(pages, min_chars=2))) for pages in sources.values()))
    if advanced:
        presence = max(presence, plan_presence(client, plan["dataset"], plan["file_hash"],
                                               plan["advanced"]["previous_plan_digest"]))
    record_published_claim(client, plan)
    write_plan(client, plan, "published", presence=presence)
    verify_live_publication(client, params, file.item_hash, plan["source_kind"], groups)
    retire_superseded(client, params, file.item_hash, set(sources) | keep_sources, layout, keep_pairs)
    if not advanced:
        resolve_marks(client, params.collection_dataset, file.item_hash, bucket=collection_bucket(params.collectionname))
    supersede_prior_plans(client, plan)


def plan_presence(client, cd: str, h: str, plan_digest: str) -> int:
    """The `has_ocr_output` of the newest row of one plan, or 0."""
    rows = client.query("SELECT has_ocr_output FROM automatic_ocr_plans WHERE collection_dataset = {cd:String} "
        "AND hash = {h:String} AND plan_digest = {p:String} ORDER BY revision DESC LIMIT 1",
        parameters={"cd": cd, "h": h, "p": plan_digest}).result_rows
    return int(rows[0][0]) if rows else 0


def require_current_base(client, plan: dict) -> None:
    """Raise `AdvancedBaseChanged` unless the base of an advanced plan is still the current publication.

    It runs under the metadata coordinator before the advanced publication. The newest
    `published` receipt of the source must be the previous publication of the plan, or the
    plan itself after an interrupted publication. The newest base publication record must
    name the base plan and its content digest.
    """
    from tasks.P3_parse_files.base_publications import newest_records
    section = plan["advanced"]
    rows = client.query("SELECT output_identity, receipt_version FROM processing_output_receipts "
        "WHERE collection_dataset = {cd:String} AND file_hash = {h:String} "
        "AND output_kind = 'automatic_ocr' AND stage = 'published' ORDER BY receipt_version DESC LIMIT 1",
        parameters={"cd": plan["dataset"], "h": plan["file_hash"]}).result_rows
    newest = (rows[0][0], int(rows[0][1])) if rows else ("", 0)
    if newest not in ((section["previous_plan_digest"], int(section["previous_epoch"])),
                      (plan["plan_digest"], int(plan["claim_version"]))):
        raise base_changed("Another OCR publication of the source replaced the base of the advanced plan")
    record = newest_records(client, plan["dataset"], [plan["file_hash"]]).get((plan["file_hash"], plan["source_kind"]))
    if not record or (record["base_plan_digest"], record["base_content_digest"]) != (
            section["base_plan_digest"], section["base_content_digest"]):
        raise base_changed("The base publication of the advanced plan changed")


def previous_publication(client, plan: dict) -> dict | None:
    """The plan of the newest `published` receipt of the source before the claim of `plan`, or None."""
    rows = client.query("SELECT output_identity FROM processing_output_receipts "
        "WHERE collection_dataset = {cd:String} AND file_hash = {h:String} AND output_kind = 'automatic_ocr' "
        "AND stage = 'published' AND receipt_version < {e:UInt64} AND output_identity != {p:String} "
        "ORDER BY receipt_version DESC LIMIT 1",
        parameters={"cd": plan["dataset"], "h": plan["file_hash"], "e": int(plan["claim_version"]),
                    "p": plan["plan_digest"]}).result_rows
    return load_plan(client, plan["dataset"], plan["file_hash"], rows[0][0]) if rows else None


def kept_output(client, plan: dict) -> tuple[set, set]:
    """`(labels, pairs)` of the live output that a publication of `plan` keeps beside its own.

    An advanced plan keeps its base output: the labels and the pairs of its base pages. A
    base plan keeps the live EasyOCR output of Advanced OCR that the previous publication
    named (`advanced_ocr.live_advanced`), unless the base itself has a pass of that engine,
    because a source has at most one label for each engine. The kept output is stored in
    the plan as `kept_advanced`, outside its digest, so the next base publication keeps it
    too. A kept pair keeps all its parts and its result row.
    """
    from tasks.advanced_ocr import base_pairs, is_advanced, live_advanced
    from tasks.text_sources import ocr_extracted_by, pdf_ocr_extracted_by
    extractor = ocr_extracted_by if plan["source_kind"] == "image" else pdf_ocr_extracted_by
    if is_advanced(plan):
        pairs = base_pairs(plan)
        return {extractor(engine, languages) for engine, languages in pairs}, pairs
    found = plan.get("kept_advanced")
    if found is None:
        previous = previous_publication(client, plan)
        found = live_advanced(previous) if previous else None
    if not found or any(engine == found["engine"] for engine, _ in base_pairs(plan)):
        plan.pop("kept_advanced", None)
        return set(), set()
    plan["kept_advanced"] = found
    return {extractor(found["engine"], found["languages"])}, {(found["engine"], found["languages"])}


def write_parts(client, params, file, plan, groups):
    """Write the part rows and the result row of each published pass with a searchable PDF."""
    from tasks.P3_parse_files.pdf_parts import store_part, write_row
    for (engine, languages), values in groups.items():
        with_engine = dataclasses.replace(params, engine=engine)
        rows = artifact_rows(plan["source_kind"], values)
        if not rows:
            continue
        waivers = part_waivers(plan["source_kind"], values)
        for value, part, pages in rows:
            part_file = dataclasses.replace(file, source_kind=plan["source_kind"],
                part_index=part["part_index"], first_page=part["first_page"], last_page=part["last_page"])
            store_part(client, with_engine, part_file, languages, key=value.get("blob_key", ""),
                       size=value.get("size_bytes", 0), pages=pages, borrowed=value.get("borrowed", False),
                       waived=waivers.get(int(part["part_index"]), []))
        write_row(client, "pdf_ocr_results", result_row(params.collection_dataset, file.item_hash,
                                                        plan["source_kind"], engine, languages, rows))


def result_row(cd, h, source_kind, engine, languages, rows):
    """The `pdf_ocr_results` row of one published pass and its `artifact_rows`."""
    return dict(collection_dataset=cd, pdf_hash=h, engine=engine, languages=languages, source_kind=source_kind,
                form="overlay", blob_key=rows[0][0].get("blob_key", "") if len(rows) == 1 else "", blob_hash="",
                page_count=max(part["last_page"] for _, part, _ in rows),
                size_bytes=sum(value.get("size_bytes", 0) for value, _, _ in rows),
                run_time_ms=0, part_count=len(rows), text_complete=1)


def part_layout(source_kind, groups):
    """The `(segmentation, part_index)` keys of each published pass with a searchable PDF."""
    from tasks.text_sources import PDF_SEGMENTATION_VERSION
    layout = {}
    for pair, values in groups.items():
        rows = artifact_rows(source_kind, values)
        if rows:
            layout[pair] = {(PDF_SEGMENTATION_VERSION, int(part["part_index"])) for _, part, _ in rows}
    return layout


def live_part_rows(client, cd, h, source_kind, engine, languages):
    """The live `pdf_ocr_parts` rows of one pass, by `(segmentation, part_index)`."""
    return {(int(row[0]), int(row[1])): dict(first_page=int(row[2]), last_page=int(row[3]), blob_key=row[4],
                                               size_bytes=int(row[5]), page_numbers=[int(page) for page in row[6]],
                                               text_layer=int(row[7]), waived_pages=[int(page) for page in row[8]])
            for row in client.query(
                "SELECT segmentation, part_index, first_page, last_page, blob_key, size_bytes, page_numbers, text_layer, "
                "waived_pages "
                "FROM pdf_ocr_parts FINAL WHERE collection_dataset = {cd:String} AND hash = {h:String} "
                "AND source_kind = {k:String} AND engine = {e:String} AND languages = {l:String} AND is_deleted = 0",
                parameters={"cd": cd, "h": h, "k": source_kind, "e": engine, "l": languages}).result_rows}


def live_result_rows(client, cd, h, engine, languages):
    """The live `pdf_ocr_results` rows of one pass."""
    names = ("source_kind", "blob_key", "page_count", "size_bytes", "part_count", "text_complete")
    return [dict(zip(names, row)) for row in client.query(
        "SELECT source_kind, blob_key, page_count, size_bytes, part_count, text_complete FROM pdf_ocr_results FINAL "
        "WHERE collection_dataset = {cd:String} AND pdf_hash = {h:String} AND engine = {e:String} "
        "AND languages = {l:String} AND is_deleted = 0",
        parameters={"cd": cd, "h": h, "e": engine, "l": languages}).result_rows]


def verify_live_publication(client, params, h, source_kind, groups):
    """Require the exact live part and result rows of each published pass. Raise `RuntimeError` otherwise.

    Each part of the plan must have a live row with its range, object key, size, page set,
    waived pages and the current text layer version. A live part with another segmentation or part index is
    surplus. `retire_superseded` removes it after this check.
    """
    from tasks.text_sources import PDF_SEGMENTATION_VERSION, PDF_TEXT_LAYER_VERSION
    cd = params.collection_dataset
    for (engine, languages), values in sorted(groups.items()):
        rows = artifact_rows(source_kind, values)
        if not rows:
            continue
        live = live_part_rows(client, cd, h, source_kind, engine, languages)
        waivers = part_waivers(source_kind, values)
        for value, part, pages in rows:
            expected = dict(first_page=int(part["first_page"]), last_page=int(part["last_page"]),
                            blob_key=value.get("blob_key", ""), size_bytes=int(value.get("size_bytes", 0)),
                            page_numbers=[int(page) for page, _ in pages], text_layer=PDF_TEXT_LAYER_VERSION,
                            waived_pages=sorted(waivers.get(int(part["part_index"]), [])))
            found = live.get((PDF_SEGMENTATION_VERSION, int(part["part_index"])))
            if found != expected:
                raise RuntimeError(f"Automatic OCR part {part['part_index']} of {engine} {languages} differs from "
                                   f"the plan: expected {_part_summary(expected)}, found {_part_summary(found)}")
        wanted = result_row(cd, h, source_kind, engine, languages, rows)
        results = live_result_rows(client, cd, h, engine, languages)
        keys = ("source_kind", "blob_key", "page_count", "size_bytes", "part_count", "text_complete")
        if [{key: row[key] for key in keys} for row in results] != [{key: wanted[key] for key in keys}]:
            raise RuntimeError(f"Automatic OCR result row of {engine} {languages} differs from the plan")


def _part_summary(part):
    if part is None:
        return "no live row"
    return (f"pages {part['first_page']}-{part['last_page']}, key {part['blob_key']}, size {part['size_bytes']}, "
            f"{len(part['page_numbers'])} OCR pages, {len(part['waived_pages'])} waived, layer {part['text_layer']}")


def verify_coverage(plan, outputs):
    """Require exactly one staged result for each required page of each pass. Raise `RuntimeError` otherwise.

    For each `(engine, languages)` of the plan: recognition outputs hold the pages of its
    `passes`, adoption outputs hold the pages of its `adopted` and `retained` entries, and a
    PDF with searchable output has one artifact for each source part. The error names the
    missing, extra and duplicate pages. An advanced plan is checked against its EasyOCR pass.
    """
    from collections import Counter
    from tasks.advanced_ocr import execution_view
    plan = execution_view(plan)
    expected = {}
    for page in plan["pages"]:
        for name, entries in (("recognized", page.get("passes", [])), ("adopted", page.get("adopted", [])),
                              ("adopted", page.get("retained", []))):
            for item in entries:
                expected.setdefault((item["engine"], item["languages"]), dict(recognized=[], adopted=[]))[name].append(
                    int(page["page_id"]))
    found = {}
    for output in outputs.values():
        name = "adopted" if "adopted" in output else "recognized"
        found.setdefault((output["engine"], output["languages"]), dict(recognized=[], adopted=[]))[name].extend(
            int(page) for page, _ in output["pages"])
    problems = []
    for pair in sorted(set(expected) | set(found)):
        for name in ("recognized", "adopted"):
            wanted = Counter((expected.get(pair) or {}).get(name, []))
            actual = Counter((found.get(pair) or {}).get(name, []))
            missing = sorted(set(wanted) - set(actual))
            extra = sorted(set(actual) - set(wanted))
            repeated = sorted(page for page, count in (wanted + actual).items()
                              if wanted.get(page, 0) > 1 or actual.get(page, 0) > 1)
            if missing or extra or repeated:
                problems.append(f"{pair[0]} {pair[1]} {name}: missing pages {missing}, extra pages {extra}, "
                                f"duplicate pages {repeated}")
    if plan["source_kind"] != "image":
        parts = sorted(int(part["part_index"]) for part in plan.get("source_parts") or [])
        groups = {}
        for output in outputs.values():
            groups.setdefault((output["engine"], output["languages"]), []).append(output)
        for pair, values in sorted(groups.items()):
            layers = sorted(int(part["part_index"]) for value, part, _ in artifact_rows(plan["source_kind"], values)
                            if value.get("blob_key"))
            if layers and layers != parts:
                problems.append(f"{pair[0]} {pair[1]} searchable parts {layers}, expected {parts}")
    retained = {int(page["page_id"]) for page in plan["pages"] if page.get("retained")}
    waived = sorted({int(page) for output in outputs.values() for page in output.get("waived", [])} - retained)
    if waived:
        problems.append(f"waived pages {waived} hold no retained text")
    if problems:
        raise RuntimeError("Automatic OCR coverage differs from the plan: " + "; ".join(problems))


def artifact_rows(source_kind, values):
    """One `(artifact output, part, pages)` row for each part of one `(engine, languages)` pair.

    A part with a recognition output and an adoption output has one artifact: the
    assembled adoption artifact, else the recognition artifact. Its pages join the pages of
    both outputs. An image without a searchable PDF has no row.
    """
    if source_kind == "image":
        value = (next((item for item in values if item.get("assembled") and item.get("blob_key")), None)
                 or next((item for item in values if item.get("blob_key")), None))
        if value is None:
            return []
        pages = sorted((int(page), text) for item in values for page, text in item["pages"])
        return [(value, dict(part_index=1, first_page=1, last_page=1), pages)]
    parts = {}
    for value in values:
        parts.setdefault(value["part"]["part_index"], []).append(value)
    rows = []
    for _, members in sorted(parts.items()):
        final = (next((item for item in members if item.get("assembled")), None)
                 or next((item for item in members if item.get("blob_key")), members[0]))
        pages = sorted((int(page), text) for item in members for page, text in item["pages"])
        rows.append((final, final["part"], pages))
    return rows


def part_waivers(source_kind, values) -> dict:
    """The waived pages of each part of one `(engine, languages)` pair, by part index.

    A waived page holds retained text and keeps the source page of the part.
    """
    waivers = {}
    for value in values:
        if value.get("waived"):
            index = 1 if source_kind == "image" else int(value["part"]["part_index"])
            waivers.setdefault(index, set()).update(int(page) for page in value["waived"])
    return {index: sorted(pages) for index, pages in waivers.items()}


def supersede_prior_plans(client, plan):
    """Retain old plan provenance after its normal replacement output publishes."""
    # The newest row of each plan decides its state, so an older `published` row of a
    # superseded plan does not count. The inner read has no plan text, and the outer read
    # takes the text of the chosen rows only.
    rows = client.query("SELECT plan_json, has_ocr_output FROM automatic_ocr_plans "
        "WHERE collection_dataset = {cd:String} AND hash = {h:String} AND (plan_digest, revision) IN ("
        "SELECT plan_digest, max(revision) FROM automatic_ocr_plans "
        "WHERE collection_dataset = {cd:String} AND hash = {h:String} AND plan_digest != {p:String} "
        "GROUP BY plan_digest HAVING argMax(state, revision) IN ('published', 'applied')) LIMIT 1 BY plan_digest",
        parameters={"cd": plan["dataset"], "h": plan["file_hash"], "p": plan["plan_digest"]}).result_rows
    for raw, presence in rows:
        previous = json.loads(raw)
        if int(previous.get("claim_version", 0)) < plan["claim_version"]:
            write_plan(client, previous, "superseded", "replacement_published", int(presence))


def verify_artifacts(collectionname, outputs):
    """Require every staged searchable artifact to exist with its declared size."""
    from database.s3 import collection_bucket, get_s3_client
    bucket = collection_bucket(collectionname)
    for item in outputs:
        if item.get("blob_key"):
            stored = get_s3_client().stat_object(bucket, item["blob_key"])
            if stored.size != item["size_bytes"] or stored.size <= 0:
                raise RuntimeError("Automatic OCR has incomplete stored PDF artifacts")


def verify_text_publication(client, params, h, sources):
    """Require exact current page bodies before publishing the replacement manifest."""
    from tasks.P3_parse_files.parse_common import stored_page_bodies
    for source, pages in sources.items():
        expected = dict(stored_page_bodies(pages, min_chars=2))
        actual = {int(page): text for page, text in client.query(
            "SELECT page_id, argMax(text, version) FROM text_content WHERE collection_dataset = {cd:String} "
            "AND file_hash = {h:String} AND extracted_by = {s:String} GROUP BY page_id",
            parameters={"cd": params.collection_dataset, "h": h, "s": source}).result_rows}
        if actual != expected:
            raise RuntimeError("Automatic OCR has incomplete durable replacement text")


def retire_superseded(client, params, h, keep_sources, keep_parts, keep_pairs=()):
    """Remove obsolete normal output after replacement publication. Keep diagnostic rows.

    `keep_sources` are the published and the kept text labels. `keep_parts` maps each
    published `(engine, languages)` with a searchable PDF to its `(segmentation, part_index)`
    keys. `keep_pairs` are the kept `(engine, languages)` whose result and parts stay as
    they are (`kept_output`). Every other OCR label is deleted. A result and its parts of
    another pair get tombstones, and so do the live parts of a published pair with another
    segmentation or part index. No object is deleted.
    """
    from tasks.P_admin.ocr_languages import EXTRACTED_BY_TABLES
    values = {"cd": params.collection_dataset, "h": h, "keep": sorted(keep_sources)}
    # Raw OCR payloads and automatic plan/output records retain diagnostic provenance.
    for table in EXTRACTED_BY_TABLES:
        client.command(f"DELETE FROM `{table}` WHERE collection_dataset = {{cd:String}} "
            "AND file_hash = {h:String} AND (startsWith(extracted_by, 'ocr_') OR startsWith(extracted_by, 'pdfocr_')) "
            "AND extracted_by NOT IN {keep:Array(String)}", parameters=values)
    pairs = client.query("SELECT engine, languages FROM pdf_ocr_results FINAL "
        "WHERE collection_dataset = {cd:String} AND pdf_hash = {h:String} AND is_deleted = 0", parameters=values).result_rows
    for engine, languages in pairs:
        if (engine, languages) not in keep_parts and (engine, languages) not in set(keep_pairs):
            client.command("INSERT INTO pdf_ocr_parts SELECT * REPLACE (1 AS is_deleted, now64(6) AS updated_at) "
                "FROM pdf_ocr_parts FINAL WHERE collection_dataset = {cd:String} AND hash = {h:String} "
                "AND engine = {e:String} AND languages = {l:String}", parameters=values | {"e": engine, "l": languages})
            client.command("INSERT INTO pdf_ocr_results SELECT * REPLACE (1 AS is_deleted, now64(6) AS updated_at) "
                "FROM pdf_ocr_results FINAL WHERE collection_dataset = {cd:String} AND pdf_hash = {h:String} "
                "AND engine = {e:String} AND languages = {l:String}", parameters=values | {"e": engine, "l": languages})
    for (engine, languages), keys in sorted(keep_parts.items()):
        surplus = client.query("SELECT segmentation, part_index FROM pdf_ocr_parts FINAL "
            "WHERE collection_dataset = {cd:String} AND hash = {h:String} AND engine = {e:String} "
            "AND languages = {l:String} AND is_deleted = 0",
            parameters=values | {"e": engine, "l": languages}).result_rows
        surplus = [(int(segmentation), int(index)) for segmentation, index in surplus
                   if (int(segmentation), int(index)) not in keys]
        if surplus:
            client.command("INSERT INTO pdf_ocr_parts SELECT * REPLACE (1 AS is_deleted, now64(6) AS updated_at) "
                "FROM pdf_ocr_parts FINAL WHERE collection_dataset = {cd:String} AND hash = {h:String} "
                "AND engine = {e:String} AND languages = {l:String} "
                "AND (segmentation, part_index) IN {surplus:Array(Tuple(UInt16, UInt16))}",
                parameters=values | {"e": engine, "l": languages, "surplus": surplus})


@activity.defn
@with_heartbeat
def automatic_ocr_batch(params: StageBatchParams) -> BatchResult:
    """Run bounded files with durable page decisions and resumable output requests.

    A file whose applied publication matches the current inputs is reused (`reuse_publication`).
    """
    from tasks.P3_parse_files.pdf_parts import batch_live
    live = batch_live(params)
    return run_batch("automatic_ocr_batch", params.files, key=lambda file: file.item_hash,
                     size=lambda file: file.file_size_bytes,
                     step=lambda file: execute_file(params, file, reuse=True, live=live),
                     task_name="automatic_ocr")
