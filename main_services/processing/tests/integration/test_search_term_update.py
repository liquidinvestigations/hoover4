"""Verify filter-term publication and recovery across both datastores."""

import json

import pytest

from database import clickhouse, manticore
from tasks.P6_index_data.activities import entity_term_row_id, index_entity_terms
from tasks.P6_index_data.params import BuildVfsNodesParams
from tasks.P_admin.updates import registry, selectors
from .test_archive_and_index_publication import search_collection
from .test_table_publication_receipts import collection

pytestmark = pytest.mark.integration


def test_historical_terms_publish_verify_and_repair(search_collection):
    name = search_collection
    ctx = selectors.ScopeContext("dataset", "dataset", name)
    fields = ("language", "ocr_language", "ocr_script", "red_flags")
    rows = [["dataset", fields[index % 4], index + 1, f"value-{index}"] for index in range(507)]
    with clickhouse.get_collection_client(name) as client:
        clickhouse.insert_durable(client, "string_term_id_to_text", rows,
            column_names=["collection_dataset", "term_field", "term_id", "term_value"])
        assert selectors.select_search_terms(ctx).count == 1
        assert selectors.missing_search_terms(client, ctx) == 507
        assert index_entity_terms(BuildVfsNodesParams(name, "dataset")) == "507 terms"
        assert selectors.missing_search_terms(client, ctx) == 0
        with manticore.get_manticore_client() as connection:
            connection.cursor().execute(
                f"DELETE FROM {name}_entities WHERE id = {entity_term_row_id('dataset', 'language', 1)}")
            connection.commit()
        assert selectors.missing_search_terms(client, ctx) == 1
        index_entity_terms(BuildVfsNodesParams(name, "dataset"))
        assert selectors.missing_search_terms(client, ctx) == 0
    ctx.applied = {"search_terms": {"detail": json.dumps({
        "version": registry.step_version(registry.STEPS_BY_ID["search_terms"])})}}
    assert selectors.select_search_terms(ctx).count == 0
    ctx.applied["search_terms"]["detail"] = '{"version":"older"}'
    assert selectors.select_search_terms(ctx).count == 1


def test_purging_one_dataset_preserves_shared_filter_terms(search_collection):
    from tasks.P_admin.activities import PurgeDatasetParams, purge_dataset_from_manticore

    name = search_collection
    with clickhouse.get_collection_client(name) as client:
        clickhouse.insert_durable(client, "string_term_id_to_text",
            [["first", "language", 1, "de"], ["second", "language", 1, "de"]],
            column_names=["collection_dataset", "term_field", "term_id", "term_value"])
        index_entity_terms(BuildVfsNodesParams(name, "first"))
        index_entity_terms(BuildVfsNodesParams(name, "second"))
        purge_dataset_from_manticore(PurgeDatasetParams(name, "second"))
        assert selectors.missing_search_terms(client, selectors.ScopeContext("dataset", "first", name)) == 0


def test_upgrade_removes_legacy_row_and_keeps_dataset_terms(search_collection):
    from tasks.P6_index_data.activities import entities_replace_sql, hash_string_to_uint63, manticore_execute

    name = search_collection
    old_id = hash_string_to_uint63("language|1")
    with clickhouse.get_collection_client(name) as client:
        clickhouse.insert_durable(client, "string_term_id_to_text", [["dataset", "language", 1, "de"]],
            column_names=["collection_dataset", "term_field", "term_id", "term_value"])
        with manticore.get_manticore_client() as connection:
            sql, values = entities_replace_sql(name + "_entities", [{
                "id": old_id, "term_field": "language", "term_id": 1,
                "term_text": "de", "term_display": "de", "collection_dataset": "dataset"}])
            manticore.create_entities_table(name)
            manticore_execute(connection, sql, values)
            connection.commit()
        ctx = selectors.ScopeContext("dataset", "dataset", name)
        assert selectors.missing_search_terms(client, ctx) == 1
        index_entity_terms(BuildVfsNodesParams(name, "dataset"))
        assert selectors.missing_search_terms(client, ctx) == 0
        with manticore.get_manticore_client() as connection:
            cursor = connection.cursor()
            cursor.execute(f"SELECT id FROM {name}_entities LIMIT 10")
            assert cursor.fetchall() == [(entity_term_row_id("dataset", "language", 1),)]


def _paged_rows(client, dataset):
    """The rows of the earlier comparison: pages of 500 over every field, with a tuple keyset."""
    from tasks.P6_index_data.activities import SEARCHABLE_TERM_FIELDS

    after, out = ("", -1), []
    while True:
        rows = client.query(
            "SELECT term_field, term_id, term_value FROM string_term_id_to_text FINAL "
            "WHERE collection_dataset = {cd:String} AND term_field IN {fields:Array(String)} "
            "AND (term_field, term_id) > ({field:String}, {id:Int64}) "
            "ORDER BY term_field, term_id LIMIT 500",
            parameters={"cd": dataset, "fields": list(SEARCHABLE_TERM_FIELDS),
                        "field": after[0], "id": after[1]}).result_rows
        if not rows:
            return out
        out += [(field, int(term_id), value) for field, term_id, value in rows]
        after = (rows[-1][0], int(rows[-1][1]))


