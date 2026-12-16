"""One scan of the text column writes a page text generation, and the rewrite and the settlement read it."""

import dataclasses
import json
from contextlib import contextmanager

import pytest

from tasks.P6_index_data.activities import pages_row_id
from tasks.P_admin.updates import page_text


class Result:
    def __init__(self, rows):
        self.result_rows = rows


class Store:
    """A collection database with `text_content`, live files, shard assignments and both generation tables."""

    def __init__(self, pages=None, live=("f",), shards=None):
        #: (file_hash, extracted_by, page_id) -> list of (version, text)
        self.pages = {key: list(versions) for key, versions in (pages or {}).items()}
        self.live = set(live)
        self.shards = {"f": "c_1"} if shards is None else shards
        self.generations, self.selection = {}, {}
        self.scans, self.streams, self.inserts, self.deletes = 0, [], [], []
        self.fail_after_insert = None
        self.liveness_reads = 0

    # -- reads ----------------------------------------------------------------------------
    def newest(self, key):
        return max(self.pages[key]) if self.pages.get(key) else None

    def query(self, sql, parameters=None):
        p = parameters or {}
        if sql.startswith("SELECT max(version) FROM text_content"):
            return Result([(max((v for vs in self.pages.values() for v, _ in vs), default=0),)])
        if "FROM page_text_generations WHERE" in sql and "argMax(state" in sql:
            row = self.generations.get(p["g"])
            return Result([(row["state"], row["source_version"])] if row else [])
        if "FROM page_text_generations FINAL" in sql and "state = 'complete'" in sql:
            rows = [(g, r) for g, r in self.generations.items() if r["state"] == "complete"
                    and ("source_version = {s:UInt64}" not in sql or r["source_version"] == p["s"])]
            rows.sort(key=lambda item: item[1]["revision"], reverse=True)
            return Result([(rows[0][0],)] if rows else [])
        if "FROM page_text_generations FINAL" in sql and "now64" in sql:
            return Result([])
        if "state = 'current' AND file_hash IN" in sql:
            return Result([(h, s, pg, r[0]) for (g, h, s, pg), r in self.selection.items()
                           if g == p["g"] and r[1] == "current" and h in p["h"]])
        if sql.startswith("SELECT DISTINCT hash FROM vfs_files FINAL"):
            self.liveness_reads += 1
            return Result([(h,) for h in sorted(self.live) if h in p["hashes"]])
        if sql.startswith("SELECT file_hash, shard_name"):
            return Result([(h, s) for h, s in self.shards.items() if h in p["hashes"]])
        if sql.startswith("SELECT state, count()"):
            counts = {}
            for (g, *_k), (_v, state) in self.selection.items():
                if g == p["g"]:
                    counts[state] = counts.get(state, 0) + 1
            return Result(list(counts.items()))
        if sql.startswith("SELECT DISTINCT file_hash FROM page_text_selection"):
            return Result(sorted({(h,) for (g, h, _s, _p), (_v, st) in self.selection.items()
                                  if g == p["g"] and st in p["states"]})[:5])
        raise AssertionError(sql)

    @contextmanager
    def query_row_block_stream(self, sql, parameters=None, settings=None):
        self.streams.append(sql)
        p = parameters or {}
        if "FROM text_content" in sql:
            self.scans += 1
            rows = []
            for key in sorted(self.pages):
                if key[0] in self.live and "\0" in max(self.pages[key])[1]:
                    rows.append((*key, self.newest(key)[0]))
            yield iter([rows[i:i + 7000] for i in range(0, len(rows), 7000)])
            return
        rows = [(h, s, pg, r[0]) for (g, h, s, pg), r in sorted(self.selection.items())
                if g == p["g"] and r[1] in p["states"]]
        yield iter([rows])

    def command(self, sql, parameters=None):
        self.deletes.append(parameters)

    # -- writes ---------------------------------------------------------------------------
    def insert(self, table, rows, column_names=None, settings=None):
        assert settings == {"async_insert": 1, "wait_for_async_insert": 1}
        self.inserts.append((table, len(rows)))
        for row in rows:
            record = dict(zip(column_names, row))
            if table == "page_text_generations":
                self.generations[record["generation_id"]] = record
            else:
                key = (record["generation_id"], record["file_hash"], record["extracted_by"], record["page_id"])
                self.selection[key] = (record["text_version"], record["state"])
        if self.fail_after_insert is not None and table == "page_text_selection":
            self.fail_after_insert -= 1
            if self.fail_after_insert < 0:
                raise RuntimeError("worker stopped")


