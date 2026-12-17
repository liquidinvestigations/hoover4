"""Select the sources of the `advanced_ocr` update step, and settle the step.

The step counts its work in a selection generation of mode `advanced`
(`automatic_ocr_selection_generations`). For each live OCR source with an accepted applied
plan, the selection compares the desired EasyOCR output (`tasks/advanced_ocr.py`) with the
output that the applied plan names. A source is selected when they differ:

* `advanced_missing`: the source has eligible pages and no EasyOCR output;
* `advanced_stale`: the EasyOCR output has other pages, another language, another gate or
  another base content;
* `advanced_extra`: the source has EasyOCR output and no eligible page now. The run removes it.

A source with an eligible language that EasyOCR cannot load gets a row with the state
`incompatible` and the reason `language:<code>`. The run does not read it, and the settlement
counts it. When such a source has stored EasyOCR output, for example after the base decided
another language, it gets a pending `advanced_extra` row instead, and the run removes the
output. Each pending row holds `pages:<count>`, the pages that the run recognizes.

Before the comparison the build writes the base publication records of the applied base plans
that have none (`initialize_records`): it verifies their live output and sends no OCR request.
"""

import json
import logging

from tasks.P_admin.automatic_ocr import (OCR_SOURCES_SQL, SELECTION_INSERT_ROWS, _Reader, _now_us,
                                         complete_generation, target_digest, valid_dispositions, write_generation)

log = logging.getLogger(__name__)

ADVANCED = "advanced"
ADVANCED_MISSING = "advanced_missing"
ADVANCED_STALE = "advanced_stale"
ADVANCED_EXTRA = "advanced_extra"
#: The state of a row whose language has no loadable EasyOCR code.
INCOMPATIBLE_STATE = "incompatible"
#: Applied plans that one query batch of the selection reads.
SELECTION_BATCH = 500
#: Plans that one `record_base_publications` command records.
INIT_BATCH = 50
#: Pages that one `record_base_publications` command reads from stored output. A plan with
#: more pages goes in a command of its own.
INIT_PAGES = 20_000
#: Records that one selection build writes at most. Each written record raises the dependency
#: revision of the target, so the next coordinator pass counts again and writes the next records.
INIT_LIMIT = 500


def target(collectionname: str, cd: str) -> dict:
    """The target of the `advanced_ocr` step.

    Off without the collection switch or without an EasyOCR URL. While EasyOCR has no stored
    observation and does not answer, the target names it in `waits_for`. Otherwise it holds
    the gate, the loadable EasyOCR codes and the dependency revision: the newest
    `dataset_revision` of the base publication records of the dataset.
    """
    from database.clickhouse import get_collection_client
    from tasks.advanced_ocr import gate_identity
    from tasks.automatic_ocr import DISABLED, UNKNOWN, capability_view
    from tasks.dataset_config import collection_advanced_ocr_enabled
    from tasks.P3_parse_files.base_publications import dataset_revision
    if not collection_advanced_ocr_enabled(collectionname):
        return {"advanced_ocr": "off"}
    easyocr = capability_view()["easyocr"]
    if easyocr["state"] == DISABLED:
        return {"advanced_ocr": "off"}
    if easyocr["state"] == UNKNOWN:
        return {"advanced_ocr": "on", "waits_for": ["easyocr"]}
    with get_collection_client(collectionname) as client:
        revision = dataset_revision(client, cd)
    return {"advanced_ocr": "on", "gate": gate_identity(), "easyocr": sorted(easyocr.get("available") or []),
            "revision": revision}


def _applied_sql() -> str:
    """The newest accepted applied plan of each live OCR source, with the fields that the selection needs."""
    from tasks.automatic_ocr import ACCEPTED_POLICY_VERSIONS
    pairs = ("arrayDistinct(arrayFlatten(arrayMap(p -> arrayConcat("
             "arrayMap(x -> (JSONExtractString(x, 'engine'), JSONExtractString(x, 'languages')), JSONExtractArrayRaw(p, 'passes')), "
             "arrayMap(x -> (JSONExtractString(x, 'engine'), JSONExtractString(x, 'languages')), JSONExtractArrayRaw(p, 'adopted')), "
             "arrayMap(x -> (JSONExtractString(x, 'engine'), JSONExtractString(x, 'languages')), JSONExtractArrayRaw(p, 'retained'))), "
             "JSONExtractArrayRaw(plan_json, 'pages'))))")
    retained = ("arrayFilter(x -> x > 0, arrayMap(p -> if(JSONLength(p, 'retained') > 0, JSONExtractUInt(p, 'page_id'), 0), "
                "JSONExtractArrayRaw(plan_json, 'pages')))")
    return ("SELECT hash, JSONExtractString(plan_json, 'source_kind'), plan_digest, "
            "JSONExtractRaw(plan_json, 'document_decision'), JSONExtractRaw(plan_json, 'advanced'), "
            f"JSONExtractRaw(plan_json, 'kept_advanced'), {pairs}, {retained}, "
            "arrayMap(p -> JSONExtractUInt(p, 'page_id'), JSONExtractArrayRaw(plan_json, 'pages')) "
            "FROM automatic_ocr_plans FINAL WHERE collection_dataset = {cd:String} AND state = 'applied' "
            f"AND policy_version IN ({', '.join(map(str, ACCEPTED_POLICY_VERSIONS))}) "
            "AND capability_digest IN {caps:Array(String)} "
            "AND (hash, revision) IN (SELECT hash, max(revision) FROM automatic_ocr_plans FINAL "
            "WHERE collection_dataset = {cd:String} GROUP BY hash) "
            f"AND hash IN ({OCR_SOURCES_SQL}) ORDER BY hash")


