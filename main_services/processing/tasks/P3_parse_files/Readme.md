# P3 - Parse Files

This stage parses downloaded files by type and writes structured content and metadata to ClickHouse. The group workflow `ProcessItemsBatched` of P2 routes the files of a group to stage activities, and each stage activity calls the per-file function of its stage for each of its files.

## Key Responsibilities

- Detect MIME types with GNU `file`, Magika, filename extensions, and content sniffs.
- Parse archives, emails, PDFs, images, audio, video, and raw text.
- Read tabular documents (CSV/TSV/PSV, XLSX/XLSM/XLTX, XLS/XLSB, ODS, JSON and JSON Lines) into individual
  cells ([parse_table.py](parse_table.py)), alongside the text extraction of the same file.
- Scan each file with ClamAV before the other stages ([scan_virus.py](scan_virus.py)).
- Extract split archives from all their volumes ([split_volumes.py](split_volumes.py)).
- Run OCR for images and extract text for indexing.
- Build searchable PDF parts per engine for selected PDF pages ([parse_ocr_pdf.py](parse_ocr_pdf.py)), through the
  `hoover4-ocr-pdf` service.
- Create temporary directories for extracted content and scan them as containers.

## Entry Points

- Stage activities: one `*_batch` activity for each stage, in the module of its per-file
  function (see "Stage activities" below), and `scan_container_folders` in [member_scan.py](member_scan.py)
- Runner: [batch_runner.py](batch_runner.py), the shared loop of every stage activity
- Routing and error names: the pure functions of [workflows.py](workflows.py)
- Activities: `parse_*` modules (e.g., [parse_pdf.py](parse_pdf.py), [parse_email.py](parse_email.py), [parse_image.py](parse_image.py))
- OCR uses [automatic_ocr.py](automatic_ocr.py) for new work.
  [parse_ocr.py](parse_ocr.py) and [parse_ocr_pdf.py](parse_ocr_pdf.py) retain legacy activity contracts.
- Tables: [parse_table.py](parse_table.py) (cells -> `table_cells` + `table_documents`/`table_sheets`/
  `table_columns`), with the format list in [table_formats.py](table_formats.py), the readers in
  [table_readers.py](table_readers.py) and the delimited-text sniff in [sniff_table.py](sniff_table.py)
- Helpers: [parse_common.py](parse_common.py) for text page/segment writing and error recording

The workflow Error helper requires one source execution id for each result. It builds the
id from the workflow run, call site and source schedule ordinal. Replay uses the same id.
A later source schedule gets another id.
Direct OCR, OCR-PDF, table and Office XML writers identify Errors by workflow run,
activity id, attempt, task name and document hash. Recorder retries keep that identity.

## How text is stored: `page_id` is a page number

`text_content.page_id` is a **1-based page number** for paged formats and a **1-based
~256 KB segment ordinal** for everything else. It is never 0.

A PDF source has one row for each PDF part, so all sources of a PDF share their row boundaries.
`page_id` is the first page of the row, and the next row starts after its last page.
A form feed separates the pages of a row, and a page without text keeps its place.
A part with more than 1 MiB of text splits at a page boundary, and the new row takes that page as its `page_id`.
`pdf_text_rows(...)` builds these rows.

Unpaged text cuts at white space. Each segment repeats about 256 bytes of the segment before it,
so a name on a cut appears whole in one segment. `table_text` keeps its own cut between letters.
`segment_version` records the rule that wrote a row.

NER and embedding read the first 75 MB of each text source (`TEXT_WORK_LIMIT_BYTES`).
The remaining rows stay in `text_content` and in search.

- `insert_text_pages(...)` is the paged path. Callers pass the real page numbers.
  **Call it once per `(file, extracted_by)` with the complete page list**. A successful
  call replaces that source's page identities. It removes prior pages absent from the
  result, including blank pages inside the retained range. Each stored row carries
  `text_bytes` (`len(body.encode("utf-8"))`) so size queries never scan `text`.
- `insert_text_chunks(...)` is the unpaged path: it segments a blob at
  `DEFAULT_TEXT_SEGMENT_BYTES` and numbers the segments from 1. Successful empty text
  clears prior segments.
- `split_text_segments(...)` segments without inserting, for callers assembling one page
  sequence from several sources ([parse_email.py](parse_email.py) and its MIME parts).

Most extractors omit text shorter than two characters. Email bodies retain one-character
text. The email parser selects plain text, HTML, RTF, or legacy rich text as its body.
It stores the selected body as `email_parser`. It stores converted alternatives as
`email_html`, `email_rtf`, and `email_richtext`.
Opaque CMS signed messages supply their encapsulated MIME body when OpenSSL can read it.
The parser also reads clear-signed PGP bodies and removes their signature block.
It does not verify signatures or decrypt encrypted messages.
Signed decoding has a 16 MiB input limit, a 10-second process limit, and a four-layer limit.
A successful empty extraction clears old pages for each key.
An extraction failure leaves previously stored text in place. Every reader treats the
body variant as optional. The viewer can still show the headers and other sources.
Replacement inserts wait for ClickHouse visibility before obsolete pages are deleted.
The deletion waits for completion.
All parser inserts wait for storage before dependent stages read their rows.
Email text sources share one previous-page query and one insert.

PDF text comes from a single `pdftotext` call split on the form feed it writes after
every page, so per-page storage costs no extra subprocesses. The label is
`extracted_by = 'pdftotext'` (it was `'qpdf'`, which named the wrong tool).

Binary Word files with a `WordDocument` OLE stream get a `binary_word` text source.
LibreOffice converts at most 32 MiB of input to DOCX in a separate process.
The Office XML reader then reads at most 128 MiB of output and maps declared Symbol font codes.
The conversion has a 45-second limit and stops with its worker.
Tika still runs and keeps the `extractous` source identity.

qpdf exit status 3 returns usable output with warnings. Page-count parsing accepts it and
logs the warning with the file hash. Metadata JSON parsing accepts it. A page-count error
records after one attempt.

Each qpdf call logs the file hash, the input size and the page count before it starts. Each
qpdf process runs under `prlimit --as` with the cap of `HOOVER4_QPDF_MEM_LIMIT_BYTES`
(`[main_services] qpdf_mem_limit`, default 4 GiB, 0 for no cap). A process that reaches
the cap fails its file with the non-retryable error type `QpdfMemoryCap`, because the same
input reaches the cap again.

A page-range copy (part split, chunk split and OCR part assembly) removes unreferenced
resources first under a cap of 512 MiB. The removal copies the shared resource dictionary
once for each Form XObject that uses it. A LibreOffice preview of a presentation with many
transparent shapes can have thousands of such forms. One preview of 35 pages used more than
14 GiB. When the removal reaches its cap, the copy runs again without it. The part then
keeps every shared resource of the source, so it is larger, but its pages are the same.

## Automatic OCR uses detected page coverage

PDF preparation stores native text with its original page numbers.
Poppler cannot open a PDF without a valid cross-reference table, and qpdf rebuilds that table.
When pdftotext does not return each page that qpdf counts, preparation reads the text from a qpdf copy.
The copy is then the source of the page checks and of each stored part, also for a PDF of one part.
When the copy also gives another page count, the file gets a `PdfPageMismatch` error that is not retried.
The existing eligibility rule selects pages with fewer than 20 native characters or sufficient displayed image coverage.
Detection examines every eligible page in batches of 32.
Renderer and service failures remain retryable errors.
Successful negative detection, unknown script, and unsupported coverage have separate states.

