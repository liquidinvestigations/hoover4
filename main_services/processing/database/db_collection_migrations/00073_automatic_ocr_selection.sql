-- A selection generation names the OCR sources that one scoped automatic OCR run reads.
-- A reader reads only a generation with the state `complete`. Both tables replace a row by its
-- key with the highest `revision`, so every reader reads them with FINAL.
CREATE TABLE IF NOT EXISTS automatic_ocr_selection_generations
(
    collection_dataset LowCardinality(String),
    generation_id String,
    mode LowCardinality(String) COMMENT 'base, repair, retry or advanced',
    target_digest String,
    input_revision String,
    state LowCardinality(String) COMMENT 'building or complete',
    rows UInt64,
    created_at DateTime64(6),
    revision UInt64
)
ENGINE = ReplacingMergeTree(revision)
ORDER BY (collection_dataset, generation_id);

CREATE TABLE IF NOT EXISTS automatic_ocr_selection
(
    collection_dataset LowCardinality(String),
    generation_id String,
    hash String,
    source_kind LowCardinality(String),
    reasons Array(String),
    state LowCardinality(String) COMMENT 'pending, applied, reused, terminal or dropped',
    revision UInt64
)
ENGINE = ReplacingMergeTree(revision)
ORDER BY (collection_dataset, generation_id, hash, source_kind);

CREATE TABLE IF NOT EXISTS automatic_ocr_selection_ready (ok UInt8) ENGINE = TinyLog;
