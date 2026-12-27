# agentbox flight recorder

See what an AI agent did, undo its mistakes, and decide which websites it can reach.

agentbox runs an agent's commands in a locked-down Docker sandbox on your own
computer. The flight recorder adds a timeline of the run, undo to any earlier
step, and a pause before the agent uses a new website.

> **Status: in progress.** The sandbox and recording work from the command line and
> HTTP API. Undo, the timeline page and the network gate are not built yet.

| Part | Status |
| --- | --- |
| Docker sandbox, command line and HTTP API | Code written |
| Record commands, output and file changes | Works |
| Undo to an earlier step | Planned, stage 2 |
| Timeline page | Mockup only, stage 3 |
| Ask before reaching a new website | Mockup only, stage 4 |

## What it will do

**Show every step.** Each command appears on a timeline with its output, the
lines it added or removed, and any website it used.

**Undo to any step.** Pick a step and put the files back to how they were then.
Undo is saved as a new step, so nothing is erased and you can undo an undo.

**Ask before a new website.** The request is held while you choose:

| Choice | Result |
| --- | --- |
| Allow once | The website is allowed until this command ends |
| Allow for this run | The website stays allowed until the run ends |
| Block | The request is refused |
| No answer | Counts as a block |

## An example run

This is the story the mockup tells:

1. An agent is adding currency conversion to a sales report.
2. It tries to download exchange rates. The run pauses until you allow the website.
3. While cleaning up, it deletes the project's code, and its next command fails.
4. You go back to the step before. All three deleted files return.

## Try the sandbox

You need Docker and Python 3.10 or newer. From the `agentbox` folder:

```sh
pip install -e .
agentbox doctor
agentbox run -- python -c "print('hello from a sandbox')"
```

Record a run and list its steps:

```sh
agentbox start             # prints the run's id
agentbox step RUN -- python -c "open('hello.txt', 'w').write('hi')"
agentbox log
```

This one **doesn't work yet:** `agentbox undo RUN --to 8`

## How it will work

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
- **Undo:** loads the saved files into a fresh sandbox, which also stops leftover
  processes.
- **Network gate:** the sandbox's only way out, using an internal Docker network.

The plan is to use only Python's standard library, with no extra packages.

## Limits

- Undo restores files in `/workspace`. It can't take back a web request, a sent
  message or a running program.
- On encrypted sites, the gate sees the website's name, not the data sent.
- An allowed website could still be used to leak data.
- Run history can contain secrets that the agent printed or saved.
- Docker containers share the host's kernel by default. For hostile code, use
  [gVisor](https://gvisor.dev/docs/user_guide/install/).

## Roadmap

- [x] Record commands and file changes
- [ ] Undo to any step
- [ ] Timeline page
- [ ] Network gate with approvals
- [ ] Automated tests on GitHub, and a demo video

## Similar projects

[restory](https://pypi.org/project/restory/) offers a local timeline and undo for
an agent's session. [NVIDIA OpenShell](https://docs.nvidia.com/openshell/how-it-works/policies/advisor.md)
asks for approval after blocking a request.
[Tilde](https://dev.to/andrew-ooo/tilderun-review-versioned-filesystem-for-ai-agents-1hf3)
is a hosted service with a run timeline and approvals, according to a review.
This project aims to combine these ideas in a small tool that runs on your computer.
