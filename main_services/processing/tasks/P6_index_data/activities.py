"""Indexing activities for text content, metadata and chunk vectors.

Pure I/O against ClickHouse and Manticore: the NER/entity extraction lives in
the P4_extract_entities stage, which runs strictly before this one. This stage
reads the ``entity_hit`` rows and ``nlp_processed`` watermarks P4 wrote, and the
``text_chunk_vectors`` rows P5 wrote.

Both writers target the shard tables assigned by the shard planner
(``shard_planner.plan_shards``) and use ``REPLACE INTO`` with deterministic row
ids, so re-indexing a document overwrites its rows in place instead of
duplicating them:

* pages id: ``hash_string_to_uint63(f"{collection_dataset}|{file_hash}|{extracted_by}|{page_id}")``
* vectors id: ``hash_string_to_uint63(f"{collection_dataset}|{file_hash}|{extracted_by}|{page_id}|{chunk_index}|{embedding_model}")``

**One writer owns the pages table, because every row of a document has to carry the
same metadata.** The document's attributes are denormalized onto each of its rows
(``manticore.pages_table_ddl``), and the result list reads them from whichever row of a
``GROUP BY file_hash`` Manticore returns - so a page written with different values than
its siblings is a document with a non-deterministic date and size. Splitting text rows
and filename rows across two activities would also mean computing the same metadata
twice per chunk.
"""

from typing import List
from time import perf_counter, time_ns
from tasks.signal_storage import (
    UNSCANNED_TEXT, has_current_scan, read_signal_pages, page_clusters, write_clusters, remove_old_clusters)
from tasks.red_flags import load_calibration
from temporalio import activity
import logging
import os
from .string_term_encodings import get_string_term_ids, get_string_term_ids_by_field, hash_string_to_uint63
from tasks.plan_utils import clean_text
from database.clickhouse import get_collection_client, insert_durable
from database.manticore import (
    DATE_UNKNOWN,
    DOCUMENT_COLUMNS,
    bind_manticore_sql,
    indexed_text,
    manticore_execute,
    shard_table_from_name,
)
from .params import (
    BuildEmailGraphParams,
    BuildVfsNodesParams,
    IndexShardParams,
    IndexedTextResult,
    CompactCollectionShardsParams,
    RefreshDocumentLocationsParams,
    RefreshDocumentLocationsResult,
    ResolveCanonicalFileTypeParams,
)
from tasks.heartbeat import with_heartbeat, stop_if_worker_is_stopping
from tasks.text_sources import OCR_PREFIX, fetch_text_batch, plan_text_batches, indexed_preparation_text
from tasks.P0_scan_disk.mime_type_mapper import coarse_file_type
from tasks.regex_entities import (
    FACET_BY_ENTITY_TYPE,
    FACET_FIELDS,
    MENTIONED_DATE_TYPE,
    mentioned_days,
    money_bucket_from_value_json,
)
log = logging.getLogger(__name__)


INDEX_ROW_CHUNK_SIZE = 512
INDEX_STATEMENT_MAX_BYTES = 4 * 1024 * 1024
INDEX_STATEMENT_MAX_ROWS = 128
INDEX_RECEIPT_BATCH_ROWS = 512
# Manticore 14.1.0 defaults to a 128 MiB max packet. Leave room for framing.
INDEX_ROW_MAX_BYTES = 127 * 1024 * 1024


def union_entities_by_segment(entity_rows):
    """Group `entity_hit` rows into `{(hash, extracted_by, page_id): {type: [values]}}`.

    **Union across NER providers, not last-wins.** `entity_hit` is keyed by
    `(…, page_id, nlp_model, entity_type)`, so one segment has one row per provider per
    type. Assigning instead of merging keeps whichever row the query happened to return
    last and silently discards the other provider's entities -- no error, no warning,
    just fewer facets, in a stage whose output nobody diffs.

    Values are deduplicated (order-preserving) because the providers agree on most
    entities, and the same term id twice in a Manticore MVA inflates every facet count.

    Extracted from the activity so it can be tested without a live ClickHouse: this is
    the exact shape of bug that only shows up as "the numbers look a bit low".
    """
    entities_by_segment = {}
    for row in entity_rows:
        key = (row['file_hash'], row['extracted_by'], row['page_id'])
        bucket = entities_by_segment.setdefault(key, {})
        existing = bucket.get(row['entity_type'])
        if existing is None:
            bucket[row['entity_type']] = list(dict.fromkeys(row['entity_values']))
        else:
            seen = set(existing)
            existing.extend(v for v in row['entity_values'] if v not in seen and not seen.add(v))
    return entities_by_segment


def chunks(lst, n):
    for i in range(0, len(lst), n):
        yield lst[i:i + n]


def regex_facets_by_segment(regex_rows):
    """Group `regex_entity_hit` rows into the two things the index needs.

    Returns ``({(hash, extracted_by, page_id): {term_field: [value, ...]}}, {key:
    [day, ...]})``, which is the facet values per term field and the distinct days each
    segment mentions.

    Money is bucketed here rather than stored bucketed: 2 419 distinct amounts across
    twenty-five documents is not a facet and ten magnitude buckets per currency is, and
    keeping the amounts in ClickHouse is what lets a viewer show a bucket card containing
    its own amounts. The ladder lives in `tasks.regex_entities` so that the scan stage and
    this one cannot disagree about it.
    """
    facets: dict = {}
    days: dict = {}
    for row in regex_rows:
        key = (row['file_hash'], row['extracted_by'], row['page_id'])
        entity_type = row['entity_type']
        if entity_type == MENTIONED_DATE_TYPE:
            days[key] = mentioned_days(row['entity_values'] or [])
            continue
        field = FACET_BY_ENTITY_TYPE.get(entity_type)
        if field is None:
            # Stored and not indexed, by decision: `message_id` had 1 016 distinct values
            # in 1 057 hits, so there is no question a facet over it would answer.
            continue
        if entity_type == 'money':
            values = [
                bucket for bucket in (
                    money_bucket_from_value_json(payload)
                    for payload in (row['entity_value_json'] or [])
                ) if bucket
            ]
        else:
            values = list(row['entity_values'] or [])
        bucket = facets.setdefault(key, {}).setdefault(field.term_field, [])
        # A segment can hold rows from more than one entity type mapping to one field
        # only through a future rename, but deduplicating costs nothing and a repeated
        # term id in an MVA is a bucket counted twice.
        for value in values:
            if value not in bucket:
                bucket.append(value)
    return facets, days


#: The MVA columns of a pages row, in the order :func:`pages_replace_sql` writes them.
#: Manticore cannot bind an MVA, so each one is interpolated as a literal tuple built by
#: :func:`repr_manticore_tuple`, which is why they are listed apart from the scalars.
_MVA_COLUMNS = (
    'ner_per', 'ner_org', 'ner_loc', 'ner_misc',
    'file_types', 'file_mime_types', 'file_extensions', 'file_paths', 'dates',
    'email_from', 'email_to',
    're_email', 're_phone', 're_bank_account', 're_company_id', 're_money',
    're_crypto_wallet', 'mentioned_dates', 'language', 'red_flags',
)

#: The bound (non-MVA) columns of a pages row, in the same order.
_SCALAR_COLUMNS = (
    'collection_dataset', 'file_hash', 'extracted_by', 'page_id', 'page_text',
    'date_min', 'date_max', 'file_size_bytes', 'struct_flags', 'primary_filename',
    'mentioned_date_min', 'mentioned_date_max',
)


#: MVA columns that a shard table gets through the search schema step. A writer puts them on
#: the row only for a table that has them, as it does for `virus_hit`.
_OCR_MVA_COLUMNS = ('ocr_script', 'ocr_language')


def pages_replace_sql(pages_table: str, row: dict) -> str:
    """REPLACE INTO statement for one pages row.

    MVA values are interpolated as Manticore tuples (they cannot be bound parameters);
    a missing one renders as the empty MVA ``()`` rather than as ``None``. Every scalar
    is a bound parameter, in the order :func:`pages_replace_params` returns them.
    ``pages_table`` comes from ``shard_table_from_name`` (validated).
    """
    scalars = _row_scalars(row)
    mva_columns = _MVA_COLUMNS + tuple(name for name in _OCR_MVA_COLUMNS if name in row)
    columns = ', '.join(('id',) + scalars + mva_columns)
    placeholders = ', '.join(['%s'] * (1 + len(scalars)))
    mvas = ', '.join(row.get(name) or '()' for name in mva_columns)
    return f"""REPLACE INTO {pages_table} ({columns}) VALUES ({placeholders}, {mvas})"""


def pages_replace_params(collection_dataset: str, row: dict) -> tuple:
    """Bound parameters for :func:`pages_replace_sql`, in its column order.

    The placeholder list and the parameters are two halves of one statement written in
    two places; getting them out of step swaps ``file_size_bytes`` and ``struct_flags``,
    which is the same type, no error, and wrong data.
    """
    return (
        pages_row_id(collection_dataset, row['file_hash'], row['extracted_by'], row['page_id']),
    ) + tuple(row[name] for name in _row_scalars(row))


def _row_scalars(row: dict) -> tuple:
    """The scalar columns of a pages row. `virus_hit` is written only when the writer put
    it on the row, which it does only for a shard table that has the column, so a writer
    never fails on a table that the search schema step has not updated yet."""
    return _SCALAR_COLUMNS + (('virus_hit',) if 'virus_hit' in row else ()) + (('has_ocr_output',) if 'has_ocr_output' in row else ())


def pages_row_id(collection_dataset: str, file_hash: str, extracted_by: str, page_id: int) -> int:
    """Deterministic Manticore row id for one pages row. Enables REPLACE INTO."""
    return hash_string_to_uint63(f"{collection_dataset}|{file_hash}|{extracted_by}|{page_id}")


#: Bound columns of a vfs row, in the order :func:`vfs_replace_sql` writes them.
#: ``ancestor_keys`` is an MVA and is interpolated per row, same as the pages MVAs.
_VFS_SCALAR_COLUMNS = (
    "id",
    "collection_dataset",
    "container_hash",
    "node_key",
    "parent_key",
    "name",
    "path",
    "kind",
    "file_hash",
    "file_size_bytes",
    "depth",
    "subfolder_count",
)


def vfs_replace_sql(vfs_table: str, rows: list[dict]) -> tuple[str, tuple]:
    """One multi-row ``REPLACE INTO`` for a chunk of vfs nodes.

    ``ancestor_keys`` cannot be bound, so each row interpolates its MVA tuple
    literal. Every other column is a ``%s`` placeholder, flattened across the
    chunk, and goes through ``manticore_execute`` (never a raw cursor).
    """
    if not rows:
        raise ValueError("vfs_replace_sql needs at least one row")
    groups = []
    params: list = []
    for row in rows:
        ancestors = row.get("ancestor_keys") or "()"
        groups.append(f"(%s, %s, %s, %s, %s, {ancestors}, %s, %s, %s, %s, %s, %s, %s)")
        params.extend(row[name] for name in _VFS_SCALAR_COLUMNS)
    columns = (
        "id, collection_dataset, container_hash, node_key, parent_key, "
        "ancestor_keys, name, path, kind, file_hash, file_size_bytes, depth, subfolder_count"
    )
    return (
        f"REPLACE INTO {vfs_table} ({columns}) VALUES " + ", ".join(groups),
        tuple(params),
    )


#: Rows per keyset page of the stale scan, and the ``max_matches`` that page needs.
#: A bare ``SELECT`` returns Manticore's implicit ``LIMIT 20``, which would silently
#: reduce the stale sweep to an arbitrary twenty nodes out of the whole tree.
VFS_SCAN_PAGE = 1000


def vfs_scan_page_sql(vfs_table: str) -> str:
    """One keyset page of ``(id, node_key)``, ordered by id, bounded by ``max_matches``.

    Keyset rather than OFFSET: a deep offset needs ``max_matches`` to cover
    ``offset + page``, so paging a large tree that way costs more with every page.
    """
    return (
        f"SELECT id, node_key FROM {vfs_table} "
        "WHERE collection_dataset = %s AND id > %s "
        f"ORDER BY id ASC LIMIT {VFS_SCAN_PAGE} OPTION max_matches={VFS_SCAN_PAGE}"
    )


