"""Classify historical OCR evidence with synthetic candidates, without storage."""

import random
from dataclasses import replace

import pytest

from tasks import ocr_recovery as r

CAPS = dict(tesseract=["Latin", "Cyrillic", "HanS", "HanT", "eng", "deu", "fra", "rus", "srp", "srp_latn",
                       "chi_sim", "chi_tra"],
            easyocr=["en", "de", "fr", "ru", "ch_sim", "ch_tra", "rs_latin", "rs_cyrillic"])
CONTRACT = r.Contract(CAPS)
WORDS = "Der schnelle braune Fuchs springt hoch"


def detect(page=1, language="de", script="Latin", has_text=True, model="Latin", state=r.DETECTION_CURRENT, boxes=10):
    return r.Detection(page, state, has_text, script, model, language, 4, boxes)


def image(engine="tesseract", languages="deu", text=WORDS, words=True, retired="", artifacts=(), record=None,
          form=r.FORM_RAW_IMAGE, kind="image"):
    return r.make_candidate(form=form, record=record or f"raw_ocr_results|{engine}|{languages}", engine=engine,
                            languages=languages, source_kind=kind, pages=[r.PageText.of(1, text)],
                            word_boxes=words, retired=retired, artifacts=artifacts)


def pdf(pages, engine="tesseract", languages="deu", kind="original", artifacts=(), retired="", record=None,
        form=r.FORM_PDF_PARTS, recovery=""):
    return r.make_candidate(form=form, record=record or f"pdf_ocr_parts|1|{engine}|{languages}", engine=engine,
                            languages=languages, source_kind=kind,
                            pages=[r.PageText.of(page, text) for page, text in pages.items()],
                            artifacts=artifacts, retired=retired, recovery=recovery)


def evidence(candidates, detections=(detect(),), kind="image", eligible=(1,), applied=None, published=(),
             ranges=((1, 1),)):
    return r.FileEvidence("c_ds", "h" * 64, kind, "rev", eligible, tuple(detections), tuple(candidates), applied,
                          tuple(published), ranges)


def page(decision, number=1):
    return next(item for item in decision.pages if item.page_id == number)


def test_an_equal_candidate_is_reused_under_its_own_identity():
    result = r.classify_file(evidence([image()]), CONTRACT)
    item = page(result)
    assert item.action == r.REUSE_TEXT and item.reason == "required_pass"
    assert [(a.engine, a.original_languages, a.canonical_languages, a.extracted_by) for a in item.accepted] == [
        ("tesseract", "deu", "deu", "ocr_tesseract_deu")]
    assert r.WORK_TEXT in item.work and r.WORK_INDEX in item.work
    assert r.WORK_PDF_WORDS in item.work and not item.planned


def test_a_legacy_candidate_of_two_languages_matches_no_single_pass():
    legacy = image(languages="eng+deu")
    item = page(r.classify_file(evidence([legacy]), CONTRACT))
    assert item.action == r.NEW_OCR and item.replaced == [legacy.candidate_id] and not item.accepted
    assert item.planned == [dict(engine="tesseract", languages="deu")]
    latin = r.Contract(dict(tesseract=["Latin"], easyocr=[]))
    item = page(r.classify_file(evidence([legacy]), latin))
    assert item.action == r.NEW_OCR and item.planned == [dict(engine="tesseract", languages="Latin")]


def test_adoption_never_relabels_another_language():
    historical = image(languages="deu")
    item = page(r.classify_file(evidence([historical], [detect(language="en")]), CONTRACT))
    assert item.action == r.NEW_OCR and item.replaced == [historical.candidate_id]
    assert item.planned == [dict(engine="tesseract", languages="eng")]
    reordered = image(languages="deu+eng")
    two = r.Contract(CAPS)
    decision = dict(status="ready", pass_reason="required", passes=[dict(engine="tesseract", languages="eng+deu")])
    found = detect()
    result = r.classify_page(evidence([reordered]), two, found, [reordered], decision)
    assert [(a.original_languages, a.canonical_languages) for a in result.accepted] == [("deu+eng", "eng+deu")]


