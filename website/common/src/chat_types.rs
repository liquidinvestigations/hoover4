//! DTOs for the AI Chat page, shared between frontend and backend.

use crate::search_result::DocumentIdentifier;

/// A conversation, as shown in the history list / homepage cards.
#[derive(Debug, Clone, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct ChatSessionItem {
    pub session_id: String,
    pub title: String,
    /// One-or-two sentence LLM summary for homepage cards. Empty until the first turn.
    #[serde(default)]
    pub summary: String,
    /// Collections this chat searches. Always a subset of the owner's permitted
    /// collections *at the time each message was sent*. It is re-checked per message,
    /// so a stale selection here cannot widen access.
    pub collections: Vec<String>,
    pub created_at: String,
    pub updated_at: String,
    pub message_count: u32,
    /// The two agent switches, frozen at the first turn. See [`ChatOptions`].
    #[serde(default)]
    pub options: ChatOptions,
    /// The group of the chat (`crate::item_groups`). Every member reads and continues it.
    #[serde(default)]
    pub owner_group: String,
    /// The person who created the chat.
    #[serde(default)]
    pub owner: String,
    /// The reader may delete the chat: the creator and administrators.
    #[serde(default)]
    pub can_delete: bool,
    /// A turn of the chat runs now. The lists show a "Running" chip and no delete button.
    #[serde(default)]
    pub running: bool,
}

/// The internet setting for one conversation, locked at the first message.
/// The deployment can disable internet tools for every conversation, including locked ones.
/// The interface hides this option when the deployment disables it.
#[derive(Debug, Clone, Copy, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct ChatOptions {
    pub internet_tools: bool,
    /// Set when the first message is sent. `false` means the composer may still change
    /// them and the values above are only defaults.
    pub locked: bool,
}

impl Default for ChatOptions {
    /// The initial preference applies only when the deployment enables internet tools.
    fn default() -> Self {
        Self {
            internet_tools: true,
            locked: false,
        }
    }
}

/// Who produced one entry in the trajectory.
///
/// `Tool` and `Error` are first-class rather than folded into `Assistant` because the
/// point of showing a trajectory is being able to see what the agent actually did and
/// where it failed.
///
/// `Nag` is a note from the worker to its own agent: the note after an empty reply, the
/// citation repair note and context warnings. It has its
/// own role for one reason: it must never look like the user speaking. Rendering it as
/// a user bubble would put words in their mouth, and rendering it as an error would
/// call a working protocol a failure.
#[derive(Debug, Clone, Copy, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub enum ChatRole {
    User,
    Assistant,
    Tool,
    Nag,
    Compaction,
    Error,
}

impl ChatRole {
    /// Wire value stored in ClickHouse.
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::User => "user",
            Self::Assistant => "assistant",
            Self::Tool => "tool",
            Self::Nag => "nag",
            Self::Compaction => "compaction",
            Self::Error => "error",
        }
    }

    /// Parse a stored value. Unknown values become `Error` rather than being dropped:
    /// a row we cannot interpret is still evidence that something happened, and hiding
    /// it would silently shorten a transcript.
    pub fn from_str(raw: &str) -> Self {
        match raw {
            "user" => Self::User,
            "assistant" => Self::Assistant,
            "tool" => Self::Tool,
            "nag" => Self::Nag,
            "compaction" => Self::Compaction,
            _ => Self::Error,
        }
    }

    /// Whether this entry is part of the conversation the LLM should be replayed, as
    /// opposed to a trace of how an answer was produced.
    pub fn is_conversational(&self) -> bool {
        matches!(self, Self::User | Self::Assistant)
    }

    /// Instruction rows join a tool group without pretending to be a tool call.
    pub fn is_instruction(&self) -> bool {
        matches!(self, Self::Nag)
    }
}

/// The `tool_name` of the `Nag` row of a repair round of an answer draft. The row holds the
/// one correction note of the round: citation findings and the findings of the answer
/// checks. The worker writes it as `CITATION_NOTE_NAME` in
/// `main_services/processing/tasks/P_agent/steps.py`. An answer before this row is replaced
/// when the round writes a later answer with text.
pub const CITATION_NOTE_NAME: &str = "citation_check";

/// One image of a tool result, which the agent model received after the result text. A
/// document image names its dataset and hash. A page screenshot names its capture.
#[derive(Debug, Clone, PartialEq, Default, serde::Serialize, serde::Deserialize)]
pub struct ChatImageRef {
    /// `document` or `capture`.
    #[serde(default)]
    pub kind: String,
    #[serde(default)]
    pub dataset: String,
    #[serde(default)]
    pub file_hash: String,
    #[serde(default)]
    pub artifact_id: String,
    #[serde(default)]
    pub label: String,
    /// The worker stored a JPEG preview of the document.
    #[serde(default)]
    pub preview: bool,
    /// The image is the first frame of a video document.
    #[serde(default)]
    pub video: bool,
}

impl ChatImageRef {
    /// The browser route of the image: the stored preview, else the document file, else
    /// the capture screenshot. `None` when the reference names no source.
    pub fn url(&self) -> Option<String> {
        match self.kind.as_str() {
            "document" if !self.dataset.is_empty() && !self.file_hash.is_empty() => Some(if self.preview {
                format!("/_image_preview/{}/{}", self.dataset, self.file_hash)
            } else {
                format!("/_download_document/{}/{}", self.dataset, self.file_hash)
            }),
            "capture" if !self.artifact_id.is_empty() => Some(format!("/_chat_artifact/{}/thumb.webp", self.artifact_id)),
            _ => None,
        }
    }

    /// The source identity of the image: the capture, or the dataset and file of the
    /// document. `None` when the reference names no source.
    pub fn source_key(&self) -> Option<(String, String, String)> {
        match self.kind.as_str() {
            "capture" if !self.artifact_id.is_empty() => Some(("capture".into(), self.artifact_id.clone(), String::new())),
            "document" if !self.file_hash.is_empty() => Some(("document".into(), self.dataset.clone(), self.file_hash.clone())),
            _ => None,
        }
    }
}

/// One image that a tool card shows to the person, and whether the agent model received
/// it with the result.
#[derive(Debug, Clone, PartialEq)]
pub struct ShownImage {
    pub image: ChatImageRef,
    pub sent_to_model: bool,
}

/// One document a tool step surfaced. Enough to render a search-result card and open
/// the document preview (`DocumentIdentifier` = `collection_dataset` + `file_hash`).
#[derive(Debug, Clone, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct ChatDocRef {
    pub collection_dataset: String,
    pub file_hash: String,
    #[serde(default)]
    pub collectionname: String,
    #[serde(default)]
    pub path: String,
    #[serde(default)]
    pub page_id: Option<u32>,
    #[serde(default)]
    pub score: Option<f64>,
    #[serde(default)]
    pub snippet: String,
    /// Every dataset this document was found in, when it was found in more than one.
    ///
    /// A search returns one hit per PAGE, and the same bytes can be ingested into several
    /// collections, so a single document can arrive as a dozen rows. They are collapsed
    /// to one card and the datasets they came from are collected here; empty means the
    /// card's own `collection_dataset` is the whole story. Defaulted so rows stored
    /// before the field existed still deserialise.
    #[serde(default)]
    pub also_in: Vec<String>,
    /// The citation handle the agent was given for this document, `[D3]`. Empty for a
    /// document a search merely returned.
    ///
    /// It is what turns a pile of results into an argument: the handle appears in the
    /// answer's prose where the claim is made, and the reader can follow it to the
    /// document. Allocated per chat session, so a handle from the first turn still
    /// resolves in the ninth.
    #[serde(default)]
    pub handle: String,
    /// The span the agent quoted from this document.
    #[serde(default)]
    pub quote: String,
    /// What the agent says this document supports.
    #[serde(default)]
    pub why: String,
    /// The quoted span was found in the document's extracted text.
    ///
    /// Older stored citations can contain unverified quotes. New calls refuse them.
    #[serde(default)]
    pub quote_verified: bool,
    /// Why an unverified quote failed the check: `short`, `absent`, or
    /// `lookup_failed`. Empty when the quote verified, and empty on stored results
    /// that never recorded a reason, so a later reader does not invent one.
    ///
    /// These strings are written by `collection_search_server.citations`.
    #[serde(default)]
    pub quote_reason: String,
    /// The find query the card opens the document with. A citation card holds the
    /// `find_query` of its citation result. A search card holds the first query that
    /// matched the document, else the query of the call. Empty opens the document with
    /// no find query.
    #[serde(default)]
    pub find_query: String,
    /// The search term that led to a cited document.
    #[serde(default)]
    pub term: String,
    /// The matching passage from an earlier search result.
    #[serde(default)]
    pub search_snippet: String,
    /// The originating search route with this result selected, when traces identify it.
    #[serde(default)]
    pub search_route: String,
}

impl ChatDocRef {
    pub fn document_identifier(&self) -> DocumentIdentifier {
        DocumentIdentifier {
            collection_dataset: self.collection_dataset.clone(),
            file_hash: self.file_hash.clone(),
        }
    }

    /// Display title for a card: basename of `path`, or the file hash prefix.
    pub fn display_title(&self) -> String {
        if !self.path.is_empty() {
            self.path
                .rsplit('/')
                .next()
                .unwrap_or(self.path.as_str())
                .to_string()
        } else if self.file_hash.len() >= 12 {
            self.file_hash[..12].to_string()
        } else {
            self.file_hash.clone()
        }
    }

    /// The snippet as a card may render it: collapsed whitespace, clamped length.
    ///
    /// A hit's snippet is up to `SEARCH_SNIPPET_CHARS` (1200) of page text chosen by a
    /// search server, and one turn can return a dozen of them. Rendered whole, a single
    /// result put kilobytes into the transcript, and the worst offenders were exactly the
    /// results least worth reading, because extraction indexes an email attachment's
    /// base64 and an image's pixel rows as page text (`tasks/text_quality.py` now keeps
    /// those out of the *vector* index, but a keyword hit can still surface one, and a
    /// card must not depend on the pipeline having been perfect).
    ///
    /// This is a **display** clamp. The full text stays in the payload, and the document
    /// card links to the document itself, which is where reading it belongs.
    pub fn display_snippet(&self) -> String {
        clamp_display_text(&self.snippet, DOC_REF_SNIPPET_CHARS)
    }
}

/// The find text that a document card opens the viewer with.
///
/// A citation card stores its find text as one double-quoted phrase. The search engine
/// reads `?` as a one-character wildcard also inside a phrase, so a phrase that holds `?`
/// can miss the text that it was copied from.
///
/// One phrase is a trimmed text with two `"` characters, one at its start and one at its
/// end. For one phrase, the result is its words in double quotes, joined by one space. A
/// word is a run of letters, digits and `_`. A phrase without a word gives an empty text.
/// Any other text is a search query with its own operators and phrases, and it returns
/// unchanged. `phrase_query` in `collection_search_server/citations.py` writes new
/// citations with the same rule.
pub fn card_find_phrase(find_query: &str) -> String {
    let trimmed = find_query.trim();
    let one_phrase = trimmed.len() >= 2
        && trimmed.starts_with('"')
        && trimmed.ends_with('"')
        && trimmed.matches('"').count() == 2;
    if !one_phrase {
        return find_query.to_string();
    }
    let words: Vec<&str> = trimmed[1..trimmed.len() - 1]
        .split(|c: char| !(c.is_alphanumeric() || c == '_'))
        .filter(|word| !word.is_empty())
        .collect();
    if words.is_empty() {
        String::new()
    } else {
        format!("\"{}\"", words.join(" "))
    }
}

/// Longest snippet a chat document card renders inline.
pub const DOC_REF_SNIPPET_CHARS: usize = 400;

/// Collapse runs of whitespace and cut to `max_chars` **characters**, never bytes.
///
/// Byte-slicing a `&str` panics mid-codepoint, and this text is arbitrary extracted
/// content: page data, OCR output, whatever a parser produced. Romanian diacritics alone
/// are enough to land a cut inside a two-byte sequence.
pub fn clamp_display_text(text: &str, max_chars: usize) -> String {
    let flat = text.split_whitespace().collect::<Vec<_>>().join(" ");
    if flat.chars().count() <= max_chars {
        return flat;
    }
    let mut out: String = flat.chars().take(max_chars).collect();
    out.push('\u{2026}');
    out
}

