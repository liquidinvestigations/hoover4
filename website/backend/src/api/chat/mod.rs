//! AI Chat API: sessions, trajectories, and asking the agent a question.
//!
//! The security property this module exists to hold: **an agent answering for a user
//! can only read collections that user could read in the search UI.** That is enforced
//! in one place. [`send_message`] resolves the live permission set and passes it to the
//! workflow, which passes it to the agent, which passes it to the MCP servers. The
//! collection selection stored on a session is a *preference*; it is intersected with
//! live permissions on every message, so a permission revoked after a chat started takes
//! effect on the next message.
//!
//! **Every chat belongs to one group** (`chat_sessions.owner_group`, `auth::item_access`).
//! Every member of the group reads the chat and continues it. Only the creator and
//! administrators delete it. A person outside the group gets "not found". The rows of a
//! session keep the creator (`chat_sessions.username`) as their storage key, so a turn of a
//! member writes under the creator's name and the agent runs with the creator's identity.
//! The collections of a turn are the session's collections that the group and the sender
//! can both read at the time of the turn.
//!
//! **Every turn is a Temporal workflow.** This process never holds an agent call open:
//! [`send_message`] writes the user row, reserves the transcript position and dispatches
//! `AgentRun`, then returns. The worker writes the answer back into the same tables the
//! poller was already reading, so a website restart, a closed tab or a timed-out request
//! costs nothing. The turn carries on and the page picks it up again.
//!
//! What follows from that, and is the whole reason for the shape of this module:
//!
//! * liveness is read from the transcript and the stream table, not from a registry in
//!   this process, and a stale turn asks Temporal whether a run of it waits for a model
//!   slot, see [`stream_state`];
//! * stopping a turn is a Temporal cancellation, not a flag another task polls;
//! * the admin live-run list is a Temporal visibility query, so it cannot show a run
//!   this process forgot about or hide one it never knew about;
//! * a new turn is refused by [`gate`] when no model server is configured or when
//!   `chat_enabled` is false.
//!   An in-flight turn is left to finish.

pub mod gate;
pub mod run_queue;

use std::time::{Duration, Instant};

use rand::RngCore;

use common::chat_types::{
    citation_handles, title_from_message, ChatOptions, ChatPollResult, ChatRole, ChatSendResult, ChatSessionDetail,
    ChatSessionItem, StreamToolRow, StreamTurn, MAX_MESSAGE_CHARS,
};
use common::current_user::CurrentUser;
use time::format_description::well_known::Rfc3339;

use crate::api::rate_limit::{check_and_record, RateLimitKind};
use crate::api::telemetry::{self, EVENT_LLM_CHAT_MESSAGE};
use crate::auth::{guard, item_access};
use crate::db_chat::{self, AppendMessageExtras, ChatSessionRow};

/// Cap on sessions returned to the history sidebar / homepage.
const SESSION_LIST_LIMIT: u32 = 100;

/// The session, when the caller may read it: a member of its group. "not found" otherwise,
/// so an id of another group reads as an id that does not exist.
pub async fn readable_session(user: &CurrentUser, session_id: &str) -> anyhow::Result<ChatSessionRow> {
    if let Some(row) = db_chat::get_session_by_id(session_id).await? {
        if item_access::access(user, &row.owner_group, &row.username).await?.read {
            return Ok(row);
        }
    }
    anyhow::bail!("chat session {}", guard::NOT_FOUND)
}

/// The chats of the groups of the user, with the explore sessions of the boards when
/// `include_boards` is true. The history shows those on request.
pub async fn list_chat_sessions(user: &CurrentUser, include_boards: bool) -> anyhow::Result<Vec<ChatSessionItem>> {
    let groups = item_access::member_groups(user).await?;
    let mut items = db_chat::list_sessions_of_groups(&groups, SESSION_LIST_LIMIT, include_boards).await?;
    for item in &mut items {
        item.can_delete = item_access::item_access(user, &groups, &item.owner_group, &item.owner).delete;
    }
    Ok(items)
}

/// One page of the chat history of the groups of the caller.
pub async fn page_chat_sessions(
    user: &CurrentUser,
    query: common::item_list::ItemListQuery,
) -> anyhow::Result<common::item_list::ItemPage<ChatSessionItem>> {
    let groups = item_access::member_groups(user).await?;
    let mut page = db_chat::page_sessions(&groups, &user.username, &query).await?;
    for item in &mut page.items {
        item.can_delete = item_access::item_access(user, &groups, &item.owner_group, &item.owner).delete;
    }
    Ok(page)
}

/// The most cited items of each kind that one card request reads.
const MAX_CARD_ITEMS: usize = 50;

/// The cards of the chats and boards that an answer cites, read with the rule of the reader
/// now. An item that the reader cannot read, or that no longer exists, has no card.
pub async fn cited_item_cards(
    user: &CurrentUser,
    chat_ids: Vec<String>,
    board_ids: Vec<String>,
) -> anyhow::Result<common::chat_items::CitedItemCards> {
    let groups = item_access::member_groups(user).await?;
    let chat_ids: Vec<String> = chat_ids.into_iter().take(MAX_CARD_ITEMS).collect();
    let board_ids: Vec<String> = board_ids.into_iter().take(MAX_CARD_ITEMS).collect();
    let mut chats = db_chat::sessions_of_groups_by_ids(&groups, &chat_ids).await?;
    for item in &mut chats {
        item.can_delete = item_access::item_access(user, &groups, &item.owner_group, &item.owner).delete;
    }
    let boards = crate::api::boards::list_boards_with(user, Some(&board_ids)).await?;
    Ok(common::chat_items::CitedItemCards { chats, boards })
}

/// Start a new conversation in `group`.
///
/// The creator must be a member of the group. The requested collections must be readable
/// by the group and by the creator, else the request is refused. An empty request selects
/// every collection that both can read.
pub async fn create_chat_session(
    user: &CurrentUser,
    group: String,
    collections: Vec<String>,
) -> anyhow::Result<String> {
    let group = item_access::require_member(user, &group).await?;
    let allowed = item_access::shared_collections(user, &group).await?;
    let selected = if collections.is_empty() {
        allowed
    } else {
        item_access::check_collections(&collections, &allowed)?
    };
    db_chat::create_session(&user.username, &group, "New chat", &selected).await
}

/// The groups that the user can choose for a new chat or board.
pub async fn group_choices(user: &CurrentUser) -> anyhow::Result<Vec<common::item_groups::GroupChoice>> {
    item_access::group_choices(user).await
}

/// The model steps of one turn of a session that the caller reads, for the narration of the
/// transcript. A session of another group is "not found", as in `get_chat_session`.
pub async fn turn_narration(
    user: &CurrentUser,
    session_id: String,
    turn_seq: u32,
) -> anyhow::Result<Vec<common::chat_types::NarrationStep>> {
    let row = readable_session(user, &session_id).await?;
    db_chat::turn_narration(&row.username, &session_id, turn_seq).await
}

pub async fn get_chat_session(
    user: &CurrentUser,
    session_id: String,
) -> anyhow::Result<ChatSessionDetail> {
    let row = readable_session(user, &session_id).await?;
    let access = item_access::access(user, &row.owner_group, &row.username).await?;
    let username = row.username.as_str();
    let messages = db_chat::list_messages(username, &session_id).await?;
    let available_collections = item_access::shared_collections(user, &row.owner_group).await?;
    let tail = stream_state(username, &session_id).await?;
    let (run_cited_handles, run_cited_refs) = run_citations(username, &session_id).await?;
    let todo_versions = todo_snapshots(username, &session_id, &messages).await?;
    let reports = pinned_reports(username, &session_id, &messages).await?;

    let options = row.options();
    Ok(ChatSessionDetail {
        session: ChatSessionItem {
            session_id: row.session_id,
            title: row.title,
            summary: row.summary,
            collections: row.collections,
            created_at: String::new(),
            updated_at: String::new(),
            message_count: messages.len() as u32,
            options,
            owner_group: row.owner_group,
            owner: row.username,
            can_delete: access.delete,
            running: false,
        },
        messages,
        available_collections,
        stream: tail.stream,
        active: tail.active,
        interrupted: tail.interrupted,
        queued: tail.queued,
        queued_for: tail.queued_for,
        run_cited_handles,
        run_cited_refs,
        todo_versions,
        reports,
    })
}

