"""Temporal workflows for collection database lifecycle."""

import asyncio
import dataclasses
import functools
import json
import math
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError, CancelledError

with workflow.unsafe.imports_passed_through():
    from tasks.heartbeat import ACTIVITY_MAX_ATTEMPTS, HEARTBEAT_TIMEOUT
    from tasks.ocr_phases import format_line as ocr_phase_line, group_scope
    from tasks.host_queue import claim_plan_host, execute_pinned, plan_host_claimed
    from tasks.P_admin.activities import (
        CollectionDatabaseParams,
        PurgeDatasetParams,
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
    from tasks.P6_index_data.activities import build_vfs_nodes
    from tasks.P6_index_data.workflows import INDEXING_TASK_QUEUE
    from tasks.P_ops.activities import supervise_operations
    from tasks.P_agent.supervise import supervise_agent_runs
    from tasks.P_admin.ocr_languages import (
        ApplyOcrLanguagesParams,
        OcrStageParams,
        PurgeVariantsParams,
        ReopenParams,
        begin_ocr_language_job,
        delete_orphaned_derived_pdfs,
        purge_dropped_ocr_variants,
        reopen_plans_for_ocr_change,
        report_ocr_language_progress,
    )
    from tasks.P_admin.ocr_rerun import (
        OCR_RUN_INCOMPLETE,
        OCR_RUN_PAGE,
        OCR_DESCRIPTOR_PATCH,
        OCR_DESCRIPTOR_WINDOW,
        ListOcrRunPlansParams,
        OcrRunFile,
        OcrRunPlanParams,
        OcrRunPlanPageParams,
        OcrTextPendingParams,
        RerunOcrParams,
        SettleOcrRunTargetsParams,
        VerifyOcrRunParams,
        list_ocr_run_plans,
        load_ocr_run_plan,
        load_ocr_run_plan_page,
        prepare_ocr_run_plan,
        settle_ocr_run_targets_diagnostic,
        ocr_text_pending_index,
        record_ocr_run_targets,
        reopen_plans_for_ocr_rerun,
        settle_ocr_run_targets,
        verify_ocr_run_completion,
    )
    from tasks.P1_compute_plans.activities import CountNewBlobsParams, count_new_blobs
    from tasks.P2_execute_plan.activities import (
        CleanupPlanDirParams,
        DownloadPlanFilesParams,
        EnsureTempDirExistsParams,
        ListPendingPlansParams,
        cleanup_plan_dir,
        download_plan_files,
        ensure_temp_dir_exists,
        list_pending_plans,
    )
    from tasks.P2_execute_plan.workflows import (
        MAX_PLAN_DRIVERS,
        PLAN_GROUP_SIZE,
        ExecutePlans,
        ExecutePlansParams,
        execute_dataset_step,
    )
    from tasks.P3_parse_files.batch_runner import (
        FILE_BASE_SECONDS,
        STAGE_QUEUES,
        BatchFile,
        BatchResult,
        StageBatchParams,
        file_error,
        stage_failure_results,
        stage_timeout_seconds,
    )
    from tasks.P3_parse_files.parse_common import record_errors_from_results, source_execution_id
    from tasks.P3_parse_files.workflows import ocr_error_name, ocr_pdf_error_name
    from tasks.P4_extract_entities.workflows import (
        ExtractEntitiesForPlan,
        ExtractEntitiesForPlanParams,
        ScanRegexEntitiesForPlan,
        ScanRegexEntitiesForPlanParams,
    )
    from tasks.P5_chunk_embed.workflows import ChunkEmbedForPlan, ChunkEmbedForPlanParams
    from tasks.P6_index_data.activities import compact_collection_shards, index_entity_terms
    from tasks.P6_index_data.params import BuildVfsNodesParams, CompactCollectionShardsParams
    from tasks.P6_index_data.workflows import IndexDatasetPlan, IndexDatasetPlanParams
    from tasks.failure_chain import is_cancellation
    from tasks.text_sources import OCR_ENGINES
    from tasks.workflow_window import run_with_window
    from tasks.visibility import dataset_search_attributes
    from tasks.P_admin.eta_collector import (
        CONTINUE_AS_NEW_PASSES,
        FINISHED_RECHECK_SECONDS,
        THROTTLE_HISTORY,
        CollectEtaSamplesParams,
        EtaCollectorState,
        next_interval_seconds,
    )


@workflow.defn
class EnsureCollectionDatabase:
    """Provision (create + migrate) a collection's ClickHouse database."""

    @workflow.run
    async def run(self, params: "CollectionDatabaseParams") -> str:
        return await workflow.execute_activity(
            ensure_collection_database,
            CollectionDatabaseParams(collectionname=params.collectionname),
            start_to_close_timeout=timedelta(minutes=10),
            heartbeat_timeout=HEARTBEAT_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=ACTIVITY_MAX_ATTEMPTS),
        )


@workflow.defn
class DropCollectionDatabase:
    """Drop a deleted collection's ClickHouse database and Manticore tables."""

    @workflow.run
    async def run(self, params: "CollectionDatabaseParams") -> str:
        return await workflow.execute_activity(
            drop_collection_database,
            CollectionDatabaseParams(collectionname=params.collectionname),
            start_to_close_timeout=timedelta(minutes=10),
            heartbeat_timeout=HEARTBEAT_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=ACTIVITY_MAX_ATTEMPTS),
        )


@workflow.defn
class PurgeDataset:
    """Purge a soft-deleted dataset's data from its collection.

    Triggered by `admin_delete_dataset` after the registry row is soft-deleted:
    (a) deletes the dataset's rows from every Manticore shard table of the
    collection, (b) deletes its rows from every collection-DB table with a
    `collection_dataset` column, (c) recomputes the shard ledger's fill levels
    from the remaining `manticore_shard_assignments`. Shards are never compacted
    or renumbered.
    """

    @workflow.run
    async def run(self, params: "PurgeDatasetParams") -> str:
        await workflow.execute_activity(
            purge_dataset_from_manticore,
            PurgeDatasetParams(collectionname=params.collectionname, collection_dataset=params.collection_dataset),
            start_to_close_timeout=timedelta(minutes=30),
            heartbeat_timeout=HEARTBEAT_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=ACTIVITY_MAX_ATTEMPTS),
        )
        await workflow.execute_activity(
            purge_dataset_from_clickhouse,
            PurgeDatasetParams(collectionname=params.collectionname, collection_dataset=params.collection_dataset),
            start_to_close_timeout=timedelta(minutes=30),
            heartbeat_timeout=HEARTBEAT_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=ACTIVITY_MAX_ATTEMPTS),
        )
        # The cell table has no `collection_dataset` column -- one parse serves every
        # dataset holding the same file -- so the purge above cannot reach it and the
        # sweeper is what releases the cells no surviving dataset claims.
        await workflow.execute_activity(
            sweep_orphan_table_cells,
            CollectionDatabaseParams(collectionname=params.collectionname),
            start_to_close_timeout=timedelta(minutes=30),
            heartbeat_timeout=HEARTBEAT_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=ACTIVITY_MAX_ATTEMPTS),
        )
        return await workflow.execute_activity(
            recompute_shard_ledger_activity,
            CollectionDatabaseParams(collectionname=params.collectionname),
            start_to_close_timeout=timedelta(minutes=10),
            heartbeat_timeout=HEARTBEAT_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=ACTIVITY_MAX_ATTEMPTS),
        )


#: The patch id of the target-based OCR run. A RerunOcr that started before it replays the
#: whole-plan path.
RUN_OCR_TARGETS_PATCH = "run-ocr-targets"
#: `run_automatic_ocr_files` waits for an OCR engine outage (`with_remote_outage_retry`).
#: A run with the marker of this id schedules it with unlimited Temporal attempts. The wrapper
#: then enforces the failure limit and the outage budget.
AUTOMATIC_OCR_OUTAGE_PATCH = "automatic-ocr-outage-wait"


