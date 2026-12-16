"""Replace indexed page text that ended at a NUL byte of the stored text.

A generation names the text pages of a dataset whose newest stored text holds a NUL byte
(`page_text_generations`, `page_text_selection`). `build_generation` reads the text column of
the dataset in one streaming scan, writes the keys in batches of `SCAN_INSERT_ROWS`, and then
marks the generation `complete`. The generation records `source_version`, the newest text
version of the dataset before the scan. The selector, the rewrite and the settlement use the
newest complete generation of the current source version, so the text column of a dataset is
scanned once for each generation. The workflow passes the generation id, never the keys.

The states of a key:

* `selected`: not checked yet, or its indexed copy still differs after a rewrite.
* `current`: the indexed copy equals the text.
* `unassigned`: the file has no search shard. `unindexed`: the shard has no row of the page.
  The indexing of the Failed files and Unfinished processing steps writes these rows.
* `dropped`: the file is not live, the page is gone, or its newest text has no NUL byte.

A key whose text version equals that of a `current` key of the previous complete generation
starts as `current`. Before a rewrite, `rewrite_generation` reads the newest version and the
liveness of each page and its shard assignment. A newer version is checked at that version.
After a rewrite, it reads the indexed copy again and compares it.

A source change makes a generation stale. The rewrite then builds a new generation, and the
settlement does not settle on a stale one. A rewrite reads the state of its generation after
each batch. When a build removed the generation, the rewrite deletes the keys of the
generation again and fails, and the retry uses the newest complete generation. `stale_page_files` and `rewrite_page_text` are the
earlier contract that a history before the generation calls.
"""

import time
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Tuple

from dataclasses import dataclass

from temporalio import activity

from tasks.heartbeat import with_heartbeat, stop_if_worker_is_stopping
from tasks.P_admin.updates.entities import EntityUpdateParams, normalize_page_mvas

_PAGES = 100
#: The keys of one insert of a generation scan.
SCAN_INSERT_ROWS = 10_000
#: The keys of one batch of the rewrite.
REWRITE_BATCH = 500
#: The states that the step still has work for.
OPEN_STATES = ("selected", "unassigned", "unindexed")
#: An earlier generation is removed after this age, unless it is the newest complete one.
KEEP_GENERATION_SECONDS = 24 * 3600

#: The one scan of the text column. It tests the newest version of each page. The grouping
#: follows the sort key, so the server streams the groups in order.
SCAN_SQL = (
    "SELECT file_hash, extracted_by, page_id, max(version) AS text_version FROM text_content "
    "WHERE collection_dataset = {cd:String} AND file_hash IN (SELECT hash FROM vfs_files FINAL "
    "WHERE collection_dataset = {cd:String} AND is_deleted = 0) "
    "GROUP BY file_hash, extracted_by, page_id "
    "HAVING argMax(position(text, char(0)) > 0, version)")
SCAN_SETTINGS = {"optimize_aggregation_in_order": 1}
_SELECTION_COLUMNS = ["collection_dataset", "generation_id", "file_hash", "extracted_by", "page_id",
                      "text_version", "state", "revision"]


def _now_us() -> int:
    return time.time_ns() // 1000


def source_version(client, cd: str) -> int:
    """The newest text version of the dataset. It reads the version column only."""
    rows = client.query("SELECT max(version) FROM text_content WHERE collection_dataset = {cd:String}",
                        parameters={"cd": cd}).result_rows
    return int(rows[0][0] or 0) if rows else 0


def generation_state(client, cd: str, generation_id: str) -> Tuple[str, int]:
    """The state and the source version of a generation, or `("", 0)`."""
    rows = client.query("SELECT argMax(state, revision), argMax(source_version, revision) "
                        "FROM page_text_generations WHERE collection_dataset = {cd:String} "
                        "AND generation_id = {g:String} GROUP BY generation_id",
                        parameters={"cd": cd, "g": generation_id}).result_rows
    return (str(rows[0][0]), int(rows[0][1])) if rows else ("", 0)


def _newest_complete(client, cd: str, source: Optional[int] = None) -> str:
    """The newest complete generation, of the source version when one is given, or ""."""
    condition = "" if source is None else "AND source_version = {s:UInt64} "
    rows = client.query("SELECT generation_id FROM page_text_generations FINAL "
                        "WHERE collection_dataset = {cd:String} AND state = 'complete' " + condition +
                        "ORDER BY created_at DESC, generation_id DESC LIMIT 1",
                        parameters={"cd": cd, "s": source or 0}).result_rows
    return rows[0][0] if rows else ""


