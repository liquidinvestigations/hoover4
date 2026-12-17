# Database Access, Definitions, and Migrations

This directory centralizes database utilities and schema definitions used by the processing pipeline.

## Contents

- [db_global_migrations/](db_global_migrations) - SQL migrations for the global ClickHouse database, `Hoover4_Processing`.
- [db_collection_migrations/](db_collection_migrations) - SQL migrations applied to every per-collection ClickHouse database, `Hoover4_Collection_<collectionname>`.
- [clickhouse.py](clickhouse.py) - ClickHouse client configuration and migration runner.
- [manticore.py](manticore.py) - Manticore index maintenance and search configuration utilities.
- [manticore_schema.py](manticore_schema.py) - the named Manticore schema operations and the schema proxy that runs them for one zone.
- [manticore_files.py](manticore_files.py) - the table files of the Manticore text daemon in a collection export and restore.
- [s3.py](s3.py) - S3 client helpers and bucket naming for the Garage blob store.
- [storage_identity.py](storage_identity.py) - the database, table and bucket names and the store users of an installation.
- [chat_todos.py](chat_todos.py) - chat and agent-run todo lists: validation, storage, and the
  questions that decide whether the agent gets nagged. A new completion needs a reason,
  done and replaced items keep their ids, an identical write adds no version, and a bare
  status flip is not a change. The module docstring gives the reason for each rule. Every run writes one chat turn.


## One Garage bucket per collection

`hoover4-c-<collectionname>` holds a collection's ingested blobs and everything derived
from them. Each `_` of the collection name becomes `-` in the bucket name, because S3
refuses `_` and a collection name has no `-`; `hoover4-system` holds what belongs to no collection, which today is chat
artifacts. `blobs.s3_path` stores the full `s3://<bucket>/<key>`, and every reader takes
the bucket from the path rather than from its own configuration, a reader that rebuilds
the bucket name fetches from wherever it happens to be pointed instead of from where the
object is.

Per-collection *stores* are not possible: Garage has one shared metadata database and
globally content-addressed data blocks. Buckets are, and they make a collection's objects
enumerable without prefix filtering and deletable in one call. Block dedup is global, so
the split costs no storage.

It also turns "`P0_scan_disk` must never walk derived material" from a prefix check
somebody has to remember into a structural property for the chat artifacts: they are in a
bucket no collection's walker looks at. The OCR'd PDFs still share a bucket with the blobs
they were built from, which is why [verify-stack.sh](../../verify-stack.sh) still asserts that no `blobs` row
references `derived/`.

A collection's bucket is created with the collection and removed with it, which is why the
application's Garage key carries `--create-bucket`. `garage-init` bootstraps only the
system bucket.

**Both halves of a collection's storage are provisioned by one function**,
`s3.ensure_collection_storage`, and every path that can bring a collection into existence
 (the admin activity, `create-collection`, `ensure-collection`, `add-disk-dataset`)
calls it. A path that creates only the database leaves a collection that ingests
correctly until the first writer that does not create buckets of its own reaches for it:
the scan stage makes the bucket before its first upload, so a corpus small enough to keep
every blob inline in ClickHouse never uploads, and the first thing to touch the bucket is
the searchable-PDF builder, which answers 500 and parks the plan behind an activity that
can never succeed.

`chat_messages.usage_json` stores answer citation status and the available tool scope.
The worker also preserves this metadata in the stored model reply.

## Configure the storage identity.

[tasks/storage_identity.json](../tasks/storage_identity.json) defines each name and store user once, with its
environment variable and its Compose default. [storage_identity.py](storage_identity.py) reads it.
The website ([storage_identity.rs](../../../website/backend/src/db_utils/storage_identity.rs)) and the agent services
([agent_common/storage_identity.py](../../agents/agent_common/agent_common/storage_identity.py)) hold copies, and tests compare them with the file.

