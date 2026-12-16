"""Run the embedding segment query on ClickHouse with two versions of one page."""

from uuid import uuid4

import clickhouse_connect
import pytest

from database import clickhouse as db
from tasks.P5_chunk_embed.activities import SEGMENT_PAGES_SQL

pytestmark = pytest.mark.integration


def test_segment_query_returns_the_newest_text_and_its_version():
    database = "p110_segments_" + uuid4().hex[:8]
    admin = clickhouse_connect.get_client(host=db.CLICKHOUSE_HOST, username=db.CLICKHOUSE_USER,
        password=db.CLICKHOUSE_PASS, settings=db.CLIENT_SETTINGS)
    admin.command(f"CREATE DATABASE `{database}`")
    try:
        client = clickhouse_connect.get_client(host=db.CLICKHOUSE_HOST, username=db.CLICKHOUSE_USER,
            password=db.CLICKHOUSE_PASS, database=database, settings=db.CLIENT_SETTINGS)
        client.command("""
            CREATE TABLE text_content (
                collection_dataset String, file_hash String, extracted_by String,
                page_id UInt32, text String, version UInt64
            ) ENGINE = MergeTree ORDER BY (collection_dataset, file_hash, extracted_by, page_id)
        """)
        client.insert("text_content", [
            ["ds", "h1", "pdftotext", 1, "old", 4],
            ["ds", "h1", "pdftotext", 1, "new", 5],
        ], column_names=["collection_dataset", "file_hash", "extracted_by", "page_id", "text", "version"])
        rows = client.query_arrow(SEGMENT_PAGES_SQL, {
            "collection_dataset": "ds", "item_hashes": ["h1"],
            "after_hash": "", "after_by": "", "after_page": 0, "page_rows": 10,
        }).to_pylist()
        client.close()
    finally:
        admin.command(f"DROP DATABASE IF EXISTS `{database}`")
        admin.close()
    assert [(row["text"], int(row["text_version"])) for row in rows] == [("new", 5)]
