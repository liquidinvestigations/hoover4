"""The automatic updates switch of a collection and a dataset."""

import itertools

import pytest
from click.testing import CliRunner

from database import operations
from database import processing_updates as state
from tasks import dataset_config
from tasks.P_admin import automatic_updates
from tasks.P_admin.updates import activities, registry
from tasks.P_admin.updates.params import CheckUpdatesParams, RunUpdateParams


# ---- the effective value -------------------------------------------------------------------

@pytest.mark.parametrize("installation,collection,dataset", list(itertools.product([True, False], repeat=3)))
def test_the_effective_value_of_each_combination(installation, collection, dataset):
    switches = {"c": collection, "c_ds": dataset}
    on_collection = dataset_config.automatic_updates_off_by(installation, switches, "c")
    on_dataset = dataset_config.automatic_updates_off_by(installation, switches, "c", "c_ds")
    assert (not on_collection) == (installation and collection)
    assert (not on_dataset) == (installation and collection and dataset)
    expected = ("installation" if not installation else "collection" if not collection
                else "dataset" if not dataset else "")
    assert on_dataset == expected


def test_a_scope_without_a_row_is_on():
    assert dataset_config.automatic_updates_off_by(True, {}, "c", "c_ds") == ""


# ---- the coordinator -------------------------------------------------------------------------

@pytest.fixture
def coordinator(monkeypatch):
    """A coordinator pass over stub storage. `env` holds what each read returns."""
    env = {"collections": ["a", "b"], "datasets": [], "switches": {}, "live": [],
           "applied": {}, "installation": True}

    def calculate(ctx, wanted, targets):
        rows = {step_id: {"desired_fingerprint": want.fingerprint, "automatic_files": 3,
                          "pending_files": 3, "detail": "{}"}
                for step_id, want in wanted.items()}
        rows[""] = {"automatic_files": 0, "pending_files": 3}
        env.setdefault("calculated", []).append(ctx.scope_id)
        return rows

    monkeypatch.setattr(activities, "_scopes", lambda: (env["collections"], env["datasets"]))
    monkeypatch.setattr(state, "input_revisions", lambda: {"datasets": {}, "collections": {}})
    monkeypatch.setattr(state, "stored_checks", lambda scopes=(): {})
    monkeypatch.setattr(state, "stored_applied", lambda scopes=(): dict(env["applied"]))
    monkeypatch.setattr(state, "attempts_at", lambda: {})
    monkeypatch.setattr(operations, "live_operations", lambda limit=500: list(env["live"]))
    monkeypatch.setattr(operations, "operation_caps", lambda: {
        name: 2 for name in (*operations.KINDS, *operations.TRACK_CAP_CLASSES)})
    monkeypatch.setattr(activities, "automatic_enabled", lambda: env["installation"])
    monkeypatch.setattr(dataset_config, "automatic_update_switches", lambda: dict(env["switches"]))
    monkeypatch.setattr(activities, "_desired", lambda ctx: (
        {s.step_id: registry.Desired(s.step_id, "F-" + s.step_id, "1", "")
         for s in registry.steps_of(ctx.scope_kind)}, {}))
    monkeypatch.setattr(activities, "_calculate", calculate)
    monkeypatch.setattr(activities, "_record_zero_work", lambda ctx, rows, applied: None)
    return env


def _pass(tracks=False):
    return activities.check_processing_updates(CheckUpdatesParams([], tracks=tracks))


def test_a_collection_that_is_off_keeps_its_counts_and_gets_no_candidate(coordinator):
    coordinator["switches"] = {"b": False}
    result = _pass()
    assert coordinator["calculated"] == ["a", "b"]
    assert [c.scope_id for c in result.candidates] == ["a"]
    assert result.off_scopes == {"b": "collection"}
    # The next pass after the switch goes on gives the second candidate.
    coordinator["switches"] = {"b": True}
    result = _pass()
    assert [c.scope_id for c in result.candidates] == ["a", "b"]
    assert result.off_scopes == {}


def test_the_installation_switch_holds_every_scope(coordinator):
    coordinator["installation"] = False
    result = _pass()
    assert result.candidates == []
    assert result.automatic is False
    assert result.off_scopes == {"a": "installation", "b": "installation"}


def _collection_applied():
    return {("c", s.step_id): {"applied_fingerprint": "F-" + s.step_id}
            for s in registry.steps_of("collection")}


def test_a_dataset_that_is_off_inside_a_collection_that_is_on(coordinator):
    coordinator.update(collections=["c"], datasets=[("c_x", "c"), ("c_y", "c")],
                       applied=_collection_applied(), switches={"c_y": False})
    result = _pass()
    assert [c.scope_id for c in result.candidates] == ["c_x"]
    assert result.off_scopes == {"c_y": "dataset"}


def test_the_datasets_of_a_collection_that_is_off_wait(coordinator):
    coordinator.update(collections=["c"], datasets=[("c_x", "c")],
                       applied=_collection_applied(), switches={"c": False, "c_x": True})
    result = _pass()
    assert result.candidates == []
    assert result.off_scopes == {"c": "collection", "c_x": "collection"}


