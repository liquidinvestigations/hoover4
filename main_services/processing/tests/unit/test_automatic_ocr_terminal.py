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
    assert terminal_cause(error) == dict(cause="render_failed", stage="recovery", page=2, attempt_plan_digest="plan",
                                         size_limit="")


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


@pytest.mark.parametrize("returncode,wanted", [(-9, RuntimeError), (1, ocr_detection.NotDetectable)])
def test_a_render_stopped_by_a_signal_is_retryable(monkeypatch, returncode, wanted):
    from types import SimpleNamespace
    from tasks import sandbox
    monkeypatch.setattr(sandbox, "run", lambda *args, **kwargs: SimpleNamespace(returncode=returncode))
    with pytest.raises(RuntimeError) as exc:
        ocr_detection.render_page("/none.pdf", 2)
    # `NotDetectable` is a `RuntimeError`, so the test compares the exact type.
    assert type(exc.value) is wanted


def test_the_failed_files_selection_names_automatic_ocr_errors():
    from tasks.P_admin.rerun_selection import is_automatic_ocr
    assert is_automatic_ocr("run_automatic_ocr_files") and is_automatic_ocr("automatic_ocr")
    assert not is_automatic_ocr("detect_ocr_text") and not is_automatic_ocr("parse_error_tika")


# ---- typed causes of the OCR services ------------------------------------------------------


class Answer:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        if self._body is None:
            raise ValueError("no JSON")
        return self._body


def typed(status, cause, page=None, **extra):
    detail = dict(stage="ocr", upstream_status=status, cause=cause, page=page, message="m", **extra)
    return requests.HTTPError(str(status), response=Answer(status, {"detail": detail}))


def test_a_typed_file_cause_crosses_the_boundary_with_the_physical_page():
    from tasks.ocr_client import service_error
    error = service_error(typed(422, "undecodable_image", page=3), "tesseract", first_page=33, plan_digest="p")
    assert error.type == "OcrServiceRejected" and error.non_retryable
    found = error.details[0]
    assert (found["cause"], found["page"], found["status"], found["stage"], found["plan_digest"]) == (
        "undecodable_image", 35, 422, "ocr", "p")
    assert terminal_cause(error) == dict(cause="rejected_undecodable", stage="ocr", page=35,
                                         attempt_plan_digest="p", size_limit="")


def test_a_size_refusal_is_terminal_only_with_its_limit():
    from tasks.ocr_client import service_error
    error = service_error(typed(413, "image_too_large", limit="image_bytes=10"), "easyocr")
    assert terminal_cause(error)["size_limit"] == "easyocr/image_bytes=10"
    assert terminal_cause(error)["cause"] == "rejected_too_large"
    assert terminal_cause(service_error(typed(413, "image_too_large"), "easyocr")) is None


@pytest.mark.parametrize("status,cause", [(504, "timeout"), (500, "renderer_signal"), (500, "reader_unavailable"),
                                          (400, "model_missing"), (500, "os_error"), (422, "unknown"),
                                          (500, "key_refused")])
def test_a_typed_service_cause_is_not_terminal(status, cause):
    from tasks.ocr_client import service_error
    error = service_error(typed(status, cause, page=1), "tesseract")
    assert error.type == "OcrServiceRejected" and not error.non_retryable
    assert terminal_cause(error) is None
    assert cause in str(error)


@pytest.mark.parametrize("status,cause,upstream_status", [
    (500, "unknown", 502),
    (503, "tier_unreachable", None),
    (503, "tier_unreachable", 502),
])
def test_an_unreachable_ocr_tier_waits_without_a_file_try(status, cause, upstream_status):
    from tasks.ocr_client import service_error
    from tasks.remote import RemoteBusy
    detail = dict(stage="ocr", upstream_status=upstream_status, cause=cause, page=2, message="OCR tier said 502")
    error = service_error(requests.HTTPError(str(status), response=Answer(status, {"detail": detail})),
                          "easyocr", first_page=5)
    assert isinstance(error, RemoteBusy) and error.retry_after_seconds == 10
    assert terminal_cause(error) is None


def test_an_untyped_answer_stays_the_http_error():
    from tasks.ocr_client import service_error
    error = requests.HTTPError("422", response=Answer(422, {"detail": "tesseract failed (1)"}))
    assert service_error(error, "tesseract") is error
    assert terminal_cause(error) is None


def test_a_rejected_detection_row_is_terminal_with_its_limit():
    error = ApplicationError("x", "rejected_too_large", 1, "plan", "tesseract/image_bytes=10",
                             type="OcrRecoveryUnresolved", non_retryable=True)
    assert terminal_cause(error) == dict(cause="rejected_too_large", stage="detect", page=1,
                                         attempt_plan_digest="plan", size_limit="tesseract/image_bytes=10")
    no_limit = ApplicationError("x", "rejected_too_large", 1, "plan", "", type="OcrRecoveryUnresolved")
    assert terminal_cause(no_limit) is None


