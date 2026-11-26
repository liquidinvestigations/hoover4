//! Investigation boards: the server functions of the board pages under AI Chat.
//!
//! The website writes the board definition at creation and at a change of its internet
//! tools, its tombstone at a drop, and one command input for each person action
//! (`board_command_inputs`). The command writer of the board, `BoardCommands`
//! (`main_services/processing/tasks/P_board/commands.py`), checks each command against the
//! committed state, gives new nodes their ids, and writes the facts and events. The
//! `board_plan` activity folds the events into `board_state` and `board_intents`. So no row
//! has two writers.
//!
//! A person action returns its request id and the state of its command: `pending` until the
//! writer handles it, then `committed` or `rejected` with the reason. The page sends the same
//! request id again after a lost response, and reads `board_command_status` until the command
//! is decided. The request id of a person action starts with `web:`, so it never equals the
//! request id of a worker command.
//!
//! The dispatcher starts the command writer on its next pass, so a person action needs no
//! signal. A drop is the exception: it cancels the command writer and the running explores
//! at once and deletes the explore sessions through the chat deletion path, because the
//! dispatcher no longer sees a tombstoned board.
//!
//! A fact row that a command wrote carries the request id of the command. The reads here show
//! it only when an event carries the same request id, because the writer writes the facts
//! before their event.
//!
//! Every board belongs to one group (`boards.owner_group`, `auth::item_access`). Every member
//! of the group reads the board and acts on it. Only the creator (`owner`) and
//! administrators drop it. A person outside the group gets not-found, which is the
//! convention of `auth::guard::NOT_FOUND`, also an administrator. The collections of a board
//! are collections that its group can read. The explores run as chat turns of the creator:
//! their sessions have the creator as `username` and the group of the board as
//! `owner_group`, and the agent runs with the identity of the creator. A board starts only
//! while AI chat is open (`chat::gate::evaluate_live_chat_gate`), because its explores are
//! chat turns.
//!
//! The explore model and the budgets are not inputs. The website writes the base values in
//! the board row, and the worker computes the budget from the events
//! (`tasks/P_board/fold.py`, `Folded.max_explores`). A board can have up to `MAX_GOALS`
//! goals: each is a fact of kind `goal`, in the order of `common::board_types::goal_slot`.
//!
//! The worker writes a generated slug, title and summary for each intent, fact and correction
//! in `board_labels` (`tasks/P_board/labels.py`), and one summary row for each board. The
//! reads here attach them to the nodes. A node created with a slug id has its id as its slug
//! from creation. A node without a slug yet shows its storage id, and a node without a title
//! yet shows the first words of its text (`common::board_types::fallback_label`). The storage
//! ids stay the keys of every write.

use std::collections::HashMap;

use std::collections::HashSet;

use common::board_types::{
    fallback_label, fixed_slug, BoardAction, BoardAssessment, BoardCitation, BoardCommandReceipt,
    BoardCreateRequest, BoardDefinition, BoardEvent, BoardFact, BoardGraphInput, BoardIntent,
    BoardListItem, BoardQuestionRef, BoardReviewGoal, BoardSnapshot, BOARD_SESSION_PREFIX,
    EXPLORE_LIMIT, MAX_GOALS,
};
use common::current_user::CurrentUser;
use common::links::RichText;
use time::OffsetDateTime;

use crate::auth::{guard, item_access};
use crate::db_auth::insert_row;
use crate::db_utils::clickhouse_utils::get_global_client;

/// The queue of the board workflows.
///
/// **Mirrored in `main_services/processing/tasks/P_board/model.py`** (`BOARD_TASK_QUEUE`).
/// The website starts no board workflow today, and the name is declared here so that the
/// two sides cannot drift when it does.
#[allow(dead_code)]
pub const BOARD_TASK_QUEUE: &str = "board-queue";

const MAX_TEXT: usize = 4000;

/// The base budget that the website writes in a new board row. The worker reads the budget
/// from the events, so these values describe the start only.
/// **Mirrored in `main_services/processing/tasks/P_board/model.py`** (`BASE_EXPLORES`,
/// `BASE_EXPLORE_STEPS`, `EXTENSION_EXPLORES`).
const BASE_EXPLORES: u16 = 30;
const BASE_EXPLORE_STEPS: u16 = 60;
const EXTENSION_EXPLORES: u32 = 50;
/// The prefix of the request id of a person action.
const PERSON_REQUEST_PREFIX: &str = "web:";
/// The longest request id that a page may send, without the prefix.
const MAX_REQUEST_ID: usize = 64;
/// Explores of one board that may run at once.
const MAX_PARALLEL: u8 = 2;
/// The characters of a fact text in an overview thumbnail.
const THUMB_TEXT: usize = 80;

#[derive(Debug, Clone, clickhouse::Row, serde::Serialize, serde::Deserialize)]
struct BoardRow {
    board_id: String,
    owner: String,
    title: String,
    goal: String,
    context: String,
    collections: Vec<String>,
    llm_model: String,
    max_explores: u16,
    max_parallel: u8,
    explore_step_budget: u16,
    internet_tools: u8,
    /// The agent language of the owner at creation. The worker writes every text of the board
    /// in it, and a later change of the owner's settings does not change it.
    language: String,
    #[serde(with = "clickhouse::serde::time::datetime64::millis")]
    created_at: OffsetDateTime,
    #[serde(with = "clickhouse::serde::time::datetime64::millis")]
    updated_at: OffsetDateTime,
    is_deleted: u8,
    /// The group of the board. Every write of the row carries it.
    owner_group: String,
}

#[derive(Debug, Clone, clickhouse::Row, serde::Serialize, serde::Deserialize)]
struct EventRow {
    board_id: String,
    event_id: String,
    event_type: String,
    actor: String,
    subject: String,
    payload_json: String,
    #[serde(with = "clickhouse::serde::time::datetime64::millis")]
    created_at: OffsetDateTime,
    /// The JSON array of the references of the text that a person wrote in this event.
    #[serde(default)]
    references_json: String,
}

#[derive(Debug, Clone, clickhouse::Row, serde::Serialize, serde::Deserialize)]
struct FactRow {
    board_id: String,
    fact_id: String,
    kind: String,
    text: String,
    intent_id: String,
    session_id: String,
    answer_seq: u32,
    open_questions: Vec<String>,
    problems: Vec<String>,
    created_by: String,
    #[serde(with = "clickhouse::serde::time::datetime64::millis")]
    created_at: OffsetDateTime,
    /// The command that wrote the fact, empty for a fact without a command.
    request_id: String,
    /// The JSON array of the references of a goal, the background or a correction.
    #[serde(default)]
    references_json: String,
}

#[derive(Debug, Clone, clickhouse::Row, serde::Serialize, serde::Deserialize)]
struct CommandInputRow {
    board_id: String,
    request_id: String,
    payload_digest: String,
    actor: String,
    kind: String,
    body_json: String,
    #[serde(with = "clickhouse::serde::time::datetime64::millis")]
    submitted_at: OffsetDateTime,
}

#[derive(Debug, Clone, clickhouse::Row, serde::Deserialize)]
struct ReceiptRow {
    state: String,
    error: String,
    result_json: String,
}

#[derive(Debug, Clone, clickhouse::Row, serde::Deserialize)]
struct CitationRow {
    fact_id: String,
    label: String,
    collection_dataset: String,
    collectionname: String,
    file_hash: String,
    path: String,
    page_id: u32,
    quote: String,
    quote_verified: u8,
}

#[derive(Debug, Clone, clickhouse::Row, serde::Deserialize)]
struct StateRow {
    board_id: String,
    status: String,
    explores_used: u32,
    reasons_done: u32,
    stall_count: u8,
    summary_json: String,
}

#[derive(Debug, Clone, clickhouse::Row, serde::Deserialize)]
struct IntentRow {
    board_id: String,
    intent_id: String,
    from_facts: Vec<String>,
    objective: String,
    brief: String,
    state: String,
    attempts: u8,
    session_id: String,
    fact_id: String,
    question: String,
    last_error: String,
    #[serde(with = "clickhouse::serde::time::datetime64::millis")]
    created_at: OffsetDateTime,
}

#[derive(Debug, Clone, clickhouse::Row, serde::Deserialize)]
struct LabelRow {
    board_id: String,
    node_id: String,
    slug: String,
    title: String,
    summary: String,
}

/// The labels of the given boards, keyed by board id and node id. The board summary has an
/// empty node id.
async fn read_labels(ids: &[String]) -> anyhow::Result<HashMap<(String, String), LabelRow>> {
    Ok(get_global_client()
        .query("SELECT board_id, node_id, slug, title, summary FROM board_labels FINAL WHERE board_id IN ?")
        .bind(ids)
        .fetch_all::<LabelRow>()
        .await?
        .into_iter()
        .map(|row| ((row.board_id.clone(), row.node_id.clone()), row))
        .collect())
}

/// Set the slug, title and summary of a fact: fixed for the origin and the goals, generated
/// when a label exists, else the fallback.
fn label_fact(fact: &mut BoardFact, label: Option<&LabelRow>) {
    if let Some(slug) = fixed_slug(&fact.fact_id, &fact.kind) {
        fact.slug = slug;
        fact.title = String::new();
        fact.summary = fact.text.clone();
        return;
    }
    (fact.slug, fact.title, fact.summary) = node_label(&fact.fact_id, &fact.text, label);
}

fn label_intent(intent: &mut BoardIntent, label: Option<&LabelRow>) {
    (intent.slug, intent.title, intent.summary) = node_label(&intent.intent_id, &intent.objective, label);
}

/// The slug, title and summary of a node. A label row without a title yet, such as the row
/// that a new node gets at its creation, keeps its slug and takes the fallback title and
/// summary.
fn node_label(id: &str, text: &str, label: Option<&LabelRow>) -> (String, String, String) {
    let (fallback_slug, fallback_title, fallback_summary) = fallback_label(id, text);
    match label.filter(|l| !l.slug.is_empty()) {
        Some(l) if l.title.is_empty() => (l.slug.clone(), fallback_title, fallback_summary),
        Some(l) => (l.slug.clone(), l.title.clone(), l.summary.clone()),
        None => (fallback_slug, fallback_title, fallback_summary),
    }
}

fn now() -> OffsetDateTime {
    OffsetDateTime::now_utc()
}

fn millis(t: OffsetDateTime) -> i64 {
    (t.unix_timestamp_nanos() / 1_000_000) as i64
}

