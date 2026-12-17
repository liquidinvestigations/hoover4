# P_admin - Collection administration

Administrative workflows: per-collection ClickHouse database lifecycle, dataset purges,
the `change_ocr_languages` apply run, and the rolling ETA sampler for the admin processing
page. Not a pipeline stage: these run on demand (admin UI or CLI) or as a self-scheduling
singleton, rather than as part of ingestion.

## Key Responsibilities

- Provision a collection database (create if missing, then apply `db_collection_migrations/`).
- Drop a collection database when the collection is deleted.
- Purge a soft-deleted dataset's rows from its collection (Manticore shards and every
  collection-DB table with a `collection_dataset` column), then recompute the shard ledger.
- Report what such a purge would delete, per store and per table (`count_dataset_rows`),
  so a destructive command can say what it is about to do before it does it.
- Select historical Error rows for retry, then reconcile those rows after plan execution
  ([failed_file_retry.py](failed_file_retry.py)).
- Collect ETA samples for the admin processing page (`CollectEtaSamples`).
- Keep the retired OCR language change (`ChangeOcrLanguages`) for Temporal histories that
  started it before the `automatic-ocr-v1` patch. Such a run writes the settings, reopens
  the plans holding OCR candidates, re-runs them, then purges the variants the change
  dropped, from ClickHouse, then Manticore, then Garage. The OCR step of a processing
  update runs the same purge for the removed variants of an earlier history.
- The purge gives the result row and each part row of a removed pair a tombstone with one
  time. That time identifies the retired generation. The sweep (`delete_orphaned_derived_pdfs`)
  reads the newest row of each file and part first, and then keeps the files whose newest row
  is that tombstone. The metadata coordinator of each file removes an object only when no
  live result or part row of any pair, no source copy (`pdf_parts`, `pdf_previews`,
  `derived/automatic-ocr-source/`), no open repair mark, no plan claim and no staged
  automatic OCR output names its key (`remove_retired_ocr_objects`, at most 200 keys in one
  command). The sweep handles the
  files in slices of 500. After the objects of a slice, it deletes the rows of the retired
  generation of that slice only, so a pair published again after the tombstone keeps its
  rows. A sweep after a crash or a timeout finds the tombstones of the slices that are not
  done and continues with them. A new manual run fails with the
  non-retryable `RetiredOcrSetting` error, and the website refuses to start one. The
  activities, their argument types and the operation kind stay until no stored history
  needs them. [ocr_languages.py](ocr_languages.py)'s module docstring says why each step
  cannot move.
- Bring every OCR target of a dataset to done with unchanged settings (`RerunOcr`). The
  OCR step of a processing update runs it. See "Run OCR" below.
- Bring the stored results of each dataset and collection up to date after a version,
  setting or input change (the processing updates in [updates/](updates)). See
  "Processing updates" below.

The website backend never owns migration SQL; it triggers these workflows so the schema has
exactly one source of truth in Python.

## Entry Points

- Workflows: `EnsureCollectionDatabase`, `DropCollectionDatabase`, `PurgeDataset`,
  `ChangeOcrLanguages`, `RerunOcr`, `OcrRunPlan`, `CollectEtaSamples` in [workflows.py](workflows.py)
- Processing updates: `ProcessingUpdates`, `RunProcessingUpdate` and `UpdateDatasetVectors`
  in [updates/workflows.py](updates/workflows.py), the steps in [updates/registry.py](updates/registry.py), the counts and
  settlement reads in [updates/selectors.py](updates/selectors.py), and the stage versions in
  [tasks/stage_versions.py](../stage_versions.py)
- A file that a table reader cannot process stays selected by its update step,
  and settlement reports it. A PDF page that the OCR detector cannot render gets a
  `render_failed` row, so the `ocr_detection` step does not select it again, and its check
  detail counts such files in `render_failed`. The `ocr_detection` message names the first 5 such files, and the
  update log names the reason of each. The other files of its plan continue. A service failure
  keeps its Temporal retry.
- Activities: `ensure_collection_database`, `drop_collection_database`,
  `purge_dataset_from_manticore`, `purge_dataset_from_clickhouse`,
  `recompute_shard_ledger_activity`, `collect_eta_samples` in [activities.py](activities.py)
- Run OCR: [ocr_rerun.py](ocr_rerun.py) (the activities `record_ocr_run_targets`,
  `list_ocr_run_plans`, `load_ocr_run_plan`, `settle_ocr_run_targets`,
  `ocr_text_pending_index` and `verify_ocr_run_completion`), the `OcrRunPlan` workflow in
  [workflows.py](workflows.py), and the target rule in [tasks/ocr_targets.py](../ocr_targets.py)
- OCR languages: [ocr_languages.py](ocr_languages.py) (the variant diff, the purge, and the stage reports
  it merges into the operation row the admin form polls)
- ETA logic: [eta_collector.py](eta_collector.py) (SQL, rates and throttle, documented in its module docstring)
- Error selection: [failed_file_retry.py](failed_file_retry.py) (the ClickHouse reads and deletes that prepare
  selected Error rows for plan execution)
