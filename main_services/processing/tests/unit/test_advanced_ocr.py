"""The rules of Advanced OCR: the page gate, the EasyOCR language map, the pass and the plan views."""

import pytest

from tasks import advanced_ocr
from tasks.advanced_ocr import (ELIGIBLE, INCOMPATIBLE, NO_ELIGIBLE_PAGE, NO_KNOWN_LANGUAGE, NOT_TESSERACT,
                                advanced_pass, base_language, easyocr_code, execution_view, live_advanced,
                                make_section, page_counts, page_eligible)

#: `languages_available` of the demo EasyOCR service: `languages_supported` without
#: `bgc`, `mni`, `sa` and `ta`. `fi` is in neither list.
AVAILABLE = sorted(set("""abq ady af ang ar as ava az be bg bh bho bn bs ch_sim ch_tra che cs cy da dar de en es et
fa fr ga gom hi hr hu id inh is it ja kbd kn ko ku la lbe lez lt lv mah mai mi mn mr ms mt ne new nl no oc pi pl pt
ro rs_cyrillic rs_latin ru sck sk sl sq sv sw tab te th tjk tl tr ug uk ur uz vi""".split()))

WORDS = " ".join(["word"] * 30)


@pytest.mark.parametrize("text,eligible", [
    ("", False),
    ("   \n\t ", False),
    (WORDS, True),
    (" ".join(["word"] * 29), False),
    # Single letters are no words.
    (" ".join(["a"] * 60), False),
    # Digits are no letters: 30 words, and digits make the share of letters 0.44.
    (WORDS + " " + "0123456789" * 15, False),
    (WORDS + " " + "0123456789" * 5, True),
    # Unicode whitespace: no-break space and the ideographic space separate words and are not counted.
    (" ".join(["word"] * 30) + "　" * 200, True),
    (" ".join(["wo"] * 30), True),
    # Combining marks join their letters: Devanagari words with vowel signs.
    (" ".join(["हिंदी"] * 30), True),
    # A script without spaces: 60 Han characters with no space make one word.
    ("中" * 60, True),
    ("中" * 59, False),
    ("ภาษาไทย" * 9, True),
])
def test_the_gate(text, eligible):
    assert page_eligible(text) is eligible


def test_the_counts_of_combining_marks_and_symbols():
    # "हिंदी" is ह ि ं द ी: two letters and three marks, one word.
    assert page_counts("हिंदी") == (1, 5, 5, 0)
    assert page_counts("ab-cd e") == (2, 5, 6, 0)
    assert page_counts("́ab") == (1, 3, 3, 0)


def test_the_sql_patterns_name_the_same_characters():
    assert advanced_ocr.SPACE_PATTERN == r"[\x{9}\x{A}\x{B}\x{C}\x{D}\x{85}\p{Z}]"
    assert advanced_ocr.UNSPACED_PATTERN.startswith(r"[\x{E00}-\x{E7F}\x{E80}-\x{EFF}")
    sql = advanced_ocr.gate_sql("text")
    assert "{gate_word:String}" in sql and "{gate_words:UInt32}" in sql
    assert set(advanced_ocr.gate_parameters()) == {"gate_space", "gate_letter", "gate_word", "gate_unspaced",
                                                   "gate_share", "gate_words", "gate_min_unspaced"}


@pytest.mark.parametrize("language,script,hint,code", [
    ("en", "Latin", "Latin", "en"),
    ("de", "Latin", "Latin", "de"),
    # Tamil is in `languages_supported`, but no Reader loads it.
    ("ta", "Tamil", "Tamil", ""),
    ("fi", "Latin", "Latin", ""),
    ("he", "Hebrew", "Hebrew", ""),
    ("sr", "Latin", "Latin", "rs_latin"),
    ("sr", "Cyrillic", "Cyrillic", "rs_cyrillic"),
    ("zh", "Han", "HanS", "ch_sim"),
    ("zh", "Han", "HanT", "ch_tra"),
    ("tg", "Cyrillic", "Cyrillic", "tjk"),
    ("ru", "Cyrillic", "Cyrillic", "ru"),
    # A code of another script group is not compatible.
    ("ru", "Latin", "Latin", ""),
])
def test_the_easyocr_codes(language, script, hint, code):
    assert easyocr_code(language, script, hint, AVAILABLE) == code


