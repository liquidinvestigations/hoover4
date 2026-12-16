"""The capability identity of automatic OCR during engine outages (plan identity and `ocr` step target).

Each case gives the desired fingerprint of the `ocr` step, the sealed plan digest, the selected
files (the selector parameters) and the requests that execution sends or refuses.
"""

import copy
import json
from datetime import datetime, timedelta, timezone

import pytest
import requests

from tasks import automatic_ocr
from tasks.automatic_ocr import (ENGINES, READY, UNAVAILABLE, UNKNOWN, DISABLED, availability, capability_digest,
                                 digest, installed_models, make_plan, seal_plan)
from tasks.P3_parse_files.automatic_ocr import expected_outputs, require_engines, require_observed
from tasks.P_admin.updates import selectors
from tasks.P_admin.updates.registry import STEPS_BY_ID, fingerprint

URLS = {"tesseract": "http://tesseract:8000/ocr", "easyocr": "http://user:secret@gpu:9000/ocr"}
TESSERACT = ["Latin", "eng"]
EASYOCR = ["ar", "en", "fa"]
ROWS = [dict(page_id=1, has_text=True, script="Latin", language="en", detector_version=3, boxes=10),
        dict(page_id=2, has_text=True, script="Arabic", language="ar", detector_version=3, model="Arabic", boxes=40)]
T0 = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)


class Settings:
    """`server_settings` as a ReplacingMergeTree with the version `updated_at`."""

    def __init__(self):
        self.rows, self.writes = {}, []

    def load(self, key):
        return self.rows.get(key, (None, None))[0]

    def save(self, key, value, updated_at):
        self.writes.append((key, value))
        if key not in self.rows or self.rows[key][1] <= updated_at:
            self.rows[key] = (value, updated_at)


class Worker:
    """One worker process: its own capability cache, its own clock, and the shared services."""

    def __init__(self, monkeypatch, settings, answers):
        self.monkeypatch, self.settings, self.answers = monkeypatch, settings, answers

    def view(self, now=T0, urls=URLS):
        def health(engine, url):
            answer = self.answers.get(engine)
            if answer is None:
                raise requests.ConnectionError("unreachable")
            return answer
        clock = type("Clock", (datetime,), {"now": classmethod(lambda cls, tz=None: now)})
        self.monkeypatch.setattr(automatic_ocr, "datetime", clock)
        self.monkeypatch.setattr(automatic_ocr, "_service_url", lambda engine: urls.get(engine, ""))
        self.monkeypatch.setattr(automatic_ocr, "read_health", health)
        self.monkeypatch.setattr(automatic_ocr, "_load_setting", self.settings.load)
        self.monkeypatch.setattr(automatic_ocr, "_save_setting", self.settings.save)
        automatic_ocr._view.cache_clear()
        return automatic_ocr.capability_view()


class Client:
    """Records the selector queries and answers 3 files of 100 bytes."""

    def __init__(self):
        self.parameters = []

    def query(self, sql, parameters=None):
        self.parameters.append(parameters)
        return type("Result", (), {"result_rows": [[3, 100]]})()


def outcome(view):
    """The desired fingerprint, the sealed digest, the selected files and the refused request."""
    step = STEPS_BY_ID["ocr"]
    ctx = selectors.ScopeContext("dataset", "c_ds", "c", "revision")
    key, target = selectors.target_key(step, ctx)
    client = Client()
    selection = selectors.select_ocr(client, ctx, target)
    sealed = None
    refused = ""
    if "waits_for" not in target:
        plan = seal_plan(make_plan("c_ds", "h", "source", "original", ROWS, installed_models(view), 1,
                                   diagnostics=dict(availability=availability(view))))
        sealed = plan["plan_digest"]
        try:
            require_engines(expected_outputs(plan, [dict(part_index=1, first_page=1, last_page=2)]), {}, "original", view)
        except RuntimeError as exc:
            refused = str(exc)
    return dict(fingerprint=fingerprint(step, key, "revision"), sealed=sealed, files=selection.count,
                caps=(client.parameters[0] or {}).get("caps") if client.parameters else None, refused=refused)


@pytest.fixture
def settings():
    return Settings()


