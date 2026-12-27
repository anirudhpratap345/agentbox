"""Run history on the host: a SQLite database and a content-addressed object store.

Objects are named by the SHA-256 of their contents, so a file that appears in
many snapshots is stored once, and damage shows up when it is read back.
"""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .manager import Conflict, SandboxError

CHUNK = 1 << 20
VERSION = 3
_HASH = re.compile(r"[0-9a-f]{64}")

# Paths are BLOBs: a Linux file name is any bytes, not always valid UTF-8.
SCHEMA = """
CREATE TABLE runs (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    created_at REAL NOT NULL,
    settings TEXT NOT NULL,
    status TEXT NOT NULL,
    agent_token_hash TEXT NOT NULL,
    lease_owner TEXT,
    lease_until REAL
);
CREATE TABLE generations (
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    number INTEGER NOT NULL,
    sandbox_id TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at REAL NOT NULL,
    ended_at REAL,
    end_reason TEXT,
    PRIMARY KEY (run_id, number)
);
CREATE TABLE snapshots (
    id INTEGER PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    complete INTEGER NOT NULL,
    skipped TEXT NOT NULL,
    file_count INTEGER NOT NULL
);
CREATE TABLE snapshot_files (
    snapshot_id INTEGER NOT NULL REFERENCES snapshots(id) ON DELETE CASCADE,
    path BLOB NOT NULL,
    type TEXT NOT NULL,
    mode INTEGER NOT NULL,
    size INTEGER NOT NULL,
    object_hash TEXT,
    link_target BLOB,
    PRIMARY KEY (snapshot_id, path)
) WITHOUT ROWID;
CREATE TABLE steps (
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    number INTEGER NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    title TEXT,
    command TEXT,
    exit_code INTEGER,
    duration REAL,
    stdout_hash TEXT,
    stderr_hash TEXT,
    truncated INTEGER NOT NULL DEFAULT 0,
    started_at REAL NOT NULL,
    ended_at REAL,
    generation INTEGER NOT NULL,
    snapshot_id INTEGER REFERENCES snapshots(id),
    target_step INTEGER,
    changes TEXT,
    note TEXT,
    PRIMARY KEY (run_id, number)
);
"""
# Version 2. `decision` is once, run, block, timeout or ended, and null while
# the question is open.
SCHEMA_2 = """
CREATE TABLE network_requests (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    step_number INTEGER NOT NULL,
    host TEXT NOT NULL,
    port INTEGER NOT NULL,
    asked_at REAL NOT NULL,
    decision TEXT,
    decided_at REAL
);
CREATE INDEX network_requests_run ON network_requests (run_id, step_number);
"""
# Version 3. `status` is running, pass, fail, unsure or error.
SCHEMA_3 = """
CREATE TABLE reviews (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    step_number INTEGER NOT NULL,
    task TEXT NOT NULL,
    model TEXT NOT NULL,
    status TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    problems TEXT NOT NULL DEFAULT '[]',
    commands TEXT NOT NULL DEFAULT '[]',
    tokens INTEGER NOT NULL DEFAULT 0,
    started_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX reviews_run ON reviews (run_id);
"""


class StoreError(SandboxError):
    """The recorded history is missing, damaged or from another version."""


@dataclass(frozen=True)
class Entry:
    """One path in a snapshot. Names that aren't UTF-8 use surrogateescape."""

    path: str
    type: str  # file, dir or link
    mode: int
    size: int = 0
    hash: str | None = None
    target: str | None = None


def data_dir() -> Path:
    if chosen := os.environ.get("AGENTBOX_DATA"):
        return Path(chosen)
    if sys.platform == "win32" and (local := os.environ.get("LOCALAPPDATA")):
        return Path(local) / "agentbox"
    return Path.home() / ".local" / "share" / "agentbox"


def _bytes(text):
    return None if text is None else text.encode("utf-8", "surrogateescape")


def _text(data):
    return None if data is None else data.decode("utf-8", "surrogateescape")