#[derive(Debug, Clone, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct ChatMessageItem {
    pub seq: u32,
    pub role: ChatRole,
    pub content: String,
    /// Set for `Tool` entries.
    pub tool_name: String,
    /// JSON arguments the model passed to the tool (role = tool).
    #[serde(default)]
    pub tool_input: String,
    /// JSON result (role = tool). Broker pages and bounded web reads and citations stay complete.
    /// Other results are cut to [`TOOL_PAYLOAD_CHARS`].
    #[serde(default)]
    pub tool_output: String,
    /// JSON array of [`ChatDocRef`] this step surfaced.
    #[serde(default)]
    pub doc_refs: String,
    pub created_at: String,
    /// Millisecond creation time (RFC3339 with fractional seconds when available).
    #[serde(default)]
    pub created_ms: String,
    /// Wall time the agent took to produce this row. 0 for user turns.
    #[serde(default)]
    pub agent_duration_ms: u32,
    /// JSON array of one error per attempt the turn made, oldest first, including the
    /// attempt whose error is in `content` (role = error).
    #[serde(default)]
    pub retry_errors: String,
    /// Reasoning trace + pre-tool narration (role = assistant). Rendered behind a
    /// disclosure, never in the answer body.
    #[serde(default)]
    pub reasoning: String,
    /// Prompt tokens of the first model call of this turn: the system prompt, the tool
    /// schemas, the history and the question. The standing cost of the conversation, and
    /// what the next turn starts from. **0 means nothing counted it**, never "no tokens".
    #[serde(default)]
    pub context_tokens: u32,
    /// Largest prompt plus completion any single model call in this turn was billed for,
    /// across every round the nag loop added. An order of magnitude above
    /// `context_tokens` in a tool-using turn, because every tool result stays in the
    /// model-visible list while the turn runs. 0 means unknown.
    #[serde(default)]
    pub peak_context_tokens: u32,
    /// The model's context window as the catalog knew it when the turn ran, copied onto
    /// the row rather than joined at read time so a refreshed catalog cannot restate the
    /// past. **0 means the provider never said**: render unknown, never a percentage.
    #[serde(default)]
    pub context_window: u32,
    /// Transient, never stored: true on entries synthesised from the in-flight stream
    /// (`chat_message_stream`) rather than read from `chat_messages`. The transcript
    /// renders these with a pending/running treatment instead of the finished one.
    #[serde(default)]
    pub streaming: bool,
    /// JSON metadata for citation status and available tools.
    #[serde(default)]
    pub usage_json: String,
    /// The references of a user row: the links that the person pasted, one for each
    /// `[Rn]` marker of `content` (`crate::links`).
    #[serde(default)]
    pub references: Vec<crate::links::ChatReference>,
    /// The user who sent the turn, for role user. Empty when the turn has no recorded sender.
    #[serde(default)]
    pub sender: String,
}

/// A token count at a glance: `857`, `1.2k`, `23k`, `1.3M`.
///
/// One decimal only where it carries information. `1.2k` and `1k` are different answers
/// to "how big is this conversation"; `23.4k` and `23k` are the same answer with extra
/// digits, and the second is faster to read next to three other numbers.
pub fn compact_tokens(n: u32) -> String {
    match n {
        0..=999 => n.to_string(),
        1_000..=9_999 => format!("{:.1}k", n as f64 / 1000.0),
        10_000..=999_999 => format!("{}k", n / 1000),
        _ => format!("{:.1}M", n as f64 / 1_000_000.0),
    }
}

impl ChatMessageItem {
    /// The stored follow-up prompts of the completed answer: one to three non-empty prompts.
    /// The model can give fewer than three, and each one it gives is shown.
    pub fn follow_up_prompts(&self) -> Vec<String> {
        let value = serde_json::from_str::<serde_json::Value>(&self.usage_json).unwrap_or_default();
        value.get("follow_up_prompts").and_then(|value| value.as_array())
            .map(|items| items.iter().filter_map(|item| item.as_str())
                .filter(|prompt| !prompt.trim().is_empty()).map(str::to_string).take(3).collect())
            .unwrap_or_default()
    }

    /// The report of an answer row: the workspace file version of its turn, or `None`.
    pub fn report_ref(&self) -> Option<ReportRef> {
        if self.role != ChatRole::Assistant {
            return None;
        }
        serde_json::from_str::<serde_json::Value>(&self.usage_json)
            .ok()
            .and_then(|usage| usage.get("report").cloned())
            .and_then(|report| serde_json::from_value::<ReportRef>(report).ok())
            .filter(|report| !report.name.is_empty() && report.version > 0)
    }

    /// Every file version that the turn of this row delivered, in the order of first
    /// delivery: the `reports` list of the row metadata, else the single `report` of an
    /// older answer row. An answer row and the ending row of a stopped or failed turn carry
    /// it. Each entry opens its own pinned version.
    pub fn report_refs(&self) -> Vec<ReportRef> {
        if !matches!(self.role, ChatRole::Assistant | ChatRole::Error) {
            return Vec::new();
        }
        let Ok(usage) = serde_json::from_str::<serde_json::Value>(&self.usage_json) else {
            return Vec::new();
        };
        let listed: Vec<ReportRef> = usage
            .get("reports")
            .and_then(|items| items.as_array())
            .map(|items| {
                items
                    .iter()
                    .filter_map(|item| serde_json::from_value::<ReportRef>(item.clone()).ok())
                    .filter(|report| !report.name.is_empty() && report.version > 0)
                    .collect()
            })
            .unwrap_or_default();
        if !listed.is_empty() {
            return listed;
        }
        usage
            .get("report")
            .cloned()
            .and_then(|report| serde_json::from_value::<ReportRef>(report).ok())
            .filter(|report| !report.name.is_empty() && report.version > 0)
            .into_iter()
            .collect()
    }

    /// The images that the agent model received after this tool result.
    pub fn image_refs(&self) -> Vec<ChatImageRef> {
        self.stored_images("image_refs")
    }

    /// The page screenshots that the result kept for the person and did not send to the
    /// model (`model_images` `on_demand`).
    pub fn capture_refs(&self) -> Vec<ChatImageRef> {
        self.stored_images("capture_refs")
    }

    /// Every image of this tool result for the person: the images that the model received,
    /// then the kept screenshots, each source once. An image in both lists counts as sent.
    pub fn shown_images(&self) -> Vec<ShownImage> {
        let mut shown: Vec<ShownImage> = Vec::new();
        let lists = [(self.image_refs(), true), (self.capture_refs(), false)];
        for (refs, sent_to_model) in lists {
            for image in refs {
                let key = image.source_key();
                if key.is_some() && shown.iter().any(|s| s.image.source_key() == key) {
                    continue;
                }
                shown.push(ShownImage { image, sent_to_model });
            }
        }
        shown
    }

    fn stored_images(&self, field: &str) -> Vec<ChatImageRef> {
        if self.role != ChatRole::Tool {
            return Vec::new();
        }
        serde_json::from_str::<serde_json::Value>(&self.usage_json)
            .ok()
            .and_then(|usage| usage.get(field).cloned())
            .and_then(|refs| serde_json::from_value(refs).ok())
            .unwrap_or_default()
    }

    /// The label of a tool row that the model did not request in its own reply: a call that a
    /// chat check started (`origin` `policy`), or a call that repeats an identical call of
    /// the same reply and shows that call's result (`shared_from`).
    pub fn call_origin_label(&self) -> Option<&'static str> {
        if self.role != ChatRole::Tool {
            return None;
        }
        let usage: serde_json::Value = serde_json::from_str(&self.usage_json).ok()?;
        if usage.get("origin").and_then(|v| v.as_str()) == Some("policy") {
            Some("A chat check started this call.")
        } else if usage.get("shared_from").and_then(|v| v.as_str()).is_some_and(|v| !v.is_empty()) {
            Some("This call repeats an identical call of the same step and shows its result.")
        } else {
            None
        }
    }

    /// Return the stored citation status and available tools below an answer.
    pub fn answer_status_line(&self) -> Option<String> {
        if self.streaming || self.role != ChatRole::Assistant {
            return None;
        }
        let usage: serde_json::Value = serde_json::from_str(&self.usage_json).ok()?;
        let scope = match usage.get("tool_scope")?.as_str()? {
            "documents_only" => "The run uses documents only.",
            "documents_and_web" => "The run uses documents and web.",
            _ => return None,
        };
        let report = usage.get("report").is_some();
        let status = match usage.get("citation_status").and_then(|v| v.as_str()) {
            Some("cited") if report => "The report includes source citations.",
            Some("cited") => "The answer includes source citations.",
            Some("missing") => "Some source citations are missing.",
            Some("invalid") => "Some document citations are invalid.",
            _ if report => "The report has no source citations.",
            _ => "The answer has no source citations.",
        };
        Some(format!("{status} {scope}"))
    }

    /// The one-line token footer for an answer, or `None` when nothing counted the turn.
    ///
    /// Both numbers, always. They answer different questions and differ by an order of
    /// magnitude: the peak is what a compaction trigger fires on, and the standing size
    /// is what a reader's intuition is about. Either one alone is confusing, whichever
    /// is chosen, a conversation that reads as 1.2k while its turns cost 23k looks
    /// free, and one that reads as 23k looks like it is about to fall over.
    ///
    /// The percentage appears only when the provider stated a window. **A model whose
    /// window is unknown says so**: a plausible denominator would make every percentage
    /// computed from it look measured, and the number that reads as measured is the one
    /// nobody checks.
    pub fn context_footer(&self) -> Option<String> {
        if self.context_tokens == 0 && self.peak_context_tokens == 0 {
            return None;
        }
        let now = compact_tokens(self.context_tokens);
        let peak = compact_tokens(self.peak_context_tokens);
        if self.context_window == 0 {
            return Some(format!(
                "now {now} · peak this turn {peak} · context window unknown"
            ));
        }
        let window = compact_tokens(self.context_window);
        let percent =
            (self.peak_context_tokens as u64 * 100 / self.context_window.max(1) as u64).min(999);
        Some(format!(
            "now {now} · peak this turn {peak} / {window} · {percent}%"
        ))
    }

    /// Parsed [`ChatDocRef`] list, or empty when the column is blank / invalid.
    pub fn parsed_doc_refs(&self) -> Vec<ChatDocRef> {
        if self.doc_refs.is_empty() {
            return Vec::new();
        }
        serde_json::from_str(&self.doc_refs).unwrap_or_default()
    }

    /// Errors from the attempts that preceded this one, oldest first.
    pub fn parsed_retry_errors(&self) -> Vec<String> {
        if self.retry_errors.is_empty() {
            return Vec::new();
        }
        serde_json::from_str(&self.retry_errors).unwrap_or_default()
    }
}

/// One agent turn currently running, for the admin "live chats" panel.
///
/// Read from Temporal, not from the website's memory: every turn is a workflow, so the
/// list is true across a website restart in both directions. It does not lose the turns
/// that were already running, and it does not keep listing the ones whose process died.
#[derive(Debug, Clone, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct LiveChatRun {
    /// The Temporal workflow id, the handle the kill button cancels.
    pub workflow_id: String,
    pub username: String,
    pub session_id: String,
    pub title: String,
    /// First ~200 chars of the message being answered.
    pub message_preview: String,
    pub internet_tools: bool,
    /// Milliseconds since this run started.
    pub running_ms: u64,
    /// RFC3339 start time.
    pub started_at: String,
}

/// One in-flight tool call, as far as the stream has reported it.
///
/// `seq` is the position the finished row will take in `chat_messages`, the streaming
/// writer assigns it when the tool starts, so a poll and a refresh order identically.
#[derive(Debug, Clone, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct StreamToolRow {
    pub seq: u32,
    /// 0-based order of this call within its turn.
    pub tool_call_index: u32,
    pub tool_name: String,
    /// Input summary while running, output summary once `done`.
    pub summary: String,
    /// False between the `tool_start` and `tool_result` events of the call. The card
    /// renders a running state.
    pub done: bool,
    /// How long this call has been running, in milliseconds, as of this poll.
    ///
    /// Computed server-side rather than from a start timestamp the client subtracts:
    /// this type is rendered by a component compiled into the server-side build too,
    /// where there is no browser clock, and a wrong-by-a-timezone counter is worse than
    /// none. Refreshing a page mid-tool-call used to restart the counter at 0. A
    /// two-minute browse read as having just begun, which is the opposite of the signal
    /// the counter exists to give.
    #[serde(default)]
    pub elapsed_ms: u32,
}