#: A run with a `selection` reads only that selection generation, skips `_phase_one`, and
#: asks `run_automatic_ocr_files` for its contract 2 result. A run without a selection
#: calls no `patched` for it, so earlier histories replay unchanged.
AUTOMATIC_OCR_SCOPED_PATCH = "automatic-ocr-scoped-v1"


#: A scoped run with the marker of this id asks `run_automatic_ocr_files` for terminal
#: outcomes (`AutomaticOcrScope.terminal`). A file with a terminal cause then gets a
#: disposition and a file error, and the run continues. Every other failure still fails the
#: run after its page, and nothing settles.
AUTOMATIC_OCR_TERMINAL_PATCH = "automatic-ocr-terminal-errors-v1"


#: A separated or strict text publication with the marker of this id asks the regex scan for
#: the files with a text above the scanner request limit. Those files keep their published
#: OCR text and their regex file error, and indexing and verification skip them.
OCR_REGEX_SIZE_FAILURE_PATCH = "ocr-regex-size-failures-v1"


def _scoped(params) -> bool:
    """Whether the automatic run reads a selection generation (`AUTOMATIC_OCR_SCOPED_PATCH`)."""
    return params.selection is not None and workflow.patched(AUTOMATIC_OCR_SCOPED_PATCH)


def _automatic_scope(params, scoped: bool, **fields):
    """The `AutomaticOcrScope` of one page of an automatic run."""
    from tasks.P_admin.automatic_ocr import AutomaticOcrScope
    if scoped:
        fields.update(selection=params.selection, after_kind=params.after_kind, contract=2)
        if workflow.patched(AUTOMATIC_OCR_TERMINAL_PATCH):
            fields.update(terminal=True)
    return AutomaticOcrScope(params.collectionname, params.collection_dataset, params.op_id, params.after, **fields)


def _terminal(result: dict) -> int:
    """The sources of a contract 2 result with the outcome `terminal`."""
    return sum(1 for kinds in result.values() for entry in kinds.values() if entry["outcome"] == "terminal")


def _terminal_count(params) -> dict:
    """The result field of the terminal sources of a run. A run without one has no field."""
    return {"terminal_files": params.automatic_terminal_files} if params.automatic_terminal_files else {}


def _published(result: dict, scoped: bool) -> dict:
    """The plan digest of each hash of a run result that a verification must apply.

    A contract 2 result names an outcome for each source. Only `published` needs the
    verification. `reused` and `terminal` sources have none.
    """
    if not scoped:
        return dict(result)
    return {h: entry["digest"] for h, kinds in result.items() for entry in kinds.values()
            if entry["outcome"] == "published"}


def _cursor(params, files: list, scoped: bool) -> dict:
    """The listing cursor after a page: the hash, and for a scoped run the source kind too."""
    if scoped:
        return dict(after=files[-1]["item_hash"], after_kind=files[-1]["kind"])
    return dict(after=files[-1]["item_hash"])


def _automatic_ocr_run_options(options: dict) -> dict:
    """The options of `run_automatic_ocr_files`. Earlier histories keep the ordinary policy."""
    if workflow.patched(AUTOMATIC_OCR_OUTAGE_PATCH):
        return dict(options, retry_policy=RetryPolicy(maximum_attempts=0))
    return options
#: The download folder of the target phase. ExecutePlans uses the plan folders beside it.
OCR_RUN_TEMP_DIR = "/tmp/hoover4/ocr-run"
#: Plans of the target phase that run at once, the window of ExecutePlans.
OCR_RUN_PLAN_WINDOW = 16
#: Files of a separated automatic run whose OCR runs at once, when the operation recorded
#: no window. The window of the earlier automatic run is the same.
AUTOMATIC_OCR_FILE_WINDOW = 4


def _log_ocr_phase(op_id: str, hashes: list, phase: str, started, result: str, error: str | None = None) -> None:
    """Log one `[ocr-phase]` line for the publication of a group of files.

    The time runs from `started` to the current workflow time. A replay logs nothing, and
    the line adds no workflow command.
    """
    ms = (workflow.now() - started).total_seconds() * 1000
    workflow.logger.info("%s", ocr_phase_line(op_id, "-", 0, hashes[0] if len(hashes) == 1 else "", "",
                                              group_scope(len(hashes)), phase, ms, 0, result,
                                              dict(files=len(hashes), error=error)))


