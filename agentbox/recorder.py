"""Runs, steps, snapshots and diffs. Everything that changes a run goes through here.

A run outlives its containers. Each container it uses is a "generation"; when
one is lost, the next starts from the last complete snapshot.
"""
from __future__ import annotations

import difflib
import hashlib
import hmac
import io
import json
import os
import posixpath
import re
import secrets
import sqlite3
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
import zipfile
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from . import gateway
from .manager import (
    USER, WORKDIR, Conflict, ExecResult, Invalid, Manager, NotFound, SandboxError,
    _Capture, _feed_line, _number,
)
from .store import CHUNK, Entry, Store

MAX_TITLE = 120
DISK_THREADS = 16  # small files spend their time waiting for the disk, not the CPU
MAX_SKIPPED = 100  # how many problem paths to list for one snapshot
# Diffs are worked out from untrusted files, so all of their costs are capped.
MAX_DIFF_FILE = 200_000
MAX_DIFF_TOTAL = 20_000_000
MAX_DIFF_WORK = 20_000_000

_TAR_ERROR = re.compile(r"tar: (.+?): (Cannot .+|.*[Pp]ermission denied|socket ignored)")

ALLOWED = ("once", "run")

INTERRUPTED = "AgentBox stopped before this step finished"
WHY_REBUILT = {
    "reset": "The sandbox had to be restarted, which emptied it",
    "expired": "The last sandbox reached its time limit",
    "removed": "The last sandbox was gone",
    "interrupted": "The last command was interrupted",
}


@dataclass(frozen=True)
class Lease:
    run_id: str
    owner: str
    settings: dict


@dataclass(frozen=True)
class StepResult:
    step: int
    status: str
    result: ExecResult

    def to_dict(self) -> dict:
        return {"step": self.step, "status": self.status, **self.result.to_dict()}


class _Stop(Exception):
    """A snapshot can't be completed."""

    def __init__(self, reason, path=None):
        super().__init__(reason)
        self.reason, self.path = reason, path


def _when(seconds):
    if seconds is None:
        return None
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="milliseconds")[:-6] + "Z"


# -- tar -------------------------------------------------------------------

def _member_path(name):
    """A tar member's name as a clean relative path, or _Stop if it is unsafe."""
    parts = name.split("/")
    if name.startswith("/") or ".." in parts or "\0" in name:
        raise _Stop("unsafe path in the archive", name)
    return "/".join(p for p in parts if p not in ("", ".")) or "."


def _tar_info(entry: Entry):
    info = tarfile.TarInfo(entry.path if entry.path == "." else f"./{entry.path}")
    info.mode, info.mtime = entry.mode, int(time.time())
    if entry.type == "dir":
        info.type = tarfile.DIRTYPE
    elif entry.type == "link":
        info.type, info.linkname = tarfile.SYMTYPE, entry.target
    else:
        info.size = entry.size
    return info


def _zip_problem(entry: Entry):
    """Why an entry would be unsafe to unpack, or None.

    The owner may unpack the zip with any program, and the agent chose the names.
    """
    try:
        (entry.path + (entry.target or "")).encode()
    except UnicodeEncodeError:
        return "the name is not valid Unicode text"
    # Windows reads these as folder separators and drives.
    if "\\" in entry.path or re.match("[A-Za-z]:", entry.path):
        return "the name is not safe on Windows"
    if entry.type == "link":
        inside = posixpath.normpath(posixpath.join(posixpath.dirname(entry.path), entry.target))
        if inside.startswith("/") or inside.split("/")[0] == ".." or "\\" in entry.target \
                or re.match("[A-Za-z]:", entry.target):
            return "a link to outside the folder"
    return None


def undone(steps: list[dict]) -> set[int]:
    """The numbers of the steps that later undos took back. Needs every step.

    Walk back from the last step: an undo jumps to its target, and any other
    step goes to the one before. The steps never visited are undone.
    """
    by_number = {s["number"]: s for s in steps}
    left, at = set(by_number), max(by_number, default=-1)
    while at >= 0:
        left.discard(at)
        at = by_number[at]["target_step"] if by_number[at]["kind"] == "undo" else at - 1
    return left


class _ChunkReader:
    """The read() that tarfile wants, over an iterator of chunks."""

    def __init__(self, chunks):
        self.chunks, self.buffer = chunks, b""

    def read(self, size):
        while len(self.buffer) < size and (chunk := next(self.chunks, None)):
            self.buffer += chunk
        data, self.buffer = self.buffer[:size], self.buffer[size:]
        return data

    def finish(self):
        for _ in self.chunks:  # the object's hash is checked at the end
            pass


# -- diffs -----------------------------------------------------------------

class _TooMuchWork(Exception):
    pass


class _Matcher(difflib.SequenceMatcher):
    """difflib can take minutes on input built to be slow, so count its work."""

    def __init__(self, a, b, budget):
        super().__init__(None, a, b)
        self.budget = budget
        pairs = sum(len(self.b2j.get(line, ())) for line in a)
        self.per_line = 1 + pairs // max(len(a), 1)

    def find_longest_match(self, alo=0, ahi=None, blo=0, bhi=None):
        self.budget["work"] -= ((len(self.a) if ahi is None else ahi) - alo) * self.per_line
        if self.budget["work"] < 0:
            raise _TooMuchWork
        return super().find_longest_match(alo, ahi, blo, bhi)


def _split(text):
    return list(io.StringIO(text, newline="\n"))


def _diff_lines(old, new, budget):
    """[sign, text] pairs, with every unchanged line kept."""
    if not old or not new:
        ops = [("replace", 0, len(old), 0, len(new))]
    else:
        ops = _Matcher(old, new, budget).get_opcodes()
    lines = []
    for tag, a1, a2, b1, b2 in ops:
        if tag == "equal":
            lines += [[" ", t.removesuffix("\n")] for t in old[a1:a2]]
        else:
            lines += [["-", t.removesuffix("\n")] for t in old[a1:a2]]
            lines += [["+", t.removesuffix("\n")] for t in new[b1:b2]]
    return lines


