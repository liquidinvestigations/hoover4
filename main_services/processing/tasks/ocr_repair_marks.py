"""Repair marks: searchable PDF parts that need new OCR (`ocr_repair_marks`).

A mark names one exact publication of one part: its pass, its segmentation and part
index, its object key and size, and the `updated_at` of the part row in microseconds
(`publication_epoch`). A part that is published again has another epoch, so an earlier
mark does not name it.

Writers:

* the `pdf_text` update step marks a part whose text layer writes black squares
  (`text_layer_defective`), and the parts that an earlier version of the step tombstoned;
* the object check marks a part whose object is absent (`object_missing`).

A marked part stays live with its old layer, so its download stays available. The `ocr`
selection reads the `open` marks (reason `repair`), and recovery rejects a marked
artifact, so the page gets new OCR. After a verified publication, `resolve_marks` sets
`repaired` on a mark whose part has a new live row with the current layer, and `retired`
on a mark whose part has no live row any more. Every other mark stays `open`.
"""

import time

OPEN = "open"
REPAIRED = "repaired"
RETIRED = "retired"
TEXT_LAYER_DEFECTIVE = "text_layer_defective"
OBJECT_MISSING = "object_missing"

COLUMNS = ("collection_dataset", "hash", "source_kind", "engine", "languages", "segmentation", "part_index",
           "blob_key", "size_bytes", "publication_epoch", "reason", "state", "revision")
#: The fields that name one marked publication.
IDENTITY = ("source_kind", "engine", "languages", "segmentation", "part_index", "blob_key", "publication_epoch")


def _now_us() -> int:
    return time.time_ns() // 1000


def write_marks(client, marks: list[dict], state: str = OPEN) -> int:
    """Write `marks` (dicts with the `COLUMNS` without `state` and `revision`) in one insert."""
    from database.clickhouse import insert_durable
    if not marks:
        return 0
    revision = _now_us()
    insert_durable(client, "ocr_repair_marks",
                   [[mark["collection_dataset"], mark["hash"], mark["source_kind"], mark["engine"], mark["languages"],
                     int(mark["segmentation"]), int(mark["part_index"]), mark["blob_key"], int(mark["size_bytes"]),
                     int(mark["publication_epoch"]), mark["reason"], state, revision] for mark in marks],
                   column_names=list(COLUMNS))
    return len(marks)


def open_marks(client, cd: str, hashes: list[str]) -> list[dict]:
    """The `open` marks of the files, oldest first."""
    if not hashes:
        return []
    rows = client.query(
        "SELECT " + ", ".join(COLUMNS[:-2]) + " FROM ocr_repair_marks FINAL "
        "WHERE collection_dataset = {cd:String} AND hash IN {h:Array(String)} AND state = 'open' "
        "ORDER BY hash, publication_epoch, engine, languages, part_index",
        parameters={"cd": cd, "h": list(hashes)}).result_rows
    return [dict(zip(COLUMNS[:-2], row)) for row in rows]


def repair_identity(marks: list[dict]) -> dict:
    """The `repair` field of a plan: the marks it repairs and the epoch of the failed publication.

    A retry of one repair reads the same marks and gets the same plan identity. A later
    failure of the same part has a later epoch, so its plan has another identity.
    """
    if not marks:
        return {}
    named = sorted([mark[name] for name in IDENTITY] + [mark["reason"]] for mark in marks)
    return dict(marks=named, failed_publication_epoch=max(int(mark["publication_epoch"]) for mark in marks))


def resolve_marks(client, cd: str, h: str, objects=None, bucket: str = "") -> dict:
    """Set `repaired` or `retired` on the open marks of one file after a verified publication.

    A mark is `repaired` when its part has a live row with the current text layer and either
    another object key, or the same key whose object exists. It is `retired` when its part
    has no live row. Returns the count of each new state.
    """
    from tasks.text_sources import PDF_TEXT_LAYER_VERSION
    marks = open_marks(client, cd, [h])
    if not marks:
        return {}
    live = {(row[0], row[1], row[2], int(row[3]), int(row[4])): (row[5], int(row[6]), int(row[7]))
            for row in client.query(
                "SELECT source_kind, engine, languages, segmentation, part_index, blob_key, "
                "toUnixTimestamp64Micro(updated_at), text_layer FROM pdf_ocr_parts FINAL "
                "WHERE collection_dataset = {cd:String} AND hash = {h:String} AND is_deleted = 0",
                parameters={"cd": cd, "h": h}).result_rows}
    changed = {REPAIRED: [], RETIRED: []}
    for mark in marks:
        found = live.get((mark["source_kind"], mark["engine"], mark["languages"], int(mark["segmentation"]),
                          int(mark["part_index"])))
        if found is None:
            changed[RETIRED].append(mark)
            continue
        key, epoch, layer = found
        if epoch == int(mark["publication_epoch"]) or layer < PDF_TEXT_LAYER_VERSION:
            continue
        if key == mark["blob_key"] and key and not _object_present(objects, bucket, key):
            continue
        changed[REPAIRED].append(mark)
    for state, items in changed.items():
        write_marks(client, items, state)
    return {state: len(items) for state, items in changed.items() if items}


def _object_present(objects, bucket: str, key: str) -> bool:
    if objects is None:
        from database.s3 import get_s3_client
        objects = get_s3_client()
    try:
        objects.stat_object(bucket, key)
    except Exception as exc:  # noqa: BLE001 -- an absent object keeps the mark open
        if getattr(exc, "code", "") in ("NoSuchKey", "NoSuchBucket"):
            return False
        raise
    return True
