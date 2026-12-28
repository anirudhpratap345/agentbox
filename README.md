# agentbox

See what an AI agent did, undo its mistakes, and decide which websites it can reach.

![The timeline of a run. The agent is on hold until its owner allows or blocks a website.](docs/timeline.png)

## What it is

AI agents that write code also run commands: they install packages, edit files, delete
things and download from the internet. If one makes a mistake on your computer, you may
not see what it did, or be able to take it back.

agentbox is a safer place for an agent to work, with a flight recorder attached. It is a
command-line tool, a local web page and an HTTP API. The agent sends its commands to
agentbox instead of running them on your computer. agentbox runs each one in a
locked-down Docker sandbox, which is a container that can't see your own files, and
records what happened.

**It is not an AI agent that does your work.** You bring that agent, and agentbox
contains it, records it and lets you step in.

## What it does

- **Runs commands in a sandbox.** The agent works on a copy of your project. Memory,
  processor use and time are limited, and there is no network unless you allow it.
- **Records every step.** Each command appears on a timeline with its output, the lines
  it added or removed, and the websites it used.
- **Undoes any step.** The files go back to how they were then. An undo is a new
  step, so nothing is erased and you can undo an undo.
- **Asks you about websites.** If you turn this on, the first time the agent wants a
  website, its request is held until you allow or block it.
- **Gets a second opinion.** A verifier, which is another AI agent, checks the work in a
  sandbox of its own and says whether it does what you asked. This needs an AI model.
- **Exports the result.** When you're happy with the files, save them as a zip.

For example, an agent is asked to add currency conversion to a sales report. It wants to
download exchange rates, so agentbox asks you first. Later it deletes the project's code
by mistake. You see that on the timeline, press **Undo to here** on the step before, and
the files return. Your original project was never touched.

It runs on one machine and needs only Docker and Python's standard library.

