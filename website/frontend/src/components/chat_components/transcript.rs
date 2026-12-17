//! Transcript of a chat session: user bubbles, assistant markdown, tools, doc cards.

use std::collections::{HashMap, HashSet};

use common::chat_todos::todo_summaries;
use common::chat_types::{
    CITATION_NOTE_NAME, ChatDocRef, ChatMessageItem, ChatRole, NarrationStep, StreamTurn, merge_citations,
    narration_fragments, reasoning_without_narration,
};
use common::storage_tree::compose_collection_dataset;
use dioxus::prelude::*;

use crate::components::chat_components::{
    doc_ref_card::{ChatDocRefCard, ChatDocRefRow},
    markdown_text::{MarkdownishText, referenced_handles},
    web_page::WebPageCard,
    workspace_pane::ChatWorkspaceOpen,
    tool_cards::{ElapsedCounter, ToolCard, ToolImages, result_cards::{BoardFactSummary, TodoSummary}},
    tool_run_summary::{run_duration_ms, timestamp_ms, tool_run_summary},
};
use crate::tr;
use crate::i18n::SharedText;

#[component]
pub fn ChatTranscript(
    messages: Vec<ChatMessageItem>,
    draft: Signal<common::links::RichText>,
    find_query: Signal<String>,
    match_index: Signal<usize>,
    match_count: Signal<usize>,
    /// The in-flight turn, rendered as pending entries after the finished rows.
    stream: Option<StreamTurn>,
    /// False when `stream` is the leftovers of an interrupted turn rather than one that
    /// is still being produced. The content is the same; the promise it makes is not.
    stream_live: Option<bool>,
    /// The handles that the `cite_documents` results of every run of the session issued,
    /// Stored citation handles stay available across conversation turns.
    #[props(default)]
    run_cited_handles: Vec<String>,
    /// Each stored handle identifies one document.
    #[props(default)]
    run_cited_refs: Vec<ChatDocRef>,
    #[props(default)]
    todo_versions: Vec<common::chat_types::TodoSnapshot>,
    /// The report versions that the answer rows name (`ChatMessageItem::report_ref`).
    #[props(default)]
    reports: Vec<common::chat_types::WorkspaceVersion>,
    /// The state of the newest turn, from `turn_state`. The root element carries it as
    /// `data-chat-turn`, so a browser test reads the turn state from the page.
    #[props(default)]
    turn: String,
    /// The session, whose turn narration the transcript reads (`chat_turn_narration`).
    /// Empty reads none.
    #[props(default)]
    session_id: String,
) -> Element {
    let stream_live = stream_live.unwrap_or(true);
    // The model steps of each turn, by `(session, turn seq)`. A finished turn is read once.
    // The newest turn is read again at each step boundary of the stream (a new answer seq
    // or a changed tool row), so a reload or a missed poll recovers every finished step.
    let mut narration = use_signal(HashMap::<(String, u32), Vec<NarrationStep>>::new);
    // The tool groups that the user opened, by the seq of the first row of each group. The
    // live group and the stored group that replaces it have the same first seq. The choice
    // of the user thus stays when the stream rows become stored rows.
    let opened_groups = use_signal(HashSet::<u32>::new);
    let turn_seqs: Vec<u32> = messages.iter().filter(|m| m.role == ChatRole::User).map(|m| m.seq).collect();
    let live_key = stream.as_ref().map(|turn| {
        let rows: Vec<String> = turn.tool_rows.iter().map(|row| format!("{}:{}", row.seq, row.done)).collect();
        format!("{}|{}", turn.answer_seq, rows.join(","))
    }).unwrap_or_default();
    let message_count = messages.len();
    let narration_session = session_id.clone();
    let _narration_reader = use_resource(use_reactive!(|(narration_session, turn_seqs, live_key, message_count)| async move {
        let _ = (&live_key, message_count);
        if narration_session.is_empty() {
            return;
        }
        let newest = turn_seqs.last().copied();
        for turn_seq in turn_seqs {
            let key = (narration_session.clone(), turn_seq);
            if narration.peek().contains_key(&key) && Some(turn_seq) != newest {
                continue;
            }
            if let Ok(steps) = crate::api::chat_api::chat_turn_narration(narration_session.clone(), turn_seq).await {
                if narration.peek().get(&key) != Some(&steps) {
                    narration.write().insert(key, steps);
                }
            }
        }
    }));
    let narration_map = narration.read().clone();
    let steps_of = |turn_seq: Option<u32>| -> Vec<NarrationStep> {
        turn_seq.and_then(|seq| narration_map.get(&(session_id.clone(), seq)).cloned()).unwrap_or_default()
    };
    // The narration fragment above each call seq, over every turn.
    let mut fragments: HashMap<u32, String> = HashMap::new();
    for turn_seq in messages.iter().filter(|m| m.role == ChatRole::User).map(|m| m.seq) {
        let mut answer = turn_answers(&messages, turn_seq);
        if Some(turn_seq) == messages.iter().filter(|m| m.role == ChatRole::User).map(|m| m.seq).last() {
            if let Some(turn) = stream.as_ref() {
                answer.push_str(&turn.content);
            }
        }
        fragments.extend(narration_fragments(&steps_of(Some(turn_seq)), &answer));
    }
    // From here on, an answer with a report shows the report version as its text, so the
    // citation cards and the find bar read the report.
    let (messages, report_views) = with_reports(messages, &reports);
    let q = find_query.read().clone().to_lowercase();
    let matches: Vec<usize> = if q.is_empty() {
        Vec::new()
    } else {
        messages
            .iter()
            .enumerate()
            .filter(|(_, m)| m.content.to_lowercase().contains(&q))
            .map(|(i, _)| i)
            .collect()
    };
    let count = matches.len();
    // Reported to the find bar from an effect, never from the render body: writing a
    // signal mid-render schedules another render from inside one.
    use_effect(use_reactive!(|count| {
        if *match_count.peek() != count { match_count.set(count); }
        if count > 0 && *match_index.peek() >= count { match_index.set(0); }
    }));
    let active_msg = matches.get(*match_index.read()).copied();
    let active_seq = active_msg.map(|index| messages[index].seq);
    use_effect(use_reactive!(|active_seq| {
        if let Some(seq) = active_seq {
            document::eval(&format!("document.querySelector('[data-chat-message=\"{seq}\"]')?.firstElementChild?.scrollIntoView({{block: 'center'}});"));
        }
    }));
    // Gathered once for the whole transcript rather than per card: the tool that lists a
    // document's entities names it by collection and hash, and the dataset that makes it
    // addressable was named earlier in the same conversation by whatever found it.
    let datasets = dataset_by_hash(&messages);
    let collections = crate::components::session_context::use_storage_tree();
    let collection_tree = collections.read().as_ref().and_then(|result| result.as_ref().ok()).cloned().unwrap_or_default();
    // Handles are allocated for the whole conversation, so a handle that any citation of
    // any run gave is a real one. The answers mark every other handle as not cited.
    let mut cited_handles = issued_handles(&messages, &run_cited_handles);
    let SessionSources { documents: all_sources, pages: web_pages, items: cited_items, conflicting } =
        session_citation_sources(&messages, &collection_tree, &run_cited_refs);
    for handle in web_pages.iter().map(|page| &page.handle).chain(cited_items.iter().map(|item| &item.handle)) {
        if !cited_handles.contains(handle) { cited_handles.push(handle.clone()); }
    }
    let placements = citation_placements(&messages, &all_sources, &web_pages, &cited_items);
    // The sources that the turn without an answer cited so far.
    let pending = placements.get(&messages.len()).cloned().unwrap_or_default();
    // The todo calls that show a task summary after their group, by row index.
    let summaries = todo_summaries(&messages, &todo_versions);
    // Runs of tool and instruction rows, and every other row on its own, as index ranges.
    let segments = tool_run_segments(&messages, &summaries);
    // The answer whose reasoning each group shows, by group start.
    let group_reasoning = reasoning_groups(&messages, &segments);
    // One row as `MessageEntry`. A run of tool rows renders the same entries inside its
    // group when the group is open.
    let entry = |i: usize| -> Element {
        let mut m = messages[i].clone();
        if m.tool_name == "cite_documents" {
            m.doc_refs = serde_json::to_string(&citation_search_context_with_tree(&messages, i, &collection_tree)).unwrap_or_default();
        }
        let highlight = active_msg == Some(i);
        // Source cards use the citations stored before this answer.
        let replaced = answer_replaced(&messages, i);
        // The replacement answer renders the source cards.
        let placement = placements.get(&i).cloned().unwrap_or_default();
        let sources = if replaced { Vec::new() } else { all_sources.clone() };
        let read_more_source = if m.tool_name == "read_more" {
            read_more_source(&messages, i)
        } else { None };
        let repeat_question = m.role == ChatRole::Assistant
            && asked_question(&messages[..i]) == m.content
            && !m.content.is_empty();
        let reasoning_in_group = group_reasoning.values().any(|answer| *answer == i);
        let board_fact = if m.role == ChatRole::Assistant { submitted_fact(&messages, i) } else { None };
        let report = report_views.get(&m.seq).cloned();
        let fragment = if m.role == ChatRole::Tool { fragments.get(&m.seq).cloned() } else { None };
        rsx! {
            div { "data-chat-message": "{m.seq}", style: "display: contents;",
            if let Some(text) = fragment {
                NarrationLine { key: "narration-{m.seq}", text }
            }
            MessageEntry {
                key: "{m.seq}",
                message: m.clone(),
                highlight,
                sources,
                card_handles: placement.inline,
                trailing_docs: placement.documents,
                trailing_pages: placement.pages,
                trailing_items: placement.items,
                web_pages: web_pages.clone(),
                items: cited_items.clone(),
                cited_handles: cited_handles.clone(),
                conflicting_handles: conflicting.clone(),
                datasets: datasets.clone(),
                todo_versions: todo_versions.clone(),
                read_more_source,
                repeat_question,
                replaced,
                reasoning_in_group,
                board_fact,
                report,
                draft,
            }
            }
        }
    };
    let live_tools = stream
        .as_ref()
        .map(|turn| turn.tool_rows.clone())
        .unwrap_or_default();
    let live_group_start = live_group_start(&messages, &segments, &summaries, !live_tools.is_empty());
    let joined_live_end = if live_group_start.is_some() { live_tools.len() } else { 0 };
    // The group that shows the reasoning of the live answer: the group of the live tool
    // rows, or the stored group that the answer follows. `None` keeps it beside the answer.
    let live_reasoning = stream.as_ref().is_some_and(|turn| !turn.reasoning.is_empty());
    let live_reasoning_group = if !live_reasoning {
        None
    } else if live_tools.is_empty() {
        segments.last().copied()
            .filter(|(start, end)| *end == messages.len() && is_group(&messages, *start, *end))
            .map(|(start, _)| ReasoningPlace::Stored(start))
    } else if let Some(start) = live_group_start {
        Some(ReasoningPlace::Stored(start))
    } else {
        Some(ReasoningPlace::Live)
    };
    let live_elapsed = stream.as_ref().and_then(|turn| {
        let before = live_group_start
            .and_then(|start| start.checked_sub(1).and_then(|index| messages.get(index)))
            .or_else(|| messages.last());
        before.and_then(|message| timestamp_ms(&message.created_ms)).map(|start| {
            turn.server_now_ms.saturating_sub(start).clamp(0, i64::from(u32::MAX)) as u32
        })
    });
    // The final group shows as live while its newest row is a running compaction, also
    // with no live tool rows. This changes only the elapsed counter.
    // The stream rows join a group only at `live_group_start`.
    let compacting_start = if stream_live { compacting_group(&messages, &segments) } else { None };
    let compacting_elapsed = compacting_start.and_then(|start| {
        let turn = stream.as_ref()?;
        let before = start.checked_sub(1).and_then(|index| messages.get(index)).unwrap_or(&messages[start]);
        timestamp_ms(&before.created_ms).map(|from| {
            turn.server_now_ms.saturating_sub(from).clamp(0, i64::from(u32::MAX)) as u32
        })
    });

    rsx! {
        div {
            id: "x-chat-transcript",
            "data-chat-turn": "{turn}",
            style: "flex: 1; overflow-y: auto; padding: 18px; display: flex; \
                    flex-direction: column; gap: 12px;",
            if messages.is_empty() {
                div { style: "color: var(--x-ink-faint); font-size: var(--x-text-md);",
                    {tr!("chat-transcript-ask-a-question-about-the")}
                }
            }
            for (start, end) in segments.iter().copied() {
                if !is_group(&messages, start, end) {
                    {entry(start)}
                } else {
                    ToolRunGroup {
                        key: "tools-{messages[start].seq}",
                        group: messages[start].seq,
                        opened: opened_groups,
                        summary: if live_group_start == Some(start) {
                            tr!("chat-transcript-running-tool", tool_run_summary_messages_start_end_run_: (tool_run_summary(
                                    &messages[start..end],
                                    run_duration_ms(start.checked_sub(1).map(|b| &messages[b]), &messages[start..end]),
                                )).to_string(), joined_live_end: joined_live_end, if_joined_live_end_1_tr_chat_transcript_: (if joined_live_end == 1 { tr!("chat-transcript-call") } else { tr!("chat-transcript-calls") }).to_string())
                        } else {
                            tool_run_summary(
                                &messages[start..end],
                                run_duration_ms(start.checked_sub(1).map(|b| &messages[b]), &messages[start..end]),
                            )
                        },
                        force_open: active_msg.is_some_and(|a| (start..end).contains(&a)),
                        live: live_group_start == Some(start) || compacting_start == Some(start),
                        elapsed_ms: if live_group_start == Some(start) {
                            live_elapsed
                        } else if compacting_start == Some(start) {
                            compacting_elapsed
                        } else {
                            None
                        },
                        narration: newest_fragment(
                            &fragments,
                            messages[start..end].iter().map(|m| m.seq).chain(
                                if live_group_start == Some(start) { live_tools[..joined_live_end].iter().map(|t| t.seq).collect::<Vec<_>>() } else { Vec::new() },
                            ),
                        ),
                        for i in start..end {
                            {entry(i)}
                        }
                        if live_group_start == Some(start) {
                            for tool in live_tools[..joined_live_end].to_vec() {
                                div {
                                    key: "stream-tool-{tool.seq}",
                                    style: "display: flex; flex-direction: column; gap: 8px;",
                                    if let Some(text) = fragments.get(&tool.seq).cloned() {
                                        NarrationLine { text }
                                    }
                                    ToolCard {
                                        tool_name: tool.tool_name.clone(),
                                        tool_input: tool.summary.clone(),
                                        tool_output: String::new(),
                                        content_summary: tool.summary.clone(),
                                        running: !tool.done,
                                        elapsed_ms: tool.elapsed_ms,
                                        datasets: datasets.clone(),
                                    }
                                }
                            }
                        }
                        if let Some(answer) = group_reasoning.get(&start).copied() {
                            ReasoningDisclosure {
                                key: "reasoning-{messages[answer].seq}",
                                reasoning: reasoning_without_narration(&messages[answer].reasoning, &steps_of(turn_of(&messages, answer))),
                            }
                        }
                        if live_reasoning_group == Some(ReasoningPlace::Stored(start)) {
                            if let Some(turn) = stream.as_ref() {
                                ReasoningDisclosure {
                                    key: "reasoning-{turn.answer_seq}",
                                    reasoning: reasoning_without_narration(&turn.reasoning, &steps_of(turn_seqs_last(&messages))),
                                }
                            }
                        }
                    }
                    if let Some(snapshot) = summaries.get(&(end - 1)).cloned() {
                        div { key: "todo-summary-{messages[end - 1].seq}", "data-todo-change": "true",
                            "data-todo-version": "{snapshot.version}",
                            TodoSummary { snapshot: snapshot.clone() }
                        }
                    }
                }
            }
            if let Some(turn) = stream.as_ref() {
                if joined_live_end == 0 && !turn.tool_rows.is_empty() {
                    ToolRunGroup {
                        key: "tools-{turn.tool_rows[0].seq}",
                        group: turn.tool_rows[0].seq,
                        opened: opened_groups,
                        summary: tr!("chat-transcript-running-tool-2", turn_tool_rows_len: turn.tool_rows.len(), if_turn_tool_rows_len_1_tr_chat_transcri: (if turn.tool_rows.len() == 1 { tr!("chat-transcript-call") } else { tr!("chat-transcript-calls") }).to_string()),
                        force_open: false,
                        live: true,
                        elapsed_ms: live_elapsed,
                        narration: newest_fragment(&fragments, turn.tool_rows.iter().map(|t| t.seq)),
                        for tool in turn.tool_rows.clone() {
                            if let Some(text) = fragments.get(&tool.seq).cloned() {
                                NarrationLine { key: "narration-{tool.seq}", text }
                            }
                            ToolCard {
                                key: "stream-tool-{tool.seq}",
                                tool_name: tool.tool_name.clone(),
                                tool_input: tool.summary.clone(),
                                tool_output: String::new(),
                                content_summary: tool.summary.clone(),
                                running: !tool.done,
                                elapsed_ms: tool.elapsed_ms,
                                datasets: datasets.clone(),
                            }
                        }
                        if live_reasoning_group == Some(ReasoningPlace::Live) {
                            ReasoningDisclosure {
                                key: "reasoning-{turn.answer_seq}",
                                reasoning: reasoning_without_narration(&turn.reasoning, &steps_of(turn_seqs_last(&messages))),
                            }
                        }
                    }
                }
                if live_reasoning_group.is_none() && !turn.reasoning.is_empty() {
                    div {
                        key: "stream-reasoning-{turn.answer_seq}",
                        style: "align-self: stretch; max-width: 96%; padding: 4px 2px 0;",
                        ReasoningDisclosure { key: "reasoning-{turn.answer_seq}", reasoning: reasoning_without_narration(&turn.reasoning, &steps_of(turn_seqs_last(&messages))) }
                    }
                }
                if !turn.content.is_empty() {
                    div {
                        key: "stream-answer-{turn.answer_seq}",
                        style: "align-self: stretch; max-width: 96%; padding: 4px 2px;",
                        // The live answer keeps every handle a chip. Its citation rows
                        // can still be in the stream, not in `messages`.
                        MarkdownishText { text: turn.content.clone() }
                        // The cursor marks this as the live tail rather than a finished
                        // answer, identical content, different promise.
                        if stream_live {
                            span { style: "color: var(--x-link);", "\u{258D}" }
                        }
                    }
                }
            }
            if !pending.documents.is_empty() || !pending.pages.is_empty() || !pending.items.is_empty() {
                div { "data-pending-citations": "true", style: "align-self: stretch; max-width: 96%; padding: 0 2px;",
                    UnreferencedCitations { documents: pending.documents, pages: pending.pages, items: pending.items,
                        web_pages: web_pages.clone(), conflicting: conflicting.clone() }
                }
            }
        }
    }
}