@workflow.defn
class RerunOcr:
    """Bring every OCR target of a dataset to done: the work of the OCR update step.

    See `tasks/P_admin/ocr_rerun.py`. It first runs the unfinished plans with every stage,
    then records the open targets, runs one `OcrRunPlan` for each plan with an open
    target, and fails while any target stays open. It continues as new after each full
    page of plans. It is always a child of the `rerun_ocr` operation, which owns the row's
    state and its progress.
    """

    @workflow.run
    async def run(self, params: "RerunOcrParams") -> dict:
        if params.automatic_mode is not False and workflow.patched("automatic-ocr-v1"):
            return await self._automatic(params)
        if not workflow.patched(RUN_OCR_TARGETS_PATCH):
            return await self._whole_plans(params)
        if not params.listed:
            if workflow.patched("ocr-run-pdf-members"):
                params = dataclasses.replace(params, parts_version=True)
            params = await self._phase_one(params)
        page = await workflow.execute_activity(
            list_ocr_run_plans,
            ListOcrRunPlansParams(params.collectionname, params.collection_dataset,
                                  params.op_id, params.after),
            start_to_close_timeout=timedelta(minutes=15),
            heartbeat_timeout=HEARTBEAT_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=ACTIVITY_MAX_ATTEMPTS),
        )
        results = await run_with_window(
            [functools.partial(self._plan, params, plan_hash) for plan_hash in page],
            OCR_RUN_PLAN_WINDOW,
        )
        failed = 0
        for result in results:
            if isinstance(result, BaseException):
                if is_cancellation(result):
                    raise result
                failed += 1
        params = dataclasses.replace(params, plans=params.plans + len(page),
                                     failed_plans=params.failed_plans + failed)
        if len(page) == OCR_RUN_PAGE:
            workflow.continue_as_new(dataclasses.replace(params, after=page[-1]))
        failed_steps = params.failed_dataset_steps
        if params.plans:
            failed_steps += await self._dataset_steps(params)
        await workflow.execute_activity(
            verify_ocr_run_completion,
            VerifyOcrRunParams(params.collectionname, params.collection_dataset, params.op_id),
            start_to_close_timeout=timedelta(minutes=10),
            heartbeat_timeout=HEARTBEAT_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=ACTIVITY_MAX_ATTEMPTS),
        )
        return {
            "plans": params.phase_one_plans + params.plans,
            "targets_plans": params.plans,
            "execution_counts": {
                "plans_run": params.phase_one_plans + params.plans,
                "failed_plans": params.failed_plans,
                "failed_dataset_steps": failed_steps,
            },
        }

    async def _automatic(self, params):
        """Process bounded automatic source pages and verify dependent output."""
        if params.separated:
            return await self._automatic_tracks(params)
        if workflow.patched("automatic-ocr-file-progress-v2"):
            return await self._automatic_progress(params)
        from tasks.P_admin.automatic_ocr import AutomaticOcrScope
        if not params.listed:
            params = await self._phase_one(dataclasses.replace(params, parts_version=True), automatic=True)
        scope = AutomaticOcrScope(params.collectionname, params.collection_dataset, params.op_id, params.after)
        options = dict(start_to_close_timeout=timedelta(hours=6),
                       retry_policy=RetryPolicy(maximum_attempts=ACTIVITY_MAX_ATTEMPTS))
        files = await workflow.execute_activity("list_automatic_ocr_files", scope, heartbeat_timeout=HEARTBEAT_TIMEOUT, **options)
        if not files:
            return {"plans": params.phase_one_plans, "files": params.automatic_files, "batches": params.plans,
                    "execution_counts": {"plans_run": params.phase_one_plans, "failed_plans": params.failed_plans,
                                         "failed_dataset_steps": params.failed_dataset_steps}}
        hashes = [file["item_hash"] for file in files]
        scope.hashes = hashes
        scope.plans = await workflow.execute_activity("run_automatic_ocr_files", scope,
                                        task_queue="processing-ocr-queue", heartbeat_timeout=HEARTBEAT_TIMEOUT,
                                        **_automatic_ocr_run_options(options))
        plan = OcrRunPlanParams(params.collectionname, params.collection_dataset, params.op_id, hashes[0])
        published = workflow.now()
        size_failed = await OcrRunPlan()._text_steps(plan, hashes, suffix="-automatic", strict=True) or []
        _log_ocr_phase(params.op_id, hashes, "publication", published, "ok")
        if size_failed:
            # These files keep their published text and their regex file error.
            scope = dataclasses.replace(scope, hashes=[h for h in hashes if h not in size_failed],
                                        plans={h: p for h, p in scope.plans.items() if h not in size_failed})
        if scope.hashes:
            await workflow.execute_activity("verify_automatic_ocr_files", scope, heartbeat_timeout=HEARTBEAT_TIMEOUT, **options)
        workflow.continue_as_new(dataclasses.replace(params, after=hashes[-1], plans=params.plans + 1,
                                                       automatic_files=params.automatic_files + len(hashes)))

    async def _automatic_progress(self, params):
        """Finish independent files before reporting the operation's failed files.

        A scoped source with a terminal cause does not count as failed
        (`AUTOMATIC_OCR_TERMINAL_PATCH`).
        """
        from tasks.P3_parse_files.parse_common import record_errors_from_results, source_execution_id
        from tasks.failure_chain import is_cancellation
        from tasks.workflow_window import run_with_window
        scoped = _scoped(params)
        if not params.listed and not scoped:
            params = await self._phase_one(dataclasses.replace(params, parts_version=True), automatic=True)
        scope = _automatic_scope(params, scoped)
        options = dict(start_to_close_timeout=timedelta(hours=6),
                       retry_policy=RetryPolicy(maximum_attempts=ACTIVITY_MAX_ATTEMPTS))
        files = await workflow.execute_activity("list_automatic_ocr_files", scope, heartbeat_timeout=HEARTBEAT_TIMEOUT, **options)
        if not files:
            if params.automatic_failed_files:
                raise ApplicationError(f"{params.automatic_failed_files} automatic OCR files failed", non_retryable=True)
            return {"plans":params.phase_one_plans,"files":params.automatic_files,"batches":params.plans,
                    **_terminal_count(params),
                    "execution_counts":{"plans_run":params.phase_one_plans,"failed_plans":params.failed_plans,
                                        "failed_dataset_steps":params.failed_dataset_steps}}
        hashes = [file["item_hash"] for file in files]
        started = workflow.now()
        run_options = _automatic_ocr_run_options(options)
        async def one(file_hash):
            """Run one file. Returns 1 when its source ended with a terminal outcome."""
            pinned = dataclasses.replace(scope, hashes=[file_hash])
            result = await workflow.execute_activity("run_automatic_ocr_files", pinned,
                task_queue="processing-ocr-queue", heartbeat_timeout=HEARTBEAT_TIMEOUT, **run_options)
            pinned.plans = _published(result, scoped)
            if scoped and not pinned.plans:
                return _terminal(result)
            plan = OcrRunPlanParams(params.collectionname, params.collection_dataset, params.op_id, file_hash)
            if not await OcrRunPlan()._text_steps(plan, [file_hash], suffix="-automatic", strict=True):
                await workflow.execute_activity("verify_automatic_ocr_files", pinned, heartbeat_timeout=HEARTBEAT_TIMEOUT, **options)
            return _terminal(result) if scoped else 0
        results = await run_with_window([lambda h=h: one(h) for h in hashes], 4)
        failed = []
        failed_hashes = []
        terminal = 0
        for file_hash, result in zip(hashes, results):
            if isinstance(result, BaseException):
                if is_cancellation(result):
                    raise result
                failed.append(result)
                failed_hashes.append(file_hash)
            else:
                terminal += result or 0
        await record_errors_from_results(failed,
            source_execution_ids=[source_execution_id(workflow.info().run_id,"automatic-ocr-file",index) for index in range(len(failed))],
            task_ids=["run_automatic_ocr_files"]*len(failed), starts=[started]*len(failed),
            collectionname=params.collectionname,collection_dataset=params.collection_dataset,
            item_hashes=failed_hashes,op_id=params.op_id)
        workflow.continue_as_new(dataclasses.replace(params, **_cursor(params, files, scoped), plans=params.plans+1,
            automatic_files=params.automatic_files+len(hashes)-len(failed),
            automatic_failed_files=params.automatic_failed_files+len(failed),
            automatic_terminal_files=params.automatic_terminal_files+terminal))

    async def _automatic_tracks(self, params):
        """The automatic run of an OCR-track operation: OCR per file, publication per page.

        It lists at most 32 files, and runs the OCR of up to `ocr_window` files at once.
        Then one regex scan and one indexing publish the text of the files whose OCR
        succeeded, and one activity verifies them. It makes no NER or embedding request.
        A file whose OCR failed gets a file error and stays selected, and the run fails at
        its end. A scoped source with a terminal cause gets its disposition and file error
        in the activity, and does not fail the run (`AUTOMATIC_OCR_TERMINAL_PATCH`). When the page
        publication fails, each successful file is published alone, so one file cannot
        stop the others, and only a file whose own publication fails gets a file error.
        """
        from tasks.P3_parse_files.parse_common import record_errors_from_results, source_execution_id
        from tasks.failure_chain import is_cancellation
        from tasks.workflow_window import run_with_window
        scoped = _scoped(params)
        if not params.listed and not scoped:
            params = await self._phase_one(dataclasses.replace(params, parts_version=True), automatic=True)
        scope = _automatic_scope(params, scoped, separated=True)
        options = dict(start_to_close_timeout=timedelta(hours=6),
                       retry_policy=RetryPolicy(maximum_attempts=ACTIVITY_MAX_ATTEMPTS))
        files = await workflow.execute_activity("list_automatic_ocr_files", scope, heartbeat_timeout=HEARTBEAT_TIMEOUT, **options)
        if not files:
            if params.automatic_failed_files:
                raise ApplicationError(f"{params.automatic_failed_files} automatic OCR files failed", non_retryable=True)
            return {"plans": params.phase_one_plans, "files": params.automatic_files, "batches": params.plans,
                    "publication_fallbacks": params.publication_failures, **_terminal_count(params),
                    "execution_counts": {"plans_run": params.phase_one_plans, "failed_plans": params.failed_plans,
                                         "failed_dataset_steps": params.failed_dataset_steps}}
        hashes = [file["item_hash"] for file in files]
        started = workflow.now()
        run_options = _automatic_ocr_run_options(options)

        async def ocr(file_hash):
            return await workflow.execute_activity(
                "run_automatic_ocr_files", dataclasses.replace(scope, hashes=[file_hash]),
                task_queue="processing-ocr-queue", heartbeat_timeout=HEARTBEAT_TIMEOUT, **run_options)

        results = await run_with_window([lambda h=h: ocr(h) for h in hashes],
                                        params.ocr_window or AUTOMATIC_OCR_FILE_WINDOW)
        failed, failed_hashes, plans, terminal = [], [], {}, 0
        for file_hash, result in zip(hashes, results):
            if isinstance(result, BaseException):
                if is_cancellation(result):
                    raise result
                failed.append(result)
                failed_hashes.append(file_hash)
            else:
                plans.update(_published(result, scoped))
                terminal += _terminal(result) if scoped else 0
        # A scoped source with the outcome `reused` or `terminal` needs no publication.
        succeeded = [h for h in hashes if h not in failed_hashes and (not scoped or h in plans)]
        fallback = False
        if succeeded:
            published = workflow.now()
            try:
                await self._publish_automatic(params, scope, succeeded, plans, f"-automatic-page-{succeeded[0]}")
                _log_ocr_phase(params.op_id, succeeded, "publication", published, "ok")
            except Exception as exc:  # noqa: BLE001 - a page failure falls back to single files
                _log_ocr_phase(params.op_id, succeeded, "publication", published, "failed", type(exc).__name__)
                if is_cancellation(exc):
                    raise
                fallback = True
                workflow.logger.warning("OCR publication of a page failed, files are published alone: %s", exc)
                published = workflow.now()
                singles = await run_with_window(
                    [lambda h=h: self._publish_automatic(params, scope, [h], plans, f"-automatic-file-{h}")
                     for h in succeeded], params.ocr_window or AUTOMATIC_OCR_FILE_WINDOW)
                _log_ocr_phase(params.op_id, succeeded, "publication_fallback", published,
                               "failed" if any(isinstance(item, BaseException) for item in singles) else "ok")
                for file_hash, result in zip(succeeded, singles):
                    if isinstance(result, BaseException):
                        if is_cancellation(result):
                            raise result
                        failed.append(result)
                        failed_hashes.append(file_hash)
        await record_errors_from_results(failed,
            source_execution_ids=[source_execution_id(workflow.info().run_id, "automatic-ocr-file", index)
                                  for index in range(len(failed))],
            task_ids=["run_automatic_ocr_files"] * len(failed), starts=[started] * len(failed),
            collectionname=params.collectionname, collection_dataset=params.collection_dataset,
            item_hashes=failed_hashes, op_id=params.op_id)
        workflow.continue_as_new(dataclasses.replace(params, **_cursor(params, files, scoped), plans=params.plans + 1,
            automatic_files=params.automatic_files + len(hashes) - len(failed),
            automatic_failed_files=params.automatic_failed_files + len(failed),
            automatic_terminal_files=params.automatic_terminal_files + terminal,
            publication_failures=params.publication_failures + int(fallback)))

    async def _publish_automatic(self, params, scope, hashes: list, plans: dict, suffix: str) -> None:
        """Publish and verify the OCR text of `hashes`: regex scan, indexing, verification.

        A file with a text above the regex scanner request limit keeps its published text.
        It gets a regex file error, which the failed files step retries, and no verification.
        """
        plan = OcrRunPlanParams(params.collectionname, params.collection_dataset, params.op_id,
                                hashes[0], separated=True)
        size_failed = await OcrRunPlan()._text_steps(plan, hashes, suffix=suffix, strict=True) or []
        hashes = [h for h in hashes if h not in size_failed]
        if not hashes:
            return
        await workflow.execute_activity(
            "verify_automatic_ocr_files",
            dataclasses.replace(scope, hashes=list(hashes), plans={h: plans.get(h, "") for h in hashes}),
            heartbeat_timeout=HEARTBEAT_TIMEOUT, start_to_close_timeout=timedelta(hours=6),
            retry_policy=RetryPolicy(maximum_attempts=ACTIVITY_MAX_ATTEMPTS))

    async def _whole_plans(self, params: "RerunOcrParams") -> dict:
        """The run of executions that started before the target-based run. Replay only."""
        reopened = await workflow.execute_activity(
            reopen_plans_for_ocr_rerun,
            params,
            start_to_close_timeout=timedelta(minutes=30),
            heartbeat_timeout=HEARTBEAT_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=ACTIVITY_MAX_ATTEMPTS),
        )
        execution_counts = {}
        if reopened:
            execution_counts = await workflow.execute_child_workflow(
                ExecutePlans.run,
                ExecutePlansParams(
                    collectionname=params.collectionname,
                    collection_dataset=params.collection_dataset,
                    base_temp_dir="/tmp/hoover4",
                    op_id=params.op_id,
                ),
                id=f"ocr-rerun-execute-{params.op_id}",
                task_queue="processing-common-queue",
                search_attributes=dataset_search_attributes(params.collection_dataset),
            )
        return {"plans": reopened, "execution_counts": execution_counts}

    async def _phase_one(self, params: "RerunOcrParams", automatic: bool = False) -> "RerunOcrParams":
        """Run the unfinished plans and the blobs without a plan, then record the targets.

        A separated run skips the unfinished plans: they run every stage, NER and
        embedding included, and the `unfinished` step of the main track runs them.
        """
        pending, new_blobs = [], 0
        if not params.separated:
            # No operation id: this read only decides whether ExecutePlans runs, and an
            # id would record the listed plans against the operation a second time.
            pending = await workflow.execute_activity(
                list_pending_plans,
                ListPendingPlansParams(params.collectionname, params.collection_dataset, op_id=""),
                start_to_close_timeout=timedelta(minutes=15),
                heartbeat_timeout=HEARTBEAT_TIMEOUT,
                retry_policy=RetryPolicy(maximum_attempts=ACTIVITY_MAX_ATTEMPTS),
            )
            new_blobs = await workflow.execute_activity(
                count_new_blobs,
                CountNewBlobsParams(params.collectionname, params.collection_dataset),
                start_to_close_timeout=timedelta(minutes=15),
                heartbeat_timeout=HEARTBEAT_TIMEOUT,
                retry_policy=RetryPolicy(maximum_attempts=ACTIVITY_MAX_ATTEMPTS),
            )
        await workflow.execute_activity(
            ensure_temp_dir_exists,
            EnsureTempDirExistsParams(base_temp_dir=OCR_RUN_TEMP_DIR),
            start_to_close_timeout=timedelta(minutes=12),
            heartbeat_timeout=HEARTBEAT_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=ACTIVITY_MAX_ATTEMPTS),
        )
        counts: dict = {}
        if pending or new_blobs:
            counts = await workflow.execute_child_workflow(
                ExecutePlans.run,
                ExecutePlansParams(
                    collectionname=params.collectionname,
                    collection_dataset=params.collection_dataset,
                    base_temp_dir="/tmp/hoover4",
                    op_id=params.op_id,
                ),
                id=f"run-ocr-plans-{params.op_id}",
                task_queue="processing-common-queue",
                search_attributes=dataset_search_attributes(params.collection_dataset),
            )
        if params.parts_version:
            await workflow.execute_activity(
                "remove_pdf_members", params,
                start_to_close_timeout=timedelta(minutes=120),
                heartbeat_timeout=HEARTBEAT_TIMEOUT,
                retry_policy=RetryPolicy(maximum_attempts=ACTIVITY_MAX_ATTEMPTS))
        if not automatic:
            await workflow.execute_activity(
                record_ocr_run_targets,
                params,
                start_to_close_timeout=timedelta(minutes=120),
                heartbeat_timeout=HEARTBEAT_TIMEOUT,
                retry_policy=RetryPolicy(maximum_attempts=ACTIVITY_MAX_ATTEMPTS),
            )
        return dataclasses.replace(
            params,
            listed=True,
            phase_one_plans=int(counts.get("plans_run", 0)),
            failed_plans=params.failed_plans + int(counts.get("failed_plans", 0)),
            failed_dataset_steps=(params.failed_dataset_steps
                                  + int(counts.get("failed_dataset_steps", 0))),
        )

    async def _plan(self, params: "RerunOcrParams", plan_hash: str):
        return await workflow.execute_child_workflow(
            OcrRunPlan.run,
            OcrRunPlanParams(params.collectionname, params.collection_dataset,
                             params.op_id, plan_hash, parts_version=params.parts_version,
                             separated=params.separated),
            id=f"run-ocr-plan-{params.op_id}-{plan_hash}",
            task_queue="processing-common-queue",
            search_attributes=dataset_search_attributes(params.collection_dataset),
        )

    async def _dataset_steps(self, params: "RerunOcrParams") -> int:
        """Refresh the entity terms and compact the shards. Returns the failed steps."""
        failed = await execute_dataset_step(
            index_entity_terms,
            BuildVfsNodesParams(params.collectionname, params.collection_dataset), 30,
            params.collectionname, params.collection_dataset, params.op_id,
        )
        failed += await execute_dataset_step(
            compact_collection_shards,
            CompactCollectionShardsParams(params.collectionname, False, params.op_id), 10,
            params.collectionname, params.collection_dataset, params.op_id,
        )
        return failed


