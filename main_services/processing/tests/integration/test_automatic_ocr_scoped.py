"""Scoped automatic OCR runs with real collection storage and substituted OCR transport."""

import json
import time
from datetime import datetime, timezone

import pytest

from database import clickhouse
from tasks.automatic_ocr import ready_view
from tasks.P_admin import automatic_ocr as admin_automatic
from tasks.P_admin.automatic_ocr import AutomaticOcrScope
from tasks.P3_parse_files import automatic_ocr as automatic
from .test_automatic_ocr_publication import image_scope, seed, services
from .test_table_publication_receipts import collection
from .test_archive_and_index_publication import search_collection

pytestmark = pytest.mark.integration

RETRY = {"generation_id": "g-retry", "mode": "retry", "origin_mode": "base"}


def generation(client, selection, rows, state="complete"):
    """Write one selection generation and its rows, as the selection build writes them."""
    revision = time.time_ns() // 1000
    client.insert("automatic_ocr_selection_generations", [["dataset", selection["generation_id"], selection["mode"],
        "target", "input", state, len(rows), datetime.now(timezone.utc), revision]],
        column_names=["collection_dataset", "generation_id", "mode", "target_digest", "input_revision", "state",
                      "rows", "created_at", "revision"], settings={"async_insert": 1, "wait_for_async_insert": 1})
    if rows:
        client.insert("automatic_ocr_selection", [["dataset", selection["generation_id"], h, kind, ["no_accepted_plan"],
            row_state, revision] for h, kind, row_state in rows],
            column_names=["collection_dataset", "generation_id", "hash", "source_kind", "reasons", "state", "revision"],
            settings={"async_insert": 1, "wait_for_async_insert": 1})


def selection_states(client, generation_id):
    return client.query("SELECT hash, source_kind, state FROM automatic_ocr_selection FINAL "
        "WHERE generation_id = {g:String} ORDER BY hash", parameters={"g": generation_id}).result_rows


def test_the_scoped_listing_reads_only_its_complete_generation(collection, monkeypatch):
    monkeypatch.setattr(admin_automatic, "capability_view", lambda: ready_view({"tesseract": ["Latin"], "easyocr": []}))
    selected = [f"s{index:02d}" for index in range(33)]
    unrelated = [f"u{index:02d}" for index in range(5)]
    with clickhouse.get_collection_client(collection) as client:
        for h in selected + unrelated + ["done"]:
            client.insert("vfs_files", [["dataset", "", f"/{h}.png", h]],
                          column_names=["collection_dataset", "container_hash", "path", "hash"])
            client.insert("image", [["dataset", h]], column_names=["collection_dataset", "image_hash"])
            client.insert("blobs", [["dataset", h, 5, 1]],
                          column_names=["collection_dataset", "blob_hash", "blob_size_bytes", "stored_in_clickhouse"])
        generation(client, RETRY, [(h, "image", "pending") for h in selected] + [("done", "image", "applied")])
        generation(client, {"generation_id": "g-open", "mode": "base"}, [("u00", "image", "pending")], state="building")
    # Old input: the listing behaves as before and lists every file without an applied plan.
    old = admin_automatic.list_automatic_ocr_files(AutomaticOcrScope(collection, "dataset", "op"))
    assert [item["item_hash"] for item in old] == sorted(selected + unrelated + ["done"])[:32]
    assert all("kind" not in item for item in old)
    scope = AutomaticOcrScope(collection, "dataset", "op", selection=RETRY)
    pages = []
    while True:
        page = admin_automatic.list_automatic_ocr_files(scope)
        if not page:
            break
        pages.append(page)
        # The cursor is (hash, source kind). A new activity starts from it, as after a restart.
        scope = AutomaticOcrScope(collection, "dataset", "op", page[-1]["item_hash"], selection=RETRY,
                                  after_kind=page[-1]["kind"])
    assert [len(page) for page in pages] == [32, 1]
    assert [item["item_hash"] for page in pages for item in page] == selected
    assert all(item["kind"] == "image" and item["routes"] == ["image"] for page in pages for item in page)
    with pytest.raises(RuntimeError, match="not complete"):
        admin_automatic.list_automatic_ocr_files(AutomaticOcrScope(collection, "dataset", "op",
            selection={"generation_id": "g-open", "mode": "base", "origin_mode": ""}))
    with clickhouse.get_collection_client(collection) as client:
        # Listing changes no row: the rows stay pending until a verified outcome.
        assert {state for _h, _kind, state in selection_states(client, "g-retry")} == {"pending", "applied"}