def applied_sources(reader, cd: str, caps: list) -> list:
    """One dict for each newest accepted applied plan of a live OCR source (`_applied_sql`)."""
    found = []
    for h, kind, plan_digest, decision, advanced, kept, pairs, retained, pages in reader.rows(
            _applied_sql(), {"cd": cd, "caps": list(caps)}):
        advanced = json.loads(advanced) if advanced else None
        kept = json.loads(kept) if kept else None
        stored = dict(advanced, plan_digest=plan_digest) if advanced else kept
        found.append(dict(
            hash=h, kind=kind, plan_digest=plan_digest, decision=json.loads(decision) if decision else None,
            base_digest=advanced["base_plan_digest"] if advanced else plan_digest, advanced=bool(advanced),
            stored=(stored or {}).get("coverage", "") if stored and stored.get("pages") else "",
            pairs={tuple(pair) for pair in pairs}, retained=[int(page) for page in retained],
            pages=[int(page) for page in pages]))
    return found


def _decisions_from_detection(reader, cd: str, sources: list, installed: dict) -> None:
    """Set `decision` of the sources without a stored one, from their current detection rows."""
    from database.clickhouse import in_slices
    from tasks.automatic_ocr import file_decision
    from tasks.P3_parse_files.ocr_detection import OCR_DETECTION_VERSION
    missing = {source["hash"]: source for source in sources if not source["decision"]}
    for hashes in in_slices(sorted(missing)):
        rows = {}
        for h, page, text, script, language, version, model, boxes in reader.rows(
                "SELECT hash, page_id, has_text, script, language, detector_version, model, box_count "
                "FROM ocr_detection FINAL WHERE collection_dataset = {cd:String} AND hash IN {h:Array(String)} "
                "AND detector_version = {v:UInt16} ORDER BY hash, page_id",
                {"cd": cd, "h": hashes, "v": OCR_DETECTION_VERSION}):
            rows.setdefault(h, []).append(dict(page_id=int(page), has_text=int(text), script=script,
                                               language=language, detector_version=int(version), model=model,
                                               boxes=int(boxes)))
        for h in hashes:
            source = missing[h]
            wanted = set(source["pages"])
            found = [row for row in rows.get(h, []) if row["page_id"] in wanted]
            if sorted(row["page_id"] for row in found) == sorted(wanted):
                source["decision"] = file_decision(source["kind"], found, installed)


def gate_pages(reader, cd: str, kind: str, pairs_by_hash: dict) -> dict:
    """`{hash: [page, ...]}` of the base pages that pass the SQL form of the gate."""
    from database.clickhouse import in_slices
    from tasks.advanced_ocr import base_text_parameters, base_text_sql, gate_parameters, gate_sql
    found = {}
    for hashes in in_slices(sorted(pairs_by_hash)):
        parameters = dict(base_text_parameters(cd, kind, {h: pairs_by_hash[h] for h in hashes}), **gate_parameters())
        for h, pages in reader.rows(f"SELECT hash, groupUniqArray(page) FROM ({base_text_sql(kind)}) "
                                    f"WHERE {gate_sql('text')} GROUP BY hash", parameters):
            found[h] = [int(page) for page in pages]
    return found