def test_the_document_pass_covers_a_page_of_another_language():
    ranges = ((1, 3),)
    artifact = r.Artifact("b", "derived/ocr-pdf/c_ds/h/x.pdf", 1, 3, 10, r.ARTIFACT_PRESENT, 2)
    candidate = pdf({1: WORDS, 3: WORDS}, artifacts=(artifact,))
    found = [detect(1), detect(2, language="fr"), detect(3)]
    result = r.classify_file(evidence([candidate], found, kind="original", eligible=(1, 2, 3), ranges=ranges), CONTRACT)
    assert [page(result, n).action for n in (1, 2, 3)] == [r.REUSE_TEXT, r.NEW_OCR, r.REUSE_TEXT]
    assert page(result, 2).planned == [dict(engine="tesseract", languages="deu")]
    assert page(result, 1).accepted[0].extracted_by == "pdfocr_tesseract_deu"
    assert result.action == r.NEW_OCR


def test_mixed_scripts_follow_the_script_with_more_boxes():
    russian = pdf({2: "Привет мир это текст"}, languages="rus")
    found = [detect(1, boxes=50), detect(2, language="ru", script="Cyrillic", model="Cyrillic", boxes=20)]
    result = r.classify_file(evidence([russian], found, kind="original", eligible=(1, 2), ranges=((1, 2),)), CONTRACT)
    assert [page(result, n).planned for n in (1, 2)] == [[dict(engine="tesseract", languages="deu")]] * 2
    assert page(result, 2).replaced == [russian.candidate_id]


def test_an_easyocr_candidate_does_not_match_a_tesseract_pass():
    easy = image("easyocr", "de")
    item = page(r.classify_file(evidence([image(), easy]), CONTRACT))
    assert [(a.engine, a.canonical_languages) for a in item.accepted] == [("tesseract", "deu")]
    assert item.replaced == [easy.candidate_id]


def test_an_adopted_tesseract_page_keeps_a_required_easyocr_pass():
    decision = dict(status="ready", pass_reason="required", passes=[
        dict(engine="tesseract", languages="deu"), dict(engine="easyocr", languages="de")])
    result = r.classify_page(evidence([image()]), CONTRACT, detect(), [image()], decision)
    assert result.action == r.NEW_OCR
    assert [(a.engine, a.canonical_languages) for a in result.accepted] == [("tesseract", "deu")]
    assert result.planned == [dict(engine="easyocr", languages="de")]


def test_equal_candidates_use_form_rank_and_are_order_independent():
    raw, automatic = image(), image(form=r.FORM_AUTOMATIC, record="automatic_ocr_output|p|applied")
    superset = image(languages="eng+deu")
    candidates = [raw, superset, automatic]
    first = r.classify_file(evidence(candidates), CONTRACT)
    for seed in range(5):
        random.Random(seed).shuffle(candidates)
        assert r.classify_file(evidence(candidates), CONTRACT).decision_digest == first.decision_digest
    item = page(first)
    assert item.accepted[0].candidate_id == automatic.candidate_id
    assert item.duplicates == [raw.candidate_id] and item.replaced == [superset.candidate_id]


def test_an_unknown_language_gets_the_script_model():
    legacy = image(languages="eng+deu")
    item = page(r.classify_file(evidence([legacy], [detect(language="und")]), CONTRACT))
    assert item.action == r.NEW_OCR and item.planned == [dict(engine="tesseract", languages="Latin")]
    assert item.replaced == [legacy.candidate_id]


def test_easyocr_is_required_where_tesseract_has_no_model():
    contract = r.Contract(dict(tesseract=["eng"], easyocr=["en", "ru"]))
    found = [detect(language="ru", script="Cyrillic", model="Cyrillic")]
    item = page(r.classify_file(evidence([image("easyocr", "ru"), image("easyocr", "en+ru")], found), contract))
    assert [(a.engine, a.canonical_languages, a.extracted_by) for a in item.accepted] == [("easyocr", "ru", "ocr_easyocr_ru")]
    assert len(item.replaced) == 1


def test_a_script_model_matching_the_required_pass_is_reused():
    contract = r.Contract(dict(tesseract=["Latin"], easyocr=[]))
    item = page(r.classify_file(evidence([image(languages="Latin")]), contract))
    assert item.action == r.REUSE_TEXT and item.reason == "required_pass"


def test_a_language_of_another_script_gets_the_script_model():
    item = page(r.classify_file(evidence([image(languages="deu")], [detect(language="de", script="Cyrillic",
                                                                         model="Cyrillic")]), CONTRACT))
    assert item.action == r.NEW_OCR and item.planned == [dict(engine="tesseract", languages="Cyrillic")]


