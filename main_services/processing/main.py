"""CLI entry point for processing services, including migrations and workers."""

from tasks import temporal_client
import click
import asyncio

import logging
logging.basicConfig(level=logging.INFO)
log = logging.getLogger(__name__)

@click.group()
def cli():
    pass

@cli.command()
def version():
    print("0.0.0")


@cli.command()
def migrate():
    """Run all database migrations."""
    from database.clickhouse import clickhouse_migrate
    from database.s3 import SYSTEM_BUCKET
    clickhouse_migrate()
    from database.s3 import ensure_bucket
    # Only the system bucket. A collection's bucket is created with the collection, so
    # there is nothing here that knows which collections exist yet.
    ensure_bucket(SYSTEM_BUCKET)
    from database.manticore import manticore_migrate
    manticore_migrate()


@cli.command(name="activate-board-node-ids")
def activate_board_node_ids():
    """Give new board nodes permanent slug ids (`board_node_identity_version` 2).

    Run it once, after the migrations, the worker and the website of this revision are
    deployed. Existing nodes keep their ids. A second run changes nothing.
    """
    from tasks.P_board.commands import activate_slug_identity

    try:
        before, after = activate_slug_identity()
    except RuntimeError as e:
        raise click.ClickException(str(e))
    print(f"board_node_identity_version {before} -> {after}")


@cli.command(name="board-replace-fact")
@click.option("--board", "board_id", required=True, help="The board id.")
@click.option("--fact", "fact_id", required=True, help="The id of the finding to replace.")
def board_replace_fact(board_id: str, fact_id: str):
    """Replace a board finding with the report of its explore.

    The command reads the report version that the explore pinned, runs the small call for
    the kind, the open questions and the slug, and submits `replace_fact`. The old node stays
    on the board as replaced. A second run with the same ids submits nothing.
    """
    from tasks.P_ops.cli import board_replace_fact as replace, end_process

    result = replace(board_id, fact_id)
    print(f"{result['request_id']} {result['state']} {result['fact_id']} {result['error']}".rstrip())
    end_process(0 if result["state"] in ("committed", "prepared", "pending") else 1)


@cli.command()
@click.argument("collectionname", type=str)
def ensure_collection(collectionname: str):
    """Create a collection's ClickHouse database and bucket if missing, and migrate it.

    Idempotent. Note this does NOT create the `collections` row - collections are
    created in the admin UI; this only provisions the storage for one that exists.
    """
    from database.s3 import ensure_collection_storage

    try:
        db_name = ensure_collection_storage(collectionname)
    except ValueError as e:
        raise click.ClickException(str(e))
    log.info("Collection database ready: %s", db_name)
    print(db_name)


@cli.command(name="create-collection")
@click.argument("collectionname", type=str)
@click.option("--fullname", type=str, default="", help="Human-readable display name.")
@click.option("--public/--no-public", "is_public", default=False,
              help="Readable by every user, rather than by group grant only.")
def create_collection(collectionname: str, fullname: str, is_public: bool):
    """Register a collection and provision its storage.

    The scripted equivalent of creating a collection in the admin UI: it writes the
    `collections` row the UI writes and then does what `ensure-collection` does, so one
    command leaves a collection that can be ingested into. Idempotent, so an ingest
    script that re-runs is safe.

    `--public` is worth stating explicitly. A collection is restricted by default and is
    then visible only through a group grant; a demo that shows its collections anyway
    needs this flag recorded, rather than relying on every user already being in the
    right group.
    """
    from database.clickhouse import get_global_client, validate_collectionname
    from database.s3 import ensure_collection_storage

    try:
        validate_collectionname(collectionname)
    except ValueError as e:
        raise click.ClickException(str(e))

    with get_global_client() as client:
        existing = client.query(
            "SELECT fullname, is_public FROM collections FINAL "
            "WHERE collectionname = {name:String} AND is_deleted = 0",
            parameters={"name": collectionname},
        ).result_rows
        if existing:
            log.info("Collection row already present: %s", collectionname)
        else:
            client.insert(
                "collections",
                [[collectionname, fullname or collectionname, int(is_public)]],
                column_names=["collectionname", "fullname", "is_public"],
            )
            log.info("Collection row created: %s (is_public=%d)", collectionname, int(is_public))

    log.info("Collection database ready: %s", ensure_collection_storage(collectionname))
    print(collectionname)


@cli.command()
def refresh_llm_catalog():
    """Discover models from the configured LLM provider into `llm_models`.

    The catalog is for reading: `hoover4.ini` names the models that the stack uses.
    """
    from tasks.llm_catalog import refresh_catalog

    results = refresh_catalog()
    if not results:
        print("no provider configured (LLM_BASE_URL is empty), or a refresh is in flight")
        return
    for result in results:
        if result.ok:
            print(f"{result.provider}: {result.model_count} models")
        else:
            print(f"{result.provider}: FAILED {result.error}")


@cli.command(name="probe-embeddings")
def probe_embeddings_cmd():
    """Probe the embeddings endpoint and record what it ACTUALLY serves.

    Writes ``embeddings_serving_model`` and ``embeddings_serving_dim`` to
    ``server_settings``. The index builder reads those (never the ini), because
    the ini is the request and this probe is the truth, and a Manticore ``_vectors``
    table's ``knn_dims`` cannot be altered after creation.

    The embed and indexing workers now run the same probe at startup, so this command is
    for re-probing after a model change without a restart, and for `verify-stack.sh`.
    """
    import os

    from tasks.remote import record_embeddings_probe

    if not (os.getenv("EMBEDDINGS_URL") or "").strip():
        print("EMBEDDINGS_URL is empty ([ai_services] embeddings_enabled or the GPU tier is off); nothing to probe")
        return
    probed = record_embeddings_probe()
    if not probed:
        raise SystemExit("embeddings probe failed; server_settings unchanged (see the log)")
    model, dims = probed
    print(f"embeddings_serving_model = {model}")
    print(f"embeddings_serving_dim = {dims}")