def test_a_base_and_a_repair_run_of_one_operation_get_two_claims(collection, tmp_path, monkeypatch):
    calls = services(monkeypatch)
    scope, file = image_scope(collection, tmp_path)
    base = {"generation_id": "g-base", "mode": "base", "origin_mode": ""}
    repair = {"generation_id": "g-repair", "mode": "repair", "origin_mode": ""}
    with clickhouse.get_collection_client(collection) as client:
        seed(client)
    first = automatic.execute_file(scope, file, base, 2)
    assert calls == [("tesseract", "Latin")]
    # A changed stage version rejects the published output, so the second plan needs its own OCR.
    from tasks import stage_versions
    monkeypatch.setitem(stage_versions.STAGE_VERSIONS, "ocr_image", stage_versions.STAGE_VERSIONS["ocr_image"] + 1)
    second = automatic.execute_file(scope, file, repair, 2)
    assert calls == [("tesseract", "Latin"), ("tesseract", "Latin")]
    assert first["outcome"] == second["outcome"] == "published"
    assert first["digest"] != second["digest"] and (first["epoch"], second["epoch"]) == (1, 2)
    # An activity retry of the repair run keeps its own claim and makes no request.
    assert automatic.execute_file(scope, file, repair, 2) == second
    assert len(calls) == 2
    base_claim, repair_claim = "operation/ocr/base/image/g-base", "operation/ocr/repair/image/g-repair"
    with clickhouse.get_collection_client(collection) as client:
        assert client.query("SELECT fingerprint, output_identity, receipt_version, op_id FROM processing_output_receipts FINAL "
            "WHERE stage = 'planned' ORDER BY receipt_version").result_rows == [
            (base_claim, first["digest"], 1, "operation"), (repair_claim, second["digest"], 2, "operation")]
        assert client.query("SELECT fingerprint, output_identity FROM processing_output_receipts FINAL "
            "WHERE stage = 'prepared' ORDER BY fingerprint").result_rows == [
            (base_claim, first["digest"]), (repair_claim, second["digest"])]
        assert automatic.pinned_plan(client, "dataset", "image", "operation", base_claim)["plan_digest"] == first["digest"]
        assert automatic.pinned_plan(client, "dataset", "image", "operation", repair_claim)["plan_digest"] == second["digest"]
        # The unscoped lookup of the operation is unchanged and finds no claim.
        assert automatic.pinned_plan(client, "dataset", "image", "operation") is None
        origins = {row[0]: json.loads(row[1])["diagnostics"]["origin"] for row in client.query(
            "SELECT plan_digest, plan_json FROM automatic_ocr_plans FINAL").result_rows}
        assert origins == {first["digest"]: "base", second["digest"]: "repair"}


def test_a_scoped_publication_reaches_verification_and_its_row(search_collection, monkeypatch):
    from database import manticore
    from tasks.P_admin.automatic_ocr import run_automatic_ocr_files, verify_automatic_ocr_files, verify_ingested_automatic_ocr
    from tasks.P3_parse_files import ocr_detection
    services(monkeypatch)
    monkeypatch.setattr(ocr_detection, "detect_text", lambda data: {"has_text": False})
    monkeypatch.setattr(admin_automatic, "capability_view", automatic.capability_view)
    name = search_collection
    base = {"generation_id": "g-base", "mode": "base", "origin_mode": ""}
    with clickhouse.get_collection_client(name) as client:
        seed(client)
        client.insert("image", [["dataset", "image"]], column_names=["collection_dataset", "image_hash"])
        client.insert("blobs", [["dataset", "image", 5, 1]],
                      column_names=["collection_dataset", "blob_hash", "blob_size_bytes", "stored_in_clickhouse"])
        client.insert("blob_values", [["dataset", "image", "image"]], column_names=["collection_dataset", "blob_hash", "blob_value"])
        generation(client, base, [("image", "image", "pending")])
    scope = AutomaticOcrScope(name, "dataset", "operation", hashes=["image"], selection=base, contract=2)
    result = run_automatic_ocr_files(scope)
    assert list(result) == ["image"] and list(result["image"]) == ["image"]
    entry = result["image"]["image"]
    assert entry["outcome"] == "published" and len(entry["digest"]) == 64 and entry["epoch"] == 1
    assert run_automatic_ocr_files(scope) == result
    with clickhouse.get_collection_client(name) as client:
        client.insert("index_state", [["dataset", "image", name + "_1"]],
                      column_names=["collection_dataset", "file_hash", "shard_name"])
        assert selection_states(client, "g-base") == [("image", "image", "pending")]
    table = manticore.shard_table_name(name, 1)
    with manticore.get_manticore_client() as connection:
        connection.cursor().execute(f"REPLACE INTO {table} (id, collection_dataset, file_hash, extracted_by, page_id, has_ocr_output) "
                                    "VALUES (1, 'dataset', 'image', 'filename_index', -1, 1)")
        connection.commit()
    # The ingestion path reads the prepared receipts of the operation and finds none of the scoped run.
    verify_ingested_automatic_ocr(AutomaticOcrScope(name, "dataset", "operation", hashes=["image"]))
    with clickhouse.get_collection_client(name) as client:
        assert client.query("SELECT state FROM automatic_ocr_plans FINAL").result_rows == [("published",)]
        assert selection_states(client, "g-base") == [("image", "image", "pending")]
    scope.plans = {"image": entry["digest"]}
    verify_automatic_ocr_files(scope)
    with clickhouse.get_collection_client(name) as client:
        assert client.query("SELECT state FROM automatic_ocr_plans FINAL").result_rows == [("applied",)]
        assert selection_states(client, "g-base") == [("image", "image", "applied")]
        assert client.query("SELECT fingerprint FROM processing_output_receipts FINAL WHERE stage = 'published'").result_rows == [
            ("operation/ocr/base/image/g-base",)]


