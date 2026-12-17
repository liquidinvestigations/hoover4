"""Replay the processing update workflows of both sets on the current code.

`fixtures/update_histories.json.gz` holds the histories of `generate_update_histories.py`.
The `legacy-` histories come from the code before the update tracks: one coordinator run
and one operation with OCR, NER and vector steps. The `tracks-` histories come from the
code with tracks: one coordinator run and one operation of each GPU or OCR track. The
`selection-` histories hold an `ocr` step whose snapshot names a selection generation. The
`repair-` histories hold a `pdf_text` step that only marks parts. The `terminal-` histories
hold a scoped run that asks for terminal outcomes, and the `retry-` histories a
`failed_files` step that retries automatic OCR errors in a scoped run. The `retryreopen-`
histories hold a `failed_files` step that reopens a plan, from the code before the
verification of published OCR plans, and the `retryplans-` histories the same step with
that verification. The `strictsize-` histories hold a strict publication without tracks in
which one file has a pattern scan size failure. The `termscan-`
histories hold a `search_terms` step before the field comparison, and the `termfields-`
histories the same step with one comparison activity for each field. The `pagescan-`
histories hold a `page_text` step before the page text generation, and the `pagegen-`
histories the same step that passes the generation id of its snapshot. The `advanced-`
histories hold an `advanced_ocr` step that starts a scoped `advanced` run. A deployment
replays the legacy histories of running workflows on the current code, so each one must
give the recorded commands.
"""

from __future__ import annotations

import asyncio
import copy
import gzip
import json
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"

with gzip.open(FIXTURES / "update_histories.json.gz", "rt", encoding="utf-8") as fh:
    HISTORIES = json.load(fh)


def _replay(*entries: dict) -> list:
    from temporalio.client import WorkflowHistory
    from temporalio.worker import Replayer

    from tasks.P_admin.updates.workflows import (
        ProcessingUpdates, RunProcessingUpdate, UpdateDatasetEntities, UpdateDatasetVectors,
    )
    from tasks.P_admin.workflows import OcrRunPlan, RerunOcr
    from tasks.run_worker import sandboxed_runner

    replayer = Replayer(workflows=[ProcessingUpdates, RunProcessingUpdate, UpdateDatasetEntities,
                                   UpdateDatasetVectors, RerunOcr, OcrRunPlan],
                        workflow_runner=sandboxed_runner())

    async def run() -> list:
        out = []
        for entry in entries:
            history = WorkflowHistory.from_json(entry["workflow_id"], entry["history"])
            result = await replayer.replay_workflow(history, raise_on_replay_failure=False)
            out.append(result.replay_failure)
        return out

    return asyncio.run(run())


def _prefixes(entry: dict) -> list[dict]:
    """The history at each point where an activity, a child or a timer runs."""
    out = []
    events = entry["history"]["events"]
    for index, event in enumerate(events[:-1]):
        if event["eventType"] in ("EVENT_TYPE_ACTIVITY_TASK_STARTED", "EVENT_TYPE_CHILD_WORKFLOW_EXECUTION_STARTED",
                                  "EVENT_TYPE_TIMER_STARTED"):
            prefix = copy.deepcopy(entry)
            prefix["history"]["events"] = events[:index + 1]
            out.append(prefix)
    return out


def _text(entry: dict) -> str:
    return json.dumps(entry["history"])


def _patches(entry: dict) -> set:
    """The patch ids of the markers of a history. The history stores them base64 encoded."""
    import base64

    found = set()
    for event in entry["history"]["events"]:
        details = (event.get("markerRecordedEventAttributes") or {}).get("details") or {}
        for payload in (details.get("patch-data") or {}).get("payloads", []):
            found.add(json.loads(base64.b64decode(payload["data"]))["id"])
    return found


@pytest.mark.parametrize("key", sorted(HISTORIES))
def test_a_history_and_its_in_flight_prefixes_replay(key):
    entries = [HISTORIES[key], *_prefixes(HISTORIES[key])]
    assert _replay(*entries) == [None] * len(entries)


