"""Tesseract OCR over HTTP, the CPU twin of the GPU EasyOCR service.

Why this is a service and not a subprocess in the worker
-------------------------------------------------------
OCR is not in the worker image, on purpose. Two reasons, both learned the hard way:

* **`tesseract-ocr-eng` inside the worker made native Tika OCR scanned PDFs
  implicitly**, producing text attributed to `extractous` that nobody asked for and
  nobody could turn off per dataset. Removing the binary makes that parser inert, and
  the same text comes back through here as its own attributed variant instead.
* **EasyOCR in-process deadlocked the worker.** Two concurrent `readtext` calls in one
  process parked all 91 threads in `futex_wait` with heartbeats still flowing. A live
  thread making no progress, which is the one failure the heartbeat pump cannot see.
  A bounded pool behind an HTTP boundary is what stops that from being possible.

Contract
--------
``POST /ocr``   ``{"image_b64": ..., "languages": "eng+ron"}``
                -> ``{"text", "confidence", "engine", "languages", "run_time_ms",
                      "words": [...]}``
``POST /detect`` ``{"image_b64": ...}``
                -> ``{"has_text", "box_count", "confident_boxes", "script", "model", "text",
                      "run_time_ms"}``
``GET /health`` -> ``{"status", "engine", "languages_available", ...}``

The request is JSON with base64 rather than multipart because the client
(`tasks/remote.py`) speaks JSON and carries the timeout, fallback and circuit-breaker
contract with it. That costs 33% on the wire for a payload that is bounded at
``OCR_MAX_IMAGE_BYTES`` anyway; PDFs never come through here, they go to the
OCR'd-PDF service.

A failure answers ``{"detail": {"stage", "upstream_status", "cause", "page", "message"}}``
(`failure`). Two causes belong to the image: `undecodable_image` (422, the decoder refused the
bytes) and `image_too_large` (413, with `limit`, the configured limit as ``name=value``). Every
other cause belongs to the service: `model_missing` and `bad_request` (400), `engine_failed`,
`detector_failed` and `os_error` (500), `timeout` (504) and `busy` (503).

Backpressure is explicit: a bounded worker pool, a capped queue, and `503` +
`Retry-After` when the queue is full. The client maps that to a *retryable* Temporal
error rather than a failure, so a busy OCR tier slows the pipeline down instead of
filling `processing_errors` with noise.
"""

import base64
import binascii
import io
import struct
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from typing import List

import anyio.to_thread
import cv2
from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel, Field
from PIL import Image

import text_detection

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger("ocr_tesseract")

#: Hard ceiling on one decoded image. Bigger than any page render we produce, small
#: enough that a malformed request cannot exhaust memory.
OCR_MAX_IMAGE_BYTES = int(os.getenv("OCR_MAX_IMAGE_BYTES", str(64 * 1024 * 1024)))

#: Tesseract is CPU-bound and already uses several threads per page. More concurrency
#: than this trades throughput for latency on every request at once.
OCR_CONCURRENCY = int(os.getenv("OCR_CONCURRENCY", "2"))

#: How many requests may wait for a slot before the service starts shedding load.
OCR_QUEUE_DEPTH = int(os.getenv("OCR_QUEUE_DEPTH", "8"))

#: Wall-clock ceiling for one tesseract invocation. A wedged child is the one failure
#: an HTTP boundary does not fix by itself.
OCR_SUBPROCESS_TIMEOUT_S = float(os.getenv("OCR_SUBPROCESS_TIMEOUT_S", "300"))

#: Threads for `def` handlers. A request holds one thread from its admission check to its
#: answer, so the limit covers every admitted request and leaves 4 for other handlers.
#: AnyIO's default is 40, below the admission of a large deployment.
HTTP_THREADS = OCR_CONCURRENCY + OCR_QUEUE_DEPTH + 4

#: Pillow refuses an image with more pixels than this as a decompression bomb.
MAX_IMAGE_PIXELS = 2 * (Image.MAX_IMAGE_PIXELS or 0)

#: The causes that belong to the image. Another request with the same bytes gets the same answer.
UNDECODABLE_IMAGE = "undecodable_image"
IMAGE_TOO_LARGE = "image_too_large"

