# Troubleshooting

Every entry here has cost hours at least once. They are written as standing properties of the
system and the failure each prevents, so a person reading cold can route from a symptom to a
mechanism without knowing the history.

The procedural half (the same ground as a checklist an agent loads mid-task) is
[.agents/skills/debugging-the-stack/](../../.agents/skills/debugging-the-stack).

## Contents

- [Two rules that come before any symptom](#two-rules-that-come-before-any-symptom)
- [Route by symptom](#route-by-symptom)
- [DNS before the application](#dns-before-the-application)
- [Networks, names and ports](#networks-names-and-ports)
- [Identify the blocked process.](#identify-the-blocked-process)
- [Pipeline errors: a messy corpus or a stall](#pipeline-errors-a-messy-corpus-or-a-stall)
- [Memory that looks like an OOM and is not](#memory-that-looks-like-an-oom-and-is-not)
- [Failures that produce silence rather than errors](#failures-that-produce-silence-rather-than-errors)
- [Timeout units](#timeout-units)
- [Migrations](#migrations)
- [A change that did not take effect](#a-change-that-did-not-take-effect)
- [The host itself is unresponsive](#the-host-itself-is-unresponsive)
- [Collect a debug report](#collect-a-debug-report)
- [Cause or workaround. Say which](#cause-or-workaround-say-which)

## Two rules that come before any symptom

**Trust the error's mechanism, not its wording.** In this system an error message routinely
names the wrong half of the problem. A message about an empty container directory named a
volume line and meant that compose could not find its environment file two directories away.
A message demanding a required environment variable came from a **stale image** whose line
numbers no longer matched the source. A symbol server reporting invalid request parameters
was reporting a session it had never been handshaked on.

Before editing the file an error points at, confirm the value it is complaining about is what
the process actually received:

```
docker exec <container> env | sort
docker compose … config          # renders absolute paths and resolved values
docker logs <container> --tail 200
```

Compare the client error with the server log.
Verify the process inputs before selecting a correction.

**Reproduce from inside the container, never from the host.** "The service is up" on the host
proves nothing. Containers on separate networks cannot address each other by name, and a
rootless container cannot reach its host's LAN address at all. It hangs rather than refuses,
which reads as the remote service being slow. The only test that counts is a request made
from inside the container that has the problem. `host.containers.internal` is the routable
name for the host.

## Route by symptom

| symptom | mechanism to check first |
|---|---|
| one container cannot reach the internet, internal names still resolve | [DNS](#dns-before-the-application) |
| connection refused or timing out between services | [networks and ports](#networks-names-and-ports) |
| something hangs and nothing is logged | [who is blocked](#identify-the-blocked-process) |
| memory sits near the limit | [a JVM committing its heap](#memory-that-looks-like-an-oom-and-is-not) |
| a parser or extractor returns nothing at all | [a missing binary](#failures-that-produce-silence-rather-than-errors) |
| a configuration value has no effect | [rendered and never read](#failures-that-produce-silence-rather-than-errors) |
| a feature quietly does nothing | [wire-format traps](#failures-that-produce-silence-rather-than-errors) |
| a migration fails naming neither file nor line | [the statement splitter](#migrations) |
| a change did not take effect after a restart | [the old image was reused](#a-change-that-did-not-take-effect) |
| a browser will not start, or "cannot connect" | [subprocesses](#failures-that-produce-silence-rather-than-errors) |
| ingestion is slow rather than broken | the pipeline's shape, not the fleet's size, [.agents/skills/tuning-the-pipeline/](../../.agents/skills/tuning-the-pipeline) |
| the machine itself is unresponsive | [host load](#the-host-itself-is-unresponsive) |

## DNS before the application

"One container cannot reach the internet" is a DNS question before it is an application
question. A container network created without upstream resolvers forwards to the host's local
resolver stub, which stops answering external queries, while **internal container-name
resolution keeps working**. The pipeline therefore looks healthy and only internet-facing
work hangs: fetching dependencies, the web-search tools.

Diagnose by comparing an internal lookup against an external one from inside the container,
and by inspecting the network's own resolver list.

**Never fix this with a per-container DNS pin in a compose file.** That cuts the container off
from the runtime's own resolver and breaks internal resolution instead. The deploy step that
creates and repairs the network pins resolvers at the network level, which is the right layer.

## Networks, names and ports

The accelerated tier is a private network with no dependency on the main stack, which is the
reason the CPU twins live on the main side. A name from one network does not resolve on the
other.

Every port is a configuration key rather than a literal to remember. A connection refused
against a hard-coded port number is usually the port having moved, not the service being
down.

An endpoint variable that is unset is a distinctive failure: the code falls back to a
loopback default meant for running outside a container, and inside a container loopback is
that container itself. The symptom is a healthy service and a caller insisting it is
unreachable.

## Identify the blocked process.

Check the runtime's view and the process's view **separately** and compare. They routinely
disagree. A workflow service reporting an activity as started does not mean the worker is
running anything. Low CPU means blocked on I/O or a lock, not slow work.

To see Python stacks, the profiler needs a capability these containers drop; attach from a
sidecar sharing the target's pod and process namespace with that capability added. **A thread
dump ends the guessing immediately. Reach for it earlier than seems necessary.**

A synchronous call on the event-loop thread stalls an activity indefinitely **while
heartbeats keep flowing**, so it is never retried and never fails. The dump is the only thing
that shows it.

## Pipeline errors: a messy corpus or a stall

A reprocess writes error lines steadily, and log volume alone cannot tell you which of two
very different situations you are in. The distinction is whether anything is still growing.

- **Errors accumulating while `text_content` grows is a messy corpus.** The activity
  *succeeds*, records a `processing_errors` row, and the plan moves on. Malformed mail and
  files that merely claim to be archives produce these by the dozen, and they are not a fault.
- **The same error repeating verbatim while nothing grows is a stall**, and it needs a code
  fix rather than patience.

So the test is not how many errors there are but whether the stage tables are advancing:
count rows in `text_content` for the collection, sample the error text to see whether it
varies, and compare both a minute apart. Identical text plus a flat count is the stall.

One reading to avoid while you are there: a stage showing no activity is not evidence of a
hang if an earlier stage is busy. The stages run in order, so a collection in parsing
legitimately shows nothing in embedding at that instant, and a single sample taken then looks
alarming and means nothing. Sample twice.

## Memory that looks like an OOM and is not

A JVM sized with equal minimum and maximum heap commits its whole heap at boot, so the
container's resident memory can remain below the cgroup limit from the first second of uptime
whether it is doing anything or not. A history store configured with a four-gigabyte heap
reports nearly six gigabytes of a six-gigabyte limit while using a third of that heap.
Reading it as "about to run out" is wrong every time, and the same applies to every other JVM
here.

Ask the runtime instead. The node tools report heap used against heap maximum, garbage
collection time against uptime, and dropped messages per stage. **A healthy node is a low
heap fraction, collection well under one per cent of wall time, and zero drops.**

Read anonymous memory and file-backed cache separately in the cgroup memory statistics.
The runtime total includes reclaimable page cache.
Read JVM heap usage and garbage collection counters to assess the JVM's memory pressure.

## Failures that produce silence rather than errors

**A shelled-out binary that is not in the image fails silently when the wrapper catches the
missing-file error.** A PDF text extractor called a binary that was never installed; the
wrapper returned nothing and the caller read that as "this PDF has no text", so every PDF
ever ingested produced zero rows from that path and it read as a property of the corpus. When
a parser produces suspiciously little, check that the binary exists in the image *before*
reading any of its code.

**Configuration that is rendered but never read is false.** Several knobs have reached a
worker's environment with no consumer. When adding a key, grep for its consumer in the same
change, or write it down as not-yet-implemented.

**Two wire formats fail as silence.** The workflow engine deserialises an activity argument
into its *annotated* type, so an unannotated parameter arrives as a plain dictionary and the
feature quietly does nothing. And an enum column takes the **name** on insert and returns the
**ordinal** on read, so a read-side comparison against the name matches nothing and raises
nothing.

**A result row binds by column name**, an alias shadows the column it derives from, and an
aggregate returns a row even over an empty match, so "there is a row" is not "there is
data".

**A child process on an undrained pipe wedges, and it looks like a hang in your code.** A
browser in a container writes a continuous stream of errors to standard error; on a pipe
nobody reads, that pipe fills and the child blocks on write. Every subprocess launch needs
its output either drained by a task or sent to the null device.

**A library that "cannot connect to the browser" may never have launched one.** Given an
explicit host and port, some drivers treat that as *attach to something already running* and
silently skip the launch, then blame your privileges. Prove the endpoint exists from inside
the container before believing the error. In the same family: a connect loop that allows a
couple of seconds against a browser that needs five or six reports a connection failure for
something that is merely still starting.

## Timeout units

**Treat every timeout unit as suspect.** The common HTTP client's timeout is in **seconds**,
so a value of 3000 is fifty minutes rather than three seconds. Use a separate connect and
read deadline so a dead host is detected in seconds while real work still gets minutes.

**Detection latency must never be tied to how long the slowest legitimate run takes**, which
is what a single total timeout does.

The same principle has a sharper form in the pipeline: **a heartbeat deadline is also a slot
lease.** Widening it multiplies the failures it was meant to prevent, because every second of
the deadline is a second a slot stays held by an activity nobody is waiting on. Reduce how far
the machine is oversubscribed; never reduce the detector's sensitivity.

## Migrations

**The migration runner splits on the statement separator without parsing SQL.** Three ways to
break it, all failing with an error that names neither the file nor the line:

1. a separator inside a comment literal attached to a column or table;
2. a separator inside a line comment;
3. **prose after the final statement terminator**, which contains no stray separator at all,
   becomes a comment-only fragment, and reaches the server as an empty query.

Put explanatory comments **above** the statement they describe. The parity test covers all
three.

## A change that did not take effect

Bringing containers up reuses existing images and containers. A change to a `Dockerfile`, a
build context, an ignore file, or anything the image copies in rather than mounts, needs a
rebuild, and the build output read in full, not tailed.

A generated environment file hand-edited is overwritten by the next deploy, and looks like it
worked until then.

## Verify known failure conditions.

Each of these presented as something other than what it was.

**Every route returns 500 with nothing logged, repeatedly, a few seconds after start.** A
supervisor that kills by the pid in a pid file, having only checked that *something* is alive
at that pid, will eventually kill the wrong process: pid files survive restarts and pids are
recycled. It killed the website's own binary seconds after launch, and each restart repeated
it. A supervisor must confirm the process is the one it means: `/proc/<pid>/cmdline`, not
liveness alone.

**A 502 immediately after a deploy is expected, not a fault.** The deploy command returns
about five minutes before the site serves, because the release build runs inside the
container. Wait for it before diagnosing anything.

**A log line that no log level can filter** is a `println!` rather than a logging call.
Searching for the message text finds it faster than adjusting log configuration that was never
going to apply.

**Deleting an apparently unreferenced page can break something with no build error.** An asset
bundle held alive by a `#[used] static … asset!()` binding is loaded by literal URL, so nothing
in the source refers to it. Removing the page that carries the binding compiles cleanly and
404s the feature at runtime. Before deleting a page, search for what its assets are named, and
for references to the page.

## The host itself is unresponsive

The load average plus a process list sorted by CPU names the cause in one step. Three things
that are commonly got wrong:

- **Check the owner column.** More than one account may run its own container runtime on a
  shared machine, so the process at the top of the list is not necessarily yours, and killing
  your own work will not help when it is not.
- **Prefer renicing an in-flight build's process tree to killing it.** A build most of the way
  through has already paid for gigabytes of downloads; renicing restores interactive
  responsiveness without discarding that.
- **Load average lags the fix**, because it counts runnable tasks. Judge by the top
  processes' CPU share and by whether the machine responds, not by the number.

## Collect a debug report

[scripts/collect-debug-report.py](../../scripts/collect-debug-report.py) collects the state of one deployment into one zip file.
It uses the Python standard library only, and runs on Python 3.9 and later. It only reads.
It starts, stops and changes nothing. It reads the OCR constants of the worker code and the
Tesseract `/health` answer. It sends 6 short NER requests, 4 EasyOCR `/health` requests and one
EasyOCR request of a corpus page to the GPU tier to measure their time. `--ai-probes 0` skips
the GPU tier requests. Run it on the host of the deployment, from the root of the checkout:

```
python3 scripts/collect-debug-report.py
```

Read `summary/verdict.txt` first. Use `--deployed-at` for a deployment check and
`--expect-limit NAME=SIZE` for each limit that the deployment requires.

If `docker ps` needs root on the host, run the command with `sudo`. A run takes 1 to 4
minutes. The script writes `tmp/hoover4-debug-<host>-<UTC time>.zip` in the checkout.
Git ignores `tmp/`. `--out-dir` writes the zip to another folder. `--help` lists the other
flags, for example the log window `--since` (default `72h`).

### Missing and unavailable evidence

The verdict checks each evidence file before a check reads it, and writes the result to
`summary/evidence-completeness.tsv`:

- `OK`: the query or summary completed, and the first line is the expected header.
- `UNKNOWN`: the file is missing, empty or truncated, or its query timed out or failed. A query
  that did not complete writes its output to `<file>.partial`. A check that needs such a file
  says UNKNOWN, apart from a count of zero.
- `unavailable`: the schema or the logs of this deployment cannot hold the evidence, for example
  a table or a column that an older deployment does not have. The file `<file>.unavailable`
  holds the reason. The run continues.

The expected collections are the live rows of `Hoover4_Processing.collections` and the
collection databases. Each of them must have every per-collection file.

### OCR evidence

The per-collection OCR files keep `collection_dataset`, the hash, the source kind and the
engine apart, so they count files that an update selects:

- `ocr-variants-histogram.tsv`, `ocr-result-variants-histogram.tsv` and
  `ocr-part-variants-histogram.tsv` count files by the number of labels of one engine, in the
  text labels, the `pdf_ocr_results` rows and the `pdf_ocr_parts` rows. `terminal_error` marks
  files with a non-retryable automatic OCR error. `ocr-terminal-errors.tsv` counts those errors
  by class. The verdict says WARN when a file has more than one label of one engine.
- `ocr-language-vote.tsv` applies the document vote of automatic OCR in SQL, with the constants
  and the installed Tesseract models of the deployed worker (`shared/ocr-constants.json`). It
  counts the documents of each reason, the documents where the page majority and the box
  majority differ, and the documents whose second language has at least half the boxes of the
  first. `unresolved_script` documents are PDFs with text pages and no vote.
- `ocr-undecodable-history.tsv` compares the earlier OCR text of each undecodable page of the
  files with an `undecodable_with_historical_text` error with the pass of the document vote.
- `automatic-ocr-plan-digests.tsv` reads the plan JSON: the capability digest, the model counts,
  the EasyOCR unavailable flag, the policy and the selection diagnostics. `state_changed_day` is
  the day of the plan row revision. A superseded plan gets a new revision, so for that row the
  day dates the supersession, not the creation.
- `clickhouse/ocr-capability-observations.tsv` holds the `server_settings` rows whose key
  contains `capabilit`.
- `text-size.tsv` and `text-largest-rows.tsv` give the largest stored texts and their size as
  escaped JSON, which is the size in a regex scanner request.
- `ocr-cp1252-parts.tsv` counts the live parts whose stored page text has a character outside
  Windows-1252, for each engine, languages and text layer version. The `pdf_text` step reads
  the PDF of each such part of layer 1.

### Worker measurement lines

The whole-log reader summarises two kinds of worker log lines:

- `[ocr-phase]` lines (format in the Readme of `tasks/P3_parse_files`) go to
  `summary/ocr-phases.tsv` and `summary/ocr-phases.json`, with the p50 and p95 of each phase,
  the share of reused files, and the phases and measurements that no line holds.
- `[ner-request]` lines go to `summary/ner-request-lines-per-hour.tsv`. The format is one line
  for each NER request, also a failed one:

  ```
  [ner-request] ms=<n> chars=<n> texts=<n> status=<code|error> queue_ms=<n|unavailable> service_ms=<n|unavailable>
  ```

  `status` is the HTTP status code, or `error` when no answer arrived. `queue_ms` (the wait
  for an NER slot) and `service_ms` (the inference time) are the timing fields of the AI
  server answer. A server without these fields gives `unavailable`. The worker code is in
  [extract_ner_from_text.py](../../main_services/processing/tasks/P4_extract_entities/extract_ner_from_text.py).

`summary/ner-gap-estimate-per-hour.tsv` estimates the NER request time from the time between
two progress lines of one plan. It is an estimate: a gap holds the wait for a NER slot and the
work between two requests.

### NFS latency

`shared/nfs-op-latency.tsv` compares two reads of `/proc/self/mountstats`, made immediately
before and after the sleep of `--nfs-seconds`. `window_s` is the measured time between the two
reads. A row whose first or second sample is missing, or whose counters went down, has
`rejected` in `status` and no window values. A window without an operation of a type gives
`unavailable` latency for that type.

The copies replace the value of each environment variable and ini key whose name contains
`KEY`, `SECRET`, `PASSWORD`, `TOKEN` or `CREDENTIAL` with `<redacted>`. The zip still holds
host names, addresses, collection names and log lines. Read it before you send it outside the
team.

The zip holds one folder, with these files and folders:

| path | what it holds |
|---|---|
| `README.txt` | the run time, each hoover4 container with its health, restarts and OOM flag, and the non-zero log signatures |
| `manifest.json` | each command the script ran, with its exit code, its run time and its error |
| `summary/evidence-completeness.tsv` | the status of each expected evidence file: `OK`, `UNKNOWN` or `unavailable` |
| `summary/ocr-phases.tsv`, `summary/ner-request-lines-per-hour.tsv`, `summary/ner-gap-estimate-per-hour.tsv` | the measurement lines of the whole worker log, and the NER estimate from progress lines |
| `summary/log-patterns.txt`, `summary/log-signatures.json` | the most frequent line patterns and the count of each known failure signature, for each captured log |
| `host/` | CPU, memory, disks, kernel settings, process lists, `dmesg`, and the kernel and OOM journal |
| `repo/` | the ini files, the generated `.env` files, the Git state, and the rendered compose configuration |
| `engine/` | the container engine version, the containers, their events of the last 7 days, and three `stats` samples |
| `containers/<name>/` | `inspect.json`, a summary, and the processes and cgroup counters of each running container |
| `logs/<name>.log` | the log of each container over the `--since` window |
| `lifetime-logs/` | the error lines and operation lines of the whole log of the key containers, and a count per hour of each signature |
| `timeseries/` | CPU, throttling, memory and network of each container, sampled from the host for 180 s, and `summary.json` with the peak memory |
| `temporal/` | cluster health samples, workflow counts, the running workflows, stuck workflow tasks, pending activities, task queues, and the histories of the workflows that the worker log names as failing |
| `cassandra/` | `nodetool` output, memory, NUMA, configuration and the Cassandra logs |
| `elasticsearch/` | cluster health, indices and thread pools of the Temporal visibility store |
| `clickhouse/` | tables, errors, the query log, operations, operation failures, task runs, and one folder for each collection with error and plan counts, task run times for each hour of 30 days, NER and OCR detection output for each hour, and the OCR evidence above |
| `shared/` | NFS operation latency over a measured window of about 30 seconds, the round trip to each NFS server and to the GPU tier, the OCR constants of the worker, and the GPU `/health`, NER and EasyOCR probes |
| `manticore/`, `garage/`, `redis/` | the status of each store |
| `worker/<name>/` | the processes, environment, Python packages and memory of `hoover4-worker` and `hoover4-ops` |
| `datasets/shape.json` | the file count and the largest folders of each disk dataset |

## Cause or workaround: say which

A stalled workflow activity can be cleared by failing it explicitly, and that is a
**workaround**: it proves the retry path works and says nothing about why the task was lost.
The same applies to a restart that clears a symptom, a retry that happens to succeed, and a
value nudged until the error stops.

Report the difference plainly. A fix names the mechanism; anything else names what it
unblocked.