def test_both_sets_cover_the_changed_workflows():
    kinds = {(key.split("-")[0], entry["workflow_type"]) for key, entry in HISTORIES.items()}
    for kind in ("ProcessingUpdates", "RunProcessingUpdate", "RerunOcr", "UpdateDatasetEntities",
                 "UpdateDatasetVectors"):
        assert ("legacy", kind) in kinds and ("tracks", kind) in kinds, kind


def test_the_legacy_histories_come_from_the_code_before_the_tracks():
    for key, entry in HISTORIES.items():
        if key.startswith("legacy-"):
            assert "processing-update-tracks" not in _patches(entry), key
            assert "update_windows" not in _text(entry), key
    legacy_ocr = [e for k, e in HISTORIES.items() if k.startswith("legacy-") and e["workflow_type"] == "RerunOcr"]
    assert any("ExtractEntitiesForPlan" in _text(e) for e in legacy_ocr)


def test_the_tracks_histories_hold_the_new_commands():
    tracks = {k: e for k, e in HISTORIES.items() if k.startswith("tracks-")}
    coordinator = [e for e in tracks.values() if e["workflow_type"] == "ProcessingUpdates"]
    assert coordinator and all("processing-update-tracks" in _patches(e) for e in coordinator)
    ocr = [e for e in tracks.values() if e["workflow_type"] == "RerunOcr"]
    assert ocr and not any("ExtractEntitiesForPlan" in _text(e) or "ChunkEmbedForPlan" in _text(e) for e in ocr)
    assert any("update_windows" in _text(e) for e in tracks.values() if e["workflow_type"] == "RunProcessingUpdate")



def test_a_selection_snapshot_starts_a_scoped_ocr_run():
    """An `ocr` snapshot with a generation starts `RerunOcr` with the `base` selection of that generation."""
    selection = {k: e for k, e in HISTORIES.items() if k.startswith("selection-")}
    runs = [e for e in selection.values() if e["workflow_type"] == "RunProcessingUpdate"]
    assert runs and all("ocr-selection-generation-v1" in _patches(e) for e in runs)
    ocr = [e for e in selection.values() if e["workflow_type"] == "RerunOcr"]
    assert ocr and all("automatic-ocr-scoped-v1" in _patches(e) for e in ocr)
    assert all(_input(e)["selection"] == {"generation_id": "g-1", "mode": "base", "origin_mode": ""} for e in ocr)
    # The `repair-` and `terminal-` histories come from later code, which holds the marker too.
    for entry in [e for k, e in HISTORIES.items() if not k.startswith(("selection-", "repair-", "terminal-"))]:
        assert "ocr-selection-generation-v1" not in _patches(entry)


def test_a_repair_history_starts_no_ocr_run_for_pdf_text():
    repair = {k: e for k, e in HISTORIES.items() if k.startswith("repair-")}
    runs = [e for e in repair.values() if e["workflow_type"] == "RunProcessingUpdate"]
    assert runs and all("pdf-text-repair-marks-v1" in _patches(e) for e in runs)
    # The fake scan reports an earlier tombstone. Behind the patch the step starts no `RerunOcr`.
    assert all("scan_pdf_text_layers" in _text(e) and "update-pdf-text-" not in _text(e) for e in runs)
    for entry in [e for k, e in HISTORIES.items() if not k.startswith("repair-")]:
        assert "pdf-text-repair-marks-v1" not in _patches(entry)


def test_a_terminal_history_asks_for_terminal_outcomes():
    """Behind the patch, the scoped run asks for terminal outcomes, and a terminal source is not published."""
    terminal = {k: e for k, e in HISTORIES.items() if k.startswith("terminal-")}
    ocr = [e for e in terminal.values() if e["workflow_type"] == "RerunOcr"]
    assert ocr and any("automatic-ocr-terminal-errors-v1" in _patches(e) for e in ocr)
    inputs = [value for e in ocr for value in _activity_inputs(e, "run_automatic_ocr_files")]
    assert inputs and all(value["terminal"] is True and value["contract"] == 2 for value in inputs)
    # The `advanced-` histories come from later code, which holds the marker too.
    for entry in [e for k, e in HISTORIES.items() if not k.startswith(("terminal-", "retry", "advanced-"))]:
        assert "automatic-ocr-terminal-errors-v1" not in _patches(entry)


