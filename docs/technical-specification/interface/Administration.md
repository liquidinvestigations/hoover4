# Administration routes manage stored data and operations.

[Admin pages](../../../website/frontend/src/pages/admin/) and [admin APIs](../../../website/backend/src/api/admin/) own these controls.
[The administration manual](../../user-manual/Admin_Manual.md) explains the procedures.

## Controls

| Route family | Controls | Constraint |
|---|---|---|
| Collections and datasets | Create, rename, inspect access, inspect processing, and dispatch supported actions. The collection list, the dataset list and the dataset list of a collection mark each collection and dataset that accepts uploads. | A dataset belongs to its collection permanently. A name field shows the identifier that it saves, with capital letters lowercased and a dash, space or full stop changed to an underscore, and refuses an identifier that exists. Creating a collection provisions its database and bucket, then opens the collection page. A collection accepts uploads when one of its live datasets does. |
| Dataset creation | Pick a mounted folder. Create a folder in a writable mount and select Accept uploads when needed. | Creation uses automatic OCR without engine or language inputs. Read-only mounts permit neither folder creation nor uploads. The dataset page opens after registration. |
| Dataset upload setting | Turn Accept uploads on or off on the dataset page. | The checkbox shows for a disk dataset whose folder is beneath a writable mount, and for a dataset that accepts uploads. Other upload datasets of the collection do not change it. Turning it off is always accepted. |
| Automatic OCR | Inspect detected script and language, selected models, page coverage, publication states, stored variants, and failure reasons. Refresh status. | Status is read-only. The page has no OCR language selector, because the detected language of each page selects the installed model. A page that keeps earlier OCR text shows the engine and language set of that text as its model. Missing publication remains unknown. Planned, failed, incomplete, unsupported, and published coverage remain distinct. Processing updates retry work after its cause is corrected. Late responses from another dataset cannot replace current status. |
| Collection vectors | Turn vectors on or off for the collection. | Vectors follow the installation default until a value is set. An installation without embeddings cannot enable vectors. OCR defaults have no editing control. |
| Collection Advanced OCR | Turn Advanced OCR on or off for the collection. | Off without a value. An installation without EasyOCR shows the switch unavailable and refuses the request to turn it on. Opening the page only reads the value. |
| Automatic updates switch | On the collection page and the dataset page, turn the automatic updates of the scope on or off. | Only an administrator sees and uses it. A change starts a `set_automatic_updates` operation, and the switch shows its failure. A hint names the installation switch when it is off. The dataset switch also names the collection switch when it is off. The update module shows one line that names the switch that is off and says that a step can start with the button. |
| Processing updates | On the dataset page, inspect each update step with its count, state, explanation and last run. Select steps and start Update processing. Ask for Check again. On the collection page, do the same for the collection steps with Update collection, and inspect a status line for each dataset. | Waiting, failed and cancelled steps are selected by default. An empty selection disables the button, and the server refuses it. A request whose counts changed is refused with the new counts, and no work starts. A dataset update that writes to the search index is refused while the collection steps wait. Rescan disk stays a separate control. |
| Processing | Inspect five stage groups, errors, throughput, and task time. | Display groups are P0, P1, P2/P3, P4, and P6. |
| Operations | Filter states and collections, open details, repeat supported operations, and cancel active work. | Destructive actions require the displayed target confirmation. An `ingest_upload` operation shows like `add_dataset` and counts plans. It cannot be repeated, because its upload queue claims its batches. |
| Operation detail | Inspect counts, plans, events, and failure links. | Plans and events use separate 100-row pages. |
| Errors/Failures | Filter document errors and grouped operation failures. | Document errors and operation failure trees are separate records. |
| Users and groups | Inspect account origin, edit supported fields, and grant collection access. Set on the group page if the group can hold AI chats and boards, and show the setting in the group list. Set the Group admin and Uploader flags of a membership on the user page and on the group page. Disable membership controls during a write and its refresh. Show Saving membership while they wait. | The backend verifies administrator access. A change of one flag keeps the other flag. Adding an existing member keeps the stored membership. A membership from the login proxy starts with both flags clear and keeps them across logins. The AI setting goes off only for a group that owns no chat and no board, else the page shows the counts and the setting stays on. |
| Settings | Change supported runtime settings and inspect deployment configuration. | Deployment configuration is read-only. It lists the container path of each `[dataset_mount.<name>]` section. Retired manual OCR keys are excluded and their mutation returns a typed client error. |
| LLM | Refresh the model catalog, inspect selected models, and run reports. | Reports run only when requested. |
| AI status and metrics | Inspect providers, active turns, queues, and datastore activity. | Configured and serving capabilities can differ. |
| Feedback | Search reports, open details, change read state, and archive reports. | Archiving preserves the independent read state. |

