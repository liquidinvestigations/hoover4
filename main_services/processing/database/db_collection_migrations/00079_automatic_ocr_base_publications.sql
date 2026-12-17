-- One row for each verified base OCR publication of a source. Advanced OCR reads the newest row
-- of a source (by revision) to compute its EasyOCR pass, and a changed base_content_digest makes
-- the EasyOCR output of the source stale. dataset_revision is allocated in write order for the
-- dataset under the metadata coordinator. Its newest value is the dependency revision of the
-- advanced_ocr update step. page_digests holds (label, page, first 16 hex digits of the text digest).
-- Advanced output never writes a row.
-- NOTE: keep semicolons out of comment strings. The migration runner splits on that character.
CREATE TABLE IF NOT EXISTS automatic_ocr_base_publications
(
    collection_dataset LowCardinality(String),
    hash String,
    source_kind LowCardinality(String),
    base_plan_digest String,
    base_epoch UInt64 COMMENT 'The publication epoch of the base plan',
    base_content_digest String,
    page_digests Array(Tuple(String, UInt32, String)),
    dataset_revision UInt64,
    revision UInt64
)
ENGINE = ReplacingMergeTree(revision)
ORDER BY (collection_dataset, hash, source_kind);

CREATE TABLE IF NOT EXISTS automatic_ocr_base_publications_ready (ok UInt8) ENGINE = TinyLog;