@cli.command()
def test_extract_ner_from_text():
    from tasks.P4_extract_entities.extract_ner_from_text import extract_ner_from_texts
    with open('/etc/dictionaries-common/words') as f:
        words = f.readlines()
    import random
    random.shuffle(words)
    words = " ".join(words)
    entities = extract_ner_from_texts([words])
    print(entities)


#: How long `add-disk-dataset` follows its operation before it exits 0.
FOLLOW_SECONDS = 60


@cli.command()
@click.argument("collectionname", type=str)
@click.argument("dataset_name", type=str)
@click.argument("path", type=click.Path(exists=True, file_okay=False, dir_okay=True, path_type=str))
@click.option("--wait/--no-wait", default=None,
              help="Default: follow the operation for 60 s, then exit 0 while it runs on. "
                   "--wait follows it to the end. --no-wait returns at once.")
def add_disk_dataset(collectionname: str, dataset_name: str, path: str,
                     wait: bool | None):
    """Create a dataset inside an existing collection and start disk ingestion.

    Submits an `add_dataset` operation, prints its id, and then follows it for
    `FOLLOW_SECONDS`. The `Operation` workflow sequences the three stages (scan, compute
    plans, execute plans) on the server, so this command holds nothing the work depends
    on. After the minute the command prints that processing continues and exits 0. It
    exits 1 when the operation reaches `errored` inside the minute. `--wait` follows the
    operation to its end, and `--no-wait` returns after the submission.

    Ctrl-C DETACHES: it stops the watching, never the ingest. Either way the operation
    id names the work for as long as the log exists, which is for ever.

    Every path after the submission ends the process through `end_process`, because the
    Temporal client can keep a normal exit waiting after the last line.

    An existing dataset is a rescan, not a collision: the scan re-ingests every path it
    finds and tombstones what it no longer finds, which is how an edited or deleted
    file is picked up. A second dispatch is refused only while the first one is still
    running.
    """
    from tasks.P0_scan_disk.submit_job import (
        compose_collection_dataset, prepare_disk_dataset,
    )
    from tasks.P_ops.cli import end_process, submit_operation, tail_operation, where_to_look
    from database.operations import OperationLocked, get_operation

    collection_dataset = compose_collection_dataset(collectionname, dataset_name)
    path = prepare_disk_dataset(collectionname, dataset_name, path)
    try:
        op_id = submit_operation(
            "add_dataset", collectionname=collectionname,
            collection_dataset=collection_dataset, dataset_path=path,
            detail={"dataset_path": path, "dataset_name": dataset_name},
        )
    except OperationLocked as e:
        raise click.ClickException(str(e))
    click.echo(f"operation {op_id}")
    if wait is False:
        click.echo(where_to_look(op_id))
        end_process(0)
    state = tail_operation(op_id, deadline_seconds=None if wait else FOLLOW_SECONDS)
    if state == "errored":
        click.echo(f"Error: {op_id} failed.", err=True)
        end_process(1)
    if state == "following":
        row = get_operation(op_id)
        if row and row["state"] == "queued":
            click.echo(f"{op_id} is queued. It starts when a slot for add_dataset is free.")
        else:
            click.echo(f"{op_id} is processing. It continues after this command exits.")
        click.echo(where_to_look(op_id))
    end_process(0)


@cli.group(name="automatic-updates")
def automatic_updates():
    """Show and set the automatic updates switch of each collection and dataset.

    The coordinator of the processing updates starts no automatic update operation for
    a scope whose switch is off. The counts stay current, and a manual start from the
    admin page still works. The effective value of a collection is the installation
    switch (`[processing_updates] automatic`) and the collection switch. A dataset also
    needs its own switch. A scope without a stored value is on.

    Each change runs as a `set_automatic_updates` operation, and the command waits for
    its end. An unknown collection or dataset ends the command with exit status 2.
    """


def _print_switch(line) -> None:
    scope = line.collection_dataset or line.collectionname
    effective = "on" if line.effective else f"off ({line.off_by} switch)"
    click.echo(f"{scope}  {effective}")


def _set_switch(collectionname: str, collection_dataset: str, on: bool) -> bool:
    """Start the operation of one switch and wait for its end. Returns False on a failure."""
    from tasks.P_admin.automatic_updates import effective_value, request_switch
    from tasks.P_ops.cli import tail_operation

    op_id = request_switch(collectionname, collection_dataset, on)
    if op_id:
        click.echo(f"operation {op_id}")
        state = tail_operation(op_id)
        if state != "finished":
            click.echo(f"Error: {op_id} ended {state}.", err=True)
            return False
    _print_switch(effective_value(collectionname, collection_dataset))
    return True


@automatic_updates.command(name="list")
def automatic_updates_list():
    """Print each collection and dataset with the stored and the effective value."""
    from tasks.P_admin.automatic_updates import list_switches

    for line in list_switches():
        scope = line.collection_dataset or line.collectionname
        indent = "  " if line.collection_dataset else ""
        stored = line.stored or "-"
        effective = "on" if line.effective else f"off ({line.off_by} switch)"
        click.echo(f"{indent}{scope}  stored {stored}  effective {effective}")


def _switch_command(value: bool):
    @click.argument("collectionname", type=str, required=False, default="")
    @click.option("--dataset", "dataset", type=str, default="",
                  help="The dataset name in the collection. Without it, the collection switch.")
    @click.option("--all", "every", is_flag=True,
                  help="Set the switch of every collection. Dataset switches do not change.")
    def command(collectionname: str, dataset: str, every: bool):
        from tasks.P_admin.automatic_updates import UnknownScope, list_switches, resolve_scope
        from tasks.P_ops.cli import end_process

        if every == bool(collectionname) or (every and dataset):
            click.echo("Error: give a collection, or --all without --dataset.", err=True)
            end_process(2)
        if every:
            names = [line.collectionname for line in list_switches() if not line.collection_dataset]
            failed = [name for name in names if not _set_switch(name, "", value)]
            end_process(1 if failed else 0)
        try:
            collection_dataset = resolve_scope(collectionname, dataset)
        except UnknownScope as e:
            click.echo(f"Error: {e}", err=True)
            end_process(2)
        end_process(0 if _set_switch(collectionname, collection_dataset, value) else 1)

    return command


