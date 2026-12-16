"""The OCR detection stage: text presence, script and language of images and OCR pages.

The stage stores evidence for automatic routing and search attributes.
An image takes one row. Each eligible PDF page takes one row.
Requests use bounded page batches and retain completed detection rows.
An image under the OCR size gate stores a successful negative row.
The update step selects missing current-version page identities.

Each row has a `status`:

- `rendered`: the page or the image was read, and the row holds the detection result.
- `render_failed`: `pdftoppm` ended with an error code for the page. The row has no text and
  `model` `render_failed`. The page is covered, so the update step does not select it again.
  Automatic OCR keeps the earlier text of the page, or ends the file with a terminal error.
- `rejected`: the service refused the image (413 or 422). The row has no text and `model`
  `undecodable`. `cause` names the typed cause of the service: `undecodable_image`, or
  `image_too_large` with the limit in `size_limit` (`engine/name=value`). An earlier service
  answers without a cause, and the row keeps an empty `cause`. A typed service cause (a
  timeout, an operating system error, a missing model) stores no row and raises.

A row written before the column has an empty status, which means unknown. A failed page
does not stop its file: the loop stores it and continues with the next page. A render
timeout, a `pdftoppm` stopped by a signal (for example the kernel out-of-memory killer) or a
service failure stores the rows of the pages before it, and the page stays
missing, so a later run examines it again. An explicit retry (`again`) examines the
`render_failed` and `rejected` pages again and keeps the other rows.

"""

import logging
import os
import subprocess

from tasks import sandbox
import tempfile
import time
from typing import List, Optional, Sequence

from temporalio import activity

from tasks.document_language import detected_language
from tasks.heartbeat import with_heartbeat
from tasks.ocr_client import detect_text, engine_configured
from tasks.P3_parse_files.batch_runner import BatchFile, BatchResult, StageBatchParams, run_batch
from tasks.P3_parse_files.image_loader import image_dimensions
from tasks.task_timing import SkippedOutcome
from tasks.text_sources import ENGINE_TESSERACT, MIN_OCR_IMAGE_PX

log = logging.getLogger(__name__)

#: The logical version of the stage output. `STAGE_VERSIONS["ocr_detection"]` reads it.
OCR_DETECTION_VERSION = 4
#: The workflow patch that runs the stage in a new group.
OCR_DETECTION_PATCH = "ocr-detection"
#: The retained legacy sample limit. Automatic routing examines every eligible page.
MAX_DETECTED_PAGES = 100
#: The render resolution of a PDF page. It matches the OCR render.
RENDER_DPI = 200
RENDER_TIMEOUT_SECONDS = 120

KIND_IMAGE = "image"
#: The `model` of a row for an image that the service cannot decode. The row has no text, so
#: the update step selects it no more and OCR sends no request. A retry sends the same bytes.
UNDECODABLE = "undecodable"
#: The `model` of a row for a page that did not render. It equals `ocr_recovery.RENDER_FAILED`.
RENDER_FAILED = "render_failed"
#: The `status` values of a row.
STATUS_RENDERED, STATUS_RENDER_FAILED, STATUS_REJECTED = "rendered", "render_failed", "rejected"


class NotDetectable(RuntimeError):
    """The page cannot be rendered. Another try uses the same file.

    `pages` lists the pages of the file that did not render, when the caller knows them.
    """

    def __init__(self, message: str, pages: Sequence[int] = ()):
        super().__init__(message)
        self.pages = list(pages)


def spaced_pages(pages: Sequence[int], limit: int = MAX_DETECTED_PAGES) -> List[int]:
    """At most `limit` evenly spaced values of `pages`, with the first value kept."""
    if len(pages) <= limit:
        return list(pages)
    step = len(pages) / limit
    return [pages[int(index * step)] for index in range(limit)]


def _row(collection_dataset: str, file_hash: str, kind: str, page: int, found: Optional[dict]) -> dict:
    """The row of one detection answer. `None` or a `rejection` (`detect_text`) gives a `rejected` row."""
    if found is None or "rejection" in found:
        found = found or {}
        return dict(collection_dataset=collection_dataset, hash=file_hash, source_kind=kind, page_id=page,
                    detector_version=OCR_DETECTION_VERSION, has_text=0, box_count=0, script="",
                    model=UNDECODABLE, language="und", run_time_ms=0, status=STATUS_REJECTED,
                    cause=found.get("rejection", ""), size_limit=found.get("size_limit", ""))
    from tasks.automatic_ocr import LANGUAGE_SCRIPTS

    script, model = found.get("script") or "", found.get("model") or ""
    language = detected_language(model, found.get("text") or "")
    if not script:
        # The service reads an unresolved page with the Latin model. Only an identified
        # Latin-script language confirms that sample.
        if LANGUAGE_SCRIPTS.get(language) == "Latin":
            script, model = "Latin", "Latin"
        else:
            language = "und"
    return dict(collection_dataset=collection_dataset, hash=file_hash, source_kind=kind, page_id=page,
                detector_version=OCR_DETECTION_VERSION, has_text=1 if found.get("has_text") else 0,
                box_count=int(found.get("box_count") or 0), script=script, model=model, language=language,
                run_time_ms=int(found.get("run_time_ms") or 0), status=STATUS_RENDERED, cause="", size_limit="")


