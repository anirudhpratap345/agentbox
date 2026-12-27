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

## HTTP API

`agentbox serve` listens on `127.0.0.1:8700`. It uses the token in
`AGENTBOX_TOKEN`, or prints a new one. Send it as `Authorization: Bearer <token>`.

| Request | Does |
| --- | --- |
| `POST /sandboxes` | Create. Optional `image`, `memory_mb`, `cpus`, `pids`, `ttl`, `network` |
| `GET /sandboxes`, `GET /sandboxes/{id}` | List, inspect |
| `POST /sandboxes/{id}/exec` | Run `command` (string or list). Optional `stdin`, `env`, `timeout` |
| `PUT` or `GET /sandboxes/{id}/files?path=` | Write or read a file (raw body) |
| `POST /sandboxes/{id}/pause`, `/resume` | Freeze, thaw |
| `DELETE /sandboxes/{id}` | Delete |

Callers can only use `python:3.12-slim` without network access unless you start
the server with `--allow-image` or `--allow-network`. The API is plain HTTP, so
put TLS in front of it before exposing it beyond your machine.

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
- **Misuse of the network.** `--network` gives full outbound access, which can
  include your LAN, services on the host and cloud metadata endpoints.
- **Whoever controls agentbox.** It needs Docker access, which amounts to root on
  the host. Never put agentbox or the Docker socket inside a sandbox.

## Good to know

- Files are lost when a sandbox is deleted. Copy out what you need.
- A timed-out command takes every other process in that sandbox with it. If a
  fork bomb blocks that, the sandbox is restarted empty and the result has
  `reset: true`.
- Images need `sh`, `cat`, `sleep`, `mkdir` and `dirname`.

## Tests

```sh
pip install -e '.[dev]'
pytest
```

They start real containers, so Docker must be running. They have passed on Linux
and on Windows 11 with Docker Desktop.