/// The source cards that no marker of the answer text places.
#[component]
fn UnreferencedCitations(
    documents: Vec<ChatDocRef>,
    pages: Vec<common::chat_pages::ChatPageRef>,
    #[props(default)]
    items: Vec<common::chat_items::ChatItemRef>,
    web_pages: Vec<common::chat_pages::ChatPageRef>,
    conflicting: Vec<String>,
) -> Element {
    rsx! {
        if !documents.is_empty() || !pages.is_empty() || !items.is_empty() {
            div { "data-unreferenced-citations": "true",
                if !documents.is_empty() {
                    DocumentCitationCards { sources: documents, conflicting }
                }
                for page in pages {
                    div { "data-citation-handle": "{page.handle}",
                        "data-citation-aliases": serde_json::to_string(&web_pages.iter().filter(|source| source.url == page.url).map(|source| source.handle.clone()).collect::<Vec<_>>()).unwrap_or_default(),
                        if !page.why.is_empty() { p { "{page.why}" } }
                        else { p { {page.terms.join("; ")} } }
                        WebPageCard { page: page.clone(), passages: web_pages.iter().filter(|source| source.url == page.url).cloned().collect::<Vec<_>>() }
                    }
                }
                for item in items {
                    super::ItemCitationCard { key: "{item.handle}", item }
                }
            }
        }
    }
}

#[derive(Clone, Default)]
struct CitationPlacement {
    inline: Vec<String>,
    documents: Vec<ChatDocRef>,
    pages: Vec<common::chat_pages::ChatPageRef>,
    items: Vec<common::chat_items::ChatItemRef>,
}

/// The source cards of each answer, by row index. The key `messages.len()` holds the cards
/// of a turn without an answer yet: they follow the rows of that turn.
fn citation_placements(
    messages: &[ChatMessageItem],
    docs: &[ChatDocRef],
    pages: &[common::chat_pages::ChatPageRef],
    items: &[common::chat_items::ChatItemRef],
) -> HashMap<usize, CitationPlacement> {
    let mut result = HashMap::new();
    let mut seen = HashSet::new();
    let identity = |handle: &str| {
        if handle.is_empty() { return None; }
        docs.iter().find(|doc| doc.handle == handle).map(|doc| format!("document:{}", doc.file_hash))
            .or_else(|| pages.iter().find(|page| page.handle == handle).map(|page| format!("page:{}", page.url)))
            .or_else(|| items.iter().find(|item| item.handle == handle).map(|item| format!("{}:{}", item.kind, item.id)))
    };
    // The cited handles of the rows, then every source of the session for the last turn.
    let issued_in = |rows: &[ChatMessageItem], last_turn: bool| {
        let mut issued = Vec::new();
        for row in rows {
            if row.tool_name == "cite_documents" { issued.extend(row.parsed_doc_refs().into_iter().map(|doc| doc.handle)); }
            if row.tool_name == "cite_pages" { issued.extend(common::chat_pages::extract_page_refs(&row.tool_output).into_iter().map(|page| page.handle)); }
            if row.tool_name == "cite_chats_and_boards" { issued.extend(common::chat_items::extract_item_refs(&row.tool_output).into_iter().map(|item| item.handle)); }
        }
        if last_turn {
            issued.extend(docs.iter().map(|doc| doc.handle.clone()));
            issued.extend(pages.iter().map(|page| page.handle.clone()));
            issued.extend(items.iter().map(|item| item.handle.clone()));
        }
        issued
    };
    let place = |issued: Vec<String>, seen: &mut HashSet<String>, placement: &mut CitationPlacement| {
        for handle in issued {
            if let Some(key) = identity(&handle) {
                if seen.insert(key) {
                    if let Some(source) = docs.iter().find(|doc| doc.handle == handle) {
                        placement.documents.extend(docs.iter().filter(|doc| doc.file_hash == source.file_hash).cloned());
                    }
                    if let Some(page) = pages.iter().find(|page| page.handle == handle) { placement.pages.push(page.clone()); }
                    if let Some(item) = items.iter().find(|item| item.handle == handle) { placement.items.push(item.clone()); }
                }
            }
        }
    };
    for (index, message) in messages.iter().enumerate() {
        if message.role != ChatRole::Assistant || answer_replaced(messages, index) { continue; }
        let mut placement = CitationPlacement::default();
        for handle in referenced_handles(&message.content) {
            if let Some(key) = identity(&handle) {
                if seen.insert(key) { placement.inline.push(handle); }
            }
        }
        let start = messages[..index].iter().rposition(|row| row.role == ChatRole::User).unwrap_or(0);
        let next_user = messages[index + 1..].iter().position(|row| row.role == ChatRole::User)
            .map(|offset| index + 1 + offset).unwrap_or(messages.len());
        let final_answer = !messages[index + 1..next_user].iter().any(|row| row.role == ChatRole::Assistant);
        if final_answer {
            // A later turn owns the sources that no row of this turn cites.
            place(issued_in(&messages[start..next_user], next_user == messages.len()), &mut seen, &mut placement);
        }
        result.insert(index, placement);
    }
    if let Some(last_user) = messages.iter().rposition(|row| row.role == ChatRole::User) {
        if !messages[last_user..].iter().any(|row| row.role == ChatRole::Assistant) {
            let mut placement = CitationPlacement::default();
            place(issued_in(&messages[last_user..], true), &mut seen, &mut placement);
            result.insert(messages.len(), placement);
        }
    }
    result
}

/// One to three suggestion cards fill and focus the composer when selected. The cards keep
/// the three columns of the grid, so fewer cards leave the remaining columns empty.
#[component]
fn FollowUpSuggestions(prompts: Vec<String>, mut draft: Signal<common::links::RichText>) -> Element {
    rsx! {
        if !prompts.is_empty() {
            div {
                class: "x-chat-follow-ups",
                role: "group",
                "aria-label": "Suggested questions",
                div {
                    class: "x-chat-follow-ups-heading",
                    span {
                        class: "x-chat-follow-ups-mark",
                        "aria-hidden": "true",
                        dioxus_free_icons::Icon { icon: dioxus_free_icons::icons::md_action_icons::MdHelpOutline, width: 13, height: 13 }
                    }
                    {tr!("chat-transcript-suggested-next")}
                }
                div {
                    class: "x-chat-follow-ups-cards",
                    for (index, prompt) in prompts.into_iter().enumerate() {
                        button {
                            key: "{index}",
                            r#type: "button",
                            class: "x-chat-follow-up",
                            onclick: move |_| {
                                draft.set(common::links::RichText::plain(prompt.clone()));
                                document::eval("document.querySelector('[data-chat-composer]')?.focus();");
                            },
                            "{prompt}"
                        }
                    }
                }
            }
        }
    }
}

fn is_question(message: &ChatMessageItem) -> bool {
    message.role == ChatRole::Tool && message.tool_name == "ask_user"
}

/// Whether the row at `i` belongs in a tool group: a tool row, a compaction line, an
/// instruction to the agent, or an answer that a later answer replaces. A question is a
/// top-level interaction, so it never belongs in a group.
fn group_member(messages: &[ChatMessageItem], i: usize) -> bool {
    let m = &messages[i];
    !is_question(m)
        && (m.role == ChatRole::Tool
            || m.role == ChatRole::Compaction
            || m.role.is_instruction()
            || answer_replaced(messages, i))
}

/// Whether the range renders as a collapsible group. A lone answer, user message or other
/// row renders on its own, and so does a question. A lone compaction line renders as a
/// group, so the transcript shows one form for it.
fn is_group(messages: &[ChatMessageItem], start: usize, end: usize) -> bool {
    end - start > 1 || group_member(messages, start)
}

