# AgentBox Flight Recorder: build plan

This file is the full brief. Read it all before writing code, then build one
stage at a time and stop at each checkpoint.

## 1. Goal

AgentBox runs an AI agent's commands in a locked-down Docker sandbox on one
computer. Add a flight recorder that can:

1. **Record** every command, its output and its file changes.
2. **Undo** the workspace to any earlier step without erasing history.
3. **Ask** the owner before the agent reaches a new website.

It is a small tool that works and has honest limits.

**The demo to aim for:** an agent works on a small project and a timeline fills
in. It pauses for a website and the owner allows it. It deletes the code by
mistake, and the owner undoes to the step before.

**Not in scope:** Kubernetes, microservices, cloud hosting, user accounts,
reading encrypted traffic, or running several commands at once in one run.

## 2. What exists today

A Python 3.10+ package with no runtime dependencies. All 29 tests passed on
Linux with Docker 29.10. It has not been run on Windows yet.

| File | Holds |
| --- | --- |
| `agentbox/manager.py` | `Manager`: create, exec, pause, delete, read and write files through the `docker` command |
| `agentbox/server.py` | JSON API with one bearer token, `/sandboxes` routes |
| `agentbox/cli.py` | `run`, `create`, `exec`, `ls`, `pause`, `resume`, `rm`, `put`, `get`, `doctor`, `serve` |
| `tests/test_agentbox.py` | Tests against real containers |

Facts that shape the design:

- `/workspace` and `/tmp` are in-memory mounts. `docker diff` does not show
  changes there, and any container restart empties them.
- The root filesystem is read-only. Agent code runs as user `1000:1000` with no
  capabilities. The keep-alive process runs as a different user.
- The container is removed when its time limit (TTL) ends.
- `Manager._exec` caps output in memory. It is not suitable for streaming a
  snapshot. File helpers are capped at 20 MB.
- `agentbox run` already means "one command in a throwaway sandbox". Keep that.

## 3. Rules for the whole build

- Python standard library only. `pytest` is the only development dependency.
- Existing commands, routes and tests keep working unless this plan says otherwise.
- Keep one local application. Do not add a file until its stage needs it.
- Everything from the sandbox is untrusted: output, file names, contents, tar
  streams and host names.
- Never mount the Docker socket, the database or the object store in a sandbox.
- Never unpack agent files onto the host's disk.
- If recording or the network gate fails, stop and say so. Never continue silently.
- Never skip or weaken a test to make it pass.
- Must work on Windows with Docker Desktop, and on Linux. Use `pathlib`, pass
  commands as lists, and avoid `fcntl`, `os.fork` and shell-only features.

## 4. Architecture

```mermaid
flowchart LR
    A[Agent, agent token] --> S[HTTP API]
    O[Owner: CLI or timeline page, owner token] --> S
    S --> R[Recorder]
    R --> M[Manager]
    M --> B[Sandbox container]
    R --> D[(SQLite + object store)]
    B -->|only way out| G[Gate container]
    G <-->|JSON lines over stdin/stdout| R
    G --> I[Internet]
```

| New file | Stage | Holds |
| --- | --- | --- |
| `agentbox/store.py` | 1 | SQLite schema, object store, manifests |
| `agentbox/recorder.py` | 1, 2 | Runs, steps, snapshots, diffs, undo |
| `agentbox/timeline.html` | 3 | The page: one file, no build step |
| `agentbox/gateway.py` | 4 | Proxy that runs inside the gate container |

The CLI, HTTP API and Python library all call `Recorder`. No logic is duplicated.
Remember to add `timeline.html` and `gateway.py` as package data where needed.

### Terms

- **Run:** one agent task. It has a stable ID and outlives any container.
- **Step:** one recorded action. Numbered from 0 in each run. Step 0 is the
  starting workspace.
- **Snapshot:** the full list of workspace files after a step.
- **Generation:** one container used by a run. Undo and recovery start a new one.

