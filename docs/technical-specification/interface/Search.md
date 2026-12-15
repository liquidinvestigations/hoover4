# `UI-SearchPage`: search

`/search/:query/:page/:selected/:viewer_state`

Searching a set of collections and reading a result without leaving the page. The whole
query (words, filters, sort, which page of results, which result is open and how its
viewer is arranged) lives in the URL, so any state a user reaches is a link they can send.

Three regions: a top bar carrying the query and the filter and sort controls, a left panel
carrying the result list and its pagination, and a right pane previewing the selected
result.

## Controls

The date filter shows a range error when its start date follows its end date.
Folder search retains its query during return navigation within the mounted application.
The remembered query is specific to the dataset, container, and folder path.

| id | control | does | constraint |
|---|---|---|---|
| `.query` | query input, submit icon, clear button | sets or clears the words to match | empty is legal and returns the whole collection selection |
| `.folder.query` | folder search input, submit icon, clear button | searches the names in the selected folder and its descendants with the search syntax. A malformed query shows an error. | It retains its value during mounted return navigation. It shows only the answer to the newest input in the current folder. |
| `.folder.open_search` | Open in Search link | opens the folder constraint in Search | it opens a new tab and preserves the folder page |
| `.collections` | collection selector | which collections and datasets are searched | an empty selection searches nothing and says so, rather than searching everything |
| `.facet.<name>` | facet chips, collections, file types, file location, entities, email attachments, language, text source, red flags, antivirus | narrow by an indexed value; each carries a live count | a chip commits on click; counts are the count *within the rest of the query*, not the corpus |
| `.chips` | filter chips, hidden-chip count, clear all | show the applied filters after Sort, remove one or all of them, and open the filter popup at a category | The controls and chips share one row. Clear all precedes the chips in visual and keyboard order. A count opens the first hidden category. Resizing preserves filters. |
| `.range.dates` | date filter, before, after, between, no confirmed date | require a recorded document date inside the inclusive range | a document with no confirmed date matches only through "no confirmed date": it can never fall inside a range |
| `.range.file_size_bytes` | file size filter | narrow by size | Unknown size is excluded from every range. Reopening the filter restores its applied bounds, including after reload. |
| `.filters_modal` | "All filters", clear all, cancel, close, show results | edits every filter at once in a draft, and show results applies the draft once | each opening copies the toolbar query into a new draft; cancel, close and the backdrop discard it; the chips, the results and the URL do not change while it is open; the button names how many results the current draft would show; from an edit until the count of that draft arrives, the button shows "Show results" with a spinner, and after a failed count it shows "Show results" alone; the button stays active in every state |
| `.sort` | sort menu (Relevance, Date, File size, Name) plus a direction toggle | the order of the result list | Relevance sorts descending for empty and non-empty queries. Its direction control is disabled. Date, File size, and Name support both directions. |
| `.search_button` | Search button | commits the pending query, filters and sort into the applied query and runs the search | disabled while the pending query matches the applied one; the magnifier icon beside the query input runs the same action |
| `.pager` | previous/next page | walks the result list | 20 results a page, and the pager stops at 1000 documents however large the match is; the page says so beside the count instead of pretending the rest are reachable |
| `.result_step` | previous/next result | moves the selection within the list, crossing a page boundary when it runs out | next selects the first result when none is selected; controls are disabled at the ends |
| `.result_card` | a result | selects it into the preview pane | selection is part of the URL, so the browser's back button steps through selections |
| `.card_actions` | per-result actions, open the document page, open its folder | leave the search for another page | opens in the same tab: an action that silently opens a background tab reads as an action that did nothing |
| `.card_actions.download` | `Download Document` in the more-actions menu of a result | downloads the original file | for a file with an `infected` antivirus verdict, the item is crossed out and does nothing, and its tooltip names the signature |
| `.facet.antivirus` | Antivirus filter category, checkbox `Only files in which the antivirus scan found a virus` | narrows to documents whose `virus_hit` is 1 | a document without a completed scan has `virus_hit` 0 |
| `.tree` | folder tree | narrows to a path within a collection | Each endpoint request is uncached. Navigation or remount revalidates browser entries older than five seconds while retaining current rows. A shared keyed visible-row sequence keeps common folder rows mounted when the elision resume parent changes. Each visible row is a keyed element sibling. |
| `.tree.subtree_stats` | stored size and file count on each file location row | show how much is below a collection, dataset, folder or container | The size is centred and the count is right-aligned. A value that is not known leaves its cell empty. The storage sidebar does not show them. |
| `.preview` | preview pane, source selector, in-document search, page navigation | reads the selected document without leaving the page | the pane's arrangement is part of the URL. A source change retains the find query and invalidates prior PDF controller work. |
| `.preview.divider` | results and preview divider | it changes the preview width and retains the selected width after reload | the preview leaves at least 400px for results and stays within the page at 720p |

