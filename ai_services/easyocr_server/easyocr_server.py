"""EasyOCR over HTTP, the GPU half of the OCR tier.

Contract
--------
``POST /ocr``   ``{"image_b64": ..., "languages": "en+ro"}``
                -> ``{"text", "confidence", "engine", "languages", "run_time_ms",
                      "words": [...]}``
``GET /health`` -> ``{"status", "engine", "languages_available", "languages_supported",
                      "failed_downloads", ...}``

Byte-for-byte the same contract as ``main_services/ocr_tesseract``, because
``tasks/ocr_client.py`` builds one request shape and posts it to the engine that the
automatic OCR plan chose. It parses `psm` off the request and ignores it: page segmentation is
a Tesseract concept with no EasyOCR equivalent, and rejecting a field the shared client
always sends would make the two engines un-substitutable at the call site for no gain.

Failures name their cause
-------------------------
A failure answers ``{"detail": {"stage", "upstream_status", "cause", "page", "message"}}``,
as the Tesseract service does. Two causes belong to the image: `undecodable_image` (422) and
`image_too_large` (413, with `limit` as ``name=value``). Every other cause belongs to the
service: `bad_request`, `model_missing` and `language_set_unusable` (400), `reader_unavailable`
for a Reader that cannot be built and `engine_failed` (500), and `busy` (503).

Why the concurrency is one, and why it is enforced here
------------------------------------------------------
Two concurrent ``readtext`` calls in a single process park every thread in
``futex_wait`` while heartbeats keep flowing. A live process making no progress, which
is the one failure a heartbeat pump cannot see. That is why OCR is a service and not a
subprocess in the worker, and it is equally true inside this service: the bounded pool
below is what makes the deadlock unreachable rather than an optimisation. Raising
``OCR_CONCURRENCY`` above 1 reintroduces it.

Backpressure is explicit: a bounded pool, a capped queue, and `503` + `Retry-After` when
the queue is full. The client maps that to a *retryable* Temporal error, so a busy OCR
tier slows the pipeline down instead of filling `processing_errors` with noise.

Readers are cached per language set
-----------------------------------
Building an EasyOCR ``Reader`` loads a detection and a recognition network onto the GPU
and costs seconds. A dataset OCRs thousands of pages against the same language set, so
the readers are cached; the cache is bounded because each entry holds GPU memory, and
`languages` is caller-supplied. An unbounded map keyed on it is a memory leak with a
remote trigger.
"""

import base64
import binascii
import io
import logging
import struct
import os
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from typing import List

import numpy as np
from fastapi import FastAPI, HTTPException, Response
from PIL import Image
from pydantic import BaseModel, Field

import gpu_key
from language_groups import installed_languages, loadable_languages

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger("easyocr_server")

#: Hard ceiling on one decoded image. Bigger than any page render we produce, small
#: enough that a malformed request cannot exhaust memory.
OCR_MAX_IMAGE_BYTES = int(os.getenv("OCR_MAX_IMAGE_BYTES", str(64 * 1024 * 1024)))

#: See the module docstring: 1 is a correctness bound, not a throughput setting.
OCR_CONCURRENCY = int(os.getenv("OCR_CONCURRENCY", "1"))

#: How many requests may wait for a slot before the service starts shedding load.
OCR_QUEUE_DEPTH = int(os.getenv("OCR_QUEUE_DEPTH", "8"))

#: How many distinct language sets keep a warm Reader. Each one holds GPU memory.
OCR_READER_CACHE_SIZE = int(os.getenv("OCR_READER_CACHE_SIZE", "3"))

#: Where the model weights live. The compose overlay bind-mounts a host folder here, so
#: a reset that preserves caches also preserves these. The mount hides the weights that
#: the image has at this path, so the server copies them in from EASYOCR_BAKED_DIR.
EASYOCR_MODEL_DIR = os.getenv("EASYOCR_MODEL_DIR", "/root/.EasyOCR")

#: A copy of the baked weights outside the mount path. Empty or absent means no copy.
EASYOCR_BAKED_DIR = os.getenv("EASYOCR_BAKED_DIR", "")