class Store:
    def __init__(self, root: Path | str | None = None):
        self.root = Path(root or data_dir())
        self.objects = self.root / "objects"
        self.path = self.root / "agentbox.db"
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.objects.mkdir(mode=0o700, exist_ok=True)
        # SQLite would create it with the umask's permissions.
        os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))
        with self.db() as db:
            if self._version(db) == 0:
                db.execute("PRAGMA journal_mode = WAL")
        with self.tx() as db:
            version = self._version(db)
            if version > VERSION:
                raise StoreError(f"{self.path} is from a newer agentbox")
            for schema in (SCHEMA, SCHEMA_2, SCHEMA_3)[version:]:
                for statement in schema.split(";"):
                    db.execute(statement)
            db.execute(f"PRAGMA user_version = {VERSION}")

    @staticmethod
    def _version(db):
        return db.execute("PRAGMA user_version").fetchone()[0]

    # -- database ----------------------------------------------------------

    @contextmanager
    def db(self):
        """A connection for one piece of work, so threads never share one."""
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("PRAGMA secure_delete = ON")  # forgotten rows are overwritten
            yield db
        finally:
            db.close()

    @contextmanager
    def tx(self):
        """A write transaction. IMMEDIATE takes the write lock up front, so
        nothing read inside can be changed by another process before commit."""
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")

    # -- objects -----------------------------------------------------------

    @contextmanager
    def _objects_lock(self, begin):
        # SQLite's own file locks work across processes on every system, and
        # the system releases them if a process is killed.
        db = sqlite3.connect(self.root / "objects.lock", timeout=90, isolation_level=None)
        try:
            try:
                db.execute(begin)
                db.execute("SELECT * FROM sqlite_master").fetchall()
            except sqlite3.OperationalError:
                raise Conflict("the saved files are in use; try again") from None
            yield
        finally:
            db.close()

    def saving(self):
        """Hold this from the first put() until the rows naming the objects are
        committed. Otherwise sweep() could remove one that put() found already there."""
        return self._objects_lock("BEGIN")

    def sweeping(self):
        """Hold this to remove objects. It waits for everyone who is saving."""
        return self._objects_lock("BEGIN EXCLUSIVE")

    def sweep(self) -> int:
        """Delete every object that no row names. Returns how many were in use."""
        with self.db() as db:
            used = {r[0] for r in db.execute(
                "SELECT object_hash FROM snapshot_files UNION SELECT stdout_hash FROM steps"
                " UNION SELECT stderr_hash FROM steps")}
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        left = 0
        for path in [*self.objects.glob("??/*"), *self.objects.glob("tmp-*")]:
            if path.name not in used and (_HASH.fullmatch(path.name)
                                          or path.name.startswith("tmp-")):
                try:
                    path.unlink(missing_ok=True)
                except OSError:  # Windows won't delete a file that is being read
                    left += 1
        return left

    def _object(self, digest) -> Path:
        if not _HASH.fullmatch(digest):
            raise StoreError("bad object name")
        return self.objects / digest[:2] / digest

    def put(self, data: bytes) -> str:
        digest = hashlib.sha256(data).hexdigest()
        if not self._object(digest).exists():
            self._write(iter([data]))
        return digest

    def put_stream(self, stream, size) -> str:
        """Store `size` bytes from a file object without holding them in memory."""
        if size <= CHUNK:
            return self.put(self._take(stream, size))

        def chunks(left=size):
            while left:
                data = self._take(stream, min(CHUNK, left))
                left -= len(data)
                yield data

        return self._write(chunks())

    @staticmethod
    def _take(stream, size):
        data = stream.read(size)
        if len(data) != size:
            raise EOFError("the stream ended early")
        return data

    def _write(self, chunks) -> str:
        sha = hashlib.sha256()
        fd, temporary = tempfile.mkstemp(prefix="tmp-", dir=self.objects)
        try:
            with os.fdopen(fd, "wb") as f:
                for chunk in chunks:
                    sha.update(chunk)
                    f.write(chunk)
                f.flush()
                os.fsync(f.fileno())
            digest = sha.hexdigest()
            path = self._object(digest)
            path.parent.mkdir(mode=0o700, exist_ok=True)
            try:
                os.replace(temporary, path)
            except PermissionError:
                # Windows won't replace a file that someone has open. That
                # file has the same name, so it has the same contents.
                if not path.exists():
                    raise
                os.unlink(temporary)
            return digest
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise

    def chunks(self, digest):
        """Yield an object's contents, and raise at the end if they are damaged."""
        sha = hashlib.sha256()
        try:
            with open(self._object(digest), "rb") as f:
                while data := f.read(CHUNK):
                    sha.update(data)
                    yield data
        except FileNotFoundError:
            raise StoreError(f"saved object {digest[:12]} is missing") from None
        if sha.hexdigest() != digest:
            raise StoreError(f"saved object {digest[:12]} is damaged")

    def get(self, digest) -> bytes:
        return b"".join(self.chunks(digest))

    # -- manifests ---------------------------------------------------------

    @staticmethod
    def save_manifest(db, run_id, entries, complete, skipped_json) -> int:
        snapshot_id = db.execute(
            "INSERT INTO snapshots (run_id, complete, skipped, file_count) VALUES (?, ?, ?, ?)",
            (run_id, complete, skipped_json,
             sum(e.type != "dir" for e in entries.values()))).lastrowid
        db.executemany(
            "INSERT INTO snapshot_files VALUES (?, ?, ?, ?, ?, ?, ?)",
            ((snapshot_id, _bytes(e.path), e.type, e.mode, e.size, e.hash, _bytes(e.target))
             for e in entries.values()))
        return snapshot_id

    @staticmethod
    def manifest(db, snapshot_id) -> dict[str, Entry]:
        rows = db.execute(
            "SELECT path, type, mode, size, object_hash, link_target FROM snapshot_files"
            " WHERE snapshot_id = ? ORDER BY path", (snapshot_id,))
        return {_text(r[0]): Entry(_text(r[0]), r[1], r[2], r[3], r[4], _text(r[5]))
                for r in rows}