automatic_updates.command(
    name="on", help="Turn on the automatic updates of a collection, a dataset, or every collection.",
)(_switch_command(True))
automatic_updates.command(
    name="off", help="Turn off the automatic updates of a collection, a dataset, or every collection.",
)(_switch_command(False))


@cli.group()
def operations():
    """Inspect and control long-running operations.

    Every significant command in this CLI dispatches one of these and then watches it.
    The operation, not the command, is what the work belongs to: these subcommands are
    how a caller that detached, or a caller that never attached, finds it again.
    """


@operations.command(name="list")
# `default=None`, not `default=""`: click validates a non-None default against the
# choice list, so an empty-string default makes the option impossible to omit.
@click.option("--state", type=click.Choice(["pending", "queued", "running", "finished",
                                            "errored", "cancelled"]), default=None)
@click.option("--collection", "collectionname", type=str, default="")
@click.option("--kind", type=str, default="")
@click.option("--limit", type=int, default=25, show_default=True)
def operations_list(state: str, collectionname: str, kind: str, limit: int):
    """Recent operations, newest first."""
    from database.operations import list_operations
    from tasks.P_ops.cli import format_row

    rows = list_operations(state=state or "", collectionname=collectionname, kind=kind,
                           limit=limit)
    if not rows:
        click.echo("No operations match.")
        return
    for row in rows:
        click.echo(format_row(row))


@operations.command(name="show")
@click.argument("op_id", type=str)
@click.option("--follow/--no-follow", default=False, show_default=True,
              help="Keep printing until it reaches a terminal state.")
def operations_show(op_id: str, follow: bool):
    """One operation in full, including the parameters it was dispatched with."""
    from database.operations import get_operation
    from tasks.P_ops.cli import format_row, tail_operation

    row = get_operation(op_id)
    if row is None:
        raise click.ClickException(f"No operation with id {op_id}.")
    click.echo(format_row(row))
    click.echo(f"queued at {row['started_at']}")
    run_started_at = row.get("run_started_at")
    if run_started_at is not None and run_started_at.timestamp() > 0:
        click.echo(f"started   {run_started_at}")
    else:
        click.echo("started   not yet")
    if row["finished_at"].timestamp() > 0:
        click.echo(f"finished  {row['finished_at']}")
    click.echo(f"user      {row['user_id']}")
    if row["rerun_of"]:
        click.echo(f"rerun of  {row['rerun_of']}")
    if row["detail"]:
        click.echo(f"detail    {row['detail']}")
    if row["error"]:
        click.echo(f"error     {row['error']}")
    if follow:
        tail_operation(op_id)


@operations.command(name="rerun")
@click.argument("op_id", type=str)
@click.option("--wait/--no-wait", default=True, show_default=True)
def operations_rerun(op_id: str, wait: bool):
    """Dispatch a fresh operation with the same kind and target as an existing one.

    A new id and a new row, never a resumption: the original run's record is what the
    log is for, and overwriting it would hide the attempt that made a re-run necessary.
    """
    from database.operation_inputs import MissingOperationInput, project_inputs
    from database.operations import OperationLocked, get_operation
    from tasks.P_ops.cli import submit_operation, tail_operation, where_to_look

    row = get_operation(op_id)
    if row is None:
        raise click.ClickException(f"No operation with id {op_id}.")
    try:
        detail = project_inputs(
            row["kind"], row["collectionname"], row["collection_dataset"],
            row["detail"],
        )
        new_id = submit_operation(
            row["kind"], collectionname=row["collectionname"],
            collection_dataset=row["collection_dataset"],
            dataset_path=detail.get("dataset_path", ""),
            detail=detail, rerun_of=op_id,
        )
    except OperationLocked as e:
        raise click.ClickException(str(e))
    except MissingOperationInput as e:
        raise click.ClickException(f"cannot re-run {op_id}: {e}")
    click.echo(f"operation {new_id}")
    if not wait:
        click.echo(where_to_look(new_id))
        return
    tail_operation(new_id)


@operations.command(name="cancel")
@click.argument("op_id", type=str)
def operations_cancel(op_id: str):
    """Request cancellation and print the operation's terminal state.

    `cancelled` is a state of its own, not a failure, and it is re-runnable: every
    pipeline stage is idempotent, so stopping one part-way loses progress and nothing
    else.
    """
    from tasks.P_ops.cli import request_cancel

    state = request_cancel(op_id)
    click.echo(f"{op_id} {state}")


async def _open_index_workflows(collectionname: str) -> list[str]:
    """Ids of the collection's still-open indexing workflows.

    Asked of Temporal rather than of a table: the writers are workflows, and the only
    authority on whether one is still running is the server that is running it. The
    `CollectionDataset` search attribute is per dataset and every dataset of a collection
    is prefixed with the collection's name, so the filter is a prefix match done here.
    """
    client = await temporal_client.connect()
    prefix = f"{collectionname}_"
    open_ids = []
    async for execution in client.list_workflows(
        "WorkflowType = 'IndexDatasetPlan' AND ExecutionStatus = 'Running'"
    ):
        dataset = (execution.search_attributes or {}).get("CollectionDataset") or []
        values = dataset if isinstance(dataset, list) else [dataset]
        if any(str(v).startswith(prefix) for v in values):
            open_ids.append(execution.id)
    return open_ids


@cli.command(name="export-collection")
@click.argument("collectionname", type=str)
@click.option("--destination", default="", metavar="NAME",
              help="Subdirectory of the backup root to write into. Defaults to the "
                   "operation id, which is unique per run.")
@click.option("--wait/--no-wait", default=True, show_default=True,
              help="--no-wait prints the operation id and returns immediately.")
