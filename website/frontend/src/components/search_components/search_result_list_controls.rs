//! Controls for search result list settings.

use common::search_const::{MAX_PAGINATION_DOCUMENT_LIMIT, PAGE_SIZE};
use dioxus::prelude::*;
use dioxus_free_icons::{
    Icon,
    icons::{
        md_action_icons::MdInfoOutline,
        md_navigation_icons::{MdArrowBack, MdArrowDownward, MdArrowForward, MdArrowUpward},
    },
};
use dioxus_primitives::{ContentAlign, ContentSide};

use crate::{
    components::hover_card::{HoverCard, HoverCardContent, HoverCardTrigger},
    components::search_components::search_panel_left_view::SearchResultsState,
};
use crate::tr;

#[component]
pub fn SearchResultListControls() -> Element {
    rsx! {
        div {
            id: "x-search-panel-left-title-row",
            style: "
                display: flex;
                flex-direction: row;
                align-items: center;
                gap: 4px;
                padding: 4px 8px;
                margin: 1px;
                height: 42px;
                width: 100%;
            ",
            h1 {
                style: "font-size: var(--x-text-detail); line-height: var(--x-line-detail); font-weight: 300; color:rgb(75, 87, 112); border-bottom: 1px solid rgb(75, 87, 112); padding-bottom: 2px;",
                SearchForResultsHitCountString { }
            }
            PaginationCapNotice {}
            // empty space
            div {
                style: "
                flex-grow: 1;"
            }
            // pagination buttons
            PaginationControls {}
        }
    }
}

/// Why the pager stops short of the count beside it.
///
/// Only the first [`MAX_PAGINATION_DOCUMENT_LIMIT`] hits are reachable, so a corpus-wide
/// query says "6379 documents found" over a pager that ends at 1000. Two numbers on one
/// line that disagree read as a bug; this says which one is the limit and what to do
/// about it.
///
/// One template in every state, hidden with CSS rather than by returning early: a
/// component whose structure changes between renders takes the hooks with it, and this
/// one's visibility flips whenever a count arrives.
#[component]
fn PaginationCapNotice() -> Element {
    let search_results_state = use_context::<SearchResultsState>();
    let hit_count = search_results_state.hit_count;
    let over_cap = use_memo(move || {
        hit_count
            .read()
            .as_ref()
            .and_then(|r| r.as_ref().ok())
            .is_some_and(|h| h.total > MAX_PAGINATION_DOCUMENT_LIMIT)
    });
    let display = if over_cap() { "inline-flex" } else { "none" };

    rsx! {
        div {
            style: "display: {display}; align-items: center; margin-left: 6px;",
            HoverCard {
                HoverCardTrigger {
                    div {
                        style: "display: flex; align-items: center; cursor: help; color: rgb(75, 87, 112);",
                        Icon { icon: MdInfoOutline, style: "width: 19px; height: 19px;" }
                    }
                }
                HoverCardContent {
                    side: ContentSide::Bottom,
                    align: ContentAlign::Center,
                    div {
                        style: "
                            background-color: white; padding: 11px 15px; width: 320px;
                            font-size: var(--x-text-body); line-height: var(--x-line-body); color: rgb(30, 35, 45);
                        ",
                        div { style: "font-weight: 600; margin-bottom: 4px;", {tr!("result-list-controls-only-the-first-results-can", max_pagination_document_limit: MAX_PAGINATION_DOCUMENT_LIMIT)} }
                        {tr!("result-list-controls-the-count-beside-this-icon")}
                        {tr!("result-list-controls-add-words-to-the-query", max_pagination_document_limit: MAX_PAGINATION_DOCUMENT_LIMIT)}
                        {tr!("result-list-controls-filter-to-bring-what-you")}
                    }
                }
            }
        }
    }
}

#[component]
fn PaginationControls() -> Element {
    rsx! {
        div {
            style: "
                display: flex;
                flex-direction: row;
                align-items: center;
                justify-content: center;
                gap: 8px;
            ",

            ControlNextPrevDocument {}

            ControlNextPrevPage {}
        }
    }
}