def _scan_indexed_vfs_rows(cur, vfs_table: str, collection_dataset: str) -> list:
    """Every indexed ``(id, node_key)`` of one dataset, a page at a time."""
    rows: list = []
    last_id = 0
    while True:
        cur.execute(vfs_scan_page_sql(vfs_table), (collection_dataset, last_id))
        page = cur.fetchall() or []
        if not page:
            return rows
        rows.extend(page)
        last_id = max(int(row[0]) for row in page)
        if len(page) < VFS_SCAN_PAGE:
            return rows


def vfs_stale_ids(indexed: list, current_keys: set[str]) -> list[int]:
    """Manticore row ids that differ from a current deterministic ``(id, node_key)`` pair."""
    expected_pairs = {
        (hash_string_to_uint63(node_key), node_key)
        for node_key in current_keys
    }
    stale: list[int] = []
    for row in indexed:
        row_id, node_key = row[0], row[1]
        if (int(row_id), node_key) not in expected_pairs:
            stale.append(int(row_id))
    return stale


def vfs_delete_ids_sql(vfs_table: str, ids: list[int]) -> str:
    """Delete exact index row IDs from a validated table name."""
    if not ids:
        raise ValueError("vfs_delete_ids_sql needs at least one id")
    return f"DELETE FROM {vfs_table} WHERE id IN ({','.join(str(int(i)) for i in ids)})"


PAGE_SCAN_SIZE = 1000


def _scan_indexed_page_rows(cur, pages_table: str, collection_dataset: str,
                            file_hashes: list[str]):
    """Read bounded pages of indexed identities for this writer's documents."""
    if not file_hashes:
        return
    placeholders = ", ".join(["%s"] * len(file_hashes))
    query = (
        f"SELECT id, file_hash FROM {pages_table} "
        f"WHERE collection_dataset = %s AND file_hash IN ({placeholders}) "
        f"AND id > %s ORDER BY id ASC LIMIT {PAGE_SCAN_SIZE} "
        f"OPTION max_matches={PAGE_SCAN_SIZE}"
    )
    last_id = 0
    while True:
        cur.execute(query, (collection_dataset, *file_hashes, last_id))
        page = [(int(row_id), file_hash) for row_id, file_hash in cur.fetchall()]
        if not page:
            return
        last_id = page[-1][0]
        yield page
        if len(page) < PAGE_SCAN_SIZE:
            return


def _delete_obsolete_index_pages(client, pages_table: str, collection_dataset: str,
                                 file_hashes: list[str], expected_ids: set[int]) -> set[str]:
    """Delete absent page identities after all replacement rows commit."""
    cur = client.cursor()
    affected: set[str] = set()
    for page in _scan_indexed_page_rows(cur, pages_table, collection_dataset, file_hashes):
        obsolete = [(row_id, file_hash) for row_id, file_hash in page
                    if row_id not in expected_ids]
        for group in chunks([row_id for row_id, _ in obsolete], 512):
            manticore_execute(client, vfs_delete_ids_sql(pages_table, group))
        affected.update(file_hash for _, file_hash in obsolete)
    return affected


def log_missing_ner_watermarks(collection_dataset: str, plan_hash: str,
                               missing_watermarks: int, text_segments: int) -> None:
    """Record one activity-level warning for segments without NER output."""
    if not missing_watermarks:
        return
    level = log.info if not (os.getenv("NER_URL") or "").strip() else log.warning
    level(
        "%s (plan %s): %d of %d segments have no nlp_processed watermark; "
        "indexed with empty entities",
        collection_dataset, plan_hash[:8], missing_watermarks, text_segments,
    )


def write_page_batches(client, table: str, collection_dataset: str,
                       rows: list[dict]) -> tuple[int, int]:
    """Write bounded page groups and return transaction count and encoded bytes."""
    prefix = None
    values: list[bytes] = []
    statement_bytes = 0
    transactions = 0
    encoded_bytes = 0

    def flush() -> None:
        nonlocal statement_bytes, transactions, encoded_bytes
        if not values:
            return
        statement = prefix + b" VALUES " + b", ".join(values)
        client.cmd_query(b"BEGIN")
        try:
            # The values are already bound. A second bind would treat corpus "%s"
            # as another placeholder.
            client.cmd_query(statement)
            client.cmd_query(b"COMMIT")
        except BaseException:
            try:
                client.cmd_query(b"ROLLBACK")
            except Exception:
                log.exception("Manticore rollback failed")
            raise
        transactions += 1
        encoded_bytes += len(statement)
        values.clear()
        statement_bytes = 0

    from database.manticore import table_has_column
    virus_column = table_has_column(table, 'virus_hit')
    ocr_columns = table_has_column(table, 'ocr_script')
    presence_column = table_has_column(table, 'has_ocr_output')
    for row in rows:
        if not presence_column:
            row.pop('has_ocr_output', None)
        if not virus_column:
            row.pop('virus_hit', None)
        if not ocr_columns:
            for name in _OCR_MVA_COLUMNS:
                row.pop(name, None)
        encoded = bind_manticore_sql(
            client, pages_replace_sql(table, row),
            pages_replace_params(collection_dataset, row),
        )
        row_prefix, marker, row_values = encoded.partition(b" VALUES ")
        if not marker or not row_values:
            raise ValueError("Page REPLACE has no VALUES group")
        if prefix is None:
            prefix = row_prefix
        elif prefix != row_prefix:
            raise ValueError("Page REPLACE columns changed within one batch")
        row_bytes = len(prefix) + len(marker) + len(row_values)
        if row_bytes > INDEX_ROW_MAX_BYTES:
            raise ValueError(
                f"Page row exceeds Manticore row limit: {row_bytes} > "
                f"{INDEX_ROW_MAX_BYTES} bytes"
            )
        next_bytes = statement_bytes + len(row_values) + (2 if values else len(prefix) + len(marker))
        if values and (len(values) >= INDEX_STATEMENT_MAX_ROWS or
                       next_bytes > INDEX_STATEMENT_MAX_BYTES):
            flush()
            next_bytes = row_bytes
        values.append(row_values)
        statement_bytes = next_bytes
    flush()
    return transactions, encoded_bytes


@activity.defn
@with_heartbeat
def index_text_pages(params: IndexShardParams) -> list[str]:
    """Index the chunk's documents and return the committed hashes.

    The text writer of `IndexDatasetPlan` executions that scheduled it before
    :func:`index_text_pages_with_versions` existed. See :func:`write_text_pages`.
    """
    return write_text_pages(params).committed_hashes


@activity.defn
@with_heartbeat
def index_text_pages_with_versions(params: IndexShardParams) -> IndexedTextResult:
    """Index the chunk's documents and return the selected text versions that it read.

    ``IndexDatasetPlan`` stores the versions as index receipts in ``ocr_indexed_text``,
    and an OCR index target is complete when each current OCR segment has one. See
    :func:`write_text_pages`.
    """
    return write_text_pages(params)


@activity.defn
@with_heartbeat
def index_text_pages_with_receipts(params: IndexShardParams) -> list[str]:
    """Persist exact receipts after all text writes and cleanup complete.

    Return committed document hashes after every receipt insert reaches storage.
    Legacy activities retain their recorded result schemas.
    """
    result = write_text_pages(params)
    if result.ocr_text_versions:
        with get_collection_client(params.collectionname) as client:
            for batch in chunks(result.ocr_text_versions, INDEX_RECEIPT_BATCH_ROWS):
                stop_if_worker_is_stopping()
                insert_durable(
                    client, 'ocr_indexed_text',
                    [[params.collection_dataset, file_hash, extracted_by,
                      int(page_id), int(text_version)]
                     for file_hash, extracted_by, page_id, text_version in batch],
                    column_names=['collection_dataset', 'file_hash', 'extracted_by',
                                  'page_id', 'text_version'],
                )
    stop_if_worker_is_stopping()
    from temporalio.converter import PayloadConverter
    from temporalio.exceptions import ApplicationError
    from tasks.payload_guard import MAX_PAYLOAD_BYTES, PAYLOAD_TOO_LARGE, payload_size
    converter = activity.payload_converter() if activity.in_activity() else PayloadConverter.default
    result_bytes = payload_size(converter.to_payloads([result.committed_hashes])[0])
    if result_bytes > MAX_PAYLOAD_BYTES:
        raise ApplicationError(
            f"index_text_pages_with_receipts result holds {result_bytes} bytes, "
            f"above the {MAX_PAYLOAD_BYTES} byte limit",
            type=PAYLOAD_TOO_LARGE, non_retryable=True,
        )
    return result.committed_hashes


def _record_unscanned(params: IndexShardParams, hashes: list[str]) -> None:
    """Write one `P6_IndexTextPages` file error for each file that the writer skipped."""
    from tasks.P2_execute_plan.activities import RecordProcessingErrorsParams, record_processing_errors
    from tasks.P3_parse_files.parse_common import error_identity, source_execution_id

    run_id = activity.info().workflow_run_id if activity.in_activity() else ""
    source = source_execution_id(run_id or f"index-{params.plan_hash}", "P6.unscanned", 0)
    log.warning("%s (plan %s): %d files have no current signal scan and are not indexed: %s",
                params.collection_dataset, params.plan_hash[:8], len(hashes), ", ".join(hashes[:5]))
    record_processing_errors(RecordProcessingErrorsParams(collectionname=params.collectionname, errors=[{
        "collection_dataset": params.collection_dataset,
        "hash": file_hash,
        "task_name": "P6_IndexTextPages",
        "error_logs": UNSCANNED_TEXT,
        "workflow_run_id": run_id,
        "op_id": params.op_id,
        "error_identity": error_identity(source, "P6_IndexTextPages", params.collection_dataset, file_hash),
    } for file_hash in hashes]))


