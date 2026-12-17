"""Advanced OCR with real collection storage and substituted OCR transport.

The metadata commands run inline (`collection` fixture). The OCR services are substituted
(`services` of the publication tests), so the tests count each request.
"""

import json
from types import SimpleNamespace

import pytest

from database import clickhouse
from tasks import advanced_ocr
from tasks.automatic_ocr import ready_view
from tasks.P_admin import advanced_ocr as admin_advanced
from tasks.P_admin import automatic_ocr as admin_automatic
from tasks.P_admin.updates import selectors
from tasks.P3_parse_files import automatic_ocr as automatic, ocr_detection
from tasks.P3_parse_files.table_generations import GenerationCommand, apply_table_generation_command
from .test_automatic_ocr_publication import image_scope, services
from .test_table_publication_receipts import collection  # noqa: F401 -- pytest fixture

pytestmark = pytest.mark.integration

ENGLISH = " ".join(["The ship sailed into the harbour before the storm reached the town."] * 4)
BASE = {"generation_id": "g-base", "mode": "base", "origin_mode": ""}
WAIT = {"async_insert": 1, "wait_for_async_insert": 1}
INSTALLED = {"tesseract": ["eng", "Latin"], "easyocr": ["en", "de"]}
DASHES = chr(0x2014) * 2


def advanced(name):
    return {"generation_id": name, "mode": "advanced", "origin_mode": ""}


@pytest.mark.parametrize("text", [
    "", " \t\n", " ".join(["word"] * 30), " ".join(["word"] * 29), " ".join(["a"] * 60),
    " ".join(["word"] * 30) + " " + "0123456789" * 15, " ".join(["word"] * 30) + "　" * 200,
    " ".join(["हिंदी"] * 30), "́ab cd", "中" * 60, "中" * 59, "ภาษาไทย" * 9, "ab-cd e", ENGLISH,
    "Ελληνικά κείμενα " * 20, "שלום עולם " * 20, ("€€ 12 34 " + DASHES + " ab") * 10, "x\x85y\x0bz",
])
def test_the_sql_and_the_python_gate_agree(text):
    sql = (f"SELECT {advanced_ocr.gate_sql('t')}, countMatches(t, {{gate_word:String}}), "
           "countMatches(t, {gate_letter:String}), lengthUTF8(t) - countMatches(t, {gate_space:String}), "
           "countMatches(t, {gate_unspaced:String}) FROM (SELECT {t:String} AS t)")
    with clickhouse.get_global_client() as client:
        row = client.query(sql, parameters=dict(advanced_ocr.gate_parameters(), t=text)).result_rows[0]
    assert bool(row[0]) is advanced_ocr.page_eligible(text)
    assert tuple(int(value) for value in row[1:]) == advanced_ocr.page_counts(text)


def easy_services(monkeypatch):
    """The publication services, an English image, and Tesseract text that passes the gate."""
    from tasks import ocr_client
    calls = services(monkeypatch)
    view = ready_view(INSTALLED)
    monkeypatch.setattr(automatic, "capability_view", lambda: view)
    monkeypatch.setattr(admin_automatic, "capability_view", lambda: view)
    monkeypatch.setattr("tasks.automatic_ocr.capability_view", lambda: view)
    monkeypatch.setattr(ocr_detection, "detect_text", lambda data: dict(
        has_text=True, script="Latin", model="Latin", text=ENGLISH, box_count=40))
    texts = {"tesseract": ENGLISH, "easyocr": "EasyOCR " + ENGLISH}

    def run(engine, languages, data):
        calls.append((engine, languages))
        return SimpleNamespace(engine=engine, languages=languages, text=texts[engine],
                               raw_json=json.dumps({"text": texts[engine], "words": []}))
    monkeypatch.setattr(ocr_client, "run_ocr", run)
    return calls, texts


def setup_image(client):
    client.insert("vfs_files", [["dataset", "", "/source.png", "image"]],
                  column_names=["collection_dataset", "container_hash", "path", "hash"], settings=WAIT)
    client.insert("image", [["dataset", "image"]], column_names=["collection_dataset", "image_hash"], settings=WAIT)
    client.insert("blobs", [["dataset", "image", 5, 1]],
                  column_names=["collection_dataset", "blob_hash", "blob_size_bytes", "stored_in_clickhouse"],
                  settings=WAIT)


def apply(collection, entry, selection):
    """The apply command of the verification for a published entry, and its selection row `applied`."""
    claim = automatic.claim_identity("operation", selection, "image")
    apply_table_generation_command(GenerationCommand(collection, "image", "apply_ocr_plan", owner_op="operation",
        manifest=json.dumps(dict(dataset="dataset", plan_digest=entry["digest"], publication_epoch=entry["epoch"],
                                 claim=claim)).encode()))
    with clickhouse.get_collection_client(collection) as client:
        admin_automatic.set_selection_state(client, "dataset", selection["generation_id"], "image", "image", "applied")


