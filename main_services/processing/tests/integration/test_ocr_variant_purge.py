"""The purge of a removed OCR pair and the sweep of its objects, with real ClickHouse and Garage.

Each test checks that the rows of the retired generation are gone and that every object a
current row names still exists.
"""

import io
import json
import uuid

import pytest

from database import clickhouse, manticore
from database.clickhouse import insert_durable
from tasks.P3_parse_files import table_generations
from tasks.P_admin import ocr_languages as purge

pytestmark = pytest.mark.integration

CD = "p110_purge_dataset"
REMOVED = ["tesseract", "deu"]
KEPT = ["tesseract", "eng"]
PART_COLUMNS = ["collection_dataset", "hash", "source_kind", "engine", "languages", "segmentation",
                "part_index", "first_page", "last_page", "blob_key", "size_bytes", "page_numbers",
                "page_texts", "borrows_source"]
RESULT_COLUMNS = ["collection_dataset", "pdf_hash", "engine", "languages", "blob_key", "blob_hash",
                  "page_count", "size_bytes", "source_kind", "form", "part_count", "text_complete"]


@pytest.fixture
def collection(monkeypatch):
    name = "p110_purge_" + uuid.uuid4().hex[:12] + "a"
    clickhouse.migrate_collection(name)
    monkeypatch.setattr(table_generations, "send_command", table_generations.apply_table_generation_command)
    monkeypatch.setattr(manticore, "list_shard_tables", lambda _name: [])
    try:
        yield name
    finally:
        client = clickhouse._client("default")
        client.command(f"DROP DATABASE {clickhouse.collection_db_name(name)}")
        client.close()


@pytest.fixture
def bucket(collection):
    from database.s3 import collection_bucket, get_s3_client
    storage, name = get_s3_client(), collection_bucket(collection)
    storage.make_bucket(name)
    try:
        yield name
    finally:
        for item in storage.list_objects(name, recursive=True):
            storage.remove_object(name, item.object_name)
        storage.remove_bucket(name)


def put(bucket, key):
    from database.s3 import get_s3_client
    get_s3_client().put_object(bucket, key, io.BytesIO(b"%PDF-1.4 test"), 13, content_type="application/pdf")


def exists(bucket, key):
    from database.s3 import get_s3_client
    try:
        get_s3_client().stat_object(bucket, key)
    except Exception as exc:
        if getattr(exc, "code", "") == "NoSuchKey":
            return False
        raise
    return True


def seed(client, bucket, pair, parts, result_key="", h="doc"):
    """Store a published pair: one part row for each `(part_index, key)`, its objects and its result row."""
    engine, languages = pair
    rows = [[CD, h, "original", engine, languages, 1, index, index, index, key, 13, [index], [f"page {index}"], 0]
            for index, key in parts]
    insert_durable(client, "pdf_ocr_parts", rows, column_names=PART_COLUMNS)
    insert_durable(client, "pdf_ocr_results", [[CD, h, engine, languages, result_key, "", len(parts), 13 * len(parts),
                                                "original", "overlay", len(parts), 1]], column_names=RESULT_COLUMNS)
    for key in {key for _, key in parts} | ({result_key} if result_key else set()):
        put(bucket, key)


def params(collection):
    return purge.PurgeVariantsParams(collection, CD, ["pdfocr_tesseract_deu"], [list(REMOVED)])


def removed_rows(client):
    return [client.query(f"SELECT count() FROM {table} WHERE engine = 'tesseract' AND languages = 'deu'").result_rows[0][0]
            for table in ("pdf_ocr_parts", "pdf_ocr_results")]


def assert_current_downloads_open(client, bucket):
    from tasks.P3_parse_files.pdf_parts import stored_path
    keys = {key for key, in client.query("SELECT blob_key FROM pdf_ocr_parts FINAL WHERE is_deleted = 0 AND blob_key != ''").result_rows}
    keys |= {key for key, in client.query("SELECT blob_key FROM pdf_ocr_results FINAL WHERE is_deleted = 0 AND blob_key != ''").result_rows}
    keys |= {stored_path(path)[1] for path, in client.query("SELECT s3_path FROM pdf_parts FINAL").result_rows}
    assert keys
    assert [key for key in sorted(keys) if not exists(bucket, key)] == []


