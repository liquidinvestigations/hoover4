# Chat and agents

The chat turn end to end: what is fixed when a conversation starts, which agent answers,
how an answer streams back, how citations work, and what the admin views over it show.

The agents themselves and their tools are [main_services/agents/README.md](../../main_services/agents/README.md); the pipeline's
durable research path is [main_services/processing/tasks/P_agent/](../../main_services/processing/tasks/P_agent).

## Contents

- [A chat belongs to a group.](#a-chat-belongs-to-a-group)
- [Internet access stays fixed for a conversation.](#internet-access-stays-fixed-for-a-conversation)
- [A pasted Hoover link becomes a reference.](#a-pasted-hoover-link-becomes-a-reference)
- [Agents read earlier chats and boards.](#agents-read-earlier-chats-and-boards)
- [Agents read the manuals.](#agents-read-the-manuals)
- [Reaching the agents](#reaching-the-agents)
- [Run sources](#run-sources)
- [Citations, and why they are not the search cards](#citations)
- [Reports and workspace files](#reports-and-workspace-files)
- [Chat checks](#chat-checks)
- [Streaming a turn](#streaming-a-turn)
- [Timeouts and retries](#timeouts-and-retries)
- [Naming a conversation](#naming-a-conversation)
- [Admin: live chats](#admin-live-chats)
- [Admin: the inline SVG charts](#admin-the-inline-svg-charts)
- [Language-model access](#language-model-access)
- [Allocating a message sequence](#allocating-a-message-sequence)
- [Tool-event payload shapes](#tool-rows)
- [Images in tool results](#images-in-tool-results)

Routes (see [website/frontend/src/routes.rs](../../website/frontend/src/routes.rs)):

- `/ai_chat`, homepage ("What are you researching?") with recent-session cards, the group picker and composer, and the board overview with a "Boards list" link
- `/ai_chat/history?q&group&mine&boards&sort&page`, the conversation history of the groups of
  the person, 25 chats on a page ([common/src/item_list.rs](../../website/common/src/item_list.rs)).
  `q` keeps the chats whose title or summary holds the text, with no regard to case, and the rows
  mark each match. `group` keeps one group, `mine=1` keeps the chats that the person started,
  `boards=1` adds the explore chats of the boards, and `sort=oldest` puts the oldest last
  activity first. A chat with an open run, whose run row changed in the last 15 minutes, shows a
  "Running" chip in place of its delete button.
- `/ai_chat/boards?q&group&sort&page`, the board list of the groups of the person
- `/ai_chat/c/:session_id/:selected_result_hash/:doc_viewer_state`, transcript + document preview (60/40)

Storage lives in the global ClickHouse database: `chat_sessions` (migration `00011`) and
`chat_messages` (`00012`), plus `chat_message_stream` (`00018`) for in-flight output and
`chat_workspace_files` and `chat_workspace_receipts` (`00048`) for workspace files. The
tool payload columns (`tool_input` / `tool_output` / `doc_refs` / `created_ms` /
`agent_duration_ms`), `retry_errors`, the per-message `model`, the session `summary` and
the frozen option flags are all declared in those two `CREATE TABLE`s. The migration set
is collapsed, so do not look for them in `ALTER` files of their own.

`retry_errors` is written by nothing today: retries are Temporal's and it does not report
a per-attempt error to the row's writer. The column and the disclosure that renders it are
kept because a future writer would want exactly that shape, and an empty column renders
nothing.

## A chat belongs to a group.

Every chat belongs to one group (`chat_sessions.owner_group`, migration `00055`). The rule is
in [auth/item_access.rs](../../website/backend/src/auth/item_access.rs), and the boards use the
same rule ([Boards.md](Boards.md#groups-of-boards)).

- A person reads a chat when they are a member of its group. A stored membership in
  `user_group_membership` and a group of the current request both count. Every member continues the chat,
  stops its turn and changes its collections. A person outside the group gets "not found",
  administrators too. The chat list and the history show the chats of the groups of the person.
- Only the creator and administrators delete a chat. Another member gets 403.
- The homepage composer has a group picker. It lists the groups of the person that can hold AI
  chats and boards (`user_groups.ai_enabled`, migration `00058`). With no group to select, the
  composer does not send. The server refuses a group of which the person is not a member, and a
  group without the flag.
- An administrator sets the flag on the admin page of a group. No other process sets it. A new
  installation gives it to `user` only: migration `00058` sets it for `user` and `admin`, and
  migration `00059` turns it off once for `admin`, also when `admin` owns chats or boards. Those
  items stay readable and their members continue them. On the admin page the flag goes off only
  for a group that owns no chat and no board. Otherwise the server refuses the change and names
  the counts. The explore chats of a board are not counted, because the board deletes them.
- A header sync creates a missing group with the flag off and leaves an existing group as it is.
  Every group write holds the lock of its group from its read to its insert, and writes a version
  above every stored version of the group ([db_auth/groups.rs](../../website/backend/src/db_auth/groups.rs)).
- The collections of a chat are collections that its group can read. A group reads its granted
  collections and the public collections. A new chat gets every collection that the group
  and the creator can both read. The server refuses a collection outside that set. A turn uses
  the collections of the chat that the group and the sender can both read at that time.
- `chat_sessions.username` is the creator. It stays the storage key of the messages, stream
  rows, runs, artifacts and workspace files of the chat. A turn of another member writes under
  the creator's name. The agent runs with the identity of the creator, so its tools also apply
  the live permission of the creator.
- An artifact or a workspace file of a chat is readable by the members of its group and by
  administrators.
- Every writer of `chat_sessions` writes the whole row, so every writer carries `owner_group`.
  A row without it has the empty group, which has no member.

Migration `00055_item_groups.sql` deleted every chat from before the groups. It wrote a
tombstone row for each chat, so the daily artifact sweeper (`SweepChatArtifacts`) removes the
artifacts, and deleted the other rows of the chat.

## Internet access stays fixed for a conversation.

The first message stores `use_internet_tools` and locks the session options.
The composer then shows the stored option above the transcript.
The internet option defaults to on.

## A pasted Hoover link becomes a reference.

A reference is a Hoover link that a person pasted into a text that goes to a model
([CONTEXT.md](../../CONTEXT.md)). The chat composer and every text input of the boards
([Boards.md](Boards.md#references-in-board-texts)) take references.

- One parser reads every address that names an item
  ([common/src/links.rs](../../website/common/src/links.rs), `parse_link`). The items are a
  search, a document, the file browser pages, a folder, an email graph, a chat, a board and a
  section of a manual (`/docs#slug`, `/docs/admin#slug`).
  The parser reads only the segments that name the item and skips the viewer segments. A test
  in [routes.rs](../../website/frontend/src/routes.rs) builds each `Route` and parses it.
  `UrlParam`, the CBOR and base64 form of a typed segment, is in `common`.
- `HooverLink::tool_call` gives the tool and the arguments that read the item. The facet
  values of a search address are term ids. `search_collections` accepts a term id as a
  decimal string. The `note` of the reference names a facet or a range that the tool cannot
  express.

The table gives the tool of each item.

| Item | Tool |
|---|---|
| Search | `search_collections` |
| Document | `read_documents` |
| Folder | `folder_list` |
| Collection page | `folder_overview` |
| Storage page | `list_collections` |
| Email graph | `doc_email` |
| Chat | `read_chat` |
| Board | `read_board` |
| Manual section | `read_manual` |

- The input (`ReferenceInput`,
  [reference_input.rs](../../website/frontend/src/components/chat_components/reference_input.rs)
  and `assets/reference-input.js`) is a `contenteditable` element. A paste puts the text at
  the caret. A link of this origin or a path that starts with `/` waits as a link part. The
  server function `resolve_references` then checks it. A link that the person can read becomes
  a chip with its number, its label and an X that removes it. Other links stay text.
  Edits reach the form while resolution waits. Submission uses the current draft, with unresolved links as text.
- The label is the search text, the file name, the folder path, the collection name, or the
  title of the chat or the board. The read rule is the rule of the page that the link opens.
  A chat and a board use the group rule of `auth::item_access`.
- The value is a `RichText`, the text with `[R1]` or `[R2]` at each chip and the references
  (`ChatReference`). The send resolves every reference again from its `url`
  ([api/links.rs](../../website/backend/src/api/links.rs), `resolve_rich_text`). A request
  body therefore cannot set a label or a tool call. An old body that sends a string decodes
  as a text without references.
- The user row stores the references in `chat_messages.references_json` (migration `00056`).
  The transcript shows each stored reference as a chip that opens the link.
- `open_run` gives the model the text and one `References:` block
  ([P_agent/link_references.py](../../main_services/processing/tasks/P_agent/link_references.py)).
  The block has one JSON line for each reference that the text names, with its handle, kind,
  label, tool and arguments. The board prompts use the same formatter. The system prompt
  says in one sentence what a marker means.
- A marker is not a citation handle. The citation checks read `[Dn]`, `[Wn]`, `[Cn]` and `[Bn]` only.

The agent tool `parse_link(urls)` reads a Hoover link that the model finds in a message or
a page. It is in the pack `hoover`, which no source removes. The collection server serves it
through the website route `POST /api/agent/v1/links/parse`. The route applies the parser and
the read rule of the input, limited to the collections of the run. A run without collections
reads no dataset item, and it still reads chats and boards by the group rule. The route reads
a link of any host by its path, because the website has no record of the address that the
person used.

## Agents read earlier chats and boards.

The pack `hoover` holds four tools for the chats and the boards that the person can read.
The collection server serves them through website agent routes
([api/agent/items.rs](../../website/backend/src/api/agent/items.rs)).

| Tool | Route | Result |
|---|---|---|
| `list_chats_and_boards(query, kind, page)` | `chats/list`, `boards/list` | The chats and the boards of the group of the chat of the run, newest first, 20 on a page. `query` keeps the items whose title or summary hold every word. The explore chats of the boards are not in the list. |
| `read_chat(session_id, page)` | `chats/read` | The questions and final answers of one chat, five turns on a page, with the sources of the handles of each answer. Tool rows are left out. An answer that shows a report has the report text. |
| `read_board(board_id, node)` | `boards/read` | The background, goals, accepted answers and findings of one board. `node` adds one node with its citations. |
| `cite_chats_and_boards(items)` | `chats/list`, `boards/list` with `ids` | A handle for each chat (`[Cn]`) and board (`[Bn]`) that the person reads. |

The routes apply the group rule of the pages (`auth::item_access`). The agent runs as the
creator of the chat (see [A chat belongs to a group.](#a-chat-belongs-to-a-group)), and every
member of the group can send a turn. The routes therefore also limit a run to the items of
the group of its chat. The collection server forwards `x-hoover4-chat-session`, and the website
reads that chat under the user of the run (`item_access::run_group`). A run without the
header, or with a chat that its user did not create, reads no chat and no board. A read of
an item outside the group of the run is 403, and a read of an item that does not exist is
404. The 403 text names no group. `links/parse` gives no reference for a chat or board outside
that group, and a generic error for that link. The other links of the request keep their references.
The skill `earlier_work` tells the model to explain the group rule after a refusal and to stop
the retrieval of that item. `browser_navigate` refuses a target without a scheme, because
Playwright opens it as `https://` plus the value, so a Hoover path cannot reach the browser.

The texts of a read chat or board can hold the handles of that item. The routes write them as
labels in round brackets, `(D1)`, and list each one in `citations`. A model then does not copy
a handle that names another source in its own conversation. The skill `earlier_work` gives the
method: list, read, cite each item that the answer uses, and summarise.

The collection server stores each chat or board handle as an artifact of kind `item_citation`
before it returns it
([item_citations.py](../../main_services/agents/collection_search_server/collection_search_server/item_citations.py)).
The numbers of a session start at 1 for each kind, and an item cited again keeps its handle.
The worker check, the workspace check and `markdown_text.rs` accept `[Cn]` and `[Bn]` like the
other handles. A chat card is the chat list card (`session_card.rs`), and a board card is the
board overview card with its graph thumbnail (`item_card.rs`). The page loads each card again
with the read rule of the person who reads the transcript. A card of an item that this person
cannot read shows a line that says so.

## Agents read the manuals.

The website image holds `docs/user-manual/`, and the server reads both manuals at start
([api/manual.rs](../../website/backend/src/api/manual.rs)). The page `/docs` shows the user
manual to every person. The page `/docs/admin` shows the administration manual to
administrators, and another person gets the not-found page. Each heading has its GitHub
anchor, so `/docs#4-search` opens the section that `User_Manual.md#4-search` opens on
GitHub. The page HTML comes from `pulldown-cmark` with the raw HTML of the manuals, because
the Markdown is part of the image. No model output reaches this renderer. The images go
through the route `/_manual/img/…` and `/_manual/crops/…`.

The pack `hoover` holds `search_manual(query)` and `read_manual(section, manual)`. They call
the agent routes `manual/search` and `manual/read`. Only an administrator caller reads the
administration manual, and only in a chat of an administrator group (`HOOVER4_ADMIN_GROUPS`),
whose members are all administrators (`item_access::run_manual_reader`). Each section result holds its link, such as `/docs#4-search`. The skill
`using_hoover` gives the method. The agent reads the manual before it answers a question about
the use of Hoover, and it answers in the agent language. It links each section that it uses as
a Markdown link. A manual section gets no citation handle. The chat renderer shows a Markdown
link to `/docs` as a link, as it does for a web address. A pasted `/docs#slug` link becomes a
reference whose tool call is `read_manual`.

## Reaching the agents

The worker selects the agent from the stored internet option.
It sends turns with internet tools to the full research agent.
It sends other turns to the internal search agent.
The agent service names remain unchanged.

Every turn runs on one model, `LLM_MODEL`, which [deploy.py](../../deploy.py) renders from
its model-server constants. No page and no `server_settings` key chooses another model. The
worker ([tasks/llm_endpoints.py](../../main_services/processing/tasks/llm_endpoints.py)) and the agent services
([research_agent/endpoints.py](../../main_services/agents/research_agent/research_agent/endpoints.py)) send every model call to
`LLM_BASE_URL`: agent turns, titles, summaries, follow-up suggestions, board labels, board
assessments and the call that classifies a board finding. The server keeps one paged KV cache for every request,
so a short call does not remove the cached prefix of a conversation. The worker gives an
error for a turn when `LLM_MODEL` is empty, and the agent service does not insert a model id
of its own.

**`llm_models.supports_tools` is `0` for every row**, and nothing populates it, so nothing
checks that a model chosen here can call tools at all. Choosing one that cannot produces a
turn that answers without ever searching, which reads as a bad answer rather than as a
misconfiguration.

## Run sources

A run has a set of sources, and the sources decide which tool packs bind
([agent_common/tool_packs.py](../../main_services/agents/agent_common/agent_common/tool_packs.py), `SOURCE_PACKS`).

| Source | Condition | Packs |
|---|---|---|
| `documents` | The ACL of the run holds at least one collection. | `collections` |
| `web` | The agent of the run lists `web_search`. Only the full research agent connects the web servers. | `web`, `browser` |

The other packs need no source. The `hoover` pack (`parse_link`) binds in every run of the
configured packs, also a run without collections. Both agent services connect to the
collection server for every run, with or without internet tools (`MCP_SERVERS`,
`FULL_RESEARCH_MCP_SERVERS` in `deploy.py`), so the tool is present.

`_create_context` ([research_agent/agent.py](../../main_services/agents/research_agent/research_agent/agent.py)) computes the sources and binds `run_tools`.
These are the configured packs less the packs of each absent source. An empty ACL means no
document source. It is never widened to every permitted collection, so a run without
collections binds no collection tool. The role line, the role text, the listed skills and the
callable tools come from the same snapshot. A skill whose tools are all in an absent pack is
not listed. The role text of a run without collections says that it reads no collection. A
run without collections and without the web gets no instruction to search a source. Only a
chat can have neither source, when the person has no readable collection and the deployment
has no internet tools. The ACL headers do not change. The collection server still refuses a
call with an empty ACL.

The skill `citation` holds the document citation protocol, and it is listed only with
`cite_documents`. The skill `web_research` holds the web citation protocol. Both include the
failure rules of one partial, `skills/partials/citation_failures.j2`. The chat checks load
`citation` on the first successful document read of the turn (`first_document_read`). They
load `web_research` on the first successful page read (`first_page_read`), on a successful web
search of the model, and on a page read that needs recovery. A configured definition can
still name `first_read`. It then loads `citation` on the first read of either kind, and
`web_research` still loads on the first page read.

## Citations

`cite_documents` identifies the documents that support the answer.
Search cards show the search results inside tool groups.
Citation cards appear at their references in the answer.
Tables show each source card after its cited row.
Document cards contain the matching source excerpt.
The search-term line links to the originating query with the cited document selected.
The line is absent when stored traces cannot identify that query.

Each citation carries a handle (`[D1]`, `[D2]`) allocated per chat **session** by the
collection-search MCP server, so a handle from the first turn still resolves in the ninth.
The server stores each new handle as an artifact before it returns it, so a restart of the
server keeps the numbering. A quote that is not in
the text stays unverified, and the result gives an exact passage of the text near it.
The quote check compares words only, so punctuation and mail reply markers do not affect it,
and a quote with small gaps verifies as the source span that holds its words.

Cited claims go into a workspace report (see [Reports and workspace files](#reports-and-workspace-files)).
The workspace tools check each handle of a report before they store it. No harness round
asks the model to repeat an answer. The prompt and the `citation` skill ask the model to cite
each document that an answer names, lists or describes, because a path, a file hash or a
title does not open the document. No check after the answer finds a named document without a
handle. Each answer stores its citation status and tool scope in
its usage metadata. The status of a report answer describes the report version. The status
of a chat answer without a report is `invalid` when a handle does not resolve or names two
documents, and the check uses the citation results of the current and earlier turns. Earlier
turns can hold citation repair notes and replaced answers, and the transcript still shows
them.

`read_page` stores successful Markdown under the owner and chat session.
`cite_pages` verifies exact supporting terms against that captured text.
Its `[Wn]` handles identify source versions and survive browser service replacement.
A capture records the requested URL and the final URL after redirects as its aliases.
A citation of either URL resolves to the same capture, version and PDF window, and gets its handle.
An alias that names captures of different versions needs the version, so no other source is cited.
Unread pages and absent terms return individual errors.
Case differences return literal source terms for an explicit retry.
The failed call allocates no handle and keeps exact matching unchanged.
Web cards show linked titles, domains, and source quotes.
They open the captured Markdown in a side pane with exact find and match navigation.
The preview and find state survive URL reload.
The existing artifact access check protects captured text.
Bounded web read and citation results remain complete in the stored transcript.

The worker stores the typed evidence of each tool result beside it: the reads with their
spans, failed items, citations, notes, and artifacts.
Table row windows and cell text count as document reads. Table metadata and search results
count as discovery. A page find with no match does not count as a content read. The read
record keeps its source version and unread continuation when the page gives them.
`markdown_text.rs` renders bare document, web, chat and board handles as controls that scroll to their cards.
Repeated references resolve beside their claim within the answer.
A Markdown link remains a link.
A bracket after a backslash, such as `\[D9]`, and a bracket in a code span are text.
Superseded answers of earlier turns remain inside collapsed tool groups.

**A quote that does not verify is shown, marked, never dropped.** A model that stops citing
is a worse outcome than a citation the reader can see is unverified.

De-duplication of document cards is **within a group and never across one**. A search card
and a citation card for the same document are two different statements about it, and
collapsing them would hide that the agent chose one of the things it found.

## Reports and workspace files

The agent writes each requested report, list, table or draft, and each answer with citations,
as a text file in the workspace of the conversation. The `report` skill of the research agent
holds the rule, and the system prompt of every run holds its routing text, so compaction
cannot remove it. An ordinary question that needs no citation and no document gets a chat
answer. A request to find documents is a request for a list.

The session tool server serves three file tools, with the names of the Hermes agent file
tools. `read_file` reads a file with a `N|` line gutter, or lists the files. `write_file`
creates or replaces a whole file, and an existing file needs `expected_version`, the version
that the agent read. `patch_file` replaces one region through the matcher of the Hermes agent file tools, which reports the
strategy that matched, refuses an ambiguous match, and shows the closest lines when nothing
matches. A patch whose new text is already present succeeds and stores nothing.
The same server serves `update_plan`, which sets the plan of the conversation: the goal and
the whole step list with the status of each step. It writes no file.

Every write and patch of a session goes through one workflow, `WorkspaceWriter`, with the id
`workspace-<session id>` on `chat-queue`. ClickHouse has no compare-and-write, so the one
writer is what makes two writes with the same expected version fail. The tool server sends
the command with signal-with-start and reads the receipt of its operation id. The operation
id is the idempotency key of the tool call (`X-Hoover4-Idempotency-Key`), so a retried call
returns the stored result and changes the file once. The writer checks each handle of the
candidate against the successful citation results of the session. A handle that no result
gives, that names two sources, or whose quote did not verify gives a finding, and the file
does not change. The check does not show that a claim follows from its source.

```mermaid
flowchart TD
    accTitle: The report of a turn
    accDescr: The agent writes a file through the session writer. A checked version is stored. A successful finish_with_report call selects a stored version as the answer and ends the turn. Without that call the turn ends with a chat answer and shows no file.
    A[Agent calls write_file or patch_file] --> B[WorkspaceWriter checks version, gutter and handles]
    B -->|finding| C[Tool result with findings, file unchanged]
    C --> A
    B -->|valid| D[Immutable version and receipt in ClickHouse]
    D --> A
    A --> E{finish_with_report}
    E -->|version exists| F[publish_report pins the selected versions, the turn ends]
    E -->|error| A
    A -->|reply with no call| G[Ordinary chat answer, no file shown]
```

A write or a patch saves a version and selects nothing. The agent shows a report with
`finish_with_report`, which takes the `name` and `version` of the primary report, an optional
`message` for the chat text, and optional `additional` versions for a request with several
files. The tool server reads each version in the scope of the caller's session, and a missing
version is a tool error that leaves the turn open. `AgentRun` runs the finish call after
every other call of its reply. The agent service refuses every call of a reply whose finish
call is not its last call, or that holds two finish calls, so no call of that reply changes
state. After a successful finish call, `publish_report` writes the answer row with no model
step, no policy hook and no policy batch. The `ai` message of the call records the seq of the
answer, so a retry or a worker restart writes one answer at the same seq. The answer row
stores the name and version of the primary report (`report` in `usage_json`) and every
selected version, the primary report first (`reports`). A reply that ends without a finish
call is a chat answer with no file, on every turn. A later turn can show an unchanged earlier
version again. A step limit, a stop or a failure selects no file, and the saved files stay in
the workspace.

`open_run` records the presentation contract on the opening message of each turn
(`presentation` 2). A thread without the key is a turn of an earlier version. Its readers
keep the earlier rule: the last successful write or patch is the report, and the row lists
each written or changed file in the order of the first delivery, with the last version of
each. A retried call with the same call id counts once
([P_workspace/selection.py](../../main_services/processing/tasks/P_workspace/selection.py)). The transcript shows the report version as the answer with its citation
cards. The chat text of the answer shows muted under it. When the turn delivered two or more
files, a Files line under the answer has one button for each file version. A row without
`reports` shows its `report` only. A later edit of a file does not change an earlier answer.
A turn of the earlier contract that stopped before its answer, failed or was cancelled
stores its list on its ending row, and the transcript shows the list there. A stored turn of an earlier agent version that asked
the person a question shows the question with its options as plain text, and its files stay
in the workspace. A new turn cannot ask the person a question.

Each model step request holds the saved files of the session, read from storage by the
worker (`workspace_inventory`). The agent service adds their names, current versions and
sizes, and the `read_file` instructions, after the newest message of the model input
([workspace_state.py](../../main_services/agents/research_agent/research_agent/workspace_state.py)).
The list names at most 30 files, newest first, and says how to list the others. It is not
stored and no compaction summary holds it, so a summary that omits a file cannot remove the
file from the next request. The request size and the compaction plan count it with the fixed
input. A failed storage read fails the step, and Temporal sends it again.

A write whose text holds handles only inside code formatting, such as `` `[W1]` ``, links no
citation. The file is stored, and the result gets a note that names the handle and tells the
agent to write it without backticks. The Workspace
button of the conversation opens a read-only pane with the file list and the content of one
version. The pane state is in the URL. Deleting the conversation writes a tombstone for each
version and cancels the writer, and the writer refuses a command for a deleted session.

[database/chat_workspace.py](../../main_services/processing/database/chat_workspace.py) holds the storage and the read format.
[tasks/P_workspace/](../../main_services/processing/tasks/P_workspace) holds the write and patch rules, the handle check, the writer and the report selection.

## Chat checks

The worker runs chat checks at two events of a turn: the turn start and each completed tool
batch. The `control_event` activity runs them. `AgentRun` keeps the
order of model steps, tool calls and checks.

A definition lists the rules of a profile. Each rule names a handler, an event, a frequency
and its parameters. Handlers are trusted Python modules. The folder
[tasks/P_agent/control/handlers/](../../main_services/processing/tasks/P_agent/control/handlers) holds the built-in handlers. The `chat_control_dir` key of
`[main_services]` can add a read-only folder with more handlers and definitions. When a turn
starts, the worker stores a copy of its assets on the opening row of the run. The copy holds
the definition, the digest of each handler file, the rendered system prompt and the skill
texts. The turn uses that copy until it ends, so a later change affects new turns only.

These definitions are built in.

| Definition | Rules |
|---|---|
| `chat-deterministic` | Active in the repository for every profile. Skills load from the report trigger and from result facts. Web reads follow the search rank. Progress notes count operations only. No rule makes a model request. |
| `chat-null` | No rule. |

A deployment selects a definition with
[definitions/active.json](../../main_services/processing/tasks/P_agent/control/definitions/active.json) in the `chat_control_dir` folder.

A definition can set `model_images`. `attach` is the default and sends each named image to
the model. `on_demand` sends an image only for a document read. A page read keeps its
screenshots as capture references for the person, and the result tells the model that they
exist. The setting is part of the revision only when it is not the default, so the revision
of an older definition does not change.

The opening row of a run stores the structured task of the turn (`task` in `usage_json`)
when the user row has one. A board explore turn has one: the objective, the context, the
known facts, the scope and the expected output. Its agent language is the language of the
board, and the report of the turn becomes the board finding without a change
([Boards](Boards.md)). The checks read the task through `facts.task_of`. Each decision
records the digest of the task that it read.

For each event the worker stores one decision before it writes any row of it. A retry reads
the stored decision and writes the same rows at the same keys. An action is a note, a skill
load or a tool call. Skill loads and tool calls run as a policy batch before the next model
step. The batch uses the normal tool path and the permissions of the run. The transcript
labels each row of a policy batch.

The checks make no model request. They read the stored thread, the tool results and the
task record. A cancelled event stores no decision and writes no action row.

The system prompt holds the guidance that a model request of the checks gave before: the
search of the selected collections before the web, the search of each named person,
organisation or place, and the rules for a period, quotes, an order, a comparison and a
superlative.

The `chat-deterministic` definition has these rules:

- At the turn start, a task whose record requests a file loads the `report` skill: a
  deliverable that names a file, an output action such as "write a report", a file
  destination such as "in a short report", or a named output path such as
  "save it as notes.md". An input file name, a prohibited write, a report title and a
  question about the files of a folder load nothing, and the first workspace write loads
  the skill for another form. The active source restrictions of the task record go to the
  model as one note.
- The opening row of a chat turn records the task record of the turn in its control
  record (`control["task_state"]`, `task_state.py`), derived once when the turn is pinned.
  It holds the active objective, the amendments of later turns, and each source rule with
  its turn and status. It also holds the requested output groups with their names and
  exact counts. A continuation such as "Continue." keeps the objective and its
  unfinished outputs. A permission supersedes the restrictions that it conflicts with, and
  a later rule replaces an earlier rule of its subject. An explicit request to use a source
  suspends an earlier rule that forbids that source until the next new objective, and the
  rule then applies again. Only narrow forms count: the web as the place or the instrument
  of a search ("Search the web for ...", "Look it up online."), "use the web", a web address
  after an imperative verb or alone, or a search of a named collection. A request for the
  rest of the session, such as "From now on, use the web.", is a permission. A web word in a topic phrase, such as "emails about the online trading desk"
  or "the web server migration", and a negated source, such as "not the web", request
  nothing. A sentence with a search verb and a source word that gives no recognized rule or
  request leaves the record unresolved when a rule forbids that source. Another mention of
  a forbidden source also keeps the rule and leaves the record unresolved. A phrase such as
  "Never mind the documents" adds no restriction and leaves the record unresolved. A
  later permission or restriction supersedes a suspended rule. A cancellation removes the output
  that it identifies. An explicit new objective keeps the session rules and drops the
  earlier outputs. It names a new task, or asks its own question or research request after
  an optional courtesy word, and refers to no earlier work. A later message that the rules
  do not recognize, such as "Make the second one shorter.", becomes an amendment. The
  objective and its outputs stay, the record is unresolved, and it gives no completion
  evidence. The text task of an unresolved record shows that message first as its
  objective, and the earlier objective after it. Its report skill loads only for an output
  clause of that message. A singular count
  for each item of a set, such as "a report for each company", is no exact count. The text task (`control["task"]`) is derived from the record: the objective,
  the amendments, the active restrictions and the active permissions, without the
  sentences of superseded rules. The record reads earlier turns back to the
  newest stored record, at most 12 turns, and names an incomplete reconstruction. A board
  explore keeps its structured task as its record. An opening row without the record is
  read as a legacy task, which supports no completion evidence.
- No effort question or call quota applies.
- After a tool batch, a result that needs the table, email or citation method loads that
  skill. A successful web search of the model, the first successful page read, and a page
  read that failed or holds a cut page, a find result or a page without text, load
  `web_research`. A browser call of the
  model loads `browser_use`. A skill text that is still visible to the model is not loaded
  again, and a skill that the turn does not list is not loaded.
- After a web search batch of the model, the worker reads the unread result addresses in
  search-rank order. It uses one `read_page` call of at most six addresses.

## Streaming a turn

**Every turn is a Temporal workflow, and the website holds nothing open.** `send_message`
takes the session's **turn lock**, writes the user row, reserves the answer's `seq` as an
empty stream row, dispatches `AgentRun` to `chat-queue` and returns the transcript
*including* the submitted message. The start sends the ids of the turn and no text, and it
rejects a duplicate workflow id. Temporal answers a duplicate with HTTP 409, which the
website counts as started. The model call runs on `chat-model-queue`.
Each tool call runs on `agent-tool-queue`.
The worker stores the model thread and transcript rows in ClickHouse.
The page reads persisted rows through `chat_poll`.
When a turn ends, the page refreshes all its rows once.
This receives earlier tool results and citation metadata that incremental polling can miss.
The agent run sweep closes running rows whose workflows have ended.

The transcript reads the narration of each turn through `chat_turn_narration`.
It returns each `ai` row of the turn's threads with its text, its reasoning and the transcript seqs of its calls.
The text of a step with calls shows in gray above the card of its first call. A closed group shows its newest step text above its line.
The answer row holds the text of the final reply only. The plan prose of the round goes to the reasoning of the answer row, so it shows as narration beside the tool activity.
The page reads a finished turn once. It reads the running turn again at each new answer seq or changed tool row, so a reload recovers every finished step.
The reasoning view removes each narration text at its own position in the joined reasoning, and keeps a sentence of the reasoning that repeats it.


## Timeouts and retries

A turn is bounded twice, and the two bounds do different jobs.

**The activity** gets `start_to_close` 900 s and a 60-second heartbeat, much shorter than a
research run's 2 400 s and 10 minutes. A chat turn somebody is watching that has produced
nothing for a quarter of an hour is wedged, and failing it hands the answer slot back to
them.

**The heartbeat timeout and the stall window above are one pair.** The heartbeat timeout is
how long a dead worker goes unnoticed; the stall window is how long the page waits before
telling the user so. The page must never give up first: the interrupted marker's advice is
to ask again, and Temporal reschedules the activity on its own, so a page that gave up
early would earn the user the same answer twice from two workflows. 180 s against 60 s
leaves the reschedule 120 s to be noticed, picked up and write its first row. Both numbers
carry that reasoning where they are declared.

**The agent connection** is bounded by *silence*, not by duration: the worker's read
timeout is the longest gap between two bytes, and there is a separate absolute ceiling for
an agent that loops forever while still emitting events.

**A total-request timeout is the wrong bound for a streamed run**, and getting this wrong
is expensive to diagnose. A healthy internet-tools turn is a dozen provider calls at
50–120 s each; cutting it at a total makes the client report a body error whose message is
indistinguishable from a corrupt stream, while the agent, which never learns the reader
left, keeps working for another quarter of an hour and writes a full set of `ok = 1` rows
into `llm_call_events`. Log the error's whole cause chain and its timeout flag, never the
message alone.

### Retry classes

Temporal retries an activity. No code adds a message to the conversation to recover from a
failure of the infrastructure or of the model's output format. An activity raises a
transport failure. It returns a result only for an outcome that a second attempt cannot
change, such as a refused request. A turn that ends in an error writes an `error`
row into the transcript and logs at ERROR with the session and the turn uuid.

| Class | Activities | Attempts |
|---|---|---|
| External request | `model_step`, `tool_call`, `write_followups`, `title_at_start`, `summarize_turn`, `label_board`, `board_reason`, `convert_explore_report` | 2, the second after 1 s. A browser tool that can change the page gets 1. |
| Storage write | `open_run`, `control_event`, `write_asked_answer`, `write_incomplete`, `publish_report`, `write_ending`, `record_step_failure`, `prepare_workspace_mutation`, `commit_workspace_mutation`, and the board storage activities | 5 (`ACTIVITY_MAX_ATTEMPTS`). Each write has a fixed key, so a repeat is harmless. |

No activity sends a second request to the same target. The collection server's backend
client, the browser router and the model client each send a request once. Two cases send a
different request, so they are not retries. The metasearch server tries another route when
a route fails. The agent service compacts again after the provider refuses a request as too
large. The compaction summary returns no summary on a failed request, so
the step continues when the request fits, and fails as `context_preparation` otherwise.

**A transport failure of a tool reaches Temporal.** The collection server marks a
connection error, a client timeout, and a 503 or 504 of a dependency as `retryable`. A 504
whose body is the route's own `timed_out` answer is a deliberate query deadline and is a
result. The route deadlines, the read limit of the collection server and the limit of one
`tool_call` attempt follow `search_timeout_seconds`
([Search architecture](Search_Architecture.md)). The browser router marks a failed read tool as `retryable`. The agent service
returns `retryable` with the error class `transport_failure`, also for a connection error
to the MCP server. The worker raises before it stores a result, and after the last attempt
`record_step_failure` stores `tool_unavailable`. An invalid argument, a refused access and a
missing document are results, and they get one request. A search with more than one query
form keeps the forms that succeeded, and it is retryable only when every form failed in
transport.

**An empty reply is not stored.** A reply with no text and no call fails its attempt of
`model_step` (`EmptyModelReply`). Its tokens stay in the attempt's `agent_step_events` row.
The second attempt sends the same request. When both attempts reply that way, the run ends
with the result of `write_incomplete` and the `end_reason` `empty_response`.

```mermaid
sequenceDiagram
    accTitle: Model step with one reattempt
    accDescr: A model step that fails or returns an empty reply is sent again once by Temporal. The second attempt reuses any reply that the first attempt stored.
    participant W as AgentRun
    participant T as Temporal
    participant S as model_step attempt
    participant DB as agent_run_messages
    participant M as model server
    W->>T: execute model_step (2 attempts, 1 s)
    T->>S: attempt 1
    S->>DB: read thread, look for ai row with step_no
    S->>M: request
    M--xS: timeout, 5xx or empty reply
    S-->>T: retryable error
    T->>S: attempt 2 after 1 s
    S->>DB: read thread, no stored reply for step_no
    S->>M: same request
    M-->>S: reply
    S->>DB: write ai row with step_no
    S-->>W: result
```

### Restart recovery

A worker restart during a step gives the same rows and the same answer as a run without the
restart. Each attempt reads its input from the stored thread and finds the result of an
earlier attempt before it sends a request. A model step finds its stored reply by `step_no`.
A tool call finds its stored result by call id, and it sends the same idempotency key in
every attempt. `./deploy` drains a worker for 90 s before it stops it, and Temporal sends a
step that a stopped worker left to a live worker.

```mermaid
sequenceDiagram
    accTitle: Worker restart during a tool call
    accDescr: The worker stops during a tool call. Temporal sends the call to a live worker, which finds the stored result or runs the call with the same idempotency key.
    participant W as AgentRun
    participant T as Temporal
    participant A as tool_call on worker A
    participant B as tool_call on worker B
    participant DB as agent_run_messages
    W->>T: execute tool_call (call id, seq)
    T->>A: attempt 1
    A->>DB: no stored result
    A--xT: worker stops (raise, or heartbeat timeout)
    T->>B: attempt 2 after 1 s
    B->>DB: read result row by call id
    alt result stored by attempt 1
        B-->>W: stored status
    else no result
        B->>B: run the call with the same idempotency key
        B->>DB: write result row
        B-->>W: status
    end
```

## Naming a conversation

The website writes a provisional title from the user's own words when it accepts the first
turn. Before the first model step, the workflow asks the LLM for a title and a first summary
from the user message only (`title_at_start`). The title does not change after that. At the
end of every completed turn, `summarize_turn` writes a new summary of the whole conversation
from the stored summary, the user message and the answer of the turn. When the first call
gave no title, the call after the first turn writes one. Chat turns and the explore turns of
the boards both run the two calls.

**Neither call can fail the turn.** A transport failure gets the second attempt of the
external request class, and the workflow catches the last failure. Every other failure
writes nothing, so the stored title and summary stay.

Naming a conversation is not a reasoning problem, and a reasoning model given one spends
its whole token budget on the thought and returns nothing usable. The request therefore
carries a hint asking the model to leave its thinking mode off. Sent as a hint and dropped
on a refusal, because a provider that has never heard of it rejects the whole request and a summariser
that fails on every call is exactly what the telemetry row exists to make visible. Every
outcome, including a discarded answer, writes a row into `llm_call_events` with `ok = 0`:
a model that hits its token limit every time must not look like one that never ran.

## Admin: live chats

`/admin/metrics` lists the agent runs running right now (user, conversation, the internet option, elapsed time) with a **Kill** button. It is a **Temporal visibility query** on
`WorkflowType = 'AgentRun'`, so it is true in both directions across a
website restart: it does not lose the runs that were already running, and it does not keep
listing one whose process died. Each open workflow is one entry. `AgentRun` reads session and turn identifiers from its stored row.

Kill is the same cancellation the user's own stop button sends, so an admin-stopped turn
ends the way a user-stopped one does: with an ending in the transcript rather than a
workflow that vanishes.

## Admin: the inline SVG charts

The events-per-hour bars on `/admin/metrics` and the ETA lines on a collection's
processing page are hand-written SVG, and two traps come with that.

**A `<title>` inside `<svg>` has to be built in the SVG namespace, and `dioxus-html` has
no such element.** It declares `title` in the HTML namespace only (the SVG twin collides
on the Rust identifier and is commented out in that crate), so `title { … }` written
inside a chart is created with `createElement` and lands in the document as an
`HTMLTitleElement`. Inside `<svg>` that is a foreign element: not rendered, not a tooltip,
and no warning on any build. `components::svg_title` declares the missing element by
shadowing the `dioxus_elements` module rsx resolves against, and the charts use
`svgtitle { … }`. The tooltip is the only place a bar's exact bucket timestamp and count
are readable, because the axis deliberately drops the date.

**Keys among SVG siblings are positions, never labels.** Two axis ticks can legitimately
carry the same text (three ticks all read `0s` on a finished pipeline, and the 24 h window
spans 25 hourly buckets so its two ends print the same `HH:MM`), and duplicate keys among
keyed siblings are a `debug_assert` in dioxus-core that kills the renderer on the next
re-diff, then puts *App panicked!* on the next page the operator opens. A release build
does not assert; it re-associates the wrong nodes instead. Both charts key by tick index.

The tick VALUES are chosen so they cannot collide in the first place: the count axis rounds
its top up to an even number, so the half-height rule is labelled with the value it is
actually drawn at rather than a rounded one, and a remaining-time axis whose whole range is
zero draws one baseline tick instead of three that all read `0s`.

## Language-model access

Nothing is provisioned anonymously. Every user is authenticated, no page is reachable
without an identity, and chat access follows from that identity like every other
capability.

A user driving a local accelerator hard is a **resource** question rather than a
permission one, and the chat rate limiter (`backend::api::rate_limit::check_and_record`) is
the control for it: its budget decays the longer a burst lasts, which is what distinguishes
a person working from a loop running.

A new turn is also refused when chat cannot work. `api::chat::gate` closes when no
provider is configured, when a non-self-hosted provider has an empty API key, or when
`chat_enabled` in `server_settings` is false. The composer overlay names which of those
three holds. An in-flight turn is left to finish. The frontend control is a hint. The
backend refuses `chat_send_message` and `chat_start_research` under the same three
conditions.

## Allocating a message sequence

A message's `seq` is `max(seq)+1` with no database-side sequence behind it, so two senders in
one session can pick the same number. Three mechanisms stand behind it, and all three are
required:

* **the session's `db_chat::turn_lock`**, which serialises allocation within this process.
  It is an in-process lock and it is released when the request handler returns. Long
  before the worker writes the answer;
* **`next_seq` counts `chat_message_stream` too**, not only `chat_messages`. Every turn
  allocates its answer seq up front and reserves it as a *stream* row; the transcript row
  appears when the workflow finishes. The lock cannot cover that gap (it went with the
  handler), so a `next_seq` reading only `chat_messages` handed the reserved seq to the
  next send and ReplacingMergeTree silently kept one of the two messages. Both entry
  points also refuse outright while `stream_state(...).active`, which is the same question
  the poller asks;
* **`next_seq` starts a fresh session at 1, not 0.** ClickHouse's `max()` over an empty
  `UInt32` column is 0 rather than NULL, so "no rows yet" and "one row at seq 0" produce
  the same number. Whether a session is on its first turn is read from the transcript,
  never inferred from the seq;
* **`message_uuid`** (migration `00012`), shared by every row of a turn and **read** rather
  than merely written: `db_chat::detect_seq_collision` looks for a second uuid at the reserved seq
  and refuses the turn if it finds one, so the user resends instead of losing a message. It
  reads without `FINAL` on purpose: `FINAL` collapses away the evidence. **A write-only
  collision detector is worse than none, because it reads as covered.**

## Tool rows

A tool row of the transcript is written twice. `model_step` writes a live row into
`chat_message_stream` for each call of a reply, at the seq it gave the call, with the name
and the arguments as `{"name": "…", "input": {…}}`. `tool_call` writes the finished row into
`chat_messages` at the same seq, with `tool_name`, `tool_input`, `tool_output` and the
document references, and marks the live row final. The name is in the stored call entry,
so a card is labelled while its call still runs.

A row of a policy batch has `origin` `policy` in its `usage_json`. A call that repeats an
identical search or read call of the same reply waits for that call and shows its result.
Its row has `shared_from` with the id of the first call. The transcript shows one label
line above each such row (`ChatMessageItem::call_origin_label`).

`search_collections` hits carry `collection_dataset` + `file_hash` (the
`DocumentIdentifier` key used by the document-preview stack).

Note there is **no tool name on a start event**. It appears only at `output.name` on the
end event, which is why the events have to be paired before a call can be labelled at all.

This format is parsed in two places in the worker, and they must agree:
[P_agent/stream_writer.py](../../main_services/processing/tasks/P_agent/stream_writer.py) while the turn streams, and [P_agent/trajectory.py](../../main_services/processing/tasks/P_agent/trajectory.py) when it is
written into the transcript. A parser that writes the raw event as the message body,
hardcodes the tool name and populates none of the payload columns produces a transcript
that renders as a wall of JSON in a card whose expand panel opens onto nothing. If you
change the shape, change both.

### Search progress

The turn pins capabilities from callable tools and permitted collections. Rules skip when their required tools are unavailable.
A progress decision records distinct keyword sources, empty results, repeated calls, refusals, todo churn and word counts.
Document-text, PDF and table-cell searches include their resolved document identity when the query has matches. Continuation pages retain that identity.
A policy batch, such as a skill load or an automatic page read, changes no count.
Progress is a new keyword source, a successful read, a useful metadata listing, a verified citation or a new file version.
Three batches without progress raise the note level. A batch with progress sets the level to 0.
Six model steps without progress at the third level end the turn through `write_incomplete` with the search summary and the delivered files.
No fixed search count or call budget applies.
A level note lists only the search steps of the relevant methods (`progress.methods`).
The source rules and the operations of the turn decide them, and the callable tools alone decide nothing.

## Images in tool results

The agent model reads images in tool results when the catalog marks it
`supports_vision`. A tool result names its images in the embedded resource
`hoover4://image-refs`, beside `hoover4://doc-refs`. A reference holds the source and no
bytes: `collection` and `file_hash` of a document, or `artifact_id` of a page capture.

The references move through these layers.

1. `read_documents` names the image of each image or video document, at most 4 in one
   call. `read_page` names the screenshot of each page that it loads. A read of a kept
   text names its screenshot only when the call sets `screenshot` true.
2. `/tool_call` of the agent service returns them as `image_refs`.
3. `tool_call` of the worker stores them in the usage of the tool message, and in the
   `usage_json` of the transcript row.
4. `stream_writer.run_message` sends them with the message in each step request.
5. `images.parts_for` reads each image from `images/document` or `images/capture`, with
   the identity of the run, and appends a label line and an `image_url` part after the
   text of the tool message.

With `model_images` `on_demand`, step 2 moves the screenshots of a page read to
`capture_refs`. The worker stores them apart from `image_refs`, so no step request, token
estimate or summary reads them. The result gives the exact `read_page` arguments that
return each kept screenshot. The tool card shows the images of both lists to the person,
also after a reload, and names only the images of `image_refs` as received by the model. An
image that one message names twice is sent once. A later reference to an image that could
not be read is read again.

The content of the message stays text, so a restart builds the same image input from the
stored references. The website checks collection access, or for a capture the group of its chat, on each read,
also for an image that the agent service has in its cache.
[research_agent/images.py](../../main_services/agents/research_agent/research_agent/images.py) describes the size limits, the cost estimate
and the model without images. [compaction.py](../../main_services/agents/research_agent/research_agent/compaction.py) describes the images of a summary.

## A turn persists tool work and citations.

The durable workflow records progress while the browser polls the conversation.

```mermaid
sequenceDiagram
    accTitle: Durable chat turn and tool events
    accDescr: A submitted turn runs a model and typed tools, persists their events and citations, and completes or cancels.
    participant U as Chat page
    participant B as Chat API
    participant W as Turn workflow
    participant A as Research agent
    participant T as Typed tools
    U->>B: Submit message
    B->>W: Start durable turn
    W->>A: Run with stored conversation and scope
    loop Model requests tools
        A->>T: Typed tool request
        T-->>A: Results and continuation handles
        A-->>B: Persist progress and citation events
        U->>B: Poll conversation events
    end
    alt Turn finishes
        A-->>W: Answer or failure
    else Person cancels the active turn
        U->>B: Cancel active turn
        B->>W: Request cancellation
    end
    W-->>B: Record terminal turn state
```

[Turn workflows](../../main_services/processing/tasks/P_agent/), [chat API](../../website/backend/src/api/chat/), and [research agents](../../main_services/agents/README.md) own these steps.
Tool results can expose continuation handles. The agent can request further pages within the tool limits.