## 5. Storage

Data directory: `AGENTBOX_DATA` if set, else `%LOCALAPPDATA%\agentbox` on
Windows, else `~/.local/share/agentbox`. Make it readable by its owner only where
the system supports that.

```text
agentbox.db
objects/ab/ab12...   file contents and long output, named by SHA-256
```

| Table | Main columns |
| --- | --- |
| `runs` | `id`, `name`, `created_at`, `settings` (image, limits, TTL), `status`, `lease_owner`, `lease_until` |
| `generations` | `run_id`, `number`, `sandbox_id`, `status`, `created_at`, `ended_at`, `end_reason` |
| `steps` | `run_id`, `number`, `kind`, `status`, `command`, `exit_code`, `duration`, `stdout_hash`, `stderr_hash`, `truncated`, `started_at`, `ended_at`, `generation`, `snapshot_id`, `target_step`, `note` |
| `snapshots` | `id`, `run_id`, `complete`, `skipped` (paths and reasons) |
| `snapshot_files` | `snapshot_id`, `path`, `type`, `mode`, `size`, `object_hash`, `link_target` |
| `network_requests` (stage 4) | `id`, `run_id`, `step_number`, `host`, `port`, `asked_at`, `decision`, `decided_at` |

Step `kind`: `start`, `exec`, `write`, `undo`, `reset`, `resume`.
Step `status`: `running`, `ok`, `failed`, `timed_out`, `interrupted`.

Rules:

- Use WAL mode, foreign keys and a `user_version` schema number.
- Write an object to a temporary file, flush it, then rename it into place. Commit
  the database row only after that. A crash may leave an unused object, but never
  a row that points to a missing one.
- Check an object's hash when reading it back.
- Snapshots and steps are never edited after they finish.

## 6. Recording a step

1. **Take the run's lease** in a `BEGIN IMMEDIATE` transaction. Another active
   command returns a conflict (HTTP 409). Renew it while working. It must work
   across processes, because the CLI and server can run together.
2. Insert the step as `running` before touching Docker.
3. Run the command through `Manager`.
4. **Stop leftover processes** owned by the agent user, using the logic in
   `Manager._kill_all`. Otherwise a background process can change files after its
   command ends and blur the history. `_kill_all` returns `True` if it had to
   restart the container, which empties the workspace.
5. Take the snapshot, even if the command failed or timed out.
6. Finish the step and release the lease.

A file written through the API is a step of kind `write`, using the same path.
Reading a file is not a step.

### Taking a snapshot

Stream `tar -cf - .` out of `/workspace` as user `1000:1000`. Parse it with
`tarfile` in stream mode (`r|`), and hash each file as it passes. Never call
`extract` or `extractall`.

| Entry | What to do |
| --- | --- |
| Regular file | Store the contents and mode |
| Directory | Store the path and mode, so empty directories survive |
| Symlink | Store the target as text. Never follow it |
| Hard link | Store as a regular file with the same contents |
| FIFO, device, socket | Skip it and list it in `skipped` |
| Absolute path or `..` | Reject the snapshot |

Limits, all configurable: 512 MB in total, 50,000 entries, 60 seconds. Enforce
them on the stream. **A 1 TB sparse file takes no space in the sandbox but makes
`tar` send 1 TB of zeros**, so file sizes inside the sandbox prove nothing. On a
limit, kill the `docker exec` client and any `tar` left inside.

If a snapshot is not complete, set `complete = 0`, show a clear warning on that
step, and don't offer it as an undo target. A file with mode `000` causes this:
`tar` exits with code 2. The next diff compares with the last complete snapshot.

### When the workspace disappears

| Cause | What to do |
| --- | --- |
| A timeout or runaway process forced a restart | Finish the step as `timed_out`. Add a `reset` step, and rebuild a new generation from the last complete snapshot |
| The container's TTL ended | On the next command, add a `resume` step and rebuild from the last complete snapshot |
| AgentBox itself stopped mid-step | When the lease expires, mark the step `interrupted` and rebuild from the last complete snapshot |

