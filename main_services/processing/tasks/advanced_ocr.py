"""Advanced OCR: one EasyOCR pass beside the Tesseract pass of each eligible page.

The collection switch `features.advanced_ocr` (`dataset_config.collection_advanced_ocr_enabled`)
turns it on. The `advanced_ocr` update step selects the files (`P_admin/advanced_ocr.py`), and
a scoped `RerunOcr` run of mode `advanced` recognizes and publishes the EasyOCR text
(`P3_parse_files/automatic_ocr.py`).

This module holds the rules that the selection and the execution share:

* the page gate (`page_eligible` in Python, `gate_sql` in SQL, one definition of both);
* the map from an ISO language to a loadable EasyOCR code (`easyocr_code`);
* the language of the base decision (`base_language`);
* the coverage identity of the EasyOCR output of one source (`coverage_identity`);
* the plan views of an advanced plan (`execution_view`, `base_view`, `live_advanced`).

An advanced plan is a copy of the applied base plan with an `advanced` section. Its pages keep
the base passes, so every reader of the base decision reads the advanced plan as the base
plan. `execution_view` gives the pages that the advanced run recognizes: the EasyOCR pass on
the eligible pages, and nothing else.
"""

import unicodedata

from tasks.automatic_ocr import EASY_SCRIPT_GROUPS, LANGUAGE_SCRIPTS, digest

#: The engine of the advanced pass.
ADVANCED_ENGINE = "easyocr"
#: A page needs at least this many words of two or more letters.
ADVANCED_MIN_WORDS = 30
#: Letters must be at least this share of the characters that are not whitespace.
ADVANCED_MIN_LETTER_SHARE = 0.6
#: A page of a script without spaces between words, such as Chinese or Thai, has few words.
#: It is eligible with this many characters of such a script in place of the word count.
ADVANCED_MIN_UNSPACED_LETTERS = 60
#: The version of the gate rule. Raise it when the rule changes.
ADVANCED_GATE_VERSION = 1

#: The code point ranges of the scripts without spaces between words: Thai, Lao, Myanmar,
#: Khmer, the CJK radicals, Hiragana, Katakana, the CJK ideographs and halfwidth Katakana.
UNSPACED_RANGES = (
    (0x0E00, 0x0E7F), (0x0E80, 0x0EFF), (0x1000, 0x109F), (0x1780, 0x17FF), (0x19E0, 0x19FF),
    (0x2E80, 0x2FDF), (0x3040, 0x30FF), (0x31F0, 0x31FF), (0x3400, 0x4DBF), (0x4E00, 0x9FFF),
    (0xF900, 0xFAFF), (0xFF66, 0xFF9D), (0x20000, 0x2FA1F),
)
#: The control characters that count as whitespace, beside the Unicode separators (`Z*`).
SPACE_CONTROLS = (0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x85)

#: The SQL form of the gate uses these RE2 patterns. Each one matches the characters that
#: the Python form counts.
WORD_PATTERN = r"\p{L}\p{M}*(?:\p{L}\p{M}*)+"
LETTER_PATTERN = r"[\p{L}\p{M}]"
SPACE_PATTERN = "[" + "".join(f"\\x{{{code:X}}}" for code in SPACE_CONTROLS) + r"\p{Z}]"
UNSPACED_PATTERN = "[" + "".join(f"\\x{{{first:X}}}-\\x{{{last:X}}}" for first, last in UNSPACED_RANGES) + "]"


def gate_identity() -> dict:
    """The gate version and its thresholds. A change makes every stored coverage stale."""
    return dict(version=ADVANCED_GATE_VERSION, words=ADVANCED_MIN_WORDS, share=ADVANCED_MIN_LETTER_SHARE,
                unspaced=ADVANCED_MIN_UNSPACED_LETTERS)


def _unspaced(code: int) -> bool:
    return any(first <= code <= last for first, last in UNSPACED_RANGES)


