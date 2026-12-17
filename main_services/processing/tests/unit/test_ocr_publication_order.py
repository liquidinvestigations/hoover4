"""The coverage check, the artifact rule and an interrupted publication of one automatic OCR plan.

The publication tests run `_publish_serialized` against an in-memory store (`Store`). A test
stops the publication at one write, runs it again, and checks one verified publication without
surplus parts.
"""

from types import SimpleNamespace

import pytest

from tasks import ocr_recovery as recovery
from tasks.P3_parse_files import automatic_ocr as automatic
from tasks.P3_parse_files import ocr_reconciliation as reconciliation

PARTS = [dict(part_index=1, first_page=1, last_page=2, s3_path="s3://b/one", size_bytes=1),
         dict(part_index=2, first_page=3, last_page=3, s3_path="s3://b/two", size_bytes=1)]


def plan_of(pages, kind="original"):
    return dict(dataset="d", file_hash="h", plan_digest="p", claim_version=1, source_kind=kind, source_parts=PARTS,
                pages=pages)


def output(pages, part, key, adopted=False, assembled=False):
    value = dict(engine="tesseract", languages="eng", part=PARTS[part - 1], pages=pages, blob_key=key, size_bytes=10)
    if adopted:
        value["adopted"] = [dict(page=page) for page, _ in pages]
    if assembled:
        value["assembled"] = True
    return value


ENG = [dict(engine="tesseract", languages="eng")]


# ---- coverage ------------------------------------------------------------------------------


def test_coverage_accepts_one_result_for_each_required_page():
    plan = plan_of([dict(page_id=1, passes=ENG), dict(page_id=2, passes=[], adopted=ENG), dict(page_id=3, passes=ENG)])
    outputs = {"a": output([(1, "x")], 1, "k1"), "b": output([(2, "y")], 1, "k1a", adopted=True, assembled=True),
               "c": output([(3, "z")], 2, "k2")}
    automatic.verify_coverage(plan, outputs)


@pytest.mark.parametrize("outputs,named", [
    ({"a": output([(1, "x")], 1, "k1"), "c": output([], 2, "k2")}, "missing pages [3]"),
    ({"a": output([(1, "x"), (2, "y")], 1, "k1"), "c": output([(3, "z")], 2, "k2")}, "extra pages [2]"),
    ({"a": output([(1, "x")], 1, "k1"), "b": output([(1, "x")], 1, "k3"), "c": output([(3, "z")], 2, "k2")},
     "duplicate pages [1]"),
    ({"a": output([(1, "x"), (3, "z")], 1, "k1")}, "searchable parts [1], expected [1, 2]"),
])
def test_coverage_names_missing_extra_and_duplicate_pages(outputs, named):
    plan = plan_of([dict(page_id=1, passes=ENG), dict(page_id=3, passes=ENG)])
    with pytest.raises(RuntimeError, match=named.replace("[", r"\[").replace("]", r"\]")):
        automatic.verify_coverage(plan, outputs)


# ---- the artifact of a part ----------------------------------------------------------------


@pytest.mark.parametrize("order", [("a", "b"), ("b", "a")])
def test_both_output_orders_give_the_assembled_artifact(order, monkeypatch):
    from tasks.P_admin import ocr_assessment
    recognized = output([(3, "new")], 1, "recognized")
    assembled = output([(1, "old")], 1, "assembled", adopted=True, assembled=True)
    values = dict(a=recognized, b=assembled)
    batch = ocr_assessment.Batch.__new__(ocr_assessment.Batch)
    batch.ocr_parts, batch.bucket, batch.cd, batch.marks = {}, "b", "d", {}
    artifacts = batch._output_artifacts("h", "original", [values[name] for name in order])
    assert [(item.key, item.first_page, item.last_page) for item in artifacts] == [("assembled", 1, 2)]


def test_a_stored_part_with_another_ocr_page_set_is_built_again():
    artifact = recovery.Artifact("b", "derived/x.pdf", 1, 2, 10, recovery.ARTIFACT_PRESENT, 2)
    candidate = recovery.make_candidate(form=recovery.FORM_PDF_PARTS, record="pdf_ocr_parts|1|live", engine="tesseract",
        languages="eng", source_kind="original", artifacts=(artifact,),
        pages=[recovery.PageText.of(1, "one page"), recovery.PageText.of(2, "a page that is no longer eligible")])
    entry = dict(candidate_id=candidate.candidate_id, work=[])
    job = dict(merge="", part=PARTS[0], entries={1: entry, 2: entry})
    candidates = {candidate.candidate_id: candidate}
    assert reconciliation._reusable_artifact(job, [1, 2], candidates) == artifact
    assert reconciliation._reusable_artifact(job, [1], candidates) is None


