"""Regex entity scanning over parsed text content.

It lives beside NER rather than under a P-number of its own because it is the same
question asked with a different extractor, and because the stage numbers are a stored
contract: `STAGE_INDEX` is a value in `processing_eta_samples` and is mirrored in the
website, so inventing a stage between P4 and P5 would move a number that other rows
already hold.

The scan makes one HTTP call per batch. A busy response preserves ordinary failure tries.
The activity keeps its first busy time across retries and uses a bounded busy budget.

**A PDF row boundary loses an entity.** Unpaged segments overlap by about 256 bytes, so a
value on their cut appears whole in one segment. A value across two PDF rows is seen by
neither, at most one per boundary.
"""

import json
import logging
import os
import time
from collections import defaultdict
from datetime import datetime, timezone

import pyarrow as pa
import requests
from temporalio import activity

from database.clickhouse import get_collection_client, insert_arrow_durable
from tasks.remote_busy_retry import with_remote_busy_retry
from tasks.heartbeat import HeartbeatClock, stop_if_worker_is_stopping, with_heartbeat
from tasks.plan_utils import clean_text
from tasks.regex_entities import (
    FACET_BY_ENTITY_TYPE,
    assert_parallel_value_arrays,
    money_bucket_from_value_json,
)
from tasks.red_flags import load_calibration, text_digest
from tasks.remote import post_json, scanner_health
from tasks.text_sources import fetch_text_batch, ner_reads_variant, plan_text_batches
from tasks.P6_index_data.string_term_encodings import get_string_term_ids_by_field

from .params import ScanRegexEntitiesParams, ScanRegexEntitiesResult

log = logging.getLogger(__name__)

#: The scan runs on the common queue rather than on a queue of its own: it is CPU work in
#: another container, and the activity here only moves rows.
REGEX_TASK_QUEUE = "processing-common-queue"

#: Texts per request, and characters per request.
#:
#: The characters are the bound that matters. `NLP_BATCH_CHARS` is 250 000 because a GPU
#: slot must not be held for seconds by one request; the scanner is memory-light. 188 MB
#: at full load, with no per-request growth, and runs at about 0.85 MB/s per thread, so a
#: megabyte is roughly a second of one thread's work rather than a queue-blocking unit.
REGEX_BATCH_CHARS = 1_000_000
REGEX_BATCH_TEXTS = 64

#: The scanner default of `RES_MAX_BODY_BYTES`, used when `REGEX_SCANNER_MAX_BODY_BYTES` is unset.
DEFAULT_MAX_BODY_BYTES = 10_485_760

#: The error text of a file with a text above the scanner request limit.
SIZE_FAILURE = ("A text of this file is larger than the regex scanner request limit "
                "(regex_scanner_max_body_bytes). Raise the limit, then retry the failed files.")