fn clip(text: &str) -> String {
    text.trim().chars().take(MAX_TEXT).collect()
}

/// A person's text, clipped to `MAX_TEXT`, with its references resolved again for `user`
/// and numbered from `[R1]` (`api::links::resolve_rich_text`).
async fn person_text(user: &CurrentUser, text: &RichText) -> anyhow::Result<RichText> {
    let clipped = RichText { text: clip(&text.text), references: text.references.clone() };
    crate::api::links::resolve_rich_text(user, &clipped).await
}

/// The JSON of a person's text in a command body: `{"text", "references"}`. The command
/// writer numbers the references for the whole board.
fn rich_json(text: &RichText) -> serde_json::Value {
    serde_json::json!({"text": text.text, "references": text.references})
}

/// The board when it exists and is not dropped, and the access of `user` to it.
async fn live_board(user: &CurrentUser, board_id: &str) -> anyhow::Result<Option<(BoardRow, item_access::ItemAccess)>> {
    let rows = get_global_client()
        .query("SELECT ?fields FROM boards FINAL WHERE board_id = ? AND is_deleted = 0")
        .bind(board_id)
        .fetch_all::<BoardRow>()
        .await?;
    let Some(row) = rows.into_iter().next() else { return Ok(None) };
    let access = item_access::access(user, &row.owner_group, &row.owner).await?;
    Ok(Some((row, access)))
}

/// The board, when it exists, is not dropped, and `user` is a member of its group.
/// Not-found otherwise.
async fn readable_board(user: &CurrentUser, board_id: &str) -> anyhow::Result<(BoardRow, item_access::ItemAccess)> {
    readable_board_for(user, board_id, "read", "").await
}

/// `readable_board` for one operation of the board page. A refusal writes a summary line to
/// the server log with the operation and the request id, and no group name or board content.
async fn readable_board_for(user: &CurrentUser, board_id: &str, operation: &str,
                            request_id: &str) -> anyhow::Result<(BoardRow, item_access::ItemAccess)> {
    match live_board(user, board_id).await? {
        Some((row, access)) if access.read => Ok((row, access)),
        found => {
            tracing::info!(
                "board {operation} refused: user {} board {board_id} request {request_id:?} ({})",
                user.username,
                if found.is_some() { "not a member of the board group" } else { "no live board" },
            );
            anyhow::bail!("board {}", guard::NOT_FOUND)
        }
    }
}

/// The whole board for an agent route, which tells a board that does not exist from a
/// board of a group that `user` is not a member of.
pub async fn board_for_agent(user: &CurrentUser, board_id: &str) -> anyhow::Result<item_access::ItemLookup<BoardSnapshot>> {
    Ok(match live_board(user, board_id).await? {
        None => item_access::ItemLookup::Missing,
        Some((_, access)) if !access.read => item_access::ItemLookup::Unreadable,
        Some((row, access)) => item_access::ItemLookup::Readable(read_snapshot(row, access.delete).await?),
    })
}

/// The title of a board that `user` can read. Not-found otherwise.
pub async fn readable_board_title(user: &CurrentUser, board_id: &str) -> anyhow::Result<String> {
    Ok(readable_board(user, board_id).await?.0.title)
}

/// The title and the group of a board that `user` can read. Not-found otherwise.
pub async fn readable_board_title_and_group(user: &CurrentUser, board_id: &str) -> anyhow::Result<(String, String)> {
    let row = readable_board(user, board_id).await?.0;
    Ok((row.title, row.owner_group))
}

/// The stored request id of a person action, or an error for an id that a page cannot send.
fn person_request(request_id: &str) -> anyhow::Result<String> {
    let id = request_id.trim();
    let valid = !id.is_empty()
        && id.len() <= MAX_REQUEST_ID
        && id.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_');
    if !valid {
        anyhow::bail!("This page is out of date. Reload the page and try again.");
    }
    Ok(format!("{PERSON_REQUEST_PREFIX}{id}"))
}

/// Write the input of one person command and return its state. The same request with the
/// same body writes the same row again. The digest is the sha256 of the body as written.
async fn submit(user: &CurrentUser, board_id: &str, request_id: &str, kind: &str,
                body: serde_json::Value) -> anyhow::Result<BoardCommandReceipt> {
    let request_id = person_request(request_id)?;
    let body_json = body.to_string();
    let row = CommandInputRow {
        board_id: board_id.to_string(),
        request_id: request_id.clone(),
        payload_digest: sha256::digest(body_json.as_bytes()),
        actor: user.username.clone(),
        kind: kind.to_string(),
        body_json,
        submitted_at: now(),
    };
    insert_row("board_command_inputs", &row).await?;
    command_state(board_id, &request_id).await
}

/// The state of a command: its receipt, else `pending` when its input exists.
async fn command_state(board_id: &str, request_id: &str) -> anyhow::Result<BoardCommandReceipt> {
    let client = get_global_client();
    let receipt = client
        .query("SELECT state, error, result_json FROM board_command_receipts FINAL WHERE board_id = ? AND request_id = ?")
        .bind(board_id)
        .bind(request_id)
        .fetch_all::<ReceiptRow>()
        .await?
        .into_iter()
        .next();
    let shown = request_id.strip_prefix(PERSON_REQUEST_PREFIX).unwrap_or(request_id).to_string();
    if let Some(row) = receipt.filter(|r| r.state != "prepared") {
        return Ok(receipt_of(shown, row));
    }
    let submitted: u64 = client
        .query("SELECT count() FROM board_command_inputs FINAL WHERE board_id = ? AND request_id = ?")
        .bind(board_id)
        .bind(request_id)
        .fetch_one()
        .await?;
    if submitted == 0 {
        anyhow::bail!("The board has no such request. Reload the page.");
    }
    Ok(BoardCommandReceipt { request_id: shown, state: "pending".to_string(), ..Default::default() })
}

fn receipt_of(request_id: String, row: ReceiptRow) -> BoardCommandReceipt {
    let result: serde_json::Value = serde_json::from_str(&row.result_json).unwrap_or_default();
    BoardCommandReceipt {
        request_id,
        state: row.state,
        error: row.error,
        intent_id: result["intent_id"].as_str().unwrap_or("").to_string(),
        grant: result["grant"].as_u64().map(|g| g as u32),
    }
}

/// The request ids that the events of a board carry. A fact with a request id is visible
/// when this set holds it.
fn published(events: &[EventRow]) -> HashSet<String> {
    events
        .iter()
        .filter_map(|e| serde_json::from_str::<serde_json::Value>(&e.payload_json).ok())
        .filter_map(|p| p["request_id"].as_str().map(str::to_string))
        .collect()
}

fn is_visible(fact: &FactRow, published: &HashSet<String>) -> bool {
    fact.request_id.is_empty() || published.contains(&fact.request_id)
}

/// The events in the order of the fold: the events without a sequence number in their
/// stored order, then the sequenced events by number. Each `status_changed` row follows its
/// cause, in the order of its ordinal. A status row whose cause is not there comes last.
fn order_events(events: Vec<EventRow>) -> Vec<EventRow> {
    let payload = |e: &EventRow| serde_json::from_str::<serde_json::Value>(&e.payload_json).unwrap_or_default();
    let mut legacy = Vec::new();
    let mut sequenced = Vec::new();
    let mut derived: HashMap<String, Vec<(u64, EventRow)>> = HashMap::new();
    for event in events {
        let data = payload(&event);
        if event.event_type == "status_changed" {
            let cause = data["causal_event_id"].as_str().unwrap_or("").to_string();
            derived.entry(cause).or_default().push((data["ordinal"].as_u64().unwrap_or(0), event));
        } else if let Some(seq) = data["seq"].as_u64() {
            sequenced.push((seq, event));
        } else {
            legacy.push(event);
        }
    }
    sequenced.sort_by_key(|(seq, _)| *seq);
    let mut out = Vec::new();
    for event in legacy.into_iter().chain(sequenced.into_iter().map(|(_, e)| e)) {
        let mut rows = derived.remove(&event.event_id).unwrap_or_default();
        rows.sort_by_key(|(ordinal, _)| *ordinal);
        out.push(event);
        out.extend(rows.into_iter().map(|(_, e)| e));
    }
    let mut orphans: Vec<EventRow> = derived.into_values().flatten().map(|(_, e)| e).collect();
    orphans.sort_by(|a, b| (a.created_at, &a.event_id).cmp(&(b.created_at, &b.event_id)));
    out.extend(orphans);
    out
}

/// The rejection of each rejected fact (who, when, why), and the facts that each correction
/// corrects. A correction comes from a rejected review. It corrects the facts that the review
/// named: the `from` of its event, or for an event written before that field, the facts of the
/// newest review that reason proposed before it.
#[derive(Default)]
struct EventFacts {
    rejections: HashMap<String, (String, i64, String)>,
    /// The replaced finding to the finding that replaced it (`fact_replaced`).
    replaced: HashMap<String, String>,
    corrects: HashMap<String, Vec<String>>,
    /// The open question that each intent `i0.N` follows.
    asked: HashMap<String, BoardQuestionRef>,
}

fn event_facts(events: &[EventRow]) -> EventFacts {
    let mut out = EventFacts::default();
    let mut last_review: Vec<String> = Vec::new();
    for event in events {
        let payload: serde_json::Value = serde_json::from_str(&event.payload_json).unwrap_or_default();
        match event.event_type.as_str() {
            "fact_rejected" => {
                let reason = payload["reason"].as_str().unwrap_or("").to_string();
                out.rejections.insert(event.subject.clone(), (event.actor.clone(), millis(event.created_at), reason));
            }
            // A replaced finding shows as rejected, with the replacement as its rejection.
            "fact_replaced" => {
                let reason = payload["reason"].as_str().unwrap_or("").to_string();
                out.rejections.insert(event.subject.clone(), (event.actor.clone(), millis(event.created_at), reason));
                out.replaced.insert(event.subject.clone(), payload["new_fact_id"].as_str().unwrap_or("").to_string());
            }
            "reason_result" if payload["outcome"] == "review" && payload.get("proposals").is_none() => {
                last_review = strings(&payload["review"]["from"]);
            }
            "review_rejected" => {
                let from = strings(&payload["from"]);
                out.corrects.insert(event.subject.clone(), if from.is_empty() { last_review.clone() } else { from });
            }
            "goal_answer_rejected" => {
                out.corrects.insert(event.subject.clone(), strings(&payload["from"]));
            }
            // An own question has no index, so it follows no open question.
            "question_explored" if !payload["own"].as_bool().unwrap_or(false) => {
                let intent = payload["intent_id"].as_str().unwrap_or(&event.subject).to_string();
                out.asked.entry(intent).or_insert_with(|| BoardQuestionRef {
                    fact_id: payload["fact_id"].as_str().unwrap_or("").to_string(),
                    index: payload["index"].as_u64().unwrap_or(0) as u32,
                });
            }
            _ => {}
        }
    }
    out
}

