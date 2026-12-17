# The PDF builder adds searchable text to source pages.

The service runs PDFium in a child process for each admitted request.
It adds invisible OCR words to selected PDF pages and preserves their original content, geometry, and order.
It saves the complete output once.
The worker records the uploaded object after the response succeeds.
The service does not write source, document, or text rows.

## The request selects a source and local pages.

`POST /ocr-pdf` accepts these fields.

| Field | Contract |
|---|---|
| `bucket` | The destination key uses this bucket. Empty uses the configured default. |
| `source_bucket` | The source key uses this bucket. Empty uses the destination bucket. |
| `source_key` | The source PDF or image uses this object key. |
| `source_b64` | Small sources can use base64 input instead of an object key. |
| `pdf_b64` | Legacy callers can still send inline PDF input with this field. |
| `dest_key` | The destination must start with `derived/`. Parent-directory traversal is refused. |
| `mode` | `pdf` is the default. `image` uses stored OCR words without an OCR request. |
| `engine` | `tesseract` or `easyocr` identifies the stored variant. |
| `languages` | Nonempty, plus-separated language codes identify the stored variant. |
| `dpi` | PDF render resolution defaults to 200. The accepted range starts at 72 and ends at `OCR_PDF_MAX_DPI`. |
| `ocr_pages` | Local page numbers start at one. Omitted or null selects all pages. An empty list selects no pages. |
| `words` | Image mode accepts stored word boxes with `text`, `left`, `top`, `width`, and `height`. Coordinates use source-image pixels. |
| `inline` | `true` returns the PDF in the response field `pdf_b64` and writes no object. The source must be `source_b64` or `pdf_b64`. A request with only `source_key` gets 400. The default is `false`. |

`source_b64` takes precedence over `pdf_b64`, which takes precedence over `source_key`.
Selected page numbers must be unique integers within the source page range.
The builder processes them in source order.

```json
{
  "bucket": "collection-example",
  "source_key": "derived/pdf-parts/example/source/original/s1/101-200.pdf",
  "dest_key": "derived/ocr-pdf/example/source/tesseract+eng/s1/101-200.pdf",
  "engine": "tesseract",
  "languages": "eng",
  "mode": "pdf",
  "ocr_pages": [2, 7]
}
```

The response retains `page_count`, `pages_with_text`, `size_bytes`, `blob_hash`, `engine`, `languages`, `dest_key`, and `run_time_ms`.
`blob_hash` uses SHA3-256 over the uploaded PDF.
An inline request gets the PDF as base64 in `pdf_b64`, and `blob_hash` covers those bytes.
The caller then uploads the PDF to `bucket` and `dest_key` itself.
The processing pools of a k3s site use this form, because a pool serves several installations and holds no object store key.
`pages_with_text` counts pages with at least one valid overlay word.
The response adds `pages`, with one entry per selected page, including successful empty OCR.

```json
{
  "page_count": 100,
  "pages_with_text": 1,
  "pages": [
    {"page": 2, "text": "Recognised", "words": [
      {"text": "Recognised", "left": 10, "top": 20, "width": 100, "height": 25}
    ], "confidence": 0.9},
    {"page": 7, "text": "", "words": [], "confidence": null}
  ]
}
```

The example shows the page fields. The complete response also contains the retained fields above.
`text` is the OCR engine's page text. It excludes native source text.
`words` retains the engine's complete word list. `confidence` retains its page confidence or null.
Image mode returns the stored word text joined with spaces and null confidence.
It works when the selected engine has no configured OCR endpoint.

## The overlay preserves source content and geometry.

The builder opens a PDF twice.
It removes Unicode text from the temporary render by deactivating text objects through every nested form.
Text objects without extractable Unicode stay active for OCR.
Rendering disables interactive forms and annotations.
Each selected page produces one temporary raster.

`FPDF_DeviceToPage` maps word boxes through CropBox offsets, page rotation, and MediaBox origins.
The builder writes a one-page PDF with invisible text in render mode 3.
The builder inserts that page as a form into the unchanged output page.
It uses a full save with PDFium flags zero.
Unselected pages receive no overlay.