def test_multipart_variant_is_removed_and_the_kept_variant_opens(collection, bucket):
    removed = [(index, f"derived/ocr-pdf/{CD}/doc/tesseract+deu/s1/{index}-{index}.pdf") for index in (1, 2, 3)]
    with clickhouse.get_collection_client(collection) as client:
        seed(client, bucket, REMOVED, removed)
        seed(client, bucket, KEPT, [(1, f"derived/ocr-pdf/{CD}/doc/tesseract+eng.pdf")],
             result_key=f"derived/ocr-pdf/{CD}/doc/tesseract+eng.pdf")
    purge.purge_dropped_ocr_variants(params(collection))
    with clickhouse.get_collection_client(collection) as client:
        # One tombstone for each part row, with the time of the result tombstone.
        times = client.query(
            "SELECT DISTINCT toUnixTimestamp64Micro(updated_at), 'parts' FROM pdf_ocr_parts "
            "WHERE languages = 'deu' AND is_deleted = 1 UNION ALL "
            "SELECT DISTINCT toUnixTimestamp64Micro(updated_at), 'result' FROM pdf_ocr_results "
            "WHERE languages = 'deu' AND is_deleted = 1").result_rows
        assert len(times) == 2 and times[0][0] == times[1][0]
        assert client.query("SELECT count() FROM pdf_ocr_parts WHERE languages = 'deu' AND is_deleted = 1").result_rows[0][0] == 3
    assert purge.delete_orphaned_derived_pdfs(params(collection)) == 3
    with clickhouse.get_collection_client(collection) as client:
        assert removed_rows(client) == [0, 0]
        assert_current_downloads_open(client, bucket)
    assert not any(exists(bucket, key) for _, key in removed)


def test_a_key_shared_with_a_kept_variant_stays(collection, bucket):
    source = f"derived/automatic-ocr-source/{CD}/doc/revision/1-1.pdf"
    shared = f"derived/ocr-pdf/{CD}/doc/shared/2-2.pdf"
    own = f"derived/ocr-pdf/{CD}/doc/tesseract+deu/s1/3-3.pdf"
    with clickhouse.get_collection_client(collection) as client:
        seed(client, bucket, REMOVED, [(1, source), (2, shared), (3, own)])
        seed(client, bucket, KEPT, [(1, source), (2, shared)])
    purge.purge_dropped_ocr_variants(params(collection))
    assert purge.delete_orphaned_derived_pdfs(params(collection)) == 1
    with clickhouse.get_collection_client(collection) as client:
        assert removed_rows(client) == [0, 0]
        assert_current_downloads_open(client, bucket)
    assert exists(bucket, source) and exists(bucket, shared) and not exists(bucket, own)


