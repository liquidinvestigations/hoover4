"""The regex scanner request limit: request sizes, refused texts, and the workflows that report them."""

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace

import pytest
import requests

from tasks.P4_extract_entities import scan_regex_entities as scan
from tasks.P4_extract_entities import workflows as p4
from tasks.P4_extract_entities.params import ScanRegexEntitiesForPlanParams, ScanRegexEntitiesResult

# Two bytes (Cyrillic), three bytes (CJK) and four bytes (outside the basic plane) in UTF-8.
ESCAPED = ["Привет мир ", "你好世界 ", "\U0001F600\U00010348 "]


def _items(texts):
    return [((f"file{index}", "raw_text", 1), text, scan.encoded_text(text)) for index, text in enumerate(texts)]


@pytest.mark.parametrize("unit", ESCAPED)
def test_the_request_body_is_the_measured_size_of_escaped_text_at_the_limit(unit):
    text = unit * 500
    [(batch, body)] = list(scan.request_batches(_items([text]), 10**9, spans=True))
    limit = len(body)
    # The body is exact JSON, and non-ASCII characters travel as UTF-8 without an escape.
    assert json.loads(body) == {"texts": [text], "spans": True}
    assert len(body) < len(json.dumps({"texts": [text], "spans": True}).encode())
    assert [item[0] for item in batch] == [("file0", "raw_text", 1)]
    [(_, at_limit)] = list(scan.request_batches(_items([text]), limit, spans=True))
    assert at_limit == body
    [(_, refused)] = list(scan.request_batches(_items([text]), limit - 1, spans=True))
    assert refused is None


def test_batches_stay_below_the_limit_and_keep_their_keys():
    texts = [unit * 300 for unit in ESCAPED] * 4
    limit = 2 * max(len(scan.encoded_text(text)) for text in texts) + 40
    batches = list(scan.request_batches(_items(texts), limit, spans=False))
    assert all(body is not None and len(body) <= limit for _, body in batches)
    assert [item[0] for batch, _ in batches for item in batch] == [item[0] for item in _items(texts)]
    for batch, body in batches:
        assert json.loads(body) == {"texts": [text for _key, text, _encoded in batch]}


class _Reply:
    def __init__(self, data):
        self.data = data


def _scanner(monkeypatch, limit_413=None):
    """A fake scanner. It answers with the text length of each text as its result."""
    calls = []

    def post_json(_endpoints, _payload, *, service, body):
        request = json.loads(body)
        calls.append((len(body), len(request["texts"])))
        if limit_413 is not None and len(body) > limit_413:
            response = requests.Response()
            response.status_code = 413
            response._content = b'{"error":"the fragment is 9 bytes and the limit is 8"}'
            raise requests.HTTPError("413", response=response)
        return _Reply({"rule_set_version": 7, "results": [{"types": {"n": len(text)}} for text in request["texts"]]})

    monkeypatch.setattr(scan, "post_json", post_json)
    monkeypatch.setattr(scan, "stop_if_worker_is_stopping", lambda: None)
    return calls


def test_an_oversized_middle_text_is_refused_and_both_neighbours_keep_their_results(monkeypatch, caplog):
    calls = _scanner(monkeypatch)
    monkeypatch.setenv("REGEX_SCANNER_MAX_BODY_BYTES", "4000")
    items = [(("a", "raw_text", 1), "Привет " * 10), (("b", "raw_text", 1), "x" * 5000),
             (("b", "raw_text", 2), "secret valid text"), (("c", "raw_text", 1), "你好 " * 10)]
    with caplog.at_level("WARNING"):
        results, refused = scan.scan_batches(items, "/scan_batch", "rule_set_version", 7)
    assert refused == {("b", "raw_text", 1)}
    assert {key: row["types"]["n"] for key, row in results.items()} == {
        ("a", "raw_text", 1): 70, ("b", "raw_text", 2): 17, ("c", "raw_text", 1): 30}
    assert all(size <= 4000 for size, _count in calls)
    assert "status=not sent" in caplog.text and "x" * 20 not in caplog.text


def test_a_413_splits_the_request_and_refuses_only_the_text_that_is_too_large(monkeypatch, caplog):
    calls = _scanner(monkeypatch, limit_413=200)
    items = [(("a", "raw_text", 1), "a" * 50), (("b", "raw_text", 1), "b" * 300), (("c", "raw_text", 1), "c" * 50)]
    with caplog.at_level("WARNING"):
        results, refused = scan.scan_batches(items, "/scan_batch", "rule_set_version", 7)
    assert refused == {("b", "raw_text", 1)}
    assert sorted(results) == [("a", "raw_text", 1), ("c", "raw_text", 1)]
    assert calls[0][1] == 3 and [count for _size, count in calls[1:]] == [1, 1, 1]
    assert "status=413" in caplog.text and "the limit is 8" in caplog.text and "b" * 50 not in caplog.text


