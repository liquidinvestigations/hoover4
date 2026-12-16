"""NER client: extract entities from text over HTTP on the GPU NER endpoint.

NER has no CPU endpoint. Each request logs one `[ner-request]` line, also a failed request:

    [ner-request] ms=<n> chars=<n> texts=<n> status=<code|error> queue_ms=<n|unavailable> service_ms=<n|unavailable>

`ms` is the request time in the worker. `status` is the HTTP status code, or `error` when no
answer of the service arrived. `queue_ms` and `service_ms` are the timing fields of the AI
server answer, or `unavailable` when the answer has none. A call without a configured
endpoint sends no request and logs no line.
"""

import logging
import math
import os
import time

import requests

from tasks.remote import RemoteBusy, RemoteNotConfigured, gpu_headers, post_json

logger = logging.getLogger(__name__)

# Model identifier per provider. This is written to nlp_processed.nlp_model and
# read back by the left-anti join that makes the stage re-runnable, so changing
# a value here reprocesses every segment under the new name.
NLP_MODEL_BY_PROVIDER = {
    "gpu": "ner-gpu-xlmr",
}


def _endpoints() -> list[tuple[str, str]]:
    """The ``(provider, url)`` GPU endpoint, or an empty url when NER is off."""
    primary = (os.getenv("NER_URL") or "").strip().rstrip("/")
    return [("gpu", f"{primary}/extract-entities" if primary else "")]


def extract_ner_from_texts(texts: list[str]) -> tuple[list[dict[str, list[str]]], str]:
    """Return per-text entities and the ``nlp_model`` of the provider that served."""
    started = time.monotonic()
    status, body, sent = "error", {}, True
    try:
        result = post_json(_endpoints(), {
            "input": texts,
            "include_confidence": False,
            "entity_types": None,
        }, service="ner", headers=gpu_headers())
        # post_json returns only a successful answer, and the AI server answers 200.
        status, body = "200", result.data
    except RemoteNotConfigured:
        sent = False
        raise
    except RemoteBusy:
        status = "503"
        raise
    except requests.HTTPError as exc:
        if exc.response is not None:
            status = str(exc.response.status_code)
        raise
    finally:
        if sent:
            # A failure of the log line must not replace the result or the error of the request.
            try:
                logger.info("%s", request_line((time.monotonic() - started) * 1000.0, texts, status, body))
            except Exception:  # noqa: BLE001
                logger.warning("The NER request line could not be written", exc_info=True)
    if result.data.get("coverage_version") != 2 or result.data.get("processed_inputs") != len(texts):
        raise RuntimeError("NER service has no complete current input coverage")
    entities_by_text = _group_entities_by_text(result.data["data"], len(texts))
    nlp_model = NLP_MODEL_BY_PROVIDER.get(result.provider, f"ner-{result.provider}")
    logger.debug("extracted entities from %d texts via %s", len(texts), nlp_model)
    return entities_by_text, nlp_model


def request_line(ms: float, texts: list[str], status: str, body) -> str:
    """Return the `[ner-request]` line of one request."""
    def timing(name: str) -> str:
        value = body.get(name) if isinstance(body, dict) else None
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            return "unavailable"
        return str(int(round(value)))

    return (f"[ner-request] ms={int(round(ms))} chars={sum(len(text) for text in texts)} "
            f"texts={len(texts)} status={status} queue_ms={timing('queue_ms')} "
            f"service_ms={timing('service_ms')}")


def _group_entities_by_text(entities: list[dict], num_texts: int) -> list[dict[str, list[str]]]:
    """Group entities by text index and entity type."""
    # Initialize result for each text
    result = []
    for _ in range(num_texts):
        result.append({"PER": [], "ORG": [], "LOC": [], "MISC": []})

    # Group entities
    for entity in entities:
        text_index = entity.get("text_index", 0) if num_texts > 1 else 0
        # Bounds-check both directions: a negative index would otherwise pass
        # `text_index < len(result)` and silently write into the wrong text.
        if isinstance(text_index, int) and 0 <= text_index < len(result):
            entity_type = entity["label"]
            entity_text = entity["text"]

            # Map entity types (CoNLL-03 uses different labels)
            if entity_type == "PER":
                result[text_index]["PER"].append(entity_text)
            elif entity_type == "ORG":
                result[text_index]["ORG"].append(entity_text)
            elif entity_type in ["LOC", "GPE"]:  # GPE = Geopolitical entity
                result[text_index]["LOC"].append(entity_text)
            elif entity_type == "MISC":
                result[text_index]["MISC"].append(entity_text)

    return result