def _streamed_rows(client, dataset):
    from tasks.P6_index_data.activities import SEARCHABLE_TERM_FIELDS

    out = []
    for field in sorted(SEARCHABLE_TERM_FIELDS):
        with client.query_row_block_stream(
                "SELECT term_id, term_value FROM string_term_id_to_text FINAL "
                "WHERE collection_dataset = {cd:String} AND term_field = {f:String} ORDER BY term_id",
                parameters={"cd": dataset, "f": field}) as stream:
            out += [(field, int(term_id), value) for block in stream for term_id, value in block]
    return out


def test_the_field_read_equals_the_paged_read_before_a_merge(search_collection):
    """Duplicate keys with conflicting values in unmerged parts give the same rows and count."""
    name = search_collection
    with clickhouse.get_collection_client(name) as client:
        client.command("SYSTEM STOP MERGES string_term_id_to_text")
        try:
            for value in ("first", "second", "third"):
                rows = [["dataset", "ner", number, f"{value}-{number}" if number % 3 == 0 else f"v-{number}"]
                        for number in range(1, 1201)]
                rows += [["dataset", "language", number, f"{value}-l{number}"] for number in range(1, 4)]
                rows += [["other", "ner", 1, value]]
                clickhouse.insert_durable(client, "string_term_id_to_text", rows,
                    column_names=["collection_dataset", "term_field", "term_id", "term_value"])
            stored, keys = client.query(
                "SELECT count(), uniqExact(term_field, term_id) FROM string_term_id_to_text "
                "WHERE collection_dataset = 'dataset'").result_rows[0]
            assert stored == 3 * keys
            paged = _paged_rows(client, "dataset")
            assert len(paged) == keys and _streamed_rows(client, "dataset") == paged
            ctx = selectors.ScopeContext("dataset", "dataset", name)
            assert selectors.missing_search_terms(client, ctx) == keys
            index_entity_terms(BuildVfsNodesParams(name, "dataset"))
            assert selectors.missing_search_terms(client, ctx) == 0
            assert _streamed_rows(client, "dataset") == paged
        finally:
            client.command("SYSTEM START MERGES string_term_id_to_text")


def test_a_crash_after_an_early_mismatch_still_fails_the_settlement(search_collection):
    """Batch 1 holds an absent term, the attempt stops in batch 2, and the retry reads batch 1 again."""
    from temporalio.testing import ActivityEnvironment

    from tasks.P6_index_data.activities import SEARCHABLE_TERM_FIELDS
    from tasks.P_admin.updates.search_terms import (
        SearchTermsFieldParams, compare_search_terms_field, settle_field_results,
    )

    name = search_collection
    with clickhouse.get_collection_client(name) as client:
        clickhouse.insert_durable(client, "string_term_id_to_text",
            [["dataset", "ner", number, f"name {number}"] for number in range(1, 1201)],
            column_names=["collection_dataset", "term_field", "term_id", "term_value"])
    index_entity_terms(BuildVfsNodesParams(name, "dataset"))
    with manticore.get_manticore_client() as connection:
        connection.cursor().execute(
            f"DELETE FROM {name}_entities WHERE id = {entity_term_row_id('dataset', 'ner', 3)}")
        connection.commit()

    def params(field):
        return SearchTermsFieldParams("op", name, "dataset", "F", field)

    beats = []

    def crash(*details):
        beats.append(details[0]["checked"])
        if details[0]["checked"] == 500:
            raise RuntimeError("the worker stopped")

    crashing = ActivityEnvironment()
    crashing.on_heartbeat = crash
    with pytest.raises(RuntimeError, match="the worker stopped"):
        crashing.run(compare_search_terms_field, params("ner"))
    assert beats == [0, 500]

    retried = ActivityEnvironment()
    retried.on_heartbeat = lambda *details: beats.append(details[0]["checked"])
    results = [retried.run(compare_search_terms_field, params(field)) for field in SEARCHABLE_TERM_FIELDS]
    ner = next(r for r in results if r["term_field"] == "ner")
    assert (ner["checked"], ner["absent"], ner["wrong"], ner["examples"]) == (1200, 1, 0, ["ner term 3"])
    settled, message = settle_field_results(results, "op", "dataset", "F")
    assert not settled
    assert message == "1 filter terms are absent and 0 have an incorrect value, for example ner term 3."