CONFIG_FINGERPRINT = os.getenv("HOOVER4_CONFIG_FINGERPRINT", "")


@asynccontextmanager
async def lifespan(_app):
    """Raise the thread limit of `def` handlers to the admission of this service."""
    anyio.to_thread.current_default_thread_limiter().total_tokens = HTTP_THREADS
    yield


app = FastAPI(title="hoover4 tesseract OCR", version="1.0", lifespan=lifespan)

_pool = ThreadPoolExecutor(max_workers=OCR_CONCURRENCY, thread_name_prefix="ocr")
_inflight = threading.Semaphore(OCR_CONCURRENCY + OCR_QUEUE_DEPTH)


def failure(status: int, cause: str, message: str, stage: str = "ocr", limit: str = "",
            headers=None) -> HTTPException:
    """An error answer that names the stage, the status, the cause and the page."""
    detail = {"stage": stage, "upstream_status": status, "cause": cause, "page": None, "message": message}
    if limit:
        detail["limit"] = limit
    return HTTPException(status_code=status, detail=detail, headers=headers)


class ImageRejected(Exception):
    """The decoder refused the image. `cause` is `undecodable_image` or `image_too_large`."""

    def __init__(self, cause: str, message: str, limit: str = ""):
        super().__init__(message)
        self.cause, self.limit = cause, limit


def rejection(exc: ImageRejected, stage: str) -> HTTPException:
    status = 413 if exc.cause == IMAGE_TOO_LARGE else 422
    return failure(status, exc.cause, str(exc), stage, exc.limit)


def decoder_rejection(image_bytes: bytes):
    """The `ImageRejected` of bytes that Pillow cannot decode, or None for a decodable image.

    The bytes are in memory, so an `OSError` here is a decode error and not an error of the
    operating system.
    """
    try:
        with Image.open(io.BytesIO(image_bytes)) as image:
            image.load()
    except Image.DecompressionBombError as exc:
        return ImageRejected(IMAGE_TOO_LARGE, str(exc), "image_pixels=%d" % MAX_IMAGE_PIXELS)
    except (OSError, SyntaxError, ValueError, EOFError, IndexError, struct.error) as exc:
        return ImageRejected(UNDECODABLE_IMAGE, "the image cannot be decoded: %s" % exc)
    return None


class OcrRequest(BaseModel):
    image_b64: str = Field(..., description="Base64 of the image bytes, any format Leptonica reads")
    languages: str = Field("eng", description="+-joined Tesseract language codes, e.g. eng+ron")
    #: Page segmentation mode. 3 (fully automatic, no OSD) is Tesseract's own default and
    #: the right choice for document scans; exposed so the caller can override per file.
    psm: int = Field(3, ge=0, le=13)


class OcrWord(BaseModel):
    text: str
    confidence: float
    left: int
    top: int
    width: int
    height: int


class OcrResponse(BaseModel):
    text: str
    confidence: float
    engine: str
    languages: str
    run_time_ms: int
    words: List[OcrWord]


def _available_languages() -> List[str]:
    try:
        res = subprocess.run(["tesseract", "--list-langs"], capture_output=True,
                             stdin=subprocess.DEVNULL, timeout=30)
        lines = (res.stdout or b"").decode("utf-8", "ignore").splitlines()
        # First line is a header ("List of available languages...").
        return sorted(line.strip() for line in lines[1:] if line.strip())
    except Exception:
        log.warning("could not list tesseract languages", exc_info=True)
        return []


_LANGUAGES = _available_languages()