## States

| state | when | what the page shows |
|---|---|---|
| counting | a query is running and no count has arrived | the previous results stay, the count reads as counting |
| results | the query matched | the list, the total, and the cap notice when the total is over 1000 |
| empty query result | Words are present and no document matches under the filters. | The page shows No results and offers checked similar words. |
| empty filter result | No words are present and no document matches. | The page shows No results and offers Clear filters. |
| page after the last result | Documents match, but the requested page is empty. | The page offers Go to page 1. |
| inverted range | a range whose lower bound is above its upper | the control refuses inline; a range that gets past the control must not quietly match everything |
| failed | a server call failed | the failure is surfaced on the page, not swallowed into an empty result list |

Empty states require successful results and a successful count for the current query.
Clear filters removes facet and range filters and opens page 1.
Go to page 1 changes only the result page.
Both actions preserve collection selection, sort, the selected document, and viewer state.

## Constraints

- **Every state is a URL.** A query is a bookmarkable encoded blob; fields added to it later
  decode from an older link by taking their default, so an old bookmark keeps working rather
  than shifting every value after the missing one.
- **Sort keys and filter fields are a closed set**, not free text: both end up in a database
  order clause and in a merge across shards that has to implement the same order.
- **The count is the whole match; the pager is not.** These are deliberately different
  numbers, and the page states the difference where a user meets it.

## Owned by

[website/frontend/src/pages/search_page.rs](../../../website/frontend/src/pages/search_page.rs),
[website/frontend/src/components/search_components/](../../../website/frontend/src/components/search_components),
[website/common/src/search_query.rs](../../../website/common/src/search_query.rs) (the query, sort and range types, shared with the
backend). The fan-out, the match builder and the caching boundary are
[../../architecture/Search_Architecture.md](../../architecture/Search_Architecture.md).

Language values use interface catalogs and accept canonical codes or translated names in facet search.
Detected OCR language values follow the same rule. Detected OCR script values show the script name.
Text source values show the source labels of the document viewer and omit the filename row.
A text source filter matches a document through its text from a selected source.
The Red flags child of Entities shows category titles from the scanner catalog.
Counts retain the other active filters.
In the filters modal, each count applies every other draft filter and excludes its own selection.
A list keeps its previous values while its counts reload.
A selected value with no matching document stays in its list with count 0, so it can be removed.
The result count, the Show results button, the facet counts, the file size counts and the date bar titles group digits by the interface language.
For example, English shows 593,000 and German shows 593.000.

The backend refuses pages beyond the first 1,000 results.
The page count uses ceiling division.
Grouped snippets prefer parsed body text, other text, raw text, then the filename.
A result card shows at most three complete lines of text, with an ellipsis when text is omitted, and does not scroll.
A result card has a pointer cursor and a light blue background under the mouse, unless it is selected.
A search card uses 13px snippet text with a 19px line height and a 112px card height.
Two 13px lines under the card controls show the file size and the date that the active sort reads. Newest first shows the latest confirmed date, and every other order the earliest. An unknown value keeps an empty line, so the card stays 112px high.
The search field width is 375px when space permits.
A filename-only match shares those lines between its notice and the matching path.
Folder disclosure appears only when a node has child folders or containers.
The folder icon remains the same after expansion.
The folder page opens Search in a new tab and retains the folder view.

## Apply filters before requesting results.

The filter modal holds draft selections until the person applies them.
Cancelling the modal preserves the applied query.
[The filter modal](../../../website/frontend/src/components/search_components/filter_modal.rs) and [search page](../../../website/frontend/src/pages/search_page.rs) own this behavior.

```mermaid
flowchart TD
    accTitle: Draft filters and search results
    accDescr: The person applies or cancels draft filters. An applied query requests results and shows complete, empty, or failed results.
    A[Applied query] --> D[Edit draft filters]
    D -->|Cancel| A
    D -->|Apply| L[Request results]
    L --> R[Complete results]
    L --> E[No matching documents]
    L --> F[Request error and retry]
```

## Facet term descriptors

Facet responses retain canonical filter values and add optional term descriptors.
A descriptor identifies its kind and canonical code for interface translation.
Language, datatype, text-source, and size-range descriptors preserve the existing request identities.
Legacy display text remains available.
Term search groups dataset copies by field and term identifier before applying the result limit.
Dataset copies cannot consume the limit for distinct terms.
Unknown language codes remain searchable through their stored canonical text.

The OCR category contains the detected-language and detected-script lists.
Filter labels retain their canonical values when the interface language changes.
Unknown language and datatype codes remain visible as canonical identifiers.

The OCR category also offers **Has published OCR text**, above the two detection lists.
It selects `has_ocr_output = 2`. Unknown and absent publication values do not match.
Detection and processing failures remain independent of published presence.
