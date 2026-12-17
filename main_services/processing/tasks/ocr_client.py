"""Client for the OCR tier: one function per engine, over `tasks.remote`.

Endpoint layout, and why there is no cross-engine fallback
----------------------------------------------------------
Every other capability in this tier degrades from GPU to a CPU twin and records which
one served (`RemoteResult.provider`). OCR deliberately does not, because the provider is
part of the storage key: a variant is `ocr_easyocr_en` or `ocr_tesseract_eng`, and
serving an EasyOCR request from Tesseract would file Tesseract's output under EasyOCR's
name. Worse, Tesseract has already run as its own variant, so the result would be the
same text stored twice under two labels. The fan-out exists to let variants
be *compared*, and this would quietly make two of them identical.

So: an engine that is not configured produces no variant at all, and an engine that is
configured but unreachable raises, is retried by Temporal, and eventually lands in
`processing_errors` where it is visible and re-runnable. Both are correct; substituting is
not.

Within one engine, `tasks.remote` still applies in full, connect timeout, circuit
breaker, and a second endpoint for that same engine if one is ever configured.
"""

import base64
import logging
import os
from dataclasses import dataclass
from typing import List, Optional, Tuple

from tasks.remote import READ_TIMEOUT, RemoteBusy, RemoteUnavailable, gpu_headers, post_json
from tasks.text_sources import ENGINE_EASYOCR, ENGINE_TESSERACT

log = logging.getLogger(__name__)

#: OCR is slower than a NER batch and legitimately so: a dense scanned page at 300 dpi is
#: tens of seconds on CPU. Still finite -- the subprocess timeout inside the service is
#: the real guard against a wedged child, this bounds the wait for a healthy one.
OCR_READ_TIMEOUT = float(os.getenv("OCR_READ_TIMEOUT_SECONDS", "600"))


@dataclass
class OcrOutcome:
    text: str
    confidence: float
    engine: str
    languages: str
    run_time_ms: int
    raw_json: str
    provider: str


# ---- typed failures ------------------------------------------------------------------------
#
# An OCR service answers a failure with `{"detail": {stage, upstream_status, cause, page, message}}`,
# and `limit` (`name=value`) for `image_too_large`. Only two causes belong to the image, so
# another request with the same bytes gets the same answer. An earlier service answers
# without a typed detail. Its failures then have no cause, and none of them ends a file.

#: The file causes of a service and the terminal cause of automatic OCR for each one.
FILE_CAUSES = {"undecodable_image": "rejected_undecodable", "image_too_large": "rejected_too_large"}
#: The `type` of the `ApplicationError` of a typed failure. Its one detail is the failure dict.
SERVICE_REJECTED = "OcrServiceRejected"


def typed_failure(exc: BaseException) -> Optional[dict]:
    """The typed detail of a failed service answer, with `status`, or None for an untyped answer."""
    response = getattr(exc, "response", None)
    if response is None:
        return None
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        return None
    if not isinstance(detail, dict) or not detail.get("cause"):
        return None
    return dict(detail, status=response.status_code)


def file_cause(found: Optional[dict]) -> bool:
    """Whether a typed failure belongs to the image. `image_too_large` needs its limit."""
    return bool(found) and found.get("cause") in FILE_CAUSES and (
        found["cause"] != "image_too_large" or bool(found.get("limit")))


def engine_limit(engine: str, limit: str) -> str:
    """A limit of a service as `engine/name=value`, the form that the worker stores."""
    return f"{engine}/{limit}" if limit else ""


def service_error(exc: BaseException, engine: str, first_page: int = 1, plan_digest: str = "",
                  default_page: int = 1) -> BaseException:
    """The `ApplicationError` of a typed failure, or `exc` itself for an untyped answer.

    The detail holds the stage, the status, the upstream status, the cause, the physical page
    (`first_page` plus the local page minus one, or `default_page` when the answer names no
    page), the limit and the plan digest, so they cross the Temporal boundary. A file cause
    does not retry, because the same bytes get the same answer.

    An OCR tier that did not answer (cause `tier_unreachable`, or a 502 of the GPU proxy
    that the service relays) gives `RemoteBusy`. The caller then waits and does not count
    a try of the file.
    """
    from temporalio.exceptions import ApplicationError
    found = typed_failure(exc)
    if found is None:
        return exc
    if found.get("cause") == "tier_unreachable" or found.get("upstream_status") == 502:
        return RemoteBusy("10")
    local = found.get("page")
    detail = dict(stage=str(found.get("stage") or ""), status=int(found["status"]),
                  upstream_status=found.get("upstream_status"), cause=str(found["cause"]),
                  page=first_page + int(local) - 1 if isinstance(local, int) else default_page,
                  limit=engine_limit(engine, str(found.get("limit") or "")), engine=engine, plan_digest=plan_digest)
    return ApplicationError(f"The {engine} OCR service answered {detail['status']} at the stage {detail['stage']} "
                            f"with the cause {detail['cause']} on page {detail['page']}: {found.get('message', '')}",
                            detail, type=SERVICE_REJECTED, non_retryable=file_cause(found))