def export_collection(collectionname: str, destination: str, wait: bool):
    """Back a collection up into one directory under the configured backup root.

    Writes the collection's objects, its ClickHouse database and its Manticore tables,
    in that order, with a manifest naming every artifact and its size. Original source
    data is not included: it is held outside this system.

    DESTINATION names a subdirectory and never a path, so a directory that is not
    mounted into the operations container cannot be asked for. A run that fails leaves a
    `.partial-<op_id>` directory that blocks no later attempt.
    """
    from database.clickhouse import validate_collectionname
    from database.operations import OperationLocked
    from tasks.P_ops.cli import submit_operation, tail_operation, where_to_look

    try:
        validate_collectionname(collectionname)
    except ValueError as e:
        raise click.ClickException(str(e))

    try:
        op_id = submit_operation("export_collection", collectionname=collectionname,
                                 detail={"destination": destination} if destination
                                 else {})
    except OperationLocked as e:
        raise click.ClickException(str(e))
    click.echo(f"operation {op_id}")
    if not wait:
        click.echo(where_to_look(op_id))
        return
    state = tail_operation(op_id)
    if state == "errored":
        raise click.ClickException(f"{op_id} failed.")


@cli.command(name="import-collection")
@click.argument("collectionname", type=str)
@click.option("--source", required=True, metavar="NAME",
              help="Subdirectory of the backup root holding the backup to restore.")
@click.option("--confirm", default="", metavar="COLLECTIONNAME",
              help="The collection name again. Asked for interactively if omitted.")
@click.option("--wait/--no-wait", default=True, show_default=True,
              help="--no-wait prints the operation id and returns immediately.")
def import_collection(collectionname: str, source: str, confirm: str, wait: bool):
    """Restore a collection from a backup directory under the configured backup root.

    Restores the collection's objects, its ClickHouse database and its Manticore tables,
    in that order, then its configuration rows, from the manifest the export wrote.

    The target must be an empty collection of the SAME name: a collection is restored
    under its own name because the name is part of the database name, of every dataset
    id, of every search table and of every object key. A target that still holds data is
    refused naming what is in the way. Delete the collection first, or do not import.
    """
    from database.clickhouse import validate_collectionname
    from database.operations import OperationLocked
    from tasks.P_ops.cli import submit_operation, tail_operation, where_to_look

    try:
        validate_collectionname(collectionname)
    except ValueError as e:
        raise click.ClickException(str(e))

    # A destructive kind is confirmed by typing its target, here as in the interface: an
    # import replaces a collection, and the one thing worth being sure of is which.
    typed = confirm or click.prompt(
        f"This replaces the collection {collectionname} from the backup in {source}. "
        f"Type the collection name to continue", default="", show_default=False)
    if typed != collectionname:
        raise click.ClickException(
            f"{typed!r} is not {collectionname!r}; nothing was imported.")

    try:
        op_id = submit_operation("import_collection", collectionname=collectionname,
                                 detail={"source": source})
    except OperationLocked as e:
        raise click.ClickException(str(e))
    click.echo(f"operation {op_id}")
    if not wait:
        click.echo(where_to_look(op_id))
        return
    state = tail_operation(op_id)
    if state == "errored":
        raise click.ClickException(f"{op_id} failed.")


@cli.command(name="reindex-collection")
@click.argument("collectionname", type=str)
@click.option("--vectors-only", is_flag=True, help="Rebuild vector tables and keep text indexes.")
def reindex_collection(collectionname: str, vectors_only: bool = False):
    """Drop a collection's Manticore tables + shard ledger and re-index every finished plan.

    Recovery path for a lost Manticore volume, for a change to
    MAX_SHARD_TEXT_BYTES, and for shard fragmentation. This is the substitute
    for a compaction feature: shards are never compacted or renumbered in
    place, they are rebuilt from scratch here.

    This truncates the shard ledger, the assignments and index_state, so it refuses
    while ANY operation for the collection is non-terminal, and while any
    IndexDatasetPlan workflow is open for it: an in-flight writer would otherwise
    record index_state rows into shards this is about to drop, and the result is a
    ledger that claims documents no table holds. The docstring used to ask the caller
    to stop the indexing workers first; the operations lock is what enforces it.

    Dispatched as an operation and then followed, so Ctrl-C detaches rather than
    abandoning a collection with a truncated ledger.
    """
    from database.clickhouse import validate_collectionname
    from database.operations import OperationLocked, open_operations_for_collection
    from tasks.P_ops.cli import submit_operation, tail_operation

    try:
        validate_collectionname(collectionname)
    except ValueError as e:
        raise click.ClickException(str(e))

    # Two guards, and they answer different questions. The operations lock refuses a
    # second dispatch of anything that is writing to this collection; the Temporal
    # query catches an indexing run started before operations existed, or started by a
    # surface that does not go through them yet.
    holding = open_operations_for_collection(collectionname)
    if holding:
        names = ", ".join(f"{r['op_id']} ({r['kind']}, {r['state']})" for r in holding[:5])
        raise click.ClickException(
            f"{len(holding)} operation(s) are still open for {collectionname}: "
            f"{names}. Wait for them, or cancel one with `main.py operations cancel "
            f"<op_id>`, then run this again."
        )

    running = asyncio.run(_open_index_workflows(collectionname))
    if running:
        raise click.ClickException(
            f"{len(running)} IndexDatasetPlan workflow(s) are still open for "
            f"{collectionname}: {', '.join(running[:5])}. Wait for them, or cancel "
            f"them in the Temporal UI, then run this again."
        )

    try:
        op_id = submit_operation("reindex_collection", collectionname=collectionname,
                                 detail={"vectors_only": vectors_only})
    except OperationLocked as e:
        raise click.ClickException(str(e))
    click.echo(f"operation {op_id}")
    state = tail_operation(op_id)
    if state == "errored":
        raise click.ClickException(f"{op_id} failed.")


