# Search architecture

How a query becomes an answer: what is queried, how the pieces are merged, what is exact and
what is approximate, and how the filters, the sort, the folder tree and the cache behave.

Session handling, database routing and the full-text argument builder are
[Website backend](Website_Backend.md).

## Contents

- [Search fan-out](#search-fan-out)
- [Dates are historical dates only](#dates-are-historical-dates-only)
- [The date histogram](#the-date-histogram)
- [Sorting](#sorting)
- [Only the first 1 000 results are reachable](#only-the-first-1-000-results-are-reachable)
- [Filename search](#filename-search)
- [The folder tree](#the-folder-tree)
- [Cache invalidation](#cache-invalidation)

## Search fan-out

The text Manticore daemon holds no global search tables. Each collection's search data lives in a
dynamic number of shard tables, `<collectionname>_<n>_pages` (capped by the indexing
planner at 4 GB of text or 2.5 M rows, whichever binds first). Distributed tables are
deliberately not used: Manticore 14.1.0 cannot run this site's stored-field/FACET query
shape over them. Measured, not assumed, and it fails by returning NULL stored fields
rather than by erroring.

The vectors daemon holds `<collectionname>_<n>_vectors` tables. Website search reads text
tables only, so an unavailable vectors daemon does not stop full-text search.

Each shard page row carries its document metadata.
Search and facets query those denormalized rows without joining a separate metadata table.
Measured query duration depends on the corpus, shard count, filters, and request concurrency.

Every search (result list, hit count, string facets, MVA facets, the date histogram) is
therefore built once **per shard** ([website/backend/src/api/search/search_sql.rs](../../website/backend/src/api/search/search_sql.rs)) and fanned out
through a PROCESS-WIDE gate of `MAX_PARALLEL_INDEX_QUERIES = 8` concurrent Manticore
queries ([website/backend/src/api/search/fanout.rs](../../website/backend/src/api/search/fanout.rs), override with
`HOOVER4_SEARCH_MAX_PARALLELISM`, clamped to 1..=64; ini key `search_max_parallelism`).
Process-wide rather than per request because the Entities tab opens four fan-outs at once,
and a per-call limit multiplies by four against a daemon that has a dozen worker threads.
Size it to the daemon, not to the shard count.

Selecting datasets in the `collection_dataset` facet prunes whole collections from the
fan-out.

**A search is complete or it fails.** No response leaves out a shard. A shard call that
fails gets three attempts, with waits of 250 ms and 1 s, and each retry runs only the shard
that failed. The shards that answered are not queried again. A shard that still fails after
its third attempt fails the whole request. The same rule covers the shard ledger read and
the dataset lookup. A dataset that is not in the registry is skipped, because that is a
complete answer. The result list then shows that the search did not complete, with a
Retry button. A failed hit count also hides the result list and offers Retry.
Each facet pane shows its own Retry button.

Two failures are not retried. Every query carries `max_query_time` and
`agent_query_timeout` of 30 s (`HOOVER4_SEARCH_TIMEOUT_SECONDS`, ini key
`search_timeout_seconds`), and the HTTP client applies the same budget plus five seconds
of grace. Manticore's own limit is best-effort and covers neither a connect nor a read
stall. A shard that hits either limit fails the whole request at once and is never written
to the search cache. Another attempt would cost a second whole budget on a Manticore that
was already too slow. A statement that Manticore refuses also fails at once, because it
fails the same way on every attempt.

The agent routes of the website have one deadline for the whole request, calculated from
the same value `S`. `search/results`, `search/facet_values` and `search/histogram` get
`max(30, 4 × (S + 5))` seconds, 140 s at the default, because one request can read
several shards and query forms one after another. Every other agent route gets
`max(30, S + 5)` seconds. An expired deadline answers 504 `timed_out` and names the limit.
The collection server reads each route 10 s longer than its deadline, and one `tool_call`
attempt of the worker lasts `max(300, 30 + the search route read + 30)` seconds
([agent_common/search_limits.py](../../main_services/agents/agent_common/agent_common/search_limits.py)).
The website pages have no deadline for a whole request.

What is exact, and what is approximate:

- **Exact:** per-shard results and per-shard counts; pagination stability (hits are
  merged by score with a deterministic `(collection_dataset, file_hash)` tie-break).
- **Approximate:** cross-shard/cross-collection **ranking** (BM25 statistics are
  per-table, so there is no global IDF. That is accepted and deliberately not "fixed" with
  a normalisation hack); cross-shard **facet counts** (each shard only returns its top
  buckets, over-fetched to `21 × n_shards`, capped at 200, before the merge sums
  them); the **total hit count** (a sum of per-shard `count(distinct file_hash)`,
  which is an upper bound because the same file can exist in two collections).

The **Collections facet is intersected with the dataset registry** before it is offered
(`search_facets.rs::reconcile_dataset_facets`): a value that names no readable dataset is
dropped, and a readable dataset the index returned no bucket for is added at zero. The
index is not the authority on which datasets exist (`dataset` is), and Manticore keeps
whatever was written under a name until something deletes it, so an abandoned ingest goes
on producing buckets with real counts. Offering one hands the user a filter whose only
possible outcome is `0 documents found`. The guard is display-only: the orphan rows still
inflate unfiltered hit counts, and `main.py purge-dataset` is what removes them.

The four NER Entities facets (`ner_per`, `ner_org`, `ner_loc`, `ner_misc`) and the
document viewer's entities panel are filtered through [website/common/src/entity_stoplist.rs](../../website/common/src/entity_stoplist.rs),
which
rejects mail header names, encoding fragments and letter-spaced PDF headings. The
pipeline drops the same values before storing them
([main_services/processing/tasks/entity_stoplist.py](../../main_services/processing/tasks/entity_stoplist.py)), so on freshly extracted data this
finds nothing; it exists because a write-time rule governs only rows written after it,
and on a mail corpus the rows written earlier put `Content-Transfer-Encoding` at the top
of the facet. The duplication is deliberate and mirrors `document_sources.rs`: neither
runtime may depend on the other being right. The stop-list is applied to whatever maps to
the `ner` term field and to nothing else: it exists to drop what a *model* mislabels, and
against a checksummed identifier it would only do damage.

**A facet search box asks the corpus, not the buckets on screen.** A pane holds the top
twenty-one buckets of one query, so narrowing those client-side answers "nothing matches"
for a value that is present and merely unpopular. `search_entity_terms`
([website/backend/src/api/search/entity_terms.rs](../../website/backend/src/api/search/entity_terms.rs)) resolves a needle against
`<collectionname>_entities` (the only table carrying both the text and the term id the
search columns are written in), and the ids narrow the facet query through
`search_string_facet`'s `restrict_to_ids`. `Some(vec![])` is a needle that matched
nothing and returns no buckets; `None` is no needle and returns the whole facet, and
collapsing the two answers a failed search with everything. `file_types` keeps
client-side narrowing: a handful of buckets, all visible, and no rows in the term table.

**One pane serves eleven of the Entities rail's twelve children**, so a rail click changes
that pane's `field` prop rather than building a new pane. Props are not reactive: a
`String` prop is read once into the hooks and never again, and a `use_resource` that
closed over it goes on asking about the column the reader left. The field is therefore a
`ReadSignal`, read *inside* the resource, and the search box empties when it changes. The
failure it prevents is a facet full of values answering "nothing matches" for a needle
typed against a different list.

Those queries are uncached, like the folder tree's, because the table changes while
ingestion runs. **Manticore 14.1.0's SQL grammar has no `EXCLUDE FILTERS` clause** in any
position a `FACET` accepts, so a facet drops its own selection by having it removed from
the query before the query is sent. That also removes the `collection_dataset` filter
permission sanitisation injected, which is safe only for as long as permissions are
collection-granular. A permitted collection implies all of its datasets. Dataset-level
permissions would make that line a leak.

The two copies are held together by a digest rather than by discipline. No path is
visible to both test runs (`hoover4-website` mounts only [website/](../../website) and `hoover4-worker`
only `main_services/processing`), so each side hashes its own header names, thresholds and
canonical cases into `STOPLIST_PARITY_DIGEST` and asserts the same literal. A rule changed
on one side alone fails that side's test; updating the digest then fails the other side
until the same change is made there.

Search responses are cached per sub-query in the global `search_manticore_cache`
table; the cache key includes the collection's shard-ledger generation
(`max(updated_at)` of its `manticore_shards` table, cached in-process for 30 s), so a
newly opened shard invalidates that collection's cached searches without touching the
others.

## Dates are historical dates only

There is no upload date and no index date anywhere in the schema, by decision. Every date
the UI shows or filters on came from the document's own metadata, or from an archive that
stored it:

* Tika's `dcterms:created` / `dcterms:modified`, `xmp:CreateDate` / `xmp:ModifyDate`,
  `pdf:docinfo:created` / `pdf:docinfo:modified`, `exif:DateTimeOriginal`;
* an email `Date:` header that actually parsed (`email_headers.date_sent_known = 1`);
* the mtime of an **archive member**, 7z restores the timestamps the archive stored.

Deliberately NOT dates: Tika's `File Modified Date` (the mtime of the worker's temp file,
which would date the whole corpus "today"), and the mtime of a top-level disk file (the
clone or save time of the corpus, recorded in `vfs_files.mtime_source = 'filesystem'` and
never indexed).

A document has a SET of dates, not one, and `document_dates` keeps each with the key it
came from. The viewer's **Dates** section shows all of them with provenance. That is
where a user finds out why a date filter did or did not match.

**`email_headers.date_sent` is a `DateTime` whose fallback is the epoch, and the epoch is
also a real instant**, so nothing but `date_sent_known` separates "sent 1970-01-01" from
"never parsed". Every reader must consult the flag: the email source query emits an empty
string for an unknown date and `DocumentEmailSourceItem::sent_date` rejects the epoch
again on the client, because viewer state restored from a URL carries whatever was written
into it. Printing the sentinel puts a sent date on the preview of a document the Metadata
tab reports as having no confirmed date at all.

**An email's headers and its body are stored independently, and the second is not implied
by the first.** `email_headers` gets a row whenever the file parses at all; `text_content`
gets an `email_parser` row only if the message yielded body text worth storing, and the
text writer drops a page whose stripped text is under two characters. Mail whose whole
`text/plain` part is a single `,` clears the first bar and not the second, exactly like
mail whose only body part is HTML. `DocumentEmailSourceItem` therefore carries
`has_body` alongside the body's page range, and the preview renders the headers with an
explicit "no body text was extracted" line instead of asking for a page that has no row,
which the text endpoint answers, correctly, with a 404 the viewer rendered as *document
not found!* where the body belongs.

**Archive-mtime limitation.** An archive member's mtime is only as good as the archive.
Many archives store the extraction machine's clock rather than the document's, and nothing
in the file distinguishes the two. Those dates are indexed because a wrong-ish date is
more useful than none for narrowing a corpus, and the viewer names the source so the user
can discount it.

A document-date range requires `ANY(dates) BETWEEN lo AND hi`.
Both inclusive bounds apply to one actual date.
A separate `date_min != DATE_UNKNOWN` condition excludes unknown documents from ordinary ranges.
Unknown-only and range-plus-unknown selections retain their scalar sentinel predicate.
Dates outside the range do not establish a matching date between them.

**Three range shapes, one filter.** `RangeFilter`'s bounds are `Option`s and an absent one
compiles to an open end, so a low-pass (`before X`), a high-pass (`after X`) and a
band-pass (`between X and Y`) are the same predicate with different bounds. The Date pane
names all three rather than expecting a user to discover that an empty box means "no
bound". The open low end is `i64::MIN + 1` and not `i64::MIN`, which is what keeps
`DATE_UNKNOWN` documents out of a pure low-pass; `Unknown only` is the separate mode that
asks for them.

## The date histogram

Under the date selector, one bar per computed bin, over **the query without its own date
filter**, a facet that filtered itself would be one solid block inside the cutoffs and
zero outside. The bars the cutoffs cover are drawn in the accent, so the picture is
"what you selected against what is there".

`search_date_histogram` ([website/backend/src/api/search/date_histogram.rs](../../website/backend/src/api/search/date_histogram.rs)) reads the matching rows of each shard once:

1. **Read the rows.** Each shard reads `id`, `file_hash`, `date_min`, `date_max` and `dates`
   of the matching rows in pages of 10,000 rows, ordered by `id`. A later page adds
   `id > last`. The query has `cutoff=0`, so each page reports the exact number of rows that
   remain, and a page must hold the smaller of that number and the page size. The pages
   skip the search cache: a broad request reads a shard in about 0.4 s, and caching its
   pages wrote 16.5 MB to the cache table and made the first request slower.
2. **Fold by document.** Within a shard, each `file_hash` keeps the distinct dates of its
   dated rows and a flag for an undated row (`date_min` is the unknown sentinel). The
   dated rows give the domain: the lowest `date_min` and the highest `date_max`. `date_min`
   is a signed `bigint` rather than a `timestamp` because the timestamp type is 32-bit
   unsigned and cannot hold a 1936 date.
3. **Count in Rust.** `histogram_edges` gives the edges of the global domain. A document
   counts once in each bin that holds one of its dates, which is the actual-date predicate
   of search, and once as undated when it has an undated row. Repeated text pages within a
   shard do not increase a count. A hash in two shards counts once in each, as the result
   list and the total count do.

Under a filter on `collection_dataset`, Manticore 29.9 can return one row twice and leave
rows out. The reader skips the second copy of a row. The rows that the filter leaves out
are absent from every search with that filter.

Bins are computed, not fixed: a per-year bucket is unreadable for a corpus spanning a week
and useless for one spanning four centuries. The width is chosen off a ladder of durations
people name (hour, day, week, month, quarter, year, decade…), stepped up until the total
fits `HISTOGRAM_MAX_BUCKETS`. **The active cutoffs are forced to be bin edges**, so the
three intervals a band-pass creates each get their own run of bins at a comparable width
and no bar is half-selected. `histogram_edges` is a pure function and is where the tests
live.

Clicking a bar means whatever the active mode means, in `Before` it moves the upper
cutoff, in `After` the lower one, otherwise it selects that bin. Each bar's `title` says
which, because the answer is not visible from the bar.

## Sorting

Four keys: `Relevance` (BM25 `weight()`, unavailable without a query string and resolved
to Date server-side if one is asked for anyway), `Date`, `File size`, `Name`.

`Date` sorts on a different column per direction: newest-first on `date_max`, oldest-first
on `date_min`, because a document spanning 1990..2020 belongs at a different place in each.
Undated documents carry `DATE_UNKNOWN` (`i64::MIN`) and sort last descending, first
ascending.

Sorting is cross-shard, so the per-shard `ORDER BY` and the merge comparator must agree
exactly. The sort column is SELECTed for that reason alone. `merge_hits_sorted` is tested
over every key in both directions for page disjointness.

**The Sort control edits the PENDING query, like everything else in the search toolbar.**
It therefore names the order the results on screen are actually in, and draws an
unapplied choice after it as `applied → pending` in the accent colour; `Search` is
the one control that says whether anything is waiting, and it is disabled when nothing
is. Applying the sort on selection instead is not the small change it looks like: the
apply path pushes the whole pending query, so a sort click would commit filter edits the
user had not confirmed.

## Only the first 1 000 results are reachable

`MAX_PAGINATION_DOCUMENT_LIMIT` ([website/common/src/search_const.rs](../../website/common/src/search_const.rs)) caps how deep the pager
and the next/previous-result buttons go. The hit count above them is the whole match, so
a corpus-wide query says "6 379 documents found" over a pager that ends at `1000`, two
numbers on one line that legitimately disagree. The `i` beside the count explains it
whenever the count exceeds the cap (`search_result_list_controls.rs::PaginationCapNotice`).

The cap is a property of the UI, not of the index: search itself will count and rank the
whole match. Deep paging over a merged, cross-shard result set costs a full re-merge per
page, and past a thousand hits refining the query is the answer rather than paging.

## Filename search

One synthetic pages row per document (`extracted_by = 'filename_index'`, `page_id = -1`)
carries its distinct basenames, so a query for a filename finds the document. It is built
from `vfs_files` paths and never from page text.

**It is not a page**, and every query over a pages table must exclude it: `page_id` is
deserialised as `u32` in the document endpoints, so a leak is a failed query rather than an
off-by-one. The `TEXT_ROW` expression is 1 on a text row and 0 on this row.
A query filters on its alias, because Manticore 29.9.0 drops text rows for `extracted_by != 'filename_index'`.
A query that names one `extracted_by` value does not need the filter.
`test_filename_row_excluded.py` reports a reader that has neither.

Folder names are deliberately NOT in that row. They go through the structure index, where a
folder is one row rather than one row per document under it.

## The folder tree

Storage root and collection searches resolve readable datasets for every request.
They use uncached structure reads through the shared bounded fanout.
A failed target fails the whole request.
Each collection returns its first `offset + limit` matches, capped at 2000.
The order uses kind, depth, path, dataset, and numeric index identity.
The merge uses the same case-insensitive string order as Manticore.
Numeric identity distinguishes case-only paths and equal paths in separate containers.
The server merges these prefixes before applying the global offset.
The interface shows 50 matches per page and separates the total from the reachable range.

`<collectionname>_vfs` is one Manticore table per collection (not per shard, not per
dataset) holding one row per VFS node. It powers the storage sidebar, the filter pane's
folder picker, and in-folder search.

A name search goes through the shared match builder in `MatchMode::Names`
([manticore_match.rs](../../website/backend/src/db_utils/manticore_match.rs)). It keeps the
search syntax and gives each bare word of 3 or more characters a `*` on each side, because
the table has `min_infix_len='3'`. A shorter word matches a whole word. `invoice | report`
becomes `*invoice* | *report*`. Only the `name` field is full text, so a name search does not
match the path.

**Three independent caps bound what it renders**, and they are separate because they
answer different questions ([website/frontend/src/components/search_components/vfs_tree.rs](../../website/frontend/src/components/search_components/vfs_tree.rs)):

| cap | bounds | overflow row |
|---|---|---|
| `CHILDREN_PAGE_SIZE` (500) | what is FETCHED per request | `N more…`, fetches the NEXT page and appends |
| `MAX_SIBLINGS_EACH_SIDE` (10) | what is RENDERED either side of the folder you are in | `N more above/below…`, client-side only |
| `MAX_VISIBLE_ANCESTORS` (8) | how many levels of the path to that folder render at all | `N more levels…`, collapses the middle |

The tree asks for folder-like children ONLY (`folders_only`), so `total` counts what it
can draw: a folder holding nothing but files is a leaf rather than a row promising
thousands of children that never appear, and a folder's files can no longer fill the first
page and starve the archives behind them (`ORDER BY kind ASC` puts containers last). The
file-browser content pane asks without the flag, because files belong in the pane. The
server's own `MAX_CHILDREN_PER_PAGE` (2000) is a page-size cap and is deliberately larger
than what the tree asks for: while the two were the same number, a wider request was
clamped back to the page the caller already had.

The last two are measured from the tree's **focus** (the node the URL names), and are
inert in the filter pane, which has no "here". Only one of the first two is ever on screen
at once: while a sibling window is capping, the fetch row is suppressed, because raising
the fetch limit would not reveal anything the window is hiding. `elide_ancestors` and
`window_siblings` are pure functions with unit tests; the fixture that exercises them on
screen is `many-children` (a 42-level chain and a folder of 334 siblings), ingested by
`verify-stack.sh` as `testdata_shapes`.

**The indent counts ladder RUNGS, not tree depth**, and the third cap is what makes that
affordable. A row's rung is its position in the ladder on screen; ancestor elision hides
whole levels without spending rungs, so the deepest folder of a 43-row chain renders on
rung 11 rather than rung 45. Every visible row is therefore indented strictly more than the
row it hangs off, at any depth and at any pane width, which is the thing a tree has to
show. `indent_px` spends 16 px on the first four rungs and 8 px on every rung after them,
bounded by a pixel ceiling and (through a CSS `min()`) by a share of the pane, so
dragging the sidebar narrow tightens the ladder with no re-render. The 8 px step is the
smallest step a reader can see. Past four rungs the row also states its true depth in a badge,
because the ladder does not count it.

**That pane share is scaled by the rung, not applied flat**, which is the difference
between a ladder that tightens and one that stops. A flat `min(Npx, 40%)` resolves to one
number for every rung above the percentage, so at the narrowest pane the drag offers, four
to five consecutive levels render at pixel-identical indent, which is the flat cap the
ladder replaced, reached from the other direction. `indent_style` emits
`min(Npx, calc(40% * f))` where `f` is the rung's share of the pixel ceiling, so the
narrow-pane branch is a proportional copy of the wide-pane one: bounded by the same share
of the pane, and still stepping at every rung.

**Refocusing collapses the subtree below the new focus** (`expansion_after_refocus`).
Elision only shortens the ladder ABOVE the focus, so an expanded chain left hanging below
it keeps taking a rung each until the pixel ceiling absorbs them: navigating up from a
44-deep folder to a 26-deep one otherwise leaves twenty-one nested levels rendered as
twenty-one siblings. The path to the focus stays open, including the levels elision hides,
and branches elsewhere in the tree keep whatever the user opened by hand.

**The storage sidebar is resizable and remembers its width**
([website/frontend/src/components/resizable_sidebar.rs](../../website/frontend/src/components/resizable_sidebar.rs)). The unit is CSS pixels. A percentage or `vw` would
re-scale the pane on every window change, and the width a folder name needs is a number of
pixels, not a share of a screen. Those are LAYOUT pixels, before the app's scale, so the
drag divides the cursor's travel by the scale it measures off `#x-nav-container`; the
scale is a media-query ladder and cannot be a constant on the Rust side. A remembered
width is clamped to 240–720 px on the way in and on the way out, anything that is not a
plain positive integer falls back to the default, and `max-width: 50%` backstops both. The
720 px ceiling is 37 % of the design width, so no window size can put the pane off screen.

**The double-click that resets it is recognised from the two `mousedown`s**, because no
`click` or `dblclick` ever reaches the handle: the first press mounts the full-screen
overlay that catches the drag, the release lands on that overlay, and the overlay unmounts
in the same handler, so the browser has no live common ancestor for the two and drops the
whole activation sequence. `is_double_press` pairs two presses within 400 ms and 4 px of
each other, which is the only path that writes the default width back to storage.

Breadcrumbs resolve through `vfs_tree_path_to`, which walks `parent_key` and therefore
crosses container boundaries. `PathDescriptor` carries one `container_hash`, while parent links retain the complete container hierarchy. A container has no
`/` node: what is inside it hangs off the container FILE, so expanding `report.zip` shows
its contents and the trail reads `dataset › folder › report.zip › member`. The content
pane still addresses that level as the descriptor `container_hash + "/"`. A descriptor
and a tree node are different things. Past
`MAX_CRUMBS_SHOWN` (3) the leading crumbs collapse into a `…` chip whose popup lists them.

Every tree endpoint reads through `manticore_search_sql_uncached`. The file and byte counts
of the file location picker and the folder listing come from ClickHouse `vfs_nodes`, also
without a cache ([api/vfs/stats.rs](../../website/backend/src/api/vfs/stats.rs)).
The mounted dataset tree retains child pages and resolved paths for five seconds.
Navigation or remount refreshes expired entries while existing rows remain visible.
Successful path results retain their original fetch time, and failed requests remain errors.
The file browser shares the resolved path between its sidebar and breadcrumbs, so one navigation requests the ancestor chain once.

Filtering on a folder finds everything below it **including through containers**, and a
content-addressed container that sits at two paths contributes both ancestries. The
`zip-in-multiple-locations` fixture, which `verify-stack.sh` asserts on. `vfs_nodes.parent_key`
is single-valued and is only for breadcrumbs; membership always uses the full closure.

## Cache invalidation

Every search response is cached under a salt made of the collection's shard-ledger
generation AND `server_settings.cache_epoch`. The generation covers data changes; the epoch
is the manual control for SEMANTICS changes, where every cached response is a correct answer
to a question the code no longer asks. Bump it (any new value) after changing a query
shape.

## Encoded content and wildcard limits

The Manticore page writer limits encoded blocks and long alphabet runs. ClickHouse retains the complete source text.
Search snippets and in-document search use the indexed text and can show shortened blocks.
A viewer without search hits reads the ClickHouse text.
Agent document pages read ClickHouse text. Passage search reads indexed text.
A citation that crosses a shortened block can fail quote verification.
The agent page offsets can differ after a shortened block or repeated spaces.

Page queries use one configured wildcard expansion limit for results, counts, facets, and document search.
The limit can omit documents that contain only less frequent matching terms. The engine reports no truncation.
An infix query with fewer than three characters receives an explanation.

Grouped results use the greatest matching page score for relevance order.
The selected snippet can come from another matching page with a preferred parsed source.
The shard query and cross-shard merge use the same document score.

## Text settings and spelling suggestions

Page tables set `min_infix_len` to 3. Morphology, sentence indexing, zones, blended characters and CJK tokenization remain unset.
Word forms therefore require explicit alternatives. Sentence and paragraph operators provide no sentence boundary restriction.
Zones cannot match, and CJK text is not indexed. Addresses split into words.
Changing these settings requires rebuilding all affected text indexes from stored page text.
The Rust and Python query builders preserve balanced alternatives inside phrases, proximity and quorum expressions.
They preserve `NOTNEAR` distances and repair stray slash and tilde characters. Address escaping keeps its existing behavior.

Suggestions extract positive alphabetic words with at least three letters. They omit operators, exclusions, digits and wildcard terms.
One `CALL KEYWORDS` request per table maps query positions to folded words and document counts.
Words with at most five documents get one `CALL QSUGGEST` request per table.
Candidate counts come from another `CALL KEYWORDS` request. `QSUGGEST` counts are unreliable and are never used.
Candidates need distance one or two. A rare word needs a candidate with twenty times its count.
The agent permits any positive candidate count. The search page requires ten documents and seven letters for distance two.
The response ranks four candidates per word by distance and checked count.
Each dictionary call to one table has a 5 s limit, including cache access.
A cache write uses the remaining time and cannot discard rows already read.
A table that fails gets three attempts. A retry runs only the table that failed.
A word-count lookup that still fails returns no counts and no candidates, so the agent emits no absence instruction.
A word whose candidate lookup fails gets no candidates. The other words keep theirs.
Dictionary responses use the search cache with the collection shard generation.
Page and agent suggestion lookups have a 30 s deadline.
The page deadline also covers permission resolution and collection selection.
The search page verifies at most six candidate queries concurrently, with unchanged filters, within that deadline.
A candidate whose count fails or passes the 30 s deadline is skipped. The page shows no warning for a skipped candidate.
Suggestions never change the original query automatically.

## Search requests merge collection shards.

Permission checks and query preparation precede shard requests. Results and counts have separate limits.

```mermaid
sequenceDiagram
    accTitle: Search request and shard merge
    accDescr: The backend verifies scope, prepares the query, queries collection shards and merges their results for the browser.
    participant U as Search page
    participant B as Backend
    participant C as Collection registry
    participant M as Manticore shards
    U->>B: Applied query and filters
    B->>C: Verify collection access and resolve shards
    B->>B: Prepare MATCH expression
    B->>M: Bounded shard requests
    M-->>B: Results and counts or errors
    B->>B: Merge and sort results
    B-->>U: Complete results and counts, or a failure
```

[The search API](../../website/backend/src/api/search/) and [query builder](../../website/backend/src/db_utils/manticore_match.rs) own this sequence.