def test_an_adopted_pass_leaves_the_other_required_passes():
    plan = dict(pages=[dict(page_id=1, status="ready", passes=[dict(engine="tesseract", languages="eng", pass_id="t"),
                                                                dict(engine="easyocr", languages="en", pass_id="e")])],
                capabilities={}, capability_digest="")
    candidate = recovery.make_candidate(form=recovery.FORM_PDF_PARTS, record="pdf_ocr_parts|1|live", engine="tesseract",
                                        languages="eng", source_kind="original")
    accepted = recovery.Accepted(candidate.candidate_id, recovery.FORM_PDF_PARTS, "tesseract", "eng", "eng",
                                 "pdfocr_tesseract_eng", "required_pass")
    decision = recovery.FileDecision("d", "h", "original", "r", 2, recovery.NEW_OCR, "no_compatible_history", pages=[
        recovery.PageDecision(1, recovery.NEW_OCR, "no_compatible_history", "current_text", accepted=[accepted])])
    evidence = recovery.FileEvidence("d", "h", "original", "r", (1,), (), (candidate,))
    sealed = reconciliation.apply_decision(plan, decision, evidence)
    assert [(item["engine"], item["languages"]) for item in sealed["pages"][0]["passes"]] == [("easyocr", "en")]
    assert [item["engine"] for item in sealed["pages"][0]["adopted"]] == ["tesseract"]


# ---- an interrupted publication ------------------------------------------------------------


class Stop(Exception):
    """The simulated end of the worker at one write."""


class Store:
    """The rows that `_publish_serialized` writes and reads, with `FINAL` semantics.

    `stop_at` names a write. The first time the publication reaches it, the write happens
    and `Stop` is raised.
    """

    def __init__(self, stop_at=""):
        self.stop_at, self.stopped = stop_at, False
        self.state = "planned"
        self.receipts = 0
        self.resolved = 0
        # An earlier publication: a `Latin` pass and a surplus part of the `eng` pass.
        self.text = {"pdfocr_tesseract_Latin": [(1, "old")], "pdfocr_tesseract_eng": [(1, "older")]}
        self.parts = {("tesseract", "Latin", 1, 1): dict(first_page=1, last_page=3, blob_key="old", size_bytes=5,
                                                         page_numbers=[1], text_layer=2, is_deleted=0),
                      ("tesseract", "eng", 1, 3): dict(first_page=4, last_page=4, blob_key="old-eng", size_bytes=5,
                                                       page_numbers=[4], text_layer=2, is_deleted=0),
                      ("tesseract", "eng", 0, 1): dict(first_page=1, last_page=3, blob_key="old-eng0", size_bytes=5,
                                                       page_numbers=[1], text_layer=1, is_deleted=0)}
        self.results = {("tesseract", "Latin"): dict(source_kind="original", blob_key="old", page_count=3, size_bytes=5,
                                                     part_count=1, text_complete=1, is_deleted=0)}

    def reach(self, name):
        if self.stop_at == name and not self.stopped:
            self.stopped = True
            raise Stop(name)

    # -- the client ----------------------------------------------------------------------

    def query(self, sql, parameters=None):
        p = parameters or {}
        if "FROM automatic_ocr_plans" in sql:
            rows = [(self.state, 1)]
        elif "FROM pdf_ocr_parts" in sql and "first_page" in sql:
            rows = [(seg, index, row["first_page"], row["last_page"], row["blob_key"], row["size_bytes"],
                     row["page_numbers"], row["text_layer"], row.get("waived_pages", []))
                    for (engine, languages, seg, index), row in self.parts.items()
                    if (engine, languages) == (p["e"], p["l"]) and not row["is_deleted"]]
        elif "FROM pdf_ocr_parts" in sql:
            rows = [(seg, index) for (engine, languages, seg, index), row in self.parts.items()
                    if (engine, languages) == (p["e"], p["l"]) and not row["is_deleted"]]
        elif "FROM pdf_ocr_results" in sql and "part_count" in sql:
            row = self.results.get((p["e"], p["l"]))
            rows = [] if row is None or row["is_deleted"] else [tuple(row[key] for key in (
                "source_kind", "blob_key", "page_count", "size_bytes", "part_count", "text_complete"))]
        elif "FROM pdf_ocr_results" in sql:
            rows = [pair for pair, row in self.results.items() if not row["is_deleted"]]
        elif "FROM processing_output_receipts" in sql:
            # No earlier publication names an EasyOCR output of Advanced OCR.
            rows = []
        else:
            raise AssertionError(sql)
        return SimpleNamespace(result_rows=rows)

    def command(self, sql, parameters=None):
        p = parameters or {}
        if sql.startswith("DELETE"):
            if "NOT IN" in sql:
                self.text = {key: value for key, value in self.text.items() if key in p["keep"]}
            return
        if "INSERT INTO pdf_ocr_results" in sql:
            self.results[(p["e"], p["l"])]["is_deleted"] = 1
            return
        for (engine, languages, seg, index), row in self.parts.items():
            if (engine, languages) == (p["e"], p["l"]) and ("surplus" not in p or (seg, index) in p["surplus"]):
                row["is_deleted"] = 1
        self.reach("retire")

    # -- the writers ---------------------------------------------------------------------

    def insert_text(self, _collection, _cd, _h, sources, languages=None):
        self.text.update({key: list(value) for key, value in sources.items()})
        self.reach("text")

    def store_part(self, _client, params, file, languages, *, key, size, pages, borrowed=False, waived=None):
        self.parts[(params.engine, languages, 1, file.part_index)] = dict(
            first_page=file.first_page, last_page=file.last_page, blob_key=key, size_bytes=size,
            page_numbers=[page for page, _ in pages], text_layer=2, is_deleted=0, waived_pages=list(waived or []))
        self.reach("part")

    def resolve(self, _client, _cd, _h, **_kwargs):
        # Marks resolve only after the live parts are verified.
        self.resolved += 1
        return {}

    def write_row(self, _client, table, row):
        assert table == "pdf_ocr_results"
        self.results[(row["engine"], row["languages"])] = dict(
            {key: row[key] for key in ("source_kind", "blob_key", "page_count", "size_bytes", "part_count",
                                       "text_complete")}, is_deleted=0)

    def receipt(self, _client, _plan):
        self.receipts += 1
        self.reach("receipt")

    def write_plan(self, _client, _plan, state, reason="", presence=0):
        self.state = state

    def verify_text(self, _client, _params, _h, sources):
        if any(self.text.get(source) != pages for source, pages in sources.items()):
            raise RuntimeError("Automatic OCR has incomplete durable replacement text")


