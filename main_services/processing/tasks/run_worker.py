"""Temporal worker entry points for processing queues."""

from tasks import temporal_client
import asyncio
import concurrent.futures
import logging
import os
import signal
from datetime import timedelta
from temporalio.worker import (
    FixedSizeSlotSupplier, ResourceBasedSlotConfig, ResourceBasedSlotSupplier,
    ResourceBasedTunerConfig, Worker, WorkerTuner,
)
from temporalio.worker.workflow_sandbox import SandboxedWorkflowRunner, SandboxRestrictions

from .operation_failure_capture import (
    OperationFailureInterceptor, capture_operation_failure,
)
from .host_queue import PINNED_QUEUES, SharedSlots, host_name, pinned
from .payload_guard import PayloadGuardInterceptor
from .task_timing import TaskTimingInterceptor, attach_temporal_client
from .worker_memory import ActivityMemoryInterceptor, watch_memory

log = logging.getLogger(__name__)

#: Every worker fails a workflow on its first attempt when workflow code raises.
#:
#: Without this, a Python exception in workflow code fails only the workflow task, and
#: Temporal 1.23 retries a failed workflow task at once and without a limit. A superclass
#: of `NondeterminismError` is in this list, so a non-determinism error fails the workflow
#: too. A deploy that changes a workflow's code therefore fails the runs of that workflow
#: that are in flight.
WORKFLOW_FAILURE_EXCEPTION_TYPES = [Exception]


def guard_interceptors() -> list:
    """The interceptors that every worker carries after its own ones.

    `PayloadGuardInterceptor` comes after `OperationFailureInterceptor`, so a refused
    workflow result reaches the failure capture as a workflow failure.
    """
    return [PayloadGuardInterceptor(), ActivityMemoryInterceptor()]


#: Graceful shutdown period when `HOOVER4_WORKER_GRACEFUL_SHUTDOWN_SECONDS` says nothing.
#:
#: The SDK's own default is `timedelta()` -- ZERO -- which means a worker that is told to
#: stop kills its in-flight activities where they stand. The server does not find out
#: until each one's heartbeat deadline expires, and every one of them then comes back as
#: a timeout against a retry budget that was never meant to absorb a deploy. That is not
#: a hypothetical: one restart under load produced 87 activity timeouts and left 14
#: documents permanently without embeddings on a plan that reported success.
DEFAULT_GRACEFUL_SHUTDOWN_SECONDS = 60


def graceful_shutdown_timeout() -> timedelta:
    """How long in-flight activities get before cancellation, from the environment.

    The container's own stop grace period is derived from the same ini key, with a
    margin on top. Do not raise this by editing a literal here: a graceful period longer
    than the container's grace period is false, because the runtime sends SIGKILL first.
    """
    raw = os.environ.get("HOOVER4_WORKER_GRACEFUL_SHUTDOWN_SECONDS", "").strip()
    seconds = DEFAULT_GRACEFUL_SHUTDOWN_SECONDS
    if raw:
        try:
            seconds = max(0, int(raw))
        except ValueError:
            log.warning(
                "HOOVER4_WORKER_GRACEFUL_SHUTDOWN_SECONDS is not a number: %r", raw)
    return timedelta(seconds=seconds)


#: The worker settings that a tuner replaces.
_SLOT_KEYS = ("max_concurrent_activities", "max_concurrent_workflow_tasks",
              "max_concurrent_local_activities")


def _activity_supplier(slots: int, shared: bool):
    """The activity slots of one queue.

    ``HOOVER4_SLOT_TUNER=resource`` hands out between 1 and ``slots`` slots, fewer when
    the memory or the CPU use of the system is above ``HOOVER4_TUNER_TARGET_MEMORY`` or
    ``HOOVER4_TUNER_TARGET_CPU``. In a Kata pod the system is the VM of the pod. The
    resource supplier reads the system use, so two workers of one process see the same
    load. Otherwise a fixed count, which two workers of one queue share.
    """
    if os.getenv("HOOVER4_SLOT_TUNER", "").strip() == "resource":
        targets = ResourceBasedTunerConfig(
            target_memory_usage=float(os.getenv("HOOVER4_TUNER_TARGET_MEMORY", "0.8")),
            target_cpu_usage=float(os.getenv("HOOVER4_TUNER_TARGET_CPU", "0.9")))
        return ResourceBasedSlotSupplier(
            ResourceBasedSlotConfig(minimum_slots=1, maximum_slots=slots), targets)
    return SharedSlots(slots) if shared else FixedSizeSlotSupplier(slots)


def tuned_workers(workers) -> list:
    """Rebuild the workers with a tuner, and add the host queue worker of each pinned queue.

    A worker keeps its configured concurrency as the most activity slots. With
    ``HOOVER4_HOST_QUEUE`` set, a worker of a queue in ``PINNED_QUEUES`` gets a second
    worker on the host queue, with the activities only, and both share the slots. Without
    the host name and without the resource tuner, the workers stay as they are.
    """
    host = host_name()
    resource = os.getenv("HOOVER4_SLOT_TUNER", "").strip() == "resource"
    out = []
    for worker in workers:
        twin = bool(host) and worker.task_queue in PINNED_QUEUES
        if not (twin or resource):
            out.append(worker)
            continue
        config = worker.config()
        slots = config.get("max_concurrent_activities") or 100
        tuner = WorkerTuner.create_composite(
            workflow_supplier=FixedSizeSlotSupplier(config.get("max_concurrent_workflow_tasks") or 100),
            activity_supplier=_activity_supplier(slots, twin),
            local_activity_supplier=FixedSizeSlotSupplier(config.get("max_concurrent_local_activities") or 100))
        for key in _SLOT_KEYS:
            config.pop(key, None)
        config["tuner"] = tuner
        out.append(Worker(**config))
        if twin and config.get("activities"):
            out.append(Worker(**{**config, "task_queue": pinned(worker.task_queue, host),
                                 "workflows": [], "max_cached_workflows": 0}))
    return out


#: The slot gauges of the SDK. install_slot_metrics() sets it, and log_slots() reads it.
_SLOT_METRICS = None
_SLOT_GAUGES = ("temporal_worker_task_slots_available", "temporal_worker_task_slots_used")
# The resource gauges of the SDK have no "temporal_" prefix.
_RESOURCE_GAUGES = ("resource_slots_mem_usage", "resource_slots_cpu_usage")


def install_slot_metrics() -> None:
    """With the resource tuner, keep the SDK metrics of this process in a buffer.

    Call it before the first client connects, because the client uses the default
    runtime. log_slots() then logs the slot gauges, so the log shows the tuner change the
    slots.
    """
    global _SLOT_METRICS
    if os.getenv("HOOVER4_SLOT_TUNER", "").strip() != "resource" or _SLOT_METRICS is not None:
        return
    from temporalio.runtime import MetricBuffer, Runtime, TelemetryConfig
    _SLOT_METRICS = MetricBuffer(100_000)
    Runtime.set_default(Runtime(telemetry=TelemetryConfig(metrics=_SLOT_METRICS)), error_if_already_set=False)