def initialize_records(client, reader, collectionname: str, cd: str, sources: list, records: dict) -> int:
    """Write the base publication records of applied base plans without a record of their plan.

    Each such plan is verified first: its live labels, text, parts and result rows must be
    its publication (`verify_current_publication`). A plan that does not verify gets no
    record, and the `ocr` step settles it. No OCR request runs. The records go through the
    metadata coordinator in commands of at most `INIT_BATCH` plans and `INIT_PAGES` pages. The
    command reads the page digests from the stored output, so the size of a command does not
    depend on the pages, and the pages bound its time on the coordinator. One build sends at most
    `INIT_LIMIT` records, so a coordinator pass stays short on a large dataset. Returns the
    count of written records.
    """
    from types import SimpleNamespace
    from tasks.P3_parse_files.automatic_ocr import (ReuseRefused, base_publication_content, load_plan,
                                                    verify_current_publication)
    from tasks.P3_parse_files.table_generations import GenerationCommand, send_command
    params = SimpleNamespace(collectionname=collectionname, collection_dataset=cd)
    missing = [source for source in sources if not source["advanced"]
               and (records.get((source["hash"], source["kind"])) or {}).get("base_plan_digest") != source["plan_digest"]]
    entries, written, refused, sent, pages_in_batch = [], 0, 0, 0, 0

    def send():
        nonlocal written, entries, pages_in_batch
        if entries:
            written += send_command(GenerationCommand(
                collectionname, f"base-publications-{cd}", "record_base_publications",
                manifest=json.dumps(dict(dataset=cd, entries=entries)).encode()))
        entries, pages_in_batch = [], 0

    for source in missing:
        if sent >= INIT_LIMIT:
            break
        plan = load_plan(client, cd, source["hash"], source["plan_digest"])
        if plan is None:
            continue
        try:
            epoch = verify_current_publication(client, params, source["hash"], plan)
        except ReuseRefused as exc:
            refused += 1
            log.info("[updates] the base publication of %s is not verified: %s", source["hash"], exc)
            continue
        content, pages = base_publication_content(client, plan)
        if entries and pages_in_batch + len(pages) > INIT_PAGES:
            send()
        entries.append(dict(hash=source["hash"], source_kind=source["kind"], plan_digest=source["plan_digest"],
                            epoch=epoch, content=content))
        pages_in_batch += len(pages)
        sent += 1
        if len(entries) >= INIT_BATCH or pages_in_batch >= INIT_PAGES:
            send()
    send()
    if missing:
        log.info("[updates] base publication records of %s: %d written, %d not verified, %d without a record, "
                 "limit %d", cd, written, refused, len(missing), INIT_LIMIT)
    return written


def selection_rows(client, reader, collectionname: str, cd: str, wanted: dict) -> tuple[list, dict]:
    """`(rows, counts)` of an advanced generation: `(hash, kind, reasons, state)` and the counts of each status."""
    from tasks.P3_parse_files.base_publications import newest_records
    from tasks.advanced_ocr import ELIGIBLE, INCOMPATIBLE, advanced_pass, make_section
    from tasks.automatic_ocr import accepted_capability_digests, capability_view, installed_models
    installed = installed_models(capability_view())
    sources = applied_sources(reader, cd, accepted_capability_digests(installed))
    records = newest_records(client, cd, [source["hash"] for source in sources])
    if initialize_records(client, reader, collectionname, cd, sources, records):
        records = newest_records(client, cd, [source["hash"] for source in sources])
    rows, counts = [], {}
    for start in range(0, len(sources), SELECTION_BATCH):
        batch = sources[start:start + SELECTION_BATCH]
        _decisions_from_detection(reader, cd, batch, installed)
        chosen, needs = {}, {}
        for source in batch:
            record = records.get((source["hash"], source["kind"]))
            if not record or record["base_plan_digest"] != source["base_digest"] or not source["decision"]:
                counts["unrecorded"] = counts.get("unrecorded", 0) + 1
                continue
            chosen[source["hash"]] = advanced_pass(source["decision"], source["pairs"], wanted["easyocr"])
            if chosen[source["hash"]]["status"] == ELIGIBLE:
                group = "image" if source["kind"] == "image" else "pdf"
                needs.setdefault(group, {})[source["hash"]] = sorted(source["pairs"])
        eligible = {}
        for group, pairs_by_hash in needs.items():
            eligible.update(gate_pages(reader, cd, group if group == "image" else "original", pairs_by_hash))
        for source in batch:
            found = chosen.get(source["hash"])
            if found is None:
                continue
            section = make_section(source["base_digest"], records[(source["hash"], source["kind"])], found,
                                   eligible.get(source["hash"], []), source["retained"])
            counts[section["status"]] = counts.get(section["status"], 0) + 1
            if section["status"] == INCOMPATIBLE and not source["stored"]:
                rows.append((source["hash"], source["kind"], [INCOMPATIBLE, f"language:{found['language']}"],
                             INCOMPATIBLE_STATE))
                continue
            if section["coverage"] == source["stored"]:
                continue
            reason = (ADVANCED_EXTRA if not section["coverage"] else
                      ADVANCED_STALE if source["stored"] else ADVANCED_MISSING)
            rows.append((source["hash"], source["kind"], [reason, f"pages:{len(section['pages'])}"], "pending"))
    return rows, counts