class Connection:
    """A Manticore pages table, read one row at a time."""

    def __init__(self, rows):
        self.rows, self.reads, self.commits, self.keep_wrong = rows, 0, 0, set()

    def cursor(self):
        connection = self

        class Cursor:
            column_names = ("id", "page_text", "file_size_bytes")

            def execute(self, sql, params=None):
                connection.reads += 1
                row_id = int(sql.rsplit("=", 1)[1])
                self.found = [connection.rows[row_id]] if row_id in connection.rows else []

            def fetchall(self):
                return self.found

        return Cursor()

    def commit(self):
        self.commits += 1


@pytest.fixture
def manticore(monkeypatch):
    written = []

    def execute(connection, _sql, params):
        written.append(params)
        row_id, text, size = params
        if row_id not in connection.keep_wrong:
            connection.rows[row_id] = (row_id, text, size)

    monkeypatch.setattr("database.manticore.manticore_execute", execute)
    monkeypatch.setattr("database.manticore.shard_table_from_name", lambda shard: shard + "_pages")
    monkeypatch.setattr("tasks.P6_index_data.activities.pages_replace_sql", lambda table, row: table)
    monkeypatch.setattr("tasks.P6_index_data.activities.pages_replace_params",
                        lambda dataset, row: (row["id"], row["page_text"], row["file_size_bytes"]))
    return written


@pytest.fixture
def texts(monkeypatch):
    def fetch(store, cd, keys):
        return [dict(file_hash=k[0], extracted_by=k[1], page_id=k[2], text=store.newest(tuple(k))[1],
                     text_version=store.newest(tuple(k))[0]) for k in keys if store.newest(tuple(k))]

    monkeypatch.setattr("tasks.text_sources.fetch_text_batch", fetch)


def row_id(page):
    return pages_row_id("d", "f", "raw_text", page)


def build(store):
    return page_text.build_generation(store, "c", "d", stream_client=store)


def rewrite(store, connection, generation_id):
    return page_text.rewrite_generation(store, connection, "d", generation_id, stream_client=store)


def test_one_scan_builds_the_generation_and_the_selector_reuses_it():
    store = Store({("f", "raw_text", 1): [(5, "a\0b")], ("f", "raw_text", 2): [(5, "plain")],
                   ("g", "raw_text", 1): [(6, "x\0y")]})
    first = build(store)
    assert first["keys"] == 1 and first["source_version"] == 6 and store.scans == 1
    again = page_text.ensure_generation(store, "c", "d")
    assert again == dict(generation_id=first["generation_id"], source_version=6, built=False)
    assert store.scans == 1
    assert store.generations[first["generation_id"]]["state"] == "complete"


def test_an_interruption_during_the_stream_leaves_a_building_generation_and_the_next_build_completes():
    pages = {("f", "raw_text", n): [(3, f"p{n}\0")] for n in range(1, 25_001)}
    store = Store(pages)
    store.fail_after_insert = 1
    with pytest.raises(RuntimeError):
        build(store)
    (interrupted,) = store.generations.values()
    assert interrupted["state"] == "building"
    store.fail_after_insert = None
    found = page_text.ensure_generation(store, "c", "d", stream_client=store)
    assert found["built"] and found["keys"] == 25_000
    assert store.generations[interrupted["generation_id"]]["state"] == "building"
    # The rewrite refuses a generation that is not complete.
    with pytest.raises(RuntimeError, match="not complete"):
        rewrite(store, Connection({}), interrupted["generation_id"])


def test_more_than_a_million_keys_go_in_bounded_inserts_and_a_small_result(monkeypatch):
    class Stream(Store):
        @contextmanager
        def query_row_block_stream(self, sql, parameters=None, settings=None):
            self.scans += 1
            assert settings == page_text.SCAN_SETTINGS and "LIMIT" not in sql
            yield (((f"h{b:04d}", "raw_text", n, 1) for n in range(1000)) for b in range(1001))

        def insert(self, table, rows, column_names=None, settings=None):
            self.inserts.append((table, len(rows)))
            if table == "page_text_generations":
                super().insert(table, rows, column_names, settings)

    store = Stream()
    monkeypatch.setattr(page_text, "_carried", lambda *args: {})
    result = build(store)
    assert result["keys"] == 1_001_000 and store.scans == 1
    sizes = [n for table, n in store.inserts if table == "page_text_selection"]
    assert max(sizes) == page_text.SCAN_INSERT_ROWS and sum(sizes) == 1_001_000
    assert len(json.dumps(result)) < 300