def decision(reason, language="und", languages=(), script="Latin", engine="tesseract"):
    return dict(reason=reason, language=language, languages=[list(item) for item in languages], script=script,
                model=script, passes=[dict(engine=engine, languages="eng")])


def test_the_language_of_the_base_decision():
    assert base_language(decision("winner", "de"))[0] == "de"
    assert base_language(decision("script_model", languages=[("fr", 10, 1), ("de", 9, 1)]))[0] == "fr"
    assert base_language(decision("no_known_language"))[0] == ""
    assert base_language(decision("unresolved_script"))[0] == ""
    image = dict(reason="image_page", detection=dict(has_text=1, language="uk", script="Cyrillic", model="Cyrillic"))
    assert base_language(image) == ("uk", "Cyrillic", "Cyrillic")
    image["detection"]["script"] = "Latin"
    assert base_language(image)[0] == ""


def test_the_pass_of_a_source():
    tesseract = {("tesseract", "eng")}
    assert advanced_pass(decision("winner", "en"), tesseract, AVAILABLE)["status"] == ELIGIBLE
    assert advanced_pass(decision("winner", "en"), tesseract, AVAILABLE)["languages"] == "en"
    assert advanced_pass(decision("no_known_language"), tesseract, AVAILABLE)["status"] == NO_KNOWN_LANGUAGE
    assert advanced_pass(decision("winner", "he", script="Hebrew"), tesseract, AVAILABLE)["status"] == INCOMPATIBLE
    easy_base = decision("script_model", languages=[("ru", 9, 1)], script="Cyrillic", engine="easyocr")
    assert advanced_pass(easy_base, {("easyocr", "ru")}, AVAILABLE)["status"] == NOT_TESSERACT
    assert advanced_pass(decision("winner", "en"), set(), AVAILABLE)["status"] == NOT_TESSERACT


def test_a_section_without_eligible_pages_has_no_coverage():
    record = dict(base_epoch=4, base_content_digest="b1")
    chosen = advanced_pass(decision("winner", "en"), {("tesseract", "eng")}, AVAILABLE)
    section = make_section("p", record, chosen, [1, 2, 3], retained=[2])
    assert section["pages"] == [1, 3] and section["status"] == ELIGIBLE and section["coverage"]
    # Another base content, gate or page set gives another coverage.
    assert make_section("p", dict(record, base_content_digest="b2"), chosen, [1, 2, 3], [2])["coverage"] != section["coverage"]
    assert make_section("p", record, chosen, [1], [])["coverage"] != section["coverage"]
    empty = make_section("p", record, chosen, [2], retained=[2])
    assert empty["pages"] == [] and empty["status"] == NO_ELIGIBLE_PAGE and empty["coverage"] == ""
    unknown = make_section("p", record, advanced_pass(decision("unresolved_script"), {("tesseract", "Latin")},
                                                      AVAILABLE), [1], [])
    assert unknown["pages"] == [] and unknown["coverage"] == ""


def test_the_live_advanced_output_of_a_plan():
    base = dict(plan_digest="p", pages=[dict(page_id=1, status="ready", passes=[dict(engine="tesseract", languages="eng")])])
    assert live_advanced(base) is None
    advanced = dict(base, plan_digest="a", advanced=dict(engine="easyocr", languages="en", pages=[1], coverage="c"))
    assert live_advanced(advanced)["plan_digest"] == "a"
    assert execution_view(advanced)["pages"][0]["passes"][0]["engine"] == "easyocr"
    assert execution_view(base) is base
    kept = dict(base, kept_advanced=dict(live_advanced(advanced)))
    assert live_advanced(kept)["coverage"] == "c"
    assert live_advanced(dict(base, advanced=dict(engine="easyocr", languages="en", pages=[], coverage=""))) is None