- Collection backfill: [collection_backfill.py](collection_backfill.py) clears unattributed entities once and
  returns finished plans in pages of at most 100.
- Queue: `processing-common-queue`
- CLI: `main.py ensure-collection <collectionname>`, `main.py purge-dataset
  <collectionname> <collection_dataset> [--apply]`, `main.py retry-failed-files
  <collectionname> [--dataset X] [--task T] [--apply]`, `main.py assess-ocr-recovery
  <collectionname>` (see "Historical OCR assessment")
- Website: every workflow here is reached as the child of an operation:
  `EnsureCollectionDatabase` and `DropCollectionDatabase` under the collection-lifecycle
  kinds, `PurgeDataset` under `purge_dataset` and `delete_dataset`, `ChangeOcrLanguages`
  under `change_ocr_languages`, `RerunOcr` under `rerun_ocr`, and `RunProcessingUpdate`
  under `update_dataset` and `update_collection`. The admin pages no longer start
  `change_ocr_languages` and `rerun_ocr`. The kinds stay for history, and `rerun_ocr` also for the CLI. Each run therefore carries the operation's timestamped id,
  which is what makes a second click run again: a reused id makes it a no-op, and two
  language changes are two different runs with two different before/after states.

## Historical OCR assessment

`main.py assess-ocr-recovery` counts the work that the recovery of historical OCR output
needs in one collection. It reads rows and object metadata, and changes nothing.
[ocr_assessment.py](ocr_assessment.py) reads the evidence of each live image, PDF and
Office preview. [tasks/ocr_recovery.py](../ocr_recovery.py) classifies it. The OCR
processing update uses the same classifier, so the two counts agree.

```
python main.py assess-ocr-recovery <collectionname> [--dataset <collection_dataset>]...
    [--after <hash>] [--page-size 100] [--max-files N] [--contract upgrade|current]
    [--capabilities models.json] [--check-objects N] [--read-raster N] [--samples 5]
    [--output report.json]
```

- The command reads files in pages of `--page-size` hashes for each dataset. `--max-files`
  stops the run, and the report gives `next_after` for each dataset. Give that hash to
  `--after` to continue.
- `--contract upgrade` accepts an applied automatic plan only when its pass for a page is
  the pass that the planner chooses now. Use it before a stage version change.
  `--contract current` accepts an applied plan whose policy and capability identity are
  current.
- Without `--capabilities`, the command reads the installed models from the health answers
  of the OCR services. For an engine that does not answer, it reads the newest stored
  observation, as the planner does. `capability_states` in the report gives the state of
  each engine. It sends no OCR or detection request.
- `--check-objects` reads the metadata of at most N artifacts that the decisions use.
  `--read-raster` reads the page texts of at most N saved raster PDFs in a temporary folder.
  An unread raster PDF is unresolved evidence, not new OCR.
- The report gives files, eligible pages and bytes for each primary action. Primary actions
  do not overlap. `overlapping` counts work that a page can have together with its action,
  for example text publication and PDF reconstruction. `unknown` counts files without a
  physical page list. `retired_compatible` counts pages whose matching historical result a
  later publication already replaced. Recovery policy 1 does not adopt those results.
- The command creates no schema, row, object, operation or capability cache entry.
  Detection that is missing, earlier or failed stays `require_detection`.

## Run OCR

New plan workflows recover stored text once before they read file descriptors in pages of 100.
They run at most three pages concurrently, with a separate temporary directory for each page.
This bound includes both PDF engines, image stages, and error recording in the workflow command budget.
PDF cursor children read stored part metadata and keep repeated part activity events out of the plan history.
Completion failures include at most five remaining file, stage, engine, and language identities.
Earlier workflow branches retain the complete descriptor activity and its original result schema.

`RerunOcr` makes no OCR request for a target that is already done. [tasks/ocr_targets.py](../ocr_targets.py)
defines the targets and the done rule. A run has these steps.

1. It runs the unfinished plans and the blobs without a plan through `ExecutePlans`, with
   every stage. A file in such a plan gets its OCR there.
2. `record_ocr_run_targets` writes each open target to `ocr_run_targets` under the
   operation id. From this point the operation's progress counts these rows.
3. `list_ocr_run_plans` reads the plans with an open target, in pages of 1,000. The run
   continues as new after each full page.
4. One `OcrRunPlan` child runs for each plan, at most 16 at a time. It downloads only the
   files with an open target and runs the preview, image OCR and PDF stages on them. Then
   it runs P4, P5 and P6 for the files whose new OCR text needs indexing, and settles the
   targets.
5. After the last page, the run refreshes the entity terms and compacts the shards.
6. `verify_ocr_run_completion` fails the run with `OcrRunIncomplete` while a target stays
   open. The error names at most five open targets.

New OCR text adds index targets during the run, so the progress total can increase. A
second press records the targets again and finds only the open ones. A cancelled run
leaves its stored results, and the next run continues from them. An OCR error newer than
the language setting settles its target. "Retry" on the processing page repeats those
files. A setting version copied from the earlier whole-second
column has no finer order. An error in the same second as such a setting counts as current.

An execution that started before the `run-ocr-targets` patch replays the earlier commands,
which reopen the plans and run `ExecutePlans`.

