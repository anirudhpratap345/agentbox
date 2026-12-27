"""These run against real containers, so Docker must be available."""
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

import pytest

from agentbox import Conflict, Invalid, Manager, NotFound, Policy
from agentbox.server import Server


@pytest.fixture(scope="module")
def manager():
    return Manager()


@pytest.fixture
def box(manager):
    box = manager.create(ttl=300, memory_mb=128, pids=32)
    yield box
    manager._remove(box.id)


def py(manager, box, code, **kw):
    return manager.exec(box.id, ["python", "-c", code], **kw)


# -- running code ----------------------------------------------------------

def test_exec_streams_exit_code_stdin_env(manager, box):
    r = manager.exec(box.id, 'cat; echo "$X" >&2; exit 7', stdin=b"in", env={"X": "a b"})
    assert (r.exit_code, r.stdout, r.stderr) == (7, b"in", b"a b\n")


def test_files_persist_between_commands_and_are_binary_safe(manager, box):
    data = bytes(range(256)) * 100
    manager.write_file(box.id, "deep/dir/it's $(x).bin", data)
    assert manager.read_file(box.id, "deep/dir/it's $(x).bin") == data
    assert manager.exec(box.id, "ls deep/dir").stdout == b"it's $(x).bin\n"
    with pytest.raises(Invalid, match="No such file"):
        manager.read_file(box.id, "missing")


def test_output_is_capped(box):
    r = py(Manager(Policy(max_output_bytes=1000)), box, "print('x' * 10**6)")
    assert len(r.stdout) == 1000 and r.truncated and r.exit_code == 0


# -- isolation -------------------------------------------------------------

def test_unprivileged(manager, box):
    status = manager.exec(box.id, "cat /proc/self/status").stdout.decode()
    fields = dict(line.split(":\t", 1) for line in status.splitlines() if ":\t" in line)
    assert fields["Uid"].split()[0] == "1000"
    assert int(fields["CapEff"], 16) == int(fields["CapBnd"], 16) == 0
    assert fields["NoNewPrivs"] == "1"
    assert fields["Seccomp"] == "2"


def test_root_filesystem_is_read_only(manager, box):
    assert manager.exec(box.id, "touch /etc/x /usr/x /var/tmp/x").exit_code != 0
    root = [line.split() for line in manager.exec(box.id, "cat /proc/mounts")
            .stdout.decode().splitlines() if line.split()[1] == "/"]
    assert "ro" in root[0][3].split(",")


def test_no_network(manager, box):
    r = py(manager, box, "import os; print(os.listdir('/sys/class/net'))")
    assert b"eth" not in r.stdout
    r = py(manager, box, "import socket; socket.create_connection(('1.1.1.1', 443), 3)")
    assert b"Network is unreachable" in r.stderr


def test_docker_socket_and_host_environment_are_absent(manager, box, monkeypatch):
    monkeypatch.setenv("HOST_SECRET", "hunter2")
    r = manager.exec(box.id, "env; ls /var/run/docker.sock /run/docker.sock")
    assert b"hunter2" not in r.stdout and b"docker.sock" not in r.stdout


def test_sandboxes_cannot_see_each_other(manager, box):
    other = manager.create(ttl=60)
    try:
        manager.write_file(other.id, "secret", b"s")
        assert manager.exec(box.id, "ls /workspace").stdout == b""
    finally:
        manager._remove(other.id)


# -- limits ----------------------------------------------------------------

def test_memory_limit(manager, box):
    assert py(manager, box, "x = bytearray(400 * 2**20)").exit_code == 137
    assert manager.exec(box.id, "echo ok").stdout == b"ok\n"


def test_disk_limit(manager, box):
    r = manager.exec(box.id, "head -c 100M /dev/zero > big")
    assert b"No space left" in r.stderr


def test_timeout_kills_the_command_but_keeps_files(manager, box):
    manager.write_file(box.id, "keep", b"1")
    r = manager.exec(box.id, "setsid sleep 987 & sleep 987", timeout=1)
    assert r.timed_out and r.exit_code is None and not r.reset
    assert r.duration < 15
    top = subprocess.run(["docker", "top", f"agentbox-{box.id}"], capture_output=True, text=True)
    assert "987" not in top.stdout
    assert manager.read_file(box.id, "keep") == b"1"


def test_fork_bomb_is_contained(manager, box):
    bomb = ("import os, signal\n"
            "while True:\n"
            "    try: os.fork()\n"
            "    except OSError: pass\n")
    r = py(manager, box, bomb, timeout=3)
    assert r.timed_out
    assert manager.exec(box.id, "echo alive").stdout == b"alive\n"


def test_agent_code_cannot_kill_the_sandbox(manager, box):
    manager.exec(box.id, "kill -9 1; kill -9 -1")
    assert manager.get(box.id).state == "running"


# -- lifecycle -------------------------------------------------------------