@workflow.defn
class OcrRunPlan:
    """The open OCR targets of one plan: OCR stages, then text steps, then settlement.

    See `tasks/P_admin/ocr_rerun.py`. It reads and writes no plan-finished marker. It
    fails when a target of the plan is still open after its work, and the parent
    `RerunOcr` counts it as a failed plan.
    """

    # The downloads, stages and cleanups of this run use the queues of one host
    # (tasks/host_queue.py). The run claims the host at its first download. A lost host
    # fails the run, and the operator runs it again. An execution without the claim
    # (plan_host_claimed) uses the shared queues.
    _host: str | None = None

    async def _claim_host(self) -> str:
        if self._host is None:
            host = ""
            if plan_host_claimed():
                host = await workflow.execute_activity(
                    claim_plan_host, task_queue="processing-common-queue",
                    start_to_close_timeout=timedelta(minutes=1), heartbeat_timeout=HEARTBEAT_TIMEOUT,
                    retry_policy=RetryPolicy(maximum_attempts=ACTIVITY_MAX_ATTEMPTS))
            self._host = host
        return self._host

    @workflow.run
    async def run(self, params: "OcrRunPlanParams") -> dict:
        parts_version = workflow.patched("ocr-run-pdf-parts")
        if parts_version:
            params = dataclasses.replace(params, parts_version=True)
            if workflow.patched(OCR_DESCRIPTOR_PATCH):
                return await self._paged(params)
        work = await workflow.execute_activity(
            load_ocr_run_plan,
            params,
            start_to_close_timeout=timedelta(minutes=30),
            heartbeat_timeout=HEARTBEAT_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=ACTIVITY_MAX_ATTEMPTS),
        )
        total_bytes = sum(file.file_size_bytes for file in work.files)
        if work.files:
            await self._claim_host()
            downloaded = await execute_pinned(
                download_plan_files,
                DownloadPlanFilesParams(
                    collectionname=params.collectionname,
                    collection_dataset=params.collection_dataset,
                    plan_hash=params.plan_hash,
                    items=[{"item_hash": file.item_hash,
                            "file_size_bytes": file.file_size_bytes,
                            "s3_url": file.s3_url} for file in work.files],
                    base_temp_dir=OCR_RUN_TEMP_DIR,
                ),
                queue="processing-common-queue", host=self._host,
                # The rule of ExecuteSinglePlan: 900 s and the size at 100 kbit/s.
                start_to_close_timeout=timedelta(seconds=900 + math.ceil(total_bytes / 12_500)),
                heartbeat_timeout=HEARTBEAT_TIMEOUT,
                retry_policy=RetryPolicy(maximum_attempts=ACTIVITY_MAX_ATTEMPTS),
            )
            groups = [work.files[i:i + PLAN_GROUP_SIZE]
                      for i in range(0, len(work.files), PLAN_GROUP_SIZE)]
            results = await run_with_window(
                [functools.partial(self._group, params, downloaded.get("out_dir"), index, group, parts_version)
                 for index, group in enumerate(groups)],
                MAX_PLAN_DRIVERS,
            )
            for result in results:
                if isinstance(result, BaseException):
                    raise result

        candidates = sorted({file.item_hash for file in work.files if parts_version or file.image_engines}
                            | set(work.index_hashes))
        pending: list = []
        if candidates:
            pending = await workflow.execute_activity(
                ocr_text_pending_index,
                OcrTextPendingParams(params.collectionname, params.collection_dataset,
                                     params.op_id, params.plan_hash, candidates),
                start_to_close_timeout=timedelta(minutes=30),
                heartbeat_timeout=HEARTBEAT_TIMEOUT,
                retry_policy=RetryPolicy(maximum_attempts=ACTIVITY_MAX_ATTEMPTS),
            )
        if pending:
            await self._text_steps(params, pending)

        settlement = await workflow.execute_activity(
            settle_ocr_run_targets,
            SettleOcrRunTargetsParams(params.collectionname, params.collection_dataset,
                                      params.op_id, params.plan_hash, parts_version=parts_version),
            start_to_close_timeout=timedelta(minutes=30),
            heartbeat_timeout=HEARTBEAT_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=ACTIVITY_MAX_ATTEMPTS),
        )
        if work.files:
            await execute_pinned(
                cleanup_plan_dir,
                CleanupPlanDirParams(params.collectionname, params.collection_dataset,
                                     params.plan_hash, OCR_RUN_TEMP_DIR),
                queue="processing-common-queue", host=self._host,
                start_to_close_timeout=timedelta(seconds=900 + math.ceil(total_bytes / 12_500)),
                heartbeat_timeout=HEARTBEAT_TIMEOUT,
                retry_policy=RetryPolicy(maximum_attempts=ACTIVITY_MAX_ATTEMPTS),
            )
        if settlement.remaining:
            raise ApplicationError(
                f"{settlement.remaining} OCR targets of plan {params.plan_hash} are not done "
                "after its run",
                type=OCR_RUN_INCOMPLETE,
                non_retryable=True,
            )
        return {"files": len(work.files), "indexed": len(pending),
                "settled": settlement.settled}

    async def _paged(self, params: "OcrRunPlanParams") -> dict:
        """Run bounded descriptor pages after one stored-result recovery."""
        activity_options = dict(start_to_close_timeout=timedelta(minutes=30),
                                retry_policy=RetryPolicy(maximum_attempts=ACTIVITY_MAX_ATTEMPTS))
        await workflow.execute_activity(prepare_ocr_run_plan, params,
                                        heartbeat_timeout=HEARTBEAT_TIMEOUT, **activity_options)
        after = ""
        files_count = indexed_count = page_index = 0
        exhausted = False
        while not exhausted:
            pages = []
            for _ in range(OCR_DESCRIPTOR_WINDOW):
                work = await workflow.execute_activity(
                    load_ocr_run_plan_page,
                    OcrRunPlanPageParams(params.collectionname, params.collection_dataset,
                                         params.op_id, params.plan_hash, True, after=after),
                    heartbeat_timeout=HEARTBEAT_TIMEOUT, **activity_options)
                if not work.after:
                    exhausted = True
                    break
                pages.append(functools.partial(self._run_page, params, work, page_index))
                after = work.after
                page_index += 1
            for outcome in await asyncio.gather(*[page() for page in pages], return_exceptions=True):
                if isinstance(outcome, BaseException):
                    raise outcome
                files_count += outcome[0]
                indexed_count += outcome[1]
        settlement = await workflow.execute_activity(
            settle_ocr_run_targets_diagnostic,
            SettleOcrRunTargetsParams(params.collectionname, params.collection_dataset,
                                      params.op_id, params.plan_hash, parts_version=True),
            heartbeat_timeout=HEARTBEAT_TIMEOUT, **activity_options)
        if settlement.remaining:
            raise ApplicationError(
                f"{settlement.remaining} OCR targets of plan {params.plan_hash} are not done after its run: "
                + "; ".join(settlement.samples), type=OCR_RUN_INCOMPLETE, non_retryable=True)
        return {"files": files_count, "indexed": indexed_count, "settled": settlement.settled}

    async def _run_page(self, params: "OcrRunPlanParams", work, page_index: int) -> tuple[int, int]:
        """Process one descriptor page with its own temporary directory and child identities."""
        activity_options = dict(start_to_close_timeout=timedelta(minutes=30),
                                retry_policy=RetryPolicy(maximum_attempts=ACTIVITY_MAX_ATTEMPTS))
        total_bytes = sum(file.file_size_bytes for file in work.files)
        temp_plan = f"{params.plan_hash}-page-{page_index}"
        indexed_count = 0
        try:
            if work.files:
                await self._claim_host()
                downloaded = await execute_pinned(
                    download_plan_files,
                    DownloadPlanFilesParams(params.collectionname, params.collection_dataset,
                                            temp_plan,
                                            [{"item_hash": file.item_hash,
                                              "file_size_bytes": file.file_size_bytes,
                                              "s3_url": file.s3_url} for file in work.files],
                                            OCR_RUN_TEMP_DIR),
                    queue="processing-common-queue", host=self._host,
                    start_to_close_timeout=timedelta(seconds=900 + math.ceil(total_bytes / 12_500)),
                    heartbeat_timeout=HEARTBEAT_TIMEOUT,
                    retry_policy=RetryPolicy(maximum_attempts=ACTIVITY_MAX_ATTEMPTS))
                await self._group(params, downloaded["out_dir"], page_index, work.files, True)
            candidates = sorted({file.item_hash for file in work.files} | set(work.index_hashes))
            if candidates:
                pending = await workflow.execute_activity(
                    ocr_text_pending_index,
                    OcrTextPendingParams(params.collectionname, params.collection_dataset,
                                         params.op_id, params.plan_hash, candidates),
                    heartbeat_timeout=HEARTBEAT_TIMEOUT, **activity_options)
                if pending:
                    await self._text_steps(params, pending, suffix=f"-page-{page_index}")
                indexed_count = len(pending)
        finally:
            if work.files:
                await asyncio.shield(execute_pinned(
                    cleanup_plan_dir,
                    CleanupPlanDirParams(params.collectionname, params.collection_dataset,
                                         temp_plan, OCR_RUN_TEMP_DIR),
                    queue="processing-common-queue", host=self._host,
                    heartbeat_timeout=HEARTBEAT_TIMEOUT, **activity_options))
        return len(work.files), indexed_count

    async def _group(self, params: "OcrRunPlanParams", out_dir: str, index: int,
                     files: list, parts_version: bool = False) -> None:
        """Preview and OCR of one group of files, its errors, and its settlement."""
        starts: dict = {}

        def batch_file(file: "OcrRunFile", **fields) -> "BatchFile":
            return BatchFile(item_hash=file.item_hash, file_path=f"{out_dir}/{file.item_hash}",
                             file_size_bytes=file.file_size_bytes, **fields)

        async def run_stage(name: str, chosen: list, items: list, engine: str = "") -> list:
            """One stage activity, as `(file, result)` pairs. A failed activity fails each file."""
            if not chosen:
                return []
            starts[name, engine] = workflow.now()
            try:
                batch = await execute_pinned(
                    name,
                    StageBatchParams(
                        collectionname=params.collectionname,
                        collection_dataset=params.collection_dataset,
                        plan_hash=params.plan_hash,
                        files=items,
                        op_id=params.op_id,
                        engine=engine,
                    ),
                    result_type=BatchResult,
                    start_to_close_timeout=timedelta(seconds=stage_timeout_seconds(
                        name, [item.file_size_bytes for item in items])),
                    heartbeat_timeout=HEARTBEAT_TIMEOUT,
                    # No attempt limit, as in the group workflow of ingestion. The runner
                    # fails the stage after consecutive attempts that finish no new file.
                    retry_policy=RetryPolicy(maximum_attempts=0),
                    queue=STAGE_QUEUES[name], host=self._host,
                )
                return list(zip(chosen, batch.results))
            except ActivityError as exc:
                return list(zip(chosen, stage_failure_results(
                    name, [file.item_hash for file in chosen], exc)))

        images = [file for file in files if file.image_engines]
        preview_images = [file for file in files if file.preview or file.image_engines] if parts_version else images
        outcomes: dict = {}

        async def image_ocr() -> None:
            # OCR reads the preview of an uncommon image format, so it waits for it. A
            # failed preview has no error name, and the OCR stage reads the original.
            outcomes["make_image_preview_batch", ""] = await run_stage("make_image_preview_batch", preview_images, [
                batch_file(file, mime_types=list(file.mime_types), routes=["image"])
                for file in preview_images])

            async def engine_ocr(engine: str) -> None:
                chosen = [file for file in images if engine in file.image_engines]
                outcomes["run_ocr_batch", engine] = await run_stage(
                    "run_ocr_batch", chosen, [batch_file(file) for file in chosen], engine)
                if parts_version:
                    pdf_images = [file for file in files if engine in file.image_pdf_engines or engine in file.image_engines]
                    outcomes["make_image_pdf_batch", engine] = await run_stage(
                        "make_image_pdf_batch", pdf_images, [batch_file(file) for file in pdf_images], engine)

            await asyncio.gather(*[engine_ocr(engine) for engine in OCR_ENGINES])

        async def pdf_ocr(engine: str) -> None:
            chosen = [file for file in files if engine in file.pdf_engines]
            outcomes["run_ocr_pdf_batch", engine] = await run_stage(
                "run_ocr_pdf_batch", chosen, [batch_file(file) for file in chosen], engine)

        if parts_version:
            from tasks.P3_parse_files.pdf_chain import run_pdf_chain
            pdf_files = [file for file in files if file.prepare or file.pdf_engines]
            sources = [batch_file(file, source_kind=file.source_kind, file_names=file.file_names)
                       for file in pdf_files]
            async def pdf_stages(name, items, engine=""):
                chosen = [next(file for file in pdf_files if file.item_hash == item.item_hash) for item in items]
                return [result for _, result in await run_stage(name, chosen, items, engine)]
            async def new_pdf_chain():
                from tasks.P3_parse_files.pdf_cursor import PDF_CURSOR_PATCH
                preparation, variants = await run_pdf_chain(
                    sources, pdf_stages,
                    cursor_context=params if workflow.patched(PDF_CURSOR_PATCH) else None,
                    host=self._host or "")
                outcomes["pdf_prepare_batch", ""] = [(file, preparation[file.item_hash])
                                                      for file in pdf_files if file.item_hash in preparation]
                for engine in OCR_ENGINES:
                    outcomes["pdf_ocr_finalize_batch", engine] = [
                        (file, variants[file.item_hash, engine]) for file in pdf_files
                        if (file.item_hash, engine) in variants]
            results = await asyncio.gather(image_ocr(), new_pdf_chain(), return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException):
                    raise result
        else:
            await asyncio.gather(image_ocr(), *[pdf_ocr(engine) for engine in OCR_ENGINES])

        # One error row for each failed file of each stage, in a fixed order. The groups of
        # one plan share a run id, so the call site of each source id names the group.
        run_id = workflow.info().run_id
        errors, task_ids, error_starts, hashes = [], [], [], []
        error_stages = [("run_ocr_batch", ocr_error_name), ("run_ocr_pdf_batch", ocr_pdf_error_name)]
        if parts_version:
            for file, result in outcomes.get(("make_image_preview_batch", ""), []):
                if result.status == "failed":
                    errors.append(file_error(result))
                    task_ids.append("make_image_preview")
                    error_starts.append(starts.get(("make_image_preview_batch", ""), workflow.now()))
                    hashes.append(file.item_hash)
            error_stages += [("make_image_pdf_batch", lambda engine: f"make_image_pdf[{engine}]"),
                             ("pdf_ocr_finalize_batch", ocr_pdf_error_name)]
            for file, result in outcomes.get(("pdf_prepare_batch", ""), []):
                if result.status == "failed":
                    errors.append(file_error(result))
                    task_ids.append("make_pdf_preview" if file.source_kind == "preview" and result.task_name == "make_pdf_preview" else "pdf_process")
                    error_starts.append(starts.get(("pdf_prepare_batch", ""), workflow.now()))
                    hashes.append(file.item_hash)
        for name, error_name in error_stages:
            for engine in OCR_ENGINES:
                for file, result in outcomes.get((name, engine), []):
                    if result.status != "failed":
                        continue
                    errors.append(file_error(result))
                    task_ids.append(error_name(engine))
                    error_starts.append(starts.get((name, engine), workflow.now()))
                    hashes.append(file.item_hash)
        await record_errors_from_results(
            errors,
            source_execution_ids=[source_execution_id(run_id, f"P3.ocr_run.{index}", n)
                                  for n in range(len(errors))],
            task_ids=task_ids,
            starts=error_starts,
            collectionname=params.collectionname,
            collection_dataset=params.collection_dataset,
            item_hashes=hashes,
            op_id=params.op_id,
            start_to_close_timeout_seconds=FILE_BASE_SECONDS,
        )

        # New OCR text opens its index target before the OCR targets settle, so the
        # progress total grows before the progress can reach it.
        if images or parts_version:
            await workflow.execute_activity(
                ocr_text_pending_index,
                OcrTextPendingParams(params.collectionname, params.collection_dataset,
                                     params.op_id, params.plan_hash,
                                     [file.item_hash for file in (files if parts_version else images)]),
                start_to_close_timeout=timedelta(minutes=30),
                heartbeat_timeout=HEARTBEAT_TIMEOUT,
                retry_policy=RetryPolicy(maximum_attempts=ACTIVITY_MAX_ATTEMPTS),
            )
        await workflow.execute_activity(
            settle_ocr_run_targets,
            SettleOcrRunTargetsParams(params.collectionname, params.collection_dataset,
                                      params.op_id, params.plan_hash,
                                      [file.item_hash for file in files], parts_version=parts_version),
            start_to_close_timeout=timedelta(minutes=30),
            heartbeat_timeout=HEARTBEAT_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=ACTIVITY_MAX_ATTEMPTS),
        )

    async def _text_steps(self, params: "OcrRunPlanParams", hashes: list, suffix: str = "", strict: bool = False) -> list:
        """P4 and P5 together, then P6, for the files whose OCR text is not indexed.

        Date resolution and the canonical type do not run: OCR text changes neither. A
        separated run scans only the regex signals before P6. Its NER and vectors follow
        in their own update tracks, and P6 indexes the text with empty entity values.
        Returns the files with a text above the regex scanner request limit
        (`OCR_REGEX_SIZE_FAILURE_PATCH`) of a separated or a strict run. P6 does not index them.
        """
        attributes = dataset_search_attributes(params.collection_dataset)
        common = dict(task_queue="processing-common-queue", search_attributes=attributes)
        # Only legacy operations reach the strict run that is not separated.
        report = workflow.patched(OCR_REGEX_SIZE_FAILURE_PATCH) if params.separated or strict else False
        if params.separated:
            scanned = await workflow.execute_child_workflow(
                ScanRegexEntitiesForPlan.run,
                ScanRegexEntitiesForPlanParams(
                    collectionname=params.collectionname,
                    collection_dataset=params.collection_dataset,
                    plan_hash=params.plan_hash, op_id=params.op_id, item_hashes=hashes, fail_on_errors=strict,
                    report_size_failures=report),
                id=f"run-ocr-regex-{params.op_id}-{params.plan_hash}{suffix}", **common)
            size_failed = sorted(scanned.get("size_failed_hashes", [])) if report and isinstance(scanned, dict) else []
            indexed = [h for h in hashes if h not in size_failed]
            if indexed:
                await workflow.execute_child_workflow(
                    IndexDatasetPlan.run,
                    IndexDatasetPlanParams(
                        collectionname=params.collectionname,
                        collection_dataset=params.collection_dataset,
                        plan_hash=params.plan_hash, op_id=params.op_id, item_hashes=indexed, fail_on_errors=strict),
                    id=f"run-ocr-index-{params.op_id}-{params.plan_hash}{suffix}", **common)
            return size_failed
        results = await asyncio.gather(
            workflow.execute_child_workflow(
                ExtractEntitiesForPlan.run,
                ExtractEntitiesForPlanParams(
                    collectionname=params.collectionname,
                    collection_dataset=params.collection_dataset,
                    plan_hash=params.plan_hash, op_id=params.op_id, item_hashes=hashes, fail_on_errors=strict),
                id=f"run-ocr-entities-{params.op_id}-{params.plan_hash}{suffix}", **common),
            workflow.execute_child_workflow(
                ScanRegexEntitiesForPlan.run,
                ScanRegexEntitiesForPlanParams(
                    collectionname=params.collectionname,
                    collection_dataset=params.collection_dataset,
                    plan_hash=params.plan_hash, op_id=params.op_id, item_hashes=hashes, fail_on_errors=strict,
                    report_size_failures=report),
                id=f"run-ocr-regex-{params.op_id}-{params.plan_hash}{suffix}", **common),
            workflow.execute_child_workflow(
                ChunkEmbedForPlan.run,
                ChunkEmbedForPlanParams(
                    collectionname=params.collectionname,
                    collection_dataset=params.collection_dataset,
                    plan_hash=params.plan_hash, op_id=params.op_id, item_hashes=hashes, fail_on_errors=strict),
                id=f"run-ocr-embed-{params.op_id}-{params.plan_hash}{suffix}", **common),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result
        scanned = results[1]
        size_failed = sorted(scanned.get("size_failed_hashes", [])) if report and isinstance(scanned, dict) else []
        indexed = [h for h in hashes if h not in size_failed]
        if indexed:
            await workflow.execute_child_workflow(
                IndexDatasetPlan.run,
                IndexDatasetPlanParams(
                    collectionname=params.collectionname,
                    collection_dataset=params.collection_dataset,
                    plan_hash=params.plan_hash, op_id=params.op_id, item_hashes=indexed, fail_on_errors=strict),
                id=f"run-ocr-index-{params.op_id}-{params.plan_hash}{suffix}", **common)
        return size_failed


@workflow.defn
class ChangeOcrLanguages:
    """Apply a dataset's new OCR language settings, end to end.

    See `tasks/P_admin/ocr_languages.py` for why the order of the stages below is not
    interchangeable. Every stage merges its name and its counters into the operation
    row's `detail` before it starts, so a change that is still running says which of the
    four stages it is in rather than only that it has not finished.

    It is always a child of the `change_ocr_languages` operation, and the operation owns
    the row's state: this workflow reports stages and raises, and the parent is what
    writes `finished` or `errored`. Writing a terminal state from in here would release
    the operations lock while this workflow was still deleting variants.
    """

    @workflow.run
    async def run(self, params: "ApplyOcrLanguagesParams") -> dict:
        if workflow.patched("automatic-ocr-v1"):
            raise ApplicationError("Manual OCR settings are retired", type="RetiredOcrSetting", non_retryable=True)
        async def progress(stage: str, extra: dict | None = None) -> None:
            await workflow.execute_activity(
                report_ocr_language_progress,
                OcrStageParams(
                    collectionname=params.collectionname,
                    collection_dataset=params.collection_dataset,
                    op_id=params.op_id,
                    stage=stage,
                    detail=json.dumps(extra or {}),
                ),
                start_to_close_timeout=timedelta(minutes=5),
                heartbeat_timeout=HEARTBEAT_TIMEOUT,
                retry_policy=RetryPolicy(maximum_attempts=ACTIVITY_MAX_ATTEMPTS),
            )

        diff = await workflow.execute_activity(
            begin_ocr_language_job,
            params,
            start_to_close_timeout=timedelta(minutes=10),
            heartbeat_timeout=HEARTBEAT_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=ACTIVITY_MAX_ATTEMPTS),
        )

        if not diff.changed_engines:
            # The settings are already what was asked for. Saying so is better than
            # re-running the corpus to reach the state it is already in.
            await progress("no change")
            return {"execution_counts": {}}

        reopened = await workflow.execute_activity(
            reopen_plans_for_ocr_change,
            ReopenParams(
                collectionname=params.collectionname,
                collection_dataset=params.collection_dataset,
                engines=diff.changed_engines,
            ),
            start_to_close_timeout=timedelta(minutes=30),
            heartbeat_timeout=HEARTBEAT_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=ACTIVITY_MAX_ATTEMPTS),
        )
        await progress("reopened plans", {"plans": reopened})

        execution_counts = {}
        if reopened:
            # The re-run carries the whole downstream chain with it. Parse, OCR, NER,
            # chunk+embed and index are all stages of ExecutePlans, so "re-run" and
            # "reindex" in the spec are one call, not two.
            await progress("reprocessing")
            execution_counts = await workflow.execute_child_workflow(
                ExecutePlans.run,
                ExecutePlansParams(
                    collectionname=params.collectionname,
                    collection_dataset=params.collection_dataset,
                    base_temp_dir="/tmp/hoover4",
                    op_id=params.op_id,
                ),
                id=f"ocr-languages-execute-{params.op_id}",
                task_queue="processing-common-queue",
                search_attributes=dataset_search_attributes(params.collection_dataset),
            )

        purged = {}
        if diff.removed_variants:
            await progress("purging dropped variants",
                           {"removed": diff.removed_variants})
            purged = await workflow.execute_activity(
                purge_dropped_ocr_variants,
                PurgeVariantsParams(
                    collectionname=params.collectionname,
                    collection_dataset=params.collection_dataset,
                    variants=diff.removed_variants,
                    removed_pairs=diff.removed_pairs,
                ),
                start_to_close_timeout=timedelta(minutes=60),
                heartbeat_timeout=HEARTBEAT_TIMEOUT,
                retry_policy=RetryPolicy(maximum_attempts=ACTIVITY_MAX_ATTEMPTS),
            )

            await progress("deleting derived objects")
            await workflow.execute_activity(
                delete_orphaned_derived_pdfs,
                PurgeVariantsParams(
                    collectionname=params.collectionname,
                    collection_dataset=params.collection_dataset,
                    variants=diff.removed_variants,
                    removed_pairs=diff.removed_pairs,
                ),
                start_to_close_timeout=timedelta(minutes=60),
                heartbeat_timeout=HEARTBEAT_TIMEOUT,
                retry_policy=RetryPolicy(maximum_attempts=ACTIVITY_MAX_ATTEMPTS),
            )

        await progress("done", {
            "plans": reopened,
            "added": diff.added_variants,
            "removed": diff.removed_variants,
            "purged": purged,
        })
        return {"execution_counts": execution_counts}


