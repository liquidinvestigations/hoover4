//! `/ai_chat/boards/:board_id`, one investigation board of the signed-in user: the graph of
//! board facts and intents on the left, the selected node or the board overview on the right.
//!
//! The page reads the board again every few seconds while work can change it. The graph
//! layout settles in one pass after each read that changes the board, and a node that was
//! already placed keeps its place (`components::board_graph`). Nothing moves between two
//! reads.
//!
//! The fact detail renders the fact as the chat renders an answer: Markdown, handles such as
//! `[D1]`, and a citation card for each handle. A card click opens the explore chat of the
//! fact in a new tab with that document selected, so the person can browse its cards there.
//!
//! The graph keeps its node size at every node count. The pane scrolls, a drag pans it, and a
//! corner control sets the zoom, which is the `zoom` value of the address. When the selected
//! node is not wholly in the pane, at the first load or after a link in a detail pane selects
//! it, the pane scrolls it to the middle. A click on a node does not scroll.
//!
//! `selected` is the slug of a node in the address, so a selected node is a link. The page
//! resolves it by slug first and then by storage id, so a link written before the slugs keeps
//! working. The address, the event lines and the link column name a node by its slug. The
//! cards and the detail panes show its type and statuses (`board_graph::corners`).
//!
//! `assessment` in the address opens the details popup of that assessment: its prompt and
//! its response, read from `board_assessments` when the popup opens.
//!
//! Every action of the person is one board command (`board_api::run_board_action`). Its
//! button stays disabled until the command writer commits or refuses the command, and then
//! the page reads the board again. A refused command shows its reason above the board until
//! the next committed action or a navigation. A board that becomes unavailable clears its
//! content and its controls, and the page stops reading it (`BoardScope`).

use std::cell::RefCell;
use std::collections::HashMap;
use std::rc::Rc;
use std::time::Duration;

use common::board_types::{
    BoardAction, BoardAssessment, BoardCommandReceipt, BoardEvent, BoardFact, BoardIntent, BoardReviewGoal,
    BoardSnapshot, EXPLORE_LIMIT, MAX_GOALS, NOT_ESTABLISHED,
};
use common::board_text::{link_nodes, TextPart};
use common::chat_pages::ChatPageRef;
use common::chat_types::{ChatDocRef, card_find_phrase};
use common::search_result::{DocumentIdentifier, SearchResultDocuments, SearchResultHitCount};
use dioxus::prelude::*;

use crate::api::board_api::{board_assessment, board_drop, board_snapshot, run_board_action, BoardActionEnd};
use crate::api::chat_api::chat_get_session;
use crate::api::error_util::user_facing_message;
use crate::components::session_context::use_storage_tree;
use dioxus_free_icons::icons::md_content_icons::{MdAdd, MdRemove};
use dioxus_free_icons::icons::md_navigation_icons::MdArrowDownward;
use dioxus_free_icons::Icon;

use crate::components::admin_components::{
    ErrorBar, BTN, BTN_PRIMARY, BTN_SMALL, BTN_SMALL_DANGER, HELP_TEXT, LINK, SUBHEADING, TABLE, TD, TH,
};
use crate::components::board_graph::{
    build_graph, corners, edge_hover_dimmed, related_nodes, render_edge, render_node, settle, ArrowMarker, NodeKind, NodePosition,
};
use crate::components::chat_components::doc_ref_card::ChatDocOpen;
use crate::components::chat_components::markdown_text::{MarkdownishText, NodeLinks};
use crate::components::chat_components::{ReferenceInput, ReferenceText};
use common::links::RichText;
use crate::components::chat_components::transcript::{session_citation_sources, SessionSources};
use crate::components::chat_components::web_page::ChatWebOpen;
use crate::components::search_components::search_panel_left_view::SearchResultsState;
use crate::data_definitions::doc_viewer_state::DocViewerState;
use crate::pages::admin::llm_reports::format_utc_ms;
use crate::routes::Route;
use crate::i18n::flag_src;
use crate::pages::settings_page::language_name;
use crate::tr;

/// Seconds between two reads while the board is active or an explore runs.
const LIVE_POLL_SECONDS: u64 = 3;
/// Seconds between two reads of a board that waits for a person.
const IDLE_POLL_SECONDS: u64 = 15;

const TEXTAREA: &str = "border: 1px solid; border-color: var(--x-border-strong); border-radius: 6px; padding: 6px 8px; font-size: var(--x-text-body); color: var(--x-ink-strong); background: white; width: 100%; box-sizing: border-box; font-family: inherit;";
/// The height of a text input of two lines.
const TWO_LINES: &str = "min-height: calc(2 * var(--x-line-body) + 12px);";
const PANEL: &str = "border: 1px solid; border-color: var(--x-border); border-radius: 8px; padding: 10px 12px; margin-bottom: 12px; background: white;";
const PRE: &str = "white-space: pre-wrap; font-size: var(--x-text-detail); background-color: var(--x-surface-muted); padding: 8px; border-radius: 6px; max-height: 260px; overflow: auto;";

/// The node key of an address in Unicode NFC, the form of every stored slug, so a slug typed
/// with combining accents names its node. The browser does the normalization. A server render
/// keeps the key as it is.
fn nfc(key: &str) -> String {
    #[cfg(target_arch = "wasm32")]
    {
        String::from(web_sys::js_sys::JsString::from(key).normalize("NFC"))
    }
    #[cfg(not(target_arch = "wasm32"))]
    {
        key.to_string()
    }
}

#[component]
pub fn AiBoardPage(board_id: String, selected: String, zoom: String, assessment: String) -> Element {
    // No top padding: the header row has the height of the logo box of the left bar, so the
    // two share one middle line (`HEADER_HEIGHT`).
    rsx! {
        Title { {tr!("ai-chat-board-hoover-search-board")} }
        div {
            style: "width: 100%; height: 100%; background: #F5F6F8; box-sizing: border-box; padding: 0 23px 15px; overflow: auto; font-family: var(--x-font); font-size: var(--x-text-body); line-height: var(--x-line-body); color: var(--x-ink);",
            BoardExplorer { board_id, selected, zoom, assessment }
        }
    }
}

/// The height of the board page header row. The logo box of the left bar spans 4 to 41 px
/// from the top of the window, so a row of this height from the top of the page has its middle
/// on the middle of the logo.
const HEADER_HEIGHT: &str = "45px";

/// The zoom levels of the graph, in percent. An empty or unknown address value is 100.
pub const ZOOM_LEVELS: [u32; 4] = [50, 75, 100, 125];

pub fn parse_zoom(value: &str) -> u32 {
    value.trim().parse::<u32>().ok().filter(|z| ZOOM_LEVELS.contains(z)).unwrap_or(100)
}

/// The zoom level after `current` in the direction `step` (-1 or +1), or `None` at the end of
/// the range.
pub fn next_zoom(current: u32, step: i32) -> Option<u32> {
    let index = ZOOM_LEVELS.iter().position(|z| *z == current)? as i32 + step;
    ZOOM_LEVELS.get(usize::try_from(index).ok()?).copied()
}

/// The scroll offset that keeps the graph point at the middle of the pane after a zoom
/// change, for one axis.
pub fn zoom_scroll(old_scroll: f64, pane_size: f64, old_zoom: u32, new_zoom: u32) -> f64 {
    ((old_scroll + pane_size / 2.0) * new_zoom as f64 / old_zoom as f64 - pane_size / 2.0).max(0.0)
}

const GRAPH_PANE_ID: &str = "x-board-graph-pane";
/// Pixels that the pointer moves before a press on the graph becomes a pan.
const PAN_THRESHOLD: f64 = 4.0;

fn graph_pane() -> Option<web_sys::Element> {
    web_sys::window()?.document()?.get_element_by_id(GRAPH_PANE_ID)
}

/// Scroll the graph pane so the graph point under the press follows the pointer.
fn pan_to(start: PanStart, x: f64, y: f64) {
    if let Some(pane) = graph_pane() {
        pane.set_scroll_left(start.left - (x - start.x).round() as i32);
        pane.set_scroll_top(start.top - (y - start.y).round() as i32);
    }
}

/// A press on the graph pane: the client point and the scroll at the press.
#[derive(Clone, Copy, PartialEq)]
struct PanStart {
    x: f64,
    y: f64,
    left: i32,
    top: i32,
}

/// The status of a board in words.
#[component]
pub fn StatusText(status: String) -> Element {
    let (label, colour) = match status.as_str() {
        "active" => (tr!("ai-chat-board-active"), "var(--x-link)"),
        "paused" => (tr!("ai-chat-board-paused"), "var(--x-ink-muted)"),
        "review" => (tr!("ai-chat-board-waits-for-review"), "var(--x-danger)"),
        "completed" => (tr!("ai-chat-board-completed"), "var(--x-ok)"),
        "dropped" => (tr!("ai-chat-board-dropped"), "var(--x-ink-muted)"),
        _ => (tr!("ai-chat-board-unknown"), "var(--x-ink-muted)"),
    };
    rsx! { span { style: "color: {colour}; font-weight: 500;", "{label}" } }
}

/// The state of the board that the page shows. Every reply checks `generation` before it
/// writes, so a reply for an earlier board, or for an earlier visit of the same board, changes
/// nothing. A read error and an action error are separate, so a read of the board does not
/// hide the reason why the command writer refused an action.
#[derive(Clone, Copy, PartialEq)]
struct BoardScope {
    snapshot: Signal<Option<BoardSnapshot>>,
    /// The error of the last read of the board. A successful read clears it.
    read_error: Signal<Option<String>>,
    /// The error of the last action. The next committed action or a navigation clears it.
    action_error: Signal<Option<String>>,
    /// The board does not exist, or the person is no longer a member of its group. The page
    /// stops its reads until a navigation.
    unavailable: Signal<bool>,
    /// Incremented on each navigation to a board.
    generation: Signal<u64>,
    /// The number of the newest read that wrote its result. An older read that ends later
    /// writes nothing.
    reads: Signal<(u64, u64)>,
    /// The number of the newest action that wrote its result, in the same way.
    actions: Signal<(u64, u64)>,
}

impl BoardScope {
    fn new() -> Self {
        Self {
            snapshot: Signal::new(None),
            read_error: Signal::new(None),
            action_error: Signal::new(None),
            unavailable: Signal::new(false),
            generation: Signal::new(0),
            reads: Signal::new((0, 0)),
            actions: Signal::new((0, 0)),
        }
    }

    /// Start the scope of another board, or of another visit of the same board.
    fn navigate(mut self) {
        *self.generation.write() += 1;
        self.snapshot.set(None);
        self.read_error.set(None);
        self.action_error.set(None);
        self.unavailable.set(false);
    }

    fn generation(&self) -> u64 {
        *self.generation.peek()
    }

    /// Show an action error of the current board.
    fn show_action_error(mut self, message: String) {
        self.action_error.set(Some(message));
    }

    /// The board became unavailable: clear its content and its controls. The read error
    /// shows the usual not-found text of the page.
    fn lose_access(mut self, message: String) {
        self.unavailable.set(true);
        self.snapshot.set(None);
        self.action_error.set(None);
        self.read_error.set(Some(message));
    }
}

/// The next number of a counter pair (`BoardScope::reads`, `BoardScope::actions`).
fn next_number(mut counter: Signal<(u64, u64)>) -> u64 {
    let mut pair = counter.write();
    pair.0 += 1;
    pair.0
}

/// Whether the reply with `number` is newer than every reply that wrote. It records `number`.
fn newest(mut counter: Signal<(u64, u64)>, number: u64) -> bool {
    if number <= counter.peek().1 {
        return false;
    }
    counter.write().1 = number;
    true
}