def _endpoints_for(engine: str) -> List[Tuple[str, str]]:
    """Ordered `(provider, url)` for one engine. Empty entries are skipped downstream."""
    if engine == ENGINE_TESSERACT:
        return [("tesseract-cpu", (os.getenv("OCR_TESSERACT_URL") or "").strip())]
    if engine == ENGINE_EASYOCR:
        return [("easyocr-gpu", (os.getenv("OCR_EASYOCR_URL") or "").strip())]
    raise ValueError(f"unknown OCR engine {engine!r}")


def engine_configured(engine: str) -> bool:
    """Whether any endpoint exists for this engine.

    A disabled engine is not an error and must not consume retries: it produces
    no variant. `easyocr_enabled = false` in hoover4.ini is the normal state on a box
    with no GPU tier.
    """
    return any(url for _, url in _endpoints_for(engine))


def run_ocr(engine: str, languages: str, image_bytes: bytes,
            *, psm: Optional[int] = None) -> OcrOutcome:
    """OCR one image with one engine and one language set.

    Raises :class:`tasks.remote.RemoteUnavailable` when the engine is configured but no
    endpoint answered, a retryable condition, deliberately distinct from
    "engine not configured", which callers check with :func:`engine_configured` first.
    """
    import json

    payload = {
        "image_b64": base64.b64encode(image_bytes).decode("ascii"),
        "languages": languages,
    }
    if psm is not None:
        payload["psm"] = psm

    # EasyOCR is a GPU service and checks the GPU key. Tesseract runs beside the worker.
    result = post_json(_endpoints_for(engine), payload, read_timeout=OCR_READ_TIMEOUT,
                       service="ocr", headers=gpu_headers() if engine == ENGINE_EASYOCR else None)
    data = result.data if isinstance(result.data, dict) else {}

    return OcrOutcome(
        text=data.get("text") or "",
        confidence=float(data.get("confidence") or 0.0),
        # The engine the *service* reports, not the one requested. They agree today;
        # if they ever stop agreeing, the stored label must follow what actually ran.
        engine=data.get("engine") or engine,
        languages=data.get("languages") or languages,
        run_time_ms=int(data.get("run_time_ms") or 0),
        raw_json=json.dumps(data, ensure_ascii=False, separators=(",", ":")),
        provider=result.provider,
    )


def detect_text(image_bytes: bytes) -> Optional[dict]:
    """The `/detect` answer of the Tesseract service for one image.

    A typed file cause returns `{"rejection": cause, "size_limit": engine/name=value}`, because
    a retry sends the same bytes. An earlier service without a typed answer returns `None` for
    413 and 422. Every other failure raises and takes the Temporal retry: a typed service
    cause raises the `ApplicationError` of `service_error`.
    """
    import requests

    endpoints = [(provider, url.removesuffix("/ocr") + "/detect")
                 for provider, url in _endpoints_for(ENGINE_TESSERACT)]
    try:
        result = post_json(endpoints, {"image_b64": base64.b64encode(image_bytes).decode("ascii")},
                           read_timeout=OCR_READ_TIMEOUT, service="ocr")
    except requests.HTTPError as exc:
        found = typed_failure(exc)
        if found is None:
            if getattr(exc.response, "status_code", None) in (413, 422):
                return None
            raise
        if file_cause(found):
            return dict(rejection=found["cause"], size_limit=engine_limit(ENGINE_TESSERACT, str(found.get("limit") or "")))
        raise service_error(exc, ENGINE_TESSERACT) from exc
    if not isinstance(result.data, dict):
        raise RuntimeError("OCR detector returned an unreadable answer")
    return result.data


__all__ = [
    "FILE_CAUSES",
    "OcrOutcome",
    "SERVICE_REJECTED",
    "OCR_READ_TIMEOUT",
    "RemoteUnavailable",
    "READ_TIMEOUT",
    "detect_text",
    "engine_configured",
    "run_ocr",
    "service_error",
    "typed_failure",
]
