"""Verify automatic page routing independently of manual settings and service transport."""

import pytest
from tasks.automatic_ocr import choose_pass, make_plan
from tasks.P3_parse_files.automatic_ocr import expected_outputs
from tasks.P3_parse_files import ocr_detection


def test_installed_tesseract_precedes_easyocr():
    assert choose_pass(dict(has_text=True, script="Latin", language="ro"),
                       dict(tesseract=["ron", "Latin"], easyocr=["ro"]))["passes"] == [dict(engine="tesseract", languages="ron")]


def test_unknown_language_uses_installed_script_model():
    result = choose_pass(dict(has_text=True, script="Latin", language="und"), dict(tesseract=["Latin"], easyocr=["en"]))
    assert result["reason"] == "unknown_language_script_coverage"
    assert result["passes"] == [dict(engine="tesseract", languages="Latin")]


def test_easyocr_uses_supported_models_when_tesseract_script_is_absent():
    result = choose_pass(dict(has_text=True, script="Arabic", language="fa"), dict(tesseract=["eng"], easyocr=["ar", "fa"]))
    assert result["passes"] == [dict(engine="easyocr", languages="fa")]


def test_unknown_easyocr_language_uses_a_compatible_script_group():
    result = choose_pass(dict(has_text=True, script="Arabic", language="und"), dict(tesseract=[], easyocr=["ar", "fa", "en"]))
    assert result["passes"] == [dict(engine="easyocr", languages="ar+fa")]


@pytest.mark.parametrize("found,status", [({"has_text": False}, "no_text"),
    ({"has_text": True, "script": ""}, "unsupported"), ({"has_text": True, "script": "Syriac"}, "unsupported")])
def test_negative_unknown_and_unsupported_states_are_distinct(found, status):
    assert choose_pass(found, dict(tesseract=[], easyocr=[]))["status"] == status


def test_plan_identity_is_stable_and_changes_with_capabilities():
    rows = [dict(page_id=101, has_text=True, script="Latin", language="en", detector_version=3, boxes=12)]
    first = make_plan("c_ds", "h", "revision", "original", rows, dict(tesseract=["eng"]), 1)
    assert first == make_plan("c_ds", "h", "revision", "original", rows, dict(tesseract=["eng"]), 1)
    assert first["plan_digest"] != make_plan("c_ds", "h", "revision", "original", rows, dict(tesseract=["eng", "Latin"]), 1)["plan_digest"]
    jobs = expected_outputs(first, [dict(part_index=1, first_page=1, last_page=100), dict(part_index=2, first_page=101, last_page=150)])
    assert [job[4] for job in jobs] == [[], [101]]


def test_detection_inspects_pages_after_one_hundred(monkeypatch):
    called = []
    monkeypatch.setattr(ocr_detection, "render_page", lambda path, page: called.append(page) or b"image")
    monkeypatch.setattr(ocr_detection, "detect_text", lambda image: {"has_text": False})
    rows = ocr_detection.pdf_rows("c_ds", "h", "original", "source", list(range(1, 152)))
    assert called == list(range(1, 152))
    assert len(rows) == 151


def test_an_unreadable_detector_answer_is_retryable(monkeypatch):
    from types import SimpleNamespace
    from tasks import ocr_client

    monkeypatch.setattr(ocr_client, "_endpoints_for", lambda _engine: [("tesseract", "http://ocr/ocr")])
    monkeypatch.setattr(ocr_client, "post_json", lambda *_a, **_k: SimpleNamespace(data=["not", "a", "dict"]))
    with pytest.raises(RuntimeError, match="unreadable answer"):
        ocr_client.detect_text(b"image")


def test_recognized_short_tsv_keeps_its_delimiter_after_download(tmp_path):
    from tasks.P3_parse_files.table_readers import read_cells
    path = tmp_path / "contenthash"
    path.write_text("Tsvupgradeunique\tOrchid\nGamma\tMaple\nDelta\tCedar\n")
    cells = list(read_cells(str(path), "csv", delimiter="\t"))
    assert len(cells) == 6
    assert {cell.column_id for _, _, cell in cells} == {1, 2}