/// Every handle that a `cite_documents` result of the session issued, at every run depth,
/// and the document of each. The page marks a handle "not cited" only when it is absent
/// from this list and from the citation rows of the transcript.
async fn run_citations(
    username: &str,
    session_id: &str,
) -> anyhow::Result<(Vec<String>, Vec<common::chat_types::ChatDocRef>)> {
    let outputs = db_chat::session_citation_outputs(username, session_id).await?;
    let refs = common::chat_types::citation_refs(outputs.iter().map(String::as_str));
    Ok((citation_handles(outputs.iter().map(String::as_str)), refs))
}

fn todo_versions_in(messages: &[common::chat_types::ChatMessageItem]) -> Vec<u32> {
    let mut versions = Vec::new();
    for message in messages.iter().filter(|message| {
        matches!(message.tool_name.as_str(), "update_plan" | "read_todo" | "write_todo" | "edit_todo" | "mark_todo")
    }) {
        let value = serde_json::from_str::<serde_json::Value>(&message.tool_output).unwrap_or_default();
        let content = value.get("output").and_then(|value| value.get("content")).unwrap_or(&value);
        let parsed;
        let content = if let Some(text) = content.as_str() {
            parsed = serde_json::from_str::<serde_json::Value>(text).unwrap_or_default();
            &parsed
        } else {
            content
        };
        if let Some(version) = content.get("version").and_then(|value| value.as_u64()) {
            let version = version as u32;
            if version > 1 && !versions.contains(&(version - 1)) {
                versions.push(version - 1);
            }
            if !versions.contains(&version) {
                versions.push(version);
            }
        }
    }
    versions
}

async fn todo_snapshots(
    username: &str,
    session_id: &str,
    messages: &[common::chat_types::ChatMessageItem],
) -> anyhow::Result<Vec<common::chat_types::TodoSnapshot>> {
    db_chat::todo_snapshots(username, session_id, &todo_versions_in(messages)).await
}

/// The report versions that the answer rows of `messages` name.
async fn pinned_reports(
    username: &str,
    session_id: &str,
    messages: &[common::chat_types::ChatMessageItem],
) -> anyhow::Result<Vec<common::chat_types::WorkspaceVersion>> {
    let mut refs: Vec<common::chat_types::ReportRef> = Vec::new();
    for report in messages.iter().filter_map(|message| message.report_ref()) {
        if !refs.contains(&report) {
            refs.push(report);
        }
    }
    db_chat::workspace::versions(username, session_id, &refs).await
}

/// The workspace files of a session that the caller reads. A session of another group is
/// "not found", as in `get_chat_session`.
pub async fn workspace_files(
    user: &CurrentUser,
    session_id: String,
) -> anyhow::Result<Vec<common::chat_types::WorkspaceFile>> {
    let row = readable_session(user, &session_id).await?;
    db_chat::workspace::files(&row.username, &session_id).await
}

/// One version of a workspace file of a session that the caller reads, or the current
/// version when `version` is `None`.
pub async fn workspace_version(
    user: &CurrentUser,
    session_id: String,
    name: String,
    version: Option<u32>,
) -> anyhow::Result<common::chat_types::WorkspaceVersion> {
    let row = readable_session(user, &session_id).await?;
    db_chat::workspace::version(&row.username, &session_id, &name, version)
        .await?
        .ok_or_else(|| anyhow::anyhow!("the workspace has no file {name}"))
}

async fn capture_source_readable(
    user: &CurrentUser, group: &str, detail: &serde_json::Value,
) -> anyhow::Result<bool> {
    let Some(source) = detail.get("source") else { return Ok(true); };
    if let Some(items) = source.get("items").and_then(|v| v.as_array()) {
        for item in items {
            if !capture_item_readable(user, group, item).await? {
                return Ok(false);
            }
        }
        return Ok(true);
    }
    if source.get("item_kind").is_none() {
        return Ok(true);
    }
    capture_item_readable(user, group, source).await
}

async fn capture_item_readable(
    user: &CurrentUser, group: &str, source: &serde_json::Value,
) -> anyhow::Result<bool> {
    let Some(kind) = source.get("item_kind").and_then(|v| v.as_str()) else { return Ok(false); };
    let Some(id) = source.get("item_id").and_then(|v| v.as_str()) else { return Ok(false); };
    match kind {
        "chat" => {
            let Some(chat) = db_chat::get_session_by_id(id).await? else { return Ok(false); };
            Ok(item_access::in_run_group(group, &chat.owner_group)
                && item_access::access(user, &chat.owner_group, &chat.username).await?.read)
        }
        "board" => {
            match crate::api::boards::board_for_agent(user, id).await? {
                item_access::ItemLookup::Readable(board) =>
                    Ok(item_access::in_run_group(group, &board.board.owner_group)),
                _ => Ok(false),
            }
        }
        _ => Ok(false),
    }
}

pub async fn workspace_captures(
    user: &CurrentUser, session_id: String, sources: bool, cursor: String,
) -> anyhow::Result<common::chat_types::WorkspaceCapturePage> {
    use common::chat_types::{WorkspaceCapture, WorkspaceCapturePage};
    let session = readable_session(user, &session_id).await?;
    let collections = item_access::shared_collections(user, &session.owner_group).await?;
    let rows = db_chat::workspace::captures(&session.username, &session_id, &collections, &cursor, sources).await?;
    let next_cursor = rows.get(25).map(|_| rows[24].artifact_id.clone());
    let mut entries = Vec::new();
    for row in rows.into_iter().take(25) {
        let Ok(detail) = serde_json::from_str::<serde_json::Value>(&row.detail) else { continue; };
        let Some(version) = detail.get("version").and_then(|v| v.as_str()) else { continue; };
        if !capture_source_readable(user, &session.owner_group, &detail).await? {
            continue;
        }
        let group = db_chat::workspace::capture_group(&row.kind, &row.tool_name);
        entries.push(WorkspaceCapture { path: format!("{group}/{}", row.artifact_id), version: version.to_owned(),
            title: if row.title.is_empty() { row.tool_name } else { row.title } });
    }
    Ok(WorkspaceCapturePage { entries, next_cursor })
}

pub async fn workspace_capture(
    user: &CurrentUser, session_id: String, path: String, offset: usize,
) -> anyhow::Result<common::chat_types::WorkspaceCaptureRead> {
    use common::chat_types::WorkspaceCaptureRead;
    let session = readable_session(user, &session_id).await?;
    let Some((group, artifact_id)) = path.rsplit_once('/') else {
        anyhow::bail!("saved result not found");
    };
    let Some(row) = db_chat::artifacts::get_artifact(artifact_id).await? else {
        anyhow::bail!("saved result not found");
    };
    if row.session_id != session_id || row.username != session.username || row.status != "ok"
        || !matches!(row.kind.as_str(), "workspace_result" | "web_page_text")
        || group != db_chat::workspace::capture_group(&row.kind, &row.tool_name)
        || !artifact_readable(user, &row).await? {
        anyhow::bail!("saved result not found");
    }
    let detail: serde_json::Value = serde_json::from_str(&row.detail)?;
    let version = detail.get("version").and_then(|v| v.as_str())
        .ok_or_else(|| anyhow::anyhow!("saved result version not found"))?.to_owned();
    let body = crate::server_extra::chat_artifact::fetch_artifact_object(&row.body_key).await?;
    let body = String::from_utf8(body)?;
    let web: serde_json::Value;
    let text = if row.kind == "web_page_text" {
        web = serde_json::from_str(&body)?;
        web.get("markdown").and_then(|v| v.as_str())
            .ok_or_else(|| anyhow::anyhow!("saved page text not found"))?
    } else {
        &body
    };
    let mut page = text.chars().skip(offset).take(10001).collect::<Vec<_>>();
    let next_offset = if page.len() > 10000 { page.pop(); offset.checked_add(10000) } else { None };
    Ok(WorkspaceCaptureRead { path, version, text: page.into_iter().collect(), next_offset })
}