fn strings(value: &serde_json::Value) -> Vec<String> {
    value.as_array().map(|a| a.iter().filter_map(|v| v.as_str().map(str::to_string)).collect()).unwrap_or_default()
}

/// The goal answers of one list of the state summary: `answers_proposed` or
/// `answers_accepted` (`tasks/P_board/activities.py`).
fn answers(summary: &serde_json::Value, key: &str) -> Vec<BoardReviewGoal> {
    summary[key]
        .as_array()
        .map(|list| {
            list.iter()
                .map(|g| BoardReviewGoal {
                    goal: g["goal"].as_str().unwrap_or("").to_string(),
                    from: strings(&g["from"]),
                    statement: g["statement"].as_str().unwrap_or("").to_string(),
                    reason_no: g["reason_no"].as_u64().unwrap_or(0) as u32,
                    proposal_id: g["proposal_id"].as_str().unwrap_or("").to_string(),
                    answer_kind: g["answer_kind"].as_str().unwrap_or("").to_string(),
                    commentary: g["commentary"].as_str().unwrap_or("").to_string(),
                    proposed_ms: g["proposed_ms"].as_i64().unwrap_or(0),
                    later_drops: g["later_drops"]
                        .as_array()
                        .map(|a| a.iter().filter_map(|n| n.as_u64().map(|n| n as u32)).collect())
                        .unwrap_or_default(),
                })
                .filter(|g| !g.goal.is_empty())
                .collect()
        })
        .unwrap_or_default()
}

fn board_fact(f: FactRow, marks: &EventFacts, citations: Vec<BoardCitation>) -> BoardFact {
    let rejection = marks.rejections.get(&f.fact_id).cloned();
    BoardFact {
        rejected: rejection.is_some(),
        rejected_by: rejection.as_ref().map(|r| r.0.clone()).unwrap_or_default(),
        rejected_ms: rejection.as_ref().map(|r| r.1).unwrap_or(0),
        rejected_reason: rejection.map(|r| r.2).unwrap_or_default(),
        replaced_by: marks.replaced.get(&f.fact_id).cloned().unwrap_or_default(),
        corrects: marks.corrects.get(&f.fact_id).cloned().unwrap_or_default(),
        created_by: f.created_by,
        citations,
        created_ms: millis(f.created_at),
        fact_id: f.fact_id,
        kind: f.kind,
        text: f.text,
        intent_id: f.intent_id,
        session_id: f.session_id,
        open_questions: f.open_questions,
        problems: f.problems,
        slug: String::new(),
        title: String::new(),
        summary: String::new(),
    }
}

/// An intent row with its question keys and its origin from the state summary
/// (`intent_questions`, `intent_origins`).
fn board_intent(i: IntentRow, marks: &EventFacts, summary: &serde_json::Value) -> BoardIntent {
    let origin = &summary["intent_origins"][&i.intent_id];
    BoardIntent {
        questions: strings(&summary["intent_questions"][&i.intent_id]),
        origin: origin["origin"].as_str().unwrap_or("").to_string(),
        own: origin["own"].as_bool().unwrap_or(false),
        asked: marks.asked.get(&i.intent_id).cloned(),
        created_ms: millis(i.created_at),
        intent_id: i.intent_id,
        from_facts: i.from_facts,
        objective: i.objective,
        brief: i.brief,
        state: i.state,
        attempts: u32::from(i.attempts),
        session_id: i.session_id,
        fact_id: i.fact_id,
        question: i.question,
        last_error: i.last_error,
        slug: String::new(),
        title: String::new(),
        summary: String::new(),
    }
}

/// Every board of the groups of the caller, with the graph of its thumbnail.
pub async fn list_boards(user: &CurrentUser) -> anyhow::Result<Vec<BoardListItem>> {
    list_boards_with(user, None).await
}

/// One page of the board list of the groups of the caller. The search matches a part of
/// the title or of the generated summary of the board. The boards sort by `created_at`.
pub async fn page_boards(
    user: &CurrentUser,
    query: common::item_list::ItemListQuery,
) -> anyhow::Result<common::item_list::ItemPage<BoardListItem>> {
    use common::item_list::{ItemPage, ITEM_LIST_PAGE_SIZE};
    let groups = item_access::member_groups(user).await?;
    if groups.is_empty() {
        return Ok(ItemPage { items: Vec::new(), total: 0, groups: Vec::new() });
    }
    let client = get_global_client();
    let search = query.search_text();
    const READABLE: &str = "owner_group IN ? AND owner_group != '' AND is_deleted = 0";
    // The summary of a board is the label of its empty node id (`read_labels`).
    const FILTERS: &str = "AND (? = '' OR owner_group = ?) \
         AND (? = '' OR positionCaseInsensitiveUTF8(title, ?) > 0 \
              OR board_id IN (SELECT board_id FROM board_labels FINAL WHERE node_id = '' \
                              AND positionCaseInsensitiveUTF8(summary, ?) > 0))";
    let order = if query.oldest_first { "ASC" } else { "DESC" };
    let ids: Vec<String> = client
        .query(&format!(
            "SELECT board_id FROM boards FINAL WHERE {READABLE} {FILTERS} \
             ORDER BY created_at {order}, board_id LIMIT ? OFFSET ?"
        ))
        .bind(&groups)
        .bind(&query.group)
        .bind(&query.group)
        .bind(&search)
        .bind(&search)
        .bind(&search)
        .bind(ITEM_LIST_PAGE_SIZE)
        .bind(query.offset())
        .fetch_all()
        .await?;
    let total: u64 = client
        .query(&format!("SELECT count() FROM boards FINAL WHERE {READABLE} {FILTERS}"))
        .bind(&groups)
        .bind(&query.group)
        .bind(&query.group)
        .bind(&search)
        .bind(&search)
        .bind(&search)
        .fetch_one()
        .await?;
    let owners: Vec<String> = client
        .query(&format!("SELECT DISTINCT owner_group FROM boards FINAL WHERE {READABLE} ORDER BY owner_group"))
        .bind(&groups)
        .fetch_all()
        .await?;
    let mut items = list_boards_with(user, Some(&ids)).await?;
    // `list_boards_with` sorts newest first. The page keeps the order of the query.
    items.sort_by_key(|b| ids.iter().position(|id| *id == b.board_id).unwrap_or(usize::MAX));
    Ok(ItemPage { items, total, groups: owners })
}

/// The boards of the groups of the caller, newest first. `ids` keeps only the boards with
/// these ids: the cards of cited boards and the agent citation check read them.
pub async fn list_boards_with(user: &CurrentUser, ids: Option<&[String]>) -> anyhow::Result<Vec<BoardListItem>> {
    let groups = item_access::member_groups(user).await?;
    if groups.is_empty() || ids.is_some_and(|ids| ids.is_empty()) {
        return Ok(Vec::new());
    }
    let client = get_global_client();
    let boards = client
        .query("SELECT ?fields FROM boards FINAL WHERE owner_group IN ? AND owner_group != '' AND is_deleted = 0 \
                AND (? OR board_id IN ?) ORDER BY created_at DESC")
        .bind(&groups)
        .bind(ids.is_none())
        // A list with one empty id when no list applies: `IN []` has no element type.
        .bind(ids.map(<[String]>::to_vec).unwrap_or_else(|| vec![String::new()]))
        .fetch_all::<BoardRow>()
        .await?;
    let ids: Vec<String> = boards.iter().map(|b| b.board_id.clone()).collect();
    if ids.is_empty() {
        return Ok(Vec::new());
    }
    let states: HashMap<String, StateRow> = client
        .query("SELECT ?fields FROM board_state FINAL WHERE board_id IN ?")
        .bind(&ids)
        .fetch_all::<StateRow>()
        .await?
        .into_iter()
        .map(|s| (s.board_id.clone(), s))
        .collect();
    let facts = client
        .query("SELECT ?fields FROM board_facts FINAL WHERE board_id IN ? ORDER BY created_at, fact_id")
        .bind(&ids)
        .fetch_all::<FactRow>()
        .await?;
    let intents = client
        .query("SELECT ?fields FROM board_intents FINAL WHERE board_id IN ? ORDER BY created_at, intent_id")
        .bind(&ids)
        .fetch_all::<IntentRow>()
        .await?;
    let events = client
        .query("SELECT ?fields FROM board_events FINAL WHERE board_id IN ? \
                AND event_type IN ('fact_rejected', 'fact_replaced', 'review_rejected', 'reason_result') ORDER BY created_at, event_id")
        .bind(&ids)
        .fetch_all::<EventRow>()
        .await?;
    let requests: HashSet<(String, String)> = client
        .query("SELECT DISTINCT board_id, JSONExtractString(payload_json, 'request_id') FROM board_events FINAL \
                WHERE board_id IN ? AND JSONHas(payload_json, 'request_id')")
        .bind(&ids)
        .fetch_all::<(String, String)>()
        .await?
        .into_iter()
        .collect();
    let newest: HashMap<String, i64> = client
        .query("SELECT board_id, toUnixTimestamp64Milli(max(created_at)) FROM board_events FINAL WHERE board_id IN ? GROUP BY board_id")
        .bind(&ids)
        .fetch_all::<(String, i64)>()
        .await?
        .into_iter()
        .collect();
    let labels = read_labels(&ids).await?;
    let label = |board: &str, node: &str| labels.get(&(board.to_string(), node.to_string()));
    Ok(boards
        .into_iter()
        .map(|b| {
            let state = states.get(&b.board_id);
            let summary: serde_json::Value = state
                .and_then(|s| serde_json::from_str(&s.summary_json).ok())
                .unwrap_or_default();
            let board_events: Vec<EventRow> = events.iter().filter(|e| e.board_id == b.board_id).cloned().collect();
            let marks = event_facts(&board_events);
            let board_facts: Vec<BoardFact> = facts
                .iter()
                .filter(|f| f.board_id == b.board_id)
                .filter(|f| f.request_id.is_empty() || requests.contains(&(f.board_id.clone(), f.request_id.clone())))
                .cloned()
                .map(|mut f| {
                    f.text = f.text.chars().take(THUMB_TEXT).collect();
                    let mut fact = board_fact(f, &marks, Vec::new());
                    let id = fact.fact_id.clone();
                    label_fact(&mut fact, label(&b.board_id, &id));
                    fact
                })
                .collect();
            let count = |kind: &str| board_facts.iter().filter(|f| f.kind == kind && !f.rejected).count() as u32;
            let status = state.map(|s| s.status.clone()).unwrap_or_else(|| "active".to_string());
            BoardListItem {
                goals: count("goal"),
                facts_sourced: count("sourced"),
                facts_inferred: count("inferred"),
                facts_not_found: count("not_found"),
                running: summary["intents"]["running"].as_u64().unwrap_or(0) as u32,
                open: summary["intents"]["open"].as_u64().unwrap_or(0) as u32,
                explores_used: state.map(|s| s.explores_used).unwrap_or(0),
                max_explores: summary["max_explores"].as_u64().unwrap_or(u64::from(BASE_EXPLORES)) as u32,
                updated_ms: newest.get(&b.board_id).copied().unwrap_or_else(|| millis(b.created_at)),
                summary: label(&b.board_id, "").map(|l| l.summary.clone()).unwrap_or_default(),
                graph: BoardGraphInput {
                    status: status.clone(),
                    intents: intents
                        .iter()
                        .filter(|i| i.board_id == b.board_id)
                        .cloned()
                        .map(|i| {
                            let mut intent = board_intent(i, &marks, &summary);
                            let id = intent.intent_id.clone();
                            label_intent(&mut intent, label(&b.board_id, &id));
                            intent
                        })
                        .collect(),
                    facts: board_facts,
                    answers_proposed: answers(&summary, "answers_proposed"),
                    answers_accepted: answers(&summary, "answers_accepted"),
                    not_answered: strings(&summary["not_answered"]),
                    unreviewed: strings(&summary["unreviewed"]),
                },
                status,
                board_id: b.board_id,
                title: b.title,
                owner_group: b.owner_group,
                owner: b.owner,
            }
        })
        .collect())
}

