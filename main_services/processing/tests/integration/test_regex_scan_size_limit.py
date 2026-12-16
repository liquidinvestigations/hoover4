"""A text above the regex scanner request limit, against the real scanner and a test-owned collection."""

import pytest

from database.clickhouse import get_collection_client
from database.manticore import create_shard_tables, get_manticore_client
from tasks.P3_parse_files.parse_common import insert_text_pages
from tasks.plan_utils import clean_text
from tasks.P4_extract_entities import scan_regex_entities as scan
from tasks.P4_extract_entities.params import ScanRegexEntitiesParams
from tasks.P6_index_data import activities
from tasks.P6_index_data.activities import index_text_pages
from tasks.P6_index_data.params import IndexShardParams

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

FIRST = "Привет. Write to anna.first@example.com about the bribe."
MIDDLE = "你好 \U0001F600 Write to bob.middle@example.com about the kickback."
LAST = "Ελληνικά \U00010348 Write to carl.last@example.com about the bribe."


def _rows(client, dataset, table, columns):
    return sorted(client.query(
        f"SELECT {columns} FROM {table} FINAL WHERE collection_dataset = {{ds:String}}",
        parameters={"ds": dataset}).result_rows)


def test_an_oversized_segment_fails_only_its_file_until_a_larger_limit(temp_collection, monkeypatch):
    collection = temp_collection
    dataset = f"{collection}_size"
    oversized = "Кириллица 你好 \U0001F600 " * 300
    insert_text_pages(collection, dataset, "a", "raw_text", [(1, FIRST)])
    insert_text_pages(collection, dataset, "b", "raw_text", [(1, oversized), (2, MIDDLE)])
    insert_text_pages(collection, dataset, "c", "raw_text", [(1, LAST)])
    # The scan sends the cleaned text.
    limit = len(scan.request_body([scan.encoded_text(clean_text(oversized))], True)) - 1
    assert limit > 1000 and len(oversized.encode("utf-8")) < limit + 40
    monkeypatch.setenv("REGEX_SCANNER_MAX_BODY_BYTES", str(limit))
    params = ScanRegexEntitiesParams(collection, dataset, "plan", ["a", "b", "c"])

    result = scan.scan_regex_entities_for_hashes(params)
    assert result.failed_hashes == ["b"]
    with get_collection_client(collection) as client:
        emails = _rows(client, dataset, "regex_entity_hit", "file_hash, page_id, entity_values")
        assert [(h, p, v) for h, p, v in emails if "anna.first@example.com" in v or "carl.last@example.com" in v] == [
            ("a", 1, ["anna.first@example.com"]), ("c", 1, ["carl.last@example.com"])]
        assert {h for h, _p, _v in emails} == {"a", "c"}
        assert _rows(client, dataset, "regex_scanned", "file_hash, page_id") == [("a", 1), ("c", 1)]
        assert _rows(client, dataset, "signal_scanned", "file_hash, page_id") == [("a", 1), ("c", 1)]
        assert {h for (h,) in _rows(client, dataset, "signal_hit", "file_hash")} == {"a", "c"}

    # The neighbours get their index rows. The OCR publication indexes only them.
    shard = f"{collection}_1"
    table = create_shard_tables(collection, 1)
    monkeypatch.setattr(activities, "document_metadata", lambda _params: {
        h: activities.empty_document_metadata() for h in ("a", "c")})
    from tasks.P3_parse_files import pdf_parts
    monkeypatch.setattr(pdf_parts, "live_hashes", lambda _client, _dataset, hashes: set(hashes))
    assert index_text_pages(IndexShardParams(collection, dataset, "plan", shard, ["a", "c"])) == ["a", "c"]
    with get_manticore_client() as client:
        cursor = client.cursor()
        cursor.execute(f"SELECT file_hash, page_id FROM {table} WHERE collection_dataset = %s "
                       "AND extracted_by = 'raw_text' ORDER BY file_hash ASC", (dataset,))
        assert [(h, int(p)) for h, p in cursor.fetchall()] == [("a", 1), ("c", 1)]

    # A retry after a larger limit scans only the failed file and keeps the neighbours.
    monkeypatch.setenv("REGEX_SCANNER_MAX_BODY_BYTES", str(limit + 1))
    retry = scan.scan_regex_entities_for_hashes(params)
    assert (retry.text_segments, retry.failed_hashes) == (2, [])
    with get_collection_client(collection) as client:
        assert _rows(client, dataset, "regex_scanned", "file_hash, page_id") == [
            ("a", 1), ("b", 1), ("b", 2), ("c", 1)]
        assert _rows(client, dataset, "signal_scanned", "file_hash, page_id") == [
            ("a", 1), ("b", 1), ("b", 2), ("c", 1)]
        emails = _rows(client, dataset, "regex_entity_hit", "file_hash, page_id, entity_values")
        assert ("b", 2, ["bob.middle@example.com"]) in emails


