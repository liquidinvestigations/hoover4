"""Indexing workflows for processing plan content and metadata."""

from dataclasses import dataclass
from datetime import datetime
import logging
from asyncio import gather
from datetime import timedelta
from temporalio import workflow
from temporalio.common import RetryPolicy
from typing import Any

log = logging.getLogger(__name__)


with workflow.unsafe.imports_passed_through():
    from tasks.heartbeat import ACTIVITY_MAX_ATTEMPTS, HEARTBEAT_TIMEOUT
    from tasks.plan_utils import FetchPlanHashesParams, fetch_plan_hashes
    from tasks.P3_parse_files.parse_common import record_errors_from_results, source_execution_id
    from .params import (
        BuildVfsNodesParams,
        FinalizeIndexBatchParams,
        IndexDatasetPlanParams,
        IndexedTextResult,
        IndexShardParams,
        PlanShardsParams,
        RecordIndexedParams,
        RefreshDocumentLocationsParams,
    )
    from .activities import (
        build_vfs_nodes,
        index_entity_terms,
        index_text_pages,
        index_text_pages_with_versions,
        index_text_pages_with_receipts,
        index_vectors,
        index_vfs_structure,
        refresh_stale_document_locations,
    )
    from .shard_planner import finalize_index_batch, plan_shards, record_indexed

# plan_shards mutates the shard ledger and must never run concurrently for the
# same collection: it goes to a dedicated queue served by exactly one worker
# with max_concurrent_activities=1. See shard_planner.py's module docstring.
PLANNER_TASK_QUEUE = "processing-index-planner-queue"
INDEXING_TASK_QUEUE = "processing-indexing-queue"
# Manticore can restart while a collection is being indexed. The eleven waits total
# 2,110 seconds, which lets an index activity outlast that restart without making a
# data error retryable.
MANTICORE_RETRY = RetryPolicy(
    maximum_attempts=12,
    initial_interval=timedelta(seconds=10),
    backoff_coefficient=2,
    maximum_interval=timedelta(seconds=300),
)
# The patch id of the text writer that returns the OCR text versions it read, which
# record_indexed stores as index receipts in ocr_indexed_text.
OCR_TEXT_VERSIONS_PATCH = "index-ocr-text-versions"
DURABLE_TEXT_RECEIPTS_PATCH = "index-durable-text-receipts"
INDEXING_CHUNKS_PER_WINDOW = 8
INDEX_ACK_BATCH_SIZE = 100
# build_email_graph deletes the rows of its collection that are older than its own
# start, so two runs on one collection can delete each other's rows. This queue is
# served by exactly one process with one slot for the whole deployment.
EMAIL_GRAPH_TASK_QUEUE = "processing-email-graph-queue"


@dataclass
class ScheduledChunk:
    """One writer chunk scheduled against one shard: both writer activities for the same
    hashes, kept together so results never rely on positional alignment across parallel
    lists."""

    shard_name: str
    hashes: list[str]
    started: datetime
    pages_future: Any
    vectors_future: Any
    ordinal: int


