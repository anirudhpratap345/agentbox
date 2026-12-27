"""Recorded runs, against real containers."""
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

import pytest

from agentbox import Conflict, Invalid, Manager, NotFound, Recorder, SandboxError, Store
from agentbox.server import Server


@pytest.fixture
def rec(tmp_path):
    rec = Recorder(Manager(), Store(tmp_path / "data"))
    yield rec
    with rec.store.db() as db:
        for row in db.execute("SELECT sandbox_id FROM generations"):
            rec.manager._remove(row[0])


@pytest.fixture
def run(rec):
    return rec.start(ttl=300, memory_mb=128, pids=64)["id"]


def sandbox(rec, run):
    with rec.store.db() as db:
        return db.execute("SELECT sandbox_id FROM generations WHERE run_id = ?"
                          " ORDER BY number DESC", (run,)).fetchone()[0]


def changed(rec, run, step):
    return {d["path"]: d["change"] for d in rec.step(run, step)["diffs"]}


def kinds(rec, run):
    return [(s["kind"], s["status"]) for s in rec.steps(run)["steps"]]


def cli(rec, *args, **kw):
    return subprocess.run([sys.executable, "-m", "agentbox", *args], capture_output=True,
                          env={**os.environ, "AGENTBOX_DATA": str(rec.store.root)}, **kw)


# -- what a step records ---------------------------------------------------

def test_changes_appear_under_the_right_step(rec, run):
    rec.exec(run, r"printf 'one\ntwo\n' > a; printf 'x\n' > old; printf '\0\1' > bin")
    rec.exec(run, r"printf 'one\n2\n' > a; mv old new; rm bin", title="Tidy up")
    rec.exec(run, "cat a")
    assert changed(rec, run, 1) == {"a": "added", "old": "added", "bin": "added"}
    assert changed(rec, run, 2) == {"a": "edited", "old": "deleted", "new": "added",
                                    "bin": "deleted"}
    assert changed(rec, run, 3) == {}
    one, two, three = rec.steps(run, after=0)["steps"]
    assert two["title"] == "Tidy up" and one["title"] is None
    assert two["changes"] == {"added": 1, "edited": 1, "deleted": 2,
                              "lines_added": 2, "lines_removed": 2}
    diffs = {d["path"]: d for d in rec.step(run, 2)["diffs"]}
    assert diffs["a"]["lines"] == [[" ", "one"], ["-", "two"], ["+", "2"]]
    assert diffs["bin"]["binary"] and diffs["bin"]["lines"] == []
    assert rec.step(run, 3)["stdout"] == "one\n2\n"
    assert rec.file_at(run, 1, "bin") == b"\0\1"
    with pytest.raises(NotFound):
        rec.file_at(run, 2, "bin")


def test_failed_command_still_records_its_changes(rec, run):
    done = rec.exec(run, "echo half > f; echo oops >&2; exit 3")
    step = rec.step(run, done.step)
    assert (step["status"], step["exit_code"], step["stderr"]) == ("failed", 3, "oops\n")
    assert changed(rec, run, 1) == {"f": "added"}


def test_timed_out_command_still_records_its_changes(rec, run):
    assert rec.exec(run, "echo half > f; sleep 99", timeout=1).status == "timed_out"
    assert changed(rec, run, 1) == {"f": "added"}
    assert kinds(rec, run)[1:] == [("exec", "timed_out")]


def test_writing_a_file_is_a_step_and_reading_is_not(rec, run):
    assert rec.write_file(run, "src/a.txt", b"hi\n") == 1
    assert rec.read_file(run, "src/a.txt") == b"hi\n"
    with pytest.raises(Invalid):
        rec.write_file(run, "/etc/nope", b"")
    assert kinds(rec, run) == [("start", "ok"), ("write", "ok"), ("write", "failed")]
    assert changed(rec, run, 1) == {"src/a.txt": "added"}


def test_malformed_requests_are_not_steps(rec, run):
    for bad in ({"command": []}, {"command": "true", "timeout": 0}, {"command": "\ud800"},
                {"command": "true", "title": "x" * 121}, {"command": "true", "title": 5}):
        with pytest.raises(Invalid):
            rec.exec(run, **bad)
    assert len(kinds(rec, run)) == 1


# -- odd files -------------------------------------------------------------