def page_counts(text: str) -> tuple[int, int, int, int]:
    """`(words, letters, nonspace, unspaced)` of a page text.

    A word is a run of letters and combining marks that holds at least two letters. Letters
    are the characters of the Unicode categories `L` and `M`. Whitespace is a character of
    the categories `Z` or one of `SPACE_CONTROLS`. `unspaced` counts the characters in
    `UNSPACED_RANGES`.
    """
    words = letters = nonspace = unspaced = 0
    run_letters = 0
    for char in text:
        category = unicodedata.category(char)
        code = ord(char)
        if category[0] == "Z" or code in SPACE_CONTROLS:
            pass
        else:
            nonspace += 1
        if _unspaced(code):
            unspaced += 1
        if category[0] in "LM":
            letters += 1
            run_letters += category[0] == "L"
            continue
        words += run_letters >= 2
        run_letters = 0
    words += run_letters >= 2
    return words, letters, nonspace, unspaced


def page_eligible(text: str) -> bool:
    """The Python form of the gate. `gate_sql` is the SQL form of the same rule.

    A page is eligible when letters are at least `ADVANCED_MIN_LETTER_SHARE` of its
    characters that are not whitespace, and it has `ADVANCED_MIN_WORDS` words or
    `ADVANCED_MIN_UNSPACED_LETTERS` characters of a script without spaces. A page without
    such characters is not eligible.
    """
    words, letters, nonspace, unspaced = page_counts(text or "")
    if not nonspace or letters < ADVANCED_MIN_LETTER_SHARE * nonspace:
        return False
    return words >= ADVANCED_MIN_WORDS or unspaced >= ADVANCED_MIN_UNSPACED_LETTERS


def gate_sql(column: str) -> str:
    """The SQL form of `page_eligible` for the text expression `column`, with `gate_parameters`."""
    nonspace = f"(lengthUTF8({column}) - countMatches({column}, {{gate_space:String}}))"
    return (f"({nonspace} > 0 AND countMatches({column}, {{gate_letter:String}}) >= {{gate_share:Float64}} * {nonspace} "
            f"AND (countMatches({column}, {{gate_word:String}}) >= {{gate_words:UInt32}} "
            f"OR countMatches({column}, {{gate_unspaced:String}}) >= {{gate_min_unspaced:UInt32}}))")


def gate_parameters() -> dict:
    return dict(gate_space=SPACE_PATTERN, gate_letter=LETTER_PATTERN, gate_word=WORD_PATTERN,
                gate_unspaced=UNSPACED_PATTERN, gate_share=ADVANCED_MIN_LETTER_SHARE,
                gate_words=ADVANCED_MIN_WORDS, gate_min_unspaced=ADVANCED_MIN_UNSPACED_LETTERS)


# ---- languages -----------------------------------------------------------------------------

#: The ISO codes whose EasyOCR code differs. `zh` and `sr` also depend on the model hint
#: and the script (`easyocr_code`).
EASYOCR_LANGUAGES = {"zh": "ch_sim", "sr": "rs_cyrillic", "tg": "tjk"}


def easyocr_code(language: str, script: str, hint: str, available) -> str:
    """The loadable EasyOCR code of a language, or an empty string when it has none.

    `zh` gives `ch_tra` with the `HanT` hint and `ch_sim` otherwise. `sr` gives `rs_latin`
    in the Latin script and `rs_cyrillic` otherwise. The code must be in `available` (the
    `languages_available` of the EasyOCR health answer) and in the EasyOCR group of the script.
    """
    if language == "zh":
        code = "ch_tra" if hint == "HanT" else "ch_sim"
        group = ("ch_sim", "ch_tra")
    else:
        code = "rs_latin" if language == "sr" and script == "Latin" else EASYOCR_LANGUAGES.get(language, language)
        group = EASY_SCRIPT_GROUPS.get(script, ())
    return code if code in group and code in set(available) else ""


def base_language(decision: dict) -> tuple[str, str, str]:
    """`(language, script, hint)` of a base decision, or `("", script, hint)` without a known language.

    A `winner` gives its language. A `script_model` with a voting language gives the first
    language. An image decision gives the language of its page when the language maps to
    the script of the page. `no_known_language`, `unresolved_script` and `no_text` give none.
    """
    reason = decision.get("reason")
    if reason == "image_page":
        found = decision.get("detection") or {}
        language, script = found.get("language") or "und", found.get("script") or ""
        known = LANGUAGE_SCRIPTS.get(language) == script or (language == "sr" and script == "Latin")
        return (language if found.get("has_text") and known else ""), script, found.get("model") or ""
    script, hint = decision.get("script") or "", decision.get("model") or ""
    if reason == "winner":
        return decision.get("language") or "", script, hint
    if reason == "script_model" and decision.get("languages"):
        return decision["languages"][0][0], script, hint
    return "", script, hint


