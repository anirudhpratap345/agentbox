"""The network gate: a small web proxy, and a sandbox's only way out.

This file runs inside its own container, not in agentbox. It gets no token and
no Docker access. It asks agentbox about each website in JSON lines on stdout,
and reads the answers from stdin. When stdin closes, because agentbox stopped,
it exits and all traffic stops with it.

One gate serves one command, so what it remembers ends with that command.
"""
import ipaddress
import json
import os
import re
import select
import socket
import sys
import threading
import time

PORT = 3128
MAX_HEAD = 16 * 1024
MAX_CONNECTIONS = 64
MAX_QUESTIONS = 20  # for one command, so that an agent can't bury the owner in them
HEAD_TIMEOUT = 10
CONNECT_TIMEOUT = 10
IDLE_TIMEOUT = 120
CHUNK = 65536

LABEL = re.compile(r"[a-z0-9_]([a-z0-9_-]{0,61}[a-z0-9_])?")
TOKEN = re.compile(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
HOP_BY_HOP = {b"connection", b"proxy-connection", b"keep-alive", b"te", b"trailer", b"upgrade",
              b"transfer-encoding", b"proxy-authorization", b"proxy-authenticate", b"expect",
              b"host"}


class Refused(Exception):
    def __init__(self, reason, status="403 Blocked by agentbox"):
        super().__init__(reason)
        self.status = status


# -- checks ----------------------------------------------------------------

def clean_host(host):
    """A website's name in one form: lower case, no trailing dot, and xn-- for
    anything outside ASCII, so that a look-alike name can't pass for another."""
    host = host.lower().removesuffix(".")
    try:
        host = host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        raise Refused("that is not a valid website name") from None
    labels = host.split(".")
    if len(host) > 253 or not all(LABEL.fullmatch(label) for label in labels):
        raise Refused("use a website's name, not an address")
    # 127.1, 0x7f.1 and 2130706433 are all ways to write 127.0.0.1.
    if re.fullmatch(r"[0-9]+|0x[0-9a-f]*", labels[-1]):
        raise Refused("use a website's name, not an address")
    if len(labels) < 2:
        raise Refused("that is not a public website name")
    return host


def public(address):
    """Whether an address is on the public internet, and not on the owner's network."""
    ip = ipaddress.ip_address(address.split("%")[0])
    if ip.version == 6:
        if ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        elif ip in ipaddress.ip_network("64:ff9b::/96"):  # an IPv4 address behind NAT64
            ip = ipaddress.ip_address(int(ip) & 0xFFFFFFFF)
        elif ip.sixtofour or ip.teredo or ip.is_site_local:
            return False
    # The last one is Azure's metadata service, which has a public address.
    return ip.is_global and not ip.is_multicast and not ip.is_reserved \
        and str(ip) != "168.63.129.16"


# -- talking to agentbox ---------------------------------------------------

class Gate:
    def __init__(self, config):
        # Only agentbox's own tests set these, to use local containers as websites.
        self.test_names = config.get("test_names", {})
        self.test_addresses = config.get("test_addresses", [])
        self.lock = threading.Lock()
        self.questions = {}  # (host, port) -> [Event, allowed]
        self.slots = threading.BoundedSemaphore(MAX_CONNECTIONS)

    def say(self, message):
        with self.lock:
            sys.stdout.write(json.dumps(message) + "\n")
            sys.stdout.flush()

    def listen_for_answers(self):
        for line in sys.stdin:
            message = json.loads(line)
            question = self.questions.get((message["host"], message["port"]))
            if question:
                question[1] = message["allow"] is True
                question[0].set()
        os._exit(0)  # agentbox has gone

    def ask(self, host, port):
        """Wait for the owner's answer. Connections to one website share a question,
        and its answer stays for the ones that come later."""
        with self.lock:
            question = self.questions.get((host, port))
            new = question is None
            if new:
                if len(self.questions) >= MAX_QUESTIONS:
                    raise Refused("this command has asked for too many websites")
                question = self.questions[host, port] = [threading.Event(), False]
        if new:
            self.say({"ask": host, "port": port})
        question[0].wait()
        if not question[1]:
            raise Refused(f"the owner did not allow {host}")

    def connect(self, host, port):
        # Only after the owner said yes: looking a name up already sends it out,
        # so <secret>.example.com would leak without any connection.
        self.ask(host, port)
        if host in self.test_names:
            found = [self.test_names[host]]
        else:
            try:
                found = [a[4][0] for a in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]
            except (OSError, UnicodeError):
                raise Refused(f"could not find {host}", "502 Website not found") from None
        for address in found:
            if not public(address) and address not in self.test_addresses:
                raise Refused(f"{host} is on a private network")
        # Connect to the address that was checked. Using the name again would look
        # it up again, and the second answer could be a private address.
        for address in found[:4]:
            try:
                return socket.create_connection((address, port), CONNECT_TIMEOUT)
            except OSError:
                pass
        raise Refused(f"could not connect to {host}", "502 Website unreachable")

    # -- serving -----------------------------------------------------------

    def serve(self, listener):
        while True:
            client, _ = listener.accept()
            if not self.slots.acquire(blocking=False):
                client.close()
                continue
            threading.Thread(target=self.handle, args=(client,), daemon=True).start()

    def handle(self, client):
        try:
            with client:
                try:
                    self.handle_request(client)
                except Refused as e:
                    body = f"agentbox: {e}\n".encode()
                    client.sendall(b"HTTP/1.1 %s\r\nContent-Type: text/plain\r\nContent-Length: %d\r\n"
                                   b"Connection: close\r\n\r\n%s"
                                   % (e.status.encode(), len(body), body))
        except (OSError, ValueError):
            pass  # one side went away
        finally:
            self.slots.release()

    def handle_request(self, client):
        method, target, headers, rest = read_head(client)
        if method == b"CONNECT":
            name, _, port = target.rpartition(":")
            if port != "443":
                raise Refused("only ports 80 and 443 are allowed")
            with self.connect(clean_host(name), 443) as server:
                client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                server.sendall(rest)
                relay(client, server)
            return

        match = re.fullmatch(r"http://([^/?#@\\]+)([/?][^#]*)?", target, re.IGNORECASE)
        if not match:
            raise Refused("only http:// and https:// websites are allowed", "400 Bad request")
        name, colon, port = match[1].partition(":")
        if colon and port != "80":
            raise Refused("only ports 80 and 443 are allowed")
        length = body_length(headers)
        host = clean_host(name)
        path = match[2] or "/"
        path = path if path.startswith("/") else "/" + path
        with self.connect(host, 80) as server:
            # Written again from its parts, with the approved name as the Host, so
            # that the server can't be asked for another website.
            head = [b"%s %s HTTP/1.1" % (method, path.encode()), b"Host: " + host.encode()]
            head += [k + b": " + v for k, v in headers if k.lower() not in HOP_BY_HOP]
            server.sendall(b"\r\n".join([*head, b"Connection: close", b"", b""]))
            # Send this request's body and nothing after it. A second request on the
            # same connection would not have been checked.
            client.settimeout(IDLE_TIMEOUT)
            rest = rest[:length]
            while rest:
                server.sendall(rest)
                length -= len(rest)
                rest = client.recv(min(CHUNK, length)) if length else b""
            if length:
                return
            server.settimeout(IDLE_TIMEOUT)
            while data := server.recv(CHUNK):
                client.sendall(data)


def read_head(client):
    """Read one request's head strictly. Anything unclear is refused, not guessed at."""
    data, deadline = b"", time.monotonic() + HEAD_TIMEOUT
    while b"\r\n\r\n" not in data:
        left = deadline - time.monotonic()
        if len(data) > MAX_HEAD or left <= 0:
            raise Refused("the request is too long or too slow", "400 Bad request")
        client.settimeout(left)
        try:
            chunk = client.recv(4096)
        except TimeoutError:
            continue
        if not chunk:
            raise OSError("closed")
        data += chunk
    head, _, rest = data.partition(b"\r\n\r\n")
    client.settimeout(IDLE_TIMEOUT)
    first, *lines = head.split(b"\r\n")
    parts = first.split(b" ")
    if len(head) > MAX_HEAD or len(parts) != 3 or not TOKEN.fullmatch(parts[0]) \
            or not re.fullmatch(rb"[\x21-\x7e]+", parts[1]) \
            or parts[2] not in (b"HTTP/1.0", b"HTTP/1.1"):
        raise Refused("the request is malformed", "400 Bad request")
    headers = []
    for line in lines:
        name, colon, value = line.partition(b":")
        if not colon or not TOKEN.fullmatch(name) or re.search(rb"[\x00\r\n]", value):
            raise Refused("the request is malformed", "400 Bad request")
        headers.append((name, value.strip()))
    return parts[0], parts[1].decode("ascii"), headers, rest


def body_length(headers):
    names = [name.lower() for name, _ in headers]
    if b"transfer-encoding" in names:
        raise Refused("send a Content-Length", "411 Length required")
    lengths = {value for name, value in headers if name.lower() == b"content-length"}
    if not lengths:
        return 0
    if len(lengths) > 1 or not re.fullmatch(rb"[0-9]{1,15}", (value := lengths.pop())):
        raise Refused("the request is malformed", "400 Bad request")
    return int(value)


def relay(a, b):
    """Copy both ways until both sides finish, or nothing moves for a while."""
    a.settimeout(IDLE_TIMEOUT)
    b.settimeout(IDLE_TIMEOUT)
    other, reading = {a: b, b: a}, [a, b]
    while reading:
        ready, _, _ = select.select(reading, [], [], IDLE_TIMEOUT)
        if not ready:
            return
        for source in ready:
            if data := source.recv(CHUNK):
                other[source].sendall(data)
            else:
                reading.remove(source)
                other[source].shutdown(socket.SHUT_WR)


def main():
    gate = Gate(json.loads(sys.stdin.readline()))
    # Listen only on the sandbox's network. On the other one, any container on
    # this computer could use the gate.
    address = socket.gethostbyname("gate")
    listener = socket.create_server((address, PORT), backlog=MAX_CONNECTIONS)
    gate.say({"ready": address, "port": PORT})
    threading.Thread(target=gate.serve, args=(listener,), daemon=True).start()
    gate.listen_for_answers()


if __name__ == "__main__":
    main()