def _run_tesseract(image_bytes: bytes, languages: str, psm: int) -> tuple:
    """Return ``(text, mean_confidence, words)`` for one image.

    Uses the TSV output rather than plain text because the per-word confidence is what
    lets several language variants of the same image be scored against each other and a
    winner marked. Storing every variant is only useful if they can be compared.

    When tesseract fails, Pillow reads the bytes. When Pillow cannot decode them either, the
    function raises `ImageRejected`. Else it raises `RuntimeError` with the tesseract error.
    """
    with tempfile.TemporaryDirectory(prefix="ocr_") as work:
        src = os.path.join(work, "input")
        with open(src, "wb") as handle:
            handle.write(image_bytes)

        cmd = ["tesseract", src, "stdout", "-l", languages, "--psm", str(psm), "tsv"]
        started = time.monotonic()
        res = subprocess.run(cmd, capture_output=True, stdin=subprocess.DEVNULL,
                             timeout=OCR_SUBPROCESS_TIMEOUT_S)
        if (res.returncode != 0 and image_bytes.startswith(b"\xff\xd8")
                and b"pixReadStreamJpeg" in (res.stderr or b"")):
            # Pillow can decode some JPEG scan headers that Leptonica rejects.
            try:
                with Image.open(io.BytesIO(image_bytes)) as image:
                    image.load()
                    if image.mode not in ("RGB", "L"):
                        image = image.convert("RGB")
                    image.save(src, format="PNG")
            except (OSError, ValueError, Image.DecompressionBombError):
                pass
            else:
                remaining = OCR_SUBPROCESS_TIMEOUT_S - (time.monotonic() - started)
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(cmd, OCR_SUBPROCESS_TIMEOUT_S)
                res = subprocess.run(cmd, capture_output=True, stdin=subprocess.DEVNULL,
                                     timeout=remaining)
        if res.returncode != 0:
            stderr = (res.stderr or b"").decode("utf-8", "ignore")[:500]
            rejected = decoder_rejection(image_bytes)
            if rejected is not None:
                raise ImageRejected(rejected.cause, f"tesseract failed ({res.returncode}): {stderr}",
                                    rejected.limit)
            raise RuntimeError(f"tesseract failed ({res.returncode}): {stderr}")

        tsv = (res.stdout or b"").decode("utf-8", "ignore")

    words: List[OcrWord] = []
    lines: List[List[str]] = []
    for row in tsv.splitlines()[1:]:
        parts = row.split("\t")
        if len(parts) < 12:
            continue
        text = parts[11].strip()
        if not text:
            continue
        try:
            confidence = float(parts[10])
        except ValueError:
            continue
        # -1 marks a layout row (block/paragraph/line), not a recognised word.
        if confidence < 0:
            continue
        words.append(OcrWord(
            text=text, confidence=confidence,
            left=int(parts[6]), top=int(parts[7]),
            width=int(parts[8]), height=int(parts[9]),
        ))
        # Group by (block, paragraph, line) so the reconstructed text keeps its layout
        # instead of becoming one word per line.
        key = (parts[2], parts[3], parts[4])
        if lines and lines[-1][0] == key:
            lines[-1][1].append(text)
        else:
            lines.append([key, [text]])

    text = "\n".join(" ".join(words_of_line) for _, words_of_line in lines)
    confidence = sum(w.confidence for w in words) / len(words) if words else 0.0
    return text, confidence, words


class DetectRequest(BaseModel):
    image_b64: str = Field(..., description="Base64 of the image bytes, any format Pillow reads")


class DetectResponse(BaseModel):
    has_text: bool
    box_count: int
    confident_boxes: int
    script: str
    model: str
    text: str
    run_time_ms: int


def _read_page(page, model: str) -> str:
    """Read one stack of lines with one Tesseract script model."""
    png = cv2.imencode(".png", page)[1].tobytes()
    result = subprocess.run(
        ["tesseract", "stdin", "stdout", "-l", model, "--oem", "1", "--psm", "6"],
        input=png, capture_output=True, timeout=OCR_SUBPROCESS_TIMEOUT_S,
    )
    if result.returncode != 0:
        raise RuntimeError((result.stderr or b"").decode("utf-8", "ignore")[-400:])
    return (result.stdout or b"").decode("utf-8", "replace").strip()