@pytest.fixture
def store(monkeypatch, request):
    from tasks.P3_parse_files import insert_batch, parse_common, pdf_parts
    value = Store(request.param)
    monkeypatch.setattr(automatic, "require_current_claim", lambda client, plan: 0)
    monkeypatch.setattr(automatic, "publication_rows", lambda client, cd, h, kind, sources: sources)
    monkeypatch.setattr(automatic, "record_published_claim", value.receipt)
    monkeypatch.setattr(automatic, "write_plan", value.write_plan)
    monkeypatch.setattr(automatic, "supersede_prior_plans", lambda client, plan: None)
    monkeypatch.setattr(automatic, "verify_text_publication", value.verify_text)
    monkeypatch.setattr(parse_common, "insert_text_sources", value.insert_text)
    monkeypatch.setattr(pdf_parts, "store_part", value.store_part)
    monkeypatch.setattr(pdf_parts, "write_row", value.write_row)
    monkeypatch.setattr(insert_batch, "current_batch", lambda: None)
    monkeypatch.setattr("tasks.ocr_repair_marks.resolve_marks", value.resolve)
    monkeypatch.setattr("database.s3.collection_bucket", lambda name: "bucket")
    monkeypatch.setattr("tasks.P_admin.ocr_languages.EXTRACTED_BY_TABLES", ("text_content",))
    return value


def publish(store):
    plan = plan_of([dict(page_id=page, passes=ENG) for page in (1, 2, 3)])
    outputs = {"a": output([(1, "one"), (2, "two")], 1, "new-1"), "c": output([(3, "three")], 2, "new-2")}
    from tasks.P3_parse_files.batch_runner import BatchFile, StageBatchParams
    params = StageBatchParams("c", "d", "", op_id="op")
    file = BatchFile("h", "", source_kind="original")
    automatic._publish_serialized(store, params, file, plan, outputs, {})
    return params, outputs


