ALTER TABLE ocr_detection ADD COLUMN IF NOT EXISTS status LowCardinality(String) DEFAULT ''
    COMMENT 'rendered, render_failed or rejected. Empty in a row written before the column, which means unknown.';

-- A terminal disposition records that automatic OCR of one source stopped for a cause that
-- another attempt with the same inputs cannot change. `mode` is base, repair, retry or
-- advanced. A disposition is valid only while the newest applied publication epoch of the
-- file equals `observed_publication_epoch` and the target of its mode equals `target_digest`.
-- The key holds both, so a late failure of an older attempt adds a row that is never valid.
-- NOTE: keep semicolons out of comment strings. The migration runner splits on that character.
CREATE TABLE IF NOT EXISTS automatic_ocr_dispositions
(
    collection_dataset LowCardinality(String),
    hash String,
    source_kind LowCardinality(String),
    mode LowCardinality(String),
    target_digest String,
    source_revision String,
    attempt_plan_digest String,
    observed_publication_epoch UInt64,
    op_id String,
    cause LowCardinality(String) COMMENT 'For example render_failed, retained_text_unverified or pdf_page_mismatch',
    stage LowCardinality(String) COMMENT 'recovery or prepare',
    page UInt32 COMMENT 'The physical page of the cause, or 0 for the file',
    attempts UInt32,
    revision UInt64
)
ENGINE = ReplacingMergeTree(revision)
ORDER BY (collection_dataset, hash, source_kind, mode, target_digest, observed_publication_epoch);

CREATE TABLE IF NOT EXISTS automatic_ocr_dispositions_ready (ok UInt8) ENGINE = TinyLog;