def labels(client):
    return sorted(row[0] for row in client.query(
        "SELECT DISTINCT extracted_by FROM text_content WHERE file_hash = 'image' "
        "AND (startsWith(extracted_by, 'ocr_') OR startsWith(extracted_by, 'pdfocr_'))").result_rows)


def newest_plan(client):
    return client.query("SELECT plan_digest, state FROM automatic_ocr_plans WHERE hash = 'image' "
                        "ORDER BY revision DESC LIMIT 1").result_rows[0]


def count(collection, client, monkeypatch, on=True):
    monkeypatch.setattr("tasks.dataset_config.collection_advanced_ocr_enabled", lambda name: on)
    wanted = admin_advanced.target(collection, "dataset")
    ctx = selectors.ScopeContext("dataset", "dataset", collection, "r")
    return selectors.select_advanced_ocr(client, ctx, wanted)


def test_an_image_gets_one_easyocr_pass_beside_its_tesseract_pass(collection, tmp_path, monkeypatch):
    calls, texts = easy_services(monkeypatch)
    scope, file = image_scope(collection, tmp_path)
    with clickhouse.get_collection_client(collection) as client:
        setup_image(client)
    base = automatic.execute_file(scope, file, BASE, 2)
    assert base["outcome"] == "published" and calls == [("tesseract", "eng")]
    apply(collection, base, BASE)
    with clickhouse.get_collection_client(collection) as client:
        # The verified base publication wrote its record, with the first dataset revision.
        record = client.query("SELECT base_plan_digest, base_epoch, dataset_revision "
                              "FROM automatic_ocr_base_publications").result_rows
        assert record == [(base["digest"], 1, 1)]
        # The switch is off: the step counts nothing.
        assert count(collection, client, monkeypatch, on=False).count == 0
        selection = count(collection, client, monkeypatch)
        assert selection.count == 1 and selection.detail["pages"] == 1
        generation = selection.detail["generation_id"]
    first = automatic.execute_file(scope, file, advanced(generation), 2)
    # Tesseract gets no request in the advanced run.
    assert first["outcome"] == "published" and calls[1:] == [("easyocr", "en")]
    apply(collection, first, advanced(generation))
    with clickhouse.get_collection_client(collection) as client:
        assert labels(client) == ["ocr_easyocr_en", "ocr_tesseract_eng"]
        assert newest_plan(client) == (first["digest"], "applied")
        # Advanced output writes no record.
        assert client.query("SELECT count() FROM automatic_ocr_base_publications").result_rows[0][0] == 1
        # The base selection reads the advanced plan as the applied base plan.
        assert admin_automatic.selection_reasons(admin_automatic._Reader(client), "dataset", admin_automatic.target(),
                                                 INSTALLED) == {}
        assert count(collection, client, monkeypatch).count == 0
    # A second advanced run with the same coverage reuses the publication without a request.
    reused = automatic.execute_file(scope, file, advanced("g-again"), 2)
    assert reused == dict(outcome="reused", digest=first["digest"], epoch=first["epoch"]) and len(calls) == 2
    # A base reuse of the advanced plan verifies both outputs and keeps them.
    assert automatic.execute_file(scope, file, {"generation_id": "g-reuse", "mode": "base", "origin_mode": ""},
                                  2)["outcome"] == "reused"
    # The switch off and a base update: the EasyOCR label stays.
    from tasks import stage_versions
    monkeypatch.setitem(stage_versions.STAGE_VERSIONS, "ocr_image", stage_versions.STAGE_VERSIONS["ocr_image"] + 1)
    texts["tesseract"] = ENGLISH + " A changed base page."
    update = {"generation_id": "g-base2", "mode": "base", "origin_mode": ""}
    monkeypatch.setattr("tasks.P3_parse_files.ocr_reconciliation.reconcile_plan",
                        lambda client, params, file, kind, plan, ranges, render_failed=(): plan)
    second_base = automatic.execute_file(scope, file, update, 2)
    assert second_base["outcome"] == "published" and calls[-1] == ("tesseract", "eng")
    apply(collection, second_base, update)
    with clickhouse.get_collection_client(collection) as client:
        assert labels(client) == ["ocr_easyocr_en", "ocr_tesseract_eng"]
        kept = json.loads(client.query("SELECT plan_json FROM automatic_ocr_plans WHERE plan_digest = {p:String} "
                                       "ORDER BY revision DESC LIMIT 1",
                                       parameters={"p": second_base["digest"]}).result_rows[0][0])
        assert kept["kept_advanced"]["plan_digest"] == first["digest"]
        assert count(collection, client, monkeypatch, on=False).count == 0
        # The switch on again: the new base content makes the EasyOCR output stale.
        stale = count(collection, client, monkeypatch)
        assert stale.count == 1
        rows = admin_automatic.selection_rows(client, SimpleNamespace(
            collection_dataset="dataset", selection=advanced(stale.detail["generation_id"]), after="", after_kind=""))
        assert [(h, kind, sorted(reasons)) for h, kind, reasons in rows] == [
            ("image", "image", ["advanced_stale", "pages:1"])]
    third = automatic.execute_file(scope, file, advanced(stale.detail["generation_id"]), 2)
    assert third["outcome"] == "published" and calls[-1] == ("easyocr", "en")
    with clickhouse.get_collection_client(collection) as client:
        assert labels(client) == ["ocr_easyocr_en", "ocr_tesseract_eng"]