@pytest.mark.parametrize("store", ["text", "part", "receipt", "retire"], indirect=True)
def test_an_interrupted_publication_ends_in_one_verified_publication(store):
    with pytest.raises(Stop):
        publish(store)
    params, outputs = publish(store)
    assert store.state == "published" and store.receipts >= 1
    assert sorted(store.text) == ["pdfocr_tesseract_eng"]
    live = sorted(key for key, row in store.parts.items() if not row["is_deleted"])
    assert live == [("tesseract", "eng", 1, 1), ("tesseract", "eng", 1, 2)]
    assert [pair for pair, row in store.results.items() if not row["is_deleted"]] == [("tesseract", "eng")]
    groups = {("tesseract", "eng"): list(outputs.values())}
    automatic.verify_live_publication(store, params, "h", "original", groups)
    assert store.resolved >= 1


@pytest.mark.parametrize("store", [""], indirect=True)
def test_a_retry_with_current_text_writes_the_part_rows_again(store):
    """A published plan whose part row differs from the plan, as after a repair, gets its part rows again."""
    publish(store)
    store.parts[("tesseract", "eng", 1, 2)].update(blob_key="stale", text_layer=1)
    resolved = store.resolved
    params, outputs = publish(store)
    assert store.parts[("tesseract", "eng", 1, 2)]["blob_key"] == "new-2"
    assert store.resolved == resolved + 1
    automatic.verify_live_publication(store, params, "h", "original", {("tesseract", "eng"): list(outputs.values())})


def test_waived_pages_need_retained_text():
    retained = [dict(engine="tesseract", languages="eng", retained=dict(engine="tesseract", languages="deu"))]
    plan = plan_of([dict(page_id=1, passes=ENG), dict(page_id=2, passes=[], retained=retained),
                    dict(page_id=3, passes=ENG)])
    waived = dict(output([(2, "retained")], 1, "k1a", adopted=True, assembled=True), waived=[2])
    outputs = {"a": output([(1, "x")], 1, "k1"), "b": waived, "c": output([(3, "z")], 2, "k2")}
    automatic.verify_coverage(plan, outputs)
    assert automatic.part_waivers("original", list(outputs.values())) == {1: [2]}
    with pytest.raises(RuntimeError, match=r"waived pages \[1\] hold no retained text"):
        automatic.verify_coverage(plan, dict(outputs, a=dict(outputs["a"], waived=[1])))


# ---- Advanced OCR beside the base publication ----------------------------------------------


def easy(pages, part, key):
    return dict(output(pages, part, key), engine="easyocr", languages="en")


def advanced_plan(pages, digest="adv", claim=2):
    plan = plan_of([dict(page_id=page, status="ready", passes=ENG) for page in (1, 2, 3)])
    plan.update(plan_digest=digest, claim_version=claim, advanced=dict(
        engine="easyocr", languages="en", pages=pages, base_plan_digest="p", base_epoch=1, base_content_digest="b",
        previous_plan_digest="p", previous_epoch=1, coverage="c-" + digest if pages else ""))
    return plan


def publish_plan(store, plan, outputs):
    from tasks.P3_parse_files.batch_runner import BatchFile, StageBatchParams
    store.state = "planned"
    params = StageBatchParams("c", "d", "", op_id="op")
    automatic._publish_serialized(store, params, BatchFile("h", "", source_kind="original"), plan, outputs, {})
    return params


def live_parts(store):
    return sorted(key for key, row in store.parts.items() if not row["is_deleted"])