/// Read the board into the scope, or the error. A reply for another generation or older than
/// a reply that already wrote changes nothing.
async fn reload(scope: BoardScope, board_id: String) {
    let generation = scope.generation();
    let number = next_number(scope.reads);
    let result = board_snapshot(board_id).await;
    if scope.generation() != generation || *scope.unavailable.peek() || !newest(scope.reads, number) {
        return;
    }
    let (mut snapshot, mut read_error) = (scope.snapshot, scope.read_error);
    match result {
        Ok(value) => {
            read_error.set(None);
            if snapshot.peek().as_ref() != Some(&value) {
                snapshot.set(Some(value));
            }
        }
        Err(e @ ServerFnError::ServerError { code: 404, .. }) => scope.lose_access(user_facing_message(&e)),
        Err(e) => read_error.set(Some(user_facing_message(&e))),
    }
}

/// Run one person action on the board, then read the board again. Returns the receipt of
/// the committed command. A refusal or a failure shows in the action error and returns
/// `None`. The command state is read while the page shows the same visit of the board.
async fn act(scope: BoardScope, board_id: String, action: BoardAction) -> Option<BoardCommandReceipt> {
    let generation = scope.generation();
    let number = next_number(scope.actions);
    let open = move || scope.generation() == generation && !*scope.unavailable.peek();
    let end = run_board_action(board_id.clone(), action, open).await;
    if !open() {
        return None;
    }
    let mut action_error = scope.action_error;
    let receipt = match end {
        BoardActionEnd::Committed(receipt) => {
            if newest(scope.actions, number) {
                action_error.set(None);
            }
            Some(receipt)
        }
        BoardActionEnd::Rejected(message) | BoardActionEnd::Failed(message) => {
            if newest(scope.actions, number) {
                action_error.set(Some(message));
            }
            None
        }
        BoardActionEnd::Unavailable(message) => {
            scope.lose_access(message);
            return None;
        }
        BoardActionEnd::Left => return None,
    };
    reload(scope, board_id).await;
    receipt
}

/// Whether the board can change soon: it is active, an explore runs or waits to start for a
/// person's question, a final assessment runs, or the newest event is a person action that
/// the worker has not answered yet. A dropped board waits for nothing. On a completed board
/// only a new goal and a question explore start work, so its other person events do not
/// count.
fn is_live(snapshot: &Option<BoardSnapshot>) -> bool {
    match snapshot {
        None => true,
        Some(s) if s.status == "dropped" => false,
        Some(s) => {
            let asked = |i: &BoardIntent| i.asked.is_some() || i.origin == "person_question";
            let working = s.final_running
                || s.intents.iter().any(|i| i.state == "running" || (i.state == "open" && asked(i)));
            let waiting = s.events.last().is_some_and(|e| {
                if s.status == "completed" {
                    matches!(e.event_type.as_str(), "goal_added" | "question_explored")
                } else {
                    !SYSTEM_ACTORS.contains(&e.actor.as_str())
                }
            });
            s.status == "active" || working || waiting
        }
    }
}

/// The slugs of node ids, joined for a sentence.
fn slugs(snap: &BoardSnapshot, ids: &[String]) -> String {
    ids.iter().map(|id| snap.slug_of(id)).collect::<Vec<_>>().join(", ")
}

/// Open `route` in a new browser tab.
fn open_in_new_tab(route: Route) {
    if let Some(window) = web_sys::window() {
        let _ = window.open_with_url_and_target(&route.to_string(), "_blank");
    }
}

#[component]
fn BoardExplorer(
    board_id: ReadSignal<String>,
    selected: ReadSignal<String>,
    zoom: ReadSignal<String>,
    assessment: ReadSignal<String>,
) -> Element {
    let scope = use_hook(BoardScope::new);
    let snapshot = scope.snapshot;
    let mut show_settings = use_signal(|| false);
    // Pan and zoom of the graph pane. See `GraphPane`.
    let mut press = use_signal(|| None::<PanStart>);
    let mut dragging = use_signal(|| false);
    let mut suppress_click = use_signal(|| false);
    let mut zoom_from = use_signal(|| None::<(u32, f64, f64, f64, f64)>);
    // The node id that the scroll of `D29` last handled. A node click sets it before it
    // selects the node, so a click does not scroll.
    let mut scrolled_for = use_signal(String::new);
    // The node under the pointer, or empty. A hover dims the nodes and edges outside its path.
    let mut hovered = use_signal(String::new);

    // The citation cards of a fact read the selection fields of a search page. This page
    // has no search, so the fields hold nothing and a card click goes to `ChatDocOpen`.
    let hit_count = use_signal(|| None::<Result<SearchResultHitCount, ServerFnError>>);
    let search_result = use_signal(|| None::<Result<SearchResultDocuments, ServerFnError>>);
    let current_page = use_signal(|| 0_u64);
    let search_query = use_signal(common::search_query::SearchQuery::default);
    let no_selection = use_signal(|| None::<DocumentIdentifier>);
    use_context_provider(move || SearchResultsState {
        query: search_query.into(),
        hit_count: hit_count.into(),
        search_result: search_result.into(),
        current_search_result_page: current_page.into(),
        set_current_page: Callback::new(|_| {}),
        selected_result_hash: no_selection.into(),
        set_selected_result_hash: Callback::new(|_| {}),
        set_selected_result_hash_and_page: Callback::new(|_| {}),
        retry_search: Callback::new(|_| {}),
    });

    // The read loop. It reads the id each time, so a navigation to another board shows that
    // board on the next read.
    // An unavailable board is not read again until a navigation.
    use_future(move || async move {
        let mut shown = String::new();
        loop {
            let id = board_id.peek().clone();
            if id != shown {
                scope.navigate();
                shown = id.clone();
            }
            if !*scope.unavailable.peek() {
                reload(scope, id).await;
            }
            // An idle board is read every `IDLE_POLL_SECONDS`. The wait is checked every
            // `LIVE_POLL_SECONDS`, so a person action that a control reloads at once (a goal, a
            // question) makes the board live and shortens the wait.
            let mut waited = 0;
            loop {
                n0_future::time::sleep(Duration::from_secs(LIVE_POLL_SECONDS)).await;
                waited += LIVE_POLL_SECONDS;
                if *board_id.peek() != shown {
                    break;
                }
                if *scope.unavailable.peek() {
                    continue;
                }
                if waited >= IDLE_POLL_SECONDS || is_live(&snapshot.peek()) {
                    break;
                }
            }
        }
    });

    // The settled layout. It is computed again only when a read changes the board, and the
    // layout before it pins every node that stays.
    let placed = use_hook(|| Rc::new(RefCell::new(HashMap::<String, NodePosition>::new())));
    let layout = use_memo(move || {
        let graph = snapshot.read().as_ref().map(|s| build_graph(&s.graph_input())).unwrap_or_default();
        let next = settle(&graph, &placed.borrow());
        *placed.borrow_mut() = next.clone();
        (graph, next)
    });

    // After a zoom change the graph renders at its new size first. Then the pane scrolls so
    // that the graph point that was in its middle is in its middle again.
    use_effect(move || {
        let level = parse_zoom(&zoom.read());
        let Some((old, left, top, width, height)) = *zoom_from.peek() else { return };
        zoom_from.set(None);
        if let Some(pane) = graph_pane() {
            pane.set_scroll_left(zoom_scroll(left, width, old, level).round() as i32);
            pane.set_scroll_top(zoom_scroll(top, height, old, level).round() as i32);
        }
    });

    // Scroll the selected node into the pane when it is not wholly visible. It runs after the
    // render that draws the node, and once for each selected node.
    use_effect(move || {
        let key = selected.read().clone();
        let _ = layout.read();
        let Some(id) = snapshot.peek().as_ref().and_then(|s| s.resolve_node(&nfc(&key))) else { return };
        if *scrolled_for.peek() == id {
            return;
        }
        let Some(pane) = graph_pane() else { return };
        let Ok(Some(node)) = pane.query_selector(&format!("[data-node=\"{id}\"]")) else { return };
        scrolled_for.set(id);
        let (p, n) = (pane.get_bounding_client_rect(), node.get_bounding_client_rect());
        let inside = n.left() >= p.left() && n.right() <= p.right() && n.top() >= p.top() && n.bottom() <= p.bottom();
        if !inside {
            let dx = (n.left() + n.right()) / 2.0 - (p.left() + p.right()) / 2.0;
            let dy = (n.top() + n.bottom()) / 2.0 - (p.top() + p.bottom()) / 2.0;
            pane.set_scroll_left(pane.scroll_left() + dx.round() as i32);
            pane.set_scroll_top(pane.scroll_top() + dy.round() as i32);
        }
    });

    let current = snapshot.read().clone();
    let Some(snap) = current else {
        return rsx! {
            if let Some(err) = scope.read_error.read().clone() {
                ErrorBar { message: err }
            } else {
                p { style: HELP_TEXT, {tr!("ai-chat-board-loading-the-board-u")} }
            }
        };
    };

    let selected_id = snap.resolve_node(&nfc(&selected.read())).unwrap_or_default();
    let (graph, positions) = layout.read().clone();
    let level = parse_zoom(&zoom.read());
    let scale = f64::from(level) / 100.0;
    let board_key = snap.board.board_id.clone();
    // A node id goes into the address as its slug, with the zoom kept.
    let slug_snap = snap.clone();
    let on_select = Callback::new(move |id: String| {
        let selected = if id.is_empty() { id } else { slug_snap.slug_of(&id) };
        navigator().push(Route::AiBoardPage {
            board_id: board_key.clone(),
            selected,
            zoom: zoom.peek().clone(),
            assessment: String::new(),
        });
    });
    // A click that ends a pan does not select the node under the pointer. A click on a node
    // does not scroll the pane: the node is in view.
    let on_node = Callback::new(move |id: String| {
        if *suppress_click.peek() {
            suppress_click.set(false);
            return;
        }
        scrolled_for.set(id.clone());
        on_select.call(id);
    });
    let on_hover = Callback::new(move |id: String| hovered.set(id));
    let related = related_nodes(&graph, &hovered.read());
    let popup_board = snap.board.board_id.clone();
    let set_assessment = Callback::new(move |number: Option<u32>| {
        navigator().replace(Route::AiBoardPage {
            board_id: popup_board.clone(),
            selected: selected.peek().clone(),
            zoom: zoom.peek().clone(),
            assessment: number.map(|n| n.to_string()).unwrap_or_default(),
        });
    });
    let zoom_board = snap.board.board_id.clone();
    let set_zoom = Callback::new(move |next: u32| {
        if let Some(pane) = graph_pane() {
            zoom_from.set(Some((level, f64::from(pane.scroll_left()), f64::from(pane.scroll_top()),
                                f64::from(pane.client_width()), f64::from(pane.client_height()))));
        }
        navigator().replace(Route::AiBoardPage {
            board_id: zoom_board.clone(),
            selected: selected.peek().clone(),
            zoom: if next == 100 { String::new() } else { next.to_string() },
            assessment: assessment.peek().clone(),
        });
    });
    let zoom_out = next_zoom(level, -1);
    let zoom_in = next_zoom(level, 1);

    let zoom_value = zoom.read().clone();
    let detail = if let Some(fact) = snap.facts.iter().find(|f| f.fact_id == selected_id) {
        rsx! { FactDetail { key: "{fact.fact_id}", snap: snap.clone(), fact: fact.clone(), zoom: zoom_value.clone(), scope } }
    } else if let Some(intent) = snap.intents.iter().find(|i| i.intent_id == selected_id) {
        rsx! { IntentDetail {
            intent: intent.clone(),
            from: intent.from_facts.iter().map(|id| snap.slug_of(id)).collect(),
            board_id: snap.board.board_id.clone(),
            zoom: zoom_value.clone(),
            links: node_links(&snap, &zoom_value),
        } }
    } else {
        rsx! { BoardOverview { snap: snap.clone(), zoom: zoom_value.clone(), on_details: set_assessment, scope } }
    };
    let open_assessment = assessment.read().trim().parse::<u32>().ok();

    rsx! {
        if let Some(err) = scope.action_error.read().clone() {
            ErrorBar { message: err }
        }
        if let Some(err) = scope.read_error.read().clone() {
            ErrorBar { message: err }
        }
        BoardHeader { snap: snap.clone(), on_settings: move |_| show_settings.set(true) }
        if show_settings() {
            BoardSettings { snap: snap.clone(), scope, on_close: move |_| show_settings.set(false) }
        }
        if let Some(number) = open_assessment {
            AssessmentDetails {
                key: "{number}",
                board_id: snap.board.board_id.clone(),
                reason_no: number,
                links: node_links(&snap, &zoom_value),
                on_close: move |_| set_assessment.call(None),
            }
        }
        div {
            style: "display: flex; gap: 12px; height: calc(100vh - 150px); min-height: 480px;",
            div {
                style: "flex: 1 1 62%; min-width: 0; position: relative; border: 1px solid; border-color: var(--x-border); border-radius: 8px; background: white; overflow: hidden;",
                div {
                    id: GRAPH_PANE_ID,
                    class: "x-board-graph-pane",
                    "data-dragging": "{dragging()}",
                    style: "width: 100%; height: 100%;",
                    // The press blocks its default action. Firefox otherwise starts a text
                    // selection and sends every later move to this pane, also over the
                    // overlay below, so the pane's own handlers pan as well.
                    onmousedown: move |e: Event<MouseData>| {
                        if e.trigger_button() != Some(dioxus::html::input_data::MouseButton::Primary) {
                            return;
                        }
                        e.prevent_default();
                        let point = e.client_coordinates();
                        if let Some(pane) = graph_pane() {
                            suppress_click.set(false);
                            press.set(Some(PanStart { x: point.x, y: point.y, left: pane.scroll_left(), top: pane.scroll_top() }));
                        }
                    },
                    onmousemove: move |e: Event<MouseData>| {
                        let Some(start) = *press.peek() else { return };
                        if e.held_buttons().is_empty() {
                            press.set(None);
                            dragging.set(false);
                            return;
                        }
                        let point = e.client_coordinates();
                        if *dragging.peek() {
                            pan_to(start, point.x, point.y);
                        } else if (point.x - start.x).hypot(point.y - start.y) > PAN_THRESHOLD {
                            dragging.set(true);
                            pan_to(start, point.x, point.y);
                        }
                    },
                    onmouseup: move |_| {
                        press.set(None);
                        if *dragging.peek() {
                            dragging.set(false);
                            suppress_click.set(true);
                        }
                    },
                    svg {
                        class: "x-board-graph-svg",
                        width: "{graph.width * scale}",
                        height: "{graph.height * scale}",
                        view_box: "0 0 {graph.width} {graph.height}",
                        ArrowMarker { id: "x-board-arrow" }
                        for edge in graph.edges.iter() {
                            {render_edge(edge, &positions, "x-board-arrow", edge_hover_dimmed(edge, &related))}
                        }
                        for node in graph.nodes.iter() {
                            {render_node(node, &positions, &selected_id, on_node,
                                !related.is_empty() && !related.contains(&node.id), on_hover)}
                        }
                    }
                }
                if !selected_id.is_empty() {
                    button { class: "x-board-overview-open", onclick: move |_| on_select.call(String::new()), {tr!("ai-chat-board-show-the-board-overview")} }
                }
                div { class: "x-board-zoom",
                    button {
                        "aria-label": "Zoom out", title: tr!("ai-chat-board-zoom-out"),
                        disabled: zoom_out.is_none(),
                        onclick: move |_| if let Some(next) = zoom_out { set_zoom.call(next) },
                        Icon { icon: MdRemove, style: "width: 15px; height: 15px;" }
                    }
                    span { class: "x-board-zoom-level", "{level}%" }
                    button {
                        "aria-label": "Zoom in", title: tr!("ai-chat-board-zoom-in"),
                        disabled: zoom_in.is_none(),
                        onclick: move |_| if let Some(next) = zoom_in { set_zoom.call(next) },
                        Icon { icon: MdAdd, style: "width: 15px; height: 15px;" }
                    }
                }
            }
            div {
                style: "flex: 1 1 38%; min-width: 340px; overflow: auto;",
                {detail}
            }
        }
        // While a pan runs, this layer takes the mouse, so a release outside the pane ends it.
        // It shows only after the threshold: a press and release without a move stays a click
        // on the node under the pointer.
        if dragging() {
            div {
                style: "position: fixed; inset: 0; z-index: 3000; cursor: grabbing; user-select: none;",
                onmousemove: move |e: Event<MouseData>| {
                    let Some(start) = *press.peek() else { return };
                    let point = e.client_coordinates();
                    pan_to(start, point.x, point.y);
                },
                onmouseup: move |_| {
                    press.set(None);
                    dragging.set(false);
                    suppress_click.set(true);
                },
                onmouseleave: move |_| {
                    press.set(None);
                    dragging.set(false);
                },
            }
        }
    }
}