def test_an_advanced_run_plans_from_the_applied_base(monkeypatch):
    from types import SimpleNamespace
    from temporalio.exceptions import ApplicationError
    from tasks.automatic_ocr import make_plan, ready_view
    from tasks.P3_parse_files import automatic_ocr, base_publications
    rows = [dict(page_id=page, has_text=1, script="Latin", language="en", detector_version=1, model="Latin", boxes=50)
            for page in (1, 2)]
    view = ready_view({"tesseract": ["eng", "Latin"], "easyocr": AVAILABLE})
    base = dict(make_plan("d", "h", "rev", "original", rows, {"tesseract": ["eng", "Latin"], "easyocr": AVAILABLE}, 1),
                source_parts=[dict(part_index=1, first_page=1, last_page=2)], claim_version=3, owner_op="op0")
    state = dict(applied=base, record=dict(base_plan_digest=base["plan_digest"], base_epoch=3, base_content_digest="b"))
    monkeypatch.setattr(automatic_ocr, "current_applied_plan", lambda client, cd, h: (state["applied"], 9))
    monkeypatch.setattr(automatic_ocr, "published_epoch", lambda client, cd, h, digest: 3)
    monkeypatch.setattr(automatic_ocr, "load_plan", lambda client, cd, h, digest: base)
    monkeypatch.setattr(base_publications, "newest_records", lambda client, cd, hashes: {("h", "original"): state["record"]})
    monkeypatch.setattr(advanced_ocr, "read_base_texts", lambda client, cd, h, kind, pairs: {1: WORDS, 2: "short"})
    params = SimpleNamespace(collection_dataset="d", collectionname="c", op_id="op")
    plan, applied, epoch = automatic_ocr.plan_advanced_file(None, params, "h", "original", [1, 2], view)
    assert applied is base and epoch == 3
    assert plan["advanced"]["pages"] == [1] and plan["advanced"]["languages"] == "en"
    assert plan["advanced"]["previous_plan_digest"] == base["plan_digest"] and plan["advanced_coverage"]
    # The base pages and decision stay, and the run fields of the base claim do not.
    assert plan["pages"] == base["pages"] and plan["document_decision"] == base["document_decision"]
    assert "claim_version" not in plan and "owner_op" not in plan and plan["plan_digest"] != base["plan_digest"]
    # The applied advanced plan with the same coverage: nothing to do.
    state["applied"] = dict(plan, plan_digest=plan["plan_digest"])
    assert automatic_ocr.plan_advanced_file(None, params, "h", "original", [1, 2], view)[0] is None
    # A base text change changes the record content: the coverage is stale.
    state["record"] = dict(state["record"], base_content_digest="b2")
    assert automatic_ocr.plan_advanced_file(None, params, "h", "original", [1, 2], view)[0]["advanced"][
        "base_content_digest"] == "b2"
    # A record of another base plan: the base changed after the selection.
    state["record"] = dict(state["record"], base_plan_digest="other")
    with pytest.raises(ApplicationError) as raised:
        automatic_ocr.plan_advanced_file(None, params, "h", "original", [1, 2], view)
    assert raised.value.type == automatic_ocr.ADVANCED_BASE_CHANGED


def test_a_changed_base_refuses_the_advanced_publication(monkeypatch):
    from types import SimpleNamespace
    from temporalio.exceptions import ApplicationError
    from tasks.P3_parse_files import automatic_ocr, base_publications
    plan = dict(dataset="d", file_hash="h", source_kind="original", plan_digest="adv", claim_version=5,
                advanced=dict(previous_plan_digest="p", previous_epoch=3, base_plan_digest="p", base_content_digest="b"))
    found = dict(receipt=[("p", 3)], record=dict(base_plan_digest="p", base_content_digest="b", base_epoch=3))
    client = SimpleNamespace(query=lambda sql, parameters=None: SimpleNamespace(result_rows=found["receipt"]))
    monkeypatch.setattr(base_publications, "newest_records", lambda client, cd, hashes: {("h", "original"): found["record"]})
    automatic_ocr.require_current_base(client, plan)
    found["receipt"] = [("adv", 5)]
    automatic_ocr.require_current_base(client, plan)
    for receipt, record in (([("p2", 4)], found["record"]),
                            ([("p", 3)], dict(found["record"], base_content_digest="b2"))):
        found.update(receipt=receipt, record=record)
        with pytest.raises(ApplicationError) as raised:
            automatic_ocr.require_current_base(client, plan)
        assert raised.value.type == automatic_ocr.ADVANCED_BASE_CHANGED


