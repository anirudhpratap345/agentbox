"""The network gate. Local containers stand in for websites, so no test needs the internet."""
import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time

import pytest

from agentbox import Conflict, Invalid, Manager, NotFound, Recorder, Store
from agentbox import gateway
from agentbox.gateway import Gate, Refused, clean_host, public
from agentbox.store import SCHEMA

SITE = """
import http.server, threading
class H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def do_GET(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        body = f"{self.command} {self.headers['Host']} {self.path} {body.decode()}".encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    do_POST = do_GET
for port in 80, 443:
    threading.Thread(target=http.server.ThreadingHTTPServer(("", port), H).serve_forever).start()
"""


@pytest.fixture(scope="module")
def site():
    name = f"agentbox-test-site-{os.getpid()}"
    subprocess.run(["docker", "run", "-d", "--rm", "--name", name, "python:3.12-slim",
                    "python", "-c", SITE], check=True, capture_output=True)
    yield subprocess.run(
        ["docker", "inspect", "-f", "{{.NetworkSettings.Networks.bridge.IPAddress}}", name],
        check=True, capture_output=True, text=True).stdout.strip()
    subprocess.run(["docker", "rm", "-f", name], capture_output=True)


@pytest.fixture
def rec(tmp_path, site):
    rec = Recorder(Manager(), Store(tmp_path / "data"), gate_test={
        "test_names": {"site.example": site, "other.example": site, "private.example": "10.0.0.1"},
        "test_addresses": [site]})
    yield rec
    with rec.store.db() as db:
        for row in db.execute("SELECT sandbox_id FROM generations"):
            rec.manager._remove(row[0])


@pytest.fixture
def run(rec):
    return rec.start(network="ask", ttl=300, memory_mb=128)["id"]


def sandbox(rec, run):
    with rec.store.db() as db:
        return rec._generation(db, run)["sandbox_id"]


def fetch(url, **kw):
    options = "".join(f", {k}={v!r}" for k, v in kw.items())
    return ["python", "-c", "import urllib.request as u, urllib.error as e\n"
            f"try: print(u.urlopen({url!r}{options}).read().decode())\n"
            "except e.HTTPError as x: print(x.code, x.read().decode())"]


def answer(rec, decision, after=0):
    """Answer the next request from another thread, as the owner would."""
    def work():
        while not (waiting := rec.approvals()):
            time.sleep(0.05)
        time.sleep(after)
        rec.answer(waiting[0]["id"], decision)

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    return thread


def websites(rec, run, step):
    return [(w["host"], w["port"], w["decision"]) for w in rec.step(run, step)["websites"]]


# -- the sandbox has no other way out --------------------------------------

DIRECT = r"""
import os, socket
for name in list(os.environ):
    if "proxy" in name.lower(): del os.environ[name]
def attempt(name, action):
    try: print(name, "GOT OUT", action())
    except OSError: print(name, "blocked")
def udp():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.settimeout(2)
    s.sendto(b"\x12\x34\x01\0\0\x01\0\0\0\0\0\0\x07example\x03com\0\0\x01\0\x01", ("8.8.8.8", 53))
    return s.recv(99)
attempt("address", lambda: socket.create_connection(("1.1.1.1", 443), 2))
attempt("site", lambda: socket.create_connection((SITE, 80), 2))
attempt("dns", lambda: socket.gethostbyname("example.com"))
attempt("direct dns", udp)
attempt("host", lambda: socket.gethostbyname("host.docker.internal"))
attempt("ipv6", lambda: socket.create_connection(("2606:4700::1111", 443), 2))
import urllib.request
attempt("no proxy", lambda: urllib.request.urlopen("http://site.example/", timeout=2))
"""


def test_nothing_gets_out_without_the_gate(rec, run, site):
    done = rec.exec(run, ["python", "-c", DIRECT.replace("SITE", repr(site))]).result
    lines = done.stdout.decode().splitlines()
    assert len(lines) == 7 and all(line.endswith("blocked") for line in lines), lines
    assert websites(rec, run, 1) == []