# ---- coverage ------------------------------------------------------------------------------


def coverage_identity(languages: str, pages, base_content_digest: str) -> str:
    """The identity of the EasyOCR output of one source: its pass, its pages, its base and the gate."""
    return digest(dict(engine=ADVANCED_ENGINE, languages=languages, pages=sorted(int(page) for page in pages),
                       base=base_content_digest, gate=gate_identity()))


def base_content(sources: dict) -> tuple[str, list]:
    """`(base_content_digest, page_digests)` of the base text sources `{label: [(page, text), ...]}`.

    `page_digests` holds `(label, page, digest)` with the first 16 hex digits of the text
    digest. The content digest changes when a label, a page or a text changes.
    """
    pages = sorted((label, int(page), digest(text)[:16]) for label, values in sources.items() for page, text in values)
    return digest(pages), [list(item) for item in pages]


# ---- plan views ----------------------------------------------------------------------------

#: The fields of a stored plan that belong to one claim, one run or one publication.
RUN_FIELDS = ("plan_digest", "claim_version", "owner_op", "claim", "diagnostics", "reconciliation_diagnostics",
              "kept_advanced", "advanced", "advanced_coverage")


def is_advanced(plan: dict) -> bool:
    """Whether the plan is an advanced plan (it has an `advanced` section)."""
    return "advanced" in plan


def execution_view(plan: dict) -> dict:
    """The pages that a run of the plan recognizes and publishes.

    A base plan is its own view. The view of an advanced plan has the EasyOCR pass on the
    pages of its `advanced` section, and no other pass, adopted entry or retained entry.
    """
    section = plan.get("advanced")
    if section is None:
        return plan
    chosen = {int(page) for page in section["pages"]}
    pages = []
    for page in plan["pages"]:
        passes = []
        if int(page["page_id"]) in chosen:
            item = dict(engine=section["engine"], languages=section["languages"])
            item["pass_id"] = digest(dict(page_id=page["page_id"], **item))
            passes.append(item)
        pages.append(dict(page_id=page["page_id"], status=page["status"], passes=passes))
    return dict(plan, pages=pages)


def base_pairs(plan: dict) -> set:
    """The `(engine, languages)` of the base output of a plan: passes, adopted and retained entries."""
    return {(item["engine"], item["languages"]) for page in plan["pages"]
            for item in page.get("passes", []) + page.get("adopted", []) + page.get("retained", [])}


def live_advanced(plan: dict) -> dict | None:
    """The live EasyOCR output of Advanced OCR that the plan names, or None.

    An advanced plan names its own output. A base plan names the output that its
    publication kept (`kept_advanced`). The result holds `plan_digest`, the advanced plan
    that staged the output. An output without pages is none.
    """
    if is_advanced(plan):
        found = dict(plan["advanced"], plan_digest=plan["plan_digest"])
    else:
        found = plan.get("kept_advanced")
    return found if found and found.get("pages") else None


def stored_coverage(plan: dict) -> str:
    """The coverage identity of the live EasyOCR output that the plan names, or an empty string."""
    found = live_advanced(plan)
    return found.get("coverage", "") if found else ""


# ---- the desired EasyOCR output of one source ------------------------------------------------

#: The status of a source in the advanced selection.
ELIGIBLE = "eligible"
NO_KNOWN_LANGUAGE = "no_known_language"
NOT_TESSERACT = "not_tesseract"
INCOMPATIBLE = "incompatible"
NO_ELIGIBLE_PAGE = "no_eligible_page"


def retained_pages(plan: dict) -> set:
    """The pages of a plan with text retained from an earlier output. Their text is no Tesseract recognition result."""
    return {int(page["page_id"]) for page in plan["pages"] if page.get("retained")}


