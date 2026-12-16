"""Repair of searchable PDF parts, and earlier text of pages without usable detection, with real collection storage.

The OCR clients are substituted and count every request (see `test_ocr_reconciliation`).
"""

import pytest

from database import clickhouse
from tasks.P3_parse_files import automatic_ocr as automatic, ocr_detection
from tasks.text_sources import pdf_ocr_extracted_by
from .test_ocr_reconciliation import (GERMAN, Services, bucket, pdf_scope, published_plan, seed_pdf,  # noqa: F401
                                      text_rows)
from .test_table_publication_receipts import collection  # noqa: F401 -- pytest fixture
from .text_layer_pdfs import layer1_pdf, layer2_pdf

pytestmark = pytest.mark.integration

ENGLISH = "The quick brown fox jumps over the lazy dog"
#: The text of the Russian test page: Cyrillic words and one Latin word.
RUSSIAN = ["Привет мир", "hello"]


def _parts(client):
    return client.query("SELECT languages, page_numbers, waived_pages, text_layer, blob_key FROM pdf_ocr_parts FINAL "
                        "WHERE hash = 'pdf' AND is_deleted = 0 ORDER BY languages").result_rows


def test_a_page_that_does_not_render_keeps_its_earlier_text(collection, bucket, tmp_path, monkeypatch):
    services = Services(monkeypatch, {1: "en", 2: "en"}, searchable=True)
    rendered = ocr_detection.render_page

    def render(path, page):
        if page == 2:
            raise ocr_detection.NotDetectable("OCR detection render failed for page 2", [2])
        return rendered(path, page)
    monkeypatch.setattr(ocr_detection, "render_page", render)
    with clickhouse.get_collection_client(collection) as client:
        seed_pdf(client, bucket, [ENGLISH, GERMAN], languages="deu")
    scope, file = pdf_scope(collection, tmp_path)
    automatic.execute_file(scope, file)
    # Page 1 gets new OCR of the voted pass. Page 2 keeps its earlier German text in that pass.
    assert services.pdf_ocr == [("tesseract", "eng", [1])]
    with clickhouse.get_collection_client(collection) as client:
        rows = text_rows(client, "pdf")
        assert [source for source, _, _ in rows] == [pdf_ocr_extracted_by("tesseract", "eng")]
        assert "Recognized eng page 1" in rows[0][2] and GERMAN in rows[0][2]
        plan = published_plan(client, "pdf")
        retained = plan["pages"][1]["retained"][0]
        assert retained["languages"] == "eng" and retained["retained"]["languages"] == "deu"
        assert plan["pages"][1]["recovery"] == dict(action="reuse_text", reason="retained_render_failed")
        # The earlier artifact is valid, so the part keeps a searchable page 2 and waives nothing.
        assert [(languages, list(pages), list(waived)) for languages, pages, waived, _, _ in _parts(client)] == [
            ("eng", [1, 2], [])]
        assert client.query("SELECT count() FROM ocr_detection WHERE hash = 'pdf' AND page_id = 1").result_rows[0][0] == 1


def test_a_page_that_does_not_render_without_earlier_text_fails_and_keeps_the_output(
        collection, bucket, tmp_path, monkeypatch):
    from temporalio.exceptions import ApplicationError
    Services(monkeypatch, {1: "en", 2: "en"}, searchable=True)
    def render(path, page):
        if page == 2:
            raise ocr_detection.NotDetectable("OCR detection render failed for page 2", [2])
        return f"image-{page}".encode()
    monkeypatch.setattr(ocr_detection, "render_page", render)
    with clickhouse.get_collection_client(collection) as client:
        seed_pdf(client, bucket, [ENGLISH], languages="eng")
        before = text_rows(client, "pdf")
    scope, file = pdf_scope(collection, tmp_path)
    with pytest.raises(ApplicationError) as raised:
        automatic.execute_file(scope, file)
    assert raised.value.type == "OcrRecoveryUnresolved" and "render_failed" in str(raised.value)
    with clickhouse.get_collection_client(collection) as client:
        assert text_rows(client, "pdf") == before


