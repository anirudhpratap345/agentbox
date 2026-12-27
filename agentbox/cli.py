from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import time

from .manager import Manager, Policy, SandboxError
from .server import Server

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
        p.add_argument("--network", action="store_true", help="allow network access")

    p = sub.add_parser("run", help="run one command in a throwaway sandbox")
    limits(p)
    p.add_argument("--timeout", type=float, default=30)
    p.add_argument("command", nargs=argparse.REMAINDER)

    p = sub.add_parser("create", help="create a sandbox and print its id")
    limits(p)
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
    sys.stdout.buffer.write(result.stdout)
    sys.stdout.flush()
    sys.stderr.buffer.write(result.stderr)
    if result.truncated:
        print("agentbox: output was truncated", file=sys.stderr)
    if result.reset:
        print("agentbox: sandbox was restarted and its files are gone", file=sys.stderr)
    if result.timed_out:
        print(f"agentbox: timed out after {timeout:g}s", file=sys.stderr)
        return 124
    return result.exit_code


def _serve(args):
    policy = Policy(images=tuple(args.allow_image or [DEFAULT_IMAGE]),
                    allow_network=args.allow_network)
    token = os.environ.get("AGENTBOX_TOKEN")
    if not token:
        token = secrets.token_urlsafe(32)
        print(f"AGENTBOX_TOKEN={token}", flush=True)
    server = Server((args.host, args.port), Manager(policy, args.runtime), token)
    print(f"listening on http://{args.host}:{server.server_port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def _doctor(manager):
    runtimes = manager.runtimes()
    chosen = manager.runtime or "Docker's default"
    print(f"docker: ok\nruntimes: {', '.join(runtimes)}\nusing: {chosen}")
    if manager.runtime and manager.runtime not in runtimes:
        print(f"problem: {manager.runtime} is not installed")
        return 1
    if "runsc" not in (manager.runtime or ""):
        print("warning: unless this runtime is gVisor or Kata, sandboxes share the host "
              "kernel.\n         Use --runtime runsc before running hostile code.")
    return 0


def _run(args):
    manager = Manager(runtime=args.runtime)
    if args.cmd in ("run", "create"):
        limits = dict(memory_mb=args.memory, cpus=args.cpus, pids=args.pids,
                      network=args.network)
    match args.cmd:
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


def main():
    args = _parser().parse_args()
    try:
        sys.exit(_run(args))
    except (SandboxError, OSError) as e:
        print(f"agentbox: {e}", file=sys.stderr)
        sys.exit(125)
    except KeyboardInterrupt:
        sys.exit(130)