| Variable | Default | Effect |
|---|---|---|
| `HOOVER4_CLICKHOUSE_DB_PREFIX` | `Hoover4` | The databases `<prefix>_Processing` and `<prefix>_Collection_<name>`. |
| `HOOVER4_MANTICORE_TABLE_PREFIX` | empty | The prefix of each physical Manticore table. The shard ledger keeps the names without the prefix. |
| `S3_SYSTEM_BUCKET`, `S3_COLLECTION_BUCKET_PREFIX` | `hoover4-system`, `hoover4-c-` | The system bucket and the collection buckets. |
| `CLICKHOUSE_USER`, `CLICKHOUSE_PASSWORD` | the Compose development user | The ClickHouse user of the process. |
| `MANTICORE_USER`, `MANTICORE_PASSWORD` | the Compose development user | The Manticore user of the process. |
| `S3_ACCESS_KEY`, `S3_SECRET_KEY` | the Compose development key | The Garage key of the process. |

A Compose deployment sets none of the two prefixes, so its names stay as the sections below state.
A prefix outside its allowed form stops the process at start, and the error names only the variable.
Use the same values in the workers, the website and the agent services.
A reader of a stored object still takes the bucket from the stored path.

## Change Manticore tables through schema operations.

Every create, alter and drop of a Hoover Manticore table is a named operation of [manticore_schema.py](manticore_schema.py).
`manticore.schema_operation()` runs it. The callers name an operation and its arguments, and never send SQL.

| Variable | Default | Effect |
|---|---|---|
| `MANTICORE_SCHEMA_URL` | empty | The schema proxy of the zone. Empty runs each operation in this process with `MANTICORE_USER`, as Compose does. |
| `MANTICORE_SCHEMA_TOKEN` | empty | The proxy credential of the zone, sent as a bearer token. |
| `MANTICORE_STATUS_TOKEN` | empty | At the proxy: a second credential that allows only `status`. |
| `MANTICORE_FILES_URL` | empty | The file service of the Manticore text daemon pod. Empty uses the mounts `/stores/manticore` and `/stores/manticore-restore`. |
| `HOOVER4_BACKUP_ROOT` | `/backups` | The backup root of `export_tables` and `import_tables`. |

The operations are `create_pages_table`, `create_vectors_table`, `create_vfs_table`, `create_entities_table`, `add_pages_column`, `drop_collection_tables`, `drop_collection_vector_tables`, `migrate`, `export_tables`, `import_tables` and `status`.
Each operation checks its arguments and builds every table name from `HOOVER4_MANTICORE_TABLE_PREFIX`.
`add_pages_column` takes the type of the column from the pages DDL. `migrate` takes the shard indexes of each collection from the ClickHouse ledgers, which the caller reads.
No operation creates a distributed table, because Manticore lets a user with the right `schema` read the table of another user through one.