[The planner](../automatic_ocr.py) gives every page with text of one PDF the same pass, from a vote of its pages (`document_decision`).
The votes are the detection rows of the eligible pages with text, a resolved script and at least one box. The box count is the weight.
The script with the largest box sum wins. A tie goes to the script of the lowest page.
Among the pages of that script, a language votes only when it maps to that script. Another language counts as `und`.
The first language wins when its share of the voting boxes is at least `VOTE_MIN_SHARE` (0.6) and Tesseract has its model.
Every other document with a resolved script gets the script model, for example `Latin`. No document gets a pass of two languages.
A document without a vote gets the script of `document_script`, which is `Latin` when no page has a script.
An image keeps the decision of its one page.
The planner selects installed Tesseract models first.
It uses supported EasyOCR script groups when Tesseract cannot cover the winning script.
Manual dataset and collection language settings do not control new work.

[Automatic execution](automatic_ocr.py) stores complete page decisions in `automatic_ocr_plans`.
A plan of policy 3 stores the vote as `document_decision`, with its inputs, its result, its pass and `decision_identity`.
The `detector_digest` of a page holds six detection fields without the box count, so the digest of an earlier plan stays comparable.
Execution reads the detection rows of the current eligible pages only. A row of a page that is no longer eligible is ignored.
The plan identity includes source, detector, policy, stage, and capability identities.
The capability identity holds the model list of each engine only.
The list comes from the engine's `/health` answer.
While the engine does not answer, the list comes from the newest stored observation of the same service.
So an engine outage does not change the plan digest or the `ocr` step target.
The plan field `diagnostics` stays outside the digest. It holds the engine availability, `origin`, `first_owner_op`, `selected_at`, and the newest earlier plan row with `previous_plan_digest`, `previous_state` and `selection_reason`.
In a scoped run, `selection_reason` holds the reasons of the selection row, joined by commas.
The claim stores the `diagnostics` of the new selection, also when a candidate of the same digest is stored.
A configured engine without a stored observation that does not answer is `unknown`.
Then no new plan is made.
No recognition request goes to an engine that does not answer.
In both cases execution raises `RemoteOutage`, and the update activity waits for the engine within the outage budget of `with_remote_outage_retry`.

Each healthy answer is stored in `server_settings` under `ocr_capabilities:<engine>:<service digest>`.
The service digest is a digest of the configured URL, so the key and the value hold no URL.
The value holds the models, their digest, the observation time and the service `config_fingerprint`.
An observation with an older time does not replace a newer one.
An unchanged observation is stored again after one hour.
The executor stores each request result in `automatic_ocr_output` before publication.
Retries reuse these results and the operation's first executable plan.
A scoped run (`selection`) binds its claim to `claim_identity`: the operation, the step, the mode, the source kind and the generation.
That identity is the `fingerprint` of its `planned`, `published` and `prepared` receipts, so a base run and an advanced run of one operation each claim their own plan.
A run without a selection reads the first claim of the operation, as before.
With `contract = 2`, `execute_file` returns `{outcome, digest, epoch}` and writes no `prepared` receipt for the outcome `reused`.

### Reuse of the applied publication

A scoped run (`contract = 2`) and the ingestion batch (`automatic_ocr_batch`) first compare the applied publication of a source with its current inputs (`reuse_publication`).
A run without a selection that calls `run_automatic_ocr_files` with the earlier contract does not compare.
A source with a claim of the run continues its claimed plan and does not compare.
The publication is reused only when all of these match:

- The newest plan row of the source is `applied`, with an accepted policy and capability digest, and the current source kind and source revision.
- The mode and the advanced coverage. A base, repair or retry run requires the coverage that the plan has, because its publication keeps the EasyOCR output of Advanced OCR (`wanted_advanced`). An advanced run reuses nothing here and compares its own coverage (`plan_advanced_file`).
- For a plan that names EasyOCR output of Advanced OCR, the publication comparison below covers each component: the base output (for an advanced plan, its base plan) and the EasyOCR output with the outputs of the advanced plan that staged it (`publication_components`).
- The repair state. No repair mark of the file is open, and no `OcrRecoveryUnresolved` error is newer than the applied plan.
- The decision. The current detection rows cover the eligible pages, and a plan with `document_decision` has the current `decision_identity`. A change of the box counts alone changes the identity.
- The passes and page sets. The pairs of the recognition passes and adopted entries of the plan equal the required passes of the current decision, and each pair has exactly the pages with text. A plan without `document_decision`, whose pages hold only adopted entries, gives its engines through these entries. Retained text is allowed only on pages without text.
- The publication. The newest `published` receipt names the plan, its staged outputs cover the plan, the live OCR labels are labels of the plan with the stored text, the live part and result rows are the rows of the plan, and no other pair has a live result or part. The object of each live part exists with its size. An absent object refuses the reuse, and another store error raises.

The `reuse_ocr_plan` command of the metadata coordinator then compares again only what a competing OCR publication changes: the newest plan row, the open marks and the publication epoch. It does not compare the live output again.
A publication between the comparison and the command changes the epoch, so the command refuses the reuse and the source is planned as before.
A verified reuse returns the outcome `reused` with the publication epoch. It writes no plan, no claim, no staged output and no `prepared` receipt.
The command of a reused base plan writes its base publication record when the newest record differs (see "Advanced OCR" below). Its manifest holds identities and the content digest only, so its size does not depend on the pages or parts of the file. The command reads the page digests from the stored output of the plan, and refuses the reuse when that output gives another content digest.
The ingestion verification therefore does not apply the plan again, and a scoped run sends no `apply_ocr_plan` for it.
In a scoped run the selection row becomes `reused`.
The `origin` of a scoped plan is the selection mode.
The metadata coordinator serializes plan claims, text and PDF publication, metadata cleanup, failure markers, and applied-state writes.
Artifact verification and language inference run before publication enters the coordinator.
Automatic PDF artifact ranges contain at most 32 pages, independently of legacy source ranges.
The builder preserves source content and adds invisible OCR text.
Image PDFs use stored OCR words and require at least five qualifying words.

### Advanced OCR

With the collection switch `features.advanced_ocr` on, each eligible page gets one EasyOCR pass beside its base pass.
The `advanced_ocr` update step selects the files (`P_admin/advanced_ocr.py`), and a scoped run of mode `advanced` executes them.
[advanced_ocr.py](../advanced_ocr.py) holds the shared rules: the page gate in a Python form and an SQL form, the map from an ISO language to a loadable EasyOCR code, and the plan views.

An advanced run plans from the applied plan of the source and runs no detection (`plan_advanced_file`):

