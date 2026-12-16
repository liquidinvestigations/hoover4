# P6 - Index Data

This stage indexes parsed text and metadata into Manticore to enable search and entity retrieval. It is P6, not P4 or P5: entity extraction (P4) and chunk embedding (P5) both run before it.

Text tables use `manticore`. Vector tables use `manticore-vectors` with `1bit` quantization.
The vector writer refuses a batch above its memory budget. The text writer remains independent.
`main.py reindex-collection <collection> --vectors-only` rebuilds vector tables from ClickHouse.

An operation-owned writer records document outcomes only for hashes it returns as committed.
Text and vector writers keep separate outcomes for each shard chunk.
P4 and P5 wait for storage before the shard planner reads their rows.
The planner groups text segment versions before it counts rows and bytes.

## Key Responsibilities

- Load plan item hashes and fetch text content for indexing.
- Read the `entity_hit` rows written by the P4 entity-extraction stage and map entity values to string-term ids (cache hits. P4 already populated the `ner` term dictionary; ids are content-derived via `hash_string_to_uint63`).
- Resolve each document's metadata. File types, MIME types, extensions, folder closure, dates, sizes, email addresses, and write it onto every one of the document's rows.

## Entry Points

- Workflows: `IndexDatasetPlan`, `RefreshDocumentLocations` in [workflows.py](workflows.py)
- Activities: `index_text_pages`, `index_text_pages_with_versions`, `index_text_pages_with_receipts`, `index_vectors`, `build_vfs_nodes`, `index_vfs_structure`, `index_entity_terms`, `build_email_graph`, `compact_collection_shards`, `refresh_stale_document_locations` in [activities.py](activities.py)
- Helpers: [email_graph.py](email_graph.py) (the pure edge rules), `document_metadata` (the per-document read half of the writer), [location_refresh.py](location_refresh.py) (stale folder-closure selection), [string_term_encodings.py](string_term_encodings.py); `fetch_plan_hashes` and `clean_text` are shared and live in [tasks/plan_utils.py](../plan_utils.py)

`build_vfs_nodes` runs once per `ExecutePlans` batch before the per-plan children;
afterwards it runs again, followed by `resolve_canonical_file_type`'s dataset-wide sweep
when plans ran, `refresh_stale_document_locations`, `index_vfs_structure` and
`index_entity_terms`. When the batch ran plans, `build_email_graph` runs after them,
once, on `processing-email-graph-queue`. A batch that ran no plan, for example a rescan of
known bytes, skips the graph, because the graph reads the whole collection and nothing it
reads has changed. `IndexDatasetPlan` itself writes shards only.
Its finalizer has six attempts, with delays from 30 seconds up to 10 minutes.
`build_vfs_nodes` also writes `subtree_file_count` and `subtree_size_bytes` on every
row. `compute_subtree_stats` in [vfs_nodes.py](vfs_nodes.py) defines them, including the cycle rule
that the website's read-time fallback repeats. The `FillVfsSubtreeStats` singleton in
[tasks/P_admin/workflows.py](../P_admin/workflows.py) reruns `build_vfs_nodes` for one idle dataset at a time whose
root row still reads -1, which is the state of a dataset built before the columns existed.
`RefreshDocumentLocations` rebuilds the tree and rewrites page-row folder attributes
for a dataset whose indexed locations lag `vfs_files`. It does not extract, OCR, or
embed, and it is not started at deployment. It reads indexed `file_paths` from the
`filename_index` row by `extracted_by`. A bound `page_id = -1` does not match the
unsigned value Manticore stores for that sentinel.

## Technical Details

A shard is ONE Manticore table, `<shard>_pages`, and the document's metadata is denormalized onto each of its rows. That is why `index_text_pages` writes both the text rows and the synthetic `filename_index` row: the result list reads the metadata off whichever row of a `GROUP BY file_hash` Manticore returns, so a row written with different values than its siblings is a document with a non-deterministic date and size. See [`../../database/Readme.md`](../../database/Readme.md) for why the alternative (a per-document table joined at query time) is both slower and wrong.

Rows are inserted grouped by `(collection_dataset, file_hash, page_id)`. The columnar engine picks a storage scheme per block, so a block whose rows all belong to one document stores one repeated value per metadata column; that ordering is the difference between paying ~15% for the duplication and paying several times over.

Every writer here binds corpus text with `database.manticore.bind_manticore_sql` or sends it with `manticore_execute`. The page writer sends already bound bytes with `cmd_query`. A MySQL cursor can change corpus text that contains `delimiter` followed by a quote. See [`../../database/Readme.md`](../../database/Readme.md).