def render_failed_row(collection_dataset: str, file_hash: str, kind: str, page: int) -> dict:
    """The row of a PDF page that did not render. It has no text and does not vote."""
    return dict(collection_dataset=collection_dataset, hash=file_hash, source_kind=kind, page_id=page,
                detector_version=OCR_DETECTION_VERSION, has_text=0, box_count=0, script="",
                model=RENDER_FAILED, language="und", run_time_ms=0, status=STATUS_RENDER_FAILED, cause="",
                size_limit="")


def store_rows(client, rows: List[dict]) -> None:
    """Write the rows of one file through the parser insert buffer of the current stage."""
    import pyarrow as pa

    from database.clickhouse import insert_parser_arrow

    types = {"page_id": pa.uint32(), "detector_version": pa.uint16(), "has_text": pa.uint8(),
             "box_count": pa.uint32(), "run_time_ms": pa.uint32()}
    insert_parser_arrow(client, "ocr_detection", pa.table(
        {key: pa.array([row[key] for row in rows], type=types.get(key, pa.string())) for key in rows[0]}))
    from tasks.P3_parse_files.insert_batch import current_batch
    batch = current_batch()
    if batch is not None:
        batch.flush()
        if batch.index in batch.errors:
            raise batch.errors[batch.index]


def image_rows(collection_dataset: str, file_hash: str, image_bytes: bytes) -> List[dict]:
    """The row of one image. An image under the OCR size gate sends no request."""
    size = image_dimensions(image_bytes) if image_bytes else None
    if not image_bytes or (size is not None and min(size) < MIN_OCR_IMAGE_PX):
        return [_row(collection_dataset, file_hash, KIND_IMAGE, 1, {"has_text": False})]
    return [_row(collection_dataset, file_hash, KIND_IMAGE, 1, detect_text(image_bytes))]