def test_applied_plan_is_kept_when_it_satisfies_the_contract():
    found = detect(language="de")
    applied = r.AppliedPlan("p", "applied", r.POLICY_VERSION, "cap", "rev",
                            {1: (found.digest, "ready", (("tesseract", "deu"),))})
    current = replace(CONTRACT, capability_digest="cap")
    assert page(r.classify_file(evidence([], [found], applied=applied), current)).reason == "applied_plan_current"
    assert page(r.classify_file(evidence([], [found], applied=applied), CONTRACT)).reason == "applied_pass_matches_plan"
    stale = replace(applied, pages={1: (found.digest, "ready", (("tesseract", "Latin"),))})
    assert page(r.classify_file(evidence([], [found], applied=stale), CONTRACT)).action == r.NEW_OCR
    moved = replace(applied, source_revision="other")
    assert page(r.classify_file(evidence([], [found], applied=moved), current)).action == r.NEW_OCR


@pytest.mark.parametrize("state,layer,text,expected", [
    (r.ARTIFACT_MISSING, 2, WORDS, "artifact_missing"),
    (r.ARTIFACT_TRUNCATED, 2, WORDS, "artifact_truncated"),
    (r.ARTIFACT_WRONG_OWNER, 2, WORDS, "artifact_wrong_owner"),
    (r.ARTIFACT_PRESENT, 1, "Привет мир это текст", "text_layer_defective")])
def test_a_defective_searchable_page_gets_new_ocr(state, layer, text, expected):
    artifact = r.Artifact("b", "derived/ocr-pdf/c_ds/h/x.pdf", 1, 1, 10, state, layer)
    languages, found = ("deu", detect()) if layer == 2 else ("rus", detect(language="ru", script="Cyrillic", model="Cyrillic"))
    candidate = pdf({1: text}, languages=languages, artifacts=(artifact,))
    item = page(r.classify_file(evidence([candidate], [found], kind="original"), CONTRACT))
    assert item.action == r.NEW_OCR and item.reason == expected and not item.accepted
    assert item.defective == [[candidate.candidate_id, expected]] and item.replaced == [candidate.candidate_id]
    assert item.planned == [dict(engine="tesseract", languages=languages)]


def test_a_defective_layer_gives_new_ocr_for_the_affected_page_only():
    good = r.Artifact("b", "derived/ocr-pdf/c_ds/h/1.pdf", 1, 1, 10, r.ARTIFACT_PRESENT, 2)
    bad = r.Artifact("b", "derived/ocr-pdf/c_ds/h/2.pdf", 2, 2, 10, r.ARTIFACT_PRESENT, 1)
    candidate = pdf({1: "Привет мир", 2: "Привет мир"}, languages="rus", artifacts=(good, bad))
    found = [detect(1, language="ru", script="Cyrillic", model="Cyrillic"),
             detect(2, language="ru", script="Cyrillic", model="Cyrillic")]
    result = r.classify_file(evidence([candidate], found, kind="original", eligible=(1, 2), ranges=((1, 1), (2, 2))),
                             CONTRACT)
    assert page(result, 1).action == r.REUSE_TEXT
    assert page(result, 2).action == r.NEW_OCR and page(result, 2).planned == [dict(engine="tesseract", languages="rus")]


def test_an_adopted_pass_stays_when_another_pass_needs_a_repair():
    good = r.Artifact("b", "derived/ocr-pdf/c_ds/h/t.pdf", 1, 1, 10, r.ARTIFACT_PRESENT, 2)
    bad = r.Artifact("b", "derived/ocr-pdf/c_ds/h/e.pdf", 1, 1, 10, r.ARTIFACT_MISSING, 2)
    tesseract = pdf({1: WORDS}, languages="deu", artifacts=(good,))
    easy = pdf({1: WORDS}, engine="easyocr", languages="de", artifacts=(bad,))
    decision = dict(status="ready", pass_reason="required", passes=[dict(engine="tesseract", languages="deu"),
                                                                     dict(engine="easyocr", languages="de")])
    item = r.classify_page(evidence([tesseract, easy], kind="original"), CONTRACT, detect(), [tesseract, easy], decision)
    assert [a.engine for a in item.accepted] == ["tesseract"]
    assert item.action == r.NEW_OCR and item.planned == [dict(engine="easyocr", languages="de")]


