# Chat session

## Controls

| Control | Behavior | Constraint |
|---|---|---|
| Source card | Open its document or captured web page in the preview pane. | Web pages use the captured Markdown version. |
| Web source title | Open the source website in a new tab. | The captured preview stays available through the card. |
| Citation handle | Select its source and scroll to the existing card. | Each source has one card across the conversation. |
| Chat or board citation card | Open the cited chat or board. | The card loads the item with the read rule of the reader. An item that the reader cannot read shows a line that says so. |
| Search-term line | Open the originating search with the cited document selected. | The line requires a query association in the stored trace. |
| Find exact text | Highlight exact, case-sensitive matches in the captured page. | Formatting boundaries can occur inside a match. |
| Previous match | Select and scroll to the previous exact match. | Selection wraps through the available matches. |
| Next match | Select and scroll to the next exact match. | Selection wraps through the available matches. |
| Close preview | Close the captured page pane. | The conversation stays open. |
| Captured page title | Open the original web page in a new tab. | A page without a title shows its address. |
| Search in conversation | Find messages containing the entered text and move between matches. | The count updates while typing. The input is at most 350 pixels wide, and the counter and the buttons follow it. |
| Investigation Board | Open the board of a board explore chat, with the chat's intent selected. | It shows only in a board explore chat, at the right end of the search row. It opens in the same tab. |
| Board answer card | Open the board of a board explore chat, with the fact of the turn selected. | It is the card at the end of a board explore chat. It opens in the same tab. |
| Workspace | Open the workspace pane with files, saved sources and results from the conversation. | It is in the title row. The pane is read-only. Its file and version are in the address. |
| Workspace file | Show the current version of the file in the workspace pane. | The list shows each file with its current version and length. |
| Open in the workspace | Open the pinned report version of an answer in the workspace pane. | It is in the line above an answer that shows a report. |
| Delivered file | Open one delivered file version of the turn in the workspace pane. | The Files line under an answer lists each file version that the assistant selected when it selected two or more. A stopped, failed or cancelled turn of an earlier version lists its written files. |
| Close the workspace | Close the workspace pane. | The conversation stays open. |
| Follow-up suggestion | Fill and focus the composer with the selected prompt. | The user edits or sends it explicitly. |
| Pasted Hoover link | Turn the link into a reference chip with its number and the name of the item. | A link of another host, an incomplete link and a link of an item that the person cannot read stay text. The X of a chip removes it. |
| Reference chip | Open the item of a reference in a sent message. | The chip shows the number of its marker and the name of the item. |
| Send | Submit the composer text. | Empty text and a closed chat gate disable Send. The navigation arrow button includes a Send tooltip. |
| Agent language | Open the language settings page in a new tab. | The composer shows the flag and the code of the agent language. When the page gets the focus again, it reads the settings again. A change applies to the next message. |
| Open the board | Open the board of a board explore chat, with the chat's intent selected. | A board explore chat has no composer. In its place, the page shows "Board explore chats are read-only." and this link. |
| Stored question card | Show a question of an earlier agent version with its options. | The options are plain text in every chat. They are not buttons. An ordinary chat keeps its composer. |
| Tool group | Show or hide the tools, instructions, context compaction lines, superseded answers, and the reasoning of the round. | Each group starts closed, also while it runs. Only the user opens or closes a group. The group keeps that state while the chat streams. A running group shows its elapsed time. A compaction line joins the group before it and the group after it. The summary line counts the calls of each kind, the compactions, and the time of the round. It does not count failed calls. |
| Todo call card | Expand the stored arguments, the result or failure, and the list after the call. | Every todo call has one card inside its group. |
| Reasoning | Show or hide the model's reasoning for the answer. | It is inside the group before the answer, or beside an answer that has no group. |
| Tool images | Show each document image and each `read_page` screenshot of a tool result. | The previews are under the tool card. A browser tool shows its screenshot on its own card. With the `on_demand` image setting, a page screenshot shows to the person and the model does not receive it. |
| Narration | Show the model's text before a tool call, in gray above the card of that call. | A closed group shows its newest narration above its line. The reasoning view leaves the narration out. A board explore chat shows it too. The answer holds the final reply only. |
| Show / Hide | Show the full text of a user message, or cut it to three lines again. | The toggle is in the top-right corner of the message and shows only when the message is longer than three lines. |
| Internet tools | Show the internet tools option only when `internet_tools_enabled` is true. Show it in the composer before locking and beside the title afterwards. | The checkbox is disabled after the first turn. Its tooltip is "Start a new chat to change this setting." |

## States