def write_text_pages(params: IndexShardParams) -> IndexedTextResult:
    """Index the chunk's documents into the shard's table: text rows and filename rows.

    Every row carries its document's metadata (:func:`document_metadata`), so the
    metadata is read once per chunk and both row kinds are written by one writer. See
    the module docstring.

    Rows are inserted by text batch, grouped by ``(collection_dataset, file_hash,
    page_id)`` within each batch. That
    ordering is what makes the duplicated metadata nearly free: the columnar engine picks
    a storage scheme per block, and a block whose rows all belong to one document holds
    one repeated value per metadata column. The writer places each document's filename
    before its first page and writes filename-only documents after all text batches.

    Returns hashes whose rows were written or removed after successful commits.
    ``IndexDatasetPlan`` records these in ``index_state``. A failed writer must
    never be counted by the shard ledger.

    The result holds exact versions of selected native PDF and OCR segments from `fetch_text_batch`.
    A version read after commit could be newer than indexed text. The writer does not read versions after commit.
    A failed writer returns no receipt.
    """
    collection_dataset: str = params.collection_dataset
    item_hashes: list[str] = params.hashes
    from tasks.P3_parse_files.pdf_parts import live_hashes
    with get_collection_client(params.collectionname) as client:
        item_hashes = sorted(live_hashes(client, collection_dataset, item_hashes))
    if not item_hashes:
        return IndexedTextResult()
    import dataclasses
    params = dataclasses.replace(params, hashes=item_hashes)

    plan_hash: str = params.plan_hash
    pages_table = shard_table_from_name(params.shard_name)
    from database.manticore import get_manticore_client

    metadata = document_metadata(params)
    write_version = time_ns()

    with get_collection_client(params.collectionname) as client:
        signal_marks, signal_hits = read_signal_pages(client, collection_dataset, item_hashes)
        # Plan each segment from its latest stored size.
        text_segments = client.query_arrow("""
            SELECT file_hash, extracted_by, page_id, argMax(text_bytes, version) AS text_bytes,
                   max(version) AS text_version
            FROM text_content
            WHERE collection_dataset = {collection_dataset:String}
            AND file_hash IN {item_hashes:Array(String)}
            GROUP BY file_hash, extracted_by, page_id
        """, {
            "collection_dataset": collection_dataset,
            "item_hashes": item_hashes
        }).to_pylist()
        unscanned = sorted({row['file_hash'] for row in text_segments
                            if not has_current_scan(row, signal_marks)}) if params.skip_unscanned else []
        if unscanned:
            # These files get no rows, receipts or index state. Their file error makes the
            # failed files step scan the text again and index it.
            item_hashes = [h for h in item_hashes if h not in unscanned]
            text_segments = [row for row in text_segments if row['file_hash'] not in unscanned]
            for file_hash in unscanned:
                metadata.pop(file_hash, None)
        entity_rows = client.query_arrow("""
            SELECT file_hash, extracted_by, page_id, entity_type, entity_values
            FROM entity_hit
            WHERE collection_dataset = {collection_dataset:String}
            AND file_hash IN {item_hashes:Array(String)}
        """, {
            "collection_dataset": collection_dataset,
            "item_hashes": item_hashes
        }).to_pylist()
        processed_rows = client.query_arrow("""
            SELECT file_hash, extracted_by, page_id
            FROM nlp_processed
            WHERE collection_dataset = {collection_dataset:String}
            AND file_hash IN {item_hashes:Array(String)}
        """, {
            "collection_dataset": collection_dataset,
            "item_hashes": item_hashes
        }).to_pylist()
        # The regex scanner's values. `argMax(..., rule_set_version)` rather than FINAL:
        # two rule sets' rows for one segment coexist by design, and only the newest is
        # indexed: indexing both would put a value the current rules no longer accept
        # into the facet beside one they do.
        regex_rows = client.query_arrow("""
            SELECT file_hash, extracted_by, page_id, entity_type,
                   latest.1 AS entity_values, latest.2 AS entity_value_json
            FROM (
                SELECT file_hash, extracted_by, page_id, entity_type,
                       argMax((entity_values, entity_value_json), rule_set_version) AS latest
                FROM regex_entity_hit FINAL
                WHERE collection_dataset = {collection_dataset:String}
                AND file_hash IN {item_hashes:Array(String)}
                GROUP BY file_hash, extracted_by, page_id, entity_type
            )
        """, {
            "collection_dataset": collection_dataset,
            "item_hashes": item_hashes
        }).to_pylist()

    processed_keys = {(row['file_hash'], row['extracted_by'], row['page_id']) for row in processed_rows}

    entities_by_segment = union_entities_by_segment(entity_rows)
    ner_values = set()
    for row in entity_rows:
        ner_values.update(row['entity_values'])

    regex_facets, mentioned_by_segment = regex_facets_by_segment(regex_rows)
    fields = {
        field.term_field: {value for segment in regex_facets.values()
                           for value in segment.get(field.term_field, ())}
        for field in FACET_FIELDS
    }
    fields['ner'] = ner_values
    fields['red_flags'] = set(load_calibration()['categories'])
    term_ids = get_string_term_ids_by_field(params.collectionname, collection_dataset, fields)
    ner_ids = term_ids.pop('ner')
    red_flag_ids = term_ids.pop("red_flags")
    regex_ids = term_ids

    missing_watermarks = 0
    text_batches = plan_text_batches([
        ((row['file_hash'], row['extracted_by'], row['page_id']), int(row['text_bytes']))
        for row in sorted(text_segments, key=lambda row: (
            row['file_hash'], row['page_id'], row['extracted_by']))
    ])
    written_hashes = set()
    filename_hashes = set()
    receipts = set()
    expected_ids = {
        pages_row_id(collection_dataset, row['file_hash'], row['extracted_by'], row['page_id'])
        for row in text_segments
    }
    expected_ids.update(
        pages_row_id(collection_dataset, file_hash, FILENAME_EXTRACTED_BY, FILENAME_PAGE_ID)
        for file_hash, document in metadata.items() if document['basenames']
    )

    def filename_row(file_hash):
        document = metadata[file_hash]
        row = dict(document)
        row.update({
            'collection_dataset': collection_dataset,
            'file_hash': file_hash,
            'extracted_by': FILENAME_EXTRACTED_BY,
            'page_id': FILENAME_PAGE_ID,
            'page_text': "\n".join(document['basenames']),
        })
        return row

    def write_rows(client, rows):
        rows.sort(key=lambda row: (row['collection_dataset'], row['file_hash'],
                                   row['page_id'], row['extracted_by']))
        started = perf_counter()
        transactions, encoded_bytes = write_page_batches(
            client, pages_table, collection_dataset, rows)
        if rows:
            log.info(
                "%s (plan %s): Indexed %d rows into %s in %d transactions, "
                "%d encoded bytes, %.3f write seconds",
                collection_dataset, plan_hash[:8], len(rows), pages_table,
                transactions, encoded_bytes, perf_counter() - started,
            )
        rows.clear()

    with get_manticore_client() as manticore_client:
      for text_batch in text_batches:
        with get_collection_client(params.collectionname) as client:
            text_content = fetch_text_batch(client, collection_dataset, text_batch)
        rows = []
        clusters = []
        for row in text_content:
            file_hash = row['file_hash']
            if indexed_preparation_text(row['extracted_by']):
                receipts.add((file_hash, row['extracted_by'], int(row['page_id']),
                              int(row['text_version'])))
            if file_hash not in filename_hashes:
                document = metadata.get(file_hash)
                if document and document['basenames']:
                    rows.append(filename_row(file_hash))
                filename_hashes.add(file_hash)
            key = (row['file_hash'], row['extracted_by'], row['page_id'])
            if key not in processed_keys:
                # Running out of order: the NLP stage has no watermark for this
                # segment (and will have recorded its own error). A missing entity
                # list must not block search - index with empty entity MVAs.
                missing_watermarks += 1
                segment_entities = {}
            else:
                segment_entities = entities_by_segment.get(key, {})
            cleaned = clean_text(row['text'])
            scored = page_clusters(row, cleaned, signal_marks, signal_hits, write_version)
            clusters.extend(scored)
            page = dict(metadata.get(row['file_hash']) or empty_document_metadata())
            page.update({
                'collection_dataset': row['collection_dataset'],
                'file_hash': row['file_hash'],
                'extracted_by': row['extracted_by'],
                'page_id': row['page_id'],
                'page_text': indexed_text(cleaned),
                'red_flags': repr_manticore_tuple(sorted({red_flag_ids[cluster['category']] for cluster in scored})),
            })
            for entity_type in ("PER", "ORG", "LOC", "MISC"):
                field_name = f"ner_{entity_type.lower()}"
                field_values = [ner_ids[value] for value in segment_entities.get(entity_type, [])]
                page[field_name] = repr_manticore_tuple(field_values)

            segment_regex = regex_facets.get(key, {})
            for field in FACET_FIELDS:
                ids = regex_ids[field.term_field]
                page[field.column] = repr_manticore_tuple(
                    [ids[value] for value in segment_regex.get(field.term_field, ())
                     if value in ids]
                )
            days = mentioned_by_segment.get(key, [])
            page['mentioned_dates'] = repr_manticore_tuple(days)
            # A segment that mentions no date carries the unknown sentinel, exactly as an
            # undated document does on `date_min`/`date_max`: the columns exist to measure
            # the histogram's domain, and a zero there would put every such segment on
            # 1970-01-01.
            page['mentioned_date_min'] = days[0] if days else DATE_UNKNOWN
            page['mentioned_date_max'] = days[-1] if days else DATE_UNKNOWN
            rows.append(page)
        del text_content
        written_hashes.update(row['file_hash'] for row in rows)
        with get_collection_client(params.collectionname) as client:
            write_clusters(client, clusters)
        write_rows(manticore_client, rows)
        row = None
        page = None

      rows = []
      for file_hash, document in metadata.items():
        if file_hash not in filename_hashes and document['basenames']:
            rows.append(filename_row(file_hash))
      written_hashes.update(row['file_hash'] for row in rows)
      write_rows(manticore_client, rows)

      written_hashes.update(_delete_obsolete_index_pages(
          manticore_client, pages_table, collection_dataset, item_hashes, expected_ids,
      ))

    if item_hashes:
        with get_collection_client(params.collectionname) as client:
            remove_old_clusters(client, collection_dataset, item_hashes, write_version)
    if unscanned:
        _record_unscanned(params, unscanned)

    log_missing_ner_watermarks(
        collection_dataset, plan_hash, missing_watermarks, len(text_segments),
    )

    return IndexedTextResult(
        committed_hashes=sorted(written_hashes),
        ocr_text_versions=sorted(r for r in receipts if r[0] in written_hashes),
    )


@activity.defn
@with_heartbeat
def refresh_stale_document_locations(
    params: RefreshDocumentLocationsParams,
) -> RefreshDocumentLocationsResult:
    """Rewrite page rows for documents whose folder, language or OCR attributes are stale.

    Rebuilds no shard tables and does not run extraction, OCR, or embedding.
    Vectors stay as they are. Callers rebuild ClickHouse `vfs_nodes` first so
    the closures this reads are current.
    """
    from .location_refresh import (
        load_shard_assignments,
        list_stale_location_hashes,
        rewrite_page_locations,
    )

    selected, indexed_count, mechanism = list_stale_location_hashes(
        params.collectionname, params.collection_dataset, params.item_hashes,
    )
    assignments = load_shard_assignments(
        params.collectionname, params.collection_dataset,
    )
    refreshed = rewrite_page_locations(
        params.collectionname, params.collection_dataset, selected, assignments,
    )
    return RefreshDocumentLocationsResult(
        collectionname=params.collectionname,
        collection_dataset=params.collection_dataset,
        indexed_documents=indexed_count,
        affected_count=len(selected),
        refreshed_count=len(refreshed),
        mechanism=mechanism,
    )


def document_languages(client, collection_dataset: str,
                       item_hashes: list[str] | None = None) -> dict[str, list[str]]:
    """The language codes indexed for each document, by file hash.

    A document's languages come from its parsed sources. `raw_text` decides only when it
    is the file's only source: for an email it holds the MIME headers, and a long
    recipient list there can classify as another language than the body. A document
    whose parsed sources are all undetermined has no language. `item_hashes` limits the
    read, and `None` reads the whole dataset.
    """
    hash_filter = " AND file_hash IN {hashes:Array(String)}" if item_hashes is not None else ""
    parameters = {"ds": collection_dataset}
    if item_hashes is not None:
        parameters["hashes"] = item_hashes
    rows = client.query(f"""
        SELECT file_hash,
            if(countIf(extracted_by != 'raw_text') > 0,
               groupUniqArrayIf(language, extracted_by != 'raw_text' AND language NOT IN ('und', '')),
               groupUniqArrayIf(language, language NOT IN ('und', ''))) AS languages
        FROM (
            SELECT file_hash, extracted_by, page_id, argMax(language, version) AS language
            FROM text_content WHERE collection_dataset = {{ds:String}}{hash_filter}
            GROUP BY file_hash, extracted_by, page_id)
        GROUP BY file_hash HAVING length(languages) > 0
    """, parameters=parameters).result_rows
    return {file_hash: list(languages) for file_hash, languages in rows}


def document_ocr_presence(client, collection_dataset: str, item_hashes: list[str] | None = None) -> dict[str, int]:
    """Return unknown 0, published absent 1, or published present 2."""
    limit = " AND hash IN {hashes:Array(String)}" if item_hashes is not None else ""
    rows = client.query(
        "SELECT hash, argMax(has_ocr_output, revision) FROM automatic_ocr_plans FINAL "
        "WHERE collection_dataset = {cd:String} AND state IN ('published', 'applied')" + limit + " GROUP BY hash",
        parameters={"cd": collection_dataset, "hashes": item_hashes or []}).result_rows
    return {h: 2 if int(present) else 1 for h, present in rows}