#[component]
fn ControlNextPrevDocument() -> Element {
    let search_results_state = use_context::<SearchResultsState>();
    let hit_count = search_results_state.hit_count;
    let hit_count = use_memo(move || {
        hit_count
            .read()
            .as_ref()
            .and_then(|r| r.as_ref().ok())
            .map(|h| h.total)
            .unwrap_or(0)
            .min(MAX_PAGINATION_DOCUMENT_LIMIT)
    });
    let selected_result_hash =
        use_memo(move || search_results_state.selected_result_hash.read().clone());
    let result_hashes = use_memo(move || {
        let search_result = search_results_state.search_result.read();
        let search_result = search_result.as_ref();
        let Some(Ok(search_result)) = search_result else {
            return Vec::new();
        };
        return search_result
            .results
            .iter()
            .map(|result| result.document_identifier())
            .collect::<Vec<_>>();
    });
    let current_list_position = use_memo(move || {
        //
        let result_hashes = result_hashes();
        let Some(selected_result_hash) = selected_result_hash() else {
            return None;
        };
        result_hashes
            .iter()
            .position(|hash| hash == &selected_result_hash)
            .map(|i| i as u64)
    });

    let total_result_index = use_memo(move || {
        let current_page = *search_results_state.current_search_result_page.read();
        let idx = current_list_position();
        idx.map(|i| i + 1 + current_page * PAGE_SIZE)
    });

    let total_result_index_txt = use_memo(move || {
        let idx = total_result_index();
        idx.map(|idx| format!("{}", idx)).unwrap_or("-".to_string())
    });

    let can_go_to_previous_result = use_memo(move || {
        let idx = total_result_index();
        idx.map(|idx| idx > 1).unwrap_or(false)
    });
    let can_go_to_next_result = use_memo(move || {
        let idx = total_result_index();
        idx.map(|idx| idx < *hit_count.read()).unwrap_or_else(|| !result_hashes().is_empty())
    });

    let go_previous = move |_e| {
        let current_list_position = current_list_position();
        let Some(current_list_position) = current_list_position else {
            return;
        };
        if current_list_position == 0 {
            // fetch previous page and id
            let search_result = search_results_state.search_result.read();
            let search_result = search_result.as_ref();
            if let Some(Ok(search_result)) = search_result {
                if let Some(prev_hash) = search_result.prev_hash.clone() {
                    // fetch previous page and id
                    if *search_results_state.current_search_result_page.read() > 0 {
                        search_results_state
                            .set_selected_result_hash_and_page
                            .call((
                                Some(prev_hash.clone()),
                                *search_results_state.current_search_result_page.read() - 1,
                            ));
                    }
                }
            }
        } else {
            let result_hashes = result_hashes();
            let prev_hash = &result_hashes[current_list_position as usize - 1];
            search_results_state
                .set_selected_result_hash
                .call(Some(prev_hash.clone()));
        }
    };

    let go_next = move |_e| {
        let result_hashes = result_hashes();
        let Some(current_list_position) = current_list_position() else {
            if let Some(first) = result_hashes.first() {
                search_results_state.set_selected_result_hash.call(Some(first.clone()));
            }
            return;
        };
        if current_list_position == result_hashes.len() as u64 - 1 {
            let search_result = search_results_state.search_result.read();
            let search_result = search_result.as_ref();
            if let Some(Ok(next_hash)) = search_result {
                if let Some(next_hash) = next_hash.next_hash.clone() {
                    // fetch next page and id
                    search_results_state
                        .set_selected_result_hash_and_page
                        .call((
                            Some(next_hash.clone()),
                            *search_results_state.current_search_result_page.read() + 1,
                        ));
                }
            }
        } else {
            let next_hash = &result_hashes[current_list_position as usize + 1];
            search_results_state
                .set_selected_result_hash
                .call(Some(next_hash.clone()));
        }
    };
    rsx! {
        // prev result
        NavigationButton {
            icon: MdArrowUpward,
            label: tr!("result-list-controls-previous-result"),
            disabled: !can_go_to_previous_result(),
            onclick: go_previous
        }
        // current result counter
        div {
            style: "
                font-size: var(--x-text-body);
                line-height: var(--x-line-body);
                font-weight: 400;
            ",
            "{total_result_index_txt()} / {*hit_count.read()}"
        }
        // next result
        NavigationButton {
            icon: MdArrowDownward,
            label: tr!("result-list-controls-next-result"),
            disabled: !can_go_to_next_result(),
            onclick: go_next
        }
    }
}