def copy_baked_weights(baked_dir: str, model_dir: str) -> int:
    """Copy each file under ``baked_dir`` into ``model_dir`` when it is absent there.

    Returns the count of files copied. A file that exists in ``model_dir`` is never
    overwritten, so a second start copies 0 files. Each file is written under a
    temporary name and then renamed. A start that stops during a copy thus leaves no
    partial file with the final name. A copy error raises ``RuntimeError`` with the
    path, and the server does not start.
    """
    import shutil

    if not baked_dir or not os.path.isdir(baked_dir):
        return 0
    copied = 0
    for root, _dirs, files in os.walk(baked_dir):
        relative = os.path.relpath(root, baked_dir)
        target_root = os.path.normpath(os.path.join(model_dir, relative))
        for name in files:
            source = os.path.join(root, name)
            target = os.path.join(target_root, name)
            if os.path.lexists(target):
                continue
            partial = target + ".partial"
            try:
                os.makedirs(target_root, exist_ok=True)
                shutil.copyfile(source, partial)
                os.replace(partial, target)
            except OSError as error:
                raise RuntimeError(
                    "cannot copy baked EasyOCR weight %s to %s: %s" % (source, target, error)
                ) from error
            copied += 1
    return copied


# This runs when uvicorn imports the module, before the app serves. A copy error stops
# the import, so the container exits and its health check never passes.
log.info(
    "copied %d baked EasyOCR weight files from %r to %r",
    copy_baked_weights(EASYOCR_BAKED_DIR, EASYOCR_MODEL_DIR),
    EASYOCR_BAKED_DIR,
    EASYOCR_MODEL_DIR,
)

CONFIG_FINGERPRINT = os.getenv("HOOVER4_CONFIG_FINGERPRINT", "")

#: Pillow refuses an image with more pixels than this as a decompression bomb.
MAX_IMAGE_PIXELS = 2 * (Image.MAX_IMAGE_PIXELS or 0)
#: The causes that belong to the image. Another request with the same bytes gets the same answer.
UNDECODABLE_IMAGE = "undecodable_image"
IMAGE_TOO_LARGE = "image_too_large"


def failure(status: int, cause: str, message: str, limit: str = "", headers=None) -> HTTPException:
    """An error answer that names the stage, the status, the cause and the page."""
    detail = {"stage": "ocr", "upstream_status": status, "cause": cause, "page": None, "message": message}
    if limit:
        detail["limit"] = limit
    return HTTPException(status_code=status, detail=detail, headers=headers)


class ImageRejected(Exception):
    """The decoder refused the image. `cause` is `undecodable_image` or `image_too_large`."""

    def __init__(self, cause: str, message: str, limit: str = ""):
        super().__init__(message)
        self.cause, self.limit = cause, limit


def decode_rgb(image_bytes: bytes):
    """The image as an RGB array. Bytes that Pillow cannot decode raise `ImageRejected`.

    The bytes are in memory, so an `OSError` here is a decode error and not an error of the
    operating system.
    """
    try:
        with Image.open(io.BytesIO(image_bytes)) as handle:
            # EasyOCR takes RGB. A palette or CMYK scan otherwise reaches it as the wrong
            # channel count and fails inside the detector.
            return np.array(handle.convert("RGB"))
    except Image.DecompressionBombError as exc:
        raise ImageRejected(IMAGE_TOO_LARGE, str(exc), "image_pixels=%d" % MAX_IMAGE_PIXELS)
    except (OSError, SyntaxError, ValueError, EOFError, IndexError, struct.error) as exc:
        raise ImageRejected(UNDECODABLE_IMAGE, "the image cannot be decoded: %s" % exc)


app = FastAPI(title="hoover4 easyocr", version="1.0")
# Every route except /health needs the GPU key (gpu_key.py). The start stops without it.
gpu_key.install(app)

