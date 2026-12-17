"""Reuse of the applied automatic OCR publication: the comparison, the refusals and the coordinator command."""

import json
from types import SimpleNamespace

import pytest

from tasks.automatic_ocr import make_plan, ready_view
from tasks.P3_parse_files import automatic_ocr
from tasks.P3_parse_files.automatic_ocr import ReuseRefused

INSTALLED = {"tesseract": ["eng", "deu", "Latin"], "easyocr": []}


def row(page, language, boxes, has_text=1):
    return dict(page_id=page, has_text=has_text, script="Latin" if has_text else "", language=language,
                detector_version=1, model="Latin" if has_text else "", boxes=boxes)


ROWS = [row(1, "en", 135), row(2, "en", 58), row(3, "de", 20)]


def plan_of(rows, **fields):
    return dict(make_plan("d", "h", "revision", "original", rows, INSTALLED, 1), **fields)


def test_the_current_decision_is_reused():
    automatic_ocr.compare_decision(plan_of(ROWS), ROWS, [1, 2, 3], INSTALLED)


def test_a_change_of_the_box_counts_alone_is_not_reused():
    # The same page languages and the same pass, other box counts: another decision identity.
    weights = [row(1, "en", 100), row(2, "en", 58), row(3, "de", 25)]
    plan = plan_of(ROWS)
    assert plan["document_decision"]["passes"] == make_plan("d", "h", "r", "original", weights, INSTALLED, 1)[
        "document_decision"]["passes"]
    with pytest.raises(ReuseRefused, match="decision_changed"):
        automatic_ocr.compare_decision(plan, weights, [1, 2, 3], INSTALLED)


def test_missing_detection_and_other_pages_are_not_reused():
    with pytest.raises(ReuseRefused, match="detection_incomplete"):
        automatic_ocr.compare_decision(plan_of(ROWS), ROWS[:2], [1, 2, 3], INSTALLED)
    with pytest.raises(ReuseRefused, match="pages_changed"):
        automatic_ocr.compare_decision(plan_of(ROWS), ROWS + [row(4, "en", 9)], [1, 2, 3, 4], INSTALLED)


def old_plan(pairs):
    """A plan of policy 2 without `document_decision`, whose pages hold only adopted entries."""
    return dict(source_kind="original", policy_version=2, pages=[
        dict(page_id=page, status="ready", passes=[], adopted=[dict(engine=engine, languages=languages)])
        for page, (engine, languages) in pairs.items()])


def test_an_old_plan_with_only_adopted_entries_gives_its_engines():
    automatic_ocr.compare_decision(old_plan({1: ("tesseract", "eng"), 2: ("tesseract", "eng"),
                                             3: ("tesseract", "eng")}), ROWS, [1, 2, 3], INSTALLED)
    with pytest.raises(ReuseRefused, match="passes_changed"):
        automatic_ocr.compare_decision(old_plan({1: ("tesseract", "eng"), 2: ("tesseract", "eng"),
                                                 3: ("tesseract", "deu")}), ROWS, [1, 2, 3], INSTALLED)
    plan = old_plan({1: ("tesseract", "eng"), 2: ("tesseract", "eng"), 3: ("tesseract", "eng")})
    plan["pages"][2]["adopted"] = []
    with pytest.raises(ReuseRefused, match="page_set_changed"):
        automatic_ocr.compare_decision(plan, ROWS, [1, 2, 3], INSTALLED)


def test_retained_text_is_reused_only_on_a_page_without_text():
    rows = ROWS[:2] + [row(3, "und", 0, has_text=0)]
    plan = plan_of(rows)
    plan["pages"][2]["retained"] = [dict(engine="tesseract", languages="eng")]
    automatic_ocr.compare_decision(plan, rows, [1, 2, 3], INSTALLED)
    plan = plan_of(ROWS)
    plan["pages"][2]["retained"] = [dict(engine="tesseract", languages="eng")]
    with pytest.raises(ReuseRefused, match="retained_text_page"):
        automatic_ocr.compare_decision(plan, ROWS, [1, 2, 3], INSTALLED)


class _Client:
    def __init__(self, rows=None):
        self.rows, self.queries = list(rows or []), []

    def query(self, sql, parameters=None):
        self.queries.append((sql, parameters))
        return SimpleNamespace(result_rows=self.rows.pop(0) if self.rows else [])


