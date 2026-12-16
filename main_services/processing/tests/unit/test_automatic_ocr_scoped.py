"""Scoped automatic OCR runs: the selection field, the contract 2 result and the claim identity."""

import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest

from tasks.P_admin import workflows
from tasks.P_admin.automatic_ocr import AutomaticOcrScope
from tasks.P_admin.ocr_rerun import RerunOcrParams
from tasks.P3_parse_files import automatic_ocr

SELECTION = {"generation_id": "g-retry", "mode": "retry", "origin_mode": "base"}


class Continued(Exception):
    pass


@pytest.fixture
def run(monkeypatch):
    """Fake the commands of `RerunOcr` over a selection of 33 sources beside unrelated work."""
    state = SimpleNamespace(selected=[(f"s{index:02d}", "original") for index in range(33)],
                            unrelated=[f"u{index:02d}" for index in range(5)],
                            listed=[], ran=[], verified=[], continued=[], patches=[], phase_one=0,
                            outcomes={}, interrupt=None)

    async def activity(name, scope, **_options):
        if name == "list_automatic_ocr_files":
            state.listed.append(scope)
            if scope.selection is None:
                return [{"item_hash": h} for h in state.unrelated if h > scope.after][:32]
            pairs = [pair for pair in state.selected if pair > (scope.after, scope.after_kind)][:32]
            return [{"item_hash": h, "kind": kind} for h, kind in pairs]
        if name == "run_automatic_ocr_files":
            [h] = scope.hashes
            if state.interrupt == h:
                raise asyncio.CancelledError()
            state.ran.append(scope)
            if scope.contract != 2:
                return {h: "plan-" + h}
            outcome = state.outcomes.get(h, "published")
            return {h: {"original": {"outcome": outcome, "digest": "plan-" + h, "epoch": 1}}}
        if name == "verify_automatic_ocr_files":
            state.verified.append(scope)

    async def text(*_args, **_kwargs):
        return None

    async def errors(*_args, **_kwargs):
        return None

    async def phase_one(_self, params, automatic=False):
        state.phase_one += 1
        return RerunOcrParams(**{**params.__dict__, "listed": True})

    def patched(name):
        state.patches.append(name)
        return True

    def continued(params):
        state.continued.append(params)
        raise Continued()

    monkeypatch.setattr(workflows.workflow, "execute_activity", activity)
    monkeypatch.setattr(workflows.workflow, "patched", patched)
    monkeypatch.setattr(workflows.workflow, "continue_as_new", continued)
    monkeypatch.setattr(workflows.workflow, "now", lambda: datetime(2026, 1, 1))
    monkeypatch.setattr(workflows.workflow, "info", lambda: SimpleNamespace(run_id="fixture-run"))
    monkeypatch.setattr(workflows.workflow, "logger", __import__("logging").getLogger("test"))
    monkeypatch.setattr(workflows.OcrRunPlan, "_text_steps", text)
    monkeypatch.setattr(workflows.RerunOcr, "_phase_one", phase_one)
    from tasks.P3_parse_files import parse_common
    monkeypatch.setattr(parse_common, "record_errors_from_results", errors)
    return state


def _until_done(run, params):
    """Run continue-as-new pages until the listing is empty. Return the final result."""
    for _ in range(10):
        try:
            return asyncio.run(workflows.RerunOcr()._automatic(params))
        except Continued:
            params = run.continued[-1]
    raise AssertionError("the run did not end")


@pytest.mark.parametrize("separated", [False, True])
def test_a_retry_of_33_selected_sources_leaves_unrelated_work_untouched(run, separated):
    params = RerunOcrParams("c", "c_ds", "op", automatic_mode=True, separated=separated, selection=SELECTION)
    result = _until_done(run, params)
    assert result["files"] == 33
    assert run.phase_one == 0
    assert [scope.hashes for scope in run.ran] == [[h] for h, _ in run.selected]
    assert all(scope.selection == SELECTION and scope.contract == 2 for scope in run.ran + run.listed + run.verified)
    verified = [h for scope in run.verified for h in scope.hashes]
    assert sorted(verified) == [h for h, _ in run.selected]
    assert all(scope.plans == {h: "plan-" + h for h in scope.hashes} for scope in run.verified)
    assert not any(h.startswith("u") for h in verified)
    # Each page carries the selection and the cursor (hash, source kind) through continue-as-new.
    assert [(p.after, p.after_kind, p.selection) for p in run.continued] == [
        ("s31", "original", SELECTION), ("s32", "original", SELECTION)]
    assert [(scope.after, scope.after_kind) for scope in run.listed] == [("", ""), ("s31", "original"), ("s32", "original")]
    assert workflows.AUTOMATIC_OCR_SCOPED_PATCH in run.patches


def test_an_interrupted_retry_resumes_from_its_cursor(run):
    run.interrupt = "s33"
    run.selected.append(("s33", "original"))
    params = RerunOcrParams("c", "c_ds", "op", automatic_mode=True, selection=SELECTION)
    with pytest.raises(Continued):
        asyncio.run(workflows.RerunOcr()._automatic(params))
    resumed = run.continued[-1]
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(workflows.RerunOcr()._automatic(resumed))
    # The run stops while page 2 runs. Its next start uses the same input and cursor.
    assert "s33" not in [h for scope in run.verified for h in scope.hashes]
    run.interrupt = None
    assert _until_done(run, resumed)["files"] == 34
    assert (resumed.after, resumed.after_kind) == ("s31", "original")
    assert [(scope.after, scope.after_kind) for scope in run.listed[1:3]] == [("s31", "original")] * 2
    assert [h for scope in run.verified for h in scope.hashes].count("s33") == 1
    assert run.phase_one == 0