The page writer reads and writes one text batch at a time. It keeps no cleaned page text from a prior batch. It places the filename row before the first page of each document and writes filename-only documents last. It binds each row, then sends at most 128 rows or 4 MiB per transaction. A larger row uses its own transaction up to the 127 MiB encoded-row limit. It fails explicitly above that limit. The encoded text rule runs before statement sizing. Each transaction has one `BEGIN`, one multirow `REPLACE`, and one `COMMIT`. A failed statement gets `ROLLBACK` where possible. Retries use the same row IDs. `index_state` records a hash only after its text writer returns after every commit. Entity MVAs (`ner_per/org/loc/misc`) come from `entity_hit` per segment. If a segment has no `nlp_processed` watermark, the stage logs a WARNING and indexes it with empty entity MVAs. A missing entity list does not block search. Deterministic hashes give string term IDs for reuse.

Each text segment needs a signal scan of its current text version before indexing.
`IndexDatasetPlan` without `fail_on_errors` sets `skip_unscanned` on the text writer. The writer then leaves out each file with a segment without such a scan.
The file gets no rows, no receipts and no `index_state` entry, and one `P6_IndexTextPages` file error. The failed files step clears its pattern state, so the retry scans the text, then indexes it.
The other files of the chunk are indexed. A strict caller and a writer without `skip_unscanned` fail the whole chunk.

After all replacements commit, the writer scans indexed IDs for its assigned files.
It removes IDs absent from current text and filename rows. The scan uses bounded pages.
A cleanup failure fails the writer, so `index_state` does not mark the file complete.
Rows for other files and sources remain in place.

## The regex entity columns

`regex_entity_hit` feeds six value MVAs (`re_email`, `re_phone`, `re_bank_account`,
`re_company_id`, `re_money`, `re_crypto_wallet`) plus `mentioned_dates` and its
`mentioned_date_min`/`_max` pair, all per segment like the `ner_*` columns. Only the
newest rule set's row is indexed (`argMax(..., rule_set_version)`), because two rule
sets' rows coexist by design and indexing both would put a value the current rules no
longer accept into the facet beside one they do.

Two of those columns are not what they look like:

- **`re_money` holds magnitude buckets, not amounts.** 2 419 distinct amounts across
  twenty-five documents is not a facet; ten buckets per currency is. The raw amounts stay
  in `regex_entity_hit`, which is what lets a viewer show a bucket card containing its own
  amounts. The ladder is in [tasks/regex_entities.py](../regex_entities.py) with a test enumerating its
  boundaries, because changing it means a rescan.
- **`mentioned_dates` is filtered with `ANY(...) BETWEEN lo AND hi`, never with the
  interval-overlap test `dates` uses.** A document that mentions 1936 and 2020 occupies
  neither 2005 nor anything between them, while a file created in 1990 and modified in
  2020 genuinely occupies that whole span. `mentioned_date_min`/`_max` exist only to
  measure a histogram's domain and to carry the unknown sentinel; using them to filter is
  the single most likely way to get this wrong.

Days rather than instants: second precision gave 1 049 distinct values in 3 000 segments,
which corpus-wide is millions, and distinct *days* are bounded by the corpus's span.
Signed epoch seconds, because Manticore's own `timestamp` is 32-bit unsigned and cannot
hold 1936 at all.

## `<collection>_entities`, and why a facet search box needs it

Nothing in Manticore filters a facet by its bucket's name. The MVAs hold term ids and the
text lives only in ClickHouse `string_term_id_to_text`, so there is not even a string for
a facet query to match. A typed needle has to be resolved to term ids first, and
`index_entity_terms` builds the table that does it.

The writer includes document language, OCR language, OCR script, and red-flag terms.
The `search_terms` processing update rewrites existing dataset terms when its stage version changes.
Settlement verifies stored term identities and values in batches of 500.

Without it a "Search X" box narrows the buckets already on screen, which on a corpus with
tens of thousands of distinct values answers "nothing matches" for values that are
present.

One row per `(collection_dataset, term_field, term_id)`, for every searchable facet field, `filetype` is
excluded, having few enough buckets to fit on screen. The row carries `term_text` (the
infix-indexed full-text field a needle matches and `HIGHLIGHT()` reads), `term_display`
(the same string as an attribute, because a text field cannot be selected back exactly)
and `term_id` (the number a facet filter is written in). `term_id` is a column of its own
rather than being recovered from the row id, which hashes the dataset, field, and term id
and cannot be inverted; without it the search box would have nothing to hand the facet
query. Deterministic row ids so a REPLACE upserts in place, no dataset-wide DELETE first
(the box would answer nothing for the length of the rewrite), and a reconciliation sweep
afterwards that removes rows whose term is gone. The sweep pages with an explicit `LIMIT` and `max_matches`: a bare `SELECT`
returns Manticore's implicit twenty rows and would leave every removed term searchable
for ever.