Citation cards appear at their first visible marker, in response order.
Successful citations without markers appear after the final answer and before the token footer.
Their citation reason appears above the card.
Later markers select the existing card.
Separate verified document passages share one card and open their own find queries.
Bold and italic citation handles keep their source controls and validation.
A comma-separated citation group renders and verifies each handle.
Chat citation status checks visible markers. Code, escaped brackets, and link labels are literal text.
The tool group shows stored instructions from earlier turns and turns that use a policy definition.
A failed tool call has the same card colours as a successful call. Its collapsed header shows no failure mark. A browser card shows a factual label, such as "could not open the page".
An expanded tool card shows the error message of a failed call, and its last line is "Status: success" or "Status: error". A running card shows no status.
An expanded web search card shows "No results: N engines" when one or more engines returned nothing.
Tables show a source card after the first row that cites it.
Document cards contain the matching source excerpt.
Web cards show a linked title, its domain on the line under the title, and the verified source excerpt below them.
Document and web cards show their citation handle in the card header.
A chat citation (`[Cn]`) shows the chat list card, and a board citation (`[Bn]`) shows the board overview card with its graph thumbnail, under the handle and the citation reason.
The chat list cards, the history rows and the board cards show the group and the user who started the item. "Started by" is the title of the name.

A line above the blue box of each turn of a person shows the user who sent it and the time of the turn, aligned to the right.
The time is the browser time zone to the minute, with the offset of that instant, for example `2026-11-25 16:07 +02:00`.
A turn without a recorded sender shows the time only. Turns from before the `sender` column and the turns of a board explore have no sender.
The chat creator stays the storage key of every row (`chat_messages.username`), and `chat_messages.sender` holds the sender.
They are 124px high, with the 23px body line height.
Two 13px lines under the card controls show the file size and the earliest confirmed date of the document. They stay empty while the values load and after a failed read.
The card text shows at most three complete lines, with an ellipsis when text is omitted, and does not scroll.
Each passage in the card text opens its source on click, Enter, or Space.
A task summary follows the group of a todo call that changed the visible task state.
It shows the bold goal and an unnumbered task list, with the task icon in its upper-right corner.
It uses the neutral surface colour, fits its text, and takes at most 80% of the transcript width.
A done task is struck through and followed by the first three words of its reason in bold.
A replaced task stays struck through directly above the task that replaces it.
A failed, unchanged, or unstored todo call shows no new summary.
An answer whose turn selected a report version shows that version as its text, under a line with the file name and the version. A file that the turn wrote and did not select stays in the workspace and does not show under the answer. The chat text of the answer follows it in a muted colour. Its citation handles are chips that scroll to the source cards of the report, and it shows no second set of cards.
An answer whose report version cannot be read shows its chat text and says so.
The Files line names each delivered file as "name, version N", with the shown report first.
The board writes a "Submitted by the board" finding card after the answer of a board explore turn.
An active turn shows one line with a turning icon and the text "The bot is working...".
A queued turn adds the slot that it waits for under that line.
Failed document quotes allocate no new handles.
Finished answers show one to three generated follow-up prompts when generation succeeds.
The prompts occupy three columns inside a card with a question icon and the heading "Suggested next...". Fewer than three prompts leave the remaining columns empty.
The centered token footer has a faint separator beneath it.
An unavailable captured page shows a loading failure.
Exact find shows the current match and total count.
A user message shows at most three lines, with an ellipsis, until "Show" is clicked. It then shows its full text and the toggle says "Hide".
A user message that holds the active conversation find match shows its full text.
When the page opens with a selected source, the transcript scrolls once to put that card in the middle of the view.
The board answer card has a pointer cursor and a deeper pink background under the mouse.
A source card has a pointer cursor and a light blue background under the mouse, unless it is selected.

## Constraints

Captured Markdown cannot execute HTML or create citation controls.
Page content and exact find state survive URL reload.
Page reads enforce the existing artifact ownership access check.
Citation cards omit tool diagnostics and publication metadata.
A bracket after a backslash, such as `\[D9]`, and a bracket in code are text, not citation handles.
A later edit of a file does not change the report of an earlier answer.
The search-term line is absent when its originating search cannot be reconstructed.
The answer omits redundant citation-status and tool-scope text.

## Controls of the history page

`UI-AiChatHistoryPage` lists the chats of the groups of the person, 25 on a page. The address holds every value.

| Control | Behavior | Constraint |
|---|---|---|
| Search titles and summaries / Search | Keep the chats whose title or summary contains the text, and mark each match. | The match ignores case. The server uses the first 200 characters. |
| Group | Keep the chats of one group. All shows every group. | It lists the groups that own a chat that the person can read. |
| Order | Put the newest or the oldest last activity first. | Newest first is the default. |
| Chats started by me | Keep the chats that the person created. | It is clear at first. |
| Show board chats | Add the explore chats of the boards. | It is clear at first. |
| Previous / Next | Open the previous or the next page. | They show when the matches fill more than one page. The line before them shows the count of matches. |
| Delete | Delete the chat. | It shows to the creator and to administrators, and not for a board chat. A running chat shows Running in its place. |

