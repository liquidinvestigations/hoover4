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

A command manifest holds the content digest of a record and no page digests, so its size
does not depend on the count of pages (the Temporal payload limit). The command reads the
page digests from the stored output of the plan when it writes the record
(`write_stored_record`).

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


def write_stored_record(client, plan: dict, epoch: int, content: str) -> int | None:
    """Write the record of an applied base `plan` with the page digests of its stored output.

    The page digests are read only when the newest record differs. Returns 1 when the record
    is written, 0 when the newest record is equal, and None when the stored output gives
    another content digest than `content`.
    """
    from tasks.P3_parse_files.automatic_ocr import base_publication_content
    cd, h, kind = plan["dataset"], plan["file_hash"], plan["source_kind"]
    current = newest_records(client, cd, [h]).get((h, kind))
    if current == dict(base_plan_digest=plan["plan_digest"], base_epoch=int(epoch), base_content_digest=content):
        return 0
    found, pages = base_publication_content(client, plan)
    if found != content:
        return None
    return write_record(client, cd, h, kind, plan["plan_digest"], epoch, content, pages)


def record_base_publications(client, command) -> int:
    """The `record_base_publications` command: write the records of verified applied plans.

    The manifest holds `dataset` and `entries`, each `{hash, source_kind, plan_digest, epoch,
    content}`. An entry is written only while the newest plan row of the source is still its
    applied plan, the newest `published` receipt still has its epoch, and the stored output
    still gives its content digest. An entry of an earlier activity also holds
    `page_digests`, and the command writes them. Returns the count of written records.
    """
    from tasks.P3_parse_files.automatic_ocr import current_applied_plan_digest, load_plan, published_epoch
    values = json.loads(command.manifest)
    cd, written = values["dataset"], 0
    for entry in values["entries"]:
        h = entry["hash"]
        if current_applied_plan_digest(client, cd, h) != entry["plan_digest"]:
            continue
        if published_epoch(client, cd, h, entry["plan_digest"]) != int(entry["epoch"]):
            continue
        if "page_digests" in entry:
            written += write_record(client, cd, h, entry["source_kind"], entry["plan_digest"], int(entry["epoch"]),
                                    entry["content"], entry["page_digests"])
            continue
        plan = load_plan(client, cd, h, entry["plan_digest"])
        if plan is not None:
            written += write_stored_record(client, plan, int(entry["epoch"]), entry["content"]) or 0
    return written
