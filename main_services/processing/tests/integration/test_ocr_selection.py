"""Build and settle OCR selection generations with real collection storage.

Each test seeds detection rows, plans and OCR output into a new collection database, then
counts the `ocr` step with `selectors.select_ocr` as the coordinator does.
"""

import json
import time
from datetime import datetime, timezone

import pytest

from database import clickhouse
from tasks import automatic_ocr
from tasks.automatic_ocr import make_plan, ready_view
from tasks.P_admin import automatic_ocr as admin
from tasks.P_admin.updates import selectors
from tasks.P3_parse_files import automatic_ocr as automatic
from tasks.P3_parse_files.pdf_parts import write_row
from .test_table_publication_receipts import collection  # noqa: F401 -- pytest fixture

pytestmark = pytest.mark.integration

INSTALLED = {"tesseract": ["Cyrillic", "Latin", "deu", "eng", "spa"], "easyocr": []}
WAIT = {"async_insert": 1, "wait_for_async_insert": 1}


@pytest.fixture(autouse=True)
def engines(monkeypatch):
    monkeypatch.setattr(admin, "capability_view", lambda: ready_view(INSTALLED))


def insert(client, table, rows, columns):
    client.insert(table, rows, column_names=columns, settings=WAIT)


def pdf(client, h, pages, boxes=None):
    """A live original PDF whose `pages` are `(language, boxes)` detection rows."""
    from tasks.text_sources import OCR_PAGE_RULE_VERSION
    insert(client, "vfs_files", [["dataset", "", f"/{h}.pdf", h]], ["collection_dataset", "container_hash", "path", "hash"])
    insert(client, "pdf_metadata", [["dataset", h, "{}", datetime.now(timezone.utc)]],
           ["collection_dataset", "hash", "pdf_metadata_json", "processed_at"])
    insert(client, "blobs", [["dataset", h, 100, 1]], ["collection_dataset", "blob_hash", "blob_size_bytes", "stored_in_clickhouse"])
    write_row(client, "ocr_page_needs", dict(collection_dataset="dataset", hash=h, source_kind="original",
              page_count=len(pages), ocr_pages=list(range(1, len(pages) + 1)), rule_version=OCR_PAGE_RULE_VERSION))
    detect(client, h, pages)


def detect(client, h, pages):
    from tasks.P3_parse_files.ocr_detection import OCR_DETECTION_VERSION
    insert(client, "ocr_detection", [["dataset", h, "original", page, OCR_DETECTION_VERSION, 1, boxes, "Latin", language,
                                      "Latin", 0] for page, (language, boxes) in enumerate(pages, 1)],
           ["collection_dataset", "hash", "source_kind", "page_id", "detector_version", "has_text", "box_count", "script",
            "language", "model", "run_time_ms"])


def rows_of(pages):
    from tasks.P3_parse_files.ocr_detection import OCR_DETECTION_VERSION
    return [dict(page_id=page, has_text=1, script="Latin", language=language, detector_version=OCR_DETECTION_VERSION,
                 model="Latin", boxes=boxes) for page, (language, boxes) in enumerate(pages, 1)]


def applied(client, h, pages, policy=3):
    """Store an applied plan of the current decision. Policy 2 drops the decision, as an earlier plan."""
    plan = make_plan("dataset", h, "rev", "original", rows_of(pages), INSTALLED, 1)
    if policy == 2:
        plan.pop("document_decision")
        plan.update(policy_version=2, capability_digest=automatic_ocr.capability_digest(INSTALLED, 2))
        plan = automatic_ocr.seal_plan(plan)
    automatic.write_plan(client, plan, "applied", presence=1)
    return plan


def label(client, h, *labels):
    insert(client, "text_content", [["dataset", h, value, 1, "text", 4, 1] for value in labels],
           ["collection_dataset", "file_hash", "extracted_by", "page_id", "text", "text_bytes", "version"])


def result(client, h, *languages, kind="original"):
    for value in languages:
        write_row(client, "pdf_ocr_results", dict(collection_dataset="dataset", pdf_hash=h, engine="tesseract",
            languages=value, source_kind=kind, form="overlay", blob_key="k", blob_hash="", page_count=1, size_bytes=1,
            run_time_ms=0, part_count=1, text_complete=1))


def count(client, revision="r1"):
    ctx = selectors.ScopeContext("dataset", "dataset", "c", revision)
    wanted = dict(admin.target(), input=admin.input_revision(client, "dataset"))
    return selectors.select_ocr(client, ctx, wanted)


def reasons(client, generation_id):
    return {h: (kind, sorted(found), state) for h, kind, found, state in client.query(
        "SELECT hash, source_kind, reasons, state FROM automatic_ocr_selection FINAL WHERE generation_id = {g:String}",
        parameters={"g": generation_id}).result_rows}