def build_generation(client, collectionname: str, cd: str, wanted: dict) -> dict:
    """Write an advanced generation: `building`, its rows, then `complete`. Returns `{generation_id, rows, counts, read_bytes}`.

    A source with a valid `advanced` disposition gets the state `terminal`.
    """
    from datetime import datetime, timezone
    from database.clickhouse import insert_durable
    from tasks.automatic_ocr import digest
    target = target_digest(wanted)
    revision = str(wanted["revision"])
    created = datetime.now(timezone.utc).replace(tzinfo=None)
    generation_id = f"{digest([cd, ADVANCED, target, revision])[:16]}-{_now_us()}"
    reader = _Reader(client)
    write_generation(client, cd, generation_id, ADVANCED, target, revision, "building", 0, created)
    found, counts = selection_rows(client, reader, collectionname, cd, wanted)
    terminal = valid_dispositions(reader, cd, ADVANCED, target) if found else set()
    rows = [[cd, generation_id, h, kind, reasons,
             "terminal" if state == "pending" and (h, kind) in terminal else state, _now_us()]
            for h, kind, reasons, state in sorted(found)]
    for start in range(0, len(rows), SELECTION_INSERT_ROWS):
        insert_durable(client, "automatic_ocr_selection", rows[start:start + SELECTION_INSERT_ROWS],
                       column_names=["collection_dataset", "generation_id", "hash", "source_kind", "reasons",
                                     "state", "revision"])
    write_generation(client, cd, generation_id, ADVANCED, target, revision, "complete", len(rows), created)
    log.info("[updates] advanced OCR selection %s of %s: %d rows, %d bytes read, counts %s",
             generation_id, cd, len(rows), reader.read_bytes, json.dumps(counts, sort_keys=True))
    return dict(generation_id=generation_id, rows=len(rows), counts=counts, read_bytes=reader.read_bytes)


def select_generation(client, collectionname: str, cd: str, wanted: dict) -> dict:
    """The complete advanced generation of the target. It is built when none exists. Returns `{generation_id, built, ...}`."""
    existing = complete_generation(client, cd, ADVANCED, target_digest(wanted), str(wanted["revision"]))
    if existing:
        return dict(generation_id=existing, built=False)
    return dict(build_generation(client, collectionname, cd, wanted), built=True)


def pending_pages(client, cd: str, generation_id: str) -> int:
    """The pages of the `pending` rows of a generation (their `pages:<count>` reason)."""
    rows = client.query("SELECT sum(toUInt64OrZero(substring(arrayFirst(r -> startsWith(r, 'pages:'), reasons), 7))) "
                        "FROM automatic_ocr_selection FINAL WHERE collection_dataset = {cd:String} "
                        "AND generation_id = {g:String} AND state = 'pending'",
                        parameters={"cd": cd, "g": generation_id}).result_rows
    return int(rows[0][0] or 0) if rows else 0


def incompatible_languages(client, cd: str, generation_id: str) -> dict:
    """`{language: files}` of the `incompatible` rows of a generation."""
    return {language: int(files) for language, files in client.query(
        "SELECT substring(arrayFirst(r -> startsWith(r, 'language:'), reasons), 10) AS language, count() "
        "FROM automatic_ocr_selection FINAL WHERE collection_dataset = {cd:String} AND generation_id = {g:String} "
        "AND state = {s:String} GROUP BY language ORDER BY language",
        parameters={"cd": cd, "g": generation_id, "s": INCOMPATIBLE_STATE}).result_rows}


def settle_generation(client, cd: str, generation_id: str) -> tuple:
    """The settlement of the `advanced_ocr` step: `(settled, message)`.

    It first repairs the rows of plans that were applied before their row update. The step
    settles when the generation has no `pending` row. The message counts the files and the
    pages that wait, the files whose language EasyOCR cannot read, by language, the terminal
    files and the files whose base changed during the run (`superseded`). The next count
    selects a superseded file again against its new base.
    """
    from tasks.P_admin.automatic_ocr import repair_applied_rows
    repair_applied_rows(client, cd, generation_id)
    states = dict(client.query("SELECT state, count() FROM automatic_ocr_selection FINAL "
        "WHERE collection_dataset = {cd:String} AND generation_id = {g:String} GROUP BY state",
        parameters={"cd": cd, "g": generation_id}).result_rows)
    pending = int(states.get("pending", 0))
    languages = incompatible_languages(client, cd, generation_id)
    named = ", ".join(f"{language} {files}" for language, files in languages.items())
    message = (f"{pending} files with {pending_pages(client, cd, generation_id)} pages wait for Advanced OCR. "
               f"{sum(languages.values())} files have a language that EasyOCR cannot read"
               + (f" ({named})" if named else "") + ". "
               f"{int(states.get('terminal', 0))} files have a terminal error. "
               f"{int(states.get('superseded', 0))} files got a new base OCR during the run and wait for the next count.")
    return pending == 0, message
