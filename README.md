# agentbox

See what an AI agent did, undo its mistakes, and decide which websites it can reach.

![The timeline of a run. The agent is on hold until its owner allows or blocks a website.](docs/timeline.png)

agentbox runs an agent's commands in a locked-down Docker sandbox on your own
computer, and records them:

- **See every step.** Each command appears on a timeline with its output, the lines
  it added or removed, and the websites it used.
- **Undo to any step.** The files go back to how they were then. An undo is a new
  step, so nothing is erased and you can undo an undo.
- **Decide about websites.** The first time the agent wants one, its request is held
  until you allow or block it.
- **Get a second opinion.** A verifier, which is another AI agent, checks the work in a
  sandbox of its own and says whether it does what you asked.

It runs on one machine and needs only Docker and Python's standard library.

## Try it

You need Python 3.10 or newer and Docker (28 or newer to ask about websites). From
this folder:

```sh
pip install -e .
agentbox doctor
agentbox serve                   # prints a link; open it in a browser
python examples/demo_agent.py    # in another terminal: a scripted agent to watch
```

The demo needs no AI model or API key. This is its story, and the
[two-minute video](docs/demo.mp4) shows it:

1. An agent is adding currency conversion to a sales report.
2. It wants to download exchange rates, and waits until you allow the website. If you
   block it, the agent uses a fixed rate.
3. While cleaning up, it deletes the project's code, and its next command fails.
4. You go back to the step before. All three deleted files return.

The link holds the owner token, so don't share it. The page keeps it in that
browser tab only.

## How it works

```mermaid
flowchart LR
    A[AI agent] --> R[Recorder]
    R --> S[Docker sandbox]
    R --> H[(Run history)]
    R <--> T[Timeline page]
    S --> G[Network gate]
    G -->|asks| T
    G -->|if allowed| I[Internet]
```

- **Recorder:** runs one command at a time, then copies the workspace files out.
- **Run history:** keeps events in SQLite and stores each file version once. It
  lives outside the sandbox, so the agent can't edit it.
- **Undo:** loads the saved files into a fresh sandbox and checks them before it
  removes the old one. That also stops leftover processes.
- **Network gate:** the sandbox's only way out, on an isolated Docker network.

### Speed

Seconds, as the median of five tries. *Recorded* includes saving and comparing the
files.

| Files in the workspace | Command alone | Recorded | Undo |
| --- | --- | --- | --- |
| 10 | 0.22 | 0.67 | 1.20 |
| 200 (2 MB) | 0.20 | 0.69 | 1.36 |
| 2,000 (20 MB) | 0.21 | 1.03 | 3.02 |

Measured with `python examples/measure.py` on a laptop with an AMD Ryzen 5 5600H and
8 GB of memory, on Windows 11 with Docker Desktop (engine 29.10.2). These runs had no
network. With `--network ask`, each command also starts a gate, which takes longer.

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

## Have an AI check the work

The verifier is a second agent. It gets the task, the agent's commands and the changed
files, runs its own commands on a copy, and reports **pass**, **fail** or **unsure**.
Press **Verify** on the timeline page, or:

```sh
agentbox verify RUN --task "Add currency conversion to the sales report"
```

It needs an AI model with an OpenAI-style chat API that supports tool calls. Set these
before you start `agentbox serve`:

| Variable | Holds |
| --- | --- |
| `AGENTBOX_MODEL_URL` | The API's address, such as `https://api.openai.com/v1` |
| `AGENTBOX_MODEL` | The model's name, as the provider writes it |
| `AGENTBOX_MODEL_KEY` | Your API key. Not needed for a model on your own computer |

Other addresses: Gemini `https://generativelanguage.googleapis.com/v1beta/openai`, Groq
`https://api.groq.com/openai/v1`, OpenRouter `https://openrouter.ai/api/v1`, and Ollama
`http://localhost:11434/v1`.

- It works in a new sandbox without network access, and never changes the run.
- It can't report a pass unless a command it ran succeeded. You can read every command.
- **The verdict is advice.** The model can be wrong, and text that the agent left in a
  file could trick it. A verdict never undoes a step or allows a website.
- **It sends the task, the agent's commands and file contents to the provider**, which
  may charge you. A review stops after 25 turns or about 10 minutes.
- The key goes only to that address. It is never saved or put in a sandbox.
- `agentbox verify` exits with 0 for pass, 1 for fail, 3 for unsure and 125 if the
  review didn't finish.

## Use a sandbox without recording

```sh
agentbox run -- python -c "print('hello from a sandbox')"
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
| `GET /verifier` | Owner | The verifier's model, or why it can't run |
| `POST /runs/{id}/reviews` | Owner | Start a review. Optional `step` and `task` |
| `GET /runs/{id}/reviews` | Owner | The newest review of each step |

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
- **Leaks through a website you allowed.** The gate sees the website's name, not
  the encrypted data.
- **What has already left.** Undo restores files in `/workspace`. It can't take back a
  web request or a sent message.
- **Secrets in the history.** It keeps what the agent printed or saved, unencrypted.

## Good to know

- Files are lost when a sandbox is deleted. Copy out what you need.
- A timed-out command takes every other process in that sandbox with it. If a
  fork bomb blocks that, the sandbox is restarted empty and the result has
  `reset: true`.
- Images need `sh`, `cat`, `sleep`, `mkdir` and `dirname`. Recorded runs also need
  GNU `tar`.

## Tests

```sh
pip install -e ".[dev]"
pytest
```

They start real containers, so Docker must be running. Local containers stand in for
websites and a scripted server for the AI model, so the tests need no internet or key. They have passed on Linux
and on Windows 11 with Docker Desktop.

## Similar projects

The idea is not new. [restory](https://pypi.org/project/restory/) offers a local
timeline and undo for an agent's session.
[NVIDIA OpenShell](https://docs.nvidia.com/openshell/how-it-works/policies/advisor.md)
asks for approval after blocking a request.
[Tilde](https://dev.to/andrew-ooo/tilderun-review-versioned-filesystem-for-ai-agents-1hf3)
is a hosted service with a run timeline and approvals, according to a review.
agentbox combines these ideas in a small tool that runs on your computer. The sandbox
is inspired by [kubernetes-sigs/agent-sandbox](https://github.com/kubernetes-sigs/agent-sandbox).

## Licence

[MIT](LICENSE)