@cli.command(name="scan-signals-collection")
@click.argument("collectionname", type=str)
def scan_signals_collection(collectionname: str):
    """Scan existing finished plans for missing regex and signal watermarks."""
    from database.clickhouse import get_collection_client, validate_collectionname
    from database.operations import open_operations_for_collection
    validate_collectionname(collectionname)
    if open_operations_for_collection(collectionname):
        raise click.ClickException("Wait for the collection operation to finish.")
    with get_collection_client(collectionname) as client:
        plans = client.query("SELECT collection_dataset, plan_hash FROM processing_plan_finished FINAL "
                             "ORDER BY collection_dataset, plan_hash").result_rows

    async def scan():
        from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy
        from tasks.P4_extract_entities.params import ScanRegexEntitiesForPlanParams
        from tasks.P4_extract_entities.workflows import ScanRegexEntitiesForPlan
        from tasks.visibility import dataset_search_attributes
        client = await temporal_client.connect()
        for dataset, plan in plans:
            handle = await client.start_workflow(
                ScanRegexEntitiesForPlan.run,
                ScanRegexEntitiesForPlanParams(collectionname, dataset, plan),
                id=f"signal-rescan-{dataset}-{plan}", task_queue="processing-common-queue",
                id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
                id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
                search_attributes=dataset_search_attributes(dataset))
            await handle.result()
            click.echo(f"Scanned plan {dataset} {plan}.")
    asyncio.run(scan())


@cli.command(name="assess-ocr-recovery")
@click.argument("collectionname", type=str)
@click.option("--dataset", "datasets", multiple=True, help="A collection_dataset to read. Default: every dataset.")
@click.option("--after", default="", help="Start after this content hash, to continue an earlier run.")
@click.option("--page-size", default=100, show_default=True, type=click.IntRange(1, 1000),
              help="Files read with one query for each table.")
@click.option("--max-files", default=None, type=click.IntRange(1), help="Stop after this many files.")
@click.option("--contract", type=click.Choice(["upgrade", "current"]), default="upgrade", show_default=True,
              help="upgrade: an applied plan counts as current only when its pass equals the pass chosen now.")
@click.option("--capabilities", "capabilities_file", type=click.Path(exists=True, dir_okay=False), default=None,
              help="A JSON file of installed models. Default: read the OCR services' health answers.")
@click.option("--check-objects", default=0, show_default=True, type=click.IntRange(0),
              help="Read the metadata of at most this many artifacts that the decisions use.")
@click.option("--read-raster", default=0, show_default=True, type=click.IntRange(0),
              help="Read the page texts of at most this many saved raster PDFs in a temporary folder.")
@click.option("--samples", default=5, show_default=True, type=click.IntRange(0),
              help="Sample pages for each action and reason.")
@click.option("--output", type=click.Path(dir_okay=False, writable=True), default=None,
              help="Write the JSON report to this file. Default: standard output.")
def assess_ocr_recovery(collectionname, datasets, after, page_size, max_files, contract, capabilities_file,
                        check_objects, read_raster, samples, output):
    """Count the historical OCR recovery work of a collection. Change nothing.

    The command classifies each live image, PDF and Office preview with the classifier of
    the OCR processing update. It sends no OCR or detection request and writes no row or
    object. See tasks/P_admin/ocr_assessment.py.
    """
    import json
    from database.clickhouse import validate_collectionname
    from tasks.P_admin.ocr_assessment import assess

    try:
        validate_collectionname(collectionname)
    except ValueError as e:
        raise click.ClickException(str(e))
    capabilities = None
    if capabilities_file:
        with open(capabilities_file) as handle:
            capabilities = json.load(handle)
    report = assess(collectionname, list(datasets) or None, after=after, page_size=page_size,
                    max_files=max_files, contract=contract, capabilities=capabilities,
                    check_objects=check_objects, read_raster=read_raster, samples=samples)
    text = json.dumps(report, indent=1, sort_keys=True, ensure_ascii=False)
    if output:
        with open(output, "w") as handle:
            handle.write(text + "\n")
        click.echo(f"{report['files_examined']} files, complete={report['complete']}: {output}")
    else:
        click.echo(text)


#: The most hashes one `refresh_document_locations` operation carries. A hash takes
#: about 67 bytes in the JSON input, so a batch stays near 335 KB, below the 512 KB
#: payload limit of `tasks/payload_guard.py`.
REFRESH_BATCH_HASHES = 5_000


@cli.command(name="refresh-document-locations")
@click.argument("collectionname", type=str)
@click.argument("collection_dataset", type=str)
@click.option("--apply/--dry-run", default=False, show_default=True,
              help="--dry-run (the default) lists hashes whose indexed folder or "
                   "language attributes differ from current values. --apply dispatches the rewrite.")
def refresh_document_locations(collectionname: str, collection_dataset: str, apply: bool):
    """Rewrite folder and language attributes of documents whose values changed.

    Does not extract, OCR, or embed. Does not drop shard tables. Selects only
    hashes whose indexed `file_paths` differ from current `vfs_files` closures, or
    whose indexed `language` differs from the current document language rule.
    Invocation is explicit: deployment does not start this.

    The dry run is a local read. `--apply` dispatches
    `refresh_document_locations` operations and follows each one. Ctrl-C detaches.
    Each operation holds at most `REFRESH_BATCH_HASHES` hashes, because the hashes
    travel in the workflow input and the payload guard refuses one over 512 KB.
    The next batch starts after the previous operation finishes.
    """
    from database.clickhouse import validate_collectionname
    from database.operations import OperationLocked
    from tasks.P6_index_data.location_refresh import list_stale_location_hashes
    from tasks.P_ops.cli import submit_operation, tail_operation, where_to_look

    try:
        validate_collectionname(collectionname)
    except ValueError as e:
        raise click.ClickException(str(e))

    selected, indexed_count, mechanism = list_stale_location_hashes(
        collectionname, collection_dataset, [],
    )
    click.echo(
        f"{collection_dataset}: {len(selected)} stale hash(es) "
        f"out of {indexed_count} indexed documents ({mechanism})"
    )
    for file_hash in selected[:50]:
        click.echo(file_hash)
    if len(selected) > 50:
        click.echo(f"... {len(selected) - 50} more")

    if not apply:
        click.echo("dry run; pass --apply to rewrite those page rows")
        return
    if not selected:
        click.echo("nothing to refresh")
        return

    batches = [selected[i:i + REFRESH_BATCH_HASHES]
               for i in range(0, len(selected), REFRESH_BATCH_HASHES)]
    for number, batch in enumerate(batches, start=1):
        try:
            op_id = submit_operation(
                "refresh_document_locations",
                collectionname=collectionname,
                collection_dataset=collection_dataset,
                detail={"item_hashes": batch, "indexed_documents": indexed_count,
                        "mechanism": mechanism},
            )
        except OperationLocked as e:
            raise click.ClickException(str(e))
        click.echo(f"operation {op_id}, batch {number} of {len(batches)}, {len(batch)} hash(es)")
        state = tail_operation(op_id)
        if state == "detached":
            click.echo(where_to_look(op_id))
            return
        if state != "finished":
            raise click.ClickException(f"{op_id} ended {state}. The later batches did not start.")