#[component]
fn ControlNextPrevPage() -> Element {
    let search_results_state = use_context::<SearchResultsState>();
    let hit_count = search_results_state.hit_count;
    let search_result_page = search_results_state.current_search_result_page;
    let set_current_page = search_results_state.set_current_page;

    let hit_count = use_memo(move || {
        hit_count
            .read()
            .as_ref()
            .and_then(|r| r.as_ref().ok())
            .map(|h| h.total)
            .unwrap_or(0)
            .min(MAX_PAGINATION_DOCUMENT_LIMIT)
    });
    let max_pages = use_memo(move || {
        let hit_count = *hit_count.read();
        hit_count.div_ceil(common::search_const::PAGE_SIZE)
    });
    let selected_page = use_memo(move || {
        let current_page = *search_result_page.read() + 1;
        if current_page > *max_pages.read() {
            *max_pages.read()
        } else {
            current_page
        }
    });
    let can_go_to_previous_page = use_memo(move || selected_page() > 1);
    let can_go_to_next_page = use_memo(move || selected_page() < *max_pages.read());

    rsx! {
        div {
            style: "
                display: flex;
                flex-direction:row;
                background-color:rgba(255,255,255,0.9);
                border: 2px solid rgba(128,128,128,0.0);
                        box-shadow: 0 2px 4px 0 rgba(0, 0, 0, 0.16);

                    align-items: center;
                    align-content: center;
                    justify-content: center;
                    justify-items: center;
                border-radius: 12px;
                gap: 4px;
                height: 30px;

                    margin-top: -2px;

            ",



            // prev page
            NavigationButton2 {
                icon: MdArrowBack,
                label: tr!("result-list-controls-previous-page"),
                disabled: !can_go_to_previous_page(),
                onclick: move |_| {set_current_page(search_result_page() - 1);}
            }
            // The counter shows the current page and reachable page count.
            div {
                "data-result-page-counter": "true",
                style: "
                    font-size: var(--x-text-body);
                    line-height: 24px;
                    font-weight: 400;
                    align-items: center;
                    align-content: center;
                    height: 26px;
                    border: 1px solid rgba(128,128,128,0.5);
                    border-radius: 6px;
                    padding: 0 4px;
                    flex-shrink: 0;
                    width: fit-content;
                ",
                "{selected_page()}"
                span {
                    style: "color: rgba(0,0,0,0.5);",
                    "/{*max_pages.read()}"
                }
            }

            // next page
            NavigationButton2 {
                icon: MdArrowForward,
                label: tr!("result-list-controls-next-page"),
                disabled: !can_go_to_next_page(),
                onclick: move |_| {
                    // dioxus::logger::tracing::info!("NEXT PAGE!");
                    set_current_page(search_result_page() + 1);
                }
            }
        }
    }
}