def document_ocr_attributes(client, collection_dataset: str, item_hashes: list[str] | None = None
                            ) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """The detected OCR scripts and languages of each document, by file hash.

    Each distinct value of a page with text counts. `item_hashes` limits the read, and
    `None` reads the whole dataset.
    """
    hash_filter = " AND hash IN {hashes:Array(String)}" if item_hashes is not None else ""
    parameters = {"ds": collection_dataset}
    if item_hashes is not None:
        parameters["hashes"] = item_hashes
    rows = client.query(f"""
        SELECT hash, groupUniqArrayIf(script, script != ''),
            groupUniqArrayIf(language, language NOT IN ('und', ''))
        FROM ocr_detection FINAL
        WHERE collection_dataset = {{ds:String}} AND has_text = 1{hash_filter}
        GROUP BY hash
    """, parameters=parameters).result_rows
    return ({h: list(scripts) for h, scripts, _ in rows if scripts},
            {h: list(languages) for h, _, languages in rows if languages})


def primary_filename(basenames) -> str:
    """The result-card title and the "sort by name" key.

    First of the document's distinct basenames under a case-folded ordering: one document
    can sit at several paths, and the title must depend neither on which row the query
    happened to return first nor on how a twin path spells its case. NFKC so that a
    full-width or decomposed filename sorts next to its ASCII twin rather than after every
    other name.

    The name keeps its ORIGINAL CASE, because this string is what the result card and the
    file-browser link display and `/README` is not called `readme`. Nothing downstream
    needs it folded: filename MATCHING goes through the full-text ``filename_index`` pages
    row, which is case-insensitive by tokenisation, and the name SORT is case-insensitive
    because Manticore compares string attributes under ``libc_ci``.
    """
    import unicodedata
    normalised = sorted(
        (unicodedata.normalize("NFKC", name) for name in basenames if name),
        key=lambda name: (name.casefold(), name),
    )
    return normalised[0] if normalised else ""


def empty_document_metadata() -> dict:
    """The metadata of a document nothing is known about.

    Every column is non-nullable in Manticore, so "nothing known" needs values rather
    than omitted columns: empty MVAs, the two unknown sentinels, and an empty title. A
    text segment whose document has no `file_types` row still has to be searchable, and
    it must not carry a date or a size it does not have.
    """
    from database.manticore import DATE_UNKNOWN, SIZE_UNKNOWN

    row = {name: repr_manticore_tuple([]) for name in DOCUMENT_COLUMNS
           if name not in ('date_min', 'date_max', 'file_size_bytes', 'struct_flags',
                           'primary_filename', 'virus_hit', 'has_ocr_output')}
    row.update({
        'date_min': DATE_UNKNOWN,
        'date_max': DATE_UNKNOWN,
        'file_size_bytes': SIZE_UNKNOWN,
        'struct_flags': 0,
        'virus_hit': 0,
        'has_ocr_output': 0,
        'primary_filename': "",
        # Per segment rather than per document, so a document nothing is known about
        # supplies the "mentions nothing" state and each segment overwrites it.
        'mentioned_date_min': DATE_UNKNOWN,
        'mentioned_date_max': DATE_UNKNOWN,
        'basenames': [],
    })
    return row


#: The container nodes whose file is one of a set of container hashes. The inner read has no
#: FINAL, so it reads `kind` and `file_hash` and no sort key. FINAL then resolves only the
#: node keys that it found, and the outer conditions apply to the newest row of each key.
CONTAINER_NODES_SQL = """
    SELECT container_hash, path, kind, file_hash
    FROM vfs_nodes FINAL
    WHERE collection_dataset = {collection_dataset:String}
    AND node_key IN (
        SELECT node_key FROM vfs_nodes
        WHERE collection_dataset = {collection_dataset:String}
        AND kind = 'container' AND file_hash IN {hashes:Array(String)}
    )
    AND kind = 'container' AND file_hash IN {hashes:Array(String)}
"""


def read_container_parents(client, collection_dataset: str, container_hashes) -> dict[str, list[tuple[str, str]]]:
    """The `container_parents` map of the containers above `container_hashes`.

    One read for each container level: the nodes of the containers of one level give the
    containers of the next level. A container that sits at several paths gives every path.
    The read stops at `MAX_ANCESTOR_DEPTH` levels, where `ancestor_node_keys` stops, and a
    container that holds itself is read once.
    """
    from .vfs_nodes import MAX_ANCESTOR_DEPTH, container_parents_from_nodes
    parents: dict[str, list[tuple[str, str]]] = {}
    frontier = sorted({value for value in container_hashes if value})
    for _level in range(MAX_ANCESTOR_DEPTH):
        if not frontier:
            break
        found = container_parents_from_nodes(client.query_arrow(
            CONTAINER_NODES_SQL, {"collection_dataset": collection_dataset, "hashes": frontier}).to_pylist())
        for value in frontier:
            parents[value] = found.get(value, [])
        frontier = sorted({parent for values in found.values() for parent, _path in values
                           if parent and parent not in parents})
    return {value: paths for value, paths in parents.items() if paths}


def document_metadata(params: IndexShardParams) -> dict[str, dict]:
    """The chunk's per-document metadata, keyed by ``file_hash``.

    One ClickHouse read per source, all FINAL, joined in Python rather than in one
    monster JOIN: the sources have wildly different cardinalities (one `file_types` row
    per document, N `vfs_files` rows, M `document_dates` rows, K `email_addresses` rows)
    and joining them server-side multiplies the rows before it groups them.

    Each value is a ready-to-write row fragment (MVAs already rendered as Manticore
    tuples) plus ``basenames``, which is the text of the document's
    ``filename_index`` row. Documents are keyed by hash and NOT restricted to those with
    a `file_types` row, because a document known only to `vfs_files` still has a
    filename, a size and a folder to be filtered by.
    """
    from database.enum_wire import ROLE_DEFAULT, ROLE_ORDINALS, enum_from_wire

    from .vfs_nodes import (
        STRUCT_FLAG_EMAIL_HAS_ATTACHMENTS,
        STRUCT_FLAG_TRUNCATED_ANCESTRY,
        ancestor_node_keys,
    )

    collection_dataset: str = params.collection_dataset
    plan_hash: str = params.plan_hash
    item_hashes: list[str] = params.hashes

    with get_collection_client(params.collectionname) as client:
        # The coarse type and the MIME come from `file_type_canonical`, one value each,
        # which is what makes the file-type facet single-valued per document: a .docx
        # used to appear under `doc` AND `archive` because the union of five disagreeing
        # detectors went straight into the index. The losing detections are not lost --
        # they are on `file_type_canonical.losers` and in `file_types`, both of which the
        # raw metadata tab still shows.
        #
        # Extensions stay a union: a document reachable under several names has all of
        # them, and none of them is wrong.
        raw_metadatas = client.query_arrow("""
            SELECT c.hash AS hash,
                    [c.file_type] AS file_types,
                    if(c.mime_type = '', [], [c.mime_type]) AS mime_types,
                    e.extensions AS extensions
            FROM (
                SELECT hash, file_type, mime_type FROM file_type_canonical FINAL
                WHERE collection_dataset = {collection_dataset:String}
                AND hash IN {item_hashes:Array(String)}
            ) AS c
            LEFT JOIN (
                SELECT hash, arrayDistinct(arrayFlatten(groupArray(extensions))) AS extensions
                FROM file_types FINAL
                WHERE collection_dataset = {collection_dataset:String}
                AND hash IN {item_hashes:Array(String)}
                GROUP BY hash
            ) AS e ON e.hash = c.hash
        """, {
            "collection_dataset": collection_dataset,
            "item_hashes": item_hashes
        }).to_pylist()

        # The fallback for a document with no canonical row. Without it such a document
        # produces no metadata row at all and is indexed with `empty_document_metadata()`,
        # losing its file type, its MIME and its extensions together, which is what an
        # empty File types facet looks like from the outside.
        #
        # The union is the pre-canonical behaviour and puts a document under every type a
        # detector claimed, so it is worse than one definitive answer and better than
        # none. It logs at WARNING naming the hashes: a fallback nobody can see is a bug
        # that hides.
        uncanonicalised = sorted(set(item_hashes) - {row['hash'] for row in raw_metadatas})
        if uncanonicalised:
            log.warning(
                "%s (plan %s): %d documents have no file_type_canonical row and are "
                "falling back to the union of their detections: %s",
                collection_dataset, plan_hash[:8], len(uncanonicalised),
                ", ".join(uncanonicalised[:10]),
            )
            for row in client.query_arrow("""
                SELECT hash,
                        arrayDistinct(arrayFlatten(groupArray(mime_type))) AS mime_types,
                        arrayDistinct(arrayFlatten(groupArray(extensions))) AS extensions
                FROM file_types FINAL
                WHERE collection_dataset = {collection_dataset:String}
                AND hash IN {uncanonicalised:Array(String)}
                GROUP BY hash
            """, {
                "collection_dataset": collection_dataset,
                "uncanonicalised": uncanonicalised,
            }).to_pylist():
                mimes = [m for m in (row['mime_types'] or []) if m]
                raw_metadatas.append({
                    "hash": row['hash'],
                    # The coarse type is computed here rather than in SQL: the mapping is
                    # a Python table, and a second spelling of it in a query would drift
                    # from the one every other reader uses.
                    "file_types": sorted({coarse_file_type(m) for m in mimes}),
                    "mime_types": mimes,
                    "extensions": [e for e in (row['extensions'] or []) if e],
                })

        vfs_rows = client.query_arrow("""
            SELECT hash, container_hash, path, file_size_bytes
            FROM vfs_files FINAL
            WHERE collection_dataset = {collection_dataset:String}
            AND hash IN {item_hashes:Array(String)}
        """, {
            "collection_dataset": collection_dataset,
            "item_hashes": item_hashes
        }).to_pylist()

        date_rows = client.query_arrow("""
            SELECT hash, date
            FROM document_dates FINAL
            WHERE collection_dataset = {collection_dataset:String}
            AND hash IN {item_hashes:Array(String)}
        """, {
            "collection_dataset": collection_dataset,
            "item_hashes": item_hashes
        }).to_pylist()

        address_rows = client.query_arrow("""
            SELECT email_hash, toString(role) AS role, address
            FROM email_addresses FINAL
            WHERE collection_dataset = {collection_dataset:String}
            AND email_hash IN {item_hashes:Array(String)}
        """, {
            "collection_dataset": collection_dataset,
            "item_hashes": item_hashes
        }).to_pylist()

        # Which of these documents are emails, and which hashes are containers at all.
        # `email_has_attachments` is "is an email AND is a container", so both are needed.
        email_hashes = {
            row['email_hash'] for row in client.query_arrow("""
                SELECT email_hash FROM emails FINAL
                WHERE collection_dataset = {collection_dataset:String}
                AND email_hash IN {item_hashes:Array(String)}
            """, {
                "collection_dataset": collection_dataset,
                "item_hashes": item_hashes
            }).to_pylist()
        }
        container_hashes_in_use = {
            row['container_hash'] for row in client.query_arrow("""
                SELECT DISTINCT container_hash FROM vfs_files FINAL
                WHERE collection_dataset = {collection_dataset:String}
                AND container_hash IN {item_hashes:Array(String)}
            """, {
                "collection_dataset": collection_dataset,
                "item_hashes": item_hashes
            }).to_pylist()
        }

        # The container nodes above this chunk's documents, for the multi-parent closure.
        # The activity reads them and does not keep them, so the next activity reads the
        # topology again after a rebuild of `vfs_nodes`.
        container_parents = read_container_parents(
            client, collection_dataset, [row['container_hash'] for row in vfs_rows])

    with get_collection_client(params.collectionname) as client:
        presence_by_hash = document_ocr_presence(client, collection_dataset, item_hashes)
        languages_by_hash = document_languages(client, collection_dataset, item_hashes)
        ocr_scripts_by_hash, ocr_languages_by_hash = document_ocr_attributes(
            client, collection_dataset, item_hashes)

    vfs_by_hash: dict[str, list[dict]] = {}
    for row in vfs_rows:
        vfs_by_hash.setdefault(row['hash'], []).append(row)
    dates_by_hash: dict[str, set[int]] = {}
    for row in date_rows:
        dates_by_hash.setdefault(row['hash'], set()).add(int(row['date']))
    from_by_hash: dict[str, set[str]] = {}
    to_by_hash: dict[str, set[str]] = {}
    for row in address_rows:
        # `role` is an Enum8 and arrives as an ORDINAL through arrow unless the query
        # says `toString`. Both belts are done up here: the SELECT above asks for the
        # name, and this normalises whatever arrives. Comparing the raw value to `'from'`
        # is always false for an ordinal, does not raise, and files every sender as a
        # recipient: which is how the whole corpus ended up with an empty sender field.
        role = enum_from_wire(row['role'], ROLE_ORDINALS, ROLE_DEFAULT)
        bucket = from_by_hash if role == 'from' else to_by_hash
        bucket.setdefault(row['email_hash'], set()).add(row['address'])

    file_types_by_hash = {item['hash']: item for item in raw_metadatas}
    items = []
    all_filetypes: set[str] = set()
    all_mime_types: set[str] = set()
    all_extensions: set[str] = set()
    all_node_keys: set[str] = set()
    all_addresses: set[str] = set()
    for file_hash in sorted(set(file_types_by_hash) | set(vfs_by_hash)):
        item = file_types_by_hash.get(
            file_hash, {'hash': file_hash, 'file_types': [], 'mime_types': [], 'extensions': []}
        )
        rows = vfs_by_hash.get(file_hash, [])
        node_keys, truncated = ancestor_node_keys(
            collection_dataset,
            [(row['container_hash'] or '', row['path']) for row in rows],
            container_parents,
        )
        if truncated:
            log.warning(
                "%s (plan %s): ancestor closure truncated for %s; struct_flags records it",
                collection_dataset, plan_hash[:8], file_hash,
            )
        addresses = from_by_hash.get(file_hash, set()) | to_by_hash.get(file_hash, set())
        items.append((item, rows, node_keys, truncated))
        all_filetypes.update(item['file_types'])
        all_mime_types.update(item['mime_types'])
        all_extensions.update(item['extensions'])
        all_node_keys.update(node_keys)
        all_addresses.update(addresses)

    term_ids = get_string_term_ids_by_field(params.collectionname, collection_dataset, {
        'filetype': all_filetypes, 'mime_type': all_mime_types, 'extension': all_extensions,
        'vfs_node': all_node_keys, 'email_address': all_addresses,
        'language': {code for codes in languages_by_hash.values() for code in codes},
        'ocr_script': {name for names in ocr_scripts_by_hash.values() for name in names},
        'ocr_language': {code for codes in ocr_languages_by_hash.values() for code in codes},
    })
    filetype_ids = term_ids['filetype']
    mime_type_ids = term_ids['mime_type']
    extension_ids = term_ids['extension']
    node_key_ids = term_ids['vfs_node']
    address_ids = term_ids['email_address']
    language_ids = term_ids['language']
    ocr_script_ids = term_ids['ocr_script']
    ocr_language_ids = term_ids['ocr_language']

    from database.manticore import DATE_UNKNOWN, SIZE_UNKNOWN

    # The effective antivirus verdict (`scan_virus.effective_verdicts`).
    from tasks.P3_parse_files.scan_virus import effective_verdicts
    with get_collection_client(params.collectionname) as client:
        infected = {h for h, v in effective_verdicts(client, [item['hash'] for item, *_ in items]).items()
                    if v['verdict'] == 'infected'}

    metadata: dict[str, dict] = {}
    for item, rows, node_keys, truncated in items:
        file_hash = item['hash']
        dates = sorted(dates_by_hash.get(file_hash, ()))
        # `max` over the paths is defensive: they are the same content so the sizes
        # agree, but a stale row must not shrink the document.
        sizes = [int(row['file_size_bytes']) for row in rows if row['file_size_bytes'] is not None]
        struct_flags = 0
        if truncated:
            struct_flags |= STRUCT_FLAG_TRUNCATED_ANCESTRY
        if file_hash in email_hashes and file_hash in container_hashes_in_use:
            struct_flags |= STRUCT_FLAG_EMAIL_HAS_ATTACHMENTS
        basenames = sorted({os.path.basename(row['path']) for row in rows if row['path']})
        metadata[file_hash] = {
            "has_ocr_output": presence_by_hash.get(file_hash, 0),
            "language": repr_manticore_tuple(sorted(language_ids[code] for code in languages_by_hash.get(file_hash, []))),
            "ocr_script": repr_manticore_tuple(sorted(ocr_script_ids[name] for name in ocr_scripts_by_hash.get(file_hash, []))),
            "ocr_language": repr_manticore_tuple(sorted(ocr_language_ids[code] for code in ocr_languages_by_hash.get(file_hash, []))),
            "file_types": repr_manticore_tuple([filetype_ids[ft] for ft in item['file_types']]),
            "file_mime_types": repr_manticore_tuple([mime_type_ids[mt] for mt in item['mime_types']]),
            "file_extensions": repr_manticore_tuple([extension_ids[ext] for ext in item['extensions']]),
            "file_paths": repr_manticore_tuple(sorted(node_key_ids[k] for k in node_keys)),
            "dates": repr_manticore_tuple(dates),
            "date_min": dates[0] if dates else DATE_UNKNOWN,
            "date_max": dates[-1] if dates else DATE_UNKNOWN,
            "file_size_bytes": max(sizes) if sizes else SIZE_UNKNOWN,
            "struct_flags": struct_flags,
            "virus_hit": 1 if file_hash in infected else 0,
            "primary_filename": primary_filename(basenames),
            "email_from": repr_manticore_tuple(
                sorted(address_ids[a] for a in from_by_hash.get(file_hash, ()))
            ),
            "email_to": repr_manticore_tuple(
                sorted(address_ids[a] for a in to_by_hash.get(file_hash, ()))
            ),
            # Mentioned dates are per SEGMENT, not per document, so what belongs here is
            # the "no dates mentioned" state that the page loop then overwrites for the
            # segments that do. The synthetic filename row keeps it, correctly: a list of
            # filenames mentions nothing.
            "mentioned_date_min": DATE_UNKNOWN,
            "mentioned_date_max": DATE_UNKNOWN,
            # Not a column: the text of the document's `filename_index` row.
            #
            # **Only ever real basenames.** They come from `vfs_files` paths and never
            # from `text_content`, which is what keeps the filename row immune to the
            # base64/XPM junk that contaminated page text. Folder names are deliberately
            # NOT in it: they go through the `<coll>_vfs` structure index, where a folder
            # is one row rather than one row per document under it.
            "basenames": basenames,
        }
    return metadata