def test_unavailable_easyocr_does_not_block_installed_tesseract():
    selected = choose_pass(dict(has_text=True, script="Latin", language="en"),
                           dict(tesseract=["eng"], easyocr=[], easyocr_unavailable=True))
    assert selected["passes"] == [dict(engine="tesseract", languages="eng")]


def test_required_unavailable_fallback_stays_retryable():
    selected = choose_pass(dict(has_text=True, script="Arabic", language="ar"),
                           dict(tesseract=["eng"], easyocr=[], easyocr_unavailable=True))
    assert (selected["status"], selected["reason"]) == ("failed", "easyocr_capabilities_unavailable")


def test_traditional_han_keeps_the_detected_model():
    selected = choose_pass(dict(has_text=True, script="Han", model="HanT", language="zh"),
                           dict(tesseract=["chi_sim", "chi_tra", "HanT"]))
    assert selected["passes"] == [dict(engine="tesseract", languages="chi_tra")]


def test_successful_negative_presence_requires_a_stored_plan():
    from tasks.P6_index_data.activities import document_ocr_presence
    class Client:
        def query(self, sql, parameters):
            assert "state IN ('published', 'applied')" in sql
            from types import SimpleNamespace
            return SimpleNamespace(result_rows=[("absent", 0), ("present", 1)])
    assert document_ocr_presence(Client(), "dataset", ["absent", "present", "unknown"]) == {"absent": 1, "present": 2}


def test_unknown_traditional_han_does_not_use_simplified_coverage():
    selected = choose_pass(dict(has_text=True, script="Han", model="HanT", language="und"),
                           dict(tesseract=["HanS"], easyocr=["ch_tra"]))
    assert selected["passes"] == [dict(engine="easyocr", languages="ch_tra")]


def test_detected_language_cannot_select_an_incompatible_script_model():
    selected = choose_pass(dict(has_text=True, script="Latin", language="ar"),
                           dict(tesseract=["ara", "Latin"]))
    assert selected["passes"] == [dict(engine="tesseract", languages="Latin")]


def test_automatic_errors_have_retry_stages_and_recovery_evidence():
    from tasks.stage_versions import canonical_stage
    from tasks.P_admin.rerun_selection import recovery_activity
    from tasks.task_timing import _outcome_name
    assert canonical_stage("automatic_ocr") == "ocr_plan"
    assert canonical_stage("detect_ocr_text") == "ocr_detection"
    assert recovery_activity("automatic_ocr") == "automatic_ocr"
    assert _outcome_name("automatic_ocr", "") == "automatic_ocr"


def test_script_fallback_covers_supported_cyrillic_languages_outside_the_legacy_list():
    selected = choose_pass(dict(has_text=True, script="Cyrillic", language="und"),
                           dict(tesseract=[], easyocr=["abq", "tjk"]))
    assert selected["passes"] == [dict(engine="easyocr", languages="abq+tjk")]


def test_searchable_pdf_availability_changes_the_publication_target(monkeypatch):
    from tasks import ocr_pdf_client
    from tasks.automatic_ocr import capability_digest
    monkeypatch.setattr(ocr_pdf_client, "service_configured", lambda: False)
    before = capability_digest({"tesseract": ["eng"]})
    monkeypatch.setattr(ocr_pdf_client, "service_configured", lambda: True)
    assert before != capability_digest({"tesseract": ["eng"]})