def test_an_undecodable_page_without_a_valid_layer_is_waived(collection, bucket, tmp_path, monkeypatch):
    from database.s3 import get_s3_client
    services = Services(monkeypatch, {1: "en", 2: "en"}, searchable=True)
    detect = services.detect
    monkeypatch.setattr(ocr_detection, "detect_text", lambda data: None if data.endswith(b"-2") else detect(data))
    with clickhouse.get_collection_client(collection) as client:
        key = seed_pdf(client, bucket, [ENGLISH, GERMAN], languages="deu")
    get_s3_client().remove_object(bucket, key)
    scope, file = pdf_scope(collection, tmp_path)
    automatic.execute_file(scope, file)
    assert services.pdf_ocr == [("tesseract", "eng", [1])]
    with clickhouse.get_collection_client(collection) as client:
        plan = published_plan(client, "pdf")
        assert plan["pages"][1]["recovery"]["reason"] == "retained_undecodable"
        assert "waived_searchable_page" in plan["pages"][1]["retained"][0]["work"]
        assert [(languages, list(pages), list(waived)) for languages, pages, waived, _, _ in _parts(client)] == [
            ("eng", [1, 2], [2])]
        assert GERMAN in text_rows(client, "pdf")[0][2]
    again = automatic.execute_file(scope, file)
    assert services.pdf_ocr == [("tesseract", "eng", [1])] and again


def test_a_marked_part_gets_new_ocr_and_its_mark_is_repaired(collection, bucket, tmp_path, monkeypatch):
    from tasks.ocr_repair_marks import open_marks, write_marks
    services = Services(monkeypatch, {1: "en", 2: "en"}, searchable=True)
    with clickhouse.get_collection_client(collection) as client:
        seed_pdf(client, bucket, [ENGLISH, ENGLISH], languages="eng")
        part = client.query("SELECT blob_key, size_bytes, toUInt64(toUnixTimestamp64Micro(updated_at)) FROM pdf_ocr_parts "
                            "FINAL WHERE hash = 'pdf'").result_rows[0]
        write_marks(client, [dict(collection_dataset="dataset", hash="pdf", source_kind="original", engine="tesseract",
                                  languages="eng", segmentation=1, part_index=1, blob_key=part[0], size_bytes=part[1],
                                  publication_epoch=part[2], reason="text_layer_defective")])
    scope, file = pdf_scope(collection, tmp_path)
    automatic.execute_file(scope, file)
    assert services.pdf_ocr == [("tesseract", "eng", [1, 2])]
    with clickhouse.get_collection_client(collection) as client:
        plan = published_plan(client, "pdf")
        assert plan["repair"]["failed_publication_epoch"] == part[2]
        assert open_marks(client, "dataset", ["pdf"]) == []
        states = client.query("SELECT state FROM ocr_repair_marks FINAL WHERE hash = 'pdf'").result_rows
        assert states == [("repaired",)]
        assert [(languages, layer) for languages, _, _, layer, _ in _parts(client)] == [("eng", 2)]