class _Gate:
    """The host's side of a network gate, for one command.

    Questions and answers go through the database, so the owner can answer from
    any process. This one passes the answers on.
    """

    def __init__(self, recorder, run_id, sandbox_id, runtime):
        self.recorder, self.store = recorder, recorder.store
        self.run_id, self.sandbox_id, self.step = run_id, sandbox_id, None
        self.manager = Manager(recorder.manager.policy, runtime)
        self.open = {}  # question id -> (host, port, deadline)
        self.failed, self.address = False, None
        self.ready, self.stopping = threading.Event(), threading.Event()
        self.proc = self.manager.start_gate(sandbox_id)
        self.errors = _Capture(self.proc.stderr, 4000)
        _feed_line(self.proc.stdin, recorder.gate_test)
        self.threads = [threading.Thread(target=t, daemon=True)
                        for t in (self._read, self._answer)]
        for thread in self.threads:
            thread.start()
        if not self.ready.wait(30) or self.address is None:
            self.stop()
            raise SandboxError("the network gate did not start: "
                               + (self.errors.data.decode(errors="replace").strip()[-500:]
                                  or "no reason given"))

    def env(self):
        # These only tell well-behaved programs where the gate is. What enforces
        # the rule is that the sandbox's network leads nowhere else.
        proxy = f"http://{self.address}:{gateway.PORT}"
        return {**{n: proxy for n in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")},
                "NO_PROXY": "localhost,127.0.0.1", "no_proxy": "localhost,127.0.0.1"}

    def paused(self):
        return bool(self.open)

    def _read(self):
        try:
            while line := self.proc.stdout.readline(gateway.CHUNK):
                message = json.loads(line)
                if "ready" in message:
                    self.address = message["ready"]
                    self.ready.set()
                else:
                    self._ask(message["ask"], message["port"])
        except Exception as e:  # the gate holds or refuses what it gets no answer for
            self.failed = str(e)
        if not self.stopping.is_set():
            self.failed = self.failed or "it stopped"
        self.ready.set()

    def _ask(self, host, port):
        # The gate has checked this, but it is the part that hostile code talks to.
        if gateway.clean_host(host) != host or port not in (80, 443):
            raise SandboxError("the gate sent a bad website name")
        now, question = time.time(), secrets.token_hex(8)
        with self.store.tx() as db:
            allowed = db.execute(
                "SELECT 1 FROM network_requests WHERE run_id = ? AND host = ? AND port = ?"
                " AND decision = 'run'", (self.run_id, host, port)).fetchone()
            db.execute("INSERT INTO network_requests VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       (question, self.run_id, self.step, host, port, now,
                        "run" if allowed else None, now if allowed else None))
        if allowed:
            self._tell(host, port, True)
            return
        self.open[question] = (host, port, now + self.recorder.question_seconds)
        self.recorder.on_question(host, port)

    def _tell(self, host, port, allow):
        _feed_line(self.proc.stdin, {"host": host, "port": port, "allow": allow})

    def _answer(self):
        while not self.stopping.wait(0.2):
            for question, (host, port, deadline) in list(self.open.items()):
                try:
                    with self.store.db() as db:
                        if time.time() >= deadline:
                            self._close(db, "timeout", "id = ?", question)
                        decision = db.execute("SELECT decision FROM network_requests"
                                              " WHERE id = ?", (question,)).fetchone()
                except sqlite3.Error:
                    continue  # busy; ask again
                if decision is None or decision[0]:
                    self._tell(host, port, decision is not None and decision[0] in ALLOWED)
                    del self.open[question]

    @staticmethod
    def _close(db, decision, where, *values):
        db.execute(f"UPDATE network_requests SET decision = ?, decided_at = ?"
                   f" WHERE decision IS NULL AND {where}", (decision, time.time(), *values))

    def stop(self):
        self.stopping.set()
        # A command can end the moment its gate dies, before _read has noticed.
        if self.manager.stop_gate(self.sandbox_id, self.proc):
            self.failed = self.failed or "it stopped"
        for thread in self.threads:
            thread.join(10)
        self.open.clear()
        with self.store.db() as db:
            self._close(db, "ended", "run_id = ? AND step_number = ?", self.run_id, self.step)