def test_a_marked_or_waived_artifact_gets_new_ocr():
    marked = r.Artifact("b", "derived/ocr-pdf/c_ds/h/x.pdf", 1, 1, 10, r.ARTIFACT_PRESENT, 2, marked="object_missing")
    item = page(r.classify_file(evidence([pdf({1: WORDS}, artifacts=(marked,))], kind="original"), CONTRACT))
    assert item.action == r.NEW_OCR and item.reason == "artifact_marked"
    waived = r.Artifact("b", "derived/ocr-pdf/c_ds/h/x.pdf", 1, 1, 10, r.ARTIFACT_PRESENT, 2, waived=(1,))
    item = page(r.classify_file(evidence([pdf({1: WORDS}, artifacts=(waived,))], kind="original"), CONTRACT))
    assert item.action == r.NEW_OCR and item.reason == "artifact_waived"


def test_a_windows_1252_page_with_layer_1_is_kept_and_another_character_is_repaired():
    layer1 = r.Artifact("b", "derived/ocr-pdf/c_ds/h/x.pdf", 1, 1, 10, r.ARTIFACT_PRESENT, 1)
    found = [detect(language="en")]
    control = pdf({1: "The quick brown fox jumps"}, languages="eng", artifacts=(layer1,))
    item = page(r.classify_file(evidence([control], found, kind="original"), CONTRACT))
    assert item.action == r.REUSE_TEXT and not item.defective
    mixed = pdf({1: "The quick brown fox Привет"}, languages="eng", artifacts=(layer1,))
    item = page(r.classify_file(evidence([mixed], found, kind="original"), CONTRACT))
    assert item.action == r.NEW_OCR and item.reason == "text_layer_defective"


def test_a_valid_duplicate_is_adopted_before_a_defective_candidate():
    bad = r.Artifact("b", "derived/automatic-ocr/c_ds/h/a/1.pdf", 1, 1, 10, r.ARTIFACT_MISSING, 2)
    good = r.Artifact("b", "derived/ocr-pdf/c_ds/h/x.pdf", 1, 1, 10, r.ARTIFACT_PRESENT, 2)
    first = pdf({1: WORDS}, form=r.FORM_AUTOMATIC, record="automatic_ocr_output|a", artifacts=(bad,))
    second = pdf({1: WORDS}, artifacts=(good,))
    item = page(r.classify_file(evidence([first, second], kind="original"), CONTRACT))
    assert item.action == r.REUSE_TEXT and item.accepted[0].candidate_id == second.candidate_id
    assert item.defective == [[first.candidate_id, "artifact_missing"]] and not item.duplicates


def test_image_without_pdf_or_word_boxes_gets_new_ocr():
    item = page(r.classify_file(evidence([image(words=False)]), CONTRACT))
    assert item.action == r.NEW_OCR and item.reason == "word_boxes_missing"
    assert item.planned == [dict(engine="tesseract", languages="deu")]


def test_image_with_present_pdf_needs_only_text_publication():
    artifact = r.Artifact("b", "derived/x/c_ds/h/a.pdf", 1, 1, 10, r.ARTIFACT_PRESENT, 2)
    item = page(r.classify_file(evidence([image(artifacts=(artifact,))]), CONTRACT))
    assert item.work == [r.WORK_TEXT, r.WORK_INDEX]


def test_wrong_language_requests_automatic_ocr_and_lists_replaced_history():
    candidate = image()
    item = page(r.classify_file(evidence([candidate], [detect(language="fr")]), CONTRACT))
    assert item.action == r.NEW_OCR
    assert item.planned == [dict(engine="tesseract", languages="fra")]
    assert item.replaced == [candidate.candidate_id]


def test_no_text_detection_replaces_historical_text():
    candidate = image()
    item = page(r.classify_file(evidence([candidate], [detect(has_text=False, language="und", script="", model="")]),
                                CONTRACT))
    assert item.action == r.NO_TEXT_REPLACE and item.replaced == [candidate.candidate_id]
    empty = page(r.classify_file(evidence([image(text="")], [detect(has_text=False, script="", model="")]), CONTRACT))
    assert empty.action == r.NO_TEXT and not empty.replaced


@pytest.mark.parametrize("state", [r.DETECTION_MISSING, r.DETECTION_OUTDATED, r.DETECTION_FAILED])
def test_incomplete_detection_cannot_settle(state):
    candidate = image()
    result = r.classify_file(evidence([candidate], [detect(state=state)]), CONTRACT)
    assert result.action == r.REQUIRE_DETECTION and page(result).reason == "detection_" + state
    assert page(result).retained == [candidate.candidate_id] and not page(result).replaced