def test_a_running_automatic_operation_stays_when_its_scope_goes_off(coordinator):
    coordinator.update(collections=["c"], datasets=[("c_x", "c")], applied=_collection_applied(),
                       switches={"c_x": False})
    coordinator["live"] = [{"op_id": "op-1", "kind": "update_dataset", "state": "running",
                            "target_kind": "dataset", "collectionname": "c",
                            "collection_dataset": "c_x", "user_id": registry.AUTOMATIC_USER,
                            "detail": "{}"}]
    result = _pass(tracks=True)
    assert result.candidates == []
    # The coordinator keeps the live operation, and nothing cancels it.
    assert result.live == {"op-1": "running"}


def test_a_setting_write_holds_no_scope(coordinator):
    coordinator["live"] = [{"op_id": "s-1", "kind": "set_automatic_updates", "state": "running",
                            "target_kind": "collection", "collectionname": "a",
                            "collection_dataset": "", "user_id": "admin", "detail": "{}"}]
    assert [c.scope_id for c in _pass().candidates] == ["a", "b"]


def test_a_manual_start_works_in_a_scope_that_is_off(monkeypatch):
    rows = {s.step_id: {"pending_files": 7, "detail": "{}"} for s in registry.STEPS}
    monkeypatch.setattr(state, "stored_applied", lambda scopes=(): {
        ("c", "search_schema"): {"applied_fingerprint": "F-search_schema"}})
    monkeypatch.setattr(state, "input_revisions", lambda: {"datasets": {}, "collections": {}})
    monkeypatch.setattr(activities, "_desired", lambda ctx: (
        {s.step_id: registry.Desired(s.step_id, "F-" + s.step_id, "1", "")
         for s in registry.steps_of(ctx.scope_kind)}, {}))
    monkeypatch.setattr(activities, "_calculate", lambda ctx, wanted, targets: rows)
    monkeypatch.setattr(activities, "automatic_enabled", lambda: False)
    monkeypatch.setattr(dataset_config, "automatic_update_switches",
                        lambda: {"c": False, "c_ds": False})
    params = RunUpdateParams("op", "dataset", "c", "c_ds", ["ocr"], {"ocr": "F-ocr"})
    snapshot = activities.snapshot_processing_update(params)
    assert [s.step_id for s in snapshot.steps] == ["ocr"]


# ---- the operation ---------------------------------------------------------------------------

@pytest.fixture
def scopes(monkeypatch):
    env = {"stored": {}, "submitted": []}
    monkeypatch.setattr(automatic_updates, "_collections", lambda: ["c", "d"])
    monkeypatch.setattr(automatic_updates, "_datasets", lambda collectionname="": [
        (cd, c) for cd, c in [("c_x", "c"), ("d_y", "d")] if not collectionname or c == collectionname])
    monkeypatch.setattr(automatic_updates, "_stored_values", lambda: dict(env["stored"]))
    monkeypatch.setattr(automatic_updates, "_installation", lambda: True)

    def submit(kind, collectionname="", collection_dataset="", user_id="cli", detail=None, **_):
        env["submitted"].append({"kind": kind, "collectionname": collectionname,
                                 "collection_dataset": collection_dataset, "user_id": user_id,
                                 "detail": detail})
        env["stored"][collection_dataset or collectionname] = (
            "true" if detail["value"] == "on" else "false")
        return f"op-{len(env['submitted'])}"

    from tasks.P_ops import cli
    monkeypatch.setattr(cli, "submit_operation", submit)
    monkeypatch.setattr(cli, "tail_operation", lambda op_id, deadline_seconds=None: "finished")

    def end(code):
        raise SystemExit(code)

    monkeypatch.setattr(cli, "end_process", end)
    return env


def test_the_operation_records_the_scope_both_values_and_the_user(scopes):
    op_id = automatic_updates.request_switch("c", "c_x", False, user_id="admin")
    assert op_id == "op-1"
    assert scopes["submitted"] == [{
        "kind": "set_automatic_updates", "collectionname": "c", "collection_dataset": "c_x",
        "user_id": "admin", "detail": {"scope": "dataset", "previous": "on", "value": "off"}}]


def test_a_request_for_the_stored_value_writes_no_operation(scopes):
    assert automatic_updates.request_switch("c", "", True) == ""
    scopes["stored"]["c"] = "false"
    assert automatic_updates.request_switch("c", "", False) == ""
    assert scopes["submitted"] == []


def test_a_setting_kind_takes_no_lock_and_names_its_dataset(monkeypatch):
    written = []
    monkeypatch.setattr(operations, "assert_lock_free",
                        lambda *args: pytest.fail("a setting write took the lock"))
    monkeypatch.setattr(operations, "_insert_row", written.append)
    row = operations.create_operation("set_automatic_updates", "c", "c_x",
                                      detail={"value": "off"}, user_id="admin")
    assert row["target_kind"] == "dataset"
    assert row["op_id"].startswith("set_automatic_updates-c_x-")
    assert operations.create_operation("set_automatic_updates", "c")["target_kind"] == "collection"
    assert operations.admission_conflicts(row) == []
    where, _ = operations.target_clause("update_dataset", "c", "c_x")
    assert "set_automatic_updates" in where
    assert "set_automatic_updates" in operations.DRIVEN_KINDS