## Processing updates

A processing update brings the stored results of existing data to what the current code,
settings and inputs produce. The admin dataset page and the collection page show the
steps, the counts, and the "Update processing" or "Update collection" button. The steps
are in [updates/registry.py](updates/registry.py), in run order.

| Step | Scope | Selects | Work | Settles when |
|---|---|---|---|---|
| `search_schema` | collection | Search tables that miss a column of the current page schema | `ALTER TABLE ADD COLUMN`. A type difference rebuilds the collection index. | No search table differs from the schema. |
| `unfinished` | dataset | Unfinished plans and live files without a plan | `ExecutePlans` with every stage | No unfinished plan or file without a plan remains. |
| `failed_files` | dataset | Files with a current processing error | The historical error selection, `ExecutePlans` on the failed stages, a scoped `retry` run of `RerunOcr` for the automatic OCR errors, the verification of the published OCR plans of the retried files, then the reconciliation | The reconciliation recorded the outcome of each selected pair. |
| `virus_scan` | dataset | With `clamav_enabled` on: live files of at most 500 MiB without a completed scan, except files whose last attempt is `skipped_size` or `incomplete`. Earlier `failed` and `skipped_disabled` attempts are selected. | `UpdateDatasetVirusScan` runs `scan_update_files` for each plan on the ClamAV queue. Then it reads pages of at most 100 plans with a verdict. `stale_virus_plan_hashes` lists the files of one plan whose search rows hold another `virus_hit` than their verdict. `IndexDatasetPlan` writes those rows again. `retire_cached_searches` then changes the search cache epoch. | No selected file remains, and no search row of an infected file has `virus_hit` 0. |
| `tables` | dataset | Earlier or failed table readings, missing JSON or delimited readings, and published tables without complete matching receipts | `UpdateDatasetTables` resumes parsing, entities, signals, embedding, and both indexes for the published generation | Every selected file has complete matching output receipts. |
| `archive_members` | dataset | Successful split archives without a current complete manifest receipt | Re-extract, scan, reconcile removed descendants, and finish dependent processing | Current manifest receipts are complete. |
| `image_previews` | dataset | Live uncommon images without a published preview, except files with a `preview_undecodable_` skip | Create and read each missing preview without repeating settled OCR | No selected preview remains missing. |
| `ocr` | dataset | Files without OCR text for the effective languages, and text of removed languages | `RerunOcr`, then the purge of dropped variants and orphaned searchable PDFs. A tracked operation publishes the text without NER and embedding, see "Update tracks". | No variant of a removed language remains. |
| `pdf_text` | dataset | Files with a searchable PDF part of text layer version 1 for a current language pass without an open repair mark for that publication, and files with a tombstone of an earlier version of the step without a mark | `scan_pdf_text_layers` gives version 2 to borrowed parts, parts without an object, parts whose stored page texts are all Windows-1252, and parts whose `pdftotext` text has no black square. It gives an open repair mark to a part with a black square (`text_layer_defective`) or without its object (`object_missing`), and to each earlier tombstone. The part stays live. The step starts no OCR run (`pdf-text-repair-marks-v1`). The `ocr` step repairs the marked parts. | Each part of version 1 has an open mark for its publication, and each tombstone of the step has a mark. |
| `entities` | dataset | Earlier provider completion, missing current text coverage, or missing searchable publication | `UpdateDatasetEntities` lists 1,600 files, runs batches of 100 with up to 4 at once (a tracked operation: its recorded NER window), replaces NER attributes, and writes the dataset terms once after the last batch | Current source completion and verified search receipts exist. |
| `text_rows` | dataset | Sources with `segment_version` 0 and more than one row, a PDF source that starts after page 1, or old rows beside rows of the current split | `UpdateDatasetTextRows`, which runs `rewrite_text_rows`, then P4, P5 and P6 on each plan | Every selected source has rows of the current split |
| `page_text` | dataset | Live files with a page whose newest stored text has a NUL byte and that the page text generation of the current source version does not mark `current` or `dropped`. One streaming scan of the text column writes a generation for each source version (the newest text version of the dataset), in inserts of 10,000 keys (`updates/page_text.py`). A key that was `current` at the same text version in the previous generation starts `current`. | `rewrite_page_text_generation` receives the generation id of the snapshot. It builds a new generation when that one is not complete or not of the current source version. For each batch of 500 open keys it reads the newest text version, the liveness and the shard assignment again, replaces each differing search row with its attributes, and reads the row again after the commit. A newer version with a NUL byte is checked at that version. Pages without a shard or without a search row are counted apart. A retry checks only the open keys. When a later build removed the generation during the rewrite, the rewrite deletes the keys of that generation again and fails, and the retry uses the newest complete generation. | The generation is complete and of the current source version, and no page is `selected`, `unassigned` or `unindexed`. The message names the Failed files and Unfinished processing steps for the pages without a search row. An operation that started before the generation scans the dataset in the settlement. |
| `vectors` | dataset | Live files with a page whose vectors of the served model are missing, older than the page text, fewer than its current chunk rows, or of a page that the text no longer has. A page without a chunk worth a vector and with an empty-page receipt of its text version is complete. | `UpdateDatasetVectors`, which runs P5 and P6 vectors on 4 plans at a time (a tracked operation: its recorded window), then verifies the search copy of each plan | The count is zero. |
| `folder_counts` | dataset | Folders without counts, or every folder when the stage version is newer than the applied one | `build_vfs_nodes` | No folder lacks counts. |
| `search_terms` | dataset | The applied term-index version is absent or earlier. Version 3 writes a space for each NUL byte of a term. Version 4 compares each field in its own activity. | `index_entity_terms` publishes the current filter terms. Then `compare_search_terms_field` runs once for each searchable field (`updates/search_terms.py`). It reads the field from `string_term_id_to_text FINAL` in one streaming read and compares batches of 500 ids with the search table. It sends a heartbeat with its count after each batch. A retry compares the field again from its first term. | The settlement reads the field results of the operation and the fingerprint. Each expected term has its current identity and value in the search table. The message gives the absent and the incorrect terms and names the first 5. An operation that started before the field comparison compares the whole dataset in the settlement. |