ENGLISH = [("en", 40), ("en", 30)]


def test_duplicates_of_accepted_policy_2_plans_are_counted(collection):
    with clickhouse.get_collection_client(collection) as client:
        pdf(client, "dup", ENGLISH)
        applied(client, "dup", ENGLISH, policy=2)
        label(client, "dup", "pdfocr_tesseract_eng", "pdfocr_tesseract_Latin")
        pdf(client, "clean", ENGLISH)
        applied(client, "clean", ENGLISH, policy=2)
        label(client, "clean", "pdfocr_tesseract_eng")
        selection = count(client)
        assert selection.count == 1 and selection.detail["selection_reasons"] == {"duplicate_labels": 1}
        assert reasons(client, selection.detail["generation_id"]) == {
            "dup": ("original", ["duplicate_labels"], "pending")}


def test_label_and_result_shapes_and_an_empty_result_are_counted_apart(collection):
    with clickhouse.get_collection_client(collection) as client:
        for h, results, labels in (("one-label", ["eng", "Latin"], ["eng"]), ("no-label", ["eng", "Latin", "spa"], []),
                                   ("two-labels", ["Cyrillic", "Latin", "eng"], ["Latin", "eng"]),
                                   ("empty", ["eng"], [])):
            pdf(client, h, ENGLISH)
            applied(client, h, ENGLISH)
            result(client, h, *results)
            label(client, h, *[f"pdfocr_tesseract_{value}" for value in labels]) if labels else None
        selection = count(client)
        found = reasons(client, selection.detail["generation_id"])
        assert found == {"one-label": ("original", ["duplicate_results"], "pending"),
                         "no-label": ("original", ["duplicate_results"], "pending"),
                         "two-labels": ("original", ["duplicate_labels", "duplicate_results"], "pending")}
        assert selection.count == 3


def test_two_reasons_of_one_source_give_one_row(collection):
    with clickhouse.get_collection_client(collection) as client:
        pdf(client, "both", ENGLISH)
        label(client, "both", "pdfocr_tesseract_eng", "pdfocr_tesseract_spa")
        selection = count(client)
        assert reasons(client, selection.detail["generation_id"]) == {
            "both": ("original", ["duplicate_labels", "no_accepted_plan"], "pending")}


def test_a_building_generation_is_never_read_and_a_new_count_builds_another(collection):
    with clickhouse.get_collection_client(collection) as client:
        pdf(client, "new", ENGLISH)
        wanted = dict(admin.target(), input=admin.input_revision(client, "dataset"))
        stale = "crashed-generation"
        admin.write_generation(client, "dataset", stale, "base", admin.target_digest(wanted),
                               wanted["input"] + "|r1", "building", 0, datetime.now(timezone.utc))
        selection = count(client)
        assert selection.detail["generation_id"] != stale and selection.count == 1
        assert count(client).detail["generation_id"] == selection.detail["generation_id"]
        assert "built" not in count(client).detail and "selection_rows" not in count(client).detail


def test_a_changed_target_or_input_builds_a_new_generation(collection):
    with clickhouse.get_collection_client(collection) as client:
        pdf(client, "new", ENGLISH)
        first = count(client).detail["generation_id"]
        assert count(client).detail["generation_id"] == first
        assert count(client, "r2").detail["generation_id"] != first
        INSTALLED["tesseract"].append("fra")
        try:
            assert count(client).detail["generation_id"] != first
        finally:
            INSTALLED["tesseract"].remove("fra")


def test_a_weight_change_of_a_policy_3_plan_is_selected_after_settlement(collection):
    with clickhouse.get_collection_client(collection) as client:
        pages = [("de", 50), ("en", 40)]
        pdf(client, "weights", pages)
        applied(client, "weights", pages)
        first = count(client)
        assert first.count == 0
        settled, message = admin.settle_generation(client, "dataset", first.detail["generation_id"])
        assert settled, message
        time.sleep(0.01)
        detect(client, "weights", [("de", 30), ("en", 60)])
        second = count(client)
        assert second.detail["generation_id"] != first.detail["generation_id"]
        assert reasons(client, second.detail["generation_id"]) == {
            "weights": ("original", ["decision_changed"], "pending")}


def test_a_policy_2_plan_with_other_passes_has_a_changed_decision(collection):
    with clickhouse.get_collection_client(collection) as client:
        pages = [("en", 50), ("es", 2)]
        pdf(client, "pages", pages)
        plan = applied(client, "pages", pages, policy=2)
        assert {item["languages"] for page in plan["pages"] for item in page["passes"]} == {"eng"}
        plan["pages"][1]["passes"] = [dict(engine="tesseract", languages="spa", pass_id="x")]
        automatic.write_plan(client, automatic_ocr.seal_plan(plan), "applied", presence=1)
        assert reasons(client, count(client).detail["generation_id"]) == {
            "pages": ("original", ["decision_changed"], "pending")}