def test_absent_detection_row_is_missing_detection():
    result = r.classify_file(evidence([image()], []), CONTRACT)
    assert page(result).reason == "detection_missing"


def test_unprepared_pdf_has_no_page_identity():
    result = r.classify_file(evidence([pdf({1: WORDS})], kind="original", eligible=None), CONTRACT)
    assert result.action == r.REQUIRE_DETECTION and result.reason == "source_not_prepared" and not result.pages


UNDECODABLE = dict(has_text=False, script="", model=r.UNDECODABLE, language="und")


def test_undecodable_image_keeps_earlier_text_with_its_provenance():
    candidate = image()
    item = page(r.classify_file(evidence([candidate], [detect(**UNDECODABLE)]), CONTRACT))
    assert item.action == r.REUSE_TEXT and item.reason == "retained_undecodable"
    accepted = item.accepted[0]
    # An undecodable image has no pass, so the text keeps its own identity.
    assert (accepted.engine, accepted.canonical_languages, accepted.extracted_by) == (
        "tesseract", "deu", "ocr_tesseract_deu")
    assert accepted.retained == dict(engine="tesseract", languages="deu", candidate_id=candidate.candidate_id,
                                     page_id=1, text_digest=r.text_digest(WORDS))
    assert r.WORK_PDF_WORDS in accepted.work
    assert page(r.classify_file(evidence([], [detect(**UNDECODABLE)]), CONTRACT)).action == r.NO_TEXT


@pytest.mark.parametrize("cause,reason", [("undecodable_image", "rejected_undecodable"),
                                          ("image_too_large", "rejected_too_large")])
def test_a_typed_refusal_without_earlier_text_is_unresolved(cause, reason):
    found = replace(detect(**UNDECODABLE), cause=cause, size_limit="tesseract/image_bytes=10")
    item = page(r.classify_file(evidence([], [found]), CONTRACT))
    assert (item.action, item.reason) == (r.UNRESOLVED, reason)
    # Earlier text stays, and the typed cause does not change the detector digest.
    kept = page(r.classify_file(evidence([image()], [found]), CONTRACT))
    assert kept.action == r.REUSE_TEXT and kept.reason == "retained_undecodable"
    assert found.digest == detect(**UNDECODABLE).digest


def test_undecodable_image_without_word_boxes_or_layer_is_waived():
    item = page(r.classify_file(evidence([image(words=False)], [detect(**UNDECODABLE)]), CONTRACT))
    assert item.action == r.REUSE_TEXT and r.WORK_WAIVE in item.accepted[0].work and not item.missing
    artifact = r.Artifact("b", "derived/x/c_ds/h/a.pdf", 1, 1, 10, r.ARTIFACT_PRESENT, 2)
    item = page(r.classify_file(evidence([image(words=False, artifacts=(artifact,))], [detect(**UNDECODABLE)]),
                                CONTRACT))
    assert r.WORK_WAIVE not in item.accepted[0].work


def test_two_earlier_candidates_give_a_stable_choice():
    first, second = image(languages="deu", text=WORDS), image(languages="eng", text="The quick brown fox jumps")
    published = ("ocr_tesseract_eng",)
    for order in ([first, second], [second, first]):
        item = page(r.classify_file(evidence(order, [detect(**UNDECODABLE)], published=published), CONTRACT))
        # A verified current publication wins over a candidate that is not published.
        assert item.accepted[0].candidate_id == second.candidate_id
        assert item.duplicates == [first.candidate_id]
    one = page(r.classify_file(evidence([first, second], [detect(**UNDECODABLE)]), CONTRACT)).accepted[0]
    two = page(r.classify_file(evidence([second, first], [detect(**UNDECODABLE)]), CONTRACT)).accepted[0]
    assert one.candidate_id == two.candidate_id


def _pdf_d6(candidate, published=()):
    """A two-page PDF: page 1 votes `eng`, page 2 is undecodable."""
    found = [detect(1, language="en"), detect(2, **UNDECODABLE)]
    return r.classify_file(evidence([candidate], found, kind="original", eligible=(1, 2), ranges=((1, 2),),
                                    published=published), CONTRACT)


def test_undecodable_pdf_page_keeps_text_of_the_voted_language():
    artifact = r.Artifact("b", "derived/ocr-pdf/c_ds/h/x.pdf", 1, 2, 10, r.ARTIFACT_PRESENT, 2)
    candidate = pdf({2: "The quick brown fox jumps"}, languages="eng", artifacts=(artifact,))
    item = page(_pdf_d6(candidate), 2)
    assert item.action == r.REUSE_TEXT and item.accepted[0].extracted_by == "pdfocr_tesseract_eng"
    assert r.WORK_WAIVE not in item.accepted[0].work