The first observed stage version remains its baseline.
Historical archive errors on a direct release upgrade require explicit retry.
Successful old split archives use the separate member-reconciliation step.
An archive error clears only after a complete empty extraction or successful member scanning supplies matching operation evidence.

The state is in five global tables of migration `00051`.

- `processing_update_checks` holds the desired fingerprint and the counts of each step.
  The row with an empty `step_id` holds the totals of the scope.
- `processing_update_attempts` holds one row for each operation and step. Its
  `row_version` orders the states, so a late progress write cannot replace a terminal
  state.
- `processing_update_applied` holds the fingerprint of the last output that settled.
- `processing_retry_claims` holds each `(dataset, stage, version)` that a failed files
  step retried.
- `stage_versions` holds the version of each canonical stage, and whether the row is
  the first record of the stage (`baseline`).

The desired fingerprint of a step joins the step version, the versions of its stages,
its target (`target_key`) and the input revision for steps that declare this dependency.
These steps include `unfinished`, `failed_files`, `ocr`, and `ocr_detection`. The input revision is the newest terminal operation of the dataset or its
collection that is not an update. A new ingestion or an interrupted run therefore makes
these steps calculate again without a version change.

The fingerprints of `entities` and `vectors` also join the dependency revision: the newest
terminal `update_dataset` operation of the dataset that selected a step which can write
text (`writes_text` in the registry). The end of such an operation, also after a failure
or a cancellation, makes the two steps calculate again, so text that an OCR or table
update wrote becomes NER and vector work. A NER or vector operation writes no text, so
its end starts no new calculation.

The coordinator `ProcessingUpdates` (id `processing-updates`) compares the fingerprints
every 2 minutes, and at once on a `request_check` signal. A settings save and "Check
again" send the signal. Only a changed fingerprint, or a request, runs the count queries
of a scope. A step with no automatic work records its fingerprint as applied and starts
no operation. When `[processing_updates] automatic` is true, the coordinator starts one
automatic operation for each track of a dataset, collections first, while the cap of the
track has a free slot (see "Update tracks"). A dataset step that writes to the search index
waits until the collection steps are applied. An attempt that failed or was cancelled at a
fingerprint does not start again automatically. The button stays available for a manual run.

## Automatic updates switch

Each collection and each dataset has an automatic updates switch: the setting
`updates.automatic` in `dataset_settings`, `true` or `false`. A row under the collection
name is the collection switch, and a row under a `collection_dataset` is the dataset
switch. A scope without a row is on, so a new collection is on. The effective value of a
collection is `[processing_updates] automatic` and the collection switch. The effective
value of a dataset also needs the dataset switch.

`check_processing_updates` reads every switch row in one query in each pass, through the
short cache of [tasks/dataset_config.py](../dataset_config.py) (`automatic_update_switches`).
It still calculates the counts of a scope that is off, so the admin pages show the waiting
work. It returns no candidate for that scope, and `off_scopes` of the result names the
switch that holds it. A change needs no restart, and the next pass after a change to on
starts the waiting steps. The switch holds only the automatic start of update steps,
including the failed files step. A manual start works, a running operation continues, and
ingestion and uploads do not change. The switch is not part of a fingerprint.

Each change runs as a `set_automatic_updates` operation
([automatic_updates.py](automatic_updates.py)). Its detail holds `scope`, `previous` and
`value`, and `user_id` names the user. It writes the setting row and ends. It is a
setting kind (`SETTING_KINDS` in [database/operations.py](../../database/operations.py)):
it takes no lock, admission starts it at once, no other operation waits for it, and its
end changes no input revision. A request for the stored value starts no operation. The
CLI commands `automatic-updates` and the Automatic updates switches of the collection and
dataset pages start it.

`RunProcessingUpdate` first recalculates the requested steps. It refuses a manual request
whose fingerprint changed (`ProcessingUpdatePreviewStale`), an empty or unknown step list
or inconsistent track metadata (`ProcessingUpdateInvalidRequest`), and a dataset request
whose collection steps are not applied (`ProcessingUpdatePrerequisitePending`). An
automatic request runs against the current fingerprints. It then runs the steps in order. The
applied row gets the fingerprint of the snapshot, so a setting changed during the run
leaves the step waiting. A step that fails is recorded, and the next step runs.