def test_a_413_from_the_scanner_fails_only_the_file_with_the_large_text(temp_collection, monkeypatch, caplog):
    """The client limit is larger than the scanner limit, as after a partial deployment."""
    collection = temp_collection
    dataset = f"{collection}_413"
    insert_text_pages(collection, dataset, "a", "raw_text", [(1, FIRST)])
    insert_text_pages(collection, dataset, "b", "raw_text", [(1, "x" * (10_485_760 + 10)), (2, MIDDLE)])
    insert_text_pages(collection, dataset, "c", "raw_text", [(1, LAST)])
    monkeypatch.setenv("REGEX_SCANNER_MAX_BODY_BYTES", str(10_485_760 + 1_000_000))
    with caplog.at_level("WARNING"):
        result = scan.scan_regex_entities_for_hashes(
            ScanRegexEntitiesParams(collection, dataset, "plan", ["a", "b", "c"]))
    assert result.failed_hashes == ["b"]
    assert "status=413" in caplog.text and "the fragment is 10485770 bytes" in caplog.text
    assert "x" * 100 not in caplog.text
    with get_collection_client(collection) as client:
        assert _rows(client, dataset, "regex_scanned", "file_hash, page_id") == [("a", 1), ("c", 1)]
        assert _rows(client, dataset, "signal_scanned", "file_hash, page_id") == [("a", 1), ("c", 1)]


def test_the_index_writer_skips_a_file_without_a_current_signal_scan(temp_collection, monkeypatch):
    """Three files in one index chunk. Only the middle file has no signal scan."""
    from tasks.P6_index_data.activities import index_text_pages_with_receipts
    from tasks.signal_storage import UNSCANNED_TEXT

    collection = temp_collection
    dataset = f"{collection}_skip"
    insert_text_pages(collection, dataset, "a", "raw_text", [(1, FIRST)])
    insert_text_pages(collection, dataset, "b", "raw_text", [(1, MIDDLE)])
    insert_text_pages(collection, dataset, "c", "raw_text", [(1, LAST)])
    assert scan.scan_regex_entities_for_hashes(
        ScanRegexEntitiesParams(collection, dataset, "plan", ["a", "c"])).failed_hashes == []
    shard = f"{collection}_1"
    table = create_shard_tables(collection, 1)
    monkeypatch.setattr(activities, "document_metadata", lambda params: {
        h: activities.empty_document_metadata() for h in params.hashes})
    from tasks.P3_parse_files import pdf_parts
    monkeypatch.setattr(pdf_parts, "live_hashes", lambda _client, _dataset, hashes: set(hashes))

    # Without the skip, the file fails the whole chunk as before.
    with pytest.raises(ValueError, match="current signal scan"):
        index_text_pages_with_receipts(IndexShardParams(collection, dataset, "plan", shard, ["a", "b", "c"]))

    params = IndexShardParams(collection, dataset, "plan", shard, ["a", "b", "c"], op_id="op-skip",
                              skip_unscanned=True)
    assert index_text_pages_with_receipts(params) == ["a", "c"]
    with get_manticore_client() as client:
        cursor = client.cursor()
        cursor.execute(f"SELECT file_hash, page_id FROM {table} WHERE collection_dataset = %s "
                       "AND extracted_by = 'raw_text' ORDER BY file_hash ASC", (dataset,))
        assert [(h, int(p)) for h, p in cursor.fetchall()] == [("a", 1), ("c", 1)]
    with get_collection_client(collection) as client:
        assert _rows(client, dataset, "processing_errors", "hash, task_name, error_logs, op_id") == [
            ("b", "P6_IndexTextPages", UNSCANNED_TEXT, "op-skip")]
        assert {h for (h,) in _rows(client, dataset, "signal_cluster", "file_hash")} <= {"a", "c"}

    # After its scan, the file is indexed.
    assert scan.scan_regex_entities_for_hashes(
        ScanRegexEntitiesParams(collection, dataset, "plan", ["b"])).failed_hashes == []
    assert index_text_pages_with_receipts(params) == ["a", "b", "c"]