/// Create a board: its definition, then the `create_board` command, which writes the
/// background, the goals, the creation event and the first hints. The board id comes from
/// the user and the request id, so the same request sent again names the same board.
/// The creator must be a member of the group of the request, and the group and the creator
/// must both read every requested collection, else the request is refused.
/// `accept_language` is the browser header, which decides the board language when the
/// owner has saved none.
pub async fn create_board_command(user: &CurrentUser, request_id: String,
                                  request: BoardCreateRequest,
                                  accept_language: Option<&str>) -> anyhow::Result<String> {
    if !crate::api::chat::gate::evaluate_live_chat_gate().await.is_open() {
        anyhow::bail!("AI chat is closed, so a board cannot start");
    }
    let stored_request = person_request(&request_id)?;
    let title = clip(&request.title);
    // The goals, the background context and the hints number their references in one
    // sequence, so a marker of the stored context names the reference of the origin fact.
    let mut numbered = 0;
    let mut goals: Vec<RichText> = Vec::new();
    for goal in &request.goals {
        let goal = person_text(user, goal).await?;
        if !goal.is_blank() {
            let goal = goal.shifted(numbered);
            numbered += goal.references.len();
            goals.push(goal);
        }
    }
    let context = person_text(user, &request.context).await?.shifted(numbered);
    numbered += context.references.len();
    let mut hints: Vec<RichText> = Vec::new();
    for hint in &request.hints {
        let hint = person_text(user, hint).await?;
        if !hint.is_blank() {
            let hint = hint.shifted(numbered);
            numbered += hint.references.len();
            hints.push(hint);
        }
    }
    if title.is_empty() || goals.is_empty() {
        anyhow::bail!("a board needs a title and a goal");
    }
    if goals.len() > MAX_GOALS {
        anyhow::bail!("a board has at most {MAX_GOALS} goals");
    }
    let group = item_access::require_member(user, &request.group).await?;
    // The collections that the group and the creator can both read.
    let permitted = item_access::shared_collections(user, &group).await?;
    item_access::check_collections(&request.collections, &permitted)?;
    let (collections, internet_tools) = board_sources(
        &request.collections,
        &permitted,
        request.internet_tools,
        super::chat::gate::internet_tools_enabled(),
    )?;
    let board_id = sha256::digest(format!("{}\n{stored_request}", user.username).as_bytes())[..32].to_string();
    let existing = get_global_client()
        .query("SELECT ?fields FROM boards FINAL WHERE board_id = ?")
        .bind(&board_id)
        .fetch_all::<BoardRow>()
        .await?
        .into_iter()
        .next();
    match existing {
        Some(row) if row.is_deleted != 0 => anyhow::bail!("The board was dropped."),
        Some(_) => {}
        None => {
            let created = now();
            let language = super::settings::language_settings(user, accept_language).await?.agent;
            let row = BoardRow {
                board_id: board_id.clone(),
                owner: user.username.clone(),
                title,
                goal: goals[0].text.clone(),
                context: context.text.clone(),
                collections: collections.clone(),
                llm_model: String::new(),
                max_explores: BASE_EXPLORES,
                max_parallel: MAX_PARALLEL,
                explore_step_budget: BASE_EXPLORE_STEPS,
                internet_tools: u8::from(internet_tools),
                language,
                created_at: created,
                updated_at: created,
                is_deleted: 0,
                owner_group: group,
            };
            insert_row("boards", &row).await?;
        }
    }
    let origin = RichText { text: origin_text(&collections, &context.text), references: context.references };
    submit(user, &board_id, &request_id, "create_board", serde_json::json!({
        "goals": goals.iter().map(rich_json).collect::<Vec<_>>(),
        "origin": rich_json(&origin),
        "hints": hints.iter().map(rich_json).collect::<Vec<_>>(),
    }))
    .await?;
    Ok(board_id)
}

/// The collections and the internet setting of a new board, or the refusal of its sources.
///
/// The requested collections are kept as the person can read them. An empty list means no
/// document source, and it is stored as it stands: it never means every permitted
/// collection, so `chat::intersect_collections` does not apply to it. A board needs a
/// collection or the internet tools, and the internet tools need the deployment setting.
fn board_sources(requested: &[String], permitted: &[String], internet_requested: bool,
                 internet_enabled: bool) -> Result<(Vec<String>, bool), guard::InvalidInput> {
    let collections: Vec<String> = requested.iter().filter(|c| permitted.contains(c)).cloned().collect();
    if !requested.is_empty() && collections.is_empty() {
        return Err(guard::InvalidInput("You cannot read any of the selected collections.".into()));
    }
    let web = internet_requested && internet_enabled;
    if collections.is_empty() && !web {
        let text = if internet_enabled {
            "Select a collection or turn on internet tools."
        } else {
            "Select at least one collection."
        };
        return Err(guard::InvalidInput(text.into()));
    }
    Ok((collections, web))
}

/// The background text of a new board, which names its sources.
fn origin_text(collections: &[String], context: &str) -> String {
    let origin = if collections.is_empty() {
        format!("The investigation searches the web only. {}", clip(context))
    } else {
        format!("The investigation searches the collections {}. {}", collections.join(", "), clip(context))
    };
    origin.trim().to_string()
}

/// The refusal of a board without collections whose internet tools would turn off.
const WEB_ONLY_NEEDS_INTERNET: &str = "A board without collections needs internet tools.";

/// The internet setting of a board after a change to `on`, or the refusal. A board without
/// collections keeps its internet tools, because they are its only source.
fn internet_tools_change(board: &BoardRow, on: bool, internet_enabled: bool) -> Result<bool, guard::InvalidInput> {
    let on = on && internet_enabled;
    if !on && board.collections.is_empty() {
        return Err(guard::InvalidInput(WEB_ONLY_NEEDS_INTERNET.into()));
    }
    Ok(on)
}

/// A page loaded before the board commands calls this. It refuses, so the page reloads.
pub async fn create_board(_user: &CurrentUser, _request: BoardCreateRequest) -> anyhow::Result<String> {
    anyhow::bail!("This page is out of date. Reload the page and try again.")
}

/// Turn the internet tools of a board's later explores on or off. The command writer records
/// the change in a `settings_changed` event, which the snapshot and the explores read
/// (`effective_internet_tools`). The board row does not change, so a command that the
/// writer refuses changes nothing. A refused change (`internet_tools_change`) submits no command.
async fn set_internet_tools(user: &CurrentUser, board: BoardRow, request_id: &str,
                            on: bool) -> anyhow::Result<BoardCommandReceipt> {
    let on = internet_tools_change(&board, on, super::chat::gate::internet_tools_enabled())?;
    submit(user, &board.board_id, request_id, "set_internet_tools", serde_json::json!({"on": on})).await
}

/// The payload key of a `settings_changed` event that holds the internet setting of the
/// board (`SETTING_IN_EVENT` in `tasks/P_board/model.py`). An older event without it was
/// written together with the board row, so the row holds the setting.
const SETTING_IN_EVENT: &str = "setting_in_event";

/// The internet setting of a board: the newest `settings_changed` event that holds it, else
/// the board row. `events` are in fold order (`order_events`).
fn effective_internet_tools(board: &BoardRow, events: &[EventRow]) -> bool {
    events
        .iter()
        .rev()
        .filter(|e| e.event_type == "settings_changed")
        .find_map(|e| {
            let payload: serde_json::Value = serde_json::from_str(&e.payload_json).ok()?;
            payload[SETTING_IN_EVENT].as_bool().filter(|marked| *marked)?;
            Some(payload["internet_tools"].as_bool().unwrap_or(false))
        })
        .unwrap_or(board.internet_tools != 0)
}