/// Whether a row is a compaction line that is still running. The worker writes the line
/// twice at one seq: `running` when the compaction starts, and `done` when its model step
/// ends.
pub(crate) fn is_running_compaction(message: &ChatMessageItem) -> bool {
    message.role == ChatRole::Compaction
        && serde_json::from_str::<serde_json::Value>(&message.content)
            .ok()
            .and_then(|value| value.get("state").and_then(|state| state.as_str()).map(|s| s == "running"))
            .unwrap_or(false)
}

/// The rows of `messages` as index ranges: each run of consecutive group members
/// (`group_member`) is one range, and each other row is a range of its own. A todo call
/// that shows a task summary (`summaries`) ends its range, so the summary follows the group
/// and later calls start another group. A todo call without a summary stays inside its group.
fn tool_run_segments(messages: &[ChatMessageItem], summaries: &HashMap<usize, common::chat_types::TodoSnapshot>) -> Vec<(usize, usize)> {
    let mut out: Vec<(usize, usize)> = Vec::new();
    for i in 0..messages.len() {
        match out.last_mut() {
            Some((start, end))
                if group_member(messages, i)
                    && group_member(messages, *start)
                    && !summaries.contains_key(&(*end - 1)) =>
            {
                *end = i + 1;
            }
            _ => out.push((i, i + 1)),
        }
    }
    out
}

/// The final stored tool group keeps its identity while stream rows extend it. A group
/// that ends with a task summary is closed, so live rows start a group of their own.
fn live_group_start(
    messages: &[ChatMessageItem],
    segments: &[(usize, usize)],
    summaries: &HashMap<usize, common::chat_types::TodoSnapshot>,
    has_live_tools: bool,
) -> Option<usize> {
    if !has_live_tools {
        return None;
    }
    let (start, end) = segments.last().copied()?;
    let first = &messages[start];
    if end == messages.len()
        && (first.role == ChatRole::Tool || first.role == ChatRole::Compaction || first.role.is_instruction())
        && !is_question(first)
        && !summaries.contains_key(&(end - 1))
    {
        Some(start)
    } else {
        None
    }
}

/// The start of the final group when its newest row is a running compaction line.
fn compacting_group(messages: &[ChatMessageItem], segments: &[(usize, usize)]) -> Option<usize> {
    let (start, end) = segments.last().copied()?;
    (end == messages.len() && is_group(messages, start, end) && is_running_compaction(&messages[end - 1]))
        .then_some(start)
}

/// Where the live answer's reasoning renders: inside the stored group that starts at the
/// index, or inside the group of the live tool rows.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum ReasoningPlace {
    Stored(usize),
    Live,
}

/// The answer whose reasoning each group shows, by group start.
///
/// Stored reasoning covers a whole repair round and names no tool, so it belongs to the
/// group of that round's tool rows: the group directly before the answer. An answer
/// with no group before it keeps its reasoning beside it, and so does an answer that a
/// later answer replaces, which renders inside its round's group already. A question row
/// is no group, so it never receives reasoning.
fn reasoning_groups(messages: &[ChatMessageItem], segments: &[(usize, usize)]) -> HashMap<usize, usize> {
    let mut out = HashMap::new();
    for (start, end) in segments.iter().copied() {
        let Some(answer) = messages.get(end) else { continue };
        if answer.role == ChatRole::Assistant && !answer.reasoning.is_empty()
            && !answer_replaced(messages, end) && is_group(messages, start, end)
        {
            out.insert(start, end);
        }
    }
    out
}

/// A run of tool rows, collapsed behind its summary line. The line expands to the cards.
/// Each group starts closed, also while it runs, and only a click of the user opens or
/// closes it. `opened` holds that choice by `group`, the seq of the first row. The choice
/// stays while the chat streams. `force_open` holds it open while the conversation search
/// points at a row inside it.
#[component]
fn ToolRunGroup(
    summary: String,
    group: u32,
    opened: Signal<HashSet<u32>>,
    force_open: bool,
    #[props(default)] live: bool,
    #[props(default)] elapsed_ms: Option<u32>,
    /// The newest narration fragment of the group, shown above the closed group.
    #[props(default)] narration: String,
    children: Element,
) -> Element {
    let mut opened = opened;
    let shown = opened.read().contains(&group) || force_open;
    let action = if shown { tr!("chat-transcript-hide") } else { tr!("chat-transcript-show") };
    rsx! {
        div {
            class: "x-chat-tool-run",
            "data-tool-group": "{group}",
            style: "display: flex; flex-direction: column; gap: 8px;",
            if !shown && !narration.is_empty() {
                NarrationLine { text: narration.clone() }
            }
            button {
                class: "x-chat-tool-run-toggle",
                "aria-expanded": "{shown}",
                style: "align-self: flex-start; display: flex; gap: 8px; align-items: baseline; \
                        background: #F8FAFC; border: 1px solid; border-color: var(--x-border); border-radius: 8px; \
                        padding: 5px 10px; cursor: pointer; font-size: var(--x-text-sm); color: var(--x-ink); \
                        text-align: left;",
                onclick: move |_| {
                    let mut groups = opened.write();
                    if !groups.remove(&group) {
                        groups.insert(group);
                    }
                },
                span { "{summary}" }
                if live { ElapsedCounter { already_ms: elapsed_ms } }
                span { style: "font-size: var(--x-text-xs); color: var(--x-link); text-decoration: underline;", "{action}" }
            }
            if shown {
                div {
                    style: "display: flex; flex-direction: column; gap: 12px; padding-left: 10px; \
                            border-left: 2px solid #E2E8F0;",
                    {children}
                }
            }
        }
    }
}

/// The model's text before a tool call, in gray (`common::chat_types::narration_fragments`).
#[component]
fn NarrationLine(text: String) -> Element {
    rsx! {
        div {
            class: "x-chat-narration",
            style: "color: var(--x-ink-muted); font-size: var(--x-text-sm); line-height: var(--x-line-detail); \
                    white-space: pre-wrap; overflow-wrap: anywhere;",
            "{text}"
        }
    }
}

/// The fragment of the highest call seq among `seqs`, or empty.
fn newest_fragment(fragments: &HashMap<u32, String>, seqs: impl Iterator<Item = u32>) -> String {
    seqs.filter(|seq| fragments.contains_key(seq)).max().and_then(|seq| fragments.get(&seq).cloned()).unwrap_or_default()
}

/// The seq of the user message that opened the turn of row `index`.
fn turn_of(messages: &[ChatMessageItem], index: usize) -> Option<u32> {
    messages[..=index.min(messages.len().saturating_sub(1))].iter().rev().find(|m| m.role == ChatRole::User).map(|m| m.seq)
}

/// The seq of the newest user message.
fn turn_seqs_last(messages: &[ChatMessageItem]) -> Option<u32> {
    messages.iter().rev().find(|m| m.role == ChatRole::User).map(|m| m.seq)
}

/// The text of the stored answers of one turn, which holds the plan prose of its rounds.
fn turn_answers(messages: &[ChatMessageItem], turn_seq: u32) -> String {
    messages
        .iter()
        .skip_while(|m| m.seq != turn_seq)
        .skip(1)
        .take_while(|m| m.role != ChatRole::User)
        .filter(|m| m.role == ChatRole::Assistant)
        .map(|m| m.content.as_str())
        .collect::<Vec<_>>()
        .join("\n\n")
}

/// Every document hash this conversation has named a dataset for.
///
/// The first naming wins. A hash is the same document in every dataset that holds it, so
/// a later row naming a second dataset describes the same bytes and would only move a
/// link from one copy to another.
fn dataset_by_hash(messages: &[ChatMessageItem]) -> HashMap<String, String> {
    let mut datasets: HashMap<String, String> = HashMap::new();
    for message in messages {
        for doc in message.parsed_doc_refs() {
            if !doc.file_hash.is_empty() && !doc.collection_dataset.is_empty() {
                datasets.entry(doc.file_hash).or_insert(doc.collection_dataset);
            }
        }
        if message.tool_output.is_empty() {
            continue;
        }
        if let Ok(value) = serde_json::from_str::<serde_json::Value>(&message.tool_output) {
            collect_datasets(&value, &mut datasets, 0);
        }
    }
    datasets
}

/// Walk a tool result for objects carrying both a hash and a dataset.
///
/// Shape-agnostic on purpose: a search hit, a cited document and a read document all
/// carry the pair, at three different depths, and a walker keyed on the tool's name would
/// need a branch per tool and would miss the next one.
fn collect_datasets(
    value: &serde_json::Value,
    datasets: &mut HashMap<String, String>,
    depth: usize,
) {
    // Deep enough for every envelope the agent tier wraps a result in, and a bound rather
    // than none because the payload is not this build's to trust.
    if depth > 8 {
        return;
    }
    match value {
        serde_json::Value::Object(fields) => {
            let text = |key: &str| fields.get(key).and_then(|v| v.as_str()).unwrap_or_default();
            let hash = text("file_hash");
            // A paged search item carries the collection and the short dataset name that
            // `collections/list` returns, and no `collection_dataset`.
            let dataset = match (text("collection_dataset"), text("collectionname"), text("dataset")) {
                (full, _, _) if !full.is_empty() => full.to_string(),
                (_, collection, short) if !collection.is_empty() && !short.is_empty() => {
                    compose_collection_dataset(collection, short)
                }
                _ => String::new(),
            };
            if !hash.is_empty() && !dataset.is_empty() {
                datasets.entry(hash.to_string()).or_insert(dataset);
            }
            for nested in fields.values() {
                collect_datasets(nested, datasets, depth + 1);
            }
        }
        serde_json::Value::Array(items) => {
            for item in items {
                collect_datasets(item, datasets, depth + 1);
            }
        }
        _ => {}
    }
}

/// The citation sources of one chat session, as its transcript shows them: each document
/// citation with its reason, its search snippet, term and route, the cited web pages, and the
/// handles that the session gives to more than one document. The board fact pane reads the
/// explore session of a fact through this function too.
#[derive(Debug, Clone, PartialEq, Default)]
pub struct SessionSources {
    pub documents: Vec<ChatDocRef>,
    pub pages: Vec<common::chat_pages::ChatPageRef>,
    /// The cited chats and boards (`cite_chats_and_boards`).
    pub items: Vec<common::chat_items::ChatItemRef>,
    pub conflicting: Vec<String>,
}

pub fn session_citation_sources(
    messages: &[ChatMessageItem],
    tree: &[common::storage_tree::CollectionNode],
    run_cited_refs: &[ChatDocRef],
) -> SessionSources {
    let pages = common::chat_pages::merge_page_refs(messages.iter().flat_map(|row| {
        match row.tool_name.as_str() {
            "cite_pages" => common::chat_pages::extract_page_refs(&row.tool_output),
            "execute" => common::chat_types::code_citation_outputs(&row.tool_output, "cite_pages")
                .iter().flat_map(|output| common::chat_pages::extract_page_refs(output)).collect(),
            _ => Vec::new(),
        }
    }).collect::<Vec<_>>());
    let mut documents = messages.iter().enumerate().filter(|(_, row)| row.tool_name == "cite_documents")
        .flat_map(|(index, _)| citation_search_context_with_tree(messages, index, tree)).collect::<Vec<_>>();
    documents.extend(messages.iter().filter(|row| row.tool_name == "execute")
        .flat_map(ChatMessageItem::parsed_doc_refs));
    documents.extend(run_cited_refs.iter().cloned());
    documents.retain(|source| !source.handle.is_empty());
    let items = common::chat_items::merge_item_refs(messages.iter().filter(|row| row.tool_name == "cite_chats_and_boards")
        .flat_map(|row| common::chat_items::extract_item_refs(&row.tool_output)).collect::<Vec<_>>());
    SessionSources { documents, pages, items, conflicting: conflicting_handles(messages) }
}

/// The handles that the citation rows of the conversation give to more than one document.
/// Records from before durable handles can hold such a handle. The answer links it to no
/// document, and its citation card names the conflict.
fn conflicting_handles(messages: &[ChatMessageItem]) -> Vec<String> {
    let mut documents: Vec<(String, String)> = Vec::new();
    let mut conflicting: Vec<String> = Vec::new();
    for message in messages {
        if message.role != ChatRole::Tool || message.tool_name != "cite_documents" {
            continue;
        }
        for doc in message.parsed_doc_refs() {
            if doc.handle.is_empty() {
                continue;
            }
            // A stored ref can hold the whole hash or its first 16 characters.
            let document: String = doc.file_hash.chars().take(16).collect();
            match documents.iter().find(|(handle, _)| handle == &doc.handle) {
                Some((_, known)) if known != &document => {
                    if !conflicting.contains(&doc.handle) {
                        conflicting.push(doc.handle.clone());
                    }
                }
                Some(_) => {}
                None => documents.push((doc.handle.clone(), document)),
            }
        }
    }
    conflicting
}

/// Every handle that a `cite_documents` result of the conversation gave: the handles of
/// the transcript rows, and `run_cited_handles`, which the server read from the run
/// threads of every depth.
fn issued_handles(messages: &[ChatMessageItem], run_cited_handles: &[String]) -> Vec<String> {
    let mut handles: Vec<String> = run_cited_handles.to_vec();
    for message in messages {
        if message.role == ChatRole::Tool && message.tool_name == "cite_documents" {
            for doc in message.parsed_doc_refs() {
                if !doc.handle.is_empty() && !handles.contains(&doc.handle) {
                    handles.push(doc.handle);
                }
            }
        }
    }
    handles
}

