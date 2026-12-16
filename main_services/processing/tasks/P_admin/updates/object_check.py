"""The object check: find searchable PDF parts whose object is absent from the store.

The `pdf_text` selector reads text layers only, so a deleted object of a current part is
never seen there. Each pass of a tracked coordinator runs `check_ocr_objects` once, at the
start of `check_processing_updates`, so a new mark is counted in the same pass. It takes
the dataset whose newest check is the oldest, among the datasets with live part objects
and automatic updates on. It sends a `HEAD`
(`stat_object`) for at most `OBJECT_CHECK_BATCH` object keys after the cursor of the
dataset, in key order.

* An absent object (`NoSuchKey`) gets an open repair mark (`object_missing`) for each live
  part row that names it. The mark changes the input revision of the `ocr` step, and the
  `ocr` step repairs the part.
* Another store error raises before any write, so the cursor stays and nothing is marked.
  The pass logs the error and continues, and the next pass tries again.
* `ocr_object_checks` records each checked range. The newest row is the cursor. A range
  shorter than the batch ends the cycle, and the next check starts again from the first
  key.

A part without OCR pages, or one that borrows its source, names a source object. The
check does not read it.
"""

import logging

from tasks.heartbeat import HeartbeatClock

log = logging.getLogger(__name__)

#: The object keys of one check.
OBJECT_CHECK_BATCH = 2_000


def _now_us() -> int:
    import time
    return time.time_ns() // 1000


def cursor(client, cd: str) -> tuple:
    """`(cycle, after)` of the next check of the dataset."""
    rows = client.query("SELECT argMax(tuple(cycle, last_key, complete), revision), count() FROM ocr_object_checks "
                        "WHERE collection_dataset = {cd:String}", parameters={"cd": cd}).result_rows
    if not rows or not rows[0][1]:
        return 1, ""
    cycle, last, complete = rows[0][0]
    return (int(cycle) + 1, "") if complete else (int(cycle), last)


def part_keys(client, cd: str, after: str, limit: int = OBJECT_CHECK_BATCH) -> list:
    """The next object keys of live parts with OCR pages, after `after`, in key order."""
    from tasks.P_admin.updates.selectors import _LIVE
    return [row[0] for row in client.query(
        "SELECT DISTINCT blob_key FROM pdf_ocr_parts FINAL WHERE collection_dataset = {cd:String} AND is_deleted = 0 "
        "AND blob_key > {after:String} AND borrows_source = 0 AND length(page_numbers) > 0 "
        f"AND hash IN ({_LIVE}) ORDER BY blob_key LIMIT {int(limit)}",
        parameters={"cd": cd, "after": after}).result_rows]


def absent_keys(objects, bucket: str, keys: list, clock=None) -> list:
    """The keys whose object is absent. Another store error raises."""
    absent = []
    for index, key in enumerate(keys):
        if clock is not None:
            clock.beat(f"object check {index}/{len(keys)}")
        try:
            objects.stat_object(bucket, key)
        except Exception as exc:  # noqa: BLE001 -- only an absent object is a result
            if getattr(exc, "code", "") not in ("NoSuchKey", "NoSuchBucket"):
                raise
            absent.append(key)
    return absent


def mark_absent(client, cd: str, keys: list) -> int:
    """Write an open `object_missing` mark for each live part row of the keys without an open mark."""
    from database.clickhouse import in_slices
    from tasks.ocr_repair_marks import OBJECT_MISSING, write_marks
    names = ("hash", "source_kind", "engine", "languages", "segmentation", "part_index", "blob_key", "size_bytes",
             "publication_epoch")
    # An object key is longer than a hash, so the slices are bounded by their bytes too.
    return sum(write_marks(client, [dict(zip(names, row), collection_dataset=cd, reason=OBJECT_MISSING)
                                    for row in _unmarked_parts(client, cd, part)])
               for part in in_slices(sorted(keys)))


def _unmarked_parts(client, cd: str, keys: list) -> list:
    return client.query(
        "SELECT hash, source_kind, engine, languages, segmentation, part_index, blob_key, size_bytes, "
        "toUInt64(toUnixTimestamp64Micro(updated_at)) AS publication_epoch FROM pdf_ocr_parts FINAL "
        "WHERE collection_dataset = {cd:String} AND is_deleted = 0 AND blob_key IN {keys:Array(String)} "
        "AND (hash, source_kind, engine, languages, segmentation, part_index, blob_key, publication_epoch) NOT IN "
        "(SELECT hash, source_kind, engine, languages, segmentation, part_index, blob_key, publication_epoch "
        "FROM ocr_repair_marks FINAL WHERE collection_dataset = {cd:String} AND state = 'open')",
        parameters={"cd": cd, "keys": list(keys)}).result_rows


def check_dataset(client, objects, bucket: str, cd: str, limit: int = OBJECT_CHECK_BATCH, clock=None) -> dict:
    """Check one range of the dataset. See the module docstring."""
    from database.clickhouse import insert_durable
    cycle, after = cursor(client, cd)
    keys = part_keys(client, cd, after, limit)
    absent = absent_keys(objects, bucket, keys, clock)
    marked = mark_absent(client, cd, absent)
    complete = int(len(keys) < limit)
    insert_durable(client, "ocr_object_checks",
                   [[cd, cycle, keys[0] if keys else after, keys[-1] if keys else after, len(keys), len(absent),
                     complete, _now_us()]],
                   column_names=["collection_dataset", "cycle", "first_key", "last_key", "checked", "missing",
                                 "complete", "revision"])
    return dict(collection_dataset=cd, cycle=cycle, checked=len(keys), missing=len(absent), marked=marked,
                complete=bool(complete))


def next_dataset(scopes: list) -> tuple:
    """`(collectionname, dataset)` whose newest check is the oldest. `scopes` holds `(dataset, collection)` pairs."""
    from database.clickhouse import get_collection_client
    best = None
    for collectionname in sorted({c for _, c in scopes}):
        wanted = {cd for cd, c in scopes if c == collectionname}
        try:
            with get_collection_client(collectionname) as client:
                with_parts = {row[0] for row in client.query(
                    "SELECT DISTINCT collection_dataset FROM pdf_ocr_parts WHERE blob_key != ''").result_rows}
                checked = dict(client.query("SELECT collection_dataset, max(revision) FROM ocr_object_checks "
                                            "GROUP BY collection_dataset").result_rows)
        except Exception:  # noqa: BLE001 -- one collection that cannot be read must not stop the others
            log.warning("[object-check] cannot read %s", collectionname, exc_info=True)
            continue
        for cd in sorted(wanted & with_parts):
            key = (int(checked.get(cd, 0)), cd)
            if best is None or key < best[0]:
                best = (key, collectionname, cd)
    return (best[1], best[2]) if best else ("", "")


def check_ocr_objects(datasets: list, installation: bool, switches: dict) -> dict:
    """Check one bounded range of part objects of one dataset. See the module docstring.

    `datasets` holds `(dataset, collection)` pairs. `installation` and `switches` are the
    automatic updates switches of the pass.
    """
    from database.clickhouse import get_collection_client
    from database.s3 import collection_bucket, get_s3_client
    from tasks.dataset_config import automatic_updates_off_by
    scopes = [(cd, c) for cd, c in datasets if not automatic_updates_off_by(installation, switches, c, cd)]
    collectionname, cd = next_dataset(scopes)
    if not cd:
        return {}
    with get_collection_client(collectionname) as client:
        result = check_dataset(client, get_s3_client(), collection_bucket(collectionname), cd, clock=HeartbeatClock())
    log.info("[object-check] %s", result)
    return result