def _write_generation(client, cd: str, generation_id: str, source: int, state: str, keys: int,
                      created) -> None:
    from database.clickhouse import insert_durable
    insert_durable(client, "page_text_generations",
                   [[cd, generation_id, source, state, keys, created, _now_us()]],
                   column_names=["collection_dataset", "generation_id", "source_version", "state", "keys",
                                 "created_at", "revision"])


def _carried(client, cd: str, previous: str, batch: List[tuple]) -> Dict[tuple, int]:
    """The `current` keys of the previous generation among the keys of a batch, with their versions."""
    if not previous or not batch:
        return {}
    from database.clickhouse import in_slices
    wanted = {(h, s, int(p)) for h, s, p, _v in batch}
    carried = {}
    for hashes in in_slices(sorted({key[0] for key in wanted})):
        rows = client.query("SELECT file_hash, extracted_by, page_id, text_version FROM page_text_selection FINAL "
                            "WHERE collection_dataset = {cd:String} AND generation_id = {g:String} "
                            "AND state = 'current' AND file_hash IN {h:Array(String)}",
                            parameters={"cd": cd, "g": previous, "h": hashes}).result_rows
        carried.update({(h, s, int(p)): int(v) for h, s, p, v in rows if (h, s, int(p)) in wanted})
    return carried


def _remove_old_generations(client, cd: str, keep: set) -> int:
    """Remove the keys of the generations older than `KEEP_GENERATION_SECONDS`, except `keep`."""
    old = [row for row in client.query(
        "SELECT generation_id, source_version, keys, created_at FROM page_text_generations FINAL "
        "WHERE collection_dataset = {cd:String} AND state != 'removed' "
        "AND created_at < now64(6) - toIntervalSecond({age:UInt32})",
        parameters={"cd": cd, "age": KEEP_GENERATION_SECONDS}).result_rows if row[0] not in keep]
    if not old:
        return 0
    for generation_id, source, keys, created in old:
        _write_generation(client, cd, generation_id, int(source), "removed", int(keys), created)
    _delete_keys(client, cd, [row[0] for row in old])
    return len(old)


def _delete_keys(client, cd: str, generations: List[str]) -> None:
    client.command("DELETE FROM page_text_selection WHERE collection_dataset = {cd:String} "
                   "AND generation_id IN {g:Array(String)}",
                   parameters={"cd": cd, "g": generations})


def build_generation(client, collectionname: str, cd: str, stream_client=None) -> dict:
    """Write a generation: `building`, the keys in batches, then `complete`. See the module docstring.

    The scan streams through `stream_client`, a dedicated client by default, because an
    insert from inside the stream on the same client finds its session locked.
    """
    from contextlib import nullcontext
    from database.clickhouse import get_dedicated_collection_client, insert_durable

    source = source_version(client, cd)
    previous = _newest_complete(client, cd)
    created = datetime.now(timezone.utc).replace(tzinfo=None)
    generation_id = f"{source}-{_now_us()}"
    _write_generation(client, cd, generation_id, source, "building", 0, created)
    keys, carried, batch = 0, 0, []

    def flush() -> None:
        nonlocal keys, carried
        current = _carried(client, cd, previous, batch)
        revision = _now_us()
        rows = []
        for h, s, p, v in batch:
            state = "current" if current.get((h, s, int(p))) == int(v) else "selected"
            carried += state == "current"
            rows.append([cd, generation_id, h, s, int(p), int(v), state, revision])
        insert_durable(client, "page_text_selection", rows, column_names=_SELECTION_COLUMNS)
        keys += len(rows)
        batch.clear()
        stop_if_worker_is_stopping("page text scan", generation_id, keys)

    opened = get_dedicated_collection_client(collectionname) if stream_client is None else nullcontext(stream_client)
    with opened as reader, reader.query_row_block_stream(
            SCAN_SQL, parameters={"cd": cd}, settings=SCAN_SETTINGS) as stream:
        for block in stream:
            for row in block:
                batch.append(tuple(row))
                if len(batch) >= SCAN_INSERT_ROWS:
                    flush()
    if batch:
        flush()
    _write_generation(client, cd, generation_id, source, "complete", keys, created)
    removed = _remove_old_generations(client, cd, {generation_id, previous})
    return dict(generation_id=generation_id, keys=keys, carried=carried, source_version=source,
                removed_generations=removed, built=True)