@activity.defn
@with_remote_busy_retry
@with_heartbeat
def scan_regex_entities_for_hashes(params: ScanRegexEntitiesParams) -> ScanRegexEntitiesResult:
    """Scan missing regex and signal versions from each current text segment.

    Verify scanner versions and spans before writing completion watermarks.
    Store signal hits durably before their completion watermark.
    A file with a text above the scanner request limit gets no output and no watermark.
    The result names these files in `failed_hashes`, and the other files complete.
    """
    collection_dataset: str = params.collection_dataset
    item_hashes: list[str] = params.hashes
    plan_hash: str = params.plan_hash
    heartbeat = HeartbeatClock()
    heartbeat.beat("reading the scanner rule set version")

    health = scanner_health()
    rule_set_version = health["rule_set_version"]
    signal_set_version = health["signal_set_version"]

    with get_collection_client(params.collectionname) as client:
        text_segments = client.query_arrow("""
            SELECT file_hash, extracted_by, page_id, argMax(text_bytes, version) AS text_bytes,
                   max(version) AS text_version
            FROM text_content
            WHERE collection_dataset = {collection_dataset:String}
              AND file_hash IN {item_hashes:Array(String)}
            GROUP BY file_hash, extracted_by, page_id
        """, {"collection_dataset": collection_dataset, "item_hashes": item_hashes}).to_pylist()
        bound = {"ds": collection_dataset, "hashes": item_hashes,
                 "rule": rule_set_version, "signal": signal_set_version}
        regex_done = {segment_key(row) for row in client.query_arrow("""
            SELECT file_hash, extracted_by, page_id FROM regex_scanned
            WHERE collection_dataset = {ds:String} AND file_hash IN {hashes:Array(String)}
              AND rule_set_version = {rule:UInt32}
        """, bound).to_pylist()}
        signal_done = {segment_key(row): int(row["text_version"]) for row in client.query_arrow("""
            SELECT file_hash, extracted_by, page_id, argMax(text_version, scan_version) AS text_version
            FROM signal_scanned
            WHERE collection_dataset = {ds:String} AND file_hash IN {hashes:Array(String)}
              AND signal_set_version = {signal:String}
            GROUP BY file_hash, extracted_by, page_id
        """, bound).to_pylist()}
        text_segments = [row for row in text_segments if segment_key(row) not in regex_done
                         or signal_done.get(segment_key(row)) != int(row["text_version"])]
        if not text_segments:
            return ScanRegexEntitiesResult(0, 0, rule_set_version)

        # Which variants each file HAS, from the whole table: the anti-join has already
        # removed everything a previous run covered, so a file whose parsed body was done
        # last time would otherwise look like a file that has none, and its MIME envelope
        # would be scanned after all.
        variants_present: dict[str, set[str]] = {}
        for row in client.query_arrow("""
            SELECT file_hash, groupUniqArray(extracted_by) AS variants
            FROM text_content
            WHERE collection_dataset = {collection_dataset:String}
            AND file_hash IN {item_hashes:Array(String)}
            GROUP BY file_hash
        """, {
            "collection_dataset": collection_dataset,
            "item_hashes": item_hashes,
        }).to_pylist():
            variants_present[row['file_hash']] = set(row['variants'])

    rows: list[dict] = []
    signal_rows = []
    signal_watermarks = []
    scan_version = time.time_ns()
    watermark_rows: list[dict] = []
    failed_files: set[str] = set()
    scanned_count = 0
    skipped_count = 0
    segment_batches = plan_text_batches([
        ((row['file_hash'], row['extracted_by'], row['page_id']), int(row['text_bytes']))
        for row in text_segments
    ])
    for segment_batch in segment_batches:
        with get_collection_client(params.collectionname) as client:
            text_content = fetch_text_batch(client, collection_dataset, segment_batch)
        cleaned_texts = [clean_text(row['text']) for row in text_content]
        selected = [i for i, row in enumerate(text_content)
                    if ner_reads_variant(row['extracted_by'], variants_present.get(row['file_hash'], ()))]
        skipped_count += len(text_content) - len(selected)
        regex_indices = {i for i in selected if segment_key(text_content[i]) not in regex_done}
        signal_indices = {i for i in selected
                          if signal_done.get(segment_key(text_content[i])) != int(text_content[i]["text_version"])}
        # Each request item and each result carries its segment key, so a refused text
        # cannot move a result to another text.
        scanned, regex_refused = scan_batches(
            [(segment_key(text_content[i]), cleaned_texts[i]) for i in sorted(regex_indices)],
            "/scan_batch", "rule_set_version", rule_set_version)
        signals, signal_refused = scan_batches(
            [(segment_key(text_content[i]), cleaned_texts[i]) for i in sorted(signal_indices)],
            "/signal_batch", "signal_set_version", signal_set_version, spans=True)
        failed_files.update(key[0] for key in regex_refused | signal_refused)
        scanned_count += len(regex_indices | signal_indices)
        for i, text_row in enumerate(text_content):
            key = segment_key(text_row)
            if text_row["file_hash"] in failed_files:
                continue
            if i in regex_indices and key not in scanned:
                raise RuntimeError("The scanner reply has no result for a requested text.")
            if i in signal_indices and key not in signals:
                raise RuntimeError("The scanner reply has no signal result for a requested text.")
            for entity_type, values in (scanned.get(key) or {}).get("types", {}).items():
                row = {
                    "collection_dataset": text_row['collection_dataset'],
                    "file_hash": text_row['file_hash'],
                    "extracted_by": text_row['extracted_by'],
                    "page_id": text_row['page_id'],
                    "rule_set_version": rule_set_version,
                    "entity_type": entity_type,
                    "entity_values": [v["value"] for v in values],
                    "entity_rule_ids": [v["rule_id"] for v in values],
                    "entity_value_json": [_dumps(v["value_json"]) for v in values],
                    "entity_counts": [int(v["count"]) for v in values],
                    "entity_texts": [v.get("text", "") for v in values],
                }
                assert_parallel_value_arrays(row)
                rows.append(row)
            if key not in regex_done:
                watermark_rows.append({**{name: text_row[name] for name in
                    ("collection_dataset", "file_hash", "extracted_by", "page_id")},
                    "text_bytes": len(cleaned_texts[i].encode("utf-8"))})
            # A redundant variant is not scanned and gets its watermarks as a skip.
            if signal_done.get(key) != int(text_row["text_version"]):
                digest = text_digest(cleaned_texts[i])
                common = {name: text_row[name] for name in ("collection_dataset", "file_hash", "extracted_by", "page_id")}
                common.update(signal_set_version=signal_set_version, text_digest=digest, scan_version=scan_version)
                by_category = defaultdict(list)
                encoded = cleaned_texts[i].encode("utf-8")
                for hit in signals.get(key, {}).get("hits", []):
                    validate_signal_hit(encoded, hit)
                    by_category[hit["category"]].append(hit)
                for category, hits in by_category.items():
                    row = dict(common, category=category)
                    for column, field in SIGNAL_ARRAYS.items():
                        row[column] = [hit.get(field, []) if field == "flags" else hit[field] for hit in hits]
                    signal_rows.append(row)
                signal_watermarks.append(dict(common, text_version=int(text_row["text_version"])))
        heartbeat.beat(f"scanned {scanned_count}/{len(text_segments)} texts")

    # A file with a refused text gets no output and no watermark, also from its segments
    # in earlier batches. Its stage error makes the failed files step scan it again.
    rows = [row for row in rows if row["file_hash"] not in failed_files]
    watermark_rows = [row for row in watermark_rows if row["file_hash"] not in failed_files]
    signal_rows = [row for row in signal_rows if row["file_hash"] not in failed_files]
    signal_watermarks = [row for row in signal_watermarks if row["file_hash"] not in failed_files]
    term_values = facet_term_values(rows)

    if skipped_count:
        log.info(
            f"{collection_dataset} (plan {plan_hash[:8]}): {skipped_count}/{len(text_segments)} "
            f"text segments are a redundant variant, not scanning them"
        )

    # Populate the term dictionary here. The indexing stage calls the same function with
    # the same values and gets cache hits; the ids are content-derived, so there is no
    # ordering dependency between the two.
    get_string_term_ids_by_field(params.collectionname, collection_dataset, term_values)

    with get_collection_client(params.collectionname) as client:
        if rows:
            insert_arrow_durable(client, "regex_entity_hit", pa.table({
                "collection_dataset": pa.array([r['collection_dataset'] for r in rows], type=pa.string()),
                "file_hash": pa.array([r['file_hash'] for r in rows], type=pa.string()),
                "extracted_by": pa.array([r['extracted_by'] for r in rows], type=pa.string()),
                "page_id": pa.array([r['page_id'] for r in rows], type=pa.uint32()),
                "rule_set_version": pa.array([r['rule_set_version'] for r in rows], type=pa.uint32()),
                "entity_type": pa.array([r['entity_type'] for r in rows], type=pa.string()),
                "entity_values": pa.array([r['entity_values'] for r in rows], type=pa.list_(pa.string())),
                "entity_rule_ids": pa.array([r['entity_rule_ids'] for r in rows], type=pa.list_(pa.string())),
                "entity_value_json": pa.array([r['entity_value_json'] for r in rows], type=pa.list_(pa.string())),
                "entity_counts": pa.array([r['entity_counts'] for r in rows], type=pa.list_(pa.uint32())),
                "entity_texts": pa.array([r['entity_texts'] for r in rows], type=pa.list_(pa.string())),
            }))

        # ClickHouse DateTime columns are naive UTC.
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        if watermark_rows:
            insert_arrow_durable(client, "regex_scanned", pa.table({
                "collection_dataset": pa.array([r['collection_dataset'] for r in watermark_rows], type=pa.string()),
                "file_hash": pa.array([r['file_hash'] for r in watermark_rows], type=pa.string()),
                "extracted_by": pa.array([r['extracted_by'] for r in watermark_rows], type=pa.string()),
                "page_id": pa.array([r['page_id'] for r in watermark_rows], type=pa.uint32()),
                "rule_set_version": pa.array([rule_set_version] * len(watermark_rows), type=pa.uint32()),
                "text_bytes": pa.array([r['text_bytes'] for r in watermark_rows], type=pa.uint64()),
                "scanned_at": pa.array([now] * len(watermark_rows), type=pa.timestamp("s")),
            }))
        write_signal_rows(client, signal_rows, signal_watermarks)


    log.info(
        f"{collection_dataset} (plan {plan_hash[:8]}): scanned {scanned_count} of "
        f"{len(text_segments)} text segments under rule set {rule_set_version}, "
        f"writing {len(rows)} entity groups"
    )
    return ScanRegexEntitiesResult(len(text_segments), len(rows), rule_set_version, sorted(failed_files))