_pool = ThreadPoolExecutor(max_workers=OCR_CONCURRENCY, thread_name_prefix="ocr")
_inflight = threading.Semaphore(OCR_CONCURRENCY + OCR_QUEUE_DEPTH)

_readers: "OrderedDict[tuple, object]" = OrderedDict()
_readers_lock = threading.Lock()

#: The last Reader build error of each language set that is not cached, for /health.
#: A later successful build removes the entry. Bounded, because the key comes from the
#: caller.
FAILED_DOWNLOADS_LIMIT = 20
_failed_downloads: "OrderedDict[str, str]" = OrderedDict()


def _package_languages() -> set:
    """The language codes that the installed easyocr package lists, or an empty set."""
    try:
        from easyocr.config import all_lang_list
    except Exception:
        log.warning("easyocr language list is not importable", exc_info=True)
        return set()
    return set(all_lang_list)


def _record_failed_download(key: tuple, exc: Exception) -> None:
    languages = "+".join(key)
    _failed_downloads.pop(languages, None)
    _failed_downloads[languages] = f"{type(exc).__name__}: {exc}"
    while len(_failed_downloads) > FAILED_DOWNLOADS_LIMIT:
        _failed_downloads.popitem(last=False)


def _use_gpu() -> bool:
    import torch

    return torch.cuda.is_available()


def _split_languages(languages: str) -> List[str]:
    return [code.strip() for code in (languages or "").split("+") if code.strip()]


class ReaderBuildError(RuntimeError):
    """The Reader of a language set could not load or download its models."""


def _get_reader(codes: List[str]):
    """Return a cached ``Reader`` for one language set, building it if needed.

    Held under a lock for the whole build: two requests for a cold language set would
    otherwise construct two Readers and load two copies of the weights onto the card.
    """
    import easyocr

    key = tuple(codes)
    with _readers_lock:
        if key in _readers:
            _readers.move_to_end(key)
            return _readers[key]
        log.info("building EasyOCR reader for %s (gpu=%s)", key, _use_gpu())
        try:
            reader = easyocr.Reader(
                list(codes),
                gpu=_use_gpu(),
                model_storage_directory=EASYOCR_MODEL_DIR,
                user_network_directory=EASYOCR_MODEL_DIR,
                download_enabled=True,
                verbose=False,
            )
        except ValueError:
            # An unknown code or a set of incompatible scripts. The caller gets a 400, and
            # no download was tried.
            raise
        except Exception as exc:
            # A model file that is absent from the cache folder downloads here. A host
            # without internet access fails at this point.
            log.warning("EasyOCR reader for %s failed to build", key, exc_info=True)
            _record_failed_download(key, exc)
            raise ReaderBuildError(f"the models for {'+'.join(key)} could not be loaded or downloaded: {exc}") from exc
        _failed_downloads.pop("+".join(key), None)
        _readers[key] = reader
        while len(_readers) > OCR_READER_CACHE_SIZE:
            evicted, _ = _readers.popitem(last=False)
            log.info("evicted EasyOCR reader for %s", evicted)
        return reader


class OcrRequest(BaseModel):
    image_b64: str = Field(..., description="Base64 of the image bytes, any format Pillow reads")
    languages: str = Field("en", description="+-joined EasyOCR language codes, e.g. en+ro")
    #: Accepted and ignored. Tesseract's page segmentation mode has no EasyOCR
    #: equivalent. Present so both engines take the one request shape ocr_client sends.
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


