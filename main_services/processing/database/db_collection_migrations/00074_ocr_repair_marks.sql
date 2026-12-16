-- A repair mark names one exact publication of one searchable PDF part that needs new OCR.
-- The publication is the part row with its object key and its `updated_at` in microseconds
-- (`publication_epoch`). `state` is open, repaired or retired. A reader reads the table with
-- FINAL, and a later row of the same publication replaces the state.
-- NOTE: keep semicolons out of comment strings. The migration runner splits on that character.
CREATE TABLE IF NOT EXISTS ocr_repair_marks
(
    collection_dataset LowCardinality(String),
    hash String,
    source_kind LowCardinality(String),
    engine LowCardinality(String),
    languages LowCardinality(String),
    segmentation UInt16,
    part_index UInt16,
    blob_key String,
    size_bytes UInt64,
    publication_epoch UInt64,
    reason LowCardinality(String) COMMENT 'text_layer_defective or object_missing',
    state LowCardinality(String) COMMENT 'open, repaired or retired',
    revision UInt64
)
ENGINE = ReplacingMergeTree(revision)
ORDER BY (collection_dataset, hash, source_kind, engine, languages, segmentation, part_index, blob_key, publication_epoch);

-- One row for each range of part object keys that the object check read in a cycle. The newest
-- row of a dataset holds the cursor. `complete` 1 ends the cycle, and the next check starts again
-- from the first key.
CREATE TABLE IF NOT EXISTS ocr_object_checks
(
    collection_dataset LowCardinality(String),
    cycle UInt64,
    first_key String,
    last_key String,
    checked UInt32,
    missing UInt32,
    complete UInt8,
    revision UInt64
)
ENGINE = ReplacingMergeTree(revision)
ORDER BY (collection_dataset, cycle, first_key);

ALTER TABLE pdf_ocr_parts ADD COLUMN IF NOT EXISTS waived_pages Array(UInt32) DEFAULT []
    COMMENT 'Pages with retained earlier text and no valid text layer. The part keeps the source page.';

CREATE TABLE IF NOT EXISTS ocr_repair_marks_ready (ok UInt8) ENGINE = TinyLog;