/// One action of a member of the group of the board, as one command. The command writer
/// checks it against the committed state of the board, so a stale page cannot act on a newer
/// review or answer.
pub async fn board_command(user: &CurrentUser, board_id: String, request_id: String,
                           action: BoardAction) -> anyhow::Result<BoardCommandReceipt> {
    let (board, _) = readable_board_for(user, &board_id, "command", &request_id).await?;
    let (kind, body) = match action {
        BoardAction::AddHint { text } => {
            let text = person_text(user, &text).await?;
            if text.is_blank() {
                anyhow::bail!("The hint is empty.");
            }
            ("add_hint", serde_json::json!({"text": rich_json(&text)}))
        }
        BoardAction::RejectFact { fact_id, reason } => {
            let reason = person_text(user, &reason).await?;
            ("reject_fact", serde_json::json!({"fact_id": fact_id, "reason": rich_json(&reason)}))
        }
        BoardAction::SetPaused { paused } => ("set_paused", serde_json::json!({"paused": paused})),
        BoardAction::SetInternetTools { on } => return set_internet_tools(user, board, &request_id, on).await,
        BoardAction::Review { review_id, accept, correction, seen_seq, seen_unreviewed } => {
            let correction = person_text(user, &correction).await?;
            ("review_decision", serde_json::json!({
                "review_id": review_id, "accept": accept, "correction": rich_json(&correction),
                "seen_seq": seen_seq, "seen_unreviewed": seen_unreviewed,
            }))
        }
        BoardAction::Answer { goal, proposal_id, accept, correction, seen_seq, seen_unreviewed } => {
            let correction = person_text(user, &correction).await?;
            ("answer_decision", serde_json::json!({
                "goal": goal, "proposal_id": proposal_id, "accept": accept, "correction": rich_json(&correction),
                "seen_seq": seen_seq, "seen_unreviewed": seen_unreviewed,
            }))
        }
        BoardAction::AddGoal { text } => {
            let text = person_text(user, &text).await?;
            if text.is_blank() {
                anyhow::bail!("The goal is empty.");
            }
            ("add_goal", serde_json::json!({"text": rich_json(&text)}))
        }
        BoardAction::ExploreQuestion { fact_id, index, question } => {
            let question = person_text(user, &question).await?;
            match (index, question.is_blank()) {
                (Some(index), true) => ("explore_question", serde_json::json!({"fact_id": fact_id, "index": index})),
                (None, false) => ("explore_question", serde_json::json!({"fact_id": fact_id, "question": rich_json(&question)})),
                _ => anyhow::bail!("Name an open question or write a question."),
            }
        }
        BoardAction::Reopen { expected_id } => ("extend_budget", serde_json::json!({"expected_id": expected_id})),
    };
    submit(user, &board.board_id, &request_id, kind, body).await
}

/// The state of one command of a board that the caller reads.
pub async fn board_command_status(user: &CurrentUser, board_id: String,
                                  request_id: String) -> anyhow::Result<BoardCommandReceipt> {
    readable_board_for(user, &board_id, "command status", &request_id).await?;
    command_state(&board_id, &person_request(&request_id)?).await
}

/// The fact that an intent of a board that the caller reads concluded in, or `None` while it
/// has none. A fact whose event is not written yet is not shown.
pub async fn board_fact_for_intent(user: &CurrentUser, board_id: String,
                                   intent_id: String) -> anyhow::Result<Option<String>> {
    readable_board(user, &board_id).await?;
    let client = get_global_client();
    // A board explore chat names an intent id outside ASCII by its `node_key`.
    let intent_id = if intent_id.is_ascii() && intent_id.starts_with('x') {
        let ids: Vec<String> = client
            .query("SELECT DISTINCT intent_id FROM board_intents FINAL WHERE board_id = ?")
            .bind(&board_id)
            .fetch_all()
            .await?;
        ids.into_iter()
            .find(|id| !id.is_ascii() && common::board_types::node_key(id) == intent_id)
            .unwrap_or(intent_id)
    } else {
        intent_id
    };
    let facts = client
        .query("SELECT ?fields FROM board_facts FINAL WHERE board_id = ? AND intent_id = ?")
        .bind(&board_id)
        .bind(&intent_id)
        .fetch_all::<FactRow>()
        .await?;
    if facts.is_empty() {
        return Ok(None);
    }
    // The conclusion of the intent, and each replacement of its finding (`fact_replaced`
    // names the intent in its payload).
    let events = client
        .query("SELECT ?fields FROM board_events FINAL WHERE board_id = ? AND \
                ((event_type = 'explore_concluded' AND subject = ?) OR \
                 (event_type = 'fact_replaced' AND JSONExtractString(payload_json, 'intent_id') = ?))")
        .bind(&board_id)
        .bind(&intent_id)
        .bind(&intent_id)
        .fetch_all::<EventRow>()
        .await?;
    let published = published(&events);
    let mut concluded: HashSet<String> = HashSet::new();
    let mut replaced: HashSet<String> = HashSet::new();
    for event in &events {
        let payload: serde_json::Value = serde_json::from_str(&event.payload_json).unwrap_or_default();
        if event.event_type == "fact_replaced" {
            replaced.insert(event.subject.clone());
            concluded.extend(payload["new_fact_id"].as_str().map(str::to_string));
        } else {
            concluded.extend(payload["fact_id"].as_str().map(str::to_string));
        }
    }
    Ok(facts
        .into_iter()
        .find(|f| is_visible(f, &published) && !replaced.contains(&f.fact_id)
            && (f.request_id.is_empty() || concluded.contains(&f.fact_id)))
        .map(|f| f.fact_id))
}

/// The word of a board status in an event line.
fn status_word(status: &str) -> &str {
    match status {
        "review" => "waits for review",
        "completed" => "complete",
        other => other,
    }
}

/// The budget change of a budget event, in brackets after its fixed text. Empty for another
/// event. The page writes the person's text after the fixed text.
fn grant_text(grant: Option<i64>) -> String {
    match grant {
        Some(n) if n > 0 => format!(" (budget +{n} explores)"),
        Some(_) => " (budget unchanged, the board is at its explore limit)".to_string(),
        None => String::new(),
    }
}

/// The fixed text of one event and the text that a person wrote in it, from its type and
/// payload. `slug` gives the display name of a node id, and `grant` the budget change of the
/// event (`summary_json.grants`). The person's text (a hint, a rejection reason, a
/// correction) is the second value, so the page can set it apart.
fn summarise(event_type: &str, subject: &str, payload: &serde_json::Value,
             slug: &dyn Fn(&str) -> String, grant: Option<i64>) -> (String, String) {
    let text = |key: &str| payload[key].as_str().unwrap_or("").to_string();
    let fixed = |summary: String| (summary, String::new());
    let grown = grant_text(grant);
    match event_type {
        "board_created" => fixed("The board was created.".to_string()),
        "hint_added" => (format!("Added a hint{grown}"), text("text")),
        "fact_rejected" => (format!("Rejected {}{grown}", slug(subject)), text("reason")),
        "fact_replaced" => (format!("{} was replaced by {}", slug(subject), slug(&text("new_fact_id"))), text("reason")),
        "pause_requested" => fixed("A pause was requested.".to_string()),
        "resume_requested" => fixed("A resume was requested.".to_string()),
        "review_accepted" => match payload["unanswered"].as_array().map(|a| a.len()).unwrap_or(0) {
            0 => fixed("The board was finished. It is complete.".to_string()),
            1 => fixed("The board was finished. It is complete, and 1 goal is not answered.".to_string()),
            n => fixed(format!("The board was finished. It is complete, and {n} goals are not answered.")),
        },
        "review_rejected" => (format!("Continued the board with a correction{grown}"), text("correction")),
        "goal_answer_accepted" => fixed(format!("Accepted the answer of {}.", slug(subject))),
        "goal_answer_rejected" => (format!("Rejected the answer of {}{grown}", slug(&text("goal"))), text("correction")),
        "drop_requested" => fixed("The board was dropped.".to_string()),
        "goal_added" => (format!("Added the goal {}{grown}", slug(subject)), text("text")),
        "question_explored" if payload["own"].as_bool().unwrap_or(false) => {
            (format!("Asked a question about {} in {}{grown}", slug(&text("fact_id")), slug(subject)), text("question"))
        }
        "question_explored" => (format!("Asked to explore a question of {}{grown}", slug(&text("fact_id"))), text("question")),
        "budget_extended" => fixed(match payload["grant"].as_u64().or(grant.map(|g| g.max(0) as u64)) {
            Some(n) if n > 0 => format!("Reopened the board with {n} more explores."),
            _ => "Reopened the board with the remaining budget.".to_string(),
        }),
        "status_changed" => fixed(format!(
            "The board status changed from {} to {}.",
            status_word(&text("prior")),
            status_word(&text("status"))
        )),
        "settings_changed" => fixed(if payload["internet_tools"].as_bool().unwrap_or(false) {
            "The internet tools were turned on for later explores.".to_string()
        } else {
            "The internet tools were turned off for later explores.".to_string()
        }),
        "reason_started" if payload["final"].as_bool().unwrap_or(false) => fixed(format!(
            "Final assessment {subject} of the budget of {} explores started.",
            payload["assessed_budget"]
        )),
        "reason_started" => fixed(format!("Assessment {subject} started.")),
        "reason_result" => {
            let outcome = text("outcome");
            let problems = payload["problems"].as_array().map(|p| p.len()).unwrap_or(0);
            let count = |key: &str| payload[key].as_array().map(|i| i.len()).unwrap_or(0);
            let detail = match outcome.as_str() {
                "intents" => format!("{} new intents", count("intents")),
                "review" => "it proposes an answer for every open goal".to_string(),
                "partial" => format!("it proposes {} answers and {} new intents", count("proposals"), count("intents")),
                "noop" => "no new intent".to_string(),
                "model_failure" => format!("the model request failed: {}", text("error")),
                _ => format!("an invalid reply {}", text("error")),
            };
            let checks = if problems > 0 { format!(", {problems} checks changed it") } else { String::new() };
            let name = if payload["final"].as_bool().unwrap_or(false) { "Final assessment" } else { "Assessment" };
            fixed(format!("{name} {subject}: {detail}{checks}."))
        }
        "final_assessment_ended" => fixed(format!(
            "The final assessment of the budget of {} explores ended: {}.",
            payload["assessed_budget"],
            text("outcome")
        )),
        "explore_started" => fixed(format!("Explore of {} started, attempt {}.", slug(subject), payload["attempt"])),
        "explore_concluded" => fixed(format!("{} concluded in {} ({}).", slug(subject), slug(&text("fact_id")), text("kind"))),
        "explore_failed" => fixed(format!("{} failed: {}", slug(subject), text("error"))),
        "explore_cancelled" => fixed(format!("{} was cancelled: {}", slug(subject), text("error"))),
        "explore_question" => fixed(format!("{} asked a question: {}", slug(subject), text("question"))),
        "review_proposed" => fixed(match text("reason").as_str() {
            "budget" => format!(
                "The board used its budget of {} explores and waits for review.",
                payload["max_explores"]
            ),
            "stalled" => "The assessments gave no usable direction, and the board waits for review.".to_string(),
            _ => format!("The board went to review: {}", text("statement")),
        }),
        other => fixed(other.replace('_', " ")),
    }
}