def test_a_claim_and_a_reintroduced_pair_after_the_selection_keep_their_objects(collection, bucket, monkeypatch):
    reintroduced = f"derived/ocr-pdf/{CD}/doc/tesseract+deu/s1/1-1.pdf"
    claimed = f"derived/ocr-pdf/{CD}/doc/tesseract+deu/s1/2-2.pdf"
    orphan = f"derived/ocr-pdf/{CD}/doc/tesseract+deu/s1/3-3.pdf"
    with clickhouse.get_collection_client(collection) as client:
        seed(client, bucket, REMOVED, [(1, reintroduced), (2, claimed), (3, orphan)])
        seed(client, bucket, KEPT, [(1, f"derived/ocr-pdf/{CD}/doc/tesseract+eng.pdf")])
    purge.purge_dropped_ocr_variants(params(collection))
    command = table_generations.apply_table_generation_command

    def after_selection(sent):
        # A new publication of the removed pair and a new plan claim arrive after the sweep
        # selected the retired generation and before the coordinator checks the keys.
        with clickhouse.get_collection_client(collection) as client:
            seed(client, bucket, REMOVED, [(1, reintroduced)])
            plan = dict(dataset=CD, file_hash="doc", plan_digest="claimed-plan", source_parts=[],
                        reconciliation=dict(candidates={"earlier": dict(artifacts=[[bucket, claimed, 2, 2, 13, "present", 2]])}))
            insert_durable(client, "automatic_ocr_plans", [[CD, "doc", "claimed-plan", "revision", "capabilities", 1, 3,
                                                            json.dumps(plan), "planned", "", 0, 1]],
                           column_names=["collection_dataset", "hash", "plan_digest", "source_revision", "capability_digest",
                                         "policy_version", "expected_pages", "plan_json", "state", "reason",
                                         "has_ocr_output", "revision"])
            insert_durable(client, "processing_output_receipts", [[CD, "doc", "automatic_ocr", "claimed-plan", "op",
                                                                   "planned", "op", 1]],
                           column_names=["collection_dataset", "file_hash", "output_kind", "output_identity",
                                         "fingerprint", "stage", "op_id", "receipt_version"])
        return command(sent)
    monkeypatch.setattr(table_generations, "send_command", after_selection)
    assert purge.delete_orphaned_derived_pdfs(params(collection)) == 1
    with clickhouse.get_collection_client(collection) as client:
        # Only the new publication remains of the removed pair.
        assert removed_rows(client) == [1, 1]
        live = client.query("SELECT blob_key FROM pdf_ocr_parts FINAL WHERE languages = 'deu' AND is_deleted = 0").result_rows
        assert live == [(reintroduced,)]
        assert_current_downloads_open(client, bucket)
    assert exists(bucket, reintroduced) and exists(bucket, claimed) and not exists(bucket, orphan)


def test_a_crash_after_the_object_removal_converges(collection, bucket, monkeypatch):
    removed = [(index, f"derived/ocr-pdf/{CD}/doc/tesseract+deu/s1/{index}-{index}.pdf") for index in (1, 2)]
    with clickhouse.get_collection_client(collection) as client:
        seed(client, bucket, REMOVED, removed)
        seed(client, bucket, KEPT, [(1, f"derived/ocr-pdf/{CD}/doc/tesseract+eng.pdf")])
    purge.purge_dropped_ocr_variants(params(collection))
    command = table_generations.apply_table_generation_command

    def crash(sent):
        command(sent)
        raise RuntimeError("worker stopped after the object removal")
    monkeypatch.setattr(table_generations, "send_command", crash)
    with pytest.raises(RuntimeError):
        purge.delete_orphaned_derived_pdfs(params(collection))
    assert not any(exists(bucket, key) for _, key in removed)
    with clickhouse.get_collection_client(collection) as client:
        assert removed_rows(client) == [4, 2]
    monkeypatch.setattr(table_generations, "send_command", command)
    assert purge.delete_orphaned_derived_pdfs(params(collection)) == 2
    with clickhouse.get_collection_client(collection) as client:
        assert removed_rows(client) == [0, 0]
        assert_current_downloads_open(client, bucket)


def test_a_purge_without_part_tombstones_is_completed_by_the_sweep(collection, bucket):
    own = f"derived/ocr-pdf/{CD}/doc/tesseract+deu.pdf"
    with clickhouse.get_collection_client(collection) as client:
        seed(client, bucket, REMOVED, [(1, own)], result_key=own)
        seed(client, bucket, KEPT, [(1, f"derived/ocr-pdf/{CD}/doc/tesseract+eng.pdf")])
        # An earlier purge wrote the result tombstone only.
        client.command("INSERT INTO pdf_ocr_results SELECT * REPLACE (1 AS is_deleted, now64(9) AS updated_at) "
                       "FROM pdf_ocr_results FINAL WHERE languages = 'deu'")
    assert purge.delete_orphaned_derived_pdfs(params(collection)) == 1
    with clickhouse.get_collection_client(collection) as client:
        assert removed_rows(client) == [0, 0]
        assert_current_downloads_open(client, bucket)
    assert not exists(bucket, own)