#[component]
pub fn NavigationButton<I: dioxus_free_icons::IconShape + Clone + PartialEq + 'static>(
    icon: I,
    label: String,
    disabled: ReadSignal<bool>,
    onclick: Callback<()>,
) -> Element {
    let btn_color = use_memo(move || {
        if *disabled.read() {
            "rgba(0,0,0,0.3)"
        } else {
            "rgba(0,0,0,1)"
        }
    });
    let tooltip_color = use_memo(move || {
        if *disabled.read() {
            "rgba(0,0,0,0.6)"
        } else {
            "rgba(0,0,0,1)"
        }
    });
    let btn_cursor = use_memo(move || {
        if *disabled.read() {
            "not-allowed"
        } else {
            "pointer"
        }
    });
    rsx! {
        HoverCard {
            HoverCardTrigger {
                button {
                    aria_label: "{label}",
                    disabled: *disabled.read(),
                    class: "x-navigation-button",
                    style: "
                        width: 30px;
                        height: 30px;
                        background: white;
                        border-radius: 8px;
                        padding: 0;
                        display: inline-flex;
                        align-items: center;
                        justify-content: center;
                        box-shadow: 0 2px 4px 0 rgba(0, 0, 0, 0.16);
                        cursor: {btn_cursor};
                    ",
                    onclick: move |_| {
                        if !*disabled.read() {
                            onclick(());
                        }
                    },
                    Icon { icon: icon, style: "width: 19px; height: 19px; color: {btn_color};" }
                },

            },
            HoverCardContent {
                side: ContentSide::Bottom,
                align: ContentAlign::Center,
                div {
                    style: "
                        display: flex;
                        flex-direction: row;
                        align-items: center;
                        justify-content: center;
                        text-align:center;
                        color:{tooltip_color};
                        background-color:white;
                        padding:8px;
                        // border-radius:5px;
                        // border: 1px solid black;
                        width: 100%;
                        font-size: 15px;
                    ",

                    div {style:"flex-grow: 1;"}
                    "{label}",
                    div {style:"flex-grow: 1;"}
                }
            }
        }
    }
}

#[component]
pub fn NavigationButton2<I: dioxus_free_icons::IconShape + Clone + PartialEq + 'static>(
    icon: I,
    label: String,
    disabled: ReadSignal<bool>,
    onclick: Callback<()>,
) -> Element {
    let btn_color = use_memo(move || {
        if *disabled.read() {
            "rgba(0,0,0,0.3)"
        } else {
            "rgba(0,0,0,1)"
        }
    });
    let tooltip_color = use_memo(move || {
        if *disabled.read() {
            "rgba(0,0,0,0.6)"
        } else {
            "rgba(0,0,0,1)"
        }
    });
    let btn_cursor = use_memo(move || {
        if *disabled.read() {
            "not-allowed"
        } else {
            "pointer"
        }
    });
    rsx! {
        HoverCard {
            HoverCardTrigger {
                button {
                    aria_label: "{label}",
                    disabled: *disabled.read(),
                    style: "
                        width: 30px;
                        height: 30px;
                        background: transparent;
                        padding: 0;
                        display: inline-flex;
                        align-items: center;
                        justify-content: center;
                        cursor: {btn_cursor};
                    ",
                    onclick: move |_| {
                        if !*disabled.read() {
                            onclick(());
                        }
                    },
                    Icon { icon: icon, style: "width: 19px; height: 19px; color: {btn_color};" }
                },

            },
            HoverCardContent {
                side: ContentSide::Bottom,
                align: ContentAlign::Center,
                div {
                    style: "
                        display: flex;
                        flex-direction: row;
                        align-items: center;
                        justify-content: center;
                        text-align:center;
                        color:{tooltip_color};
                        background-color:white;
                        padding:8px;
                        width: 100%;
                        font-size: 15px;
                    ",

                    div {style:"flex-grow: 1;"}
                    "{label}",
                    div {style:"flex-grow: 1;"}
                }
            }
        }
    }
}

#[component]
fn SearchForResultsHitCountString(
    hit_count: ReadSignal<Option<Result<common::search_result::SearchResultHitCount, ServerFnError>>>,
) -> Element {
    let search_results_state = use_context::<SearchResultsState>();
    let hit_count = search_results_state.hit_count;

    match hit_count.read().cloned() {
        // A placeholder, not the error. This slot is a count, and a search that failed has
        // no count; the results panel below renders the same failure as a message anyone
        // can act on, so printing it here as well put it twice on screen and laid it
        // across the pager and the page numbers.
        //
        // A *node*, though, never an empty `rsx! {}`. Every other arm here returns a text
        // node, and returning nothing from one of them panics the render with "Unable to
        // retrieve the hook that was initialized at this index" when the arm changes.
        Some(Err(_)) => return rsx! { "n/a" },
        Some(Ok(s)) => return rsx! { {tr!("result-list-controls-documents-found", s_total: crate::i18n::format_count(s.total))} },
        None => return rsx! {"..."},
    };
}
