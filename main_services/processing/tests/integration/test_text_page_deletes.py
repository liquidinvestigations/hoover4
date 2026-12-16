"""Verify the deletes of obsolete text pages against ClickHouse."""

import time
from uuid import uuid4

import clickhouse_connect
import pytest

from database import clickhouse as db
from tasks.P3_parse_files import parse_common
from tasks.P3_parse_files.batch_runner import run_batch
from tasks.P3_parse_files.insert_batch import parser_insert_batch

pytestmark = pytest.mark.integration

COLUMNS = ["collection_dataset", "file_hash", "extracted_by", "page_id", "text", "text_bytes", "version"]


@pytest.fixture
def storage():
    collection = "textdeletes" + uuid4().hex[:8]
    database = db.COLLECTION_DB_PREFIX + collection
    admin = clickhouse_connect.get_client(host=db.CLICKHOUSE_HOST, username=db.CLICKHOUSE_USER,
        password=db.CLICKHOUSE_PASS, settings=db.CLIENT_SETTINGS)
    db._cluster().migrate(database, db.COLLECTION_MIGRATIONS_PATH, cluster_name=None,
                          create_db_if_no_exists=True, multi_statement=True)
    client = clickhouse_connect.get_client(host=db.CLICKHOUSE_HOST, username=db.CLICKHOUSE_USER,
        password=db.CLICKHOUSE_PASS, database=database, settings=db.CLIENT_SETTINGS)
    try:
        yield collection, client
    finally:
        db.reset_client_pool_for_tests()
        admin.command(f"DROP DATABASE IF EXISTS `{database}`")
        client.close()
        admin.close()


def store(client, file_hash, page_id, text, version):
    client.insert("text_content", [["dataset", file_hash, "raw_text", page_id, text, len(text), version]],
                  column_names=COLUMNS, settings={"async_insert": 1, "wait_for_async_insert": 1})


def pages(client, file_hash):
    return client.query("SELECT page_id, text FROM text_content FINAL WHERE file_hash = {fh:String} "
                        "ORDER BY page_id", parameters={"fh": file_hash}).result_rows


def replace(collection, files, *, refused=()):
    """Replace page 1 of each file in one activity buffer, and return the file results."""
    def step(file_hash):
        if file_hash in refused:
            parse_common.insert_text_pages(collection, "dataset", file_hash, "raw_text", [(1, "refused")])
        else:
            parse_common.insert_text_pages(collection, "dataset", file_hash, "raw_text", [(1, f"new {file_hash}")])
    return [row.status for row in run_batch("text", list(files), key=str, size=lambda _: 1, step=step,
                                            task_name="parse", budget=lambda _: 900).results]


def test_files_of_one_flush_share_one_delete_and_a_refused_file_keeps_its_pages(storage, monkeypatch):
    collection, client = storage
    for name in "abc":
        store(client, name, 1, f"old {name}", 1)
        store(client, name, 2, f"obsolete {name}", 1)
    original = db.insert_arrow_durable

    def refuse(target, table, rows, **kwargs):
        if "refused" in rows.column("text").to_pylist():
            raise RuntimeError("Refused text row")
        return original(target, table, rows, **kwargs)

    statements = []
    original_delete = parse_common.delete_page_keys
    monkeypatch.setattr(db, "insert_arrow_durable", refuse)
    monkeypatch.setattr(parse_common, "delete_page_keys",
                        lambda c, cd, keys: (statements.append(sorted(keys)), original_delete(c, cd, keys)))
    assert replace(collection, "abc", refused={"b"}) == ["ok", "failed", "ok"]
    assert statements == [[("a", "raw_text", 2, 1), ("c", "raw_text", 2, 1)]]
    assert pages(client, "a") == [(1, "new a")]
    assert pages(client, "b") == [(1, "old b"), (2, "obsolete b")]
    assert pages(client, "c") == [(1, "new c")]


def test_a_page_restored_in_a_later_flush_stays(storage):
    collection, client = storage
    store(client, "file", 1, "first", 1)
    store(client, "file", 2, "second", 1)
    with parser_insert_batch() as batch:
        batch.index = 0
        parse_common.insert_text_pages(collection, "dataset", "file", "raw_text", [(1, "first")])
        batch.flush()
        batch.index = 1
        parse_common.insert_text_pages(collection, "dataset", "file", "raw_text", [(1, "first"), (2, "restored")])
        batch.flush()
        batch.delete_pages([0, 1])
        assert not batch.errors
    assert pages(client, "file") == [(1, "first"), (2, "restored")]


def test_a_write_between_the_read_and_the_delete_stays(storage, monkeypatch):
    collection, client = storage
    store(client, "file", 1, "first", 1)
    store(client, "file", 2, "second", 1)
    original = parse_common.delete_page_keys

    def concurrent_writer(c, cd, keys):
        store(client, "file", 2, "concurrent", time.time_ns())
        original(c, cd, keys)

    monkeypatch.setattr(parse_common, "delete_page_keys", concurrent_writer)
    parse_common.insert_text_pages(collection, "dataset", "file", "raw_text", [(1, "first")])
    assert pages(client, "file") == [(1, "first"), (2, "concurrent")]


def test_a_failed_delete_fails_its_file_and_the_retry_removes_the_page(storage, monkeypatch):
    collection, client = storage
    for name in "ab":
        store(client, name, 1, f"old {name}", 1)
        store(client, name, 2, f"obsolete {name}", 1)
    original = parse_common.delete_page_keys

    def failing(c, cd, keys):
        if any(key[0] == "a" for key in keys):
            raise RuntimeError("Delete failed")
        original(c, cd, keys)

    monkeypatch.setattr(parse_common, "delete_page_keys", failing)
    assert replace(collection, "ab") == ["failed", "ok"]
    assert pages(client, "a") == [(1, "new a"), (2, "obsolete a")]
    assert pages(client, "b") == [(1, "new b")]
    monkeypatch.setattr(parse_common, "delete_page_keys", original)
    assert replace(collection, "a") == ["ok"]
    assert pages(client, "a") == [(1, "new a")]


def test_a_thousand_obsolete_pages_with_a_long_source_name_are_deleted(storage):
    collection, client = storage
    file_hash, source = "f" * 64, "ocr_tesseract_" + "x" * 31
    assert len(source) == 45
    rows = [["dataset", file_hash, source, page, f"page {page}", 6, 1] for page in range(1, 1002)]
    client.insert("text_content", rows, column_names=COLUMNS, settings={"async_insert": 1, "wait_for_async_insert": 1})
    parse_common.insert_text_pages(collection, "dataset", file_hash, source, [(1, "kept")])
    assert client.query("SELECT page_id, text FROM text_content FINAL WHERE file_hash = {fh:String}",
                        parameters={"fh": file_hash}).result_rows == [(1, "kept")]
    # The per-file fallback of a failed shared delete sends the same keys.
    other = "e" * 64
    client.insert("text_content", [["dataset", other, source, page, "x", 1, 1] for page in range(1, 1001)],
                  column_names=COLUMNS, settings={"async_insert": 1, "wait_for_async_insert": 1})
    parse_common._delete_obsolete_pages(client, "dataset", other, source, {page: 1 for page in range(1, 1001)})
    assert client.query("SELECT count() FROM text_content WHERE file_hash = {fh:String}",
                        parameters={"fh": other}).result_rows == [(0,)]
