"""Pin automatic OCR decisions to detected pages and installed engine coverage."""

import hashlib
import json
import logging
from collections import Counter
from datetime import datetime, timezone
from functools import lru_cache
import time

log = logging.getLogger(__name__)

POLICY_VERSION = 2
AUTOMATIC_OCR_PATCH = "automatic-ocr-v1"
PAGE_BATCH = 32
ARTIFACT_SEGMENTATION_VERSION = 1


def digest(value) -> str:
    """Return a stable identity for a JSON contract."""
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


# ISO language codes differ from installed Tesseract model names.
TESSERACT_LANGUAGES = dict(zip(
    "en ro fr de es it pt nl ru uk bg sr hr pl cs sk sl hu el tr ar fa he hi bn ta te kn ml gu pa th vi ko ja zh hy ka km lo my si sv da no fi et lv lt id ms sw af sq az be ca cy eu gl is mk mt ne ur uz kk ky mn ps sd so tg ti yi".split(),
    "eng ron fra deu spa ita por nld rus ukr bul srp hrv pol ces slk slv hun ell tur ara fas heb hin ben tam tel kan mal guj pan tha vie kor jpn chi_sim hye kat khm lao mya sin swe dan nor fin est lav lit ind msa swa afr sqi aze bel cat cym eus glg isl mkd mlt nep urd uzb kaz kir mon pus snd som tgk tir yid".split()))
LANGUAGE_SCRIPTS = {language: "Latin" for language in
    "en ro fr de es it pt nl hr pl cs sk sl hu tr vi sv da no fi et lv lt id ms sw af sq az ca cy eu gl is mt uz so".split()}
LANGUAGE_SCRIPTS.update({language: script for script, languages in {
    "Cyrillic": "ru uk bg sr be kk ky mn tg mk", "Arabic": "ar fa ur ps sd ug",
    "Devanagari": "hi mr ne", "Greek": "el", "Armenian": "hy", "Georgian": "ka",
    "Bengali": "bn as", "Tamil": "ta", "Telugu": "te", "Kannada": "kn", "Malayalam": "ml",
    "Gujarati": "gu", "Gurmukhi": "pa", "Thai": "th", "Hangul": "ko", "Japanese": "ja",
    "Han": "zh", "Khmer": "km", "Lao": "lo", "Myanmar": "my", "Sinhala": "si", "Hebrew": "he yi",
    "Ethiopic": "ti", "Syriac": "syr", "Thaana": "dv", "Canadian_Aboriginal": "iu", "Cherokee": "chr",
}.items() for language in languages.split()})

SCRIPT_MODELS = {"Han": ("HanS", "HanT"), "Latin": ("Latin",), "Cyrillic": ("Cyrillic",)}
# Script groups follow https://github.com/JaidedAI/EasyOCR/blob/master/easyocr/config.py.
# Installed package support limits each group.
EASY_SCRIPT_GROUPS = {
    "Latin": ("en", "af", "az", "bs", "cs", "cy", "da", "de", "es", "et", "fr", "ga", "hr", "hu", "id", "is", "it", "ku", "la", "lt", "lv", "mi", "ms", "mt", "nl", "no", "oc", "pi", "pl", "pt", "ro", "rs_latin", "sk", "sl", "sq", "sv", "sw", "tl", "tr", "uz", "vi"),
    "Cyrillic": ("ru", "rs_cyrillic", "be", "bg", "uk", "mn", "abq", "ady", "kbd", "ava", "dar", "inh", "che", "lbe", "lez", "tab", "tjk"),
    "Arabic": ("ar", "fa", "ug", "ur"), "Devanagari": ("hi", "mr", "ne", "bh", "mai", "ang", "bho", "mah", "sck", "new", "gom", "sa", "bgc"),
    "Bengali": ("bn", "as", "mni"), "Han": ("ch_sim",), "Japanese": ("ja",),
    "Hangul": ("ko",), "Tamil": ("ta",), "Telugu": ("te",), "Kannada": ("kn",),
    "Thai": ("th",),
}


def _service_url(engine: str) -> str:
    """The first configured endpoint of an engine, or an empty string."""
    from tasks.ocr_client import _endpoints_for
    return next((url for _, url in _endpoints_for(engine) if url), "")


def read_health(engine: str, url: str) -> tuple[list[str], str]:
    """Read the installed models and the `config_fingerprint` of one engine from its health answer.

    An unavailable service, an unhealthy answer and an empty model list raise.
    """
    import requests
    response = requests.get(url.removesuffix("/ocr") + "/health", timeout=(10, 30))
    response.raise_for_status()
    health = response.json()
    if health.get("status") != "healthy":
        raise RuntimeError(f"OCR capability service is unavailable: {engine}")
    field = "languages_supported" if engine == "easyocr" else "languages_available"
    supported = sorted(set(health.get(field) or []))
    if not supported:
        raise RuntimeError(f"OCR capability service returned no supported models: {engine}")
    return supported, str(health.get("config_fingerprint") or "")


