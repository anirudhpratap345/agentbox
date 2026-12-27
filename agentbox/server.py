"""A small JSON API over Manager and Recorder.

Every route but /healthz and the page itself needs a token. The owner's token opens everything. A
run's agent token opens only that run's exec and files routes.
"""
from __future__ import annotations

import hmac
import ipaddress
import json
import re
import secrets
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .manager import Conflict, Invalid, Manager, NotFound, SandboxError
from .verifier import Verifier

_ROUTE = re.compile(r"/sandboxes(?:/([^/]+)(?:/(exec|files|pause|resume))?)?")
_RUN_ROUTE = re.compile(r"/runs(?:/([^/]+)(?:/(exec|files|steps|undo|diff|reviews)(?:/([0-9]{1,9})(?:/(files))?)?)?)?")
_APPROVAL = re.compile(r"/approvals(?:/([0-9a-f]+))?")
_START = {"name", "network", "image", "memory_mb", "cpus", "pids", "ttl"}
_STEP = {"command", "timeout", "title"}
_PAGE = Path(__file__).with_name("timeline.html")
# The page shows text from the sandbox, so even a bug in it must not be able to
# run a script or load anything.
_PAGE_POLICY = (
    "default-src 'none'; style-src 'nonce-{0}'; script-src 'nonce-{0}'; connect-src 'self'; "
    "img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
_CREATE = {"image", "memory_mb", "cpus", "pids", "ttl", "network"}
_EXEC = {"command", "stdin", "env", "timeout"}


class _HTTPError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 60  # drop clients that stall while sending

    def log_request(self, code="-", size="-"):
        # The page asks for news every second, which would bury everything else.
        if self.command != "GET" or not str(getattr(code, "value", code)).startswith("2"):
            super().log_request(code, size)

    def _send(self, status, body=None, content_type="application/json", headers=()):
        if content_type == "application/json":
            body = b"" if body is None else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in headers:
            self.send_header(name, value)
        if status != 204:
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
        if status >= 400:
            # The request body may be unread, so the connection can't be reused.
            self.send_header("Connection", "close")
        self.end_headers()
        if status != 204:
            self.wfile.write(body)

    def _body(self):
        if self.headers.get("Transfer-Encoding"):
            raise _HTTPError(411, "send a Content-Length")
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0:
            raise _HTTPError(400, "bad Content-Length")
        if length > self.server.manager.policy.max_file_bytes:
            raise _HTTPError(413, "request is too large")
        return self.rfile.read(length)

    def _json(self, allowed):
        try:
            data = json.loads(self._body() or b"{}")
        except ValueError:
            raise _HTTPError(400, "body is not valid JSON") from None
        if not isinstance(data, dict):
            raise _HTTPError(400, "body must be a JSON object")
        if unknown := set(data) - allowed:
            raise _HTTPError(400, f"unknown fields: {', '.join(sorted(unknown))}")
        return data

    def _handle(self):
        try:
            self._route()
        except _HTTPError as e:
            self._send(e.status, {"error": str(e)})
        except NotFound as e:
            self._send(404, {"error": str(e)})
        except Conflict as e:
            self._send(409, {"error": str(e)})
        except Invalid as e:
            self._send(400, {"error": str(e)})
        except SandboxError as e:
            self._send(502, {"error": str(e)})
        except (ConnectionError, TimeoutError):
            self.close_connection = True

    do_GET = do_POST = do_PUT = do_DELETE = _handle

    def _page(self):
        nonce = secrets.token_urlsafe(16)
        page = _PAGE.read_text("utf-8").replace("__NONCE__", nonce)
        self._send(200, page.encode(), "text/html; charset=utf-8", [
            ("Content-Security-Policy", _PAGE_POLICY.format(nonce)),
            ("Referrer-Policy", "no-referrer")])

    def _known_host(self):
        """Whether the request names this server. A hostile website can point its
        own name at 127.0.0.1 (DNS rebinding), but the browser still sends that name."""
        try:
            host = urlsplit("//" + self.headers.get("Host", ""))
            name, port = host.hostname or "", host.port or 80
        except ValueError:
            return False
        if port != self.server.server_port:
            return False
        address = ipaddress.ip_address(self.server.server_address[0])
        if name in (self.server.host.lower(), str(address)):
            return True
        if name == "localhost":
            return address.is_loopback or address.is_unspecified
        if address.is_unspecified:  # any of this computer's addresses, but no names
            try:
                return bool(ipaddress.ip_address(name))
            except ValueError:
                return False
        return False

    def _route(self):
        url, manager = urlsplit(self.path), self.server.manager
        if url.path == "/healthz":
            return self._send(200, {"ok": True})
        if not self._known_host():
            raise _HTTPError(403, "wrong Host header")
        if url.path == "/" and self.command == "GET" and self.server.recorder:
            return self._page()
        given = self.headers.get("Authorization", "")
        owner = hmac.compare_digest(given.encode(), f"Bearer {self.server.token}".encode())
        run = _RUN_ROUTE.fullmatch(url.path) if self.server.recorder else None
        if not owner and not (
                run and run[2] in ("exec", "files") and run[3] is None
                and self.server.recorder.is_agent(run[1], given.removeprefix("Bearer "))):
            raise _HTTPError(401, "missing or wrong token")
        if run:
            return self._run_route(url, *run.groups())
        if self.server.recorder and url.path == "/verifier" and self.command == "GET":
            return self._send(200, self._verifier())
        if self.server.recorder and (match := _APPROVAL.fullmatch(url.path)):
            return self._approval_route(match[1])
        match = _ROUTE.fullmatch(url.path)
        if not match:
            raise _HTTPError(404, "no such route")
        sandbox_id, action = match.groups()

        match (self.command, bool(sandbox_id), action):
            case ("GET", False, None):
                self._send(200, [s.to_dict() for s in manager.list()])
            case ("POST", False, None):
                self._send(201, manager.create(**self._json(_CREATE)).to_dict())
            case ("GET", True, None):
                self._send(200, manager.get(sandbox_id).to_dict())
            case ("DELETE", True, None):
                manager.delete(sandbox_id)
                self._send(204)
            case ("POST", True, "exec"):
                data = self._json(_EXEC)
                stdin = data.pop("stdin", "")
                if not isinstance(stdin, str):
                    raise _HTTPError(400, "stdin must be a string")
                if "command" not in data:
                    raise _HTTPError(400, "command is required")
                result = manager.exec(sandbox_id, data.pop("command"),
                                      stdin=stdin.encode(errors="replace"), **data)
                self._send(200, result.to_dict())
            case ("POST", True, "pause" | "resume"):
                self._json(set())
                self._send(200, getattr(manager, action)(sandbox_id).to_dict())
            case ("GET" | "PUT", True, "files"):
                path = parse_qs(url.query).get("path", [""])[0]
                if self.command == "GET":
                    self._send(200, manager.read_file(sandbox_id, path),
                               "application/octet-stream")
                else:
                    manager.write_file(sandbox_id, path, self._body())
                    self._send(204)
            case _:
                raise _HTTPError(405, "method not allowed")

    def _verifier(self):
        """Which model would check a run, and where the data would go."""
        try:
            model = self.server.verifier.model()
            return {"model": model.name, "host": model.host, "problem": None}
        except Invalid as e:
            return {"model": None, "host": None, "problem": str(e)}

    def _approval_route(self, request_id):
        match (self.command, bool(request_id)):
            case ("GET", False):
                self._send(200, self.server.recorder.approvals())
            case ("POST", True):
                self.server.recorder.answer(request_id, self._json({"decision"}).get("decision"))
                self._send(204)
            case _:
                raise _HTTPError(405, "method not allowed")

    def _run_route(self, url, run_id, action, step, step_files):
        recorder = self.server.recorder
        # File names from a sandbox may not be valid UTF-8.
        query = parse_qs(url.query, errors="surrogateescape")
        path = query.get("path", [""])[0]

        def number(name, default=""):
            try:
                return int(query.get(name, [default])[0])
            except ValueError:
                raise _HTTPError(400, f"{name} must be a step number") from None

        if step is not None:
            if action != "steps":
                raise _HTTPError(404, "no such route")
            step, action = int(step), "step files" if step_files else "step"

        match (self.command, bool(run_id), action):
            case ("GET", False, None):
                self._send(200, recorder.runs())
            case ("POST", False, None):
                self._send(201, recorder.start(**self._json(_START)))
            case ("GET", True, None):
                self._send(200, recorder.run(run_id))
            case ("POST", True, "exec"):
                data = self._json(_STEP)
                if "command" not in data:
                    raise _HTTPError(400, "command is required")
                self._send(200, recorder.exec(run_id, data.pop("command"), **data).to_dict())
            case ("GET", True, "files"):
                self._send(200, recorder.read_file(run_id, path), "application/octet-stream")
            case ("PUT", True, "files"):
                self._send(200, {"step": recorder.write_file(run_id, path, self._body())})
            case ("GET", True, "steps"):
                self._send(200, recorder.steps(run_id, number("after", "-1")))
            case ("GET", True, "diff"):
                self._send(200, recorder.compare(run_id, number("from"), number("to")))
            case ("POST", True, "undo"):
                data = self._json({"to"})
                if "to" not in data:
                    raise _HTTPError(400, "to is required")
                self._send(200, recorder.undo(run_id, data["to"]))
            case ("GET", True, "reviews"):
                self._send(200, self.server.verifier.reviews(run_id))
            case ("POST", True, "reviews"):
                verifier = self.server.verifier
                review = verifier.begin(run_id, **self._json({"step", "task"}))
                # It takes minutes, so the page asks for its progress instead of waiting.
                threading.Thread(target=verifier.work, args=(review,), daemon=True).start()
                self._send(202, verifier.review(review))
            case ("GET", True, "step"):
                self._send(200, recorder.step(run_id, step))
            case ("GET", True, "step files"):
                self._send(200, recorder.file_at(run_id, step, path), "application/octet-stream")
            case _:
                raise _HTTPError(405, "method not allowed")


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, manager: Manager, token: str, recorder=None, verifier=None):
        if not token:
            raise ValueError("a token is required")
        super().__init__(address, Handler)
        self.host = address[0]
        self.manager, self.token, self.recorder = manager, token, recorder
        self.verifier = verifier or (recorder and Verifier(recorder))
        self._stop = threading.Event()
        threading.Thread(target=self._reap, daemon=True).start()

    def _reap(self):
        # Containers end by themselves when their TTL is up, but paused ones
        # are frozen and need removing from outside. list() does that.
        while not self._stop.wait(15):
            try:
                self.manager.list()
            except SandboxError as e:
                print(f"cleanup failed: {e}", file=sys.stderr)

    def server_close(self):
        self._stop.set()
        super().server_close()