def test_reused_and_terminal_sources_get_no_verification(run):
    run.selected = [("a", "original"), ("b", "original"), ("c", "original")]
    run.outcomes = {"a": "reused", "b": "terminal"}
    _until_done(run, RerunOcrParams("c", "c_ds", "op", automatic_mode=True, selection=SELECTION))
    assert [scope.hashes for scope in run.verified] == [["c"]]


@pytest.mark.parametrize("separated", [False, True])
def test_a_run_without_selection_keeps_the_earlier_commands(run, separated):
    params = RerunOcrParams("c", "c_ds", "op", automatic_mode=True, separated=separated)
    result = _until_done(run, params)
    assert result["files"] == 5
    assert run.phase_one == 1
    assert workflows.AUTOMATIC_OCR_SCOPED_PATCH not in run.patches
    assert all(scope.selection is None and scope.contract == 0 and scope.after_kind == "" for scope in run.listed + run.ran)
    assert sorted(h for scope in run.verified for h in scope.hashes) == run.unrelated


def test_the_claim_identity_holds_step_mode_source_kind_and_generation():
    assert automatic_ocr.claim_identity("op", None, "original") == "op"
    assert automatic_ocr.claim_identity("op", {"generation_id": "g1", "mode": "base"}, "preview") == "op/ocr/base/preview/g1"
    assert automatic_ocr.claim_identity("op", {"generation_id": "g2", "mode": "advanced"}, "image") == "op/advanced_ocr/advanced/image/g2"
    with pytest.raises(ValueError):
        automatic_ocr.claim_identity("op", {"generation_id": "g", "mode": "other"}, "image")


class _Client:
    """A collection client that records queries and inserts."""

    def __init__(self, rows=None):
        self.queries, self.inserts, self.rows = [], [], list(rows or [])

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def query(self, sql, parameters=None):
        self.queries.append((sql, parameters))
        return SimpleNamespace(result_rows=self.rows.pop(0) if self.rows else [])


def test_pinned_plan_filters_by_the_scoped_claim():
    client = _Client([[("digest", 7)], [('{"plan_digest": "digest", "claim": "old"}',)]])
    plan = automatic_ocr.pinned_plan(client, "d", "h", "op", "op/ocr/base/original/g1")
    assert client.queries[0][1]["op"] == "op/ocr/base/original/g1"
    assert plan["claim"] == "op/ocr/base/original/g1" and plan["owner_op"] == "op" and plan["claim_version"] == 7
    client = _Client([[("digest", 7)], [('{"plan_digest": "digest", "claim": "old"}',)]])
    plan = automatic_ocr.pinned_plan(client, "d", "h", "op")
    assert client.queries[0][1]["op"] == "op"
    assert "claim" not in plan


@pytest.mark.parametrize("contract,outcome,selection,result,receipt", [
    (0, "published", None, "digest", "op"),
    (2, "published", None, {"outcome": "published", "digest": "digest", "epoch": 3}, "op"),
    (2, "published", SELECTION, {"outcome": "published", "digest": "digest", "epoch": 3}, "op/failed_files/retry/original/g-retry"),
    (2, "reused", SELECTION, {"outcome": "reused", "digest": "digest", "epoch": 3}, None),
    (0, "reused", None, "digest", None),
])
def test_execute_file_result_shape_and_prepared_receipt(monkeypatch, contract, outcome, selection, result, receipt):
    from database import clickhouse
    from tasks import ocr_phases
    from tasks.P3_parse_files.batch_runner import BatchFile, StageBatchParams
    inserted, seen = [], []
    monkeypatch.setattr(automatic_ocr, "_execute_file", lambda params, file, total, sel=None, reuse=False, live=None: (
        seen.append(sel), automatic_ocr.completion(dict(plan_digest="digest", claim_version=3), outcome))[1])
    monkeypatch.setattr(clickhouse, "get_collection_client", lambda _name: _Client())
    monkeypatch.setattr(clickhouse, "insert_durable", lambda client, table, rows, **_kwargs: inserted.append((table, rows)))
    monkeypatch.setattr(ocr_phases, "emit", lambda *args, **kwargs: None)
    file = BatchFile("h", "")
    assert automatic_ocr.execute_file(StageBatchParams("c", "d", "", [file], "op"), file, selection, contract) == result
    assert seen == [selection]
    assert [rows[0][4] for _table, rows in inserted] == ([receipt] if receipt else [])
    assert all(rows[0][3] == "digest" and rows[0][6] == "op" for _table, rows in inserted)


def test_old_scopes_and_params_keep_their_fields():
    scope = AutomaticOcrScope("c", "d", "op", "after")
    assert (scope.selection, scope.after_kind, scope.contract) == (None, "", 0)
    params = RerunOcrParams("c", "d", "op")
    assert (params.selection, params.after_kind) == (None, "")


def test_plan_origin_is_the_selection_mode():
    assert automatic_ocr.plan_origin(SimpleNamespace(), {"mode": "advanced"}) == "advanced"
    assert automatic_ocr.plan_origin(SimpleNamespace()) == "automatic"