In the site layout of k3s the services of a zone have a Manticore user that reads and writes rows and cannot create, alter or drop a table.
The schema proxy of the zone (`python -m database.manticore_schema serve`) holds the only user with the right `schema`.
The search services use a read user on the read-only HTTP listener. [k3s/Readme.md](../../../k3s/Readme.md#isolate-the-zones-in-manticore) describes the users.
The collection export and restore are the operations `export_tables` and `import_tables` ([manticore_files.py](manticore_files.py)).
They take a collection and one folder of the backup root, never a path, and they read and write the table files of the text daemon.
With `MANTICORE_FILES_URL` (the schema proxy of k3s) the file service in the daemon pod reads and writes the files with the schema user of the zone.
Without it the process uses its mounts of the daemon data folder, as in Compose.
An import fills each table under a partial name (`<table>_partial<16 hex digits>`) and renames the partial tables onto their targets after the last `IMPORT TABLE`.
A cancelled or failed export removes its `manticore` folder of the export folder, and a cancelled or failed import drops its partial tables and removes its stage.
Through the proxy each export and import has an operation id, and `POST /cancel` with the id stops it before its next table or file.
The cancel waits for a started `IMPORT TABLE`, because `KILL` does not stop that statement in Manticore 29.9.
The cancel of an unknown or ended id succeeds. The proxy keeps its running operations in memory only.
At its start the proxy removes the import stages of its user and drops the partial tables of its prefix.
In Compose the cancel of the activity raises an exception in the operation, and the operation removes what it wrote in the same way.
The operation `status` returns the load counters of `SHOW STATUS` of both daemons and changes nothing.
`MANTICORE_STATUS_TOKEN` of the proxy allows only `status`, so the website can read the counters and cannot change a table.

## The two databases

ClickHouse storage is split across `1 + N` databases.

| | Database | Migrations | Holds |
|---|---|---|---|
| Global | `Hoover4_Processing` | [db_global_migrations/](db_global_migrations) | `users`, `user_groups`, `user_group_membership`, `collections`, `collection_group_permissions`, `web_sessions`, `server_settings`, `dataset`, `search_manticore_cache`, `temp_chat_json_objects`, `processing_eta_samples`, `processing_task_runs` (unroutable activity timings), `processing_queue_backlog`, `bench_runs`, `dataset_stats`, `feedback_reports`, `user_settings` |
| Per collection | `Hoover4_Collection_<collectionname>` | [db_collection_migrations/](db_collection_migrations) | blobs, VFS, parsed content, plans, errors, task runs, document outcomes, term dictionaries, NLP watermark, Manticore shard ledger, upload batches and their files |

`operation_error_events` stores `selection_complete` after all selector class events.
Its JSON value stores the filter and counts. A missing marker permits synchronous removal
of partial class events. `processing_document_outcomes` stores a document hash for each
successful operation activity, and one for each successful file of a stage activity. The
matching task run has the same workflow run, activity id, attempt and outcome. A stage
activity writes one task run for each of its files, so each file has its own match.

`processing_errors` uses `error_identity` as its replacement key. Each source execution
assigns an identity before it calls the recorder. Recorder retries keep that identity.
The table stores later writes with `write_version`, and current-row queries use `FINAL`.
Migration copies retain equal-key historical rows with separate legacy identities.

`dataset_stats` holds the newest document count, size, indexed count, error count and
processing state of each dataset. [dataset_stats.py](dataset_stats.py) writes it when an operation is
admitted, when an operation reaches a terminal state, and during the ETA collector pass
while a collection has a live operation. A dataset is `processing` while a live operation
other than `export_collection` holds it under the operation lock rule, and `done`
otherwise. A failed or errored operation is not live, so its dataset shows as `done`.
The error count counts distinct document and task pairs, because a task that failed in several runs wrote one row for each run.
Each statistics query stops after 30 seconds. A refresh that stops leaves the row in
`processing`, and the next collector pass writes the row again.

`dataset_settings` orders the writes of a key by `setting_version_us`, in microseconds.
A reader takes the newest row of each key with `argMax` over that version. A writer gives
a changed value a version above the newest one, so two writes in one second keep their
order. An unchanged value writes no row and keeps its version. A row copied from the
earlier whole-second column has the second as its version and `version_is_precise = 0`.
"Run OCR" then counts an OCR error in the same second as such a setting as current. A
backup row without a version gets the same whole-second version on restore.

"Run OCR" stores its state in three collection tables. `ocr_skips` holds the OCR targets
that a stage decided to skip. `ocr_run_targets` holds the open targets of each operation
and whether each one settled. `ocr_indexed_text` holds the exact OCR text versions that
a committed index write read. A language purge removes the receipts of the dropped variants.

The global `operations` table uses `ReplacingMergeTree(row_version)`. Open rows use rank
zero. Finished and errored rows use rank one. Cancelled rows use rank two. Each row keeps
its `started_at` sort key and raises the microsecond part of `row_version`. A late open
insert cannot replace a terminal row in a `FINAL` read.

`collectionname` is a slug matching `[a-z0-9_]{1,48}` that may not end in `_<digits>`
(collides with a Manticore shard name), may not end in `_pages`, `_meta` or `_vectors`
(reserved Manticore table suffixes) and may not be `processing`. `-` is not allowed:
Manticore table names (`<name>_<n>_pages`) are interpolated unquoted in both runtimes,
and a dashed identifier does not parse. The rule is enforced by
`clickhouse.py::validate_collectionname` and, independently, by `collectionname_valid` in
[website/backend/src/api/admin/collections.rs](../../../website/backend/src/api/admin/collections.rs) - a database name cannot be bound as a SQL
parameter, so both runtimes must refuse a bad name on their own.

`dataset` deliberately stays global: it is the registry the website lists before it knows
any collection, and it is what resolves `collection_dataset -> collectionname`. Its
`collectionname` column is fixed when the dataset is created and never changes.

## Text and blob storage

`text_content` uses `ReplacingMergeTree(version)` with a version assigned once for each complete source replacement.
The version exceeds the stored source version, including when a worker clock moves backwards.
A replacement deletes page identities absent from its complete new page list.

Text uses `ZSTD(3)`. Text and blob tables use granules of 1,024 rows or 1 MiB, with no partition key.
Both tables cap merged parts at 4 GiB.
Merge blocks contain at most 1,024 text rows or 512 blob values.
Migration creates replacement tables, copies `FINAL` rows, exchanges their names, and removes the old tables.
The `ocr_pdf_version_ready` table marks schema readiness.

Segment-key batches use a ClickHouse external table in the request body.
Only the dataset parameter enters the request URL.

## Picking a client

```python
from database.clickhouse import (
    get_global_client,        # global tables
    get_collection_client,    # collection is known
    get_client_for_dataset,   # only a collection_dataset is known (resolves, then routes)
)
```

Never read a per-collection table through the global client or vice versa. The resolver
raises `UnknownDatasetError` for a dataset with no registry row rather than silently
falling back to the global database.

`get_*_client` keeps one ClickHouse client per `(thread, database)` for the process
lifetime. Nested `with` blocks on the same thread and database share that client;
the inner exit does not close it. The HTTP pool is sized above the worker's activity
slot count (common and tika are 8) so concurrent activities do not discard TCP
connections.

## Insert durability

Every client uses `async_insert=1` and `wait_for_async_insert=1`.
Every insert waits for storage before it returns.
`insert_durable` and `insert_arrow_durable` enforce both settings for their calls.
A failed insert propagates to its activity.

| Mode | Tables |
|---|---|
| Async inserts wait for storage. | Every table uses this mode. |

Parser activities collect Arrow rows through `insert_parser_arrow`.
They write each table once per activity or when the buffer reaches about 8 MiB.
A failed batch is written again per file to isolate refused rows.
A file enters the finished heartbeat detail only after its writes complete.
Member scans store blob values before headers and VFS rows.
They remove temporary member folders after storage completes.

Text replacement stays per file and waits before deleting obsolete pages.
Email sources share one previous-page query and one insert.
Text readers select the largest stored version for each segment key without `FINAL`.
OCR-PDF versions use nanosecond timestamps and tuple reads that keep fields from one row.

Telemetry retains samples in memory and writes waited batches each minute.
Buffer limits and failed writes report dropped row counts.
The Error recorder waits before it writes the operation event.
`processing_task_runs` records execution duration and queue wait separately.
Execution duration excludes time before worker acceptance.

## Migrations

Migrations are run by `main.py migrate`, which applies [db_global_migrations/](db_global_migrations) to
`Hoover4_Processing` and then [db_collection_migrations/](db_collection_migrations) to every non-deleted collection.
`main.py ensure-collection <name>` applies the collection set to a single collection and
creates its database if missing; that is also what the admin UI triggers (via the
`EnsureCollectionDatabase` Temporal workflow) when a collection is created.

Bookkeeping is per database: `clickhouse-migrations` writes a `schema_versions` table
**inside each target database** recording `version`, `status` and the file's MD5. Two
consequences:

- **Never edit an applied migration.** The MD5 check turns any edit or renumbering into an
  `md5-mismatch` failure. A schema change means a *new* numbered file from here on.
- Collections created at different times converge on the same schema at the next
  `migrate` run, because each has its own independent `schema_versions`.

Both sets are **collapsed at a baseline**, then grow by new numbered files.
`COLLAPSED_BASELINE` in [tests/unit/test_migrations_parity.py](../tests/unit/test_migrations_parity.py) is `{global: 28,
collection: 48}`. Files at or below those numbers are CREATE-only history and must
never be edited. A file above a baseline may `ALTER TABLE`.

Collapsing is a deliberate break of the never-edit-history rule and is paid for by a full
`./deploy --reset`: it drops all data and reindexes `testdata`. There is no migration path
from a pre-collapse database and none is wanted. Do not collapse again without that reset
being acceptable.

## Bind corpus text before sending it to Manticore

`cursor.execute(sql, params)` is not safe for a statement carrying corpus text, and no
amount of escaping makes it safe. The MySQL driver scans the **fully interpolated**
statement for a client-side `DELIMITER` command before sending it, and that scanner does
not understand the backslash escaping the same driver applied. A document
containing the word `delimiter` followed by whitespace and a quote (ordinary MediaWiki
markup and manual pages do this) is read as a delimiter change: the statement is either
refused outright (`the backslash (\) character is not a valid delimiter`) or re-split and
re-joined into something Manticore answers with `P01: syntax error`. One such page in a
batch fails the whole indexing activity, and every document in that batch is recorded as
failed, so a single file can hide dozens of healthy ones.

`manticore_execute(cnx, sql, params)` substitutes the parameters with the connection's own
escaping and sends the bytes with `cmd_query`, which has no splitter in front of it. The
statement template is split on `%s` rather than `%`-formatted, so a `%s` inside a document
remains text.

The page writer binds each row with `bind_manticore_sql`. It combines encoded value groups
and sends the resulting statement with `cmd_query`. It does not bind the statement again.
A second bind would interpret a literal `%s` in corpus text as a parameter marker.

Two properties this depends on, both of which have to be handled and neither of which can
be assumed:

* **A quote is escaped with a backslash, never by doubling.** Manticore's parser rejects
  the SQL-standard `''`. That is the driver's behaviour and the reason the driver does the
  escaping here rather than any hand-written routine.
* **Which connection class `mysql.connector.connect` returns depends on import order.**
  The C-extension one exposes `prepare_for_mysql` and no `converter`; the pure-Python one
  is the other way round. The worker gets one and a script that imported the driver first
  gets the other, so `quote_manticore_values` handles both.

Page text uses `indexed_text` before indexing. It applies `limit_encoded_runs` and writes a space for each NUL byte. Source text remains in ClickHouse.
Manticore ends a stored string at a NUL byte. `stored_string` writes a space for each NUL byte, and the filter terms of `index_entity_terms` and their check use it.
See [P6](../tasks/P6_index_data/Readme.md) for the encoded text rule and merge submission.

## Manticore infix indexing (`min_infix_len='3'`)

`pages_table_ddl` in [manticore.py](manticore.py) sets `min_infix_len='3'`, so `MATCH('doc*')` and
`MATCH('*ocument*')` work.

### Verify wildcard matching after indexing.

Without it the star is dropped during tokenisation and the query silently becomes an exact
search for a truncated word. That is not "wildcards are unsupported"; it is a **wrong
answer that nobody notices**. Measured on the real `testdata` shard (156 pages, 26 MB):

| query | before | after |
|---|---|---|
| `document` | 16 | 16 |
| `docum*` | 0 | 19 |
| `*ocument*` | 0 | 42 |
| `doc*` | **7, wrong, not zero** | 34 |
| `te*t` | **3, wrong, not zero** | 28 |

The `filename_index` row is a pages row like any other, so a filename fragment
(`*report*` finding `annual_report_2024.pdf`) is infix-matched by the same setting. The
best fuzzy-match case in the schema.

### Verify the effect of the infix setting.

In this Manticore version `min_infix_len` is an **on/off switch, not a threshold**: 2, 3
and 4 are byte-for-byte identical in size *and* behaviour, and `do*` (2 characters) matches
even at 4. Pick 3 and move on.

`min_prefix_len` *is* a real threshold and is the wrong tool. It gives no infix matching
at all, and makes stars work only for prefixes longer than the minimum, which is worse than
either alternative.

### Storage cost: unmeasured at this size

`SHOW TABLE ... STATUS` `disk_bytes` on an RT table depends on chunk-merge state. The same
no-infix configuration measured 16.6 MB, 33.6 MB and 65.4 MB at different points in one
session. Under identical treatment (pipeline reindex, then `FLUSH` + `OPTIMIZE`):

| configuration | disk_bytes | ram_bytes |
|---|---|---|
| no infix | 33,588,034 | 35,407,056 |
| `min_infix_len='3'` | 26,013,634 | 17,537,550 |

The infix build measured *smaller*, which is not a credible causal effect. Read it as the
metric being noisy at this corpus size. A controlled probe (two tables, the same 156 pages,
same flush/optimise) put the difference at **+0.8%**. Re-measure on a real-sized collection
before treating infix indexing as a storage problem.

### Reindex and reload after changing index settings.

**`ALTER TABLE` does not reindex.** It changes metadata only:

```
ALTER TABLE testdata_1_pages min_infix_len='3'   -- succeeds
SHOW TABLE testdata_1_pages SETTINGS             -- reports min_infix_len = 3
SELECT COUNT(*) FROM testdata_1_pages WHERE MATCH('doc*')   -- still the old wrong 7
```

Existing data is not re-indexed. Everything looks configured and nothing has changed. A
settings change means a reindex, which drops and recreates the physical tables:

```bash
main_services/run.sh reindex-collection testdata
main_services/run.sh reindex-collection other
```

Stop indexing workers first, or make sure no `IndexDatasetPlan` is running for that
collection.

**The worker must be restarted after editing this file.** `hoover4-worker` is a
long-running process that imported `database.manticore` at startup; a reindex triggered
without restarting it recreates the tables from the *old* DDL, and `SHOW TABLE ... SETTINGS`
will show the setting missing with no other sign anything went wrong.

Verify query behavior after changing the settings:

```bash
docker exec hoover4-mcp-collections python -c "
from collection_search_server.backends import manticore_query as q
print(q('SHOW TABLE testdata_1_pages SETTINGS'))
for w in ['document','docum*','*ocument*','doc*','wat*']:
    print(w, q(\"SELECT COUNT(*) c FROM testdata_1_pages WHERE MATCH('\"+w+\"')\")[0]['c'])"
```

`docum*` and `*ocument*` must be non-zero, and `doc*` must be **larger** than the 7 it
returns without infix indexing, not equal to it.

## Migrations above the collapsed baseline

`COLLAPSED_BASELINE` is `{global: 28, collection: 48}`. New numbered migrations
change the operation and Error tables, and add document outcomes. The Error replacement
preserves historical rows and creates `processing_errors_identity_ready` last.

**The readiness sentinel names the table that the last table-creating migration creates**.
It is `page_text_selection_ready`. Update both sentinel copies when a later table-creating migration
is added.

## Table generation ownership

Table cells are shared by content hash within a collection.
Dataset manifests identify the generation that their readers use.
A dataset purge removes its manifest and keeps shared cells.

Migration `00067` adds exact output completion receipts.
Migration `00068` adds durable generation ownership records.
Migration `00069` adds SQLite text publication identities, counts, and completeness markers.
The generation coordinator serializes allocation, publication, and retirement commands through the planner queue.
Parsing occurs outside that queue.

The sweeper retires only owned generations whose parser completed publication and whose manifests no longer reference them.
The coordinator verifies references and writes retirement authorization.
The sweeper deletes retired rows outside the planner queue and stores a completion receipt.
A retired generation cannot publish through a delayed command.
Writing generations and legacy generations without ownership records remain stored.
Elapsed time alone cannot prove that a writer stopped.

Collection deletion removes the collection database.

## Navigation

-  [Go Back](../Readme.md)

## Page-table text settings

Page tables set `min_infix_len='3'`. They do not set morphology, `index_sp`, zone indexing, `blend_chars`, CJK tokenization or fuzzy search.
Word forms require explicit alternatives. Sentence and paragraph searches cannot restrict sentence boundaries. Zone searches cannot match.
Addresses split into words, and CJK text is not indexed.
Changing these settings requires rebuilding each affected page table from stored page text.
That operation reads the full collection text and replaces its text index. This change does not alter table settings.

## Automatic OCR publication

`automatic_ocr_plans` stores versioned page decisions and document publication state.
A plan of policy 3 also stores `document_decision`, the vote that gives every page with text of the document one pass.
Its JSON contract pins source, detector, policy, capability, and page identities.
`automatic_ocr_output` stores resumable request results under the plan digest.
Plan states distinguish candidate, planned, failed, incomplete, unsupported, published, applied, and superseded output.
A read of one file takes the newest row of each key by `revision` or `receipt_version` without `FINAL`, and filters the state after that.
Only verified published text determines OCR presence.
A later failed replacement preserves prior published presence.
Operation-scoped prepared receipts pin ingestion settlement to its exact plan digest.
The detector also stores its script model beside language and script evidence.
The existing metadata coordinator claims the first executable plan of each operation and document.
It allocates a monotonic claim epoch in `processing_output_receipts`.
Retries keep that plan when installed capabilities change.
The plan field `diagnostics` holds the engine availability and the selection record, and stays outside the plan digest.
A later operation can publish another plan and supersede the prior normal output.
Dataset purge removes owned automatic output and source prefixes before it deletes their records.
It preserves borrowed source objects and other datasets.
Candidate rows use revision zero and cannot replace later publication rows.
Published-epoch receipts preserve the highest completed claim independently of replaceable plan metadata.
An older retry of the same plan returns without changing that publication.
Final text and PDF metadata mutations execute through that same serialized command.
Staged artifact verification and language inference execute before that command.
Applied-state commands recheck the published epoch after dependent verification.
`automatic_ocr_selection_generations` names a selection generation: its mode, target, input revision, `state` (`building` or `complete`) and row count.
`automatic_ocr_selection` holds one row for each `(hash, source_kind)` of a generation, with its `reasons` and `state` (`pending`, `applied`, `reused`, `terminal` or `dropped`, and for an `advanced` generation also `superseded` and `incompatible`). The column comment of migration 00073 lists only the first five.
Both replace a row by its key with the highest `revision`. A scoped OCR run reads only a `complete` generation.
The `ocr` update step builds a `base` generation when it counts its work (`tasks/P_admin/automatic_ocr.py`, `select_generation`). The `advanced_ocr` step builds an `advanced` generation (`tasks/P_admin/advanced_ocr.py`). Its pending rows hold `pages:<count>`, and its `incompatible` rows hold `language:<code>`.
`automatic_ocr_base_publications` holds one row for each verified base OCR publication of a source: the base plan, its publication epoch, `base_content_digest` (a digest of its text) and `page_digests`. The newest row of a source by `revision` is current. `dataset_revision` is allocated in write order for the dataset under the metadata coordinator (`tasks/P3_parse_files/base_publications.py`). Advanced OCR output writes no row.
`ocr_repair_marks` names one exact publication of a searchable PDF part that needs new OCR: the pass, segmentation, part index, object key, size and the `updated_at` of the part row in microseconds (`publication_epoch`), with a `reason` and a `state` (`open`, `repaired` or `retired`). Read it with FINAL.
`ocr_object_checks` holds one row for each range of part objects that the object check read. The newest row of a dataset is its cursor, and `complete = 1` ends a cycle.
`pdf_ocr_parts.waived_pages` lists the pages of a part that hold retained earlier text and keep the source page without a text layer.
`ocr_detection.status` is `rendered`, `render_failed` or `rejected`. A row written before the column has an empty status, which means unknown.
A `render_failed` row also has `model = render_failed` and no text.
`automatic_ocr_dispositions` holds one row for each terminal error of automatic OCR of a source in one mode: the cause, the stage, the page, the target and the publication epoch that the attempt observed.
A row is valid only while the newest applied publication epoch of the file equals `observed_publication_epoch` and its target equals the current target of the mode. The key holds both values, so a later failure of an older attempt adds a row that is never valid.
`ocr_detection.cause` names the typed cause of a `rejected` row (`undecodable_image` or `image_too_large`), and `ocr_detection.size_limit` holds the limit of `image_too_large` as `engine/name=value`. Both are empty in a row of an earlier service and in every other row.
`automatic_ocr_dispositions.size_limit` holds the limit of a `rejected_too_large` row. The row is valid only while the OCR service reports that limit, or while the service does not answer. The key does not hold the limit, so a new attempt replaces the row.
`page_text_generations` names a generation of the `page_text` update step: its `source_version` (the newest `text_content` version of the dataset before its scan), its `state` (`building`, `complete` or `removed`) and its key count.
`page_text_selection` holds one row for each text page of a generation whose newest text has a NUL byte, with the text version of its last check and a `state` (`selected`, `current`, `unassigned`, `unindexed` or `dropped`).
Both replace a row by its key with the highest `revision`. A reader uses only a `complete` generation of the current source version (`tasks/P_admin/updates/page_text.py`).

## NER completion identities

`nlp_processed` records the entity stage version, stored text version, and source SHA-256 digest.
Earlier completion defaults to stage version 1 and remains selectable for replacement.
Provider identities remain separate.
The `entities` processing update stores verified search publication in `processing_output_receipts`.
Its identity includes provider, extractor, page, source version, and digest.
The collection readiness sentinel is `automatic_ocr_base_publications_ready`.