/// The refusal of a delete by a member who did not create the item.
pub const ONLY_CREATOR_DELETES: &str = "Only the creator or an administrator can delete it.";

/// Delete a chat. The creator and administrators delete. A member of the group gets 403, and
/// a person outside the group gets "not found". A session that does not exist is no error.
pub async fn delete_chat_session(user: &CurrentUser, session_id: String) -> anyhow::Result<()> {
    let Some(row) = db_chat::get_session_by_id(&session_id).await? else {
        return Ok(());
    };
    let access = item_access::access(user, &row.owner_group, &row.username).await?;
    if !access.delete {
        if access.read {
            return Err(guard::Forbidden(ONLY_CREATOR_DELETES.into()).into());
        }
        anyhow::bail!("chat session {}", guard::NOT_FOUND);
    }
    db_chat::delete_session(&row.username, &session_id).await
}

/// Load search details or captured page Markdown for a chat source preview.
///
/// Served through a server function rather than the `/_chat_artifact/…` route because the
/// popup renders it, and a fetch from WASM would need its own credential handling and its
/// own copy of the ACL. Images and the archived-page iframe still use the HTTP route:
/// `<img src>` and `<iframe src>` cannot call a server function.
///
/// Same rule as the route: the id is a lookup key from an LLM-driven tool payload, so it
/// is resolved to its owner and checked, never trusted.
pub async fn get_chat_artifact_detail(
    user: &CurrentUser,
    artifact_id: String,
) -> anyhow::Result<String> {
    let Some(row) = db_chat::artifacts::get_artifact(&artifact_id).await? else {
        // Phrased to match `guard::is_not_found`, so this answers 404 rather than 500.
        anyhow::bail!("artifact not found");
    };
    if !artifact_readable(user, &row).await? {
        anyhow::bail!("forbidden: this artifact belongs to a chat of another group");
    }
    if row.body_key.is_empty() {
        anyhow::bail!(
            "{}",
            if row.detail.is_empty() { "this artifact has no detail document" } else { &row.detail }
        );
    }
    crate::server_extra::chat_artifact::fetch_artifact_object(&row.body_key)
        .await
        .map(|bytes| String::from_utf8_lossy(&bytes).into_owned())
}

/// True when the caller may read the artifact: an administrator, or a member of the group of
/// the chat of the artifact.
pub async fn artifact_readable(user: &CurrentUser, row: &db_chat::artifacts::ChatArtifactRow) -> anyhow::Result<bool> {
    let Some(session) = db_chat::get_session_by_id(&row.session_id).await? else {
        return Ok(false);
    };
    if session.username != row.username || (!user.is_admin
        && !item_access::access(user, &session.owner_group, &session.username).await?.read) {
        return Ok(false);
    }
    if row.kind == "workspace_result" {
        let detail: serde_json::Value = serde_json::from_str(&row.detail)?;
        let wanted: Vec<String> = serde_json::from_value(
            detail.get("collections").cloned().unwrap_or_else(|| serde_json::json!([])))?;
        if !capture_source_readable(user, &session.owner_group, &detail).await? {
            return Ok(false);
        }
        if !wanted.is_empty() {
            let allowed = item_access::shared_collections(user, &session.owner_group).await?;
            return Ok(wanted.iter().all(|name| allowed.contains(name)));
        }
    }
    Ok(true)
}

/// Change which collections a conversation searches. Every member of the group can change
/// them. A collection that the group or the caller cannot read refuses the change, and an
/// empty list selects every collection that both can read.
pub async fn set_chat_collections(
    user: &CurrentUser,
    session_id: String,
    collections: Vec<String>,
) -> anyhow::Result<()> {
    let row = readable_session(user, &session_id).await?;
    let allowed = item_access::shared_collections(user, &row.owner_group).await?;
    let selected = if collections.is_empty() {
        allowed
    } else {
        item_access::check_collections(&collections, &allowed)?
    };
    db_chat::touch_session(&row.username, &session_id, None, Some(&selected)).await
}

/// Keep only requested collections the user may actually read.
///
/// An empty request means "everything I am allowed to see". That is the useful default
/// for a chat, and it stays correct as permissions change because it is re-resolved on
/// every message rather than frozen into the session.
pub fn intersect_collections(requested: &[String], permitted: &[String]) -> Vec<String> {
    if requested.is_empty() {
        return permitted.to_vec();
    }
    let allowed: std::collections::HashSet<&String> = permitted.iter().collect();
    let mut out: Vec<String> = requested
        .iter()
        .filter(|c| allowed.contains(c))
        .cloned()
        .collect();
    out.sort();
    out.dedup();
    out
}

