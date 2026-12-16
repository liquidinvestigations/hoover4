//! The Automatic updates switch of a collection or a dataset on the admin pages.
//!
//! A change starts a `set_automatic_updates` operation, and the server function waits
//! for its end. The switch shows the error of a failed operation. A hint names the
//! installation switch or the collection switch when one of them holds the scope, because
//! this switch then has no effect.

use dioxus::prelude::*;

use common::processing_updates::{SWITCH_COLLECTION, SWITCH_INSTALLATION};

use crate::api::admin_api::{admin_get_automatic_updates, admin_set_automatic_updates};
use crate::api::error_util::user_facing_message;
use crate::components::admin_components::{ErrorBar, HELP_TEXT, LABEL};
use crate::tr;

#[component]
pub fn AutomaticUpdatesToggle(
    collectionname: String,
    /// Empty for the collection switch.
    collection_dataset: String,
) -> Element {
    let for_res = (collectionname.clone(), collection_dataset.clone());
    let mut state_res = use_resource(move || {
        let (collection, dataset) = for_res.clone();
        admin_get_automatic_updates(collection, dataset)
    });
    let mut error_msg = use_signal(|| None::<String>);
    let mut saving = use_signal(|| false);
    let state = state_res.read().as_ref().and_then(|r| r.as_ref().ok()).cloned();
    let load_error = state_res.read().as_ref().and_then(|r| r.as_ref().err().map(user_facing_message));
    let is_dataset = !collection_dataset.is_empty();
    rsx! {
        div { class: "x-automatic-updates",
            if let Some(err) = error_msg.read().clone() { ErrorBar { message: err } }
            if let Some(err) = load_error {
                ErrorBar { message: tr!("automatic-updates-toggle-could-not-read", err: err.to_string()) }
            }
            if let Some(switch) = state {
                label { style: LABEL,
                    input {
                        r#type: "checkbox",
                        class: "x-automatic-updates-switch",
                        checked: switch.on,
                        disabled: *saving.read(),
                        onchange: {
                            let collection = collectionname.clone();
                            let dataset = collection_dataset.clone();
                            move |e: Event<FormData>| {
                                let collection = collection.clone();
                                let dataset = dataset.clone();
                                let on = e.checked();
                                saving.set(true);
                                spawn(async move {
                                    error_msg.set(None);
                                    if let Err(err) = admin_set_automatic_updates(collection, dataset, on).await {
                                        error_msg.set(Some(user_facing_message(&err)));
                                    }
                                    saving.set(false);
                                    state_res.restart();
                                });
                            }
                        },
                    }
                    {tr!("automatic-updates-toggle-automatic-updates")}
                }
                if switch.off_by == SWITCH_INSTALLATION {
                    p { class: "x-automatic-updates-hint", style: "{HELP_TEXT} margin: 4px 0 0;",
                        {tr!("automatic-updates-toggle-the-installation-is-off")}
                    }
                } else if is_dataset && switch.off_by == SWITCH_COLLECTION {
                    p { class: "x-automatic-updates-hint", style: "{HELP_TEXT} margin: 4px 0 0;",
                        {tr!("automatic-updates-toggle-the-collection-is-off")}
                    }
                }
            }
        }
    }
}