#: `extracted_by` of the synthetic pages row that carries a document's filenames, and
#: the `page_id` it uses. NOT a real page: every consumer of the pages table has to
#: exclude it explicitly, and `test_filename_row_excluded` enumerates them.
FILENAME_EXTRACTED_BY = 'filename_index'
FILENAME_PAGE_ID = -1


#: Compaction thresholds, read from ``SHOW TABLE <t> STATUS``. Re-ingesting a document
#: leaves its old rows dead in place, and every write batch adds a chunk; both accumulate
#: silently, and both are what compaction reclaims. Measured on a live corpus: a table at
#: 75 % killed lost 58 % of its disk, one at 26 % lost 32 %.
OPTIMIZE_KILLED_RATE_PERCENT = 20.0
OPTIMIZE_DISK_CHUNKS = 12


def should_optimize(status: dict) -> bool:
    """Whether a shard table is worth compacting, from its ``SHOW TABLE … STATUS``.

    ``killed_rate`` is reported as a percentage STRING (``'34.22%'``), which is why it
    is parsed rather than compared: read as a fraction it is 34, and every table looks
    like it needs compacting forever.
    """
    killed = str(status.get('killed_rate', '0')).strip().rstrip('%')
    try:
        killed_rate = float(killed)
    except ValueError:
        killed_rate = 0.0
    try:
        disk_chunks = int(status.get('disk_chunks', 0))
    except (TypeError, ValueError):
        disk_chunks = 0
    return killed_rate > OPTIMIZE_KILLED_RATE_PERCENT or disk_chunks > OPTIMIZE_DISK_CHUNKS


@activity.defn
@with_heartbeat
def compact_collection_shards(params: CompactCollectionShardsParams) -> list[str]:
    """Submit eligible page-table merges and return their table names."""
    from database.manticore import get_manticore_client, shard_table_from_name

    with get_collection_client(params.collectionname) as client:
        shards = client.query("""
            SELECT shard_name FROM manticore_shards FINAL
            WHERE NOT {closed_only:Bool} OR is_open = 0
            ORDER BY shard_index
        """, parameters={"closed_only": params.closed_only}).result_rows
    submitted = []
    with get_manticore_client() as cnx:
        for (shard_name,) in shards:
            table = shard_table_from_name(shard_name)
            cursor = cnx.cursor()
            cursor.execute(f"SHOW TABLE {table} STATUS")
            status = dict(cursor.fetchall())
            if str(status.get("optimizing", "0")) != "0" or not should_optimize(status):
                continue
            cursor.execute(f"OPTIMIZE TABLE {table} OPTION cutoff=1")
            submitted.append(table)
    message = f"Compaction was submitted for {len(submitted)} tables."
    log.info("[P6] %s %s", params.collectionname, message)
    if params.op_id:
        from database.operations import merge_detail
        merge_detail(params.op_id, compaction=message, compaction_submitted_tables=submitted)
    return submitted


@activity.defn
@with_heartbeat
def build_vfs_nodes(params: BuildVfsNodesParams) -> str:
    """Materialise one dataset's VFS tree into ClickHouse ``vfs_nodes``.

    Dataset-scoped and idempotent: it rebuilds the whole tree and REPLACEs it, because a
    plan only ever holds a slice of the dataset and a tree assembled slice by slice has
    holes wherever a parent arrived in a later plan than its child. It is cheap, one
    small row per node, no text.

    Runs before the per-shard writers: `document_metadata` reads this table to build
    each document's ancestor closure, and `index_vfs_structure` copies it into Manticore.
    Every row also carries its subtree file count and byte count, which the website reads
    from this table directly.
    """
    import pyarrow as pa

    from .vfs_nodes import build_node_rows

    collection_dataset: str = params.collection_dataset
    with get_collection_client(params.collectionname) as client:
        # FINAL on every one: all four are ReplacingMergeTrees, and a duplicate row here
        # becomes a duplicate node, which becomes a duplicate child in the tree sidebar.
        dir_rows = client.query_arrow("""
            SELECT container_hash, path FROM vfs_directories FINAL
            WHERE collection_dataset = {cd:String}
        """, {"cd": collection_dataset}).to_pylist()
        file_rows = client.query_arrow("""
            SELECT container_hash, path, hash, file_size_bytes FROM vfs_files FINAL
            WHERE collection_dataset = {cd:String}
        """, {"cd": collection_dataset}).to_pylist()
        archive_hashes = {
            r['archive_hash'] for r in client.query_arrow("""
                SELECT archive_hash FROM archives FINAL WHERE collection_dataset = {cd:String}
            """, {"cd": collection_dataset}).to_pylist()
        }
        email_hashes = {
            r['email_hash'] for r in client.query_arrow("""
                SELECT email_hash FROM emails FINAL WHERE collection_dataset = {cd:String}
            """, {"cd": collection_dataset}).to_pylist()
        }

    nodes = build_node_rows(
        collection_dataset,
        [(r['container_hash'] or '', r['path']) for r in dir_rows],
        [(r['container_hash'] or '', r['path'], r['hash'], int(r['file_size_bytes'] or 0))
         for r in file_rows],
        archive_hashes | email_hashes,
    )
    if not nodes:
        return "0 nodes"

    with get_collection_client(params.collectionname) as client:
        # Everything written below carries an `updated_at` of at least this instant, so
        # anything for this dataset still older afterwards is a node the rebuild did not
        # produce. A ReplacingMergeTree replaces rows that came back and keeps rows that
        # did not: without this sweep a node that stopped existing: a file that stopped
        # being a container, the `/` that used to sit inside every archive: would stay
        # in the tree forever, because nothing overwrites a key that is never written
        # again. Read from the server rather than from Python: the comparison is against
        # ClickHouse's own clock.
        cutoff = client.query("SELECT now()").result_rows[0][0]
        client.insert_arrow("vfs_nodes", pa.table({
            "collection_dataset": pa.array([collection_dataset] * len(nodes), type=pa.string()),
            "container_hash": pa.array([n.container_hash for n in nodes], type=pa.string()),
            "path": pa.array([n.path for n in nodes], type=pa.string()),
            "node_key": pa.array([n.node_key for n in nodes], type=pa.string()),
            "parent_key": pa.array([n.parent_key for n in nodes], type=pa.string()),
            "kind": pa.array([n.kind for n in nodes], type=pa.string()),
            "file_hash": pa.array([n.file_hash for n in nodes], type=pa.string()),
            "file_size_bytes": pa.array([n.file_size_bytes for n in nodes], type=pa.int64()),
            "depth": pa.array([n.depth for n in nodes], type=pa.uint16()),
            "subfolder_count": pa.array([n.subfolder_count for n in nodes], type=pa.uint32()),
            "subtree_file_count": pa.array([n.subtree_file_count for n in nodes], type=pa.int64()),
            "subtree_size_bytes": pa.array([n.subtree_size_bytes for n in nodes], type=pa.int64()),
        }))
        client.command(
            "DELETE FROM vfs_nodes WHERE collection_dataset = {cd:String} "
            "AND updated_at < {cutoff:DateTime}",
            parameters={"cd": collection_dataset, "cutoff": cutoff},
        )
    log.info("[P6] %s: materialised %d VFS nodes", collection_dataset, len(nodes))
    return f"{len(nodes)} nodes"