def test_the_rewrite_replaces_a_differing_row_and_reads_it_again(manticore, texts):
    store = Store({("f", "raw_text", 1): [(5, "head\0tail")], ("f", "raw_text", 2): [(5, "kept\0copy")]})
    connection = Connection({row_id(1): (row_id(1), "head", 7), row_id(2): (row_id(2), "kept copy", 9)})
    generation = build(store)["generation_id"]
    counts = rewrite(store, connection, generation)
    assert manticore == [(row_id(1), "head tail", 7)]
    assert counts["rewritten"] == 1 and counts["current"] == 2 and counts["checked"] == 2
    # Two reads before, and one read of the rewritten row after the commit.
    assert connection.reads == 3 and connection.commits == 1
    result = dict(counts, generation_id=generation, op_id="op", collection_dataset="d", fingerprint="F")
    assert page_text.settle_page_text(store, [result], "op", "d", "F") == (
        True, "2 pages with a NUL byte have their complete text in search.")
    # A retry has no open key and writes nothing.
    assert rewrite(store, connection, generation)["checked"] == 0


def test_a_rewrite_that_does_not_reach_the_index_stays_selected(manticore, texts):
    store = Store({("f", "raw_text", 1): [(5, "head\0tail")]})
    connection = Connection({row_id(1): (row_id(1), "head", 7)})
    connection.keep_wrong.add(row_id(1))
    generation = build(store)["generation_id"]
    assert rewrite(store, connection, generation)["mismatch"] == 1
    result = dict(generation_id=generation, op_id="op", collection_dataset="d", fingerprint="F")
    settled, message = page_text.settle_page_text(store, [result], "op", "d", "F")
    assert not settled and message.startswith("1 pages still have incomplete text in search.")


def test_an_absent_indexed_row_and_a_file_without_a_shard_are_counted_apart(manticore, texts):
    store = Store({("f", "raw_text", 1): [(5, "a\0b")], ("g", "raw_text", 1): [(5, "c\0d")]},
                  live=("f", "g"))
    generation = build(store)["generation_id"]
    counts = rewrite(store, Connection({}), generation)
    assert (counts["unindexed"], counts["unassigned"], counts["current"], counts["rewritten"]) == (1, 1, 0, 0)
    assert manticore == []
    result = dict(generation_id=generation, op_id="op", collection_dataset="d", fingerprint="F")
    settled, message = page_text.settle_page_text(store, [result], "op", "d", "F")
    assert not settled
    assert "0 pages still have incomplete text in search. 1 pages have no search shard, and 1 pages have no " \
           "search row. The Failed files and Unfinished processing steps index them. For example f, g." == message


def test_a_selected_page_replaced_by_another_version_with_a_nul_byte_is_checked_at_that_version(manticore, texts):
    store = Store({("f", "raw_text", 1): [(5, "old\0text")], ("f", "raw_text", 2): [(5, "gone\0soon")]})
    generation = build(store)["generation_id"]
    store.pages[("f", "raw_text", 1)].append((9, "new\0text"))
    store.pages[("f", "raw_text", 2)].append((9, "no control"))
    connection = Connection({row_id(1): (row_id(1), "new", 4), row_id(2): (row_id(2), "gone", 4)})
    counts = rewrite(store, connection, generation)
    assert manticore == [(row_id(1), "new text", 4)]
    assert counts["dropped"] == 1 and counts["rewritten"] == 1
    assert store.selection[(generation, "f", "raw_text", 1)] == (9, "current")
    assert store.selection[(generation, "f", "raw_text", 2)] == (9, "dropped")
    # The source changed after the scan, so the step does not settle on this generation.
    result = dict(generation_id=generation, op_id="op", collection_dataset="d", fingerprint="F")
    assert page_text.settle_page_text(store, [result], "op", "d", "F") == (
        False, "The text of the dataset changed after the selection of the pages. "
               "The next check selects the pages again.")


def test_a_file_that_is_no_longer_live_is_dropped(manticore, texts):
    store = Store({("f", "raw_text", 1): [(5, "a\0b")]})
    generation = build(store)["generation_id"]
    store.live.clear()
    assert rewrite(store, Connection({}), generation)["dropped"] == 1


def test_a_current_key_of_the_previous_generation_starts_current(manticore, texts):
    store = Store({("f", "raw_text", 1): [(5, "a\0b")], ("f", "raw_text", 2): [(5, "c\0d")]})
    connection = Connection({row_id(1): (row_id(1), "a", 1), row_id(2): (row_id(2), "c", 1)})
    rewrite(store, connection, build(store)["generation_id"])
    store.pages[("f", "raw_text", 2)].append((8, "e\0f"))
    second = build(store)
    assert second["keys"] == 2 and second["carried"] == 1
    assert store.selection[(second["generation_id"], "f", "raw_text", 1)] == (5, "current")
    assert store.selection[(second["generation_id"], "f", "raw_text", 2)] == (8, "selected")