async def log_slots(name: str, interval_seconds: float = 60) -> None:
    """Log the changed activity slot gauges once in each interval.

    The resource-based supplier publishes the used slots and the memory and CPU use that
    it reads, but no available slots.
    """
    last: dict = {}
    while _SLOT_METRICS is not None:
        await asyncio.sleep(interval_seconds)
        current = dict(last)
        for update in _SLOT_METRICS.retrieve_updates():
            metric = update.metric.name
            if metric in _SLOT_GAUGES and update.attributes.get("worker_type") == "ActivityWorker":
                current[update.attributes.get("task_queue", ""), metric.rsplit("_", 1)[1]] = update.value
            elif metric in _RESOURCE_GAUGES:
                current["", metric] = update.value
        if current == last:
            continue
        usage = ", ".join(f"{metric.split('_')[-2]} {current[key]:.0f} %" for key in sorted(current)
                          if key[0] == "" for metric in [key[1]])
        for queue in sorted({q for q, _ in current if q}):
            text = f"{current.get((queue, 'used'))} used"
            if current.get((queue, "available")) is not None:
                text += f", {current[queue, 'available']} available"
            log.info("%s: activity slots of %s: %s%s", name, queue, text, f" ({usage})" if usage else "")
        last = current


async def run_until_signalled(*workers: Worker) -> None:
    """Run workers until they finish or the process is asked to stop.

    `Worker.run()` returns when `shutdown()` is called, and nothing calls it unless
    something listens for the signal. Without this, SIGTERM kills the interpreter
    mid-activity and the graceful period configured on the worker never happens --
    the setting is present, correct and unreachable.

    Variadic because one process may serve several queues, and a per-worker handler
    would not do: `add_signal_handler` REPLACES the handler for a signal rather than
    adding to it, so the last worker to install one would be the only one ever told to
    drain and the others would be killed mid-activity. One handler stops all of them.

    Both SIGTERM (what a container runtime sends) and SIGINT (Ctrl-C) are handled, and
    a second signal is left to the default disposition so an operator can still force
    the issue.
    """
    from tasks.red_flags import load_calibration
    load_calibration()
    workers = tuned_workers(workers)
    loop = asyncio.get_running_loop()
    name = ", ".join(w.task_queue for w in workers)
    stopping = False

    def request_shutdown(signum: int) -> None:
        nonlocal stopping
        if stopping:
            return
        stopping = True
        log.info("%s: %s received, draining in-flight activities",
                 name, signal.Signals(signum).name)
        loop.remove_signal_handler(signum)
        for worker in workers:
            loop.create_task(worker.shutdown())

    for signum in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(signum, request_shutdown, signum)
        except (NotImplementedError, RuntimeError):
            # No signal handling on this loop (a non-main thread, or a platform
            # without it). The worker still runs; it just dies abruptly.
            log.warning("%s: cannot install a %s handler", name, signum)

    # The memory and slot logs run beside the workers and stop when they have shut down.
    memory = loop.create_task(watch_memory(name))
    slots = loop.create_task(log_slots(name))
    try:
        await asyncio.gather(*(worker.run() for worker in workers))
    finally:
        memory.cancel()
        slots.cancel()
    log.info("%s: shut down", name)


def sandboxed_runner() -> SandboxedWorkflowRunner:
    """The workflow sandbox, with this repo's own packages passed through.

    The sandbox re-imports a workflow's module graph for every workflow INSTANCE it
    creates, and this pipeline creates one per file. Passing `tasks` and `database`
    through takes that from ~1.5 ms to ~0.2 ms per instance, and it costs no safety
    that was being relied on: every workflow module already wraps its own imports in
    `workflow.unsafe.imports_passed_through()`, so these modules were never being
    re-imported for isolation -- only for nothing. The sandbox keeps doing its real job,
    which is catching non-deterministic use of the standard library.
    """
    return SandboxedWorkflowRunner(
        restrictions=SandboxRestrictions.default.with_passthrough_modules(
            "tasks", "database",
        )
    )


