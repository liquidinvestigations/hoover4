"""Build page text generations with real collection storage."""

import pytest

from database import clickhouse
from tasks.P_admin.updates import page_text
from .test_table_publication_receipts import collection  # noqa: F401 -- pytest fixture

pytestmark = pytest.mark.integration

WAIT = {"async_insert": 1, "wait_for_async_insert": 1}
CD = "dataset"


def test_a_generation_of_more_than_two_thousand_files_carries_the_current_keys(collection):
    hashes = [f"{n:064x}" for n in range(2100)]
    with clickhouse.get_collection_client(collection) as client:
        client.insert("vfs_files", [[CD, "", f"/{h}.txt", h] for h in hashes],
                      column_names=["collection_dataset", "container_hash", "path", "hash"], settings=WAIT)
        client.insert("text_content", [[CD, h, "raw_text", 1, "a\0b", 3, 1] for h in hashes],
                      column_names=["collection_dataset", "file_hash", "extracted_by", "page_id", "text",
                                    "text_bytes", "version"], settings=WAIT)
        first = page_text.build_generation(client, collection, CD)
        assert first["keys"] == 2100 and first["carried"] == 0
        # Every key of the first generation is current.
        client.insert("page_text_selection",
                      [[CD, first["generation_id"], h, "raw_text", 1, 1, "current", page_text._now_us()] for h in hashes],
                      column_names=page_text._SELECTION_COLUMNS, settings=WAIT)
        # One file gets a newer version, so the second generation selects it again.
        client.insert("text_content", [[CD, hashes[7], "raw_text", 1, "c\0d", 3, 2]],
                      column_names=["collection_dataset", "file_hash", "extracted_by", "page_id", "text",
                                    "text_bytes", "version"], settings=WAIT)
        second = page_text.build_generation(client, collection, CD)
        assert second["keys"] == 2100 and second["carried"] == 2099
        assert page_text.open_files(client, CD, second["generation_id"]) == 1