1. The base is the applied plan, or for an applied advanced plan its base plan. The newest base publication record must name that base. Otherwise the outcome is `superseded`, and the next count selects the source again.
2. The pass has the language of the base decision (`advanced_ocr.base_language`): the `winner`, the first voting language of a `script_model`, or the language of an image page. The base passes must be Tesseract, and the language needs a code in `languages_available` of the EasyOCR health answer and in the EasyOCR group of its script.
3. The eligible pages are the pages whose Tesseract text passes the gate: `pdf_ocr_parts.page_texts` of the live base parts for a PDF, without the waived pages, and the image text row for an image. A page with retained text is not eligible.
4. When the desired coverage (`advanced_ocr.coverage_identity`: pass, pages, base content digest and gate) equals the coverage of the applied plan, the outcome is `reused` without a request.

An advanced plan is a copy of the base plan with an `advanced` section and `advanced_coverage`. Its pages keep the base passes, so the `ocr` step, the reuse and the admin summaries read it as the base plan.
`advanced_ocr.execution_view` gives the pages that the run recognizes: the EasyOCR pass on the eligible pages and no adopted or retained entry. The expected outputs, the coverage check and the published sources use this view.
The publication writes and indexes only the EasyOCR source, runs the dependent deletes only for it, and keeps the base labels, parts and result rows (`kept_output`). It resolves no repair mark.
Under the metadata coordinator, `require_current_base` refuses the publication with `AdvancedBaseChanged` unless the newest `published` receipt is still the previous publication of the plan and the newest base record names the base content. A failed advanced plan writes the plan of the newest publication again as the newest plan row (`restore_live_plan`), so the base stays current for the other readers.
An advanced plan without pages publishes no source and removes the EasyOCR label and its parts.

A base publication keeps the EasyOCR output that the previous publication named, unless the base pass is EasyOCR itself. It stores that output as `kept_advanced` in its plan, outside the plan digest, so the next base publication keeps it too.
The apply command of a base plan writes its record in `automatic_ocr_base_publications` (`base_publications.py`) with its base content (`advanced_ocr.base_content`), which `publish` stores in the publication metadata. Each record write takes the next `dataset_revision` of the dataset.

## Earlier OCR output is reconciled before new OCR

[Reconciliation](ocr_reconciliation.py) runs after the planner and before the plan is claimed.
It reads the stored OCR output of the file with the reader of `assess-ocr-recovery` and calls [the classifier](../ocr_recovery.py).
The classifier computes the decision of the file once. Its passes are the required passes of every page with text.
A page keeps earlier text only when the engine and the sorted language set of the result equal a required pass.
Adoption never relabels a result. A legacy `eng+deu` result, or a `deu` result for a required `eng` pass, is replaced with new OCR.
The language set of a page is its original set through its adoption ancestry. Recovery policy 1 stored adopted `eng+deu` text as `deu`, and the `adopted` entries of its outputs keep `original_languages`. Such text does not match a `deu` pass and gets new OCR.
The plan records the original engine and language set, the reason, and the candidate content digest.
Each required pass is decided alone. An adopted pass leaves the other required passes of the page in `passes`.
Successful detection without text replaces earlier OCR text with an empty result.
Output that an earlier automatic publication retired is reported and not restored.
Only the pages without an equal earlier result request OCR.

Adopted text is staged in `automatic_ocr_output` with its own request identity.
An image PDF is built again from stored word boxes.
A PDF part is assembled with qpdf from stored OCR pages and source pages, so native text and pages without OCR stay.
When a pass also has new OCR in the same part, the part is assembled from the new artifact and the stored pages.
A stored part that covers the whole part with the same identity and the same OCR pages is referenced without a copy.
A stored part whose OCR pages differ, for example after a page is no longer eligible, is assembled again.
The artifact of a part of an automatic output is the assembled output, else the recognition output, as in publication.
Automatic publication deletes no object, so a referenced object stays.

An accepted page whose searchable page is missing, truncated, of another owner, marked for a repair, waived, or a text layer 1 page with a character outside Windows-1252 gets new OCR for that pass.
The plan diagnostics list such a candidate in `defective` with its reason.

### Earlier text of a page that cannot be read again

A page whose current detection is undecodable (`model = undecodable`), or that does not render for detection, keeps usable earlier text of the same source revision, source kind and physical page.
Detection stores a `render_failed` row (`status = render_failed`, `model = render_failed`, no text) for a page that does not render, and continues with the next page. Execution reads those rows and plans the pages without text. A later run does not render them again. An explicit retry of the failed files step examines them again.
The classifier chooses an exact match of the required pass first, then a candidate whose label is published now, then the candidate rank and identity.
A ready file decision publishes the text in its base pass, also the `Latin` fallback of a document without votes. Only a file decision without a pass keeps the identity of the earlier text.
The plan page holds the entry in `retained`, with the original engine, languages, candidate, page and text digest. A later adoption keeps that origin.
Retained text is not a recognition result, so a later page with current detection never adopts retained text of another identity.
A valid searchable page of the earlier text is kept. Without one, the part keeps the source page and `pdf_ocr_parts.waived_pages` lists the page. An image keeps no searchable PDF.
When the source or the page identity of the earlier text cannot be verified (`retained_text_unverified`), or an unrendered page has no earlier text (`render_failed`), the file fails with `OcrRecoveryUnresolved` and keeps its earlier output.
An undecodable page without earlier text has no text (`detected_undecodable`). When its detection row names a typed cause of the service, it fails with `OcrRecoveryUnresolved` and the reason `rejected_undecodable` or `rejected_too_large`.
`UNRESOLVED_REASONS` lists every reason that raises it. The details of the error are the reason, the page, the plan digest and the size limit of the detection row.
A saved raster PDF that the store does not have gives `raster_missing`, and one that `qpdf` or `pdftotext` cannot read gives `raster_unreadable`. Every other store error raises, so an outage of the object store does not end the file.

### Terminal errors

A scoped run that asks for terminal outcomes (`AutomaticOcrScope.terminal`) returns the outcome `terminal` for a cause that belongs to the file.
The terminal causes are the reasons of `OcrRecoveryUnresolved`, `PdfPageMismatch`, and a typed file cause of an OCR service. Another attempt with the same inputs gives the same result.
The OCR services answer a failure with `{stage, upstream_status, cause, page}` (see the Readmes of [ocr_tesseract](../../../ocr_tesseract/Readme.md) and [ocr_pdf](../../../ocr_pdf/Readme.md)). `image_output` and `pdf_output` raise a typed answer as the `ApplicationError` `OcrServiceRejected` (`ocr_client.service_error`). Its detail holds the stage, the status, the upstream status, the cause, the physical page, the limit and the plan digest.
Only two service causes are terminal: `undecodable_image` gives `rejected_undecodable`, and `image_too_large` with the limit of the service gives `rejected_too_large`.
Every other failure raises: every other service cause (a missing model, a refused key, a Reader that cannot be built, an operating system error, a renderer signal, a 413 of the searchable PDF service, a 504), an untyped answer of an earlier service, a timeout, a connection error, an object store error, `RemoteOutage`, a cancellation, and a failure of publication, indexing or verification.
A terminal error keeps the earlier publication, so an image with earlier text keeps that text.
The searchable PDF service reports the engine and the languages that ran for each page. `pdf_output` refuses an answer that differs from the pass.
A terminal outcome writes an `automatic_ocr_dispositions` row, a `processing_errors` row of `run_automatic_ocr_files` with the error text, and the selection row `terminal`.
The disposition holds the mode, the target of the generation, the source revision, the plan digest of the attempt, the cause, the stage, the page and the attempt count.
It also holds the publication epoch of the newest applied plan of the file when the attempt started. The disposition is valid only while that epoch is unchanged.
A `rejected_too_large` disposition holds the limit of the service as `engine/name=value` in `size_limit`. It is valid only while the service reports that limit in `/health` (`limits`). A service that does not answer keeps it valid.
A changed limit adds `stale_limits` to the input revision of the `ocr` step, so the next count selects the file again, and detection examines the refused page again.
So a later failure of an older attempt is never valid, and a verified publication of the file ends the validity. A publication that is not verified does not change it.
A `retry` run writes a `retry` disposition, which does not replace the disposition of the original mode.
A stored part whose page arrays are unequal, repeat a page, or leave the part range or the source is rejected with that reason.
Preview output written before the current preview is not bound to it (`source_unverified`), and a part of a plan with another source revision is `source_changed`.

