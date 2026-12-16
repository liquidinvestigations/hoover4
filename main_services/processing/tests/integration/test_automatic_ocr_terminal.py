"""Terminal errors of scoped automatic OCR runs, with real collection storage and substituted OCR.

A source with a cause that belongs to the file (a page that does not render and has no
earlier text) returns the outcome `terminal` with a disposition, a file error and the
selection row `terminal`. Every other failure raises and writes no disposition.
"""

import shutil
import time
from datetime import datetime, timezone

import pytest
import requests

from database import clickhouse
from tasks.automatic_ocr import ready_view
from tasks.P_admin import automatic_ocr as admin
from tasks.P_admin.automatic_ocr import AutomaticOcrScope
from tasks.P3_parse_files import ocr_detection
from .test_ocr_reconciliation import INSTALLED, TINY, Services, bucket  # noqa: F401 -- pytest fixture
from .test_table_publication_receipts import collection  # noqa: F401 -- pytest fixture

pytestmark = pytest.mark.integration

PAGES = 3
BASE = {"generation_id": "g-base", "mode": "base", "origin_mode": ""}
WAIT = {"async_insert": 1, "wait_for_async_insert": 1}


@pytest.fixture
def stack(collection, bucket, tmp_path, monkeypatch):
    """A live PDF of `PAGES` pages without earlier OCR, a base generation with its row, and counted services."""
    import subprocess
    from tasks.P3_parse_files import pdf_parts
    from tasks.P3_parse_files.pdf_parts import write_row
    from tasks.text_sources import OCR_PAGE_RULE_VERSION
    services = Services(monkeypatch, {page: "en" for page in range(1, PAGES + 1)}, searchable=True)
    monkeypatch.setattr(admin, "capability_view", lambda: ready_view(INSTALLED))
    source = tmp_path / "source.pdf"
    subprocess.run(["qpdf", "--empty", "--pages", *[value for _ in range(PAGES) for value in (TINY, "1")], "--",
                    str(source)], check=True, capture_output=True)

    def download(_collection, _dataset, items, context=""):
        for item in items:
            shutil.copyfile(source, item["path"])
    monkeypatch.setattr("tasks.P2_execute_plan.activities.write_blob_files", download)
    monkeypatch.setattr(pdf_parts, "prepare_pdf", lambda *args, **kwargs: {})
    with clickhouse.get_collection_client(collection) as client:
        client.insert("vfs_files", [["dataset", "", "/source.pdf", "pdf"]],
                      column_names=["collection_dataset", "container_hash", "path", "hash"], settings=WAIT)
        client.insert("pdf_metadata", [["dataset", "pdf", "{}", datetime.now(timezone.utc)]],
                      column_names=["collection_dataset", "hash", "pdf_metadata_json", "processed_at"], settings=WAIT)
        client.insert("blobs", [["dataset", "pdf", source.stat().st_size, 1]],
                      column_names=["collection_dataset", "blob_hash", "blob_size_bytes", "stored_in_clickhouse"],
                      settings=WAIT)
        write_row(client, "ocr_page_needs", dict(collection_dataset="dataset", hash="pdf", source_kind="original",
                  page_count=PAGES, ocr_pages=list(range(1, PAGES + 1)), rule_version=OCR_PAGE_RULE_VERSION))
        write_row(client, "pdf_parts", dict(collection_dataset="dataset", hash="pdf", source_kind="original",
                  segmentation=1, part_index=1, first_page=1, last_page=PAGES, s3_path="", size_bytes=1))
        generation(client, BASE, "target-1")
    detected = []
    detect = services.detect
    monkeypatch.setattr(ocr_detection, "detect_text", lambda data: detected.append(data) or detect(data))
    return collection, services, detected


def generation(client, selection, target):
    revision = time.time_ns() // 1000
    client.insert("automatic_ocr_selection_generations", [["dataset", selection["generation_id"], selection["mode"],
        target, "input", "complete", 1, datetime.now(timezone.utc), revision]],
        column_names=["collection_dataset", "generation_id", "mode", "target_digest", "input_revision", "state",
                      "rows", "created_at", "revision"], settings=WAIT)
    client.insert("automatic_ocr_selection", [["dataset", selection["generation_id"], "pdf", "original",
        ["no_accepted_plan"], "pending", revision]],
        column_names=["collection_dataset", "generation_id", "hash", "source_kind", "reasons", "state", "revision"],
        settings=WAIT)


