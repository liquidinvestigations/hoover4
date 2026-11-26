//! Chat components show messages, tool results, and document references.
//! Document cards include citation and search context.
//! The session page opens a document preview after selection.

pub mod activity;
pub mod agent_language;
pub mod composer;
pub mod conversation_find;
pub mod doc_ref_card;
pub mod gate_overlay;
pub mod group_picker;
pub mod item_card;
pub mod item_list_controls;
pub mod locked_options;
pub mod markdown_text;
pub mod reference_input;
pub mod session_card;
pub mod tool_cards;
pub mod tool_disclosure;
pub mod tool_run_summary;
pub mod transcript;
pub mod web_page;
pub mod workspace_pane;

pub use activity::ChatActivity;
pub use composer::ChatComposer;
pub use conversation_find::ConversationFindBar;
pub use gate_overlay::ChatGateOverlay;
pub use group_picker::{CreatorName, GroupName, GroupPicker};
pub use item_card::{BoardCard, ItemCitationCard};
pub use item_list_controls::{Highlighted, ItemListBar, ItemPager, RunningChip};
pub use reference_input::{ReferenceInput, ReferenceText};
pub use locked_options::LockedInternetFlag;
pub use session_card::ChatSessionCard;
pub use transcript::ChatTranscript;