def ensure_generation(client, collectionname: str, cd: str, stream_client=None) -> dict:
    """The newest complete generation of the current source version. It is built when none exists."""
    source = source_version(client, cd)
    existing = _newest_complete(client, cd, source)
    if existing:
        return dict(generation_id=existing, source_version=source, built=False)
    return build_generation(client, collectionname, cd, stream_client)


def open_files(client, cd: str, generation_id: str) -> int:
    """The files with a key of the generation that the step still has work for."""
    rows = client.query("SELECT uniqExact(file_hash) FROM page_text_selection FINAL "
                        "WHERE collection_dataset = {cd:String} AND generation_id = {g:String} "
                        "AND state IN {states:Array(String)}",
                        parameters={"cd": cd, "g": generation_id, "states": list(OPEN_STATES)}).result_rows
    return int(rows[0][0] or 0) if rows else 0


def _read_row(connection, table: str, row_id: int) -> Optional[dict]:
    # One row for each read: a wide `id IN` read of Manticore 29.9.0 returned another row's text.
    cursor = connection.cursor()
    cursor.execute(f"SELECT * FROM {table} WHERE id = {row_id}")
    rows = [dict(zip(cursor.column_names, values)) for values in cursor.fetchall()]
    return rows[0] if rows else None


def rewrite_generation(client, connection, cd: str, generation_id: str,
                       on_batch: Callable[[int], None] = lambda _checked: None,
                       stream_client=None, collectionname: str = "") -> dict:
    """Check each open key of a complete generation and replace the indexed copies that differ.

    Returns the counts of the checked keys by outcome. A retry checks the keys that are
    still open, so a rewritten key is not written again.
    """
    from contextlib import nullcontext
    from database.clickhouse import get_dedicated_collection_client, insert_durable
    from database.manticore import indexed_text, manticore_execute, shard_table_from_name
    from tasks.P6_index_data.activities import pages_replace_params, pages_replace_sql, pages_row_id
    from tasks.plan_utils import clean_text
    from tasks.text_sources import fetch_text_batch

    counts = dict(checked=0, current=0, rewritten=0, mismatch=0, dropped=0, unassigned=0, unindexed=0)
    batch: List[tuple] = []

    def check() -> None:
        hashes = sorted({key[0] for key in batch})
        alive = {h for h, in client.query(
            "SELECT DISTINCT hash FROM vfs_files FINAL WHERE collection_dataset = {cd:String} "
            "AND is_deleted = 0 AND hash IN {hashes:Array(String)}",
            parameters={"cd": cd, "hashes": hashes}).result_rows}
        batch[:] = [(*key, key[0] in alive) for key in batch]
        live = [key for key in batch if key[4]]
        pages = {(p["file_hash"], p["extracted_by"], int(p["page_id"])): p
                 for p in fetch_text_batch(client, cd, [key[:3] for key in live])}
        assignments = dict(client.query(
            "SELECT file_hash, shard_name FROM manticore_shard_assignments FINAL "
            "WHERE collection_dataset = {cd:String} AND file_hash IN {hashes:Array(String)}",
            parameters={"cd": cd, "hashes": sorted({key[0] for key in live})}).result_rows) if live else {}
        states, written = {}, {}
        for file_hash, source, page_id, version, is_live in batch:
            key = (file_hash, source, int(page_id))
            page = pages.get(key) if is_live else None
            if page is None or "\0" not in (page["text"] or ""):
                states[key] = ("dropped", int(page["text_version"]) if page else int(version))
                continue
            version = int(page["text_version"])
            if file_hash not in assignments:
                states[key] = ("unassigned", version)
                continue
            table = shard_table_from_name(assignments[file_hash])
            row_id = pages_row_id(cd, file_hash, source, int(page_id))
            row = _read_row(connection, table, row_id)
            if row is None:
                states[key] = ("unindexed", version)
                continue
            wanted = indexed_text(clean_text(page["text"]))
            if row["page_text"] == wanted:
                states[key] = ("current", version)
                continue
            row = {**row, "page_text": wanted}
            normalize_page_mvas(row)
            manticore_execute(connection, pages_replace_sql(table, row), pages_replace_params(cd, row))
            written[key] = (table, row_id, wanted, version)
        if written:
            connection.commit()
        for key, (table, row_id, wanted, version) in written.items():
            again = _read_row(connection, table, row_id)
            if again is not None and again["page_text"] == wanted:
                states[key] = ("current", version)
                counts["rewritten"] += 1
            else:
                states[key] = ("selected", version)
                counts["mismatch"] += 1
        revision = _now_us()
        insert_durable(client, "page_text_selection",
                       [[cd, generation_id, h, s, p, v, state, revision] for (h, s, p), (state, v) in states.items()],
                       column_names=_SELECTION_COLUMNS)
        if generation_state(client, cd, generation_id)[0] == "removed":
            # The removal of the generation can run before this insert. A removal that
            # runs after it deletes these rows too.
            _delete_keys(client, cd, [generation_id])
            raise RuntimeError(f"The page text generation {generation_id} was removed during the rewrite")
        for state, _version in states.values():
            if state != "selected":
                counts[state] += 1
        counts["checked"] += len(batch)
        batch.clear()
        on_batch(counts["checked"])

    state, _source = generation_state(client, cd, generation_id)
    if state != "complete":
        raise RuntimeError(f"The page text generation {generation_id} is not complete")
    opened = (get_dedicated_collection_client(collectionname) if stream_client is None
              else nullcontext(stream_client))
    with opened as reader, reader.query_row_block_stream(
            "SELECT file_hash, extracted_by, page_id, text_version FROM page_text_selection FINAL "
            "WHERE collection_dataset = {cd:String} AND generation_id = {g:String} "
            "AND state IN {states:Array(String)} ORDER BY file_hash, extracted_by, page_id",
            parameters={"cd": cd, "g": generation_id, "states": list(OPEN_STATES)}) as stream:
        for block in stream:
            for row in block:
                batch.append(tuple(row))
                if len(batch) >= REWRITE_BATCH:
                    check()
    if batch:
        check()
    return counts