/// Send one user message; the turn runs as an `AgentRun` workflow on `chat-queue`.
///
/// The user row, the seq allocation and the provisional title happen **here**, under
/// the session's turn lock, before this returns: the caller gets a transcript that
/// already contains the message it just sent, and the returned rows are what the poller
/// counts from. Everything after the dispatch belongs to the worker, so this process
/// holds nothing open and a restart costs the turn nothing.
///
/// The lock is taken with `try_lock`: one turn at a time per session. A second send
/// while a turn is running is a client bug (the composer shows a stop button, not a
/// send button), and blocking the request while a turn runs would be worse than saying
/// so. The lock only covers this process, so [`stream_state`] is asked the same
/// question the poller asks. That is the check that actually holds across processes.
///
/// When the rate limiter refuses, nothing is written and `retry_after_seconds` is set.
///
/// `requested_options` only has effect on the **first** turn of a conversation; after
/// that the frozen values on the session win, so a client that forgets to send them
/// (or forges them) cannot change which agent a thread is talking to mid-way.
///
/// The model of the turn is the agent model of `hoover4.ini` (`admin::llm::agent_model`).
/// A person does not choose it.
///
/// The turn answers in the agent language of the user (`LanguageSettings::resolve`), read
/// when the turn starts. `accept_language` is the browser header, which decides it when the
/// user has saved no language. A later change of the setting applies to the next turn.
pub async fn send_message(
    user: &CurrentUser,
    session_id: String,
    message: common::links::RichText,
    requested_options: ChatOptions,
    accept_language: Option<&str>,
) -> anyhow::Result<ChatSendResult> {
    gate::require_chat_open().await?;
    // The sender: the rate limit, the language and the live permission of the turn.
    let sender = user.username.as_str();
    // An investigation board owns its explore sessions and is their only writer. A person's
    // message there would race the board's seq allocation.
    if common::board_types::is_board_session(&session_id) {
        anyhow::bail!("this conversation belongs to an investigation board and is read-only");
    }

    if let Err(e) = check_and_record(sender, RateLimitKind::ChatMessage) {
        return Ok(ChatSendResult {
            messages: Vec::new(),
            retry_after_seconds: Some(e.retry_after_seconds),
        });
    }
    // Read before the turn writes a row, so a failed read leaves no turn without a run.
    let language = crate::api::settings::language_settings(user, accept_language).await?.agent;

    if message.is_blank() {
        anyhow::bail!("message is empty");
    }
    if message.text.trim().chars().count() > MAX_MESSAGE_CHARS {
        anyhow::bail!("message is too long (max {MAX_MESSAGE_CHARS} characters)");
    }

    // Every member of the group continues the chat. The rows of the turn keep the creator
    // as their storage key, see the module documentation.
    let session = readable_session(user, &session_id).await?;
    // The references of the sender, resolved again with the sender's read permission.
    let message = crate::api::links::resolve_rich_text(user, &message).await?;
    let username = session.username.as_str();

    // Resolve the model before allocating a seq, so a deployment without a model refuses
    // the turn before anything is written.
    let llm_model = crate::api::admin::llm::chat_turn_model()?;

    // Live permissions win over whatever the session was created with: the collections that
    // the group and the sender can both read now.
    let permitted = item_access::shared_collections(user, &session.owner_group).await?;
    let allowed = intersect_collections(&session.collections, &permitted);

    // Freeze the agent switches onto the conversation on the first turn; afterwards
    // this returns what was frozen and ignores what the client asked for.
    let options = db_chat::lock_session_options(username, &session_id, requested_options).await?;

    let _guard = db_chat::turn_lock(username, &session_id)
        .try_lock_owned()
        .map_err(|_| anyhow::anyhow!("a turn is already running in this conversation"))?;

    // The lock above only covers this process, and it is released when this function
    // returns. Long before the worker writes the answer at the seq reserved here. So
    // ask the same question the poller asks: is a turn still being produced? Without
    // this, a second send during a running turn took the reserved seq and one of the two
    // messages was silently dropped by ReplacingMergeTree.
    if stream_state(username, &session_id).await?.active {
        anyhow::bail!("a turn is already running in this conversation");
    }

    // Everything that decides seqs happens before the dispatch, so the transcript this
    // returns is the one the poller continues from.
    let turn_uuid = crate::db_auth::sessions::generate_session_id();
    let user_seq = db_chat::next_seq(username, &session_id).await?;
    // Read, not inferred from the seq. `next_seq` starts a fresh session at 1, not 0.
    // ClickHouse's `max()` over an empty UInt32 column is 0 rather than NULL, so the
    // "no rows yet" case and "one row at seq 0" case produce the same number. Deriving
    // the first turn from it silently stopped the conversation ever being titled.
    let is_first_turn = db_chat::list_messages(username, &session_id).await?.is_empty();
    db_chat::append_message(
        username,
        &session_id,
        user_seq,
        ChatRole::User,
        &message.text,
        AppendMessageExtras {
            message_uuid: turn_uuid.clone(),
            references_json: message.references_json(),
            sender: sender.to_string(),
            ..Default::default()
        },
    )
    .await?;
    // Reported, not prevented. See `detect_seq_collision`. Refusing here costs the user
    // a resend; not checking costs them the message.
    db_chat::detect_seq_collision(username, &session_id, user_seq, &turn_uuid).await?;

    // Provisional title from the first user turn. The worker replaces it before the first
    // model step, and it stays when the summariser produces nothing.
    if is_first_turn {
        let provisional_title = title_from_message(&message.display_text());
        db_chat::touch_session(username, &session_id, Some(&provisional_title), None).await?;
    } else {
        db_chat::touch_session(username, &session_id, None, None).await?;
    }

    let start_seq = user_seq + 1;
    // An empty *stream* row, written before the dispatch and required rather than
    // decorative. This process runs nothing for the turn, so an open stream row is the
    // only thing telling the poller the turn exists, without it the page would stop
    // following the turn in the seconds before the worker picks the activity up. The
    // worker takes this same seq over and keeps rewriting it, which is what stops the
    // stall detector calling a healthy run interrupted.
    db_chat::append_stream_row(
        username,
        &session_id,
        start_seq,
        ChatRole::Assistant,
        "",
        "",
        "",
        0,
        false,
        &turn_uuid,
    )
    .await?;

    // The input holds ids and settings only. The worker reads the message text from the
    // user row written above, so no text crosses a Temporal payload. The worker decides
    // whether this is the first turn, and titles the session before it runs. It writes a
    // new summary after every turn.
    if let Err(e) = start_agent_workflow(AgentWorkflowStart {
        workflow_type: "AgentRun",
        task_queue: CHAT_TASK_QUEUE,
        workflow_id: &chat_workflow_id(&session_id, start_seq),
        input: serde_json::json!({
            "run_id": new_run_id(),
            "username": username,
            "session_id": &session_id,
            "turn_seq": user_seq,
            "start_seq": start_seq,
            "turn_uuid": &turn_uuid,
            "allowed_collections": &allowed,
            "llm_model": &llm_model,
            // The conversation's own switch. It selects the agent service.
            "internet_tools": options.internet_tools,
            "language": &language,
        }),
    })
    .await
    {
        // Nothing will ever rewrite that stream row, so the turn owes the transcript an
        // ending here rather than leaving the page spinning until the stall timeout.
        tracing::error!("could not dispatch the chat turn for {session_id}: {e:#}");
        let _ = db_chat::append_message(
            username,
            &session_id,
            start_seq,
            ChatRole::Error,
            &format!("The assistant could not be reached: {e}"),
            AppendMessageExtras {
                message_uuid: turn_uuid.clone(),
                ..Default::default()
            },
        )
        .await;
        let _ = db_chat::mark_stream_final(username, &session_id).await;
        return Err(e);
    }
    telemetry::record_event(sender, EVENT_LLM_CHAT_MESSAGE, "chat");

    let messages = db_chat::list_messages(username, &session_id).await?;
    Ok(ChatSendResult {
        messages,
        retry_after_seconds: None,
    })
}

/// The workflow id one chat turn runs under.
///
/// Session- and seq-keyed so a double submit is a no-op rather than two agents racing to
/// write the same transcript row, and so the stop button and the admin panel can address
/// a running turn without a lookup table.
fn chat_workflow_id(session_id: &str, start_seq: u32) -> String {
    format!("chat-{session_id}-{start_seq}")
}


// ---------------------------------------------------------------------------
// Polling the in-flight turn
// ---------------------------------------------------------------------------

/// How long one poll holds the request when nothing changes. The 500 ms step doubles
/// as the floor while content is flowing. See the loop in [`poll_chat`].
const POLL_HOLD: Duration = Duration::from_secs(15);
const POLL_STEP: Duration = Duration::from_millis(500);

/// Concurrently-held polls per user. A held request is a cheap way to exhaust a
/// server, so past this cap a poll answers immediately with the current state instead
/// of holding. The client polls again sooner. Eight covers twelve tabs of one user:
/// eight hold, and four take the 500 ms floor. Override with
/// `HOOVER4_MAX_HELD_POLLS_PER_USER`.
const DEFAULT_MAX_HELD_POLLS_PER_USER: usize = 8;

static MAX_HELD_POLLS_PER_USER: std::sync::LazyLock<usize> = std::sync::LazyLock::new(|| {
    std::env::var("HOOVER4_MAX_HELD_POLLS_PER_USER")
        .ok()
        .and_then(|v| v.trim().parse::<usize>().ok())
        .filter(|n| *n >= 1)
        .unwrap_or(DEFAULT_MAX_HELD_POLLS_PER_USER)
});

static HELD_POLLS: std::sync::LazyLock<
    std::sync::Mutex<std::collections::HashMap<String, usize>>,
> = std::sync::LazyLock::new(|| std::sync::Mutex::new(std::collections::HashMap::new()));

/// Decrements the held-poll count on drop, however the poll ends.
struct HeldPollGuard {
    username: String,
}

impl HeldPollGuard {
    /// `Some` while this user is under the held-poll cap, `None` when at it.
    fn try_acquire(username: &str) -> Option<Self> {
        let mut held = HELD_POLLS.lock().unwrap_or_else(|e| e.into_inner());
        let count = held.entry(username.to_string()).or_insert(0);
        if *count >= *MAX_HELD_POLLS_PER_USER {
            return None;
        }
        *count += 1;
        Some(Self {
            username: username.to_string(),
        })
    }
}

impl Drop for HeldPollGuard {
    fn drop(&mut self) {
        if let Ok(mut held) = HELD_POLLS.lock() {
            if let Some(count) = held.get_mut(&self.username) {
                *count = count.saturating_sub(1);
                if *count == 0 {
                    held.remove(&self.username);
                }
            }
        }
    }
}

