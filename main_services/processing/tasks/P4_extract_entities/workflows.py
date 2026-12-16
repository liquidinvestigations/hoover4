"""NLP stage workflow: extract entities for every text segment of a plan.

Runs entirely before indexing (``IndexDatasetPlan``): the indexing stage reads
the ``entity_hit`` rows and ``nlp_processed`` watermarks this stage writes.
"""

import logging
from asyncio import gather
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy

log = logging.getLogger(__name__)


with workflow.unsafe.imports_passed_through():
    from tasks.heartbeat import ACTIVITY_MAX_ATTEMPTS, HEARTBEAT_TIMEOUT
    from tasks.plan_utils import FetchPlanHashesParams, fetch_plan_hashes
    from tasks.P3_parse_files.parse_common import record_errors_from_results, source_execution_id
    from .activities import extract_entities_for_hashes
    from .params import (
        ExtractEntitiesForPlanParams,
        ExtractEntitiesParams,
        ScanRegexEntitiesForPlanParams,
        ScanRegexEntitiesParams,
    )
    from .scan_regex_entities import REGEX_TASK_QUEUE, SIZE_FAILURE, scan_regex_entities_for_hashes

NLP_TASK_QUEUE = "processing-nlp-queue"


@dataclass
class ScheduledChunk:
    """One scheduled NER chunk: hashes, start time and future kept together so
    results never rely on positional alignment across parallel lists."""

    hashes: list[str]
    started: datetime
    future: Any
    ordinal: int


@workflow.defn
class ExtractEntitiesForPlan:
    """Extract named entities for the text of one plan, or of its `item_hashes` when set."""
    @workflow.run
    async def run(self, params: ExtractEntitiesForPlanParams) -> str:
        NLP_CHUNK_SIZE = 100
        NLP_TIMEOUT = timedelta(minutes=30)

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
        chunks: list[ScheduledChunk] = []
        for chunk_start in range(0, len(plan_hashes), NLP_CHUNK_SIZE):
            chunk_hashes = plan_hashes[chunk_start:chunk_start+NLP_CHUNK_SIZE]
            chunks.append(ScheduledChunk(
                hashes=chunk_hashes,
                ordinal=len(chunks),
                started=workflow.now(),
                future=workflow.execute_activity(
                    extract_entities_for_hashes,
                    ExtractEntitiesParams(collectionname=params.collectionname, collection_dataset=params.collection_dataset, plan_hash=params.plan_hash, hashes=chunk_hashes, op_id=params.op_id),
                    start_to_close_timeout=NLP_TIMEOUT,
                    heartbeat_timeout=HEARTBEAT_TIMEOUT,
                    retry_policy=RetryPolicy(maximum_attempts=0),
                    task_queue=NLP_TASK_QUEUE,
                ),
            ))
        results = await gather(*[c.future for c in chunks], return_exceptions=True)

        # A failed chunk (retries already exhausted by the activity) becomes one
        # processing_errors row per hash in the chunk, so every document that
        # missed entity extraction is individually visible as a failure.
        failed_results = []
        failed_task_ids = []
        failed_starts = []
        failed_hashes = []
        failed_source_ids = []
        for res, chunk in zip(results, chunks):
            if isinstance(res, Exception):
                for item_hash in chunk.hashes:
                    failed_results.append(res)
                    failed_task_ids.append("P4_ExtractEntities")
                    failed_starts.append(chunk.started)
                    failed_hashes.append(item_hash)
                    failed_source_ids.append(source_execution_id(
                        workflow.info().run_id, "P4.entities", chunk.ordinal))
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

        if params.fail_on_errors and failed_results:
            from temporalio.exceptions import ApplicationError
            raise ApplicationError("A required table dependency failed", non_retryable=True)

        log.info(f"[P4] Done: entity extraction for plan {params.collection_dataset} {params.plan_hash}")
        return f"extracted entities for {params.plan_hash}"


@workflow.defn
class ScanRegexEntitiesForPlan:
    """Scan the text of one plan, or of its `item_hashes`, for regex entities and signals.

    A sibling of `ExtractEntitiesForPlan`, not a successor: it writes tables no other
    stage touches, so the two run concurrently and neither waits on the other.
    """

    @workflow.run
    async def run(self, params: ScanRegexEntitiesForPlanParams) -> Any:
        SCAN_CHUNK_SIZE = 100
        SCAN_TIMEOUT = timedelta(minutes=30)

        if params.item_hashes:
            plan_hashes = sorted(set(params.item_hashes))
        else:
            plan_hashes = await workflow.execute_activity(
                fetch_plan_hashes,
                FetchPlanHashesParams(
                    collectionname=params.collectionname,
                    collection_dataset=params.collection_dataset,
                    plan_hash=params.plan_hash,
                ),
                start_to_close_timeout=timedelta(minutes=10),
                heartbeat_timeout=HEARTBEAT_TIMEOUT,
                retry_policy=RetryPolicy(maximum_attempts=2),
            )
        chunks: list[ScheduledChunk] = []
        for chunk_start in range(0, len(plan_hashes), SCAN_CHUNK_SIZE):
            chunk_hashes = plan_hashes[chunk_start:chunk_start + SCAN_CHUNK_SIZE]
            chunks.append(ScheduledChunk(
                hashes=chunk_hashes,
                ordinal=len(chunks),
                started=workflow.now(),
                future=workflow.execute_activity(
                    scan_regex_entities_for_hashes,
                    ScanRegexEntitiesParams(
                        collectionname=params.collectionname,
                        collection_dataset=params.collection_dataset,
                        plan_hash=params.plan_hash,
                        hashes=chunk_hashes,
                        op_id=params.op_id,
                    ),
                    start_to_close_timeout=SCAN_TIMEOUT,
                    heartbeat_timeout=HEARTBEAT_TIMEOUT,
                    retry_policy=RetryPolicy(maximum_attempts=0),
                    task_queue=REGEX_TASK_QUEUE,
                ),
            ))
        results = await gather(*[c.future for c in chunks], return_exceptions=True)

        failed_results = []
        failed_task_ids = []
        failed_starts = []
        failed_hashes = []
        failed_source_ids = []
        size_failed: list[str] = []
        for res, chunk in zip(results, chunks):
            if isinstance(res, Exception):
                chunk_failed = [(item_hash, res) for item_hash in chunk.hashes]
            else:
                # A text above the scanner request limit fails only its own file.
                chunk_failed = [(item_hash, ValueError(SIZE_FAILURE))
                                for item_hash in getattr(res, "failed_hashes", None) or []]
                size_failed.extend(item_hash for item_hash, _error in chunk_failed)
            for item_hash, error in chunk_failed:
                failed_results.append(error)
                failed_task_ids.append("P4_ScanRegexEntities")
                failed_starts.append(chunk.started)
                failed_hashes.append(item_hash)
                failed_source_ids.append(source_execution_id(
                    workflow.info().run_id, "P4.regex", chunk.ordinal))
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

        allowed = len(size_failed) if params.report_size_failures else 0
        if params.fail_on_errors and len(failed_results) > allowed:
            from temporalio.exceptions import ApplicationError
            raise ApplicationError("A required table dependency failed", non_retryable=True)

        log.info(f"[P4] Done: regex entity scan for plan {params.collection_dataset} {params.plan_hash}")
        if params.report_size_failures:
            return {"size_failed_hashes": sorted(size_failed)}
        return f"scanned regex entities for {params.plan_hash}"