@cli.command(name="purge-dataset")
@click.argument("collectionname", type=str)
@click.argument("collection_dataset", type=str)
@click.option("--apply/--dry-run", default=False, show_default=True,
              help="--dry-run (the default) only reports what would be deleted.")
@click.option("--registered", "allow_registered", is_flag=True,
              help="Also purge a dataset that still has a live `dataset` registry row. "
                   "Without this the command refuses one, because deleting a live "
                   "dataset belongs in the admin UI, which purges AND removes the row.")
def purge_dataset(collectionname: str, collection_dataset: str, apply: bool, allow_registered: bool):
    """Delete one dataset's rows from a collection's Manticore tables and ClickHouse.

    The recovery path for a dataset that was abandoned rather than deleted. A failed
    ingest, or a re-ingest under a new name, which leaves the old name's rows in the
    index for ever. Those rows are what makes the Collections filter offer a dataset
    that no longer exists, and what makes every document of a twice-ingested dataset
    count twice in an unfiltered search.

    COLLECTION_DATASET is the full `<collectionname>_<dataset_name>` id and must be
    named in full: there is no pattern, no wildcard and no "all datasets of" form,
    because this deletes indexed data and a typo that widens the match is unrecoverable.

    Idempotent, and safe to re-run: purging a dataset with no rows left prints that and
    changes nothing. The shard ledger is recomputed afterwards from the surviving
    `index_state` rows, so the shards the deleted dataset contributed to shrink; shards
    are never compacted or renumbered.

    The dry run is a local read-only report. `--apply` dispatches a `purge_dataset`
    operation and follows it, so the deletion takes the dataset's lock, leaves a row in
    the operations log, and outlives this terminal: Ctrl-C detaches from the watching
    and stops nothing.
    """
    from database.clickhouse import get_global_client, validate_collectionname
    from database.operations import OperationLocked
    from tasks.P_admin.activities import count_dataset_rows
    from tasks.P_ops.cli import submit_operation, tail_operation

    try:
        validate_collectionname(collectionname)
    except ValueError as e:
        raise click.ClickException(str(e))
    if not collection_dataset.startswith(f"{collectionname}_"):
        raise click.ClickException(
            f"{collection_dataset!r} is not a dataset of {collectionname!r}: a dataset id "
            f"is composed as <collectionname>_<dataset_name>, so it must start with "
            f"{collectionname + '_'!r}"
        )

    with get_global_client() as client:
        registry = client.query(
            "SELECT is_deleted FROM dataset FINAL WHERE collection_dataset = {cd:String}",
            parameters={"cd": collection_dataset},
        ).result_rows
    live_row = any(int(row[0]) == 0 for row in registry)
    if live_row and not allow_registered:
        raise click.ClickException(
            f"{collection_dataset} still has a live `dataset` registry row. Delete the "
            f"dataset in the admin UI (it soft-deletes the row and runs this same purge), "
            f"or pass --registered to purge the data and leave the row behind."
        )

    counts = count_dataset_rows(collectionname, collection_dataset)
    total = sum(counts["manticore"].values()) + sum(counts["clickhouse"].values())
    print(f"{collection_dataset}: {total} row(s) to purge"
          + (" (registry row present)" if registry else " (no registry row)"))
    for store in ("manticore", "clickhouse"):
        for table, count in sorted(counts[store].items()):
            if count:
                print(f"  {store:10s} {table:32s} {count}")
    if not total:
        print("nothing to purge")
        return
    if not apply:
        print("dry run; pass --apply to delete these rows")
        return

    try:
        op_id = submit_operation("purge_dataset", collectionname=collectionname,
                                 collection_dataset=collection_dataset)
    except OperationLocked as e:
        raise click.ClickException(str(e))
    click.echo(f"operation {op_id}")
    state = tail_operation(op_id)
    if state == "errored":
        raise click.ClickException(f"{op_id} failed.")


@cli.command(name="retry-failed-files")
@click.argument("collectionname", type=str)
@click.option("--dataset", "collection_dataset", type=str, default="",
              help="Limit to one `<collectionname>_<dataset_name>`.")
@click.option("--task", "task_name", type=str, default="",
              help="Select one `processing_errors.task_name`, such as P4_ExtractEntities. "
                   "--apply requires this option.")
@click.option("--apply/--dry-run", default=False, show_default=True,
              help="--dry-run (the default) only reports what failed and how it would be retried.")
def retry_failed_files(collectionname: str, collection_dataset: str, task_name: str, apply: bool):
    """Select historical Error rows, execute their plans, and reconcile the result.

    The dry run reads current Error groups. `--apply` dispatches one operation for each
    selected dataset. Recovery requires a matching task run and document outcome.
    """
    from database.clickhouse import validate_collectionname
    from database.operations import OperationLocked
    from tasks.P_admin.failed_file_retry import list_failures
    from tasks.P_ops.cli import submit_operation, tail_operation

    try:
        validate_collectionname(collectionname)
    except ValueError as e:
        raise click.ClickException(str(e))

    groups = list_failures(collectionname, collection_dataset)
    if collection_dataset:
        groups = [g for g in groups if g.collection_dataset == collection_dataset]
    if task_name:
        groups = [g for g in groups if g.task_name == task_name]
    if not groups:
        print(f"{collectionname}: no recorded failures for that selection")
        return

    print(f"{'dataset':28s} {'task':28s} {'errors':>7s} {'docs':>7s}  last failure")
    for g in groups:
        print(f"{g.collection_dataset:28s} {g.task_name:28s} {g.errors:7d} {g.documents:7d}  "
              f"{g.last_seen}")

    if not apply:
        print("dry run; pass --task <name> --apply to retry one of these")
        return
    if not task_name:
        raise click.ClickException(
            "--apply needs --task: retrying every stage at once would re-run the whole "
            "pipeline for every failed document, which is the thing this command exists "
            "to avoid"
        )
    datasets = sorted({g.collection_dataset for g in groups})
    for selected_dataset in datasets:
        try:
            op_id = submit_operation(
                "retry_failed_files",
                collectionname=collectionname,
                collection_dataset=selected_dataset,
                detail={"task_name": task_name},
            )
        except OperationLocked as e:
            raise click.ClickException(str(e))
        click.echo(f"operation {op_id}")
        state = tail_operation(op_id)
        if state == "errored":
            raise click.ClickException(f"{op_id} failed.")