@activity.defn
@with_heartbeat
def build_email_graph(params: BuildEmailGraphParams) -> str:
    """Rebuild one dataset's ``email_identity`` rows and the whole collection's
    ``email_edges`` and ``email_clusters``.

    Collection-scoped on purpose. The most common edge is `identity` -- the same message
    present in two custodians' mailboxes -- and an edge builder that could only see one
    dataset would never find one. The identity ROWS are per dataset because that is where
    the source tables are; the graph over them is not.

    Full rebuild plus a stale sweep, the same shape as `build_vfs_nodes`, and for the same
    reason: all three tables are ReplacingMergeTrees, so a row whose key stops being
    produced is never overwritten and would survive every later rebuild. Rows are written
    first, then everything for this scope older than a server-read cutoff is deleted.

    ``email_clusters`` gets a row only for a message that has at least one edge. A row per
    isolated message would be one row per email in the corpus to say "no connections", and
    the viewer already reads a missing row as exactly that.
    """
    import pyarrow as pa

    from database.enum_wire import ROLE_DEFAULT, ROLE_ORDINALS, enum_from_wire
    from tasks.P3_parse_files.parse_email import first_header, header_pairs_from_json
    from .email_graph import (
        EmailIdentity,
        build_all_edges,
        connected_components,
        normalise_message_id,
        normalise_subject,
        subject_prefix_kind,
    )

    collection_dataset: str = params.collection_dataset
    with get_collection_client(params.collectionname) as client:
        header_rows = client.query_arrow("""
            SELECT email_hash, raw_headers_json, subject, toInt64(date_sent) AS date_sent,
                   date_sent_known
            FROM email_headers FINAL
            WHERE collection_dataset = {cd:String}
            AND email_hash IN (SELECT hash FROM vfs_files FINAL
                               WHERE collection_dataset = {cd:String} AND is_deleted = 0)
        """, {"cd": collection_dataset}).to_pylist()
        # `toString(role)`: an Enum8 read through arrow arrives as its ORDINAL, and
        # comparing that to 'from' is false for every row without raising. That is the
        # exact bug that left the whole corpus with an empty sender field.
        address_rows = client.query_arrow("""
            SELECT email_hash, toString(role) AS role, address
            FROM email_addresses FINAL
            WHERE collection_dataset = {cd:String} AND address != ''
        """, {"cd": collection_dataset}).to_pylist()

    participants_by_hash: dict[str, set[str]] = {}
    from_by_hash: dict[str, str] = {}
    for row in address_rows:
        role = enum_from_wire(row['role'], ROLE_ORDINALS, ROLE_DEFAULT)
        participants_by_hash.setdefault(row['email_hash'], set()).add(row['address'])
        if role == 'from' and row['email_hash'] not in from_by_hash:
            from_by_hash[row['email_hash']] = row['address']

    dataset_identities = []
    for row in header_rows:
        pairs = header_pairs_from_json(row['raw_headers_json'])
        subject = row['subject'] or ''
        dataset_identities.append(EmailIdentity(
            collection_dataset=collection_dataset,
            email_hash=row['email_hash'],
            message_id=normalise_message_id(first_header(pairs, 'Message-ID')),
            subject_norm=normalise_subject(subject),
            subject_prefix=subject_prefix_kind(subject),
            date_sent=int(row['date_sent'] or 0),
            date_sent_known=int(row['date_sent_known'] or 0),
            from_address=from_by_hash.get(row['email_hash'], ''),
            participants=tuple(sorted(participants_by_hash.get(row['email_hash'], ()))),
        ))

    with get_collection_client(params.collectionname) as client:
        if dataset_identities:
            cutoff = client.query("SELECT now()").result_rows[0][0]
            client.insert_arrow("email_identity", pa.table({
                "collection_dataset": pa.array([i.collection_dataset for i in dataset_identities], type=pa.string()),
                "email_hash": pa.array([i.email_hash for i in dataset_identities], type=pa.string()),
                "message_id": pa.array([i.message_id for i in dataset_identities], type=pa.string()),
                "subject_norm": pa.array([i.subject_norm for i in dataset_identities], type=pa.string()),
                "date_sent": pa.array([i.date_sent for i in dataset_identities], type=pa.int64()).cast(pa.timestamp("s")),
                "date_sent_known": pa.array([i.date_sent_known for i in dataset_identities], type=pa.uint8()),
                "from_address": pa.array([i.from_address for i in dataset_identities], type=pa.string()),
                "subject_prefix": pa.array([i.subject_prefix for i in dataset_identities], type=pa.string()),
                "participants": pa.array([list(i.participants) for i in dataset_identities], type=pa.list_(pa.string())),
            }))
            client.command(
                "DELETE FROM email_identity WHERE collection_dataset = {cd:String} "
                "AND updated_at < {cutoff:DateTime}",
                parameters={"cd": collection_dataset, "cutoff": cutoff},
            )

        # The whole collection, for the graph. Identity edges cross datasets, so this
        # cannot be narrowed to the one that just finished.
        identity_rows = client.query_arrow("""
            SELECT collection_dataset, email_hash, message_id, subject_norm, subject_prefix,
                   toInt64(date_sent) AS date_sent, date_sent_known, from_address, participants
            FROM email_identity FINAL
            WHERE (collection_dataset, email_hash) IN (
                SELECT collection_dataset, hash FROM vfs_files FINAL WHERE is_deleted = 0)
        """).to_pylist()
        containment_rows = client.query_arrow("""
            SELECT collection_dataset, container_hash, hash FROM vfs_files FINAL
            WHERE container_hash != ''
        """).to_pylist()

    identities = [EmailIdentity(
        collection_dataset=row['collection_dataset'],
        email_hash=row['email_hash'],
        message_id=row['message_id'],
        subject_norm=row['subject_norm'],
        subject_prefix=row['subject_prefix'],
        date_sent=int(row['date_sent'] or 0),
        date_sent_known=int(row['date_sent_known'] or 0),
        from_address=row['from_address'],
        participants=tuple(row['participants'] or ()),
    ) for row in identity_rows]

    # RFC threading headers are read only for the dataset just rebuilt plus whatever is
    # already known: `raw_headers_json` for the whole collection is the largest column in
    # this stage and 0.06% of these corpora carry `In-Reply-To` at all. The map is keyed
    # by node so a missing entry produces no RFC edge.
    header_pairs_by_key = {
        (collection_dataset, row['email_hash']): header_pairs_from_json(row['raw_headers_json'])
        for row in header_rows
    }
    containment = [
        (row['collection_dataset'], row['container_hash'], row['hash'])
        for row in containment_rows
    ]

    edges, stats = build_all_edges(identities, header_pairs_by_key, containment)
    log.info("[P6] %s: email graph over %d messages, %s",
             params.collectionname, len(identities), stats.summary())

    components = connected_components(edges)
    cluster_rows = []
    for node, members in components.items():
        anchor_key = min(members)
        cluster_rows.append((
            node[0], node[1],
            hash_string_to_uint63(f"{anchor_key[0]}|{anchor_key[1]}"),
            len(members),
        ))

    with get_collection_client(params.collectionname) as client:
        cutoff = client.query("SELECT now()").result_rows[0][0]
        if edges:
            client.insert_arrow("email_edges", pa.table({
                "collectionname": pa.array([params.collectionname] * len(edges), type=pa.string()),
                "src_dataset": pa.array([e.src_dataset for e in edges], type=pa.string()),
                "src_hash": pa.array([e.src_hash for e in edges], type=pa.string()),
                "dst_dataset": pa.array([e.dst_dataset for e in edges], type=pa.string()),
                "dst_hash": pa.array([e.dst_hash for e in edges], type=pa.string()),
                "kind": pa.array([e.kind for e in edges], type=pa.string()),
                "confidence": pa.array([e.confidence for e in edges], type=pa.float32()),
                "evidence": pa.array([e.evidence for e in edges], type=pa.string()),
            }))
        if cluster_rows:
            client.insert_arrow("email_clusters", pa.table({
                "collectionname": pa.array([params.collectionname] * len(cluster_rows), type=pa.string()),
                "collection_dataset": pa.array([r[0] for r in cluster_rows], type=pa.string()),
                "email_hash": pa.array([r[1] for r in cluster_rows], type=pa.string()),
                "cluster_id": pa.array([r[2] for r in cluster_rows], type=pa.uint64()),
                "cluster_size": pa.array([r[3] for r in cluster_rows], type=pa.uint32()),
            }))
        for table in ("email_edges", "email_clusters"):
            client.command(
                f"DELETE FROM {table} WHERE collectionname = {{cn:String}} "
                "AND updated_at < {cutoff:DateTime}",
                parameters={"cn": params.collectionname, "cutoff": cutoff},
            )

    log.info("[P6] %s: %d email edges, %d clustered messages",
             params.collectionname, len(edges), len(cluster_rows))
    return f"{len(edges)} edges, {len(cluster_rows)} clustered"