/// One model step of a turn that the transcript reads for its narration
/// (`api::chat::turn_narration`). The step is an `ai` row of `agent_run_messages`.
#[derive(Debug, Clone, PartialEq, Eq, Default, serde::Serialize, serde::Deserialize)]
pub struct NarrationStep {
    /// The thread and the index of the row, the identity of the step.
    pub thread_id: String,
    pub idx: u32,
    /// The text of the step. With calls, it is the narration fragment above the first call.
    pub text: String,
    /// The model's own reasoning of the step.
    pub reasoning: String,
    /// The transcript seqs of the step's calls, in call order. Empty for a step without calls.
    pub call_seqs: Vec<u32>,
    /// A step that a policy hook wrote, which is not a reply of the model.
    #[serde(default)]
    pub policy: bool,
}

/// The narration fragment shown above each call: the first call seq of each step with text
/// and calls, to its text. A fragment that the answer `answer` already holds (plan prose)
/// is left out, so no text shows twice.
pub fn narration_fragments(steps: &[NarrationStep], answer: &str) -> std::collections::HashMap<u32, String> {
    steps
        .iter()
        .filter(|step| !step.policy)
        .filter_map(|step| {
            let text = step.text.trim();
            let first = *step.call_seqs.first()?;
            (!text.is_empty() && !answer.contains(text)).then(|| (first, text.to_string()))
        })
        .collect()
}

/// `joined`, the reasoning of a round as the worker joins it (each step's reasoning and each
/// narration fragment, with blank lines between), without the narration fragments.
///
/// The parts are matched in step order at the start of the remaining text, so a fragment
/// is removed only at its own position, and a sentence of the reasoning that repeats a
/// fragment stays. A step that does not match at the current position is a step of an
/// earlier round, or plan prose, which the worker does not join. Text after the last
/// matched part, such as the reasoning of a step that still streams, stays.
pub fn reasoning_without_narration(joined: &str, steps: &[NarrationStep]) -> String {
    let mut rest = joined.trim_start();
    let mut kept: Vec<&str> = Vec::new();
    for step in steps.iter().filter(|step| !step.policy) {
        let parts = [(step.reasoning.trim(), false), (step.text.trim(), !step.call_seqs.is_empty())];
        for (part, narration) in parts {
            if part.is_empty() || !rest.starts_with(part) {
                continue;
            }
            if !narration {
                kept.push(part);
            }
            rest = rest[part.len()..].trim_start();
        }
    }
    if !rest.is_empty() {
        kept.push(rest);
    }
    kept.join("\n\n")
}

/// The turn currently being produced, reconstructed from `chat_message_stream`.
///
/// Read-path rules, and neither can be dropped: the stream table is read with `argMax`, never a
/// bare SELECT, or the visible text can shrink mid-stream; and a finished
/// `chat_messages` row always wins over a stream row at the same `seq`.
#[derive(Debug, Clone, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct StreamTurn {
    /// `seq` the assistant row will take once finalised.
    pub answer_seq: u32,
    /// Answer text so far (content after the last tool call; earlier narration is
    /// moved to `reasoning` as each tool starts, mirroring the agent's own rule).
    pub content: String,
    #[serde(default)]
    pub reasoning: String,
    #[serde(default)]
    pub tool_rows: Vec<StreamToolRow>,
    /// Version stamp: milliseconds of the newest stream row. The poll loop's change
    /// detection is built on it.
    pub updated_ms: i64,
    /// Server time when this poll assembled the turn. A live group uses it to keep its
    /// elapsed counter independent from the browser clock.
    #[serde(default)]
    pub server_now_ms: i64,
}

/// One poll of the tail of a transcript.
///
/// `messages` are finished rows with `seq > after_seq`. `stream` is the in-flight
/// turn, if any. `interrupted` means the rows of an open turn stopped advancing a stall
/// window ago, and no run of the turn waits for a model slot: render a marker, never a
/// spinner.
#[derive(Debug, Clone, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct ChatPollResult {
    pub messages: Vec<ChatMessageItem>,
    #[serde(default)]
    pub stream: Option<StreamTurn>,
    /// A turn is still being produced for this session. **This, not `stream`, is what
    /// says "keep polling".** A turn is registered before the agent is called and the
    /// first stream row only appears with the first event, so there is a window
    /// (often several seconds of model latency) where the turn is alive and `stream`
    /// is still `None`. A poller that stopped on `stream.is_none()` would abandon
    /// every turn in exactly that window.
    #[serde(default)]
    pub active: bool,
    /// The rows of the turn stopped advancing a stall window ago, and no run of the turn
    /// waits for a model slot. Never true together with `active`.
    #[serde(default)]
    pub interrupted: bool,
    /// The turn is active because a step of it waits in its Temporal task queue for a free
    /// slot, on a queue that a worker polls. The page shows a waiting line. `active` is
    /// true whenever this is true.
    #[serde(default)]
    pub queued: bool,
    /// What a queued turn waits for: `model` for a model slot, `tool` for a tool slot.
    /// Empty when `queued` is false.
    #[serde(default)]
    pub queued_for: String,
    /// Each citation handle issued in the conversation.
    #[serde(default)]
    pub run_cited_handles: Vec<String>,
    /// Each document identified by a stored citation handle.
    #[serde(default)]
    pub run_cited_refs: Vec<ChatDocRef>,
    /// Todo snapshots named by tool rows returned in this poll.
    #[serde(default)]
    pub todo_versions: Vec<TodoSnapshot>,
    /// The report versions that the answer rows of this poll name.
    #[serde(default)]
    pub reports: Vec<WorkspaceVersion>,
    /// Opaque change-detection token: the client echoes it back on the next poll, and
    /// the server returns early when the current state produces a different one.
    pub sig: String,
}

/// Result of [`send_message`](crate::api::chat) / the matching server function.
///
/// When `retry_after_seconds` is `Some`, the rate limiter refused the turn and
/// `messages` is unchanged (nothing was written). The composer shows "try again in N s".
///
/// With streaming chat, `messages` is the trajectory *so far*. The turn itself runs in
/// a spawned task and the client follows it through `chat_poll`.
#[derive(Debug, Clone, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct ChatSendResult {
    pub messages: Vec<ChatMessageItem>,
    #[serde(default)]
    pub retry_after_seconds: Option<u64>,
}

/// A session plus its full trajectory.
#[derive(Debug, Clone, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct ChatSessionDetail {
    pub session: ChatSessionItem,
    pub messages: Vec<ChatMessageItem>,
    /// The collections that the reader and the group of the chat can both read, which is
    /// what the collection picker offers.
    /// Resolved fresh on every load, so a revoked permission disappears from the picker
    /// even in an old conversation.
    pub available_collections: Vec<String>,
    /// The in-flight turn, when the page is (re)loaded mid-answer. A refresh shows
    /// exactly what a poller sees.
    #[serde(default)]
    pub stream: Option<StreamTurn>,
    /// A turn is in flight for this session: the page resumes polling on load. See
    /// [`ChatPollResult::active`] for why this is separate from `stream`.
    #[serde(default)]
    pub active: bool,
    /// See [`ChatPollResult::interrupted`].
    #[serde(default)]
    pub interrupted: bool,
    /// A step of the turn waits for a free slot. See [`ChatPollResult::queued`].
    #[serde(default)]
    pub queued: bool,
    /// See [`ChatPollResult::queued_for`].
    #[serde(default)]
    pub queued_for: String,
    /// See [`ChatPollResult::run_cited_handles`].
    #[serde(default)]
    pub run_cited_handles: Vec<String>,
    /// See [`ChatPollResult::run_cited_refs`].
    #[serde(default)]
    pub run_cited_refs: Vec<ChatDocRef>,
    /// The lead todo snapshots named by this transcript's todo writes.
    #[serde(default)]
    pub todo_versions: Vec<TodoSnapshot>,
    /// The report versions that the answer rows of this transcript name.
    #[serde(default)]
    pub reports: Vec<WorkspaceVersion>,
}

/// One delivered workspace file version of a turn. The worker stores the last file that the
/// turn wrote or changed as `report`, the file that the answer shows, and every delivered
/// file as `reports`. Extra fields of a `reports` entry, such as its citation handles, are
/// ignored here.
#[derive(Debug, Clone, PartialEq, Eq, Hash, serde::Serialize, serde::Deserialize)]
pub struct ReportRef {
    pub name: String,
    pub version: u32,
}

/// One file of a conversation workspace: its name, its current version, its length in
/// characters and the time of that version.
#[derive(Debug, Clone, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct WorkspaceFile {
    pub name: String,
    pub version: u32,
    pub chars: u32,
    pub updated_at: String,
}

/// One stored version of a workspace file. A version never changes.
#[derive(Debug, Clone, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct WorkspaceVersion {
    pub name: String,
    pub version: u32,
    pub content: String,
    pub created_at: String,
}

/// One stored version of the conversation's todo list.
#[derive(Debug, Clone, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct TodoSnapshot {
    pub version: u32,
    pub goal: String,
    #[serde(default)]
    pub items: Vec<TodoItemView>,
}

/// One todo item as the transcript renders it. `status` is the stored status, and
/// [`crate::chat_todos::display_status`] reads it as pending or done. `note` is the
/// completion reason of a done item. `replaces_id` names the item that this item
/// replaces, and an older snapshot has none.
#[derive(Debug, Clone, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct TodoItemView {
    pub id: String,
    pub text: String,
    pub status: String,
    #[serde(default)]
    pub note: String,
    #[serde(default)]
    pub replaces_id: String,
}

/// Maximum length of one user message. Guards the agent's context window and keeps a
/// pasted document out of the chat table (that is what the collections are for).
pub const MAX_MESSAGE_CHARS: usize = 8_000;

/// How many characters of the first user message become the session title fallback.
pub const TITLE_CHARS: usize = 60;

/// Cap on `tool_output` (and a soft cap on `tool_input`) stored in `chat_messages`, for
/// every tool result **except** a broker result page (see [`is_canonical_page`]), which
/// is already sized to its own budget and is stored and read whole. A `search_collections`
/// result set with long snippets is large; this table is read on every page load. Sized
/// for the richer web_search payload, the search-detail artifact absorbs anything bigger.
pub const TOOL_PAYLOAD_CHARS: usize = 24_000;

/// True when `text` is a broker result page whose canonical re-serialization (sorted
/// keys, compact separators) reproduces `text` byte for byte. A page is an object with a
/// list under `items` or the `budget_exhausted` error.
///
/// Mirrors `agent_common.result_pages.is_canonical_page` and
/// `tasks.P_agent.trajectory.is_canonical_page` on the Python side. `serde_json::Value`'s
/// object is a `BTreeMap`, not an `IndexMap` (`preserve_order` is not enabled anywhere in
/// this workspace's `Cargo.lock`, confirmed by the absence of an `indexmap` dependency on
/// `serde_json` there), so `serde_json::to_string` already sorts keys, and its default
/// formatting is already compact. That is what makes this comparison exact rather than
/// approximate: `serde_json::to_string(&value)` is the same canonical form Python's
/// `json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))` builds,
/// non-ASCII characters left unescaped on both sides.
pub fn is_canonical_page(text: &str) -> bool {
    let Ok(value) = serde_json::from_str::<serde_json::Value>(text) else {
        return false;
    };
    let Some(obj) = value.as_object() else {
        return false;
    };
    let is_page = obj.get("items").is_some_and(|items| items.is_array())
        || obj.get("error").and_then(|v| v.as_str()) == Some("budget_exhausted");
    if !is_page {
        return false;
    }
    matches!(serde_json::to_string(&value), Ok(rendered) if rendered == text)
}

/// The text that the worker once added to the end of an answer after a compaction. Stored
/// answers keep it. The website removes it when it reads them, because it confused users.
pub const OLD_SUMMARY_NOTICE: &str = "\n\n---\n\n*This turn grew past the model's context window, so its earlier steps were \
summarised before the answer was written. Every step is unchanged above, and every \
citation still points at the document it was made from.*";

/// `content` without the old compaction notice at its end.
pub fn without_summary_notice(content: String) -> String {
    match content.strip_suffix(OLD_SUMMARY_NOTICE) {
        Some(rest) => rest.to_string(),
        None => content,
    }
}

#[cfg(test)]
mod summary_notice_tests {
    use super::*;

    #[test]
    fn the_old_compaction_notice_leaves_a_stored_answer() {
        assert_eq!(without_summary_notice(format!("Done.{OLD_SUMMARY_NOTICE}")), "Done.");
        assert_eq!(without_summary_notice("Done.".into()), "Done.");
        assert!(OLD_SUMMARY_NOTICE.contains("context window, so its earlier steps were summarised before"));
    }
}