/// The live tail of a transcript, as [`TurnTail`]. Shared by the poll endpoint and
/// session load, so a refresh mid-answer shows exactly what a poller sees.
///
/// **Liveness comes from the transcript, the run rows and the stream table, and from
/// nothing in this process.** A turn is unfinished when the last user row has no
/// assistant or error row after it, or when its agent run is `running`.
/// A running row keeps a citation repair round active after the first answer.
/// Stream and run timestamps identify the latest activity.
///
/// A step that waits in its Temporal task queue for a free slot writes no row, and a long
/// tool call writes no row while it runs. When the rows of an open turn are older than
/// [`CHAT_QUIET_MS`], this function asks Temporal what the steps of each `running` run
/// do. A step on a worker keeps the turn `active`. A step that waits on a queue that a
/// worker polls makes the turn `queued`, with `queued_for` `model` or `tool`: it stays
/// `active` and is not `interrupted`. See [`run_queue`]. Deriving `active`
/// from "a non-final stream row exists right now" looked equivalent and was not: the
/// writer finalises one row and opens the next as two separate inserts, and a poll
/// landing in that gap reported the turn as over.
///
/// Every turn is a workflow now, so there is no registry of runs this process is holding
/// open, and there must not be one: a website restart would empty it while the turns
/// themselves carried on, and every one of them would read as interrupted. That is why
/// [`send_message`] opens the stream row before it dispatches. The row is the turn's
/// heartbeat from the moment it is accepted, and the worker keeps it beating.
async fn stream_state(username: &str, session_id: &str) -> anyhow::Result<TurnTail> {
    let (last_user_seq, last_answer_seq) = db_chat::turn_boundaries(username, session_id).await?;
    // A citation repair round keeps the run open after its first answer.
    let runs = match last_user_seq {
        Some(user) => db_chat::turn_runs(username, session_id, user).await?,
        None => Vec::new(),
    };
    let turn_open = turn_is_open(last_user_seq, last_answer_seq, &runs);

    let rows = db_chat::read_stream_rows(username, session_id).await?;
    // Freshness is measured over every row of the turn, final or not, and over the run
    // rows, whose keepalive moves `updated_at` every 30 s while a run works. The last thing
    // that happened is the clock, whichever row it happened on.
    let newest_ms = rows
        .iter()
        .filter(|r| Some(r.seq) > last_user_seq)
        .map(|r| r.updated_at)
        .chain(runs.iter().map(|r| r.updated_ms))
        .max();
    let now_ms = time::OffsetDateTime::now_utc().unix_timestamp_nanos() as i64 / 1_000_000;
    let stall_ms = stream_stall().as_millis() as i64;
    let advancing = newest_ms.is_some_and(|ms| now_ms - ms <= stall_ms);

    // Interrupted = an unfinished turn whose stream rows stopped advancing a stall window
    // ago. A turn that never wrote a stream row at all is not "interrupted": nothing has
    // claimed it yet, and `send_message` writes that row before it dispatches precisely
    // so the window does not exist for an accepted turn.
    // A step that waits for a slot writes no row, and a long tool call writes no row while
    // it runs. After the quiet time, Temporal says what the steps of the turn do. This
    // identifies running and queued chat steps.
    let (working, queued_for) = if turn_is_quiet(turn_open, newest_ms, now_ms) {
        turn_step_state(&runs).await
    } else {
        (false, "")
    };
    let (active, queued, interrupted) = run_queue::turn_verdict(
        turn_open,
        advancing || working,
        newest_ms.is_some(),
        !queued_for.is_empty(),
    );
    let queued_for = if queued { queued_for.to_string() } else { String::new() };

    // A tool row stays live past `is_final`: the writer marks it final at `tool_result`,
    // well before the durable `chat_messages` row exists, which the workflow only
    // writes once the whole agent activity returns. Dropping a tool row the moment it
    // finalises left a completed tool with no displayed representation for that
    // interval. An assistant row keeps the old rule (`is_final == 0` only), because the
    // writer reopens a fresh assistant row on every finalisation (see `_write_assistant`
    // in `stream_writer.py`), so a finalised assistant row is always superseded by a
    // newer live one and never needs to stay.
    let live: Vec<_> = rows
        .iter()
        .filter(|r| r.is_final == 0 || r.role == ChatRole::Tool.as_str())
        .collect();
    if live.is_empty() {
        return Ok(TurnTail {
            stream: None,
            active,
            queued,
            queued_for: queued_for.clone(),
            interrupted,
        });
    }

    // chat_messages wins: a stream row whose seq already has a finished row lost the
    // finalisation race and must not be shown.
    let min_seq = live.iter().map(|r| r.seq).min().unwrap_or(0);
    let finished = db_chat::list_messages_after(username, session_id, i64::from(min_seq) - 1).await?;
    let finished_seqs: std::collections::HashSet<u32> = finished.iter().map(|m| m.seq).collect();
    let live: Vec<_> = live
        .into_iter()
        .filter(|r| !finished_seqs.contains(&r.seq))
        .collect();
    if live.is_empty() {
        return Ok(TurnTail {
            stream: None,
            active,
            queued,
            queued_for: queued_for.clone(),
            interrupted,
        });
    }

    let updated_ms = live.iter().map(|r| r.updated_at).max().unwrap_or(0);
    let tool_rows: Vec<StreamToolRow> = live
        .iter()
        .filter(|r| r.role == ChatRole::Tool.as_str())
        .map(|r| StreamToolRow {
            seq: r.seq,
            tool_call_index: r.tool_call_index,
            tool_name: r.tool_name.clone(),
            summary: r.content.clone(),
            // `is_final` on a tool row means `tool_result` has been seen, not that the
            // durable row exists yet: the row above stays live in that interval on
            // purpose (see the comment on `live`), and the card reads this to switch
            // from a running state to a completed one before the durable row arrives.
            done: r.is_final != 0,
            // A running tool's stream row is written once, at `tool_start`, and not
            // touched again until the call finalises into `chat_messages`, the keepalive
            // rewrites the *assistant* row. So its `updated_at` is when the call started,
            // which is what the card's counter needs to survive a refresh.
            elapsed_ms: now_ms.saturating_sub(r.updated_at).clamp(0, i64::from(u32::MAX)) as u32,
        })
        .collect();
    let assistant = live
        .iter()
        .filter(|r| r.role == ChatRole::Assistant.as_str())
        .max_by_key(|r| r.seq);

    // An in-flight turn always has an assistant row once content starts; before the
    // first token there may be only a running tool row (or nothing at all, which was
    // filtered above). answer_seq sits after the last tool row, as the writer assigns.
    let answer_seq = assistant
        .map(|r| r.seq)
        .unwrap_or_else(|| live.iter().map(|r| r.seq).max().unwrap_or(0) + 1);
    let turn = StreamTurn {
        answer_seq,
        content: assistant.map(|r| r.content.clone()).unwrap_or_default(),
        reasoning: assistant.map(|r| r.reasoning.clone()).unwrap_or_default(),
        tool_rows,
        updated_ms,
        server_now_ms: now_ms,
    };

    Ok(TurnTail {
        stream: Some(turn),
        active,
        queued,
        queued_for,
        interrupted,
    })
}

/// How long an open turn writes no row before the page asks Temporal what its steps do.
const CHAT_QUIET_MS: i64 = 45_000;

/// An open turn is quiet when it wrote no row, or its newest row or run update is older
/// than [`CHAT_QUIET_MS`]. The poll then reads the step state of its `running` runs from
/// Temporal.
fn turn_is_quiet(turn_open: bool, newest_ms: Option<i64>, now_ms: i64) -> bool {
    turn_open && newest_ms.is_none_or(|ms| now_ms - ms > CHAT_QUIET_MS)
}

/// What the steps of the `running` runs of a turn do: `(working, queued_for)`.
///
/// The first run with a step on a worker gives `(true, "")`. The first run with a model
/// step that waits on a polled model queue gives `"model"`, and with a tool step that
/// waits on the polled tool queue gives `"tool"`. A failed read counts as neither.
async fn turn_step_state(runs: &[db_chat::AgentRunRow]) -> (bool, &'static str) {
    for run in runs
        .iter()
        .filter(|r| r.state == "running" && !r.workflow_id.is_empty())
    {
        match run_queue::run_step_state(&run.workflow_id).await {
            run_queue::StepState::Working => return (true, ""),
            run_queue::StepState::QueuedModel if run_queue::queue_has_poller(&run.queue).await => {
                return (false, "model");
            }
            run_queue::StepState::QueuedTool
                if run_queue::queue_has_poller(AGENT_TOOL_TASK_QUEUE).await =>
            {
                return (false, "tool");
            }
            _ => {}
        }
    }
    (false, "")
}