def render_page(path: str, page: int) -> Optional[bytes]:
    """Render one JPEG page.

    Raise `NotDetectable` when `pdftoppm` ends with an error code or writes no image. Raise a
    retryable `RuntimeError` after a timeout or when a signal stops `pdftoppm`, because the
    cause is the worker and not the file.
    """
    with tempfile.TemporaryDirectory(prefix="hoover4-ocr-detection-") as folder:
        out = os.path.join(folder, "page")
        try:
            result = sandbox.run(
                ["pdftoppm", "-r", str(RENDER_DPI), "-f", str(page), "-l", str(page), "-jpeg",
                 "-jpegopt", "quality=88", "-singlefile", path, out],
                capture_output=True, timeout=RENDER_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            log.warning("[P3] page %d render timed out for OCR detection: %s", page, path)
            raise RuntimeError(f"OCR detection render timed out for page {page}")
        if result.returncode < 0:
            log.warning("[P3] page %d render stopped by signal %d for OCR detection: %s", page, -result.returncode, path)
            raise RuntimeError(f"OCR detection render of page {page} stopped by signal {-result.returncode}")
        if result.returncode != 0 or not os.path.exists(out + ".jpg"):
            log.warning("[P3] page %d render failed for OCR detection: %s", page, path)
            raise NotDetectable(f"OCR detection render failed for page {page}")
        with open(out + ".jpg", "rb") as handle:
            return handle.read()


def pdf_rows(collection_dataset: str, file_hash: str, kind: str, path: str, pages: Sequence[int],
             failed: Optional[List[int]] = None, rows: Optional[List[dict]] = None) -> List[dict]:
    """Return one detection row for each requested PDF page.

    Without `failed`, the first page that does not render raises `NotDetectable`. With a
    list, that page is added to it, it gets a `render_failed` row, and the next pages
    continue. With `rows`, the rows are appended to that list, so the caller keeps the rows
    of the earlier pages when a later page raises.
    """
    rows = [] if rows is None else rows
    for page in pages:
        try:
            rendered = render_page(path, page)
            if not rendered:
                raise NotDetectable(f"OCR detection render returned no image for page {page}", [page])
        except NotDetectable:
            if failed is None:
                raise
            failed.append(page)
            rows.append(render_failed_row(collection_dataset, file_hash, kind, page))
            continue
        rows.append(_row(collection_dataset, file_hash, kind, page, detect_text(rendered)))
    return rows


def stored_pdf_pages(client, collection_dataset: str, file_hash: str, kind: str) -> List[int]:
    rows = client.query(
        "SELECT ocr_pages FROM ocr_page_needs FINAL WHERE collection_dataset = {cd:String} "
        "AND hash = {h:String} AND source_kind = {k:String} LIMIT 1",
        parameters={"cd": collection_dataset, "h": file_hash, "k": kind}).result_rows
    return list(rows[0][0]) if rows else []


def already_detected(client, collection_dataset: str, file_hash: str) -> bool:
    rows = client.query(
        "SELECT count() FROM ocr_detection WHERE collection_dataset = {cd:String} AND hash = {h:String} "
        "AND detector_version = {v:UInt16}",
        parameters={"cd": collection_dataset, "h": file_hash, "v": OCR_DETECTION_VERSION}).result_rows
    return bool(rows and rows[0][0])


def read_image(client, collection_dataset: str, file_hash: str, path: str) -> bytes:
    """The preview of an uncommon image format, else the original bytes."""
    from tasks.P3_parse_files.image_preview import read_preview_bytes

    preview = read_preview_bytes(client, collection_dataset, file_hash)
    if preview is not None:
        return preview
    with open(path, "rb") as handle:
        return handle.read()


def _detect_file(params: StageBatchParams, file: BatchFile, again: bool = False) -> str | SkippedOutcome:
    """Store the missing detection rows of one source.

    With `again`, the pages whose current row is `render_failed` or `rejected` are examined
    again, and their new rows replace the old ones. A row of the cause `image_too_large` whose
    limit the service no longer reports (`limit_current`) is examined again in every run.
    """
    from database.clickhouse import get_collection_client
    from tasks.P3_parse_files.pdf_parts import source_file

    if not engine_configured(ENGINE_TESSERACT):
        return SkippedOutcome("ocr_detection_skipped_not_configured")
    started = time.time()
    cd = params.collection_dataset
    with get_collection_client(params.collectionname) as client:
        from tasks.automatic_ocr import limit_current
        current = {int(page) for page, size_limit in client.query(
            "SELECT page_id, size_limit FROM ocr_detection FINAL WHERE collection_dataset = {cd:String} "
            "AND hash = {h:String} AND source_kind = {k:String} AND detector_version = {v:UInt16} "
            "AND NOT ({again:UInt8} AND model IN ({failed:String}, {rejected:String}))",
            parameters={"cd": cd, "h": file.item_hash, "k": "image" if "image" in file.routes else file.source_kind,
                        "v": OCR_DETECTION_VERSION, "again": int(again), "failed": RENDER_FAILED,
                        "rejected": UNDECODABLE}).result_rows if limit_current(size_limit)}
        rows = []
        failed: List[int] = []
        if "image" in file.routes:
            if 1 not in current:
                rows = image_rows(cd, file.item_hash, read_image(client, cd, file.item_hash, file.file_path))
                store_rows(client, rows)
        else:
            from tasks.automatic_ocr import PAGE_BATCH
            from tasks.heartbeat import HeartbeatClock
            clock = HeartbeatClock()
            pages = [page for page in stored_pdf_pages(client, cd, file.item_hash, file.source_kind)
                     if page not in current]
            with source_file(client, params, file) as path:
                for start in range(0, len(pages), PAGE_BATCH):
                    clock.beat(f"Detecting OCR pages {start}/{len(pages)}")
                    rows = []
                    try:
                        pdf_rows(cd, file.item_hash, file.source_kind, path, pages[start:start + PAGE_BATCH],
                                 failed, rows)
                    finally:
                        # A timeout or a service failure keeps the rows of the pages before it.
                        if rows:
                            store_rows(client, rows)
    if failed:
        log.warning("[P3] OCR detection of %s: pages %s did not render", file.item_hash, failed)
    log.info("[P3] OCR detection of %s: %d rows in %d ms", file.item_hash, len(rows),
             int((time.time() - started) * 1000))
    return "ocr_detection_ok"


@activity.defn
@with_heartbeat
def detect_ocr_text_batch(params: StageBatchParams) -> BatchResult:
    """Store the detection rows of the images and PDF sources of one group."""
    return run_batch("detect_ocr_text_batch", params.files, key=lambda f: f.item_hash,
                     size=lambda f: f.file_size_bytes, step=lambda f: _detect_file(params, f),
                     task_name="detect_ocr_text")
