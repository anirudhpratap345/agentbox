# agentbox

Disposable Docker sandboxes for running code an AI agent wrote. One machine, no
Kubernetes, and no Python dependencies. Inspired by
[kubernetes-sigs/agent-sandbox](https://github.com/kubernetes-sigs/agent-sandbox).

## Start

You need Docker and Python 3.10 or newer.

```sh
pip install -e .
agentbox doctor
agentbox run -- python -c 'print("hello from a sandbox")'
```

Keep a sandbox around between commands:

```sh
id=$(agentbox create --ttl 600)
agentbox put $id script.py script.py
agentbox exec $id -- python script.py
agentbox pause $id; agentbox resume $id
agentbox rm $id
```

From Python:

```python
from agentbox import Manager

m = Manager()
box = m.create(memory_mb=256, ttl=600)
m.write_file(box.id, "main.py", b"print(6 * 7)")
print(m.exec(box.id, ["python", "main.py"], timeout=10).stdout)
m.delete(box.id)
```

## Timeline page

```sh
agentbox serve                   # prints a link; open it in a browser
python examples/demo_agent.py    # in another terminal: a scripted agent to watch
```

The page shows each step with its output and file differences, updates by itself,
and can undo to an earlier step. The demo agent deletes its own code, so that you
can get it back. On the way it asks to download today's exchange rates, and waits
until you allow or block that. It needs no AI model or API key.

The link holds the owner token, so don't share it. The page keeps it in that
browser tab only.

## Record a run

A recorded run keeps every command, its output and its file changes. It outlives
its sandbox: if that expires, the next command starts a new one with the same files.

```sh
agentbox start --name "Sales report" --from ./my-project   # prints the run's id
agentbox step RUN --title "Run the tests" -- python -m pytest
agentbox log                                               # steps of the latest run
agentbox show RUN 1                                        # output and differences
agentbox runs
agentbox undo RUN --to 1                                   # put the files back
agentbox export RUN --to files.zip                         # save the latest files
agentbox forget RUN                                        # delete the run for good
```

- Undo is a new step, so nothing is erased and an undo can be undone. It fills a
  new sandbox and checks it before removing the old one. If anything fails, the
  run carries on as it was.
- Undo restores the files in `/workspace`. It can't restore `/tmp` or running
  programs, or a step whose files were not all saved.
- `export` leaves out links that lead outside the folder and names that are unsafe
  on Windows, and lists them. It never replaces an existing file.
- `--from` copies a folder in. It skips `.git` and links that lead outside.
- One command runs at a time in a run. A second one is refused as busy.
- Processes left running are stopped after each command, so a development server
  can't stay up between steps.
- Only `/workspace` is saved, up to 512 MB and 50,000 entries. If some files can't
  be read, the step says so.
- Recorded runs have no network access, unless you start them with `--network ask`.
- History is kept in `%LOCALAPPDATA%\agentbox` on Windows and
  `~/.local/share/agentbox` elsewhere, or in `AGENTBOX_DATA`. **It is not encrypted,
  and it can contain secrets that the agent printed or saved.**

## Ask before a website

```sh
agentbox start --network ask     # needs Docker 28 or newer; `agentbox doctor` checks
```

The first time a command in this run uses a website, it is held, and the timeline
page asks you. `agentbox serve` has to be running for you to answer there.

| Answer | Means |
| --- | --- |
| Allow once | This website, until the command ends |
| Allow for this run | This website, until the run ends |
| Block, or no answer in 2 minutes | Refused until the command ends |

- The sandbox sits on a Docker network that leads nowhere. Its only neighbour is
  the **gate**, a small web proxy in a second container that runs during each
  command. A program that ignores the proxy settings gets nothing out.
- The gate asks before it looks a name up, because a lookup already sends the
  name out. It then refuses names that lead to a private address.
- If agentbox stops, the gate stops, and so does all traffic.
- Time spent waiting for you doesn't count towards the command's timeout.
- Only `https://` on port 443 and `http://` on port 80 work. Raw addresses, other
  ports, SSH and UDP don't. One command can ask for up to 20 websites.
- **The gate sees a website's name, not the encrypted data. A website that you
  allow can be used to leak whatever is in the sandbox.**

## HTTP API

`agentbox serve` listens on `127.0.0.1:8700`. It uses the owner token
in `AGENTBOX_OWNER_TOKEN` (or the older `AGENTBOX_TOKEN`), or prints a new one. Send
it as `Authorization: Bearer <token>`.

| Request | Does |
| --- | --- |
| `POST /sandboxes` | Create. Optional `image`, `memory_mb`, `cpus`, `pids`, `ttl`, `network` |
| `GET /sandboxes`, `GET /sandboxes/{id}` | List, inspect |
| `POST /sandboxes/{id}/exec` | Run `command` (string or list). Optional `stdin`, `env`, `timeout` |
| `PUT` or `GET /sandboxes/{id}/files?path=` | Write or read a file (raw body) |
| `POST /sandboxes/{id}/pause`, `/resume` | Freeze, thaw |
| `DELETE /sandboxes/{id}` | Delete |

Recorded runs:

| Request | Who | Does |
| --- | --- | --- |
| `POST /runs` | Owner | Start. Optional `name`, `image`, `memory_mb`, `cpus`, `pids`, `ttl`, and `network`: `"none"` or `"ask"` |
| `GET /runs`, `GET /runs/{id}` | Owner | List, inspect |
| `POST /runs/{id}/exec` | Agent, owner | Run and record `command`. Optional `timeout`, `title` |
| `PUT` or `GET /runs/{id}/files?path=` | Agent, owner | Write (recorded) or read a file |
| `GET /runs/{id}/steps?after=N` | Owner | Steps after step N |
| `GET /runs/{id}/steps/{n}` | Owner | Output, files and differences |
| `GET /runs/{id}/steps/{n}/files?path=` | Owner | A file as it was after that step |
| `GET /runs/{id}/diff?from=11&to=8` | Owner | What undoing from step 11 to step 8 would change |
| `POST /runs/{id}/undo` with `{"to": 8}` | Owner | Undo |
| `GET /approvals` | Owner | Website requests that wait for an answer |
| `POST /approvals/{id}` with `{"decision": "once"}` | Owner | Answer: `once`, `run` or `block` |

Starting a run also gives an **agent token** that works only on that run's `exec`
and `files`. Give the agent this one, never the owner token. It restricts an agent
that only has the HTTP API. An agent that can run commands on your computer can
use Docker directly, and agentbox can't contain it.

Callers can only use `python:3.12-slim` without network access unless you start
the server with `--allow-image` or `--allow-network`. The API is plain HTTP, so
put TLS in front of it before exposing it beyond your machine. Requests with an
unexpected `Host` header are refused, so a proxy has to send the server's own
address, such as `127.0.0.1:8700`.

## What a sandbox restricts

- No network by default.
- Code runs as an unprivileged user with no capabilities, `no-new-privileges`
  and Docker's default seccomp filter.
- The root filesystem is read-only. `/workspace` and `/tmp` are in memory and
  count towards the memory limit.
- Memory, CPU, process count, output size and run time are all capped.
- It deletes itself when its TTL ends, even if agentbox is not running. A paused
  sandbox is the exception: it goes the next time agentbox runs.

## What it does not protect against

- **Kernel exploits.** Docker's default runtime shares the host kernel. For
  hostile code, install [gVisor](https://gvisor.dev/docs/user_guide/install/) and
  use `agentbox --runtime runsc ...` or `AGENTBOX_RUNTIME=runsc`.
- **Misuse of the network.** `--network` on `run` or `create` gives full outbound access, which can
  include your LAN, services on the host and cloud metadata endpoints.
- **Whoever controls agentbox.** It needs Docker access, which amounts to root on
  the host. Never put agentbox or the Docker socket inside a sandbox.

## Good to know

- Files are lost when a sandbox is deleted. Copy out what you need.
- A timed-out command takes every other process in that sandbox with it. If a
  fork bomb blocks that, the sandbox is restarted empty and the result has
  `reset: true`.
- Images need `sh`, `cat`, `sleep`, `mkdir` and `dirname`. Recorded runs also need
  GNU `tar`.

## Tests

```sh
pip install -e '.[dev]'
pytest
```

They start real containers, so Docker must be running. They have passed on Linux
and on Windows 11 with Docker Desktop.