Dataset-scoped row identities preserve shared terms when another dataset is purged.
The reader groups identical field and term identities before applying its result limit.
The processing update replaces legacy rows with current dataset-scoped rows and removes their obsolete identities.

`index_vfs_structure` copies ClickHouse `vfs_nodes` into `<coll>_vfs` with one multi-row
`REPLACE INTO … VALUES (…),(…),…` per 512-node chunk. Deterministic ids make REPLACE
idempotent, so there is no dataset-wide DELETE first. A reconciliation pass deletes a
Manticore row when its key is absent from the current ClickHouse tree. It also deletes a
row whose id differs from its key's deterministic id. During an ingest the `_vfs` row
count never falls to zero because of this activity.

That pass reads the indexed ids a keyset page at a time, with an explicit `LIMIT` and a
matching `OPTION max_matches`. A Manticore `SELECT` with no limit clause returns twenty
rows and any result set is capped at `max_matches` (default 1000), so an unbounded scan
would compare twenty arbitrary nodes against the tree and leave every other removed node
in the index.

`compact_collection_shards` submits a merge when `killed_rate` exceeds 20% or `disk_chunks` exceeds 12.
It skips tables with an active merge. The collection ledger selects closed shards between plan batches.
The final batch and collection reindex include open shards. Failed plans do not suppress submission.