def page_fails(monkeypatch, page):
    def render(path, number):
        if number == page:
            raise ocr_detection.NotDetectable(f"OCR detection render failed for page {number}", [number])
        return f"image-{number}".encode()
    monkeypatch.setattr(ocr_detection, "render_page", render)


def run(collection, selection, terminal=True, op="op-1"):
    return admin.run_automatic_ocr_files(AutomaticOcrScope(collection, "dataset", op, hashes=["pdf"],
                                                           selection=selection, contract=2, terminal=terminal))


def state(client, generation_id):
    return client.query("SELECT state FROM automatic_ocr_selection FINAL WHERE generation_id = {g:String}",
                        parameters={"g": generation_id}).result_rows[0][0]


def detection(client):
    return client.query("SELECT page_id, status, model FROM ocr_detection FINAL WHERE hash = 'pdf' "
                        "ORDER BY page_id").result_rows


def test_a_page_that_does_not_render_ends_the_file_with_one_disposition(stack, monkeypatch):
    collection, services, detected = stack
    page_fails(monkeypatch, 2)
    result = run(collection, BASE)
    assert result["pdf"]["original"]["outcome"] == "terminal"
    assert services.pdf_ocr == []
    with clickhouse.get_collection_client(collection) as client:
        # The other pages keep their rows. The failed page has a row and is not missing.
        assert detection(client) == [(1, "rendered", "Latin"), (2, "render_failed", "render_failed"),
                                     (3, "rendered", "Latin")]
        assert client.query("SELECT mode, target_digest, cause, stage, page, observed_publication_epoch, op_id "
                            "FROM automatic_ocr_dispositions FINAL").result_rows == [
            ("base", "target-1", "render_failed", "recovery", 2, 0, "op-1")]
        errors = client.query("SELECT task_name, op_id, position(error_logs, 'OcrRecoveryUnresolved') > 0 "
                              "FROM processing_errors FINAL WHERE hash = 'pdf'").result_rows
        assert errors == [("run_automatic_ocr_files", "op-1", 1)]
        assert state(client, "g-base") == "terminal"
        assert admin.valid_dispositions(admin._Reader(client), "dataset", "base", "target-1") == {("pdf", "original")}
        assert admin.valid_dispositions(admin._Reader(client), "dataset", "base", "target-2") == set()
    # An activity retry writes the same error row and no second disposition.
    run(collection, BASE)
    with clickhouse.get_collection_client(collection) as client:
        assert client.query("SELECT count() FROM processing_errors FINAL WHERE hash = 'pdf'").result_rows == [(1,)]
        assert client.query("SELECT count() FROM automatic_ocr_dispositions FINAL").result_rows == [(1,)]
    # A retry after the render is restored examines only page 2 again and publishes the file.
    monkeypatch.setattr(ocr_detection, "render_page", lambda path, number: f"image-{number}".encode())
    detected.clear()
    with clickhouse.get_collection_client(collection) as client:
        retry = admin.build_retry_generation(client, "dataset", "op-2", ["pdf"])
    selection = {"generation_id": retry["generation_id"], "mode": "retry", "origin_mode": retry["origin_mode"]}
    result = run(collection, selection, op="op-2")
    assert result["pdf"]["original"]["outcome"] == "published"
    assert detected == [b"image-2"]
    assert services.pdf_ocr == [("tesseract", "eng", [1, 2, 3])]
    with clickhouse.get_collection_client(collection) as client:
        assert detection(client) == [(1, "rendered", "Latin"), (2, "rendered", "Latin"), (3, "rendered", "Latin")]
        # The retry is not verified, so the newest applied publication is unchanged and the
        # base disposition stays valid.
        assert admin.valid_dispositions(admin._Reader(client), "dataset", "base", "target-1") == {("pdf", "original")}