ODD = r"""
import os
os.makedirs("empty/inner"); os.chmod("empty", 0o700)
open("run.sh", "w").close(); os.chmod("run.sh", 0o4751)
open("two\nlines", "w").close(); open(b"bad\xff\xfe", "w").close()
open("-rf *", "w").close(); open("<img src=x>", "w").close(); open("caf\u00e9", "w").close()
open("d" * 200, "w").close(); os.makedirs("/".join(["e" * 100] * 4))
os.symlink("/etc/passwd", "passwd"); os.symlink("empty", "inside")
open("first", "w").write("shared"); os.link("first", "second")
os.mkfifo("pipe")
"""


def test_odd_files_survive_a_new_sandbox(rec, run):
    rec.write_file(run, "/tmp/odd.py", ODD.encode())
    done = rec.exec(run, ["python", "/tmp/odd.py"])
    assert done.status == "ok", done.result.stderr
    step = rec.step(run, 2)
    assert step["snapshot_complete"]
    assert step["skipped"] == [{"path": "pipe", "reason": "not a regular file, folder or link"}]
    files = {f["path"]: f["type"] for f in step["files"]}
    assert files["passwd"] == files["inside"] == "link"  # stored as text, not followed
    assert {"two\nlines", "bad\udcff\udcfe", "-rf *", "<img src=x>", "café"} <= set(files)
    passwd = next(d for d in step["diffs"] if d["path"] == "passwd")
    assert passwd["lines"] == [["+", "link to /etc/passwd"]]
    with pytest.raises(NotFound):
        rec.file_at(run, 2, "passwd")

    rec.manager._remove(sandbox(rec, run))  # the rebuild compares every entry
    out = rec.exec(run, "stat -c '%a %F' empty empty/inner run.sh; readlink passwd inside;"
                        "cat second").result.stdout.decode()
    assert out.splitlines() == ["700 directory", "755 directory", "4751 regular empty file",
                                "/etc/passwd", "empty", "shared"]
    assert rec.steps(run)["steps"][3]["kind"] == "resume"


def test_unsafe_archive_paths_are_refused():
    from agentbox.recorder import _member_path, _Stop
    assert _member_path("./a//b/") == "a/b" and _member_path("./") == "."
    for bad in ("/etc/passwd", "../x", "./a/../../x", "a\0b"):
        with pytest.raises(_Stop):
            _member_path(bad)


def test_unreadable_file_makes_the_snapshot_incomplete(rec, run):
    rec.exec(run, "echo 1 > keep; echo 2 > locked")
    rec.exec(run, "echo 3 > new; chmod 000 locked")
    step = rec.step(run, 2)
    assert step["snapshot_complete"] is False
    assert [(s["path"], "ermission denied" in s["reason"]) for s in step["skipped"]] == [
        ("locked", True)]
    # A file that couldn't be read wasn't deleted, and the next step is still
    # compared with step 1, the last complete one.
    assert changed(rec, run, 2) == {"new": "added"}
    rec.exec(run, "chmod 644 locked")
    assert changed(rec, run, 3) == {"new": "added"}


def test_huge_sparse_file_stops_at_the_limit(rec, run):
    rec.exec(run, "echo 1 > keep")
    began = time.monotonic()
    rec.exec(run, "truncate -s 1T big")
    assert time.monotonic() - began < 30
    step = rec.step(run, 2)
    assert step["snapshot_complete"] is False and step["skipped"][0]["path"] == "big"
    assert "larger than" in step["skipped"][0]["reason"]
    top = subprocess.run(["docker", "top", f"agentbox-{sandbox(rec, run)}"], capture_output=True)
    assert b"tar" not in top.stdout
    assert rec.exec(run, "rm big; cat keep").result.stdout == b"1\n"
    assert rec.step(run, 3)["snapshot_complete"]


def test_entry_and_time_limits(rec, run):
    small = Recorder(rec.manager, rec.store, max_snapshot_entries=10)
    small.exec(run, "touch $(seq 50)")
    assert "more than 10" in rec.step(run, 1)["skipped"][0]["reason"]
    rec.exec(run, "rm -f *")
    slow = Recorder(rec.manager, rec.store, snapshot_timeout=0.001)
    slow.exec(run, "true")
    assert "longer than" in rec.step(run, 3)["skipped"][0]["reason"]


def test_same_contents_are_stored_once(rec, run):
    rec.exec(run, "echo same > a; cp a b")
    rec.exec(run, "cp a c")

    def objects():
        return sorted(p.name for p in rec.store.objects.rglob("*") if p.is_file())

    before = objects()
    with rec.store.db() as db:
        hashes = {r[0] for r in db.execute("SELECT object_hash FROM snapshot_files"
                                           " WHERE object_hash IS NOT NULL")}
        snapshots = db.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
    assert len(hashes) == 1
    rec.exec(run, "true")
    assert objects() == before
    with rec.store.db() as db:
        assert db.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] == snapshots