@pytest.mark.parametrize("store", [""], indirect=True)
def test_an_advanced_publication_writes_only_its_easyocr_source(store, monkeypatch):
    monkeypatch.setattr(automatic, "require_current_base", lambda client, plan: None)
    monkeypatch.setattr(automatic, "plan_presence", lambda *args: 1)
    previous = {}
    monkeypatch.setattr(automatic, "previous_publication", lambda client, plan: previous.get("plan"))
    publish(store)
    base_text = list(store.text["pdfocr_tesseract_eng"])
    inserted = []
    original = store.insert_text
    store.insert_text = lambda *args, **kwargs: inserted.append(sorted(args[3])) or original(*args, **kwargs)
    monkeypatch.setattr("tasks.P3_parse_files.parse_common.insert_text_sources", store.insert_text)
    plan = advanced_plan([1, 3])
    outputs = {"e1": easy([(1, "one easy")], 1, "easy-1"), "e2": easy([(3, "three easy")], 2, "easy-2")}
    publish_plan(store, plan, outputs)
    # Only the EasyOCR source is written. The Tesseract text, parts and result row stay.
    assert inserted == [["pdfocr_easyocr_en"]]
    assert store.text["pdfocr_tesseract_eng"] == base_text
    assert sorted(store.text) == ["pdfocr_easyocr_en", "pdfocr_tesseract_eng"]
    assert live_parts(store) == [("easyocr", "en", 1, 1), ("easyocr", "en", 1, 2),
                                 ("tesseract", "eng", 1, 1), ("tesseract", "eng", 1, 2)]
    assert sorted(pair for pair, row in store.results.items() if not row["is_deleted"]) == [
        ("easyocr", "en"), ("tesseract", "eng")]
    # The publication resolves no repair mark of the base.
    resolved = store.resolved
    previous["plan"] = dict(plan, plan_digest="adv")
    # A later base publication keeps the EasyOCR output and records it in the plan.
    base = plan_of([dict(page_id=page, passes=ENG) for page in (1, 2, 3)])
    base.update(plan_digest="p2", claim_version=3)
    publish_plan(store, base, {"a": output([(1, "one"), (2, "two")], 1, "new-1"),
                               "c": output([(3, "three")], 2, "new-2")})
    assert store.resolved == resolved + 1
    assert sorted(store.text) == ["pdfocr_easyocr_en", "pdfocr_tesseract_eng"]
    assert ("easyocr", "en", 1, 1) in live_parts(store)
    assert base["kept_advanced"]["coverage"] == "c-adv" and base["kept_advanced"]["plan_digest"] == "adv"
    # A second base publication keeps it through the stored `kept_advanced`, without the earlier plan.
    previous["plan"] = None
    second = dict(base, plan_digest="p3", claim_version=4)
    publish_plan(store, second, {"a": output([(1, "one"), (2, "two")], 1, "new-1"),
                                 "c": output([(3, "three")], 2, "new-2")})
    assert sorted(store.text) == ["pdfocr_easyocr_en", "pdfocr_tesseract_eng"]


@pytest.mark.parametrize("store", [""], indirect=True)
def test_an_advanced_plan_without_pages_removes_the_easyocr_output(store, monkeypatch):
    monkeypatch.setattr(automatic, "require_current_base", lambda client, plan: None)
    monkeypatch.setattr(automatic, "plan_presence", lambda *args: 1)
    monkeypatch.setattr(automatic, "previous_publication", lambda client, plan: None)
    publish(store)
    publish_plan(store, advanced_plan([1]), {"e1": easy([(1, "one easy")], 1, "easy-1")})
    assert "pdfocr_easyocr_en" in store.text
    publish_plan(store, advanced_plan([], digest="adv2", claim=3), {})
    assert sorted(store.text) == ["pdfocr_tesseract_eng"]
    assert live_parts(store) == [("tesseract", "eng", 1, 1), ("tesseract", "eng", 1, 2)]


@pytest.mark.parametrize("store", [""], indirect=True)
def test_a_base_with_an_easyocr_pass_keeps_no_advanced_output(store, monkeypatch):
    """A source has at most one label for each engine, so an EasyOCR base drops the kept output."""
    previous = advanced_plan([1])
    monkeypatch.setattr(automatic, "previous_publication", lambda client, plan: previous)
    plan = plan_of([dict(page_id=1, passes=[dict(engine="easyocr", languages="ru")])])
    keep = automatic.kept_output(store, plan)
    assert keep == (set(), set()) and "kept_advanced" not in plan
    plan = plan_of([dict(page_id=1, passes=ENG)])
    assert automatic.kept_output(store, plan) == ({"pdfocr_easyocr_en"}, {("easyocr", "en")})


def test_the_execution_view_of_an_advanced_plan_has_only_its_easyocr_pass():
    plan = advanced_plan([1, 3])
    plan["pages"][1]["adopted"] = [dict(engine="tesseract", languages="eng")]
    outputs = {"e1": easy([(1, "one easy")], 1, "easy-1"), "e2": easy([(3, "three easy")], 2, "easy-2")}
    automatic.verify_coverage(plan, outputs)
    assert automatic.plan_sources(plan) == {"pdfocr_easyocr_en"}
    assert [job[1:3] + (job[4],) for job in automatic.expected_outputs(plan, PARTS)] == [
        ("easyocr", "en", [1]), ("easyocr", "en", [3])]
    with pytest.raises(RuntimeError, match="missing pages \\[3\\]"):
        automatic.verify_coverage(plan, {"e1": outputs["e1"]})
    with pytest.raises(RuntimeError, match="extra pages \\[2\\]"):
        automatic.verify_coverage(plan, dict(outputs, e3=easy([(2, "two")], 1, "easy-1")))