def test_raw_addresses_and_other_ports_are_refused_without_asking(rec, run, site):
    code = f"""
import socket, os
gate = os.environ["HTTP_PROXY"][7:].split(":")
for request in ("CONNECT {site}:443", "CONNECT 127.1:443", "CONNECT [::1]:443",
                "CONNECT site.example:22", "GET http://{site}/", "GET http://site.example:8080/",
                "GET /", "GET ftp://site.example/", "GET http://site.example@{site}/"):
    s = socket.create_connection((gate[0], int(gate[1])))
    s.sendall(request.encode() + b" HTTP/1.1\\r\\n\\r\\n")
    print(s.recv(999).split()[1].decode())
"""
    done = rec.exec(run, ["python", "-c", code]).result
    assert done.stdout.split() == [b"403"] * 6 + [b"400"] * 3, done.stderr
    assert websites(rec, run, 1) == []


def test_two_runs_cannot_reach_each_other(rec, run):
    other = rec.start(network="ask", ttl=300, memory_mb=128)["id"]
    box = sandbox(rec, other)
    # Straight through Docker, so that it is still there during the next step.
    subprocess.run(["docker", "exec", "-d", "--user", "1000:1000", f"agentbox-{box}", "python",
                    "-m", "http.server", "8000"], check=True)
    address = subprocess.run(
        ["docker", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
         f"agentbox-{box}"], capture_output=True, text=True, check=True).stdout.strip()
    assert address
    code = ("import socket, sys\n"
            f"for a in ({address!r}, 'agentbox-{box}', 'agentbox-{box}-gate'):\n"
            "    try: socket.create_connection((a, 8000), 2); print('reached', a)\n"
            "    except OSError: print('blocked')")
    assert rec.exec(run, ["python", "-c", code]).result.stdout.split() == [b"blocked"] * 3


# -- answers ---------------------------------------------------------------

def test_allow_once_ends_with_the_command(rec, run):
    thread = answer(rec, "once")
    both = fetch("http://site.example/a?b=1")
    both[2] += "\n" + both[2]
    out = rec.exec(run, both).result.stdout.decode()
    assert out.count("GET site.example /a?b=1") == 2  # asked once for both
    thread.join()
    assert websites(rec, run, 1) == [("site.example", 80, "once")]
    assert rec.step(run, 1)["note"] is None
    answer(rec, "block")
    out = rec.exec(run, fetch("http://site.example/")).result.stdout.decode()
    assert out.startswith("403 agentbox: the owner did not allow site.example")
    assert websites(rec, run, 2) == [("site.example", 80, "block")]


def test_allow_for_the_run_covers_only_that_host_and_port(rec, run):
    answer(rec, "run")
    rec.exec(run, fetch("http://site.example/"))
    out = rec.exec(run, fetch("http://site.example/", data=b"hello")).result.stdout
    assert b"POST site.example / hello" in out
    assert websites(rec, run, 2) == [("site.example", 80, "run")]
    answer(rec, "block")
    assert b"403" in rec.exec(run, fetch("http://other.example/")).result.stdout
    # The fake website speaks plain HTTP on 443 too, inside the CONNECT tunnel.
    tunnel = ("import http.client, os\n"
              "c = http.client.HTTPConnection(os.environ['HTTPS_PROXY'][7:])\n"
              "c.set_tunnel('site.example', 443); c.request('GET', '/x')\n"
              "print(c.getresponse().read())")
    answer(rec, "once")
    assert b"/x" in rec.exec(run, ["python", "-c", tunnel]).result.stdout
    assert websites(rec, run, 4) == [("site.example", 443, "once")]


def test_no_answer_blocks(rec, run):
    rec.question_seconds = 2
    out = rec.exec(run, fetch("http://site.example/")).result.stdout
    assert out.startswith(b"403") and websites(rec, run, 1) == [("site.example", 80, "timeout")]


def test_waiting_does_not_use_up_the_timeout(rec, run):
    answer(rec, "once", after=5)
    done = rec.exec(run, fetch("http://site.example/"), timeout=3)
    assert done.status == "ok" and b"GET site.example" in done.result.stdout
    # The clock starts again afterwards.
    began = time.monotonic()
    answer(rec, "once", after=2)
    slow = fetch("http://site.example/")
    slow[2] += "\nimport time; time.sleep(60)"
    assert rec.exec(run, slow, timeout=3).status == "timed_out"
    assert time.monotonic() - began < 20


def test_an_answer_is_kept_for_a_program_that_gave_up(rec, run):
    code = ("import time, urllib.request as u\n"
            "for wait in (1, 1, 20):\n"
            "    try: print(u.urlopen('http://site.example/', timeout=wait).read())\n"
            "    except OSError as e: print('gave up')\n")
    answer(rec, "once", after=4)
    out = rec.exec(run, ["python", "-c", code]).result.stdout.splitlines()
    assert out[:2] == [b"gave up"] * 2 and b"GET site.example" in out[2]
    assert websites(rec, run, 1) == [("site.example", 80, "once")]