# -- losing the sandbox ----------------------------------------------------

def test_background_process_cannot_change_later_steps(rec, run):
    rec.exec(run, "nohup setsid sh -c 'sleep 2; echo late > late' >/dev/null 2>&1 &")
    time.sleep(3)
    rec.exec(run, "ls")
    assert rec.step(run, 2)["stdout"] == "" and changed(rec, run, 2) == {}


def test_a_reset_is_not_recorded_as_deleted_files(rec, run, monkeypatch):
    rec.write_file(run, "keep", b"1\n")

    def restart(sandbox_id):  # what _kill_all does when a fork bomb blocks `kill`
        subprocess.run(["docker", "restart", "--time", "0", f"agentbox-{sandbox_id}"],
                       check=True, capture_output=True)
        monkeypatch.undo()
        return True

    monkeypatch.setattr(rec.manager, "_kill_all", restart)
    done = rec.exec(run, "echo 2 > lost; sleep 99", timeout=1)
    assert done.status == "timed_out" and done.result.reset
    steps = rec.steps(run)["steps"]
    assert [(s["kind"], s["status"]) for s in steps[2:]] == [("exec", "timed_out"), ("reset", "ok")]
    assert steps[2]["changes"] is None and not steps[2]["snapshot_complete"]
    assert steps[3]["target_step"] == 1 and steps[3]["changes"]["deleted"] == 0
    assert rec.read_file(run, "keep") == b"1\n"
    assert rec.exec(run, "ls").result.stdout == b"keep\n"
    assert changed(rec, run, 4) == {}


def test_expired_sandbox_resumes_with_its_files(rec):
    run = rec.start(ttl=8, memory_mb=128)["id"]
    rec.write_file(run, "keep", b"1\n")
    old = sandbox(rec, run)
    deadline = time.time() + 30
    while subprocess.run(["docker", "inspect", f"agentbox-{old}"], capture_output=True).returncode == 0:
        assert time.time() < deadline, "container outlived its TTL"
        time.sleep(0.5)
    assert rec.exec(run, "cat keep").result.stdout == b"1\n"
    steps = rec.steps(run)["steps"]
    assert [s["kind"] for s in steps] == ["start", "write", "resume", "exec"]
    assert steps[2]["target_step"] == 1 and "time limit" in steps[2]["note"]
    assert all(s["changes"]["deleted"] == 0 for s in steps)


def test_a_damaged_object_stops_the_rebuild(rec, run):
    rec.write_file(run, "keep", b"important\n")
    with rec.store.db() as db:
        digest = db.execute("SELECT object_hash FROM snapshot_files WHERE path = ?",
                            (b"keep",)).fetchone()[0]
    rec.store._object(digest).write_bytes(b"imp0rtant\n")
    rec.manager._remove(sandbox(rec, run))
    before = {s.id for s in rec.manager.list()}
    with pytest.raises(SandboxError, match="damaged"):
        rec.exec(run, "true")
    assert kinds(rec, run) == [("start", "ok"), ("write", "ok")]
    assert before >= {s.id for s in rec.manager.list() if s.memory_mb == 128}


# -- sharing a run ---------------------------------------------------------

def test_two_commands_at_once_conflict(rec, run):
    # The second is another process, as when the CLI and the server share a run.
    first = threading.Thread(target=rec.exec, args=(run, "sleep 6"))
    first.start()
    while rec.run(run)["running_step"] is None:
        time.sleep(0.05)
    second = cli(rec, "step", run, "--", "true")
    assert second.returncode == 125 and b"busy" in second.stderr
    first.join()
    assert kinds(rec, run) == [("start", "ok"), ("exec", "ok")]


def test_a_long_command_keeps_its_lease(rec, run):
    quick = Recorder(rec.manager, rec.store, lease_seconds=1)
    first = threading.Thread(target=quick.exec, args=(run, "sleep 4"))
    first.start()
    while rec.run(run)["running_step"] is None:
        time.sleep(0.05)
    time.sleep(2.5)
    with pytest.raises(Conflict):
        rec.exec(run, "true")
    first.join()
    assert kinds(rec, run)[1] == ("exec", "ok")