class Recorder:
    def __init__(self, manager: Manager | None = None, store: Store | None = None, *,
                 max_snapshot_bytes=512 * 2**20, max_snapshot_entries=50_000,
                 snapshot_timeout=60, lease_seconds=30, question_seconds=120, gate_test=None):
        self.manager = manager or Manager()
        self.store = store or Store()
        self.max_snapshot_bytes = max_snapshot_bytes
        self.max_snapshot_entries = max_snapshot_entries
        self.snapshot_timeout = snapshot_timeout
        self.lease_seconds = lease_seconds
        self.question_seconds = question_seconds
        # For agentbox's own tests: {"test_names": {host: address}, "test_addresses":
        # [address]} lets local containers stand in for websites. Nothing in the
        # CLI or the API sets it.
        self.gate_test = gate_test or {}
        self.on_question = lambda host, port: None

    # -- leases ------------------------------------------------------------

    @staticmethod
    def _run_row(db, run_id):
        row = db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            raise NotFound("no such run")
        return row

    @contextmanager
    def _lease(self, run_id):
        """Hold the run, so one command at a time changes it, across processes.

        A lease ends by itself, because a process that was killed can't give
        its lease back.
        """
        owner = secrets.token_hex(8)
        with self.store.tx() as db:
            run = self._run_row(db, run_id)
            if run["lease_owner"] and run["lease_until"] > time.time():
                raise Conflict("this run is busy with another command")
            self._interrupt(db, run_id, INTERRUPTED)
            db.execute("UPDATE runs SET lease_owner = ?, lease_until = ? WHERE id = ?",
                       (owner, time.time() + self.lease_seconds, run_id))
        done = threading.Event()

        def renew():
            while not done.wait(self.lease_seconds / 5):
                try:
                    with self.store.db() as db:
                        db.execute("UPDATE runs SET lease_until = ? WHERE id = ? AND lease_owner = ?",
                                   (time.time() + self.lease_seconds, run_id, owner))
                except Exception:
                    pass  # try again; _own() checks before anything is saved

        thread = threading.Thread(target=renew, daemon=True)
        thread.start()
        note = INTERRUPTED
        try:
            yield Lease(run_id, owner, json.loads(run["settings"]))
        except Exception as e:
            note = f"Recording failed: {e}"
            raise
        finally:
            done.set()
            thread.join()
            with self.store.tx() as db:
                if db.execute("SELECT 1 FROM runs WHERE id = ? AND lease_owner = ?",
                              (run_id, owner)).fetchone():
                    self._interrupt(db, run_id, note)
                    db.execute("UPDATE runs SET lease_owner = NULL, lease_until = NULL"
                               " WHERE id = ?", (run_id,))

    @staticmethod
    def _interrupt(db, run_id, note):
        """Close a step that nobody is working on, and its sandbox with it.

        The sandbox may hold half of a command's work, so it isn't reused.
        """
        now = time.time()
        if db.execute("UPDATE steps SET status = 'interrupted', ended_at = ?, note = ?"
                      " WHERE run_id = ? AND status = 'running'", (now, note, run_id)).rowcount:
            db.execute("UPDATE generations SET status = 'ended', ended_at = ?,"
                       " end_reason = 'interrupted' WHERE run_id = ? AND status = 'active'",
                       (now, run_id))
        _Gate._close(db, "ended", "run_id = ?", run_id)

    def _settle(self, run_id):
        """Before reading a run, close a step whose AgentBox process has died."""
        dead = ("SELECT 1 FROM runs JOIN steps ON run_id = id AND steps.status = 'running'"
                " WHERE id = ? AND (lease_owner IS NULL OR lease_until <= ?)")
        with self.store.db() as db:
            self._run_row(db, run_id)
            if not db.execute(dead, (run_id, time.time())).fetchone():
                return
        with self.store.tx() as db:
            if db.execute(dead, (run_id, time.time())).fetchone():
                self._interrupt(db, run_id, INTERRUPTED)
                # It may only have been asleep, with the computer. Taking the
                # lease away stops it from changing the step when it wakes.
                db.execute("UPDATE runs SET lease_owner = NULL, lease_until = NULL WHERE id = ?",
                           (run_id,))

    @contextmanager
    def _own(self, lease):
        """A write transaction that fails if someone else has taken the run."""
        with self.store.tx() as db:
            if self._run_row(db, lease.run_id)["lease_owner"] != lease.owner:
                raise Conflict("another process took over this run")
            yield db

    # -- sandboxes ---------------------------------------------------------

    def _create(self, settings, extra=0):
        # The runtime is part of the run. Without this, a run started under
        # gVisor could quietly resume under plain Docker.
        settings = dict(settings)
        runtime = settings.pop("runtime")
        settings["gated"] = settings.pop("network") == "ask"
        policy = replace(self.manager.policy,
                         max_sandboxes=self.manager.policy.max_sandboxes + extra)
        return Manager(policy, runtime).create(**settings)

    @staticmethod
    def _generation(db, run_id):
        return db.execute("SELECT * FROM generations WHERE run_id = ?"
                          " ORDER BY number DESC LIMIT 1", (run_id,)).fetchone()

    def _new_generation(self, lease, target, kind, changes, note=None, extra=0):
        """Move the run to a new sandbox that holds the files from step `target`.

        Returns (generation, sandbox id, step). Until the transaction commits,
        the run still uses its old sandbox, so a failure changes nothing.
        """
        began = time.time()
        with self.store.db() as db:
            entries = self.store.manifest(db, target["snapshot_id"])
        box = self._create(lease.settings, extra)
        try:
            with self.store.saving():
                self._restore(box.id, entries)
            with self._own(lease) as db:
                self._end_generation(db, lease.run_id, kind)
                number = self._generation(db, lease.run_id)["number"] + 1
                self._start_generation(db, lease.run_id, number, box)
                step, now = self._next_step(db, lease.run_id), time.time()
                db.execute(
                    "INSERT INTO steps (run_id, number, kind, status, started_at, ended_at,"
                    " duration, generation, snapshot_id, target_step, changes, note)"
                    " VALUES (?, ?, ?, 'ok', ?, ?, ?, ?, ?, ?, ?, ?)",
                    (lease.run_id, step, kind, began, now, now - began, number,
                     target["snapshot_id"], target["number"], json.dumps(changes), note))
        except BaseException:
            self.manager._remove(box.id)
            raise
        return number, box.id, step

    def _ready(self, lease) -> tuple[int, str]:
        """The run's current generation and sandbox, rebuilt first if it is gone."""
        with self.store.db() as db:
            gen = self._generation(db, lease.run_id)
        reason = gen["end_reason"]
        if gen["status"] == "active":
            try:
                state = self.manager.get(gen["sandbox_id"]).state
            except NotFound:
                state = None
            if state == "running":
                return gen["number"], gen["sandbox_id"]
            if state == "paused":
                raise Conflict(f"this run's sandbox is paused; use: agentbox resume {gen['sandbox_id']}")
            over = time.time() >= gen["created_at"] + lease.settings["ttl"]
            reason = "expired" if over else "removed"
            with self._own(lease) as db:
                self._end_generation(db, lease.run_id, reason)
        self.manager._remove(gen["sandbox_id"])

        with self.store.db() as db:
            base = self._last_complete(db, lease.run_id)
        number, box, _ = self._new_generation(
            lease, base, "reset" if reason == "reset" else "resume", self._no_changes(),
            f"{WHY_REBUILT[reason]}. Files restored from step {base['number']}.")
        return number, box

    @staticmethod
    def _start_generation(db, run_id, number, box):
        db.execute("INSERT INTO generations (run_id, number, sandbox_id, status, created_at)"
                   " VALUES (?, ?, ?, 'active', ?)", (run_id, number, box.id, box.created_at))

    @staticmethod
    def _end_generation(db, run_id, reason):
        db.execute("UPDATE generations SET status = 'ended', ended_at = ?, end_reason = ?"
                   " WHERE run_id = ? AND status = 'active'", (time.time(), reason, run_id))

    @staticmethod
    def _next_step(db, run_id):
        return db.execute("SELECT COALESCE(MAX(number), -1) + 1 FROM steps WHERE run_id = ?",
                          (run_id,)).fetchone()[0]

    @staticmethod
    def _last_complete(db, run_id, before=None):
        """The newest step with a complete snapshot, or None."""
        return db.execute(
            "SELECT steps.number, snapshot_id FROM steps JOIN snapshots ON snapshots.id = snapshot_id"
            " WHERE steps.run_id = ? AND complete = 1 AND (? IS NULL OR steps.number < ?)"
            " ORDER BY steps.number DESC LIMIT 1", (run_id, before, before)).fetchone()

    # -- moving files in and out -------------------------------------------

    def _snapshot(self, sandbox_id):
        """Read the workspace into the store.

        Returns (entries, skipped, complete, reset). `reset` means that stopping
        a stuck `tar` took a restart, so the workspace is now empty.
        """
        proc = subprocess.Popen(
            ["docker", "exec", "--user", USER, "--workdir", WORKDIR,
             self.manager._name(sandbox_id), "tar", "-cf", "-", "."],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        errors = _Capture(proc.stderr, 64_000)
        late = threading.Event()
        timer = threading.Timer(self.snapshot_timeout, lambda: (late.set(), proc.kill()))
        timer.daemon = True
        timer.start()
        entries, skipped, problem = {}, [], None
        try:
            self._read_tar(proc.stdout, entries, skipped)
            while proc.stdout.read(65536):  # let tar finish writing its padding
                pass
            proc.wait()
        except _Stop as e:
            problem = {"path": e.path, "reason": e.reason}
        except (tarfile.TarError, EOFError):
            problem = {"path": None, "reason": "the workspace could not be read to the end"}
        finally:
            timer.cancel()
            stuck = problem is not None or proc.poll() is None or late.is_set()
            proc.kill()
            proc.wait()
            reset = self.manager._kill_all(sandbox_id) if stuck else False
        if late.is_set():
            problem = {"path": None,
                       "reason": f"saving the files took longer than {self.snapshot_timeout:g} seconds"}
        errors.join(5)
        for line in errors.data.decode("utf-8", "replace").splitlines():
            if match := _TAR_ERROR.fullmatch(line.strip()):
                skipped.append({"path": match[1].removeprefix("./"), "reason": match[2]})
        if problem is None and proc.returncode:
            if not skipped:
                skipped.append({"path": None, "reason": errors.data.decode("utf-8", "replace").strip()
                                or f"tar failed with exit code {proc.returncode}"})
            complete = False
        else:
            complete = problem is None
        if problem:
            skipped.insert(0, problem)
        if len(skipped) > MAX_SKIPPED:
            more = len(skipped) - MAX_SKIPPED
            skipped = [*skipped[:MAX_SKIPPED], {"path": None, "reason": f"and {more} more"}]
        return entries, skipped, complete, reset

    def _read_tar(self, stream, entries, skipped):
        # Only ever read: nothing from the sandbox is unpacked on the host.
        total, saving = 0, deque()
        # Leaving the `with` waits for every save, so all of the objects exist
        # before a manifest can name them.
        with ThreadPoolExecutor(DISK_THREADS) as pool, tarfile.open(
                fileobj=stream, mode="r|", encoding="utf-8", errors="surrogateescape") as tar:
            for member in tar:
                path = _member_path(member.name)
                if path in entries:
                    raise _Stop("the archive lists this path twice", path)
                if len(entries) + len(skipped) >= self.max_snapshot_entries:
                    raise _Stop(f"more than {self.max_snapshot_entries} files and folders")
                mode = member.mode & 0o7777
                if member.isdir():
                    entries[path] = Entry(path, "dir", mode)
                elif member.issym():
                    entries[path] = Entry(path, "link", mode, target=member.linkname)
                elif member.islnk():
                    first = entries.get(_member_path(member.linkname))
                    if first is None:
                        skipped.append({"path": path, "reason": "hard link to a skipped file"})
                    else:
                        entries[path] = replace(first, path=path)
                elif member.isreg():
                    # tar announces the size first, so a huge sparse file is
                    # refused before any of its zeros are read.
                    total += member.size
                    if total > self.max_snapshot_bytes:
                        raise _Stop(f"the files are larger than {self.max_snapshot_bytes} bytes"
                                    " in total", path)
                    source = tar.extractfile(member)
                    if member.size > CHUNK:
                        digest = self.store.put_stream(source, member.size)
                    else:
                        data = source.read()
                        digest = hashlib.sha256(data).hexdigest()
                        saving.append(pool.submit(self.store.put, data))
                        if len(saving) > 4 * DISK_THREADS:  # bounds the memory in use
                            saving.popleft().result()
                    entries[path] = Entry(path, "file", mode, member.size, digest)
                else:
                    skipped.append({"path": path, "reason": "not a regular file, folder or link"})
            for save in saving:
                save.result()  # raises if it failed

    def _send(self, sandbox_id, items):
        """Unpack (entry, chunks) pairs inside the sandbox, as the agent's user."""
        proc = subprocess.Popen(
            ["docker", "exec", "--interactive", "--user", USER, "--workdir", WORKDIR,
             self.manager._name(sandbox_id), "tar", "-xpf", "-", "--no-same-owner"],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        errors = _Capture(proc.stderr, 64_000)
        timer = threading.Timer(self.snapshot_timeout, proc.kill)
        timer.daemon = True
        timer.start()
        try:
            with tarfile.open(fileobj=proc.stdin, mode="w|", format=tarfile.GNU_FORMAT,
                              encoding="utf-8", errors="surrogateescape") as tar:
                for entry, chunks in items:
                    reader = _ChunkReader(chunks) if chunks else None
                    tar.addfile(_tar_info(entry), reader)
                    if reader:
                        reader.finish()
            proc.stdin.close()
            proc.wait()
        except (BrokenPipeError, ConnectionError, OSError) as e:
            proc.kill()
            proc.wait()
            errors.join(5)
            message = errors.data.decode("utf-8", "replace").strip()
            raise SandboxError(f"could not copy files into the sandbox: {message or e}") from None
        finally:
            timer.cancel()
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            try:
                proc.stdin.close()
            except OSError:
                pass  # unsent data for a process that has gone
        errors.join(5)
        if proc.returncode:
            message = errors.data.decode("utf-8", "replace").strip()
            if "No space left" in message:
                message = "the files don't fit; half of --memory is available for them"
            raise SandboxError(f"could not copy files into the sandbox: {message[:2000]}")

    def _restore(self, sandbox_id, entries):
        """Fill an empty sandbox from a manifest, then read it back to check."""
        self._send(sandbox_id, ((e, self.store.chunks(e.hash) if e.hash else None)
                                for e in entries.values()))
        found, _, complete, _ = self._snapshot(sandbox_id)
        if not complete or found != entries:
            raise SandboxError("the restored files don't match the saved ones")

    # -- starting a run ----------------------------------------------------

    def _scan(self, root: Path):
        """List a project folder. Returns (entries with their host paths, skipped)."""
        found, skipped, total = [], [], 0
        # Windows has no Unix modes to copy.
        real_modes = os.name != "nt"

        def visit(folder, prefix):
            nonlocal total
            try:
                children = sorted(os.scandir(folder), key=lambda c: c.name)
            except OSError as e:
                skipped.append({"path": prefix, "reason": e.strerror or str(e)})
                return
            for child in children:
                path = f"{prefix}{child.name}"
                info = child.stat(follow_symlinks=False)
                junction = getattr(info, "st_reparse_tag", 0) == 0xA0000003
                try:
                    path.encode("utf-8", "surrogateescape")
                except UnicodeEncodeError:
                    skipped.append({"path": path, "reason": "the name can't be stored"})
                    continue
                if child.name == ".git":
                    skipped.append({"path": path, "reason": "Git data is not copied"})
                elif junction:
                    skipped.append({"path": path, "reason": "a junction to another folder"})
                elif child.is_symlink():
                    target = os.readlink(child.path)
                    inside = os.path.normpath(os.path.join(os.path.dirname(path), target))
                    if os.path.isabs(target) or os.path.splitdrive(target)[0] \
                            or inside.split(os.sep)[0] == "..":
                        skipped.append({"path": path, "reason": "a link to outside the folder"})
                    else:
                        found.append((Entry(path, "link", 0o777,
                                            target=target.replace(os.sep, "/")), None))
                elif stat.S_ISDIR(info.st_mode):
                    # The agent's user must be able to open what it is given.
                    mode = stat.S_IMODE(info.st_mode) | 0o700 if real_modes else 0o755
                    found.append((Entry(path, "dir", mode), None))
                    visit(child.path, f"{path}/")
                elif stat.S_ISREG(info.st_mode):
                    mode = stat.S_IMODE(info.st_mode) | 0o600 if real_modes else 0o644
                    total += info.st_size
                    found.append((Entry(path, "file", mode, info.st_size), child.path))
                else:
                    skipped.append({"path": path, "reason": "not a regular file, folder or link"})
                if total > self.max_snapshot_bytes:
                    raise Invalid(f"{root} holds more than {self.max_snapshot_bytes} bytes")
                if len(found) >= self.max_snapshot_entries:
                    raise Invalid(f"{root} holds more than {self.max_snapshot_entries} files")

        visit(root, "")
        return found, skipped

    def start(self, name=None, from_dir=None, *, image="python:3.12-slim", memory_mb=512,
              cpus=1.0, pids=128, ttl=3600, network="none") -> dict:
        """Start a run. The result holds its agent token, which is not stored.

        With network="ask", the owner is asked about each website. Otherwise
        the run has no network at all.
        """
        if network not in ("none", "ask"):
            raise Invalid('network must be "none" or "ask"')
        if network == "ask":
            if problem := self.manager.gate_problem():
                raise Invalid(problem)
            self.manager.pull_gate()
        name = self._label("name", name)
        found, left_out = [], []
        if from_dir is not None:
            root = Path(from_dir).resolve()
            if not root.is_dir():
                raise Invalid(f"{from_dir} is not a folder")
            name = name or root.name
            found, left_out = self._scan(root)
        settings = dict(image=image, memory_mb=memory_mb, cpus=cpus, pids=pids, ttl=ttl,
                        network=network, runtime=self.manager.runtime)
        run_id, token = secrets.token_hex(6), secrets.token_urlsafe(32)
        began = time.time()
        box = self._create(settings)
        try:
            if found:
                self._send(box.id, ((entry, self._read_host(path) if path else None)
                                    for entry, path in found))
            with self.store.saving():
                entries, skipped, complete, _ = self._snapshot(box.id)
                if not complete:
                    raise SandboxError(f"could not save the starting files: {skipped[0]['reason']}")
                now = time.time()
                # All in one transaction, so a run never exists without its step 0.
                with self.store.tx() as db:
                    db.execute(
                        "INSERT INTO runs (id, name, created_at, settings, status, agent_token_hash)"
                        " VALUES (?, ?, ?, ?, 'active', ?)",
                        (run_id, name or f"Run {run_id}", began, json.dumps(settings),
                         hashlib.sha256(token.encode()).hexdigest()))
                    self._start_generation(db, run_id, 1, box)
                    snapshot_id = self.store.save_manifest(db, run_id, entries, True,
                                                           json.dumps(left_out + skipped))
                    db.execute(
                        "INSERT INTO steps (run_id, number, kind, status, started_at, ended_at,"
                        " duration, generation, snapshot_id, changes)"
                        " VALUES (?, 0, 'start', 'ok', ?, ?, ?, 1, ?, ?)",
                        (run_id, began, now, now - began, snapshot_id, json.dumps(self._no_changes())))
        except BaseException:
            self.manager._remove(box.id)
            raise
        return {**self.run(run_id), "agent_token": token, "skipped": left_out + skipped}

    @staticmethod
    def _read_host(path):
        with open(path, "rb") as f:
            while data := f.read(1 << 20):
                yield data

    @staticmethod
    def _label(what, value):
        if value is None:
            return None
        if not isinstance(value, str):
            raise Invalid(f"{what} must be a string")
        value = " ".join(value.split())
        if len(value) > MAX_TITLE:
            raise Invalid(f"{what} must be at most {MAX_TITLE} characters")
        try:
            value.encode()
        except UnicodeEncodeError:
            raise Invalid(f"{what} is not valid Unicode text") from None
        return value or None

    def is_agent(self, run_id, token: str) -> bool:
        """Whether this is the agent token for this run."""
        with self.store.db() as db:
            row = db.execute("SELECT agent_token_hash FROM runs WHERE id = ?", (run_id,)).fetchone()
        given = hashlib.sha256(token.encode(errors="replace")).hexdigest()
        return hmac.compare_digest(given, row[0] if row else "")

    # -- recording steps ---------------------------------------------------

    def exec(self, run_id, command, *, timeout=30, title=None) -> StepResult:
        """Run a command in the run's sandbox and record what it did."""
        # Check first, so that a malformed request doesn't become a step.
        self.manager._argv(command)
        _number("timeout", timeout, 0.1, self.manager.policy.max_exec_timeout, integer=False)
        title = self._label("title", title)
        return self._record(
            run_id, "exec", command, title,
            lambda box, gate: self.manager.exec(
                box, command, timeout=timeout, env=gate and gate.env(),
                paused=gate and gate.paused))

    def write_file(self, run_id, path, data: bytes) -> int:
        """Write a file as a recorded step. Returns the step's number."""
        self.manager._path(path)
        try:
            path.encode()
        except UnicodeEncodeError:
            # Windows can't pass such a name to docker. A command can still
            # create one, and the history shows it.
            raise Invalid("the path is not valid Unicode text") from None
        if len(data) > self.manager.policy.max_file_bytes:
            raise Invalid("file is too large")

        def write(box, gate):
            began = time.monotonic()
            code, message = 0, b""
            try:
                self.manager.write_file(box, path, data)
            except Invalid as e:  # the sandbox refused, such as a read-only path
                code, message = 1, str(e).encode(errors="replace")
            return ExecResult(code, b"", message, False, False, False, time.monotonic() - began)

        done = self._record(run_id, "write", path, None, write)
        if done.result.exit_code:
            raise Invalid(done.result.stderr.decode(errors="replace"))
        return done.step

    def read_file(self, run_id, path) -> bytes:
        """Read a file from the sandbox. This is not a step.

        It takes the lease all the same: a reader is one more process owned by
        the agent's user, which would get in the way of stopping leftovers.
        """
        with self._lease(run_id) as lease:
            _, box = self._ready(lease)
            try:
                return self.manager.read_file(box, path)
            except Invalid:
                raise
            except SandboxError:
                # Stopping a stuck read may have emptied the workspace.
                with self._own(lease) as db:
                    self._end_generation(db, run_id, "reset")
                raise

    def _record(self, run_id, kind, command, title, action) -> StepResult:
        with self._lease(run_id) as lease:
            generation, box = self._ready(lease)
            gate = None
            if kind == "exec" and lease.settings["network"] == "ask":
                gate = _Gate(self, run_id, box, lease.settings["runtime"])
            try:
                with self._own(lease) as db:
                    number = self._next_step(db, run_id)
                    if gate:
                        gate.step = number
                    db.execute(
                        "INSERT INTO steps (run_id, number, kind, status, title, command,"
                        " started_at, generation) VALUES (?, ?, ?, 'running', ?, ?, ?, ?)",
                        (run_id, number, kind, title, json.dumps(command), time.time(), generation))
                result = action(box, gate)
                # A process left behind could change files after its step has ended.
                lost = self.manager._kill_all(box) or result.reset
            finally:
                if gate:
                    gate.stop()
            with self.store.saving():
                entries, skipped, complete, note = {}, [], False, None
                if not lost:
                    entries, skipped, complete, lost = self._snapshot(box)
                end_reason = "reset" if lost else None
                if not complete:
                    try:
                        self.manager.get(box)
                    except NotFound:
                        end_reason = "expired"
                if end_reason:
                    note = {"reset": "The sandbox was reset before the files could be saved",
                            "expired": "The sandbox ended before the files could be saved"}[end_reason]
                if gate and gate.failed:
                    note = "; ".join(filter(None, [
                        note, f"The network gate failed, so websites were blocked: {gate.failed}"]))

                stdout, stderr = self.store.put(result.stdout), self.store.put(result.stderr)
                with self.store.db() as db:
                    base = self._last_complete(db, run_id, before=number)
                    before = self.store.manifest(db, base["snapshot_id"])
                changes = None
                if not end_reason:
                    changes, _ = self.diff(before, entries, partial=not complete)
                status = "timed_out" if result.timed_out else "failed" if result.exit_code else "ok"
                with self._own(lease) as db:
                    snapshot_id = None
                    if complete and not skipped and entries == before and not self._skipped(
                            db, base["snapshot_id"]):
                        snapshot_id = base["snapshot_id"]  # nothing changed, so share it
                    elif not end_reason:
                        snapshot_id = self.store.save_manifest(db, run_id, entries, complete,
                                                               json.dumps(skipped))
                    db.execute(
                        "UPDATE steps SET status = ?, exit_code = ?, duration = ?, stdout_hash = ?,"
                        " stderr_hash = ?, truncated = ?, ended_at = ?, snapshot_id = ?, changes = ?,"
                        " note = ? WHERE run_id = ? AND number = ?",
                        (status, result.exit_code, result.duration, stdout, stderr, result.truncated,
                         time.time(), snapshot_id, changes and json.dumps(changes), note,
                         run_id, number))
                    if end_reason:
                        self._end_generation(db, run_id, end_reason)
            if end_reason == "reset":
                self._ready(lease)
        return StepResult(number, status, replace(result, reset=end_reason == "reset"))

    @staticmethod
    def _skipped(db, snapshot_id):
        return json.loads(db.execute("SELECT skipped FROM snapshots WHERE id = ?",
                                     (snapshot_id,)).fetchone()[0])

    # -- undo, export and forget -------------------------------------------

    def _complete_step(self, db, run_id, number):
        row = self._step_row(db, run_id, number)
        if not row["complete"]:
            raise Invalid(f"the files after step {number} were not all saved")
        return row

    def undo(self, run_id, to) -> dict:
        """Put the files back to how they were after step `to`, as a new step."""
        with self._lease(run_id) as lease:
            with self.store.db() as db:
                target = self._complete_step(db, run_id, to)
                old = self._generation(db, run_id)["sandbox_id"]
                latest = self._last_complete(db, run_id)
                changes, _ = self.diff(self.store.manifest(db, latest["snapshot_id"]),
                                       self.store.manifest(db, target["snapshot_id"]))
            _, _, step = self._new_generation(lease, target, "undo", changes, extra=1)
            try:
                self.manager._remove(old)
            except SandboxError:
                pass  # the undo is done, and the old sandbox's time limit removes it
        return self.steps(run_id, step - 1)["steps"][0]

    def compare(self, run_id, start, to) -> dict:
        """What undoing to step `to` would change, with step `start` as the latest."""
        self._settle(run_id)
        with self.store.db() as db:
            latest = self._step_row(db, run_id, start)
            # A step without a complete snapshot can't be compared with, so undo
            # uses the one before it. The preview has to do the same.
            base = self._last_complete(db, run_id, before=start + 1)
            target = self._complete_step(db, run_id, to)
            old = self.store.manifest(db, base["snapshot_id"])
            new = self.store.manifest(db, target["snapshot_id"])
        changes, diffs = self.diff(old, new)
        # False when some files after `start` could not be read, so that there may
        # be differences that nobody can list.
        known = latest["snapshot_id"] is None or bool(latest["complete"])
        return {"changes": changes, "diffs": diffs, "complete": known}

    def export(self, run_id, to, step=None) -> dict:
        """Save the files after a step, by default the latest, as a zip file."""
        self._settle(run_id)
        to = Path(to)
        with self.store.db() as db:
            if step is None:
                step = self._last_complete(db, run_id)["number"]
            row = self._step_row(db, run_id, step)
            if row["snapshot_id"] is None:
                raise Invalid(f"the files after step {step} were not saved")
            entries = self.store.manifest(db, row["snapshot_id"])
        if to.exists():
            raise Invalid(f"{to} already exists")
        skipped, count = json.loads(row["skipped"]), 0
        when = time.localtime(row["ended_at"])[:6]
        # Written beside the target and then renamed, so that a damaged object
        # doesn't leave half a zip file behind.
        fd, temporary = tempfile.mkstemp(prefix=".agentbox-", suffix=".zip", dir=to.parent)
        try:
            with os.fdopen(fd, "wb") as f, zipfile.ZipFile(f, "w", zipfile.ZIP_DEFLATED) as out:
                for entry in entries.values():
                    if entry.path == ".":
                        continue
                    if reason := _zip_problem(entry):
                        skipped.append({"path": entry.path, "reason": reason})
                        continue
                    folder = entry.type == "dir"
                    info = zipfile.ZipInfo(entry.path + "/" * folder, when)
                    kind = {"dir": stat.S_IFDIR, "link": stat.S_IFLNK}.get(entry.type, stat.S_IFREG)
                    info.create_system = 3  # Unix, so that the modes are used
                    info.external_attr = (kind | entry.mode & 0o777) << 16 | 0x10 * folder
                    info.compress_type = zipfile.ZIP_DEFLATED
                    if folder:
                        out.writestr(info, b"")
                        continue
                    info.file_size = entry.size
                    chunks = [entry.target.encode()] if entry.type == "link" \
                        else self.store.chunks(entry.hash)
                    with out.open(info, "w") as item:
                        for chunk in chunks:
                            item.write(chunk)
                    count += 1
            os.replace(temporary, to)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise
        return {"step": step, "files": count, "skipped": skipped}

    def forget(self, run_id) -> int:
        """Delete a run, its sandbox and its history, for good.

        Returns how many saved files could not be deleted because they were
        being read. The next forget tries those again.
        """
        with self._lease(run_id) as lease, self.store.sweeping():
            with self.store.db() as db:
                boxes = [r[0] for r in db.execute(
                    "SELECT sandbox_id FROM generations WHERE run_id = ?", (run_id,))]
            for box in boxes:
                self.manager._remove(box)
            with self._own(lease) as db:
                db.execute("DELETE FROM runs WHERE id = ?", (run_id,))
            return self.store.sweep()

    # -- website requests --------------------------------------------------

    _OPEN = (" FROM network_requests JOIN steps ON steps.run_id = network_requests.run_id"
             " AND number = step_number WHERE decision IS NULL AND status = 'running'"
             " AND asked_at > ?")

    def approvals(self) -> list[dict]:
        """The website requests that are waiting for an answer, oldest first."""
        now = time.time()
        with self.store.db() as db:
            rows = db.execute(f"SELECT network_requests.*{self._OPEN} ORDER BY asked_at, id",
                              (now - self.question_seconds,)).fetchall()
        return [{"id": r["id"], "run_id": r["run_id"], "step": r["step_number"], "host": r["host"],
                 "port": r["port"],
                 "seconds_left": round(r["asked_at"] + self.question_seconds - now)} for r in rows]

    def answer(self, request_id, decision):
        """Answer a website request, with "once", "run" or "block"."""
        if decision not in ("once", "run", "block"):
            raise Invalid('decision must be "once", "run" or "block"')
        now = time.time()
        with self.store.tx() as db:
            if not db.execute("SELECT 1 FROM network_requests WHERE id = ?",
                              (request_id,)).fetchone():
                raise NotFound("no such request")
            if not db.execute(f"SELECT 1{self._OPEN} AND id = ?",
                              (now - self.question_seconds, request_id)).fetchone():
                raise Conflict("this request was already answered, or has ended")
            db.execute("UPDATE network_requests SET decision = ?, decided_at = ? WHERE id = ?",
                       (decision, now, request_id))

    @staticmethod
    def _websites(db, run_id, number=None):
        """Step number -> the websites it asked for."""
        found = {}
        for r in db.execute("SELECT * FROM network_requests WHERE run_id = ?"
                            " AND (? IS NULL OR step_number = ?) ORDER BY asked_at, id",
                            (run_id, number, number)):
            found.setdefault(r["step_number"], []).append(
                {"host": r["host"], "port": r["port"], "decision": r["decision"]})
        return found

    # -- comparing ---------------------------------------------------------

    @staticmethod
    def _no_changes():
        return {"added": 0, "edited": 0, "deleted": 0, "lines_added": 0, "lines_removed": 0}

    def diff(self, old: dict, new: dict, partial=False):
        """Compare two manifests. Returns (totals, one entry per changed file).

        Folders are left out, so removing src/ counts the files that were in it.
        With `partial`, `new` may be missing files, so nothing counts as deleted.
        """
        totals, files = self._no_changes(), []
        budget, compare = {"work": MAX_DIFF_WORK}, []
        room = MAX_DIFF_TOTAL
        for path in sorted(old.keys() | new.keys()):
            a, b = old.get(path), new.get(path)
            a, b = (None if e is None or e.type == "dir" else e for e in (a, b))
            if a == b or (b is None and partial):
                continue
            change = "added" if a is None else "deleted" if b is None else "edited"
            item = {"path": path, "change": change, "lines_added": 0, "lines_removed": 0,
                    "binary": False, "too_large": False, "size": (b or a).size, "lines": []}
            if a and b and a.mode != b.mode:
                item["mode"] = [f"{a.mode:04o}", f"{b.mode:04o}"]
            if not (a and b and (a.type, a.hash, a.target) == (b.type, b.hash, b.target)):
                size = sum(e.size for e in (a, b) if e)
                if any(e and e.size > MAX_DIFF_FILE for e in (a, b)) or size > room:
                    item["too_large"] = True
                else:
                    room -= size
                    compare.append((item, a, b))
            totals[change] += 1
            files.append(item)
        with ThreadPoolExecutor(DISK_THREADS) as pool:
            sides = pool.map(self._content, (e for _, a, b in compare for e in (a, b)))
            for item, _, _ in compare:
                self._compare(item, next(sides), next(sides), budget)
                totals["lines_added"] += item["lines_added"]
                totals["lines_removed"] += item["lines_removed"]
        return totals, files

    def _content(self, entry):
        if entry is None:
            return b""
        if entry.type == "link":
            return f"link to {entry.target}".encode("utf-8", "replace")
        return self.store.get(entry.hash)

    @staticmethod
    def _compare(item, a, b, budget):
        sides = []
        for data in (a, b):
            try:
                text = data.decode()
            except UnicodeDecodeError:
                text = "\0"
            if "\0" in text:
                item["binary"] = True
                return
            sides.append(_split(text))
        try:
            lines = _diff_lines(*sides, budget)
        except _TooMuchWork:
            budget["work"] = 0
            item["too_large"] = True
            return
        item["lines"] = lines
        item["lines_added"] = sum(sign == "+" for sign, _ in lines)
        item["lines_removed"] = sum(sign == "-" for sign, _ in lines)

    # -- reading history ---------------------------------------------------

    @staticmethod
    def _run_dict(row, running):
        settings = json.loads(row["settings"])
        return {"id": row["id"], "name": row["name"], "status": row["status"],
                "created_at": _when(row["created_at"]), "running_step": running,
                "settings": settings}

    _RUNS = ("SELECT runs.*, (SELECT number FROM steps WHERE run_id = runs.id"
             " AND status = 'running') AS running,"
             " (SELECT COUNT(*) FROM steps WHERE run_id = runs.id) AS step_count FROM runs")

    def runs(self) -> list[dict]:
        """All runs, newest first."""
        with self.store.db() as db:
            ids = [r[0] for r in db.execute("SELECT run_id FROM steps WHERE status = 'running'")]
        for run_id in ids:
            self._settle(run_id)
        with self.store.db() as db:
            return [{**self._run_dict(r, r["running"]), "step_count": r["step_count"]}
                    for r in db.execute(f"{self._RUNS} ORDER BY created_at DESC, id")]

    def run(self, run_id) -> dict:
        self._settle(run_id)
        with self.store.db() as db:
            row = db.execute(f"{self._RUNS} WHERE id = ?", (run_id,)).fetchone()
        return {**self._run_dict(row, row["running"]), "step_count": row["step_count"]}

    _STEPS = ("SELECT steps.*, complete, skipped, file_count FROM steps"
              " LEFT JOIN snapshots ON snapshots.id = snapshot_id WHERE steps.run_id = ?")

    @staticmethod
    def _step_dict(row, websites):
        return {
            "number": row["number"], "kind": row["kind"], "status": row["status"],
            "title": row["title"], "command": row["command"] and json.loads(row["command"]),
            "exit_code": row["exit_code"], "started_at": _when(row["started_at"]),
            "duration": row["duration"] and round(row["duration"], 3),
            "target_step": row["target_step"], "note": row["note"],
            # Both are null when the files could not be saved.
            "snapshot_complete": bool(row["complete"]),
            "changes": row["changes"] and json.loads(row["changes"]),
            "file_count": row["file_count"],
            "websites": websites.get(row["number"], []),
        }

    def steps(self, run_id, after=-1) -> dict:
        _number("after", after, -1, 2**31)
        run = self.run(run_id)
        with self.store.db() as db:
            rows = db.execute(f"{self._STEPS} AND number > ? ORDER BY number",
                              (run_id, after)).fetchall()
            websites = self._websites(db, run_id)
        return {"run": {k: run[k] for k in ("id", "name", "running_step")},
                "steps": [self._step_dict(r, websites) for r in rows]}

    def _step_row(self, db, run_id, number):
        _number("step", number, 0, 2**31)
        row = db.execute(f"{self._STEPS} AND number = ?", (run_id, number)).fetchone()
        if row is None:
            raise NotFound("no such step")
        return row

    def step(self, run_id, number) -> dict:
        """One step with its output, files and differences."""
        self._settle(run_id)
        with self.store.db() as db:
            row = self._step_row(db, run_id, number)
            websites = self._websites(db, run_id, number)
            entries = self.store.manifest(db, row["snapshot_id"]) if row["snapshot_id"] else {}
            base = self._last_complete(db, run_id, before=number)
            before = self.store.manifest(db, base["snapshot_id"]) if base else entries
        diffs = []
        if row["snapshot_id"]:
            _, diffs = self.diff(before, entries, partial=not row["complete"])
        return {
            **self._step_dict(row, websites),
            **{k: self.store.get(row[f"{k}_hash"]).decode(errors="replace")
               if row[f"{k}_hash"] else "" for k in ("stdout", "stderr")},
            "truncated": bool(row["truncated"]),
            "skipped": json.loads(row["skipped"] or "[]"),
            "files": [{"path": e.path, "type": e.type, "size": e.size, "hash": e.hash,
                       "target": e.target}
                      for e in entries.values() if e.path != "."],
            "diffs": diffs,
        }

    def file_at(self, run_id, number, path) -> bytes:
        """A file's contents as they were after a step."""
        self._settle(run_id)
        with self.store.db() as db:
            row = self._step_row(db, run_id, number)
            entry = self.store.manifest(db, row["snapshot_id"]).get(path)
        if entry is None or entry.type != "file":
            raise NotFound("no such file at that step")
        if entry.size > self.manager.policy.max_file_bytes:
            raise Invalid(f"file is larger than {self.manager.policy.max_file_bytes} bytes")
        return self.store.get(entry.hash)