fn asked_question(messages: &[ChatMessageItem]) -> String {
    messages
        .iter()
        .rev()
        .take_while(|message| message.role == ChatRole::Tool || message.role.is_instruction())
        .filter(|message| message.tool_name == "ask_user")
        .last()
        .and_then(|message| serde_json::from_str::<serde_json::Value>(&message.tool_input).ok())
        .map(|value| value.get("input").cloned().unwrap_or(value))
        .and_then(|value| value.get("question").and_then(|value| value.as_str()).map(str::to_string))
        .unwrap_or_default()
}

/// The arguments of the `submit_board_fact` row of the answer at `index`: the row that the
/// board wrote after the answer when it converted the report, or in an older explore turn,
/// the call in the tool run just before the answer.
fn submitted_fact(messages: &[ChatMessageItem], index: usize) -> Option<String> {
    let is_fact = |message: &&ChatMessageItem| message.tool_name == "submit_board_fact";
    messages[index + 1..]
        .iter()
        .take_while(|message| message.role == ChatRole::Tool)
        .find(is_fact)
        .or_else(|| messages[..index]
            .iter()
            .rev()
            .take_while(|message| message.role == ChatRole::Tool || message.role.is_instruction())
            .find(is_fact))
        .map(|message| message.tool_input.clone())
}

/// The report of an answer row as the transcript shows it: the pinned file version, and the
/// chat text of the answer, which the transcript shows under the report.
#[derive(Debug, Clone, PartialEq)]
pub struct ReportView {
    pub name: String,
    pub version: u32,
    pub acknowledgement: String,
    /// False when the version could not be read. The row then shows its chat text.
    pub found: bool,
    /// Every file version that the turn delivered, the shown one included
    /// (`ChatMessageItem::report_refs`). Only the shown version's text is loaded.
    pub files: Vec<common::chat_types::ReportRef>,
}

/// The messages with the report version as the text of each answer that names one, and the
/// report of each such answer by seq.
fn with_reports(
    mut messages: Vec<ChatMessageItem>,
    reports: &[common::chat_types::WorkspaceVersion],
) -> (Vec<ChatMessageItem>, HashMap<u32, ReportView>) {
    let mut views = HashMap::new();
    for message in messages.iter_mut() {
        let Some(report) = message.report_ref() else { continue };
        let found = reports.iter().find(|v| v.name == report.name && v.version == report.version);
        let acknowledgement = match found {
            Some(version) => std::mem::replace(&mut message.content, version.content.clone()),
            None => String::new(),
        };
        let files = message.report_refs();
        views.insert(message.seq, ReportView {
            name: report.name, version: report.version, acknowledgement, found: found.is_some(),
            files,
        });
    }
    (messages, views)
}

fn read_more_source(messages: &[ChatMessageItem], index: usize) -> Option<(String, u32, u32)> {
    let input: serde_json::Value = serde_json::from_str(&messages.get(index)?.tool_input).ok()?;
    let input = input.get("input").unwrap_or(&input);
    let handle = input.get("continuation").and_then(|value| value.as_str())?;
    let prior = messages[..index].iter().enumerate().rev().find(|(_, row)| {
        row.role == ChatRole::Tool
            && crate::components::chat_components::tool_cards::tool_content(&row.tool_output)
                .as_ref().is_some_and(|value| {
                    value.get("more").and_then(|more| more.as_str()) == Some(handle)
                        || value.get("items").and_then(|items| items.as_array()).is_some_and(|items| {
                            items.iter().any(|item| item.get("more").and_then(|more| more.as_str()) == Some(handle))
                        })
                })
    })?;
    if prior.1.tool_name == "read_more" {
        let (name, seq, part) = read_more_source(messages, prior.0)?;
        Some((name, seq, part + 1))
    } else {
        Some((prior.1.tool_name.clone(), prior.1.seq, 2))
    }
}

/// Add the newest earlier search context for each cited document.
#[cfg(test)]
fn citation_search_context(messages: &[ChatMessageItem], index: usize) -> Vec<ChatDocRef> {
    citation_search_context_with_tree(messages, index, &[])
}

fn citation_search_context_with_tree(messages: &[ChatMessageItem], index: usize, tree: &[common::storage_tree::CollectionNode]) -> Vec<ChatDocRef> {
    let mut refs = messages[index].parsed_doc_refs();
    let extracted = common::chat_types::extract_doc_refs(
        &messages[index].tool_name, &messages[index].tool_output);
    for doc in &mut refs {
        if !doc.quote_verified {
            if let Some(candidate) = extracted.iter().find(|item| item.handle == doc.handle
                && item.file_hash == doc.file_hash && !item.snippet.is_empty()) {
                doc.snippet = candidate.snippet.clone();
                doc.find_query = candidate.find_query.clone();
            }
        }
        for search in messages[..index].iter().rev().filter(|row| {
            row.role == ChatRole::Tool && matches!(row.tool_name.as_str(), "search_collections" | "search_passages")
        }) {
            let input = serde_json::from_str::<serde_json::Value>(&search.tool_input).unwrap_or_default();
            let input = input.get("input").unwrap_or(&input);
            let queries = input.get("queries").and_then(|v| v.as_array()).map(|values|
                values.iter().filter_map(|v| v.as_str().map(str::to_string)).collect::<Vec<_>>())
                .or_else(|| input.get("query").and_then(|v| v.as_str()).map(|value| vec![value.to_string()]))
                .unwrap_or_default();
            let mut found = common::chat_types::extract_doc_refs_with_queries(
                &search.tool_name, &search.tool_output, &queries);
            found.extend(search.parsed_doc_refs());
            if let Some(hit) = found.into_iter().find(|hit| {
                let length = hit.file_hash.len().min(doc.file_hash.len());
                length >= 12 && (hit.file_hash.starts_with(&doc.file_hash) || doc.file_hash.starts_with(&hit.file_hash))
                    && (hit.collectionname.is_empty() || doc.collectionname.is_empty()
                        || hit.collectionname == doc.collectionname)
            }) {
                let matched_query = hit.find_query.clone();
                if doc.term.is_empty() {
                    doc.term = matched_query.clone();
                }
                doc.search_snippet = hit.snippet;
                if !doc.quote_verified && !matched_query.is_empty() {
                    doc.find_query = matched_query.clone();
                }
                let reproducible = input.as_object().is_some_and(|fields| fields.keys().all(|key|
                    matches!(key.as_str(), "query" | "queries" | "collectionname" | "collections" | "limit" | "max_results" | "offset")));
                if reproducible && !matched_query.is_empty() && doc.term == matched_query
                    && !doc.collection_dataset.is_empty()
                {
                    let mut matched_input = input.clone();
                    matched_input["query"] = serde_json::Value::String(matched_query.clone());
                    if let Some(crate::routes::Route::SearchPage { query, .. }) =
                        super::tool_disclosure::search_route_from_tool_input(&search.tool_name, &matched_input.to_string(), tree)
                    {
                        doc.search_route = crate::routes::Route::SearchPage {
                            query,
                            current_search_result_page: 0,
                            selected_result_hash: crate::data_definitions::url_param::UrlParam(Some(doc.document_identifier())),
                            doc_viewer_state: crate::data_definitions::url_param::UrlParam(Some(
                                crate::data_definitions::doc_viewer_state::DocViewerState::from_find_query(matched_query))),
                        }.to_string();
                    }
                }
                break;
            }
        }
    }
    refs
}

/// Return citations from the answer turn, including its repair round.
#[cfg(test)]
fn citations_for_answer(messages: &[ChatMessageItem], answer_index: usize) -> Vec<ChatDocRef> {
    let mut refs: Vec<ChatDocRef> = Vec::new();
    // True after the note of a citation repair round. The answer before that note is
    // replaced by this one, so the citations before it belong to this answer too.
    let mut after_note = false;
    for (index, message) in messages[..answer_index].iter().enumerate().rev() {
        match message.role {
            ChatRole::Tool => {
                if message.tool_name == "cite_documents" {
                    refs.extend(citation_search_context(messages, index));
                }
            }
            ChatRole::Nag if is_citation_note(message) => after_note = true,
            // Another nag is a prompt to the model inside the same turn.
            ChatRole::Nag => {}
            ChatRole::Assistant if after_note => after_note = false,
            // Anything else closes the turn.
            _ => break,
        }
    }
    refs.reverse();
    merge_citations(refs)
}

fn is_citation_note(message: &ChatMessageItem) -> bool {
    message.role == ChatRole::Nag && message.tool_name == CITATION_NOTE_NAME
}

/// Whether the answer at `index` is replaced by a later answer of its turn. That is so when
/// the note of a citation repair round follows it, and the round wrote an answer with text.
/// A round that wrote no text keeps the earlier answer.
fn answer_replaced(messages: &[ChatMessageItem], index: usize) -> bool {
    if messages[index].role != ChatRole::Assistant {
        return false;
    }
    let rest = &messages[index + 1..];
    let turn_end = rest
        .iter()
        .position(|m| m.role == ChatRole::User)
        .unwrap_or(rest.len());
    let turn = &rest[..turn_end];
    let Some(note) = turn.iter().position(|m| m.role == ChatRole::Assistant || is_citation_note(m))
    else {
        return false;
    };
    is_citation_note(&turn[note])
        && turn[note + 1..]
            .iter()
            .any(|m| m.role == ChatRole::Assistant && !m.content.trim().is_empty())
}

/// The time of a turn as `YYYY-MM-DD HH:mm ±HH:mm`: `utc_ms` moved by `offset_minutes`, the
/// offset of the browser time zone at that instant.
pub fn format_turn_time(utc_ms: i64, offset_minutes: i32) -> String {
    let local = utc_ms.div_euclid(60_000) + i64::from(offset_minutes);
    let (days, minute_of_day) = (local.div_euclid(1440), local.rem_euclid(1440));
    // Civil date from days since 1970-01-01, after H. Hinnant's `civil_from_days`.
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = yoe + era * 400 + i64::from(month <= 2);
    let sign = if offset_minutes < 0 { '-' } else { '+' };
    let offset = offset_minutes.unsigned_abs();
    format!(
        "{year:04}-{month:02}-{day:02} {:02}:{:02} {sign}{:02}:{:02}",
        minute_of_day / 60,
        minute_of_day % 60,
        offset / 60,
        offset % 60
    )
}

/// The time of a turn in the browser time zone, from `created_ms` (RFC 3339 with an offset),
/// else from `created_at`. Empty when neither parses, and in a server render, so the time zone
/// of the server never selects the shown time.
fn turn_time(created_ms: &str, created_at: &str) -> String {
    #[cfg(target_arch = "wasm32")]
    {
        use web_sys::js_sys::Date;
        let instant = [created_ms, created_at]
            .into_iter()
            .map(|text| Date::parse(text))
            .find(|ms| ms.is_finite());
        match instant {
            // `getTimezoneOffset` is UTC minus local time, in minutes, at that instant.
            Some(ms) => format_turn_time(ms as i64, -(Date::new(&ms.into()).get_timezone_offset() as i32)),
            None => String::new(),
        }
    }
    #[cfg(not(target_arch = "wasm32"))]
    {
        let _ = (created_ms, created_at);
        String::new()
    }
}

/// A person's turn: a line with the sender and the time above the blue box, aligned to the
/// right. A turn without a recorded sender shows the time only.
#[component]
fn UserTurn(
    seq: u32,
    content: String,
    references: Vec<common::links::ChatReference>,
    highlight: bool,
    ring: String,
    sender: String,
    created_ms: String,
    created_at: String,
) -> Element {
    let time = turn_time(&created_ms, &created_at);
    rsx! {
        div {
            class: "x-chat-user-turn",
            style: "align-self: flex-end; display: flex; flex-direction: column; align-items: flex-end; gap: 2px; max-width: 78%;",
            if !sender.is_empty() || !time.is_empty() {
                div {
                    class: "x-chat-user-meta",
                    style: "font-size: var(--x-text-detail); color: var(--x-ink-muted);",
                    if !sender.is_empty() {
                        span { class: "x-chat-user-sender", style: "font-weight: 600;", "{sender}" }
                    }
                    if !sender.is_empty() && !time.is_empty() { " · " }
                    if !time.is_empty() {
                        span { class: "x-chat-user-time", "{time}" }
                    }
                }
            }
            UserMessage { seq, content, references, highlight, ring }
        }
    }
}

