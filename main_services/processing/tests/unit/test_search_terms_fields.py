"""The search terms comparison of one field reads its terms once and compares batches of 500."""

import re
from contextlib import contextmanager

from tasks.P6_index_data.activities import entity_term_row_id
from tasks.P_admin.updates import selectors


class Client:
    def __init__(self, blocks):
        self.blocks, self.reads = blocks, []

    @contextmanager
    def query_row_block_stream(self, sql, parameters):
        self.reads.append((sql, parameters))
        yield iter(self.blocks)


class Cursor:
    def __init__(self, table):
        self.table, self.reads = table, 0

    def execute(self, sql):
        self.reads += 1
        self.ids = [int(v) for v in re.findall(r"\d+", sql.split("WHERE", 1)[1].split("LIMIT", 1)[0])]
        self.with_id = sql.startswith("SELECT id,")

    def fetchall(self):
        return [((row_id,) if self.with_id else ()) + self.table[row_id] for row_id in self.ids if row_id in self.table]


def test_one_read_of_the_field_and_batches_of_500():
    terms = [(number, f"v{number}") for number in range(1, 1002)]
    table = {entity_term_row_id("d", "ner", n): ("ner", n, v) for n, v in terms}
    table[entity_term_row_id("d", "ner", 7)] = ("ner", 7, "other")
    del table[entity_term_row_id("d", "ner", 900)]
    client, cursor, batches = Client([terms[:300], terms[300:1001]]), Cursor(table), []
    result = selectors.compare_term_field(client, cursor, "c_entities", "d", "ner", on_batch=batches.append)
    assert len(client.reads) == 1
    sql, parameters = client.reads[0]
    assert "FINAL" in sql and "term_field = {f:String}" in sql and "ORDER BY term_id" in sql
    assert "LIMIT" not in sql and parameters == {"cd": "d", "f": "ner"}
    assert batches == [500, 1000, 1001]
    # Three batch reads, and one single-row read for the wrong value.
    assert cursor.reads == 4
    assert result == {"term_field": "ner", "checked": 1001, "wrong": 1, "absent": 1,
                      "examples": ["ner term 7", "ner term 900"]}


def test_a_failed_attempt_of_version_3_does_not_hold_version_4():
    """The coordinator holds a step after a failed attempt at the same fingerprint only."""
    import dataclasses
    import json

    from tasks.P_admin.updates import activities, registry

    step = registry.STEPS_BY_ID["search_terms"]
    assert step.version == 4
    older = dataclasses.replace(step, version=3)
    old_fp, new_fp = registry.fingerprint(older, ""), registry.fingerprint(step, "")
    assert old_fp != new_fp
    ctx = selectors.ScopeContext("dataset", "c_ds", "c")
    ctx.applied = {"search_terms": {"detail": json.dumps({"version": registry.step_version(older)})}}
    assert selectors.select_search_terms(ctx).automatic == 1
    wanted = {s.step_id: registry.Desired(s.step_id, new_fp if s.step_id == "search_terms" else "X", "", "")
              for s in registry.steps_of("dataset")}
    checks = {("c_ds", "search_terms"): {"desired_fingerprint": new_fp, "automatic_files": 1}}
    applied = {("c_ds", "search_terms"): {"applied_fingerprint": "earlier"}}
    failed_old = {("c_ds", "search_terms", old_fp): [{"effective_state": "failed"}]}
    assert activities._automatic_steps(ctx, wanted, checks, applied, failed_old) == ["search_terms"]
    failed_new = {("c_ds", "search_terms", new_fp): [{"effective_state": "failed"}]}
    assert activities._automatic_steps(ctx, wanted, checks, applied, failed_new) == []