def _run_easyocr(image_bytes: bytes, codes: List[str]) -> tuple:
    """Return ``(text, mean_confidence, words)`` for one image.

    EasyOCR reports one box per recognised *line*, not per word, and gives it a free
    quadrilateral rather than a rectangle. Both are normalised here (the box is reduced
    to its bounding rectangle and the line is emitted as a single ``words`` entry), so
    that a consumer can score an EasyOCR variant against a Tesseract one without knowing
    which engine produced it.
    """
    image = decode_rgb(image_bytes)
    reader = _get_reader(codes)
    detections = reader.readtext(image, detail=1, paragraph=False)

    words: List[OcrWord] = []
    lines: List[str] = []
    for box, text, confidence in detections:
        text = (text or "").strip()
        if not text:
            continue
        xs = [int(point[0]) for point in box]
        ys = [int(point[1]) for point in box]
        left, top = min(xs), min(ys)
        words.append(OcrWord(
            text=text,
            # EasyOCR scores 0..1; Tesseract's TSV scores 0..100. The stored variants are
            # compared against each other, so they have to be on one scale.
            confidence=float(confidence) * 100.0,
            left=left, top=top,
            width=max(xs) - left, height=max(ys) - top,
        ))
        lines.append(text)

    text = "\n".join(lines)
    confidence = sum(w.confidence for w in words) / len(words) if words else 0.0
    return text, confidence, words


@app.get("/health")
def health():
    """Reports what this instance can actually do, not what it was asked to do.

    `gpu` is read from torch rather than from the env: a container that lost its device
    injection still starts and still OCRs, only ~20x slower, and this is the one place
    that shows it before a dataset takes a day.
    """
    try:
        import easyocr  # noqa: F401
        gpu = _use_gpu()
        status = "healthy"
    except Exception:
        log.warning("easyocr is not importable", exc_info=True)
        gpu = False
        status = "unhealthy"
    known = _package_languages()
    return {
        "status": status,
        "engine": "easyocr",
        # The codes whose weights the image holds. These work without internet access.
        "languages_available": [code for code in loadable_languages() if code in known],
        # The installed groups (language_groups.py). The planner reads this list, and it
        # is part of the identity of each automatic OCR plan.
        "languages_supported": [code for code in installed_languages() if code in known],
        "failed_downloads": [
            {"languages": languages, "error": error}
            for languages, error in list(_failed_downloads.items())
        ],
        "gpu": gpu,
        "readers_warm": [list(key) for key in _readers],
        "concurrency": OCR_CONCURRENCY,
        "queue_depth": OCR_QUEUE_DEPTH,
        "max_image_bytes": OCR_MAX_IMAGE_BYTES,
        # The limits that an `image_too_large` answer names.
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
        try:
            image_bytes = base64.b64decode(request.image_b64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise failure(400, "bad_request", f"image_b64 is not valid base64: {exc}")

        if not image_bytes:
            raise failure(400, "bad_request", "image_b64 decoded to zero bytes")
        if len(image_bytes) > OCR_MAX_IMAGE_BYTES:
            raise failure(413, IMAGE_TOO_LARGE, f"image is {len(image_bytes)} bytes, limit is {OCR_MAX_IMAGE_BYTES}",
                          f"image_bytes={OCR_MAX_IMAGE_BYTES}")

        codes = _split_languages(request.languages)
        if not codes:
            raise failure(400, "bad_request", "languages is empty")
        unusable = sorted(set(codes) - set(loadable_languages()))
        if unusable:
            raise failure(400, "model_missing", f"the image has no models for {'+'.join(unusable)}")

        started = time.time()
        try:
            text, confidence, words = _pool.submit(_run_easyocr, image_bytes, codes).result()
        except ImageRejected as exc:
            raise failure(413 if exc.cause == IMAGE_TOO_LARGE else 422, exc.cause, f"easyocr failed: {exc}",
                          exc.limit)
        except ValueError as exc:
            # EasyOCR raises this for a language set it cannot build a Reader for (codes
            # from incompatible scripts, or a code it does not know). The fix is a
            # settings change, not a retry, so it must not look retryable.
            raise failure(400, "language_set_unusable", f"unusable language set {codes}: {exc}")
        except ReaderBuildError as exc:
            # The service cannot build the Reader. Another image gets the same answer.
            raise failure(500, "reader_unavailable", str(exc))
        except Exception as exc:
            raise failure(500, "engine_failed", f"easyocr failed: {exc}")

        return OcrResponse(
            text=text,
            confidence=confidence,
            engine="easyocr",
            languages=request.languages,
            run_time_ms=int((time.time() - started) * 1000),
            words=words,
        )
    finally:
        _inflight.release()
