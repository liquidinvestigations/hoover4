# P_ops: the operations layer

Everything long that a person can start is an **operation**: a row in the global
`operations` table, and a Temporal workflow whose id *is* that row's `op_id`.

## Operation identity remains stable.

A command that drives multi-stage work from the client is only as durable as the client.
When the sequencing of scan → compute plans → execute plans lived in the CLI, killing the
CLI left a half-built collection and no record anywhere that the command had been run: the
workflow history ages out in a day, and the terminal was gone.

Making the operation id the workflow id fixes both halves at once. The caller's only unique
knowledge is a string it has already printed, so anything holding that string can find the
execution again, and the row outlives the history because it has no retention at all.

That is why Ctrl-C in the CLI **detaches**. It ends a view. Nothing the work depends on is
in the process that was watching.

## The lock

A second dispatch is refused while a non-terminal row exists for the same kind and target.
Which identifier is "the target" is a property of the kind (a dataset kind locks on the
dataset, a collection kind on the collection), so a dataset-scoped operation is not blocked
by a collection-scoped one that is not touching it.

**A stale row is not free.** There is deliberately no timeout that releases the lock when a
run stops reporting: a run that stopped updating may still have activities in flight, and
releasing on a clock would start a second writer beside a live one. Cancelling the operation
is how a lock is released early, and it lands the row in `cancelled`. A state of its own,
not a failure, and re-runnable, because every pipeline stage is idempotent.

Admission is the guard that holds when the check and the insert interleave. `admit_operation`
keeps a row queued while a running or older waiting operation overlaps its target, across all operation kinds (`admission_conflicts` in [database/operations.py](../../database/operations.py)). A dataset row
overlaps a row of its dataset and a collection row of its collection. A collection row
overlaps every row of its collection. The row then stays `queued` and asks again every 30 s.
No timer releases a running writer. The upload queue writes its `ingest_upload` rows without
the dispatch check, so they wait in admission behind a rescan, an OCR run, a processing
update, a collection operation or a deletion of the same target. An `update_collection`
row therefore waits for every live operation of its collection, and a dataset update
never waits for a collection update while it holds its own row.

A setting write (`SETTING_KINDS` in [database/operations.py](../../database/operations.py),
now only `set_automatic_updates`) is outside these rules. It changes only a settings row,
so it takes no lock, admission starts it at once without a cap or a conflict check, and no
other row waits for it or counts it as a running writer of its target. Its end refreshes
no collection statistics, and its live row does not mark a dataset as processing.

The lock check and the row insert are not atomic, and cannot be against ClickHouse. The
workflow id is the second guard: two dispatches that both pass the check still mint
different ids with a microsecond timestamp and random suffix. Both runs can proceed.

Collection backfills list at most 100 finished plans per activity result. They continue
as new after 500 completed plans. An unattributed-entity purge deletes orphan rows before
it lists the first page. Later pages and continued runs keep that deletion complete.
An apply command with no orphan rows starts no purge operation.

## Who writes the row

The dispatcher writes the row as `pending`, with `started_at` set to the dispatch time.
The **workflow** first asks `admit_operation` for a slot of its kind. The cap of each kind is
a key of the `[operations]` section, rendered into `HOOVER4_OPERATION_CAPS`, with a default
of 2. The retired `change_ocr_languages` kind has no key and keeps the default. A setting
write has no cap and no key, and admission writes `running` at once. When the running operations of the kind and the older `pending` or `queued` rows of the
kind fill the cap, the row becomes `queued` and the workflow asks again every 30 s, with no
time limit. An older row that waits for a running operation of its own target does not count,
because it cannot take a slot now (`admission_counts`). Among the rows that can run, the oldest
row by `(started_at, op_id)` starts first. Admission writes `running`
and `run_started_at`, the real start. `run_started_at` stays epoch 0 until then. A `queued`
row holds the lock like a running one, and a cancel of a queued operation lands it in
`cancelled`. After 240 requests the workflow continues as new under the same id.

The workflow then refreshes progress while the real work runs
beneath it, and writes exactly one of `finished` or `errored` with `finished_at` set. That
terminal write is what releases the lock, so it is on the way out of every path.

When the operation errors, a capture activity reads the Temporal workflow history over
HTTP, walks failed child workflows and failed activities, and writes one row per node
into the global `operation_failures` table. The in-process exception chain is stored as
well, with `source = chain`, so a history read that fails still leaves a record. Each
failing pipeline workflow runs the same capture, so a root write that itself fails still
leaves the child records. The capture never raises into the failing workflow. If
ClickHouse is unreachable the write is logged and dropped.