def worker_concurrency(name: str, default: int) -> int:
    """Activity slots for one worker tier, from `HOOVER4_<NAME>_CONCURRENCY`.

    The defaults below are shaped by what each tier is waiting on, not by the host: tika
    holds a subprocess helper per slot, and the NLP and embed tiers pipeline HTTP against
    a remote GPU that has its own admission control -- more slots there only deepen a
    queue somebody else is already bounding.

    The `ocr_pdf` tier sizes `processing-ocr-pdf-queue`. Each of its slots is one request to
    hoover4-ocr-pdf, and deploy.py renders it from the same key as the builder's own slots,
    so the worker never sends the builder more requests than it runs.

    The common tier is the one to be careful with. Its slots multiply by the process
    count, and each slot's work is not one thread: a single detection forks several
    `file` processes and runs an ONNX model. Measured on a sixteen-core host, 4 processes
    of 8 slots demanded 22 cores during the parse burst -- the activities do not fail
    there, they just all take twice as long and the box has nothing left for anything
    else. Prefer more processes with fewer slots each: it is the same admission width
    with less contention inside any one interpreter.
    """
    import os
    raw = os.environ.get("HOOVER4_%s_CONCURRENCY" % name.upper(), "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        log.warning("HOOVER4_%s_CONCURRENCY is not a number: %r", name.upper(), raw)
        return default
    return max(1, value)


#: Common-worker processes when `HOOVER4_COMMON_WORKERS` says nothing.
#:
#: Deliberately a CONSTANT and not a function of `os.cpu_count()`. The fleet's cost is
#: memory, not cores -- every process carries its own interpreter and its own Magika
#: model -- so a core-derived number quietly multiplies memory on a large host and
#: busts the container's limit there while looking fine on a laptop. The number that
#: decides CPU load is this times `common_concurrency`, and both are explicit for the
#: same reason: the two together are what has to fit the box, and neither is safe to
#: infer from the other.
DEFAULT_COMMON_WORKERS = 10


def common_worker_processes() -> int:
    """How many common-worker processes to spawn: `HOOVER4_COMMON_WORKERS`, else 10."""
    import os
    raw = os.environ.get("HOOVER4_COMMON_WORKERS", "").strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            log.warning("HOOVER4_COMMON_WORKERS is not a number: %r", raw)
    return DEFAULT_COMMON_WORKERS


#: Index-worker processes when `HOOVER4_INDEXING_WORKERS` says nothing. Each process
#: serves `processing-indexing-queue` with `indexing_concurrency` slots, 1 by default.
#: The email graph runs in its own process, so an index process holds one writer chunk
#: or one dataset-wide activity at a time.
DEFAULT_INDEXING_WORKERS = 4


def indexing_worker_processes() -> int:
    """How many index-worker processes to spawn: `HOOVER4_INDEXING_WORKERS`, else 4."""
    import os
    raw = os.environ.get("HOOVER4_INDEXING_WORKERS", "").strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            log.warning("HOOVER4_INDEXING_WORKERS is not a number: %r", raw)
    return DEFAULT_INDEXING_WORKERS


def common_max_cached_workflows() -> int:
    """Cached workflow runs for each common worker: `HOOVER4_COMMON_MAX_CACHED_WORKFLOWS`.

    deploy.py renders it from `common_max_cached_workflows`, default 100. Unset means the
    same 100. The SDK's own default of 1000 applies only when a Worker is given no value.
    """
    import os
    raw = os.environ.get("HOOVER4_COMMON_MAX_CACHED_WORKFLOWS", "").strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            log.warning("HOOVER4_COMMON_MAX_CACHED_WORKFLOWS is not a number: %r", raw)
    return 100


async def _probe_embeddings_at_startup(worker_name: str) -> None:
    """Record what the embeddings endpoint actually serves, before taking any work.

    The probe used to run only when a human or `verify-stack.sh` invoked
    `main.py probe-embeddings`. That made a model change a two-step operation where the
    second step was undocumented and commonly forgotten: every consumer correctly refuses
    while `embeddings_serving_model` is stale or missing (P5, P6's vector indexer,
    collection search), so the stack sat there refusing until someone remembered. The
    refusal being *correct* is exactly what made it hard to diagnose.

    Off the event loop because the probe is synchronous `requests`, and non-fatal because
    a worker that will not boot without the GPU tier is worse than one that boots and
    refuses one stage. Only the two workers that consume the value probe; the others have
    no business talking to the GPU tier at startup.
    """
    from .remote import record_embeddings_probe

    probed = await asyncio.to_thread(record_embeddings_probe)
    if probed is None:
        log.info("%s: no embeddings probe recorded at startup", worker_name)


async def run_common_worker():
    # Localized imports for common worker only
    from .P0_scan_disk.activities import (
        plan_folder_ranges, scan_folder_range, scan_folder_range_v2,
        reconcile_deleted_files,
    )
    from .P0_scan_disk.workflows import IngestAndProcessDataset, IngestDiskDataset, HandleFolders
    from .P_upload.activities import (
        cancel_upload_operation, finish_upload_batches, ingest_upload_paths,
        open_upload_operation, settle_upload_operation, upload_batch_limits,
        upload_operation_state,
    )
    from .P_upload.workflows import IngestUploadBatches, UploadQueue
    from .P1_compute_plans.activities import count_new_blobs, compute_plans
    from .P1_compute_plans.workflows import ComputePlans
    from .host_queue import claim_plan_host, host_queue_alive
    from .P2_execute_plan.activities import (
        list_pending_plans,
        get_plan_items_metadata,
        download_plan_files,
        cleanup_plan_dir,
        mark_plan_finished,
        ensure_temp_dir_exists,
        record_processing_error_groups,
        record_processing_errors,
    )
    from .P2_execute_plan.workflows import (
        ExecutePlans,
        ExecuteSinglePlan,
        ProcessItemsBatched,
    )
    from .P3_parse_files.parse_archives import extract_archive_batch, split_set_sizes
    from .P3_parse_files.parse_email import parse_email_headers_batch, extract_email_attachments_batch
    from .P3_parse_files.document_dates import resolve_document_dates
    from .P3_parse_files.parse_text import extract_plaintext_batch
    from .P3_parse_files.parse_office_xml import parse_office_xml_batch
    from .P3_parse_files.parse_table import parse_table_batch
    from .P3_parse_files.parse_mime import detect_mime_batch
    from .P3_parse_files.parse_pdf import pdf_metadata_batch, pdf_extract_batch
    from .P3_parse_files.pdf_parts import (
        pdf_prepare_batch, pdf_ocr_finalize_batch, pdf_prepare_compact_batch, pdf_ocr_finalize_cursor, pdf_prepare_automatic_batch,
    )
    from .P3_parse_files.pdf_cursor import PdfPartGroup
    from .P3_parse_files.parse_image import parse_image_metadata_batch
    from .P3_parse_files.image_preview import make_image_preview_batch
    from .P3_parse_files.parse_audio import parse_audio_metadata_batch
    from .P3_parse_files.parse_video import video_batch
    from .P3_parse_files.member_scan import scan_container_folders
    from .plan_utils import fetch_plan_hashes
    from .P4_extract_entities.workflows import ExtractEntitiesForPlan, ScanRegexEntitiesForPlan
    from .P4_extract_entities.scan_regex_entities import scan_regex_entities_for_hashes
    from .P5_chunk_embed.workflows import ChunkEmbedForPlan
    from .P6_index_data.workflows import IndexDatasetPlan, RefreshDocumentLocations
    from .P_admin.automatic_ocr import (list_automatic_ocr_files, select_automatic_ocr_retry, verify_automatic_ocr_files,
                                        verify_ingested_automatic_ocr, verify_retried_automatic_ocr)
    from .P_admin.activities import (
        collect_eta_samples,
        drop_collection_database,
        ensure_collection_database,
        purge_dataset_from_clickhouse,
        purge_dataset_from_manticore,
        find_dataset_without_subtree_stats,
        recompute_shard_ledger_activity,
        sweep_chat_artifacts,
        sweep_orphan_table_cells,
    )
    from .P_admin.rerun_selection import (
        reconcile_selected_errors,
        select_historical_errors,
    )
    from .P_admin.collection_backfill import (
        clear_unattributed_entities,
        list_finished_plans,
    )
    from .P_admin.ocr_languages import (
        begin_ocr_language_job,
        delete_orphaned_derived_pdfs,
        purge_dropped_ocr_variants,
        reopen_plans_for_ocr_change,
        report_ocr_language_progress,
    )
    from .P_admin.ocr_rerun import (
        list_ocr_run_plans,
        load_ocr_run_plan,
        prepare_ocr_run_plan,
        load_ocr_run_plan_page,
        settle_ocr_run_targets_diagnostic,
        ocr_text_pending_index,
        record_ocr_run_targets,
        reopen_plans_for_ocr_rerun,
        settle_ocr_run_targets,
        verify_ocr_run_completion,
        remove_pdf_members,
    )
    from .P_admin.workflows import (
        ChangeOcrLanguages,
        OcrRunPlan,
        RerunOcr,
        CollectEtaSamples,
        DropCollectionDatabase,
        FillVfsSubtreeStats,
        EnsureCollectionDatabase,
        PurgeDataset,
        SweepChatArtifacts,
    )
    from .P3_parse_files.table_generations import TableGenerationCommand
    from .P3_parse_files.archive_reconciliation import reconcile_archive_descendants
    from .P_admin.updates.archive_members import restore_archive_members, finish_archive_members
    from .P_admin.updates.entities import list_entity_update_hashes
    from .P_admin.updates.table_receipts import record_table_update_receipts
    from .P_admin.updates.activities import (
        apply_search_schema,
        begin_update_step,
        check_processing_updates,
        finish_update_step,
        list_update_vector_plans,
        list_update_table_plans,
        list_update_text_row_plans,
        reparse_update_tables,
        restore_missing_image_previews,
        prepare_table_update,
        list_update_virus_plans,
        list_virus_attribute_plans,
        list_update_detection_plans,
        obsolete_ocr_variants,
        refresh_update_checks,
        report_update_progress,
        settle_update_step,
        snapshot_processing_update,
        submit_automatic_update,
        update_operation_state,
        operation_start_params,
        update_windows,
    )
    from .P_admin.updates.pdf_text_layer import scan_pdf_text_layers
    from .P_admin.updates.search_terms import compare_search_terms_field
    from .P_admin.updates.text_rows import rewrite_text_rows
    from .service_readiness import probe_capability_readiness
    from .P_admin.updates.workflows import (
        COORDINATOR_ID,
        ProcessingUpdates,
        RunProcessingUpdate,
        UpdateDatasetVectors,
        UpdateDatasetTextRows,
        UpdateDatasetTables,
        UpdateDatasetEntities,
        UpdateDatasetImagePreviews,
        UpdateDatasetArchiveMembers,
        UpdateDatasetVirusScan,
        UpdateDatasetOcrDetection,
    )
    from .stage_versions import register_stage_versions
    from .visibility import ensure_search_attributes

    log.info("Starting common worker...")
    client = await temporal_client.connect()
    await ensure_search_attributes(client)

    # Self-scheduling ETA sampler for the admin processing page. A singleton:
    # two common workers race to (re-)assert it at startup, and
    # WorkflowAlreadyStartedError is the loser's normal outcome.
    import temporalio.common
    import temporalio.exceptions
    try:
        await client.start_workflow(
            CollectEtaSamples.run,
            id="collect-eta-samples",
            task_queue="processing-common-queue",
            id_reuse_policy=temporalio.common.WorkflowIDReusePolicy.ALLOW_DUPLICATE,
            id_conflict_policy=temporalio.common.WorkflowIDConflictPolicy.USE_EXISTING,
        )
    except temporalio.exceptions.WorkflowAlreadyStartedError:
        pass

    # Daily chat-artifact clean-up. Same singleton pattern, same reason: two common
    # workers race to assert it and the loser's error is the normal outcome.
    try:
        await client.start_workflow(
            SweepChatArtifacts.run,
            id="sweep-chat-artifacts",
            task_queue="processing-common-queue",
            id_reuse_policy=temporalio.common.WorkflowIDReusePolicy.ALLOW_DUPLICATE,
            id_conflict_policy=temporalio.common.WorkflowIDConflictPolicy.USE_EXISTING,
        )
    except temporalio.exceptions.WorkflowAlreadyStartedError:
        pass

    # The stage versions of this code, before the coordinator compares them. A restart
    # without a version change inserts nothing.
    log.info("Recorded %d new stage versions", register_stage_versions())

    # The processing update coordinator. Same singleton pattern. Starting it starts no
    # update operation: its first pass only compares the stored state. The `upgrade`
    # signal moves a run that started before the update tracks onto the tracks.
    try:
        await client.start_workflow(
            ProcessingUpdates.run,
            id=COORDINATOR_ID,
            task_queue="processing-common-queue",
            id_reuse_policy=temporalio.common.WorkflowIDReusePolicy.ALLOW_DUPLICATE,
            id_conflict_policy=temporalio.common.WorkflowIDConflictPolicy.USE_EXISTING,
            start_signal="request_check",
            start_signal_args=[{"upgrade": True}],
        )
    except temporalio.exceptions.WorkflowAlreadyStartedError:
        pass

    # The folder counts step of the processing updates replaces the subtree value fill.
    # A running fill singleton is cancelled. Its type stays registered for replay.
    try:
        await client.get_workflow_handle("fill-vfs-subtree-stats").cancel()
    except Exception:  # noqa: BLE001 - absent or already closed
        pass

    CONCURRENCY = worker_concurrency("common", 3)
    with concurrent.futures.ThreadPoolExecutor(max_workers=CONCURRENCY) as activity_executor:
        worker = Worker(
          client,
          interceptors=[TaskTimingInterceptor(), OperationFailureInterceptor(), *guard_interceptors()],
          workflow_runner=sandboxed_runner(),
          task_queue="processing-common-queue",
          graceful_shutdown_timeout=graceful_shutdown_timeout(),
          workflow_failure_exception_types=WORKFLOW_FAILURE_EXCEPTION_TYPES,
          max_cached_workflows=common_max_cached_workflows(),
          workflows=[
            IngestDiskDataset,
            IngestAndProcessDataset,
            HandleFolders,
            UploadQueue,
            IngestUploadBatches,
            ComputePlans,
            ExecutePlans,
            ExecuteSinglePlan,
            ProcessItemsBatched,
            PdfPartGroup,
            ExtractEntitiesForPlan,
            ScanRegexEntitiesForPlan,
            ChunkEmbedForPlan,
            IndexDatasetPlan,
            RefreshDocumentLocations,
            EnsureCollectionDatabase,
            DropCollectionDatabase,
            PurgeDataset,
            ChangeOcrLanguages,
            RerunOcr,
            OcrRunPlan,
            CollectEtaSamples,
            SweepChatArtifacts,
            FillVfsSubtreeStats,
            ProcessingUpdates,
            RunProcessingUpdate,
            UpdateDatasetVectors,
            UpdateDatasetTextRows,
            UpdateDatasetTables,
            UpdateDatasetEntities,
            UpdateDatasetImagePreviews,
            UpdateDatasetArchiveMembers,
            TableGenerationCommand,
            UpdateDatasetVirusScan,
            UpdateDatasetOcrDetection,
          ],
          activities=[verify_ingested_automatic_ocr, list_automatic_ocr_files, verify_automatic_ocr_files,
            plan_folder_ranges,
            # The first version stays registered for histories recorded before the
            # `scan-folder-range-names` patch of `HandleFolders`.
            scan_folder_range,
            scan_folder_range_v2,
            reconcile_deleted_files,

            # The upload queue and the targeted upload ingest.
            open_upload_operation,
            upload_operation_state,
            settle_upload_operation,
            cancel_upload_operation,
            upload_batch_limits,
            ingest_upload_paths,
            finish_upload_batches,
            count_new_blobs,
            compute_plans,
            list_pending_plans,
            get_plan_items_metadata,
            download_plan_files,
            cleanup_plan_dir,
            claim_plan_host,
            host_queue_alive,
            mark_plan_finished,
            ensure_temp_dir_exists,
            record_processing_error_groups,
            record_processing_errors,
            resolve_document_dates,

            # The stage activities of the group workflow on this queue. Each one runs
            # its per-file function for every file of its stage.
            detect_mime_batch,
            extract_plaintext_batch,
            parse_office_xml_batch,
            parse_table_batch,
            parse_image_metadata_batch,
            make_image_preview_batch,
            parse_audio_metadata_batch,
            parse_email_headers_batch,
            extract_email_attachments_batch,
            extract_archive_batch,
            split_set_sizes,
            pdf_metadata_batch,
            pdf_extract_batch,
            pdf_prepare_automatic_batch, pdf_prepare_batch,
            pdf_prepare_compact_batch,
            pdf_ocr_finalize_batch,
            pdf_ocr_finalize_cursor,
            video_batch,
            scan_container_folders,
            reconcile_archive_descendants,

            # Regex entity scanning: CPU work in another container, so it pipelines
            # HTTP here and belongs on the common queue rather than on the NLP tier's.
            scan_regex_entities_for_hashes,

            # Shared plan helpers
            fetch_plan_hashes,

            # P_admin collection database lifecycle
            ensure_collection_database,
            drop_collection_database,
            purge_dataset_from_manticore,
            purge_dataset_from_clickhouse,
            recompute_shard_ledger_activity,
            sweep_orphan_table_cells,
            collect_eta_samples,
            sweep_chat_artifacts,
            find_dataset_without_subtree_stats,

            # P_admin change_ocr_languages apply job
            begin_ocr_language_job,
            report_ocr_language_progress,
            reopen_plans_for_ocr_change,
            purge_dropped_ocr_variants,
            delete_orphaned_derived_pdfs,

            # P_admin rerun_ocr
            reopen_plans_for_ocr_rerun,
            record_ocr_run_targets,
            list_ocr_run_plans,
            load_ocr_run_plan,
            prepare_ocr_run_plan,
            load_ocr_run_plan_page,
            settle_ocr_run_targets_diagnostic,
            settle_ocr_run_targets,
            ocr_text_pending_index,
            verify_ocr_run_completion,
            remove_pdf_members,

            select_historical_errors,
            reconcile_selected_errors,
            select_automatic_ocr_retry,
            verify_retried_automatic_ocr,
            clear_unattributed_entities,
            list_finished_plans,

            capture_operation_failure,

            # Processing updates
            check_processing_updates,
            submit_automatic_update,
            update_operation_state,
            operation_start_params,
            update_windows,
            snapshot_processing_update,
            begin_update_step,
            settle_update_step,
            finish_update_step,
            report_update_progress,
            refresh_update_checks,
            obsolete_ocr_variants,
            apply_search_schema,
            list_update_vector_plans,
            list_update_table_plans,
            list_update_text_row_plans,
            reparse_update_tables,
            restore_missing_image_previews,
            restore_archive_members,
            finish_archive_members,
            prepare_table_update,
            rewrite_text_rows,
            record_table_update_receipts,
            list_entity_update_hashes,
            list_update_virus_plans,
            list_virus_attribute_plans,
            list_update_detection_plans,
            scan_pdf_text_layers,
            compare_search_terms_field,
            probe_capability_readiness,
          ],
          activity_executor=activity_executor,
          max_concurrent_activities=CONCURRENCY,
          max_concurrent_workflow_tasks=CONCURRENCY*2,
          max_concurrent_local_activities=CONCURRENCY*2,
          max_concurrent_activity_task_polls=CONCURRENCY*2,
          max_concurrent_workflow_task_polls=CONCURRENCY*2,
        )
        await run_until_signalled(worker)


async def run_tika_worker():
    # Localized import for Tika-only worker
    from .P3_parse_files.parse_tika import tika_text_batch
    from .visibility import ensure_search_attributes

    log.info("Starting Tika worker...")
    client = await temporal_client.connect()
    await ensure_search_attributes(client)
    CONCURRENCY = worker_concurrency("tika", 4)
    with concurrent.futures.ThreadPoolExecutor(max_workers=CONCURRENCY) as activity_executor:
        worker = Worker(
          client,
          interceptors=[TaskTimingInterceptor(), *guard_interceptors()],
          workflow_runner=sandboxed_runner(),
          task_queue="processing-tika-queue",
          graceful_shutdown_timeout=graceful_shutdown_timeout(),
          workflow_failure_exception_types=WORKFLOW_FAILURE_EXCEPTION_TYPES,
          workflows=[],
          activities=[tika_text_batch],
          activity_executor=activity_executor,
          max_concurrent_activities=CONCURRENCY,
          max_concurrent_workflow_tasks=CONCURRENCY*2,
          max_concurrent_local_activities=CONCURRENCY*2,
          max_concurrent_activity_task_polls=CONCURRENCY*2,
          max_concurrent_workflow_task_polls=CONCURRENCY*2,
        )
        await run_until_signalled(worker)


async def run_clamav_worker():
    """The antivirus tier on `processing-clamav-queue`. It runs whether the scan is on or
    off, so the queue always has a poller: with the scan off, each file gets a skipped
    attempt without a request. Its slots equal the scanner's own concurrency."""
    from .P3_parse_files.scan_virus import clamav_scan_batch
    from .P_admin.updates.activities import scan_update_files
    from .visibility import ensure_search_attributes

    log.info("Starting ClamAV worker...")
    client = await temporal_client.connect()
    await ensure_search_attributes(client)
    CONCURRENCY = worker_concurrency("clamav", 4)
    with concurrent.futures.ThreadPoolExecutor(max_workers=CONCURRENCY) as activity_executor:
        worker = Worker(
          client,
          interceptors=[TaskTimingInterceptor(), *guard_interceptors()],
          workflow_runner=sandboxed_runner(),
          task_queue="processing-clamav-queue",
          graceful_shutdown_timeout=graceful_shutdown_timeout(),
          workflow_failure_exception_types=WORKFLOW_FAILURE_EXCEPTION_TYPES,
          workflows=[],
          activities=[clamav_scan_batch, scan_update_files],
          activity_executor=activity_executor,
          max_concurrent_activities=CONCURRENCY,
          max_concurrent_workflow_tasks=CONCURRENCY*2,
          max_concurrent_local_activities=CONCURRENCY*2,
          max_concurrent_activity_task_polls=CONCURRENCY*2,
          max_concurrent_workflow_task_polls=CONCURRENCY*2,
        )
        await run_until_signalled(worker)


async def run_ocr_worker():
    # Localized import for the OCR worker. The queues are engine-neutral
    # (`processing-ocr-queue`, not `processing-easyocr-queue`) because OCR is several
    # engines behind one HTTP contract, and a queue named after one of them would have to
    # be renamed again, which costs a full reset every time.
    #
    # Image OCR and searchable-PDF assembly are one OCR tier on two queues, served by two
    # Worker objects in this process. A PDF batch holds its slot for every file of its
    # group, and each file is one request to hoover4-ocr-pdf. On one shared queue, PDF
    # batches that waited for the builder kept image OCR from starting. The PDF queue has
    # as many slots as the builder, so the worker never sends it more requests than it
    # runs. The image slots and the builder slots together must stay under the Tesseract
    # admission, which deploy.py checks.
    from .P_admin.automatic_ocr import run_automatic_ocr_files
    from .P3_parse_files.automatic_ocr import automatic_ocr_batch
    from .P3_parse_files.ocr_detection import detect_ocr_text_batch
    from .P3_parse_files.parse_ocr import run_ocr_batch
    from .P3_parse_files.parse_ocr_pdf import run_ocr_pdf_batch
    from .P3_parse_files.pdf_parts import run_ocr_pdf_parts_batch, run_ocr_pdf_part_cursor
    from .P_admin.updates.activities import detect_update_files
    from .P3_parse_files.image_pdf import make_image_pdf_batch
    from .visibility import ensure_search_attributes

    log.info("Starting OCR worker...")
    client = await temporal_client.connect()
    await ensure_search_attributes(client)
    image_slots = worker_concurrency("ocr", 4)
    pdf_slots = worker_concurrency("ocr_pdf", 2)
    preview_slots = worker_concurrency("pdf_preview", 2)
    with concurrent.futures.ThreadPoolExecutor(max_workers=image_slots) as image_executor, \
            concurrent.futures.ThreadPoolExecutor(max_workers=pdf_slots) as pdf_executor, \
            concurrent.futures.ThreadPoolExecutor(max_workers=preview_slots) as preview_executor:
        image_worker = Worker(
          client,
          interceptors=[TaskTimingInterceptor(), *guard_interceptors()],
          workflow_runner=sandboxed_runner(),
          task_queue="processing-ocr-queue",
          graceful_shutdown_timeout=graceful_shutdown_timeout(),
          workflow_failure_exception_types=WORKFLOW_FAILURE_EXCEPTION_TYPES,
          workflows=[],
          # run_ocr_pdf_batch stays on this queue for the batches that groups scheduled
          # here before the PDF queue existed, and for their retries.
          activities=[run_automatic_ocr_files, automatic_ocr_batch, run_ocr_batch, run_ocr_pdf_batch, detect_ocr_text_batch, detect_update_files],
          activity_executor=image_executor,
          max_concurrent_activities=image_slots,
          max_concurrent_workflow_tasks=image_slots*2,
          max_concurrent_local_activities=image_slots*2,
          max_concurrent_activity_task_polls=image_slots*2,
          max_concurrent_workflow_task_polls=image_slots*2,
        )
        pdf_worker = Worker(
          client,
          interceptors=[TaskTimingInterceptor(), *guard_interceptors()],
          workflow_runner=sandboxed_runner(),
          task_queue="processing-ocr-pdf-queue",
          graceful_shutdown_timeout=graceful_shutdown_timeout(),
          workflow_failure_exception_types=WORKFLOW_FAILURE_EXCEPTION_TYPES,
          workflows=[],
          activities=[run_ocr_pdf_batch, run_ocr_pdf_parts_batch, run_ocr_pdf_part_cursor, make_image_pdf_batch],
          activity_executor=pdf_executor,
          max_concurrent_activities=pdf_slots,
          max_concurrent_workflow_tasks=pdf_slots*2,
          max_concurrent_local_activities=pdf_slots*2,
          max_concurrent_activity_task_polls=pdf_slots*2,
          max_concurrent_workflow_task_polls=pdf_slots*2,
        )
        preview_worker = make_preview_worker(client, preview_executor, preview_slots)
        await run_until_signalled(image_worker, pdf_worker, preview_worker)


def make_preview_worker(client, executor, slots):
    # The OCR process serves this queue in the default worker set. A deployment without
    # OCR selects the separate `preview` worker, so Office-to-PDF previews still run.
    from .P3_parse_files.pdf_preview import make_pdf_preview_batch
    return Worker(
        client, interceptors=[TaskTimingInterceptor(), *guard_interceptors()],
        workflow_runner=sandboxed_runner(), task_queue="processing-preview-queue",
        graceful_shutdown_timeout=graceful_shutdown_timeout(),
        workflow_failure_exception_types=WORKFLOW_FAILURE_EXCEPTION_TYPES,
        workflows=[], activities=[make_pdf_preview_batch], activity_executor=executor,
        max_concurrent_activities=slots,
    )


async def run_preview_worker():
    from .visibility import ensure_search_attributes
    log.info("Starting preview worker...")
    client = await temporal_client.connect()
    await ensure_search_attributes(client)
    slots = worker_concurrency("pdf_preview", 2)
    with concurrent.futures.ThreadPoolExecutor(max_workers=slots) as executor:
        await run_until_signalled(make_preview_worker(client, executor, slots))


async def run_nlp_worker():
  # Localized import for NLP-only worker
  from .P4_extract_entities.activities import extract_entities_for_hashes
  from .visibility import ensure_search_attributes
  log.info("Starting NLP worker...")
  client = await temporal_client.connect()
  await ensure_search_attributes(client)
  # NER slots match the remote admission window.
  # The activity retries busy answers with Retry-After and a persisted busy budget.
  CONCURRENCY = worker_concurrency("nlp", 4)
  with concurrent.futures.ThreadPoolExecutor(max_workers=CONCURRENCY) as activity_executor:
    worker = Worker(
      client,
      interceptors=[TaskTimingInterceptor(), *guard_interceptors()],
      workflow_runner=sandboxed_runner(),
      task_queue="processing-nlp-queue",
      graceful_shutdown_timeout=graceful_shutdown_timeout(),
      workflow_failure_exception_types=WORKFLOW_FAILURE_EXCEPTION_TYPES,
      workflows=[],
      activities=[extract_entities_for_hashes],
      activity_executor=activity_executor,
      max_concurrent_activities=CONCURRENCY,
    )
    await run_until_signalled(worker)


async def run_embed_worker():
  # Localized import for the embed-only worker. The embeddings endpoint is remote
  # (the GPU tier); concurrency here pipelines HTTP, not local CPU.
  from .P5_chunk_embed.activities import chunk_embed_for_hashes
  from .visibility import ensure_search_attributes
  log.info("Starting Embed worker...")
  client = await temporal_client.connect()
  await ensure_search_attributes(client)
  await _probe_embeddings_at_startup("embed worker")
  # Same reasoning as the NLP tier: match the embeddings server's admission window
  # (ai_server_embed_concurrency, 8) rather than this host. A plan's chunk+embed work
  # arrives as a handful of long activities, so slots below that number turn one stage
  # into several serial waves at the end of every plan.
  CONCURRENCY = worker_concurrency("embed", 6)
  with concurrent.futures.ThreadPoolExecutor(max_workers=CONCURRENCY) as activity_executor:
    worker = Worker(
      client,
      interceptors=[TaskTimingInterceptor(), *guard_interceptors()],
      workflow_runner=sandboxed_runner(),
      task_queue="processing-embed-queue",
      graceful_shutdown_timeout=graceful_shutdown_timeout(),
      workflow_failure_exception_types=WORKFLOW_FAILURE_EXCEPTION_TYPES,
      workflows=[],
      activities=[chunk_embed_for_hashes],
      activity_executor=activity_executor,
      max_concurrent_activities=CONCURRENCY,
    )
    await run_until_signalled(worker)


async def run_indexing_worker():
  from .P6_index_data.activities import (
      build_vfs_nodes, index_text_pages, index_text_pages_with_versions,
      index_text_pages_with_receipts, index_vectors,
      index_entity_terms, index_vfs_structure, compact_collection_shards,
      refresh_stale_document_locations, resolve_canonical_file_type,
  )
  from .P_admin.updates.activities import (
      retire_cached_searches, stale_virus_attributes, stale_virus_plan_hashes, verify_update_vector_plan,
  )
  from .P_admin.updates.entities import finish_entity_terms, finish_entity_update
  from .P_admin.updates.page_text import rewrite_page_text, rewrite_page_text_generation
  from .visibility import ensure_search_attributes
  log.info("Starting Indexing worker...")
  client = await temporal_client.connect()
  await ensure_search_attributes(client)
  # `index_vectors` builds Manticore `_vectors` tables from the probed dimension, and a
  # table's knn_dims is fixed at creation. This worker needs the probe as much as P5.
  await _probe_embeddings_at_startup("indexing worker")
  CONCURRENCY = worker_concurrency("indexing", 1)
  with concurrent.futures.ThreadPoolExecutor(max_workers=CONCURRENCY) as activity_executor:
    worker = Worker(
      client,
      interceptors=[TaskTimingInterceptor(), *guard_interceptors()],
      workflow_runner=sandboxed_runner(),
      task_queue="processing-indexing-queue",
      graceful_shutdown_timeout=graceful_shutdown_timeout(),
      workflow_failure_exception_types=WORKFLOW_FAILURE_EXCEPTION_TYPES,
      workflows=[],
      # Legacy text activities retain their recorded result contracts.
      activities=[index_text_pages, index_text_pages_with_versions,
                  index_text_pages_with_receipts, index_vectors,
                  build_vfs_nodes, index_vfs_structure, compact_collection_shards,
                  resolve_canonical_file_type, index_entity_terms,
                  refresh_stale_document_locations, retire_cached_searches, stale_virus_attributes,
                  stale_virus_plan_hashes, finish_entity_update,
                  rewrite_page_text, rewrite_page_text_generation, finish_entity_terms,
                  verify_update_vector_plan],
      activity_executor=activity_executor,
      max_concurrent_activities=CONCURRENCY,
    )
    await run_until_signalled(worker)


async def run_index_planner_worker():
  # WARNING: run EXACTLY ONE process of this worker. plan_shards reads and
  # rewrites the per-collection shard ledger (manticore_shards); two concurrent
  # planner activities for the same collection would corrupt it. The dedicated
  # queue plus max_concurrent_activities=1 is the whole concurrency story.
  from .P6_index_data.shard_planner import finalize_index_batch, plan_shards, record_indexed
  from .P3_parse_files.table_generations import apply_table_generation_command
  from .visibility import ensure_search_attributes
  log.info("Starting Index planner worker...")
  client = await temporal_client.connect()
  await ensure_search_attributes(client)
  CONCURRENCY = 1
  with concurrent.futures.ThreadPoolExecutor(max_workers=CONCURRENCY) as activity_executor:
    worker = Worker(
      client,
      interceptors=[TaskTimingInterceptor(), *guard_interceptors()],
      workflow_runner=sandboxed_runner(),
      task_queue="processing-index-planner-queue",
      graceful_shutdown_timeout=graceful_shutdown_timeout(),
      workflow_failure_exception_types=WORKFLOW_FAILURE_EXCEPTION_TYPES,
      workflows=[],
      activities=[plan_shards, finalize_index_batch, record_indexed, apply_table_generation_command],
      activity_executor=activity_executor,
      max_concurrent_activities=CONCURRENCY,
    )
    await run_until_signalled(worker)


async def run_email_graph_worker():
  # WARNING: run EXACTLY ONE process of this worker. build_email_graph deletes the
  # rows of its collection that are older than its own start, so two concurrent runs
  # on one collection can delete the rows that the other run wrote. The dedicated
  # queue plus max_concurrent_activities=1 keeps one run at a time for the whole
  # deployment. The graph reads no vector, so this worker does not probe the
  # embedding server.
  from .P6_index_data.activities import build_email_graph
  from .P6_index_data.workflows import EMAIL_GRAPH_TASK_QUEUE
  from .visibility import ensure_search_attributes
  log.info("Starting Email graph worker...")
  client = await temporal_client.connect()
  await ensure_search_attributes(client)
  CONCURRENCY = 1
  with concurrent.futures.ThreadPoolExecutor(max_workers=CONCURRENCY) as activity_executor:
    worker = Worker(
      client,
      interceptors=[TaskTimingInterceptor(), *guard_interceptors()],
      workflow_runner=sandboxed_runner(),
      task_queue=EMAIL_GRAPH_TASK_QUEUE,
      graceful_shutdown_timeout=graceful_shutdown_timeout(),
      workflow_failure_exception_types=WORKFLOW_FAILURE_EXCEPTION_TYPES,
      workflows=[],
      activities=[build_email_graph],
      activity_executor=activity_executor,
      max_concurrent_activities=CONCURRENCY,
    )
    await run_until_signalled(worker)


#: Slots per operations queue. The numbers are the point of the split, not the split.
#:
#: `operations-queue` orchestrates and never does store work, so its slots are cheap.
#: The three store queues are separated so a long backup on one store cannot starve
#: another, and each is capped at what that store can usefully absorb: ClickHouse gets
#: ONE because concurrent backups and restores are disabled in its server config
#: anyway, and a second slot would only queue inside ClickHouse where nothing here can
#: see it. `operations-admission-queue` gets ONE so the count and the write of one
#: admission never interleave with another, which is what keeps each kind under its cap.
OPERATIONS_QUEUE_SLOTS = {
    "operations-queue": 8,
    "operations-clickhouse-queue": 1,
    "operations-manticore-queue": 2,
    "operations-garage-queue": 2,
    "operations-admission-queue": 1,
}


#: The longest gap between two heartbeats that the SDK sends for a step activity. The SDK
#: holds back each heartbeat for 0.8 of the heartbeat timeout by default, and a stop
#: reaches the activity only with a heartbeat reply. At 5 s, with the step pump at
#: `STEP_HEARTBEAT_SECONDS` (10 s), a stop reaches a running step within about two beats.
STEP_HEARTBEAT_THROTTLE = timedelta(seconds=5)


async def run_chat_worker():
  """Serve the three agent queues from one process.

  One process rather than three because the slot counts, not the process boundary, are
  what bounds the load: slots of mostly-waiting work do not need four interpreters, and
  one process means one place for the container's memory budget to apply. The queues
  stay separate so a long model call cannot hold a write slot or a tool slot.

  `chat-queue` carries `AgentRun` and its short activities (open, ending, step failure,
  policy hooks, notes, title), and the `WorkspaceWriter` of each session with files.
  `chat-model-queue` carries `model_step` and follow-up generation.
  `agent-tool-queue` carries `tool_call` for every run. A slot is one model call or one
  tool call in flight, not one agent run.
  `board-queue` carries the investigation board dispatcher, the `BoardExplore` workflows, the
  per-board `BoardCommands` writers and their short activities. A board's reason call and
  the conversion of an explore report run on `chat-model-queue`, and its explore turns are
  `AgentRun`, so board model work counts against the same model slots as chat.

  The three queues are not the ingestion queue. An ingestion backlog delaying a person
  waiting at a screen is the failure a shared queue guarantees, and these four make it
  impossible. The worker deploys before the website: a workflow addressed to a queue
  nothing polls waits for ever with no error anywhere.
  """
  from .P_agent.activities import (
      open_run,
      summarize_turn,
      title_at_start,
      write_ending,
  )
  from .P_agent.control import registry as control_registry
  from .P_agent.control_steps import control_event, pin_turn_control
  from .P_agent.followups import write_followups
  from .P_agent.steps import (
      model_step,
      publish_report,
      record_step_failure,
      tool_call,
      write_incomplete,
  )
  from .P_agent.workflows import (
      AGENT_TOOL_TASK_QUEUE,
      CHAT_MODEL_TASK_QUEUE,
      CHAT_TASK_QUEUE,
      AgentRun,
  )
  from .P_board.activities import (
      board_plan, board_reason, conclude_explore, convert_explore_report, open_explore_turn,
      record_explore_end, record_final_failure, record_reason_failure,
  )
  from .P_board.command_workflows import BoardCommands, board_command_step
  from .P_board.labels import label_board
  from .P_board.model import BOARD_TASK_QUEUE, DISPATCHER_WORKFLOW_ID
  from .P_board.workflows import BoardDispatcher, BoardExplore
  from .P_workspace.workflows import (
      WorkspaceWriter, commit_workspace_mutation, prepare_workspace_mutation,
  )
  from .visibility import ensure_search_attributes
  log.info("Starting Chat worker...")
  # A missing or invalid policy handler stops the worker here, before it takes a turn.
  log.info("chat control handlers: %s", ", ".join(sorted(control_registry.load())))
  client = await temporal_client.connect()
  await ensure_search_attributes(client)
  # An empty key yields 3, 8 and 16. The ini sets 3, 4 and 16.
  model_slots = worker_concurrency("chat_model", 3)
  low_latency_slots = worker_concurrency("chat_low_latency", 8)
  tool_slots = worker_concurrency("agent_tool", 16)
  thread_count = model_slots + low_latency_slots + tool_slots + 4
  with concurrent.futures.ThreadPoolExecutor(max_workers=thread_count) as activity_executor:
    workers = [
      Worker(
        client,
        interceptors=[TaskTimingInterceptor(), *guard_interceptors()],
        workflow_runner=sandboxed_runner(),
        task_queue=CHAT_TASK_QUEUE,
        graceful_shutdown_timeout=graceful_shutdown_timeout(),
        workflow_failure_exception_types=WORKFLOW_FAILURE_EXCEPTION_TYPES,
        workflows=[AgentRun, WorkspaceWriter],
        activities=[
            open_run, write_ending, title_at_start, summarize_turn,
            record_step_failure, control_event, pin_turn_control,
            write_incomplete, publish_report,
            prepare_workspace_mutation, commit_workspace_mutation,
        ],
        activity_executor=activity_executor,
        max_concurrent_activities=low_latency_slots,
      ),
      Worker(
        client,
        interceptors=[TaskTimingInterceptor(), *guard_interceptors()],
        workflow_runner=sandboxed_runner(),
        task_queue=CHAT_MODEL_TASK_QUEUE,
        graceful_shutdown_timeout=graceful_shutdown_timeout(),
        max_heartbeat_throttle_interval=STEP_HEARTBEAT_THROTTLE,
        workflow_failure_exception_types=WORKFLOW_FAILURE_EXCEPTION_TYPES,
        workflows=[],
        activities=[model_step, write_followups, board_reason, label_board,
                    convert_explore_report],
        activity_executor=activity_executor,
        max_concurrent_activities=model_slots,
      ),
      Worker(
        client,
        interceptors=[TaskTimingInterceptor(), *guard_interceptors()],
        workflow_runner=sandboxed_runner(),
        task_queue=AGENT_TOOL_TASK_QUEUE,
        graceful_shutdown_timeout=graceful_shutdown_timeout(),
        max_heartbeat_throttle_interval=STEP_HEARTBEAT_THROTTLE,
        workflow_failure_exception_types=WORKFLOW_FAILURE_EXCEPTION_TYPES,
        workflows=[],
        activities=[tool_call],
        activity_executor=activity_executor,
        max_concurrent_activities=tool_slots,
      ),
      # Investigation boards: the dispatcher, one BoardExplore per running intent, one
      # BoardCommands writer per board with commands, and their short activities. The explore turns themselves are AgentRun on chat-queue.
      Worker(
        client,
        interceptors=[TaskTimingInterceptor(), *guard_interceptors()],
        workflow_runner=sandboxed_runner(),
        task_queue=BOARD_TASK_QUEUE,
        graceful_shutdown_timeout=graceful_shutdown_timeout(),
        workflow_failure_exception_types=WORKFLOW_FAILURE_EXCEPTION_TYPES,
        workflows=[BoardDispatcher, BoardExplore, BoardCommands],
        activities=[board_plan, open_explore_turn, conclude_explore, record_explore_end,
                    record_final_failure, record_reason_failure, board_command_step],
        activity_executor=activity_executor,
        max_concurrent_activities=4,
      ),
    ]
    # The board dispatcher is a singleton. Two chat workers race to assert it at start, and
    # WorkflowAlreadyStartedError is the loser's normal outcome.
    import temporalio.common
    import temporalio.exceptions
    try:
        await client.start_workflow(
            BoardDispatcher.run,
            id=DISPATCHER_WORKFLOW_ID,
            task_queue=BOARD_TASK_QUEUE,
            id_reuse_policy=temporalio.common.WorkflowIDReusePolicy.ALLOW_DUPLICATE,
            id_conflict_policy=temporalio.common.WorkflowIDConflictPolicy.USE_EXISTING,
        )
    except temporalio.exceptions.WorkflowAlreadyStartedError:
        pass
    await run_until_signalled(*workers)


async def run_operations_worker():
  """Serve all five operations queues from one process.

  One process rather than five because the slot counts, not the process boundary, are
  what bounds the load: fourteen slots of mostly-waiting work do not need five
  interpreters, and one process means one place for the container's memory budget to
  apply. The queues stay separate so a store's work cannot starve another store's.

  `operations-admission-queue` carries `admit_operation` only, in one slot, so the caps
  of the `[operations]` section hold across the deployment.

  Each store queue carries that store's own backup and restore work and nothing else,
  which is what the split is for: a long object copy cannot take the single ClickHouse
  slot. That slot stays single because the server refuses concurrent backups and
  concurrent restores anyway, so a second slot would only queue inside ClickHouse where
  nothing here can see it.

  Every queue also carries the row writer, because the SDK refuses a worker with
  neither a workflow nor an activity, and because it is the one activity every store path
  needs.
  """
  from .P_ops.activities import (
      admit_operation, cancel_target_operation, count_dataset_rows_activity, record_operation_state,
      list_rebuild_plan_page, prepare_reindex_collection, reindex_collection_activity,
      sample_dataset_progress, supervise_operations, tombstone_dataset_row,
      write_automatic_updates_switch,
  )
  from .P_ops.backup import (
      begin_export, export_clickhouse, export_manticore, export_object_store,
      finish_export,
  )
  from .P_ops.restore import (
      begin_import, finish_import, hide_import_collection,
      import_clickhouse, import_manticore,
      import_object_store, publish_imported_collection,
  )
  from .P_ops.workflows import CancelOperation, Operation, RebuildCollectionPlans
  from .P_agent.supervise import supervise_agent_runs
  from .visibility import ensure_search_attributes
  log.info("Starting Operations worker...")
  client = await temporal_client.connect()
  attach_temporal_client(client)
  await ensure_search_attributes(client)

  orchestration = worker_concurrency(
      "operations", OPERATIONS_QUEUE_SLOTS["operations-queue"])
  with concurrent.futures.ThreadPoolExecutor(max_workers=orchestration) as executor:
    workers = [Worker(
      client,
      interceptors=[TaskTimingInterceptor(), OperationFailureInterceptor(), *guard_interceptors()],
      workflow_runner=sandboxed_runner(),
      task_queue="operations-queue",
      graceful_shutdown_timeout=graceful_shutdown_timeout(),
      workflow_failure_exception_types=WORKFLOW_FAILURE_EXCEPTION_TYPES,
      workflows=[Operation, CancelOperation, RebuildCollectionPlans],
      activities=[cancel_target_operation, record_operation_state, sample_dataset_progress,
                  supervise_operations, reindex_collection_activity,
                  prepare_reindex_collection, list_rebuild_plan_page,
                  count_dataset_rows_activity, write_automatic_updates_switch,
                  tombstone_dataset_row, begin_export, finish_export,
                  begin_import, finish_import, hide_import_collection,
                  publish_imported_collection,
                  capture_operation_failure,
                  supervise_agent_runs],
      activity_executor=executor,
      max_concurrent_activities=orchestration,
    )]
    store_activities = {
      "operations-clickhouse-queue": [export_clickhouse, import_clickhouse],
      "operations-manticore-queue": [export_manticore, import_manticore],
      "operations-garage-queue": [export_object_store, import_object_store],
      "operations-admission-queue": [admit_operation],
    }
    for queue, slots in OPERATIONS_QUEUE_SLOTS.items():
      if queue == "operations-queue":
        continue
      # A cancel reaches an activity only with a heartbeat reply. The Manticore export and import
      # beat every 5 s, so a cancel reaches them, and the schema proxy, within about 10 s.
      throttle = ({"max_heartbeat_throttle_interval": STEP_HEARTBEAT_THROTTLE}
                  if queue == "operations-manticore-queue" else {})
      workers.append(Worker(
        client,
        interceptors=[TaskTimingInterceptor(), *guard_interceptors()],
        workflow_runner=sandboxed_runner(),
        task_queue=queue,
        graceful_shutdown_timeout=graceful_shutdown_timeout(),
        **throttle,
        workflow_failure_exception_types=WORKFLOW_FAILURE_EXCEPTION_TYPES,
        workflows=[],
        activities=[record_operation_state, *store_activities[queue]],
        activity_executor=executor,
        max_concurrent_activities=slots,
      ))
    await run_until_signalled(*workers)

# Removed parallel run_worker. Each worker runs in its own process via main CLI.
