-- The sort key of vfs_files has no content hash, so without an index a read of the paths of
-- one hash reads every row of the dataset. The bloom filter index lets that read skip the granules
-- without the hash. With FINAL, use_skip_indexes_if_final (on by default in 25.8) applies
-- it. MATERIALIZE INDEX writes the index for the existing parts. It reads only the hash
-- column and runs as a background mutation.
-- NOTE: keep semicolons out of comment strings. The migration runner splits on that character.
ALTER TABLE vfs_files ADD INDEX IF NOT EXISTS hash_bloom hash TYPE bloom_filter GRANULARITY 1;

ALTER TABLE vfs_files MATERIALIZE INDEX hash_bloom;