### Repair of searchable parts

Open repair marks ([ocr_repair_marks.py](../ocr_repair_marks.py)) name the exact publications of parts that need new OCR.
The assessment reader gives each artifact of a marked object its reason, so recovery does not adopt it.
A plan of a file with open marks holds `repair`: the marks and the epoch of the failed publication. A retry of one repair keeps the plan identity, and a later failure of the same part gets a new one.
Before a retry reuses staged output, execution checks each staged object. An absent or marked object is staged again.
After the live parts are verified and the other labels retired, publication sets `repaired` on a mark whose part has a new live row with the current layer, and `retired` on a mark whose part has no live row.
A retry that finds the text current writes the part rows again when they differ from the plan.
Missing or failed detection of a page that renders fails the file and keeps earlier output.
Earlier automatic output becomes stale after a source revision change or an output stage version change.
Earlier output outside automatic plans becomes stale when an OCR or image PDF stage version changes.
The plan digest excludes diagnostic lists, so the same decisions give the same plan identity.

Before publication, `verify_coverage` checks that each required page of each pass has exactly one staged result, and that a searchable pass has one artifact for each source part.
The error names the missing, extra and duplicate pages.
Publication writes the current text, each part, the result row, the dependent deletes and the published receipt, in this order.
Then `verify_live_publication` compares the live part and result rows of each pass with the plan: keys, sizes, ranges, OCR pages, waived pages and the text layer version.
Only then `retire_superseded` deletes the rows of the other OCR labels and gives a tombstone to the surplus parts of a kept pass, with another segmentation or part index. It deletes no object.
A publication that ends between these writes leaves new text with old parts under one label. A retry of the same claimed plan writes the same staged output and reaches the same end state.
Publication verifies stored text and artifact sizes before it removes superseded normal variants.
Diagnostic plans and request payloads remain stored.
Entity extraction, signal extraction, embedding, and indexing run before the plan becomes applied.
Settlement verifies the exact plan identity, page coverage, dependent watermarks, vectors, and index receipts.
Published OCR presence has three index values, unknown `0`, absent `1`, and present `2`.
A failed replacement preserves the presence of prior published output.

Legacy workflow branches retain manual settings and their source ranges of at most 100 pages.
They retain their recorded activity contracts for replay.
New workflows create no PDF members.
Run OCR completes unfinished plans and removes earlier PDF member paths before automatic selection.
Selection and indexing require a current live path.
Multipart readers use `pdf_ocr_parts` and assemble downloads without storing a joined object.

## Automatic OCR logs the time of each phase

Each phase of an automatic OCR file writes one line to the worker log ([ocr_phases.py](../ocr_phases.py)):

```
[ocr-phase] op=<id> activity=<id> attempt=<n> file=<hash12> engine=<engine> scope=<file|group> phase=<name> ms=<n> requests=<n> result=<ok|reused|failed>
```

The fixed fields come first, in this order. Optional `key=value` fields follow them.
A failed phase, also a cancelled one, logs its time up to the failure and `error=<exception type>`.
A line from the workflow has `activity=-` and `attempt=0`. The Temporal workflow logger adds the workflow details in brackets after the fields.
A field without a value is `-`. A command time that the worker cannot read is `unavailable`.

| Phase | Scope | Contents | Extra fields |
|---|---|---|---|
| `download` | file or group | The source download of the activity | `files`, `bytes` |
| `prepare` | file | PDF preparation or the image preview | |
| `detection` | file | OCR detection of the eligible pages | |
| `history` | file | The load of stored earlier OCR output | `bytes`, `payloads` |
| `evidence` | file | Raster reads, candidate checks and artifact checks | `candidates`, `artifact_checks` |
| `classify` | file | The reconciliation decision | |
| `split` | file | The automatic source ranges of 32 pages | `parts` |
| `recognize` | file | One request identity of one engine and one part | `part`, `engine_requests`, `reused` |
| `adopt` | file | The staging of adopted earlier results | `adopted`, `reused` |
| `stage_publication` | file | Artifact checks and the publication metadata | `artifact_checks` |
| `reuse` | file | The comparison with the applied publication and the `reuse_ocr_plan` command | `reason` when the result is `refused` |
| `claim_ocr_plan`, `publish_ocr_plan`, `fail_ocr_plan`, `apply_ocr_plan`, `reuse_ocr_plan` | file | The wait for one metadata command | `queue_ms`, `run_ms` |
| `file` | file | The whole file in the OCR activity | `engine_requests`, `reused`, `adopted` |
| `publication`, `publication_fallback` | file or group | Regex scan and indexing of the OCR text, and `verify` in an OCR-track run | `files` |
| `verify` | file or group | The check before the plan becomes applied | `files` |

`requests` counts the calls to the OCR service and the PDF service.
`engine_requests` counts the pages that an engine recognizes, so one PDF service call can make 32.
`reused` counts staged outputs that an earlier attempt stored. Such a request has `result=reused` and `requests=0`.
`adopted` counts staged outputs that the file made from earlier OCR results, without an OCR request.
A `file` line has `result=reused` when the file made no request and used staged or adopted output, or reused the applied publication.
A `reuse` line has `result=reused` or `result=refused`. Its `reason` names the first condition that differs, for example `decision_changed` or `object_missing`.
The `file` line holds the sum of the request counts of its phases.

The `adopt` time contains the `history` and `evidence` lines of its second evidence read.
The `verify` time contains its `apply_ocr_plan` lines.
A command line has three times. `queue_ms` runs from the start of the command workflow to the start of its activity.
`run_ms` is the execution of the activity. `ms` is the full wait of the sender, with its 120-second deadline.
A passed deadline logs `error=TimeoutError` with `queue_ms` and `run_ms`.
Group work logs one line with `scope=group`, `file=-` and the file count in `files`.

## Image previews are a derived object too

The worker builds ImageMagick 7.1.2-34 from a source archive with a pinned checksum.
This release supports ordered path-policy exceptions with separate checks for resolved symbolic-link targets.
The build retains the distribution's resource and coder policy.
Preview tests verify conversion and refusal of external paths, parent traversal, and symbolic links.

[image_preview.py](image_preview.py) writes one JPEG for each image that is not JPEG, PNG, BMP or WebP, and
for the first frame of each video, to the collection bucket under `derived/image-preview/`.
`image_previews` is its only index, and it gets no `blobs` row, for the reason above. The
image keeps its own resolution. An SVG is drawn by `rsvg-convert` to fit 480 by 480 pixels.
A file with both an image and a video route, such as a HEIC image, gets only the image
preview.

