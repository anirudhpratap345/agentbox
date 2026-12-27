from __future__ import annotations

import argparse
import json
import os
import secrets
import shlex
import sys
import time
from datetime import datetime
from urllib.parse import quote

from .manager import Manager, Policy, SandboxError
from .recorder import Recorder, undone
from .server import Server
from .verifier import Verifier

DEFAULT_IMAGE = "python:3.12-slim"


def _parser():
    parser = argparse.ArgumentParser(
        prog="agentbox", description="Disposable sandboxes for agent-written code")
    parser.add_argument("--runtime", default=os.environ.get("AGENTBOX_RUNTIME"),
                        help="Docker runtime, e.g. runsc for gVisor (env: AGENTBOX_RUNTIME)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    def limits(p):
        p.add_argument("--image", default=DEFAULT_IMAGE)
        p.add_argument("--memory", type=int, default=512, metavar="MB")
        p.add_argument("--cpus", type=float, default=1.0)
        p.add_argument("--pids", type=int, default=128)

    def network(p):
        p.add_argument("--network", action="store_true", help="allow network access")

    p = sub.add_parser("start", help="start a recorded run and print its id")
    limits(p)
    p.add_argument("--name")
    p.add_argument("--from", dest="from_dir", metavar="DIR", help="copy a project in")
    p.add_argument("--ttl", type=int, default=3600,
                   help="seconds each of its sandboxes lasts; the run outlives them")
    p.add_argument("--network", choices=("none", "ask"), default="none",
                   help="ask: you decide about each website on the timeline page")
    p = sub.add_parser("step", help="run and record a command in a run",
                       usage="agentbox step RUN [--timeout S] [--title TITLE] -- COMMAND...")
    p.add_argument("--timeout", type=float, default=30)
    p.add_argument("--title", help="say what the command is for")
    p.add_argument("run")
    sub.add_parser("runs", help="list recorded runs")
    p = sub.add_parser("log", help="list the steps of a run")
    p.add_argument("run", nargs="?", help="default: the latest run")
    p = sub.add_parser("show", help="show a step's output and file changes")
    p.add_argument("run"), p.add_argument("step", type=int)
    p = sub.add_parser("undo", help="put a run's files back to how they were after a step")
    p.add_argument("run"), p.add_argument("--to", type=int, required=True, metavar="STEP")
    p = sub.add_parser("export", help="save a run's files as a zip")
    p.add_argument("run"), p.add_argument("--step", type=int, help="default: the latest")
    p.add_argument("--to", required=True, metavar="FILE.zip")
    p = sub.add_parser("verify", help="have a second AI agent check a run's work",
                       description="Exit code: 0 pass, 1 fail, 3 unsure, 125 did not finish.")
    p.add_argument("run"), p.add_argument("--step", type=int, help="default: the latest")
    p.add_argument("--task", help="what the agent was asked to do (default: the run's name)")
    p = sub.add_parser("forget", help="delete a run and its history for good")
    p.add_argument("run"), p.add_argument("--yes", action="store_true", help="don't ask first")

    p = sub.add_parser("run", help="run one command in a throwaway sandbox")
    limits(p), network(p)
    p.add_argument("--timeout", type=float, default=30)
    p.add_argument("command", nargs=argparse.REMAINDER)

    p = sub.add_parser("create", help="create a sandbox and print its id")
    limits(p), network(p)
    p.add_argument("--ttl", type=int, default=3600, help="seconds until it is deleted")

    p = sub.add_parser("exec", help="run a command in a sandbox")
    p.add_argument("--timeout", type=float, default=30)
    p.add_argument("id")
    p.add_argument("command", nargs=argparse.REMAINDER)

    sub.add_parser("ls", help="list sandboxes")
    for name in ("pause", "resume", "rm"):
        sub.add_parser(name).add_argument("id")
    p = sub.add_parser("put", help="copy a local file into a sandbox")
    p.add_argument("id"), p.add_argument("local"), p.add_argument("remote")
    p = sub.add_parser("get", help="copy a file out of a sandbox")
    p.add_argument("id"), p.add_argument("remote"), p.add_argument("local")
    sub.add_parser("doctor", help="check Docker and the isolation level")

    p = sub.add_parser("serve", help="start the HTTP API")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8700)
    p.add_argument("--allow-image", action="append", metavar="IMAGE",
                   help=f"image callers may use; repeatable (default: {DEFAULT_IMAGE})")
    p.add_argument("--allow-network", action="store_true",
                   help="let callers create sandboxes with network access")
    return parser