def test_a_failed_files_history_retries_automatic_ocr_in_a_scoped_run():
    retry = {k: e for k, e in HISTORIES.items() if k.startswith("retry-")}
    runs = [e for e in retry.values() if e["workflow_type"] == "RunProcessingUpdate"]
    assert runs and all("failed-files-automatic-ocr-v1" in _patches(e) for e in runs)
    assert all("select_automatic_ocr_retry" in _text(e) and "update-retry-ocr-" in _text(e) for e in runs)
    ocr = [e for e in retry.values() if e["workflow_type"] == "RerunOcr"]
    assert ocr and _input(ocr[0])["selection"] == {"generation_id": "g-retry", "mode": "retry", "origin_mode": "base"}
    for entry in [e for k, e in HISTORIES.items() if not k.startswith("retry")]:
        assert "failed-files-automatic-ocr-v1" not in _patches(entry)


def test_a_failed_files_history_applies_published_ocr_plans_after_the_plans_ran():
    """The `retryreopen` history comes from the code before the verification of published plans."""
    before = [e for k, e in HISTORIES.items() if k.startswith("retryreopen-") and e["workflow_type"] == "RunProcessingUpdate"]
    after = [e for k, e in HISTORIES.items() if k.startswith("retryplans-") and e["workflow_type"] == "RunProcessingUpdate"]
    assert before and after
    for entry in before:
        assert "update-retry-op-" in _text(entry) and not _activity_inputs(entry, "verify_retried_automatic_ocr")
    for entry in after:
        assert "failed-files-ocr-publication-v1" in _patches(entry)
        (sent,) = _activity_inputs(entry, "verify_retried_automatic_ocr")
        assert set(sent) == {"op_id", "collectionname", "collection_dataset"}
    for entry in [e for k, e in HISTORIES.items() if not k.startswith("retryplans-")]:
        assert "failed-files-ocr-publication-v1" not in _patches(entry)


def test_a_strict_publication_without_tracks_skips_the_size_failed_file():
    """The legacy `RerunOcr` history has no marker. The `strictsize` history indexes and verifies only `a1`."""
    legacy = [e for k, e in HISTORIES.items() if k.startswith("legacy-") and e["workflow_type"] == "RerunOcr"]
    assert legacy and all("ocr-regex-size-failures-v1" not in _patches(e) for e in legacy)
    ocr = [e for k, e in HISTORIES.items() if k.startswith("strictsize-") and e["workflow_type"] == "RerunOcr"]
    assert ocr and any("ocr-regex-size-failures-v1" in _patches(e) for e in ocr)
    verified = [h for e in ocr for value in _activity_inputs(e, "verify_automatic_ocr_files") for h in value["hashes"]]
    assert sorted(verified) == ["a1", "a3", "a4"]
    text = "".join(_text(e) for e in ocr)
    assert "run-ocr-regex-op-ocr-a2-" in text and "run-ocr-index-op-ocr-a2-" not in text


def test_a_terms_history_compares_each_field_behind_the_patch():
    """The `termscan` history comes from the code before the field comparison."""
    from tasks.P6_index_data.activities import SEARCHABLE_TERM_FIELDS

    before = [e for k, e in HISTORIES.items() if k.startswith("termscan-")]
    after = [e for k, e in HISTORIES.items() if k.startswith("termfields-")]
    assert before and after
    for entry in before:
        assert "index_entity_terms" in _text(entry) and not _activity_inputs(entry, "compare_search_terms_field")
    for entry in after:
        assert "search-terms-field-comparison-v1" in _patches(entry)
        inputs = _activity_inputs(entry, "compare_search_terms_field")
        assert [value["term_field"] for value in inputs] == list(SEARCHABLE_TERM_FIELDS)
        assert all(value["fingerprint"] == "F-search_terms" for value in inputs)
        settled = _activity_inputs(entry, "settle_update_step")
        assert len(settled[0]["field_results"]) == len(SEARCHABLE_TERM_FIELDS)
    for entry in [e for k, e in HISTORIES.items() if not k.startswith("termfields-")]:
        assert "search-terms-field-comparison-v1" not in _patches(entry)