def facet_term_values(rows) -> dict[str, set[str]]:
    """The search facet terms of the stored entity rows, by term field."""
    term_values: dict[str, set[str]] = {}
    for row in rows:
        facet = FACET_BY_ENTITY_TYPE.get(row["entity_type"])
        if facet is None:
            continue
        if row["entity_type"] == "money":
            keys = {bucket for bucket in (money_bucket_from_value_json(payload)
                                          for payload in row["entity_value_json"]) if bucket}
        else:
            keys = set(row["entity_values"])
        term_values.setdefault(facet.term_field, set()).update(keys)
    return term_values


def scanner_url(path: str) -> str:
    """The scanner endpoint. Always configured, so this never has to answer "absent"."""
    base = (os.getenv("REGEX_SCANNER_URL") or "http://hoover4-regex-entity-scanner:19705").rstrip("/")
    return f"{base}{path}"


def _dumps(value) -> str:
    """Sorted keys and no whitespace, so the same value produces the same string on every
    run. The column is part of a ReplacingMergeTree row that a re-scan must not change
    for no reason."""
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


SIGNAL_ARRAYS = {"starts": "start", "ends": "end", "terms": "term", "concepts": "concept",
                 "languages": "lang", "tiers": "tier", "speakers": "speaker", "flags": "flags", "texts": "text"}