def test_waking_up_after_the_lease_ended_does_not_rewrite_history(rec, run):
    errors = []

    def sleeper():
        try:
            rec.exec(run, "sleep 3; echo late > f")
        except SandboxError as e:
            errors.append(e)

    thread = threading.Thread(target=sleeper)
    thread.start()
    while rec.run(run)["running_step"] is None:
        time.sleep(0.05)
    with rec.store.tx() as db:  # what other processes see after the computer slept
        db.execute("UPDATE runs SET lease_until = ?", (time.time() - 1,))
    assert kinds(rec, run)[1] == ("exec", "interrupted")
    thread.join()
    assert isinstance(errors[0], Conflict)
    assert kinds(rec, run)[1] == ("exec", "interrupted")
    assert rec.exec(run, "ls").result.stdout == b""


def test_killing_agentbox_leaves_the_run_usable(rec, run):
    rec.write_file(run, "keep", b"1\n")
    proc = subprocess.Popen(
        [sys.executable, "-m", "agentbox", "step", run, "--", "sh", "-c", "echo 2 > keep; sleep 99"],
        env={**os.environ, "AGENTBOX_DATA": str(rec.store.root)})
    while rec.run(run)["running_step"] is None:
        time.sleep(0.05)
    time.sleep(1)
    proc.kill()
    proc.wait()
    with pytest.raises(Conflict):
        rec.exec(run, "true")
    with rec.store.tx() as db:  # as if its 30 seconds had passed
        db.execute("UPDATE runs SET lease_until = ?", (time.time() - 1,))
    assert kinds(rec, run)[2] == ("exec", "interrupted")
    old = sandbox(rec, run)
    assert rec.exec(run, "cat keep").result.stdout == b"1\n"
    assert kinds(rec, run)[3:] == [("resume", "ok"), ("exec", "ok")]
    with pytest.raises(NotFound):
        rec.manager.get(old)


# -- starting from a folder ------------------------------------------------

def test_start_from_a_folder(rec, tmp_path):
    project = tmp_path / "My project"
    (project / "src").mkdir(parents=True)
    (project / "src" / "a.py").write_bytes(b"print(1)\r\n")
    (project / "empty").mkdir()
    (project / ".git").mkdir()
    (project / ".git" / "config").write_text("secret")
    (tmp_path / "outside").write_text("secret")
    links = True
    try:
        (project / "out").symlink_to(tmp_path / "outside")
        (project / "up").symlink_to(os.path.join("..", "outside"))
        (project / "in").symlink_to(os.path.join("src", "a.py"))
    except OSError:
        links = False  # Windows needs a privilege for this
    started = rec.start(from_dir=project, ttl=120, memory_mb=128)
    run = started["id"]
    assert started["name"] == "My project"
    assert {s["path"] for s in started["skipped"]} == {".git"} | ({"out", "up"} if links else set())
    assert {f["path"] for f in rec.step(run, 0)["files"]} == {"src", "src/a.py", "empty"} | (
        {"in"} if links else set())
    assert rec.read_file(run, "src/a.py") == b"print(1)\r\n"
    assert rec.exec(run, "echo x >> src/a.py").status == "ok"


# -- diffs of hostile files ------------------------------------------------

def test_a_file_built_to_be_slow_to_compare_is_given_up_on(rec):
    from agentbox.recorder import Entry
    lines = [f"{i % 110}\n" for i in range(30_000)]
    old = "".join(lines).encode()
    new = "".join(reversed(lines)).encode()
    a, b = (Entry("f", "file", 0o644, len(d), rec.store.put(d)) for d in (old, new))
    began = time.monotonic()
    totals, files = rec.diff({"f": a}, {"f": b})
    assert time.monotonic() - began < 20
    assert files[0]["too_large"] and totals["edited"] == 1


# -- CLI -------------------------------------------------------------------

def test_cli_tells_the_story(rec, tmp_path):
    started = cli(rec, "start", "--name", "Demo", "--ttl", "120", "--memory", "128")
    run = started.stdout.decode().strip()
    assert started.returncode == 0 and b"agent token" in started.stderr
    done = cli(rec, "step", run, "--timeout", "20", "--title", "Say hi", "--",
               "sh", "-c", r"printf 'hi\033[2J\n'; echo x > 'a--b'; exit 4", "--", "-x")
    assert (done.returncode, done.stdout) == (4, b"hi\x1b[2J\n"), done.stderr
    log = cli(rec, "log").stdout.decode()
    assert "Demo" in log and "Say hi" in log and "1 added" in log and "failed" in log
    show = cli(rec, "show", run, "1").stdout.decode()
    assert "added: a--b" in show and "+ x" in show and "exit code 4" in show
    assert "\x1b" not in show and r"\x1b[2J" in show  # can't drive the owner's terminal
    assert run in cli(rec, "runs").stdout.decode()
    assert cli(rec, "log", "nope").returncode == 125