The automatic failed files step retries a stage once for each new stage version. A
stage at its first recorded version (`baseline`) has no automatic retry. A manual retry
also writes the claim. Raise a stage version in [tasks/stage_versions.py](../stage_versions.py) with the
procedure in [.agents/rules/processing-versions.md](../../../../.agents/rules/processing-versions.md).

## Update tracks

Each dataset step belongs to one track. The coordinator starts one `update_dataset`
operation for each track of a dataset with automatic work. Its detail holds `track` and
`profile = tracks-v1`.

| Track | Steps | Cap | Waits for |
|---|---|---|---|
| `ocr` | `ocr_detection`, `ocr`, `pdf_text` | `update_ocr_cap` | Its OCR engines. |
| `ner` | `entities` | `update_ner_cap` | A `ready` NER service before it starts. |
| `vectors` | `vectors` | `update_vectors_cap` | A `ready` embedding service and the probed model before it starts. |
| `main` | every other dataset step | `update_main_cap` | Its stages, which include inline NER and embedding. |

Admission counts a tracked operation against the cap of its track only. The coordinator
starts an operation only while that cap has a free slot. A full OCR track therefore uses no
slot of another track. Each class takes turns by dataset. At most one operation of a
dataset is live at a time. The operation lock and admission keep every two writers of one
dataset apart, because no pair of tracks has a proven separation of its writes. OCR, table
and archive steps rewrite text and full search rows, and NER rewrites those rows too. NER
and the vector index both assign shards. Different datasets run in parallel, two for each
track by default.

A manual request that selects the steps of one track becomes an operation of that track.
A request with steps of more than one track runs as one operation without a track. It runs
every selected step in order and waits for `update_dataset_cap`. Its re-run keeps the same
form. A coordinator run that started before the tracks keeps one automatic operation at a
time until it continues as new. Each worker start sends the coordinator the
`request_check` signal with `upgrade`, and such a run then continues as new on the tracks.

A tracked operation records its windows once (`update_windows`). The OCR window is the
slots of the OCR queue, in files. The NER window is the slots of the NLP queue plus one, in
batches of 100 files. The vector window is the slots of the embedding queue plus one, in
plans. The queues still limit the activities that run.

A tracked OCR operation makes no NER or embedding request. `RerunOcr` skips the unfinished
plans, and the `unfinished` step of the main track runs them. The automatic run lists at
most 32 files and runs their OCR in the recorded window. One regex scan and one
`IndexDatasetPlan` then publish the text of the files whose OCR succeeded.
`verify_automatic_ocr_files` checks text, regex results and search rows. Then it records the
plan as applied. When the publication of a page fails, each file of the page is published
alone. Only a file whose own publication fails gets a file error. The search rows of new OCR
text have no entity values until the NER track runs. The searchable PDF repair of a part
that `pdf_text` marks runs in the `ocr` step and follows the same rule.

NER and embedding activities wait for a service that refuses connections
(`tasks/remote_busy_retry.py`). The wait lasts at most 12 hours and does not use the ordinary
failure limit. A main operation that reaches an inline NER or embedding call during an
outage keeps its main slot while it waits. Other main operations can then queue. After the
12 hours the step fails with `ServiceOutage`, and the existing failure handling records it.

## One run per dataset

The operations lock refuses a dispatch while a non-terminal `operations` row holds the same
kind and target. That row is also what the admin form polls, so what stops the second admin
is exactly what the first one can see. A stale row is *not* treated as free: a run that has
stopped reporting may still have activities in flight, and two workflows reopening the same
plans would purge each other's variants. Cancelling is what releases the lock early.

## The ETA estimate, in words

`CollectEtaSamples` is a singleton workflow (id `collect-eta-samples`, started at worker
bootstrap with `USE_EXISTING`). Each pass writes one row per (collection, dataset, stage)
into the global `processing_eta_samples` table (migration `00013`); the website only ever
*reads* that table. The expensive `uniqExact` scans never run in a request path.

- Each stage measures its rate across the latest 100 distinct completion timestamps.
  Each timestamp includes all its distinct watermarks.
  Large completion batches therefore retain earlier timestamps in the rate sample.
  One timestamp alone gives no estimate because it has no measurable time span.
- Each stage's rate is measured in every unit the schema offers: items/s (blobs, plans,
  segments, documents) and bytes/s (`blobs.blob_size_bytes`,
  `processing_plans.plan_size_bytes`, `nlp_processed.text_bytes`,
  `text_content.text_bytes`). P6 has no byte
  watermark, so documents/s is its only measure; P0 is not sampled at all (no timestamps,
  no knowable denominator. The live count stays on the stage bar).
- The remaining-time projections from the two units are combined by taking the **more
  pessimistic** (larger) one. A defensible simple rule: the units disagree most when item
  sizes are uneven, and an optimistic ETA hurts an admin more than a pessimistic one.