The image OCR stages run after the image preview stage and read the preview when its row
exists. A preview that cannot be made is a skipped outcome, and OCR then reads the original
file. Each conversion runs in an empty folder: `rsvg-convert` reads files only beside the
SVG, and `magick` gets a policy that refuses every other path. Without that, an SVG could
draw any image on the worker into its preview, including another collection's files.

## Technical Details

`email_headers.raw_headers_json` stores a **list of `[name, value]` pairs in header order**,
not an object. A message repeats headers: `Received:` five to ten times on a normal
message, and it is the delivery path, and a name-keyed object keeps only the last of them.
Readers go through `parse_email.header_pairs_from_json`, which also accepts the older
object shape, because a document only gets the list shape when it is re-parsed.

Parsing uses type-based routing derived from detector results. Archives, emails, and videos can spawn child scans by writing extracted content to temp directories and invoking P0 workflows with container hashes. Image OCR runs on `processing-ocr-queue`, searchable-PDF batches run on `processing-ocr-pdf-queue`, and Tika runs on `processing-tika-queue`. These queues keep heavy dependencies apart, and a PDF batch does not wait behind image OCR slots. A group workflow that started before the PDF queue existed keeps sending its PDF batches to `processing-ocr-queue`, which still registers that activity.

The OCR stages write an `ocr_skips` row for each open language pass of an image under the size floor and of an empty input. That row settles the OCR target, so "Run OCR" sends no request for the file again. A stage that finds a stored `raw_ocr_results` row without its text restores the text from that row and sends no OCR request. The parser insert buffer writes `text_content` before `raw_ocr_results`, so a stored result always has its text.

## Mail containers

PST, OST, MSG, mbox, and TNEF files use the archive extraction stage.
The member scanner assigns VFS paths and blob identities to the extracted files.
PST, OST, and mbox files receive no Tika request.
Other mail containers receive metadata requests only.
The extracted members carry their text.

[mail_containers.py](mail_containers.py) reads PST and OST with pypff, MSG with extract-msg, and TNEF with tnefparse.
It reads mbox separators with support for `Content-Length` and escaped `From` lines.
A child message keeps its `>From ` lines as stored, so its body is not read as a mailbox.
When pypff cannot expose an embedded PST message, `readpst` exports that child message.
The adapter writes mail items as EML and non-mail MAPI items as typed JSON.
It includes stable folder identifiers and folder names in member paths.
Generated MIME boundaries and child paths remain stable across retries.
Binary attachments retain their bytes, names, MIME types, and content IDs when the reader provides them.
The adapter marks RTF body parts as inline `text/rtf` with `X-Hoover-Body-Alternative: rtf`.

The mail reader runs in a child process group.
Cancellation and timeout stop that group and remove the partial directory.
The stage scans readable members before it records a `MailPartialFailure` for damaged members.
An unreadable container with no members records an Error.

Apple `.emlx` parsing uses the declared byte count and excludes the trailing property list.
Detached `.emlxpart` files remain separate source files.
The current VFS member contract does not link a detached part to its `.emlx` placeholder.
The email parser does not create a child for a detached Apple attachment with no inline bytes.
Nested `message/rfc822` parts become child EML files. Attachments keep their safe filenames.
A duplicate name gains ` (part <path>)` before its extension. Named text attachments and detached signatures do not enter the parent body.

Magika is constructed once for each worker process.
The local detectors select routes before Tika runs.
The detectors receive up to four stored basenames with distinct extensions.
Each name list occupies at most 120 serialized JSON bytes.
The names retain extensions within that limit.

Content sniffs identify cards, SQLite files, SpreadsheetML, and spreadsheet markup before the email and delimited-text sniffs.
An authoritative card takes only the text route.
Other authoritative types take only the table route.
Filename and detector aliases cannot supply an authoritative type.
A spreadsheet filename does not select a binary reader when the primary file type is text.
A delimited type from Magika alone cannot select the table route.

## Tika server parsing

`tika_text_batch` runs in stage 2 on the Tika queue.
The Tika server parses the outer document only.
Embedded document text needs a separate reader.
The text source identity remains `extractous`.

Mail containers, email routes, archive routes, cards, calendars, and raster images receive metadata requests only.
PST, OST, and mbox files receive no Tika request.
Other files receive one text and metadata request.
The client streams the input file.
A stored filename provides a detection hint when available.

The client reads the document type from the JSON metadata and removes MIME parameters.
It writes this type under the `tika` detector identity after parsing.
This result contributes to canonical type resolution.
It does not change the selected routes.

A parse failure permits one additional request with the first local `file` type when the types differ.
An HTTP 500 response permits one additional request.
An HTTP 429 response requests a busy delay.
An HTTP 503 response reports a service failure.
The client read timeout includes parser time, queue time, and transfer time below the file try budget.

The server output limit is 20,000,000 characters.
A write-limit exception keeps the truncated text and its metadata flag.
Other Java exceptions remain in metadata and produce a document failure.
The binary Word reader stores its independent text before the Tika request.

Stage 3 removes a Tika document failure when another content reader succeeded for the same file.
The covering readers include archive extraction and image OCR.
Busy and connection failures remain visible.
The Tika task outcome and stored Java exception remain available.

Parser activities collect rows into an 8 MiB buffer and write each table with waited inserts.
A failed table batch is written per file to isolate the failed file.
Heartbeat details list a file as finished after its writes complete.
Text rows from different files share the activity buffer.
Each file removes its obsolete source pages only after its replacement rows reach storage.
The stored files of one buffer write share one page delete before they report completion.
When that delete fails, each file runs its own delete, and a failure fails only its file.
A delete removes a page only up to the version that the replacement read.
A row that a later write stores keeps its page.
An empty successful replacement removes prior pages without a text insert.
Failed storage preserves that file's prior pages.
Member scans remove temporary folders after their stored rows become visible.
See [`../../database/Readme.md`](../../database/Readme.md).

Raw text excludes HTML, RTF, raster images, SVG, and XML documents.
Tika reads their document structure.
Card and calendar raw text retains the structural property rules.
Mail HTML parts retain markup and inline data values.
Plain text retains PGP, uuencoded text, hashes, addresses, and URLs.

## Usage

- Executed as part of P2 plan execution.
- Ensure required external tools are present: `file`, `7z` with the RAR plugin, `json-table`, `qpdf`, `ffprobe`, `ffmpeg`, Tika and the ClamAV service.

## Navigation

- [Go Back](../Readme.md)
- [P2 - Execute Plan](../P2_execute_plan/Readme.md)
- [P4 - Extract Entities](../P4_extract_entities/Readme.md)
- [P6 - Index Data](../P6_index_data/Readme.md)

## Detection is parallel, contradictory, and resolved later

Four local detectors run in `detect_mime_all` and write their distinct `file_types` rows in one insert.
They can disagree.
The group selects routes from their combined results.
Each failed detector reports its own error.

Tika runs after route selection on its separate queue.
Its document type adds a fifth detector row when metadata contains a type.
Canonical type resolution runs after all parsers finish.