@activity.defn
@with_heartbeat
def index_vfs_structure(params: BuildVfsNodesParams) -> str:
    """Copy one dataset's ``vfs_nodes`` into the collection's ``<coll>_vfs`` table.

    Deterministic row ids from the node key, so a REPLACE upserts in place. There is
    no dataset-wide DELETE: wiping the tree first is an availability hole (the file
    browser serves an empty tree for the duration of the rewrite) and is unnecessary
    once ids are deterministic. Nodes that no longer exist in ClickHouse are removed
    afterwards by id, so a stale key cannot survive, and during an ingest the row
    count never falls to zero because of this activity.

    The ``ancestor_keys`` MVA is the FULL multi-parent closure, not the single
    ``parent_key`` chain: filtering on a folder must find everything under it even
    when the container in between exists at two paths (`zip-in-multiple-locations`).
    """
    from database.manticore import create_vfs_table, get_manticore_client

    from .vfs_nodes import (
        KIND_TO_INT,
        ancestor_node_keys,
        container_parents_from_nodes,
        kind_from_wire,
    )

    collection_dataset: str = params.collection_dataset
    # Empty datasets can reach this writer without running the shard planner.
    vfs_table = create_vfs_table(params.collectionname)
    with get_collection_client(params.collectionname) as client:
        nodes = client.query_arrow("""
            SELECT container_hash, path, node_key, parent_key, kind, file_hash,
                   file_size_bytes, depth, subfolder_count
            FROM vfs_nodes FINAL
            WHERE collection_dataset = {cd:String}
        """, {"cd": collection_dataset}).to_pylist()
    if not nodes:
        return "0 nodes"

    container_parents = container_parents_from_nodes(nodes)
    all_keys: set[str] = set()
    closures: list[set[str]] = []
    for node in nodes:
        keys, _ = ancestor_node_keys(
            collection_dataset,
            [(node['container_hash'] or '', node['path'])],
            container_parents,
        )
        # A node is not its own ancestor; the closure of its PATH is what "everything
        # above me" means, and the caller filters `ancestor_keys` to find descendants.
        keys.discard(node['node_key'])
        closures.append(keys)
        all_keys.update(keys)

    key_ids = get_string_term_ids(params.collectionname, collection_dataset, 'vfs_node', all_keys)

    current_keys: set[str] = set()
    index_rows: list[dict] = []
    for node, closure in zip(nodes, closures):
        current_keys.add(node["node_key"])
        index_rows.append({
            "id": hash_string_to_uint63(node["node_key"]),
            "collection_dataset": collection_dataset,
            "container_hash": node["container_hash"] or "",
            "node_key": node["node_key"],
            "parent_key": node["parent_key"] or "",
            "ancestor_keys": repr_manticore_tuple(sorted(key_ids[k] for k in closure)),
            "name": os.path.basename(node["path"]) or "/",
            "path": node["path"],
            "kind": KIND_TO_INT[kind_from_wire(node["kind"])],
            "file_hash": node["file_hash"] or "",
            "file_size_bytes": int(node["file_size_bytes"]),
            "depth": int(node["depth"]),
            "subfolder_count": int(node["subfolder_count"]),
        })

    with get_manticore_client() as client:
        for chunk in chunks(index_rows, INDEX_ROW_CHUNK_SIZE):
            sql, bound = vfs_replace_sql(vfs_table, list(chunk))
            manticore_execute(client, sql, bound)
            client.commit()
        # Reads of attribute columns are safe on a cursor; writes of corpus text are
        # not. node_key is an identifier we minted, not document text.
        cur = client.cursor()
        stale = vfs_stale_ids(
            _scan_indexed_vfs_rows(cur, vfs_table, collection_dataset), current_keys
        )
        for chunk in chunks(stale, INDEX_ROW_CHUNK_SIZE):
            manticore_execute(client, vfs_delete_ids_sql(vfs_table, list(chunk)))
            client.commit()
        client.commit()
    log.info("[P6] %s: indexed %d nodes into %s", collection_dataset, len(nodes), vfs_table)
    return f"{len(nodes)} nodes"


#: Facet fields whose terms are searchable, and therefore what `<coll>_entities` holds.
#:
#: Everything except `filetype`: that facet has a handful of buckets, all of them on
#: screen at once, so a search box over it would answer a question nobody has. `date`,
#: `message_id` and the scanner's other unindexed types are stored in ClickHouse and get
#: no rows here, there is no facet for them to search.
SEARCHABLE_TERM_FIELDS = (
    'language',
    'ocr_language',
    'ocr_script',
    'red_flags',
    'ner',
    'email_address',
    'regex_email',
    'regex_phone',
    'regex_bank_account',
    'regex_company_id',
    'regex_money',
    'regex_crypto_wallet',
)


def entity_term_row_id(collection_dataset: str, term_field: str, term_id: int) -> int:
    """Identify one dataset's term without replacing another dataset's ownership."""
    return hash_string_to_uint63(f"{collection_dataset}|{term_field}|{term_id}")


def entities_replace_sql(entities_table: str, rows: list[dict]) -> tuple[str, tuple]:
    """One multi-row ``REPLACE INTO`` for a chunk of facet terms."""
    if not rows:
        raise ValueError("entities_replace_sql needs at least one row")
    params: list = []
    for row in rows:
        params.extend((
            row['id'], row['term_field'], row['term_text'],
            row['term_display'], row['term_id'], row['collection_dataset'],
        ))
    groups = ", ".join(["(%s, %s, %s, %s, %s, %s)"] * len(rows))
    return (
        f"REPLACE INTO {entities_table} "
        f"(id, term_field, term_text, term_display, term_id, collection_dataset) "
        f"VALUES {groups}",
        tuple(params),
    )


def entities_scan_page_sql(entities_table: str) -> str:
    """One keyset page of ``(id)`` for a dataset, bounded by ``max_matches``.

    A bare ``SELECT`` returns Manticore's implicit ``LIMIT 20``, which would reduce the
    reconciliation sweep to an arbitrary twenty terms and leave every removed value
    searchable for ever.
    """
    return (
        f"SELECT id FROM {entities_table} "
        "WHERE collection_dataset = %s AND id > %s "
        f"ORDER BY id ASC LIMIT {VFS_SCAN_PAGE} OPTION max_matches={VFS_SCAN_PAGE}"
    )


def entities_delete_ids_sql(entities_table: str, ids: list[int]) -> str:
    """DELETE by primary key. Never a dataset-wide wipe: the search box would answer
    nothing for the length of the rewrite."""
    if not ids:
        raise ValueError("entities_delete_ids_sql needs at least one id")
    return f"DELETE FROM {entities_table} WHERE id IN ({','.join(str(int(i)) for i in ids)})"


@activity.defn
@with_heartbeat
def index_entity_terms(params: BuildVfsNodesParams) -> str:
    """Copy one dataset's searchable facet terms into ``<coll>_entities``.

    This is what makes the filter pane's search boxes ask the corpus rather than the
    twenty-one buckets already fetched. Same shape as `index_vfs_structure`: deterministic
    ids so a REPLACE upserts in place, no dataset-wide DELETE first, and a reconciliation
    sweep afterwards that removes rows whose term no longer exists.
    """
    from database.manticore import create_entities_table, get_manticore_client, stored_string

    collection_dataset: str = params.collection_dataset
    # This table also exists when the dataset has no searchable terms.
    entities_table = create_entities_table(params.collectionname)
    with get_collection_client(params.collectionname) as client:
        terms = client.query_arrow("""
            SELECT term_field, term_id, term_value
            FROM string_term_id_to_text FINAL
            WHERE collection_dataset = {cd:String}
            AND term_field IN {fields:Array(String)}
        """, {
            "cd": collection_dataset,
            "fields": list(SEARCHABLE_TERM_FIELDS),
        }).to_pylist()

    index_rows = [{
        "id": entity_term_row_id(collection_dataset, row['term_field'], int(row['term_id'])),
        "term_field": row['term_field'],
        # The same string twice: `term_text` is the full-text field the needle matches
        # and HIGHLIGHT() reads, `term_display` is the attribute, because a text field
        # cannot be selected back exactly. A NUL byte would end the stored string.
        "term_text": stored_string(row['term_value']),
        "term_display": stored_string(row['term_value']),
        # Filters use the public term identity. The internal row identity also includes
        # the dataset, so publication and cleanup preserve each dataset's ownership.
        "term_id": int(row['term_id']),
        "collection_dataset": collection_dataset,
    } for row in terms]
    current_ids = {row['id'] for row in index_rows}

    with get_manticore_client() as client:
        for chunk in chunks(index_rows, INDEX_ROW_CHUNK_SIZE):
            sql, bound = entities_replace_sql(entities_table, list(chunk))
            manticore_execute(client, sql, bound)
            client.commit()
        cur = client.cursor()
        stale: list[int] = []
        last_id = 0
        while True:
            cur.execute(entities_scan_page_sql(entities_table), (collection_dataset, last_id))
            page = cur.fetchall() or []
            if not page:
                break
            stale.extend(int(row[0]) for row in page if int(row[0]) not in current_ids)
            last_id = max(int(row[0]) for row in page)
            if len(page) < VFS_SCAN_PAGE:
                break
        for chunk in chunks(stale, INDEX_ROW_CHUNK_SIZE):
            manticore_execute(client, entities_delete_ids_sql(entities_table, list(chunk)))
            client.commit()
        client.commit()

    log.info("[P6] %s: indexed %d facet terms into %s (%d removed)",
             collection_dataset, len(index_rows), entities_table, len(stale))
    return f"{len(index_rows)} terms"


def repr_manticore_tuple(values: List[int]) -> str:
    return "(" + ",".join(str(v) for v in values) + ")"


def repr_manticore_vector(values: List[float]) -> str:
    """A float_vector literal for interpolation into a REPLACE (it cannot be bound).

    ``repr(float(v))`` is the shortest string that round-trips the value. A trimmed
    format would quantise the embedding the probe just verified.
    """
    return "(" + ",".join(repr(float(v)) for v in values) + ")"


def vectors_row_id(collection_dataset: str, file_hash: str, extracted_by: str,
                   page_id: int, chunk_index: int, embedding_model: str) -> int:
    """Deterministic Manticore row id for one vectors row. Enables REPLACE INTO.

    The model is part of the id: two models with the same ``knn_dims`` would otherwise
    overwrite each other's rows under the same key.
    """
    return hash_string_to_uint63(
        f"{collection_dataset}|{file_hash}|{extracted_by}|{page_id}|{chunk_index}|{embedding_model}"
    )