def segment_key(row):
    return row["file_hash"], row["extracted_by"], row["page_id"]


def max_body_bytes() -> int:
    """The scanner request limit, `regex_scanner_max_body_bytes` in hoover4.ini."""
    return int(os.getenv("REGEX_SCANNER_MAX_BODY_BYTES") or DEFAULT_MAX_BODY_BYTES)


def encoded_text(text: str) -> bytes:
    """One text as a JSON string in UTF-8. Only quotes, backslashes and control characters
    get an escape, so the request size is close to the stored text size."""
    return json.dumps(text, ensure_ascii=False).encode("utf-8")


def request_body(parts: list[bytes], spans: bool) -> bytes:
    return b'{"texts":[' + b",".join(parts) + (b'],"spans":true}' if spans else b"]}")


def request_batches(items, limit, spans, max_texts=REGEX_BATCH_TEXTS, max_chars=REGEX_BATCH_CHARS):
    """Split `(key, text, encoded)` items into requests, bounded by count, characters and body size.

    Yields `(items, body)`. An item whose request alone is larger than `limit` is yielded
    alone with the body `None`, and is not sent.
    """
    envelope = len(request_body([], spans))
    batch, size, chars = [], envelope, 0
    for item in items:
        _key, text, encoded = item
        if envelope + len(encoded) > limit:
            yield [item], None
            continue
        if batch and (len(batch) >= max_texts or chars + len(text) > max_chars
                      or size + 1 + len(encoded) > limit):
            yield batch, request_body([part for _k, _t, part in batch], spans)
            batch, size, chars = [], envelope, 0
        size += len(encoded) + (1 if batch else 0)
        batch.append(item)
        chars += len(text)
    if batch:
        yield batch, request_body([part for _k, _t, part in batch], spans)