def _exec(manager, sandbox_id, command, timeout):
    if command[:1] == ["--"]:
        command = command[1:]
    stdin = b"" if sys.stdin is None or sys.stdin.isatty() else sys.stdin.buffer.read()
    result = manager.exec(sandbox_id, command, stdin=stdin, timeout=timeout)
    return _print_result(result, timeout, "its files are gone")


def _print_result(result, timeout, after_reset):
    sys.stdout.buffer.write(result.stdout)
    sys.stdout.flush()
    sys.stderr.buffer.write(result.stderr)
    if result.truncated:
        print("agentbox: output was truncated", file=sys.stderr)
    if result.reset:
        print(f"agentbox: sandbox was restarted and {after_reset}", file=sys.stderr)
    if result.timed_out:
        print(f"agentbox: timed out after {timeout:g}s", file=sys.stderr)
        return 124
    return result.exit_code


def _serve(args):
    policy = Policy(images=tuple(args.allow_image or [DEFAULT_IMAGE]),
                    allow_network=args.allow_network)
    token = os.environ.get("AGENTBOX_OWNER_TOKEN") or os.environ.get("AGENTBOX_TOKEN")
    if not token:
        token = secrets.token_urlsafe(32)
        print(f"AGENTBOX_OWNER_TOKEN={token}", flush=True)
    manager = Manager(policy, args.runtime)
    server = Server((args.host, args.port), manager, token, Recorder(manager))
    print(f"listening on http://{args.host}:{server.server_port}", flush=True)
    # After the #, a browser keeps the token to itself instead of sending it.
    host = "127.0.0.1" if args.host in ("", "0.0.0.0") else args.host
    print(f"timeline: http://{host}:{server.server_port}/#token={quote(token, safe='')}",
          flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def _clean(text):
    """Make sandbox text safe to print: no escape codes, no hidden characters."""
    return "".join(c if c.isprintable() or c in "\n\t" else c.encode(
        "unicode_escape", "surrogatepass").decode() for c in str(text))


def _line(text):
    return " ".join(_clean(text).split())


def _describe(step):
    """One line saying what a step was."""
    command = step["command"]
    if step["kind"] == "exec":
        return step["title"] or (command if isinstance(command, str) else shlex.join(command))
    return {"start": "Starting files", "write": f"Wrote {command}",
            "undo": f"Undo to step {step['target_step']}", "reset": "Sandbox reset", "resume": "New sandbox"}.get(step["kind"], step["kind"])


def _changes(step):
    changes = step["changes"]
    if changes is None:
        return "" if step["status"] == "running" else "files not saved"
    parts = [f"{changes[k]} {k}" for k in ("added", "edited", "deleted") if changes[k]]
    if parts and changes["lines_added"] + changes["lines_removed"]:
        parts.append(f"+{changes['lines_added']} -{changes['lines_removed']} lines")
    if not step["snapshot_complete"]:
        parts.append("SNAPSHOT INCOMPLETE")
    return ", ".join(parts)


def _local(when):
    return datetime.fromisoformat(when.replace("Z", "+00:00")).astimezone()


def _log(recorder, run_id):
    if run_id is None:
        if not (runs := recorder.runs()):
            print("no runs yet; start one with: agentbox start")
            return
        run_id = runs[0]["id"]
    data = recorder.steps(run_id)
    print(f"{data['run']['id']}  {_line(data['run']['name'])}")
    gone = undone(data["steps"])
    for step in data["steps"]:
        mark = "undone" if step["number"] in gone else None
        tail = "; ".join(_line(t) for t in (mark, _changes(step), step["note"]) if t)
        print(f"{step['number']:>4}  {_local(step['started_at']):%H:%M:%S}  {step['status']:<11} "
              f"{_line(_describe(step))[:80]}" + (f"  [{tail}]" if tail else ""))


def _show(recorder, run_id, number, context=3):
    step = recorder.step(run_id, number)
    print(f"Step {number}: {_line(_describe(step))}")
    if step["kind"] == "exec":
        command = step["command"]
        print("$ " + _clean(command if isinstance(command, str) else shlex.join(command)))
    code = "" if step["exit_code"] is None else f", exit code {step['exit_code']}"
    print(f"{step['status']}{code}, at {_local(step['started_at']):%Y-%m-%d %H:%M:%S}")
    if step["note"]:
        print(f"note: {_line(step['note'])}")
    for name in ("stdout", "stderr"):
        if step[name]:
            print(f"\n--- {name} ---\n{_clean(step[name]).rstrip()}")
    if step["truncated"]:
        print("(output was cut short)")
    if step["changes"] is None:
        print("\nThe files after this step were not saved.")
    elif not step["snapshot_complete"]:
        print("\nWARNING: some files couldn't be saved, so you can't undo to this step.")
    for item in step["skipped"]:
        print(f"not saved: {_line(item['path'] or 'workspace')} ({_line(item['reason'])})")
    if step["kind"] == "start":
        for f in step["files"]:
            print(f"{f['size']:>10}  {_line(f['path'])}{'/' if f['type'] == 'dir' else ''}")
    for f in step["diffs"]:
        print(f"\n{f['change']}: {_line(f['path'])}"
              + (f" (mode {' -> '.join(f['mode'])})" if "mode" in f else ""))
        if f["binary"] or f["too_large"]:
            print(f"  {'binary' if f['binary'] else 'too large to compare'}, {f['size']} bytes")
        changed = [i for i, (sign, _) in enumerate(f["lines"]) if sign != " "]
        near = {j for i in changed for j in range(i - context, i + context + 1)}
        last = -1
        for i, (sign, text) in enumerate(f["lines"]):
            if i in near:
                if i != last + 1:
                    print("  ...")
                print(f"  {sign} {_clean(text)}")
                last = i


def _verify(recorder, args):
    verifier = Verifier(recorder)
    verifier.on_command = lambda command: print(f"$ {_line(command)[:200]}", file=sys.stderr, flush=True)
    done = verifier.verify(args.run, args.step, args.task)
    print(f"{done['status']}: {_clean(done['summary'])}")
    for problem in done["problems"]:
        print(f"- {_clean(problem)}")
    print(f"agentbox: step {done['step']}, checked by {_line(done['model'])} with {len(done['commands'])}"
          f" commands and {done['tokens']} tokens. An AI can be wrong.", file=sys.stderr)
    return {"pass": 0, "fail": 1, "unsure": 3}.get(done["status"], 125)


def _doctor(manager):
    runtimes = manager.runtimes()
    chosen = manager.runtime or "Docker's default"
    print(f"docker: ok\nruntimes: {', '.join(runtimes)}\nusing: {chosen}")
    if manager.runtime and manager.runtime not in runtimes:
        print(f"problem: {manager.runtime} is not installed")
        return 1
    print(f"asking about websites: {manager.gate_problem() or 'ok'}")
    if "runsc" not in (manager.runtime or ""):
        print("warning: unless this runtime is gVisor or Kata, sandboxes share the host "
              "kernel.\n         Use --runtime runsc before running hostile code.")
    return 0


def _run(args):
    manager = Manager(runtime=args.runtime)
    if args.cmd in ("run", "create"):
        limits = dict(memory_mb=args.memory, cpus=args.cpus, pids=args.pids,
                      network=args.network)
    if args.cmd in ("start", "step", "runs", "log", "show", "undo", "export", "forget", "verify"):
        recorder = Recorder(manager)
    match args.cmd:
        case "start":
            run = recorder.start(args.name, args.from_dir, image=args.image, cpus=args.cpus,
                                 memory_mb=args.memory, pids=args.pids, ttl=args.ttl,
                                 network=args.network)
            # Only the id goes to stdout, so that RUN=$(agentbox start) works.
            print(run["id"], flush=True)
            for item in run["skipped"]:
                print(f"skipped {_line(item['path'])}: {_line(item['reason'])}", file=sys.stderr)
            print(f"agent token (shown once): {run['agent_token']}", file=sys.stderr)
        case "step":
            recorder.on_question = lambda host, port: print(
                f"agentbox: waiting for you to allow {host} on the timeline page (agentbox serve)",
                file=sys.stderr, flush=True)
            done = recorder.exec(args.run, args.command, timeout=args.timeout, title=args.title)
            code = _print_result(done.result, args.timeout, "its last saved files were restored")
            step = recorder.steps(args.run, done.step - 1)["steps"][0]
            if not step["snapshot_complete"]:
                print(f"agentbox: step {done.step}: {_line(step['note'] or 'some files could not be saved')}",
                      file=sys.stderr)
            return code
        case "runs":
            for r in recorder.runs():
                print(f"{r['id']}  {_local(r['created_at']):%Y-%m-%d %H:%M}  "
                      f"{r['step_count']:>4} steps  {_line(r['name'])}")
        case "log":
            _log(recorder, args.run)
        case "show":
            _show(recorder, args.run, args.step)
        case "undo":
            step = recorder.undo(args.run, args.to)
            print(f"step {step['number']}: files are back to how they were after step {args.to}"
                  f" ({_changes(step) or 'no differences'})")
        case "export":
            done = recorder.export(args.run, args.to, args.step)
            for item in done["skipped"]:
                print(f"left out {_line(item['path'] or 'some files')}: {_line(item['reason'])}",
                      file=sys.stderr)
            print(f"saved {done['files']} files from step {done['step']} to {args.to}")
        case "verify":
            return _verify(recorder, args)
        case "forget":
            run = recorder.run(args.run)
            if not args.yes:
                print(f"Delete run {run['id']} ({_line(run['name'])}) and its {run['step_count']} "
                      "steps? This can't be undone. [y/N] ", end="", flush=True)
                if sys.stdin is None or sys.stdin.readline().strip().lower() not in ("y", "yes"):
                    print("nothing was deleted")
                    return 1
            if left := recorder.forget(args.run):
                print(f"agentbox: {left} saved files were in use and are still on disk; "
                      "the next forget removes them", file=sys.stderr)
            print(f"deleted run {args.run}")
        case "run":
            ttl = max(int(args.timeout) + 60, 60)
            box = manager.create(args.image, ttl=ttl, **limits)
            try:
                return _exec(manager, box.id, args.command, args.timeout)
            finally:
                manager._remove(box.id)
        case "create":
            print(manager.create(args.image, ttl=args.ttl, **limits).id)
        case "exec":
            return _exec(manager, args.id, args.command, args.timeout)
        case "ls":
            for s in manager.list():
                print(f"{s.id}  {s.state:8} {s.image}  {s.memory_mb}MB  "
                      f"network={'on' if s.network else 'off'}  "
                      f"expires in {max(0, int(s.expires_at - time.time()))}s")
        case "pause" | "resume":
            print(json.dumps(getattr(manager, args.cmd)(args.id).to_dict()))
        case "rm":
            manager.delete(args.id)
        case "put":
            with open(args.local, "rb") as f:
                manager.write_file(args.id, args.remote, f.read())
        case "get":
            data = manager.read_file(args.id, args.remote)
            with open(args.local, "wb") as f:
                f.write(data)
        case "doctor":
            return _doctor(manager)
        case "serve":
            _serve(args)
    return 0


def _parse(argv):
    # argparse can't take options between RUN and a free-form command, so for
    # `step` everything after the first -- is split off before it looks.
    at = 2 if argv[:1] == ["--runtime"] else 1 if argv and argv[0].startswith("--runtime=") else 0
    if argv[at:at + 1] == ["step"] and "--" in argv:
        split = argv.index("--")
        args = _parser().parse_args(argv[:split])
        args.command = argv[split + 1:]
        return args
    args = _parser().parse_args(argv)
    if args.cmd == "step":
        args.command = []  # refused later, with the other malformed commands
    return args


def main():
    # A Windows console may not be able to show every character.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    args = _parse(sys.argv[1:])
    try:
        sys.exit(_run(args))
    except (SandboxError, OSError) as e:
        print(f"agentbox: {e}", file=sys.stderr)
        sys.exit(125)
    except KeyboardInterrupt:
        sys.exit(130)