def comparison(monkeypatch, plan, selection=None):
    client = _Client([[(json.dumps(plan), "applied", 5)]])
    params = SimpleNamespace(collection_dataset="d", collectionname="c", op_id="op")
    return automatic_ocr.compare_publication(client, params, "h", "original", [1, 2, 3], "revision",
                                             ready_view(INSTALLED), selection)


def test_a_newly_required_advanced_pass_is_not_reused(monkeypatch):
    monkeypatch.setattr(automatic_ocr, "open_repair", lambda *args: "")
    monkeypatch.setattr(automatic_ocr, "detection_rows", lambda *args: ROWS)
    monkeypatch.setattr(automatic_ocr, "verify_current_publication", lambda *args: 5)
    monkeypatch.setattr(automatic_ocr, "verify_live_objects", lambda *args: None)
    monkeypatch.setattr(automatic_ocr, "read_outputs", lambda *args: {})
    plan = plan_of(ROWS)
    assert comparison(monkeypatch, plan) == (plan, 5)
    # The run now requires an advanced coverage that the plan does not have.
    monkeypatch.setattr(automatic_ocr, "wanted_advanced", lambda selection, found: ["easyocr:en"])
    with pytest.raises(ReuseRefused, match="advanced_coverage_changed"):
        comparison(monkeypatch, plan)


def test_an_advanced_run_reuses_nothing_and_a_base_run_keeps_the_advanced_coverage():
    plan = plan_of(ROWS)
    assert automatic_ocr.wanted_advanced({"mode": "advanced"}, plan) is None
    assert automatic_ocr.wanted_advanced({"mode": "base"}, plan) == automatic_ocr.wanted_advanced(None, plan) == []
    # A base run keeps the EasyOCR output of Advanced OCR that the plan names: kept or its own.
    kept = dict(plan, kept_advanced=dict(engine="easyocr", languages="en", pages=[1], coverage="c1"))
    assert automatic_ocr.wanted_advanced(None, kept) == automatic_ocr.plan_advanced(kept) == ["c1"]
    advanced = dict(plan, advanced=dict(engine="easyocr", languages="en", pages=[1, 2], coverage="c2"))
    assert automatic_ocr.wanted_advanced({"mode": "repair"}, advanced) == ["c2"]
    assert automatic_ocr.plan_advanced(dict(plan, kept_advanced=dict(engine="easyocr", languages="en", pages=[],
                                                                     coverage=""))) == []
    with pytest.raises(ReuseRefused, match="advanced_coverage_changed"):
        comparison(None, plan, {"mode": "advanced", "generation_id": "g"})


@pytest.mark.parametrize("fields,reason", [
    (dict(policy_version=1), "policy_changed"),
    (dict(capability_digest="other"), "capability_changed"),
    (dict(source_revision="other"), "source_changed"),
])
def test_a_plan_of_another_identity_is_not_reused(fields, reason):
    with pytest.raises(ReuseRefused, match=reason):
        comparison(None, plan_of(ROWS, **fields))


def test_an_outstanding_repair_is_not_reused(monkeypatch):
    monkeypatch.setattr(automatic_ocr, "open_repair", lambda *args: "repair_mark_open")
    with pytest.raises(ReuseRefused, match="repair_mark_open"):
        comparison(monkeypatch, plan_of(ROWS))


def test_a_plan_that_is_not_applied_is_not_reused():
    client = _Client([[(json.dumps(plan_of(ROWS)), "published", 5)]])
    params = SimpleNamespace(collection_dataset="d", collectionname="c", op_id="op")
    with pytest.raises(ReuseRefused, match="no_applied_plan"):
        automatic_ocr.compare_publication(client, params, "h", "original", [1, 2, 3], "revision",
                                          ready_view(INSTALLED), None)


def test_another_published_plan_is_not_reused():
    client = _Client([[("other", 6)]])
    params = SimpleNamespace(collection_dataset="d", collectionname="c", op_id="op")
    with pytest.raises(ReuseRefused, match="publication_changed"):
        automatic_ocr.verify_current_publication(client, params, "h", plan_of(ROWS))