@workflow.defn
class CollectEtaSamples:
    """Self-scheduling ETA sampler for the admin processing page.

    Runs one sampling pass (the ``collect_eta_samples`` activity), then sleeps
    for ``20 x mean(last 10 pass durations)``. See ``eta_collector`` for the
    estimate and throttle rules. A singleton: started once at worker bootstrap
    with workflow id ``collect-eta-samples`` and ``USE_EXISTING`` conflict
    policy, so worker restarts never duplicate it.

    State (throttle history and the finished-collection skip set) is carried
    across ``continue_as_new`` every ``CONTINUE_AS_NEW_PASSES`` passes to bound
    the workflow history. ``passes`` is reset to 0 before that call, otherwise
    the next run is already at the threshold and continue-as-news every pass
    with no sleep.
    """

    @workflow.run
    async def run(self, state: "EtaCollectorState | None" = None) -> str:
        if state is None:
            state = EtaCollectorState()

        while True:
            now = workflow.now().timestamp()
            skip = [c for c, recheck_at in state.finished.items() if recheck_at > now]

            try:
                result = await workflow.execute_activity(
                    collect_eta_samples,
                    CollectEtaSamplesParams(skip_collections=skip),
                    start_to_close_timeout=timedelta(minutes=30),
                    heartbeat_timeout=HEARTBEAT_TIMEOUT,
                    retry_policy=RetryPolicy(maximum_attempts=2),
                )
            except ActivityError as exc:
                if _is_cancellation(exc):
                    raise
                workflow.logger.warning("ETA sampling failed: %s", exc)
            else:
                state.recent_durations_ms.append(result.duration_ms)
                state.recent_durations_ms = state.recent_durations_ms[-THROTTLE_HISTORY:]
                for c in result.completed_collections:
                    state.finished[c] = now + FINISHED_RECHECK_SECONDS
                for c in result.active_collections:
                    state.finished.pop(c, None)

            try:
                await workflow.execute_activity(
                    supervise_operations,
                    task_queue="operations-queue",
                    start_to_close_timeout=timedelta(minutes=30),
                    heartbeat_timeout=HEARTBEAT_TIMEOUT,
                    retry_policy=RetryPolicy(maximum_attempts=2),
                )
            except ActivityError as exc:
                if _is_cancellation(exc):
                    raise
                workflow.logger.warning("Operation supervision failed: %s", exc)

            # The agent run sweep. A run that was open before this call existed replays
            # with no marker and skips it until its next continue-as-new.
            if workflow.patched("agent-run-sweep"):
                try:
                    await workflow.execute_activity(
                        supervise_agent_runs,
                        task_queue="operations-queue",
                        start_to_close_timeout=timedelta(minutes=10),
                        heartbeat_timeout=HEARTBEAT_TIMEOUT,
                        retry_policy=RetryPolicy(maximum_attempts=2),
                    )
                except ActivityError as exc:
                    if _is_cancellation(exc):
                        raise
                    workflow.logger.warning("Agent run supervision failed: %s", exc)
            state.passes += 1

            if state.passes >= CONTINUE_AS_NEW_PASSES:
                # continue_as_new carries this dataclass into the next run. Leaving
                # `passes` at the threshold makes the next run continue-as-new on
                # every pass with no sleep, so the 60 s floor never applies.
                state.passes = 0
                workflow.continue_as_new(state)

            await asyncio.sleep(next_interval_seconds(state.recent_durations_ms))