@workflow.defn
class IndexDatasetPlan:
    """Index one plan, or its `item_hashes` when set, into the collection's Manticore shards.

    New text writers persist exact receipts and return document hashes.
    Legacy histories retain their activity contracts and command order.
    """
    @workflow.run
    async def run(self, params: IndexDatasetPlanParams) -> str:
        INDEXING_CHUNK_SIZE = 100
        INDEXING_TIMEOUT = timedelta(minutes=45)

        if params.item_hashes:
            plan_hashes = sorted(set(params.item_hashes))
        else:
            plan_hashes = await workflow.execute_activity(
                fetch_plan_hashes,
                    FetchPlanHashesParams(collectionname=params.collectionname, collection_dataset=params.collection_dataset, plan_hash=params.plan_hash),
                start_to_close_timeout=timedelta(minutes=10),
                heartbeat_timeout=HEARTBEAT_TIMEOUT,
                retry_policy=RetryPolicy(maximum_attempts=2),
            )

        # ClickHouse vfs_nodes and the canonical file type are built once per
        # ExecutePlans batch, before these per-plan children run. Manticore vfs is
        # upserted once on the terminal batch. The email graph is built once at the
        # end of each ExecutePlans run. This workflow writes shards only.

        assignments = await workflow.execute_activity(
            plan_shards,
            PlanShardsParams(collectionname=params.collectionname, collection_dataset=params.collection_dataset,
                             plan_hash=params.plan_hash, hashes=plan_hashes,
                             vectors_only=params.vectors_only),
            start_to_close_timeout=timedelta(minutes=10),
            heartbeat_timeout=HEARTBEAT_TIMEOUT,
            retry_policy=MANTICORE_RETRY,
            task_queue=PLANNER_TASK_QUEUE,
        )

        # Legacy text writers keep their recorded result contracts.
        with_receipts = (not params.vectors_only
                         and workflow.patched(OCR_TEXT_VERSIONS_PATCH))
        durable_receipts = workflow.patched(DURABLE_TEXT_RECEIPTS_PATCH)
        text_writer = (index_text_pages_with_receipts if durable_receipts else
                       index_text_pages_with_versions if with_receipts else index_text_pages)
        chunk_specs = [
            (assignment.shard_name, assignment.hashes[start:start + INDEXING_CHUNK_SIZE])
            for assignment in assignments
            for start in range(0, len(assignment.hashes), INDEXING_CHUNK_SIZE)
        ]
        # Legacy histories scheduled every chunk in one workflow task.
        window_size = INDEXING_CHUNKS_PER_WINDOW if durable_receipts else max(1, len(chunk_specs))
        chunks: list[ScheduledChunk] = []
        pages_results = []
        vectors_results = []
        for window_start in range(0, len(chunk_specs), window_size):
            window = []
            for shard_name, chunk_hashes in chunk_specs[window_start:window_start + window_size]:
                shard_params = IndexShardParams(
                    collectionname=params.collectionname,
                    collection_dataset=params.collection_dataset,
                    plan_hash=params.plan_hash,
                    shard_name=shard_name,
                    hashes=chunk_hashes,
                    op_id=params.op_id,
                    # A strict caller fails on any file error, so its chunk fails as one.
                    skip_unscanned=not params.fail_on_errors,
                )
                chunk = ScheduledChunk(
                    shard_name=shard_name,
                    hashes=chunk_hashes,
                    ordinal=len(chunks),
                    started=workflow.now(),
                    pages_future=None if params.vectors_only else workflow.execute_activity(
                        text_writer, shard_params, start_to_close_timeout=INDEXING_TIMEOUT,
                        heartbeat_timeout=HEARTBEAT_TIMEOUT, retry_policy=MANTICORE_RETRY,
                        task_queue=INDEXING_TASK_QUEUE),
                    vectors_future=workflow.execute_activity(
                        index_vectors,
                        shard_params,
                        start_to_close_timeout=INDEXING_TIMEOUT,
                        heartbeat_timeout=HEARTBEAT_TIMEOUT,
                        retry_policy=MANTICORE_RETRY,
                        task_queue=INDEXING_TASK_QUEUE,
                    ),
                )
                chunks.append(chunk)
                window.append(chunk)
            if not params.vectors_only:
                pages_results.extend(await gather(
                    *[c.pages_future for c in window], return_exceptions=True))
            vectors_results.extend(await gather(
                *[c.vectors_future for c in window], return_exceptions=True))

        # A failed writer chunk (retries already exhausted) becomes one
        # processing_errors row per hash in the chunk, so every document that
        # missed indexing is individually visible as a failure.
        failed_results = []
        failed_task_ids = []
        failed_starts = []
        failed_hashes = []
        failed_source_ids = []
        # index_state tracks the text shard. A vector result cannot confirm that
        # the page transaction committed.
        indexed_entries: set[tuple[str, str]] = set()
        receipts: set[tuple[str, str, int, int]] = set()
        # Old histories used the union. Keep their command sequence on replay.
        text_only_ledger = workflow.patched("index-state-text-commits")
        for index, chunk in enumerate(chunks):
            writer_results = [(vectors_results[index], "P6_IndexVectors")]
            if not params.vectors_only:
                writer_results.insert(0, (pages_results[index], "P6_IndexTextPages"))
            for res, task_id in writer_results:
                if isinstance(res, Exception):
                    for item_hash in chunk.hashes:
                        failed_results.append(res)
                        failed_task_ids.append(task_id)
                        failed_starts.append(chunk.started)
                        failed_hashes.append(item_hash)
                        failed_source_ids.append(source_execution_id(
                            workflow.info().run_id,
                            "P6.text" if task_id == "P6_IndexTextPages" else "P6.vectors",
                            chunk.ordinal))
                elif task_id == "P6_IndexTextPages" or not text_only_ledger:
                    if isinstance(res, IndexedTextResult):
                        receipts.update(tuple(receipt) for receipt in res.ocr_text_versions)
                        res = res.committed_hashes
                    for item_hash in res:
                        indexed_entries.add((chunk.shard_name, item_hash))
        await record_errors_from_results(
            failed_results,
            source_execution_ids=failed_source_ids,
            task_ids=failed_task_ids,
            starts=failed_starts,
            collectionname=params.collectionname,
            collection_dataset=params.collection_dataset,
            item_hashes=failed_hashes,
            op_id=params.op_id,
        )

        # Record what actually reached a shard before refreshing the ledger:
        # recompute_shard_ledger counts from index_state, so a permanently failed
        # writer chunk never inflates the shard budget.
        if indexed_entries and not params.vectors_only:
            entries = sorted(indexed_entries)
            ack_size = INDEX_ACK_BATCH_SIZE if durable_receipts else len(entries)
            for start in range(0, len(entries), ack_size):
                await workflow.execute_activity(
                    record_indexed,
                    RecordIndexedParams(
                        collectionname=params.collectionname,
                        collection_dataset=params.collection_dataset,
                        plan_hash=params.plan_hash,
                        entries=entries[start:start + ack_size],
                        ocr_text_versions=[] if durable_receipts else sorted(receipts),
                    ),
                    start_to_close_timeout=timedelta(minutes=10),
                    heartbeat_timeout=HEARTBEAT_TIMEOUT,
                    retry_policy=RetryPolicy(maximum_attempts=ACTIVITY_MAX_ATTEMPTS),
                    task_queue=PLANNER_TASK_QUEUE,
                )

        if not params.vectors_only:
            await workflow.execute_activity(
                finalize_index_batch,
                FinalizeIndexBatchParams(collectionname=params.collectionname,
                                         collection_dataset=params.collection_dataset,
                                         plan_hash=params.plan_hash),
                start_to_close_timeout=timedelta(minutes=10),
                heartbeat_timeout=HEARTBEAT_TIMEOUT,
                retry_policy=RetryPolicy(
                    maximum_attempts=6,
                    initial_interval=timedelta(seconds=30),
                    backoff_coefficient=2,
                    maximum_interval=timedelta(minutes=10),
                ),
                task_queue=PLANNER_TASK_QUEUE,
            )

        if params.fail_on_errors and failed_results:
            from temporalio.exceptions import ApplicationError
            raise ApplicationError("A required table dependency failed", non_retryable=True)

        log.info(f"[P6] Done: Indexing dataset plan {params.collection_dataset} {params.plan_hash}")
        return f"indexed {params.plan_hash}"