def advanced_pass(decision: dict, pairs, available) -> dict:
    """The EasyOCR pass of a source: `{status, language, script, languages}`.

    `decision` is the document decision of the base, `pairs` the `(engine, languages)` of the
    base output, `available` the loadable EasyOCR codes. The status is `eligible` when the
    source has a known language (`base_language`), a Tesseract base and a loadable code
    (`easyocr_code`). Then its pages go through the gate.
    """
    language, script, hint = base_language(decision)
    found = dict(language=language, script=script, languages="")
    if not language:
        return dict(found, status=NO_KNOWN_LANGUAGE)
    pairs = sorted(pairs)
    if not pairs or any(engine != "tesseract" for engine, _ in pairs) or any(
            item["engine"] != "tesseract" for item in decision.get("passes") or []):
        return dict(found, status=NOT_TESSERACT)
    code = easyocr_code(language, script, hint, available)
    if not code:
        return dict(found, status=INCOMPATIBLE)
    return dict(found, languages=code, status=ELIGIBLE)


def make_section(base_digest: str, record: dict, chosen: dict, eligible, retained) -> dict:
    """The desired `advanced` section of a source.

    `chosen` is its `advanced_pass`, `record` its base publication record, `eligible` the
    pages that pass the gate (the SQL form in the selection, the Python form in the
    execution), `retained` the pages with retained text. A section without pages has the
    status of the pass, or `no_eligible_page`, and an empty coverage.
    """
    pages = sorted(set(int(page) for page in eligible) - set(retained)) if chosen["status"] == ELIGIBLE else []
    section = dict(engine=ADVANCED_ENGINE, languages=chosen["languages"], language=chosen["language"],
                   script=chosen["script"], pages=pages, base_plan_digest=base_digest,
                   base_epoch=int(record["base_epoch"]), base_content_digest=record["base_content_digest"],
                   gate=gate_identity(), status=chosen["status"], coverage="")
    if chosen["status"] == ELIGIBLE and not pages:
        section["status"] = NO_ELIGIBLE_PAGE
    if pages:
        section["coverage"] = coverage_identity(chosen["languages"], pages, record["base_content_digest"])
    return section


def base_text_sql(kind: str) -> str:
    """The `(hash, page, text)` rows of the Tesseract base text of the sources `{h:Array(String)}`.

    A PDF reads the page texts of its live searchable parts of the pairs
    `{pairs:Array(Tuple(String, String, String))}` (hash, engine, languages), without the
    waived pages. An image reads its own text row of the labels
    `{labels:Array(Tuple(String, String))}` (hash, label).
    """
    if kind == "image":
        return ("SELECT file_hash AS hash, toUInt32(page_id) AS page, argMax(text, version) AS text FROM text_content "
                "WHERE collection_dataset = {cd:String} AND file_hash IN {h:Array(String)} "
                "AND (file_hash, extracted_by) IN {labels:Array(Tuple(String, String))} GROUP BY file_hash, page_id, extracted_by")
    return ("SELECT hash, page, text FROM pdf_ocr_parts FINAL ARRAY JOIN page_numbers AS page, page_texts AS text "
            "WHERE collection_dataset = {cd:String} AND hash IN {h:Array(String)} AND is_deleted = 0 "
            "AND (hash, engine, languages) IN {pairs:Array(Tuple(String, String, String))} AND NOT has(waived_pages, page)")


def base_text_parameters(cd: str, kind: str, pairs_by_hash: dict) -> dict:
    """The parameters of `base_text_sql` for `{hash: [(engine, languages), ...]}`."""
    from tasks.text_sources import ocr_extracted_by
    parameters = {"cd": cd, "h": sorted(pairs_by_hash)}
    if kind == "image":
        parameters["labels"] = sorted({(h, ocr_extracted_by(engine, languages))
                                       for h, pairs in pairs_by_hash.items() for engine, languages in pairs})
    else:
        parameters["pairs"] = sorted({(h, engine, languages)
                                      for h, pairs in pairs_by_hash.items() for engine, languages in pairs})
    return parameters


def read_base_texts(client, cd: str, h: str, kind: str, pairs) -> dict:
    """`{page: text}` of the Tesseract base text of one source (`base_text_sql`)."""
    found = {}
    for _, page, text in client.query(base_text_sql(kind), parameters=base_text_parameters(cd, kind, {h: pairs})).result_rows:
        found.setdefault(int(page), text)
    return found
