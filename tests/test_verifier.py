"""The verifier agent. A scripted server stands in for the model, so nothing here costs money."""
import http.client
import http.server
import json
import threading
import time

import pytest

from agentbox import Conflict, Invalid, Model, NotFound, SandboxError, Verifier
from agentbox import verifier as module
from agentbox.server import Server
from test_recorder import cli, kinds, rec, run, sandbox  # noqa: F401 (fixtures)

KEY = "sk-very-secret"


class FakeModel(http.server.ThreadingHTTPServer):
    """Answers with each item of `script` in turn, and keeps what it was sent."""

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.script, self.got, self.headers = [], [], []
        self.url = f"http://127.0.0.1:{self.server_port}/v1"


class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        fake = self.server
        fake.got.append(body)
        fake.headers.append(dict(self.headers))
        item = fake.script.pop(0) if len(fake.script) > 1 else fake.script[0]
        if callable(item):
            item = item()
        status, reply, headers = item if isinstance(item, tuple) else (200, item, {})
        data = json.dumps(reply).encode()
        self.send_response(status)
        for name, value in {**headers, "Content-Length": str(len(data))}.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


def says(name, arguments, **extra):
    arguments = arguments if isinstance(arguments, str) else json.dumps(arguments)
    return {"choices": [{"message": {"content": None, "tool_calls": [
        {"id": "call_1", "type": "function", "function": {"name": name, "arguments": arguments},
         **extra}]}}], "usage": {"total_tokens": 100}}


def runs(command, **extra):
    return says("run", {"command": command}, **extra)


def verdict(verdict, summary="Because.", problems=()):
    return says("report", {"verdict": verdict, "summary": summary, "problems": list(problems)})


@pytest.fixture
def fake():
    fake = FakeModel()
    threading.Thread(target=fake.serve_forever, daemon=True).start()
    yield fake
    fake.shutdown()
    fake.server_close()


@pytest.fixture
def check(rec, fake):  # noqa: F811
    return Verifier(rec, Model(fake.url, "fake-1", KEY))


def replies(fake):
    """What the tools answered, as the model saw it at the end."""
    return [m["content"] for m in fake.got[-1]["messages"] if m["role"] == "tool"]


def test_it_checks_a_copy_and_leaves_the_run_alone(rec, run, check, fake):  # noqa: F811
    rec.exec(run, "echo 'print(2 + 2)' > sum.py", title="Write a sum")
    before, box = kinds(rec, run), sandbox(rec, run)
    fake.script = [
        runs("python sum.py; echo spoiled > sum.py; hostname -I; ls /sys/class/net", signature="keep me"),
        verdict("fail", "It prints 4, not 5.", ["sum.py line 1 adds 2 and 2"])]
    done = check.verify(run, task="Print 5")
    assert (done["status"], done["summary"], done["problems"], done["step"], done["tokens"]) == (
        "fail", "It prints 4, not 5.", ["sum.py line 1 adds 2 and 2"], 1, 200)
    (command,) = done["commands"]
    assert command["output"].split() == ["4", "lo"] and command["exit_code"] == 0
    # The run has no new step, the same sandbox and the same file.
    assert kinds(rec, run) == before and sandbox(rec, run) == box
    assert rec.read_file(run, "sum.py") == b"print(2 + 2)\n"
    assert [s.id for s in rec.manager.list() if s.id == box] == [box]
    assert check.reviews(run) == [done]

    first = fake.got[0]
    assert first["model"] == "fake-1" and [t["function"]["name"] for t in first["tools"]] == ["run", "report"]
    system, task, record = first["messages"]
    assert "Print 5" in task["content"] and "Write a sum" not in task["content"]
    assert "Write a sum" in record["content"] and "+print(2 + 2)" in record["content"]
    # Calls go back as they came, with anything the provider added.
    assert fake.got[1]["messages"][3]["tool_calls"][0]["signature"] == "keep me"


def test_the_key_goes_only_to_the_model(rec, run, check, fake):  # noqa: F811
    fake.script = [runs("env; cat /proc/*/environ; true"), verdict("pass")]
    assert check.verify(run)["status"] == "pass"
    assert all(h["Authorization"] == f"Bearer {KEY}" for h in fake.headers)
    assert KEY not in json.dumps(fake.got) + json.dumps(check.reviews(run))
    for path in rec.store.root.rglob("*"):
        assert path.is_dir() or KEY.encode() not in path.read_bytes()