/// Derive a session title from its first user message.
pub fn title_from_message(message: &str) -> String {
    let flat: String = message.split_whitespace().collect::<Vec<_>>().join(" ");
    if flat.is_empty() {
        return "New chat".to_string();
    }
    if flat.chars().count() <= TITLE_CHARS {
        return flat;
    }
    format!("{}\u{2026}", flat.chars().take(TITLE_CHARS).collect::<String>())
}

/// Prefix a rate-limit refusal carries through the server-function boundary.
///
/// The typed [`crate::chat_types::rate_limited_seconds`] pair is the whole contract: a
/// rate limit is not a broken connection, and a client that cannot tell the two apart
/// declares the chat lost while the turn is still running.
pub const RATE_LIMITED_PREFIX: &str = "rate_limited:";

/// The retry-after seconds in a rate-limit error, or `None` if it is a different error.
///
/// Searches rather than matching a prefix: by the time the browser sees it the message has
/// been through `ServerFnError`, which is free to wrap it in prose. Anything this does not
/// recognise is a real error and must stay one, silently treating an unknown failure as
/// "wait and retry" is how a dead backend looks like a slow one forever.
pub fn rate_limited_seconds(message: &str) -> Option<u64> {
    let at = message.find(RATE_LIMITED_PREFIX)? + RATE_LIMITED_PREFIX.len();
    let digits: String = message[at..]
        .trim_start()
        .chars()
        .take_while(char::is_ascii_digit)
        .collect();
    digits.parse().ok()
}

/// Truncate a text payload for storage, by cutting it off.
///
/// For anything that is **not** a JSON document. A tool result is one. Use
/// [`truncate_tool_payload`], which keeps it parseable.
pub fn truncate_payload(text: &str, max_chars: usize) -> String {
    if text.chars().count() <= max_chars {
        return text.to_string();
    }
    format!("{}\u{2026}", text.chars().take(max_chars).collect::<String>())
}

/// Headroom left for the `"truncated": true` markers before they are added.
const TRUNCATION_MARK_RESERVE: usize = 64;

/// Below this a string is not worth clipping. The quotes and key cost nearly as much.
const MIN_CLIPPABLE_STRING: usize = 80;

/// Fit a tool result into `max_chars` **without breaking its JSON**.
///
/// Byte-chopping a serialised document at a character count leaves a `{` with no `}`, and
/// everything downstream then treats a recorded result as an absent one: the card parsed
/// nothing, fell through to `tool_content == None`, and told the user "the result payload
/// was not recorded" about data sitting in the row it was reading. Truncating a document
/// is a thing you do *inside* it.
///
/// So: drop whole elements off the biggest array (the result list, almost always), mark the
/// object that owned it with `"truncated": true`, and only clip long strings if dropping
/// alone cannot get there. A payload that is not JSON at all (or that is one enormous
/// scalar with nothing to drop) falls back to [`truncate_payload`]; the cards render the
/// raw bytes in that case rather than claiming there was nothing to render.
pub fn truncate_tool_payload(text: &str, max_chars: usize) -> String {
    if is_canonical_page(text) {
        // A broker page is already sized to its own budget. Cutting it here, by the
        // fixed-point rule `is_canonical_page` checks, would produce bytes the broker
        // never built, which breaks the test a reader uses to recognise a page.
        return text.to_string();
    }
    if text.chars().count() <= max_chars {
        return text.to_string();
    }
    let Ok(mut value) = serde_json::from_str::<serde_json::Value>(text) else {
        return truncate_payload(text, max_chars);
    };

    let target = max_chars.saturating_sub(TRUNCATION_MARK_RESERVE);
    let mut marked: Vec<String> = Vec::new();
    shrink_to_fit(&mut value, target, &mut marked);
    for pointer in &marked {
        if let Some(serde_json::Value::Object(map)) = value.pointer_mut(pointer) {
            map.insert("truncated".to_string(), serde_json::Value::Bool(true));
        }
    }

    let out = serde_json::to_string(&value).unwrap_or_default();
    if out.chars().count() <= max_chars && !out.is_empty() {
        return out;
    }
    // The markers themselves pushed it back over, or the document has nothing left to
    // give. Cutting the text is the last resort it always was, but now a rare one.
    truncate_payload(text, max_chars)
}

fn json_len(v: &serde_json::Value) -> usize {
    serde_json::to_string(v).map(|s| s.chars().count()).unwrap_or(usize::MAX)
}

/// JSON Pointer segment escaping (RFC 6901).
fn escape_pointer(key: &str) -> String {
    key.replace('~', "~0").replace('/', "~1")
}

/// Every array in the document with something to give, as (pointer, serialised size).
fn collect_arrays(v: &serde_json::Value, at: &str, out: &mut Vec<(String, usize)>) {
    match v {
        serde_json::Value::Array(items) => {
            if !items.is_empty() && !items.iter().all(serde_json::Value::is_string) {
                out.push((at.to_string(), json_len(v)));
            }
            for (i, item) in items.iter().enumerate() {
                collect_arrays(item, &format!("{at}/{i}"), out);
            }
        }
        serde_json::Value::Object(map) => {
            for (k, item) in map {
                collect_arrays(item, &format!("{at}/{}", escape_pointer(k)), out);
            }
        }
        _ => {}
    }
}

/// Every string long enough to be worth clipping, as (pointer, length in chars).
fn collect_strings(v: &serde_json::Value, at: &str, out: &mut Vec<(String, usize)>) {
    match v {
        serde_json::Value::String(s) => {
            let n = s.chars().count();
            if n > MIN_CLIPPABLE_STRING {
                out.push((at.to_string(), n));
            }
        }
        serde_json::Value::Array(items) => {
            for (i, item) in items.iter().enumerate() {
                collect_strings(item, &format!("{at}/{i}"), out);
            }
        }
        serde_json::Value::Object(map) => {
            for (k, item) in map {
                collect_strings(item, &format!("{at}/{}", escape_pointer(k)), out);
            }
        }
        _ => {}
    }
}

/// The pointer to whatever contains the node at `pointer`, or `None` for the root.
fn parent_pointer(pointer: &str) -> Option<String> {
    let cut = pointer.rfind('/')?;
    Some(pointer[..cut].to_string())
}

/// Reduce `value` until it serialises to at most `target` chars.
///
/// Arrays first and biggest-first: dropping the tail of a result list costs the reader the
/// results they were least likely to read, while clipping strings costs every result a
/// little. Strings are the fallback for a document whose bulk is one long field.
fn shrink_to_fit(value: &mut serde_json::Value, target: usize, marked: &mut Vec<String>) {
    while json_len(value) > target {
        let mut arrays = Vec::new();
        collect_arrays(value, "", &mut arrays);
        arrays.sort_by_key(|(_, size)| std::cmp::Reverse(*size));
        let Some((pointer, _)) = arrays.into_iter().next() else {
            break;
        };
        let over = json_len(value).saturating_sub(target);
        let Some(serde_json::Value::Array(items)) = value.pointer_mut(&pointer) else {
            break;
        };
        // Pop by measured size rather than one-at-a-time-then-reserialise: a hundred
        // results would otherwise mean a hundred serialisations of the whole document.
        let mut freed = 0usize;
        while !items.is_empty() && freed <= over {
            let dropped = items.pop().unwrap_or(serde_json::Value::Null);
            freed += json_len(&dropped) + 1;
        }
        let owner = parent_pointer(&pointer).unwrap_or_default();
        if !marked.contains(&owner) {
            marked.push(owner);
        }
    }

    // Every array is empty and it still does not fit: the bulk is in the strings.
    while json_len(value) > target {
        let mut strings = Vec::new();
        collect_strings(value, "", &mut strings);
        strings.sort_by_key(|(_, len)| std::cmp::Reverse(*len));
        let Some((pointer, len)) = strings.into_iter().next() else {
            return;
        };
        let Some(serde_json::Value::String(s)) = value.pointer_mut(&pointer) else {
            return;
        };
        let keep = (len / 2).max(MIN_CLIPPABLE_STRING / 2);
        *s = format!("{}\u{2026}", s.chars().take(keep).collect::<String>());
        if let Some(owner) = parent_pointer(&pointer) {
            if !marked.contains(&owner) {
                marked.push(owner);
            }
        }
    }
}

/// Pull document references out of a completed tool call's name + input + output JSON.
///
/// Observed shapes (LangGraph tool events):
/// - start: `{"input": {…}}`
/// - end:   `{"output": {"content": …, "type": "tool", "name": "…", "tool_call_id": "…"}, …}`
///
/// `search_collections` content is a result page whose `items` are the search rows, or
/// `{"results":[…]}` in a transcript written before the page broker.
/// `read_documents` and `list_document_entities` content is a result page whose `items`
/// are the document objects, or `{"documents":[…]}` in a transcript written before the
/// page broker. `get_document_text` / `show_document` content is a single
/// document object. Unknown tools are scanned for document-shaped objects generically.
///
/// **The single-document arms stay even though those call shapes are retired.** No live
/// call produces one any more, but transcripts written before the batch form still hold
/// their rows, and a card that cannot render an old row destroys the record this whole
/// design was reasoned from.
pub fn extract_doc_refs(tool_name: &str, tool_output_json: &str) -> Vec<ChatDocRef> {
    extract_doc_refs_with_query(tool_name, tool_output_json, "")
}

/// [`extract_doc_refs`] with the query of the call. A search card with no matched query
/// of its own opens its document at `query`. Mirrors `extract_doc_refs` in
/// `main_services/processing/tasks/P_agent/trajectory.py`.
pub fn extract_doc_refs_with_query(tool_name: &str, tool_output_json: &str, query: &str) -> Vec<ChatDocRef> {
    let mut refs = extract_doc_refs_from_output(tool_name, tool_output_json);
    if !query.is_empty() && matches!(tool_name, "search_collections" | "search_passages") {
        for doc in refs.iter_mut().filter(|doc| doc.find_query.is_empty()) {
            doc.find_query = query.to_string();
        }
    }
    refs
}

/// Preserve a search row's query association when one call contains several queries.
pub fn extract_doc_refs_with_queries(tool_name: &str, output: &str, queries: &[String]) -> Vec<ChatDocRef> {
    fn matched(value: &serde_json::Value, doc: &ChatDocRef, queries: &[String], depth: usize) -> Option<String> {
        if depth > 8 { return None; }
        match value {
            serde_json::Value::String(text) => serde_json::from_str::<serde_json::Value>(text).ok()
                .and_then(|value| matched(&value, doc, queries, depth + 1)),
            serde_json::Value::Array(items) => items.iter().find_map(|item| matched(item, doc, queries, depth + 1)),
            serde_json::Value::Object(fields) => {
                let hash = fields.get("file_hash").and_then(|v| v.as_str()).unwrap_or_default();
                let snippet = fields.get("snippet").and_then(|v| v.as_str()).unwrap_or_default();
                if !hash.is_empty() && (hash.starts_with(&doc.file_hash) || doc.file_hash.starts_with(hash))
                    && snippet == doc.snippet
                {
                    return fields.get("matched_queries").and_then(|v| v.get(0)).and_then(|v| v.as_str()).map(str::to_string)
                        .or_else(|| fields.get("q").and_then(|v| v.get(0)).and_then(|v| v.as_u64())
                            .and_then(|index| queries.get(index as usize)).cloned())
                        .or_else(|| (queries.len() == 1).then(|| queries[0].clone()));
                }
                fields.values().find_map(|value| matched(value, doc, queries, depth + 1))
            }
            _ => None,
        }
    }
    let mut refs = extract_doc_refs_from_output(tool_name, output);
    if let Ok(value) = serde_json::from_str::<serde_json::Value>(output) {
        for doc in refs.iter_mut().filter(|doc| doc.find_query.is_empty()) {
            doc.find_query = matched(&value, doc, queries, 0).unwrap_or_default();
        }
    }
    refs
}

fn extract_doc_refs_from_output(tool_name: &str, tool_output_json: &str) -> Vec<ChatDocRef> {
    let Ok(root) = serde_json::from_str::<serde_json::Value>(tool_output_json) else {
        return Vec::new();
    };
    let content = root
        .get("output")
        .and_then(|o| o.get("content"))
        .or_else(|| root.get("content"))
        .unwrap_or(&root);
    // A broker result page reaches the transcript as its canonical JSON text.
    let parsed = content.as_str().and_then(|text| serde_json::from_str::<serde_json::Value>(text).ok());
    let content = parsed.as_ref().unwrap_or(content);

    match tool_name {
        "search_collections" => extract_from_search_results(content),
        "read_documents" | "list_document_entities" => extract_from_document_list(content),
        "cite_documents" => extract_from_citations(content),
        _ => {
            // Generic: walk for document-shaped objects (have file_hash + a dataset key).
            let mut out = Vec::new();
            collect_document_shaped(content, &mut out);
            out
        }
    }
}