`content_sniff` is the one that reads content nothing else can name. [sniff_table.py](sniff_table.py)
recognises delimited text the same way, and runs only after `sniff_email` has declined:
an RFC 822 header block is a rectangular two-column table to any sniff that accepts `:`
as a delimiter, so `:` is excluded from the candidate set permanently and a message the
email sniff accepted is never offered to the table sniff at all.
[tests/integration/test_table_sniff_corpus.py](../../tests/integration/test_table_sniff_corpus.py) is the measurement that keeps both rules
accurate. Zero acceptances across the 21 291 messages of `enron-kaminski-v`.

[sniff_email.py](sniff_email.py)
recognises an RFC 822 message from its header block, which is the only way to classify an
extension-less maildir: every other detector calls those files `text/plain`. It also
strips Apple Mail's `.emlx` byte-count prefix and a leading BOM before the message is
parsed, and it carries two rules libmagic still gets wrong (a PST named only in the
human-readable output, and a legacy Excel workbook reported as a generic OLE container).
The OLE rule requires a `Workbook` or `Book` stream before it adds the Excel type.
The sniff runs behind a cheap gate, so it never touches a file another detector has
confidently named.

The disagreement is resolved once, at the end, by `resolve_canonical_file_type` in
`P6_index_data`. That is where a document gets the single type the search index and the
filter pane use. Nothing here picks a winner.

## Stage activities and the batch runner

The group workflow runs one activity for each stage over the files of that stage. Each
stage activity calls `run_batch` in [batch_runner.py](batch_runner.py), with a step that calls the existing
per-file function for one file. `run_batch` returns one `FileResult` for each file, in
input order. The rows of each file carry the per-file function name.

| stage activity | per-file function | queue | Error name of a failed file |
|---|---|---|---|
| `clamav_scan_batch` | `scan_file` | ClamAV | none, a scan without a verdict is a skipped outcome |
| `detect_mime_batch` | `detect_mime_all` | common | `detector_error_<name>` for each detector |
| `detect_ocr_text_batch` | `_detect_file` | OCR | none, the `ocr_detection` update step selects the file again |
| `tika_text_batch` | `run_tika_and_store` | Tika | `tika_text_batch` |
| `extract_plaintext_batch` | `extract_plaintext_chunks` | common | the same |
| `parse_office_xml_batch` | `parse_office_xml_and_store` | common | the same |
| `parse_table_batch` | `parse_table_and_store` | common | the same |
| `parse_image_metadata_batch` | `parse_image_metadata_and_store` | common | the same |
| `make_image_preview_batch` | `make_image_preview` | common | none, a failed preview is a skipped outcome |
| `run_ocr_batch` | `run_ocr_and_store`, once for each engine | OCR | `run_ocr_and_store[<engine>]` |
| `parse_audio_metadata_batch` | `parse_audio_metadata_and_store` | common | the same |
| `parse_email_headers_batch` | `parse_email_extract_text_headers` | common | `email_scan` |
| `extract_email_attachments_batch` | `extract_email_attachments_to_temp` | common | `email_scan` |
| `extract_archive_batch` | `extract_archive_to_temp`, then `record_archive_container` | common | `archive_scan` |
| `pdf_metadata_batch` | `pdf_get_metadata_and_store` | common | `pdf_process` |
| `run_ocr_pdf_batch` | `run_ocr_pdf_and_store`, once for each engine | OCR | `run_ocr_pdf_and_store[<engine>]` |
| `pdf_prepare_batch` | `pdf_prepare` | common | `pdf_process` |
| `run_ocr_pdf_parts_batch` | one searchable part | PDF OCR | `run_ocr_pdf_and_store[<engine>]` |
| `pdf_ocr_finalize_batch` | durable variant completion | common | `run_ocr_pdf_and_store[<engine>]` |
| `make_pdf_preview_batch` | `make_pdf_preview` | preview | `make_pdf_preview` |
| `make_image_pdf_batch` | `make_image_pdf` | PDF OCR | `make_image_pdf[<engine>]` |
| `pdf_extract_batch` | `pdf_small_extract_text_and_images` or `pdf_large_split_to_chunks`, then `record_archive_container` | common | `pdf_process` |
| `video_batch` | `video_ffprobe_and_store`, `video_extract_frames_and_subtitles`, then `record_archive_container` | common | `video_process` |
| `scan_container_folders` | `scan_folder_tree` for each folder, then `cleanup_temp_dir` | common | the Error name of the chain that extracted the folder |

The value of each extraction stage (`extract_email_attachments_batch`,
`extract_archive_batch`, `pdf_extract_batch` and `video_batch`) is the dictionary of the
per-file call, with `member_count` added. `member_count` is the number of files that the
extraction wrote into `out_dir`, at all levels. `scan_container_folders` uses it only for
time limits. `member_scan_seconds` gives one try of a folder the budget of the source
file plus 6 h for each started block of 500 members, and at least 6 h.
`plan_folder_ranges` divides the scan of a folder into ranges, and it reads the folder
listing. The retained legacy `pdf_extract_batch` takes the small path when the PDF is below
`PDF_SMALL_BYTES` (64 MiB) or below `PDF_SMALL_PAGES` (1,000 pages). It takes the large
path only when the PDF reaches both limits.

The runner catches the failure of each file. A try that raises puts the file on a wait
list with the backoff of the default Temporal retry policy (1, 2, 4 and 8 s), and the
runner goes on with the next file. A non-retryable error, or the fifth try, gives the file
a failed result. A try has a time limit equal to the file's budget. After that limit,
`send_heartbeat` drops every heartbeat of the attempt, and the server ends the attempt.

Every heartbeat of a stage activity carries the batch detail first. The next attempt
restores the finished files from it and does not run them again. A file that is in
progress when 2 attempts end gets a failed result of type `StageAttemptLost`. A stage
activity has no attempt limit, and the runner fails it with `StageNoProgress` after 5
consecutive attempts that finish no new file or busy wait.

## A container that extracted nothing is not scanned

`extract_email_attachments_to_temp` and `extract_archive_to_temp` both return how many
files they actually wrote, and both remove the temp directory themselves when that count
is zero. The group then gives the member scan no folder for that file.

Most messages in a mail corpus carry no attachment, so most email extractions write
nothing. The member scan of a folder costs one `plan_folder_ranges` call and one
`scan_folder_range_v2` call, also when the folder is empty. The group skips these calls for
each email or archive extraction that wrote no file.

## A tabular document is read twice: as text, and as a grid

A `.xlsx` gets its office-XML flattening, its Tika text **and** `parse_table_and_store`.
Nothing is replaced: a search for a value inside cell G4713 still finds the file through
the text path. What the table reader adds is structure, which columns exist, what type
each one is, and a grid that can be sorted, filtered and paged without loading the
document.

Cells go into `table_cells`, keyed by **hash alone**, so one parse serves every dataset in
the collection that holds the same file. The per-dataset manifest is `table_documents`,
and it is what authorises a read: a hash with no manifest row for the requesting dataset
is a 404, because permissions here are resolved per `collection_dataset` and a hash is a
lookup key rather than a capability. `table_sheets` and `table_columns` carry the extents,
the headers and the per-column statistics.

