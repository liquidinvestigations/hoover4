# Investigation board

## Controls of the create form

`UI-AiBoardCreatePage` creates a board. Each field has a visible label and no placeholder.

| Control | Behavior | Constraint |
|---|---|---|
| AI Chat | Go back to the AI Chat homepage. | The link has the back arrow icon. |
| Title, Goal, Context (optional), Hint (optional) | Give the title, the goals, the background context and the first hints. | A board has one to 6 goals. A goal, the context and a hint take pasted Hoover links as reference chips. |
| Add a goal / Remove | Add a goal field, or remove one. | Add a goal shows below 6 goals. Remove shows with two or more goals. |
| Add hint / Remove | Add a hint field, or remove one. | Remove shows with two or more hints. An empty hint is not sent. |
| Group | Choose the group of the board. | It lists the groups of the person that can hold AI chats and boards, and selects the first. With no group, the form says why and does not submit. |
| Collections | Select every listed collection, or clear them all. | It is checked when every collection is selected, indeterminate when some are, and clear when none are. A click on a checked box clears every collection. A click on a clear or indeterminate box selects every collection. |
| Collection checkbox | Select or clear one collection. | Every readable collection is selected at first. The boxes stay active when none is selected. |
| Internet tools | Let the explores search the web and read web pages. | It shows only when `internet_tools_enabled` is true, and it is on at first. |
| Agent language | Show the agent language that the board gets, and open the language settings in a new tab. | It is beside Create board. The control reads the settings again when the page gets the focus. The board keeps the language of its creation. |
| Create board | Create the board and open it. | It is disabled while no source is selected. The Sources group then shows "Select a collection or turn on internet tools.", or "Select at least one collection." when the deployment has no internet tools. |

## Controls of the board list

`UI-AiBoardListPage` lists the boards of the groups of the person, 25 on a page. The address holds every value. The AI Chat homepage opens it with the Boards list row above the board cards.

| Control | Behavior | Constraint |
|---|---|---|
| Search titles and summaries / Search | Keep the boards whose title or generated summary contains the text, and mark each match. | The match ignores case. The server uses the first 200 characters. |
| Group | Keep the boards of one group. All shows every group. | It lists the groups that own a board that the person can read. |
| Order | Put the newest or the oldest board first. | The order uses the creation time. Newest first is the default. |
| Previous / Next | Open the previous or the next page. | They show when the matches fill more than one page. |
| New board | Open the create form. | |

## Controls of the board page

| Control | Behavior | Constraint |
|---|---|---|
| Graph node | Select the node and show it in the detail pane. | The address holds the slug of the node. A click does not scroll the pane. |
| Pan | Move the graph view with a press and a drag on the pane. | A drag of at most 4 pixels stays a click on the node under the pointer. |
| Zoom out / Zoom in | Show the graph at 50, 75, 100 or 125 %. | The address holds the zoom. The pane keeps its middle graph point. |
| Show the board overview | Show the board overview in the detail pane. | It is over the top-right corner of the graph pane and shows only while a node is selected. |
| Settings | Open the settings popup: internet tools, pause or resume, drop. | The popup shows the group and, under "Started by", the creator. The collections and the language are fixed at creation, and the popup shows them read-only. Hide internet tools when `internet_tools_enabled` is false. The internet tools checkbox of a board without collections is disabled, with the reason "A board without collections needs internet tools.". The popup and the statistics show "None" for a board without collections. |
| Open the explore chat | Open the chat of the selected intent or finding. | It is at the right of the detail pane title, for a node with a chat. |
| Citation card | Open the explore chat of the finding in a new tab with the document or the web page selected. | The card opens the document at the words of its quote. |
| Reject finding / Reject correction | Reject the selected finding or correction with a reason. | The background context and the goals cannot be rejected. |
| Explore this question | Ask the board to explore one open question of the selected finding. | It is in the bottom-right corner of the question's card in the finding pane. It is absent for an explored question, which links the intent that explores it, a question of a rejected finding, a dropped board and a board at its explore limit. The board keeps its status. |
| Ask | Ask the board to explore the person's own follow-up question about the selected explore finding or the background context. | It shows on a finding of kind sourced, inferred or not found and on the background context. It is absent on a rejected finding, a dropped board and a board at its explore limit. The board keeps its status, and the pane lists the question with its intent. |
| Add goal | Add a goal to the board. | A board has at most 6 goals, and the pane says so at 6. A dropped board and a board at its explore limit have no form. A board in review or complete starts again. |
| Add hint | Add a hint that the next assessment reads. | It shows while the board is active or paused and below its explore limit. |
| Reopen with N more explores / Reopen with the remaining budget | Reopen a board in review or complete to continue its open goals. | It shows when a goal has no accepted answer, the board is below its explore limit and the review has not reopened. In a budget review it is the first action. N is the actual grant. |
| Accept answer / Reject answer | Accept the proposed answer of one goal, or reject it with a correction. | It shows for each goal with a proposed answer, in the goal pane and the overview, in every status but dropped. An accepted answer stays. A rejection lets the board continue at once. |
| Close the board / Continue with a correction | Accept every proposed answer and complete the board, or continue it with a correction. | It shows while the board waits for review. |
| Show all events / Show the newest 200 events | Show every event of the board, or the newest 200. | It shows when the board has more than 200 events. |
| Show details | Open the popup of an assessment with its prompt and its response. | The address holds the assessment number. An assessment that ran before the prompts were stored shows its stored reply only. |
| Open | Open the explore chat of an event's intent or finding in a new tab. | It shows in the links column of an event with a chat. |
| Node link | Select the node that an event names. | It shows in the links column of an event without a chat that names a node. |
| Reference chip | Open the item of a link that a person pasted into a board text. | It shows its number and the name of the item. Every text input of the board page turns a pasted Hoover link into a chip with an X that removes it. |

## States

A selected node that is not wholly in the graph pane scrolls to the middle of the pane at the first load and after a detail pane link selects it.
A card shows its type in the bottom-left corner and the statuses that the type does not say in the bottom-right corner. A goal card shows its slug in place of its type, and `answered`, `answer proposed` or `not answered`. The goal pane shows the assessment number and date of an answer. It links each later assessment that dropped an answer for the goal while its proposal waited.
The page header items share one middle line with the logo of the left bar.
A button of a person action stays disabled until the board's command writer decides the action. The page reads the state of the action while it shows the board.
A refused action shows its reason above the board. The reason stays after each read of the board, until the next accepted action or a move to another board.
When the board is deleted or the person leaves its group, the page removes the board content and its controls, shows the not-found text and stops reading the board.
A board that used 300 explores shows a notice with a link to the create form. Its answer decisions stay available.
A proposed answer whose findings are all not-found findings says that the records do not answer the goal.
A finding that arrives while the board waits for review or after its completion shows `unreviewed` on its card and in its detail pane. It changes no answer and does not reopen the board. An acceptance marks as reviewed only the unreviewed findings that the page showed when the person decided. An accepted answer marks only the findings of its goal. A finding that arrives after the page loaded stays unreviewed.
A replaced finding shows dimmed, as a rejected finding does. Its pane names the finding that replaced it and the reason, and its event line reads "<old> was replaced by <new>".
A rejection with a correction allows the board one revised intent for the goal of that rejection, with an objective that repeats an earlier one. An unchanged repeat with the same words stays refused, and an intent of another goal cannot use the correction.