@cli.command(name="purge-unattributed-entities")
@click.argument("collectionname", type=str)
@click.option("--apply/--dry-run", default=False, show_default=True,
              help="--dry-run (the default) only reports what would change.")
def purge_unattributed_entities(collectionname: str, apply: bool):
    """Clear unattributed entity rows through a collection operation.

    The dry run counts rows. `--apply` deletes the rows, then re-runs entity extraction
    and indexing for every finished plan in the collection.
    """
    from database.clickhouse import get_collection_client, validate_collectionname
    from database.operations import OperationLocked
    from tasks.P_ops.cli import submit_operation, tail_operation

    try:
        validate_collectionname(collectionname)
    except ValueError as e:
        raise click.ClickException(str(e))

    with get_collection_client(collectionname) as client:
        rows = client.query(
            "SELECT count() FROM entity_hit FINAL WHERE nlp_model = ''"
        ).result_rows
        orphan_rows = int(rows[0][0]) if rows else 0
        pages = client.query(
            "SELECT uniqExact((file_hash, extracted_by, page_id)) FROM entity_hit FINAL "
            "WHERE nlp_model = ''"
        ).result_rows
        orphan_pages = int(pages[0][0]) if pages else 0

    if orphan_rows:
        print(f"{collectionname}: {orphan_rows} unattributed entity_hit row(s) "
              f"over {orphan_pages} page(s)")
    else:
        print(f"{collectionname}: no unattributed entity_hit rows")
    if not apply:
        print("dry run; pass --apply to submit the collection operation")
        return
    if not orphan_rows:
        return
    try:
        op_id = submit_operation(
            "purge_unattributed_entities", collectionname=collectionname
        )
    except OperationLocked as e:
        raise click.ClickException(str(e))
    click.echo(f"operation {op_id}")
    state = tail_operation(op_id)
    if state == "errored":
        raise click.ClickException(f"{op_id} failed.")


@cli.command(name="backfill-vectors")
@click.argument("collectionname", type=str)
def backfill_vectors(collectionname: str):
    """Backfill vectors and indexing through a collection operation.

    The operation records every finished plan, then runs embedding and indexing for each.
    """
    from database.clickhouse import validate_collectionname
    from database.operations import OperationLocked
    from tasks.P_ops.cli import submit_operation, tail_operation

    try:
        validate_collectionname(collectionname)
    except ValueError as e:
        raise click.ClickException(str(e))

    try:
        op_id = submit_operation("backfill_vectors", collectionname=collectionname)
    except OperationLocked as e:
        raise click.ClickException(str(e))
    click.echo(f"operation {op_id}")
    state = tail_operation(op_id)
    if state == "errored":
        raise click.ClickException(f"{op_id} failed.")


@cli.command(name="list-collections")
def list_collections_cmd():
    """Print each collection's name, ClickHouse database and dataset count."""
    from database.clickhouse import collection_db_name, get_global_client

    with get_global_client() as client:
        collections = client.query(
            "SELECT collectionname FROM collections FINAL "
            "WHERE is_deleted = 0 ORDER BY collectionname"
        ).result_rows
        counts = dict(client.query(
            "SELECT collectionname, count() FROM dataset FINAL "
            "WHERE is_deleted = 0 GROUP BY collectionname"
        ).result_rows)

    for (collectionname,) in collections:
        print(f"{collectionname}\t{collection_db_name(collectionname)}\t{counts.get(collectionname, 0)}")