/// A user message, with its references as chips that open the link (`ReferenceText`): at
/// most 3 lines, cut with an ellipsis by CSS, and a "Show" toggle in its
/// top-right corner that shows the whole message. The toggle says "Hide" while the message is
/// whole, and a click cuts it to 3 lines again. The toggle shows only when the cut text is
/// longer than 3 lines.
///
/// The text block has no padding, so its scroll height and its rectangle compare the text
/// alone. The block is measured only while it is cut: when it mounts cut, and when it changes
/// size while cut, for example when a side pane opens. An open block keeps the last result,
/// so an open message keeps its toggle. A message that holds the active find match shows open,
/// without a write to a signal during the render, and is measured as cut when it first mounts.
#[component]
fn UserMessage(seq: u32, content: String, references: Vec<common::links::ChatReference>, highlight: bool, ring: String) -> Element {
    let mut expanded = use_signal(|| false);
    let mut overflows = use_signal(|| false);
    let mut mounted = use_signal(|| None::<std::rc::Rc<MountedData>>);
    let open = expanded() || highlight;
    let measure = move |cut: bool| {
        if !cut {
            return;
        }
        let Some(block) = mounted.peek().clone() else { return };
        spawn(async move {
            if let (Ok(scroll), Ok(rect)) = (block.get_scroll_size().await, block.get_client_rect().await) {
                let over = scroll.height > rect.height() + 1.0;
                if *overflows.peek() != over {
                    overflows.set(over);
                }
            }
        });
    };
    let text_class = if open { "x-chat-user-text" } else { "x-chat-user-text x-chat-user-text-clamped" };
    // A message that a find match opened has not been measured cut. Its length decides then.
    let long = overflows() || (open && content.lines().count() > 3);
    let label = if open { tr!("chat-transcript-hide") } else { tr!("chat-transcript-show") };
    let padding = if long { "padding: 10px 64px 10px 14px;" } else { "padding: 10px 14px;" };
    rsx! {
        div {
            "data-chat-user": "{seq}",
            style: "position: relative; background: #4096FF; color: white; max-width: 100%; box-sizing: border-box; \
                    {padding} border-radius: 14px; white-space: pre-wrap; \
                    word-break: break-word; line-height: 1.55; {ring}",
            div {
                class: "{text_class}",
                onmounted: move |e: MountedEvent| {
                    mounted.set(Some(e.data()));
                    measure(!open);
                },
                onresize: move |_| measure(!open),
                crate::components::chat_components::ReferenceText { text: content.clone(), references: references.clone() }
            }
            if long {
                button {
                    class: "x-chat-user-toggle",
                    "aria-expanded": "{open}",
                    onclick: move |_| expanded.set(!open),
                    "{label}"
                }
            }
        }
    }
}

#[component]
fn MessageEntry(
    message: ChatMessageItem,
    highlight: bool,
    draft: Signal<common::links::RichText>,
    /// The documents rendered at citation positions in this answer.
    #[props(default)]
    sources: Vec<ChatDocRef>,
    #[props(default)]
    web_pages: Vec<common::chat_pages::ChatPageRef>,
    #[props(default)]
    card_handles: Vec<String>,
    #[props(default)]
    trailing_docs: Vec<ChatDocRef>,
    #[props(default)]
    trailing_pages: Vec<common::chat_pages::ChatPageRef>,
    #[props(default)]
    trailing_items: Vec<common::chat_items::ChatItemRef>,
    /// The cited chats and boards of the conversation.
    #[props(default)]
    items: Vec<common::chat_items::ChatItemRef>,
    /// The handles that the citations of the conversation gave (`issued_handles`).
    #[props(default)]
    cited_handles: Vec<String>,
    /// See [`conflicting_handles`].
    #[props(default)]
    conflicting_handles: Vec<String>,
    /// See [`dataset_by_hash`]. Read by the entities card and by nothing else.
    #[props(default)]
    datasets: HashMap<String, String>,
    #[props(default)]
    todo_versions: Vec<common::chat_types::TodoSnapshot>,
    #[props(default)]
    read_more_source: Option<(String, u32, u32)>,
    #[props(default)]
    repeat_question: bool,
    /// True when a later answer of the turn replaces this one (`answer_replaced`).
    #[props(default)]
    replaced: bool,
    /// True when the group before this answer shows its reasoning (`reasoning_groups`).
    #[props(default)]
    reasoning_in_group: bool,
    /// The arguments of the `submit_board_fact` call that this answer reports (`submitted_fact`).
    #[props(default)]
    board_fact: Option<String>,
    /// The report that this answer shows (`with_reports`).
    #[props(default)]
    report: Option<ReportView>,
) -> Element {
    let ring = if highlight {
        "outline: 2px solid #F59E0B; outline-offset: 2px;"
    } else {
        ""
    };

    match message.role {
        ChatRole::User => rsx! {
            UserTurn {
                seq: message.seq,
                content: message.content.clone(),
                references: message.references.clone(),
                highlight,
                ring: ring.to_string(),
                sender: message.sender.clone(),
                created_ms: message.created_ms.clone(),
                created_at: message.created_at.clone(),
            }
        },
        ChatRole::Assistant => {
            let retries = message.parsed_retry_errors();
            // Absent for a turn nothing counted, and for every streaming partial: the
            // counts arrive with the finished row, and a footer that appears mid-answer
            // showing zeros would read as a measurement of nothing.
            let context_footer = message.context_footer().shared();
            rsx! {
                div {
                    style: "align-self: stretch; max-width: 96%; padding: 4px 2px; {ring}",
                    if !message.reasoning.is_empty() && !reasoning_in_group {
                        ReasoningDisclosure { key: "reasoning-{message.seq}", reasoning: message.reasoning.clone() }
                    }
                    if replaced {
                        // Collapsed, and not marked as an answer: the answer after the
                        // citation repair round replaces it.
                        details {
                            "data-chat-replaced-answer": "{message.seq}",
                            summary {
                                style: "cursor: pointer; color: var(--x-ink-muted); font-size: var(--x-text-sm);",
                                {tr!("chat-transcript-earlier-answer")}
                            }
                            MarkdownishText {
                                text: message.content.clone(),
                                cited_handles: Some(cited_handles.clone()),
                                conflicting_handles: conflicting_handles.clone(),
                                sources: sources.clone(),
                                pages: web_pages.clone(),
                                items: items.clone(),
                                card_handles: Some(if replaced { Vec::new() } else { card_handles.clone() }),
                            }
                            if let Some(footer) = context_footer.as_ref() {
                                div {
                                    style: "margin-top: 4px; font-size: var(--x-text-detail); color: #6B7280; \
                                            font-variant-numeric: tabular-nums;",
                                    "{footer}"
                                }
                            }
                        }
                    } else if !repeat_question {
                        if let Some(report) = report.clone() {
                            ReportHeader { report }
                        }
                        div {
                            "data-chat-answer": "{message.seq}",
                            "data-chat-report": report.as_ref().filter(|r| r.found).map(|r| format!("{}:{}", r.name, r.version)).unwrap_or_default(),
                            MarkdownishText {
                                text: message.content.clone(),
                                cited_handles: Some(cited_handles.clone()),
                                conflicting_handles: conflicting_handles.clone(),
                                sources: sources.clone(),
                                pages: web_pages.clone(),
                                items: items.clone(),
                                card_handles: Some(if replaced { Vec::new() } else { card_handles.clone() }),
                            }
                        }
                        if let Some(report) = report.as_ref().filter(|r| r.found && !r.acknowledgement.trim().is_empty()) {
                            // The Markdown text takes its colour from `--x-ink-strong`, so the
                            // note sets that variable to the muted colour. Its handles link to
                            // the citations of the report, and the source cards stay under the
                            // report only.
                            div { class: "x-chat-report-note", "data-chat-report-note": "{message.seq}",
                                style: "margin-top: 6px; --x-ink-strong: var(--x-ink-muted);",
                                MarkdownishText {
                                    text: report.acknowledgement.clone(),
                                    cited_handles: Some(cited_handles.clone()),
                                    conflicting_handles: conflicting_handles.clone(),
                                    sources: sources.clone(),
                                    pages: web_pages.clone(),
                                    items: items.clone(),
                                    card_handles: Some(Vec::new()),
                                }
                            }
                        }
                    } else {
                        // The question card above shows this text. A browser test reads
                        // the answer of a turn that asked the user from this element.
                        span { "data-chat-asked": "{message.seq}", hidden: true, "{message.content}" }
                    }
                    // A turn that only succeeded on retry is a healthy answer over an
                    // unhealthy agent tier. Worth saying, quietly, rather than hiding.
                    if !retries.is_empty() {
                        AttemptDisclosure {
                            summary: tr!("chat-transcript-answered-after-failed-attempt", retries_len: retries.len(), if_retries_len_1_else_s: (if retries.len() == 1 { "" } else { "s" }).to_string()),
                            errors: retries,
                            tone_color: "var(--x-warning)",
                        }
                    }
                    if !replaced {
                        UnreferencedCitations { documents: trailing_docs, pages: trailing_pages, items: trailing_items,
                            web_pages: web_pages.clone(), conflicting: conflicting_handles.clone() }
                        if let Some(tool_input) = board_fact.clone() {
                            BoardFactSummary { tool_input }
                        }
                        FollowUpSuggestions { prompts: message.follow_up_prompts(), draft }
                    }
                    if let Some(footer) = context_footer.filter(|_| !replaced) {
                        div {
                            class: "x-chat-turn-footer",
                            style: "margin-top: 6px; padding-bottom: 11px; border-bottom: 1px solid #80808033; text-align: center; font-size: var(--x-text-detail); color: #6B7280; font-variant-numeric: tabular-nums;",
                            title: tr!("chat-transcript-tokens-the-conversation-carries-the"),
                            "{footer}"
                        }
                    }
                }
            }
        }
        ChatRole::Tool => {
            let refs = message.parsed_doc_refs();
            rsx! {
                div { "data-todo-call": if common::chat_todos::TODO_MUTATIONS.contains(&message.tool_name.as_str()) || message.tool_name == "read_todo" { "true" } else { "false" },
                    style: "display: flex; flex-direction: column; gap: 8px; {ring}",
                    if let Some(label) = message.call_origin_label().shared() {
                        div { class: "x-chat-call-origin", style: "font-size: var(--x-text-detail); color: #475569;", "{label}" }
                    }
                    ToolCard {
                        tool_name: message.tool_name.clone(),
                        tool_input: message.tool_input.clone(),
                        tool_output: message.tool_output.clone(),
                        doc_refs: refs.clone(),
                        content_summary: message.content.clone(),
                        datasets: datasets.clone(),
                        todo_versions: todo_versions.clone(),
                        read_more_source: read_more_source.clone(),
                    }
                    ToolImages { refs: message.shown_images(), tool_name: message.tool_name.clone() }
                    if !refs.is_empty() && message.tool_name != "cite_documents" {
                        DocRefsDisclosure { tool_name: message.tool_name.clone(), refs }
                    }
                }
            }
        }
        // Deliberately unlike both neighbours it could be confused with: not the blue
        // user bubble, because the user did not write it, and not the red error card,
        // because nothing has gone wrong. A narrow inset note, aligned with the
        // assistant's own column, reads as the turn talking to itself.
        // Collapsed: the text is an instruction the system gave the agent, which a person
        // reads only to see why the agent went on.
        ChatRole::Nag => rsx! {
            details {
                class: "x-chat-nag",
                style: "align-self: flex-start; max-width: 88%; background: white; \
                        color: var(--x-ink); border-left: 3px solid #AAAAAA33; padding: 6px 12px; \
                        border-radius: 0 8px 8px 0; font-size: var(--x-text-detail); {ring}",
                summary { style: "cursor: pointer; font-weight: 600;", {tr!("chat-transcript-instruction-to-the-agent")} }
                div {
                    style: "margin-top: 4px; white-space: pre-wrap; word-break: break-word;",
                    "{message.content}"
                }
            }
        },
        ChatRole::Compaction => rsx! {
            CompactionLine { content: message.content.clone(), ring: ring.to_string() }
        },
        ChatRole::Error => {
            let retries = message.parsed_retry_errors();
            rsx! {
                div {
                    style: "align-self: flex-start; background: #FEF2F2; color: var(--x-danger); \
                            max-width: 88%; border: 1px solid #FECACA; padding: 10px 14px; \
                            border-radius: 12px; {ring}",
                    div { "{message.content}" }
                    DeliveredFiles { files: message.report_refs() }
                    // The final error is often the least informative of the set. A
                    // timeout that followed a real 500 says much less than the 500 did.
                    // The list is every attempt including the one quoted above, so it is
                    // labelled by what it holds: reading it as "earlier" attempts turned
                    // one failure into a report of a turn that failed twice.
                    if !retries.is_empty() {
                        AttemptDisclosure {
                            summary: tr!("chat-transcript-failed-attempt", retries_len: retries.len(), if_retries_len_1_else_s: (if retries.len() == 1 { "" } else { "s" }).to_string()),
                            errors: retries,
                            tone_color: "var(--x-danger)",
                        }
                    }
                }
            }
        }
    }
}