def test_a_command_that_ends_closes_its_question(rec, run):
    seen = []
    rec.on_question = lambda host, port: seen.extend(rec.approvals())
    code = "import urllib.request as u\ntry: u.urlopen('http://site.example/', timeout=1)\nexcept OSError: pass"
    rec.exec(run, ["python", "-c", code])
    assert websites(rec, run, 1) == [("site.example", 80, "ended")]
    assert rec.approvals() == [] and seen[0]["seconds_left"] == 120
    for bad, error in ((seen[0]["id"], Conflict), ("nope", NotFound)):
        with pytest.raises(error):
            rec.answer(bad, "run")
    with pytest.raises(Invalid):
        rec.answer(seen[0]["id"], "yes")


def test_a_name_for_a_private_address_is_refused_even_when_allowed(rec, run):
    answer(rec, "run")
    out = rec.exec(run, fetch("http://private.example/")).result.stdout
    assert out.startswith(b"403 agentbox: private.example is on a private network")


def test_a_second_request_on_the_connection_is_dropped(rec, run):
    code = """
import os, socket
gate = os.environ["HTTP_PROXY"][7:].split(":")
s = socket.create_connection((gate[0], int(gate[1])))
s.sendall(b"POST http://site.example/first HTTP/1.1\\r\\nHost: other.example\\r\\nContent-Length: 2\\r\\n\\r\\nok"
          b"GET http://other.example/second HTTP/1.1\\r\\nHost: other.example\\r\\n\\r\\n")
data = b""
while chunk := s.recv(9999): data += chunk
print(data.decode())
"""
    answer(rec, "once")
    out = rec.exec(run, ["python", "-c", code]).result.stdout.decode()
    # The approved name also replaces the Host that the program sent.
    assert "POST site.example /first ok" in out and "second" not in out
    assert websites(rec, run, 1) == [("site.example", 80, "once")]


# -- when something stops --------------------------------------------------

def test_stopping_agentbox_blocks_all_traffic(rec, run):
    answer(rec, "run")
    rec.exec(run, fetch("http://site.example/"))
    loop = ("import time, urllib.request as u\n"
            "while True:\n"
            "    try: u.urlopen('http://site.example/', timeout=2).read(); r = 'ok'\n"
            "    except OSError: r = 'blocked'\n"
            "    print(r, file=open('log', 'a'), flush=True); time.sleep(.2)")
    host = ("import json, sys; from agentbox import *\n"
            "r = Recorder(Manager(), Store(sys.argv[1]), gate_test=json.loads(sys.argv[2]))\n"
            "r.exec(sys.argv[3], ['python', '-c', sys.argv[4]], timeout=100)")
    proc = subprocess.Popen([sys.executable, "-c", host, str(rec.store.root),
                             json.dumps(rec.gate_test), run, loop])
    box = f"agentbox-{sandbox(rec, run)}"

    def log():
        return subprocess.run(["docker", "exec", box, "cat", "log"], capture_output=True,
                              text=True).stdout.split()

    deadline = time.time() + 60
    while "ok" not in log():
        assert time.time() < deadline
        time.sleep(0.2)
    proc.kill()
    proc.wait()
    while subprocess.run(["docker", "inspect", f"{box}-gate"], capture_output=True).returncode == 0:
        assert time.time() < deadline, "the gate outlived agentbox"
        time.sleep(0.2)
    before = len(log()) + 1  # one request may have been under way
    while len(later := log()[before:]) < 3:  # the agent's program is still trying
        assert time.time() < deadline
        time.sleep(0.5)
    assert set(later) == {"blocked"}


def test_a_gate_that_stops_is_reported(rec, run):
    def stop():
        while not rec.approvals():
            time.sleep(0.05)
        subprocess.run(["docker", "kill", f"agentbox-{sandbox(rec, run)}-gate"],
                       capture_output=True)

    threading.Thread(target=stop, daemon=True).start()
    done = rec.exec(run, "python -c \"import urllib.request as u; u.urlopen('http://site.example/')\"")
    assert done.status == "failed"
    step = rec.step(run, 1)
    assert "network gate failed" in step["note"] and step["websites"][0]["decision"] == "ended"