def log_size_refusal(route, status, body_bytes, batch, reason):
    """Log a refused request with its sizes and the scanner reason, without any text."""
    log.warning("[regex-size] route=%s status=%s request_bytes=%d text_bytes=%s keys=%s reason=%s",
                route, status, body_bytes, [len(text.encode("utf-8")) for _k, text, _e in batch],
                [list(key) for key, _t, _e in batch], reason)


def scan_batches(items, route, version_field, version, *, spans=False):
    """Scan `(segment key, text)` items. Returns the results by key and the refused keys.

    The client keeps each request body at or below the scanner limit. A text whose request alone
    is above the limit is refused without a request. A 413 reply to a request of several
    texts sends each text alone, and a 413 reply to one text refuses that text.
    """
    limit = max_body_bytes()
    results: dict = {}
    refused: set = set()
    pending = [(key, text, encoded_text(text)) for key, text in items]
    for batch, body in request_batches(pending, limit, spans):
        stop_if_worker_is_stopping()
        if body is None:
            log_size_refusal(route, "not sent", len(request_body([batch[0][2]], spans)), batch,
                             f"above regex_scanner_max_body_bytes={limit}")
            refused.add(batch[0][0])
            continue
        try:
            reply = post_json([("regex-scanner", scanner_url(route))], {}, service="regex_scan",
                              body=body).data
        except requests.HTTPError as exc:
            response = exc.response
            if response is None or response.status_code != 413:
                raise
            log_size_refusal(route, 413, len(body), batch, response.text[:300])
            if len(batch) == 1:
                refused.add(batch[0][0])
                continue
            for item in batch:
                done, failed = scan_batches([item[:2]], route, version_field, version, spans=spans)
                results.update(done)
                refused |= failed
            continue
        if reply.get(version_field) != version:
            raise RuntimeError("The scanner version changed during the activity.")
        if spans and reply.get("spans_served") is not True:
            raise RuntimeError("The scanner did not serve the requested signal spans.")
        rows = reply.get("results", [])
        if len(rows) != len(batch) or any(row.get("error") for row in rows):
            raise RuntimeError("The scanner did not complete every requested text.")
        if spans and any(not isinstance(row.get("hits"), list) for row in rows):
            raise RuntimeError("The scanner reply has no signal hit list.")
        # The scanner returns one result for each text, in request order.
        results.update((key, row) for (key, _text, _encoded), row in zip(batch, rows))
    return results, refused


def validate_signal_hit(encoded: bytes, hit):
    start, end = hit["start"], hit["end"]
    if not isinstance(start, int) or not isinstance(end, int) or not 0 <= start < end <= len(encoded):
        raise ValueError("The scanner returned invalid signal offsets.")
    if encoded[start:end].decode("utf-8") != hit["text"]:
        raise ValueError("The scanner signal does not match its source bytes.")
    if hit["category"] not in load_calibration()["categories"] or hit["tier"] not in ("L", "M", "H"):
        raise ValueError("The scanner returned an unknown signal category or tier.")


def write_signal_rows(client, hits, watermarks):
    if hits:
        types = {"page_id": pa.uint32(), "scan_version": pa.uint64(),
                 "starts": pa.list_(pa.uint32()), "ends": pa.list_(pa.uint32()),
                 "flags": pa.list_(pa.list_(pa.string()))}
        for name in SIGNAL_ARRAYS:
            types.setdefault(name, pa.list_(pa.string()))
        for row in hits:
            if len({len(row[name]) for name in SIGNAL_ARRAYS}) != 1:
                raise ValueError("Signal occurrence arrays have different lengths.")
        insert_arrow_durable(client, "signal_hit", pa.table({
            name: pa.array([row[name] for row in hits], type=types.get(name, pa.string()))
            for name in hits[0]}))
    if watermarks:
        types = {"page_id": pa.uint32(), "text_version": pa.uint64(), "scan_version": pa.uint64()}
        insert_arrow_durable(client, "signal_scanned", pa.table({
            name: pa.array([row[name] for row in watermarks], type=types.get(name, pa.string()))
            for name in watermarks[0]}))