# -- HTTP ------------------------------------------------------------------

@pytest.fixture
def call(rec):
    server = Server(("127.0.0.1", 0), rec.manager, "owner", rec)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def call(method, path, body=None, token="owner"):
        data = body if isinstance(body, bytes) or body is None else json.dumps(body).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{server.server_port}{path}", data=data,
                                     method=method, headers={"Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                status, raw = resp.status, resp.read()
        except urllib.error.HTTPError as e:
            status, raw = e.code, e.read()
        try:
            return status, json.loads(raw)
        except ValueError:
            return status, raw

    yield call
    server.shutdown()
    server.server_close()


def test_http_runs_and_agent_token(rec, call):
    status, mine = call("POST", "/runs", {"name": "Mine", "ttl": 120, "memory_mb": 128})
    assert status == 201
    agent, url = mine["agent_token"], f"/runs/{mine['id']}"
    other = call("POST", "/runs", {"ttl": 120, "memory_mb": 128})[1]

    # What an agent can do.
    assert call("PUT", f"{url}/files?path=a%20b.txt", b"hi\n", agent) == (200, {"step": 1})
    assert call("GET", f"{url}/files?path=a%20b.txt", token=agent) == (200, b"hi\n")
    assert call("PUT", f"{url}/files?path=a%ff.txt", b"hi\n", agent)[0] == 400
    status, done = call("POST", f"{url}/exec", {"command": ["cat", "nope"], "title": "Look"}, agent)
    assert (status, done["step"], done["status"], done["exit_code"]) == (200, 2, "failed", 1)

    # What it can't.
    for method, path in (
            ("GET", "/runs"), ("POST", "/runs"), ("GET", url), ("GET", f"{url}/steps"),
            ("GET", f"{url}/steps/1"), ("GET", f"{url}/steps/1/files?path=a"),
            ("GET", "/sandboxes"), ("POST", f"/sandboxes/{sandbox(rec, mine['id'])}/exec"),
            ("POST", f"/runs/{other['id']}/exec"), ("GET", f"/runs/{other['id']}/files?path=a"),
            ("POST", "/runs/nope/exec")):
        body = {"command": "true"} if method == "POST" else None
        assert call(method, path, body, agent)[0] == 401, path
    assert call("POST", f"{url}/exec", {"command": "true"}, "")[0] == 401
    with rec.store.db() as db:
        assert agent not in json.dumps([list(r) for r in db.execute("SELECT * FROM runs")])

    # What the owner sees.
    assert {r["id"] for r in call("GET", "/runs")[1]} == {mine["id"], other["id"]}
    data = call("GET", f"{url}/steps?after=1")[1]
    assert data["run"] == {"id": mine["id"], "name": "Mine", "running_step": None}
    (step,) = data["steps"]
    assert step["title"] == "Look" and step["command"] == ["cat", "nope"]
    assert step["websites"] == [] and step["file_count"] == 1 and step["snapshot_complete"]
    assert "No such file" in call("GET", f"{url}/steps/2")[1]["stderr"]
    assert call("GET", f"{url}/steps/1/files?path=a%20b.txt") == (200, b"hi\n")
    # A name that isn't UTF-8 can still be made by a command, and read back later.
    call("POST", f"{url}/exec", {"command": "printf x > \"$(printf 'z\\377')\""}, agent)
    assert call("GET", f"{url}/steps/3")[1]["diffs"][0]["path"] == "z\udcff"
    assert call("GET", f"{url}/steps/3/files?path=z%ff") == (200, b"x")

    assert call("GET", f"{url}/steps/9")[0] == 404
    assert call("GET", f"{url}/steps?after=x")[0] == 400
    assert call("GET", f"{url}/exec/1")[0] == 404
    assert call("POST", f"{url}/exec", {"command": "true", "stdin": "x"})[0] == 400
    assert call("DELETE", url)[0] == 405


def test_owner_token_names(monkeypatch):
    import agentbox.cli as module
    seen = []

    class Stop(Exception):
        pass

    def server(address, manager, token, recorder):
        seen.append(token)
        raise Stop

    monkeypatch.setattr(module, "Server", server)
    monkeypatch.setattr(module, "Recorder", lambda manager: None)
    monkeypatch.setenv("AGENTBOX_TOKEN", "old")
    for expected in ("old", "new"):
        if expected == "new":
            monkeypatch.setenv("AGENTBOX_OWNER_TOKEN", "new")
        with pytest.raises(Stop):
            module._serve(module._parse(["serve"]))
    assert seen == ["old", "new"]
