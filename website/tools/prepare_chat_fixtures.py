#!/usr/bin/env python3
"""Write the stored chat sessions that the chat screenshot cases open by name.

The named chat cases in `website/browser-tests/` open `{{chat_fixture:<name>}}`. This
script writes one session for each name, created by one user in one group of that user
(`--group`, else the first stored group of the user), and prints the JSON map from
name to session id that `HOOVER4_SCREENSHOT_CHAT_FIXTURES` holds. It runs in the worker
container, which has the datastore clients and credentials. `prepare_chat_fixtures.sh`
runs it.

Each session id is derived from the name and the owner, so a second run writes the same
rows again. Every row has the time `FIXTURE_TIME`. The session list shows the newest
session first, and some cases open the newest session, so a fixture session must never
be the newest. A fixture session that a person deleted stays deleted, because the deletion
is newer, and the script then fails and names it. The rows have the shapes that the agent
service and the worker store. The documents that the rows name are in the `testdata`
collection of the hoover test data.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import sys
import uuid
from datetime import datetime

sys.path.insert(0, "/app")

FIXTURE_NAMESPACE = uuid.UUID("8f5d3c1e-3a57-4f0b-9a40-6a0f7b1f2c28")
DOC_HASH = "2ce1a51f0da95159ef2ea05b121c69545e6d1e9d8838fe3a93a84871e7d45924"
DOC_SHORT = DOC_HASH[:16]
DOC_PATH = "/sample (1).doc"
COLLECTION = "testdata"
DATASET = "testdata_testfiles"
SNIPPET = ("w, W energy density 1 erg/cm3 = 10^-1 J/m3. N, D demagnetizing factor. "
           "No vertical lines in table.")
# Longer than the 400 characters that a read card shows before its full-text control.
PAGE_TEXT = ("Template for Preparation of Papers for IEEE Sponsored Conferences & Symposia\n\n"
             "Abstract. These instructions give you guidelines for preparing papers for IEEE "
             "conferences. Use this document as a template if you are using Microsoft Word 6.0 "
             "or later. Otherwise, use this document as an instruction set. Instructions about "
             "final paper and figure submissions in this document are for IEEE journals.\n\n"
             "Table I lists units for magnetic properties. w, W energy density 1 erg/cm3 = "
             "10^-1 J/m3. N, D demagnetizing factor. No vertical lines in table.")
# The size of the first part of the continued read. The page text is ASCII.
PART_BYTES = 240


FIXTURE_TIME = datetime(2001, 1, 1)


def session_id(name: str, username: str) -> str:
    return hashlib.sha256(f"hoover4 chat fixture 2 {name} {username}".encode()).hexdigest()


def fixture_uuid(name: str, username: str, part: str) -> str:
    return str(uuid.uuid5(FIXTURE_NAMESPACE, f"{name}/{username}/{part}"))


def doc_ref(page_id=None, snippet: str = "") -> list[dict]:
    return [{"collection_dataset": DATASET, "file_hash": DOC_HASH, "collectionname": COLLECTION,
             "path": DOC_PATH, "page_id": page_id, "score": None, "snippet": snippet,
             "find_query": ""}]


def tool(name: str, args: dict, output, refs: list[dict] | None = None) -> dict:
    text = output if isinstance(output, str) else json.dumps(output)
    return {"role": "tool", "tool_name": name, "content": json.dumps(args),
            "tool_input": json.dumps(args), "tool_output": text,
            "doc_refs": json.dumps(refs) if refs else ""}


def user(text: str) -> dict:
    return {"role": "user", "content": text}


def answer(text: str, reasoning: str = "") -> dict:
    return {"role": "assistant", "content": text, "reasoning": reasoning}


def search_row() -> dict:
    return tool(
        "search_collections",
        {"collectionname": COLLECTION, "queries": ['"energy density"', "erg/cm3"]},
        {"items": [{"collectionname": COLLECTION, "date": "2007-10-10", "file_hash": DOC_SHORT,
                    "path": DOC_PATH, "q": [0, 1], "snippet": SNIPPET, "type": "doc"}]},
        doc_ref(snippet=SNIPPET),
    )


def cards(_name: str, _username: str) -> dict:
    quote = "energy density 1 erg/cm3 = 10^-1 J/m3"
    citation_refs = doc_ref()
    citation_refs[0].update(handle="[D1]", quote=quote, quote_verified=True,
                            find_query='"energy density"', term="")
    return {"title": "Browser fixture: tool cards", "rows": [
        user("Which testdata document gives the energy density conversion? Cite it."),
        search_row(),
        tool("read_documents",
             {"collectionname": COLLECTION, "file_hash": [DOC_SHORT], "page": 1,
              "find": "energy density"},
             {"items": [{"collectionname": COLLECTION, "file_hash": DOC_SHORT, "page": 1,
                         "min_page": 1, "max_page": 1, "path": DOC_PATH, "hit_count": 1,
                         "text": PAGE_TEXT}]},
             doc_ref(page_id=1)),
        tool("cite_documents",
             {"citations": [{"collectionname": COLLECTION, "file_hash": DOC_SHORT, "quote": quote,
                             "why": "The table gives the unit conversion for energy density."}]},
             {"citations": [{"file_hash": DOC_SHORT, "handle": "[D1]", "quote_verified": True}]},
             citation_refs),
        answer("The unit table in the sample document gives energy density as "
               "1 erg/cm3 = 10^-1 J/m3 [D1]. Again [D1]."),
        user("Which source gave that conversion?"),
        answer("The same document [D1]."),
    ]}


def entities(_name: str, _username: str) -> dict:
    # The canonical page text that the collection server returns for this call.
    page = json.dumps(
        {"items": [{"collectionname": COLLECTION, "entities": {"organisation": ["IEEE"]},
                    "error": None, "file_hash": DOC_SHORT, "structured": [],
                    "success": True, "truncated": False}],
         "note": "One document was listed.", "success": True},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return {"title": "Browser fixture: document entities", "rows": [
        user("List the entities in the sample document."),
        search_row(),
        tool("list_document_entities",
             {"documents": [{"collectionname": COLLECTION, "file_hash": DOC_HASH}]},
             page, doc_ref()),
        answer("The sample document names IEEE."),
    ]}


def read_more(_name: str, _username: str) -> dict:
    handle = "f1a7c0de2b31"
    return {"title": "Browser fixture: continued read", "rows": [
        user("Read the sample document in the testdata collection to the end."),
        tool("read_documents",
             {"collectionname": COLLECTION, "file_hash": [DOC_SHORT], "page": 1},
             {"items": [{"collectionname": COLLECTION,
                         "cut": f"{PART_BYTES} of {len(PAGE_TEXT.encode())} bytes",
                         "file_hash": DOC_SHORT, "max_page": 1, "min_page": 1, "more": handle,
                         "page": 1, "path": DOC_PATH, "text": PAGE_TEXT[:PART_BYTES]}]},
             doc_ref(page_id=1)),
        tool("read_more", {"continuation": handle},
             {"continuation": handle, "text": PAGE_TEXT[PART_BYTES:], "more": None}),
        answer("The document is a paper template. Its unit table gives the energy density "
               "conversion."),
    ]}


def todo(name: str, username: str) -> dict:
    goal = "Summarise the unit table of the sample document."
    steps = ["Find the sample document.", "Read its unit table.", "Write the summary."]
    items_v1 = [{"id": str(i + 1), "text": s, "status": "pending", "note": ""}
                for i, s in enumerate(steps)]
    items_v2 = [dict(item, status="done", note="found the sample document") if item["id"] == "1" else item
                for item in items_v1]
    open_v2 = [{"id": i["id"], "text": i["text"], "status": i["status"]}
               for i in items_v2 if i["status"] != "done"]
    return {"title": "Browser fixture: todo list", "rows": [
        user("Plan the work, then summarise the unit table of the sample document."),
        tool("write_todo", {"goal": goal, "steps": steps},
             {"version": 1, "ids": ["1", "2", "3"], "summary": "0/3 items resolved"}),
        search_row(),
        tool("mark_todo", {"ids": ["1"], "status": "done", "note": "found the sample document"},
             {"version": 2, "summary": "1/3 items resolved", "open": open_v2}),
        answer("I found the sample document. The two other items are still open.",
               "The search found the sample document, so step 1 is done."),
    ], "todos": [(1, goal, items_v1), (2, goal, items_v2)]}


def todo_history(name: str, username: str) -> dict:
    """The reported duplicate lists and the revised task contract in one conversation.

    Versions 1 to 4 repeat the reported session: two writes, each followed by a legacy
    `in_progress` mark. Then an identical write, a refused mark, an explicit replacement,
    a completion with a long reason, and a mark whose version is not stored. Summaries
    show for versions 1, 3, 5 and 6. Every one of the nine todo calls is a call card."""
    goal = "Find what the sample document says about energy density."
    def items(texts, statuses=None):
        return [{"id": str(i + 1), "text": text, "status": (statuses or {}).get(i + 1, "pending"), "note": ""}
                for i, text in enumerate(texts)]
    first = ["Search the collection for energy density.", "Read the unit table.", "Write the answer."]
    second = ["Search testdata for energy density units.", "Read the unit table.", "Write the answer."]
    v1 = items(first)
    v2 = items(first, {1: "in_progress"})
    v3 = items(second)
    v4 = items(second, {1: "in_progress"})
    v5 = [dict(v4[0], status="done", note="replaced by a narrower search"),
          {"id": "4", "text": "Search the sample document for erg/cm3.", "status": "pending", "note": "",
           "replaces_id": "1"}, v4[1], v4[2]]
    long_reason = "found the conversion in the unit table of the sample document"
    v6 = [v5[0], dict(v5[1], status="done", note=long_reason), v5[2], v5[3]]
    replacement = {"id": "1", "text": "Search the sample document for erg/cm3.", "note": "replaced by a narrower search"}
    def opened(snapshot):
        return [{"id": i["id"], "text": i["text"], "status": "pending"} for i in snapshot if i["status"] != "done"]
    return {"title": "Browser fixture: todo history", "rows": [
        user("Plan the work, then find what the sample document says about energy density."),
        tool("write_todo", {"goal": goal, "steps": first},
             {"version": 1, "ids": ["1", "2", "3"], "summary": "0/3 items resolved"}),
        tool("mark_todo", {"ids": ["1"], "status": "in_progress"},
             {"version": 2, "summary": "0/3 items resolved", "open": opened(v2)}),
        search_row(),
        tool("write_todo", {"goal": goal, "steps": second},
             {"version": 3, "ids": ["1", "2", "3"], "summary": "0/3 items resolved"}),
        tool("mark_todo", {"ids": ["1"], "status": "in_progress"},
             {"version": 4, "summary": "0/3 items resolved", "open": opened(v4)}),
        tool("write_todo", {"goal": goal, "steps": second},
             {"version": 4, "ids": ["1", "2", "3"], "summary": "0/3 items resolved", "unchanged": True}),
        tool("mark_todo", {"ids": ["2"], "status": "done"},
             {"success": False, "error": "a done step needs a short reason in note, such as found, not found or replaced.",
              "version": 4, "items": v4}),
        tool("edit_todo", {"steps": [replacement["text"], second[1], second[2]], "replacements": [replacement]},
             {"version": 5, "summary": "1/4 items resolved", "open": opened(v5)}),
        tool("mark_todo", {"ids": ["4"], "status": "done", "note": long_reason},
             {"version": 6, "summary": "2/4 items resolved", "open": opened(v6)}),
        tool("mark_todo", {"ids": ["2"], "status": "done", "note": "read"},
             {"version": 7, "summary": "3/4 items resolved", "open": opened(v6)[1:]}),
        answer("The unit table gives energy density as 1 erg/cm3 = 10^-1 J/m3.",
               "The unit table holds the conversion, so the answer can be written now."),
    ], "todos": [(1, goal, v1), (2, goal, v2), (3, goal, v3), (4, goal, v4), (5, goal, v5), (6, goal, v6)]}


def web(name: str, username: str) -> dict:
    artifact_id = fixture_uuid(name, username, "search-detail")
    queries = ["IEEE conference paper template", "IEEE manuscript template units"]
    results = [
        {"title": "Manuscript templates for conference proceedings", "q": [0, 1],
         "url": "https://www.ieee.org/conferences/publishing/templates.html",
         "display_url": "www.ieee.org/conferences/publishing/templates.html",
         "snippet": "Templates for conference papers in Word and LaTeX formats.",
         "sources": ["duckduckgo", "brave"]},
        {"title": "Author guidelines", "q": [0],
         "url": "https://www.ieee.org/publications/authors.html",
         "display_url": "www.ieee.org/publications/authors.html",
         "snippet": "Guidelines for authors who prepare a manuscript.", "sources": ["brave"]},
    ]
    detail = {
        "before_rerank": results, "after_rerank": results,
        "rerank_ms": 0.0, "rerank_applied": False, "total_before_dedupe": 3,
        "total_after_dedupe": 2, "degraded": [],
        "source_latency_ms": {"duckduckgo": 410.0, "brave": 380.0},
        "source_counts": {"duckduckgo": 1, "brave": 2},
    }
    output = {"success": True, "query": " ; ".join(queries), "queries": queries, "note": None,
              "results": results, "total_ms": 820.0,
              "_hoover4_artifacts": [{"artifact_id": artifact_id, "kind": "json",
                                      "tool_name": "web_search"}],
              "error": None}
    return {"title": "Browser fixture: web search", "internet": True, "rows": [
        user("Where does IEEE publish its conference paper templates?"),
        tool("web_search", {"queries": queries}, output),
        answer("IEEE publishes the templates on its conference publishing page."),
    ], "artifacts": [(artifact_id, "search_detail", "web_search", " ; ".join(queries), detail)]}


def web_citations(name: str, username: str, shared_versions: bool = False) -> dict:
    pages, refs, stored = [], [], []
    for number in (1, 2, 3):
        url = f"https://example.org/source-{1 if shared_versions and number == 2 else number}"
        artifact_id = fixture_uuid(name, username, f"page-{number}")
        markdown = (f"# Captured source {number}\n\n"
                    "Știință **exact match** appears here.\n\n"
                    "Lowercase știință exact match stays distinct.\n\n"
                    + "\n\n".join(f"Paragraph {i} contains source text." for i in range(40))
                    + "\n\nȘtiință exact match appears again.\n\n"
                    + "<script>window.pageContentExecuted = true</script>\n\n[W99]")
        page = {"url": url, "final_url": url, "title": "" if shared_versions and number == 1 else f"Captured source {number}",
                "version": f"version-{number}", "markdown": markdown}
        ref = {key: page[key] for key in ("url", "final_url", "title", "version")}
        ref.update(handle=f"[W{number}]", artifact_id=artifact_id,
                   terms=["Știință"], quotes=["Știință exact match appears here."],
                   quote_verified=True, why=f"The source supports claim {number}.")
        if shared_versions and number == 1:
            ref["terms"].append("source text")
            ref["quotes"].append("Paragraph 1 contains source text.")
        refs.append(ref)
        pages.append({"url": url, "title": page["title"], "text": markdown,
                      "version": page["version"], "blocked": False, "error": None})
        stored.append((artifact_id, "web_page_text", "read_page", page["title"], page))
    return {"title": "Browser fixture: web citations", "internet": True, "rows": [
        user("Compare German records in the captured pages and cite their text."),
        tool("web_search", {"queries": ["captured sources"]},
             {"results": [{"url": page["url"], "title": page["title"]} for page in pages]}),
        answer("Earlier draft text with source URLs."),
        {"role": "nag", "tool_name": "citation_check", "content": "Read and cite each source."},
        tool("read_page", {"urls": [page["url"] for page in pages]}, {"pages": pages}),
        tool("cite_pages", {"pages": [{"url": page["url"], "terms": ["Știință"]}
                                     for page in pages]}, {"citations": refs, "errors": []}),
        answer("The first page contains the exact source text **[W1]**. "
               "The second page contains another passage *[W2]*.\n\n"
               "Both sources support this later claim [W1, W2].\n\n"
               "| Source | Claim |\n| --- | --- |\n"
               "| First | Table claim one [W1]. |\n"
               "| Second | Table claim two [W2]. |\n\nGerman records mention Germany.") | {"usage": {
                   "follow_up_prompts": ["Compare the source passages.", "Find related documents.", "Explain the third source."],
                   "context_tokens": 48000, "peak_context_tokens": 49000, "context_window": 262144}},
    ], "artifacts": stored}


def policy(_name: str, _username: str) -> dict:
    """A turn with the rows that the worker's chat checks write: a skill read and a page read
    that a check started, a search that repeats an identical search of the same reply, and
    the note of a check. The two kinds of row carry `origin` and `shared_from` in
    `usage_json`, as `steps._write_tool_result` writes them."""
    queries = ["ADB-BUTINACA court case Germany"]
    results = {"success": True, "queries": queries, "results": [
        {"title": "Court ruling on synthetic cannabinoids", "q": [0],
         "url": "https://example.org/ruling", "display_url": "example.org/ruling",
         "snippet": "The regional court ruled on the trade in ADB-BUTINACA.",
         "sources": ["brave"]}], "error": None}
    read = {"pages": [{"url": "https://example.org/ruling", "status": "ok",
                       "title": "Court ruling on synthetic cannabinoids",
                       "text": "The regional court ruled on the trade in ADB-BUTINACA."}]}
    skill_row = tool("read_skill", {"name": "web_research"}, "Skill `web_research`.\n\nThe method.")
    skill_row["usage_json"] = {"origin": "policy"}
    shared_row = tool("web_search", {"queries": queries},
                      "This call repeats call call-1-0 of the same reply. Its result is above.")
    shared_row["usage_json"] = {"origin": "model", "shared_from": "call-1-0"}
    page_row = tool("read_page", {"urls": ["https://example.org/ruling"]}, read)
    page_row["usage_json"] = {"origin": "policy"}
    return {"title": "Browser fixture: chat checks", "internet": True, "rows": [
        user("List court cases in Germany about ADB-BUTINACA."),
        skill_row,
        tool("web_search", {"queries": queries}, results),
        shared_row,
        page_row,
        {"role": "nag", "tool_name": "control_note",
         "content": "You read one page while other search results are unread."},
        answer("One regional court ruled on the trade in ADB-BUTINACA."),
    ]}


def compaction(_name: str, _username: str) -> dict:
    record = ("[Summary of earlier steps. Code wrote the lists of searches, documents, pages, "
              "continuations and citation labels. A model wrote the rest from the steps it "
              "replaces. The full steps are in the transcript. Read a source again before you "
              "quote it.]\n\n## Searches that found documents\n"
              '- search_collections ["\\"energy density\\"", "erg/cm3"]: 1 document\n\n'
              f"## Documents read\n- {COLLECTION}/{DOC_HASH} {DOC_PATH} page 1\n\n"
              "## Findings\nThe unit table gives energy density as 1 erg/cm3 = 10^-1 J/m3.\n")
    line = {"state": "done", "tokens_before": 218306, "target": 69905, "parts": 1,
            "tokens_after": 67636, "steps_summarised": 2, "target_reached": True,
            "record": record}
    return {"title": "Browser fixture: compacted context", "rows": [
        user("Which testdata document gives the energy density conversion?"),
        search_row(),
        {"role": "compaction", "content": json.dumps(line)},
        tool("read_documents",
             {"collectionname": COLLECTION, "file_hash": [DOC_SHORT], "page": 1},
             {"items": [{"collectionname": COLLECTION, "file_hash": DOC_SHORT, "page": 1,
                         "min_page": 1, "max_page": 1, "path": DOC_PATH, "text": PAGE_TEXT}]},
             doc_ref(page_id=1)),
        answer("The sample document gives the conversion in its unit table."),
    ]}


def failures(_name: str, _username: str) -> dict:
    """One successful search, then failed calls of each card kind: a search whose failed
    payload still holds `items: []`, a read, a tool with no card of its own, a refused and
    a failed browser action, and a web search error. Three web searches return results with
    zero, one and two engines in `no_results_from`."""
    def web_results(queries: list[str], empty: list[str]) -> dict:
        return {"success": True, "queries": queries, "no_results_from": empty, "results": [
            {"title": "Unit conversion table", "q": [0], "url": "https://example.org/units",
             "display_url": "example.org/units", "snippet": "1 erg/cm3 = 10^-1 J/m3.",
             "sources": ["duckduckgo"]}], "error": None}
    return {"title": "Browser fixture: failed tool calls", "internet": True, "rows": [
        user("Find the energy density conversion on the web and in the testdata collection."),
        search_row(),
        tool("search_collections", {"collectionname": COLLECTION, "queries": ["erg"]},
             {"success": False, "error": "the query has no search terms after stop words", "items": []}),
        tool("read_documents", {"collectionname": COLLECTION, "file_hash": ["0000000000000000"]},
             {"success": False, "error": "no document has the hash 0000000000000000"}),
        tool("whois_lookup", {"domains": ["example.org"]},
             {"success": False, "error": "the whois server did not answer"}),
        tool("browser_navigate", {"url": "http://clickhouse:8123"},
             {"success": False, "error": "refused: 'clickhouse' is an internal service and must not be fetched"}),
        tool("browser_click", {"element": "Accept cookies"},
             ["Error: locator.click: Timeout 5000ms exceeded."]),
        tool("web_search", {"queries": ["energy density erg"]},
             {"success": False, "query": "energy density erg", "error": "upstream timeout"}),
        tool("web_search", {"queries": ["erg to joule"]}, web_results(["erg to joule"], [])),
        tool("web_search", {"queries": ["erg per cubic centimetre"]},
             web_results(["erg per cubic centimetre"], ["brave"])),
        tool("web_search", {"queries": ["energy density units"]},
             web_results(["energy density units"], ["brave", "mojeek"])),
        answer("The unit table gives energy density as 1 erg/cm3 = 10^-1 J/m3."),
    ]}


def captures(name: str, username: str) -> dict:
    """Two `read_page` results. The first kept two page screenshots for the person and sent
    none to the model, as `model_images` `on_demand` stores them in `capture_refs`. The
    second sent one screenshot to the model in `image_refs`. Each screenshot is a
    `page_capture` artifact with a WebP thumbnail."""
    shots = []
    for number in (1, 2, 3):
        url = f"https://example.org/capture-{number}"
        title = f"Captured source {number}"
        artifact_id = fixture_uuid(name, username, f"capture-{number}")
        shots.append((artifact_id, url, title))
    refs = [{"kind": "capture", "artifact_id": artifact_id, "label": f"{title} ({url})",
             "width": 320, "height": 180} for artifact_id, url, title in shots]
    pages = [{"url": url, "title": title, "text": f"{title} contains the source text.",
              "blocked": False, "error": None} for _, url, title in shots]
    kept = tool("read_page", {"urls": [pages[0]["url"], pages[1]["url"]]}, {"pages": pages[:2]})
    kept["usage_json"] = {"capture_refs": refs[:2]}
    sent = tool("read_page", {"urls": [pages[2]["url"]]}, {"pages": pages[2:]})
    sent["usage_json"] = {"image_refs": refs[2:]}
    return {"title": "Browser fixture: kept page screenshots", "internet": True, "rows": [
        user("Read the three captured sources."),
        kept,
        sent,
        answer("The three captured sources contain the source text."),
    ], "captures": shots}


def question(name: str, username: str) -> dict:
    text = "Which period of the unit tables do you want the research to cover?"
    options = ["Tables from 2007", "All tables"]
    return {"title": "Browser fixture: chat question", "rows": [
        user("Research the unit tables in the testdata collection."),
        tool("ask_user", {"question": text, "options": options},
             {"success": True, "asked": True, "question": text, "options": options}),
        answer(text),
    ]}








FIXTURES = {
    "cards": cards,
    "entities": entities,
    "read_more": read_more,
    "todo": todo,
    "todo_history": todo_history,
    "web": web,
    "web_citations": web_citations,
    "web_versions": lambda name, username: web_citations(name, username, shared_versions=True),
    "compaction": compaction,
    "question": question,
    "policy": policy,
    "captures": captures,
    "failures": failures,
}


def write_fixture(client, name: str, username: str, group: str, now: datetime) -> str:
    from database.clickhouse import insert_durable

    spec = FIXTURES[name](name, username)
    sid = session_id(name, username)
    turn = fixture_uuid(name, username, "turn")
    insert_durable(client, "chat_sessions", [[
        sid, username, spec["title"], [COLLECTION], "", int(spec.get("internet", False)),
        1, now, now, 0, group,
    ]], column_names=["session_id", "username", "title", "collections", "summary",
                      "use_internet_tools", "options_locked", "created_at",
                      "updated_at", "is_deleted", "owner_group"])
    rows = []
    for seq, row in enumerate(spec["rows"]):
        rows.append([
            sid, username, seq, row["role"], row.get("content", ""), row.get("tool_name", ""),
            row.get("tool_input", ""), row.get("tool_output", ""), row.get("doc_refs", ""),
            now, now, now, turn,
            row.get("usage", {}).get("context_tokens", 0), row.get("usage", {}).get("peak_context_tokens", 0),
            row.get("usage", {}).get("context_window", 0), row.get("reasoning", ""),
            json.dumps({"citation_status": "cited" if any(handle in row.get("content", "") for handle in ("[D1]", "[W1]")) else "none",
                        "tool_scope": "documents_and_web" if spec.get("internet") else "documents_only", **row.get("usage", {})})
            if row["role"] == "assistant" else json.dumps(row.get("usage_json") or {}),
        ])
    insert_durable(client, "chat_messages", rows, column_names=[
        "session_id", "username", "seq", "role", "content", "tool_name", "tool_input",
        "tool_output", "doc_refs", "created_ms", "created_at", "updated_at", "message_uuid", "context_tokens", "peak_context_tokens", "context_window", "reasoning", "usage_json"])
    for version, goal, items in spec.get("todos", []):
        insert_durable(client, "chat_todos", [[sid, username, version, goal, json.dumps(items), now]],
                       column_names=["session_id", "username", "version", "goal", "items",
                                     "updated_at"])
    for artifact_id, kind, tool_name, title, detail in spec.get("artifacts", []):
        write_artifact(client, sid, username, artifact_id, kind, tool_name, title, detail, now)
    for position, (artifact_id, url, title) in enumerate(spec.get("captures", [])):
        write_capture(client, sid, username, artifact_id, url, title, position, now)
    return sid


def write_artifact(client, sid, username, artifact_id, kind, tool_name, title, detail, now):
    from database import s3
    from database.clickhouse import insert_durable

    data = json.dumps(detail).encode()
    key = f"derived/chat-artifacts/{sid}/{artifact_id}/body.json"
    store = s3.get_s3_client()
    if not store.bucket_exists(s3.SYSTEM_BUCKET):
        store.make_bucket(s3.SYSTEM_BUCKET)
    store.put_object(s3.SYSTEM_BUCKET, key, io.BytesIO(data), length=len(data),
                     content_type="application/json")
    insert_durable(client, "chat_artifacts", [[
        artifact_id, sid, username, kind, tool_name, title, key, len(data), "ok",
        hashlib.sha256(data).hexdigest(), artifact_id, now, now, 0,
    ]], column_names=["artifact_id", "session_id", "username", "kind", "tool_name", "title",
                      "body_key", "body_bytes", "status", "body_sha256", "idempotency_key",
                      "created_at", "updated_at", "is_deleted"])




#: The thumbnail colour of each captured page, so the three screenshots differ.
CAPTURE_COLOURS = [(37, 99, 235), (22, 163, 74), (217, 119, 6)]


def write_capture(client, sid, username, artifact_id, url, title, position, now):
    """One `page_capture` artifact with a WebP thumbnail, as the browser server stores a
    page screenshot. The website serves it at `/_chat_artifact/{id}/thumb.webp`."""
    from PIL import Image, ImageDraw
    from database import s3
    from database.clickhouse import insert_durable

    image = Image.new("RGB", (320, 180), CAPTURE_COLOURS[position % len(CAPTURE_COLOURS)])
    ImageDraw.Draw(image).text((16, 16), title, fill=(255, 255, 255))
    buffer = io.BytesIO()
    image.save(buffer, "WEBP")
    data = buffer.getvalue()
    key = f"derived/chat-artifacts/{sid}/{artifact_id}/thumb.webp"
    store = s3.get_s3_client()
    if not store.bucket_exists(s3.SYSTEM_BUCKET):
        store.make_bucket(s3.SYSTEM_BUCKET)
    store.put_object(s3.SYSTEM_BUCKET, key, io.BytesIO(data), length=len(data),
                     content_type="image/webp")
    insert_durable(client, "chat_artifacts", [[
        artifact_id, sid, username, "page_capture", "read_page", url, title, key, len(data),
        "ok", artifact_id, now, now, 0,
    ]], column_names=["artifact_id", "session_id", "username", "kind", "tool_name", "url",
                      "title", "thumb_key", "thumb_bytes", "status", "idempotency_key",
                      "created_at", "updated_at", "is_deleted"])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--username", required=True,
                        help="the account that the screenshot run signs in as")
    parser.add_argument("--group", default="",
                        help="the group of the sessions, default the first stored group of the user")
    parser.add_argument("--only", default="",
                        help="comma-separated fixture names, default every name")
    args = parser.parse_args()
    names = [n for n in args.only.split(",") if n] or list(FIXTURES)
    unknown = [n for n in names if n not in FIXTURES]
    if unknown:
        print(f"unknown fixture names: {', '.join(unknown)}", file=sys.stderr)
        return 2

    from database.clickhouse import collection_db_name, get_global_client

    now = FIXTURE_TIME
    with get_global_client() as client:
        # The rows name one document of the test data. A stack without it still renders
        # the cards, but a link from a card opens no document, so the run says so.
        present = client.query(
            # The database prefix depends on the installation, for example a k3s zone.
            f"SELECT count() FROM {collection_db_name(COLLECTION)}.vfs_files FINAL "
            "WHERE hash = {h:String} AND is_deleted = 0", parameters={"h": DOC_HASH},
        ).result_rows[0][0] if client.query(
            "SELECT count() FROM collections FINAL WHERE collectionname = {c:String} "
            "AND is_deleted = 0", parameters={"c": COLLECTION}).result_rows[0][0] else 0
        if not present:
            print(f"warning: the {COLLECTION} collection has no document {DOC_PATH}",
                  file=sys.stderr)
        # A chat belongs to a group, and only its members read it.
        group = args.group or next(iter(row[0] for row in client.query(
            "SELECT groupname FROM user_group_membership FINAL WHERE username = {u:String} "
            "AND is_deleted = 0 ORDER BY groupname LIMIT 1", parameters={"u": args.username}).result_rows), "")
        if not group:
            print(f"{args.username} is in no group. Add the user to a group, or name one with --group.",
                  file=sys.stderr)
            return 2
        result = {name: write_fixture(client, name, args.username, group, now) for name in names}
        stored = {row[0] for row in client.query(
            "SELECT session_id FROM chat_sessions FINAL WHERE username = {u:String} "
            "AND session_id IN {s:Array(String)} AND is_deleted = 0",
            parameters={"u": args.username, "s": list(result.values())}).result_rows}
    deleted = sorted(name for name, sid in result.items() if sid not in stored)
    if deleted:
        print(f"deleted fixture sessions: {', '.join(deleted)}", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