def test_undecodable_pdf_page_of_another_language_goes_into_the_base_pass():
    artifact = r.Artifact("b", "derived/ocr-pdf/c_ds/h/x.pdf", 1, 2, 10, r.ARTIFACT_PRESENT, 2)
    candidate = pdf({2: WORDS}, languages="deu", artifacts=(artifact,))
    item = page(_pdf_d6(candidate), 2)
    accepted = item.accepted[0]
    assert (accepted.engine, accepted.canonical_languages, accepted.extracted_by) == (
        "tesseract", "eng", "pdfocr_tesseract_eng")
    assert accepted.retained["languages"] == "deu" and accepted.original_languages == "deu"
    # The searchable page is built again from the earlier artifact under the base pass.
    assert accepted.work == [r.WORK_TEXT, r.WORK_INDEX, r.WORK_PDF_PAGES]


def test_undecodable_pdf_page_without_an_artifact_is_waived():
    item = page(_pdf_d6(pdf({2: WORDS}, languages="deu")), 2)
    assert item.action == r.REUSE_TEXT and r.WORK_WAIVE in item.accepted[0].work


def test_a_document_without_votes_keeps_the_identity_of_the_earlier_text():
    candidate = pdf({1: WORDS}, languages="deu")
    item = page(r.classify_file(evidence([candidate], [detect(1, **UNDECODABLE)], kind="original"), CONTRACT))
    assert item.accepted[0].extracted_by == "pdfocr_tesseract_deu"


def test_a_document_without_votes_puts_earlier_text_into_the_latin_fallback():
    # Page 1 has text without a resolved script, so the decision is the `Latin` fallback.
    found = [detect(1, language="und", script="", model="", boxes=0), detect(2, **UNDECODABLE)]
    candidate = pdf({2: WORDS}, languages="deu")
    result = r.classify_file(evidence([candidate], found, kind="original", eligible=(1, 2), ranges=((1, 2),)), CONTRACT)
    assert page(result, 1).planned == [dict(engine="tesseract", languages="Latin")]
    accepted = page(result, 2).accepted[0]
    # One Tesseract label for the file: the retained text goes into the fallback pass.
    assert accepted.extracted_by == "pdfocr_tesseract_Latin" and accepted.retained["languages"] == "deu"


def test_text_that_policy_1_relabelled_does_not_match_its_stored_language():
    # Policy 1 adopted `eng+deu` text under `deu`. Its original set is `eng+deu`.
    artifact = r.Artifact("b", "derived/ocr-pdf/c_ds/h/x.pdf", 1, 1, 10, r.ARTIFACT_PRESENT, 2)
    relabelled = replace(pdf({1: WORDS}, languages="deu", artifacts=(artifact,)), relabelled=((1, "eng+deu"),))
    item = page(r.classify_file(evidence([relabelled], kind="original"), CONTRACT))
    assert item.action == r.NEW_OCR and item.replaced == [relabelled.candidate_id] and not item.accepted
    assert item.planned == [dict(engine="tesseract", languages="deu")]
    # A true `deu` recognition still matches.
    recognized = pdf({1: WORDS}, languages="deu", artifacts=(artifact,))
    item = page(r.classify_file(evidence([recognized], kind="original"), CONTRACT))
    assert item.action == r.REUSE_TEXT and item.accepted[0].candidate_id == recognized.candidate_id
    # Retained under another cause, the provenance names the original set.
    retained = page(r.classify_file(evidence([relabelled], [detect(**UNDECODABLE)], kind="original"), CONTRACT))
    assert retained.accepted[0].retained["languages"] == "eng+deu"


def test_a_later_successful_detection_replaces_retained_text():
    artifact = r.Artifact("b", "derived/automatic-ocr/c_ds/h/a/1.pdf", 1, 1, 10, r.ARTIFACT_PRESENT, 2, waived=(1,))
    retained = pdf({1: WORDS}, languages="eng", form=r.FORM_AUTOMATIC, record="automatic_ocr_output|a",
                   artifacts=(artifact,))
    retained = replace(retained, ancestry=((1, "tesseract", "deu", "earlier", r.text_digest(WORDS)),))
    item = page(r.classify_file(evidence([retained], [detect(language="en")], kind="original"), CONTRACT))
    assert item.action == r.NEW_OCR and item.defective == [[retained.candidate_id, "retained_text"]]