Row 1 of a sheet is its header row, with one exception. A delimited file states no
header, so at the end of a delimited sheet `first_row_is_data` compares row 1 with the
rows below it. A text cell above a column of numbers or dates is a label, and row 1 stays
the header. Row 1 is a data row when no column has such a label and a column of numbers
or dates has a row 1 cell of the same kind: a number with the integer digit count of the
column values, or a date. Consecutive integers across row 1, such as 2019, 2020 and 2021,
are a header of periods. A sheet of text columns keeps row 1 as its header, because text
cells cannot show the difference. A data row 1 gets `header_row` 0, empty column headers,
and a place in the column statistics. Every row is stored in both readings. That choice is
the display choice of the website grid.

`header_reading` records every plausible reading of row 1 in `table_sheets`, with the sheet
row and before the final manifest. A workbook, markup or database sheet has the state
`established` and the basis `format`, with row 1 as its header. A delimited sheet has an
established header, with the basis `heuristic`, in one case only. Every non-empty cell of
row 1 is text, and one of them is above a column of numbers or dates
(`first_row_labels_typed_data`). A text row above text rows, a row of numbers, and a row of
years above numbers can each be a header or data. Such a sheet has the state `ambiguous`.
Its candidates are `0` (row 1 is data) and `1` (row 1 is the header). The agent table routes
read either candidate from the same cells. A sheet that reader version 2 or earlier read has
the state `legacy` until the file is parsed again, and `_existing_parse` does not reuse its
parse for another dataset. The current reader version is 4 (`table_formats.READER_VERSION`).
Version 4 adds the JSON reader and the limit of 1000 columns for each sheet.

### A parse publishes a new generation.

Each parse writes a new generation of the hash. `_next_generation` gives a number above
every manifest and every stored cell of the hash. The cells, sheets and columns carry that
number. The `ok` manifest row that names the generation is the last write. Every website
and agent read filters `table_cells`, `table_sheets` and `table_columns` to the generation
of the manifest. An interrupted parse thus shows no mix of two parses. Old cells inside the
bounds of a new table stay invisible, and so do removed sheets and removed columns.

A dataset keeps its published table readable while another attempt parses the same content.
A successful empty parse publishes an `empty` manifest.
A failed parse preserves an existing published table. A file that no reader opens gets the `unreadable` manifest status, and a new reader version reads it again.

[Generation commands](table_generations.py) allocate each attempt a distinct generation before its first cell write.
The commands use the existing planner queue with one consumer.
Cell parsing remains concurrent.
Publication waits for buffered writes and verifies stored cells, sheets, and prepared column metadata before replacing the manifest.
SQLite publication also verifies the complete stored text digest and page count.
A publication cannot replace a newer generation of the same dataset.

The sweeper uses the same command protocol to retire published generations without live manifest references.
It deletes cells and structure only after retirement.
Writing generations do not expire.
Legacy generations without ownership records remain stored until writer inactivity can be verified.
Drain old table writers before enabling the new command protocol.

Table updates retain separate receipts for parsing, text, entities, signals, embedding, and both indexes.
Each receipt names the source hash, published generation, and update fingerprint.
The update resumes from a current parse when downstream work fails.
Failed parses and missing receipts remain selectable.
Older delimited readings receive the current header interpretation.

Split archive updates compare stable ordered volume identities with complete reconciliation receipts.
They queue removed roots after successful member publication.
Descendant cleanup waits until recursive discovery completes and preserves references from later nested scans.
Another reachable occurrence preserves its content and descendants.
Historical archive errors retain the baseline retry policy.

The missing-preview update selects uncommon images even when earlier converter failures were stored as skips.
It verifies the published preview through the object reader.
Settled OCR output remains unchanged.

### JSON and JSON Lines become tables.

`.json`, `.jsonl`, `.ndjson`, `.geojson` and `.topojson` files and the JSON MIME types go to
the table stage with the reader `json`. The Rust program
[json_table](../../json_table/Readme.md) reads the file in two passes and writes one
protocol line for each row. Its Readme gives the grammar, the column paths, the
1000-column collapse and the limits. `JsonCells` in [table_readers.py](table_readers.py)
runs the program, keeps stderr in a temporary file, kills the program when the consumer
stops early, and raises on a nonzero exit or a missing `end` line.

`json_grammar` selects JSON or JSON Lines from the first two nonblank lines, with the same
rule as the program. A file with JSON text but no array of objects gets no table. When its
detection also permits delimited text, for example JSON Lines of arrays, the stage reads
it as CSV. A CSV file with JSON values in its cells stays a CSV table. `sniff_table` does
not accept JSON Lines as delimited text.

Numbers keep their source text. An integer inside Int64 is an `int` cell. A larger
integer is a `text` cell with the source digits. A finite decimal is a `float` cell. A JSON
`null` is an empty cell, so search does not match the word `null` there. A nested object or
array is a `text` cell with JSON indented by two spaces when that text has at most 64 KiB,
and compact JSON cut at 64 KiB otherwise. Reader version 5 introduced both rules, and the
`tables` processing update reads the JSON files of earlier versions again.

Two rules decide whether something is a table at all, and the asymmetry is the point. A
binary spreadsheet is a table on the strength of its format, so one non-empty cell is
enough. Delimited text has to be at least 2 rows by 2 columns, because its bytes are also
the bytes of prose, of mail and of a log file. A single-column list is a text file and a
single-line file is a text file. Below the threshold, no manifest row is written. The
activity returns a skipped outcome and writes no `processing_errors` row.

The collector keeps cells in memory until the minimum table shape is met.
A below-threshold input writes no cells or manifest.
A table above the cell batch size gets a waited parsing manifest before its first cell batch.
A smaller table gets its final manifest after its cell rows.
Readers with a fallback write accepted batches to a temporary Arrow file with LZ4 compression.
A failed reader removes that file before the fallback runs.
A successful reader publishes the manifest and spooled batches.
The input and spool files stay in the plan directory.

HTML exports with spreadsheet names, Excel MHTML workbooks, and SpreadsheetML 2003 files use their own table readers.
The SpreadsheetML reader refuses document type declarations.
SQLite tables and views use a read-only connection with size, row, and time limits.
BLOB cells show a size marker in the grid.
SQLite also stores the `table_text` source, which omits binary cell values.
That source uses sheet and source row labels in segments of at most 256 KiB.
Its 20,000,000-character limit appears in the manifest.
The text and cells come from the same accepted read.