- Retries re-emit watermarks for work already counted, so every count is `uniqExact`
  over distinct watermark keys, never a row count. Recursion (archives fanning out into
  more blobs) raises the denominator mid-run, so `total` is re-read on every sample and
  never cached.
- Throttle: every pass is timed, the workflow keeps the last 10 pass durations, and waits
  at least **20 x mean(last 10)** before the next pass (floor 300 s). These queries scan
  the whole collection database; on a large collection one pass is seconds, and a naive
  poll would put the pipeline's own storage under load to report on the pipeline.
  `continue_as_new` resets `passes` to 0 before carrying state into the next run, so the
  sleep remains reachable after the history bound.
- A collection whose every stage is complete is skipped entirely, no queries, no sample
  rows. It is re-validated once every 5 minutes so a rescan of a "finished" collection
  gets fresh estimates again.
- NLP byte totals come from `text_content.text_bytes` (and `nlp_processed.text_bytes` for
  the done side), never from `length(text)`. `text_bytes` is written at insert.
- `processing_eta_samples` retains rows for 3 days (`TTL sampled_at + INTERVAL 3 DAY`).
  The table is append-shaped (`ORDER BY` ends in `sampled_at`) so the admin processing
  page can still plot the newest 100 samples per stage.

The estimate is a best-effort hint, not a scheduling promise, and the UI labels it as
one. The chart on the processing page plots estimated deadline against sample time: a
converging estimate reads as a flattening line, a sawtooth means it is wandering.

## Retry semantics and the mutation caveat

The selector stores class events and a `selection_complete` marker before it changes state.
The marker stores the filtered count. A retry uses the complete snapshot.
The selector clears NLP and regex state and reopens selected plans.

Reconciliation requires a matching document outcome and an `ok` or `skipped` task run to count recovery.
It deletes older Error rows for every selected pair and every pair with a current Error.
Supported unresolved pairs count as still failing. Unsupported task names count separately.
ClickHouse mutations use `mutations_sync = 2`.

## Plan completion can include document errors.

`processing_plan_finished` records that a plan's stages ran, not that every document
survived them. The admin processing page therefore counts failed documents per stage
([api/admin/processing.rs::stage_for_task](../../../../website/backend/src/api/admin/processing.rs)) and a stage with any failures never renders
as complete, otherwise 4 792 documents can lose their entities to an NER outage while
every bar reads done.

## Technical Details

`ensure_collection_database` is idempotent - `clickhouse-migrations` keeps a `schema_versions`
table inside each database, so collections created at different times converge to the same
schema on the next run. `drop_collection_database` issues `DROP DATABASE IF EXISTS` and is
irreversible; `admin_delete_collection` gates it on the collection having no datasets and on
a typed confirmation in the UI.

## Navigation

- [Go Back](../Readme.md)

The ETA collector skips collections without active operations.
It counts the NER stage as complete when NER is disabled.
Text byte totals use each segment's latest version.

## Automatic OCR processing updates

The OCR update uses detected pages and installed model capabilities.
A legacy operation completes unfinished plans before it selects automatic replacements.
A tracked operation leaves them to the `unfinished` step.
It processes at most 32 file descriptors in one workflow iteration.
Each activity uses a private download directory.
Stored page plans and request results remain outside workflow history.
New ingestion verifies its operation-scoped prepared receipts after dependent indexing.
A retry of that check skips the files whose prepared plan is already applied, so a plan of 1,000 files can use more than one attempt.
The historical update verifies the exact returned plan identities after strict dependent stages.
Both paths require durable output before they record applied state.
Retired manual-setting workflows remain available only for recorded legacy histories.

### Selection generations

The selector of the `ocr` step counts the `pending` rows of a selection generation (`select_generation`).
The generation of the current target and input revision is built when none is `complete`.
The build writes the generation as `building`, writes one row for each `(hash, source_kind)` with all its reasons, then marks it `complete`.
A reader never reads a `building` generation. A crash leaves `building`, and the next count builds a new one.
The step version is 5. The coordinator counts with the generation, so a step with zero work is recorded as applied only when the generation has no `pending` row.

The base reasons:

| Reason | Selects |
|---|---|
| `no_accepted_plan` | A live OCR source without an applied plan of an accepted policy (`ACCEPTED_POLICY_VERSIONS`, 2 and 3) and an accepted capability digest. |
| `duplicate_labels` | More than one OCR text label of one engine and source kind in `text_content`. |
| `duplicate_results` | More than one live `pdf_ocr_results` row of one engine and source kind. |
| `duplicate_parts` | More than one live `pdf_ocr_parts` set (languages and segmentation) of one engine and source kind. |
| `decision_changed` | A policy 3 plan whose `decision_identity` differs from the current decision, or a policy 2 plan whose published passes differ from the passes of the current decision. |
| `repair` | An open repair mark (`ocr_repair_marks`), or an `OcrRecoveryUnresolved` error of `run_automatic_ocr_files` newer than the newest applied plan of the file. |