/// The documents the agent put forward as evidence, in handle order.
///
/// Not collapsed the way search results are. A citation is a statement the agent made,
/// and two citations of one document with different quotes are two statements. The
/// handle table already guarantees they share a handle, so they render as one entry in
/// the Sources strip and keep both quotes.
fn extract_from_citations(content: &serde_json::Value) -> Vec<ChatDocRef> {
    let citations = content
        .get("citations")
        .and_then(|v| v.as_array())
        .cloned()
        .unwrap_or_default();
    let mut out: Vec<ChatDocRef> = Vec::new();
    for value in &citations {
        let Some(mut doc) = doc_ref_from_value(value) else {
            continue;
        };
        doc.handle = value.get("handle").and_then(|v| v.as_str()).unwrap_or("").to_string();
        doc.quote = value.get("quote").and_then(|v| v.as_str()).unwrap_or("").to_string();
        doc.why = value.get("why").and_then(|v| v.as_str()).unwrap_or("").to_string();
        doc.quote_verified =
            value.get("quote_verified").and_then(|v| v.as_bool()).unwrap_or(false);
        doc.quote_reason =
            value.get("quote_reason").and_then(|v| v.as_str()).unwrap_or("").to_string();
        doc.find_query = value.get("find_query").and_then(|v| v.as_str()).unwrap_or("").to_string();
        if !doc.quote_verified {
            if let Some(candidate) = value.get("candidate").and_then(|candidate| candidate.get("text")).and_then(|v| v.as_str()).filter(|text| !text.is_empty()) {
                doc.snippet = candidate.to_string();
                let phrase = candidate.replace('"', " ").split_whitespace().take(16).collect::<Vec<_>>().join(" ");
                doc.find_query = format!("\"{phrase}\"");
            }
        }
        // The snippet slot carries the quote, so the card shows what was cited rather
        // than an unrelated passage of the same file.
        if doc.snippet.is_empty() {
            doc.snippet = doc.quote.clone();
        }
        out.push(doc);
    }
    out
}

/// One entry per document across every citation in a turn, in handle order.
///
/// De-duplicated WITHIN this group and never across groups: a search card and a citation
/// card for the same document are two different statements about it, and collapsing them
/// would hide that the agent chose one of the things it found.
pub fn merge_citations(refs: Vec<ChatDocRef>) -> Vec<ChatDocRef> {
    let mut order: Vec<String> = Vec::new();
    let mut best: std::collections::HashMap<String, ChatDocRef> = std::collections::HashMap::new();
    for item in refs {
        let key = format!("{}\u{1f}{}", item.collection_dataset, item.file_hash);
        match best.get_mut(&key) {
            None => {
                order.push(key.clone());
                best.insert(key, item);
            }
            Some(kept) => {
                // A verified quote outranks an unverified one for the same document: the
                // reader should see the strongest form of the claim that was made.
                if item.quote_verified && !kept.quote_verified {
                    *kept = item;
                }
            }
        }
    }
    let mut merged: Vec<ChatDocRef> =
        order.into_iter().filter_map(|key| best.remove(&key)).collect();
    // Handle order, not arrival order: `[D1]` before `[D2]` is the only ordering a reader
    // following a handle out of the prose can predict. Handle-less entries sort last.
    merged.sort_by_key(|doc| (handle_number(&doc.handle).unwrap_or(u32::MAX), doc.handle.clone()));
    merged
}

/// Every handle that the given `cite_documents` results issued, in first-seen order.
///
/// Parses each result with the rule of [`extract_doc_refs`], so a handle counts only when
/// the transcript would render a card for its document. The backend passes the tool
/// results stored in the session's run threads.
pub fn citation_handles<'a>(outputs: impl IntoIterator<Item = &'a str>) -> Vec<String> {
    let mut handles: Vec<String> = Vec::new();
    for output in outputs {
        for doc in extract_doc_refs("cite_documents", output) {
            if !doc.handle.is_empty() && !handles.contains(&doc.handle) {
                handles.push(doc.handle);
            }
        }
    }
    handles
}

/// The host receipts of one citation tool called from a JavaScript program.
pub fn code_citation_outputs(output: &str, tool: &str) -> Vec<String> {
    let Ok(value) = serde_json::from_str::<serde_json::Value>(output) else { return Vec::new(); };
    let Some(receipts) = value.get("receipts").and_then(|v| v.as_array()) else { return Vec::new(); };
    receipts.iter()
        .filter(|receipt| receipt.get("tool").and_then(|v| v.as_str()) == Some(tool)
            && receipt.get("status").and_then(|v| v.as_str()) == Some("ok"))
        .map(|receipt| receipt.to_string())
        .collect()
}

/// The first document that a `cite_documents` result gave each handle, in first-seen order.
pub fn citation_refs<'a>(outputs: impl IntoIterator<Item = &'a str>) -> Vec<ChatDocRef> {
    let mut refs: Vec<ChatDocRef> = Vec::new();
    for output in outputs {
        for doc in extract_doc_refs("cite_documents", output) {
            if !doc.handle.is_empty() && !refs.iter().any(|r| r.handle == doc.handle) {
                refs.push(doc);
            }
        }
    }
    refs
}

/// The number inside a `[Dn]` handle, or `None` when the string is not one.
pub fn handle_number(handle: &str) -> Option<u32> {
    handle
        .strip_prefix("[D")
        .and_then(|rest| rest.strip_suffix(']'))
        .and_then(|digits| digits.parse().ok())
}

/// A batch read's documents, one card each.
///
/// Collapsed the same way search results are: `read_documents` de-duplicates its input,
/// but a transcript row written before it did (or one where two entries named the same
/// document through different argument shapes) must still render as one card.
/// **A row with no `documents` array is an old single-document row**, not an empty result.
/// every such row in a stored transcript would otherwise render as nothing at all.
fn extract_from_document_list(content: &serde_json::Value) -> Vec<ChatDocRef> {
    let documents = result_page_items(content).or_else(|| content.get("documents").and_then(|v| v.as_array()));
    let Some(documents) = documents else {
        return Vec::new();
    };
    collapse_by_document(documents.iter().filter_map(doc_ref_from_value).collect())
}

/// The units of a broker result page, or `None` for content that is not a result page.
///
/// A result page stores its units under `items` and has no `kind`.
pub fn result_page_items(content: &serde_json::Value) -> Option<&Vec<serde_json::Value>> {
    match content.get("kind") {
        None => {}
        Some(_) => return None,
    }
    content.get("items").and_then(|items| items.as_array())
}

fn extract_from_search_results(content: &serde_json::Value) -> Vec<ChatDocRef> {
    let results = result_page_items(content)
        .or_else(|| content.get("results").and_then(|v| v.as_array()))
        .cloned()
        .unwrap_or_default();
    collapse_by_document(results.iter().filter_map(doc_ref_from_value).collect())
}

/// One card per document, however many rows the tool returned for it.
///
/// `search_collections` answers with one hit per PAGE: `page_id` is part of the search
/// server's own dedup key, deliberately, because two pages of one document are two pieces
/// of evidence, and the same bytes can also be ingested into more than one collection. A
/// reader wants neither of those as repetition: the transcript showed the same title three
/// times over, and the disclosure counted page-hits while calling them "documents".
///
/// Rows are keyed on `file_hash` alone, so the cross-collection case collapses too, and
/// the surviving row is the best-scoring one, which is the same argument the search
/// server's fusion step makes for keeping the nearest chunk's snippet rather than the last one.
/// Input order is otherwise preserved, because it is rank order.
fn collapse_by_document(refs: Vec<ChatDocRef>) -> Vec<ChatDocRef> {
    let mut order: Vec<String> = Vec::new();
    let mut best: std::collections::HashMap<String, ChatDocRef> = std::collections::HashMap::new();
    for item in refs {
        match best.get_mut(&item.file_hash) {
            None => {
                order.push(item.file_hash.clone());
                best.insert(item.file_hash.clone(), item);
            }
            Some(kept) => {
                if !item.collection_dataset.is_empty()
                    && item.collection_dataset != kept.collection_dataset
                    && !kept.also_in.contains(&item.collection_dataset)
                {
                    kept.also_in.push(item.collection_dataset.clone());
                }
                // A missing score sorts below any score rather than winning by accident.
                if item.score.unwrap_or(f64::MIN) > kept.score.unwrap_or(f64::MIN) {
                    let also_in = std::mem::take(&mut kept.also_in);
                    let previous = kept.collection_dataset.clone();
                    *kept = item;
                    kept.also_in = also_in;
                    if !previous.is_empty()
                        && previous != kept.collection_dataset
                        && !kept.also_in.contains(&previous)
                    {
                        kept.also_in.push(previous);
                    }
                    kept.also_in.retain(|d| d != &kept.collection_dataset);
                }
            }
        }
    }
    order
        .into_iter()
        .filter_map(|hash| best.remove(&hash))
        .collect()
}

fn doc_ref_from_value(v: &serde_json::Value) -> Option<ChatDocRef> {
    let file_hash = v.get("file_hash")?.as_str()?.to_string();
    if file_hash.is_empty() {
        return None;
    }
    // `collection_dataset` (the DocumentIdentifier key), else the key composed from
    // `collectionname` and the short `dataset` name of a search row stored before the
    // rows named the key. Nothing is invented from `collectionname` alone, because a
    // wrong dataset id opens the wrong document. A document with no key is still
    // recorded, and the card renders it as not openable.
    let text = |key: &str| v.get(key).and_then(|x| x.as_str()).unwrap_or("");
    let collection_dataset = match (text("collection_dataset"), text("collectionname"), text("dataset")) {
        ("", collection, dataset) if !collection.is_empty() && !dataset.is_empty() => {
            crate::storage_tree::compose_collection_dataset(collection, dataset)
        }
        (key, _, _) => key.to_string(),
    };
    Some(ChatDocRef {
        collection_dataset,
        file_hash,
        collectionname: v
            .get("collectionname")
            .and_then(|x| x.as_str())
            .unwrap_or("")
            .to_string(),
        path: v.get("path").and_then(|x| x.as_str()).unwrap_or("").to_string(),
        page_id: v.get("page_id").and_then(|x| x.as_u64()).map(|n| n as u32),
        score: v.get("score").and_then(|x| x.as_f64()),
        snippet: v
            .get("snippet")
            .and_then(|x| x.as_str())
            .unwrap_or("")
            .to_string(),
        also_in: Vec::new(),
        handle: String::new(),
        quote: String::new(),
        why: String::new(),
        quote_verified: false,
        quote_reason: String::new(),
        term: v.get("term").and_then(|x| x.as_str()).unwrap_or("").to_string(),
        search_snippet: String::new(),
        search_route: String::new(),
        find_query: v
            .get("matched_queries")
            .and_then(|x| x.get(0))
            .and_then(|x| x.as_str())
            .unwrap_or("")
            .to_string(),
    })
}

fn collect_document_shaped(v: &serde_json::Value, out: &mut Vec<ChatDocRef>) {
    if let Some(r) = doc_ref_from_value(v) {
        out.push(r);
        return;
    }
    match v {
        serde_json::Value::Array(items) => {
            for item in items {
                collect_document_shaped(item, out);
            }
        }
        serde_json::Value::Object(map) => {
            for val in map.values() {
                collect_document_shaped(val, out);
            }
        }
        _ => {}
    }
}

#[cfg(test)]
mod tests {
    /// The cases of `SHARED_FIND_PHRASE_CASES` in
    /// `main_services/agents/collection_search_server/tests/test_citations.py`, and two
    /// search queries that only the website reads.
    #[test]
    fn a_card_find_phrase_holds_only_the_words_of_one_phrase() {
        let cases = [
            ("\"ethical issues this presents ? Rgds DP\"", "\"ethical issues this presents Rgds DP\""),
            ("\"Raptor's Health - Vince Kaminski\"", "\"Raptor s Health Vince Kaminski\""),
            ("\"jeff.dasovich@enron.com\"", "\"jeff dasovich enron com\""),
            ("\"???\"", ""),
            ("\"Köszönöm, példa?\"", "\"Köszönöm példa\""),
            ("budget OR forecast", "budget OR forecast"),
            ("\"a b\" OR \"c d\"", "\"a b\" OR \"c d\""),
        ];
        for (input, output) in cases {
            assert_eq!(super::card_find_phrase(input), output, "{input}");
        }
    }

