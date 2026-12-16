"""The automatic updates switch of a collection and of a dataset.

The switch is the setting `updates.automatic` (`dataset_config.KEY_AUTOMATIC_UPDATES`).
The coordinator of the processing updates starts no automatic update operation for a
scope whose switch is off (`dataset_config.automatic_updates_off_by`). A change of the
switch runs as a `set_automatic_updates` operation, so the operations log records the
scope, the earlier value, the new value and the user. A request for the value that is
already stored starts no operation.

The CLI (`main.py automatic-updates`) uses this module. The website starts the same
operation kind from the admin pages (`website/backend/src/api/admin/automatic_updates.rs`).
"""

from dataclasses import dataclass
from typing import List

#: The operation kind of a switch change.
KIND = "set_automatic_updates"


class UnknownScope(ValueError):
    """The collection or the dataset of a request does not exist."""


@dataclass(frozen=True)
class SwitchLine:
    """One scope in `automatic-updates list`."""

    collectionname: str
    collection_dataset: str
    #: `true`, `false`, or "" when the scope has no row.
    stored: str
    effective: bool
    #: The switch that holds the scope, or "" when its automatic updates are on.
    off_by: str


def _installation() -> bool:
    from tasks.P_admin.updates.activities import automatic_enabled

    return automatic_enabled()


def _stored_values() -> dict:
    """The stored value of every switch row by scope, read now and not from the cache."""
    from database.clickhouse import get_global_client
    from tasks.dataset_config import KEY_AUTOMATIC_UPDATES

    with get_global_client() as client:
        rows = client.query(
            "SELECT collection_dataset, argMax((value, is_deleted), setting_version_us) "
            "FROM dataset_settings WHERE key = {key:String} GROUP BY collection_dataset",
            parameters={"key": KEY_AUTOMATIC_UPDATES}).result_rows
    return {str(scope): str(value) for scope, (value, deleted) in rows if not deleted}


def _collections() -> List[str]:
    from database.clickhouse import get_global_client

    with get_global_client() as client:
        rows = client.query("SELECT collectionname FROM collections FINAL WHERE is_deleted = 0 "
                            "ORDER BY collectionname").result_rows
    return [str(name) for (name,) in rows]


def _datasets(collectionname: str = "") -> List[tuple]:
    """`(collection_dataset, collectionname)` of each live dataset, optionally of one collection."""
    from database.clickhouse import get_global_client

    with get_global_client() as client:
        rows = client.query(
            "SELECT collection_dataset, collectionname FROM dataset FINAL WHERE is_deleted = 0 "
            "AND ({c:String} = '' OR collectionname = {c:String}) "
            "ORDER BY collectionname, collection_dataset",
            parameters={"c": collectionname}).result_rows
    return [(str(cd), str(c)) for cd, c in rows]


def list_switches() -> List[SwitchLine]:
    """Each collection, followed by its datasets, with the stored and the effective value."""
    from tasks.dataset_config import automatic_updates_off_by

    installation = _installation()
    stored = _stored_values()
    switches = {scope: value != "false" for scope, value in stored.items()}
    by_collection: dict = {}
    for collection_dataset, collectionname in _datasets():
        by_collection.setdefault(collectionname, []).append(collection_dataset)
    lines = []
    for collectionname in _collections():
        off_by = automatic_updates_off_by(installation, switches, collectionname)
        lines.append(SwitchLine(collectionname, "", stored.get(collectionname, ""), not off_by, off_by))
        for collection_dataset in by_collection.get(collectionname, []):
            off_by = automatic_updates_off_by(installation, switches, collectionname, collection_dataset)
            lines.append(SwitchLine(collectionname, collection_dataset,
                                    stored.get(collection_dataset, ""), not off_by, off_by))
    return lines


def resolve_scope(collectionname: str, dataset: str = "") -> str:
    """The `collection_dataset` of `dataset` in a collection, or "" for the collection.

    `dataset` is the dataset name or the full `collection_dataset`. Raises `UnknownScope`.
    """
    if collectionname not in _collections():
        raise UnknownScope(f"No collection named {collectionname}.")
    if not dataset:
        return ""
    from tasks.P0_scan_disk.submit_job import compose_collection_dataset

    known = {cd for cd, _ in _datasets(collectionname)}
    for candidate in (compose_collection_dataset(collectionname, dataset), dataset):
        if candidate in known:
            return candidate
    raise UnknownScope(f"No dataset named {dataset} in the collection {collectionname}.")


def request_switch(collectionname: str, collection_dataset: str, on: bool,
                   user_id: str = "cli") -> str:
    """Start the operation that sets one switch. Returns its id, or "" for no change.

    A scope without a row is on, so a request for `on` without a row starts nothing.
    """
    from tasks.P_ops.cli import submit_operation

    scope = collection_dataset or collectionname
    stored = _stored_values().get(scope, "")
    previous = stored != "false"
    if previous == on:
        return ""
    return submit_operation(KIND, collectionname=collectionname,
                            collection_dataset=collection_dataset, user_id=user_id,
                            detail={"scope": "dataset" if collection_dataset else "collection",
                                    "previous": "on" if previous else "off",
                                    "value": "on" if on else "off"})


def effective_value(collectionname: str, collection_dataset: str = "") -> SwitchLine:
    """The stored and the effective value of one scope, read now."""
    from tasks.dataset_config import automatic_updates_off_by

    stored = _stored_values()
    switches = {scope: value != "false" for scope, value in stored.items()}
    off_by = automatic_updates_off_by(_installation(), switches, collectionname, collection_dataset)
    return SwitchLine(collectionname, collection_dataset,
                      stored.get(collection_dataset or collectionname, ""), not off_by, off_by)