Text storage omits empty and short bodies, so a result row can have no text label. The three counts are made apart, so a file with three result rows and two labels is selected.
One hash with live OCR output under two source kinds in one dataset stops the build before it writes a generation row, because the result key and the listing cursor hold no source kind. The step then counts nothing, is not recorded as applied, and the panel shows the message with the hash.
The source kind of a row is `image` for an image, `preview` for a PDF preview, and `original` otherwise.
The accepted capability digests are the current digest and the digests of the earlier `ocr_plan` versions in `COMPATIBLE_PLAN_VERSIONS` (1 and 2).
`ocr_plan` version 2 adds the reconciliation record, and version 3 adds the document decision.

The target key of the step holds `input`: the newest detection row time of the dataset and the revision of the newest repair mark whose newest row is `open`. It also holds `stale_limits` when a `rejected_too_large` disposition holds a limit that its OCR service no longer reports. A merge of the mark table does not change it. A resolution of the newest open mark lowers it and starts one more count, which selects no repaired mark.
A new detection, an upload with OCR content or a new repair mark changes the fingerprint, and the step counts again.
The generation key joins `input` with the input revision of the dataset.
The check detail holds `generation_id`. A snapshot with a `generation_id` makes the step start a scoped `base` run over that generation, behind `workflow.patched("ocr-selection-generation-v1")`.
A row leaves `pending` only by a verified outcome: `applied`, `reused` or `terminal`. A deleted file becomes `dropped` at execution.
A source with a valid `base` disposition (`automatic_ocr_dispositions`, see the Readme of [P3_parse_files](../P3_parse_files/Readme.md)) gets the row `terminal` when the generation is built, so the run does not select it again until its publication epoch, the target, or the size limit of a `rejected_too_large` disposition changes.

The settlement first marks `applied` the pending rows whose plan, claimed by a run of the generation, is applied. A crash between the apply command and the row update leaves such a row.
The step settles when the generation has no `pending` row, no live file has more than one text label, result row or part set of one engine and source kind, and no selected file keeps an open repair mark written before the generation.
A mark written while the step runs changes the input revision, so the coordinator counts the next `ocr` run.
A file with a `terminal` row keeps its earlier entries and does not block the settlement.
The message reports the pending files and, apart from them, the pending files with a `P4_ScanRegexEntities` error, the files with more than one entry, the files with a searchable PDF that still needs a repair, the files with a terminal error that keep their entries, the files with a terminal error, and the applied files that keep earlier text on a page that cannot be read again. The terminal errors and the retained exceptions are separate counts.

### Object check

Each pass of a tracked coordinator first runs `check_ocr_objects` ([updates/object_check.py](updates/object_check.py)) at the start of `check_processing_updates`, so a new mark is counted in the same pass.
It takes the dataset whose newest check is the oldest, among the datasets with live part objects and automatic updates on.
It sends a `HEAD` for at most `OBJECT_CHECK_BATCH` (2,000) object keys of live parts with OCR pages after the cursor of the dataset, in key order.
An absent object gets an open `object_missing` mark for each live part row that names it. Another store error stops the check before any write, so the cursor stays and nothing is marked. The pass logs the error and continues, and the next pass tries again.
`ocr_object_checks` records each checked range. A range shorter than the batch ends the cycle, and the next check starts again from the first key.
The capability digest uses the model lists of the engines, so an engine outage does not change the target.
While a configured engine has no stored observation and does not answer, the step selects nothing.
Its check detail names the engine in `waits_for`, the coordinator does not record the step as applied, and the update panel shows the wait.
`run_automatic_ocr_files` waits for an engine outage with `with_remote_outage_retry`, so an outage does not fail the step.

### Scoped runs

A `RerunOcr` input with `selection = {generation_id, mode, origin_mode}` is a scoped run, behind `workflow.patched("automatic-ocr-scoped-v1")`.
`mode` is `base`, `repair`, `retry` or `advanced`. A `retry` holds the mode and the target of the failed attempt in `origin_mode`.
A scoped run does not run `_phase_one`, so it runs no unfinished plan and no `remove_pdf_members`.
`list_automatic_ocr_files` reads the `pending` rows of that generation in `automatic_ocr_selection` after the cursor `(after, after_kind)`.
It raises when the generation in `automatic_ocr_selection_generations` is not `complete`.
The listing, execution and verification activities receive the selection, and each `continue_as_new` keeps it with the cursor.
`run_automatic_ocr_files` with `contract = 2` returns `{hash: {source_kind: {outcome, digest, epoch}}}`, and `outcome` is `published`, `reused`, `terminal` or `superseded`. An advanced source whose base changed during the run (`AdvancedBaseChanged`) returns `superseded`, and its selection row becomes `superseded`.
Without `contract = 2` it returns `{hash: plan digest}`.
Only `published` sources go to publication and verification.
Behind `workflow.patched("automatic-ocr-terminal-errors-v1")` a scoped run sends `terminal = True`. A source with a terminal cause then returns `terminal` with its disposition and file error, and the run continues. A file with any other failure gets a file error, and the run fails after its last page, so nothing settles. A cancellation stops the run.

### Advanced OCR step