def test_a_changed_base_from_the_publication_command_is_superseded():
    """`send_command` receives the error of the command activity as a cause of the workflow failure."""
    from temporalio.client import WorkflowFailureError
    from temporalio.exceptions import ActivityError, ApplicationError, RetryState
    from tasks.P3_parse_files import automatic_ocr
    from tasks.P_admin.automatic_ocr import base_changed

    def wrapped(error):
        activity = ActivityError("Activity task failed", scheduled_event_id=5, started_event_id=6, identity="w",
                                 activity_type="table_generation_command", activity_id="1",
                                 retry_state=RetryState.NON_RETRYABLE_FAILURE)
        activity.__cause__ = error
        failure = WorkflowFailureError(cause=activity)
        failure.__cause__ = activity
        return failure

    changed = automatic_ocr.base_changed("The base publication of the advanced plan changed")
    assert base_changed(changed)
    assert base_changed(wrapped(changed))
    assert not base_changed(wrapped(ApplicationError("other", type="Other", non_retryable=True)))
    assert not base_changed(RuntimeError("other"))


def _selection_source(h, language, stored):
    return dict(hash=h, kind="original", plan_digest=f"p-{h}", base_digest=f"p-{h}", advanced=False, stored=stored,
                decision=dict(reason="winner", language=language, script="Hebr" if language == "he" else "Latn"),
                pairs={("tesseract", "heb" if language == "he" else "eng")}, retained=[], pages=[1])


def test_an_incompatible_language_removes_stored_easyocr_output(monkeypatch):
    """A base that decides a language EasyOCR cannot read removes the kept EasyOCR label of the source."""
    from tasks import automatic_ocr
    from tasks.P_admin import advanced_ocr as selection
    from tasks.P3_parse_files import base_publications
    sources = [_selection_source("a", "he", "coverage-en"), _selection_source("b", "he", "")]
    monkeypatch.setattr(selection, "applied_sources", lambda reader, cd, caps: [dict(s) for s in sources])
    monkeypatch.setattr(selection, "initialize_records", lambda *args: 0)
    monkeypatch.setattr(selection, "gate_pages", lambda *args: {})
    monkeypatch.setattr(automatic_ocr, "capability_view", lambda: {})
    monkeypatch.setattr(automatic_ocr, "installed_models", lambda view: {})
    monkeypatch.setattr(automatic_ocr, "accepted_capability_digests", lambda installed: [])
    record = dict(base_epoch=1, base_content_digest="b")
    monkeypatch.setattr(base_publications, "newest_records", lambda client, cd, hashes: {
        (h, "original"): dict(record, base_plan_digest=f"p-{h}") for h in hashes})
    rows, counts = selection.selection_rows(None, None, "c", "d", {"easyocr": AVAILABLE})
    assert sorted(rows) == [("a", "original", [selection.ADVANCED_EXTRA, "pages:0"], "pending"),
                            ("b", "original", [INCOMPATIBLE, "language:he"], selection.INCOMPATIBLE_STATE)]
    assert counts == {INCOMPATIBLE: 2}


def test_one_build_writes_at_most_the_record_limit(monkeypatch):
    """The records of a large dataset are written over several coordinator passes."""
    from tasks.P_admin import advanced_ocr as selection
    from tasks.P3_parse_files import automatic_ocr, table_generations
    from tasks.P3_parse_files.automatic_ocr import ReuseRefused
    monkeypatch.setattr(selection, "INIT_LIMIT", 120)
    monkeypatch.setattr(selection, "INIT_BATCH", 50)
    verified, commands = [], []

    def verify(client, params, h, plan):
        verified.append(h)
        if h.endswith("7"):
            raise ReuseRefused("not the live output")
        return 1

    monkeypatch.setattr(automatic_ocr, "load_plan", lambda client, cd, h, digest: {"plan_digest": digest})
    monkeypatch.setattr(automatic_ocr, "verify_current_publication", verify)
    monkeypatch.setattr(automatic_ocr, "base_publication_content", lambda client, plan: ("content", []))

    def send(command, **kwargs):
        import json
        entries = json.loads(command.manifest)["entries"]
        commands.append(len(entries))
        return len(entries)

    monkeypatch.setattr(table_generations, "send_command", send)
    records = {}
    sources = [dict(hash=f"h{n:04d}", kind="original", plan_digest=f"p{n}", advanced=False) for n in range(300)]
    assert selection.initialize_records(None, None, "c", "d", sources, records) == 120
    assert commands == [50, 50, 20]
    # Refused plans do not count against the limit, and verification stops at the limit.
    assert len(verified) == 120 + sum(1 for h in verified if h.endswith("7"))
    # The next pass continues with the sources that have no record yet.
    first = list(verified)
    records.update({(h, "original"): dict(base_plan_digest=f"p{int(h[1:])}") for h in first if not h.endswith("7")})
    commands.clear()
    assert selection.initialize_records(None, None, "c", "d", sources, records) == 120
    assert commands == [50, 50, 20]
    assert max(verified[len(first):]) > max(first)