def test_a_deleted_object_is_not_reused(monkeypatch):
    from database import s3
    plan = dict(source_kind="image")
    outputs = {"o": dict(engine="tesseract", languages="eng", pages=[(1, "text")], blob_key="k", size_bytes=3)}

    class Missing(Exception):
        code = "NoSuchKey"

    class Store:
        def __init__(self, result):
            self.result = result

        def stat_object(self, bucket, key):
            if isinstance(self.result, Exception):
                raise self.result
            return SimpleNamespace(size=self.result)

    monkeypatch.setattr(s3, "collection_bucket", lambda name: "bucket")
    monkeypatch.setattr(s3, "get_s3_client", lambda: Store(3))
    automatic_ocr.verify_live_objects("c", plan, outputs)
    monkeypatch.setattr(s3, "get_s3_client", lambda: Store(Missing()))
    with pytest.raises(ReuseRefused, match="object_missing"):
        automatic_ocr.verify_live_objects("c", plan, outputs)
    monkeypatch.setattr(s3, "get_s3_client", lambda: Store(9))
    with pytest.raises(ReuseRefused, match="object_changed"):
        automatic_ocr.verify_live_objects("c", plan, outputs)
    # A store outage proves nothing about the object, so it raises.
    monkeypatch.setattr(s3, "get_s3_client", lambda: Store(ConnectionError("down")))
    with pytest.raises(ConnectionError):
        automatic_ocr.verify_live_objects("c", plan, outputs)


def test_a_competing_publication_before_the_command_refuses_the_reuse(monkeypatch):
    from tasks import ocr_phases
    from tasks.P3_parse_files import table_generations
    lines = []
    monkeypatch.setattr(ocr_phases, "emit", lambda op, file, phase, ms, **fields: lines.append((phase, fields)))
    plan = plan_of(ROWS)
    monkeypatch.setattr(automatic_ocr, "compare_publication", lambda *args: (plan, 4))
    monkeypatch.setattr(automatic_ocr, "base_publication_content", lambda client, found: ("content", [["l", 1, "d"]]))
    sent = []
    monkeypatch.setattr(table_generations, "send_command", lambda command: sent.append(command) or 0)
    params = SimpleNamespace(collection_dataset="d", collectionname="c", op_id="op")
    total = ocr_phases.PhaseRecord()
    assert automatic_ocr.reuse_publication(None, params, "h", "original", [], "", {}, None, total) is None
    assert [command.action for command in sent] == ["reuse_ocr_plan"]
    # A base plan sends the digest of its base content, for the base publication record of a
    # verified reuse. The command reads the page digests itself.
    assert json.loads(sent[0].manifest) == dict(dataset="d", plan_digest=plan["plan_digest"], publication_epoch=4,
                                                base_content_digest="content")
    assert lines[-1][0] == "reuse" and lines[-1][1]["result"] == "refused"
    assert lines[-1][1]["reason"] == "publication_changed"
    monkeypatch.setattr(table_generations, "send_command", lambda command: 1)
    reused = automatic_ocr.reuse_publication(None, params, "h", "original", [], "", {}, None, total)
    assert automatic_ocr.completion(reused, "reused") == dict(outcome="reused", digest=plan["plan_digest"], epoch=4)
    assert lines[-1][1]["result"] == "reused" and total.reused == 1


@pytest.mark.parametrize("epoch,marks,expected", [(4, [], 1), (5, [], 0), (4, [{"blob_key": "k"}], 0)])
def test_the_coordinator_command_compares_the_epoch(monkeypatch, epoch, marks, expected):
    from tasks import ocr_repair_marks
    from tasks.P3_parse_files.table_generations import GenerationCommand
    plan = plan_of(ROWS)
    monkeypatch.setattr(automatic_ocr, "current_applied_plan", lambda client, cd, h: (plan, 9))
    monkeypatch.setattr(ocr_repair_marks, "open_marks", lambda *args: marks)
    monkeypatch.setattr(automatic_ocr, "published_epoch", lambda client, cd, h, digest: epoch)

    def full_comparison(*args):
        raise AssertionError("the command read the live output again")
    monkeypatch.setattr(automatic_ocr, "verify_current_publication", full_comparison)
    command = GenerationCommand("c", "h", "reuse_ocr_plan", owner_op="op", manifest=json.dumps(
        dict(dataset="d", plan_digest=plan["plan_digest"], publication_epoch=4)).encode())
    assert automatic_ocr.reuse_automatic_plan(None, command) == expected


