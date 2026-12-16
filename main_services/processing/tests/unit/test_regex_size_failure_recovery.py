"""A file whose text failed the pattern scan: indexing skips it, and the failed files step applies its OCR plan."""

import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from tasks.P4_extract_entities.params import ScanRegexEntitiesForPlanParams
from tasks.P6_index_data import workflows as index_workflows
from tasks.P6_index_data.params import IndexDatasetPlanParams


@pytest.mark.parametrize("strict", [False, True])
def test_the_plan_index_skips_unscanned_files_unless_the_caller_is_strict(monkeypatch, strict):
    writers = []

    def execute_activity(fn, params, **_kwargs):
        async def result():
            if fn is index_workflows.plan_shards:
                return [SimpleNamespace(shard_name="c_1", hashes=["a", "b", "c"])]
            if fn is index_workflows.index_text_pages_with_receipts:
                writers.append(params)
                return ["a", "c"]
            return []
        return result()

    async def no_errors(*_args, **_kwargs):
        return 0

    w = index_workflows.workflow
    monkeypatch.setattr(w, "execute_activity", execute_activity)
    monkeypatch.setattr(w, "now", lambda: datetime(2026, 1, 1, tzinfo=timezone.utc))
    monkeypatch.setattr(w, "info", lambda: SimpleNamespace(run_id="run"))
    monkeypatch.setattr(w, "patched", lambda _name: True)
    monkeypatch.setattr(index_workflows, "record_errors_from_results", no_errors)
    asyncio.run(index_workflows.IndexDatasetPlan().run(IndexDatasetPlanParams(
        "c", "c_ds", "plan", "op", item_hashes=["a", "b", "c"], fail_on_errors=strict)))
    assert [p.skip_unscanned for p in writers] == [not strict]


@pytest.mark.parametrize("patched", [False, True])
def test_a_strict_legacy_publication_skips_the_size_failed_file(monkeypatch, patched):
    from tasks.P_admin import workflows
    from tasks.P_admin.workflows import OcrRunPlanParams

    children = []

    async def child(_run, params, **_options):
        children.append(params)
        if isinstance(params, ScanRegexEntitiesForPlanParams):
            return {"size_failed_hashes": ["b"]} if params.report_size_failures else "scanned"
        return "done"

    monkeypatch.setattr(workflows.workflow, "execute_child_workflow", child)
    monkeypatch.setattr(workflows.workflow, "patched", lambda name: patched)
    monkeypatch.setattr(workflows, "dataset_search_attributes", lambda _dataset: None)
    plan = OcrRunPlanParams("c", "c_ds", "op", "a")
    failed = asyncio.run(workflows.OcrRunPlan()._text_steps(plan, ["a", "b"], strict=True))
    regex = [c for c in children if isinstance(c, ScanRegexEntitiesForPlanParams)]
    index = [c for c in children if isinstance(c, IndexDatasetPlanParams)]
    assert [c.report_size_failures for c in regex] == [patched]
    assert failed == (["b"] if patched else [])
    assert [c.item_hashes for c in index] == [["a"] if patched else ["a", "b"]]

    # A run that is not strict does not ask, and reads no patch.
    children.clear()
    monkeypatch.setattr(workflows.workflow, "patched", lambda name: pytest.fail("no patch read"))
    assert asyncio.run(workflows.OcrRunPlan()._text_steps(plan, ["a", "b"])) == []
    assert [c.report_size_failures for c in children if isinstance(c, ScanRegexEntitiesForPlanParams)] == [False]


def test_a_size_failed_file_of_a_legacy_automatic_run_is_not_verified(monkeypatch):
    from tasks.P_admin import workflows
    from tasks.P_admin.ocr_rerun import RerunOcrParams

    verified = []

    async def activity(name, scope, **_options):
        if name == "list_automatic_ocr_files":
            return [{"item_hash": "a"}, {"item_hash": "b"}]
        if name == "run_automatic_ocr_files":
            return {h: "plan-" + h for h in scope.hashes}
        if name == "verify_automatic_ocr_files":
            verified.extend(scope.hashes)

    async def text(_self, _plan, hashes, **_kwargs):
        return [h for h in hashes if h == "b"]

    async def errors(*_args, **_kwargs):
        return None

    class Continued(Exception):
        pass

    states = []

    def continued(params):
        states.append(params)
        raise Continued()

    monkeypatch.setattr(workflows.workflow, "execute_activity", activity)
    monkeypatch.setattr(workflows.workflow, "patched", lambda _name: True)
    monkeypatch.setattr(workflows.workflow, "continue_as_new", continued)
    monkeypatch.setattr(workflows.workflow, "now", lambda: None)
    monkeypatch.setattr(workflows.workflow, "info", lambda: SimpleNamespace(run_id="fixture-run"))
    monkeypatch.setattr(workflows.OcrRunPlan, "_text_steps", text)
    from tasks.P3_parse_files import parse_common
    monkeypatch.setattr(parse_common, "record_errors_from_results", errors)
    with pytest.raises(Continued):
        asyncio.run(workflows.RerunOcr()._automatic(RerunOcrParams("c", "c_ds", "op", listed=True)))
    assert verified == ["a"]
    assert (states[0].automatic_files, states[0].automatic_failed_files) == (2, 0)