/// A section heading of the board pages.
const SECTION: &str = "margin: 0 0 8px; font-size: var(--x-text-section); line-height: var(--x-line-section); font-weight: 600; color: var(--x-ink-strong);";

#[component]
fn BoardHeader(snap: BoardSnapshot, on_settings: EventHandler<()>) -> Element {
    rsx! {
        div { class: "x-board-header", style: "height: {HEADER_HEIGHT}; margin-bottom: 4px;",
            Link { to: Route::AiChatPage {}, style: "color: var(--x-link); text-decoration: none;", {tr!("ai-chat-board-u-ai-chat")} }
            h1 { "{snap.board.title}" }
            StatusText { status: snap.status.clone() }
            span { style: "flex: 1;" }
            button { class: "x-board-settings-open", style: BTN, onclick: move |_| on_settings.call(()), {tr!("ai-chat-board-settings")} }
        }
    }
}

/// The settings popup: internet tools, the group, the creator, the collections (fixed at
/// creation), pause and drop.
#[component]
fn BoardSettings(
    snap: BoardSnapshot,
    scope: BoardScope,
    on_close: EventHandler<()>,
) -> Element {
    let internet_tools_enabled = crate::api::chat_api::use_internet_tools_enabled();
    let mut confirm_drop = use_signal(|| false);
    let mut busy = use_signal(|| false);
    let board_id = snap.board.board_id.clone();
    let finished = snap.status == "completed" || snap.status == "dropped";
    // A board without collections has the web as its only source.
    let web_only = snap.board.collections.is_empty();
    let collections = collections_text(&snap.board.collections);
    let language = snap.board.language.clone();
    let pause_label = match snap.status.as_str() {
        "active" => Some((tr!("ai-chat-board-pause-the-board"), true)),
        "paused" => Some((tr!("ai-chat-board-resume-the-board"), false)),
        _ => None,
    };
    rsx! {
        div {
            style: "position: fixed; inset: 0; background-color: rgba(0,0,0,0.3); z-index: 50; display: flex; align-items: center; justify-content: center;",
            onclick: move |_| on_close.call(()),
            div {
                class: "x-board-settings",
                style: "background: white; border-radius: 10px; padding: 18px 20px; width: 460px; max-width: 92%; box-shadow: 0 8px 30px rgba(0,0,0,0.2);",
                onclick: move |e| e.stop_propagation(),
                div { style: "font-size: var(--x-text-section); font-weight: 600; margin-bottom: 10px;", {tr!("ai-chat-board-board-settings")} }
                if internet_tools_enabled {
                    label { style: "display: flex; gap: 8px; align-items: center; font-size: var(--x-text-body);",
                        // A disabled input shows no tooltip in some browsers, so the label holds it too.
                        title: if web_only { tr!("ai-chat-board-a-board-without-collections-needs") } else { "" },
                        input {
                            class: "x-board-internet-tools",
                            r#type: "checkbox",
                            checked: snap.board.internet_tools,
                            disabled: finished || busy() || web_only,
                            title: if web_only { tr!("ai-chat-board-a-board-without-collections-needs") } else { "" },
                            onchange: {
                                let id = board_id.clone();
                                move |e: FormEvent| {
                                    let id = id.clone();
                                    let on = e.checked();
                                    busy.set(true);
                                    spawn(async move {
                                        act(scope, id, BoardAction::SetInternetTools { on }).await;
                                        busy.set(false);
                                    });
                                }
                            },
                        }
                        {tr!("ai-chat-board-internet-tools")}
                    }
                    p { style: HELP_TEXT, {tr!("ai-chat-board-the-next-explores-of-the")} }
                }
                div { style: SUBHEADING, {tr!("group-picker-group")} }
                p { class: "x-board-group", style: "margin: 4px 0;", "{snap.board.owner_group}" }
                div { style: SUBHEADING, {tr!("item-creator")} }
                p { class: "x-board-creator", style: "margin: 4px 0;", "{snap.board.owner}" }
                div { style: SUBHEADING, {tr!("ai-chat-board-collections")} }
                p { style: "margin: 4px 0;", "{collections}" }
                p { style: HELP_TEXT, {tr!("ai-chat-board-the-collections-are-fixed-when")} }
                div { style: SUBHEADING, {tr!("ai-chat-board-language")} }
                if language.is_empty() {
                    p { class: "x-board-language", style: "margin: 4px 0;", {tr!("ai-chat-board-the-agent-language-of-the-owner")} }
                } else {
                    p { class: "x-board-language", "data-board-language": "{language}",
                        style: "margin: 4px 0; display: flex; gap: 6px; align-items: center;",
                        img { src: flag_src(&language), alt: "", width: "18", height: "18", style: "border-radius: 50%;" }
                        "{language_name(&language)}"
                    }
                }
                p { style: HELP_TEXT, {tr!("ai-chat-board-the-language-is-fixed-when")} }
                div { style: "display: flex; gap: 8px; align-items: center; flex-wrap: wrap; margin-top: 14px;",
                    if let Some((label, paused)) = pause_label {
                        button {
                            style: BTN,
                            disabled: busy(),
                            onclick: {
                                let id = board_id.clone();
                                move |_| {
                                    let id = id.clone();
                                    busy.set(true);
                                    spawn(async move {
                                        act(scope, id, BoardAction::SetPaused { paused }).await;
                                        busy.set(false);
                                    });
                                }
                            },
                            "{label}"
                        }
                    }
                    if confirm_drop() {
                        button {
                            style: BTN_SMALL_DANGER,
                            onclick: {
                                let id = board_id.clone();
                                move |_| {
                                    let id = id.clone();
                                    spawn(async move {
                                        match board_drop(id).await {
                                            Ok(()) => { navigator().push(Route::AiChatPage {}); }
                                            Err(e) => scope.show_action_error(user_facing_message(&e)),
                                        }
                                    });
                                }
                            },
                            {tr!("ai-chat-board-confirm-drop")}
                        }
                    } else if snap.status != "dropped" && snap.board.can_delete {
                        button { style: BTN_SMALL_DANGER, onclick: move |_| confirm_drop.set(true), {tr!("ai-chat-board-drop-the-board")} }
                    }
                    span { style: "flex: 1;" }
                    button { style: BTN_PRIMARY, onclick: move |_| on_close.call(()), {tr!("ai-chat-board-close")} }
                }
            }
        }
    }
}

/// The collections of a board as one line, or "None" for a board without collections.
fn collections_text(collections: &[String]) -> String {
    if collections.is_empty() {
        tr!("ai-chat-board-none")
    } else {
        collections.join(", ")
    }
}