#[component]
fn CompactionLine(content: String, ring: String) -> Element {
    let value: serde_json::Value = serde_json::from_str(&content).unwrap_or_default();
    let state = value.get("state").and_then(|v| v.as_str()).unwrap_or_default();
    let before = value.get("tokens_before").and_then(|v| v.as_u64()).unwrap_or(0);
    let target = value.get("target").and_then(|v| v.as_u64()).unwrap_or(0);
    let after = value.get("tokens_after").and_then(|v| v.as_u64()).unwrap_or(0);
    let steps = value.get("steps_summarised").and_then(|v| v.as_u64()).unwrap_or(0);
    let reached = value.get("target_reached").and_then(|v| v.as_bool()).unwrap_or(true);
    // A version 2 line lists the state of each summary part. A version 3 line has one
    // summary, and `summary_state` is `failed` when it gave no text.
    let failed = value.get("part_states").and_then(|v| v.as_array()).map(|parts| {
        parts.iter().filter(|part| part.as_str() == Some("failed")).count()
    }).unwrap_or(0);
    let summary_failed = value.get("summary_state").and_then(|v| v.as_str()) == Some("failed");
    let mut record_open = use_signal(|| false);
    let line = if state == "running" {
        tr!("chat-transcript-compacting", before: before.to_string(), target: target.to_string())
    } else if summary_failed {
        tr!("chat-transcript-compaction-failed", after: after.to_string())
    } else {
        tr!("chat-transcript-compacted", steps: steps.to_string(), before: before.to_string(), after: after.to_string())
    };
    rsx! {
        div { class: "x-chat-compaction", style: "align-self: stretch; font-size: var(--x-text-xs); color: var(--x-ink); {ring}",
            "{line}"
            if !reached && !summary_failed { span { {tr!("chat-transcript-the-context-stays-above-the", target: target.to_string())} } }
            if failed > 0 { span { {tr!("chat-transcript-summary-parts-failed-the-record", failed: failed.to_string())} } }
            if let Some(record) = value.get("record").and_then(|v| v.as_str()).filter(|r| !r.is_empty()) {
                button {
                    style: "margin-left: 8px; background: none; border: none; color: var(--x-link); cursor: pointer; text-decoration: underline;",
                    onclick: move |_| {
                        let next = !*record_open.peek();
                        record_open.set(next);
                    },
                    {tr!("chat-transcript-show-the-record")}
                }
                if *record_open.read() { MarkdownishText { text: record.to_string() } }
            }
        }
    }
}

/// The model's reasoning trace, collapsed by default. It narrates how the answer was
/// produced and is never part of the answer body. It renders inside the group of the
/// round's tool rows (`reasoning_groups`), or beside an answer that has no such group.
#[component]
fn ReasoningDisclosure(reasoning: String) -> Element {
    let mut open = use_signal(|| false);
    let shown = *open.read();
    rsx! {
        div { class: "x-chat-reasoning", style: "margin-bottom: 6px;",
            button {
                "aria-expanded": "{shown}",
                style: "background: none; border: none; padding: 0; cursor: pointer; \
                        font-size: var(--x-text-xs); color: var(--x-ink-muted); text-decoration: underline;",
                onclick: move |_| {
                    let next = !*open.peek();
                    open.set(next);
                },
                if *open.read() { {tr!("chat-transcript-hide-reasoning")} } else { {tr!("chat-transcript-show-reasoning")} }
            }
            if *open.read() {
                pre {
                    style: "margin: 6px 0 0 0; white-space: pre-wrap; word-break: break-word; \
                            font-size: var(--x-text-xs); line-height: 1.5; color: var(--x-ink); \
                            background: #F1F5F9; padding: 8px 10px; border-radius: 8px; \
                            max-height: 260px; overflow: auto;",
                    "{reasoning}"
                }
            }
        }
    }
}

/// The documents one tool call surfaced, collapsed behind a line that counts them.
///
/// Collapsed by default because a search result set is *evidence for* the answer, not
/// the answer: one `search_collections` call rendered 46 document cards with a 400-
/// character preview each, so a page holding a 31-character answer was 22 168 characters
/// of scrolling. The summary line carries the two facts worth having without opening it
/// (which tool ran and how many documents it found), because a bare chevron makes the
/// reader open every one of them to find out whether it is worth opening.
#[component]
pub(crate) fn DocRefsDisclosure(tool_name: String, refs: Vec<ChatDocRef>) -> Element {
    let mut open = use_signal(|| false);
    let count = refs.len();
    let tool = if tool_name.is_empty() || tool_name == "tool" {
        tr!("chat-transcript-generic-tool")
    } else {
        tool_name
    };
    rsx! {
        div { style: "display: flex; flex-direction: column; gap: 8px;",
            button {
                class: "x-chat-docrefs-toggle",
                style: "align-self: flex-start; background: none; border: none; padding: 0; \
                        cursor: pointer; font-size: var(--x-text-xs); color: var(--x-link); \
                        text-decoration: underline;",
                onclick: move |_| {
                    let next = !*open.peek();
                    open.set(next);
                },
                if *open.read() {
                    {tr!("chat-transcript-from-u-hide", count: count, tool: tool.to_string())}
                } else {
                    {tr!("chat-transcript-from-u-show", count: count, tool: tool.to_string())}
                }
            }
            if *open.read() && matches!(tool.as_str(), "search_collections" | "search_passages") {
                // A search row lists its documents as lines, each with an action that
                // opens the document at the query that matched it.
                for doc in refs.into_iter() {
                    ChatDocRefRow { key: "{doc.file_hash}", doc }
                }
            } else if *open.read() {
                // Keyed on the hash alone. Appending the loop index made two rows for the
                // same document distinct nodes, so any duplicate that reached here was
                // guaranteed to render twice; `extract_doc_refs` now collapses them, and
                // the key no longer hides it if that ever stops being true.
                for (i, doc) in refs.into_iter().enumerate() {
                    ChatDocRefRow { key: "{i}-{doc.file_hash}", doc }
                }
            }
        }
    }
}

/// Collapsed list of the errors from attempts that preceded this row.
#[component]
fn AttemptDisclosure(
    summary: String,
    errors: Vec<String>,
    tone_color: &'static str,
) -> Element {
    let mut open = use_signal(|| false);
    rsx! {
        div { style: "margin-top: 6px;",
            button {
                style: "background: none; border: none; padding: 0; cursor: pointer; \
                        font-size: var(--x-text-xs); text-decoration: underline; color: {tone_color};",
                onclick: move |_| {
                    let next = !*open.peek();
                    open.set(next);
                },
                if *open.read() { {tr!("chat-transcript-u-hide", summary: summary.to_string())} } else { {tr!("chat-transcript-u-show", summary: summary.to_string())} }
            }
            if *open.read() {
                ul {
                    class: "x-error-display",
                    style: "margin: 6px 0 0 0; padding-left: 18px; font-size: var(--x-text-xs); \
                            line-height: 1.5; opacity: 0.9;",
                    for (i, e) in errors.into_iter().enumerate() {
                        li { key: "{i}", style: "word-break: break-word;", "{e}" }
                    }
                }
            }
        }
    }
}

/// Message for a nonempty unverified quote.
///
/// `quote_reason` values are written by `collection_search_server.citations`. An empty
/// reason is a stored message that never recorded one, so the wording stays the
/// message this page already showed.
fn unverified_quote_message(reason: &str) -> String {
    match reason {
        "short" => tr!("chat-transcript-unverified-quote-the-quoted-span"),
        "lookup_failed" => tr!("chat-transcript-unverified-quote-the-document-text"),
        _ => tr!("chat-transcript-unverified-quote-this-wording-was"),
    }
}

/// The documents the agent put forward, under the answer that used them.
///
/// Not the search cards, which stay where they are under their disclosure. Those are
/// everything a search returned; this is the agent's own claim about what mattered, and
/// showing the first in place of the second is what turns an answer into a pile of links.
///
/// Each entry carries the handle that appears in the prose, so a reader following `[D3]`
/// out of a sentence lands on the document it names.
#[component]
pub(super) fn DocumentCitationCards(
    sources: Vec<ChatDocRef>,
    /// See [`conflicting_handles`]. An entry with such a handle gets no jump target.
    #[props(default)]
    conflicting: Vec<String>,
) -> Element {
    let mut seen = HashSet::new();
    let grouped = merge_citations(sources.clone()).into_iter()
        .filter(|doc| seen.insert(doc.file_hash.clone())).take(15).collect::<Vec<_>>();
    rsx! {
        div {
            style: "margin-top: 10px; border-top: 1px solid; border-top-color: var(--x-border); padding-top: 8px;",
            div {
                style: "display: flex; flex-direction: column; gap: 8px;",
                for (index, doc) in grouped.into_iter().enumerate() {
                    div {
                        key: "{doc.handle}-{doc.file_hash}",
                        "data-citation-handle": if conflicting.contains(&doc.handle) { String::new() } else { doc.handle.clone() },
                        "data-citation-aliases": serde_json::to_string(&sources.iter().filter(|source| source.file_hash == doc.file_hash).map(|source| source.handle.clone()).collect::<Vec<_>>()).unwrap_or_default(),
                        "data-conflicting-handle": conflicting.contains(&doc.handle).to_string(),
                        class: "x-source-entry",
                        style: "display: flex; gap: 8px; align-items: flex-start;",
                        div {
                            style: "flex: 1 1 auto; min-width: 0;",
                            if !doc.why.is_empty() { div { style: "font-size: var(--x-text-sm); color: var(--x-ink); padding: 0 8px;", "{doc.why}" } }
                            ChatDocRefCard { doc: doc.clone(), index: index as u64, passages: sources.iter().filter(|source| source.file_hash == doc.file_hash).cloned().collect::<Vec<_>>() }
                            if conflicting.contains(&doc.handle) {
                                div {
                                    style: "font-size: var(--x-text-xs); color: var(--x-warning); padding: 0 4px 2px 4px;",
                                    {tr!("chat-transcript-citations-of-this-conversation-give", doc_handle: doc.handle.to_string())}
                                }
                            }
                            // Older stored citations can contain unverified quotes.
                            if !doc.quote.is_empty() && !doc.quote_verified {
                                div {
                                    style: "
                                        font-size: var(--x-text-xs); color: #92400E; background: #FFFBEB;
                                        border: 1px solid #FDE68A; border-radius: 6px;
                                        padding: 3px 7px; margin: 2px 4px;
                                    ",
                                    "{unverified_quote_message(&doc.quote_reason)}"
                                }
                            }
                        }
                    }
                }
            }
        }
    }
}


#[cfg(test)]
mod tests {

    #[test]
    fn a_turn_time_shows_the_local_minute_and_the_offset_of_its_instant() {
        // 2026-11-25T14:07:09Z and 2026-07-25T14:07:09Z in Europe/Bucharest and in UTC.
        assert_eq!(format_turn_time(1_795_615_629_000, 120), "2026-11-25 16:07 +02:00");
        assert_eq!(format_turn_time(1_784_988_429_000, 180), "2026-07-25 17:07 +03:00");
        assert_eq!(format_turn_time(1_795_615_629_000, 0), "2026-11-25 14:07 +00:00");
        // A negative offset that moves the date back: 2026-01-01T02:30:00Z at -09:30.
        assert_eq!(format_turn_time(1_767_234_600_000, -570), "2025-12-31 17:00 -09:30");
    }
    use super::*;
    use crate::components::chat_components::markdown_text::{
        Block, Span, mark_handles, parse_blocks,
    };

    fn test_doc() -> ChatDocRef {
        serde_json::from_value(serde_json::json!({"collection_dataset":"c_d", "file_hash":"a".repeat(64)})).unwrap()
    }

    #[test]
    fn sources_appear_once_across_answers_and_unmarked_sources_follow_the_answer() {
        let docs = vec![ChatDocRef { handle: "[D1]".into(), file_hash: "a".repeat(64),
            collection_dataset: "c_d".into(), ..test_doc() },
            ChatDocRef { handle: "[D2]".into(), file_hash: "b".repeat(64),
            collection_dataset: "c_d".into(), ..test_doc() }];
        let refs = serde_json::to_string(&docs).unwrap();
        let messages = vec![row(0, ChatRole::User, "", "", "Question"),
            row(1, ChatRole::Tool, "cite_documents", &refs, ""),
            row(2, ChatRole::Assistant, "", "", "First [D1]. Again [D1]."),
            row(3, ChatRole::User, "", "", "Next question"),
            row(4, ChatRole::Assistant, "", "", "Earlier source [D1].")];
        let places = citation_placements(&messages, &docs, &[], &[]);
        assert_eq!(places[&2].inline, vec!["[D1]"]);
        assert_eq!(places[&2].documents.iter().map(|doc| doc.handle.as_str()).collect::<Vec<_>>(), vec!["[D2]"]);
        assert!(places[&4].inline.is_empty() && places[&4].documents.is_empty());
    }

    #[test]
    fn a_turn_without_an_answer_keeps_its_own_unmarked_sources() {
        let docs = vec![ChatDocRef { handle: "[D1]".into(), file_hash: "a".repeat(64), ..test_doc() },
            ChatDocRef { handle: "[D2]".into(), file_hash: "b".repeat(64), ..test_doc() }];
        let messages = vec![row(0, ChatRole::User, "", "", "Question"),
            row(1, ChatRole::Assistant, "", "", "An answer without sources."),
            row(2, ChatRole::User, "", "", "Search for music"),
            row(3, ChatRole::Tool, "cite_documents", &serde_json::to_string(&docs[..1]).unwrap(), "")];
        let places = citation_placements(&messages, &docs, &[], &[]);
        assert!(places[&1].documents.is_empty());
        assert_eq!(places[&4].documents.iter().map(|doc| doc.handle.as_str()).collect::<Vec<_>>(), vec!["[D1]", "[D2]"]);
    }

    #[test]
    fn unmarked_pages_and_document_aliases_share_one_source_card() {
        let mut first = test_doc();
        first.handle = "[D1]".into();
        let mut alias = first.clone();
        alias.handle = "[D2]".into();
        alias.collection_dataset = "another_dataset".into();
        let failed = test_doc();
        let docs = vec![first, alias, failed];
        let page = serde_json::from_value(serde_json::json!({"handle":"[W1]", "url":"https://example.org/",
            "final_url":"https://example.org/", "title":"Example", "artifact_id":"source-id",
            "version":"version", "terms":["Exact source"], "quotes":["Exact source text"], "quote_verified":true})).unwrap();
        let messages = vec![row(0, ChatRole::User, "", "", "Question"),
            row(1, ChatRole::Tool, "cite_documents", &serde_json::to_string(&docs).unwrap(), ""),
            row(2, ChatRole::Assistant, "", "", "First [D1], alias [D2].")];
        let places = citation_placements(&messages, &docs, &[page], &[]);
        assert_eq!(places[&2].inline, vec!["[D1]"]);
        assert!(places[&2].documents.is_empty());
        assert_eq!(places[&2].pages.len(), 1);
    }

