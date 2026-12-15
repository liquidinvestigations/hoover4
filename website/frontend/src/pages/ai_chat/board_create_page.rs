//! `/ai_chat/boards/new`, the form that creates an investigation board. Send opens the new
//! board.
//!
//! Each goal, the background context and each hint is a `ReferenceInput`, where a pasted
//! Hoover link becomes a reference chip. Each goal and each hint has its own input, with "Add
//! a goal" and "Add hint" buttons and a remove button when the list has more than one entry.
//!
//! The form has no model, explore count or step budget. The worker starts every board at the
//! same budget and grows it with the person's corrections and hints.
//!
//! The board belongs to the group that the form selects (`GroupPicker`). The collections are
//! the collections that the person and the group can both read, and every one of them is
//! selected at first and again after a change of the group. Without a group to choose, the
//! form shows why and Create board stays disabled. The Sources group has a Collections checkbox
//! that selects or clears every collection. A board needs a collection or the internet tools,
//! so Create board stays disabled while the group shows the source error. The collections
//! cannot change after creation, and the internet tools can when the deployment enables them
//! (the board settings popup).
//!
//! The agent language control beside Create board shows the language that the board gets. The
//! server stores the owner's agent language on the board at creation, and the board writes
//! every text in it. A click opens the language settings in a new tab. The board settings
//! popup shows the language read-only.

use common::board_types::{BoardCreateRequest, MAX_GOALS};
use common::links::RichText;
use dioxus::prelude::*;
use dioxus_free_icons::{icons::md_navigation_icons::MdArrowBack, Icon};

use common::item_groups::GroupChoice;

use crate::api::board_api::{board_command_status, create_board_command, new_request_id};
use crate::api::error_util::user_facing_message;
use crate::components::chat_components::agent_language::AgentLanguageControl;
use crate::components::chat_components::{GroupPicker, ReferenceInput};
use crate::components::admin_components::{ErrorBar, BTN_PRIMARY, BTN_SMALL, HELP_TEXT, INPUT, LABEL, LINK, SUBHEADING};
use crate::routes::Route;
use crate::tr;

const TEXTAREA: &str = "border: 1px solid; border-color: var(--x-border-strong); border-radius: 6px; padding: 6px 8px; font-size: var(--x-text-body); font-weight: 400; color: var(--x-ink-strong); background: white; width: 100%; box-sizing: border-box; font-family: inherit;";
/// The height of a goal input, three lines, and of the background and a hint, two lines.
const THREE_LINES: &str = "min-height: calc(3 * var(--x-line-body) + 12px);";
const TWO_LINES: &str = "min-height: calc(2 * var(--x-line-body) + 12px);";
/// The visible label of a field, above the field.
const FIELD_LABEL: &str = "display: flex; flex-direction: column; gap: 4px; font-size: var(--x-text-body); font-weight: 600; color: var(--x-ink-strong);";
const SOURCE_ERROR: &str = "margin: 0; color: var(--x-danger); font-size: var(--x-text-detail);";

/// The state of the Collections checkbox, from the selected and the listed collections.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Master {
    All,
    Some,
    None,
}

/// `All` when every listed collection is selected, `Some` when some are, `None` when none are.
pub fn master_state(listed: &[String], chosen: &[String]) -> Master {
    let selected = listed.iter().filter(|c| chosen.contains(c)).count();
    if selected == 0 {
        Master::None
    } else if selected == listed.len() {
        Master::All
    } else {
        Master::Some
    }
}

/// The selection after a click on the Collections checkbox: a click on a checked box clears
/// every collection, and a click on a clear or indeterminate box selects every collection.
pub fn master_click(listed: &[String], chosen: &[String]) -> Vec<String> {
    match master_state(listed, chosen) {
        Master::All => Vec::new(),
        Master::Some | Master::None => listed.to_vec(),
    }
}

/// The source error of the form, or `None` while a source is selected.
pub fn source_error(collections: usize, internet_tools: bool, internet_tools_enabled: bool) -> Option<String> {
    if collections > 0 || (internet_tools_enabled && internet_tools) {
        None
    } else if internet_tools_enabled {
        Some(tr!("chat-board-create-select-a-collection-or-turn"))
    } else {
        Some(tr!("chat-board-create-select-at-least-one-collection"))
    }
}

/// The collections of `group` in `choices`, or none while the groups load or without a group.
pub fn group_collections(choices: Option<&[GroupChoice]>, group: &str) -> Option<Vec<String>> {
    choices?.iter().find(|c| c.name == group).map(|c| c.collections.clone())
}

/// The texts of a list of inputs that hold text, with white space removed at both ends.
pub fn filled(entries: &[(u64, RichText)]) -> Vec<RichText> {
    entries.iter().map(|(_, text)| text.trimmed()).filter(|text| !text.is_blank()).collect()
}