/// The button text of a reopening that adds `grant` explores.
fn reopen_label(grant: u32) -> String {
    if grant == 0 {
        tr!("ai-chat-board-reopen-with-the-remaining-budget")
    } else {
        tr!("ai-chat-board-reopen-with-more", grant: grant)
    }
}

#[component]
fn BoardOverview(
    snap: BoardSnapshot,
    zoom: String,
    on_details: Callback<Option<u32>>,
    scope: BoardScope,
) -> Element {
    let mut hint = use_signal(RichText::default);
    let mut correction = use_signal(RichText::default);
    let mut goal = use_signal(RichText::default);
    let mut busy = use_signal(|| false);
    let mut show_all_events = use_signal(|| false);
    let board_id = snap.board.board_id.clone();
    let goals: Vec<BoardFact> = snap.goals().into_iter().cloned().collect();
    let dropped = snap.status == "dropped";
    let links = node_links(&snap, &zoom);
    let review_id = snap.review_id.clone();
    // A decision names the snapshot that this render shows, so an acceptance covers only the
    // unreviewed findings that the person saw.
    let (seen_seq, seen_unreviewed) = (snap.snapshot_seq, snap.unreviewed.clone());
    // Run one action from this pane. Every button of the pane is disabled while it runs.
    let run = {
        let board_id = board_id.clone();
        move |action: BoardAction, mut clear: Option<Signal<RichText>>| {
            let board_id = board_id.clone();
            busy.set(true);
            spawn(async move {
                if act(scope, board_id, action).await.is_some() {
                    if let Some(field) = clear.as_mut() {
                        field.set(RichText::default());
                    }
                }
                busy.set(false);
            });
        }
    };
    let reopen = snap.reopen_grant.map(|grant| {
        let mut run = run.clone();
        let expected_id = review_id.clone();
        rsx! {
            button {
                class: "x-board-reopen",
                style: BTN_PRIMARY,
                disabled: busy(),
                onclick: move |_| run(BoardAction::Reopen { expected_id: expected_id.clone() }, None),
                "{reopen_label(grant)}"
            }
        }
    });
    let budget_review = snap.review_reason == "budget";
    let stall_review = matches!(snap.review_reason.as_str(),
        "stalled_no_direction" | "stalled_invalid" | "model_unavailable");
    let mut finish = run.clone();
    let mut continue_with = run.clone();
    let finish_id = review_id.clone();
    let correction_id = review_id.clone();
    let finish_seen = seen_unreviewed.clone();
    let events_shown = if show_all_events() { snap.events.len() } else { EVENT_ROWS.min(snap.events.len()) };
    rsx! {
        if snap.limit_reached && !dropped {
            div { class: "x-board-limit", style: "{PANEL} border-color: var(--x-danger);",
                div { style: SECTION, {tr!("ai-chat-board-the-board-used-its-explore")} }
                p { {tr!("ai-chat-board-the-board-used-explores-the", explore_limit: EXPLORE_LIMIT)} }
                Link { to: Route::AiBoardCreatePage {}, style: LINK, {tr!("ai-chat-board-create-a-new-board-to")} }
            }
        }
        div { style: PANEL,
            div { style: SECTION, if goals.len() == 1 { {tr!("ai-chat-board-goal")} } else { {tr!("ai-chat-board-goals")} } }
            for goal in goals.iter() {
                div { key: "{goal.fact_id}", style: "margin: 4px 0;",
                    span { style: "font-family: monospace; color: var(--x-ink-muted); margin-right: 6px;", "{goal.slug}" }
                    NodeText { text: goal.text.clone(), links: links.clone() }
                    {
                        let answer = goal_answer(&snap, &goal.fact_id);
                        let from: Vec<String> = answer.as_ref().map(|(a, _)| a.from.iter().map(|f| snap.slug_of(f)).collect()).unwrap_or_default();
                        rsx! {
                            GoalAnswer {
                                key: "{goal.fact_id}-{answer_key(&answer)}",
                                board_id: board_id.clone(),
                                goal_slug: goal.slug.clone(),
                                answer,
                                from,
                                zoom: zoom.clone(),
                                dropped,
                                not_answered: snap.not_answered.contains(&goal.fact_id),
                                seen_seq,
                                seen_unreviewed: seen_unreviewed.clone(),
                                links: links.clone(),
                                scope,
                            }
                        }
                    }
                }
            }
            if !dropped && !snap.limit_reached && goals.len() < MAX_GOALS {
                div { class: "x-board-goal-form", style: "margin-top: 10px;",
                    div { style: SUBHEADING, {tr!("ai-chat-board-add-new-goal")} }
                    div { class: "x-board-inline-form", style: "display: flex; gap: 8px; align-items: flex-end; flex-wrap: wrap;",
                        ReferenceInput {
                            class: "x-board-goal".to_string(),
                            style: "{TEXTAREA} {TWO_LINES} flex: 1 1 220px; min-width: 0;",
                            placeholder: tr!("ai-chat-board-a-new-goal"),
                            label: tr!("ai-chat-board-a-new-goal"),
                            value: goal(),
                            on_change: move |value| goal.set(value),
                        }
                        button {
                            style: BTN,
                            disabled: busy() || goal.read().is_blank(),
                            onclick: {
                                let mut run = run.clone();
                                move |_| run(BoardAction::AddGoal { text: goal.read().trimmed() }, Some(goal))
                            },
                            {tr!("ai-chat-board-add-goal")}
                        }
                    }
                }
            } else if !dropped && goals.len() >= MAX_GOALS {
                p { class: "x-board-goal-limit", style: HELP_TEXT, {tr!("ai-chat-board-a-board-has-at-most", max_goals: MAX_GOALS.to_string())} }
            }
            if !snap.board.context.is_empty() {
                div { style: SUBHEADING, {tr!("ai-chat-board-background-context")} }
                p { style: "margin: 4px 0;", NodeText { text: snap.board.context.clone(), links: links.clone() } }
            }
        }
        if snap.status == "review" {
            div { class: "x-board-correction", style: PANEL,
                div { style: SECTION, {tr!("ai-chat-board-continue-with-a-correction")} }
                ReferenceInput {
                    class: "x-board-review-correction".to_string(),
                    style: "{TEXTAREA} {TWO_LINES} margin-top: 8px;",
                    placeholder: tr!("ai-chat-board-correction-what-is-wrong-or"),
                    label: tr!("ai-chat-board-correction-what-is-wrong-or"),
                    value: correction(),
                    on_change: move |value| correction.set(value),
                }
                button {
                    style: "{BTN} margin-top: 6px;",
                    disabled: busy() || correction.read().is_blank(),
                    onclick: move |_| continue_with(BoardAction::Review {
                        review_id: correction_id.clone(), accept: false, correction: correction.read().trimmed(),
                        seen_seq: Some(seen_seq), seen_unreviewed: Vec::new(),
                    }, Some(correction)),
                    {tr!("ai-chat-board-continue-with-a-correction")}
                }
            }
        }
        if snap.status == "review" {
            div { class: "x-board-review", style: "{PANEL} border-color: var(--x-danger);",
                div { style: SECTION, {tr!("ai-chat-board-the-board-waits-for-your")} }
                if budget_review {
                    p { {tr!("ai-chat-board-the-board-used-its-budget", snap_max_explores: snap.max_explores.to_string())} }
                } else if snap.review_reason == "stalled" {
                    p { {tr!("ai-chat-board-the-assessments-gave-no-usable")} }
                } else if stall_review {
                    p { "{snap.review_statement}" }
                }
                if !snap.answers_proposed.is_empty() {
                    p { style: HELP_TEXT, {tr!("ai-chat-board-accept-or-reject-the-proposed")} }
                } else if snap.review_statement.is_empty() || stall_review {
                    p { style: HELP_TEXT, {tr!("ai-chat-board-no-proposed-answer-waits-for")} }
                } else {
                    p { "{snap.review_statement}" }
                }
                if budget_review {
                    if let Some(button) = reopen.clone() {
                        p { style: HELP_TEXT, {tr!("ai-chat-board-reopen-the-board-to-continue")} }
                        {button}
                    }
                }
                p { style: HELP_TEXT, {tr!("ai-chat-board-close-the-board-to-accept")} }
                div { style: "display: flex; gap: 8px; align-items: center; flex-wrap: wrap;",
                    button {
                        style: if budget_review && reopen.is_some() { BTN } else { BTN_PRIMARY },
                        disabled: busy(),
                        onclick: move |_| finish(BoardAction::Review {
                            review_id: finish_id.clone(), accept: true, correction: RichText::default(),
                            seen_seq: Some(seen_seq), seen_unreviewed: finish_seen.clone(),
                        }, None),
                        {tr!("ai-chat-board-close-the-board")}
                    }
                }
                if !budget_review {
                    if let Some(button) = reopen.clone() {
                        p { style: "{HELP_TEXT} margin-top: 8px;", {tr!("ai-chat-board-or-reopen-the-board-to")} }
                        {button}
                    }
                }
            }
        }
        if snap.status == "completed" {
            if let Some(button) = reopen.clone() {
                div { class: "x-board-completed", style: PANEL,
                    div { style: SECTION, {tr!("ai-chat-board-the-board-is-complete")} }
                    p { style: HELP_TEXT, {tr!("ai-chat-board-a-goal-has-no-accepted")} }
                    {button}
                }
            }
        }
        if (snap.status == "active" || snap.status == "paused") && !snap.limit_reached {
            div { style: PANEL,
                div { style: SECTION, {tr!("ai-chat-board-add-a-hint")} }
                p { style: HELP_TEXT, {tr!("ai-chat-board-the-next-assessment-reads-every")} }
                ReferenceInput {
                    class: "x-board-hint".to_string(),
                    style: "{TEXTAREA} {TWO_LINES}",
                    label: tr!("ai-chat-board-add-a-hint"),
                    value: hint(),
                    on_change: move |value| hint.set(value),
                }
                button {
                    style: "{BTN} margin-top: 6px;",
                    disabled: busy() || hint.read().is_blank(),
                    onclick: {
                        let mut run = run.clone();
                        move |_| run(BoardAction::AddHint { text: hint.read().trimmed() }, Some(hint))
                    },
                    {tr!("ai-chat-board-add-hint")}
                }
            }
        }
        div { class: "x-board-timeline", style: PANEL,
            div { style: SECTION, {tr!("ai-chat-board-events")} }
            table { class: "x-board-events", style: TABLE,
                thead {
                    tr {
                        th { style: TH, title: tr!("ai-chat-board-newest-first"),
                            span { style: "display: inline-flex; align-items: center; gap: 4px;",
                                {tr!("ai-chat-board-date")}
                                Icon { icon: MdArrowDownward, style: "width: 15px; height: 15px; color: var(--x-ink-muted);" }
                            }
                        }
                        th { style: TH, {tr!("ai-chat-board-actor")} }
                        th { style: TH, {tr!("ai-chat-board-event")} }
                        th { style: TH, "aria-label": "Links" }
                    }
                }
                tbody {
                    for event in snap.events.iter().rev().take(events_shown) {
                        tr { key: "{event.event_id}",
                            td { style: "{TD} white-space: nowrap;", "{format_utc_ms(event.created_ms)}" }
                            td { style: "{TD} {actor_style(&event.actor)}", class: "x-board-event-actor", "{actor_label(&event.actor)}" }
                            td { style: TD,
                                NodeText { text: crate::i18n::tr_shared(&event.summary), links: links.clone() }
                                if !event.quote.is_empty() {
                                    ": "
                                    em { class: "x-board-event-quote", NodeText { text: event.quote.clone(), links: links.clone() } }
                                }
                            }
                            td { style: "{TD} width: 1%;", class: "x-board-event-link",
                                match event_link(&snap, event) {
                                    EventLink::Assessment(number) => rsx! {
                                        button { style: "{BTN_SMALL} white-space: nowrap;", onclick: move |_| on_details.call(Some(number)), {tr!("ai-chat-board-show-details")} }
                                    },
                                    EventLink::Chat(session_id) => {
                                        let href = Route::ai_chat_session(session_id, None, None).to_string();
                                        rsx! {
                                        a {
                                            href: "{href}",
                                            target: "_blank", rel: "noopener", style: LINK,
                                            {tr!("ai-chat-board-open")}
                                        }
                                        }
                                    }
                                    EventLink::Node(id) => rsx! {
                                        Link {
                                            to: Route::AiBoardPage {
                                                board_id: snap.board.board_id.clone(),
                                                selected: snap.slug_of(&id),
                                                zoom: zoom.clone(),
                                                assessment: String::new(),
                                            },
                                            style: "{LINK} font-family: monospace; font-size: var(--x-text-detail); overflow-wrap: anywhere;",
                                            "{snap.slug_of(&id)}"
                                        }
                                    },
                                    EventLink::None => rsx! {},
                                }
                            }
                        }
                    }
                }
            }
            if snap.events.len() > EVENT_ROWS {
                if show_all_events() {
                    button { class: "x-board-events-all", style: "{BTN_SMALL} margin-top: 6px;", onclick: move |_| show_all_events.set(false),
                        {tr!("ai-chat-board-show-the-newest-events", event_rows: EVENT_ROWS)}
                    }
                } else {
                    button { class: "x-board-events-all", style: "{BTN_SMALL} margin-top: 6px;", onclick: move |_| show_all_events.set(true),
                        {tr!("ai-chat-board-show-all-events", snap_events_len: snap.events.len())}
                    }
                }
            }
        }
        BoardStatistics { snap: snap.clone() }
    }
}