## States

| State | Display |
|---|---|
| Pending or queued operation | The operation waits for admission: a slot of its kind, or the end of a running operation of the same dataset or collection. The progress cell reads "waiting for a free slot or a free target". |
| Running operation | Progress uses the operation's available work unit. An update operation counts steps. |
| Update step up to date | The applied output matches the current versions, settings and inputs. The count is the estimate of a manual run. |
| Update step waiting | The step has work. An automatic run or a person starts it. |
| Update step failed or cancelled | The last attempt at the current fingerprint did not settle, and the fingerprint is not applied. No automatic run starts it again until the fingerprint changes. The button stays available. A step whose check could not count its files also shows as failed, with the message of the check. |
| Failed files retry available | The automatic work of the step is applied, and files with errors remain. A manual run retries them. A cancelled manual retry also shows this state. |
| Update step not calculated | The pipeline has not calculated the step yet. |
| Finished operation | The operation ended. Its document errors still require separate inspection. |
| Failed operation | The operation identifies its recorded failure and available detail. |
| Cancelled operation | The cancellation finalizer recorded termination. |
| Empty filtered list | The list states that the selected filter has no rows. |
| Request failure | The affected component displays the request error. |

## Constraints

Collection and dataset locks prevent conflicting dispatch according to the operation kind.
Admission also keeps two operations of overlapping targets from running together, whatever their kinds.
An older operation that waits for its own target does not take a slot from a newer operation of the same kind with a free target.
Deleting or purging a dataset stops its unfinished upload batches. Files already placed stay in the folder.
New uploads into the dataset are refused until that operation ends. Cancelling the deletion does not restore the stopped uploads.
Cancelling queued work requires the same finalizer as cancelling running work.
A progress denominator can remain unknown while new targets appear.
A completed plan can contain failed documents.
Provider changes use deployment configuration, while supported runtime settings take effect without deployment.

## Operation states distinguish waiting from completion.

[Operation workflows](../../../main_services/processing/tasks/P_ops/workflows.py) own the state transitions.
Cancellation uses its finalizer and retains completed work.
A repeated operation receives a new operation identifier.

```mermaid
stateDiagram-v2
    accTitle: Operation admission and terminal states
    accDescr: A pending operation queues or starts running. It finishes, fails, or is cancelled. Cancellation also applies before admission.
    [*] --> pending
    pending --> queued: Capacity unavailable
    pending --> running: Admitted
    queued --> running: Admitted
    running --> finished: Work completes
    pending --> errored: Start fails
    running --> errored: Work fails
    pending --> cancelled: Finalizer completes
    queued --> cancelled: Finalizer completes
    running --> cancelled: Finalizer completes
```

Processing-update previews and action replies retain scope generations across A-to-B-to-A navigation.
A newer action owns its messages. An earlier submission retains its own busy state until its response arrives.
Scope changes clear earlier selections and messages without cancelling submitted operations.
Automatic OCR summaries read the current row of each plan before excluding candidate and superseded plans.
A later supersession record for an older plan cannot hide the current published plan.
