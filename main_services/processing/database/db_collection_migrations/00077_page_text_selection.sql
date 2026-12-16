-- A page text generation names the text pages of one dataset whose newest stored text holds a
-- NUL byte. One scan of the text column writes the keys, then the generation row becomes
-- complete. `source_version` is the newest text version of the dataset before the scan. A
-- reader uses only a complete generation of the current source version. Both tables replace a
-- row by its key with the highest `revision`, so every reader reads them with FINAL.
-- NOTE: keep semicolons out of comment strings. The migration runner splits on that character.
CREATE TABLE IF NOT EXISTS page_text_generations
(
    collection_dataset LowCardinality(String),
    generation_id String,
    source_version UInt64 COMMENT 'max(version) of text_content of the dataset before the scan',
    state LowCardinality(String) COMMENT 'building, complete or removed',
    keys UInt64,
    created_at DateTime64(6),
    revision UInt64
)
ENGINE = ReplacingMergeTree(revision)
ORDER BY (collection_dataset, generation_id);

CREATE TABLE IF NOT EXISTS page_text_selection
(
    collection_dataset LowCardinality(String),
    generation_id String,
    file_hash String,
    extracted_by String,
    page_id UInt32,
    text_version UInt64 COMMENT 'The text version that the last check of the page read',
    state LowCardinality(String) COMMENT 'selected, current, unassigned, unindexed or dropped',
    revision UInt64
)
ENGINE = ReplacingMergeTree(revision)
ORDER BY (collection_dataset, generation_id, file_hash, extracted_by, page_id);

CREATE TABLE IF NOT EXISTS page_text_selection_ready (ok UInt8) ENGINE = TinyLog;