/// The references of the visible facts and of the events of a board, once each, in
/// handle order. The command writer numbers them for the whole board.
fn board_references(facts: &[FactRow], events: &[EventRow]) -> Vec<common::links::ChatReference> {
    let mut out: Vec<common::links::ChatReference> = Vec::new();
    let stored = facts.iter().map(|f| &f.references_json).chain(events.iter().map(|e| &e.references_json));
    for reference in stored.flat_map(|json| common::links::references_from_json(json)) {
        if !out.iter().any(|r| r.handle == reference.handle) {
            out.push(reference);
        }
    }
    out.sort_by_key(|r| common::links::marker_number(&r.handle));
    out
}

/// The whole board.
pub async fn board_snapshot(user: &CurrentUser, board_id: String) -> anyhow::Result<BoardSnapshot> {
    let (board, access) = readable_board_for(user, &board_id, "snapshot", "").await?;
    read_snapshot(board, access.delete).await
}

/// The whole board of a row that the caller already checked with `readable_board`.
/// `can_delete` is the drop right of the caller.
async fn read_snapshot(board: BoardRow, can_delete: bool) -> anyhow::Result<BoardSnapshot> {
    let board_id = board.board_id.clone();
    let client = get_global_client();
    let state = client
        .query("SELECT ?fields FROM board_state FINAL WHERE board_id = ?")
        .bind(&board_id)
        .fetch_all::<StateRow>()
        .await?
        .into_iter()
        .next();
    let events = order_events(
        client
            .query("SELECT ?fields FROM board_events FINAL WHERE board_id = ? ORDER BY created_at, event_id")
            .bind(&board_id)
            .fetch_all::<EventRow>()
            .await?,
    );
    let visible = published(&events);
    let internet_tools = effective_internet_tools(&board, &events);
    let facts: Vec<FactRow> = client
        .query("SELECT ?fields FROM board_facts FINAL WHERE board_id = ? ORDER BY created_at, fact_id")
        .bind(&board_id)
        .fetch_all::<FactRow>()
        .await?
        .into_iter()
        .filter(|f| is_visible(f, &visible))
        .collect();
    let citations = client
        .query("SELECT ?fields FROM board_fact_citations FINAL WHERE board_id = ? ORDER BY fact_id, label")
        .bind(&board_id)
        .fetch_all::<CitationRow>()
        .await?;
    let intents = client
        .query("SELECT ?fields FROM board_intents FINAL WHERE board_id = ? ORDER BY created_at, intent_id")
        .bind(&board_id)
        .fetch_all::<IntentRow>()
        .await?;
    let marks = event_facts(&events);
    let references = board_references(&facts, &events);
    let labels = read_labels(std::slice::from_ref(&board_id)).await?;
    let label = |node: &str| labels.get(&(board_id.clone(), node.to_string()));
    let summary: serde_json::Value = state
        .as_ref()
        .and_then(|s| serde_json::from_str(&s.summary_json).ok())
        .unwrap_or_default();
    let facts: Vec<BoardFact> = facts
        .into_iter()
        .map(|f| {
            let cited = citations
                .iter()
                .filter(|c| c.fact_id == f.fact_id)
                .map(|c| BoardCitation {
                    label: c.label.clone(),
                    collection_dataset: c.collection_dataset.clone(),
                    collectionname: c.collectionname.clone(),
                    file_hash: c.file_hash.clone(),
                    path: c.path.clone(),
                    page_id: c.page_id,
                    quote: c.quote.clone(),
                    quote_verified: c.quote_verified != 0,
                })
                .collect();
            let mut fact = board_fact(f, &marks, cited);
            let id = fact.fact_id.clone();
            label_fact(&mut fact, label(&id));
            fact
        })
        .collect();
    let intents: Vec<BoardIntent> = intents
        .into_iter()
        .map(|i| {
            let mut intent = board_intent(i, &marks, &summary);
            let id = intent.intent_id.clone();
            label_intent(&mut intent, label(&id));
            intent
        })
        .collect();
    let slugs: HashMap<String, String> = facts
        .iter()
        .map(|f| (f.fact_id.clone(), f.slug.clone()))
        .chain(intents.iter().map(|i| (i.intent_id.clone(), i.slug.clone())))
        .collect();
    let slug = |id: &str| slugs.get(id).cloned().unwrap_or_else(|| id.to_string());
    let status = state.as_ref().map(|s| s.status.clone()).unwrap_or_else(|| "active".to_string());
    let max_explores = summary["max_explores"].as_u64().unwrap_or(u64::from(BASE_EXPLORES)) as u32;
    let answers_accepted = answers(&summary, "answers_accepted");
    let review_id = summary["decision_id"].as_str().unwrap_or("").to_string();
    let limit_reached = summary["limit_reached"].as_bool().unwrap_or(false);
    let open_goal = facts
        .iter()
        .any(|f| f.kind == "goal" && !answers_accepted.iter().any(|a| a.goal == f.fact_id));
    let reopened = summary["extended"].as_array().is_some_and(|ids| ids.iter().any(|id| id.as_str() == Some(&review_id)));
    let reopen_grant = (matches!(status.as_str(), "review" | "completed")
        && !review_id.is_empty()
        && open_goal
        && !limit_reached
        && !reopened)
        .then(|| EXTENSION_EXPLORES.min(EXPLORE_LIMIT.saturating_sub(max_explores)));
    let final_running = summary["final_ops"]
        .as_object()
        .is_some_and(|ops| ops.values().any(|op| op["state"] == "running"));
    let grants = &summary["grants"];
    Ok(BoardSnapshot {
        review_id,
        review_reason: summary["review_reason"].as_str().unwrap_or("").to_string(),
        not_answered: strings(&summary["not_answered"]),
        unreviewed: strings(&summary["unreviewed"]),
        snapshot_seq: summary["snapshot_seq"].as_u64().unwrap_or(0),
        references,
        limit_reached,
        reopen_grant,
        final_running,
        summary: label("").map(|l| l.summary.clone()).unwrap_or_default(),
        status,
        explores_used: state.as_ref().map(|s| s.explores_used).unwrap_or(0),
        reasons_done: state.as_ref().map(|s| s.reasons_done).unwrap_or(0),
        stall_count: state.as_ref().map(|s| u32::from(s.stall_count)).unwrap_or(0),
        review_statement: summary["review_statement"].as_str().unwrap_or("").to_string(),
        answers_proposed: answers(&summary, "answers_proposed"),
        answers_accepted,
        max_explores,
        explore_steps: summary["explore_steps"].as_u64().unwrap_or(u64::from(BASE_EXPLORE_STEPS)) as u32,
        facts,
        intents,
        events: events
            .into_iter()
            .map(|e| {
                let payload: serde_json::Value = serde_json::from_str(&e.payload_json).unwrap_or_default();
                let (summary, quote) = summarise(&e.event_type, &e.subject, &payload, &slug, grants[&e.event_id].as_i64());
                BoardEvent {
                    summary,
                    quote,
                    created_ms: millis(e.created_at),
                    event_id: e.event_id,
                    event_type: e.event_type,
                    actor: e.actor,
                    subject: e.subject,
                }
            })
            .collect(),
        board: BoardDefinition {
            created_ms: millis(board.created_at),
            board_id: board.board_id,
            owner: board.owner,
            title: board.title,
            goal: board.goal,
            context: board.context,
            collections: board.collections,
            llm_model: board.llm_model,
            max_parallel: board.max_parallel,
            internet_tools: internet_tools && super::chat::gate::internet_tools_enabled(),
            language: board.language,
            owner_group: board.owner_group,
            can_delete,
        },
    })
}

/// The person actions of a page loaded before the board commands. Each refuses, so the page
/// reloads and sends its actions through `board_command`.
const OUTDATED_PAGE: &str = "This page is out of date. Reload the page and try again.";

pub async fn board_add_hint(_user: &CurrentUser, _board_id: String, _text: String) -> anyhow::Result<()> {
    anyhow::bail!(OUTDATED_PAGE)
}

pub async fn board_add_goal(_user: &CurrentUser, _board_id: String, _text: String) -> anyhow::Result<()> {
    anyhow::bail!(OUTDATED_PAGE)
}

pub async fn board_explore_question(_user: &CurrentUser, _board_id: String, _fact_id: String,
                                    _index: u32) -> anyhow::Result<()> {
    anyhow::bail!(OUTDATED_PAGE)
}

pub async fn board_reject_fact(_user: &CurrentUser, _board_id: String, _fact_id: String,
                               _reason: String) -> anyhow::Result<()> {
    anyhow::bail!(OUTDATED_PAGE)
}

pub async fn board_set_paused(_user: &CurrentUser, _board_id: String, _paused: bool) -> anyhow::Result<()> {
    anyhow::bail!(OUTDATED_PAGE)
}

pub async fn board_set_internet_tools(_user: &CurrentUser, _board_id: String, _on: bool) -> anyhow::Result<()> {
    anyhow::bail!(OUTDATED_PAGE)
}

pub async fn board_review(_user: &CurrentUser, _board_id: String, _accept: bool,
                          _correction: String) -> anyhow::Result<()> {
    anyhow::bail!(OUTDATED_PAGE)
}

pub async fn board_answer(_user: &CurrentUser, _board_id: String, _goal: String, _reason_no: u32,
                          _accept: bool, _correction: String) -> anyhow::Result<()> {
    anyhow::bail!(OUTDATED_PAGE)
}

#[derive(Debug, Clone, clickhouse::Row, serde::Deserialize)]
struct AssessmentRow {
    prompt: String,
    reply: String,
    error: String,
    model: String,
}