def test_the_settlement_refuses_a_result_of_another_operation():
    store = Store()
    result = dict(generation_id="g", op_id="other", collection_dataset="d", fingerprint="F")
    settled, message = page_text.settle_page_text(store, [result], "op", "d", "F")
    assert not settled and "no check of this operation" in message


def test_a_failed_attempt_of_version_1_does_not_hold_version_2():
    """The coordinator holds a step after a failed attempt at the same fingerprint only."""
    from tasks.P_admin.updates import activities, registry, selectors

    step = registry.STEPS_BY_ID["page_text"]
    assert step.version == 2 and step.uses_input_revision and step.uses_dependency_revision
    older = dataclasses.replace(step, version=1, uses_input_revision=False, uses_dependency_revision=False)
    old_fp, new_fp = registry.fingerprint(older, ""), registry.fingerprint(step, "", "in-1", "op-1")
    assert old_fp != new_fp
    ctx = selectors.ScopeContext("dataset", "c_ds", "c", "in-1", dependency_revision="op-1")
    wanted = {s.step_id: registry.Desired(s.step_id, new_fp if s.step_id == "page_text" else "X", "", "")
              for s in registry.steps_of("dataset")}
    checks = {("c_ds", "page_text"): {"desired_fingerprint": new_fp, "automatic_files": 1}}
    applied = {("c_ds", "page_text"): {"applied_fingerprint": old_fp}}
    failed_old = {("c_ds", "page_text", old_fp): [{"effective_state": "failed"}]}
    assert activities._automatic_steps(ctx, wanted, checks, applied, failed_old) == ["page_text"]
    failed_new = {("c_ds", "page_text", new_fp): [{"effective_state": "failed"}]}
    assert activities._automatic_steps(ctx, wanted, checks, applied, failed_new) == []


def test_old_generations_lose_their_keys_except_the_kept_ones():
    class Old(Store):
        def query(self, sql, parameters=None):
            if "now64" in sql:
                assert parameters["age"] == page_text.KEEP_GENERATION_SECONDS
                return Result([("old", 1, 4, "2026-01-01"), ("previous", 2, 3, "2026-01-02")])
            return super().query(sql, parameters)

    store = Old()
    assert page_text._remove_old_generations(store, "d", {"new", "previous"}) == 1
    assert store.generations["old"]["state"] == "removed" and "previous" not in store.generations
    assert store.deletes == [{"cd": "d", "g": ["old"]}]


def test_the_rewrite_reads_liveness_for_each_batch(manticore, texts, monkeypatch):
    store = Store({("f", "raw_text", 1): [(5, "a\0b")], ("g", "raw_text", 1): [(5, "c\0d")]},
                  live=("f", "g"), shards={"f": "c_1", "g": "c_1"})
    generation = build(store)["generation_id"]
    monkeypatch.setattr(page_text, "REWRITE_BATCH", 1)
    # The file g is deleted after the first batch, while the stream is open.
    counts = page_text.rewrite_generation(store, Connection({}), "d", generation, stream_client=store,
                                          on_batch=lambda _checked: store.live.discard("g"))
    assert store.liveness_reads == 2
    assert store.selection[(generation, "g", "raw_text", 1)] == (5, "dropped")
    assert counts["dropped"] == 1 and counts["unindexed"] == 1


def test_a_rewrite_of_a_removed_generation_deletes_its_keys_again_and_fails(manticore, texts, monkeypatch):
    store = Store({("f", "raw_text", 1): [(5, "a\0b")], ("f", "raw_text", 2): [(5, "c\0d")]})
    generation = build(store)["generation_id"]
    monkeypatch.setattr(page_text, "REWRITE_BATCH", 1)

    def removed(_checked):
        store.generations[generation]["state"] = "removed"
    with pytest.raises(RuntimeError, match="removed during the rewrite"):
        page_text.rewrite_generation(store, Connection({}), "d", generation, stream_client=store,
                                     on_batch=removed)
    assert store.deletes[-1] == {"cd": "d", "g": [generation]}


def test_the_carried_keys_are_read_in_bounded_hash_lists():
    class Counting(Store):
        def query(self, sql, parameters=None):
            if "state = 'current' AND file_hash IN" in sql:
                self.carried_reads.append(len(parameters["h"]))
            return super().query(sql, parameters)

    store = Counting()
    store.carried_reads = []
    batch = [(f"h{n:05d}", "raw_text", 1, 3) for n in range(1200)]
    store.selection[("previous", "h00042", "raw_text", 1)] = (3, "current")
    assert page_text._carried(store, "d", "previous", batch) == {("h00042", "raw_text", 1): 3}
    assert store.carried_reads == [500, 500, 200]