@activity.defn
@with_heartbeat
def index_vectors(params: IndexShardParams) -> list[str]:
    """Copy the chunk's embedded vectors into the shard's HNSW ``_vectors`` table.

    ClickHouse ``text_chunk_vectors`` is the durable store; this table is the
    disposable, RAM-resident query copy. Returns the file_hashes actually written
    (committed), for ``index_state`` (see ``index_text_pages``).

    Loud refusals (non-retryable, because retrying cannot fix a false configuration):

    * vectors exist but the probe never ran, or the shard's ``_vectors`` table is
      missing (a stale deploy: the planner creates it from the probed dimension);
    * the rows' dimension does not match the table's ``knn_dims``. ``knn_dims`` is
      fixed at creation; writing 384-dim vectors into a 1024-dim table is the failure
      this whole mechanism exists to prevent, and it must be visible (the activity
      fails, the workflow records one processing_errors row per hash) rather than
      silently degrading retrieval.

    Rows embedded by a model other than the probed serving one are SKIPPED (with a
    warning): search embeds its queries with the probed model, so another model's
    vectors would quietly rot retrieval. Re-embed (``main.py backfill-vectors``) after
    a model change.
    """
    from temporalio.exceptions import ApplicationError

    from database.clickhouse import get_server_setting
    from database.manticore import (
        VECTORS, create_vectors_table, get_manticore_client, hnsw_bytes_per_vector,
        shard_knn_dims, shard_knn_quantization, vectors_table_from_name,
    )

    collection_dataset: str = params.collection_dataset
    item_hashes: list[str] = params.hashes
    from tasks.P3_parse_files.pdf_parts import live_hashes
    with get_collection_client(params.collectionname) as client:
        item_hashes = sorted(live_hashes(client, collection_dataset, item_hashes))
    if not item_hashes:
        return []
    import dataclasses
    params = dataclasses.replace(params, hashes=item_hashes)

    plan_hash: str = params.plan_hash
    vectors_table = vectors_table_from_name(params.shard_name)

    with get_collection_client(params.collectionname) as client:
        rows = client.query_arrow("""
            SELECT file_hash, extracted_by, page_id, chunk_index, embedding_model, dims, embedding
            FROM text_chunk_vectors FINAL
            WHERE collection_dataset = {collection_dataset:String}
            AND file_hash IN {item_hashes:Array(String)}
        """, {
            "collection_dataset": collection_dataset,
            "item_hashes": item_hashes,
        }).to_pylist()

    if not rows:
        # Embeddings disabled, or P5 found nothing to chunk: both are normal, and
        # search has no vector half for these documents.
        if shard_knn_dims(vectors_table) is not None:
            with get_manticore_client(VECTORS) as client:
                _delete_obsolete_index_pages(client, vectors_table, collection_dataset, item_hashes, set())
                client.commit()
        return []

    serving_model = get_server_setting("embeddings_serving_model")
    if not serving_model:
        raise ApplicationError(
            f"{len(rows)} vectors wait to be indexed but embeddings_serving_model is "
            "not in server_settings; run `main.py probe-embeddings`",
            non_retryable=True,
        )

    kept = [r for r in rows if r["embedding_model"] == serving_model]
    skipped = len(rows) - len(kept)
    if skipped:
        log.warning(
            "%s (plan %s): skipping %d vectors embedded by a model other than the "
            "probed serving model %s; re-embed with `main.py backfill-vectors`",
            collection_dataset, plan_hash[:8], skipped, serving_model,
        )
    if not kept:
        return []

    dims_found = {int(r["dims"]) for r in kept}
    if len(dims_found) != 1:
        raise ApplicationError(
            f"refusing to index {len(kept)} vectors with dimensions {sorted(dims_found)} "
            f"into {vectors_table}", non_retryable=True,
        )
    table_dims = shard_knn_dims(vectors_table)
    if table_dims is None:
        collection, shard_index = params.shard_name.rsplit("_", 1)
        create_vectors_table(collection, int(shard_index), next(iter(dims_found)))
        table_dims = shard_knn_dims(vectors_table)
    if table_dims is None:
        raise ApplicationError(
            f"{vectors_table} could not be created on the vectors endpoint",
            non_retryable=True,
        )
    if dims_found != {table_dims}:
        raise ApplicationError(
            f"refusing to index {len(kept)} vectors of dims {sorted(dims_found)} into "
            f"{vectors_table} (knn_dims={table_dims}); a table's knn_dims cannot be "
            "altered. Drop and rebuild the _vectors tables "
            "(`main.py reindex-collection`) after changing the embedding model",
            non_retryable=True,
        )

    limit_raw = os.getenv("MANTICORE_VECTORS_MEM_LIMIT_BYTES", "").strip()
    if not limit_raw:
        raise ApplicationError(
            "MANTICORE_VECTORS_MEM_LIMIT_BYTES is not set; deploy the rendered configuration",
            type="VectorMemoryBudget", non_retryable=True,
        )
    try:
        limit = int(limit_raw)
    except ValueError as exc:
        raise ApplicationError(
            "MANTICORE_VECTORS_MEM_LIMIT_BYTES is not a whole number",
            type="VectorMemoryBudget", non_retryable=True,
        ) from exc
    quantization = shard_knn_quantization(vectors_table)
    per_vector = hnsw_bytes_per_vector(table_dims, quantization)
    with get_manticore_client(VECTORS) as client:
        cursor = client.cursor()
        cursor.execute("SHOW TABLES")
        vector_tables = [row[0] for row in cursor.fetchall() if row[0].endswith("_vectors")]
        sizes = []
        target_current = 0
        for table in vector_tables:
            cursor.execute(f"SHOW TABLE {table} STATUS")
            status = {row[0]: row[1] for row in cursor.fetchall()}
            count = int(status.get("indexed_documents", 0))
            dims = shard_knn_dims(table)
            if dims is None:
                raise ApplicationError(
                    f"{table} has no knn_dims", type="VectorMemoryBudget", non_retryable=True,
                )
            size = count * hnsw_bytes_per_vector(dims, shard_knn_quantization(table))
            sizes.append(size)
            if table == vectors_table:
                target_current = size
        resident = sum(sizes)
        incoming = len(kept) * per_vector
        slots = int(os.getenv("HOOVER4_INDEXING_WORKERS", "").strip() or "4") * int(
            os.getenv("HOOVER4_INDEXING_CONCURRENCY", "").strip() or "1")
        other_slots = incoming * max(0, slots - 1)
        ram_chunks = len(vector_tables) * 128 * 1024 * 1024
        merge = max(sizes + [target_current + incoming], default=0)
        reserve = limit // 10
        need = resident + incoming + other_slots + ram_chunks + merge + reserve
        if need > limit:
            raise ApplicationError(
                f"vector memory budget: {len(kept)} vectors for {vectors_table} would need "
                f"{need} of {limit} bytes (resident {resident}, RAM chunks {ram_chunks}, "
                f"largest merge {merge}, other slots {other_slots}, reserve {reserve}). "
                "Raise manticore_vectors_mem_limit in hoover4.ini and run "
                "reindex-collection <collection> --vectors-only.",
                type="VectorMemoryBudget", non_retryable=True,
            )

    with get_manticore_client(VECTORS) as client:
        for chunk in chunks(kept, INDEX_ROW_CHUNK_SIZE):
            for row in chunk:
                manticore_execute(
                    client,
                    f"""REPLACE INTO {vectors_table} (
                        id,
                        collection_dataset,
                        file_hash,
                        extracted_by,
                        page_id,
                        chunk_index,
                        embedding
                    ) VALUES (
                        %s,
                        %s,
                        %s,
                        %s,
                        %s,
                        %s,
                        {repr_manticore_vector(row['embedding'])}
                    )""",
                    (
                        vectors_row_id(collection_dataset, row['file_hash'], row['extracted_by'],
                                       int(row['page_id']), int(row['chunk_index']), row['embedding_model']),
                        collection_dataset,
                        row['file_hash'],
                        row['extracted_by'],
                        int(row['page_id']),
                        int(row['chunk_index']),
                    ),
                )
            log.info(
                f"{collection_dataset} (plan {plan_hash[:8]}): Indexed {len(chunk)} vectors into {vectors_table}"
            )
            client.commit()
        expected_ids = {vectors_row_id(collection_dataset, row['file_hash'], row['extracted_by'],
                                       int(row['page_id']), int(row['chunk_index']), row['embedding_model'])
                        for row in kept}
        _delete_obsolete_index_pages(client, vectors_table, collection_dataset, item_hashes, expected_ids)
        client.commit()
    return sorted({row['file_hash'] for row in kept})


@activity.defn
@with_heartbeat
def resolve_canonical_file_type(params: ResolveCanonicalFileTypeParams) -> str:
    """Decide one definitive type per document, after every parser has had its turn.

    This is the "last final pass" the whole parallel-detection design was waiting for.
    Detection is contradictory on purpose and processing is attempted on every detected
    type, which is what gets a .docx its office text out of a file libmagic calls a zip.
    The cost was a file-type facet that listed the same document under three headings.
    Here the contradictions are resolved, once, from what the parsers actually produced.

    Idempotent, and scoped two ways. `item_hashes` restricts it to one plan's documents,
    which is where it has to run for the result to exist before that plan is indexed:
    `file_types` is written by P3, *inside* the per-plan children, so a dataset-wide pass
    before those children reads an empty table on a first ingest and writes nothing. A
    document with no canonical row then produces no `document_metadata` row at all, and
    loses its file type, its MIME and its extensions to `empty_document_metadata()`.

    An empty `item_hashes` is the dataset-wide sweep, which still has to happen: a
    document's evidence can arrive in a different plan from its detections.

    See `canonical_file_type.py` for the rank table itself.
    """
    import pyarrow as pa

    from .canonical_file_type import resolve_canonical

    collection_dataset: str = params.collection_dataset
    item_hashes: list[str] = list(params.item_hashes or [])
    # An empty list means "every hash", so the clause has to disappear rather than
    # evaluate to `hash IN []`, which matches nothing and would silently turn the
    # dataset-wide sweep into a no-op. Each table names the hash column differently, so
    # the clause is built per column rather than substituted into one string.
    def scoped(column: str) -> str:
        return f" AND {column} IN {{item_hashes:Array(String)}}" if item_hashes else ""

    scope = {"cd": collection_dataset}
    if item_hashes:
        scope["item_hashes"] = item_hashes
    with get_collection_client(params.collectionname) as client:
        detection_rows = client.query_arrow("""
            SELECT hash, extracted_by, mime_type
            FROM file_types FINAL
            WHERE collection_dataset = {cd:String}""" + scoped("hash") + """
        """, scope).to_pylist()

        # What each parser actually produced rows for. `text_content` is joined by
        # extracted_by rather than taken wholesale: every text extractor writes there,
        # and only the office one is evidence of an office document.
        evidence_rows = client.query_arrow("""
            SELECT email_hash AS hash, 'email' AS kind FROM emails FINAL
                WHERE collection_dataset = {cd:String}""" + scoped("email_hash") + """
            UNION ALL
            SELECT pdf_hash AS hash, 'pdf' AS kind FROM pdfs FINAL
                WHERE collection_dataset = {cd:String}""" + scoped("pdf_hash") + """
            UNION ALL
            SELECT image_hash AS hash, 'image' AS kind FROM image FINAL
                WHERE collection_dataset = {cd:String}""" + scoped("image_hash") + """
            UNION ALL
            SELECT archive_hash AS hash, 'archive' AS kind FROM archives FINAL
                WHERE collection_dataset = {cd:String}""" + scoped("archive_hash") + """
            UNION ALL
            SELECT file_hash AS hash, 'office' AS kind FROM text_content
                WHERE collection_dataset = {cd:String} AND extracted_by = 'office_xml'""" + scoped("file_hash") + """
            UNION ALL
            SELECT hash, 'table' AS kind FROM table_documents FINAL
                WHERE collection_dataset = {cd:String} AND status = 'ok'""" + scoped("hash") + """
        """, scope).to_pylist()

        # How many members each container actually produced. An archive that exploded
        # into nothing is not an archive, and half a million container nodes corpus-wide
        # are exactly that.
        member_rows = client.query_arrow("""
            SELECT container_hash, count() AS members FROM (
                SELECT DISTINCT container_hash, path FROM vfs_files FINAL
                WHERE collection_dataset = {cd:String} AND container_hash != ''""" + scoped("container_hash") + """
                UNION ALL
                SELECT DISTINCT container_hash, path FROM vfs_directories FINAL
                WHERE collection_dataset = {cd:String} AND container_hash != ''""" + scoped("container_hash") + """
            )
            GROUP BY container_hash
        """, scope).to_pylist()

    detections: dict[str, dict[str, list[str]]] = {}
    for row in detection_rows:
        detections.setdefault(row['hash'], {})[row['extracted_by']] = [
            m for m in (row['mime_type'] or []) if m
        ]

    #: Office text is evidence of a document, but not of *which* document: the extractor
    #: is one activity for Word, Excel and PowerPoint alike. The MIME set decides which,
    #: and `doc` is the fallback when it cannot.
    evidence: dict[str, set[str]] = {}
    for row in evidence_rows:
        evidence.setdefault(row['hash'], set()).add(row['kind'])
    members = {row['container_hash']: int(row['members']) for row in member_rows}

    hashes = sorted(set(detections) | set(evidence))
    if not hashes:
        log.info("%s: no detections to canonicalise", collection_dataset)
        return "ok"

    out_hashes: list[str] = []
    out_mimes: list[str] = []
    out_types: list[str] = []
    out_decided: list[str] = []
    out_losers: list[list[str]] = []
    for file_hash in hashes:
        by_detector = detections.get(file_hash, {})
        kinds = set(evidence.get(file_hash, ()))
        if 'table' in kinds:
            # A table beats the office extractor's answer about the same file: both are
            # rank-1 evidence, and `table` is the more specific of the two. Keeping
            # `office` alongside it would leave the resolution to the specificity ladder,
            # which already ranks `table` above `xls` -- but dropping it here makes the
            # `decided_by` value read as the reason it actually is.
            kinds.discard('office')
        if 'office' in kinds:
            kinds.discard('office')
            all_mimes = {m for mimes in by_detector.values() for m in mimes}
            office_coarse = {coarse_file_type(m) for m in all_mimes} & {'doc', 'xls', 'ppt'}
            kinds |= office_coarse or {'doc'}
        canonical = resolve_canonical(
            by_detector, kinds, members.get(file_hash, 0),
        )
        out_hashes.append(file_hash)
        out_mimes.append(canonical.mime_type)
        out_types.append(canonical.file_type)
        out_decided.append(canonical.decided_by)
        out_losers.append(canonical.losers)

    table = pa.table({
        "collection_dataset": pa.array([collection_dataset] * len(out_hashes), type=pa.string()),
        "hash": pa.array(out_hashes, type=pa.string()),
        "mime_type": pa.array(out_mimes, type=pa.string()),
        "file_type": pa.array(out_types, type=pa.string()),
        "decided_by": pa.array(out_decided, type=pa.string()),
        "losers": pa.array(out_losers, type=pa.list_(pa.string())),
    })
    with get_collection_client(params.collectionname) as client:
        client.insert_arrow("file_type_canonical", table)
    log.info("%s: canonical file type resolved for %d documents",
             collection_dataset, len(out_hashes))
    return "ok"