/// The prompt, the reply and the outcome of one assessment. An assessment that ran before the
/// prompts were stored has no row, and shows the reply that its event holds.
pub async fn board_assessment(user: &CurrentUser, board_id: String, reason_no: u32) -> anyhow::Result<BoardAssessment> {
    readable_board(user, &board_id).await?;
    let client = get_global_client();
    let event = client
        .query("SELECT ?fields FROM board_events FINAL WHERE board_id = ? AND event_type = 'reason_result' AND subject = ?")
        .bind(&board_id)
        .bind(reason_no.to_string())
        .fetch_all::<EventRow>()
        .await?
        .into_iter()
        .next()
        .ok_or_else(|| anyhow::anyhow!("the board has no assessment {reason_no}"))?;
    let row = client
        .query("SELECT prompt, reply, error, model FROM board_assessments FINAL WHERE board_id = ? AND reason_no = ?")
        .bind(&board_id)
        .bind(reason_no)
        .fetch_all::<AssessmentRow>()
        .await?
        .into_iter()
        .next();
    let payload: serde_json::Value = serde_json::from_str(&event.payload_json).unwrap_or_default();
    Ok(assessment_of(reason_no, millis(event.created_at), &payload, row))
}

fn assessment_of(reason_no: u32, created_ms: i64, payload: &serde_json::Value, row: Option<AssessmentRow>) -> BoardAssessment {
    let text = |key: &str| payload[key].as_str().unwrap_or("").to_string();
    let number = |key: &str| payload[key].as_u64().unwrap_or(0);
    let mut out = BoardAssessment {
        reason_no,
        created_ms,
        outcome: text("outcome"),
        model: text("model"),
        latency_ms: number("latency_ms"),
        prompt_tokens: number("prompt_tokens"),
        completion_tokens: number("completion_tokens"),
        problems: strings(&payload["problems"]),
        reply: text("raw"),
        error: text("error"),
        ..Default::default()
    };
    if let Some(row) = row {
        out.prompt = row.prompt;
        out.reply = row.reply;
        out.error = row.error;
        if !row.model.is_empty() {
            out.model = row.model;
        }
        out.stored = true;
    }
    out
}