# ---- capability observations ---------------------------------------------------------------
#
# The plan identity and the `ocr` step target hold the engine model lists only. A list comes
# from the health answer of the engine, or, while the engine does not answer, from the newest
# stored observation of the same service. So an outage does not change either identity.

ENGINES = ("tesseract", "easyocr")
#: The engine has no configured endpoint.
DISABLED = "disabled"
#: The engine answered `/health` as healthy in this observation.
READY = "ready"
#: The engine does not answer, and a stored observation gives its models.
UNAVAILABLE = "unavailable"
#: The engine does not answer, and no observation of its service is stored. Each decision
#: that depends on the engine waits.
UNKNOWN = "unknown"
#: The `server_settings` key prefix of the observations. The debug report collector reads
#: the keys that contain `capabilit`.
OBSERVATION_KEY = "ocr_capabilities"
#: An unchanged observation is stored again with a new time after this many seconds.
OBSERVATION_REFRESH_SECONDS = 3600


def observation_key(engine: str, url: str) -> str:
    """One key for each engine and configured service. The key holds a digest of the URL, not the URL."""
    return f"{OBSERVATION_KEY}:{engine}:{digest(url)[:16]}"


def _load_setting(key: str) -> str | None:
    from database.clickhouse import get_server_setting
    return get_server_setting(key)


def _save_setting(key: str, value: str, updated_at) -> None:
    from database.clickhouse import get_global_client, insert_durable
    with get_global_client() as client:
        insert_durable(client, "server_settings", [[key, value, updated_at]],
                       column_names=["key", "value", "updated_at"])


def stored_observation(engine: str, url: str) -> dict | None:
    """The newest stored observation of the service, or None."""
    value = _load_setting(observation_key(engine, url))
    if not value:
        return None
    try:
        found = json.loads(value)
    except ValueError:
        return None
    return found if isinstance(found, dict) and isinstance(found.get("models"), list) else None


def store_observation(engine: str, url: str, models: list[str], config_fingerprint: str,
                      observed_at: datetime) -> dict:
    """Store a healthy observation and return the newest observation of the service.

    An observation with an older time than the stored one does not replace it. An unchanged
    observation is stored again only after `OBSERVATION_REFRESH_SECONDS`. The value holds
    no URL and no credential.
    """
    stored = stored_observation(engine, url)
    value = dict(engine=engine, service=digest(url)[:16], models=list(models), models_digest=digest(list(models)),
                 config_fingerprint=config_fingerprint, observed_at=observed_at.isoformat())
    if stored:
        try:
            age = (observed_at - datetime.fromisoformat(stored["observed_at"])).total_seconds()
        except (KeyError, TypeError, ValueError):
            age = float("inf")
        if age <= 0:
            return stored
        unchanged = all(stored.get(name) == value[name] for name in ("models_digest", "config_fingerprint"))
        if unchanged and age < OBSERVATION_REFRESH_SECONDS:
            return stored
    # `updated_at` is the version of the ReplacingMergeTree, so a concurrent older write
    # cannot replace this one either.
    _save_setting(observation_key(engine, url), json.dumps(value, sort_keys=True),
                  observed_at.astimezone(timezone.utc).replace(tzinfo=None, microsecond=0))
    return value


def observe_engine(engine: str, store: bool = True) -> dict:
    """The models and the availability of one engine. See `DISABLED`, `READY`, `UNAVAILABLE` and `UNKNOWN`."""
    import requests
    url = _service_url(engine)
    if not url:
        return dict(state=DISABLED, models=[])
    try:
        models, fingerprint = read_health(engine, url)
    except (requests.RequestException, ValueError, RuntimeError) as exc:
        stored = stored_observation(engine, url)
        if stored is None:
            return dict(state=UNKNOWN, models=[], error=type(exc).__name__)
        return dict(state=UNAVAILABLE, models=sorted(stored["models"]), error=type(exc).__name__,
                    observed_at=stored.get("observed_at", ""), config_fingerprint=stored.get("config_fingerprint", ""))
    observed_at = datetime.now(timezone.utc)
    if store:
        try:
            store_observation(engine, url, models, fingerprint, observed_at)
        except Exception:  # noqa: BLE001 -- the live answer still gives the identity
            log.warning("could not store the %s capability observation", engine, exc_info=True)
    return dict(state=READY, models=models, observed_at=observed_at.isoformat(), config_fingerprint=fingerprint)


@lru_cache(maxsize=1)
def _view(_window: int) -> dict:
    return {engine: observe_engine(engine) for engine in ENGINES}