Every cap in [table_formats.py](table_formats.py) that fires is recorded in three parallel arrays on the
manifest row (the limit's stable name, its maximum and the sheet it fired on), so the
grid can say what was dropped. A cap that is invisible in the UI reads as "this file has
300 columns", which is false about the corpus.

`python_calamine` is a Rust extension and fails by **panicking** rather than raising: a
`PanicException` derives from `BaseException` and an ordinary `except Exception` does not
see it. A workbook with one blank sheet (a pivot-table template, entirely ordinary) is
enough to trigger it. [parse_table.py](parse_table.py) therefore catches `BaseException` and re-raises
only the interpreter's own, and the calamine reader skips a sheet with no used range.

## Split archives use all their volumes.

The plan download names each file by its hash, so 7-Zip cannot find the later volumes of
a split archive from the first one. [split_volumes.py](split_volumes.py) resolves the
volume set of a file from the live `vfs_files` rows of its dataset: the rows in the same
container and folder whose names have the same stem and scheme. The schemes are numbered
volumes (`x.7z.001`, `x.zip.001`, `x.001`), RAR parts (`x.part1.rar`), old RAR sets
(`x.rar`, `x.r00`) and spanned zip files (`x.z01`, `x.zip`).

`extract_split_set` in [parse_archives.py](parse_archives.py) writes each volume under its exact name in a
temporary folder and runs 7-Zip on the entry volume. The worker image has 7-Zip with its
RAR plugin. A name with a path separator or a parent reference is refused. The time limit
and the stage budget use the size of the complete set. The group workflow reads that size
with the activity `split_set_sizes`.

| Case | Result |
|---|---|
| Complete set, entry volume in the batch | The entry volume extracts the set. The members belong to the entry hash. |
| Complete set, only a later volume in the batch | The later volume extracts the set for the entry hash. A volume that arrives late, or that replaces another, refreshes the members. |
| Missing first, middle or final volume | `SplitArchiveIncomplete` on the entry volume. The message names the missing volume when the names show it. A later volume of an incomplete set gets a skipped outcome. |
| A 7-Zip diagnostic about a missing or truncated volume | `SplitArchiveIncomplete`. |
| A numbered `.001` file without archive bytes | A skipped outcome, without an error. |
| One name of a scheme without a sibling | A standalone file, extracted as before. |
| One entry hash in several folders with different complete sets | `SplitArchiveAmbiguous`. The stage chooses no set. |

A refresh tombstones the members of the earlier extraction that the new one does not
contain. The container and the error of a file are both keyed by the file hash. An
incomplete occurrence of a hash beside a complete occurrence of the same hash thus has no
error of its own.

The archive stage version is 2. The "Failed files" update step retries each earlier
archive failure once with the new rule. The group workflow uses the patch
`split-volume-sets`, so a group that started before the change keeps its old routes.

## The OCR detection stage describes a file.

`detect_ocr_text_batch` in [ocr_detection.py](ocr_detection.py) runs after the image preview
and after PDF preparation. It sends each image, and each page that `ocr_page_needs` selected,
to `POST /detect` of `hoover4-tesseract-cpu`. A PDF source sends up to 100 evenly spaced pages,
rendered at 200 dpi in the worker. The worker sets the language from the script model or with
`lid.176` on the sample: at least 20 letters and a score of 0.5, otherwise `und`.

Each successful image or page detection stores one `ocr_detection` row.
An image under the OCR size gate stores a row without text.
Corrupt images are skipped and do not count as errors. Image metadata records `image_undecodable` when ffprobe reports invalid data, and image OCR records `ocr_skipped_undecodable` after a 422 answer. Automatic OCR raises for every service status. A typed `undecodable_image` or `image_too_large` answer can end the file with a terminal error (see "Terminal errors"). Every other answer leaves a file error, and the image stays selected.
Other files that do not open are also skipped outcomes with no `processing_errors` row:

- A table that every reader refuses.
- An Office file with no readable text part.
- Audio that ffprobe reports as invalid data.
- A file with no PDF header.
- An archive or mail container that opens no member. A container that opens some members and loses others stays an error.
- A Tika parse failure. Tika service failures and size failures stay errors.
Each row has a `status`: `rendered`, `render_failed` or `rejected`. A row written before the column has an empty status, which means unknown.
An image or rendered page that the service cannot decode stores a `rejected` row without text and with `model` `undecodable`. The update step then selects it no more, and OCR sends no request for it.
`cause` holds the typed cause of the service (`undecodable_image`, or `image_too_large` with the limit in `size_limit`). An earlier service without a typed answer gives a `rejected` row with an empty `cause` for 413 and 422. A typed service cause, for example an operating system error or a timeout, stores no row and raises.
A row of `image_too_large` whose limit the service no longer reports is examined again in every detection run.
A page that `pdftoppm` does not render (an error code or no image) stores a `render_failed` row without text and with `model` `render_failed`. The loop continues with the next page, so one failed page does not discard the other pages of its batch.
A render timeout, a `pdftoppm` stopped by a signal or a service failure stores the rows of the pages before it and raises. The page stays missing, so a later run examines it again.
An explicit retry (`_detect_file(..., again=True)`) examines the `render_failed` and `rejected` pages again and keeps the other rows.
The update step selects earlier detection versions and files without current output. The stage selects no OCR language and no OCR pass.
A box without the Tesseract service skips the stage. `index_text_pages` writes each value of a
document with text to `ocr_script` and `ocr_language`. The group workflow uses the patch
`ocr-detection`.

## The antivirus stage runs first.

`clamav_scan_batch` in [scan_virus.py](scan_virus.py) runs before detection in each group, on
`processing-clamav-queue`. It streams each file to the `hoover4-clamav` service and stores
one attempt row in `virus_scan_results`. The stage never fails a file, so parsing
continues after a positive verdict and after a scan failure. The worker tier `clamav`
polls the queue also when `clamav_enabled` is off. Then each attempt is `skipped_disabled`
and no request goes to the service.

| `attempt_status` | Meaning |
|---|---|
| `completed` | The scanner gave the verdict `clean` or `infected`. |
| `incomplete` | The scanner stopped at a recursive limit (`Heuristics.Limits.Exceeded...`). The attempt has no verdict. |
| `skipped_size` | The file is larger than 500 MiB. A file of exactly 500 MiB is scanned. |
| `skipped_disabled` | `clamav_enabled` is off. |
| `failed` | The service did not answer or answered an error. |

The effective verdict of a hash is its latest `completed` attempt by `result_seq`.
`result_seq` orders the attempts, and `scan_version` is the logical version of the stage.
A later failed, incomplete, skipped or disabled attempt does not replace a known verdict.
P6 sets the search attribute `virus_hit` to 1 when the effective verdict is `infected`.
The 500 MiB input limit is separate from the recursive limits of clamd (`MaxScanSize`,
`MaxRecursion`, `MaxFiles`), which give `incomplete`.

The group workflow uses the patch `clamav-scan`, so a group that started before the change
runs no scan.

## Busy services

A busy response delays another request without consuming a file try.
The runner applies the service delay within 5 to 120 seconds.
New files run before busy retries. Ordinary due retries retain their priority.
Each activity shares one busy budget, half its stage timeout from the first busy response.
Heartbeat details preserve that time and each waiting file across worker restarts.
A busy wait must leave one try budget for each unfinished file before the attempt deadline.
The runner reports `ServiceStayedBusy` when either limit ends the wait.
A busy retry interrupted by worker loss does not consume the file's lost-attempt limit.
The searchable PDF client uses a read timeout at least 60 seconds below its minimum file try budget.

Extraction results keep the first twenty recoverable errors and their total count.
Each error sample and missing attachment field has a 200-byte UTF-8 limit.
Attachment retries remove the prior extraction directory before writing members.

## Document language

The text writer detects one language for each complete text source before it writes its pages.
It samples the first 4,000 characters with the packaged fastText model.
It stores the code in each text_content row of that source.
Fewer than 200 letters, confidence below 0.5, or a detection failure produces und.
P6 excludes und from the document language facet.
The model licence is in [models/Readme.md](../../models/Readme.md).