/// Drop a board: tombstone its definition, cancel its command writer and its running
/// explores, delete its explore sessions through the chat deletion path, and delete the rows
/// of its nine tables. The command writer refuses every command of a tombstoned board, so no
/// command writes after the delete.
pub async fn board_drop(user: &CurrentUser, board_id: String) -> anyhow::Result<()> {
    // The creator and administrators drop a board. Another member gets 403, and a person
    // outside the group gets not-found.
    let mut board = match live_board(user, &board_id).await? {
        Some((row, access)) if access.delete => row,
        Some((_, access)) if access.read => {
            return Err(guard::Forbidden(super::chat::ONLY_CREATOR_DELETES.into()).into());
        }
        _ => anyhow::bail!("board {}", guard::NOT_FOUND),
    };
    board.is_deleted = 1;
    board.updated_at = now();
    insert_row("boards", &board).await?;
    let commands = format!("board-commands-{board_id}");
    if let Err(e) = crate::api::chat::cancel_workflow(&commands).await {
        tracing::warn!("could not cancel {commands}: {e:#}");
    }
    let client = get_global_client();
    let running: Vec<String> = client
        .query("SELECT intent_id FROM board_intents FINAL WHERE board_id = ? AND state = 'running'")
        .bind(&board_id)
        .fetch_all()
        .await?;
    for intent_id in running {
        let workflow_id = common::board_types::explore_workflow_id(&board_id, &intent_id);
        if let Err(e) = crate::api::chat::cancel_workflow(&workflow_id).await {
            tracing::warn!("could not cancel {workflow_id}: {e:#}");
        }
    }
    let sessions: Vec<String> = client
        .query("SELECT session_id FROM chat_sessions FINAL WHERE username = ? AND startsWith(session_id, ?) AND is_deleted = 0")
        .bind(&board.owner)
        .bind(format!("{BOARD_SESSION_PREFIX}{board_id}-"))
        .fetch_all()
        .await?;
    for session_id in sessions {
        crate::db_chat::delete_session(&board.owner, &session_id).await?;
    }
    for table in ["board_events", "board_state", "board_intents", "board_facts", "board_fact_citations",
                  "board_labels", "board_assessments", "board_command_inputs", "board_command_receipts"] {
        client
            .query(&format!("DELETE FROM {table} WHERE board_id = ?"))
            .bind(&board_id)
            .execute()
            .await?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn event(event_type: &str, subject: &str, payload: serde_json::Value, second: i64) -> EventRow {
        EventRow {
            board_id: "b".into(),
            event_id: format!("e{second}"),
            event_type: event_type.into(),
            actor: "alice".into(),
            subject: subject.into(),
            payload_json: payload.to_string(),
            created_at: OffsetDateTime::from_unix_timestamp(second).unwrap(),
            references_json: String::new(),
        }
    }

    fn names(list: &[&str]) -> Vec<String> {
        list.iter().map(|s| s.to_string()).collect()
    }

    fn board_row(collections: &[&str], internet_tools: u8) -> BoardRow {
        let t = OffsetDateTime::from_unix_timestamp(0).unwrap();
        BoardRow {
            board_id: "b".into(), owner: "alice".into(), title: "t".into(), goal: "g".into(),
            context: String::new(), collections: names(collections), llm_model: String::new(),
            max_explores: BASE_EXPLORES, max_parallel: MAX_PARALLEL,
            explore_step_budget: BASE_EXPLORE_STEPS, internet_tools, language: String::new(),
            created_at: t,
            updated_at: t, is_deleted: 0, owner_group: "team".into(),
        }
    }

    #[test]
    fn a_board_needs_a_readable_collection_or_the_internet_tools() {
        let permitted = names(&["enron", "tables"]);
        let refused = |requested: &[&str], internet: bool, enabled: bool| {
            board_sources(&names(requested), &permitted, internet, enabled).unwrap_err().0
        };
        assert_eq!(refused(&[], false, true), "Select a collection or turn on internet tools.");
        assert_eq!(refused(&[], true, false), "Select at least one collection.");
        assert_eq!(refused(&[], false, false), "Select at least one collection.");
        assert_eq!(refused(&["epstein"], true, true), "You cannot read any of the selected collections.");
        // Web only: the empty list is kept as it stands, not widened to every permitted collection.
        assert_eq!(board_sources(&[], &permitted, true, true).unwrap(), (vec![], true));
        assert_eq!(board_sources(&names(&["enron", "epstein"]), &permitted, true, false).unwrap(),
                   (names(&["enron"]), false));
        assert_eq!(board_sources(&names(&["tables"]), &permitted, false, true).unwrap(),
                   (names(&["tables"]), false));
    }

    #[test]
    fn the_background_of_a_board_names_its_sources() {
        assert_eq!(origin_text(&[], " The mill. "), "The investigation searches the web only. The mill.");
        assert_eq!(origin_text(&names(&["enron", "tables"]), ""),
                   "The investigation searches the collections enron, tables.");
    }

    #[test]
    fn a_board_without_collections_keeps_its_internet_tools() {
        let web_only = board_row(&[], 1);
        assert_eq!(internet_tools_change(&web_only, false, true).unwrap_err().0, WEB_ONLY_NEEDS_INTERNET);
        assert_eq!(internet_tools_change(&web_only, true, false).unwrap_err().0, WEB_ONLY_NEEDS_INTERNET);
        assert!(internet_tools_change(&web_only, true, true).unwrap());
        let documents = board_row(&["enron"], 1);
        assert!(!internet_tools_change(&documents, false, true).unwrap());
        assert!(!internet_tools_change(&documents, true, false).unwrap());
    }

    #[test]
    fn an_internet_change_writes_no_board_row_and_submits_after_the_check() {
        // The command writer records an accepted change. A refusal must leave the setting.
        let source = include_str!("boards.rs");
        let body = &source[source.find("async fn set_internet_tools").unwrap()..];
        let body = &body[..body.find("\n}\n").unwrap()];
        assert!(!body.contains("insert_row"));
        let check = body.find("internet_tools_change(").unwrap();
        assert!(check < body.find("submit(").unwrap());
    }

    #[test]
    fn the_internet_setting_is_the_newest_marked_event_else_the_board_row() {
        let setting = |id: &str, payload: serde_json::Value, ms: i64| event("settings_changed", id, payload, ms);
        let board = board_row(&["enron"], 1);
        assert!(effective_internet_tools(&board, &[]));
        // A legacy event was written with the row, so the row decides.
        let legacy = setting("", serde_json::json!({"internet_tools": false}), 10);
        assert!(effective_internet_tools(&board, &[legacy.clone()]));
        let off = setting("", serde_json::json!({"internet_tools": false, "setting_in_event": true}), 20);
        let on = setting("", serde_json::json!({"internet_tools": true, "setting_in_event": true}), 30);
        assert!(!effective_internet_tools(&board, &[legacy.clone(), off.clone()]));
        assert!(effective_internet_tools(&board_row(&["enron"], 0), &[off.clone(), on.clone()]));
        assert!(!effective_internet_tools(&board, &[on, off]));
    }

    #[test]
    fn a_rejection_names_who_when_and_why_and_a_correction_names_the_facts_it_corrects() {
        let events = vec![
            event("fact_rejected", "f1.1", serde_json::json!({"reason": "wrong year"}), 10),
            event("reason_result", "2", serde_json::json!({"outcome": "review", "review": {"from": ["f1.2", "f2.1"]}}), 20),
            // Written before the event held `from`: the newest review gives the facts.
            event("review_rejected", "c1", serde_json::json!({"correction": "no"}), 30),
            event("review_rejected", "c2", serde_json::json!({"correction": "no", "from": ["f3.1"]}), 40),
        ];
        let marks = event_facts(&events);
        assert_eq!(marks.rejections["f1.1"], ("alice".to_string(), 10_000, "wrong year".to_string()));
        assert_eq!(marks.corrects["c1"], vec!["f1.2".to_string(), "f2.1".to_string()]);
        assert_eq!(marks.corrects["c2"], vec!["f3.1".to_string()]);
    }

    #[test]
    fn a_replaced_finding_is_rejected_by_the_repair_and_names_its_replacement() {
        let mut replaced = event("fact_replaced", "fact-placeholder",
                                 serde_json::json!({"new_fact_id": "finding-contract-2001", "reason": "placeholder text"}), 50);
        replaced.actor = "repair".to_string();
        let marks = event_facts(&[replaced]);
        assert_eq!(marks.rejections["fact-placeholder"], ("repair".to_string(), 50_000, "placeholder text".to_string()));
        assert_eq!(marks.replaced["fact-placeholder"], "finding-contract-2001");
        let slug = |id: &str| id.to_string();
        let line = summarise("fact_replaced", "fact-placeholder",
                             &serde_json::json!({"new_fact_id": "finding-contract-2001", "reason": "placeholder text"}), &slug, None);
        assert_eq!(line, ("fact-placeholder was replaced by finding-contract-2001".to_string(), "placeholder text".to_string()));
    }

    #[test]
    fn an_event_names_nodes_by_slug_and_keeps_the_persons_text_apart() {
        let slugs: HashMap<&str, &str> = [("f1.2", "fact-raptor-capacity"), ("i1.2", "intent-find-raptor")].into();
        let slug = |id: &str| slugs.get(id).map(|s| s.to_string()).unwrap_or_else(|| id.to_string());
        let concluded = summarise("explore_concluded", "i1.2", &serde_json::json!({"fact_id": "f1.2", "kind": "sourced"}), &slug, None);
        assert_eq!(concluded, ("intent-find-raptor concluded in fact-raptor-capacity (sourced).".to_string(), String::new()));
        let rejected = summarise("fact_rejected", "f1.2", &serde_json::json!({"reason": "wrong year"}), &slug, Some(4));
        assert_eq!(rejected, ("Rejected fact-raptor-capacity (budget +4 explores)".to_string(), "wrong year".to_string()));
        let hint = summarise("hint_added", "", &serde_json::json!({"text": "look at May"}), &slug, Some(0));
        assert_eq!(hint, ("Added a hint (budget unchanged, the board is at its explore limit)".to_string(), "look at May".to_string()));
        let goal = summarise("goal_added", "goal-2", &serde_json::json!({"text": "Find the auditor"}), &slug, None);
        assert_eq!(goal.1, "Find the auditor");
        let question = summarise("question_explored", "i0.7", &serde_json::json!({"fact_id": "f1.2", "question": "Who?"}), &slug, None);
        assert_eq!(question, ("Asked to explore a question of fact-raptor-capacity".to_string(), "Who?".to_string()));
        let own = summarise("question_explored", "i1.2", &serde_json::json!({"fact_id": "f1.2", "own": true, "question": "When?"}), &slug, None);
        assert_eq!(own, ("Asked a question about fact-raptor-capacity in intent-find-raptor".to_string(), "When?".to_string()));
        let accepted = summarise("goal_answer_accepted", "goal-2", &serde_json::json!({}), &slug, None);
        assert_eq!(accepted.0, "Accepted the answer of goal-2.");
        let rejected = summarise("goal_answer_rejected", "c1", &serde_json::json!({"goal": "goal-2", "correction": "no"}), &slug, None);
        assert_eq!(rejected, ("Rejected the answer of goal-2".to_string(), "no".to_string()));
        let started = summarise("reason_started", "3", &serde_json::json!({}), &slug, None);
        assert_eq!(started.0, "Assessment 3 started.");
        let correction = summarise("review_rejected", "c1", &serde_json::json!({"correction": "no"}), &slug, None);
        assert_eq!(correction.1, "no");
        let reopened = summarise("budget_extended", "", &serde_json::json!({"grant": 20}), &slug, Some(20));
        assert_eq!(reopened.0, "Reopened the board with 20 more explores.");
        let resumed = summarise("budget_extended", "", &serde_json::json!({"grant": 0}), &slug, Some(0));
        assert_eq!(resumed.0, "Reopened the board with the remaining budget.");
        let status = summarise("status_changed", "review", &serde_json::json!({"prior": "active", "status": "review"}), &slug, None);
        assert_eq!(status.0, "The board status changed from active to waits for review.");
        let budget = summarise("review_proposed", "budget", &serde_json::json!({"reason": "budget", "max_explores": 80}), &slug, None);
        assert_eq!(budget.0, "The board used its budget of 80 explores and waits for review.");
    }

    #[test]
    fn events_follow_the_fold_order_and_a_status_row_follows_its_cause() {
        let events = vec![
            event("board_created", "", serde_json::json!({}), 10),
            event("hint_added", "", serde_json::json!({"seq": 2, "request_id": "web:b"}), 20),
            event("status_changed", "paused", serde_json::json!({"causal_event_id": "e30", "ordinal": 0}), 30),
            event("pause_requested", "", serde_json::json!({"seq": 1, "request_id": "web:a"}), 30),
            event("status_changed", "active", serde_json::json!({"causal_event_id": "e99", "ordinal": 0}), 5),
        ];
        let order: Vec<String> = order_events(events.clone()).into_iter().map(|e| e.event_type).collect();
        assert_eq!(order, vec!["board_created", "pause_requested", "status_changed", "hint_added", "status_changed"]);
        let seen = published(&events);
        assert!(seen.contains("web:a") && seen.contains("web:b") && seen.len() == 2);
        let fact = |request: &str| FactRow {
            board_id: "b".into(), fact_id: "fact-x".into(), kind: "sourced".into(), text: String::new(),
            intent_id: String::new(), session_id: String::new(), answer_seq: 0, open_questions: vec![],
            problems: vec![], created_by: String::new(), created_at: OffsetDateTime::UNIX_EPOCH,
            request_id: request.into(), references_json: String::new(),
        };
        assert!(is_visible(&fact(""), &seen) && is_visible(&fact("web:a"), &seen));
        assert!(!is_visible(&fact("explore_end:intent-x:1"), &seen), "a fact before its event is hidden");
    }

    #[test]
    fn the_references_of_a_board_are_listed_once_in_handle_order() {
        let reference = |n: usize| serde_json::json!({
            "handle": format!("[R{n}]"), "link": {"kind": "chat", "session_id": "s"}, "label": "c",
            "kind": "chat", "tool": "read_chat", "arguments": {"session_id": "s"}, "url": "/ai_chat/c/s/a/b",
        });
        let mut hint = event("hint_added", "", serde_json::json!({"text": "[R3] and [R1]"}), 2);
        hint.references_json = serde_json::json!([reference(3), reference(1)]).to_string();
        let mut again = event("hint_added", "", serde_json::json!({}), 3);
        again.references_json = serde_json::json!([reference(1)]).to_string();
        let handles: Vec<String> = board_references(&[], &[hint, again]).into_iter().map(|r| r.handle).collect();
        assert_eq!(handles, vec!["[R1]", "[R3]"]);
    }

    #[test]
    fn a_page_request_id_gets_the_person_prefix_and_an_unsafe_one_is_refused() {
        assert_eq!(person_request("a1-b2_c3").unwrap(), "web:a1-b2_c3");
        assert!(person_request("").is_err());
        assert!(person_request("reason_started:1").is_err(), "a page cannot name a worker request");
        assert!(person_request(&"x".repeat(65)).is_err());
    }

    #[test]
    fn a_label_or_its_fallback_names_a_node() {
        let label = LabelRow { board_id: "b".into(), node_id: "f1.1".into(), slug: "fact-x".into(),
                               title: "X Title".into(), summary: "x summary".into() };
        assert_eq!(node_label("f1.1", "some text", Some(&label)), ("fact-x".into(), "X Title".into(), "x summary".into()));
        let created = LabelRow { title: String::new(), summary: String::new(), ..label.clone() };
        assert_eq!(node_label("f1.1", "one two three four five", Some(&created)),
                   ("fact-x".into(), "one two three four".into(), "one two three four five".into()));
        let empty = LabelRow { slug: String::new(), ..label };
        assert_eq!(node_label("f1.1", "one two three four five", Some(&empty)).0, "f1.1");
        assert_eq!(node_label("f1.1", "one two three four five", None).1, "one two three four");
    }

    #[test]
    fn an_assessment_shows_its_stored_prompt_or_the_reply_of_its_event() {
        let payload = serde_json::json!({"outcome": "intents", "raw": "short reply", "model": "m1",
                                         "latency_ms": 900, "problems": ["dropped i1.2"]});
        let old = assessment_of(3, 10, &payload, None);
        assert!(!old.stored && old.prompt.is_empty());
        assert_eq!((old.reply.as_str(), old.model.as_str(), old.latency_ms), ("short reply", "m1", 900));
        assert_eq!(old.problems, vec!["dropped i1.2".to_string()]);
        let row = AssessmentRow { prompt: "p".into(), reply: "whole reply".into(), error: String::new(), model: "m2".into() };
        let new = assessment_of(3, 10, &payload, Some(row));
        assert!(new.stored);
        assert_eq!((new.prompt.as_str(), new.reply.as_str(), new.model.as_str()), ("p", "whole reply", "m2"));
    }

    #[test]
    fn the_summary_gives_the_proposed_and_the_accepted_answers() {
        let summary = serde_json::json!({
            "answers_proposed": [{"goal": "goal-2", "from": ["f1.2"], "statement": "b", "reason_no": 4,
                                  "proposed_ms": 1_000, "later_drops": [6, 7]}],
            "answers_accepted": [{"goal": "goal", "from": ["f1.1"], "statement": "a", "reason_no": 3}],
        });
        assert_eq!(answers(&summary, "answers_proposed"), vec![BoardReviewGoal {
            goal: "goal-2".into(), from: vec!["f1.2".into()], statement: "b".into(), reason_no: 4,
            proposed_ms: 1_000, later_drops: vec![6, 7], ..Default::default()
        }]);
        assert_eq!(answers(&summary, "answers_accepted")[0].goal, "goal");
        assert!(answers(&serde_json::json!({}), "answers_accepted").is_empty());
    }

    #[test]
    fn a_rejected_answer_corrects_its_facts_and_an_intent_names_its_question() {
        let events = vec![
            event("goal_answer_rejected", "c3", serde_json::json!({"goal": "goal-2", "from": ["f1.2"]}), 10),
            event("question_explored", "i0.1", serde_json::json!({"fact_id": "f1.2", "index": 1}), 20),
            event("question_explored", "i0.1", serde_json::json!({"fact_id": "f9.9", "index": 0}), 30),
            event("question_explored", "intent-when", serde_json::json!({"fact_id": "f1.2", "own": true}), 40),
        ];
        let marks = event_facts(&events);
        assert_eq!(marks.corrects["c3"], vec!["f1.2".to_string()]);
        assert_eq!(marks.asked["i0.1"], BoardQuestionRef { fact_id: "f1.2".into(), index: 1 });
        assert!(!marks.asked.contains_key("intent-when"), "an own question follows no open question");
    }
}