def test_the_settlement_repairs_a_row_whose_plan_was_applied_before_the_row_update(collection):
    with clickhouse.get_collection_client(collection) as client:
        pdf(client, "late", ENGLISH)
        selection = count(client)
        generation = selection.detail["generation_id"]
        plan = applied(client, "late", ENGLISH)
        insert(client, "processing_output_receipts", [["dataset", "late", "automatic_ocr", plan["plan_digest"],
               f"op/ocr/base/original/{generation}", "planned", "op", 1]],
               ["collection_dataset", "file_hash", "output_kind", "output_identity", "fingerprint", "stage", "op_id",
                "receipt_version"])
        assert reasons(client, generation)["late"][2] == "pending"
        settled, message = admin.settle_generation(client, "dataset", generation)
        assert settled, message
        assert reasons(client, generation)["late"][2] == "applied"
        assert message.startswith("0 files wait for automatic OCR")


def test_the_settlement_names_the_files_that_wait_for_a_pattern_scan_retry(collection):
    with clickhouse.get_collection_client(collection) as client:
        pdf(client, "large", ENGLISH)
        pdf(client, "other", ENGLISH)
        generation = count(client).detail["generation_id"]
        insert(client, "processing_errors", [["dataset", "large", "P4_ScanRegexEntities", "too large", "e-1", 1]],
               ["collection_dataset", "hash", "task_name", "error_logs", "error_identity", "write_version"])
        settled, message = admin.settle_generation(client, "dataset", generation)
        assert not settled
        assert message.startswith("1 files wait for automatic OCR. 1 files have published OCR text that waits "
                                  "for the failed files step"), message


def test_the_settlement_fails_while_a_file_has_two_entries(collection):
    with clickhouse.get_collection_client(collection) as client:
        pdf(client, "dup", ENGLISH)
        applied(client, "dup", ENGLISH)
        result(client, "dup", "eng", "Latin")
        generation = count(client).detail["generation_id"]
        admin.set_selection_state(client, "dataset", generation, "dup", "original", "applied")
        settled, message = admin.settle_generation(client, "dataset", generation)
        assert not settled and "1 files have more than one OCR entry" in message and "dup" in message
        admin.set_selection_state(client, "dataset", generation, "dup", "original", "terminal")
        settled, message = admin.settle_generation(client, "dataset", generation)
        assert settled and "1 files with a terminal error keep their earlier entries" in message


def test_a_deleted_file_is_dropped_at_execution(collection):
    from tasks.P_admin.automatic_ocr import AutomaticOcrScope
    with clickhouse.get_collection_client(collection) as client:
        pdf(client, "gone", ENGLISH)
        generation = count(client).detail["generation_id"]
        insert(client, "vfs_files", [["dataset", "", "/gone.pdf", "gone", 1]],
               ["collection_dataset", "container_hash", "path", "hash", "is_deleted"])
    selection = {"generation_id": generation, "mode": "base", "origin_mode": ""}
    scope = AutomaticOcrScope(collection, "dataset", "op", hashes=["gone"], selection=selection, contract=2)
    assert admin.run_automatic_ocr_files(scope) == {}
    with clickhouse.get_collection_client(collection) as client:
        assert reasons(client, generation)["gone"][2] == "dropped"


def test_a_hash_under_two_source_kinds_is_shown_and_writes_no_generation(collection):
    with clickhouse.get_collection_client(collection) as client:
        pdf(client, "both-kinds", ENGLISH)
        result(client, "both-kinds", "eng")
        write_row(client, "pdf_ocr_parts", dict(collection_dataset="dataset", hash="both-kinds", source_kind="original",
            engine="tesseract", languages="eng", segmentation=1, part_index=1, first_page=1, last_page=2, blob_key="k",
            size_bytes=1, page_numbers=[1], page_texts=["a"], borrows_source=0, text_layer=2))
        write_row(client, "pdf_ocr_parts", dict(collection_dataset="dataset", hash="both-kinds", source_kind="preview",
            engine="tesseract", languages="eng", segmentation=1, part_index=1, first_page=1, last_page=1, blob_key="k",
            size_bytes=1, page_numbers=[1], page_texts=["a"], borrows_source=0, text_layer=2))
        # The step counts nothing and shows the message. Two checks write no generation row.
        for _ in range(2):
            selection = count(client)
            assert selection.count == 0 and selection.automatic == 0
            assert "File both-kinds has OCR output of the original file and of its preview in pdf_ocr_parts" in \
                selection.detail["check_error"]
        assert client.query("SELECT count() FROM automatic_ocr_selection_generations").result_rows == [(0,)]
