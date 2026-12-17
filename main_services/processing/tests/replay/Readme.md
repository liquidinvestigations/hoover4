# Replay the plan workflows.

The suite replays recorded histories of the plan workflows on the current workflow code.
The Temporal `Replayer` fails on a command that a history does not hold.
A passing case therefore shows that the current code gives the recorded commands.

Run it in the worker container:

```sh
docker exec hoover4-worker sh -lc 'cd /app && uv run pytest tests/replay -q'
```

It needs no running service.

## Fixtures

| file | holds |
|---|---|
| [fixtures/compose_histories.json.gz](fixtures/compose_histories.json.gz) | Two `ExecuteSinglePlan` and two `ProcessItemsBatched` histories of the local Compose stack, recorded before the host claim existed. |
| [fixtures/host_queue_histories.json.gz](fixtures/host_queue_histories.json.gz) | The histories that [generate_histories.py](generate_histories.py) writes. |
| [fixtures/update_histories.json.gz](fixtures/update_histories.json.gz) | The processing update histories that [generate_update_histories.py](generate_update_histories.py) writes. |

Each file maps a key to `workflow_id`, `workflow_type` and `history`.
The history is the JSON of `WorkflowHistory.to_json()`.

The generator runs the current code on a local Temporal development server, never on the queues of the stack.
Its activities return the results of the recorded Compose plan `compose-ExecuteSinglePlan-88` and its group.
It writes these scenarios:

| key prefix | history |
|---|---|
| `k3s-branch-` | The claim of the earlier `k3s` branch on the host `pod-a`. That branch had no patch marker, so the generator removes the marker from the plan history. |
| `current-shared-` | The current claim without `HOOVER4_HOST_QUEUE`. Every activity uses a shared queue. |
| `current-host-` | The current claim on the host `pod-a`. |
| `current-lost-host-` | The host `pod-a` never polls. The plan claims `pod-b` and runs there. |
| `current-cancelled-` | The plan is cancelled while its group runs on `pod-a`. The server terminates the group. |

Regenerate the file after a change to the plan workflows:

```sh
docker exec hoover4-worker sh -lc 'cd /app && uv run python tests/replay/generate_histories.py'
```

## Checks

- Each Compose history replays with the default history source.
- Each current history replays with either history source.
- Each `k3s` branch history replays with `HOOVER4_HISTORY_SOURCE=k3s-branch`.
- The `k3s` branch plan fails without that setting, and a Compose plan fails with it.
- Every prefix of a history that ends while an activity or a child runs replays. Such a prefix is the history that a restarted worker replays.
- Compose and current histories replay on one replayer.
- The generated histories hold the expected queues, claims, lost-host retry and cancellation.

Set `HOOVER4_REPLAY_HISTORIES` to a folder of captured histories to replay the histories of a deployment with [tests/unit/test_ocr_workflow_replay.py](../unit/test_ocr_workflow_replay.py).

## Processing update histories

[generate_update_histories.py](generate_update_histories.py) runs the update workflows on a local Temporal test server.
Fake activities answer by name, and the dynamic workflow of [update_history_children.py](update_history_children.py) answers the other children.
The `legacy-` set comes from the code before the update tracks, so the script runs from a checkout of that revision.
The `tracks-` set comes from the code with tracks, with an `ocr` snapshot without a selection generation.
Each of these two sets holds a coordinator run and update operations with their `RerunOcr`, `UpdateDatasetEntities` and `UpdateDatasetVectors` children.
The `selection-` set holds one `ocr` operation whose snapshot names a selection generation, and its scoped `RerunOcr` child. Generate it with `--set selection`.
The `repair-` set holds one `ocr` and `pdf_text` operation. Its `pdf_text` scan reports an earlier tombstone, and the step starts no `RerunOcr` (`pdf-text-repair-marks-v1`). Generate it with `--set repair`.
The `terminal-` set holds one `ocr` operation whose scoped run asks for terminal outcomes (`automatic-ocr-terminal-errors-v1`). One source ends with a terminal outcome and is not published. Generate it with `--set terminal`.
The `retry-` set holds one `failed_files` operation with automatic OCR errors. The step starts a scoped `retry` run of `RerunOcr` (`failed-files-automatic-ocr-v1`). Generate it with `--set retry`.
The `retryreopen-` set holds one `failed_files` operation that reopens a plan, from the code before the verification of published OCR plans. Generate it with `--set retryreopen` from a checkout of that code.
The `retryplans-` set holds the same operation with the current code. After the plans ran, the step verifies the published OCR plans of the retried files (`failed-files-ocr-publication-v1`). Generate it with `--set retryplans`.
The `strictsize-` set holds one `ocr` operation without tracks. Its strict publication asks the pattern scan for size failures (`ocr-regex-size-failures-v1`), and the file `a2` has one. Generate it with `--set strictsize`.
The `termscan-` set holds one `search_terms` operation of the code before the field comparison. The settlement compares the whole dataset. Generate it with `--set termscan` from a checkout of that code.
The `termfields-` set holds one `search_terms` operation with one `compare_search_terms_field` activity for each searchable field (`search-terms-field-comparison-v1`). Generate it with `--set termfields`.
The `pagescan-` set holds one `page_text` operation of the code before the page text generation. Its activity and its settlement scan the dataset. Generate it with `--set pagescan` from a checkout of that code.
The `pagegen-` set holds one `page_text` operation whose `rewrite_page_text_generation` activity receives the generation id of the snapshot (`page-text-generation-v1`). Generate it with `--set pagegen`.
The `advanced-` set holds one `advanced_ocr` operation whose snapshot names an advanced selection generation. The step starts a scoped `advanced` run of `RerunOcr` (`advanced-ocr-step-v1`). Its sources end `published`, `reused` and `superseded`, and only the published ones are verified. Generate it with `--set advanced`.

```sh
uv run python tests/replay/generate_update_histories.py --set tracks
```

[test_update_replay.py](test_update_replay.py) replays each history and each prefix that ends while an activity, a child or a timer runs.
It also verifies that the legacy set has no tracks patch marker and that a tracked OCR run starts no NER or embedding child.
It verifies that only the `selection-` and `repair-` histories hold the `ocr-selection-generation-v1` marker, and that the `RerunOcr` input of a `selection-` history holds the `base` selection of the generation.
It verifies that only the `repair-` histories hold the `pdf-text-repair-marks-v1` marker.
It verifies that each `run_automatic_ocr_files` input of a `terminal-` history asks for terminal outcomes, and that only the `retry-` histories hold the `failed-files-automatic-ocr-v1` marker.
It verifies that only the `retryplans-` histories hold the `failed-files-ocr-publication-v1` marker and send `verify_retried_automatic_ocr` only the operation and the dataset.
It verifies that the legacy `RerunOcr` histories have no `ocr-regex-size-failures-v1` marker, and that a `strictsize-` history indexes and verifies every file except `a2`.
It verifies that only the `termfields-` histories hold the `search-terms-field-comparison-v1` marker, and that their settlement receives one result for each field.
It verifies that only the `pagegen-` histories hold the `page-text-generation-v1` marker, that their activity input holds the generation id and no keys, and that their settlement receives the activity result.