@pytest.fixture(autouse=True)
def selection_store(monkeypatch):
    """The OCR target reads its input revision, and the selector counts a generation, without a database."""
    from contextlib import contextmanager
    import database.clickhouse
    from tasks.P_admin import automatic_ocr as admin

    @contextmanager
    def collection_client(_name):
        yield None

    def generation(client, cd, wanted, revision):
        client.query("generation", parameters=dict(wanted))
        return dict(generation_id="g", built=False)

    monkeypatch.setattr(database.clickhouse, "get_collection_client", collection_client)
    monkeypatch.setattr(admin, "input_revision", lambda client, cd: "detection=t|marks=")
    monkeypatch.setattr(admin, "select_generation", generation)


@pytest.fixture(autouse=True)
def fresh_view():
    """The tests fill the per-minute cache with fake views. Other tests must not read them."""
    automatic_ocr._view.cache_clear()
    yield
    automatic_ocr._view.cache_clear()


def test_answering_engines_keep_the_earlier_target(monkeypatch, settings):
    """An installation whose engines answer keeps its fingerprint, so no step version changes."""
    from tasks.P_admin.automatic_ocr import target
    from tasks.P3_parse_files.ocr_detection import OCR_DETECTION_VERSION
    view = Worker(monkeypatch, settings, {"tesseract": (TESSERACT, "t1"), "easyocr": (EASYOCR, "e1")}).view()
    earlier = dict(tesseract=TESSERACT, easyocr=EASYOCR)
    assert target() == dict(policy=automatic_ocr.POLICY_VERSION, cap=capability_digest(earlier),
                            caps=automatic_ocr.accepted_capability_digests(earlier), detector=OCR_DETECTION_VERSION)
    assert make_plan("c_ds", "h", "s", "original", ROWS, installed_models(view), 1)["plan_digest"] == \
        make_plan("c_ds", "h", "s", "original", ROWS, earlier, 1)["plan_digest"]


def test_an_observation_is_stored_without_the_url(monkeypatch, settings):
    Worker(monkeypatch, settings, {"tesseract": (TESSERACT, "t1"), "easyocr": (EASYOCR, "e1")}).view()
    assert len(settings.rows) == 2
    for key, (value, _) in settings.rows.items():
        assert "capabilit" in key and "gpu" not in key and "secret" not in key
        stored = json.loads(value)
        assert "secret" not in value and "gpu" not in value
        assert stored["models_digest"] == digest(stored["models"])
        assert stored["observed_at"] == T0.isoformat() and stored["config_fingerprint"] in ("t1", "e1")


def test_a_fresh_worker_with_easyocr_unreachable_keeps_both_identities(monkeypatch, settings):
    answering = outcome(Worker(monkeypatch, settings, {"tesseract": (TESSERACT, "t1"), "easyocr": (EASYOCR, "e1")}).view())
    fresh = Worker(monkeypatch, settings, {"tesseract": (TESSERACT, "t1")})
    view = fresh.view(T0 + timedelta(hours=5))
    assert view["easyocr"]["state"] == UNAVAILABLE and view["easyocr"]["models"] == EASYOCR
    unreachable = outcome(view)
    assert {k: unreachable[k] for k in ("fingerprint", "sealed", "files", "caps")} == \
        {k: answering[k] for k in ("fingerprint", "sealed", "files", "caps")}
    assert answering["files"] == 3 and answering["refused"] == ""
    # The Arabic page has more boxes, so the document needs EasyOCR. No request goes to the unreachable service.
    assert unreachable["refused"] == "Automatic OCR waits for the easyocr service"


def test_the_availability_stays_outside_the_sealed_digest(monkeypatch, settings):
    view = Worker(monkeypatch, settings, {"tesseract": (TESSERACT, "t1"), "easyocr": (EASYOCR, "e1")}).view()
    plan = make_plan("c_ds", "h", "s", "original", ROWS, installed_models(view), 1,
                     diagnostics=dict(availability=availability(view)))
    other = copy.deepcopy(plan)
    other["diagnostics"] = dict(availability={"easyocr": dict(state=UNAVAILABLE, error="ConnectionError")},
                                selection_reason="capability", origin="update")
    assert seal_plan(other)["plan_digest"] == plan["plan_digest"] == seal_plan(copy.deepcopy(plan))["plan_digest"]
    assert "easyocr_unavailable" not in plan["capabilities"]
    assert plan["diagnostics"]["availability"]["easyocr"]["state"] == READY