/// A turn is open when its user row has no assistant or error row after it, or when a
/// run of the turn is `running`.
fn turn_is_open(
    last_user_seq: Option<u32>,
    last_answer_seq: Option<u32>,
    runs: &[db_chat::AgentRunRow],
) -> bool {
    runs.iter().any(|r| r.is_open())
        || match (last_user_seq, last_answer_seq) {
            (Some(user), Some(answer)) => answer < user,
            (Some(_), None) => true,
            // No user row: nothing has been asked, so nothing can be in flight.
            (None, _) => false,
        }
}

/// What the poll and the session load both need to know about the tail of a session.
struct TurnTail {
    stream: Option<StreamTurn>,
    active: bool,
    /// A step of the turn waits for a free slot. `active` is true with it.
    queued: bool,
    /// `model` or `tool` while `queued`, else empty.
    queued_for: String,
    interrupted: bool,
}

/// One version stamp for the poll's change detection. `updated_ms` moves on every
/// stream write and the finished sequence moves on each finalised row.
fn poll_sig(finished_max_seq: Option<u32>, tail: &TurnTail) -> String {
    format!(
        "{}:{}:{}:{}:{}",
        finished_max_seq.map(|s| s.to_string()).unwrap_or_default(),
        tail.stream
            .as_ref()
            .map(|t| format!("{}:{}:{}", t.updated_ms, t.content.len(), t.tool_rows.len()))
            .unwrap_or_default(),
        tail.active,
        tail.interrupted,
        tail.queued_for,
    )
}

/// Long-poll the tail of a conversation.
///
/// Returns finished rows with `seq > after_seq` plus the in-flight turn. Holds up to
/// [`POLL_HOLD`] when nothing changes and returns immediately when the signature moves,
/// one poll updates the whole tail of the transcript.
///
/// Every poll after the first takes at least [`POLL_STEP`]. That floor is not a
/// courtesy: with content flowing, each poll finds a change and returns at once, so
/// without it a client would spin as fast as the network allows, and so would every
/// client past the held-poll cap, which returns immediately by design.
pub async fn poll_chat(
    user: &CurrentUser,
    session_id: String,
    after_seq: Option<u32>,
    sig: String,
) -> anyhow::Result<ChatPollResult> {
    let reader = user.username.as_str();
    // Typed, not prose. The client counts consecutive poll failures and declares "lost
    // contact with the chat" at three, and a rate limit is the opposite of lost contact:
    // the server is answering, the turn is still running, and the only correct response is
    // to wait exactly this long and ask again.
    check_and_record(reader, RateLimitKind::ChatPoll).map_err(|e| {
        anyhow::anyhow!(
            "{}{} polling too fast ({} window)",
            common::chat_types::RATE_LIMITED_PREFIX,
            e.retry_after_seconds,
            e.window
        )
    })?;

    // The group rule: a person outside the group may not even poll the transcript.
    let session = readable_session(user, &session_id).await?;
    let username = session.username.as_str();

    let held = HeldPollGuard::try_acquire(reader);
    let started = Instant::now();
    let deadline = started + POLL_HOLD;
    let floor = if sig.is_empty() { Duration::ZERO } else { POLL_STEP };
    let after_seq = after_seq.map(i64::from).unwrap_or(-1);

    loop {
        let messages = db_chat::list_messages_after(username, &session_id, after_seq).await?;
        let tail = stream_state(username, &session_id).await?;
        let finished_max = db_chat::next_seq(username, &session_id)
            .await
            .ok()
            .and_then(|next| next.checked_sub(1));
        let current_sig = poll_sig(finished_max, &tail);

        let changed = !messages.is_empty() || current_sig != sig || tail.interrupted;
        if changed || held.is_none() || Instant::now() >= deadline {
            if let Some(remaining) = floor.checked_sub(started.elapsed()) {
                tokio::time::sleep(remaining).await;
            }
            let (run_cited_handles, run_cited_refs) = run_citations(username, &session_id).await?;
            let todo_versions = todo_snapshots(username, &session_id, &messages).await?;
            let reports = pinned_reports(username, &session_id, &messages).await?;
            return Ok(ChatPollResult {
                messages,
                stream: tail.stream,
                active: tail.active,
                interrupted: tail.interrupted,
                queued: tail.queued,
                queued_for: tail.queued_for,
                run_cited_handles,
                run_cited_refs,
                todo_versions,
                reports,
                sig: current_sig,
            });
        }
        tokio::time::sleep(POLL_STEP).await;
    }
}

/// The stop button: stop the conversation's in-flight turn and every run of it.
///
/// Three steps, in this order:
///
/// 1. Write the stop row of the turn with a synchronous insert. A run whose workflow
///    starts after this reads the row in `open_run` and closes as `cancelled`.
/// 2. Cancel the workflow of every `running` run of the turn, read from `agent_runs`.
///    `AgentRun` catches the cancellation and writes the ending of the run. A run that
///    waits for its children has no open workflow, and its children end it.
///
/// A 404 from a cancellation counts as success, because the workflow ended before the
/// request. The turn is found from the transcript and the run rows, so a stop during a
/// citation round or a delegation finds it, although an assistant or tool row follows the user
/// row.
///
/// `false` means nothing was in flight, which is the ordinary outcome of a stop that
/// arrives just after the turn finished.
pub async fn stop_chat_turn(user: &CurrentUser, session_id: String) -> anyhow::Result<bool> {
    // The group rule: every member can stop the turn, a person outside the group cannot.
    let session = readable_session(user, &session_id).await?;
    let username = session.username.as_str();

    let (last_user_seq, last_answer_seq) = db_chat::turn_boundaries(username, &session_id).await?;
    let Some(user_seq) = last_user_seq else {
        return Ok(false);
    };
    let runs = db_chat::turn_runs(username, &session_id, user_seq).await?;
    let transcript_open = last_answer_seq.is_none_or(|answer| answer < user_seq);
    if !transcript_open && !runs.iter().any(|r| r.is_open()) {
        return Ok(false);
    }

    db_chat::write_turn_stop(username, &session_id, user_seq).await?;
    for run in runs.iter().filter(|r| r.state == "running") {
        // A failed cancellation of one run does not keep the others running. The stop row
        // still ends that run at its next `open_run`, fan-in or sweep.
        if let Err(e) = cancel_workflow(&run.workflow_id).await {
            tracing::warn!("stop of session {session_id}: {e}");
        }
    }
    telemetry::record_event(&user.username, EVENT_LLM_CHAT_MESSAGE, "chat_stopped");
    Ok(true)
}

/// Dismiss an interrupted turn's leftover stream rows.
///
/// Refused while the turn is still advancing. Dismissing a running turn would hide it
/// from the poller that is following it. "Advancing" is the same question the poller
/// asks, so the button is enabled exactly when the page is showing the interrupted
/// marker.
pub async fn dismiss_interrupted_turn(user: &CurrentUser, session_id: String) -> anyhow::Result<()> {
    let session = readable_session(user, &session_id).await?;
    let username = session.username.as_str();
    if stream_state(username, &session_id).await?.active {
        anyhow::bail!("a turn is still running in this session");
    }
    db_chat::mark_stream_final(username, &session_id).await
}

/// How long a turn's stream rows may stand still before the page calls it interrupted.
///
/// **This number and the worker's chat-activity heartbeat timeout are one pair and must
/// be read together.** The heartbeat timeout of a step (`STEP_HEARTBEAT_TIMEOUT` in
/// `main_services/processing/tasks/P_agent/model_timeouts.py`, 30 s) is how long a dead worker
/// goes unnoticed; this is how long the page waits before saying so. This one is
/// deliberately the larger, by a wide margin, because the marker's advice is "ask again
/// to retry" and Temporal reschedules the activity on its own: a page that gave up first
/// would talk a user into a second question while the first answer was still coming, and
/// they would get the same answer twice from two workflows.
///
/// 180 s against a 30 s heartbeat timeout leaves 150 s for the reschedule to be noticed,
/// a worker to pick the activity up and its first row to land. Raising the heartbeat
/// timeout without raising this by more reintroduces the defect; setting them equal
/// reintroduces it at a different scale.
const CHAT_STREAM_STALL_DEFAULT_SECONDS: u64 = 180;