def test_a_larger_limit_scans_the_text_that_an_earlier_limit_refused(monkeypatch):
    _scanner(monkeypatch)
    items = [(("b", "raw_text", 1), "Привет " * 1000)]
    monkeypatch.setenv("REGEX_SCANNER_MAX_BODY_BYTES", "4000")
    assert scan.scan_batches(items, "/scan_batch", "rule_set_version", 7) == ({}, {("b", "raw_text", 1)})
    monkeypatch.setenv("REGEX_SCANNER_MAX_BODY_BYTES", "20000")
    results, refused = scan.scan_batches(items, "/scan_batch", "rule_set_version", 7)
    assert not refused and results[("b", "raw_text", 1)]["types"]["n"] == 7000


def test_other_http_errors_still_fail_the_activity(monkeypatch):
    def post_json(*_args, **_kwargs):
        response = requests.Response()
        response.status_code = 500
        raise requests.HTTPError("500", response=response)

    monkeypatch.setattr(scan, "post_json", post_json)
    monkeypatch.setattr(scan, "stop_if_worker_is_stopping", lambda: None)
    with pytest.raises(requests.HTTPError):
        scan.scan_batches([(("a", "raw_text", 1), "x")], "/scan_batch", "rule_set_version", 7)


@pytest.fixture
def plan_run(monkeypatch):
    state = SimpleNamespace(errors=[], results={})

    async def activity(_fn, params, **_options):
        return state.results.get(params.hashes[0], ScanRegexEntitiesResult(1, 0, 7))

    async def errors(results, **kwargs):
        state.errors.append((kwargs["item_hashes"], [str(error) for error in results]))

    monkeypatch.setattr(p4.workflow, "execute_activity", activity)
    monkeypatch.setattr(p4.workflow, "now", lambda: datetime(2026, 1, 1))
    monkeypatch.setattr(p4.workflow, "info", lambda: SimpleNamespace(run_id="run"))
    monkeypatch.setattr(p4, "record_errors_from_results", errors)
    return state


@pytest.mark.parametrize("report", [False, True])
def test_a_size_failure_is_an_error_of_its_own_file(plan_run, report):
    plan_run.results["a"] = ScanRegexEntitiesResult(3, 2, 7, ["b"])
    params = ScanRegexEntitiesForPlanParams("c", "c_ds", "plan", item_hashes=["a", "b", "c"],
                                            fail_on_errors=True, report_size_failures=report)
    if report:
        assert asyncio.run(p4.ScanRegexEntitiesForPlan().run(params)) == {"size_failed_hashes": ["b"]}
    else:
        with pytest.raises(Exception, match="dependency failed"):
            asyncio.run(p4.ScanRegexEntitiesForPlan().run(params))
    [(hashes, messages)] = plan_run.errors
    assert hashes == ["b"] and messages == [scan.SIZE_FAILURE]


def test_results_of_earlier_code_have_no_failed_files(plan_run):
    plan_run.results["a"] = ScanRegexEntitiesResult(3, 2, 7)
    params = ScanRegexEntitiesForPlanParams("c", "c_ds", "plan", item_hashes=["a"], fail_on_errors=True)
    assert asyncio.run(p4.ScanRegexEntitiesForPlan().run(params)) == "scanned regex entities for plan"
    assert plan_run.errors == [([], [])]


@pytest.mark.parametrize("patched", [False, True])
def test_the_ocr_publication_indexes_and_verifies_only_the_files_without_a_size_failure(monkeypatch, patched):
    from tasks.P_admin import workflows
    from tasks.P_admin.automatic_ocr import AutomaticOcrScope
    from tasks.P_admin.ocr_rerun import RerunOcrParams

    children, verified = [], []

    async def child(_run, params, **_options):
        children.append(params)
        if isinstance(params, ScanRegexEntitiesForPlanParams):
            return {"size_failed_hashes": ["b"]} if params.report_size_failures else "scanned"

    async def activity(name, scope, **_options):
        verified.append((name, scope.hashes))

    monkeypatch.setattr(workflows.workflow, "execute_child_workflow", child)
    monkeypatch.setattr(workflows.workflow, "execute_activity", activity)
    monkeypatch.setattr(workflows.workflow, "patched", lambda name: patched)
    monkeypatch.setattr(workflows, "dataset_search_attributes", lambda _dataset: None)
    params = RerunOcrParams("c", "c_ds", "op", automatic_mode=True, separated=True)
    scope = AutomaticOcrScope("c", "c_ds", "op", "")
    for hashes in (["a", "b", "c"], ["b"]):
        children.clear()
        verified.clear()
        asyncio.run(workflows.RerunOcr()._publish_automatic(params, scope, hashes, {}, "-s"))
        expected = [h for h in hashes if h != "b"] if patched else hashes
        index = [c for c in children if not isinstance(c, ScanRegexEntitiesForPlanParams)]
        assert [c.item_hashes for c in index] == ([expected] if expected else [])
        assert verified == ([("verify_automatic_ocr_files", expected)] if expected else [])
