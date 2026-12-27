"""Create and drive sandboxes. Each sandbox is one hardened Docker container.

Docker labels are the only state store, so the CLI, the HTTP server and the
library all see the same sandboxes, and a crash loses nothing.
"""
from __future__ import annotations

import json
import math
import re
import secrets
import subprocess
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

LABEL = "agentbox.managed"
WORKDIR = "/workspace"
# Agent code runs as USER. The process that keeps the container alive runs as
# KEEPER, so agent code cannot kill it, and killing everything owned by USER
# never takes the sandbox down.
USER = "1000:1000"
KEEPER = "65534:65534"

# What every container of ours runs with.
HARDENING = ("--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
             "--log-driver", "none")
GATE_IMAGE = "python:3.12-slim"
NETWORK_LABEL = "agentbox.network"

_ID = re.compile(r"[0-9a-f]{12}")
_IMAGE = re.compile(r"[a-z0-9][A-Za-z0-9._/:@-]*")
_ENV = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class SandboxError(Exception):
    """Docker failed, or the sandbox could not do what was asked."""


class NotFound(SandboxError):
    pass


class Conflict(SandboxError):
    """The sandbox exists but is in the wrong state."""


class Invalid(SandboxError):
    """The request is malformed or outside the policy."""


@dataclass(frozen=True)
class Policy:
    """Ceilings that callers cannot exceed."""

    images: tuple[str, ...] | None = None  # None allows any image
    allow_network: bool = True
    max_sandboxes: int = 20
    max_memory_mb: int = 4096
    max_cpus: float = 4.0
    max_pids: int = 512
    max_ttl: int = 24 * 3600
    max_exec_timeout: float = 600
    max_output_bytes: int = 1_000_000
    max_file_bytes: int = 20_000_000


@dataclass(frozen=True)
class Sandbox:
    id: str
    image: str
    state: str
    runtime: str
    network: bool
    memory_mb: int
    created_at: int
    expires_at: int

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class ExecResult:
    exit_code: int | None  # None when the command timed out
    stdout: bytes
    stderr: bytes
    truncated: bool
    timed_out: bool
    # True when runaway processes could only be stopped by restarting the
    # sandbox, which empties its workspace.
    reset: bool
    duration: float

    def to_dict(self) -> dict:
        data = asdict(self)
        data["stdout"] = self.stdout.decode(errors="replace")
        data["stderr"] = self.stderr.decode(errors="replace")
        data["duration"] = round(self.duration, 3)
        return data


def _number(name, value, low, high, integer=True):
    kinds = int if integer else (int, float)
    if isinstance(value, bool) or not isinstance(value, kinds) or not math.isfinite(value):
        raise Invalid(f"{name} must be {'an integer' if integer else 'a number'}")
    if not low <= value <= high:
        raise Invalid(f"{name} must be between {low} and {high}")
    return value


class _Capture(threading.Thread):
    """Drain a pipe, keeping at most `limit` bytes so output can't fill RAM."""

    def __init__(self, pipe, limit):
        super().__init__(daemon=True)
        self.pipe, self.limit = pipe, limit
        self.data, self.truncated = bytearray(), False
        self.start()

    def run(self):
        while chunk := self.pipe.read1(65536):
            room = self.limit - len(self.data)
            self.data += chunk[:room]
            self.truncated |= len(chunk) > room


def _feed(pipe, data):
    try:
        pipe.write(data)
        pipe.close()
    except OSError:
        pass  # the command exited without reading its input


def _feed_line(pipe, message):
    """Send one JSON line. A gate that has gone shows up when its output ends."""
    try:
        pipe.write(json.dumps(message).encode() + b"\n")
        pipe.flush()
    except (OSError, ValueError):
        pass


def _wait(proc, timeout, paused):
    """Like proc.wait(timeout), but time that passes while paused() is not counted."""
    if paused is None:
        return proc.wait(timeout)
    while timeout > 0:
        began, held = time.monotonic(), paused()
        try:
            return proc.wait(min(timeout, 0.2))
        except subprocess.TimeoutExpired:
            if not held:
                timeout -= time.monotonic() - began
    raise subprocess.TimeoutExpired(proc.args, timeout)