/// A stream row that has not advanced for this long is an interrupted turn rather than a
/// slow one. Nothing is writing it, and no reschedule is close enough to wait for. The
/// worker's keepalive rewrites the open rows every 30 s, so silence for longer than this
/// means neither the original attempt nor a retry of it is running.
fn stream_stall() -> Duration {
    let secs = std::env::var("CHAT_STREAM_STALL_SECONDS")
        .ok()
        .and_then(|s| s.parse::<u64>().ok())
        .unwrap_or(CHAT_STREAM_STALL_DEFAULT_SECONDS);
    Duration::from_secs(secs.clamp(5, 3600))
}

/// Every agent turn running anywhere right now. Admin only.
///
/// A Temporal visibility query, not a registry in this process. That is the difference
/// between a list that is true and one that was true: an in-process registry could not
/// see a turn started before the last website restart, and kept listing one whose
/// process died. A restart mid-turn left a run in this panel for ever.
///
/// Each open chat workflow has one entry.
///
/// The session header behind each run is read from ClickHouse rather than carried in the
/// workflow's memo: the title changes when the summariser writes a better one, and a memo
/// stamped at dispatch would show the admin the old one for the length of the turn.
pub async fn admin_list_live_runs(
    user: &CurrentUser,
) -> anyhow::Result<Vec<common::chat_types::LiveChatRun>> {
    require_admin(user)?;
    let running = list_running_agent_workflows().await?;
    if running.is_empty() {
        return Ok(Vec::new());
    }

    let session_ids: Vec<String> = running.iter().map(|r| r.session_id.clone()).collect();
    let sessions = db_chat::sessions_by_ids(&session_ids).await?;
    let by_id: std::collections::HashMap<&str, &db_chat::ChatSessionRow> = sessions
        .iter()
        .map(|s| (s.session_id.as_str(), s))
        .collect();

    let now_ms = time::OffsetDateTime::now_utc().unix_timestamp_nanos() as i64 / 1_000_000;
    let mut out = Vec::with_capacity(running.len());
    for run in running {
        let Some(session) = by_id.get(run.session_id.as_str()) else {
            // A workflow whose session has been deleted. Skipped rather than shown with
            // blanks: the row would name a conversation nobody can open.
            continue;
        };
        let options = session.options();
        // The question this turn is answering: the user row of the turn. One query per
        // running run, and there are tens of them at most.
        let message_preview = db_chat::list_messages_after(
            &session.username,
            &run.session_id,
            i64::from(run.turn_seq) - 1,
        )
        .await
        .ok()
        .and_then(|rows| {
            rows.into_iter()
                .find(|m| m.role == ChatRole::User)
                .map(|m| preview(&m.content))
        })
        .unwrap_or_default();

        out.push(common::chat_types::LiveChatRun {
            workflow_id: run.workflow_id,
            username: session.username.clone(),
            session_id: run.session_id,
            title: session.title.clone(),
            message_preview,
            internet_tools: options.internet_tools,
            running_ms: now_ms.saturating_sub(run.started_ms).max(0) as u64,
            started_at: run.started_at,
        });
    }
    // Longest-running first, the order an admin hunting a stuck chat wants, without
    // having to sort the table themselves.
    out.sort_by(|a, b| b.running_ms.cmp(&a.running_ms));
    Ok(out)
}

/// How much of the question is shown to the admin. Enough to recognise a runaway chat,
/// short enough that the panel is not a transcript viewer. An admin looking for "who is
/// burning the GPU" does not need the whole prompt.
const PREVIEW_CHARS: usize = 200;

fn preview(message: &str) -> String {
    let flat: String = message.split_whitespace().collect::<Vec<_>>().join(" ");
    if flat.chars().count() <= PREVIEW_CHARS {
        return flat;
    }
    format!("{}\u{2026}", flat.chars().take(PREVIEW_CHARS).collect::<String>())
}

/// Cancel a running turn by its workflow id. Admin only.
///
/// The same cancellation the user's own stop button sends, so a turn an admin stops ends
/// the way a turn a user stops does: with an ending written into the transcript rather
/// than a workflow that vanishes. `false` means it had already finished.
pub async fn admin_cancel_live_run(user: &CurrentUser, workflow_id: String) -> anyhow::Result<bool> {
    require_admin(user)?;
    cancel_workflow(&workflow_id).await
}

fn require_admin(user: &CurrentUser) -> anyhow::Result<()> {
    if !user.is_admin {
        anyhow::bail!("admin access required");
    }
    Ok(())
}

// ---------------------------------------------------------------------------
// Temporal, over its HTTP API
// ---------------------------------------------------------------------------

/// The queue chat turns are dispatched to, and the queue that writes the transcript,
/// reads the todo list and titles the session.
///
/// **Mirrored in `main_services/processing/tasks/P_agent/workflows.py`**. The worker
/// polls the name it declares there and this addresses the name it declares here, and a
/// workflow addressed to a queue nothing polls waits for ever with no error anywhere. It
/// presents as chat hanging, so the queue names move in the same patch or not at all.
const CHAT_TASK_QUEUE: &str = "chat-queue";

/// The queue of the `model_step` activities of a chat turn. The website
/// does not address this name. It is declared here so the queue names cannot drift from
/// the Python worker that polls them. One slot is one model call in flight.
#[allow(dead_code)]
const CHAT_MODEL_TASK_QUEUE: &str = "chat-model-queue";

/// The queue of every `tool_call` activity. One slot is one tool call in flight.
///
/// **Mirrored in `main_services/processing/tasks/P_agent/workflows.py`**, as the names
/// above. The worker polls the name it declares there, and the page reads the pollers of
/// the name it declares here. A name that drifts makes the page never show the wait for
/// a tool slot.
const AGENT_TOOL_TASK_QUEUE: &str = "agent-tool-queue";


fn temporal_base_url() -> String {
    std::env::var("TEMPORAL_HTTP_URL").unwrap_or_else(|_| "http://localhost:21908".to_string())
}

/// One durable agent workflow, as dispatched.
struct AgentWorkflowStart<'a> {
    workflow_type: &'a str,
    task_queue: &'a str,
    workflow_id: &'a str,
    /// The workflow's one argument. For `AgentRun` it holds ids and settings only.
    input: serde_json::Value,
}

/// A new agent run id: a random UUID of version 4, in its text form.
fn new_run_id() -> String {
    let mut bytes = [0u8; 16];
    rand::rng().fill_bytes(&mut bytes);
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    let hex: String = bytes.iter().map(|b| format!("{b:02x}")).collect();
    format!(
        "{}-{}-{}-{}-{}",
        &hex[0..8],
        &hex[8..12],
        &hex[12..16],
        &hex[16..20],
        &hex[20..32]
    )
}

/// Start one agent workflow over Temporal's HTTP API, and return its run id.
///
/// The workflow id is session- and seq-keyed, and the start rejects a duplicate id. A
/// double submit therefore starts one workflow, not two agents that race to write the same
/// transcript row. Temporal answers a refused duplicate with HTTP 409. That counts as
/// success, because the workflow it names exists, and the function returns
/// `already-started` in place of a run id.
///
/// The start waits behind the readiness gate, so a start during a Temporal restart waits
/// for the server rather than failing the turn.
async fn start_agent_workflow(start: AgentWorkflowStart<'_>) -> anyhow::Result<String> {
    let url = format!(
        "{}{}/workflows/{}",
        temporal_base_url(),
        crate::temporal_ready::namespace_path(),
        start.workflow_id
    );

    let body = serde_json::json!({
        "workflowType": { "name": start.workflow_type },
        "taskQueue": { "name": start.task_queue },
        "workflowIdReusePolicy": "WORKFLOW_ID_REUSE_POLICY_REJECT_DUPLICATE",
        "input": [start.input],
    });

    crate::temporal_ready::wait_for_temporal().await?;
    let response = crate::temporal_ready::start_client()
        .post(&url)
        .json(&body)
        .send()
        .await?;
    if response.status() == reqwest::StatusCode::CONFLICT {
        let text = response.text().await.unwrap_or_default();
        tracing::info!(
            "{} {} already started, counted as started: {text}",
            start.workflow_type,
            start.workflow_id
        );
        return Ok("already-started".to_string());
    }
    if !response.status().is_success() {
        let text = response.text().await.unwrap_or_default();
        anyhow::bail!("could not start {}: {text}", start.workflow_type);
    }
    let json: serde_json::Value = response.json().await?;
    Ok(json
        .get("runId")
        .and_then(|v| v.as_str())
        .unwrap_or("started")
        .to_string())
}