def test_pause_and_resume_keep_processes(manager, box):
    manager.exec(box.id, "echo hi > f; nohup sleep 654 >/dev/null 2>&1 &")
    assert manager.pause(box.id).state == "paused"
    with pytest.raises(Conflict):
        manager.exec(box.id, "true")
    assert manager.resume(box.id).state == "running"
    assert manager.exec(box.id, "cat f; cat /proc/[0-9]*/cmdline | tr '\\0' ' '"
                        ).stdout.count(b"sleep 654") >= 1


def test_expires_without_any_agentbox_process(manager):
    box = manager.create(ttl=2)
    deadline = time.time() + 20
    while time.time() < deadline:
        if subprocess.run(["docker", "inspect", f"agentbox-{box.id}"],
                          capture_output=True).returncode:
            return
        time.sleep(0.5)
    pytest.fail("container outlived its TTL")


def test_time_spent_before_the_container_starts_is_not_counted(monkeypatch):
    slow = Manager()
    listing = slow.list
    monkeypatch.setattr(slow, "list", lambda: time.sleep(3) or listing())
    box = slow.create(ttl=3)  # raised NotFound when the clock started too early
    slow._remove(box.id)


def test_expired_paused_sandbox_is_removed(manager):
    box = manager.create(ttl=3)
    manager.pause(box.id)
    time.sleep(4)
    assert box.id not in [s.id for s in manager.list()]
    with pytest.raises(NotFound):
        manager.get(box.id)


def test_delete(manager):
    box = manager.create(ttl=60)
    manager.delete(box.id)
    with pytest.raises(NotFound):
        manager.delete(box.id)


def test_only_manages_its_own_containers(manager):
    name = "agentbox-0123456789ab"
    subprocess.run(["docker", "run", "-d", "--rm", "--name", name, "python:3.12-slim",
                    "sleep", "60"], check=True, capture_output=True)
    try:
        with pytest.raises(NotFound):
            manager.delete("0123456789ab")
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


@pytest.mark.parametrize("kw", [
    {"image": "--privileged"}, {"memory_mb": 10**6}, {"cpus": float("nan")},
    {"ttl": 0}, {"pids": True}, {"network": "yes"}, {"memory_mb": "512"},
])
def test_bad_create_arguments(manager, kw):
    with pytest.raises(Invalid):
        manager.create(**kw)


def test_policy():
    strict = Manager(Policy(images=("python:3.12-slim",), allow_network=False, max_sandboxes=0))
    for kw in ({"image": "alpine"}, {"network": True}):
        with pytest.raises(Invalid):
            strict.create(**kw)
    with pytest.raises(Conflict):
        strict.create()


# -- HTTP API and CLI ------------------------------------------------------

@pytest.fixture(scope="module")
def call():
    server = Server(("127.0.0.1", 0), Manager(Policy(allow_network=False)), "tok")
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def call(method, path, body=None, token="tok"):
        data = body if isinstance(body, bytes) or body is None else json.dumps(body).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{server.server_port}{path}",
                                     data=data, method=method,
                                     headers={"Authorization": f"Bearer {token}"})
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


def test_http_round_trip(call):
    status, box = call("POST", "/sandboxes", {"ttl": 120})
    assert status == 201
    url = f"/sandboxes/{box['id']}"
    try:
        assert call("PUT", f"{url}/files?path=a.py", b"print(6*7)")[0] == 204
        assert call("GET", f"{url}/files?path=a.py") == (200, b"print(6*7)")
        status, r = call("POST", f"{url}/exec", {"command": ["python", "a.py"]})
        assert (status, r["stdout"], r["exit_code"]) == (200, "42\n", 0)
        assert call("POST", f"{url}/pause")[1]["state"] == "paused"
        assert call("POST", f"{url}/exec", {"command": "true"})[0] == 409
        assert call("POST", f"{url}/resume")[1]["state"] == "running"
        assert box["id"] in [s["id"] for s in call("GET", "/sandboxes")[1]]
    finally:
        assert call("DELETE", url)[0] == 204
    assert call("GET", url)[0] == 404


def test_http_rejects_bad_requests(call):
    assert call("GET", "/healthz", token="no")[0] == 200
    assert call("GET", "/sandboxes", token="no")[0] == 401
    assert call("POST", "/sandboxes", {"privileged": True})[0] == 400
    assert call("POST", "/sandboxes", {"network": True})[0] == 400
    assert call("POST", "/sandboxes", b"{")[0] == 400
    assert call("GET", "/sandboxes/..%2f..")[0] == 404
    assert call("PUT", "/sandboxes", b"")[0] == 405


def test_cli_run_cleans_up(manager):
    before = {s.id for s in manager.list()}
    r = subprocess.run([sys.executable, "-m", "agentbox", "run", "--", "python", "-"],
                       input=b"print('hi'); raise SystemExit(3)", capture_output=True,
                       cwd=os.path.dirname(os.path.dirname(__file__)))
    assert (r.returncode, r.stdout) == (3, b"hi\n"), r.stderr
    assert {s.id for s in manager.list()} == before