@dataclass
class PageTextParams:
    op_id: str
    collectionname: str
    collection_dataset: str
    #: The fingerprint of the step that the result belongs to.
    fingerprint: str
    #: The generation of the snapshot, or "" when the snapshot names none.
    generation_id: str = ""


@activity.defn
@with_heartbeat
def rewrite_page_text_generation(params: PageTextParams) -> dict:
    """Replace the indexed copies of the open keys of a generation. See the module docstring.

    A snapshot generation that is not complete or not of the current source version is
    replaced by `ensure_generation`. The result names the generation that the rewrite read.
    """
    from database.clickhouse import get_collection_client
    from database.manticore import get_manticore_client

    cd = params.collection_dataset
    with get_collection_client(params.collectionname) as client:
        generation = params.generation_id
        state, source = generation_state(client, cd, generation) if generation else ("", 0)
        built = False
        if state != "complete" or source != source_version(client, cd):
            found = ensure_generation(client, params.collectionname, cd)
            generation, built = found["generation_id"], found["built"]

        def progress(checked: int) -> None:
            stop_if_worker_is_stopping("page text rewrite", generation, checked)

        with get_manticore_client() as connection:
            counts = rewrite_generation(client, connection, cd, generation, on_batch=progress,
                                        collectionname=params.collectionname)
    return {**counts, "generation_id": generation, "built": built, "op_id": params.op_id,
            "collection_dataset": cd, "fingerprint": params.fingerprint}


