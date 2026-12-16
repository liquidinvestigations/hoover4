"""The `[ocr-phase]` lines of an automatic OCR file.

A fake clock gives each phase a known time. One file runs in two attempts of the OCR
activity: the first attempt stores one of two outputs and is then cancelled, and the second
attempt reuses that output. A cancellation logs a failed line with the time up to the
cancellation, so the time of a cancelled attempt is visible before a reader assigns it to
external load.
"""

import asyncio
import logging
import re
from contextlib import contextmanager

import pytest

from tasks.automatic_ocr import ready_view

from tasks import ocr_phases

LINE = re.compile(r"^\[ocr-phase\] op=(\S+) activity=(\S+) attempt=(\d+) file=(\S+) engine=(\S+) "
                  r"scope=(file|group) phase=(\S+) ms=(\d+) requests=(\d+) result=(ok|reused|failed)((?: \S+=\S+)*)$")
FILE = "f" * 64


def phase_lines(caplog) -> list[dict]:
    result = []
    for record in caplog.records:
        message = record.getMessage()
        if not message.startswith("[ocr-phase]"):
            continue
        match = LINE.match(message)
        assert match, message
        names = ("op", "activity", "attempt", "file", "engine", "scope", "phase", "ms", "requests", "result")
        line = dict(zip(names, match.groups()[:10]))
        line.update(item.split("=", 1) for item in match.group(11).split())
        result.append(line)
    return result