    #[test]
    fn chat_and_board_citations_get_one_card_each() {
        let output = serde_json::json!({"success": true, "citations": [
            {"handle": "[C1]", "kind": "chat", "id": "s1", "title": "Budget"},
            {"handle": "[B1]", "kind": "board", "id": "b1", "title": "Who paid"}]}).to_string();
        let mut tool = row(1, ChatRole::Tool, "cite_chats_and_boards", "", "");
        tool.tool_output = output;
        let messages = vec![row(0, ChatRole::User, "", "", "What did we find before?"), tool,
            row(2, ChatRole::Assistant, "", "", "The budget chat [C1] and again [C1].")];
        let sources = session_citation_sources(&messages, &[], &[]);
        assert_eq!(sources.items.iter().map(|i| i.handle.as_str()).collect::<Vec<_>>(), vec!["[C1]", "[B1]"]);
        let places = citation_placements(&messages, &[], &[], &sources.items);
        assert_eq!(places[&2].inline, vec!["[C1]"]);
        // The board that the answer does not mark shows after the answer.
        assert_eq!(places[&2].items.iter().map(|i| i.handle.as_str()).collect::<Vec<_>>(), vec!["[B1]"]);
    }

    #[test]
    fn citations_in_superseded_answers_do_not_consume_the_card() {
        let docs = vec![ChatDocRef { handle: "[D1]".into(), file_hash: "a".repeat(64), ..test_doc() }];
        let messages = vec![row(0, ChatRole::Assistant, "", "", "Draft [D1]."),
            row(1, ChatRole::Nag, CITATION_NOTE_NAME, "", "Repair"),
            row(2, ChatRole::Assistant, "", "", "Final [D1].")];
        let places = citation_placements(&messages, &docs, &[], &[]);
        assert!(!places.contains_key(&0));
        assert_eq!(places[&2].inline, vec!["[D1]"]);
    }