Never record these as the agent deleting its files.

## 7. Undo

`undo(run, to_step)`:

1. Take the lease. Check that the step belongs to this run and its snapshot is complete.
2. Create a new sandbox with the same settings.
3. Build a tar stream in memory-safe chunks from the manifest and send it to
   `tar -xf - --no-same-owner` inside the new sandbox, as user `1000:1000`.
4. **Verify:** snapshot the new sandbox and compare it with the target manifest.
5. In one transaction, make the new generation current and add an `undo` step
   with `target_step`.
6. Only then remove the old sandbox.

If anything fails before step 5, remove the new sandbox and leave the old one
untouched. This briefly needs one extra sandbox, so allow it past
`max_sandboxes` for undo only.

Undo itself can be undone, because old steps and snapshots stay. To decide which
steps show as "undone", walk back from the last step: an `undo` step jumps to its
target, and any other step goes to the one before. Steps not visited are undone.

## 8. Commands and API

```text
agentbox start [--name NAME] [--from DIR] [limits]   start a run, print its ID
agentbox step RUN [--timeout S] -- COMMAND...        run and record a command
agentbox runs                                        list runs
agentbox log [RUN]                                   list steps (default: latest run)
agentbox show RUN STEP                               output and file changes
agentbox undo RUN --to STEP                          restore the files
agentbox export RUN [--step N] --to FILE.zip         save files as a zip
agentbox forget RUN                                  delete a run and its history
```

- `--from DIR` copies a project in as step 0. Don't follow symlinks out of the
  directory. Skip `.git`, and print what was skipped.
- `export` writes a zip and never unpacks it.
- `forget` asks for confirmation. It removes objects that no other run uses.

| Route | Who | Purpose |
| --- | --- | --- |
| `POST /runs` | Owner | Start a run |
| `GET /runs`, `GET /runs/{id}` | Owner | List, inspect |
| `POST /runs/{id}/exec` | Agent, owner | Run and record a command |
| `PUT`, `GET /runs/{id}/files?path=` | Agent, owner | Write (recorded) or read a file |
| `GET /runs/{id}/steps?after=N` | Owner | Timeline, polled by the page |
| `GET /runs/{id}/steps/{n}` | Owner | Output and file changes |
| `GET /runs/{id}/steps/{n}/files?path=` | Owner | A file as it was at that step |
| `POST /runs/{id}/undo` with `{"to": 8}` | Owner | Undo |
| `GET /approvals`, `POST /approvals/{id}` | Owner | See and answer website requests (stage 4) |
| `/sandboxes...` (existing) | Owner | Would bypass recording, so agents can't use it |

### Two tokens

The server has one token today, so an agent could approve its own requests.

- `AGENTBOX_OWNER_TOKEN`: everything. The existing `AGENTBOX_TOKEN` becomes a
  fallback name for it, so current scripts still work.
- An **agent token for each run**, printed by `start`. It works only on that
  run's `exec` and `files` routes. Store only its hash.

Compare tokens with `hmac.compare_digest`. Never put either token in the sandbox.

This protects against an agent that only has the HTTP API. An agent that can run
commands directly on the owner's computer can use Docker itself, so AgentBox
can't contain it. Say this in the README.

## 9. Timeline page

`GET /` serves one local page. `docs/mockup/Main.dc.html` is the approved design.
It is now only in the git history, at the Stage 4 commit.
It needs its own viewer, so opening it directly in a browser won't work. Read it
for the layout, colours, wording and behaviour, then write plain HTML, CSS and
JavaScript with no external files or fonts.

- Orange recording strip: commands, lines changed and websites, per step.
- Step list with filters: All, Files, Websites, Failed.
- Step details: command, output and file differences.
- Workspace files at the chosen step.
- "Undo to here", with a confirmation that says what will change.
- A black bar for a waiting website request.

Security:

