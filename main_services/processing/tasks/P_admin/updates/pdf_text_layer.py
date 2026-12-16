"""The `pdf_text` update step: searchable PDF parts with the Helvetica text layer.

Text layer version 1 wrote each character outside Windows-1252 as a black square
(U+25A0, a ZapfDingbats glyph), so copied text lost every letter of those scripts. The
step is the one owner of the inspection of these parts. It reads each live part of
version 1 of a current `(engine, languages)` pair that has no open repair mark for its
exact publication, and gives it one of two results.

* A part that borrows its source, a part without an object, a part whose stored page
  texts are all Windows-1252, and a part whose PDF text has no black square get version
  2. Nothing else changes. Only the stored page texts decide the shortcut. The language
  of the pass does not, because a part of a Western language can hold another character.
* A part whose PDF text has a black square gets an open repair mark
  (`text_layer_defective`), and a part whose object is absent gets an open mark
  (`object_missing`). The part stays live with its old layer, so its download stays
  available until the `ocr` step publishes the repair (`tasks/ocr_repair_marks.py`).

An earlier version of the step wrote tombstones (`text_layer = 0`) and started `RerunOcr`.
Each such tombstone gets an open mark for the tombstoned publication. The step starts no
OCR run. The new marks change the input revision of the `ocr` step, which repairs them.

Settlement: each live part of version 1 of a current pair has an open mark for its exact
publication, and each tombstone of this step has a mark. A resolved mark and a tombstone
that a later row replaced are not counted.
"""

import json
import logging
import os

from tasks import sandbox
import tempfile
from typing import List

from temporalio import activity

from tasks.heartbeat import with_heartbeat
from tasks.P_admin.updates.params import StepParams

log = logging.getLogger(__name__)

#: The black square that text layer version 1 wrote for a character it could not encode.
BLACK_SQUARE = "■"
#: The tombstone value of `text_layer` that an earlier version of the step wrote.
REBUILD_TOMBSTONE = 0
#: Hashes of one page of the scan.
SCAN_PAGE = 100

_PART_COLUMNS = ("hash", "source_kind", "engine", "languages", "segmentation", "part_index",
                 "first_page", "last_page", "blob_key", "size_bytes", "page_numbers", "page_texts",
                 "borrows_source", "publication_epoch")
#: The part identity and publication of a part row, in the column order of an open mark.
_PUBLICATION = ("hash, source_kind, engine, languages, segmentation, part_index, blob_key, "
                "toUInt64(toUnixTimestamp64Micro(updated_at))")
_MARKED = ("SELECT hash, source_kind, engine, languages, segmentation, part_index, blob_key, publication_epoch "
           "FROM ocr_repair_marks FINAL WHERE collection_dataset = {cd:String}")


def layer_target(collection_dataset: str, collectionname: str) -> dict:
    """The `engine|languages` pairs that the PDF builder can build again, by source kind."""
    from tasks.ocr_pdf_client import service_configured
    from tasks.ocr_targets import engine_passes
    from tasks.P_admin.updates.selectors import ocr_target

    target = ocr_target(collection_dataset, collectionname)

    if "languages" not in target:
        from database.clickhouse import get_collection_client
        with get_collection_client(collectionname) as client:
            rows = client.query("SELECT DISTINCT engine, languages, source_kind FROM pdf_ocr_results FINAL "
                "WHERE collection_dataset = {cd:String} AND is_deleted = 0", parameters={"cd": collection_dataset}).result_rows
        return {"image_pairs": sorted({f"{engine}|{languages}" for engine, languages, kind in rows if kind == "image"}),
                "pdf_pairs": sorted({f"{engine}|{languages}" for engine, languages, kind in rows if kind != "image"})}

    def pairs(engines: List[str]) -> List[str]:
        return sorted(f"{e}|{p}" for e in engines for p in engine_passes(e, target["languages"].get(e, "")))

    return {"image_pairs": pairs(target["image_engines"]) if service_configured() else [],
            "pdf_pairs": pairs(target["pdf_engines"])}


def _pair_condition() -> str:
    return ("((source_kind = 'image' AND concat(engine, '|', languages) IN {tl_image:Array(String)}) "
            "OR (source_kind != 'image' AND concat(engine, '|', languages) IN {tl_pdf:Array(String)}))")