/// The newest events that the event table shows before the person asks for all.
const EVENT_ROWS: usize = 200;

/// The actors that are the system: their name shows in italic, and a person's in bold.
const SYSTEM_ACTORS: [&str; 5] = ["dispatcher", "reason", "explore", "worker", "repair"];

/// The name of an actor on the page. The stored actor `reason` is the assessment step.
fn actor_label(actor: &str) -> &str {
    if actor == "reason" { "assessment" } else { actor }
}

/// What the last column of an event row links to.
#[derive(Debug, Clone, PartialEq)]
enum EventLink {
    /// The details popup of an assessment.
    Assessment(u32),
    /// The explore chat of the intent or the fact that the event names.
    Chat(String),
    /// The node that the event names, by its storage id.
    Node(String),
    None,
}

fn event_link(snap: &BoardSnapshot, event: &BoardEvent) -> EventLink {
    match event.event_type.as_str() {
        "reason_result" => return event.subject.trim().parse().map(EventLink::Assessment).unwrap_or(EventLink::None),
        _ => {}
    }
    if event.subject.is_empty() {
        return EventLink::None;
    }
    let chat = snap
        .intents
        .iter()
        .find(|i| i.intent_id == event.subject)
        .map(|i| i.session_id.clone())
        .or_else(|| snap.facts.iter().find(|f| f.fact_id == event.subject).map(|f| f.session_id.clone()))
        .filter(|session| !session.is_empty());
    match chat {
        Some(session_id) => EventLink::Chat(session_id),
        None if snap.resolve_node(&event.subject).is_some() => EventLink::Node(event.subject.clone()),
        None => EventLink::None,
    }
}

fn actor_style(actor: &str) -> &'static str {
    if SYSTEM_ACTORS.contains(&actor) {
        "font-style: italic; font-weight: 400; color: var(--x-ink-muted);"
    } else {
        "font-weight: 600; color: var(--x-ink-strong);"
    }
}

/// The counts of a board, with `noun` after each nonzero entry, joined. The first entries
/// always show.
fn count_line(entries: &[(usize, &str, bool)]) -> String {
    entries.iter().filter(|(n, _, always)| *always || *n > 0)
        .map(|(n, label, _)| format!("{n} {label}")).collect::<Vec<_>>().join(", ")
}

/// The numbers and settings of a board, under the events.
#[component]
pub(crate) fn BoardStatistics(snap: BoardSnapshot) -> Element {
    let internet_tools_enabled = crate::api::chat_api::use_internet_tools_enabled();
    let intents = |state: &str| snap.intents.iter().filter(|i| i.state == state).count();
    let facts = |kind: &str| snap.facts.iter().filter(|f| f.kind == kind && !f.rejected).count();
    // A replaced finding is not counted as rejected: the finding that replaced it counts.
    let rejected = snap.facts.iter().filter(|f| f.rejected && f.replaced_by.is_empty()).count();
    let intent_line = count_line(&[
        (intents("concluded"), "concluded", true), (intents("running"), "running", true),
        (intents("open"), "open", true), (intents("question"), "with a question", false),
        (intents("failed"), "failed", false), (intents("cancelled"), "cancelled", false),
    ]);
    let fact_line = count_line(&[
        (facts("sourced"), "sourced", true), (facts("inferred"), "inferred", true),
        (facts("not_found"), "not found", true), (facts("correction"), "corrections", true),
        (rejected, "rejected", false),
    ]);
    let internet = if snap.board.internet_tools { tr!("board-status-on") } else { tr!("board-status-off") };
    let collections = collections_text(&snap.board.collections);
    rsx! {
        div { class: "x-board-statistics", style: PANEL,
            div { style: SECTION, {tr!("ai-chat-board-statistics")} }
            dl { class: "x-board-stats",
                dt { {tr!("ai-chat-board-explores")} } dd { {tr!("ai-chat-board-of", snap_explores_used: snap.explores_used.to_string(), snap_max_explores: snap.max_explores.to_string())} }
                dt { {tr!("ai-chat-board-model-steps-per-explore")} } dd { "{snap.explore_steps}" }
                dt { {tr!("ai-chat-board-assessments")} } dd { "{snap.reasons_done}" }
                dt { {tr!("ai-chat-board-intents")} } dd { "{intent_line}" }
                dt { {tr!("ai-chat-board-findings")} } dd { "{fact_line}" }
                dt { {tr!("ai-chat-board-collections")} } dd { "{collections}" }
                if internet_tools_enabled {
                    dt { {tr!("ai-chat-board-internet-tools")} } dd { "{internet}" }
                }
                dt { {tr!("ai-chat-board-created")} } dd { "{format_utc_ms(snap.board.created_ms)}" }
            }
        }
    }
}

/// The stored citation cards of a fact. The pane shows them while the explore session loads,
/// and when it cannot load.
fn fact_sources(fact: &BoardFact) -> Vec<ChatDocRef> {
    fact.citations
        .iter()
        .map(|c| ChatDocRef {
            collection_dataset: c.collection_dataset.clone(),
            file_hash: c.file_hash.clone(),
            collectionname: c.collectionname.clone(),
            path: c.path.clone(),
            page_id: (c.page_id > 0).then_some(c.page_id),
            score: None,
            snippet: String::new(),
            also_in: Vec::new(),
            handle: format!("[{}]", c.label),
            quote: c.quote.clone(),
            why: String::new(),
            quote_verified: c.quote_verified,
            quote_reason: String::new(),
            // The words of the quote as one phrase. The raw quote would find each of its
            // words anywhere in the document.
            find_query: card_find_phrase(&format!("\"{}\"", c.quote.replace('"', " "))),
            term: String::new(),
            search_snippet: String::new(),
            search_route: String::new(),
        })
        .collect()
}

/// The first 16 characters of a file hash. A stored citation can hold the whole hash or
/// its start.
fn hash_key(hash: &str) -> String {
    hash.chars().take(16).collect()
}

/// The stored citations of a fact with the metadata of their explore-chat cards: the
/// reason line, the search snippet, the search term and its route. A stored citation takes
/// these from the session citation of the same handle, dataset and file only. When several
/// session citations match, the one with the same quote decides, else they must agree. A
/// conflicting handle, a missing match or a disagreement keeps the stored citation as it is.
/// The quote, its verification and the document target always stay the stored ones.
///
/// A web citation becomes the session's web page card of the same handle and address, and
/// stays a document stub when the session has none.
pub fn enrich_fact_sources(stored: &[ChatDocRef], session: &SessionSources) -> (Vec<ChatDocRef>, Vec<ChatPageRef>) {
    let mut documents = Vec::new();
    let mut pages: Vec<ChatPageRef> = Vec::new();
    for citation in stored {
        let page = session.pages.iter().find(|page| {
            page.handle == citation.handle && (citation.path.is_empty() || page.url == citation.path || page.final_url == citation.path)
        });
        if let Some(page) = page.filter(|_| citation.handle.starts_with("[W")) {
            if !pages.contains(page) {
                pages.push(page.clone());
            }
            continue;
        }
        let mut doc = citation.clone();
        if !session.conflicting.contains(&citation.handle) {
            let matching: Vec<&ChatDocRef> = session.documents.iter().filter(|source| {
                source.handle == citation.handle
                    && source.collection_dataset == citation.collection_dataset
                    && hash_key(&source.file_hash) == hash_key(&citation.file_hash)
                    && (citation.page_id.is_none() || source.page_id.is_none() || source.page_id == citation.page_id)
            }).collect();
            let same_quote: Vec<&&ChatDocRef> = matching.iter().filter(|source| source.quote == citation.quote).collect();
            let chosen = match same_quote.as_slice() {
                [one] => Some(**one),
                _ => matching.first().copied().filter(|first| matching.iter().all(|other| {
                    (&other.why, &other.search_snippet, &other.term, &other.search_route)
                        == (&first.why, &first.search_snippet, &first.term, &first.search_route)
                })),
            };
            if let Some(source) = chosen {
                doc.why = source.why.clone();
                doc.search_snippet = source.search_snippet.clone();
                doc.term = source.term.clone();
                doc.search_route = source.search_route.clone();
            }
        }
        documents.push(doc);
    }
    (documents, pages)
}

/// The title of a fact in its detail pane.
fn fact_title(fact: &BoardFact) -> String {
    match fact.kind.as_str() {
        "origin" => tr!("ai-chat-board-background-context"),
        "goal" => {
            let number = fact.slug.strip_prefix("goal-").and_then(|n| n.parse::<u32>().ok()).unwrap_or(1);
            tr!("ai-chat-board-goal-number", number: number)
        }
        _ if fact.title.is_empty() => tr!("ai-chat-board-finding"),
        _ => fact.title.clone(),
    }
}

/// The placeholder of the reject box and the label of its button, for a correction or a fact.
fn reject_words(kind: &str) -> (String, String) {
    if kind == "correction" {
        (tr!("ai-chat-board-why-the-correction-is-wrong"), tr!("ai-chat-board-reject-correction"))
    } else {
        (tr!("ai-chat-board-why-the-finding-is-wrong"), tr!("ai-chat-board-reject-finding"))
    }
}