class Manager:
    def __init__(self, policy: Policy | None = None, runtime: str | None = None):
        self.policy = policy or Policy()
        self.runtime = runtime
        self._create_lock = threading.Lock()

    # -- docker plumbing ---------------------------------------------------

    def _docker(self, *args, timeout=60, check=True):
        try:
            result = subprocess.run(
                ["docker", *args], capture_output=True, text=True,
                errors="replace", timeout=timeout, stdin=subprocess.DEVNULL,
            )
        except FileNotFoundError:
            raise SandboxError("the docker command was not found") from None
        except subprocess.TimeoutExpired:
            raise SandboxError(f"docker {args[0]} timed out") from None
        if check and result.returncode:
            raise SandboxError(result.stderr.strip() or f"docker {args[0]} failed")
        return result

    def runtimes(self) -> list[str]:
        out = self._docker("info", "--format", "{{json .Runtimes}}").stdout
        return sorted(json.loads(out) or {})

    @staticmethod
    def _name(sandbox_id):
        if not isinstance(sandbox_id, str) or not _ID.fullmatch(sandbox_id):
            raise NotFound("no such sandbox")
        return f"agentbox-{sandbox_id}"

    def _inspect(self, names) -> list[Sandbox]:
        if not names:
            return []
        # A container can vanish between listing and inspecting; docker then
        # exits non-zero but still prints the ones it found.
        result = self._docker("inspect", "--type", "container", *names, check=False)
        try:
            items = json.loads(result.stdout or "[]")
        except ValueError:
            raise SandboxError(result.stderr.strip()) from None
        if not items and "no such" not in result.stderr.lower():
            raise SandboxError(result.stderr.strip() or "docker inspect failed")
        found = []
        for item in items:
            labels = item["Config"]["Labels"] or {}
            if labels.get(LABEL) != "1":
                continue
            host = item["HostConfig"]
            # Docker stamps Created after any image pull, just before the
            # container's own timer starts. A time taken in create() would count
            # the pull, and any wait for the lock, against the sandbox's TTL.
            created = int(datetime.fromisoformat(item["Created"][:19] + "+00:00").timestamp())
            found.append(Sandbox(
                id=item["Name"].removeprefix("/agentbox-"),
                image=item["Config"]["Image"],
                state=item["State"]["Status"],
                runtime=host["Runtime"],
                network=host["NetworkMode"] != "none",
                memory_mb=host["Memory"] // 2**20,
                created_at=created,
                expires_at=created + int(labels["agentbox.ttl"]),
            ))
        return found

    # -- lifecycle ---------------------------------------------------------

    def create(self, image="python:3.12-slim", *, memory_mb=512, cpus=1.0,
               pids=128, ttl=3600, network=False, gated=False) -> Sandbox:
        """Start a sandbox. A `gated` one gets a network whose only other member
        can be a gate, from start_gate(). Until then it leads nowhere."""
        p = self.policy
        if not isinstance(image, str) or not _IMAGE.fullmatch(image):
            raise Invalid("invalid image name")
        if p.images is not None and image not in p.images:
            raise Invalid(f"image not allowed; choose from: {', '.join(p.images)}")
        if not isinstance(network, bool):
            raise Invalid("network must be true or false")
        if network and not p.allow_network:
            raise Invalid("network access is disabled")
        _number("memory_mb", memory_mb, 32, p.max_memory_mb)
        _number("cpus", cpus, 0.1, p.max_cpus, integer=False)
        _number("pids", pids, 16, p.max_pids)
        _number("ttl", ttl, 1, p.max_ttl)

        sandbox_id = secrets.token_hex(6)
        # Both filesystems live in RAM and count towards the memory limit, so
        # a sandbox can never fill the host's disk.
        half = max(memory_mb // 2, 16)
        args = [
            "run", "--detach", "--rm", "--init",
            "--name", self._name(sandbox_id), "--hostname", "sandbox",
            "--label", f"{LABEL}=1",
            "--label", f"agentbox.ttl={ttl}",
            "--user", KEEPER, "--workdir", WORKDIR,
            *HARDENING,
            "--tmpfs", f"{WORKDIR}:rw,exec,nosuid,nodev,size={half}m,uid=1000,gid=1000,mode=0755",
            "--tmpfs", f"/tmp:rw,exec,nosuid,nodev,size={half}m,mode=1777",
            "--network", self._network(sandbox_id) if gated else "bridge" if network else "none",
            "--memory", f"{memory_mb}m", "--memory-swap", f"{memory_mb}m",
            "--cpus", str(cpus), "--pids-limit", str(pids),
        ]
        if self.runtime:
            args += ["--runtime", self.runtime]
        # The container exits, and is removed, when the sleep ends. This
        # enforces the TTL even if no agentbox process is running.
        args += ["--entrypoint", "sleep", image, str(ttl)]
        with self._create_lock:
            if len(self.list()) >= p.max_sandboxes:
                raise Conflict(f"limit of {p.max_sandboxes} sandboxes reached")
            try:
                if gated:
                    self._create_network(sandbox_id)
                self._docker(*args, timeout=600)  # may have to pull the image
            except SandboxError:
                self._remove(sandbox_id)
                raise
        return self.get(sandbox_id)

    def list(self) -> list[Sandbox]:
        """Live sandboxes, oldest first. Expired ones are removed on the way."""
        names = self._docker(
            "ps", "--all", "--quiet", "--filter", f"label={LABEL}=1").stdout.split()
        live, found = [], self._inspect(names)
        self._remove_old_networks({s.id for s in found})
        for sandbox in found:
            if sandbox.expires_at <= time.time():
                self._remove(sandbox.id)
            else:
                live.append(sandbox)
        return sorted(live, key=lambda s: (s.created_at, s.id))

    def get(self, sandbox_id) -> Sandbox:
        found = self._inspect([self._name(sandbox_id)])
        if not found:
            raise NotFound("no such sandbox")
        if found[0].expires_at <= time.time():
            self._remove(sandbox_id)
            raise NotFound("sandbox has expired")
        return found[0]

    def _remove(self, sandbox_id):
        result = self._docker("rm", "--force", self._name(sandbox_id),
                              self._gate(sandbox_id), check=False)
        for line in result.stderr.splitlines() if result.returncode else ():
            if "no such" not in line.lower() and "already in progress" not in line.lower():
                raise SandboxError(line.strip())
        # Most sandboxes have none. If this fails, list() tries again later.
        self._docker("network", "rm", self._network(sandbox_id), check=False)

    def delete(self, sandbox_id):
        self.get(sandbox_id)
        self._remove(sandbox_id)

    def pause(self, sandbox_id) -> Sandbox:
        self._require(sandbox_id, "running")
        self._docker("pause", self._name(sandbox_id))
        return self.get(sandbox_id)

    def resume(self, sandbox_id) -> Sandbox:
        self._require(sandbox_id, "paused")
        self._docker("unpause", self._name(sandbox_id))
        return self.get(sandbox_id)

    def _require(self, sandbox_id, state):
        sandbox = self.get(sandbox_id)
        if sandbox.state != state:
            raise Conflict(f"sandbox is {sandbox.state}, not {state}")

    # -- the network gate --------------------------------------------------

    def _gate(self, sandbox_id):
        return self._name(sandbox_id) + "-gate"

    def _network(self, sandbox_id):
        return self._name(sandbox_id) + "-net"

    def gate_problem(self) -> str | None:
        """Why this Docker can't isolate a gated sandbox, or None if it can."""
        version = self._docker("version", "--format", "{{.Server.Version}}").stdout.strip()
        # Older versions ignore or refuse the "isolated" mode. On their internal
        # networks, a sandbox can still reach services on the host.
        if int(re.match(r"\d*", version)[0] or 0) < 28:
            return f"asking about websites needs Docker 28 or newer, and this is {version}"
        return None

    def _create_network(self, sandbox_id):
        self._docker(
            "network", "create", "--internal",
            "--opt", "com.docker.network.bridge.gateway_mode_ipv4=isolated",
            "--label", f"{NETWORK_LABEL}={sandbox_id}",
            "--label", f"agentbox.created={int(time.time())}", self._network(sandbox_id))

    def _remove_old_networks(self, used):
        # A container that reaches its TTL removes itself, but not its network.
        # A new network has no container yet, so leave those alone.
        listed = self._docker(
            "network", "ls", "--filter", f"label={NETWORK_LABEL}", "--format",
            f'{{{{.Label "{NETWORK_LABEL}"}}}} {{{{.Label "agentbox.created"}}}}').stdout
        for line in listed.splitlines():
            sandbox_id, _, created = line.partition(" ")
            if sandbox_id not in used and time.time() - int(created or 0) > 900:
                self._docker("rm", "--force", self._gate(sandbox_id), check=False)
                self._docker("network", "rm", self._network(sandbox_id), check=False)

    def pull_gate(self):
        if self._docker("image", "inspect", GATE_IMAGE, check=False).returncode:
            self._docker("pull", GATE_IMAGE, timeout=600)

    def start_gate(self, sandbox_id) -> subprocess.Popen:
        """Start the gate beside a gated sandbox, with pipes to talk to it.

        It exits when its stdin closes, so it can't outlive this process.
        """
        self._docker("rm", "--force", self._gate(sandbox_id), check=False)
        args = ["create", "--interactive", "--rm", "--init",
                "--name", self._gate(sandbox_id), "--user", KEEPER, *HARDENING,
                "--network", f"name={self._network(sandbox_id)},alias=gate",
                "--memory", "256m", "--memory-swap", "256m", "--cpus", "1",
                "--pids-limit", "128"]
        if self.runtime:
            args += ["--runtime", self.runtime]
        # The program goes in through stdin. Mounting it would depend on which
        # of the host's folders Docker is allowed to share.
        load = "import json, sys; exec(compile(json.loads(sys.stdin.readline()), 'gateway.py', 'exec'))"
        try:
            self._docker(*args, GATE_IMAGE, "python", "-I", "-u", "-c", load)
            # Its way out. Docker on Linux refuses both networks in one command.
            self._docker("network", "connect", "bridge", self._gate(sandbox_id))
        except SandboxError as e:
            raise SandboxError(f"the network gate did not start: {e}") from None
        proc = subprocess.Popen(["docker", "start", "--attach", "--interactive",
                                 self._gate(sandbox_id)],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)
        source = Path(__file__).with_name("gateway.py").read_text("utf-8")
        _feed_line(proc.stdin, source)
        return proc

    def stop_gate(self, sandbox_id, proc) -> int:
        """Stop the gate. The result is not 0 if it had already died by itself."""
        try:
            proc.stdin.close()
        except OSError:
            pass  # it has already gone
        try:
            return proc.wait(5)
        except subprocess.TimeoutExpired:
            self._docker("rm", "--force", self._gate(sandbox_id), check=False)
            proc.kill()
            proc.wait()
            return 0

    # -- running things ----------------------------------------------------

    def exec(self, sandbox_id, command, *, stdin=b"", env=None, timeout=30,
             paused=None) -> ExecResult:
        """Run a command. A string goes through `sh -c`; a list runs directly.

        On timeout, every process agent code has started in the sandbox is
        killed, including ones from other commands. The timeout stands still
        while `paused()` is true.
        """
        _number("timeout", timeout, 0.1, self.policy.max_exec_timeout, integer=False)
        return self._exec(sandbox_id, command, stdin, env, timeout,
                          self.policy.max_output_bytes, paused)

    @staticmethod
    def _argv(command):
        if isinstance(command, str):
            command = ["sh", "-c", command]
        if (not isinstance(command, (list, tuple)) or not command
                or not all(isinstance(c, str) and "\0" not in c for c in command)):
            raise Invalid("command must be a string or a non-empty list of strings")
        try:
            "".join(command).encode()
        except UnicodeEncodeError:
            raise Invalid("command is not valid Unicode text") from None
        return command

    def _exec(self, sandbox_id, command, stdin, env, timeout, limit, paused=None):
        command = self._argv(command)
        args = ["docker", "exec", "--interactive", "--user", USER,
                "--workdir", WORKDIR, "--env", f"HOME={WORKDIR}"]
        if env is not None and not isinstance(env, dict):
            raise Invalid("env must be an object")
        for key, value in (env or {}).items():
            if (not isinstance(key, str) or not _ENV.fullmatch(key)
                    or not isinstance(value, str) or "\0" in value):
                raise Invalid("env must map variable names to strings")
            args += ["--env", f"{key}={value}"]
        self._require(sandbox_id, "running")

        start = time.monotonic()
        try:
            proc = subprocess.Popen(
                [*args, self._name(sandbox_id), *command],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except OSError as e:
            raise SandboxError(f"could not start docker: {e}") from None
        out, err = _Capture(proc.stdout, limit), _Capture(proc.stderr, limit)
        threading.Thread(target=_feed, args=(proc.stdin, stdin), daemon=True).start()
        timed_out = reset = False
        try:
            _wait(proc, timeout, paused)
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            if proc.poll() is None:
                # Killing the docker client leaves the command running inside,
                # so stop that as well.
                proc.kill()
                proc.wait()
                reset = self._kill_all(sandbox_id)
        out.join(5)
        err.join(5)
        return ExecResult(
            exit_code=None if timed_out else proc.returncode,
            stdout=bytes(out.data), stderr=bytes(err.data),
            truncated=out.truncated or err.truncated,
            timed_out=timed_out, reset=reset, duration=time.monotonic() - start)

    def _kill_all(self, sandbox_id) -> bool:
        """Stop all agent processes. Returns True if that took a restart."""
        name = self._name(sandbox_id)
        for _ in range(3):
            self._docker("exec", "--user", USER, name, "sh", "-c", "kill -9 -1", check=False)
            top = self._docker("top", name, "-eo", "pid", check=False)
            # A header, the init process and the sleep are all that should remain.
            if top.returncode == 0 and len(top.stdout.split()) <= 3:
                return False
            time.sleep(0.2)
        # A fork bomb at the process limit leaves no room to run `kill`.
        result = self._docker("restart", "--time", "0", name, check=False)
        if result.returncode and "no such" not in result.stderr.lower():
            raise SandboxError(f"could not stop runaway processes: {result.stderr.strip()}")
        return True

    # -- files -------------------------------------------------------------

    @staticmethod
    def _path(path):
        if not isinstance(path, str) or not path or "\0" in path:
            raise Invalid("invalid path")
        return path if path.startswith("/") else f"{WORKDIR}/{path}"

    def write_file(self, sandbox_id, path, data: bytes):
        """Write a file. Relative paths are inside /workspace."""
        path = self._path(path)
        if len(data) > self.policy.max_file_bytes:
            raise Invalid("file is too large")
        script = 'mkdir -p -- "$(dirname -- "$1")" && cat > "$1"'
        self._file_op(sandbox_id, ["sh", "-c", script, "sh", path], data)

    def read_file(self, sandbox_id, path) -> bytes:
        path, limit = self._path(path), self.policy.max_file_bytes
        result = self._file_op(sandbox_id, ["cat", "--", path], b"")
        if result.truncated:
            raise Invalid(f"file is larger than {limit} bytes")
        return result.stdout

    def _file_op(self, sandbox_id, command, data):
        result = self._exec(sandbox_id, command, data, None, 60, self.policy.max_file_bytes)
        if result.timed_out:
            raise SandboxError("file operation timed out")
        if result.exit_code:
            raise Invalid(result.stderr.decode(errors="replace").strip()
                          or f"file operation failed with exit code {result.exit_code}")
        return result