def _decoded_request_image(image_b64: str, stage: str = "ocr") -> bytes:
    try:
        image_bytes = base64.b64decode(image_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise failure(400, "bad_request", f"image_b64 is not valid base64: {exc}", stage)
    if not image_bytes:
        raise failure(400, "bad_request", "image_b64 decoded to zero bytes", stage)
    if len(image_bytes) > OCR_MAX_IMAGE_BYTES:
        raise failure(413, IMAGE_TOO_LARGE, f"image is {len(image_bytes)} bytes, limit is {OCR_MAX_IMAGE_BYTES}",
                      stage, f"image_bytes={OCR_MAX_IMAGE_BYTES}")
    return image_bytes


def _detect(image_bytes: bytes):
    """Decode the image, then run the detection chain. A decode failure raises `ImageRejected`."""
    rejected = decoder_rejection(image_bytes)
    if rejected is not None:
        raise rejected
    return text_detection.detect(image_bytes, _read_page, _LANGUAGES)


@app.post("/detect", response_model=DetectResponse)
def detect(request: DetectRequest):
    """Report text presence and the script, and read a sample for language identification."""
    if not _inflight.acquire(blocking=False):
        raise failure(503, "busy", "OCR queue is full", "detect", headers={"Retry-After": "5"})
    try:
        image_bytes = _decoded_request_image(request.image_b64, "detect")
        started = time.time()
        try:
            found = _pool.submit(_detect, image_bytes).result()
        except ImageRejected as exc:
            raise rejection(exc, "detect")
        except subprocess.TimeoutExpired:
            raise failure(504, "timeout", "tesseract timed out", "detect")
        except RuntimeError as exc:
            raise failure(500, "engine_failed", str(exc), "detect")
        except OSError as exc:
            raise failure(500, "os_error", str(exc), "detect")
        except Exception as exc:
            raise failure(500, "detector_failed", f"{type(exc).__name__}: {exc}", "detect")
        return DetectResponse(has_text=found.has_text, box_count=found.box_count,
                              confident_boxes=found.confident_boxes, script=found.script,
                              model=found.model, text=found.text,
                              run_time_ms=int((time.time() - started) * 1000))
    finally:
        _inflight.release()


@app.get("/health")
async def health():
    """Reports what this instance can actually do, not what it was asked to do.

    An `async` handler, so it answers while every handler thread serves an admitted
    request.

    `languages_available` is read from tesseract itself: a dataset configured for a
    language whose traineddata is not installed fails per file, and this is the only
    place that mismatch is visible before it does.
    """
    return {
        "status": "healthy" if shutil.which("tesseract") and _LANGUAGES else "unhealthy",
        "engine": "tesseract",
        "languages_available": _LANGUAGES,
        "concurrency": OCR_CONCURRENCY,
        "queue_depth": OCR_QUEUE_DEPTH,
        "http_threads": HTTP_THREADS,
        "max_image_bytes": OCR_MAX_IMAGE_BYTES,
        # The limits that an `image_too_large` answer names. The worker compares them with
        # the limit of a stored terminal error.
        "limits": {"image_bytes": OCR_MAX_IMAGE_BYTES, "image_pixels": MAX_IMAGE_PIXELS},
        "config_fingerprint": CONFIG_FINGERPRINT,
    }


@app.post("/ocr", response_model=OcrResponse)
def ocr(request: OcrRequest, response: Response):
    if not _inflight.acquire(blocking=False):
        # Shed load rather than queue without bound. The client turns this into a
        # retryable Temporal error, so the work is rescheduled rather than lost.
        raise failure(503, "busy", "OCR queue is full", headers={"Retry-After": "5"})
    try:
        image_bytes = _decoded_request_image(request.image_b64)

        missing = [code for code in request.languages.split("+")
                   if code and _LANGUAGES and code not in _LANGUAGES]
        if missing:
            # A clear 400 beats a tesseract error buried in stderr: the fix is an image
            # rebuild or a settings change, not a retry.
            raise failure(400, "model_missing", f"language(s) {missing} not installed; available: {_LANGUAGES}")

        started = time.time()
        try:
            text, confidence, words = _pool.submit(
                _run_tesseract, image_bytes, request.languages, request.psm
            ).result()
        except ImageRejected as exc:
            raise rejection(exc, "ocr")
        except subprocess.TimeoutExpired:
            raise failure(504, "timeout", "tesseract timed out")
        except RuntimeError as exc:
            # The image decodes, so the failure belongs to tesseract or its models.
            raise failure(500, "engine_failed", str(exc))
        except OSError as exc:
            raise failure(500, "os_error", str(exc))

        return OcrResponse(
            text=text,
            confidence=confidence,
            engine="tesseract",
            languages=request.languages,
            run_time_ms=int((time.time() - started) * 1000),
            words=words,
        )
    finally:
        _inflight.release()
