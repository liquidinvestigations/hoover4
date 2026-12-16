# Deploying

`./deploy` at the repository root is the only entry point of the Compose deployment. It renders
configuration, repairs the container network, and then drives the container runtime.
[The cluster deployment](../../k3s/Readme.md) renders Kubernetes objects from the same Compose files.
[The cluster installation manual](k3s/Cluster_Installation.md) installs a cluster site.

## Contents

- [The flags](#the-flags)
- [Configuration flows one way](#configuration-flows-one-way)
- [Secrets](#secrets)
- [Before you deploy anything](#before-you-deploy-anything)
- [Verify tasks outside deployment.](#verify-tasks-outside-deployment)
- [Reading a build](#reading-a-build)
- [Resetting](#resetting)
- [After a deploy](#after-a-deploy)
- [Roll out an update to some collections first](#roll-out-an-update-to-some-collections-first)

## The flags

```
./deploy                    # main stack up
./deploy --build            # build images first, then up
./deploy --ai-services      # the standalone accelerated tier instead
./deploy --down             # stop the selected side
./deploy --reset            # down, then empty this side's volume folders
./deploy --reset-caches     # with --reset: also wipe the model caches
./deploy --reset-temporal   # drop the workflow history and visibility stores only
./deploy --check           # validate hoover4.ini for both sides, change nothing
./deploy --check --ai-services  # validate only the GPU side of a GPU host file
./deploy --print-env        # render the environment files and show them, start nothing
./deploy --print-command    # show the compose invocation, run nothing
```

The two sides are never brought up by one command. The main stack is the pipeline, the
datastores, the website, the MCP servers and the CPU model twins; the accelerated tier is a
separate compose project on its own private network.

A normal deployment uses these steps:

1. Create `[storage] volumes_path` and one folder in it for each volume of the side, then
   preflight the configuration and the runtime.
2. Render the generated `.env` beside the compose files, and print whether it changed.
3. **Create or repair the container network, with its upstream resolvers pinned**, before
   compose runs. Without that the network's DNS forwards to the host's local resolver stub
   and every external lookup from inside a container wedges, while container-name
   resolution keeps working, so the stack looks healthy and only internet-facing work hangs.
4. Give each volume folder the owner its service writes as, in a one-shot container, then
   bring the selected side up.
5. On the main side, bring the symbol-navigation server up last, **as its own compose
   project**, so nothing a `down` or a `--reset` selects can take out the connection an agent
   is working through.

After a Podman build, deployment compares complete image identifiers.
It recreates services that still use an older image.

## Configuration flows one way

`hoover4.ini` at the repository root is the single source. It is gitignored. Two
samples ship beside it, `hoover4.ini.release` and `hoover4.ini.development`. Release
is the default a fresh checkout copies. Development runs the development server,
and it turns on a container that bypasses sign-in. [deploy.py](../../deploy.py) renders `hoover4.ini` into the generated `.env` files
next to the compose files.

**Never hand-edit a generated `.env`.** The next deploy overwrites it, and until then the
change looks like it worked.

- **Ports are configuration keys, not literals.** Read the key; never hard-code the number.
  The website's port is the one exception, because a person types it.
- **A key that is rendered and read by nothing is false.** When adding one, grep for its
  consumer in the same change, or record it as not-yet-implemented.
  [Configuration reference](Configuration_Reference.md) is the list, with the consumer of
  each.

## Secrets

Secrets are **files outside the repository**, bind-mounted read-only. No key value goes into
a tracked file, a script, or a log line. The configuration names the path, and the container
reads it.

Host addresses, users and credentials for a particular deployment live in
`INFRASTRUCTURE_INVENTORY.md` at the repository root, which is local and gitignored.

## Before you deploy anything

**Check what is in flight.** A deploy restarts containers, and the end-to-end verification
runs for tens of minutes inside the worker. Restarting it kills the run outright.

```
docker ps --format '{{.Names}}\t{{.Status}}'
uptime
```

Batch your fixes so one restart serves several. On a shared machine, check the owner column
of the process list before concluding that the load is yours.

**Check whether the diff is one you may deploy under live executions.** A running workflow
replays its history against the code deployed *now*. An activity change is free: its
results are already in the history and the new code only runs for the next call. A
workflow change (the order of its commands, the ids it gives its children, a loop, a
timer) makes the replay disagree with the history, and the execution wedges with a
non-determinism error until someone terminates it. A workflow change therefore requires no
live executions of the workflows it touches: drain the queue, or terminate what is running
and re-drive it, and only then deploy.

```
.agents/check-workflow-diff.py
```

Exit 0 means activity-only, deploy whenever. Exit 1 names the workflow files and means
drain first. The worker's own restart is graceful. In-flight activities get
`worker_graceful_shutdown_seconds` to finish before they are cancelled, and the container's
stop grace period is derived from the same key, but no graceful period helps a replay that
no longer matches its history.

## Verify tasks outside deployment.

**Bringing containers up is a no-op with opinions rather than a deployment.** It reuses
existing images and containers, so a broken build context, a changed ignore file and new
environment all stay invisible until something forces a rebuild or a recreate. After changing
anything that feeds a build, run `--build`.

**`--reset --build` does not rebuild.** The reset path returns before the build path is
reached. It is two commands: `./deploy --reset`, then `./deploy --build`.

**Restarting one container fails under a rootless runtime when a sibling has legitimately
exited.** A `restart` refuses because an initialisation container is `Exited (0)`, which is
its correct final state. Stop and then start works.

**Restarting the worker by hand needs [main_services/restart-worker.sh](../../main_services/restart-worker.sh).** A direct
`docker stop` or `docker restart` kills through the drain after ten seconds however the
graceful period is configured: the runtime applies the compose file's stop grace period only
when it is the one stopping the container, and the value cannot be set on the container
afterwards. A deploy prints the number really in force. Anything else that stops the worker
(a person, a script, a supervisor) has to pass the timeout itself, which is all the wrapper
does. The wrapper restarts `hoover4-ops` with `hoover4-worker`, because both containers load
the same worker source. A running `hoover4-ops` keeps the modules that it loaded at its start,
so a change of a worker module then fails there only. `WORKER=<name>` restarts one container.

**Relative paths in a compose file resolve against the project directory** (the first
compose file's directory) not against the file that declares them. An overlay in a
subdirectory therefore points somewhere else entirely from where it reads as pointing.
`./deploy --print-command`, and `docker compose … config`, render the absolutes.

## Reading a build

Never judge a build from its last fifty lines: the interesting failure is usually thousands
of lines above the end, and reading only the tail has cost a full rebuild cycle to recover.
Redirect the whole run to a file and grep it:
[.agents/skills/deploying-the-stack/scripts/deploy-logged.sh](../../.agents/skills/deploying-the-stack/scripts/deploy-logged.sh) does exactly that and prints
the exit status on its own line.

**Build parallelism is bounded by one build argument**, which feeds every backend's own
spelling of it: the make, cmake, cargo and thread-cap variables are set as a group. Missing
one of them loses the bound and takes the machine down with it.

## Resetting

Every volume is a folder `<volumes_path>/<volume name>` that the compose files bind-mount.
A reset stops this compose project and then **empties the folders** of its side, in a
one-shot container, because the files belong to the uids of the services. It never removes
a folder or `volumes_path`, and it touches no other path. The `VOLUMES` table in [deploy.py](../../deploy.py)
gives each folder its reset class.

Preserved across a reset: the symbol-navigation server and its state folder, because they
are a separate project, and the model-cache folders, unless the cache flag is also given.

Lost across a reset, and worth capturing first: anything held only in the datastores that no
export reproduces. Collection display names and visibility flags are the recurring example.
A reset plus a re-ingest recreates collections with bare names.

A reset also empties the website's build-target folder, so the next deploy pays a cold release
build wherever release mode is on.

## After a deploy

Confirm from **inside** the network. A service being up on the host proves nothing about
whether the container that needs it can reach it: containers on separate networks cannot use
each other's names, and a rootless container cannot reach its host's LAN address at all. It
hangs rather than refuses.

```
docker exec hoover4-worker curl -sS --max-time 5 http://<service>:<port>/health
```

Then a page load. If something is wrong, [Troubleshooting](Troubleshooting.md) routes by
symptom.

## Roll out an update to some collections first

A deployment that raises a stage or step version makes update steps wait in every
collection. The automatic updates switch of each collection lets the update run in some
collections first. Run the commands in the worker container
(`docker exec hoover4-worker uv run python main.py ...`), or use the **Automatic updates**
switch of each collection page.

1. Turn off the automatic updates of every collection before the deployment.

   ```
   main.py automatic-updates off --all
   ```

2. Deploy. The update steps of each collection show their counts and start nothing.
3. Turn on the first collections.

   ```
   main.py automatic-updates on <collection>
   ```

4. Verify the result of the update operations of these collections on the operations page
   and the collection page.
5. Turn on every collection.

   ```
   main.py automatic-updates on --all
   ```

`main.py automatic-updates list` shows the stored and the effective value of each
collection and dataset. `--all` changes only the collection switches, so a dataset that
you turned off stays off. A collection that is created later is on.