def test_an_applied_publication_is_reused_without_a_plan_or_a_claim(search_collection, tmp_path, monkeypatch):
    from tasks.P_admin.automatic_ocr import run_automatic_ocr_files
    from tasks.P3_parse_files import table_generations
    calls = services(monkeypatch)
    monkeypatch.setattr(admin_automatic, "capability_view", automatic.capability_view)
    name = search_collection
    base = {"generation_id": "g-base", "mode": "base", "origin_mode": ""}
    with clickhouse.get_collection_client(name) as client:
        seed(client)
        client.insert("image", [["dataset", "image"]], column_names=["collection_dataset", "image_hash"])
        client.insert("blobs", [["dataset", "image", 5, 1]],
                      column_names=["collection_dataset", "blob_hash", "blob_size_bytes", "stored_in_clickhouse"])
        client.insert("blob_values", [["dataset", "image", "image"]], column_names=["collection_dataset", "blob_hash", "blob_value"])
        generation(client, base, [("image", "image", "pending")])
    scope = AutomaticOcrScope(name, "dataset", "operation", hashes=["image"], selection=base, contract=2)
    entry = run_automatic_ocr_files(scope)["image"]["image"]
    assert entry["outcome"] == "published" and calls == [("tesseract", "Latin")]
    # The dependent verification ends with this command.
    table_generations.send_command(table_generations.GenerationCommand(name, "image", "apply_ocr_plan",
        owner_op="operation", manifest=json.dumps(dict(dataset="dataset", plan_digest=entry["digest"],
        publication_epoch=1, claim="operation/ocr/base/image/g-base")).encode()))

    def counts(client):
        return (client.query("SELECT count() FROM automatic_ocr_plans").result_rows[0][0],
                client.query("SELECT count() FROM automatic_ocr_output").result_rows[0][0],
                client.query("SELECT stage, count() FROM processing_output_receipts GROUP BY stage ORDER BY stage").result_rows)

    with clickhouse.get_collection_client(name) as client:
        before = counts(client)
        second = {"generation_id": "g-second", "mode": "base", "origin_mode": ""}
        generation(client, second, [("image", "image", "pending")])
        # Without a base publication record, the reuse command writes it from the stored output.
        client.command("TRUNCATE TABLE automatic_ocr_base_publications")
    # A second scoped run: the publication is reused, the row is `reused`, and nothing is written.
    result = run_automatic_ocr_files(AutomaticOcrScope(name, "dataset", "operation-2", hashes=["image"],
                                                       selection=second, contract=2))
    assert result == {"image": {"image": dict(outcome="reused", digest=entry["digest"], epoch=1)}}
    assert calls == [("tesseract", "Latin")]
    with clickhouse.get_collection_client(name) as client:
        assert counts(client) == before
        assert selection_states(client, "g-second") == [("image", "image", "reused")]
        content, pages = automatic.base_publication_content(client, automatic.current_applied_plan(
            client, "dataset", "image")[0])
        assert pages and client.query(
            "SELECT base_plan_digest, base_epoch, base_content_digest, page_digests "
            "FROM automatic_ocr_base_publications").result_rows == [(entry["digest"], 1, content,
                                                                    [tuple(item) for item in pages])]
        assert client.query("SELECT state FROM automatic_ocr_plans FINAL").result_rows == [("applied",)]
    # The ingestion path reuses too, and writes no prepared receipt.
    scope3, file = image_scope(name, tmp_path)
    assert automatic.execute_file(scope3, file, reuse=True) == entry["digest"]
    with clickhouse.get_collection_client(name) as client:
        assert counts(client) == before
    # A publication between the comparison and the command refuses the reuse.
    original = table_generations.send_command

    def competing(command):
        if command.action == "reuse_ocr_plan":
            with clickhouse.get_collection_client(name) as client:
                client.insert("processing_output_receipts", [["dataset", "image", "automatic_ocr", "other", "rival",
                    "published", "rival", 2]], column_names=["collection_dataset", "file_hash", "output_kind",
                    "output_identity", "fingerprint", "stage", "op_id", "receipt_version"],
                    settings={"async_insert": 1, "wait_for_async_insert": 1})
        return original(command)

    monkeypatch.setattr(table_generations, "send_command", competing)
    with clickhouse.get_collection_client(name) as client:
        plan, _revision = automatic.current_applied_plan(client, "dataset", "image")
        from tasks.P3_parse_files.batch_runner import StageBatchParams
        params = StageBatchParams(name, "dataset", "", op_id="operation-3")
        from tasks import ocr_phases
        assert automatic.reuse_publication(client, params, "image", "image", [1], "image", automatic.capability_view(),
                                           None, ocr_phases.PhaseRecord()) is None