def old_layer_sql() -> str:
    """The hashes with a live part of text layer version 1 of a current pair without an open mark for it,
    or with a tombstone of this step without a mark."""
    from tasks.P_admin.updates.selectors import _LIVE

    return ("SELECT hash FROM pdf_ocr_parts FINAL WHERE collection_dataset = {cd:String} "
            "AND is_deleted = 0 AND text_layer < {tl_version:UInt8} AND " + _pair_condition()
            + f" AND ({_PUBLICATION}) NOT IN ({_MARKED} AND state = 'open') AND hash IN (" + _LIVE + ") "
            "UNION ALL " + _unmarked_tombstones_sql("hash"))


def _unmarked_tombstones_sql(columns: str) -> str:
    """The `columns` of the parts of live files whose latest row is a tombstone of this step without any mark.

    `FINAL` hides a row with `is_deleted = 1`, so the latest row of each part is read with
    `argMax`. The columns are those of `_TOMBSTONE_COLUMNS`.
    """
    from tasks.P_admin.updates.selectors import _LIVE

    latest = ("SELECT hash, source_kind, engine, languages, segmentation, part_index, "
              "argMax(tuple(is_deleted, text_layer, blob_key, size_bytes, toUInt64(toUnixTimestamp64Micro(updated_at))), "
              "updated_at) AS row FROM pdf_ocr_parts WHERE collection_dataset = {cd:String} "
              "AND segmentation = {tl_segmentation:UInt16} AND " + _pair_condition() + " AND hash IN (" + _LIVE + ") "
              "GROUP BY hash, source_kind, engine, languages, segmentation, part_index")
    return (f"SELECT {columns} FROM (SELECT hash, source_kind, engine, languages, segmentation, part_index, "
            "row.3 AS blob_key, row.4 AS size_bytes, row.5 AS publication_epoch FROM (" + latest + ") "
            "WHERE row.1 = 1 AND row.2 = {tl_tombstone:UInt8}) "
            "WHERE (hash, source_kind, engine, languages, segmentation, part_index, blob_key, publication_epoch) "
            f"NOT IN ({_MARKED})")


def sql_parameters(target: dict) -> dict:
    from tasks.text_sources import PDF_SEGMENTATION_VERSION, PDF_TEXT_LAYER_VERSION

    return {"tl_version": PDF_TEXT_LAYER_VERSION, "tl_image": target["image_pairs"],
            "tl_pdf": target["pdf_pairs"], "tl_tombstone": REBUILD_TOMBSTONE,
            "tl_segmentation": PDF_SEGMENTATION_VERSION}


def unmarked_parts(client, collection_dataset: str, target: dict) -> dict:
    """The settlement counts: live parts of version 1 without an open mark, and tombstones without a mark."""
    from tasks.P_admin.updates.selectors import _LIVE

    parameters = {"cd": collection_dataset, **sql_parameters(target)}
    old = client.query(
        "SELECT count() FROM pdf_ocr_parts FINAL WHERE collection_dataset = {cd:String} "
        "AND is_deleted = 0 AND text_layer < {tl_version:UInt8} AND " + _pair_condition()
        + f" AND ({_PUBLICATION}) NOT IN ({_MARKED} AND state = 'open') AND hash IN (" + _LIVE + ")",
        parameters=parameters).result_rows[0][0]
    tombstones = client.query(f"SELECT count() FROM ({_unmarked_tombstones_sql('hash')})",
                              parameters=parameters).result_rows[0][0]
    return {"old_parts": int(old), "unmarked_tombstones": int(tombstones)}


def cp1252_texts(texts: List[str]) -> bool:
    """Whether every stored page text of a part encodes in Windows-1252."""
    try:
        for text in texts:
            (text or "").encode("cp1252")
    except UnicodeEncodeError:
        return False
    return True


def read_layer(bucket: str, blob_key: str) -> str:
    """`squares`, `kept` or `missing` for the text layer of a stored part. Another store error raises."""
    from database.s3 import get_s3_client

    with tempfile.TemporaryDirectory(prefix="hoover4-pdf-text-layer-") as folder:
        path = os.path.join(folder, "part.pdf")
        try:
            get_s3_client().fget_object(bucket, blob_key, path)
        except Exception as exc:  # noqa: BLE001 -- only an absent object is a result
            if getattr(exc, "code", "") in ("NoSuchKey", "NoSuchBucket"):
                return "missing"
            raise
        text = sandbox.run(["pdftotext", "-q", "-enc", "UTF-8", path, "-"], capture_output=True,
                           timeout=300, check=True).stdout.decode("utf-8", "replace")
    return "squares" if BLACK_SQUARE in text else "kept"