    use super::*;

    #[test]
    fn search_query_indices_select_the_matching_query() {
        let output = r#"{"items":[{"collectionname":"c","file_hash":"0123456789abcdef","path":"/a","q":[1],"snippet":"second match"}]}"#;
        let queries = vec!["first".to_string(), "second".to_string()];
        let refs = extract_doc_refs_with_queries("search_collections", output, &queries);
        assert_eq!(refs[0].find_query, "second");
        let ambiguous = output.replace(",\"q\":[1]", "");
        let refs = extract_doc_refs_with_queries("search_collections", &ambiguous, &queries);
        assert!(refs[0].find_query.is_empty());
    }

    fn counted(context: u32, peak: u32, window: u32) -> ChatMessageItem {
        ChatMessageItem {
            seq: 1,
            role: ChatRole::Assistant,
            content: String::new(),
            tool_name: String::new(),
            tool_input: String::new(),
            tool_output: String::new(),
            doc_refs: String::new(),
            created_at: String::new(),
            created_ms: String::new(),
            agent_duration_ms: 0,
            retry_errors: String::new(),
            reasoning: String::new(),
            context_tokens: context,
            peak_context_tokens: peak,
            context_window: window,
            streaming: false,
            usage_json: String::new(),
            references: Vec::new(),
            sender: String::new(),
        }
    }

    #[test]
    fn follow_up_prompts_keep_one_to_three_non_empty_prompts() {
        let mut row = counted(0, 0, 0);
        for (stored, expected) in [
            (r#"{"follow_up_prompts":["A?","B?"]}"#, vec!["A?", "B?"]),
            (r#"{"follow_up_prompts":["A?"," ","C?","D?","E?"]}"#, vec!["A?", "C?", "D?"]),
            (r#"{"follow_up_prompts":[]}"#, vec![]),
            (r#"{}"#, vec![]),
        ] {
            row.usage_json = stored.into();
            assert_eq!(row.follow_up_prompts(), expected, "{stored}");
        }
    }

    #[test]
    fn answer_status_uses_stored_scope_and_stays_out_of_streaming_rows() {
        let mut row = counted(0, 0, 0);
        row.usage_json = r#"{"citation_status":"missing","tool_scope":"documents_and_web"}"#.into();
        assert_eq!(row.answer_status_line().unwrap(),
            "Some source citations are missing. The run uses documents and web.");
        row.streaming = true;
        assert!(row.answer_status_line().is_none());
        row.streaming = false;
        row.role = ChatRole::Tool;
        assert!(row.answer_status_line().is_none());
    }

    #[test]
    fn an_answer_row_names_its_report_and_its_status_speaks_of_the_report() {
        let mut row = counted(0, 0, 0);
        assert!(row.report_ref().is_none());
        row.usage_json = r#"{"citation_status":"cited","tool_scope":"documents_only",
            "report":{"name":"report.md","version":3}}"#.into();
        assert_eq!(row.report_ref(), Some(ReportRef { name: "report.md".into(), version: 3 }));
        assert_eq!(row.answer_status_line().unwrap(),
            "The report includes source citations. The run uses documents only.");
        row.role = ChatRole::Tool;
        assert!(row.report_ref().is_none());
    }

    #[test]
    fn an_answer_row_lists_every_delivered_file_and_an_older_row_lists_its_report() {
        let mut row = counted(0, 0, 0);
        assert!(row.report_refs().is_empty());
        row.usage_json = r#"{"report":{"name":"b.md","version":2}}"#.into();
        assert_eq!(row.report_refs(), vec![ReportRef { name: "b.md".into(), version: 2 }]);
        row.usage_json = r#"{"report":{"name":"b.md","version":2},
            "reports":[{"name":"a.md","version":4,"citations":["[D1]"]},
                       {"name":"b.md","version":2,"citations":[]},
                       {"name":"","version":1},{"name":"c.md","version":0}]}"#.into();
        assert_eq!(row.report_refs(), vec![ReportRef { name: "a.md".into(), version: 4 },
                                           ReportRef { name: "b.md".into(), version: 2 }]);
        assert_eq!(row.report_ref(), Some(ReportRef { name: "b.md".into(), version: 2 }));
        row.role = ChatRole::Error;
        assert_eq!(row.report_refs().len(), 2);
        assert!(row.report_ref().is_none());
        row.role = ChatRole::Tool;
        assert!(row.report_refs().is_empty());
    }

    #[test]
    fn a_tool_row_gives_its_images_with_their_browser_routes() {
        let mut row = counted(0, 0, 0);
        row.role = ChatRole::Tool;
        assert!(row.image_refs().is_empty());
        row.usage_json = r#"{"image_refs":[
            {"kind":"document","dataset":"c_d","file_hash":"h","label":"a.png","preview":true},
            {"kind":"document","dataset":"c_d","file_hash":"g","label":"b.png"},
            {"kind":"capture","artifact_id":"a1","label":"Page","width":1280,"height":720}]}"#.into();
        let urls: Vec<_> = row.image_refs().iter().map(|r| r.url()).collect();
        assert_eq!(urls, vec![
            Some("/_image_preview/c_d/h".to_string()),
            Some("/_download_document/c_d/g".to_string()),
            Some("/_chat_artifact/a1/thumb.webp".to_string()),
        ]);
        row.role = ChatRole::Assistant;
        assert!(row.image_refs().is_empty());
    }