    #[test]
    fn citation_context_uses_the_newest_earlier_search_for_its_document() {
        let hash = "a".repeat(64);
        let mut search = row(1, ChatRole::Tool, "search_collections", "", "");
        search.tool_input = r#"{"queries":["old term"]}"#.into();
        search.tool_output = serde_json::json!({"items":[{
            "file_hash": &hash[..16], "collectionname":"c", "dataset":"d", "snippet":"old passage"
        }]}).to_string();
        let mut newer = search.clone();
        newer.seq = 2;
        newer.tool_input = r#"{"queries":["new term"]}"#.into();
        newer.tool_output = newer.tool_output.replace("old passage", "new passage");
        let citation = row(3, ChatRole::Tool, "cite_documents", &serde_json::json!([{
            "file_hash":hash, "collectionname":"c", "collection_dataset":"c_d", "term":""
        }]).to_string(), "");
        let mut future = newer.clone();
        future.seq = 4;
        future.tool_output = future.tool_output.replace("new passage", "future passage");
        let mut messages = vec![search, newer, citation, future];
        let [doc]: [ChatDocRef; 1] = citation_search_context(&messages, 2).try_into().unwrap();
        assert_eq!(doc.term, "new term");
        assert_eq!(doc.search_snippet, "new passage");
        messages[2].doc_refs = messages[2].doc_refs.replace(r#""term":"""#, r#""term":"explicit term""#);
        assert_eq!(citation_search_context(&messages, 2)[0].term, "explicit term");
    }

    #[test]
    fn a_paged_search_item_names_its_dataset() {
        let page = serde_json::json!({
            "items": [{
                "collectionname": "testdata",
                "file_hash": "abc123",
                "path": "/reports/one.pdf",
                "title": "one.pdf",
                "snippet": "",
                "canonical_file_type": "pdf",
                "dataset": "testfiles"
            }]
        });
        let mut datasets = HashMap::new();
        collect_datasets(&page, &mut datasets, 0);
        assert_eq!(
            datasets.get("abc123").map(String::as_str),
            Some("testdata_testfiles")
        );
    }

    fn row(seq: u32, role: ChatRole, tool_name: &str, doc_refs: &str, content: &str) -> ChatMessageItem {
        ChatMessageItem {
            seq,
            role,
            content: content.to_string(),
            tool_name: tool_name.to_string(),
            tool_input: String::new(),
            tool_output: String::new(),
            doc_refs: doc_refs.to_string(),
            created_at: String::new(),
            created_ms: String::new(),
            agent_duration_ms: 0,
            retry_errors: String::new(),
            reasoning: String::new(),
            context_tokens: 0,
            peak_context_tokens: 0,
            context_window: 0,
            streaming: false,
            usage_json: String::new(),
            references: Vec::new(),
            sender: String::new(),
        }
    }

    /// The spans of the answer `text` as the transcript marks them.
    fn marked(messages: &[ChatMessageItem], run_cited: &[String], text: &str) -> Vec<Span> {
        let issued = issued_handles(messages, run_cited);
        match mark_handles(parse_blocks(text), &issued, &[]).into_iter().next() {
            Some(Block::Paragraph(spans)) => spans,
            other => panic!("expected one paragraph, got {other:?}"),
        }
    }

    /// A transcript whose only citation row issued `[D1]`, then a chat answer.
    fn transcript_with_d1(answer: &str) -> Vec<ChatMessageItem> {
        vec![
            row(1, ChatRole::User, "", "", "question"),
            row(
                2,
                ChatRole::Tool,
                "cite_documents",
                r#"[{"handle": "[D1]", "collection_dataset": "c_ds", "file_hash": "aa"}]"#,
                "",
            ),
            row(3, ChatRole::Assistant, "", "", answer),
        ]
    }

    #[test]
    fn an_answer_shows_its_last_file_and_lists_every_delivered_version() {
        let mut answer = row(9, ChatRole::Assistant, "", "", "Five files are written.");
        answer.usage_json = r#"{"report":{"name":"e.md","version":1},"reports":[
            {"name":"a.md","version":2},{"name":"b.md","version":1},{"name":"c.md","version":1},
            {"name":"d.md","version":1},{"name":"e.md","version":1}]}"#.into();
        let older = {
            let mut older = row(3, ChatRole::Assistant, "", "", "One file.");
            older.usage_json = r#"{"report":{"name":"a.md","version":1}}"#.into();
            older
        };
        let version = |name: &str, version: u32, content: &str| common::chat_types::WorkspaceVersion {
            name: name.into(), version, content: content.into(), created_at: String::new() };
        let (messages, views) = with_reports(vec![older, answer],
            &[version("a.md", 1, "first text"), version("e.md", 1, "case five")]);
        let view = &views[&9];
        assert_eq!((view.name.as_str(), view.version, view.found), ("e.md", 1, true));
        assert_eq!(view.files.len(), 5);
        assert_eq!((view.files[0].name.as_str(), view.files[0].version), ("a.md", 2));
        assert_eq!(messages[1].content, "case five");
        assert_eq!(view.acknowledgement, "Five files are written.");
        // An older answer keeps its own pinned version after the later edit of a.md.
        assert_eq!((views[&3].version, views[&3].files.len()), (1, 1));
        assert_eq!(messages[0].content, "first text");
    }

    fn citation_note(seq: u32) -> ChatMessageItem {
        row(seq, ChatRole::Nag, CITATION_NOTE_NAME, "", "Call cite_documents")
    }

    #[test]
    fn an_answer_before_a_citation_round_with_a_new_answer_is_replaced() {
        let d1 = r#"[{"handle": "[D1]", "collection_dataset": "c_ds", "file_hash": "aa"}]"#;
        let d2 = r#"[{"handle": "[D2]", "collection_dataset": "c_ds", "file_hash": "bb"}]"#;
        let messages = vec![
            row(1, ChatRole::User, "", "", "question"),
            row(2, ChatRole::Tool, "cite_documents", d1, ""),
            row(3, ChatRole::Assistant, "", "", "first [D1] and Enron memo"),
            citation_note(4),
            row(5, ChatRole::Tool, "cite_documents", d2, ""),
            row(6, ChatRole::Assistant, "", "", "second [D1] [D2]"),
            row(7, ChatRole::User, "", "", "next"),
            row(8, ChatRole::Assistant, "", "", "third"),
        ];
        assert!(answer_replaced(&messages, 2));
        assert!(!answer_replaced(&messages, 5));
        assert!(!answer_replaced(&messages, 7));
        let handles: Vec<String> = citations_for_answer(&messages, 5)
            .into_iter()
            .map(|r| r.handle)
            .collect();
        assert_eq!(handles, vec!["[D1]", "[D2]"]);
    }

    #[test]
    fn a_nag_between_the_citation_call_and_the_answer_keeps_the_citations() {
        let d1 = r#"[{"handle": "[D1]", "collection_dataset": "c_ds", "file_hash": "aa"}]"#;
        let messages = vec![
            row(1, ChatRole::User, "", "", "question"),
            row(2, ChatRole::Tool, "cite_documents", d1, ""),
            row(3, ChatRole::Nag, "", "", "continue"),
            row(4, ChatRole::Assistant, "", "", "answer [D1]"),
        ];
        let handles: Vec<String> = citations_for_answer(&messages, 3)
            .into_iter()
            .map(|r| r.handle)
            .collect();
        assert_eq!(handles, vec!["[D1]"]);
    }

    #[test]
    fn a_citation_round_with_no_new_answer_or_another_note_keeps_the_answer() {
        let messages = vec![
            row(1, ChatRole::User, "", "", "question"),
            row(2, ChatRole::Assistant, "", "", "first"),
            citation_note(3),
            row(4, ChatRole::Tool, "cite_documents", "", ""),
            row(5, ChatRole::User, "", "", "next"),
            row(6, ChatRole::Assistant, "", "", "answer"),
            row(7, ChatRole::Nag, "", "", "continue"),
            row(8, ChatRole::Assistant, "", "", "later"),
        ];
        assert!(!answer_replaced(&messages, 1));
        assert!(!answer_replaced(&messages, 5));
    }

    fn snapshot(version: u32, texts: &[&str], first: &str) -> common::chat_types::TodoSnapshot {
        common::chat_types::TodoSnapshot { version, goal: "g".into(), items: texts.iter().enumerate().map(|(i, text)| {
            common::chat_types::TodoItemView { id: (i + 1).to_string(), text: text.to_string(),
                status: if i == 0 { first.to_string() } else { "pending".into() }, note: String::new(),
                replaces_id: String::new() }
        }).collect() }
    }

    fn todo_row(seq: u32, tool: &str, version: u32) -> ChatMessageItem {
        let mut message = row(seq, ChatRole::Tool, tool, "", "");
        message.tool_output = format!(r#"{{"version": {version}}}"#);
        message
    }

    /// The reported session: two writes, each followed by a mark that only set item 1 to
    /// in progress. Two summaries, four inspectable mutation rows, all inside groups.
    fn reported_session() -> (Vec<ChatMessageItem>, Vec<common::chat_types::TodoSnapshot>) {
        let messages = vec![
            row(0, ChatRole::User, "", "", "question"),
            todo_row(1, "write_todo", 1),
            todo_row(2, "mark_todo", 2),
            row(3, ChatRole::Tool, "web_search", "", ""),
            todo_row(4, "write_todo", 3),
            todo_row(5, "mark_todo", 4),
            row(6, ChatRole::Assistant, "", "", "answer"),
        ];
        let snapshots = vec![snapshot(1, &["a", "b"], "pending"), snapshot(2, &["a", "b"], "in_progress"),
                             snapshot(3, &["a2", "b"], "pending"), snapshot(4, &["a2", "b"], "in_progress")];
        (messages, snapshots)
    }

    #[test]
    fn todo_calls_stay_in_groups_and_a_summary_ends_its_group() {
        let (messages, snapshots) = reported_session();
        let summaries = todo_summaries(&messages, &snapshots);
        let mut shown: Vec<usize> = summaries.keys().copied().collect();
        shown.sort();
        assert_eq!(shown, vec![1, 4]);
        let segments = tool_run_segments(&messages, &summaries);
        assert_eq!(segments, vec![(0, 1), (1, 2), (2, 5), (5, 6), (6, 7)]);
        let grouped: usize = segments.iter().filter(|(start, end)| is_group(&messages, *start, *end))
            .map(|(start, end)| messages[*start..*end].iter().filter(|m| common::chat_todos::is_todo_mutation(m)).count())
            .sum();
        assert_eq!(grouped, 4);
    }

    #[test]
    fn tool_and_instruction_rows_share_a_group() {
        let messages = vec![
            row(1, ChatRole::Tool, "search_collections", "", ""),
            row(2, ChatRole::Nag, "", "", "continue"),
            row(3, ChatRole::Tool, "mark_todo", "", ""),
            row(4, ChatRole::Tool, "read_documents", "", ""),
        ];
        assert_eq!(tool_run_segments(&messages, &HashMap::new()), vec![(0, 4)]);
    }

    fn compaction(seq: u32, state: &str) -> ChatMessageItem {
        row(seq, ChatRole::Compaction, "", "", &format!(r#"{{"state":"{state}","tokens_before":90000,"target":40000}}"#))
    }

    #[test]
    fn a_compaction_line_joins_the_tool_rows_around_it() {
        let messages = vec![
            row(1, ChatRole::User, "", "", "q"),
            row(2, ChatRole::Tool, "search_collections", "", ""),
            compaction(3, "done"),
            row(4, ChatRole::Tool, "read_documents", "", ""),
            row(5, ChatRole::Assistant, "", "", "answer"),
        ];
        let segments = tool_run_segments(&messages, &HashMap::new());
        assert_eq!(segments, vec![(0, 1), (1, 4), (4, 5)]);
        assert!(is_group(&messages, 1, 4));
    }

    #[test]
    fn a_lone_compaction_line_renders_as_a_group() {
        let messages = vec![row(1, ChatRole::User, "", "", "q"), compaction(2, "done"), row(3, ChatRole::Assistant, "", "", "answer")];
        let segments = tool_run_segments(&messages, &HashMap::new());
        assert_eq!(segments, vec![(0, 1), (1, 2), (2, 3)]);
        assert!(is_group(&messages, 1, 2));
        assert!(!is_group(&messages, 0, 1));
        assert!(!is_group(&messages, 2, 3));
    }

    #[test]
    fn a_running_compaction_keeps_one_group_that_is_live_until_the_done_write() {
        let mut messages = vec![
            row(1, ChatRole::User, "", "", "q"),
            row(2, ChatRole::Tool, "search_collections", "", ""),
            compaction(3, "running"),
        ];
        let segments = tool_run_segments(&messages, &HashMap::new());
        assert_eq!(segments, vec![(0, 1), (1, 3)]);
        assert_eq!(compacting_group(&messages, &segments), Some(1));
        // No live tool rows: the stream does not join the group, and the summary has no
        // running-call suffix.
        assert_eq!(live_group_start(&messages, &segments, &HashMap::new(), false), None);
        let running_summary = tool_run_summary(&messages[1..3], Some(1_000));
        assert_eq!(running_summary, "Searched 1 term, 1 compaction, took 1s");

        // The done write replaces the row at the same seq.
        messages[2] = compaction(3, "done");
        let segments = tool_run_segments(&messages, &HashMap::new());
        assert_eq!(segments, vec![(0, 1), (1, 3)]);
        assert_eq!(compacting_group(&messages, &segments), None);
        assert_eq!(tool_run_summary(&messages[1..3], Some(1_000)), running_summary);
    }

    #[test]
    fn live_tools_join_a_final_group_that_starts_with_a_compaction() {
        let messages = vec![row(1, ChatRole::User, "", "", "q"), compaction(2, "done")];
        let segments = tool_run_segments(&messages, &HashMap::new());
        assert_eq!(live_group_start(&messages, &segments, &HashMap::new(), true), Some(1));
    }

    #[test]
    fn live_tools_join_the_final_stored_tool_group_unless_a_summary_closed_it() {
        let tools = vec![
            row(1, ChatRole::Tool, "search_collections", "", ""),
            row(2, ChatRole::Nag, "", "", "continue"),
        ];
        let none = HashMap::new();
        let segments = tool_run_segments(&tools, &none);
        assert_eq!(live_group_start(&tools, &segments, &none, true), Some(0));

        let closed = vec![
            row(1, ChatRole::Tool, "search_collections", "", ""),
            row(2, ChatRole::Assistant, "", "", "answer"),
        ];
        let segments = tool_run_segments(&closed, &none);
        assert_eq!(live_group_start(&closed, &segments, &none, true), None);

        let written = vec![row(1, ChatRole::Tool, "search_collections", "", ""), todo_row(2, "write_todo", 1)];
        let summaries = todo_summaries(&written, &[snapshot(1, &["a"], "pending")]);
        let segments = tool_run_segments(&written, &summaries);
        assert_eq!(live_group_start(&written, &segments, &summaries, true), None);
    }

    #[test]
    fn reasoning_belongs_to_the_group_before_its_answer() {
        let mut answer = row(3, ChatRole::Assistant, "", "", "answer");
        answer.reasoning = "thought".into();
        let messages = vec![row(1, ChatRole::User, "", "", "q"), row(2, ChatRole::Tool, "search_collections", "", ""), answer.clone()];
        let segments = tool_run_segments(&messages, &HashMap::new());
        assert_eq!(reasoning_groups(&messages, &segments), HashMap::from([(1, 2)]));

        let quick = vec![row(1, ChatRole::User, "", "", "q"), answer.clone()];
        let segments = tool_run_segments(&quick, &HashMap::new());
        assert!(reasoning_groups(&quick, &segments).is_empty());

        let mut question = row(2, ChatRole::Tool, "ask_user", "", "");
        question.tool_input = r#"{"question":"Which?"}"#.into();
        let asked = vec![row(1, ChatRole::User, "", "", "q"), question, answer.clone()];
        let segments = tool_run_segments(&asked, &HashMap::new());
        assert!(reasoning_groups(&asked, &segments).is_empty());
    }

    #[test]
    fn a_replaced_answer_keeps_its_reasoning_in_its_round_and_the_final_answer_gets_the_group() {
        let mut first = row(3, ChatRole::Assistant, "", "", "draft");
        first.reasoning = "first round".into();
        let mut last = row(6, ChatRole::Assistant, "", "", "final");
        last.reasoning = "second round".into();
        let messages = vec![
            row(1, ChatRole::User, "", "", "q"),
            row(2, ChatRole::Tool, "search_collections", "", ""),
            first,
            citation_note(4),
            row(5, ChatRole::Tool, "cite_documents", "", ""),
            last,
        ];
        let segments = tool_run_segments(&messages, &HashMap::new());
        assert_eq!(segments, vec![(0, 1), (1, 5), (5, 6)]);
        assert_eq!(reasoning_groups(&messages, &segments), HashMap::from([(1, 5)]));
    }

    #[test]
    fn a_question_uses_the_tool_input_inside_its_envelope() {
        let mut question = row(1, ChatRole::Tool, "ask_user", "", "");
        question.tool_input = r#"{"input":{"question":"Which source should I read?"}}"#.to_string();
        assert_eq!(asked_question(&[question]), "Which source should I read?");
    }

    #[test]
    fn two_questions_follow_the_group_and_the_first_is_the_answer() {
        let tool = row(1, ChatRole::Tool, "read_todo", "", "");
        let mut first = row(2, ChatRole::Tool, "ask_user", "", "");
        first.tool_input = r#"{"input":{"question":"First?"}}"#.to_string();
        let mut second = row(3, ChatRole::Tool, "ask_user", "", "");
        second.tool_input = r#"{"input":{"question":"Second?"}}"#.to_string();
        let messages = vec![tool, first, second];
        assert_eq!(tool_run_segments(&messages, &HashMap::new()), vec![(0, 1), (1, 2), (2, 3)]);
        assert_eq!(asked_question(&messages), "First?");
    }

    #[test]
    fn read_more_identifies_the_search_that_issued_its_handle() {
        let mut search = row(4, ChatRole::Tool, "search_collections", "", "");
        search.tool_output = r#"{"items":[],"more":"first"}"#.to_string();
        let mut second = row(5, ChatRole::Tool, "read_more", "", "");
        second.tool_input = r#"{"continuation":"first"}"#.to_string();
        second.tool_output = r#"{"items":[],"more":"second"}"#.to_string();
        let mut third = row(6, ChatRole::Tool, "read_more", "", "");
        third.tool_input = r#"{"continuation":"second"}"#.to_string();
        let messages = vec![search, second, third];
        assert_eq!(read_more_source(&messages, 2), Some(("search_collections".to_string(), 4, 3)));
    }

    #[test]
    fn read_more_identifies_a_document_item_handle() {
        let mut read = row(4, ChatRole::Tool, "read_documents", "", "");
        read.tool_output = r#"{"items":[{"path":"/a","more":"document-next"}]}"#.to_string();
        let mut next = row(5, ChatRole::Tool, "read_more", "", "");
        next.tool_input = r#"{"continuation":"document-next"}"#.to_string();
        assert_eq!(read_more_source(&[read, next], 1), Some(("read_documents".to_string(), 4, 2)));
    }

    #[test]
    fn a_handle_from_a_stored_run_citation_stays_a_chip() {
        let messages = transcript_with_d1("See [D2].");
        let spans = marked(&messages, &["[D2]".to_string()], "See [D2].");
        assert!(spans.contains(&Span::Handle("[D2]".to_string())), "{spans:?}");
    }

    #[test]
    fn a_handle_given_to_two_documents_is_conflicting_and_one_document_is_not() {
        let cite = |seq: u32, refs: &str| row(seq, ChatRole::Tool, "cite_documents", refs, "");
        let messages = vec![
            cite(1, r#"[{"handle": "[D1]", "collection_dataset": "c", "file_hash": "aaaaaaaaaaaaaaaa1111"},
                        {"handle": "[D2]", "collection_dataset": "c", "file_hash": "cccccccccccccccc"}]"#),
            cite(2, r#"[{"handle": "[D1]", "collection_dataset": "c", "file_hash": "bbbbbbbbbbbbbbbb"},
                        {"handle": "[D2]", "collection_dataset": "c", "file_hash": "cccccccccccccccc2222"}]"#),
        ];
        assert_eq!(conflicting_handles(&messages), vec!["[D1]".to_string()]);
        let blocks = crate::components::chat_components::markdown_text::mark_handles(
            parse_blocks("See [D1] and [D2]."),
            &["[D1]".to_string(), "[D2]".to_string()],
            &conflicting_handles(&messages),
        );
        let Block::Paragraph(spans) = &blocks[0] else {
            panic!("not a paragraph");
        };
        assert!(spans.contains(&Span::ConflictingHandle("[D1]".to_string())), "{spans:?}");
        assert!(spans.contains(&Span::Handle("[D2]".to_string())), "{spans:?}");
    }

    #[test]
    fn a_handle_that_no_citation_of_the_session_issued_is_marked() {
        let messages = transcript_with_d1("See [D3].");
        let spans = marked(&messages, &["[D2]".to_string()], "See [D3].");
        assert!(spans.contains(&Span::UncitedHandle("[D3]".to_string())), "{spans:?}");
    }

    #[test]
    fn a_handle_that_a_transcript_citation_row_issued_is_a_chip() {
        let messages = transcript_with_d1("See [D1].");
        let spans = marked(&messages, &[], "See [D1].");
        assert!(spans.contains(&Span::Handle("[D1]".to_string())), "{spans:?}");
    }
}


/// The line above an answer that shows a report: the file name and version, and a button
/// that opens that version in the workspace pane.
#[component]
fn ReportHeader(report: ReportView) -> Element {
    let open = try_use_context::<ChatWorkspaceOpen>();
    let label = tr!("chat-transcript-version-2", report_name: report.name.to_string(), report_version: report.version.to_string());
    rsx! {
        div { class: "x-chat-report-header",
            style: "display: flex; align-items: center; gap: 8px; margin-bottom: 4px; \
                    font-size: var(--x-text-sm); color: var(--x-ink-muted);",
            span { {tr!("chat-transcript-report", label: label.to_string())} }
            if let Some(open) = open {
                button {
                    style: "background: none; border: none; padding: 0; cursor: pointer; \
                            color: var(--x-link); font-size: var(--x-text-sm);",
                    onclick: move |_| open.open.call((report.name.clone(), Some(report.version))),
                    {tr!("chat-transcript-open-in-the-workspace")}
                }
            }
            if !report.found {
                span { {tr!("chat-transcript-this-version-could-not-be")} }
            }
        }
        if report.files.len() > 1 {
            DeliveredFiles { files: report.files.clone() }
        }
    }
}

/// The list of the file versions that a turn delivered. Each entry opens its own pinned
/// version in the workspace pane, never the latest version of the file. Nothing renders
/// for an empty list.
#[component]
fn DeliveredFiles(files: Vec<common::chat_types::ReportRef>) -> Element {
    let open = try_use_context::<ChatWorkspaceOpen>();
    if files.is_empty() {
        return rsx! {};
    }
    let count = files.len();
    rsx! {
        div { class: "x-chat-report-files", "data-chat-files": "{count}",
            style: "display: flex; flex-wrap: wrap; align-items: center; gap: 4px 10px; \
                    margin: 4px 0; font-size: var(--x-text-sm); color: var(--x-ink-muted);",
            span { {tr!("chat-transcript-files")} }
            for file in files.into_iter() {
                if let Some(open) = open {
                    button {
                        key: "{file.name}:{file.version}",
                        "data-chat-file": "{file.name}:{file.version}",
                        style: "background: none; border: none; padding: 0; cursor: pointer; \
                                color: var(--x-link); font-size: var(--x-text-sm);",
                        onclick: {
                            let (name, version) = (file.name.clone(), file.version);
                            move |_| open.open.call((name.clone(), Some(version)))
                        },
                        {tr!("chat-transcript-version", file_name: file.name.to_string(), file_version: file.version.to_string())}
                    }
                } else {
                    span { key: "{file.name}:{file.version}", "data-chat-file": "{file.name}:{file.version}",
                        {tr!("chat-transcript-version", file_name: file.name.to_string(), file_version: file.version.to_string())} }
                }
            }
        }
    }
}