def test_a_second_adoption_keeps_the_first_retained_identity():
    origin = (2, "tesseract", "deu", "earlier", r.text_digest(WORDS))
    retained = replace(pdf({2: WORDS}, languages="eng", form=r.FORM_AUTOMATIC, record="automatic_ocr_output|a"),
                       ancestry=(origin,))
    accepted = page(_pdf_d6(retained), 2).accepted[0]
    assert accepted.retained == dict(engine="tesseract", languages="deu", candidate_id="earlier", page_id=2,
                                     text_digest=r.text_digest(WORDS))
    again = replace(pdf({2: WORDS}, languages="eng", form=r.FORM_AUTOMATIC, record="automatic_ocr_output|b"),
                    ancestry=(origin,))
    assert page(_pdf_d6(again), 2).accepted[0].retained == accepted.retained


def test_a_render_failure_keeps_earlier_text_and_without_text_is_unresolved():
    candidate = pdf({2: WORDS}, languages="deu")
    failed = r.FileEvidence("c_ds", "h" * 64, "original", "rev", (1, 2), (detect(1, language="en"),), (candidate,),
                            None, (), ((1, 2),), render_failed=(2,))
    item = page(r.classify_file(failed, CONTRACT), 2)
    assert item.action == r.REUSE_TEXT and item.reason == "retained_render_failed"
    item = page(r.classify_file(replace(failed, candidates=()), CONTRACT), 2)
    assert item.action == r.UNRESOLVED and item.reason == r.RENDER_FAILED


def test_unverified_earlier_text_keeps_the_previous_publication():
    stale = pdf({1: WORDS}, retired="source_changed")
    item = page(r.classify_file(evidence([stale], [detect(**UNDECODABLE)], kind="original"), CONTRACT))
    assert item.action == r.UNRESOLVED and item.reason == "retained_text_unverified"
    unread = pdf({}, form=r.FORM_RASTER_PDF, record="pdf_ocr_results|raster", recovery="raster_not_read")
    item = page(r.classify_file(evidence([unread], [detect(**UNDECODABLE)], kind="original"), CONTRACT))
    assert item.reason == "retained_text_unverified"


def test_an_invalid_candidate_is_rejected_with_its_reason():
    candidate = replace(pdf({1: WORDS}), invalid="page_arrays_unequal")
    result = r.classify_file(evidence([candidate], kind="original"), CONTRACT)
    assert result.rejected == [[candidate.candidate_id, "page_arrays_unequal"]]


@pytest.mark.parametrize("languages,model,expected", [
    ("chi_sim", "HanS", r.REUSE_TEXT), ("chi_sim", "HanT", r.NEW_OCR), ("chi_tra", "HanT", r.REUSE_TEXT)])
def test_han_variants_are_separate_identities(languages, model, expected):
    item = page(r.classify_file(evidence([image(languages=languages, text="中文文本 中文文本")],
                                         [detect(language="zh", script="Han", model=model)]), CONTRACT))
    assert item.action == expected
    if expected == r.NEW_OCR:
        assert item.planned == [dict(engine="tesseract", languages="chi_tra")]


@pytest.mark.parametrize("languages,script,expected", [
    ("srp", "Cyrillic", r.REUSE_TEXT), ("srp", "Latin", r.NEW_OCR), ("srp_latn", "Latin", r.REUSE_TEXT)])
def test_serbian_scripts_are_separate_identities(languages, script, expected):
    item = page(r.classify_file(evidence([image(languages=languages)], [detect(language="sr", script=script, model=script)]),
                                CONTRACT))
    assert item.action == expected


def test_script_model_and_script_group_are_no_language_proof():
    assert page(r.classify_file(evidence([image(languages="Latin")]), CONTRACT)).action == r.NEW_OCR
    assert page(r.classify_file(evidence([image("easyocr", "en")]), CONTRACT)).action == r.NEW_OCR
    assert page(r.classify_file(evidence([image(languages="eng+deuX")]), CONTRACT)).action == r.NEW_OCR


def test_retired_history_is_reported_and_not_adopted():
    candidate = image(retired="superseded_by_automatic")
    item = page(r.classify_file(evidence([candidate]), CONTRACT))
    assert item.action == r.NEW_OCR and item.retired_compatible == [candidate.candidate_id] and not item.replaced