def test_a_pass_needs_evidence_and_answers_need_sense(run, check, fake):  # noqa: F811
    fake.script = [
        verdict("pass"), runs("exit 3"), verdict("pass"), says("run", "{broken"), says("run", "[]"),
        says("run", {"command": 5}), says("undo", {"to": 0}), verdict("great"),
        says("report", {"verdict": "fail"}), {"choices": [{"message": {"content": "Looks fine!"}}]},
        runs("true"), verdict("pass", problems=["but"]), verdict("pass", "Now it's shown.")]
    done = check.verify(run)
    assert (done["status"], done["summary"]) == ("pass", "Now it's shown.")
    assert [c["exit_code"] for c in done["commands"]] == [3, 0]
    errors = [r for r in replies(fake) if r.startswith("Error: ")]
    assert len(errors) == 9 and "without running a command" in errors[0] and "no such tool" in errors[5]


def test_it_stops_by_itself(run, check, fake, monkeypatch):  # noqa: F811
    monkeypatch.setattr(module, "MAX_TURNS", 4)
    fake.script = [runs("true")]
    done = check.verify(run)
    assert done["status"] == "unsure" and "ran out of time" in done["summary"]
    assert len(fake.got) == 4 and "two turns left" in fake.got[2]["messages"][-1]["content"]


def test_slow_and_noisy_commands_are_cut_short(rec, run, check, fake, monkeypatch):  # noqa: F811
    monkeypatch.setattr(module, "COMMAND_SECONDS", 2)
    rec.exec(run, "echo kept > f")
    fake.script = [runs("sleep 60"), runs("echo START; yes | head -c 500000; echo END"),
                   runs(r"cat f; printf '\377\033'"), verdict("pass")]
    assert check.verify(run)["status"] == "pass"
    slow, noisy, odd = replies(fake)
    assert slow.startswith("[timed out]")
    assert len(noisy) < 9000 and "START" in noisy and "END" in noisy and "left out" in noisy
    assert odd.startswith("[exit code 0]\nkept")


def test_provider_errors_end_the_review_clearly(rec, run, check, fake, monkeypatch):  # noqa: F811
    monkeypatch.setattr(time, "sleep", lambda s: None)
    fake.script = [(429, {}, {"Retry-After": "1"}), (503, {}, {}), runs("true"), verdict("pass")]
    assert check.verify(run)["status"] == "pass"  # a busy provider is asked again

    elsewhere = FakeModel()
    threading.Thread(target=elsewhere.serve_forever, daemon=True).start()
    elsewhere.script = [verdict("pass")]
    for item, why in (
            ((401, {"error": f"bad key {KEY}"}, {}), "answered 401"),
            ((307, {}, {"Location": elsewhere.url + "/chat/completions"}), "answered 307"),
            ({"choices": []}, "doesn't understand"),
            ({"choices": [{"message": {"tool_calls": [{}]}}]}, "doesn't understand")):
        fake.script = [item]
        done = check.verify(run)
        assert done["status"] == "error" and why in done["summary"] and KEY not in done["summary"]
    assert elsewhere.got == []  # a redirect would have taken the key with it
    elsewhere.shutdown()
    elsewhere.server_close()
    dead = Verifier(rec, Model(elsewhere.url, "gone", KEY)).verify(run)
    assert dead["status"] == "error" and "could not reach" in dead["summary"]


def test_a_slow_provider_gets_a_second_try(fake, monkeypatch):
    monkeypatch.setattr(module, "CALL_SECONDS", 1)
    model, messages = Model(fake.url, "fake-1", KEY), [{"role": "user", "content": "Hi"}]

    def slow():
        time.sleep(2)
        return verdict("pass")

    fake.script = [slow, verdict("pass")]
    assert model.ask(messages)[1] == 100 and len(fake.got) == 2
    fake.script = [slow]
    with pytest.raises(SandboxError, match="did not answer within 1 seconds, twice"):
        model.ask(messages)
    assert len(fake.got) == 4  # it doesn't wait forever