def test_record_commands_hold_no_page_digests_and_a_bounded_count_of_pages(monkeypatch):
    """A record command names identities and content digests, and its plans have at most `INIT_PAGES` pages."""
    import json
    from tasks.P_admin import advanced_ocr as selection
    from tasks.P3_parse_files import automatic_ocr, table_generations
    pages = {"h0": 4124, "h1": 10, "h2": 15000, "h3": 5000, "h4": 20}
    monkeypatch.setattr(automatic_ocr, "load_plan", lambda client, cd, h, digest: {"plan_digest": digest, "h": h})
    monkeypatch.setattr(automatic_ocr, "verify_current_publication", lambda *args: 1)
    monkeypatch.setattr(automatic_ocr, "base_publication_content", lambda client, plan: (
        "content", [["pdfocr_tesseract_eng", page, "0123456789abcdef"] for page in range(pages[plan["h"]])]))
    commands = []

    def send(command, **kwargs):
        commands.append(json.loads(command.manifest)["entries"])
        return len(commands[-1])

    monkeypatch.setattr(table_generations, "send_command", send)
    sources = [dict(hash=h, kind="original", plan_digest=f"p{h}", advanced=False) for h in pages]
    assert selection.initialize_records(None, None, "c", "d", sources, {}) == 5
    assert [[entry["hash"] for entry in entries] for entries in commands] == [["h0", "h1", "h2"], ["h3", "h4"]]
    assert all(set(entry) == {"hash", "source_kind", "plan_digest", "epoch", "content"}
               for entries in commands for entry in entries)
    assert all(sum(pages[entry["hash"]] for entry in entries) <= selection.INIT_PAGES for entries in commands)


@pytest.mark.parametrize("stored", ["content", "other"])
def test_the_record_command_reads_the_page_digests_from_stored_output(monkeypatch, stored):
    import json
    from tasks.P3_parse_files import automatic_ocr, base_publications
    from tasks.P3_parse_files.table_generations import GenerationCommand
    monkeypatch.setattr(automatic_ocr, "current_applied_plan_digest", lambda client, cd, h: f"p{h}")
    monkeypatch.setattr(automatic_ocr, "published_epoch", lambda client, cd, h, digest: 3)
    monkeypatch.setattr(automatic_ocr, "load_plan", lambda client, cd, h, digest: dict(
        dataset=cd, file_hash=h, source_kind="original", plan_digest=digest))
    monkeypatch.setattr(automatic_ocr, "base_publication_content", lambda client, plan: (stored, [["l", 1, "d"]]))
    monkeypatch.setattr(base_publications, "newest_records", lambda client, cd, hashes: {})
    writes = []
    monkeypatch.setattr(base_publications, "write_record", lambda client, cd, h, kind, digest, epoch, content, pages:
                        writes.append((h, digest, epoch, content, pages)) or 1)
    entries = [dict(hash="a", source_kind="original", plan_digest="pa", epoch=3, content="content"),
               # An entry of an earlier activity holds its page digests.
               dict(hash="b", source_kind="original", plan_digest="pb", epoch=3, content="old", page_digests=[["x", 2, "e"]])]
    command = GenerationCommand("c", "base-publications-d", "record_base_publications",
                                manifest=json.dumps(dict(dataset="d", entries=entries)).encode())
    expected = [("b", "pb", 3, "old", [["x", 2, "e"]])]
    if stored == "content":
        expected.insert(0, ("a", "pa", 3, "content", [["l", 1, "d"]]))
    assert base_publications.record_base_publications(None, command) == len(expected)
    assert writes == expected