    #[test]
    fn a_kept_screenshot_is_shown_to_the_person_and_not_named_as_sent() {
        let mut row = counted(0, 0, 0);
        row.role = ChatRole::Tool;
        row.usage_json = r#"{"image_refs":[{"kind":"document","dataset":"c_d","file_hash":"h","label":"a.png"}],
            "capture_refs":[{"kind":"capture","artifact_id":"a1","label":"Page"},
                            {"kind":"capture","artifact_id":"a1","label":"Page"},
                            {"kind":"document","dataset":"c_d","file_hash":"h","label":"a.png"}]}"#.into();
        let shown: Vec<(String, bool)> = row
            .shown_images()
            .into_iter()
            .map(|s| (s.image.url().unwrap_or_default(), s.sent_to_model))
            .collect();
        assert_eq!(shown, vec![
            ("/_download_document/c_d/h".to_string(), true),
            ("/_chat_artifact/a1/thumb.webp".to_string(), false),
        ]);
        // A row written before `capture_refs` shows its model images as before.
        row.usage_json = r#"{"image_refs":[{"kind":"capture","artifact_id":"a2","label":"Page"}]}"#.into();
        assert_eq!(row.shown_images().len(), 1);
        assert!(row.capture_refs().is_empty());
    }

    #[test]
    fn a_policy_call_and_a_shared_call_get_an_origin_label() {
        let mut row = counted(0, 0, 0);
        row.role = ChatRole::Tool;
        assert!(row.call_origin_label().is_none());
        row.usage_json = r#"{"origin":"policy"}"#.into();
        assert_eq!(row.call_origin_label(), Some("A chat check started this call."));
        row.usage_json = r#"{"origin":"model","shared_from":"call-1-0"}"#.into();
        assert!(row.call_origin_label().unwrap().starts_with("This call repeats"));
        row.role = ChatRole::Assistant;
        assert!(row.call_origin_label().is_none());
    }

    #[test]
    fn the_footer_shows_both_numbers_against_the_window() {
        assert_eq!(
            counted(1_200, 23_000, 262_144).context_footer().unwrap(),
            "now 1.2k · peak this turn 23k / 262k · 8%"
        );
    }

    /// A model whose provider never stated a window renders as unknown, not as zero and
    /// not as a guess. The compaction trigger downstream divides by this number, and a
    /// plausible wrong one is trusted exactly as a right one is.
    #[test]
    fn an_unknown_window_says_unknown_rather_than_showing_a_percentage() {
        let footer = counted(1_200, 23_000, 0).context_footer().unwrap();
        assert_eq!(footer, "now 1.2k · peak this turn 23k · context window unknown");
        assert!(!footer.contains('%'));
        assert!(!footer.contains("/ 0"));
    }

    /// A turn nothing counted has no footer at all. Rendering "now 0" would say the
    /// conversation is empty, which is a different claim from "nobody counted".
    #[test]
    fn an_uncounted_turn_has_no_footer() {
        assert!(counted(0, 0, 262_144).context_footer().is_none());
    }

    #[test]
    fn a_token_count_reads_at_a_glance() {
        for (n, expected) in [
            (0u32, "0"),
            (857, "857"),
            (1_200, "1.2k"),
            (9_999, "10.0k"),
            (23_000, "23k"),
            (262_144, "262k"),
            (1_300_000, "1.3M"),
        ] {
            assert_eq!(compact_tokens(n), expected, "{n}");
        }
    }

    #[test]
    fn roles_round_trip_through_their_wire_value() {
        for role in [
            ChatRole::User,
            ChatRole::Assistant,
            ChatRole::Tool,
            ChatRole::Nag,
            ChatRole::Compaction,
            ChatRole::Error,
        ] {
            assert_eq!(ChatRole::from_str(role.as_str()), role);
        }
    }

    #[test]
    fn unknown_role_becomes_error_not_a_dropped_row() {
        assert_eq!(ChatRole::from_str("something_new"), ChatRole::Error);
        assert_eq!(ChatRole::from_str(""), ChatRole::Error);
    }

    #[test]
    fn only_user_and_assistant_replay_to_the_model() {
        assert!(ChatRole::User.is_conversational());
        assert!(ChatRole::Assistant.is_conversational());
        assert!(!ChatRole::Tool.is_conversational());
        assert!(!ChatRole::Error.is_conversational());
        // A nag is the turn talking to its own agent. Replaying it as conversation on a
        // later turn would show the model a prod that is no longer about anything.
        assert!(!ChatRole::Nag.is_conversational());
    }

    fn doc_ref(snippet: &str) -> ChatDocRef {
        ChatDocRef {
            collection_dataset: "coll_ds".into(),
            file_hash: "a".repeat(64),
            collectionname: "coll".into(),
            path: "/img/sample.xpm".into(),
            page_id: Some(4),
            score: Some(0.5),
            snippet: snippet.into(),
            also_in: Vec::new(),
            handle: String::new(),
            quote: String::new(),
            why: String::new(),
            quote_verified: false,
            quote_reason: String::new(),
            find_query: String::new(),
            term: String::new(),
            search_snippet: String::new(),
            search_route: String::new(),
        }
    }

    #[test]
    fn a_slim_page_without_kind_has_items() {
        let slim = serde_json::json!({"items": [{"file_hash": "abc"}], "note": "n", "success": true});
        assert_eq!(result_page_items(&slim).map(|items| items.len()), Some(1));
        let other = serde_json::json!({"kind": "something_else", "items": [{"file_hash": "abc"}]});
        assert!(result_page_items(&other).is_none());
        assert!(is_canonical_page(&serde_json::to_string(&slim).unwrap()));
        assert!(!is_canonical_page(r#"{"error":"not_found","success":false}"#));
    }

    #[test]
    fn extract_doc_refs_from_a_search_result_page() {
        // A broker page stored as its own bytes, with the rows under `items`.
        let page = r#"{"items":[{"collectionname":"enron","collection_dataset":"enron_maildir","dataset":"maildir","file_hash":"aaa","path":"/a.eml","snippet":"s"},{"collectionname":"enron","collection_dataset":"enron_maildir","dataset":"maildir","file_hash":"bbb","path":"/b.eml","snippet":"t","matched_queries":["talking points"]}]}"#;
        let output = serde_json::json!({"output": {"content": page}}).to_string();
        let refs = extract_doc_refs_with_query("search_collections", &output, "hearings");
        assert_eq!(refs.len(), 2);
        assert!(refs.iter().all(|doc| doc.collection_dataset == "enron_maildir"));
        assert_eq!(refs[0].find_query, "hearings", "the call's query when no query matched");
        assert_eq!(refs[1].find_query, "talking points", "the first matched query");
    }

    #[test]
    fn extract_doc_refs_copies_the_citation_find_query() {
        let output = citation_output(
            r#"[{"handle":"[D1]","collectionname":"enron","collection_dataset":"enron_maildir","file_hash":"aaa","quote":"Your notes look great. Best of luck today.","find_query":"\"Your notes look great\"","quote_verified":true}]"#,
        );
        let refs = extract_doc_refs("cite_documents", &output);
        assert_eq!(refs[0].find_query, "\"Your notes look great\"");
    }

    #[test]
    fn a_search_row_with_only_the_short_dataset_gets_the_composed_key() {
        let page = r#"{"items":[{"collectionname":"enron","dataset":"maildir","file_hash":"aaa"}]}"#;
        let refs = extract_doc_refs("search_collections", page);
        assert_eq!(refs[0].collection_dataset, "enron_maildir");
    }

    #[test]
    fn a_stored_doc_ref_without_a_find_query_reads() {
        let stored = r#"[{"collection_dataset":"c_d","file_hash":"aaa"}]"#;
        let refs: Vec<ChatDocRef> = serde_json::from_str(stored).unwrap();
        assert_eq!(refs[0].find_query, "");
    }

    fn citation_output(citations: &str) -> String {
        format!(r#"{{"output": {{"content": {{"success": true, "citations": {citations}}}}}}}"#)
    }

    #[test]
    fn a_citation_carries_its_handle_quote_and_verdict() {
        let output = citation_output(
            r#"[{"handle": "[D1]", "collectionname": "c", "collection_dataset": "c_ds",
                 "file_hash": "aa", "path": "/a.txt", "quote": "the board approved",
                 "why": "names the approver", "quote_verified": true}]"#,
        );
        let refs = extract_doc_refs("cite_documents", &output);
        assert_eq!(refs.len(), 1);
        assert_eq!(refs[0].handle, "[D1]");
        assert_eq!(refs[0].why, "names the approver");
        assert!(refs[0].quote_verified);
        // The snippet slot carries the quote, so the card shows what was cited rather
        // than an unrelated passage of the same file.
        assert_eq!(refs[0].snippet, "the board approved");
        assert_eq!(refs[0].quote_reason, "");
    }

    #[test]
    fn citation_refs_keep_the_first_document_of_each_handle() {
        let first = r#"{"success": true, "citations": [
            {"handle": "[D2]", "collection_dataset": "c_ds", "file_hash": "bb"}]}"#;
        let second = r#"{"success": true, "citations": [
            {"handle": "[D2]", "collection_dataset": "c_ds", "file_hash": "zz"},
            {"handle": "[D1]", "collection_dataset": "c_ds", "file_hash": "aa"}]}"#;
        let refs = citation_refs([first, second]);
        let pairs: Vec<(&str, &str)> =
            refs.iter().map(|r| (r.handle.as_str(), r.file_hash.as_str())).collect();
        assert_eq!(pairs, vec![("[D2]", "bb"), ("[D1]", "aa")]);
    }

    #[test]
    fn citation_handles_reads_raw_run_messages_in_first_seen_order() {
        // A run message holds the tool result text itself, with no `output` wrapper.
        let first = r#"{"success": true, "citations": [
            {"handle": "[D2]", "collection_dataset": "c_ds", "file_hash": "bb"},
            {"handle": "[D1]", "collection_dataset": "c_ds", "file_hash": "aa"}]}"#;
        let second = r#"{"success": true, "citations": [
            {"handle": "[D1]", "collection_dataset": "c_ds", "file_hash": "aa"},
            {"handle": "[D5]", "collection_dataset": "c_ds", "file_hash": "ee"}]}"#;
        let failed = r#"{"success": false, "error": "unknown handle"}"#;
        assert_eq!(
            citation_handles([first, "not json", failed, second]),
            vec!["[D2]".to_string(), "[D1]".to_string(), "[D5]".to_string()]
        );
    }

    #[test]
    fn a_stored_citation_without_a_reason_stays_readable() {
        let output = citation_output(
            r#"[{"handle": "[D1]", "collection_dataset": "c_ds", "file_hash": "aa",
                 "quote": "the board approved", "quote_verified": false}]"#,
        );
        let refs = extract_doc_refs("cite_documents", &output);
        assert_eq!(refs.len(), 1);
        assert!(!refs[0].quote_verified);
        assert_eq!(refs[0].quote_reason, "", "an older message did not record a reason");
    }

    #[test]
    fn a_citation_carries_the_reason_the_server_recorded() {
        let output = citation_output(
            r#"[{"handle": "[D1]", "collection_dataset": "c_ds", "file_hash": "aa",
                 "quote": "the", "quote_verified": false, "quote_reason": "short"}]"#,
        );
        let refs = extract_doc_refs("cite_documents", &output);
        assert_eq!(refs[0].quote_reason, "short");
        assert!(!refs[0].quote_verified);
    }

    #[test]
    fn the_sources_strip_lists_each_document_once_in_handle_order() {
        let output = citation_output(
            r#"[{"handle": "[D2]", "collection_dataset": "c_ds", "file_hash": "bb", "quote": "q2"},
                {"handle": "[D1]", "collection_dataset": "c_ds", "file_hash": "aa", "quote": "q1"},
                {"handle": "[D1]", "collection_dataset": "c_ds", "file_hash": "aa", "quote": "q1 again"}]"#,
        );
        let merged = merge_citations(extract_doc_refs("cite_documents", &output));
        assert_eq!(merged.len(), 2, "one entry per document");
        assert_eq!(merged[0].handle, "[D1]", "handle order, not arrival order");
        assert_eq!(merged[1].handle, "[D2]");
    }

    /// A verified quote outranks an unverified one for the same document: the reader
    /// should see the strongest form of the claim that was actually made.
    #[test]
    fn a_verified_quote_wins_over_an_unverified_one_for_one_document() {
        let output = citation_output(
            r#"[{"handle": "[D1]", "collection_dataset": "c_ds", "file_hash": "aa",
                 "quote": "made up", "quote_verified": false},
                {"handle": "[D1]", "collection_dataset": "c_ds", "file_hash": "aa",
                 "quote": "really there", "quote_verified": true}]"#,
        );
        let merged = merge_citations(extract_doc_refs("cite_documents", &output));
        assert_eq!(merged.len(), 1);
        assert!(merged[0].quote_verified);
        assert_eq!(merged[0].quote, "really there");
    }

    /// A search group and a citation group showing the same document is correct and
    /// expected: they are two different statements about it. De-duplication is within a
    /// group and never across one.
    #[test]
    fn a_cited_document_is_not_removed_from_the_search_group_that_found_it() {
        let search = r#"{"output": {"content": {"results": [
            {"collection_dataset": "c_ds", "file_hash": "aa", "score": 1.0, "snippet": "s"}]}}}"#;
        let search_refs = extract_doc_refs("search_collections", search);
        let cited = extract_doc_refs(
            "cite_documents",
            &citation_output(
                r#"[{"handle": "[D1]", "collection_dataset": "c_ds", "file_hash": "aa"}]"#,
            ),
        );
        assert_eq!(search_refs.len(), 1);
        assert_eq!(cited.len(), 1);
        assert_eq!(search_refs[0].handle, "", "a search hit is not a citation");
        assert_eq!(cited[0].handle, "[D1]");
    }

    #[test]
    fn a_handle_number_is_read_only_out_of_a_real_handle() {
        assert_eq!(handle_number("[D12]"), Some(12));
        assert_eq!(handle_number("[D]"), None);
        assert_eq!(handle_number("[Dog]"), None);
        assert_eq!(handle_number("D1"), None);
        assert_eq!(handle_number(""), None);
    }

    #[test]
    fn a_doc_ref_snippet_is_clamped_before_it_reaches_the_transcript() {
        // One search hit carries up to SEARCH_SNIPPET_CHARS (1200) of page text, and a
        // turn returns a dozen. Rendered whole, one result buried the conversation.
        let long = "word ".repeat(500);
        let shown = doc_ref(&long).display_snippet();
        assert_eq!(shown.chars().count(), DOC_REF_SNIPPET_CHARS + 1);
        assert!(shown.ends_with('\u{2026}'));
    }

    #[test]
    fn a_short_snippet_is_passed_through_without_an_ellipsis() {
        let shown = doc_ref("  the matched   passage\n").display_snippet();
        assert_eq!(shown, "the matched passage");
    }

    #[test]
    fn clamping_never_cuts_a_multibyte_character_in_half() {
        // Extracted text is arbitrary: Romanian diacritics, CJK, base64 from an
        // attachment. Byte-slicing a &str here panics mid-codepoint.
        let text = "ă".repeat(DOC_REF_SNIPPET_CHARS + 50);
        let shown = clamp_display_text(&text, DOC_REF_SNIPPET_CHARS);
        assert_eq!(shown.chars().count(), DOC_REF_SNIPPET_CHARS + 1);
        assert!(shown.starts_with('ă'));

        let cjk = "埃菲尔铁塔".repeat(200);
        assert_eq!(
            clamp_display_text(&cjk, 10).chars().count(),
            11,
            "a clamp that counts bytes would split a 3-byte character"
        );
    }

    #[test]
    fn an_empty_snippet_clamps_to_empty_rather_than_an_ellipsis() {
        assert_eq!(clamp_display_text("", 400), "");
        assert_eq!(clamp_display_text("   \n  ", 400), "");
    }

    #[test]
    fn title_collapses_whitespace_and_truncates() {
        assert_eq!(title_from_message("  who   paid\nacme?  "), "who paid acme?");
        assert_eq!(title_from_message(""), "New chat");
        assert_eq!(title_from_message("   \n  "), "New chat");
        let long = "x".repeat(TITLE_CHARS + 10);
        let title = title_from_message(&long);
        assert_eq!(title.chars().count(), TITLE_CHARS + 1); // + the ellipsis
        assert!(title.ends_with('\u{2026}'));
    }

    #[test]
    fn title_of_exactly_the_limit_is_not_truncated() {
        let exact = "y".repeat(TITLE_CHARS);
        assert_eq!(title_from_message(&exact), exact);
    }

    /// One card per document, however many page-hits the tool returned for it.
    #[test]
    fn search_results_collapse_to_one_ref_per_document() {
        let row = |hash: &str, dataset: &str, page: u32, score: f64| {
            serde_json::json!({
                "collection_dataset": dataset,
                "collectionname": "c",
                "file_hash": hash,
                "path": "/a.txt",
                "page_id": page,
                "score": score,
                "snippet": format!("page {page}"),
            })
        };
        let content = serde_json::json!({"results": [
            row("aaa", "textfiles_extra", 1, 0.4),
            row("aaa", "textfiles_extra", 7, 0.9),
            row("bbb", "enron_maildir", 1, 0.5),
            row("aaa", "enron_maildir", 3, 0.2),
        ]});
        let refs = extract_from_search_results(&content);

        assert_eq!(refs.len(), 2, "three hits for `aaa` are one document");
        assert_eq!(refs[0].file_hash, "aaa", "rank order is preserved");
        assert_eq!(refs[1].file_hash, "bbb");
        // The best-scoring row survives, so the snippet is the passage worth reading.
        assert_eq!(refs[0].page_id, Some(7));
        assert_eq!(refs[0].snippet, "page 7");
        assert_eq!(refs[0].collection_dataset, "textfiles_extra");
        // The other dataset the same document was found in is kept, once.
        assert_eq!(refs[0].also_in, vec!["enron_maildir".to_string()]);
        assert!(refs[1].also_in.is_empty());
    }

    #[test]
    fn extract_doc_refs_from_search_collections() {
        let output = r#"{
            "output": {
                "content": {
                    "success": true,
                    "results": [{
                        "collectionname": "testdata",
                        "collection_dataset": "testdata_testfiles",
                        "file_hash": "abc123",
                        "path": "/pdf-scans/PublicWaterMassMailing.pdf",
                        "page_id": 0,
                        "score": 2921.0,
                        "snippet": "water testing"
                    }]
                },
                "name": "search_collections"
            }
        }"#;
        let refs = extract_doc_refs("search_collections", output);
        assert_eq!(refs.len(), 1);
        assert_eq!(refs[0].collection_dataset, "testdata_testfiles");
        assert_eq!(refs[0].file_hash, "abc123");
        assert_eq!(refs[0].display_title(), "PublicWaterMassMailing.pdf");
    }

    /// A realistic `web_search` payload: an envelope, a result list, long snippets.
    fn search_payload(results: usize, snippet_chars: usize) -> String {
        let rows: Vec<serde_json::Value> = (0..results)
            .map(|i| {
                serde_json::json!({
                    "title": format!("Result {i}"),
                    "url": format!("https://example.com/{i}"),
                    "snippet": "x".repeat(snippet_chars),
                    "sources": ["ddg_api", "yahoo"],
                })
            })
            .collect();
        serde_json::json!({
            "output": {
                "name": "web_search",
                "content": {
                    "success": true,
                    "query": "danube water level",
                    "sources_used": ["ddg_api", "yahoo", "wikipedia"],
                    "results": rows,
                }
            }
        })
        .to_string()
    }

    #[test]
    fn a_truncated_payload_is_still_parseable_json() {
        // The bug this replaces: chopping the serialised document at N chars left a `{`
        // with no `}`, the card parsed nothing, and the transcript told the user "the
        // result payload was not recorded" about a row it was holding.
        let raw = search_payload(60, 400);
        assert!(raw.chars().count() > 4_000);
        let out = truncate_tool_payload(&raw, 4_000);
        assert!(out.chars().count() <= 4_000);
        let v: serde_json::Value =
            serde_json::from_str(&out).expect("a truncated tool payload must still parse");
        assert_eq!(v["output"]["content"]["query"], "danube water level");
    }

    #[test]
    fn text_blocks_keep_the_artifact_marker() {
        let marker = r#"[hoover4:artifacts] {"artifacts": []}"#;
        let raw = serde_json::json!(["x".repeat(31_000), marker]).to_string();
        let out = truncate_tool_payload(&raw, 24_000);
        let blocks: Vec<String> = serde_json::from_str(&out).unwrap();
        assert_eq!(blocks.len(), 2);
        assert!(blocks[0].starts_with('x') && blocks[0].ends_with('…'));
        assert_eq!(blocks[1], marker);
    }

    #[test]
    fn whole_results_are_dropped_rather_than_the_document_being_cut() {
        let raw = search_payload(60, 400);
        let out = truncate_tool_payload(&raw, 4_000);
        let v: serde_json::Value = serde_json::from_str(&out).unwrap();
        let results = v["output"]["content"]["results"].as_array().unwrap();
        assert!(!results.is_empty(), "some results must survive");
        assert!(results.len() < 60, "and some must have been dropped");
        // Best-first order: the ones kept are the ones the reader was going to read.
        assert_eq!(results[0]["title"], "Result 0");
        // Every surviving row is whole, no half-written last element.
        for row in results {
            assert!(row["url"].is_string() && row["snippet"].is_string());
        }
    }

    #[test]
    fn the_object_that_lost_rows_says_so() {
        let out = truncate_tool_payload(&search_payload(60, 400), 4_000);
        let v: serde_json::Value = serde_json::from_str(&out).unwrap();
        assert_eq!(v["output"]["content"]["truncated"], serde_json::json!(true));
    }

    #[test]
    fn a_payload_that_already_fits_is_returned_byte_for_byte() {
        let raw = search_payload(2, 40);
        assert_eq!(truncate_tool_payload(&raw, 24_000), raw);
    }

    /// A canonical page: sorted keys, compact separators, a non-ASCII character left
    /// unescaped, a nested object, and a number. Built with `serde_json` directly
    /// (rather than by hand) so the fixture is the same canonical form `is_canonical_page`
    /// itself would build, which is the property under test.
    fn canonical_page_fixture() -> String {
        let value = serde_json::json!({
            "success": true,
            "tool_name": "doc_metadata",
            "shape": "rows",
            "items": [{"title": "café", "meta": {"pages": 3, "ocr": false}}],
            "returned_units": 1,
            "total_units": 1,
            "raw_artifact_id": serde_json::Value::Null,
            "continuation": serde_json::Value::Null,
        });
        serde_json::to_string(&value).expect("a JSON value always serialises")
    }

    #[test]
    fn is_canonical_page_true_for_the_built_fixture() {
        let page = canonical_page_fixture();
        assert!(is_canonical_page(&page));
        assert!(page.contains("café"), "non-ASCII stays unescaped, as on the Python side");
    }

    #[test]
    fn is_canonical_page_false_after_one_byte_changes() {
        let page = canonical_page_fixture();
        let changed = format!("{page} ");
        assert!(!is_canonical_page(&changed));
    }

    #[test]
    fn is_canonical_page_false_for_a_different_kind() {
        assert!(!is_canonical_page(r#"{"kind":"something_else"}"#));
        assert!(!is_canonical_page("not json"));
    }

    #[test]
    fn truncate_tool_payload_never_cuts_a_canonical_page() {
        let page = canonical_page_fixture();
        // A budget far smaller than the page: the legacy path would otherwise clip it.
        assert_eq!(truncate_tool_payload(&page, 5), page);
    }

    #[test]
    fn a_document_whose_bulk_is_one_string_clips_the_string() {
        // Nothing to drop: a `get_document_text` result is one enormous field.
        let raw = serde_json::json!({"path": "/a.pdf", "text": "y".repeat(50_000)}).to_string();
        let out = truncate_tool_payload(&raw, 2_000);
        assert!(out.chars().count() <= 2_000);
        let v: serde_json::Value = serde_json::from_str(&out).expect("still JSON");
        assert_eq!(v["path"], "/a.pdf", "the fields that identify it survive");
        assert!(v["text"].as_str().unwrap().ends_with('\u{2026}'));
    }

    #[test]
    fn a_payload_that_is_not_json_falls_back_to_cutting_it() {
        // The cards render these bytes rather than claiming nothing was recorded.
        let raw = "z".repeat(500);
        let out = truncate_tool_payload(&raw, 100);
        assert_eq!(out.chars().count(), 101);
        assert!(out.ends_with('\u{2026}'));
    }

    #[test]
    fn a_rate_limit_error_yields_its_retry_after_however_it_is_wrapped() {
        // The message reaches the browser through ServerFnError, which is free to wrap it.
        // A prefix match got this right only by luck.
        assert_eq!(rate_limited_seconds("rate_limited:12"), Some(12));
        assert_eq!(
            rate_limited_seconds("error running server function: rate_limited:7 polling too fast (1min window)"),
            Some(7)
        );
        assert_eq!(rate_limited_seconds("rate_limited: 30 "), Some(30));
    }

    #[test]
    fn anything_else_stays_a_real_error() {
        // The failure mode this guards: treating an unknown error as "wait and retry"
        // makes a dead backend look like a slow one, forever.
        assert_eq!(rate_limited_seconds("connection refused"), None);
        assert_eq!(rate_limited_seconds("rate_limited:soon"), None);
        assert_eq!(rate_limited_seconds(""), None);
    }

    #[test]
    fn extract_doc_refs_from_get_document_text_without_dataset() {
        let output = r#"{
            "output": {
                "content": {
                    "collectionname": "testdata",
                    "file_hash": "abc123",
                    "path": "/x.pdf"
                },
                "name": "get_document_text"
            }
        }"#;
        let refs = extract_doc_refs("get_document_text", output);
        assert_eq!(refs.len(), 1);
        assert!(refs[0].collection_dataset.is_empty());
        assert_eq!(refs[0].file_hash, "abc123");
    }

    #[test]
    fn extract_doc_refs_from_read_documents_batch() {
        let output = r#"{
            "output": {
                "content": {
                    "documents": [
                        {"collectionname": "t", "collection_dataset": "d",
                         "file_hash": "aaa", "path": "/a.pdf"},
                        {"collectionname": "t", "collection_dataset": "d",
                         "file_hash": "bbb", "path": "/b.pdf"}
                    ]
                },
                "name": "read_documents"
            }
        }"#;
        let refs = extract_doc_refs("read_documents", output);
        assert_eq!(refs.len(), 2);
        assert_eq!(refs[0].file_hash, "aaa");
        assert_eq!(refs[1].file_hash, "bbb");
    }

    #[test]
    fn extract_doc_refs_from_list_document_entities_batch() {
        let output = r#"{"content": {"documents": [
            {"collectionname": "t", "file_hash": "aaa", "entities": {"person": ["A"]}},
            {"collectionname": "t", "file_hash": "bbb", "entities": {}}
        ]}}"#;
        let refs = extract_doc_refs("list_document_entities", output);
        assert_eq!(refs.len(), 2);
        assert_eq!(refs[1].file_hash, "bbb");
    }


    #[test]
    fn read_documents_collapses_a_repeated_document() {
        let output = r#"{"content": {"documents": [
            {"collectionname": "t", "collection_dataset": "d", "file_hash": "aaa"},
            {"collectionname": "t", "collection_dataset": "d", "file_hash": "aaa"}
        ]}}"#;
        assert_eq!(extract_doc_refs("read_documents", output).len(), 1);
    }

    #[test]
    fn search_results_still_render_with_matched_queries_present() {
        // The batch form adds a field to every hit. An older renderer would ignore it;
        // what must not happen is the hit failing to parse because of it.
        let output = r#"{"content": {"queries": ["a", "b"], "results": [
            {"collectionname": "t", "collection_dataset": "d", "file_hash": "aaa",
             "page_id": 1, "snippet": "x", "matched_queries": ["a", "b"]}
        ]}}"#;
        let refs = extract_doc_refs("search_collections", output);
        assert_eq!(refs.len(), 1);
        assert_eq!(refs[0].file_hash, "aaa");
    }

    /// A broker result page reaches the transcript as its canonical JSON text, and its
    /// documents are the page's `items`.
    #[test]
    fn a_result_page_of_documents_gives_one_ref_each() {
        let page = serde_json::json!({
            "success": true, "shape": "rows",
            "items": [
                {"collectionname": "testdata", "collection_dataset": "testdata_testfiles", "file_hash": "a1", "path": "/a"},
                {"collectionname": "testdata", "collection_dataset": "testdata_testfiles", "file_hash": "b2", "path": "/b"},
            ],
        });
        let output = serde_json::json!({"content": page.to_string()}).to_string();
        for tool in ["read_documents", "list_document_entities"] {
            let refs = extract_doc_refs(tool, &output);
            assert_eq!(refs.iter().map(|r| r.file_hash.as_str()).collect::<Vec<_>>(), vec!["a1", "b2"], "{tool}");
        }
    }
}