def settle_page_text(client, results: List[dict], op_id: str, cd: str, fingerprint: str) -> Tuple[bool, str]:
    """Settle the step from the rewrite result of its operation and the state of its generation."""
    bound = [r for r in results if (r.get("op_id"), r.get("collection_dataset"), r.get("fingerprint"))
             == (op_id, cd, fingerprint)]
    if len(bound) != 1 or len(results) != 1:
        return False, "The indexed page text has no check of this operation. Start the step again."
    generation = bound[0]["generation_id"]
    state, source = generation_state(client, cd, generation)
    if state != "complete":
        return False, "The selection of pages with a NUL byte is not complete. Start the step again."
    if source != source_version(client, cd):
        return False, ("The text of the dataset changed after the selection of the pages. "
                       "The next check selects the pages again.")
    counts = dict(client.query("SELECT state, count() FROM page_text_selection FINAL "
                               "WHERE collection_dataset = {cd:String} AND generation_id = {g:String} "
                               "GROUP BY state", parameters={"cd": cd, "g": generation}).result_rows)
    selected, unassigned, unindexed = (int(counts.get(s, 0)) for s in OPEN_STATES)
    current = int(counts.get("current", 0))
    if not selected and not unassigned and not unindexed:
        return True, f"{current} pages with a NUL byte have their complete text in search."
    examples = [row[0] for row in client.query(
        "SELECT DISTINCT file_hash FROM page_text_selection FINAL WHERE collection_dataset = {cd:String} "
        "AND generation_id = {g:String} AND state IN {states:Array(String)} ORDER BY file_hash LIMIT 5",
        parameters={"cd": cd, "g": generation, "states": list(OPEN_STATES)}).result_rows]
    return False, (f"{selected} pages still have incomplete text in search. {unassigned} pages have no "
                   f"search shard, and {unindexed} pages have no search row. The Failed files and "
                   f"Unfinished processing steps index them. For example {', '.join(examples)}.")


def stale_page_files(client, collectionname: str, collection_dataset: str, rewrite: bool = False) -> set[str]:
    """The files with a pages row that differs from the indexed copy of a page with a NUL byte.

    `rewrite` replaces each such row. Each row is read alone, because a wide `id IN` read of
    Manticore 29.9.0 returned another row's text.
    """
    from database.manticore import get_manticore_client, indexed_text, manticore_execute, shard_table_from_name
    from tasks.P6_index_data.activities import pages_replace_params, pages_replace_sql, pages_row_id
    from tasks.plan_utils import clean_text
    from tasks.text_sources import fetch_text_batch

    stale: set[str] = set()
    after = ("", "", 0)
    with get_manticore_client() as connection:
        while True:
            stop_if_worker_is_stopping()
            keys = client.query(
                "SELECT DISTINCT file_hash, extracted_by, page_id FROM text_content "
                "WHERE collection_dataset = {cd:String} AND position(text, char(0)) > 0 "
                "AND file_hash IN (SELECT hash FROM vfs_files FINAL WHERE collection_dataset = {cd:String} "
                "AND is_deleted = 0) "
                "AND (file_hash, extracted_by, page_id) > ({hash:String}, {source:String}, {page:UInt32}) "
                f"ORDER BY file_hash, extracted_by, page_id LIMIT {_PAGES}",
                parameters={"cd": collection_dataset, "hash": after[0], "source": after[1],
                            "page": after[2]}).result_rows
            if not keys:
                return stale
            assignments = dict(client.query(
                "SELECT file_hash, shard_name FROM manticore_shard_assignments FINAL "
                "WHERE collection_dataset = {cd:String} AND file_hash IN {hashes:Array(String)}",
                parameters={"cd": collection_dataset,
                            "hashes": sorted({key[0] for key in keys})}).result_rows)
            for page in fetch_text_batch(client, collection_dataset, [tuple(key) for key in keys]):
                file_hash, source, page_id = page["file_hash"], page["extracted_by"], int(page["page_id"])
                if file_hash not in assignments:
                    continue
                table = shard_table_from_name(assignments[file_hash])
                row_id = pages_row_id(collection_dataset, file_hash, source, page_id)
                cursor = connection.cursor()
                cursor.execute(f"SELECT * FROM {table} WHERE id = {row_id}")
                rows = [dict(zip(cursor.column_names, values)) for values in cursor.fetchall()]
                wanted = indexed_text(clean_text(page["text"]))
                if not rows or rows[0]["page_text"] == wanted:
                    continue
                stale.add(file_hash)
                if rewrite:
                    row = {**rows[0], "page_text": wanted}
                    normalize_page_mvas(row)
                    manticore_execute(connection, pages_replace_sql(table, row),
                                      pages_replace_params(collection_dataset, row))
            connection.commit()
            after = tuple(keys[-1])
            if len(keys) < _PAGES:
                return stale


@activity.defn
@with_heartbeat
def rewrite_page_text(params: EntityUpdateParams) -> int:
    from database.clickhouse import get_collection_client

    with get_collection_client(params.collectionname) as client:
        return len(stale_page_files(client, params.collectionname, params.collection_dataset, rewrite=True))