- Put sandbox data on the page with `textContent`, never `innerHTML`.
- Send a strict Content-Security-Policy with no external sources.
- `serve` prints a link with the owner token after `#`. The page moves it to
  `sessionStorage` and clears it from the address.
- Check the `Host` header against the listening address, to stop DNS rebinding.
- Show binary or very large files as a size and hash, not as text.

## 10. Network gate

Build this last. A run without `--network ask` has no network at all.

### Shape

- Each run gets its own Docker network, created with `--internal` and
  `com.docker.network.bridge.gateway_mode_ipv4=isolated`. The sandbox joins only this one.
- A gate container joins that network and a normal one. It is the only way out.
- The gate runs `gateway.py` from the standard Python image, with the same
  hardening as a sandbox. It must not get the Docker socket or either token.
- AgentBox starts the gate with `docker run -i` and talks to it in JSON lines
  over stdin and stdout. This needs no open port, so it works the same on Windows
  and Linux. **If AgentBox stops, stdin closes and the gate exits, so traffic is blocked.**
- Runs that use the gate need `agentbox serve` running.

If the installed Docker does not support the isolated mode, refuse `--network
ask` with a clear message. Don't fall back to a weaker network. Add this check to
`agentbox doctor`.

`HTTP_PROXY` and `HTTPS_PROXY` (and lower-case versions) only tell well-behaved
programs where the gate is. The missing route is what enforces the rule.

### Decisions

| Answer | Meaning |
| --- | --- |
| Allow once | This host and port, until the current command ends |
| Allow for this run | This host and port, until the run ends |
| Block | Refused until the current command ends |
| No answer in 2 minutes | Block |

- Hold the connection while waiting. If the program gives up first, keep the
  question open and remember the answer for its retry.
- Several requests for one host share one question.
- **Pause the command's own timeout while a question is open.** The default
  command timeout is 30 seconds and a question can last 120, so without this the
  command would be killed while the owner is deciding.

### Checks in the gate

- Accept `CONNECT` to port 443 and plain HTTP to port 80. Refuse the rest.
- Normalise the host: lower case, no trailing dot, IDNA. Refuse raw IP addresses.
- Look up the address in the gate, check it, then connect to **that same address**.
- Refuse private, loopback, link-local, multicast, reserved and cloud metadata
  addresses, in IPv4, IPv6 and IPv4-mapped IPv6 form.
- Handle one plain HTTP request per connection, so that a second one can't slip
  past the check.
- Limit header size, open connections and idle time.

## 11. Stages

Start each stage by reading the code it touches. End it by running the full test
suite, updating the README, and stopping for review.

### Stage 0: baseline

- [ ] `git init` and commit the code as received.
- [ ] `docker version` works. On Windows, start Docker Desktop first.
- [ ] `pip install -e ".[dev]"`, then `agentbox doctor`, then `pytest`.
- [ ] Fix any Windows-only failure before adding features.

**Checkpoint:** all 29 tests pass on this computer.

### Stage 1: record

Build `store.py`, `recorder.py`, and `start`, `step`, `runs`, `log`, `show`.
Add the `/runs` routes and the two kinds of token.

Tests:

- [ ] Added, edited, deleted, renamed and binary files appear under the right step.
- [ ] A failed command still records its file changes.
- [ ] Empty directories, file modes, symlinks and odd file names survive.
- [ ] A symlink to `/etc/passwd` is stored as text and never followed.
- [ ] A background process can't change files after its step ends.
- [ ] A 1 TB sparse file stops at the limit and marks the snapshot incomplete.
- [ ] A mode `000` file marks the snapshot incomplete, with a reason.
- [ ] A reset is recorded as a reset, not as deleted files.
- [ ] An expired container resumes with its files.
- [ ] Two commands at once: one runs, one gets a conflict.
- [ ] Killing AgentBox mid-step leaves the step `interrupted`, and the run usable.
- [ ] An agent token can't list runs, use another run, or reach `/sandboxes`.
- [ ] The same file contents are stored once.