The `advanced_ocr` step ([advanced_ocr.py](advanced_ocr.py)) runs when the collection switch `features.advanced_ocr` is on and `OCR_EASYOCR_URL` is set.
Its target holds the gate (`tasks/advanced_ocr.gate_identity`), the loadable EasyOCR codes (`languages_available`) and the dependency revision: the newest `dataset_revision` of `automatic_ocr_base_publications` of the dataset. A new base publication, a later ingestion included, makes the step count again. While EasyOCR has no observation and does not answer, the target names it in `waits_for`.
The count builds an `advanced` selection generation, which reuses the tables of the `ocr` step:

1. It writes the base publication records of the applied base plans without a record of their plan (`initialize_records`). Each plan is verified first with `verify_current_publication`, and the records go through the `record_base_publications` command in batches of at most 50 plans and 20,000 pages. A command holds the content digest of each record, and the coordinator reads the page digests from the stored output. One count writes at most 500 records (`INIT_LIMIT`). The written records raise the dependency revision, so the next coordinator pass counts again and continues. No OCR request runs. A plan that does not verify gets no record and no row.
2. For each live OCR source with an accepted applied plan and a current record, it computes the pass (`advanced_ocr.advanced_pass`) and, for a pass with a loadable code, the gate-eligible pages with the SQL form of the gate (`gate_pages`), in batches of 500 sources.
3. A source whose desired coverage differs from the coverage of its applied plan gets a `pending` row with the reason `advanced_missing`, `advanced_stale` or `advanced_extra`, and `pages:<count>`. A source with a valid `advanced` disposition gets `terminal`. A source whose language has no loadable code gets the state `incompatible` with `language:<code>`. When that source has stored EasyOCR output, it gets a `pending` row with `advanced_extra` instead, and the run removes the output.

The step detail holds `pages`, the pages of the pending rows, and the update panel shows them. Behind `workflow.patched("advanced-ocr-step-v1")` the step starts a scoped `RerunOcr` with `{mode: advanced}` over the generation. The step is a text writer, so the entity and vector tracks count the new text.
Settlement: the generation has no `pending` row. The message counts the pending files and pages, the incompatible files by language, the terminal files and the superseded files.
An advanced failure writes an `advanced` disposition or a file error. It does not change the base plan or the base disposition.

### Retry of automatic OCR errors

Behind `workflow.patched("failed-files-automatic-ocr-v1")` the `failed_files` step retries the errors of the stage `ocr_plan` in a scoped run.
`select_historical_errors` with `scoped_ocr` reopens no plan and clears no NLP or regex state for a file whose only selected errors are automatic OCR errors.
`select_automatic_ocr_retry` writes a `retry` generation with one row for each live OCR source of those files, and the step starts `RerunOcr` with `{mode: retry, origin_mode: base}`.
The retry examines the pages with a `render_failed` or `rejected` detection row again and keeps the other rows. It requests a staged image skip of the plan again.
A `retry` disposition does not replace the `base` disposition. Only a verified publication of the file ends it.
The reconciliation counts the automatic OCR errors of a file with an `applied` or `reused` retry row as recovered.
`verify_automatic_ocr_files` sets the selection row to `applied` after the apply command, so a row stays `pending` until a verified outcome.
A source whose applied publication matches its current inputs gets the outcome `reused`, and `run_automatic_ocr_files` sets its row to `reused`. The conditions are in the Readme of [P3_parse_files](../P3_parse_files/Readme.md).
A run without a selection calls no patch for it and keeps its earlier commands.
A change of another stage version in the capability digest selects every applied file again.
Execution then reconciles each file and requests OCR only for pages without a current compatible result.
The raised `ocr_plan` version also retries files with an `ocr_plan` error once through the failed files step.

### Publication after a pattern scan retry

A file whose OCR text is above the request limit of the pattern scanner keeps its `published` plan, its `pending` selection row and its `P4_ScanRegexEntities` error.
Behind `workflow.patched("failed-files-ocr-publication-v1")`, after `ExecutePlans` of a `failed_files` step, `verify_retried_automatic_ocr` reads the files of the `selected` error events of the operation.
For each file whose newest plan is `published`, it runs `verify_automatic_ocr_files` with the owner operation and the claim of the plan, in the separated form (patterns and indexing).
The verification applies the plan and sets the selection row of the claim to `applied`. A file that fails it keeps its plan and is counted in `ocr_unverified` of the step result.
The strict publication of an operation without tracks also asks the pattern scan for size failures (`ocr-regex-size-failures-v1`), and does not index or verify those files.

## Independent entity updates

The named-entity update follows table, archive, and OCR text-producing updates.
Existing recorded snapshots retain their stored step order during replay.
Provider enablement, model identity, and coverage contract form the desired target.
Entity stage version 2 selects earlier successful output without manual invalidation.
Failed indexing remains selected after successful inference.

Compatible table receipts preserve unchanged text, regex, signal, and embedding output during this independent NER correction.
The compatibility rule changes only the earlier NER coverage version.
An earlier table reader remains selected for its table rewrite.

Automatic OCR of a legacy operation schedules each file independently within a four-file window.
A tracked operation publishes a page of files at once, see "Update tracks".
Each activity retains its retry policy and pinned publication plan.
Valid files complete their dependent stages before the operation reports failed files.
Unsupported or failed files remain selectable and retain per-document errors.
The workflow records accumulated failures across bounded pages and continues after worker replacement.