def test_a_first_deployment_during_an_outage_waits(monkeypatch, settings):
    view = Worker(monkeypatch, settings, {"tesseract": (TESSERACT, "t1")}).view()
    assert view["easyocr"]["state"] == UNKNOWN and not settings.rows.get(
        automatic_ocr.observation_key("easyocr", URLS["easyocr"]))
    waiting = outcome(view)
    assert waiting["files"] == 0 and waiting["caps"] is None and waiting["sealed"] is None
    from tasks.P_admin.automatic_ocr import target
    assert target()["waits_for"] == ["easyocr"]
    with pytest.raises(RuntimeError, match="first capability observation of easyocr"):
        require_observed(view)
    # The first answer gives the identity of an answering installation.
    answering = outcome(Worker(monkeypatch, settings, {"tesseract": (TESSERACT, "t1"),
                                                        "easyocr": (EASYOCR, "e1")}).view(T0 + timedelta(minutes=5)))
    assert answering["fingerprint"] != waiting["fingerprint"] and answering["files"] == 3


def test_a_disabled_engine_does_not_wait(monkeypatch, settings):
    view = Worker(monkeypatch, settings, {"tesseract": (TESSERACT, "t1")}).view(urls={"tesseract": URLS["tesseract"]})
    assert view["easyocr"] == dict(state=DISABLED, models=[])
    require_observed(view)
    assert outcome(view)["files"] == 3


def test_two_workers_with_different_observations_converge_on_the_newest(monkeypatch, settings):
    older = Worker(monkeypatch, settings, {"tesseract": (TESSERACT, "t1"), "easyocr": (["en"], "e0")})
    first = outcome(older.view(T0))
    newer = Worker(monkeypatch, settings, {"tesseract": (TESSERACT, "t1"), "easyocr": (EASYOCR, "e1")})
    second = outcome(newer.view(T0 + timedelta(minutes=1)))
    assert first["fingerprint"] != second["fingerprint"]
    # A third worker that cannot reach EasyOCR uses the newest stored observation.
    third = outcome(Worker(monkeypatch, settings, {"tesseract": (TESSERACT, "t1")}).view(T0 + timedelta(minutes=2)))
    assert (third["fingerprint"], third["sealed"], third["caps"]) == (second["fingerprint"], second["sealed"], second["caps"])


def test_a_real_model_change_changes_the_identity(monkeypatch, settings):
    before = outcome(Worker(monkeypatch, settings, {"tesseract": (TESSERACT, "t1"), "easyocr": (EASYOCR, "e1")}).view())
    after = outcome(Worker(monkeypatch, settings, {"tesseract": (TESSERACT, "t1"),
                                                    "easyocr": (["ar", "en"], "e2")}).view(T0 + timedelta(minutes=1)))
    assert before["fingerprint"] != after["fingerprint"]
    assert before["sealed"] != after["sealed"] and before["caps"] != after["caps"]
    assert after["files"] == 3 and after["refused"] == ""
    stored = json.loads(settings.load(automatic_ocr.observation_key("easyocr", URLS["easyocr"])))
    assert stored["models"] == ["ar", "en"]


def test_a_stale_observation_does_not_replace_a_newer_one(monkeypatch, settings):
    newer = outcome(Worker(monkeypatch, settings, {"tesseract": (TESSERACT, "t1"), "easyocr": (EASYOCR, "e1")})
                    .view(T0 + timedelta(minutes=10)))
    key = automatic_ocr.observation_key("easyocr", URLS["easyocr"])
    writes = len(settings.writes)
    # A worker whose answer is older writes after the newer one.
    automatic_ocr.store_observation("easyocr", URLS["easyocr"], ["en"], "e0", T0)
    assert len(settings.writes) == writes
    settings.save(key, json.dumps(dict(models=["en"], observed_at=T0.isoformat())), T0.replace(tzinfo=None))
    assert json.loads(settings.load(key))["models"] == EASYOCR
    unreachable = outcome(Worker(monkeypatch, settings, {"tesseract": (TESSERACT, "t1")}).view(T0 + timedelta(hours=1)))
    assert (unreachable["fingerprint"], unreachable["sealed"], unreachable["caps"]) == \
        (newer["fingerprint"], newer["sealed"], newer["caps"])


def test_an_unchanged_observation_is_written_again_only_after_the_refresh(monkeypatch, settings):
    answers = {"tesseract": (TESSERACT, "t1"), "easyocr": (EASYOCR, "e1")}
    Worker(monkeypatch, settings, answers).view(T0)
    Worker(monkeypatch, settings, answers).view(T0 + timedelta(minutes=30))
    assert len(settings.writes) == 2
    Worker(monkeypatch, settings, answers).view(T0 + timedelta(hours=2))
    assert len(settings.writes) == 4