**Checkpoint:** `agentbox log` tells the true story of a run.

### Stage 2: undo

Build `undo`, `export` and `forget`.

Tests:

- [ ] Contents, modes, symlinks and empty directories match the target step.
- [ ] Undoing an undo works, and "undone" steps are worked out correctly.
- [ ] A failed restore leaves the old sandbox and its files in use.
- [ ] A damaged object is detected and stops the undo.
- [ ] An agent token can't undo.
- [ ] `forget` keeps objects that another run uses.

**Checkpoint:** delete everything in a workspace, then get it all back.

### Stage 3: timeline page

Build `timeline.html` and the routes it needs. Add `examples/demo_agent.py`, a
scripted agent that plays the demo in section 1 and needs no API key.

Tests:

- [ ] Every part of the page works with the scripted agent.
- [ ] File names and output that contain HTML show as plain text.
- [ ] A wrong token or `Host` header is refused.
- [ ] The page works at phone width and with only a keyboard.

**Checkpoint:** run the demo without the command line, apart from the website request.

### Stage 4: network gate

Tests use local containers as fake websites, so they don't depend on the internet.
Because fakes have private addresses, allow test addresses only through an
explicit setting that the CLI and API can't reach.

- [ ] Direct connections, direct DNS and raw IP addresses fail from the sandbox.
- [ ] A program that ignores the proxy settings gets no traffic out.
- [ ] Allow once, allow for this run, block and no answer each work as defined.
- [ ] A held request doesn't use up the command's timeout.
- [ ] A host name that points to a private address is refused.
- [ ] Stopping AgentBox blocks all traffic.
- [ ] Two runs can't reach each other.
- [ ] An agent token can't answer a request.

**Checkpoint:** the full demo works from start to finish.

### Stage 5: publish

- [x] Merge `docs/README-flight-recorder.md` into `README.md`, and make its status true.
- [x] Add GitHub Actions that run the tests on Linux.
- [x] Measure undo time and snapshot time, and state the computer used.
- [x] Add a licence, a screenshot and a two-minute video.
- [ ] Optional: connect a real AI model to the agent API.

### Stage 6: verifier agent

A second AI agent checks the first one's work and gives a verdict. Added after the
first five stages, at the owner's request.

- It works in a new sandbox of its own, with no network, on a copy of the files after a
  step. It can't change the run.
- It has two tools: run a command, and report pass, fail or unsure. AgentBox refuses a
  pass from a verifier that has not run anything successfully.
- What the agent wrote is evidence, not instructions. A trick in a file could still fool
  the model, so a verdict is only advice. It can't undo, or answer a website request.
- Any model with an OpenAI-style chat API works, through the standard library. The key
  comes from the environment. It never reaches a sandbox, the history or the page.
- The owner starts each review, because it costs money and sends files to the provider.
- Turns, time and output are capped. Every command it ran is kept as its evidence.

- [ ] A review runs in its own sandbox and leaves the run as it was.
- [ ] A pass without evidence is refused. So are malformed answers.
- [ ] The key appears nowhere outside the request to the model.
- [ ] An agent token can't start or read a review.
- [ ] Provider errors, a forgotten run and a stopped AgentBox each end the review clearly.
- [ ] The page starts a review, and shows its progress and verdict.

**Checkpoint:** a real model reviews the demo run.

## 12. Limits to state in the README

- Undo restores files in `/workspace`. It can't restore `/tmp` or running
  programs, or take back a web request.
- Processes left running are stopped after each command, so a development server
  can't stay up between steps.
- The gate sees a website's name, not the encrypted data. An allowed website can
  still be used to leak data.
- History can contain secrets that the agent printed or saved. It stays on the
  owner's computer and is not encrypted.
- Containers share the host's kernel. Use gVisor for hostile code.
- The idea is not new. Tilde, NVIDIA OpenShell and restory cover parts of it.