#[component]
pub fn AiBoardCreatePage() -> Element {
    let group = use_signal(String::new);
    let group_choices = use_signal(|| None::<Vec<GroupChoice>>);
    let mut title = use_signal(String::new);
    // Each goal and each hint has a key that stays when another entry is removed, so its
    // input keeps its text and its chips.
    let mut next_key = use_signal(|| 2_u64);
    let mut goals = use_signal(|| vec![(0_u64, RichText::default())]);
    let mut context = use_signal(RichText::default);
    let mut hints = use_signal(|| vec![(1_u64, RichText::default())]);
    // `None` until the groups arrive and while no group is selected. Then every collection of
    // the group is selected.
    let mut chosen = use_signal(|| None::<Vec<String>>);
    let mut internet_tools = use_signal(|| true);
    let internet_tools_enabled = crate::api::chat_api::use_internet_tools_enabled();
    let mut error_msg = use_signal(|| None::<String>);
    let mut busy = use_signal(|| false);

    let group_list = group_collections(group_choices.read().as_deref(), &group.read());
    let listed: Vec<String> = group_list.clone().unwrap_or_default();

    // A new group selects every collection of the group.
    use_effect(move || {
        let list = group_collections(group_choices.read().as_deref(), &group.read());
        chosen.set(list);
    });

    // HTML has no `indeterminate` attribute, so the property is set after each render.
    let master = master_state(&listed, chosen.read().as_deref().unwrap_or_default());
    use_effect(use_reactive!(|master| {
        document::eval(&format!( // i18n: data, JavaScript
            "const box = document.querySelector('.x-board-collections-all'); if (box) box.indeterminate = {};",
            master == Master::Some
        ));
    }));

    let groups_loaded = group_choices.read().is_some();
    let collection_boxes = match group_list {
        Some(cols) => rsx! {
            label { style: LABEL,
                input {
                    class: "x-board-collections-all",
                    r#type: "checkbox",
                    checked: master == Master::All,
                    disabled: cols.is_empty(),
                    onchange: {
                        let listed = listed.clone();
                        move |_: FormEvent| {
                            let current = chosen.read().clone().unwrap_or_default();
                            chosen.set(Some(master_click(&listed, &current)));
                        }
                    },
                }
                {tr!("chat-board-create-collections")}
            }
            div { style: "display: flex; gap: 14px; flex-wrap: wrap; align-items: center; padding-left: 22px;",
                for c in cols.clone() {
                    label { key: "{c}", style: LABEL,
                        input {
                            class: "x-board-collection",
                            "data-collection": "{c}",
                            r#type: "checkbox",
                            checked: chosen.read().as_ref().is_some_and(|list| list.contains(&c)),
                            onchange: {
                                let name = c.clone();
                                move |e: FormEvent| {
                                    let mut list = chosen.read().clone().unwrap_or_default();
                                    list.retain(|x| *x != name);
                                    if e.checked() {
                                        list.push(name.clone());
                                    }
                                    chosen.set(Some(list));
                                }
                            },
                        }
                        "{c}"
                    }
                }
            }
        },
        // Without a group the picker says why. While the groups load, the collections wait.
        None if groups_loaded => rsx! {},
        None => rsx! { span { style: HELP_TEXT, {tr!("chat-board-create-loading-collections-u")} } },
    };
    let goal_count = goals.read().len();
    let hint_count = hints.read().len();
    let goal_rows = goals.read().clone();
    let hint_rows = hints.read().clone();
    // No error while the collections load, because every collection is selected when they arrive.
    let missing_source = chosen.read().as_ref().and_then(|list| {
        source_error(list.len(), internet_tools(), internet_tools_enabled)
    });

    rsx! {
        Title { {tr!("chat-board-create-hoover-search-new-board")} }
        div {
            style: "width: 100%; height: 100%; background: #F5F6F8; box-sizing: border-box; padding: 23px; overflow: auto;",
            div { style: "max-width: 760px; margin: 0 auto;",
                div { style: "display: flex; align-items: center; gap: 15px; margin-bottom: 15px;",
                    Link { to: Route::AiChatPage {}, style: "{LINK} display: inline-flex; align-items: center; gap: 4px;",
                        Icon { icon: MdArrowBack, width: 16, height: 16 }
                        {tr!("chat-board-create-ai-chat")}
                    }
                    h1 {
                        style: "margin: 0; font-size: var(--x-text-page); line-height: var(--x-line-page); font-weight: 600; color: var(--x-ink-strong);",
                        {tr!("chat-board-create-new-investigation-board")}
                    }
                }
                p { style: HELP_TEXT,
                    {tr!("chat-board-create-a-board-runs-its-goals")}
                }
                if let Some(err) = error_msg.read().clone() {
                    ErrorBar { message: err }
                }
                div { style: "display: flex; flex-direction: column; gap: 10px; background: white; border: 1px solid; border-color: var(--x-border); border-radius: 12px; padding: 16px;",
                    label { style: FIELD_LABEL,
                        {tr!("chat-board-create-title")}
                        input {
                            class: "x-board-title",
                            style: "{INPUT} font-weight: 400;",
                            value: "{title}", oninput: move |e| title.set(e.value()),
                        }
                    }
                    // A goal row is a `div`, not a `label`. The editor is `contenteditable` and
                    // is no labelable element, so a label would forward a click in the editor to
                    // the Remove button. The editor takes the row heading as its accessible name.
                    for (key, text, name) in goal_rows.into_iter().enumerate().map(|(index, (key, text))| {
                        let name = if goal_count == 1 {
                            tr!("chat-board-create-goal")
                        } else {
                            tr!("chat-board-create-goal-2", index_1: (index + 1).to_string())
                        };
                        (key, text, name)
                    }) {
                        div { key: "{key}", style: FIELD_LABEL,
                            span { "{name}" }
                            div { style: "display: flex; gap: 6px; align-items: flex-start; font-weight: 400;",
                                ReferenceInput {
                                    class: "x-board-goal".to_string(),
                                    style: "{TEXTAREA} {THREE_LINES}",
                                    label: name.clone(),
                                    value: text,
                                    on_change: move |value: RichText| {
                                        if let Some(entry) = goals.write().iter_mut().find(|(k, _)| *k == key) {
                                            entry.1 = value;
                                        }
                                    },
                                }
                                if goal_count > 1 {
                                    button {
                                        style: BTN_SMALL,
                                        title: tr!("chat-board-create-remove-this-goal"),
                                        onclick: move |_| goals.write().retain(|(k, _)| *k != key),
                                        {tr!("chat-board-create-remove")}
                                    }
                                }
                            }
                        }
                    }
                    if goal_count < MAX_GOALS {
                        div {
                            button {
                                class: "x-board-add-goal",
                                style: BTN_SMALL,
                                onclick: move |_| {
                                    let key = next_key();
                                    next_key.set(key + 1);
                                    goals.write().push((key, RichText::default()));
                                },
                                {tr!("chat-board-create-add-a-goal")}
                            }
                        }
                    }
                    label { style: FIELD_LABEL,
                        {tr!("chat-board-create-context-optional")}
                        ReferenceInput {
                            class: "x-board-context".to_string(),
                            style: "{TEXTAREA} {TWO_LINES}",
                            value: context(),
                            on_change: move |value| context.set(value),
                        }
                    }
                    // A hint row is a `div` for the reason that a goal row is.
                    for (key, text, name) in hint_rows.into_iter().enumerate().map(|(index, (key, text))| {
                        let name = if hint_count == 1 {
                            tr!("chat-board-create-hint-optional")
                        } else {
                            tr!("chat-board-create-hint-n-optional", index_1: (index + 1).to_string())
                        };
                        (key, text, name)
                    }) {
                        div { key: "{key}", style: FIELD_LABEL,
                            span { "{name}" }
                            div { style: "display: flex; gap: 6px; align-items: flex-start; font-weight: 400;",
                                ReferenceInput {
                                    class: "x-board-hint".to_string(),
                                    style: "{TEXTAREA} {TWO_LINES}",
                                    label: name.clone(),
                                    value: text,
                                    on_change: move |value: RichText| {
                                        if let Some(entry) = hints.write().iter_mut().find(|(k, _)| *k == key) {
                                            entry.1 = value;
                                        }
                                    },
                                }
                                if hint_count > 1 {
                                    button {
                                        style: BTN_SMALL,
                                        title: tr!("chat-board-create-remove-this-hint"),
                                        onclick: move |_| hints.write().retain(|(k, _)| *k != key),
                                        {tr!("chat-board-create-remove")}
                                    }
                                }
                            }
                        }
                    }
                    div {
                        button {
                            class: "x-board-add-hint",
                            style: BTN_SMALL,
                            onclick: move |_| {
                                let key = next_key();
                                next_key.set(key + 1);
                                hints.write().push((key, RichText::default()));
                            },
                            {tr!("chat-board-create-add-hint")}
                        }
                    }
                    div { class: "x-board-group",
                        GroupPicker { selected: group, choices: group_choices, hint: tr!("chat-board-create-members-of-the-group-can-read") }
                    }
                    div { class: "x-board-sources", style: "display: flex; flex-direction: column; gap: 8px;",
                        div { style: SUBHEADING, {tr!("chat-board-create-sources")} }
                        {collection_boxes}
                        if internet_tools_enabled {
                            label { style: LABEL,
                                input {
                                    class: "x-board-internet-tools",
                                    r#type: "checkbox",
                                    checked: internet_tools(),
                                    onchange: move |e: FormEvent| internet_tools.set(e.checked()),
                                }
                                {tr!("chat-board-create-internet-tools")}
                            }
                        }
                        if let Some(text) = missing_source.clone() {
                            p { class: "x-board-source-error", style: SOURCE_ERROR, "{text}" }
                        }
                    }
                    div { style: "display: flex; gap: 8px; align-items: center; flex-wrap: wrap;",
                        button {
                            class: "x-board-create",
                            style: BTN_PRIMARY,
                            disabled: busy() || chosen.read().is_none() || group.read().is_empty() || missing_source.is_some(),
                            onclick: move |_| {
                                if *busy.peek() || chosen.peek().is_none() || group.peek().is_empty() { return; }
                                busy.set(true);
                                let request = BoardCreateRequest {
                                    title: title.read().clone(),
                                    goals: filled(&goals.read()),
                                    context: context.read().trimmed(),
                                    collections: chosen.read().clone().unwrap_or_default(),
                                    internet_tools: internet_tools_enabled && internet_tools(),
                                    hints: filled(&hints.read()),
                                    group: group.read().clone(),
                                };
                                spawn(async move {
                                    error_msg.set(None);
                                    match create_and_wait(request).await {
                                        Ok(board_id) => {
                                            navigator().push(Route::ai_board(board_id, String::new()));
                                        }
                                        Err(message) => error_msg.set(Some(message)),
                                    }
                                    busy.set(false);
                                });
                            },
                            if busy() { {tr!("chat-board-create-creating-board")} } else { {tr!("chat-board-create-create-board")} }
                        }
                        span { style: "flex: 1;" }
                        span { class: "x-board-language-label", style: "font-size: var(--x-text-detail); color: var(--x-ink);",
                            {tr!("chat-board-create-board-language")}
                        }
                        AgentLanguageControl {}
                    }
                }
            }
        }
    }
}