/// Request cancellation of one workflow. `false` means Temporal has never heard of it,
/// which is the ordinary outcome of stopping a turn that has already finished.
pub(crate) async fn cancel_workflow(workflow_id: &str) -> anyhow::Result<bool> {
    let url = format!(
        "{}{}/workflows/{workflow_id}/cancel",
        temporal_base_url(),
        crate::temporal_ready::namespace_path()
    );
    let response = crate::temporal_ready::temporal_http()
        .build()?
        .post(&url)
        .json(&serde_json::json!({}))
        .send()
        .await?;
    if response.status() == reqwest::StatusCode::NOT_FOUND {
        return Ok(false);
    }
    if !response.status().is_success() {
        let text = response.text().await.unwrap_or_default();
        anyhow::bail!("could not cancel {workflow_id}: {text}");
    }
    Ok(true)
}

/// One running agent workflow, as Temporal's visibility index reports it.
struct RunningWorkflow {
    workflow_id: String,
    session_id: String,
    /// The seq of the user row of the turn.
    turn_seq: u32,
    started_ms: i64,
    started_at: String,
}

/// Every running `AgentRun`.
///
/// `AgentRun` reads its session and turn identifiers from its stored run row.
/// A lead whose row `open_run` has not written yet falls back to its workflow id, which
/// is `chat-{session_id}-{start_seq}`.
async fn list_running_agent_workflows() -> anyhow::Result<Vec<RunningWorkflow>> {
    let query = "WorkflowType = 'AgentRun' AND ExecutionStatus = 'Running'";
    let url = format!(
        "{}{}/workflows",
        temporal_base_url(),
        crate::temporal_ready::namespace_path()
    );
    let response = crate::temporal_ready::temporal_http()
        .build()?
        .get(&url)
        .query(&[("query", query)])
        .send()
        .await?;
    if !response.status().is_success() {
        let text = response.text().await.unwrap_or_default();
        anyhow::bail!("could not list running agent turns: {text}");
    }
    let json: serde_json::Value = response.json().await?;
    let Some(executions) = json.get("executions").and_then(|v| v.as_array()) else {
        return Ok(Vec::new());
    };

    let mut open = Vec::new();
    for execution in executions {
        let Some(workflow_id) = execution
            .pointer("/execution/workflowId")
            .and_then(|v| v.as_str())
        else {
            continue;
        };
        let started_at = execution
            .get("startTime")
            .and_then(|v| v.as_str())
            .unwrap_or_default()
            .to_string();
        let started_ms = time::OffsetDateTime::parse(&started_at, &Rfc3339)
            .map(|t| t.unix_timestamp_nanos() as i64 / 1_000_000)
            .unwrap_or(0);
        open.push((workflow_id.to_string(), started_at, started_ms));
    }

    let mut out = Vec::new();
    for (workflow_id, started_at, started_ms) in open {
        let Some((session_id, start_seq)) = split_agent_workflow_id(&workflow_id) else {
            continue;
        };
        let turn_seq = start_seq.saturating_sub(1);
        out.push(RunningWorkflow {
            workflow_id,
            session_id,
            turn_seq,
            started_ms,
            started_at,
        });
    }
    Ok(out)
}

/// Split an agent workflow id back into the session and the seq it reserved.
///
/// The id is built by [`chat_workflow_id`] and is the only
/// thing Temporal's visibility index carries about the turn, so it is parsed rather than
/// looked up. A session id contains no `-`, so the last one separates the seq.
fn split_agent_workflow_id(workflow_id: &str) -> Option<(String, u32)> {
    let rest = workflow_id.strip_prefix("chat-")?;
    let (session_id, seq) = rest.rsplit_once('-')?;
    if session_id.is_empty() {
        return None;
    }
    Some((session_id.to_string(), seq.parse().ok()?))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn v(items: &[&str]) -> Vec<String> {
        items.iter().map(|s| s.to_string()).collect()
    }

    #[test]
    fn empty_request_means_every_permitted_collection() {
        assert_eq!(intersect_collections(&[], &v(&["a", "b"])), v(&["a", "b"]));
    }

    #[test]
    fn request_is_narrowed_to_permitted() {
        assert_eq!(
            intersect_collections(&v(&["a", "secret"]), &v(&["a", "b"])),
            v(&["a"])
        );
    }

    #[test]
    fn request_entirely_outside_permissions_yields_nothing() {
        // Not "fall back to everything": a selection of only forbidden collections must
        // narrow to the empty set, never widen.
        assert!(intersect_collections(&v(&["secret"]), &v(&["a"])).is_empty());
    }

    #[test]
    fn a_user_with_no_permissions_gets_nothing() {
        assert!(intersect_collections(&[], &[]).is_empty());
        assert!(intersect_collections(&v(&["a"]), &[]).is_empty());
    }

    #[test]
    fn duplicates_are_collapsed() {
        assert_eq!(intersect_collections(&v(&["a", "a"]), &v(&["a"])), v(&["a"]));
    }

    #[test]
    fn a_workflow_id_round_trips_through_its_split() {
        // The id is the only thing Temporal's visibility index carries about a turn, so
        // the admin panel depends on this being exactly the inverse of the builders.
        let session = "4f3a9c2b1d";
        let id = chat_workflow_id(session, 7);
        assert_eq!(split_agent_workflow_id(&id), Some((session.to_string(), 7)));
    }

    #[test]
    fn a_workflow_id_from_somewhere_else_is_not_an_agent_turn() {
        // The query filters by workflow type, but the panel must not turn a stray id into
        // a row naming a conversation that does not exist.
        assert_eq!(split_agent_workflow_id("P0-ingest-abc-1"), None);
        assert_eq!(split_agent_workflow_id("chat-noseq"), None);
        assert_eq!(split_agent_workflow_id("chat--1"), None);
        assert_eq!(split_agent_workflow_id("chat-abc-notanumber"), None);
    }

    #[test]
    fn preview_collapses_whitespace_and_truncates() {
        assert_eq!(preview("  a\n b  "), "a b");
        let long = "x".repeat(PREVIEW_CHARS + 50);
        assert_eq!(preview(&long).chars().count(), PREVIEW_CHARS + 1);
    }

    fn run(rid: &str, state: &str) -> db_chat::AgentRunRow {
        db_chat::AgentRunRow {
            state: state.into(),
            workflow_id: format!("run-{rid}"),
            queue: "chat-model-queue".into(),
            started_ms: 0,
            updated_ms: 0,
        }
    }

    #[test]
    fn a_citation_round_keeps_the_turn_open() {
        // A citation round: the assistant row at seq 3 follows the user row at seq 1, and the
        // lead run is still running. The transcript test alone reads the turn as closed.
        let lead = run("lead", "running");
        assert!(turn_is_open(Some(1), Some(3), &[lead]));
        let done = run("lead", "completed");
        assert!(!turn_is_open(Some(1), Some(3), &[done]));
        assert!(turn_is_open(Some(1), None, &[]));
        assert!(!turn_is_open(None, None, &[]));
    }

    #[test]
    fn todo_writes_request_the_prior_snapshot_too() {
        let row = serde_json::from_value(serde_json::json!({
            "seq": 1, "role": "Tool", "content": "", "tool_name": "mark_todo",
            "tool_output": "{\"version\":4}", "created_at": ""
        })).unwrap();
        assert_eq!(todo_versions_in(&[row]), vec![3, 4]);
    }
}