Failed history reads retain up to eight diagnostics in the first node's `details_json`.
Each diagnostic identifies the workflow, run, exception type, and HTTP status when available.
The capture excludes response bodies and exception messages from these diagnostics.

The CLI and website start `CancelOperation` with the id `cancel-{op_id}`. The finalizer
cancels the target and waits for it to close. It samples the dataset's failures before it
writes `cancelled`. A repeated request reads the same finalizer result. If target history
is absent, the finalizer closes a live row and returns an error. A transport error leaves
the row open for another request.

The row uses `row_version` as its merge version. Open rows have rank zero. Finished and
errored rows have rank one. Cancelled rows have rank two. Each rank includes a
microsecond value above the prior row's value. A late progress insert cannot replace a
terminal row. A progress sample reads the row before counting and stops if it is terminal.

## What each kind drives

`add_dataset` and `rescan_dataset` drive the ingest chain, and `compute_plans` and
`execute_plans` drive one of its stages alone; `reindex_collection` rebuilds a collection's
shard tables from its finished plans; `refresh_document_locations` rewrites page-row folder
attributes for documents whose locations changed, without extraction; `ensure_collection` and `drop_collection_database`
provision and remove a collection's database; `purge_dataset`, `delete_dataset`,
`change_ocr_languages` (retired, see [P_admin/](../P_admin/Readme.md)) and `retry_failed_files` each drive their own child workflow or
chain of them; `ingest_upload` drives `IngestUploadBatches` over the batch ids of its detail
([P_upload/](../P_upload/Readme.md)); `export_collection` writes a backup (below);
`update_dataset` and `update_collection` drive `RunProcessingUpdate` over the step ids and
fingerprints of their detail ([P_admin/](../P_admin/Readme.md#processing-updates)). An update row with no step
fails with an accurate error and starts no child. `set_automatic_updates` runs the activity
`write_automatic_updates_switch`, which writes the switch of its scope from `value` in its
detail ([P_admin/](../P_admin/Readme.md#automatic-updates-switch)). A re-run of it is refused,
because a new request reads and records the stored value. `delete_dataset` is a purge with the registry row tombstoned first, so an
interrupted deletion leaves rows nothing routes to rather than a live dataset missing half
its data, and the log distinguishes a dataset that was retired from one whose data was
cleaned out from under it. Every child
is addressed **by name**, never by importing its class: importing drags the pipeline's
module graph through the workflow sandbox's importer, where a re-imported C extension fails
with a bare `SystemError` naming nothing in this repository, and the operations container
has no business loading the pipeline's dependencies anyway, since it schedules that work
rather than running it.

A kind the workflow cannot drive fails with the kind named in the row. The table
accepts more kinds than the workflow drives, on purpose, so a row can exist for work another
surface performs.

## Progress and estimates

The progress activity writes selector and reconciliation counts in the operations row.
The child pipeline returns those counts to `Operation` after plan execution. A periodic
sample preserves selector counts while it updates progress and current failures.
An active progress sample does not classify unfinished plans as failed.
After execution and reconciliation finish, the final sample verifies that every recorded plan finished.

Progress is whatever that kind can actually count, and the unit differs by kind: an ingest,
an OCR-language change and a plan execution count **plans**, a retry counts the plans it
re-runs, and a purge or a delete counts **rows still in the stores**, so its bar moves with
the deletion rather than with the number of activities that have returned. A purge excludes
the two task-telemetry tables it writes to while it runs. An operation counting its own
telemetry as work left to do could never reach its total.

An update operation counts **steps**. Its detail holds `step_progress`, the state of each
step, and the coordinator reads the terminal row before it starts the next automatic
operation.

**Four kinds have no progress fraction at all, deliberately.** `compute_plans` writes
every plan in one statement, `refresh_document_locations` rewrites a selected hash list
in one child, and `ensure_collection` and `drop_collection_database` are one
activity each, so none of them has a unit that finishes repeatedly and none has an accurate
denominator. Their counters stay at zero and their result string says what happened. A bar
invented for them would sit empty and then be full, which reports less than no bar.

A plan is the unit the pipeline finishes, and the only one whose total is known before the
work is done, which is why so many kinds count it. The estimate is derived from this
operation's own elapsed time since `run_started_at` rather than from the global ETA sampler, so it is right for
this run's data even when nothing comparable has been ingested before. `progress_total = 0`
means "not yet known", which is a different statement from "no work".

`detail` is JSON and is merged rather than overwritten, so two writers of different counters
do not erase each other. Per-stage and per-document counters belong there.

## The queues

Five, served from one process in the `hoover4-ops` container. The slot counts are the point
of the split, not the split itself:

| queue | slots | what runs there |
|---|---|---|
| `operations-queue` | 8 | the operation workflows, orchestration only |
| `operations-clickhouse-queue` | 1 | ClickHouse backup and restore driving and polling |
| `operations-manticore-queue` | 2 | Manticore backup, decompress, import |
| `operations-garage-queue` | 2 | object-store enumerate, get, put, volume writing |
| `operations-admission-queue` | 1 | `admit_operation`, so the count and the write of one admission never interleave with another |

ClickHouse gets exactly one because concurrent backups and restores are disabled in its
server config anyway: a second slot would only queue inside ClickHouse, where nothing here
can see it.

Each store queue carries that store's own export work and nothing else, so a long object
copy cannot take the single ClickHouse slot.

## The backup format

`export_collection` writes one directory per backup under the configured root. A caller
names a **subdirectory**, never a path, so a directory that is not mounted into this
container cannot be asked for.

```
<root>/<destination>/
  manifest.json                      what is here, how big it is, and what it checks against
  garage/vol-000.tar ...             the collection's objects, uncompressed
  garage/objects.json.gz             key -> (volume, offset, size, etag)
  clickhouse/clickhouse-<op_id>.tar  BACKUP DATABASE, uncompressed (Compose)
  manticore/<table>.tar.zst          one artifact per shard table, zstd
```

Every choice in it is measured. The ClickHouse artifact is an **uncompressed tar** because
the only compressed single-file shape ClickHouse offers is a deflate zip, its part files are
already compressed internally, and deflating them again bought 1.38x for twenty percent more
time. The object payload is **not compressed** because the blobs are already-compressed
documents behind a write path that tops out around 27 MB/s, so re-compressing spends
processor time on the wrong side of the bottleneck. Its key manifest is compressed, and a
million entries costs 8.3 MB and under a second. Manticore artifacts are compressed because
a text index compresses well, though a collection dominated by vector tables compresses far
less than a text-only one.

**ClickHouse writes its own artifact straight into the backup directory**, because the
backup root is mounted onto its `backups/` path as well as onto this container's. Nothing is
copied afterwards, which matters: this container holds the store volumes read-only and could
neither delete an original nor hard-link one. **A cross-mount hard link is refused even
inside one filesystem, so a backup copies bytes.**

**In the site layout of k3s ClickHouse writes the archive into the export bucket of the zone.**
The ClickHouse of the site is shared by the zones and mounts no folder of a zone.
`CLICKHOUSE_BACKUP_S3_URL` names the bucket `<zone>-exports` as ClickHouse reaches it. The
operations worker runs `BACKUP DATABASE ... TO S3(...)` with its own Garage key, which is the
zone key, at `<destination>/clickhouse-<op_id>.tar` of the bucket. The ClickHouse part of the
manifest names that object in `object` (bucket and key), and `artifact` names the local path
of the archive. The backup job of the site copies the object to that path before it copies
the folder (`fetch_clickhouse_object`), and removes the object after the copy
(`remove_clickhouse_object`). The import reads a local archive when the folder holds one, else
the object of its own bucket. In the site layout it uploads a local archive to
`imports/<op_id>/clickhouse.tar` of the bucket and removes it after the restore. Compose
reads only a local archive. The id of each `BACKUP` and `RESTORE` is
`<database prefix>-<op_id>`, because the row policy of a site zone shows the zone only the
rows of `system.backups` with its own prefix.

Manticore backs up its text tables only. Vector tables are disposable and a restore rebuilds
them from the stored vectors after the text tables and configuration rows are present.

Manticore is taken with `FREEZE`, which flushes the table's RAM chunk, holds it read-only
and answers with the exact file list. Copying a live table's directory without it captures
an unflushed chunk mid-write. Every freeze is released on the way out, including out of a
failure: a table left frozen accepts no more writes.

The Manticore export and import are the schema operations `export_tables` and
`import_tables` ([database/manticore_files.py](../../database/manticore_files.py)). In Compose
this container runs them with its mounts of the daemon data folder. In the site layout of k3s
the schema proxy of the zone runs them: only the proxy holds the user that can import a table,
and only the file service in the daemon pod can read and write the data folder. The proxy
mounts the backup claim of the zone, so the export folder is the same on both sides.

A cancel of the operation reaches a running Manticore export or import. The Temporal SDK
raises the cancel in the activity thread. In Compose the operation itself then removes its
artifacts, its import stage and its partial tables. In the site layout the activity sends
the cancel of its operation id to the proxy and waits until the proxy has stopped the
operation and removed the same things.

**Order is object store, then ClickHouse, then Manticore.** No two stores can be snapshotted
together, so the order decides what a backup taken during ingestion leaves behind: an
orphaned blob rather than a row pointing at a blob that was never copied.

**A failed or cancelled export blocks nothing.** Everything is written into
`<destination>.partial-<op_id>/` and renamed onto `<destination>/` only when the manifest is
complete, so an incomplete run leaves a directory that says so in its name and a later
attempt at the same name succeeds. The ClickHouse `.lock` a failed `BACKUP` leaves behind is
inside that directory and carries the operation id, so it can never block a re-run either.

Progress is **bytes, one named phase per store**, and every denominator comes from the store
itself: the object listing, ClickHouse's own byte counter polled out of `system.backups`, and
the sizes of the frozen Manticore files. No store knows another's total, so a single
denominator across all three would only exist once the backup was over; the phase is named
in `detail` and the per-store sizes accumulate there as each one lands.

The manifest carries the collection's own rows (the collection, its group permissions, its
datasets and their settings, the server settings and the schema versions), because they are
small and they are what makes a restored collection *configured* rather than merely present.
Artifacts this container writes carry a sha256 taken as they are written; the ClickHouse
archive carries ClickHouse's own per-file checksums inside it instead, so an outer digest
would cost a second full read of the largest artifact and guarantee nothing the inner ones
do not.

**Original source data is not in a backup.** It is held outside this system.

## Restoring one

`import_collection` reads a backup directory's manifest and puts each store back through
that store's own protocol, in the export's order (object store, then ClickHouse, then
Manticore), so an interrupted restore leaves blobs nothing points at rather than searchable
rows pointing at blobs that were never written. `main.py import-collection <collection>
--source <directory>` submits it, and it demands the collection name typed back before it
dispatches.

**Clean target only, and the same name only.** The collection payload must be absent or empty
in all three stores, and every store is checked before a byte moves. Schema rows, empty shard
ledger rows and task telemetry do not describe the payload. The import prepares an empty
database for task telemetry. The ClickHouse restore activity removes it. A target that still
holds data is refused in one sentence naming every store that
is occupied. Writing into
populated tables would leave two copies of every row in version-less `ReplacingMergeTree`
tables with no way to tell which is real, which is why ClickHouse's `allow_non_empty_tables`
is never set. The name is part of the database name, of every `collection_dataset`, of every
Manticore table and of every object key, so restoring under a different name is a cross-store
rewrite and not a restore.

**Every object volume is read, and there can be many.** A volume rolls at a fixed size, so a
corpus larger than that is several tars whose members continue from one into the next. The
threshold is `OBJECT_VOLUME_BYTES` in [backup.py](backup.py), 8 GiB by default. It reads
`HOOVER4_BACKUP_OBJECT_VOLUME_BYTES`, so a small corpus can prove the roll without changing
what a real deployment writes. The key manifest's offsets are for pulling one blob out of a
backup without reading it all; a whole-collection restore streams the volumes instead, which
also checks each one's recorded sha256 against the bytes actually read.

**ClickHouse is restored from the archive and then migrated.** `RESTORE DATABASE` puts the
parts back as they were written, which is the same reason `BACKUP` is the mechanism on the
way out: for a `ReplacingMergeTree` without a version column, which row survives a duplicate
key is decided by part order, and a row-level dump loses that. The restored database carries
its own `schema_versions`, so running the collection migrations afterwards brings an older
backup forward and does nothing to a current one. A backup taken at a *later* global schema
version than this deployment is refused before anything is touched.

**Manticore is restored one table at a time, against the live daemon.** Its own restore tool
takes configuration and data together into an empty instance and refuses one that is already
serving. Each artifact is checked against its sha256, decompressed (the Manticore image has no
zstd), and staged: in Compose in a `restore-<stage>` folder of the data volume, in the site
layout in `import/<schema user>/<stage>/` of the data volume through the file service. The
files get the name of the target table. `IMPORT TABLE` of Manticore 29.9 copies them into the
data folder, and the stage is removed after the last table. The target name is the prefix of
the importing installation and the name after the prefix in the export.

**The configuration rows are written after the vector plan children finish**, because they
offer the collection to the rest of the system. The import operation waits for each child.
An unfinished restore stays unpublished. `server_settings` is deliberately not
among them. Those belong to the deployment, not to the collection, and restoring one
deployment's into another would reconfigure everything else running there.

## Navigation

- [Go Back](../Readme.md)
- [../../database/Readme.md](../../database/Readme.md)