def test_a_disposition_of_an_older_publication_is_not_valid(stack, monkeypatch):
    collection, _services, _detected = stack
    page_fails(monkeypatch, 2)
    run(collection, BASE)
    with clickhouse.get_collection_client(collection) as client:
        client.insert("automatic_ocr_plans", [["dataset", "pdf", "plan-new", "rev", "cap", 3, PAGES, "{}", "applied", "",
                                               1, time.time_ns() // 1000]],
                      column_names=["collection_dataset", "hash", "plan_digest", "source_revision", "capability_digest",
                                    "policy_version", "expected_pages", "plan_json", "state", "reason",
                                    "has_ocr_output", "revision"], settings=WAIT)
        client.insert("processing_output_receipts", [["dataset", "pdf", "automatic_ocr", "plan-new", "later", "published",
                                                      "later", 5]],
                      column_names=["collection_dataset", "file_hash", "output_kind", "output_identity", "fingerprint",
                                    "stage", "op_id", "receipt_version"], settings=WAIT)
        assert admin.applied_epochs(client, "dataset", ["pdf"]) == {"pdf": 5}
        # The failure observed epoch 0, and a newer verified publication has epoch 5.
        assert admin.valid_dispositions(admin._Reader(client), "dataset", "base", "target-1") == set()


def test_an_old_input_raises_the_terminal_cause(stack, monkeypatch):
    from temporalio.exceptions import ApplicationError
    collection, _services, _detected = stack
    page_fails(monkeypatch, 2)
    with pytest.raises(ApplicationError, match="render_failed"):
        run(collection, BASE, terminal=False)
    with clickhouse.get_collection_client(collection) as client:
        assert client.query("SELECT count() FROM automatic_ocr_dispositions").result_rows == [(0,)]
        assert state(client, "g-base") == "pending"


@pytest.mark.parametrize("failure", ["model_missing", "service_rejects"])
def test_a_service_failure_raises_and_writes_no_disposition(stack, monkeypatch, failure):
    from types import SimpleNamespace
    from tasks import ocr_pdf_client
    collection, _services, _detected = stack
    status = 400 if failure == "model_missing" else 422

    def refuse(**kwargs):
        raise requests.HTTPError(f"{status} from the PDF service", response=SimpleNamespace(status_code=status))
    monkeypatch.setattr(ocr_pdf_client, "build_ocr_pdf", refuse)
    with pytest.raises(requests.HTTPError):
        run(collection, BASE)
    with clickhouse.get_collection_client(collection) as client:
        assert client.query("SELECT count() FROM automatic_ocr_dispositions").result_rows == [(0,)]
        assert client.query("SELECT count() FROM processing_errors").result_rows == [(0,)]
        assert state(client, "g-base") == "pending"


def test_a_store_error_while_reading_a_raster_raises_and_writes_no_disposition(stack, bucket, monkeypatch):
    from database import s3
    from tasks.P3_parse_files.pdf_parts import write_row
    from tasks.text_sources import pdf_ocr_extracted_by
    from .test_ocr_reconciliation import put_pdf
    collection, _services, _detected = stack
    key = "derived/ocr-pdf/dataset/pdf/tesseract+eng.pdf"
    size = put_pdf(bucket, key, PAGES)
    with clickhouse.get_collection_client(collection) as client:
        write_row(client, "pdf_ocr_results", dict(collection_dataset="dataset", pdf_hash="pdf", engine="tesseract",
            languages="eng", source_kind="original", form="raster", blob_key=key, blob_hash="", page_count=PAGES,
            size_bytes=size, run_time_ms=0, part_count=1, text_complete=1))
        client.insert("text_content", [["dataset", "pdf", pdf_ocr_extracted_by("tesseract", "eng"), 1, "", 0, 1]],
                      column_names=["collection_dataset", "file_hash", "extracted_by", "page_id", "text", "text_bytes",
                                    "version"], settings=WAIT)
    real, reads = s3.get_s3_client, []

    class Outage:
        def __init__(self, inner):
            self.inner = inner

        def __getattr__(self, name):
            return getattr(self.inner, name)

        def fget_object(self, bucket_name, object_key, path):
            reads.append(object_key)
            raise ConnectionError("injected store outage")
    monkeypatch.setattr(s3, "get_s3_client", lambda: Outage(real()))
    with pytest.raises(Exception, match="injected store outage"):
        run(collection, BASE)
    assert reads == [key]
    with clickhouse.get_collection_client(collection) as client:
        assert client.query("SELECT count() FROM automatic_ocr_dispositions").result_rows == [(0,)]
        assert client.query("SELECT count() FROM processing_errors").result_rows == [(0,)]
        assert state(client, "g-base") == "pending"


class Answer:
    def __init__(self, status, detail):
        self.status_code, self.detail = status, detail

    def json(self):
        return {"detail": self.detail}


def typed_refusal(monkeypatch, status, cause, **extra):
    from tasks import ocr_pdf_client
    detail = dict(stage="ocr", upstream_status=status, cause=cause, page=2, message="m", **extra)

    def refuse(**kwargs):
        raise requests.HTTPError(f"{status} from the PDF service", response=Answer(status, detail))
    monkeypatch.setattr(ocr_pdf_client, "build_ocr_pdf", refuse)


@pytest.mark.parametrize("status,cause", [(504, "timeout"), (500, "renderer_signal"), (500, "reader_unavailable"),
                                          (422, "unknown"), (413, "image_too_large")])
def test_a_typed_service_cause_raises_and_writes_no_disposition(stack, monkeypatch, status, cause):
    from temporalio.exceptions import ApplicationError
    collection, _services, _detected = stack
    # `image_too_large` without its limit is not a file cause.
    typed_refusal(monkeypatch, status, cause)
    with pytest.raises(ApplicationError) as exc:
        run(collection, BASE)
    assert exc.value.type == "OcrServiceRejected" and cause in str(exc.value)
    with clickhouse.get_collection_client(collection) as client:
        assert client.query("SELECT count() FROM automatic_ocr_dispositions").result_rows == [(0,)]
        assert client.query("SELECT count() FROM processing_errors").result_rows == [(0,)]
        assert state(client, "g-base") == "pending"


def test_a_typed_undecodable_page_is_terminal_with_its_physical_page(stack, monkeypatch):
    collection, _services, _detected = stack
    typed_refusal(monkeypatch, 422, "undecodable_image")
    result = run(collection, BASE)
    assert result["pdf"]["original"]["outcome"] == "terminal"
    with clickhouse.get_collection_client(collection) as client:
        assert client.query("SELECT cause, stage, page, size_limit FROM automatic_ocr_dispositions FINAL").result_rows == [
            ("rejected_undecodable", "ocr", 2, "")]
        assert state(client, "g-base") == "terminal"


def test_a_size_refusal_is_valid_only_while_the_limit_is_unchanged(stack, monkeypatch):
    collection, _services, _detected = stack
    typed_refusal(monkeypatch, 413, "image_too_large", limit="image_bytes=100")
    assert run(collection, BASE)["pdf"]["original"]["outcome"] == "terminal"
    with clickhouse.get_collection_client(collection) as client:
        assert client.query("SELECT cause, size_limit FROM automatic_ocr_dispositions FINAL").result_rows == [
            ("rejected_too_large", "tesseract/image_bytes=100")]
        reader = admin._Reader(client)
        same = {"tesseract": ["tesseract/image_bytes=100"]}
        assert admin.valid_dispositions(reader, "dataset", "base", "target-1", same) == {("pdf", "original")}
        assert admin.valid_dispositions(reader, "dataset", "base", "target-1",
                                        {"tesseract": ["tesseract/image_bytes=200"]}) == set()
        # A service that does not answer keeps the disposition.
        assert admin.valid_dispositions(reader, "dataset", "base", "target-1", {}) == {("pdf", "original")}
        monkeypatch.setattr("tasks.automatic_ocr.service_limits", lambda: {"tesseract": ["tesseract/image_bytes=200"]})
        assert admin.stale_limits(client, "dataset") == ["tesseract/image_bytes=100"]
        assert admin.input_revision(client, "dataset").endswith("|stale_limits=tesseract/image_bytes=100")
        monkeypatch.setattr("tasks.automatic_ocr.service_limits", lambda: same)
        assert admin.stale_limits(client, "dataset") == []


def test_a_generation_marks_a_source_with_a_valid_disposition_terminal(collection, monkeypatch):
    from .test_ocr_selection import ENGLISH, count, pdf, reasons
    monkeypatch.setattr(admin, "capability_view", lambda: ready_view({"tesseract": ["Latin", "eng"], "easyocr": []}))
    with clickhouse.get_collection_client(collection) as client:
        pdf(client, "stuck", ENGLISH)
        pdf(client, "open", ENGLISH)
        wanted = dict(admin.target(), input=admin.input_revision(client, "dataset"))
        client.insert("automatic_ocr_dispositions", [["dataset", "stuck", "original", "base", admin.target_digest(wanted),
                                                      "", "", 0, "op", "render_failed", "recovery", 2, 1, 1]],
                      column_names=["collection_dataset", "hash", "source_kind", "mode", "target_digest",
                                    "source_revision", "attempt_plan_digest", "observed_publication_epoch", "op_id",
                                    "cause", "stage", "page", "attempts", "revision"], settings=WAIT)
        selection = count(client)
        generation_id = selection.detail["generation_id"]
        assert reasons(client, generation_id) == {"stuck": ("original", ["no_accepted_plan"], "terminal"),
                                                  "open": ("original", ["no_accepted_plan"], "pending")}
        assert selection.count == 1
        admin.set_selection_state(client, "dataset", generation_id, "open", "original", "applied")
        settled, message = admin.settle_generation(client, "dataset", generation_id)
        assert settled, message
        assert "1 files have a terminal error." in message and "0 files keep earlier text" in message