/// Create a board and wait until its command writer writes its goals, so the board page opens
/// on a board with goals. A lost response sends the same request id again, which names the
/// same board. After the wait the page opens the board as it is.
async fn create_and_wait(request: BoardCreateRequest) -> Result<String, String> {
    let request_id = new_request_id();
    let mut created = Err(String::new());
    for _ in 0..3 {
        created = create_board_command(request_id.clone(), request.clone()).await.map_err(|e| user_facing_message(&e));
        if created.is_ok() {
            break;
        }
    }
    let board_id = created?;
    for _ in 0..60 {
        match board_command_status(board_id.clone(), request_id.clone()).await {
            Ok(receipt) if receipt.state == "rejected" => return Err(receipt.error),
            Ok(receipt) if receipt.is_done() => break,
            _ => n0_future::time::sleep(std::time::Duration::from_millis(1000)).await,
        }
    }
    Ok(board_id)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn names(list: &[&str]) -> Vec<String> {
        list.iter().map(|s| s.to_string()).collect()
    }

    #[test]
    fn the_collections_checkbox_follows_the_selection_and_one_click_clears_or_selects_all() {
        let listed = names(&["enron", "epstein", "tables"]);
        assert_eq!(master_state(&listed, &listed), Master::All);
        assert_eq!(master_state(&listed, &names(&["tables"])), Master::Some);
        assert_eq!(master_state(&listed, &[]), Master::None);
        assert_eq!(master_click(&listed, &listed), Vec::<String>::new());
        assert_eq!(master_click(&listed, &names(&["tables"])), listed);
        assert_eq!(master_click(&listed, &[]), listed);
    }

    #[test]
    fn the_collections_are_the_collections_of_the_selected_group() {
        let choices = vec![
            GroupChoice { name: "team-a".into(), collections: names(&["enron"]) },
            GroupChoice { name: "user".into(), collections: names(&["enron", "tables"]) },
        ];
        assert_eq!(group_collections(Some(&choices), "user"), Some(names(&["enron", "tables"])));
        assert_eq!(group_collections(Some(&choices), "team-a"), Some(names(&["enron"])));
        assert_eq!(group_collections(Some(&choices), ""), None);
        assert_eq!(group_collections(None, "team-a"), None);
    }

    #[test]
    fn only_the_filled_entries_are_sent() {
        let entries = vec![(0, RichText::plain("  First hint ")), (1, RichText::plain("   ")), (2, RichText::plain("Second"))];
        assert_eq!(filled(&entries), vec![RichText::plain("First hint"), RichText::plain("Second")]);
    }

    #[test]
    fn the_source_error_shows_only_without_a_source() {
        assert_eq!(source_error(0, true, true), None);
        assert_eq!(source_error(2, false, false), None);
        assert_eq!(source_error(0, false, true).as_deref(), Some("Select a collection or turn on internet tools."));
        assert_eq!(source_error(0, true, false).as_deref(), Some("Select at least one collection."));
    }
}