def part_result(part: dict, read) -> str:
    """The scan result of one part row: `current`, or the reason of its open mark.

    `read(blob_key)` returns `squares`, `kept` or `missing`. It is called only when the
    stored page texts hold a character outside Windows-1252.
    """
    from tasks.ocr_repair_marks import OBJECT_MISSING, TEXT_LAYER_DEFECTIVE

    if part["borrows_source"] or not part["blob_key"] or cp1252_texts(part["page_texts"]):
        return "current"
    found = read(part["blob_key"])
    if found == "missing":
        return OBJECT_MISSING
    return TEXT_LAYER_DEFECTIVE if found == "squares" else "current"


def _mark(part: dict, reason: str) -> dict:
    return dict({name: part[name] for name in ("collection_dataset", "hash", "source_kind", "engine", "languages",
                                               "segmentation", "part_index", "blob_key", "size_bytes",
                                               "publication_epoch")}, reason=reason)


def scan_parts(client, collectionname: str, collection_dataset: str, target: dict, read=None) -> dict:
    """Mark or promote every selected part. See the module docstring."""
    from database.s3 import collection_bucket
    from tasks.ocr_repair_marks import TEXT_LAYER_DEFECTIVE, write_marks
    from tasks.P3_parse_files.pdf_parts import write_rows
    from tasks.text_sources import PDF_TEXT_LAYER_VERSION

    bucket = collection_bucket(collectionname)
    read = read or (lambda key: read_layer(bucket, key))
    parameters = {"cd": collection_dataset, **sql_parameters(target)}
    counts = {"files": 0, "kept_parts": 0, "marked_parts": 0, "missing_objects": 0, "marked_tombstones": 0}
    tombstones = [dict(zip(("hash", "source_kind", "engine", "languages", "segmentation", "part_index", "blob_key",
                            "size_bytes", "publication_epoch"), row), collection_dataset=collection_dataset)
                  for row in client.query(_unmarked_tombstones_sql(
                      "hash, source_kind, engine, languages, segmentation, part_index, blob_key, size_bytes, "
                      "publication_epoch"), parameters=parameters).result_rows]
    counts["marked_tombstones"] = write_marks(client, [_mark(part, TEXT_LAYER_DEFECTIVE) for part in tombstones])
    after = ""
    while True:
        hashes = [row[0] for row in client.query(
            f"SELECT DISTINCT hash FROM ({old_layer_sql()}) WHERE hash > {{tl_after:String}} "
            f"ORDER BY hash LIMIT {SCAN_PAGE}", parameters={**parameters, "tl_after": after}).result_rows]
        if not hashes:
            return counts
        after = hashes[-1]
        rows = client.query(
            "SELECT " + ", ".join(_PART_COLUMNS[:-1]) + ", toUInt64(toUnixTimestamp64Micro(updated_at)) "
            "FROM pdf_ocr_parts FINAL "
            "WHERE collection_dataset = {cd:String} AND is_deleted = 0 AND hash IN {tl_hashes:Array(String)} "
            "AND text_layer < {tl_version:UInt8} AND " + _pair_condition()
            + f" AND ({_PUBLICATION}) NOT IN ({_MARKED} AND state = 'open')"
            " ORDER BY hash, source_kind, engine, languages, part_index",
            parameters={**parameters, "tl_hashes": hashes}).result_rows
        promoted, marks = [], []
        for row in rows:
            part = dict(zip(_PART_COLUMNS, row), collection_dataset=collection_dataset)
            result = part_result(part, read)
            if result == "current":
                written = {key: value for key, value in part.items() if key != "publication_epoch"}
                promoted.append({**written, "is_deleted": 0, "text_layer": PDF_TEXT_LAYER_VERSION})
                counts["kept_parts"] += 1
            else:
                marks.append(_mark(part, result))
                counts["missing_objects" if result != TEXT_LAYER_DEFECTIVE else "marked_parts"] += 1
        # The marks are written before the promotions, so a retried page finds the same parts.
        write_marks(client, marks)
        if promoted:
            write_rows(client, "pdf_ocr_parts", promoted)
        counts["files"] += len(hashes)


@activity.defn
@with_heartbeat
def scan_pdf_text_layers(params: StepParams) -> dict:
    """Promote the parts that keep every letter, and mark the parts that need a repair.

    The result keeps `unbuilt_parts` (0) for a workflow history that reads it.
    """
    from database.clickhouse import get_collection_client

    target = layer_target(params.collection_dataset, params.collectionname)
    with get_collection_client(params.collectionname) as client:
        counts = scan_parts(client, params.collectionname, params.collection_dataset, target)
        counts.update(unmarked_parts(client, params.collection_dataset, target), unbuilt_parts=0)
    log.info("[pdf_text] %s: %s", params.collection_dataset, json.dumps(counts, sort_keys=True))
    return counts