def test_rejected_image_input_is_skipped_with_an_empty_page(monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    import requests
    from database import clickhouse
    from tasks import ocr_client, ocr_targets
    from tasks.P3_parse_files import automatic_ocr
    monkeypatch.setattr(clickhouse, "get_collection_client", lambda name: nullcontext(None))
    monkeypatch.setattr(ocr_detection, "read_image", lambda *args: b"unreadable")
    error = requests.HTTPError(response=SimpleNamespace(status_code=422))
    monkeypatch.setattr(ocr_client, "run_ocr", lambda *args: (_ for _ in ()).throw(error))
    skips = []
    monkeypatch.setattr(ocr_targets, "record_ocr_skips", lambda *args: skips.append(args[1:]))
    output = automatic_ocr.image_output(
        SimpleNamespace(collectionname="collection", collection_dataset="dataset", op_id="op"),
        SimpleNamespace(item_hash="image", file_path="unused"), "tesseract", "eng", {})
    assert skips == [("dataset", "image", "image", "tesseract", ["eng"], "ocr_skipped_undecodable", "op")]
    assert output["pages"] == [(1, "")]
    assert "blob_key" not in output


def test_an_unresolved_page_takes_the_pass_of_its_document():
    from tasks.automatic_ocr import make_plan
    rows = [dict(page_id=1, has_text=1, script="Hebrew", model="Hebrew", language="he", detector_version=4, boxes=30),
            dict(page_id=2, has_text=1, script="", model="", language="und", detector_version=4, boxes=5),
            dict(page_id=3, has_text=0, script="", model="", language="und", detector_version=4, boxes=0)]
    plan = make_plan("d", "h", "r", "original", rows, dict(tesseract=["Hebrew", "heb", "Latin"], easyocr=[]), 1)
    assert [(page["status"], page["reason"]) for page in plan["pages"]] == [
        ("ready", "detected_language"), ("ready", "detected_language"), ("no_text", "detected_no_text")]
    assert [page["passes"][0]["languages"] for page in plan["pages"][:2]] == ["heb", "heb"]
    assert plan["document_decision"]["reason"] == "winner"


def test_an_unresolved_document_uses_the_latin_script_model():
    from tasks.automatic_ocr import make_plan
    rows = [dict(page_id=1, has_text=1, script="", model="", language="und", detector_version=4, boxes=3)]
    plan = make_plan("d", "h", "r", "image", rows, dict(tesseract=["Latin"], easyocr=[]), 1)
    assert plan["pages"][0]["status"] == "ready"
    assert plan["pages"][0]["reason"] == "unresolved_unknown_language_script_coverage"
    assert plan["pages"][0]["passes"][0]["languages"] == "Latin"


def test_publication_check_compares_one_row_for_each_pdf_part(monkeypatch):
    from types import SimpleNamespace
    from tasks.P3_parse_files import automatic_ocr, pdf_parts
    from tasks.P3_parse_files.parse_common import stored_page_bodies
    monkeypatch.setattr(pdf_parts, "source_parts", lambda *_: [dict(first_page=1, last_page=2), dict(first_page=3, last_page=3)])
    pages = [(1, "alpha"), (2, "beta"), (3, "gamma")]
    rows = automatic_ocr.publication_rows(None, "d", "h", "original", {"pdfocr_x": pages})
    assert rows == {"pdfocr_x": [(1, "alpha\fbeta"), (3, "gamma")]}
    assert automatic_ocr.publication_rows(None, "d", "h", "image", {"ocr_x": pages}) == {"ocr_x": pages}

    class Client:
        def query(self, sql, parameters):
            return SimpleNamespace(result_rows=stored_page_bodies(rows["pdfocr_x"]))

    params = SimpleNamespace(collection_dataset="d")
    automatic_ocr.verify_text_publication(Client(), params, "h", rows)
    with pytest.raises(RuntimeError, match="incomplete durable replacement"):
        automatic_ocr.verify_text_publication(Client(), params, "h", {"pdfocr_x": pages})


# ---- the document decision -----------------------------------------------------------------

LATIN = dict(tesseract=["eng", "deu", "fra", "spa", "pol", "srp_latn", "srp", "chi_sim", "chi_tra", "Latin",
                        "Cyrillic", "HanS", "HanT"], easyocr=[])


def pages(*specs):
    """Detection rows from `(language, boxes)` or `(language, boxes, script, model)` in page order."""
    rows = []
    for page_id, spec in enumerate(specs, 1):
        language, boxes, script, model = (spec + ("Latin", "Latin"))[:4] if len(spec) == 2 else spec
        rows.append(dict(page_id=page_id, has_text=int(boxes is not None and language != "blank"), script=script
                         if language != "blank" else "", language="und" if language == "blank" else language,
                         detector_version=4, model=model if language != "blank" else "", boxes=boxes or 0))
    return rows


def decide(rows, installed=LATIN):
    from tasks.automatic_ocr import document_decision
    return document_decision(rows, installed)


def passes(decision):
    return [(item["engine"], item["languages"]) for item in decision["passes"]]


def test_the_f1_distribution_gives_english():
    counts = dict(en=3750, und=190, es=22, pl=8, fr=7, de=6, cs=4, sv=4, it=3, hu=3, ja=2, th=1, tr=1, lv=1)
    rows = pages(*[(language, 40) for language, count in counts.items() for _ in range(count)])
    decision = decide(rows)
    assert decision["reason"] == "winner" and passes(decision) == [("tesseract", "eng")]
    assert decision["languages"][0][:3] == ["en", 3750 * 40, 3750]


def test_fx1_gives_the_label_that_its_boxes_predict():
    # FX1 shape: 5 eng pages (one repeated), 1 deu, 1 fra, 1 blank page.
    rows = pages(("en", 60), ("en", 55), ("en", 70), ("en", 48), ("en", 60), ("de", 52), ("fr", 64), ("blank", 0))
    decision = decide(rows)
    assert decision["share"] == round(293 / (293 + 52 + 64), 6) and decision["share"] >= 0.6
    assert passes(decision) == [("tesseract", "eng")]


def test_fx1b_boxes_outweigh_the_page_majority():
    decision = decide(pages(("de", 4), ("de", 5), ("de", 3), ("en", 90)))
    assert passes(decision) == [("tesseract", "eng")] and decision["reason"] == "winner"


def test_fx1c_a_weight_change_changes_only_the_decision_identity():
    from tasks.automatic_ocr import detector_digest, make_plan
    first, second = pages(("de", 50), ("en", 40)), pages(("de", 30), ("en", 60))
    one = make_plan("d", "h", "r", "original", first, LATIN, 1)
    two = make_plan("d", "h", "r", "original", second, LATIN, 1)
    assert [detector_digest(row) for row in first] == [detector_digest(row) for row in second]
    assert [page["detector_digest"] for page in one["pages"]] == [page["detector_digest"] for page in two["pages"]]
    assert one["document_decision"]["decision_identity"] != two["document_decision"]["decision_identity"]


def test_fx1d_three_languages_give_the_script_model_until_one_language_has_the_share():
    spread = decide(pages(("de", 45), ("en", 35), ("fr", 20)))
    assert spread["reason"] == "script_model" and passes(spread) == [("tesseract", "Latin")]
    clear = decide(pages(("de", 70), ("en", 20), ("fr", 10)))
    assert clear["reason"] == "winner" and passes(clear) == [("tesseract", "deu")]


def test_fx1e_one_page_of_noise_keeps_the_language():
    decision = decide(pages(("en", 80), ("en", 70), ("pl", 6)))
    assert passes(decision) == [("tesseract", "eng")]


def test_fx1f_text_without_a_script_gets_the_latin_fallback():
    rows = [dict(page_id=1, has_text=1, script="", language="und", detector_version=4, model="", boxes=12),
            dict(page_id=2, has_text=1, script="Unknown", language="und", detector_version=4, model="", boxes=9)]
    decision = decide(rows)
    assert decision["reason"] == "unresolved_script" and passes(decision) == [("tesseract", "Latin")]


@pytest.mark.parametrize("order", [(("de", 50), ("en", 50)), (("en", 50), ("de", 50))])
def test_two_equal_languages_give_the_script_model_and_never_a_pair(order):
    decision = decide(pages(*order, *order))
    assert decision["reason"] == "script_model" and passes(decision) == [("tesseract", "Latin")]
    assert all("+" not in languages for _, languages in passes(decision))


def test_only_unknown_languages_give_the_script_model():
    decision = decide(pages(("und", 30), ("und", 20)))
    assert decision["reason"] == "no_known_language" and passes(decision) == [("tesseract", "Latin")]


def test_zero_boxes_do_not_vote():
    decision = decide(pages(("en", 0), ("de", 4)))
    assert decision["vote_pages"] == 1 and passes(decision) == [("tesseract", "deu")]
    nothing = decide(pages(("en", 0)))
    assert nothing["reason"] == "unresolved_script"


def test_a_latin_page_tagged_japanese_does_not_vote():
    mixed = decide(pages(("ja", 30), ("en", 30)))
    assert mixed["languages"] == [["en", 30, 1]] and passes(mixed) == [("tesseract", "eng")]
    alone = decide(pages(("ja", 30), ("ceb", 20)))
    assert alone["reason"] == "no_known_language" and passes(alone) == [("tesseract", "Latin")]


def test_a_first_language_without_an_installed_model_gives_the_script_model():
    decision = decide(pages(("it", 90), ("en", 10)))
    assert decision["reason"] == "script_model" and passes(decision) == [("tesseract", "Latin")]


def test_han_hints_follow_the_larger_box_sum_and_a_tie_gives_simplified():
    traditional = decide(pages(("zh", 30, "Han", "HanT"), ("zh", 20, "Han", "HanS")))
    assert passes(traditional) == [("tesseract", "chi_tra")]
    tie = decide(pages(("zh", 25, "Han", "HanT"), ("zh", 25, "Han", "HanS")))
    assert passes(tie) == [("tesseract", "chi_sim")]
    unknown = decide(pages(("und", 25, "Han", "HanT"), ("und", 5, "Han", "HanS")))
    assert passes(unknown) == [("tesseract", "HanT")]


def test_serbian_follows_the_winning_script():
    assert passes(decide(pages(("sr", 40), ("en", 5)))) == [("tesseract", "srp_latn")]
    assert passes(decide(pages(("sr", 40, "Cyrillic", "Cyrillic")))) == [("tesseract", "srp")]


def test_a_script_tie_goes_to_the_script_of_the_lowest_page():
    decision = decide(pages(("ru", 30, "Cyrillic", "Cyrillic"), ("en", 30)))
    assert decision["script"] == "Cyrillic" and passes(decision) == [("tesseract", "Cyrillic")]


def test_row_order_does_not_change_the_decision():
    rows = pages(("de", 45), ("en", 35), ("fr", 20), ("de", 10))
    assert decide(rows) == decide(list(reversed(rows)))


def test_a_missing_box_count_raises():
    from tasks.automatic_ocr import document_decision
    rows = [dict(page_id=1, has_text=1, script="Latin", language="en", detector_version=4, model="Latin")]
    with pytest.raises(ValueError, match="no box count"):
        document_decision(rows, LATIN)


def test_an_image_keeps_its_page_decision():
    from tasks.automatic_ocr import make_plan
    rows = [dict(page_id=1, has_text=1, script="Latin", language="it", detector_version=4, model="Latin", boxes=0)]
    plan = make_plan("d", "h", "h", "image", rows, dict(tesseract=["ita", "Latin"], easyocr=[]), 1)
    assert plan["document_decision"]["reason"] == "image_page"
    assert plan["pages"][0]["passes"][0]["languages"] == "ita"


def test_every_page_with_text_gets_the_document_pass():
    from tasks.automatic_ocr import make_plan
    rows = pages(("en", 50), ("es", 3), ("blank", 0), ("und", 8))
    plan = make_plan("d", "h", "r", "original", rows, LATIN, 1)
    assert [[item["languages"] for item in page["passes"]] for page in plan["pages"]] == [["eng"], ["eng"], [], ["eng"]]
    assert [page["status"] for page in plan["pages"]] == ["ready", "ready", "no_text", "ready"]
    assert sorted({(job[1], job[2]) for job in expected_outputs(plan, [dict(part_index=1, first_page=1, last_page=4)])}) \
        == [("tesseract", "eng")]


def test_a_row_of_a_page_that_is_no_longer_eligible_is_ignored():
    from types import SimpleNamespace
    from tasks.P3_parse_files.automatic_ocr import detection_rows

    class Client:
        def query(self, sql, parameters):
            return SimpleNamespace(result_rows=[(1, 1, "Latin", "en", 4, "Latin", 20), (2, 1, "Latin", "de", 4, "Latin", 90),
                                                (3, 1, "Latin", "en", 4, "Latin", 25)])

    rows = detection_rows(Client(), "d", "h", "original", [1, 3])
    assert [row["page_id"] for row in rows] == [1, 3] and rows[1]["boxes"] == 25
    assert passes(decide(rows)) == [("tesseract", "eng")]