def test_a_stored_plan_keeps_its_digest():
    """A plan of the earlier code, with the availability flag inside its capabilities."""
    installed = dict(tesseract=TESSERACT, easyocr=[], easyocr_unavailable=True)
    plan = make_plan("c_ds", "h", "s", "original", ROWS, installed, 1)
    stored = json.loads(json.dumps(plan, sort_keys=True))
    stored["source_parts"] = [dict(part_index=1, first_page=1, last_page=2)]
    stored["reconciliation_diagnostics"] = dict(decision_digest="d")
    assert seal_plan(copy.deepcopy(stored))["plan_digest"] == plan["plan_digest"]
    assert capability_digest(stored["capabilities"]) == stored["capability_digest"]
    assert set(ENGINES) == {"tesseract", "easyocr"}


def test_a_plan_with_every_diagnostics_field_keeps_its_digest(monkeypatch, settings):
    view = Worker(monkeypatch, settings, {"tesseract": (TESSERACT, "t1"), "easyocr": (EASYOCR, "e1")}).view()
    plain = make_plan("c_ds", "h", "s", "original", ROWS, installed_models(view), 1)
    full = make_plan("c_ds", "h", "s", "original", ROWS, installed_models(view), 1, diagnostics=dict(
        availability=availability(view), origin="automatic", first_owner_op="op", selected_at=T0.isoformat(),
        selection_reason="capability_changed", previous_state="applied", previous_plan_digest="d"))
    assert len(full["diagnostics"]) == 7
    assert full["plan_digest"] == plain["plan_digest"] == seal_plan(copy.deepcopy(full))["plan_digest"]


def _row(state, revision, policy=None, capability=None, source="s"):
    return dict(plan_digest=f"{state}-{revision}", state=state, revision=revision, source_revision=source,
                policy_version=automatic_ocr.POLICY_VERSION if policy is None else policy,
                capability_digest=capability or "")


def test_the_selection_reason_names_the_newest_earlier_plan():
    from tasks.P3_parse_files.ocr_reconciliation import selection_diagnostics
    plan = make_plan("c_ds", "h", "s", "original", ROWS, dict(tesseract=TESSERACT, easyocr=EASYOCR), 1)
    current = plan["capability_digest"]
    assert selection_diagnostics([], plan) == dict(previous_plan_digest="", previous_state="", selection_reason="no_plan")
    found = selection_diagnostics([_row("applied", 1, capability=current), _row("superseded", 2, capability=current)], plan)
    assert found == dict(previous_plan_digest="superseded-2", previous_state="superseded",
                         selection_reason="newest_plan_superseded")
    assert selection_diagnostics([_row("applied", 3, capability="other")], plan)["selection_reason"] == "capability_changed"
    assert selection_diagnostics([_row("applied", 3, policy=1, capability=current)], plan)["selection_reason"] == "policy_changed"
    assert selection_diagnostics([_row("applied", 3, capability=current, source="t")], plan)["selection_reason"] == "source_changed"
    assert selection_diagnostics([_row("applied", 3, capability=current)], plan)["selection_reason"] == "no_accepted_plan"
    # A candidate row has revision zero, so it is not the newest row.
    assert selection_diagnostics([_row("candidate", 0), _row("applied", 3, capability=current)], plan)["previous_state"] == "applied"


def test_an_engine_outage_is_a_remote_outage(monkeypatch, settings):
    from tasks.remote import RemoteOutage
    view = Worker(monkeypatch, settings, {"tesseract": (TESSERACT, "t1")}).view()
    with pytest.raises(RemoteOutage):
        require_observed(view)
    plan = make_plan("c_ds", "h", "s", "original", ROWS, dict(tesseract=TESSERACT, easyocr=EASYOCR), 1)
    view["easyocr"] = dict(state=UNAVAILABLE, models=EASYOCR)
    with pytest.raises(RemoteOutage):
        require_engines(expected_outputs(plan, [dict(part_index=1, first_page=1, last_page=2)]), {}, "original", view)


def test_the_activity_waits_for_an_outage():
    """`with_remote_outage_retry` wraps the activity, as the NER and embedding activities."""
    from tasks.P_admin.automatic_ocr import run_automatic_ocr_files
    assert run_automatic_ocr_files.__code__.co_filename.endswith("remote_busy_retry.py")
    assert run_automatic_ocr_files.__wrapped__.__name__ == "run_automatic_ocr_files"