#[component]
fn FactDetail(
    snap: BoardSnapshot,
    fact: BoardFact,
    zoom: String,
    scope: BoardScope,
) -> Element {
    let mut reason = use_signal(RichText::default);
    let mut own_question = use_signal(RichText::default);
    let mut busy = use_signal(|| false);
    let board_id = snap.board.board_id.clone();
    let dropped = snap.status == "dropped";
    let links = node_links(&snap, &zoom);
    let run = {
        let board_id = board_id.clone();
        move |action: BoardAction, mut clear: Option<Signal<RichText>>| {
            let board_id = board_id.clone();
            busy.set(true);
            spawn(async move {
                if act(scope, board_id, action).await.is_some() {
                    if let Some(field) = clear.as_mut() {
                        field.set(RichText::default());
                    }
                }
                busy.set(false);
            });
        }
    };
    // An explore fact and the background take the person's own question. A rejected fact, a
    // dropped board and a board at its explore limit take no new question.
    let can_ask = !fact.rejected && !dropped && !snap.limit_reached
        && matches!(fact.kind.as_str(), "sourced" | "inferred" | "not_found" | "origin");
    let own: Vec<(String, String)> = snap
        .own_questions_of(&fact.fact_id)
        .into_iter()
        .map(|i| (i.objective.clone(), snap.slug_of(&i.intent_id)))
        .collect();
    let link = |selected: String| Route::AiBoardPage {
        board_id: board_id.clone(),
        selected,
        zoom: zoom.clone(),
        assessment: String::new(),
    };
    // The open questions of the fact, each with the slug of the intent that follows it.
    let questions: Vec<(u32, String, Option<String>)> = fact
        .open_questions
        .iter()
        .enumerate()
        .map(|(i, text)| {
            let follower = snap.follower_of(&fact.fact_id, i as u32).map(|f| snap.slug_of(&f.intent_id));
            (i as u32, text.clone(), follower)
        })
        .collect();
    let answer = goal_answer(&snap, &fact.fact_id);
    let can_reject = !fact.rejected && fact.kind != "origin" && fact.kind != "goal";
    let (placeholder, reject_label) = reject_words(&fact.kind);
    // A citation card opens the explore chat of this fact in a new tab, with its document or
    // its web page selected. The component is keyed by the fact, so the providers name this
    // fact.
    let web_session = fact.session_id.clone();
    use_context_provider(move || ChatWebOpen {
        open: Callback::new(move |(artifact_id, find): (String, String)| {
            if !web_session.is_empty() {
                let mut state = DocViewerState::from_find_query(find);
                state.web_artifact_id = Some(artifact_id);
                open_in_new_tab(Route::ai_chat_session(web_session.clone(), None, Some(state)));
            }
        }),
    });
    let session_id = fact.session_id.clone();
    use_context_provider(move || ChatDocOpen {
        open: Callback::new(move |(id, find_query): (DocumentIdentifier, String)| {
            if !session_id.is_empty() {
                open_in_new_tab(Route::ai_chat_session(
                    session_id.clone(),
                    Some(id),
                    Some(DocViewerState::from_find_query(find_query)),
                ));
            }
        }),
    });
    // The explore session gives the cards the metadata of the chat. The component is keyed
    // by the fact, and the result names the session it was read for, so a response for an
    // earlier selection never applies here.
    let storage_tree = use_storage_tree();
    let read_session = fact.session_id.clone();
    let session = use_resource(move || {
        let session_id = read_session.clone();
        let tree = storage_tree.read().as_ref().and_then(|value| value.as_ref().ok()).cloned().unwrap_or_default();
        async move {
            if session_id.is_empty() {
                return None;
            }
            let detail = chat_get_session(session_id.clone()).await.ok()?;
            Some((session_id, session_citation_sources(&detail.messages, &tree, &detail.run_cited_refs)))
        }
    });
    let stored = fact_sources(&fact);
    let (sources, pages) = match &*session.read() {
        Some(Some((session_id, read))) if *session_id == fact.session_id => enrich_fact_sources(&stored, read),
        _ => (stored, Vec::new()),
    };
    // The chats and boards that the explore cited (`[Cn]`, `[Bn]`).
    let items = match &*session.read() {
        Some(Some((session_id, read))) if *session_id == fact.session_id => read.items.clone(),
        _ => Vec::new(),
    };
    let handles: Vec<String> = sources.iter().map(|s| s.handle.clone())
        .chain(pages.iter().map(|p| p.handle.clone()))
        .chain(items.iter().map(|i| i.handle.clone())).collect();
    let rejected_by = if fact.rejected_by.is_empty() { "A person".to_string() } else { fact.rejected_by.clone() };
    rsx! {
        div { class: "x-board-fact-detail", style: PANEL,
            DetailHeader {
                title: fact_title(&fact),
                kind: NodeKind::Fact(fact.kind.clone()),
                slug: fact.slug.clone(),
                rejected: fact.rejected,
                chat: fact.session_id.clone(),
                answer: if snap.unreviewed.contains(&fact.fact_id) {
                    "unreviewed".to_string() // i18n: data, a protocol value
                } else {
                    answer_word(&answer, snap.not_answered.contains(&fact.fact_id))
                },
            }
            if fact.rejected {
                div { class: "x-board-fact-rejection", style: "border-left: 3px solid; border-left-color: var(--x-danger); padding: 4px 10px; margin: 6px 0;",
                    div { style: "color: var(--x-danger); font-weight: 500;",
                        if !fact.replaced_by.is_empty() {
                            NodeText {
                                text: tr!("ai-chat-board-this-finding-was-replaced-by", new: snap.slug_of(&fact.replaced_by), date: format_utc_ms(fact.rejected_ms)),
                                links: links.clone(),
                            }
                        } else if fact.rejected_ms > 0 {
                            {tr!("ai-chat-board-rejected-this-finding-on-the", rejected_by: rejected_by.to_string(), format_utc_ms_fact_rejected_ms: (format_utc_ms(fact.rejected_ms)).to_string())}
                        } else {
                            {tr!("ai-chat-board-rejected-this-finding-the-board", rejected_by: rejected_by.to_string())}
                        }
                    }
                    if fact.rejected_reason.is_empty() {
                        div { style: HELP_TEXT, {tr!("ai-chat-board-no-reason-was-given")} }
                    } else {
                        div { style: "white-space: pre-wrap;",
                            NodeText { text: tr!("ai-chat-board-reason", fact_rejected_reason: fact.rejected_reason.to_string()), links: links.clone() }
                        }
                    }
                }
            }
            // The gray area behind the citation cards, as on the chat page, so the white cards
            // stand out.
            div { class: "x-board-fact-text", style: "margin: 6px 0; background: #ECEEF2; padding: 12px; border-radius: 8px;",
                MarkdownishText { text: fact.text.clone(), cited_handles: Some(handles), sources, pages, items, node_links: Some(links.clone()) }
            }
            if fact.kind == "goal" {
                GoalAnswer {
                    key: "{fact.fact_id}-{answer_key(&answer)}",
                    board_id: board_id.clone(),
                    goal_slug: fact.slug.clone(),
                    answer: answer.clone(),
                    from: answer.as_ref().map(|(a, _)| a.from.iter().map(|f| snap.slug_of(f)).collect()).unwrap_or_default(),
                    zoom: zoom.clone(),
                    dropped,
                    not_answered: snap.not_answered.contains(&fact.fact_id),
                    seen_seq: snap.snapshot_seq,
                    seen_unreviewed: snap.unreviewed.clone(),
                    links: links.clone(),
                    scope,
                }
            }
            if !questions.is_empty() {
                div { style: SUBHEADING, {tr!("ai-chat-board-open-questions")} }
                for (index, text, follower) in questions.into_iter() {
                    div { key: "{index}", class: "x-board-fact-question",
                        div { class: "x-board-fact-question-text", "{text}" }
                        if let Some(intent) = follower {
                            span { class: "x-board-question-corner x-board-question-followed",
                                {tr!("ai-chat-board-explored-in")}
                                Link { to: link(intent.clone()), style: "{LINK} font-family: monospace;", "{intent}" }
                            }
                        } else if can_ask {
                            button {
                                class: "x-board-question-corner x-board-explore-question",
                                style: BTN_SMALL,
                                disabled: busy(),
                                onclick: {
                                    let mut run = run.clone();
                                    let fact_id = fact.fact_id.clone();
                                    move |_| run(BoardAction::ExploreQuestion {
                                        fact_id: fact_id.clone(), index: Some(index), question: RichText::default(),
                                    }, None)
                                },
                                {tr!("ai-chat-board-explore-this-question")}
                            }
                        }
                    }
                }
            }
            if !own.is_empty() {
                div { style: SUBHEADING, {tr!("ai-chat-board-your-questions")} }
                for (i, (text, intent)) in own.into_iter().enumerate() {
                    div { key: "{i}", class: "x-board-fact-question x-board-own-question",
                        div { class: "x-board-fact-question-text", NodeText { text: text.clone(), links: links.clone() } }
                        span { class: "x-board-question-corner x-board-question-followed",
                            {tr!("ai-chat-board-explored-in")}
                            Link { to: link(intent.clone()), style: "{LINK} font-family: monospace;", "{intent}" }
                        }
                    }
                }
            }
            if can_ask {
                div { class: "x-board-follow-up", style: "margin-top: 10px;",
                    div { style: SUBHEADING, if fact.kind == "origin" { {tr!("ai-chat-board-ask-about-the-background-context")} } else { {tr!("ai-chat-board-ask-about-this-finding")} } }
                    div { class: "x-board-inline-form", style: "display: flex; gap: 8px; align-items: flex-end; flex-wrap: wrap;",
                        ReferenceInput {
                            class: "x-board-own-question-text".to_string(),
                            style: "{TEXTAREA} {TWO_LINES} flex: 1 1 220px; min-width: 0;",
                            placeholder: tr!("ai-chat-board-a-follow-up-question-about"),
                            label: tr!("ai-chat-board-a-follow-up-question-about"),
                            value: own_question(),
                            on_change: move |value| own_question.set(value),
                        }
                        button {
                            class: "x-board-ask",
                            style: BTN,
                            disabled: busy() || own_question.read().is_blank(),
                            onclick: {
                                let mut run = run.clone();
                                let fact_id = fact.fact_id.clone();
                                move |_| run(BoardAction::ExploreQuestion {
                                    fact_id: fact_id.clone(), index: None, question: own_question.read().trimmed(),
                                }, Some(own_question))
                            },
                            {tr!("ai-chat-board-ask")}
                        }
                    }
                }
            }
            if !fact.problems.is_empty() {
                div { style: SUBHEADING, {tr!("ai-chat-board-checks-that-changed-this-finding")} }
                for (i, p) in fact.problems.iter().enumerate() {
                    div { key: "{i}", style: "font-size: var(--x-text-detail); color: var(--x-danger);",
                        NodeText { text: p.clone(), links: links.clone() }
                    }
                }
            }
            if can_reject {
                div { style: SUBHEADING,
                    if fact.kind == "correction" { {tr!("ai-chat-board-reject-this-correction")} } else { {tr!("ai-chat-board-reject-this-finding")} }
                }
                div { style: "display: flex; gap: 8px; align-items: center;",
                    ReferenceInput {
                        class: "x-board-reject-reason".to_string(),
                        style: "{TEXTAREA} flex: 1; min-width: 0;",
                        placeholder: placeholder.clone(),
                        label: placeholder.clone(),
                        value: reason(),
                        on_change: move |value| reason.set(value),
                    }
                    button {
                        style: BTN_SMALL_DANGER,
                        disabled: busy(),
                        onclick: {
                            let mut run = run.clone();
                            let fact_id = fact.fact_id.clone();
                            move |_| run(BoardAction::RejectFact { fact_id: fact_id.clone(), reason: reason.read().trimmed() }, Some(reason))
                        },
                        "{reject_label}"
                    }
                }
            }
        }
    }
}

/// The answer of a goal and whether the person accepted it, or none yet.
fn goal_answer(snap: &BoardSnapshot, goal: &str) -> Option<(BoardReviewGoal, bool)> {
    snap.answers_accepted.iter().find(|a| a.goal == goal).map(|a| (a.clone(), true))
        .or_else(|| snap.answers_proposed.iter().find(|a| a.goal == goal).map(|a| (a.clone(), false)))
}