def test_the_pdf_text_scan_marks_defective_parts_and_settles(collection, bucket, tmp_path, monkeypatch):
    """A layer 1 part with black squares is marked. The layer 2 control is promoted. A tombstone is marked."""
    from database.s3 import get_s3_client
    from tasks.P3_parse_files.pdf_parts import write_row
    from tasks.P_admin.updates import pdf_text_layer
    pdfs = {"layer1.pdf": layer1_pdf(RUSSIAN), "layer2.pdf": layer2_pdf(RUSSIAN)}
    for name, data in pdfs.items():
        (tmp_path / name).write_bytes(data)
    target = {"image_pairs": [], "pdf_pairs": ["tesseract|rus"]}
    storage = get_s3_client()
    with clickhouse.get_collection_client(collection) as client:
        for h, name, texts in (("defective", "layer1.pdf", ["Привет мир"]), ("control", "layer2.pdf", ["Привет"]),
                               ("western", "layer1.pdf", ["hello"]), ("tomb", "layer1.pdf", ["Привет"])):
            client.insert("vfs_files", [["dataset", "", f"/{h}.pdf", h]],
                          column_names=["collection_dataset", "container_hash", "path", "hash"])
            key = f"derived/ocr-pdf/dataset/{h}/tesseract+rus.pdf"
            storage.fput_object(bucket, key, str(tmp_path / name), content_type="application/pdf")
            write_row(client, "pdf_ocr_parts", dict(collection_dataset="dataset", hash=h, source_kind="original",
                engine="tesseract", languages="rus", segmentation=1, part_index=1, first_page=1, last_page=1,
                blob_key=key, size_bytes=len(pdfs[name]), page_numbers=[1], page_texts=texts,
                borrows_source=0, text_layer=1, is_deleted=int(h == "tomb")))
        # An earlier version of the step left a tombstone (`text_layer = 0`).
        client.command("INSERT INTO pdf_ocr_parts SELECT * REPLACE (1 AS is_deleted, 0 AS text_layer, "
                       "now64(6) AS updated_at) FROM pdf_ocr_parts WHERE hash = 'tomb'")
        before = pdf_text_layer.unmarked_parts(client, "dataset", target)
        assert before == {"old_parts": 3, "unmarked_tombstones": 1}
        reads = []

        def read(key):
            reads.append(key)
            return pdf_text_layer.read_layer(bucket, key)
        counts = pdf_text_layer.scan_parts(client, collection, "dataset", target, read=read)
        assert counts["marked_parts"] == 1 and counts["kept_parts"] == 2 and counts["marked_tombstones"] == 1
        assert sorted(key.split("/")[3] for key in reads) == ["control", "defective"]
        marks = client.query("SELECT hash, reason, state FROM ocr_repair_marks FINAL ORDER BY hash").result_rows
        assert marks == [("defective", "text_layer_defective", "open"), ("tomb", "text_layer_defective", "open")]
        assert pdf_text_layer.unmarked_parts(client, "dataset", target) == {"old_parts": 0, "unmarked_tombstones": 0}
        # The marked part stays live with its old layer, so its download stays available.
        assert client.query("SELECT text_layer FROM pdf_ocr_parts FINAL WHERE hash = 'defective' AND is_deleted = 0"
                            ).result_rows == [(1,)]
        # A second scan reads nothing and writes no mark.
        assert pdf_text_layer.scan_parts(client, collection, "dataset", target, read=read)["files"] == 0
        assert len(reads) == 2
        from tasks.P_admin import automatic_ocr as admin
        assert admin.repair_revision(client, "dataset")
        reader = admin._Reader(client)
        assert admin.repair_rows(reader, "dataset") == []  # no row: the files are no OCR sources here


def test_the_repair_revision_reads_the_newest_row_of_each_mark(collection):
    from tasks.ocr_repair_marks import REPAIRED, write_marks
    from tasks.P_admin import automatic_ocr as admin
    first, second = (dict(collection_dataset="dataset", hash=h, source_kind="original", engine="tesseract",
                          languages="eng", segmentation=1, part_index=1, blob_key=f"derived/{h}.pdf", size_bytes=1,
                          publication_epoch=1, reason="object_missing") for h in ("first", "second"))
    with clickhouse.get_collection_client(collection) as client:
        write_marks(client, [first])
        older = admin.repair_revision(client, "dataset")
        write_marks(client, [second])
        newer = admin.repair_revision(client, "dataset")
        assert older and newer > older
        # The newest open mark is repaired: the value is the revision of the mark that stays open.
        write_marks(client, [second], state=REPAIRED)
        assert admin.repair_revision(client, "dataset") == older
        # A merge leaves the value unchanged.
        client.command("OPTIMIZE TABLE ocr_repair_marks FINAL")
        assert admin.repair_revision(client, "dataset") == older
        write_marks(client, [first], state=REPAIRED)
        assert admin.repair_revision(client, "dataset") == ""