def test_a_page_text_history_passes_the_generation_behind_the_patch():
    """The `pagescan` history comes from the code before the page text generation."""
    before = [e for k, e in HISTORIES.items() if k.startswith("pagescan-")]
    after = [e for k, e in HISTORIES.items() if k.startswith("pagegen-")]
    assert before and after
    for entry in before:
        assert _activity_inputs(entry, "rewrite_page_text")
        assert not _activity_inputs(entry, "rewrite_page_text_generation")
        assert not _activity_inputs(entry, "settle_update_step")[0].get("field_results")
    for entry in after:
        assert "page-text-generation-v1" in _patches(entry)
        (sent,) = _activity_inputs(entry, "rewrite_page_text_generation")
        assert sent["generation_id"] == "pg-1" and sent["fingerprint"] == "F-page_text"
        # The workflow sends the generation id, never the keys of the generation.
        assert set(sent) == {"op_id", "collectionname", "collection_dataset", "fingerprint", "generation_id"}
        (settled,) = _activity_inputs(entry, "settle_update_step")
        assert [r["generation_id"] for r in settled["field_results"]] == ["pg-1"]
    for entry in [e for k, e in HISTORIES.items() if not k.startswith("pagegen-")]:
        assert "page-text-generation-v1" not in _patches(entry)


def _input(entry: dict) -> dict:
    """The decoded first input of the workflow of a history."""
    import base64

    attributes = entry["history"]["events"][0]["workflowExecutionStartedEventAttributes"]
    return json.loads(base64.b64decode(attributes["input"]["payloads"][0]["data"]))


def _activity_inputs(entry: dict, name: str) -> list:
    """The decoded first inputs of the scheduled activities `name` of a history."""
    import base64

    found = []
    for event in entry["history"]["events"]:
        attributes = event.get("activityTaskScheduledEventAttributes") or {}
        if attributes.get("activityType", {}).get("name") == name:
            found.append(json.loads(base64.b64decode(attributes["input"]["payloads"][0]["data"])))
    return found


def _signals(entry: dict) -> list:
    """The decoded inputs of the signals of a history."""
    import base64

    found = []
    for event in entry["history"]["events"]:
        attributes = event.get("workflowExecutionSignaledEventAttributes") or {}
        for payload in (attributes.get("input") or {}).get("payloads", []):
            found.append(json.loads(base64.b64decode(payload["data"])))
    return found


def test_a_legacy_coordinator_that_an_older_worker_signalled_keeps_its_loop():
    """An older worker ignored the `upgrade` request, so the replay must not leave the loop."""
    legacy = [e for k, e in HISTORIES.items() if k.startswith("legacy-") and e["workflow_type"] == "ProcessingUpdates"]
    assert legacy and all({"upgrade": True} in _signals(e) for e in legacy)
    assert all("processing-update-upgrade" not in _patches(e) for e in legacy)
    for entry in legacy:
        events = entry["history"]["events"]
        signalled = next(i for i, e in enumerate(events) if "workflowExecutionSignaledEventAttributes" in e)
        assert any("activityTaskScheduledEventAttributes" in e for e in events[signalled:])


def test_an_advanced_ocr_step_starts_a_scoped_advanced_run():
    """Behind the patch the step starts `RerunOcr` with the `advanced` selection, and only a published source is verified."""
    advanced = {k: e for k, e in HISTORIES.items() if k.startswith("advanced-")}
    runs = [e for e in advanced.values() if e["workflow_type"] == "RunProcessingUpdate"]
    assert runs and all("advanced-ocr-step-v1" in _patches(e) for e in runs)
    ocr = [e for e in advanced.values() if e["workflow_type"] == "RerunOcr"]
    assert ocr and all(_input(e)["selection"] == {"generation_id": "g-advanced", "mode": "advanced", "origin_mode": ""}
                       for e in ocr)
    verified = [item for e in ocr for item in _activity_inputs(e, "verify_automatic_ocr_files")]
    # `a2` was reused and `a3` got a new base during the run: neither is verified.
    assert [item["hashes"] for item in verified] == [["a1", "a4"]]
    for entry in [e for k, e in HISTORIES.items() if not k.startswith("advanced-")]:
        assert "advanced-ocr-step-v1" not in _patches(entry)