/// The word of the goal card corner for an answer (`board_graph::GraphNode::answer`).
fn answer_word(answer: &Option<(BoardReviewGoal, bool)>, not_answered: bool) -> String {
    match answer {
        Some((_, true)) => "answered".to_string(),
        Some((_, false)) => "answer proposed".to_string(),
        None if not_answered => "not answered".to_string(),
        None => String::new(),
    }
}

/// A key that changes when another assessment proposes the answer, so the correction box of
/// the earlier answer does not stay.
fn answer_key(answer: &Option<(BoardReviewGoal, bool)>) -> String {
    match answer {
        Some((a, accepted)) => format!("{}-{}-{accepted}", a.reason_no, a.proposal_id),
        None => "none".to_string(),
    }
}

/// The answer of one goal: the accepted answer, the proposed answer with the person's
/// decision, or none yet. `from` holds the slugs of the answer's facts.
#[component]
fn GoalAnswer(
    board_id: String,
    goal_slug: String,
    answer: Option<(BoardReviewGoal, bool)>,
    from: Vec<String>,
    zoom: String,
    dropped: bool,
    not_answered: bool,
    /// The `snapshot_seq` and the unreviewed findings of the snapshot that this render shows.
    seen_seq: u64,
    seen_unreviewed: Vec<String>,
    links: NodeLinks,
    scope: BoardScope,
) -> Element {
    let mut correction = use_signal(RichText::default);
    let mut busy = use_signal(|| false);
    let Some((answer, accepted)) = answer else {
        if not_answered {
            return rsx! {
                p { class: "x-board-goal-answer", "data-answer": "not-answered", style: HELP_TEXT,
                    {tr!("ai-chat-board-not-answered-the-board-was")}
                }
            };
        }
        return rsx! { p { class: "x-board-goal-answer", style: HELP_TEXT, {tr!("ai-chat-board-no-answer-yet")} } };
    };
    let proposed_by = if answer.proposed_ms > 0 {
        tr!("ai-chat-board-from-assessment-on", number: answer.reason_no, date: format_utc_ms(answer.proposed_ms))
    } else {
        tr!("ai-chat-board-from-assessment", number: answer.reason_no)
    };
    let drops = if accepted { Vec::new() } else { answer.later_drops.clone() };
    let drop_count = match drops.len() {
        1 => "1 later assessment dropped an answer for this goal:".to_string(),
        n => tr!("ai-chat-board-later-assessments-dropped-an-answer", n: n.to_string()),
    };
    let link_board = board_id.clone();
    let (goal, proposal_id) = (answer.goal.clone(), answer.proposal_id.clone());
    let decide = move |accept: bool| {
        let (board_id, goal, proposal_id) = (board_id.clone(), goal.clone(), proposal_id.clone());
        let text = correction.read().trimmed();
        let seen_unreviewed = if accept { seen_unreviewed.clone() } else { Vec::new() };
        busy.set(true);
        spawn(async move {
            let action = BoardAction::Answer {
                goal, proposal_id, accept, correction: text, seen_seq: Some(seen_seq), seen_unreviewed,
            };
            if act(scope, board_id, action).await.is_some() {
                correction.set(RichText::default());
            }
            busy.set(false);
        });
    };
    let mut decide_accept = decide.clone();
    let mut decide_reject = decide;
    let (label, border) = if accepted { (tr!("ai-chat-board-answer"), "solid") } else { (tr!("ai-chat-board-proposed-answer"), "dashed") };
    rsx! {
        div {
            class: "x-board-goal-answer",
            "data-answer": if accepted { "accepted" } else { "proposed" }, // i18n: data, a protocol value
            style: "border-left: 3px {border}; border-left-color: var(--x-ok); padding: 2px 10px; margin: 8px 0;",
            div { style: "font-weight: 600; color: var(--x-ok);",
                "{label} "
                span { style: "font-family: monospace;", "{goal_slug}" }
            }
            if answer.answer_kind == NOT_ESTABLISHED {
                div { class: "x-board-answer-unresolved", style: HELP_TEXT,
                    {tr!("ai-chat-board-the-findings-of-this-answer")}
                }
            }
            p { style: "margin: 2px 0; white-space: pre-wrap;", NodeText { text: answer.statement.clone(), links: links.clone() } }
            p { class: "x-board-answer-age", style: HELP_TEXT, "{proposed_by}" }
            if !drops.is_empty() {
                p { class: "x-board-answer-drops", style: HELP_TEXT,
                    "{drop_count} "
                    for (i, number) in drops.iter().enumerate() {
                        span { key: "{number}",
                            if i > 0 { ", " }
                            Link {
                                to: Route::AiBoardPage {
                                    board_id: link_board.clone(),
                                    selected: goal_slug.clone(),
                                    zoom: zoom.clone(),
                                    assessment: number.to_string(),
                                },
                                style: LINK,
                                {tr!("ai-chat-board-assessment-2", number: number)}
                            }
                        }
                    }
                    {tr!("ai-chat-board-open-an-assessment-to-read")}
                }
            }
            if !from.is_empty() {
                p { style: HELP_TEXT,
                    {tr!("ai-chat-board-from-the-findings")}
                    for (i, slug) in from.iter().enumerate() {
                        span { key: "{slug}",
                            if i > 0 { ", " }
                            Link {
                                to: Route::AiBoardPage {
                                    board_id: link_board.clone(),
                                    selected: slug.clone(),
                                    zoom: zoom.clone(),
                                    assessment: String::new(),
                                },
                                style: "{LINK} font-family: monospace;",
                                "{slug}"
                            }
                        }
                    }
                    "."
                }
            }
            if !accepted && !dropped {
                button {
                    class: "x-board-accept-answer",
                    style: "{BTN_PRIMARY} margin-top: 4px;",
                    disabled: busy(),
                    onclick: move |_| decide_accept(true),
                    {tr!("ai-chat-board-accept-answer")}
                }
                div { style: "display: flex; gap: 8px; align-items: center; margin-top: 6px;",
                    ReferenceInput {
                        class: "x-board-answer-correction".to_string(),
                        style: "{TEXTAREA} flex: 1; min-width: 0;",
                        placeholder: tr!("ai-chat-board-why-the-answer-is-wrong"),
                        label: tr!("ai-chat-board-why-the-answer-is-wrong"),
                        value: correction(),
                        on_change: move |value| correction.set(value),
                    }
                    button {
                        class: "x-board-reject-answer",
                        style: BTN_SMALL_DANGER,
                        disabled: busy(),
                        onclick: move |_| decide_reject(false),
                        {tr!("ai-chat-board-reject-answer")}
                    }
                }
            }
        }
    }
}

#[component]
fn IntentDetail(intent: BoardIntent, from: Vec<String>, board_id: String, zoom: String, links: NodeLinks) -> Element {
    rsx! {
        div { class: "x-board-intent-detail", style: PANEL,
            DetailHeader {
                title: if intent.title.is_empty() { {tr!("ai-chat-board-intent")}.to_string() } else { intent.title.clone() },
                kind: NodeKind::Intent(intent.state.clone()),
                slug: intent.slug.clone(),
                rejected: false,
                chat: intent.session_id.clone(),
            }
            div { style: SUBHEADING, {tr!("ai-chat-board-intent")} }
            p { class: "x-board-intent-metadata", style: HELP_TEXT,
                if !from.is_empty() {
                    {tr!("ai-chat-board-from-the-findings")}
                    for (index, slug) in from.iter().enumerate() {
                        span { key: "{index}",
                            if index > 0 { ", " }
                            Link {
                                to: Route::AiBoardPage {
                                    board_id: board_id.clone(), selected: slug.clone(),
                                    zoom: zoom.clone(), assessment: String::new(),
                                },
                                style: "{LINK} font-family: monospace;",
                                "{slug}"
                            }
                        }
                    }
                    ". "
                }
                {tr!("ai-chat-board-attempts-declared", intent_attempts: intent.attempts.to_string(), format_utc_ms_intent_created_ms: (format_utc_ms(intent.created_ms)).to_string())}
            }
            div { class: "x-board-intent-objective", style: "white-space: pre-wrap; overflow-wrap: anywhere; background-color: var(--x-surface-muted); padding: 8px; border-radius: 6px;",
                NodeText { text: intent.objective.clone(), links: links.clone() }
            }
            if !intent.question.is_empty() {
                div { style: SUBHEADING, {tr!("ai-chat-board-the-explore-asked")} }
                p { style: "margin: 4px 0;", "{intent.question}" }
                p { style: HELP_TEXT, {tr!("ai-chat-board-add-a-hint-in-the")} }
            }
            if !intent.last_error.is_empty() {
                div { style: SUBHEADING, {tr!("ai-chat-board-last-error")} }
                p { style: "margin: 4px 0; color: var(--x-danger);", {crate::i18n::tr_shared(&intent.last_error)} }
            }
            if !intent.brief.is_empty() {
                div { style: SUBHEADING, {tr!("ai-chat-board-brief")} }
                pre { style: PRE, "{intent.brief}" }
            }
        }
    }
}

#[component]
fn DetailHeader(title: String, kind: NodeKind, slug: String, rejected: bool, chat: String,
                #[props(default)] answer: String) -> Element {
    let decoration = if rejected { "line-through" } else { "none" };
    let (left, status) = corners(&kind, &slug, rejected, &answer);
    rsx! {
        div { class: "x-board-detail-head",
            div { class: "x-board-detail-title", style: "{SECTION} margin: 0; text-decoration: {decoration};", "{title}" }
            if !chat.is_empty() {
                Link { to: Route::ai_chat_session(chat.clone(), None, None), style: "{LINK} white-space: nowrap;", {tr!("ai-chat-board-open-the-explore-chat")} }
            }
        }
        div { class: "x-board-detail-meta",
            span { "{left}" }
            span { style: "display: flex; gap: 6px; flex-shrink: 0;",
                for (i, tag) in status.iter().enumerate() {
                    span { key: "{i}", "{tag}" }
                }
            }
        }
    }
}

/// The board nodes that a text can name, with the address that selects each one.
fn node_links(snap: &BoardSnapshot, zoom: &str) -> NodeLinks {
    let nodes = snap.link_nodes();
    let hrefs = nodes
        .iter()
        .map(|n| {
            Route::AiBoardPage {
                board_id: snap.board.board_id.clone(),
                selected: n.target().to_string(),
                zoom: zoom.to_string(),
                assessment: String::new(),
            }
            .to_string()
        })
        .collect();
    NodeLinks { nodes, hrefs, references: snap.references.clone() }
}

/// A plain text with each node name as a link with the node title
/// (`common::board_text::link_nodes`), and each reference marker as its chip.
#[component]
fn NodeText(text: String, links: NodeLinks) -> Element {
    let parts = link_nodes(&text, &links.nodes);
    rsx! {
        for (i, part) in parts.into_iter().enumerate() {
            match part {
                TextPart::Text(t) => rsx! { ReferenceText { key: "{i}", text: t, references: links.references.clone() } },
                TextPart::Node { name, node } => {
                    let label = links.nodes[node].label().to_string();
                    let href = links.hrefs.get(node).cloned().unwrap_or_default();
                    rsx! { Link { key: "{i}", class: "x-node-link", to: href, title: "{name}", style: LINK, "{label}" } }
                }
            }
        }
    }
}