def test_a_gate_that_cannot_start_stops_the_step(rec, run, monkeypatch):
    monkeypatch.setattr("agentbox.manager.GATE_IMAGE", "agentbox-no-such-image:none")
    with pytest.raises(Exception, match="gate did not start"):
        rec.exec(run, "true")
    assert len(rec.steps(run)["steps"]) == 1


def test_an_old_docker_is_refused(rec, monkeypatch):
    docker = rec.manager._docker

    def old(*args, **kw):
        if args[0] == "version":
            return subprocess.CompletedProcess(args, 0, "27.5.1\n", "")
        return docker(*args, **kw)

    monkeypatch.setattr(rec.manager, "_docker", old)
    with pytest.raises(Invalid, match="Docker 28 or newer, and this is 27.5.1"):
        rec.start(network="ask")
    assert rec.runs() == []


def networks():
    return subprocess.run(["docker", "network", "ls", "--format", "{{.Name}}"],
                          capture_output=True, text=True).stdout.split()


def test_networks_are_removed(rec, run):
    first = sandbox(rec, run)
    rec.undo(run, 0)
    second = sandbox(rec, run)
    assert f"agentbox-{first}-net" not in networks() and f"agentbox-{second}-net" in networks()
    rec.forget(run)
    assert f"agentbox-{second}-net" not in networks()
    # Left behind by a container that reached its TTL. A new one may be about to be used.
    for name, age in (("0" * 12, 1000), ("1" * 12, 0)):
        subprocess.run(["docker", "network", "create", "--internal",
                        "--label", f"agentbox.network={name}",
                        "--label", f"agentbox.created={int(time.time()) - age}",
                        f"agentbox-{name}-net"], check=True, capture_output=True)
    try:
        rec.manager.list()
        assert "agentbox-000000000000-net" not in networks()
        assert "agentbox-111111111111-net" in networks()
    finally:
        subprocess.run(["docker", "network", "rm", "agentbox-111111111111-net"],
                       capture_output=True)


# -- who may answer --------------------------------------------------------

def test_only_the_owner_can_answer(rec):
    from agentbox.server import Server
    from test_page import get
    import http.client

    server = Server(("127.0.0.1", 0), rec.manager, "owner", rec)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def post(path, body, token):
        c = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=60)
        c.request("POST", path, json.dumps(body), {"Authorization": f"Bearer {token}"})
        response = c.getresponse()
        return response.status, response.read()

    try:
        status, body = post("/runs", {"network": "ask", "ttl": 200, "memory_mb": 128}, "owner")
        started = json.loads(body)
        agent, url = started["agent_token"], f"/runs/{started['id']}"
        results = []
        thread = threading.Thread(target=lambda: results.append(
            post(f"{url}/exec", {"command": fetch("http://site.example/")}, agent)))
        thread.start()
        deadline = time.time() + 60
        while not (waiting := json.loads(get(server, "/approvals", token="owner")[1])):
            assert time.time() < deadline and not results, results
            time.sleep(0.05)
        (question,) = waiting
        assert (question["run_id"], question["step"], question["host"], question["port"]) == (
            started["id"], 1, "site.example", 80) and 100 < question["seconds_left"] <= 120
        path = f"/approvals/{question['id']}"
        assert get(server, "/approvals", token=agent)[0].status == 401
        assert post(path, {"decision": "once"}, agent)[0] == 401
        assert post(path, {"decision": "maybe"}, "owner")[0] == 400
        assert post(path, {}, "owner")[0] == 400
        assert rec.steps(started["id"])["steps"][1]["websites"][0]["decision"] is None
        assert post(path, {"decision": "once"}, "owner")[0] == 204
        assert post(path, {"decision": "block"}, "owner")[0] == 409
        assert post("/approvals/abc", {"decision": "once"}, "owner")[0] == 404
        thread.join()
        assert "GET site.example" in json.loads(results[0][1])["stdout"]
        # Without recording, there is nobody to ask, so this can't be used there.
        assert post("/sandboxes", {"network": "ask"}, "owner")[0] == 400
        assert post("/sandboxes", {"gated": True}, "owner")[0] == 400
        assert post("/runs", {"network": True}, "owner")[0] == 400
        assert post("/runs", {"gate_test": {}}, "owner")[0] == 400
    finally:
        server.shutdown()
        server.server_close()


