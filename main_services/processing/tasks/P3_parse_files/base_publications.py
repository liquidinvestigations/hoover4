"""Records of the verified base OCR publication of each source (`automatic_ocr_base_publications`).

Advanced OCR computes its EasyOCR pass from a base publication: the Tesseract text of an
applied base plan. Each record names that plan, its publication epoch, a digest of its text
(`base_content_digest`) and a digest of each page text. Three writers write a record, each
under the metadata coordinator (`table_generations.apply_table_generation_command`):

1. the apply command of a verified base publication (`apply_automatic_state_command`);
2. the command of a verified reuse (`reuse_automatic_plan`);
3. the `record_base_publications` command, which the selection of the `advanced_ocr` step
   sends for applied plans that have no record, for example plans applied before the
   records existed. The selection verifies their live output first and sends no OCR request.

Advanced output never writes a record. Each write takes the next `dataset_revision` of the
dataset. The coordinator runs one command at a time, so the numbers follow the write order.
The newest number is the dependency revision of the `advanced_ocr` step: a new base
publication makes the step count again.
"""

import json

COLUMNS = ["collection_dataset", "hash", "source_kind", "base_plan_digest", "base_epoch", "base_content_digest",
           "page_digests", "dataset_revision", "revision"]


def dataset_revision(client, cd: str) -> int:
    """The newest `dataset_revision` of the dataset, or 0."""
    rows = client.query("SELECT max(dataset_revision) FROM automatic_ocr_base_publications "
                        "WHERE collection_dataset = {cd:String}", parameters={"cd": cd}).result_rows
    return int(rows[0][0] or 0) if rows else 0


def newest_records(client, cd: str, hashes) -> dict:
    """`{(hash, source_kind): {base_plan_digest, base_epoch, base_content_digest}}` of the newest record of each source."""
    from database.clickhouse import in_slices
    found = {}
    for values in in_slices(sorted(set(hashes))):
        for h, kind, plan_digest, epoch, content in client.query(
                "SELECT hash, source_kind, argMax(base_plan_digest, revision), argMax(base_epoch, revision), "
                "argMax(base_content_digest, revision) FROM automatic_ocr_base_publications "
                "WHERE collection_dataset = {cd:String} AND hash IN {h:Array(String)} GROUP BY hash, source_kind",
                parameters={"cd": cd, "h": values}).result_rows:
            found[(h, kind)] = dict(base_plan_digest=plan_digest, base_epoch=int(epoch), base_content_digest=content)
    return found


def write_record(client, cd: str, h: str, kind: str, plan_digest: str, epoch: int, content: str,
                 page_digests: list) -> int:
    """Write a record under the metadata coordinator. Return 1, or 0 when the newest record is equal.

    An equal record (plan, epoch and content) is not written again, so a reuse of an
    unchanged publication does not make the `advanced_ocr` step count again.
    """
    import time
    from database.clickhouse import insert_durable
    current = newest_records(client, cd, [h]).get((h, kind))
    if current == dict(base_plan_digest=plan_digest, base_epoch=int(epoch), base_content_digest=content):
        return 0
    revision = dataset_revision(client, cd) + 1
    insert_durable(client, "automatic_ocr_base_publications",
                   [[cd, h, kind, plan_digest, int(epoch), content, [tuple(item) for item in page_digests],
                     revision, time.time_ns() // 1000]], column_names=COLUMNS)
    return 1


def record_base_publications(client, command) -> int:
    """The `record_base_publications` command: write the records of verified applied plans.

    The manifest holds `dataset` and `entries`, each `{hash, source_kind, plan_digest, epoch,
    content, page_digests}`. An entry is written only while the newest plan row of the source
    is still its applied plan and the newest `published` receipt still has its epoch. Returns
    the count of written records.
    """
    from tasks.P3_parse_files.automatic_ocr import current_applied_plan_digest, published_epoch
    values = json.loads(command.manifest)
    cd, written = values["dataset"], 0
    for entry in values["entries"]:
        h = entry["hash"]
        if current_applied_plan_digest(client, cd, h) != entry["plan_digest"]:
            continue
        if published_epoch(client, cd, h, entry["plan_digest"]) != int(entry["epoch"]):
            continue
        written += write_record(client, cd, h, entry["source_kind"], entry["plan_digest"], int(entry["epoch"]),
                                entry["content"], entry["page_digests"])
    return written