/// The details popup of one assessment: its prompt and its response, read only.
#[component]
fn AssessmentDetails(board_id: String, reason_no: u32, links: NodeLinks, on_close: EventHandler<()>) -> Element {
    let details = use_resource(move || board_assessment(board_id.clone(), reason_no));
    let body = match &*details.read() {
        None => rsx! { p { style: HELP_TEXT, {tr!("ai-chat-board-loading-the-assessment-u")} } },
        Some(Err(e)) => rsx! { ErrorBar { message: user_facing_message(e) } },
        Some(Ok(a)) => rsx! { AssessmentBody { assessment: a.clone(), links: links.clone() } },
    };
    rsx! {
        div {
            class: "x-board-assessment-overlay",
            style: "position: fixed; inset: 0; background-color: rgba(0,0,0,0.3); z-index: 50; display: flex; align-items: center; justify-content: center;",
            onclick: move |_| on_close.call(()),
            div {
                class: "x-board-assessment",
                style: "background: white; border-radius: 10px; padding: 18px 20px; width: min(1100px, 94%); height: 90%; box-sizing: border-box; display: flex; flex-direction: column; gap: 8px; box-shadow: 0 8px 30px rgba(0,0,0,0.2);",
                onclick: move |e| e.stop_propagation(),
                div { style: "display: flex; align-items: center; gap: 12px;",
                    div { style: "font-size: var(--x-text-section); font-weight: 600;", {tr!("ai-chat-board-assessment", reason_no: reason_no.to_string())} }
                    span { style: "flex: 1;" }
                    button { style: BTN_PRIMARY, onclick: move |_| on_close.call(()), {tr!("ai-chat-board-close")} }
                }
                div { style: "flex: 1; min-height: 0; overflow: auto;", {body} }
            }
        }
    }
}

#[component]
fn AssessmentBody(assessment: BoardAssessment, links: NodeLinks) -> Element {
    let a = assessment;
    let tokens = tr!("ai-chat-board-prompt-and-completion-tokens", a_prompt_tokens: a.prompt_tokens.to_string(), a_completion_tokens: a.completion_tokens.to_string());
    rsx! {
        p { style: HELP_TEXT,
            {tr!("ai-chat-board-model-outcome-ms", format_utc_ms_a_created_ms: (format_utc_ms(a.created_ms)).to_string(), a_model: a.model.to_string(), a_outcome: a.outcome.to_string(), a_latency_ms: a.latency_ms.to_string(), tokens: tokens.to_string())}
        }
        if !a.error.is_empty() {
            p { style: "color: var(--x-danger);", "{a.error}" }
        }
        if !a.problems.is_empty() {
            div { style: SUBHEADING, {tr!("ai-chat-board-checks-that-changed-it")} }
            for (i, p) in a.problems.iter().enumerate() {
                div { key: "{i}", style: "font-size: var(--x-text-detail); color: var(--x-danger);",
                    NodeText { text: p.clone(), links: links.clone() }
                }
            }
        }
        div { style: SUBHEADING, {tr!("ai-chat-board-prompt")} }
        if a.stored {
            pre { class: "x-board-assessment-prompt", style: "{PRE} max-height: none;", "{a.prompt}" }
        } else {
            p { style: HELP_TEXT, {tr!("ai-chat-board-this-assessment-ran-before-the")} }
        }
        div { style: SUBHEADING, {tr!("ai-chat-board-response")} }
        pre { class: "x-board-assessment-reply", style: "{PRE} max-height: none;", "{a.reply}" }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_board_without_collections_shows_none() {
        assert_eq!(collections_text(&[]), "None");
        assert_eq!(collections_text(&["enron".to_string(), "tables".to_string()]), "enron, tables");
    }

    #[test]
    fn an_unknown_zoom_is_100_and_the_buttons_stop_at_the_ends() {
        assert_eq!(parse_zoom(""), 100);
        assert_eq!(parse_zoom("75"), 75);
        assert_eq!(parse_zoom("80"), 100);
        assert_eq!(next_zoom(50, -1), None);
        assert_eq!(next_zoom(50, 1), Some(75));
        assert_eq!(next_zoom(125, 1), None);
        assert_eq!(next_zoom(100, -1), Some(75));
    }

    #[test]
    fn a_zoom_change_keeps_the_middle_of_the_pane() {
        // At 100 % the pane of 800 px shows graph x 400 to 1200, middle 800.
        let left = zoom_scroll(400.0, 800.0, 100, 50);
        assert_eq!((left + 400.0) * 2.0, 800.0);
        assert_eq!(zoom_scroll(0.0, 800.0, 100, 50), 0.0);
    }

    #[test]
    fn a_system_actor_is_italic_and_a_person_bold() {
        assert!(actor_style("dispatcher").contains("italic"));
        assert!(actor_style("repair").contains("italic"));
        assert!(actor_style("admin").contains("600"));
        assert_eq!(actor_label("reason"), "assessment");
    }

    fn cite(handle: &str, hash: &str, quote: &str) -> ChatDocRef {
        ChatDocRef {
            collection_dataset: "enron/d1".into(), file_hash: hash.into(), collectionname: "enron".into(),
            path: "/mail/83.".into(), page_id: Some(1), score: None, snippet: String::new(), also_in: vec![],
            handle: handle.into(), quote: quote.into(), why: String::new(), quote_verified: true,
            quote_reason: String::new(), find_query: String::new(), term: String::new(),
            search_snippet: String::new(), search_route: String::new(),
        }
    }

    fn session_source(handle: &str, hash: &str, quote: &str, why: &str) -> ChatDocRef {
        ChatDocRef { why: why.into(), term: "raptor".into(), search_snippet: "the **Raptor** deal".into(),
                     search_route: "/search/x".into(), ..cite(handle, hash, quote) }
    }

    #[test]
    fn a_board_citation_takes_the_reason_snippet_and_term_of_its_session_citation() {
        let stored = vec![cite("[D1]", "aaaaaaaaaaaaaaaa1111", "the quote")];
        let session = SessionSources {
            documents: vec![session_source("[D1]", "aaaaaaaaaaaaaaaa", "the quote", "It names the deal.")],
            ..Default::default()
        };
        let (docs, pages) = enrich_fact_sources(&stored, &session);
        assert!(pages.is_empty());
        assert_eq!((docs[0].why.as_str(), docs[0].term.as_str(), docs[0].search_route.as_str()),
                   ("It names the deal.", "raptor", "/search/x"));
        // The stored identity stays.
        assert_eq!((docs[0].file_hash.as_str(), docs[0].quote.as_str()), ("aaaaaaaaaaaaaaaa1111", "the quote"));
    }

    #[test]
    fn a_conflicting_unmatched_or_ambiguous_citation_keeps_its_stored_card() {
        let stored = vec![cite("[D1]", "aaaaaaaaaaaaaaaa", "q")];
        let other_document = SessionSources { documents: vec![session_source("[D1]", "bbbbbbbbbbbbbbbb", "q", "why")], ..Default::default() };
        assert!(enrich_fact_sources(&stored, &other_document).0[0].why.is_empty());
        let conflicting = SessionSources {
            documents: vec![session_source("[D1]", "aaaaaaaaaaaaaaaa", "q", "why")],
            conflicting: vec!["[D1]".into()], ..Default::default()
        };
        assert!(enrich_fact_sources(&stored, &conflicting).0[0].why.is_empty());
        let disagreeing = SessionSources { documents: vec![
            session_source("[D1]", "aaaaaaaaaaaaaaaa", "q1", "one"), session_source("[D1]", "aaaaaaaaaaaaaaaa", "q2", "two"),
        ], ..Default::default() };
        assert!(enrich_fact_sources(&stored, &disagreeing).0[0].why.is_empty());
        // The same quote decides between two passages of one document.
        let passages = SessionSources { documents: vec![
            session_source("[D1]", "aaaaaaaaaaaaaaaa", "q", "one"), session_source("[D1]", "aaaaaaaaaaaaaaaa", "q2", "two"),
        ], ..Default::default() };
        assert_eq!(enrich_fact_sources(&stored, &passages).0[0].why, "one");
    }

    #[test]
    fn a_web_citation_becomes_its_session_page_or_stays_a_stub() {
        let mut web = cite("[W1]", "", "");
        web.collection_dataset = String::new();
        web.path = "https://example.org/a".into();
        let page = ChatPageRef {
            handle: "[W1]".into(), url: "https://example.org/a".into(), final_url: String::new(), title: "A".into(),
            artifact_id: String::new(), version: String::new(), terms: vec![], quotes: vec!["q".into()],
            quote_verified: true, why: "w".into(),
        };
        let with_page = SessionSources { pages: vec![page.clone()], ..Default::default() };
        let (docs, pages) = enrich_fact_sources(std::slice::from_ref(&web), &with_page);
        assert!(docs.is_empty());
        assert_eq!(pages, vec![page.clone()]);
        let (docs, pages) = enrich_fact_sources(std::slice::from_ref(&web), &SessionSources::default());
        assert_eq!((docs.len(), pages.len()), (1, 0));
    }

    #[test]
    fn a_correction_pane_rejects_a_correction() {
        assert_eq!(reject_words("correction"), ("Why the correction is wrong".to_string(), "Reject correction".to_string()));
        assert_eq!(reject_words("sourced"), ("Why the finding is wrong".to_string(), "Reject finding".to_string()));
    }

    fn event(event_type: &str, subject: &str) -> BoardEvent {
        BoardEvent {
            event_id: format!("{event_type}:{subject}"), event_type: event_type.into(), actor: "admin".into(),
            subject: subject.into(), summary: String::new(), quote: String::new(), created_ms: 0,
        }
    }

    #[test]
    fn an_event_links_its_assessment_its_chat_or_its_node() {
        let fact = |id: &str, kind: &str, session: &str| BoardFact {
            fact_id: id.into(), kind: kind.into(), text: String::new(), intent_id: String::new(),
            session_id: session.into(), open_questions: vec![], problems: vec![], rejected: false,
            rejected_by: String::new(), rejected_ms: 0, rejected_reason: String::new(), replaced_by: String::new(), corrects: vec![],
            created_by: String::new(), created_ms: 0, citations: vec![], slug: format!("slug-{id}"),
            title: String::new(), summary: String::new(),
        };
        let snap = BoardSnapshot {
            board: common::board_types::BoardDefinition {
                board_id: "b".into(), owner: "o".into(), title: "t".into(), goal: "g".into(),
                context: String::new(), collections: vec![], llm_model: String::new(), max_parallel: 1,
                internet_tools: false, created_ms: 0, language: String::new(),
                owner_group: String::new(), can_delete: false,
            },
            status: "active".into(), explores_used: 0, reasons_done: 0, stall_count: 0,
            review_statement: String::new(), answers_proposed: vec![], answers_accepted: vec![],
            max_explores: 12, explore_steps: 60,
            facts: vec![fact("f1.1", "sourced", "board-b-i1.1"), fact("c1", "correction", "")],
            intents: vec![], events: vec![], summary: String::new(), review_id: String::new(),
            review_reason: String::new(), limit_reached: false, reopen_grant: None, final_running: false,
            not_answered: vec![], unreviewed: vec![], snapshot_seq: 0, references: vec![],
        };
        assert_eq!(event_link(&snap, &event("reason_result", "4")), EventLink::Assessment(4));
        assert_eq!(event_link(&snap, &event("fact_rejected", "f1.1")), EventLink::Chat("board-b-i1.1".into()));
        assert_eq!(event_link(&snap, &event("review_rejected", "c1")), EventLink::Node("c1".into()));
        assert_eq!(event_link(&snap, &event("reason_started", "4")), EventLink::None);
        assert_eq!(event_link(&snap, &event("hint_added", "")), EventLink::None);
    }

    #[test]
    fn a_reopen_button_names_its_actual_grant() {
        assert_eq!(reopen_label(50), "Reopen with 50 more explores");
        assert_eq!(reopen_label(20), "Reopen with 20 more explores");
        assert_eq!(reopen_label(0), "Reopen with the remaining budget");
    }
}