#[cfg(test)]
mod narration_tests {
    use super::*;

    fn step(idx: u32, reasoning: &str, text: &str, calls: &[u32]) -> NarrationStep {
        NarrationStep { thread_id: "t".into(), idx, text: text.into(), reasoning: reasoning.into(),
                        call_seqs: calls.to_vec(), policy: false }
    }

    #[test]
    fn a_fragment_goes_above_the_first_call_unless_the_answer_holds_it() {
        let steps = vec![step(1, "r1", "I will plan the search.", &[3]), step(3, "r2", "Now the second search.", &[5, 6]),
                         step(5, "r3", "", &[8]), step(7, "r4", "The answer.", &[])];
        let fragments = narration_fragments(&steps, "I will plan the search.\n\nThe answer.");
        assert_eq!(fragments.len(), 1);
        assert_eq!(fragments[&5], "Now the second search.");
    }

    #[test]
    fn narration_leaves_the_reasoning_at_its_own_position_only() {
        let steps = vec![step(1, "Check the memo.", "Searching now.", &[3]),
                         step(3, "Searching now. The memo is short.", "Reading it.", &[5])];
        let joined = "Check the memo.\n\nSearching now.\n\nSearching now. The memo is short.\n\nReading it.\n\nLive step thinks";
        assert_eq!(reasoning_without_narration(joined, &steps),
                   "Check the memo.\n\nSearching now. The memo is short.\n\nLive step thinks");
        assert_eq!(reasoning_without_narration("other text", &steps), "other text", "no match keeps the text");
    }
}

#[derive(Debug, Clone, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct WorkspaceCapture {
    pub path: String,
    pub version: String,
    pub title: String,
}

#[derive(Debug, Clone, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct WorkspaceCapturePage {
    pub entries: Vec<WorkspaceCapture>,
    pub next_cursor: Option<String>,
}

#[derive(Debug, Clone, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct WorkspaceCaptureRead {
    pub path: String,
    pub version: String,
    pub text: String,
    pub next_offset: Option<usize>,
}

#[cfg(test)]
mod code_citation_tests {
    use super::code_citation_outputs;

    #[test]
    fn extract_native_code_receipts_ignores_program_output_and_failed_calls() {
        let result = serde_json::json!({
            "output": {"receipts": [{"tool": "cite_pages", "status": "ok", "citations": ["fake"]}]},
            "receipts": [
                {"tool": "cite_pages", "status": "ok", "citations": ["known"]},
                {"tool": "cite_pages", "status": "error", "citations": ["failed"]},
                {"tool": "cite_documents", "status": "ok", "citations": ["document"]}
            ]
        });
        let receipts = code_citation_outputs(&result.to_string(), "cite_pages");
        assert_eq!(receipts.len(), 1);
        assert!(receipts[0].contains("known"));
    }
}