@pytest.mark.parametrize("answer,wanted", [
    (Answer(422, {"detail": dict(stage="detect", cause="undecodable_image")}),
     dict(rejection="undecodable_image", size_limit="")),
    (Answer(413, {"detail": dict(stage="detect", cause="image_too_large", limit="image_pixels=9")}),
     dict(rejection="image_too_large", size_limit="tesseract/image_pixels=9")),
    (Answer(422, {"detail": "cannot identify image file"}), None),
    (Answer(413, None), None),
])
def test_detection_stores_a_file_cause_and_an_earlier_refusal(monkeypatch, answer, wanted):
    from tasks import ocr_client
    monkeypatch.setenv("OCR_TESSERACT_URL", "http://tesseract.test/ocr")

    def post(*args, **kwargs):
        raise requests.HTTPError(str(answer.status_code), response=answer)
    monkeypatch.setattr(ocr_client, "post_json", post)
    assert ocr_client.detect_text(b"x") == wanted
    row = ocr_detection._row("d", "h", "image", 1, ocr_client.detect_text(b"x"))
    assert (row["status"], row["model"], row["cause"]) == (
        "rejected", "undecodable", (wanted or {}).get("rejection", ""))


@pytest.mark.parametrize("answer", [
    Answer(500, {"detail": dict(stage="detect", cause="os_error")}),
    Answer(504, {"detail": dict(stage="detect", cause="timeout")}),
    Answer(413, {"detail": dict(stage="detect", cause="image_too_large")}),
])
def test_detection_raises_for_a_service_cause(monkeypatch, answer):
    from tasks import ocr_client
    monkeypatch.setenv("OCR_TESSERACT_URL", "http://tesseract.test/ocr")

    def post(*args, **kwargs):
        raise requests.HTTPError(str(answer.status_code), response=answer)
    monkeypatch.setattr(ocr_client, "post_json", post)
    with pytest.raises(ApplicationError) as exc:
        ocr_client.detect_text(b"x")
    assert exc.value.type == "OcrServiceRejected"


def test_an_untyped_service_failure_of_detection_raises(monkeypatch):
    from tasks import ocr_client
    monkeypatch.setenv("OCR_TESSERACT_URL", "http://tesseract.test/ocr")

    def post(*args, **kwargs):
        raise requests.HTTPError("500", response=Answer(500, None))
    monkeypatch.setattr(ocr_client, "post_json", post)
    with pytest.raises(requests.HTTPError):
        ocr_client.detect_text(b"x")


def test_a_limit_is_current_until_its_service_reports_another():
    from tasks.automatic_ocr import limit_current
    limits = {"tesseract": ["tesseract/image_bytes=10", "tesseract/image_pixels=5"]}
    assert limit_current("", limits)
    assert limit_current("tesseract/image_bytes=10", limits)
    assert not limit_current("tesseract/image_bytes=9", limits)
    # A service that does not answer keeps the stored limit.
    assert limit_current("easyocr/image_bytes=9", limits)


def test_valid_dispositions_send_the_current_limits():
    from tasks.P_admin import automatic_ocr as admin
    seen = {}

    class Reader:
        def rows(self, sql, parameters):
            seen.update(parameters)
            return [("h", "image")]
    assert admin.valid_dispositions(Reader(), "d", "base", "t", {"tesseract": ["tesseract/image_bytes=10"]}) == {
        ("h", "image")}
    assert seen["limits"] == ["tesseract/image_bytes=10"] and seen["known"] == ["tesseract"]
    assert "size_limit" in admin.valid_dispositions_sql()


def test_a_pdf_answer_of_another_language_is_refused(monkeypatch):
    from tasks import ocr_pdf_client
    from tasks.P3_parse_files import automatic_ocr
    monkeypatch.setattr(ocr_pdf_client, "service_configured", lambda: True)
    monkeypatch.setattr(ocr_pdf_client, "build_ocr_pdf", lambda **kwargs: SimpleNamespace(
        engine="tesseract", languages="eng", dest_key="k", size_bytes=1,
        pages=[dict(page=1, text="a", engine="tesseract", languages="deu")]))
    part = dict(s3_path="s3://b/k", first_page=1, part_index=1)
    with pytest.raises(RuntimeError, match="other languages"):
        automatic_ocr.pdf_output(SimpleNamespace(collectionname="c", collection_dataset="d"),
                                 SimpleNamespace(item_hash="h", file_path=""), "tesseract", "eng", part, [1],
                                 dict(plan_digest="p"))


def test_a_typed_pdf_failure_names_the_physical_page(monkeypatch):
    from tasks import ocr_pdf_client
    from tasks.P3_parse_files import automatic_ocr

    def fail(**kwargs):
        raise typed(422, "undecodable_image", page=2)
    monkeypatch.setattr(ocr_pdf_client, "service_configured", lambda: True)
    monkeypatch.setattr(ocr_pdf_client, "build_ocr_pdf", fail)
    part = dict(s3_path="s3://b/k", first_page=33, part_index=2)
    with pytest.raises(ApplicationError) as exc:
        automatic_ocr.pdf_output(SimpleNamespace(collectionname="c", collection_dataset="d"),
                                 SimpleNamespace(item_hash="h", file_path=""), "tesseract", "eng", part, [33, 34],
                                 dict(plan_digest="p"))
    assert terminal_cause(exc.value)["page"] == 34
