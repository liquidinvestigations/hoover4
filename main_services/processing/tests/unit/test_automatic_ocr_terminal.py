"""Classification of terminal automatic OCR causes and the detection page loop."""

from types import SimpleNamespace

import pytest
import requests
from temporalio.exceptions import ApplicationError, CancelledError

from tasks.P3_parse_files import ocr_detection
from tasks.P_admin.automatic_ocr import terminal_cause
from tasks.remote import RemoteOutage


def test_an_unresolved_recovery_is_terminal_with_its_reason_and_page():
    error = ApplicationError("Earlier OCR output cannot be verified: render_failed", "render_failed", 2, "plan",
                             type="OcrRecoveryUnresolved", non_retryable=True)
    assert terminal_cause(error) == dict(cause="render_failed", stage="recovery", page=2, attempt_plan_digest="plan")


def test_a_page_count_mismatch_is_terminal():
    error = ApplicationError("pages differ", type="PdfPageMismatch", non_retryable=True)
    assert terminal_cause(error)["cause"] == "pdf_page_mismatch"


@pytest.mark.parametrize("error", [
    requests.HTTPError("400", response=SimpleNamespace(status_code=400)),
    requests.HTTPError("422", response=SimpleNamespace(status_code=422)),
    requests.HTTPError("504", response=SimpleNamespace(status_code=504)),
    requests.ConnectionError("refused"),
    TimeoutError("deadline"),
    RemoteOutage("the service does not answer"),
    CancelledError("cancelled"),
    RuntimeError("Automatic OCR staged output does not cover the pinned plan"),
    ApplicationError("unknown reason", "planner_x", 1, "", type="OcrRecoveryUnresolved"),
    ApplicationError("A later automatic OCR plan is already published", type="OcrPlanSuperseded"),
])
def test_every_other_failure_is_not_terminal(error):
    assert terminal_cause(error) is None


def test_a_page_that_does_not_render_gets_a_row_and_the_next_pages_continue(monkeypatch):
    def render(path, page):
        if page == 2:
            raise ocr_detection.NotDetectable("render failed", [2])
        return f"image-{page}".encode()
    monkeypatch.setattr(ocr_detection, "render_page", render)
    monkeypatch.setattr(ocr_detection, "detect_text", lambda data: dict(has_text=True, script="Latin", model="Latin"))
    failed = []
    rows = ocr_detection.pdf_rows("c_ds", "h", "original", "/none", [1, 2, 3], failed)
    assert failed == [2]
    assert [(row["page_id"], row["status"], row["model"], row["has_text"]) for row in rows] == [
        (1, "rendered", "Latin", 1), (2, "render_failed", "render_failed", 0), (3, "rendered", "Latin", 1)]


def test_a_render_timeout_keeps_the_rows_of_the_earlier_pages(monkeypatch):
    def render(path, page):
        if page == 3:
            raise RuntimeError("OCR detection render timed out for page 3")
        return b"image"
    monkeypatch.setattr(ocr_detection, "render_page", render)
    monkeypatch.setattr(ocr_detection, "detect_text", lambda data: None)
    rows = []
    with pytest.raises(RuntimeError, match="timed out"):
        ocr_detection.pdf_rows("c_ds", "h", "original", "/none", [1, 2, 3, 4], [], rows)
    assert [(row["page_id"], row["status"]) for row in rows] == [(1, "rejected"), (2, "rejected")]


def test_the_failed_files_selection_names_automatic_ocr_errors():
    from tasks.P_admin.rerun_selection import is_automatic_ocr
    assert is_automatic_ocr("run_automatic_ocr_files") and is_automatic_ocr("automatic_ocr")
    assert not is_automatic_ocr("detect_ocr_text") and not is_automatic_ocr("parse_error_tika")