def test_preview_history_cannot_supply_the_original():
    preview = pdf({1: WORDS}, kind="preview")
    result = r.classify_file(evidence([preview], kind="original", ranges=((1, 1),)), CONTRACT)
    assert result.rejected == [[preview.candidate_id, "source_kind_mismatch"]]
    assert page(result).action == r.NEW_OCR


def test_changed_content_cannot_reuse_another_identity():
    first, second = image(text=WORDS), image(text=WORDS + " anders")
    assert first.record == second.record and first.candidate_id != second.candidate_id
    forged = replace(second, content_digest=first.content_digest)
    result = r.classify_file(evidence([forged]), CONTRACT)
    assert result.rejected == [[forged.candidate_id, "content_digest_mismatch"]]
    assert page(result).action == r.NEW_OCR


def test_text_with_black_squares_is_not_reused():
    item = page(r.classify_file(evidence([image(text="Stra■e ist lang und breit")]), CONTRACT))
    assert item.action == r.NEW_OCR


def test_successful_empty_result_is_reused_as_empty():
    item = page(r.classify_file(evidence([image(languages="deu", text="")]), CONTRACT))
    assert item.accepted[0].empty and r.WORK_PDF_WORDS not in item.work


def test_pdf_without_artifact_is_unresolved():
    item = page(r.classify_file(evidence([pdf({1: WORDS})], kind="original"), CONTRACT))
    assert item.reason == "artifact_missing"


def test_published_pdf_page_with_matching_artifact_is_current():
    artifact = r.Artifact("b", "derived/ocr-pdf/c_ds/h/x.pdf", 1, 1, 10, r.ARTIFACT_PRESENT, 2)
    candidate = pdf({1: WORDS}, languages="deu", artifacts=(artifact,))
    item = page(r.classify_file(evidence([candidate], kind="original", published=("pdfocr_tesseract_deu",)), CONTRACT))
    assert item.action == r.KEEP_CURRENT and item.reason == "historical_result_published"
    other = r.Artifact("b", "derived/ocr-pdf/c_ds/h/x.pdf", 1, 2, 10, r.ARTIFACT_PRESENT, 2)
    candidate = pdf({1: WORDS}, languages="deu", artifacts=(other,))
    item = page(r.classify_file(evidence([candidate], kind="original", published=("pdfocr_tesseract_deu",)), CONTRACT))
    assert item.action == r.ARTIFACT_ONLY and item.work == [r.WORK_PDF_PAGES]


def test_raster_pdf_text_is_reused_and_unread_raster_is_unresolved():
    artifact = r.Artifact("b", "derived/ocr-pdf/c_ds/h/eng.pdf", 1, 2, 10, r.ARTIFACT_PRESENT)
    raster = pdf({1: "The quick brown fox", 2: "jumps over"}, languages="eng", form=r.FORM_RASTER_PDF,
                 record="pdf_ocr_results|raster", artifacts=(artifact,))
    found = [detect(1, language="en"), detect(2, language="en")]
    result = r.classify_file(evidence([raster], found, kind="original", eligible=(1, 2), ranges=((1, 2),)), CONTRACT)
    assert [page(result, n).action for n in (1, 2)] == [r.REUSE_TEXT, r.REUSE_TEXT]
    assert page(result, 1).accepted[0].form == r.FORM_RASTER_PDF and page(result, 2).page_id == 2
    unread = pdf({}, languages="eng", form=r.FORM_RASTER_PDF, record="pdf_ocr_results|raster", recovery="raster_not_read")
    result = r.classify_file(evidence([unread], found, kind="original", eligible=(1, 2), ranges=((1, 2),)), CONTRACT)
    assert page(result, 1).action == r.UNRESOLVED and page(result, 1).reason == "raster_not_read"


def test_overlay_without_page_text_is_not_split_from_published_text():
    overlay = pdf({}, form=r.FORM_OVERLAY_PDF, record="pdf_ocr_results|overlay", recovery="overlay_without_page_text")
    item = page(r.classify_file(evidence([overlay], kind="original"), CONTRACT))
    assert item.action == r.UNRESOLVED and item.reason == "overlay_without_page_text"


def test_history_outside_eligible_pages_is_counted():
    result = r.classify_file(evidence([pdf({1: WORDS, 5: WORDS})], kind="original", ranges=((1, 5),)), CONTRACT)
    assert list(result.outside_eligible.values()) == [1]