def capability_view() -> dict:
    """The observation of each engine, read again once per minute."""
    return _view(int(time.monotonic() // 60))


def ready_view(installed: dict) -> dict:
    """The view of engines that answer with the given model lists. An absent or empty list is a disabled engine."""
    return {engine: dict(state=READY if installed.get(engine) else DISABLED, models=list(installed.get(engine) or []))
            for engine in ENGINES}


def installed_models(view: dict) -> dict:
    """The capability identity of a view: the model list of each engine, without availability."""
    return {engine: list(view[engine]["models"]) for engine in ENGINES}


def availability(view: dict) -> dict:
    """The availability of each engine, for the `diagnostics` of a plan. Outside every identity."""
    return {engine: {key: value for key, value in item.items() if key != "models"} for engine, item in view.items()}


def waiting_engines(view: dict) -> list[str]:
    """The engines in the `unknown` state."""
    return [engine for engine in ENGINES if view[engine]["state"] == UNKNOWN]


def capabilities() -> dict:
    """The installed model lists of the engines, read again once per minute."""
    return installed_models(capability_view())


#: Earlier `ocr_plan` versions whose applied plans satisfy the current output contract.
#: Version 1 plans ran new OCR for each page. Version 2 adds the reconciliation manifest
#: and keeps the same text and artifacts for the same detection, capabilities and stages.
COMPATIBLE_PLAN_VERSIONS = (1,)
#: The stages, besides `ocr_plan`, whose versions name the stored OCR output contract.
OUTPUT_STAGES = ("ocr_image", "ocr_pdf", "image_pdf", "image_preview", "pdf_preview", "pdf", "index_text")


def _contract_fields(plan_version: int | None = None) -> dict:
    from tasks.P3_parse_files.ocr_detection import OCR_DETECTION_VERSION
    from tasks.text_sources import PDF_SEGMENTATION_VERSION, PDF_TEXT_LAYER_VERSION
    from tasks.stage_versions import STAGE_VERSIONS
    from tasks.ocr_pdf_client import service_configured
    versions = {stage: STAGE_VERSIONS[stage] for stage in OUTPUT_STAGES}
    versions["ocr_plan"] = STAGE_VERSIONS["ocr_plan"] if plan_version is None else plan_version
    return dict(searchable_pdf=service_configured(), artifact_segmentation=ARTIFACT_SEGMENTATION_VERSION,
                artifact_page_batch=PAGE_BATCH, stages=versions, detector=OCR_DETECTION_VERSION,
                segmentation=PDF_SEGMENTATION_VERSION, pdf_text_layer=PDF_TEXT_LAYER_VERSION)


def capability_digest(installed: dict, plan_version: int | None = None) -> str:
    """The plan identity of installed models and stage versions. `plan_version` replaces the `ocr_plan` version."""
    return digest(dict(_contract_fields(plan_version),
                       engines={engine: installed.get(engine, []) for engine in ("tesseract", "easyocr")}))


def accepted_capability_digests(installed: dict) -> list[str]:
    """The current capability digest, then the digests of compatible earlier plan versions."""
    return [capability_digest(installed)] + [capability_digest(installed, version) for version in COMPATIBLE_PLAN_VERSIONS]


def output_contract() -> str:
    """The stored output contract without installed models and without the plan version."""
    fields = _contract_fields()
    fields["stages"] = {stage: version for stage, version in fields["stages"].items() if stage != "ocr_plan"}
    return digest(fields)


def plan_output_contract(plan: dict) -> str:
    """The output contract of a stored plan, or an empty string when it cannot be proved.

    A plan of version 2 records its contract. An earlier plan proves the current contract
    only when its capability digest equals a compatible digest of its own installed models.
    """
    if plan.get("output_contract"):
        return plan["output_contract"]
    installed = plan.get("capabilities") or {}
    if any(capability_digest(installed, version) == plan.get("capability_digest") for version in COMPATIBLE_PLAN_VERSIONS):
        return output_contract()
    return ""


def resolved_script(found: dict) -> bool:
    return (found.get("script") or "") not in ("", "Unknown", "Common", "NULL")


def document_script(rows: list[dict]) -> dict:
    """The most frequent script of the document's pages with one, as detection fields."""
    counts = Counter((row["script"], row.get("model") or "", row.get("language") or "und")
                     for row in rows if row.get("has_text") and resolved_script(row))
    if not counts:
        return dict(script="Latin", model="Latin", language="und")
    script, model, language = counts.most_common(1)[0][0]
    return dict(script=script, model=model, language=language)


def choose_pass(found: dict, installed: dict, fallback: dict | None = None) -> dict:
    """Choose one engine from successful detection without reading manual settings.

    A page with text and no script takes `fallback`, so it cannot block its document.
    """
    if not found.get("has_text"):
        return dict(status="no_text", reason="detected_no_text", passes=[])
    if not resolved_script(found):
        chosen = choose_pass({**found, **(fallback or dict(script="Latin", model="Latin", language="und"))}, installed)
        return {**chosen, "reason": "unresolved_" + chosen["reason"]} if chosen["status"] == "ready" else chosen
    script, language = found.get("script") or "", found.get("language") or "und"
    if installed.get("tesseract_unavailable"):
        return dict(status="failed", reason="tesseract_capabilities_unavailable", passes=[])
    tesseract = set(installed.get("tesseract", []))
    model_hint = found.get("model") or ""
    exact = "chi_tra" if language == "zh" and model_hint == "HanT" else TESSERACT_LANGUAGES.get(language)
    if language == "sr" and script == "Latin":
        exact = "srp_latn"
    matching_script = LANGUAGE_SCRIPTS.get(language) == script or (language == "sr" and script == "Latin")
    if exact and exact in tesseract and matching_script:
        return dict(status="ready", reason="detected_language", passes=[dict(engine="tesseract", languages=exact)])
    scripts = ((model_hint,) if model_hint in ("HanS", "HanT") else
               tuple(dict.fromkeys(((model_hint,) if model_hint else ()) + SCRIPT_MODELS.get(script, (script,)))))
    model = next((model for model in scripts if model in tesseract), None)
    if model:
        reason = ("unknown_language_script_coverage" if language == "und" else
                  "language_script_mismatch_script_coverage" if exact in tesseract and not matching_script else
                  "language_model_unavailable_script_coverage")
        return dict(status="ready", reason=reason, passes=[dict(engine="tesseract", languages=model)])
    if installed.get("easyocr_unavailable"):
        return dict(status="failed", reason="easyocr_capabilities_unavailable", passes=[])
    supported = set(installed.get("easyocr", []))
    exact = {"zh": "ch_tra" if model_hint == "HanT" else "ch_sim", "sr": "rs_cyrillic"}.get(language, language)
    group = ("ch_tra",) if model_hint == "HanT" else EASY_SCRIPT_GROUPS.get(script, ())
    if exact in supported and exact in group:
        languages = exact
    else:
        languages = "+".join(sorted(supported.intersection(group)))
    if languages:
        return dict(status="ready", reason="tesseract_script_unavailable", passes=[dict(engine="easyocr", languages=languages)])
    return dict(status="unsupported", reason="script_coverage_unavailable", passes=[])


def make_plan(dataset: str, file_hash: str, source_revision: str, kind: str,
              rows: list[dict], installed: dict, segmentation: int, diagnostics: dict | None = None) -> dict:
    """Build deterministic page decisions and a document publication identity.

    `installed` holds the model list of each engine. `diagnostics` (for example the
    `availability` of the engines) goes into the plan outside its digest.
    """
    pages = []
    fallback = document_script(rows)
    for found in sorted(rows, key=lambda row: row["page_id"]):
        page = dict(page_id=found["page_id"], detector_version=found.get("detector_version", 0), detector_digest=digest(found),
                    model=found.get("model", ""), script=found.get("script", ""), language=found.get("language", "und"), **choose_pass(found, installed, fallback))
        for item in page["passes"]:
            item["pass_id"] = digest(dict(page_id=page["page_id"], **item))
        page["page_digest"] = digest(page)
        pages.append(page)
    plan = dict(dataset=dataset, file_hash=file_hash, source_revision=source_revision,
                source_kind=kind, segmentation=segmentation, artifact_segmentation=ARTIFACT_SEGMENTATION_VERSION,
                artifact_page_batch=PAGE_BATCH, policy_version=POLICY_VERSION,
                capability_digest=capability_digest(installed), capabilities=installed, pages=pages, expected_pages=len(pages),
                page_digest=digest([page["page_digest"] for page in pages]))
    plan["plan_digest"] = digest(plan)
    if diagnostics is not None:
        plan["diagnostics"] = diagnostics
    return plan


#: The plan fields outside the plan digest.
DIGEST_EXCLUDED = ("plan_digest", "source_parts", "reconciliation_diagnostics", "diagnostics")


def seal_plan(plan: dict) -> dict:
    """Recompute the page digests and the plan digest after a change to the page decisions.

    `source_parts` stays outside the digest, as in `make_plan`. The reconciliation
    diagnostics and the selection `diagnostics` stay outside too, because they do not
    change the output. A stored plan without them keeps its digest.
    """
    for page in plan["pages"]:
        page.pop("page_digest", None)
        page["page_digest"] = digest(page)
    plan["page_digest"] = digest([page["page_digest"] for page in plan["pages"]])
    plan["plan_digest"] = digest({key: value for key, value in plan.items() if key not in DIGEST_EXCLUDED})
    return plan