def _is_cancellation(exc: BaseException) -> bool:
    """Return whether an activity failure contains a cancellation."""
    current: BaseException | None = exc
    while current is not None:
        if isinstance(current, (CancelledError, asyncio.CancelledError)):
            return True
        cause = getattr(current, "cause", None)
        current = cause if isinstance(cause, BaseException) else None
    return False


@workflow.defn
class SweepChatArtifacts:
    """Daily clean-up pass over `chat_artifacts`: the artifacts of deleted chats and objects
    without a row. No artifact expires by age.

    A singleton like ``CollectEtaSamples``, started once at worker bootstrap with
    ``USE_EXISTING`` so worker restarts never duplicate it. It sleeps rather than using a
    Temporal cron schedule for the same reason that one does: the state and the cadence
    stay in one place, and a missed day is caught by the next pass rather than piling up
    as overlapping cron executions.
    """

    @workflow.run
    async def run(self) -> str:
        last = ""
        # 24 passes, then continue_as_new: bounded history, one month of it.
        for _ in range(24):
            await workflow.sleep(timedelta(hours=24))
            last = await workflow.execute_activity(
                sweep_chat_artifacts,
                start_to_close_timeout=timedelta(minutes=30),
                heartbeat_timeout=HEARTBEAT_TIMEOUT,
                retry_policy=RetryPolicy(maximum_attempts=2),
            )
            workflow.logger.info("chat artifact sweep: %s", last)
        workflow.continue_as_new()
        return last