@cli.command()
@click.argument("worker_type", required=False, type=click.Choice(["common", "tika", "clamav", "ocr", "nlp", "embed", "indexing", "index-planner", "email-graph", "operations", "chat", "preview"]))
def worker(worker_type: str | None = None):
    """Run worker(s). If worker_type provided, runs that worker; else spawns all.

    `operations` is deliberately NOT in the spawn set below: it runs in its own
    container, with its own memory and CPU budget and the datastore volumes mounted,
    so that a backup or a restore cannot take capacity from ingestion. Adding it here
    would run a second copy of it beside the pipeline fleet.
    """
    import sys
    import subprocess

    # Map to function names in tasks.run_worker
    if worker_type:
        from tasks.run_worker import install_slot_metrics
        install_slot_metrics()
        # Run single worker in current process
        if worker_type == "common":
            from tasks.run_worker import run_common_worker
            asyncio.run(run_common_worker())
        elif worker_type == "tika":
            from tasks.run_worker import run_tika_worker
            asyncio.run(run_tika_worker())
        elif worker_type == "clamav":
            from tasks.run_worker import run_clamav_worker
            asyncio.run(run_clamav_worker())
        elif worker_type == "ocr":
            from tasks.run_worker import run_ocr_worker
            asyncio.run(run_ocr_worker())
        elif worker_type == "nlp":
            from tasks.run_worker import run_nlp_worker
            asyncio.run(run_nlp_worker())
        elif worker_type == "embed":
            from tasks.run_worker import run_embed_worker
            asyncio.run(run_embed_worker())
        elif worker_type == "indexing":
            from tasks.run_worker import run_indexing_worker
            asyncio.run(run_indexing_worker())
        elif worker_type == "index-planner":
            from tasks.run_worker import run_index_planner_worker
            asyncio.run(run_index_planner_worker())
        elif worker_type == "email-graph":
            from tasks.run_worker import run_email_graph_worker
            asyncio.run(run_email_graph_worker())
        elif worker_type == "operations":
            from tasks.run_worker import run_operations_worker
            asyncio.run(run_operations_worker())
        elif worker_type == "preview":
            from tasks.run_worker import run_preview_worker
            asyncio.run(run_preview_worker())
        elif worker_type == "chat":
            from tasks.run_worker import run_chat_worker
            asyncio.run(run_chat_worker())
        else:
            raise click.ClickException(f"Unknown worker type: {worker_type}")
        return

    # No type: spawn subprocesses for each worker and monitor/restart
    import os
    import signal
    import time
    from tasks.run_worker import graceful_shutdown_timeout
    this = sys.argv[0]
    workers = []  # [{ 'type': str, 'cmd': List[str], 'proc': Popen|None, 'restart_at': float|None }]
    shutting_down = False

    # WHY THIS EXISTS: a container runtime signals PID 1 only. This process is
    # the supervisor, and every Temporal worker is a CHILD of it -- so without forwarding
    # here, no worker ever sees SIGTERM, none of them drains, and the graceful shutdown
    # period each one is configured with is unreachable. The setting looks right in
    # `tasks/run_worker.py` and does nothing.
    def request_shutdown(signum, _frame):
        nonlocal shutting_down
        if shutting_down:
            return
        shutting_down = True
        log.warning("%s received. Draining %d worker processes.",
                    signal.Signals(signum).name, len(workers))
        for w in workers:
            p = w["proc"]
            if p is not None:
                try:
                    p.send_signal(signal.SIGTERM)
                except Exception:
                    pass

    signal.signal(signal.SIGTERM, request_shutdown)

    # Initial spawn set. "index-planner" MUST stay at exactly one process:
    # a second planner worker would corrupt the Manticore shard ledger. "email-graph"
    # MUST stay at exactly one process: two graph runs on one collection can delete the
    # rows that the other run wrote. The common and index process counts are keys, see
    # tasks/run_worker.py:common_worker_processes and indexing_worker_processes.
    from tasks.run_worker import common_worker_processes, indexing_worker_processes

    # The catalog holds the context window that the compaction trigger of agent turns
    # divides by. Refresh it at each start, so a model change in hoover4.ini reaches the
    # catalog without an admin action. A failed refresh keeps the stored rows.
    def refresh_llm_catalog_once():
        try:
            from tasks.llm_catalog import refresh_catalog
            for result in refresh_catalog():
                if not result.ok:
                    log.warning("LLM catalog refresh of %s failed: %s", result.provider, result.error)
        except Exception:
            log.exception("LLM catalog refresh failed")

    import threading
    threading.Thread(target=refresh_llm_catalog_once, name="llm-catalog", daemon=True).start()

    common_count = common_worker_processes()
    indexing_count = indexing_worker_processes()
    log.info("Spawning %d common workers and %d index workers", common_count, indexing_count)
    # `chat` is one process and is listed first on purpose: it is the only process with a
    # person waiting on the other end, so it must exist before anything competes for the
    # host's memory. It polls chat-queue, chat-model-queue and agent-tool-queue, and never
    # the ingestion queue.
    spawn = (["chat", "tika", "clamav", "ocr", "nlp", "embed"]
             + ["indexing"] * indexing_count
             + ["email-graph", "index-planner"]
             + ["common"] * common_count)
    selected = os.environ.get("HOOVER4_WORKERS", "")
    if selected.strip():
        allowed = {name.strip() for name in selected.split(",") if name.strip()}
        # `preview` runs only on request. By default the OCR process serves its queue.
        optional = ["preview"]
        unknown = allowed - set(spawn) - set(optional)
        if unknown or not allowed:
            raise click.ClickException("HOOVER4_WORKERS contains no workers or unknown workers.")
        spawn = [wt for wt in spawn + optional if wt in allowed]
    for wt in spawn:
        cmd = [sys.executable, this, "worker", wt]
        log.info("Spawning worker: %s", " ".join(cmd))
        p = subprocess.Popen(cmd)
        workers.append({"type": wt, "cmd": cmd, "proc": p, "restart_at": None})

    try:
        # Monitor loop: restart crashed/ended processes after 10s
        while not shutting_down:
            now = time.time()
            for w in workers:
                p = w["proc"]
                # If process exists, check if it has ended
                if p is not None:
                    code = p.poll()
                    if code is not None:
                        # Ended or crashed
                        log.warning("Worker '%s' exited with code %s. Will restart in 10s.", w["type"], code)
                        w["proc"] = None
                        w["restart_at"] = now + 10
                # If process not running and we are not shutting down, maybe restart
                elif not shutting_down and w["restart_at"] is not None and now >= w["restart_at"]:
                    log.info("Restarting worker: %s", " ".join(w["cmd"]))
                    try:
                        p2 = subprocess.Popen(w["cmd"])
                        w["proc"] = p2
                        w["restart_at"] = None
                    except Exception as e:
                        # If spawn fails, try again in 10s
                        log.warning("Failed to restart worker '%s': %s. Retrying in 10s.", w["type"], e)
                        w["restart_at"] = now + 10

            time.sleep(1)
    except KeyboardInterrupt:
        # Immediate kill on Ctrl-C with warning
        shutting_down = True
        log.warning("Ctrl-C received. Killing all worker processes immediately.")
        for w in workers:
            p = w["proc"]
            if p is not None:
                try:
                    log.warning("Killing worker '%s' (pid=%s)", w["type"], getattr(p, "pid", "?"))
                    p.kill()
                except Exception:
                    pass
    finally:
        # Wait out the drain. A one-second wait was right when the only way out was
        # Ctrl-C and a kill, and it is wrong now: a worker told to stop is finishing
        # in-flight activities, and hurrying it here throws away exactly what the
        # graceful period was configured to buy. Ctrl-C still kills, so this only
        # lengthens the SIGTERM path.
        deadline = time.time() + graceful_shutdown_timeout().total_seconds()
        for w in workers:
            p = w["proc"]
            if p is not None:
                try:
                    p.wait(timeout=max(1.0, deadline - time.time()))
                except Exception:
                    log.warning("Worker '%s' did not exit before the drain deadline",
                                w["type"])


if __name__ == '__main__':
    cli()