def large_plan(pages=4124, parts=129):
    """A base plan of a PDF with `pages` pages in `parts` source parts, as the F1 file of the demo."""
    rows = [row(page, "en", 100) for page in range(1, pages + 1)]
    size = -(-pages // parts)
    source_parts = [dict(part_index=index, first_page=first, last_page=min(first + size - 1, pages),
                         s3_path=f"s3://bucket/derived/automatic-ocr-source/d/h/revision/{first}.pdf")
                    for index, first in enumerate(range(1, pages + 1, size))]
    return plan_of(rows, source_parts=source_parts, claim_version=4)


def test_the_reuse_command_of_a_large_file_stays_small(monkeypatch):
    """The payload of the command does not grow with the pages or parts of the file (Temporal limit 512 KiB)."""
    from temporalio.converter import default
    from tasks import ocr_phases
    from tasks.advanced_ocr import base_content
    from tasks.P3_parse_files import table_generations
    from tasks.payload_guard import payload_size
    plan = large_plan()
    assert len(plan["source_parts"]) == 129 and len(plan["pages"]) == 4124
    sources = {"pdfocr_tesseract_eng": [(page, f"text of page {page} " * 40) for page in range(1, 4125)],
               "pdftotext": [(page, f"layer of page {page} " * 40) for page in range(1, 4125)]}
    monkeypatch.setattr(automatic_ocr, "compare_publication", lambda *args: (plan, 4))
    monkeypatch.setattr(automatic_ocr, "base_publication_content", lambda client, found: base_content(sources))
    monkeypatch.setattr(ocr_phases, "emit", lambda *args, **kwargs: None)
    sent = []
    monkeypatch.setattr(table_generations, "send_command", lambda command: sent.append(command) or 1)
    params = SimpleNamespace(collection_dataset="d", collectionname="c", op_id="op")
    assert automatic_ocr.reuse_publication(None, params, "h", "original", [], "", {}, None, ocr_phases.PhaseRecord())
    size = payload_size(default().payload_converter.to_payloads([sent[0]])[0])
    assert size < 4096
    # The page digests alone, as the earlier manifest held them, pass the limit of one payload.
    earlier = table_generations.GenerationCommand("c", "h", "reuse_ocr_plan", owner_op="op", manifest=json.dumps(
        dict(json.loads(sent[0].manifest), base_content=dict(zip(("digest", "pages"), base_content(sources))))).encode())
    assert payload_size(default().payload_converter.to_payloads([earlier])[0]) > 512 * 1024


def base_command(**base):
    from tasks.P3_parse_files.table_generations import GenerationCommand
    plan = plan_of(ROWS)
    return plan, GenerationCommand("c", "h", "reuse_ocr_plan", owner_op="op", manifest=json.dumps(
        dict(dataset="d", plan_digest=plan["plan_digest"], publication_epoch=4, **base)).encode())


@pytest.mark.parametrize("stored,written", [("content", [("content", [["l", 1, "d"]])]), ("other", [])])
def test_the_command_reads_the_page_digests_of_the_record(monkeypatch, stored, written):
    from tasks import ocr_repair_marks
    from tasks.P3_parse_files import base_publications
    plan, command = base_command(base_content_digest="content")
    monkeypatch.setattr(automatic_ocr, "current_applied_plan", lambda client, cd, h: (plan, 9))
    monkeypatch.setattr(ocr_repair_marks, "open_marks", lambda *args: [])
    monkeypatch.setattr(automatic_ocr, "published_epoch", lambda client, cd, h, digest: 4)
    monkeypatch.setattr(base_publications, "newest_records", lambda client, cd, hashes: {})
    monkeypatch.setattr(automatic_ocr, "base_publication_content", lambda client, found: (stored, [["l", 1, "d"]]))
    writes = []
    monkeypatch.setattr(base_publications, "write_record", lambda client, cd, h, kind, digest, epoch, content, pages:
                        writes.append((content, pages)) or 1)
    # Stored output with another content digest refuses the reuse and writes no record.
    assert automatic_ocr.reuse_automatic_plan(None, command) == (1 if written else 0)
    assert writes == written


def test_the_command_reads_no_output_when_the_record_is_equal(monkeypatch):
    from tasks import ocr_repair_marks
    from tasks.P3_parse_files import base_publications
    plan, command = base_command(base_content_digest="content")
    monkeypatch.setattr(automatic_ocr, "current_applied_plan", lambda client, cd, h: (plan, 9))
    monkeypatch.setattr(ocr_repair_marks, "open_marks", lambda *args: [])
    monkeypatch.setattr(automatic_ocr, "published_epoch", lambda client, cd, h, digest: 4)
    monkeypatch.setattr(base_publications, "newest_records", lambda client, cd, hashes: {("h", "original"): dict(
        base_plan_digest=plan["plan_digest"], base_epoch=4, base_content_digest="content")})
    monkeypatch.setattr(automatic_ocr, "base_publication_content", lambda *args: pytest.fail("the output was read"))
    assert automatic_ocr.reuse_automatic_plan(None, command) == 1


def test_an_earlier_manifest_with_page_digests_is_written(monkeypatch):
    from tasks import ocr_repair_marks
    from tasks.P3_parse_files import base_publications
    plan, command = base_command(base_content=dict(digest="content", pages=[["l", 1, "d"]]))
    monkeypatch.setattr(automatic_ocr, "current_applied_plan", lambda client, cd, h: (plan, 9))
    monkeypatch.setattr(ocr_repair_marks, "open_marks", lambda *args: [])
    monkeypatch.setattr(automatic_ocr, "published_epoch", lambda client, cd, h, digest: 4)
    monkeypatch.setattr(automatic_ocr, "base_publication_content", lambda *args: pytest.fail("the output was read"))
    writes = []
    monkeypatch.setattr(base_publications, "write_record", lambda client, cd, h, kind, digest, epoch, content, pages:
                        writes.append((content, pages)) or 1)
    assert automatic_ocr.reuse_automatic_plan(None, command) == 1
    assert writes == [("content", [["l", 1, "d"]])]


def test_the_coordinator_command_refuses_a_changed_plan_or_publication(monkeypatch):
    from tasks import ocr_repair_marks
    from tasks.P3_parse_files.table_generations import GenerationCommand
    plan = plan_of(ROWS)
    command = GenerationCommand("c", "h", "reuse_ocr_plan", owner_op="op", manifest=json.dumps(
        dict(dataset="d", plan_digest=plan["plan_digest"], publication_epoch=4)).encode())
    monkeypatch.setattr(ocr_repair_marks, "open_marks", lambda *args: [])
    monkeypatch.setattr(automatic_ocr, "current_applied_plan", lambda client, cd, h: None)
    assert automatic_ocr.reuse_automatic_plan(None, command) == 0
    monkeypatch.setattr(automatic_ocr, "current_applied_plan", lambda client, cd, h: (plan, 9))
    # The newest `published` receipt names another plan.
    monkeypatch.setattr(automatic_ocr, "published_epoch", lambda client, cd, h, digest: None)
    assert automatic_ocr.reuse_automatic_plan(None, command) == 0


def test_a_reused_source_writes_no_plan_claim_or_detection(monkeypatch):
    from database import clickhouse
    from tasks import ocr_phases
    from tasks.P3_parse_files import ocr_detection, pdf_parts, table_generations
    from tasks.P3_parse_files.batch_runner import BatchFile, StageBatchParams
    plan = dict(plan_of(ROWS), claim_version=4)
    monkeypatch.setattr(clickhouse, "get_collection_client", lambda name: _ContextClient())
    monkeypatch.setattr(pdf_parts, "live_hashes", lambda client, cd, hashes: set(hashes))
    monkeypatch.setattr(automatic_ocr, "pinned_plan", lambda *args: None)
    monkeypatch.setattr(automatic_ocr, "capability_view", lambda: ready_view(INSTALLED))
    monkeypatch.setattr(automatic_ocr, "source_state", lambda *args: ([1, 2, 3], [], "revision"))
    monkeypatch.setattr(automatic_ocr, "reuse_publication", lambda *args: plan)
    forbidden = lambda *args, **kwargs: pytest.fail("a reused source detects, plans or claims")
    monkeypatch.setattr(ocr_detection, "_detect_file", forbidden)
    monkeypatch.setattr(automatic_ocr, "write_plan", forbidden)
    monkeypatch.setattr(table_generations, "send_command", forbidden)
    monkeypatch.setattr(clickhouse, "insert_durable", forbidden)
    monkeypatch.setattr(ocr_phases, "emit", lambda *args, **kwargs: None)
    file = BatchFile("h", "", source_kind="original")
    params = StageBatchParams("c", "d", "", [file], "op")
    assert automatic_ocr.execute_file(params, file, contract=2) == dict(outcome="reused", digest=plan["plan_digest"],
                                                                         epoch=4)
    # The ingestion path keeps its result shape and writes no prepared receipt either.
    assert automatic_ocr.execute_file(params, file, reuse=True) == plan["plan_digest"]
    # The earlier contract without `reuse` does not compare.
    monkeypatch.setattr(automatic_ocr, "reuse_publication", forbidden)
    monkeypatch.setattr(automatic_ocr, "require_observed", lambda view: (_ for _ in ()).throw(RuntimeError("planned")))
    with pytest.raises(RuntimeError, match="planned"):
        automatic_ocr._execute_file(params, file, ocr_phases.PhaseRecord())


class _ContextClient(_Client):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False