#: Sleep between passes of ``FillVfsSubtreeStats`` when no dataset needs a fill.
SUBTREE_FILL_IDLE = timedelta(minutes=10)


@workflow.defn
class FillVfsSubtreeStats:
    """Writes the subtree file and byte counts of datasets that do not have them.

    ``build_vfs_nodes`` writes the values on every processing run. A dataset processed
    before the columns existed keeps -1 until its next run, so this singleton rebuilds
    such datasets one at a time, through the same activity and the same stale sweep. It
    runs apart from ``CollectEtaSamples``: a build of a large dataset takes minutes, and
    that loop also supervises operations and agent runs.

    Started once at worker bootstrap with ``USE_EXISTING``, like ``CollectEtaSamples``.
    """

    @workflow.run
    async def run(self) -> str:
        filled = 0
        # Bounded history: continue_as_new after this many passes.
        for _ in range(200):
            try:
                target = await workflow.execute_activity(
                    find_dataset_without_subtree_stats,
                    start_to_close_timeout=timedelta(minutes=5),
                    heartbeat_timeout=HEARTBEAT_TIMEOUT,
                    retry_policy=RetryPolicy(maximum_attempts=2),
                )
                if target is not None:
                    await workflow.execute_activity(
                        build_vfs_nodes, target,
                        start_to_close_timeout=timedelta(minutes=30),
                        heartbeat_timeout=HEARTBEAT_TIMEOUT,
                        retry_policy=RetryPolicy(maximum_attempts=2),
                        task_queue=INDEXING_TASK_QUEUE,
                    )
                    filled += 1
                    workflow.logger.info("subtree values written for %s", target.collection_dataset)
                    continue
            except ActivityError as exc:
                if _is_cancellation(exc):
                    raise
                workflow.logger.warning("Subtree value fill failed: %s", exc)
            await workflow.sleep(SUBTREE_FILL_IDLE)
        workflow.continue_as_new()
        return f"{filled} datasets filled"