**Contents:** [What it is](#what-it-is) · [What it does](#what-it-does) · [Try it](#try-it) · [How it works](#how-it-works) ·
[Connect your own agent](#connect-your-own-agent) · [Record a run](#record-a-run) ·
[Ask before a website](#ask-before-a-website) ·
[Have an AI check the work](#have-an-ai-check-the-work) ·
[Sandboxes without recording](#use-a-sandbox-without-recording) ·
[Commands and settings](#commands-and-settings) · [HTTP API](#http-api) ·
[Security](#what-a-sandbox-restricts) · [Fixing problems](#fixing-problems) ·
[Development](#development)

## Try it

You need:

- Python 3.10 or newer
- Docker, running. Asking about websites needs version 28 or newer.
- Windows or Linux. It hasn't been tested on macOS.

```sh
git clone https://github.com/anirudhpratap345/agentbox.git
cd agentbox
pip install -e .
docker pull python:3.12-slim     # the image that sandboxes use
agentbox doctor                  # checks Docker
agentbox serve                   # prints a link; open it in a browser
```

Then, in a second terminal in the same folder, start a scripted agent to watch:

```sh
python examples/demo_agent.py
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
    H -->|copy of the files| V[Verifier agent]
    V --> VS[Its own sandbox, no network]
    V -->|verdict| T
```

- **Recorder:** runs one command at a time, then copies the workspace files out.
- **Run history:** keeps events in SQLite and stores each file version once. It
  lives outside the sandbox, so the agent can't edit it.
- **Undo:** loads the saved files into a fresh sandbox and checks them before it
  removes the old one. That also stops leftover processes.
- **Network gate:** the sandbox's only way out, on an isolated Docker network.
- **Verifier:** a second AI agent that tests a copy of the files and gives its opinion.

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

## Connect your own agent

agentbox doesn't include the agent that does the work. Any program that can send HTTP
requests can use it.

1. Start `agentbox serve`.
2. Start a run with the owner token. The reply holds the run's `id` and an `agent_token`:

   ```sh
   curl -X POST http://127.0.0.1:8700/runs \
     -H "Authorization: Bearer $OWNER_TOKEN" \
     -d '{"name": "Sales report", "network": "ask"}'
   ```

3. Give your agent only the `id` and the `agent_token`. When its model wants to run a
   command, send it here, and give the output back to the model:

   ```python
   import json, urllib.request

   def run_command(run_id, agent_token, command, title=None):
       request = urllib.request.Request(
           f"http://127.0.0.1:8700/runs/{run_id}/exec",
           json.dumps({"command": command, "title": title}).encode(),
           {"Authorization": f"Bearer {agent_token}"})
       with urllib.request.urlopen(request, timeout=300) as response:
           return json.load(response)  # step, exit_code, stdout, stderr and more
   ```

Each call becomes a step on the timeline. A long timeout matters, because the call also
waits while you decide about a website. [`examples/demo_agent.py`](examples/demo_agent.py)
is a complete example.

To record commands from Python without the server:

```python
from agentbox import Recorder

r = Recorder()
run = r.start("Sales report", "./my-project")
r.exec(run["id"], "python -m pytest", title="Run the tests")
r.undo(run["id"], 0)          # back to the starting files
```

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
in the terminal where you start `agentbox serve`:

| Variable | Holds |
| --- | --- |
| `AGENTBOX_MODEL_URL` | The API's address, such as `https://api.openai.com/v1` |
| `AGENTBOX_MODEL` | The model's name, as the provider writes it |
| `AGENTBOX_MODEL_KEY` | Your API key. Not needed for a model on your own computer |

Other addresses: Gemini `https://generativelanguage.googleapis.com/v1beta/openai`, Groq
`https://api.groq.com/openai/v1`, OpenRouter `https://openrouter.ai/api/v1`, and Ollama
`http://localhost:11434/v1`.

```sh
export AGENTBOX_MODEL_KEY=...        # Linux
$env:AGENTBOX_MODEL_KEY = "..."      # Windows PowerShell
```

The tests use a scripted stand-in for the model. The verifier has not been tried with a
real one yet, so how good its verdicts are is unknown.

- It works in a new sandbox without network access, and never changes the run.
- It can't report a pass unless a command it ran succeeded. You can read every command.
- **The verdict is advice.** The model can be wrong, and text that the agent left in a
  file could trick it. A verdict never undoes a step or allows a website.
- **It sends the task, the agent's commands and file contents to the provider**, which
  may charge you. A review stops after 25 turns, or at the first
  turn after 10 minutes.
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

## Commands and settings

| Command | Does |
| --- | --- |
| `agentbox doctor` | Check Docker, the isolation level and the network gate |
| `agentbox serve` | Start the timeline page and HTTP API. Options: `--host`, `--port`, `--allow-image`, `--allow-network` |
| `agentbox start` | Start a recorded run and print its id. Options: `--name`, `--from`, `--network ask`, `--ttl` |
| `agentbox step RUN -- COMMAND` | Run and record a command. Options: `--title`, `--timeout` |
| `agentbox runs`, `log`, `show` | List runs, list steps, show one step |
| `agentbox undo RUN --to N` | Put the files back to how they were after step N |
| `agentbox verify RUN` | Have an AI check the work. Options: `--step`, `--task` |
| `agentbox export RUN --to FILE.zip` | Save the files. Option: `--step` |
| `agentbox forget RUN` | Delete a run and its history. Option: `--yes` |
| `agentbox run -- COMMAND` | Run one command in a throwaway sandbox |
| `agentbox create`, `exec`, `put`, `get`, `ls`, `pause`, `resume`, `rm` | Manage a sandbox yourself |

`start`, `run` and `create` also take `--image`, `--memory` (512 MB unless you change it),
`--cpus` (1) and `--pids` (128). A command stops after 30 seconds unless you set
`--timeout`. Add `--help` to any command for the details.

| Environment variable | Holds |
| --- | --- |
| `AGENTBOX_DATA` | The folder for the history |
| `AGENTBOX_OWNER_TOKEN` | The owner token for `serve`. Without it, each start makes a new one |
| `AGENTBOX_RUNTIME` | The Docker runtime, such as `runsc` for gVisor |
| `AGENTBOX_MODEL_URL`, `AGENTBOX_MODEL`, `AGENTBOX_MODEL_KEY` | The [verifier's model](#have-an-ai-check-the-work) |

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
- **A wrong verdict.** The verifier is an AI model. It can miss a bug or be tricked.

## Good to know

- Files are lost when a sandbox is deleted. Copy out what you need.
- A timed-out command takes every other process in that sandbox with it. If a
  fork bomb blocks that, the sandbox is restarted empty and the result has
  `reset: true`.
- Images need `sh`, `cat`, `sleep`, `mkdir` and `dirname`. Recorded runs also need
  GNU `tar`.

## Fixing problems

| What you see | What to do |
| --- | --- |
| It can't connect to Docker | Start Docker, then run `agentbox doctor` |
| `doctor` reports a problem with asking about websites | Update Docker to version 28 or newer |
| The page says to open the link | Open the newest link that `agentbox serve` printed. A restart makes a new token unless you set `AGENTBOX_OWNER_TOKEN` |
| The demo or a run doesn't appear on the page | Use the same `AGENTBOX_DATA` in both terminals |
| A website request is refused before you see it | Keep `agentbox serve` running and the page open. A request waits 2 minutes |
| The verifier says that the provider did not answer | The provider is slow or busy. Try again later, or set `AGENTBOX_MODEL` to another model |
| **Verify** says that it needs a model | Set the three `AGENTBOX_MODEL` variables, then restart `agentbox serve` |

## Development

| File | Holds |
| --- | --- |
| [`agentbox/manager.py`](agentbox/manager.py) | Sandboxes and their limits |
| [`agentbox/recorder.py`](agentbox/recorder.py) | Runs, steps, differences, undo and website approvals |
| [`agentbox/store.py`](agentbox/store.py) | The history: SQLite, and the stored file versions |
| [`agentbox/gateway.py`](agentbox/gateway.py) | The network gate, which runs in its own container |
| [`agentbox/verifier.py`](agentbox/verifier.py) | The verifier agent |
| [`agentbox/server.py`](agentbox/server.py), [`timeline.html`](agentbox/timeline.html) | The HTTP API and the page |
| [`agentbox/cli.py`](agentbox/cli.py) | The commands |
| [`PLAN.md`](PLAN.md), [`UI_PLAN.md`](UI_PLAN.md) | The design and the reasons for it |

To run the tests:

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