def test_only_a_safe_address_is_used(monkeypatch):
    for url in ("http://api.example.com/v1", "ftp://localhost", "api.example.com", "",
                "http://localhost.example.com/v1"):
        with pytest.raises(Invalid):
            Model(url, "m", KEY)
    with pytest.raises(Invalid, match="AGENTBOX_MODEL_KEY"):
        Model("https://api.example.com/v1", "m")
    Model("http://localhost:11434/v1", "m")  # Ollama needs no key
    for name in ("AGENTBOX_MODEL_URL", "AGENTBOX_MODEL", "AGENTBOX_MODEL_KEY"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(Invalid, match="needs a model"):
        Model.from_env()


def test_one_review_at_a_time_and_none_forever(rec, run, check):  # noqa: F811
    review = check.begin(run)
    with pytest.raises(Conflict):
        check.begin(run)
    with rec.store.tx() as db:  # agentbox was killed a while ago
        db.execute("UPDATE reviews SET updated_at = updated_at - 9999")
    assert check.review(review)["status"] == "error"
    check.begin(run)
    rec.exec(run, "echo x > f; chmod 000 f")
    for bad, error in ((1, Invalid), (9, NotFound), ("0", Invalid)):
        with pytest.raises(error):
            check.begin(run, bad)
    with pytest.raises(NotFound):
        check.begin("nope")


def test_forgetting_the_run_ends_its_review(rec, run, check, fake, monkeypatch):  # noqa: F811
    boxes, create = [], rec._create

    def watched(*args, **kwargs):
        boxes.append(create(*args, **kwargs))
        return boxes[-1]

    def forget():
        assert boxes[0].id in {s.id for s in rec.manager.list()}
        rec.forget(run)
        return runs("true")

    monkeypatch.setattr(rec, "_create", watched)
    fake.script = [forget, runs("true")]
    review = check.begin(run)
    check.work(review)
    with pytest.raises(NotFound):
        check.review(review)
    assert len(fake.got) == 1
    assert len(boxes) == 1 and boxes[0].id not in {s.id for s in rec.manager.list()}
    with rec.store.db() as db:
        assert db.execute("SELECT COUNT(*) FROM reviews").fetchone()[0] == 0


def test_only_the_owner_can_use_it(rec, check, fake):  # noqa: F811
    server = Server(("127.0.0.1", 0), rec.manager, "owner", rec, check)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    started = rec.start(ttl=300, memory_mb=128)
    url = f"/runs/{started['id']}/reviews"

    def call(method, path, body=None, token="owner"):
        c = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=60)
        c.request(method, path, None if body is None else json.dumps(body), {"Authorization": f"Bearer {token}"})
        response = c.getresponse()
        return response.status, json.loads(response.read())

    try:
        agent = started["agent_token"]
        for method, path in (("GET", url), ("POST", url), ("GET", "/verifier")):
            assert call(method, path, token=agent)[0] == 401
        assert call("GET", "/verifier") == (200, {"model": "fake-1", "host": "127.0.0.1", "problem": None})
        for bad in ({"step": "x"}, {"task": 5}, {"task": "x" * 5000}, {"model": "other"}):
            assert call("POST", url, bad)[0] == 400
        go = threading.Event()
        fake.script = [lambda: go.wait(30) and runs("true"), verdict("pass")]
        status, review = call("POST", url, {"step": 0, "task": "Do it"})
        assert (status, review["status"], review["task"]) == (202, "running", "Do it")
        assert call("POST", url, {})[0] == 409
        go.set()
        deadline = time.time() + 60
        while (found := call("GET", url)[1])[0]["status"] == "running":
            assert time.time() < deadline
            time.sleep(0.2)
        assert found[0]["status"] == "pass"
        server.verifier = Verifier(rec, None)
        server.verifier.model = lambda: Model("http://example.com", "m")
        assert call("POST", url, {})[0] == 400 and "https" in call("GET", "/verifier")[1]["problem"]
    finally:
        server.shutdown()
        server.server_close()


def test_the_command_line(rec, run, fake, monkeypatch):  # noqa: F811
    monkeypatch.setenv("AGENTBOX_MODEL_URL", fake.url)
    monkeypatch.setenv("AGENTBOX_MODEL", "fake-1")
    for script, code, text in (([runs("true"), verdict("pass", "Fine.")], 0, b"pass: Fine."),
                               ([verdict("fail", "Bad \x1b[31m.", ["one"])], 1, b"- one"),
                               ([verdict("unsure")], 3, b"unsure"),
                               ([(400, {}, {})], 125, b"answered 400")):
        fake.script = script
        done = cli(rec, "verify", run, "--task", "Do it")
        assert done.returncode == code and text in done.stdout and b"\x1b" not in done.stdout, done.stderr
    monkeypatch.delenv("AGENTBOX_MODEL")
    done = cli(rec, "verify", run)
    assert done.returncode == 125 and b"AGENTBOX_MODEL" in done.stderr