@pytest.fixture
def clock(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(ocr_phases, "clock", lambda: now[0])
    return now


@pytest.fixture
def lines(caplog):
    caplog.set_level(logging.INFO, logger=ocr_phases.__name__)
    caplog.set_level(logging.INFO, logger="temporalio")
    return lambda: phase_lines(caplog)


def fake_file_run(monkeypatch, clock, store, cancel_engine):
    """Replace the storage and service calls of `_execute_file` for one image with two passes."""
    import database.clickhouse
    from tasks.P3_parse_files import automatic_ocr, pdf_parts, table_generations

    @contextmanager
    def client(_):
        yield object()

    plan = dict(dataset="d", file_hash=FILE, plan_digest="plan", source_revision=FILE, source_kind="image",
                claim_version=1, owner_op="op",
                source_parts=[dict(part_index=1, first_page=1, last_page=1, s3_path="", size_bytes=10)],
                pages=[dict(page_id=1, status="ready", passes=[dict(engine="tesseract", languages="eng"),
                                                               dict(engine="easyocr", languages="en")])])

    def image_output(params, file, engine, languages, plan):
        clock[0] += 2.0
        if engine == cancel_engine:
            raise asyncio.CancelledError()
        return dict(engine=engine, languages=languages, pages=[(1, "text")], raw_json="{}")

    monkeypatch.setattr(database.clickhouse, "get_collection_client", client)
    monkeypatch.setattr(database.clickhouse, "insert_durable", lambda *args, **kwargs: None)
    monkeypatch.setattr(pdf_parts, "live_hashes", lambda client, cd, hashes: set(hashes))
    monkeypatch.setattr(table_generations, "send_command", lambda command, **kwargs: 1)
    monkeypatch.setattr(automatic_ocr, "pinned_plan", lambda *args: dict(plan))
    # Both engines answer, so the test reads no service.
    monkeypatch.setattr(automatic_ocr, "capability_view",
                        lambda: ready_view(dict(tesseract=["eng"], easyocr=["en"])))
    monkeypatch.setattr(automatic_ocr, "require_current_claim", lambda client, plan: 0)
    monkeypatch.setattr(automatic_ocr, "read_outputs", lambda client, plan: dict(store))
    monkeypatch.setattr(automatic_ocr, "save_output", lambda client, plan, identity, value: store.update({identity: value}))
    monkeypatch.setattr(automatic_ocr, "image_output", image_output)
    monkeypatch.setattr(automatic_ocr, "publish", lambda *args: None)


def run_file(monkeypatch, activity):
    from tasks.P3_parse_files import automatic_ocr
    from tasks.P3_parse_files.batch_runner import BatchFile, StageBatchParams
    monkeypatch.setattr(ocr_phases, "activity_identity", lambda: activity)
    file = BatchFile(item_hash=FILE, file_path="", file_size_bytes=10, routes=["image"], source_kind="original")
    return automatic_ocr.execute_file(StageBatchParams("c", "d", "", [file], "op"), file)


def test_a_cancelled_attempt_and_its_retry_log_each_phase(monkeypatch, clock, lines):
    store = {}
    fake_file_run(monkeypatch, clock, store, cancel_engine="tesseract")
    with pytest.raises(asyncio.CancelledError):
        run_file(monkeypatch, ("7", 1))
    first = lines()
    # The easyocr output was written before the cancellation of the tesseract request.
    assert [value["engine"] for value in store.values()] == ["easyocr"]
    assert [(line["phase"], line["engine"], line["result"], line["ms"], line.get("error")) for line in first] == [
        ("recognize", "easyocr", "ok", "2000", None),
        ("recognize", "tesseract", "failed", "2000", "CancelledError"),
        ("file", "-", "failed", "4000", "CancelledError")]
    assert {(line["activity"], line["attempt"], line["file"], line["scope"]) for line in first} == {
        ("7", "1", FILE[:12], "file")}
    assert first[0]["requests"] == "1" and first[0]["engine_requests"] == "1"
    assert first[2]["requests"] == "2" and first[2]["engine_requests"] == "2"

    fake_file_run(monkeypatch, clock, store, cancel_engine="")
    assert run_file(monkeypatch, ("7", 2)) == "plan"
    second = lines()[len(first):]
    assert [(line["attempt"], line["phase"], line["engine"], line["result"], line["ms"]) for line in second] == [
        ("2", "recognize", "easyocr", "reused", "0"),
        ("2", "recognize", "tesseract", "ok", "2000"),
        ("2", "file", "-", "ok", "2000")]
    assert second[0]["reused"] == "1" and second[0]["requests"] == "0"
    assert second[2]["reused"] == "1" and second[2]["requests"] == "1"


def test_a_file_without_requests_is_reused(monkeypatch, clock, lines):
    from tasks.automatic_ocr import digest
    store = {digest([engine, languages, 1, [1]]): dict(engine=engine, languages=languages, pages=[(1, "text")])
             for engine, languages in (("easyocr", "en"), ("tesseract", "eng"))}
    fake_file_run(monkeypatch, clock, store, cancel_engine="")
    run_file(monkeypatch, ("9", 1))
    assert [(line["phase"], line["result"]) for line in lines()] == [
        ("recognize", "reused"), ("recognize", "reused"), ("file", "reused")]


def test_verification_of_a_group_logs_one_group_line(monkeypatch, clock, lines):
    import database.clickhouse
    from tasks.P_admin import automatic_ocr
    from tasks.P_admin.automatic_ocr import AutomaticOcrScope

    class Client:
        def query(self, sql, parameters):
            clock[0] += 1.5
            return type("R", (), {"result_rows": []})()

    @contextmanager
    def client(_):
        yield Client()

    monkeypatch.setattr(database.clickhouse, "get_collection_client", client)
    monkeypatch.setattr(ocr_phases, "activity_identity", lambda: ("12", 1))
    with pytest.raises(RuntimeError):
        automatic_ocr.verify_automatic_ocr_files(AutomaticOcrScope("c", "d", "op", hashes=["a" * 64, "b" * 64]))
    [line] = lines()
    assert (line["activity"], line["file"], line["scope"], line["phase"], line["ms"], line["result"],
            line["files"], line["error"]) == ("12", "-", "group", "verify", "1500", "failed", "2", "RuntimeError")


def test_a_passed_command_deadline_logs_its_times(monkeypatch, clock, lines):
    from tasks.P3_parse_files import table_generations
    from tasks.P3_parse_files.table_generations import GenerationCommand

    def run(coroutine):
        coroutine.close()
        clock[0] += 120.0
        raise TimeoutError("The metadata command exceeded its deadline")

    monkeypatch.setattr(table_generations.asyncio, "run", run)
    monkeypatch.setattr(ocr_phases, "activity_identity", lambda: ("3", 1))
    with pytest.raises(TimeoutError):
        table_generations.send_command(GenerationCommand("c", FILE, "publish_ocr_plan", owner_op="op"))
    [line] = lines()
    assert (line["phase"], line["ms"], line["result"], line["error"], line["queue_ms"], line["run_ms"]) == (
        "publish_ocr_plan", "120000", "failed", "TimeoutError", "unavailable", "unavailable")


def test_command_times_split_the_queue_wait_from_the_execution():
    from datetime import datetime
    from google.protobuf.timestamp_pb2 import Timestamp
    from temporalio.api.enums.v1 import PendingActivityState
    from temporalio.api.history.v1 import HistoryEvent
    from temporalio.api.workflow.v1 import PendingActivityInfo
    from tasks.P3_parse_files.table_generations import command_times

    def at(second):
        stamp = Timestamp()
        stamp.FromDatetime(datetime(2026, 12, 16, 12, 0, second))
        return stamp

    def event(second, kind):
        value = HistoryEvent(event_time=at(second))
        getattr(value, f"{kind}_event_attributes").SetInParent()
        return value

    class Handle:
        def __init__(self, events, pending=()):
            self.events, self.pending = events, list(pending)

        async def fetch_history(self):
            return type("History", (), {"events": self.events})()

        async def describe(self):
            raw = type("Raw", (), {"pending_activities": self.pending})()
            return type("Description", (), {"raw_description": raw})()

    done = Handle([event(0, "workflow_execution_started"), event(1, "activity_task_scheduled"),
                   event(31, "activity_task_started"), event(33, "activity_task_completed")])
    assert asyncio.run(command_times(done)) == (31000, 2000)
    running = Handle([event(0, "workflow_execution_started"), event(1, "activity_task_scheduled")],
                     [PendingActivityInfo(state=PendingActivityState.PENDING_ACTIVITY_STATE_STARTED,
                                          last_started_time=at(45))])
    queue, run = asyncio.run(command_times(running))
    assert queue == 45000 and run > 0
    waiting = Handle([event(0, "workflow_execution_started"), event(1, "activity_task_scheduled")],
                     [PendingActivityInfo(state=PendingActivityState.PENDING_ACTIVITY_STATE_SCHEDULED)])
    queue, run = asyncio.run(command_times(waiting))
    assert queue > 0 and run == 0


def test_a_group_line_has_no_file_and_a_file_count():
    line = ocr_phases.format_line("op", "-", 0, "", "", ocr_phases.group_scope(3), "publication", 12.4, 0, "ok",
                                  dict(files=3, error=None))
    assert line == ("[ocr-phase] op=op activity=- attempt=0 file=- engine=- scope=group phase=publication "
                    "ms=12 requests=0 result=ok files=3")


def test_the_history_load_counts_its_payloads_and_bytes():
    from tests.unit.test_ocr_assessment import CD, IMAGE, PDF, WORDS, FakeClient
    from tasks.P_admin import ocr_assessment
    client = FakeClient()
    batch = ocr_assessment.Batch(client, ocr_assessment.Schema(client), "c", CD,
                                 [(IMAGE, "image", 0), (PDF, "original", 0)])
    raw = [row[3] for row in client.rows["raw"]]
    assert batch.payload_count == len(raw) + len(client.rows["ocr_parts"])
    assert batch.payload_bytes == sum(len(text.encode()) for text in raw + [WORDS, "Le renard", WORDS])


def test_a_file_made_from_adopted_output_is_reused(monkeypatch, clock, lines):
    from tasks.P3_parse_files import automatic_ocr
    store = {}
    fake_file_run(monkeypatch, clock, store, cancel_engine="")
    plan = automatic_ocr.pinned_plan()
    plan["pages"] = [dict(page_id=1, status="ready", passes=[],
                          adopted=[dict(engine="tesseract", languages="deu", candidate_id="earlier")])]
    monkeypatch.setattr(automatic_ocr, "pinned_plan", lambda *args: dict(plan))

    def stage(client, params, file, plan, pending, outputs, heartbeat):
        clock[0] += 0.5
        outputs.update({job["identity"]: dict(engine=job["engine"], languages=job["languages"]) for job in pending})

    monkeypatch.setattr(automatic_ocr, "stage_adoptions", stage)
    run_file(monkeypatch, ("4", 1))
    assert [(line["phase"], line["ms"], line["result"], line["requests"], line.get("adopted"), line.get("reused"))
            for line in lines()] == [("adopt", "500", "ok", "0", "1", "0"), ("file", "500", "reused", "0", "1", "0")]