def test_a_base_change_during_the_advanced_recognition_publishes_nothing(collection, tmp_path, monkeypatch):
    from tasks.P3_parse_files import base_publications
    from temporalio.exceptions import ApplicationError
    calls, _texts = easy_services(monkeypatch)
    scope, file = image_scope(collection, tmp_path)
    with clickhouse.get_collection_client(collection) as client:
        setup_image(client)
    base = automatic.execute_file(scope, file, BASE, 2)
    apply(collection, base, BASE)
    original = automatic.image_output

    def changed(params, file, engine, languages, plan):
        # A new base publication record arrives while EasyOCR runs.
        with clickhouse.get_collection_client(collection) as client:
            base_publications.write_record(client, "dataset", "image", "image", base["digest"], base["epoch"],
                                           "another content", [])
        return original(params, file, engine, languages, plan)
    monkeypatch.setattr(automatic, "image_output", changed)
    with pytest.raises(ApplicationError) as raised:
        automatic.execute_file(scope, file, advanced("g-advanced"), 2)
    assert raised.value.type == automatic.ADVANCED_BASE_CHANGED
    assert calls == [("tesseract", "eng"), ("easyocr", "en")]
    with clickhouse.get_collection_client(collection) as client:
        # No stale coverage: no EasyOCR label, and the base plan is the newest row again.
        assert labels(client) == ["ocr_tesseract_eng"]
        assert newest_plan(client) == (base["digest"], "applied")


def test_historical_publications_without_a_record_are_counted(collection, tmp_path, monkeypatch):
    """Applied plans from before the records get their record without a request: adoption-only output and policy 2."""
    calls, _texts = easy_services(monkeypatch)
    scope, file = image_scope(collection, tmp_path)
    with clickhouse.get_collection_client(collection) as client:
        setup_image(client)
        # Earlier Tesseract output of the document pass: the base plan adopts it without a request.
        client.insert("raw_ocr_results", [["dataset", "image", "tesseract", "eng", 0.9, 1, "",
                      json.dumps(dict(text=ENGLISH, words=[], engine="tesseract", languages="eng"))]],
                      column_names=["collection_dataset", "image_hash", "engine", "languages", "confidence",
                                    "run_time_ms", "result_hash", "raw_json"], settings=WAIT)
        client.insert("text_content", [["dataset", "image", "ocr_tesseract_eng", 1, ENGLISH, len(ENGLISH), 1]],
                      column_names=["collection_dataset", "file_hash", "extracted_by", "page_id", "text", "text_bytes",
                                    "version"], settings=WAIT)
    adopted = automatic.execute_file(scope, file, BASE, 2)
    apply(collection, adopted, BASE)
    assert calls == []
    with clickhouse.get_collection_client(collection) as client:
        row = client.query("SELECT plan_json, has_ocr_output FROM automatic_ocr_plans WHERE plan_digest = {p:String} "
                           "ORDER BY revision DESC LIMIT 1", parameters={"p": adopted["digest"]}).result_rows[0]
        plan = json.loads(row[0])
        assert [(bool(page["passes"]), bool(page["adopted"])) for page in plan["pages"]] == [(False, True)]
        client.command("TRUNCATE TABLE automatic_ocr_base_publications")
        assert count(collection, client, monkeypatch).count == 1
        assert client.query("SELECT base_plan_digest FROM automatic_ocr_base_publications").result_rows == [
            (adopted["digest"],)]
        # The same publication as a policy 2 plan without a document decision: the decision of the
        # current detection gives the language.
        plan.pop("document_decision")
        plan["policy_version"] = 2
        automatic.write_plan(client, plan, "applied", presence=int(row[1]))
        for table in ("automatic_ocr_base_publications", "automatic_ocr_selection_generations"):
            client.command(f"TRUNCATE TABLE {table}")
        selection = count(collection, client, monkeypatch)
        assert selection.count == 1 and selection.detail["pages"] == 1
    assert calls == []