def test_the_activity_writes_the_switch(monkeypatch):
    from tasks.P_ops import activities as ops_activities
    from tasks.P_ops.params import OperationParams

    written = []
    monkeypatch.setattr(dataset_config, "set_dataset_setting",
                        lambda scope, key, value: written.append((scope, key, value)))
    message = ops_activities.write_automatic_updates_switch(OperationParams(
        "op", "set_automatic_updates", "c", "c_x", detail={"value": "off"}))
    assert written == [("c_x", "updates.automatic", "false")]
    assert message == "Automatic updates of c_x are off."


# ---- the CLI ---------------------------------------------------------------------------------

def _run(*args):
    from main import cli
    return CliRunner().invoke(cli, ["automatic-updates", *args])


def test_the_cli_turns_one_collection_and_one_dataset_off(scopes):
    result = _run("off", "c")
    assert result.exit_code == 0, result.output
    assert "c  off (collection switch)" in result.output
    result = _run("off", "d", "--dataset", "y")
    assert result.exit_code == 0, result.output
    assert scopes["submitted"][-1]["collection_dataset"] == "d_y"
    assert "d_y  off (dataset switch)" in result.output


def test_the_cli_all_writes_every_collection_switch_and_no_dataset_switch(scopes):
    scopes["stored"]["c_x"] = "false"
    result = _run("off", "--all")
    assert result.exit_code == 0, result.output
    assert [s["collectionname"] for s in scopes["submitted"]] == ["c", "d"]
    assert all(s["collection_dataset"] == "" for s in scopes["submitted"])
    result = _run("on", "--all")
    assert result.exit_code == 0, result.output
    assert len(scopes["submitted"]) == 4
    assert scopes["stored"]["c_x"] == "false"


def test_the_cli_refuses_an_unknown_name_with_status_2(scopes):
    assert _run("on", "nope").exit_code == 2
    assert _run("on", "c", "--dataset", "nope").exit_code == 2
    assert scopes["submitted"] == []


def test_the_cli_list_prints_the_stored_and_the_effective_value(scopes):
    scopes["stored"].update(c="false", c_x="true")
    result = _run("list")
    assert result.exit_code == 0, result.output
    assert result.output.splitlines() == [
        "c  stored false  effective off (collection switch)",
        "  c_x  stored true  effective off (collection switch)",
        "d  stored -  effective on",
        "  d_y  stored -  effective on",
    ]


def test_admission_starts_a_setting_write_beside_a_running_update(monkeypatch):
    from tasks.P_ops.activities import admit_operation

    row = {"op_id": "s-1", "kind": "set_automatic_updates", "state": "pending",
           "collectionname": "c", "collection_dataset": "", "row_version": 1}
    written = []
    monkeypatch.setattr(operations, "get_operation", lambda op_id: dict(row))
    monkeypatch.setattr(operations, "count_admission",
                        lambda row: pytest.fail("a setting write counted a cap"))
    monkeypatch.setattr(operations, "update_operation",
                        lambda op_id, base_row=None, **changes: written.append(changes))
    assert admit_operation("s-1") == "running"
    assert written[0]["state"] == "running"
    assert "set_automatic_updates" not in operations.operation_caps()


def test_a_setting_write_cannot_be_run_again():
    from database.operation_inputs import MissingOperationInput, project_inputs

    with pytest.raises(MissingOperationInput, match="a new request that reads the stored value"):
        project_inputs("set_automatic_updates", "c", "",
                       '{"scope": "collection", "previous": "on", "value": "off"}')


def test_a_running_setting_write_holds_no_slot_and_no_dataset_state():
    from datetime import datetime

    from database.dataset_stats import DONE, dataset_state

    setting = {"op_id": "s-1", "kind": "set_automatic_updates", "state": "running",
               "target_kind": "collection", "collectionname": "c", "collection_dataset": "",
               "started_at": datetime(2026, 1, 1), "track": ""}
    waiting = {"op_id": "u-1", "kind": "update_dataset", "state": "pending",
               "target_kind": "dataset", "collectionname": "c", "collection_dataset": "c_x",
               "started_at": datetime(2026, 1, 2), "track": ""}
    older = dict(waiting, op_id="u-0", started_at=datetime(2026, 1, 1, 12))
    assert operations.admission_counts(waiting, [setting, older, waiting]) == (0, 1)
    assert dataset_state("c_x", [setting]) == DONE


def test_the_end_of_a_setting_write_refreshes_no_statistics(monkeypatch):
    from database import dataset_stats

    monkeypatch.setattr(operations, "update_operation",
                        lambda op_id, **changes: {"kind": "set_automatic_updates", "collectionname": "c"})
    monkeypatch.setattr(dataset_stats, "refresh_dataset_stats_logged",
                        lambda name: pytest.fail("a setting write refreshed statistics"))
    assert operations.finish_operation("s-1", "finished")["kind"] == "set_automatic_updates"