Image mode preserves the original JPEG data.
Other image formats use the smaller encoding from PNG and JPEG at quality 85.
The page uses the stored image resolution, or 150 dpi when no resolution exists.
The text layer uses a Type0 font with Identity-H codes and a ToUnicode map of the characters on the page.
It embeds Tesseract's glyphless font [pdf.ttf](pdf.ttf) (Apache-2.0), so every code has one empty glyph of the full em height.
Copied text keeps every Unicode character, and each character box has the height of its OCR word.
A word with right-to-left letters is stored in visual order, because PDF readers reorder it.
Readers disagree on the order of a word that mixes right-to-left letters and digits.
Returned page text preserves the OCR engine's Unicode text.

## Resource budgets remain independent.

Object input uses `stat_object` and `fget_object` into temporary storage.
Object output uses `fput_object`. Output hashing reads bounded blocks.
Inline input decodes in bounded blocks.
Stored word options use a temporary JSON file, without a command argument size cutoff.
Temporary storage is removed after success or failure.

`OCR_PDF_MAX_INPUT_BYTES` defaults to 512 MiB. `OCR_PDF_MAX_PAGES` defaults to 2,000.
`OCR_PDF_MAX_PAGE_PIXELS` defaults to 40,000,000 pixels for one render.
The source segmentation size target adds no builder byte cutoff.
The thread pool limits renderer children to `OCR_PDF_CONCURRENCY`.
Admission includes `OCR_PDF_QUEUE_DEPTH` waiting requests.
Handler threads cover admission plus four additional handlers.

A full queue returns 503 with `Retry-After`.
After a closed or refused OCR-tier connection, or a 502 answer of the GPU proxy, the service sends the page again.
It waits 1 s before the second request and 3 s before the third.
After the third failure, and after a read timeout, the answer is 503 with cause `tier_unreachable` and `Retry-After: 10`.
OCR-tier 503 responses preserve `Retry-After`.
Each failed request writes one warning line with the destination key, the status and the detail.
A failed renderer child also writes the last 2,000 characters of its error output to the log.
A renderer timeout kills and waits for its child, then returns 504.
A native renderer signal fails one request with 500 and leaves the service process running.

## Failure answers name their cause.

Each failure answers `{"detail": {"stage", "upstream_status", "cause", "page", "message"}}`.
A failure of the OCR tier keeps the tier detail, with stage `ocr`, the tier status in `upstream_status` and the local page number in `page`.
The answer keeps the tier status 400, 413, 422 or 504. A 502 that stays after two more tries gives 503. Every other tier status gives 500.
A tier answer without a typed detail gets the cause `unknown`, or `key_refused` for 401 and 403.

| Stage | Status | Cause |
|---|---|---|
| `render` | 504 | `render_timeout` |
| `render` | 500 | `renderer_signal`, `renderer_without_result` |
| `render` | 422 | `assembly_failed` (PDFium cannot read or write the PDF), `pdf_without_pages` |
| `render` | 413 | `pdf_too_large`, with `limit` `pages=<OCR_PDF_MAX_PAGES>` |
| `pdf` | 413 | `source_too_large`, with `limit` `source_bytes=<OCR_PDF_MAX_INPUT_BYTES>` |
| `pdf` | 400, 404, 500, 503 | `bad_request`, `source_unreadable`, `service_failed`, `busy` |

Only the tier causes `undecodable_image` and `image_too_large` belong to the file. A renderer signal does not.
A 413 of this service (`pdf_too_large` or `source_too_large`) is not a file cause either, so the worker raises and does not end the file with a terminal error.

## The answer reports the engine and the languages that ran.

Each page holds `engine` and `languages` from the OCR tier answer, or the request values when the tier answer has none.
The top-level `engine` and `languages` hold the page value, or each distinct value joined by a comma when pages differ.
Without an OCR page, for example in image mode, they hold the request values.
The worker refuses an answer whose values differ from its request.
The synchronous handler has no HTTP disconnect cancellation hook.

`GET /health` verifies the renderer import and reports configured engines and admission limits.
Run builder tests inside the builder image with the current source loaded.
The repository verification script targets the running builder container.
A controlled source mount in an isolated container can verify changes without restarting active ingestion.