@pytest.mark.parametrize("patched", [False, True])
def test_the_failed_files_step_applies_published_plans_after_the_plans_ran(monkeypatch, patched):
    from tasks.P_admin.updates import workflows
    from tasks.P_admin.updates.params import RunUpdateParams

    called = []

    async def activity(name, _params, **_options):
        called.append(name)
        if name == "select_historical_errors":
            return {"selected_errors": 1, "plan_hashes": ["p1"]}
        if name == "verify_retried_automatic_ocr":
            return {"ocr_applied": 1, "ocr_unverified": 0}
        if name == "reconcile_selected_errors":
            return {"recovered_errors": 1}
        return {}

    async def child(name, _params, **_options):
        called.append(name)
        return {"plans_run": 1}

    monkeypatch.setattr(workflows.workflow, "execute_activity", activity)
    monkeypatch.setattr(workflows.workflow, "execute_child_workflow", child)
    monkeypatch.setattr(workflows.workflow, "patched", lambda name: patched or name != workflows.FAILED_FILES_OCR_PUBLICATION_PATCH)
    params = RunUpdateParams("op", "dataset", "c", "c_ds", ["failed_files"], automatic=True)
    step = SimpleNamespace(step=SimpleNamespace(detail=json.dumps({"automatic_tasks": ["P4_ScanRegexEntities"]})))
    result = json.loads(asyncio.run(workflows.RunProcessingUpdate()._failed_files(params, step)))
    assert ("verify_retried_automatic_ocr" in called) is patched
    if patched:
        assert called.index("ExecutePlans") < called.index("verify_retried_automatic_ocr") < called.index(
            "reconcile_selected_errors")
        assert result["ocr_applied"] == 1


def test_the_retried_verification_uses_the_owner_and_claim_of_the_plan(monkeypatch):
    from contextlib import contextmanager

    from database import clickhouse, operation_ledger
    from tasks.P_admin import automatic_ocr

    claim = "op-ocr/ocr/base/original/gen-1"
    plans = {
        "a": ("d-a", "published", {"owner_op": "op-ocr", "claim": claim, "source_kind": "original"}),
        "b": ("d-b", "applied", {"owner_op": "op-ocr", "claim": claim, "source_kind": "original"}),
        "c": ("d-c", "published", {"owner_op": "op-old", "source_kind": "image"}),
    }

    class Client:
        def query(self, _sql, parameters):
            rows = [(h, *plans[h][:2], json.dumps(plans[h][2])) for h in parameters["hashes"] if h in plans]
            return SimpleNamespace(result_rows=rows)

    @contextmanager
    def client(_name):
        yield Client()

    scopes = []

    def verify(scope):
        scopes.append(scope)
        if scope.hashes == ["c"]:
            raise RuntimeError("Text signal extraction has incomplete stored output")

    monkeypatch.setattr(clickhouse, "get_collection_client", client)
    monkeypatch.setattr(operation_ledger, "pairs_with_event",
                        lambda *_a: [("a", "P4_ScanRegexEntities"), ("b", "P6_IndexTextPages"), ("c", "x"), ("", "y")])
    monkeypatch.setattr(automatic_ocr, "verify_automatic_ocr_files", verify)
    monkeypatch.setattr(automatic_ocr.activity, "heartbeat", lambda *_a: None)
    result = automatic_ocr.verify_retried_automatic_ocr(
        {"op_id": "op-retry", "collectionname": "c", "collection_dataset": "c_ds"})
    assert result == {"ocr_applied": 1, "ocr_unverified": 1}
    first, second = scopes
    assert (first.op_id, first.hashes, first.plans, first.separated) == ("op-ocr", ["a"], {"a": "d-a"}, True)
    assert first.selection == {"generation_id": "gen-1", "mode": "base", "origin_mode": ""}
    assert (second.op_id, second.selection) == ("op-old", None)
