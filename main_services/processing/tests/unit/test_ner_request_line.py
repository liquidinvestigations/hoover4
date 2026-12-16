"""Each NER request logs one `[ner-request]` line, also a failed request."""
import logging
from types import SimpleNamespace

import pytest
import requests

from tasks.P4_extract_entities import extract_ner_from_text as client
from tasks.remote import RemoteBusy, RemoteNotConfigured, RemoteOutage

TEXTS = ["Maria Popescu", "București"]
COMPLETE = {"data": [], "coverage_version": 2, "processed_inputs": 2}


def _lines(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("[ner-request]")]


def _answer(body):
    return lambda *_args, **_kwargs: SimpleNamespace(provider="gpu", data=body)


def _raise(exc):
    def post(*_args, **_kwargs):
        raise exc
    return post


def _http_error(code):
    response = requests.Response()
    response.status_code = code
    return requests.HTTPError(f"{code} Server Error", response=response)


def test_answer_with_timing_fields_logs_them(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=client.__name__)
    monkeypatch.setattr(client, "post_json", _answer({**COMPLETE, "queue_ms": 12, "service_ms": 340.6}))
    client.extract_ner_from_texts(TEXTS)
    [line] = _lines(caplog)
    fields = dict(part.split("=", 1) for part in line.split()[1:])
    assert list(fields) == ["ms", "chars", "texts", "status", "queue_ms", "service_ms"]
    assert fields["ms"].isdigit()
    assert (fields["chars"], fields["texts"], fields["status"]) == ("22", "2", "200")
    assert (fields["queue_ms"], fields["service_ms"]) == ("12", "341")


@pytest.mark.parametrize("extra", [{}, {"queue_ms": None, "service_ms": "slow"},
                                   {"queue_ms": True, "service_ms": float("nan")}])
def test_answer_without_timing_fields_logs_unavailable(monkeypatch, caplog, extra):
    caplog.set_level(logging.INFO, logger=client.__name__)
    monkeypatch.setattr(client, "post_json", _answer({**COMPLETE, **extra}))
    client.extract_ner_from_texts(TEXTS)
    [line] = _lines(caplog)
    assert line.endswith(" status=200 queue_ms=unavailable service_ms=unavailable")


@pytest.mark.parametrize("exc, status", [
    (_http_error(500), "500"),
    (RemoteBusy(5), "503"),
    (RemoteOutage("connection refused"), "error"),
])
def test_failed_request_logs_one_line(monkeypatch, caplog, exc, status):
    caplog.set_level(logging.INFO, logger=client.__name__)
    monkeypatch.setattr(client, "post_json", _raise(exc))
    with pytest.raises(type(exc)):
        client.extract_ner_from_texts(TEXTS)
    [line] = _lines(caplog)
    assert f" status={status} queue_ms=unavailable service_ms=unavailable" in line


def test_incomplete_answer_still_logs_its_request(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=client.__name__)
    monkeypatch.setattr(client, "post_json", _answer({"data": []}))
    with pytest.raises(RuntimeError, match="coverage"):
        client.extract_ner_from_texts(TEXTS)
    assert len(_lines(caplog)) == 1


def test_no_endpoint_sends_no_request_and_logs_no_line(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=client.__name__)
    monkeypatch.setattr(client, "post_json", _raise(RemoteNotConfigured("no endpoint")))
    with pytest.raises(RemoteNotConfigured):
        client.extract_ner_from_texts(TEXTS)
    assert _lines(caplog) == []


@pytest.mark.parametrize("post", [_answer(COMPLETE), _raise(RemoteBusy(5))])
def test_a_failed_request_line_keeps_the_result_and_the_error(monkeypatch, caplog, post):
    def broken(*_args):
        raise TypeError("broken line")

    monkeypatch.setattr(client, "request_line", broken)
    monkeypatch.setattr(client, "post_json", post)
    if post.__name__ == "post":
        with pytest.raises(RemoteBusy):
            client.extract_ner_from_texts(TEXTS)
    else:
        assert client.extract_ner_from_texts(TEXTS)[1] == "ner-gpu-xlmr"
    assert "The NER request line could not be written" in caplog.text