`build_email_graph` materialises the email connection graph into `email_identity`,
`email_edges` and `email_clusters`. It is the one activity here that is COLLECTION-scoped
rather than dataset-scoped, because its most common edge is `identity` (the same message
present in two custodians' mailboxes), and an edge builder that could only see one dataset
would never find one. The identity rows for the dataset that finished are refreshed
first, then the whole collection's edges and clusters are rebuilt and swept. It runs once
at the end of each `ExecutePlans` batch that ran plans, so a large dataset or a dataset with
nested archives builds the graph more than once, and edges appear during the ingest. Its
queue, `processing-email-graph-queue`, has one process with one slot for the whole
deployment. The sweep deletes the collection's rows that are older than the run's own
start, so two runs on one collection at once can delete the rows that the other run wrote.

Three of the four edge kinds come from an exact key (the message id, an RFC threading
header, `vfs_files.container_hash`) and record `confidence = 1.0`. The fourth is inferred
from an equal normalised subject plus a participant overlap and records `0.5`, because the
corpora this runs against carry `In-Reply-To` on well under 1% of their messages and a
graph built on threading headers alone would be empty. The inference is guarded three ways
 (a subject-length floor, a cap on how many messages may share one normalised subject, and
a time window), and every guard is a module constant in [email_graph.py](email_graph.py) with the number it
was chosen against. `build_email_graph` logs the edge count per kind and what each guard
dropped in one line, so a threshold change is visible in the worker log rather than in a
graph nobody can read.

`email_clusters` holds a row only for a message that has at least one edge, and the size it
records is the TRUE size of the component, never the reader's render budget.

## Usage

- Triggered by P2 after the P4 entity-extraction stage completes.
- Indexing activities run on `processing-indexing-queue`, served by `indexing_workers`
  processes (4 by default) of one slot each.
- `build_email_graph` runs on `processing-email-graph-queue`, one process of one slot.

## Navigation

- [Go Back](../Readme.md)
- [P4 - Extract Entities](../P4_extract_entities/Readme.md)

## The canonical file type

`resolve_canonical_file_type` runs twice: inside `ExecuteSinglePlan`, scoped to that
plan's hashes, and once dataset-wide after all the per-plan children.

The per-plan call is the one that has to exist. `file_types` is written by P3, **inside**
those children, so a dataset-wide pass before them reads an empty table on a first ingest
and writes nothing at all, and a document with no canonical row produces no
`document_metadata` row either, losing its file type, its MIME and its extensions
together. That is what an empty File types facet looks like from the outside. The
dataset-wide sweep still has to happen, because a document's evidence can arrive in a
different plan from its detections, and because the empty-archive demotion needs a
container's real member count.

It reads every detector's `file_types` row and every parser's output, and writes one row
per document to `file_type_canonical`: the winning MIME, the winning coarse type, the
rule that chose it, and every detection that lost.

The rank table is in [canonical_file_type.py](canonical_file_type.py). The rule that matters is the first one: a
document is a docx because the docx parser read text out of it, not because a lookup
table says `.docx` is not a zip. An archive that produced no members at all is demoted
there too. An empty tar is text, and an email whose attachment extraction failed is an
email.

`document_metadata` reads this table rather than unioning `file_types`, which is what
makes the file-type facet single-valued per document. Nothing is lost: the losing
detections stay in `file_types` and on `file_type_canonical.losers`, both of which the
raw metadata tab shows.

When a document has no canonical row at all, `document_metadata` falls back to the union
of its detections and logs a WARNING naming the hashes. The union is the pre-canonical
behaviour and puts a document under every type a detector claimed, which is worse than one
definitive answer and far better than a document with no type, no MIME and no extensions.
A fallback nobody can see is a bug that hides, which is why it is loud.

## OCR index receipts

`index_text_pages_with_receipts` captures the exact stored versions of the text rows it indexes.
It includes native PDF text, image OCR text, and PDF OCR text.
It completes every page write, obsolete-page cleanup, and cluster cleanup before inserting receipts.
It stores receipts durably in batches of at most 512 rows, then returns committed document hashes.
A failed receipt insert fails the activity. A retry repeats safe writes and receipt inserts.
A worker stop between receipt batches fails the activity without returning partial success.

The planner records text index state after the writer returns.
"Run OCR" requires index state and an exact receipt for each current selected text segment.
Text written after the writer read remains pending until its version reaches the index.
Existing index state cannot settle a target with missing or older receipts.
Vector success cannot acknowledge failed text writes.

The `index-durable-text-receipts` patch selects the new activity.
New workflows schedule at most eight shard chunks per window, with at most 100 documents per chunk.
They send at most 100 document entries per planner acknowledgement, without page receipts.
This bounds concurrent commands when each document has a different shard assignment.
Legacy histories retain `index_text_pages`, `index_text_pages_with_versions`, and their recorded result schemas.
The older `index-ocr-text-versions` branch still sends receipts to `record_indexed`.

The ForPlan parameters of P4, P5 and P6 accept optional `item_hashes`.
"Run OCR" supplies files that need index work. An empty list reads all plan items.

## Indexed text and compaction

The page writer limits encoded blocks only in Manticore text. ClickHouse retains the source text.
Consecutive alphabet lines of at least 60 characters retain their first 65 characters as one line.
Other runs above 200 characters retain their first 65 characters and a space.
The alphabet contains ASCII letters, digits, plus, slash, and equals signs.
The rule preserves the next line and leaves filename rows unchanged.
Hash and wallet lists can lose values after the first value.

Each plan batch submits eligible closed-shard merges. The final batch also submits eligible open-shard merges.
Collection reindex submits merges after its final plan page, including when a plan failed.
Submission does not wait for completion. Submitted merges continue after operation cancellation.
A table has completed compaction when its status reports no active merge and one disk chunk.

## Language and red flags

Each indexed row receives the distinct language codes of its document's text sources, except und.
The language attribute uses the shared term dictionary.

The page writer reads signal hits from the newest completed scan.
It verifies the cleaned text digest and stored text version before scoring.
Missing or stale scans fail indexing and require another signal scan.
The scoring configuration is tasks/signal_calibration.json.
It contains all category points, thresholds, concept limits, and noisy term overrides.
A missing configuration stops worker startup.

The rule uses 400-word windows with 200-word steps.
Each concept scores once at its greatest eligible points.
Quoted and boilerplate hits score zero.
Negated hits score half their tier points.
Noisy terms score as L.
L points contribute at most two.
The default rule needs eight points from at least two concepts.
Adjacent qualifying windows form one cluster.
Clusters retain exact excerpts, relative hit ranges, source digests, and the calibration hash.

The writer stores clusters durably before it writes each search batch.
After every assigned file finishes, it removes clusters from earlier writes.
A failed attempt leaves index_state incomplete, and a retry replaces its clusters.
Only categories with qualifying clusters enter the page red_flags attribute.
Filename rows have no red flags.
A calibration change requires reindexing and does not require another scan.

Each VFS node stores the count of its immediate child folders and containers.
The structure writer copies this count into the search index.
The folder tree uses it to control disclosure.

## The antivirus attribute

Each page row has the integer attribute `virus_hit`. It is 1 when the effective antivirus
verdict of the file is `infected` (see the antivirus stage in
[P3](../P3_parse_files/Readme.md)), and 0 otherwise. The page writer reads the verdicts
with `effective_verdicts`. A shard table created before the column existed gets it from
the `search_schema` update step. Until then, the writer leaves the value out, because
`table_has_column` reports the column as absent. Manticore refuses an `UPDATE` of a
columnar attribute, so the `virus_scan` update step writes the rows of a file again with
`IndexDatasetPlan` when its `virus_hit` differs from its verdict.

## Empty dataset search tables

The structure and entity-term writers create their typed collection tables before writing.
An empty dataset can therefore finish without running the shard planner.
Table creation preserves existing tables and does not repair a table with an incorrect schema.