@workflow.defn
class RefreshDocumentLocations:
    """Rebuild the dataset tree and rewrite page-row folder attributes.

    Recovery entry for a dataset whose indexed `file_paths` lag `vfs_files`.
    It is not started at deployment. ExecutePlans also calls the page rewrite
    after a scan that produced no new plans.
    """

    @workflow.run
    async def run(self, params: RefreshDocumentLocationsParams) -> str:
        vfs_params = BuildVfsNodesParams(
            collectionname=params.collectionname,
            collection_dataset=params.collection_dataset,
        )
        await workflow.execute_activity(
            build_vfs_nodes,
            vfs_params,
            start_to_close_timeout=timedelta(minutes=30),
            heartbeat_timeout=HEARTBEAT_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=2),
            task_queue=INDEXING_TASK_QUEUE,
        )
        result = await workflow.execute_activity(
            refresh_stale_document_locations,
            params,
            start_to_close_timeout=timedelta(minutes=45),
            heartbeat_timeout=HEARTBEAT_TIMEOUT,
            retry_policy=MANTICORE_RETRY,
            task_queue=INDEXING_TASK_QUEUE,
        )
        await workflow.execute_activity(
            index_vfs_structure,
            vfs_params,
            start_to_close_timeout=timedelta(minutes=30),
            heartbeat_timeout=HEARTBEAT_TIMEOUT,
            retry_policy=MANTICORE_RETRY,
            task_queue=INDEXING_TASK_QUEUE,
        )
        await workflow.execute_activity(
            index_entity_terms,
            vfs_params,
            start_to_close_timeout=timedelta(minutes=30),
            heartbeat_timeout=HEARTBEAT_TIMEOUT,
            retry_policy=MANTICORE_RETRY,
            task_queue=INDEXING_TASK_QUEUE,
        )
        refreshed = result.refreshed_count
        affected = result.affected_count
        log.info(
            "[P6] location refresh %s: %d affected, %d rewritten, %d indexed, %s",
            params.collection_dataset, affected, refreshed,
            result.indexed_documents, result.mechanism,
        )
        return (
            f"refreshed {refreshed} of {affected} stale location hashes "
            f"({result.indexed_documents} indexed, {result.mechanism})"
        )
