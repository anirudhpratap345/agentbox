"""The timeline page's server side. Only the demo needs Docker.

The page itself is checked by hand against UI_PLAN.md section 10.
"""
import http.client
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from agentbox import Manager, Recorder, Store
from agentbox.server import Server

ROOT = Path(__file__).parent.parent


@pytest.fixture
def rec(tmp_path):
    return Recorder(Manager(), Store(tmp_path / "data"))


@pytest.fixture
def server(rec):
    server = Server(("127.0.0.1", 0), rec.manager, "owner", rec)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def get(server, path, host=None, token=None):
    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=30)
    headers = {"Host": host or f"127.0.0.1:{server.server_port}"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    connection.request("GET", path, headers=headers)
    response = connection.getresponse()
    body = response.read().decode()
    connection.close()
    return response, body


def test_page_has_a_strict_policy_and_a_new_nonce_each_time(server):
    nonces = set()
    for _ in range(2):
        response, body = get(server, "/")
        assert response.status == 200 and "__NONCE__" not in body
        (nonce,) = set(re.findall(r'nonce="([^"]+)"', body))
        assert response.headers["Content-Security-Policy"] == (
            f"default-src 'none'; style-src 'nonce-{nonce}'; script-src 'nonce-{nonce}'; "
            "connect-src 'self'; img-src data:; base-uri 'none'; form-action 'none'; "
            "frame-ancestors 'none'")
        assert response.headers["Cache-Control"] == "no-store"
        assert response.headers["Referrer-Policy"] == "no-referrer"
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert "owner" not in re.findall(r"token[^\n]*", body)
        nonces.add(nonce)
    assert len(nonces) == 2


def test_page_cannot_turn_text_into_html_or_load_anything():
    page = (ROOT / "agentbox" / "timeline.html").read_text("utf-8")
    for unsafe in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(",
                   "new Function", "DOMParser", "createContextualFragment", ' style="',
                   ' onclick="', "@import", "url("):
        assert unsafe not in page, unsafe
    assert set(re.findall(r"https?://[^'\"\s]+", page)) == {"http://www.w3.org/2000/svg"}


def test_only_the_page_works_without_the_token(server):
    assert get(server, "/runs")[0].status == 401
    assert get(server, "/runs", token="wrong")[0].status == 401
    assert get(server, "/runs", token="owner")[1] == "[]"


def test_wrong_host_is_refused_even_with_the_token(server):
    port = server.server_port
    for host in ("evil.example", f"evil.example:{port}", f"127.0.0.1.evil.example:{port}",
                 "127.0.0.1", f"127.0.0.1:{port + 1}", f"192.168.1.5:{port}", "[", ""):
        host = host or " "
        assert get(server, "/", host)[0].status == 403, host
        assert get(server, "/runs", host, "owner")[0].status == 403, host
    for host in (f"localhost:{port}", f"LOCALHOST:{port}", f"127.0.0.1:{port}"):
        assert get(server, "/", host)[0].status == 200, host


def test_hosts_when_listening_on_every_address(rec):
    server = Server(("0.0.0.0", 0), rec.manager, "owner", rec)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        port = server.server_port
        for host, status in ((f"192.168.1.5:{port}", 200), (f"localhost:{port}", 200),
                             (f"evil.example:{port}", 403)):
            assert get(server, "/", host)[0].status == status, host
    finally:
        server.shutdown()
        server.server_close()


def test_serve_prints_a_link_with_the_token(tmp_path):
    env = {**os.environ, "AGENTBOX_DATA": str(tmp_path), "AGENTBOX_OWNER_TOKEN": "a+b/c&d"}
    proc = subprocess.Popen([sys.executable, "-m", "agentbox", "serve", "--port", "0"],
                            stdout=subprocess.PIPE, env=env, text=True)
    try:
        lines = [proc.stdout.readline() for _ in range(2)]
    finally:
        proc.kill()
        proc.wait()
        proc.stdout.close()
    assert re.fullmatch(r"timeline: http://127\.0\.0\.1:\d+/#token=a%2Bb%2Fc%26d\n", lines[1])


def test_the_demo_agent_tells_its_story(rec, server):
    env = {**os.environ, "AGENTBOX_DATA": str(rec.store.root)}

    def block():  # so that the test doesn't depend on the internet
        while not (waiting := rec.approvals()):
            time.sleep(0.1)
        assert waiting[0]["host"] == "www.ecb.europa.eu"
        rec.answer(waiting[0]["id"], "block")

    threading.Thread(target=block, daemon=True).start()
    done = subprocess.run(
        [sys.executable, str(ROOT / "examples" / "demo_agent.py"), "--pause", "0",
         "--server", f"http://127.0.0.1:{server.server_port}"], env=env, capture_output=True)
    try:
        assert done.returncode == 0, done.stderr
        run = rec.runs()[0]["id"]
        steps = rec.steps(run)["steps"]
        assert [s["number"] for s in steps if s["status"] == "failed"] == [3, 7, 10]
        assert steps[7]["websites"] == [
            {"host": "www.ecb.europa.eu", "port": 443, "decision": "block"}]
        assert steps[8]["title"] == "Use a fixed rate instead"
        assert "In euros: 180.00 EUR" in rec.step(run, 8)["stdout"]
        assert steps[9]["changes"]["deleted"] == 3
        assert rec.undo(run, 8)["changes"]["added"] == 3
        assert b"180.00" in rec.exec(run, "python src/report.py sales.csv").result.stdout
    finally:
        with rec.store.db() as db:
            for row in db.execute("SELECT sandbox_id FROM generations"):
                rec.manager._remove(row[0])