def test_history_from_before_the_gate_still_opens(tmp_path):
    (tmp_path / "objects").mkdir()
    db = sqlite3.connect(tmp_path / "agentbox.db")
    db.executescript(SCHEMA + "PRAGMA user_version = 1;")
    db.execute("INSERT INTO runs VALUES ('abc', 'Old', 1, ?, 'active', '', NULL, NULL)",
               (json.dumps({"network": False}),))
    db.execute("INSERT INTO steps (run_id, number, kind, status, started_at, generation)"
               " VALUES ('abc', 0, 'start', 'ok', 1, 1)")
    db.commit()
    db.close()
    for _ in range(2):
        rec = Recorder(Manager(), Store(tmp_path))
        assert rec.steps("abc")["steps"][0]["websites"] == []


# -- the gate's checks, without Docker -------------------------------------

def test_names_are_put_in_one_form():
    assert clean_host("Example.COM.") == "example.com"
    assert clean_host("b\u00fccher.de") == "xn--bcher-kva.de"
    assert clean_host("\u0430pple.com") == "xn--pple-43d.com"  # a Cyrillic letter
    for bad in ("127.0.0.1", "127.1", "0x7f.1", "2130706433", "[::1]", "::1", "localhost", "gate",
                "", "a..b", "a b.com", "x@y.com", "a.com/", "a" * 64 + ".com", "a.com..",
                "\uff11\uff12\uff17.0.0.1", "-a.com", "ex%61mple.com", "a.com\n"):
        with pytest.raises(Refused):
            clean_host(bad)


def test_only_public_addresses_pass():
    for good in ("1.1.1.1", "2606:4700::1111", "::ffff:8.8.8.8", "64:ff9b::808:808"):
        assert public(good), good
    for bad in ("10.0.0.1", "172.17.0.2", "192.168.1.1", "127.0.0.1", "0.0.0.0", "169.254.169.254",
                "100.100.100.200", "168.63.129.16", "224.0.0.1", "240.0.0.1", "::1", "::",
                "fe80::1%eth0", "fd00:ec2::254", "ff02::1", "::ffff:10.0.0.1",
                "64:ff9b::a9fe:a9fe", "2002:7f00:1::", "fec0::1"):
        assert not public(bad), bad


def head(data):
    a, b = socket.socketpair()
    with a, b:
        a.sendall(data)
        a.shutdown(socket.SHUT_WR)
        method, target, headers, rest = gateway.read_head(b)
        return method, target, gateway.body_length(headers), rest


def test_unclear_requests_are_refused(monkeypatch):
    assert head(b"POST http://a.b/ HTTP/1.1\r\nContent-Length: 2\r\n\r\nhi") == (
        b"POST", "http://a.b/", 2, b"hi")
    start = b"POST http://a.b/ HTTP/1.1\r\n"
    for bad in (b"GET http://a.b/  HTTP/1.1\r\n\r\n", b"GET http://a.b/ HTTP/2\r\n\r\n",
                b"G\x00T http://a.b/ HTTP/1.1\r\n\r\n", start + b"A: b\nC: d\r\n\r\n",
                start + b" folded: x\r\n\r\n", start + b"Content-Length : 2\r\n\r\n",
                start + b"Transfer-Encoding: chunked\r\n\r\n",
                start + b"Content-Length: 1\r\nContent-Length: 2\r\n\r\n",
                start + b"Content-Length: +2\r\n\r\n", start + b"X: " + b"a" * 20_000 + b"\r\n\r\n"):
        with pytest.raises(Refused):
            head(bad)
    monkeypatch.setattr(gateway, "HEAD_TIMEOUT", 0.3)
    a, b = socket.socketpair()
    with a, b:
        a.sendall(start)
        with pytest.raises(Refused, match="too slow"):
            gateway.read_head(b)


def test_an_agent_cannot_flood_the_owner(monkeypatch):
    gate, asked = Gate({}), []
    monkeypatch.setattr(gate, "say", lambda m: (
        asked.append(m), gate.questions[m["ask"], m["port"]][0].set()))
    for i in range(gateway.MAX_QUESTIONS):
        with pytest.raises(Refused, match="did not allow"):
            gate.ask(f"a{i}.example", 443)
    with pytest.raises(Refused, match="too many"):
        gate.ask("another.example", 443)
    assert len(asked) == gateway.MAX_QUESTIONS
