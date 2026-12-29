"""The Listmonk setup in infra/listmonk: what must stay true about it, its page (which ports let
what through) and its mail forwarder."""
import os
import re
import shutil
import socket
import struct
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

FOLDER = Path(__file__).resolve().parent.parent / "infra" / "listmonk"
COMPOSE = yaml.safe_load((FOLDER / "docker-compose.yml").read_text())
SERVICES = COMPOSE["services"]
CLOSED = {"internal": True,
          "driver_opts": {"com.docker.network.bridge.gateway_mode_ipv4": "isolated"}}
LISTMONK_IMAGE = re.compile(r"listmonk/listmonk@sha256:[0-9a-f]{64}")


def test_only_reachable_from_this_machine():
    ports = {name: service["ports"] for name, service in SERVICES.items() if "ports" in service}
    # 8140 is infra/site's (lazerhal.dev)
    assert ports == {"page": ["127.0.0.1:8150:8000", "127.0.0.1:8151:8001"]}
    for name, service in SERVICES.items():
        assert not {"privileged", "pid", "extra_hosts"} & service.keys(), name
        if name == "uploads":
            continue
        assert not {"network_mode", "cap_add"} & service.keys(), name


def test_only_page_and_mail_could_reach_the_internet():
    networks = {name: set(service.get("networks", [])) for name, service in SERVICES.items()}
    assert networks == {"listmonk": {"data", "page", "mail"}, "db": {"data"},
                        "page": {"edge", "page"}, "mail": {"out", "mail"}, "uploads": set()}
    assert SERVICES["uploads"]["network_mode"] == "none"
    for closed in ("page", "data", "mail"):
        assert COMPOSE["networks"][closed] == CLOSED, closed
    # On Listmonk's network, mail answers to the mail server's own name
    assert SERVICES["mail"]["networks"]["mail"]["aliases"] == [
        "${SMTP_HOST:?set it in infra/listmonk/.env}"]
    assert SERVICES["mail"]["environment"]["SMTP_HOST"] == "${SMTP_HOST:?set it in infra/listmonk/.env}"


def test_containers_are_pinned_and_limited():
    for name, service in SERVICES.items():
        assert re.fullmatch(r"[a-z./-]+@sha256:[0-9a-f]{64}", service["image"]), name
        assert service["cap_drop"] == ["ALL"], name
        assert service["security_opt"] == ["no-new-privileges:true"], name
        assert service["mem_limit"], name
        assert service["pids_limit"], name
        assert re.fullmatch(r"\d+:\d+", service["user"]), name
    assert LISTMONK_IMAGE.fullmatch(SERVICES["listmonk"]["image"])
    assert SERVICES["uploads"]["image"] == SERVICES["listmonk"]["image"]
    assert SERVICES["listmonk"]["user"] == "65534:65534"
    # The one container that runs as root may only change a file's owner, once
    assert SERVICES["uploads"]["cap_add"] == ["CHOWN"]
    assert SERVICES["uploads"]["entrypoint"] == ["chown", "65534:65534", "/listmonk/uploads"]
    assert SERVICES["uploads"]["restart"] == "no"
    assert SERVICES["page"]["read_only"] and SERVICES["mail"]["read_only"]
    # mail listens on the mail server's own port (465, 587, 25...) with no capabilities
    assert SERVICES["mail"]["sysctls"] == {"net.ipv4.ip_unprivileged_port_start": "0"}


def test_listmonk_reads_only_its_settings_here_and_sets_itself_up():
    service = SERVICES["listmonk"]
    start = service["entrypoint"][-1]
    assert service["entrypoint"][:2] == ["sh", "-c"]
    # It sets up an empty database only with an admin password, so no first account waits to be
    # claimed; without one, --upgrade refuses an empty database and it stops
    assert start.startswith('if [ -n "$$LISTMONK_ADMIN_USER" ] && [ -n "$$LISTMONK_ADMIN_PASSWORD" ]; then')
    assert "./listmonk --install --idempotent --yes --config '' || exit 1; fi;" in start
    assert "./listmonk --upgrade --yes --config '' || {" in start and "exit 1; };" in start
    assert start.endswith("exec ./listmonk --config ''")
    assert service["environment"]["LISTMONK_app__address"] == "0.0.0.0:9000"


@pytest.mark.parametrize("user, password, installs, exits", [
    ("hunter", "a-long-password", True, 0),
    ("ab", "a-long-password", False, 1),     # Listmonk would make its tables, then refuse the name
    ("hunter", "short", False, 1),
    ("abc", "12345678", True, 0),            # the shortest it takes
    ("", "", False, 0),                      # a later start: no setup, only the upgrade
])
def test_the_start_checks_the_first_login_before_setting_up(tmp_path, user, password, installs, exits):
    # The start line itself, run by sh with a stand-in ./listmonk that writes down how it was run
    start = SERVICES["listmonk"]["entrypoint"][-1].replace("$$", "$")
    (tmp_path / "listmonk").write_text('#!/bin/sh\necho "$1" >> calls\n')
    (tmp_path / "listmonk").chmod(0o755)
    env = {"PATH": os.environ["PATH"], "LISTMONK_ADMIN_USER": user, "LISTMONK_ADMIN_PASSWORD": password}
    done = subprocess.run(["sh", "-c", start], cwd=tmp_path, env=env, capture_output=True, text=True)
    assert done.returncode == exits, done.stdout + done.stderr
    calls = (tmp_path / "calls").read_text().split() if (tmp_path / "calls").exists() else []
    assert ("--install" in calls) == installs
    if exits:
        assert calls == [] and "3 or more characters" in done.stdout
    else:
        assert calls[-2:] == ["--upgrade", "--config"]


def test_no_secrets_in_the_files():
    for service in SERVICES.values():
        for name, value in service.get("environment", {}).items():
            if re.search(r"SECRET|PASSWORD|KEY", name, re.IGNORECASE):
                if name == "LISTMONK_ADMIN_PASSWORD":
                    # Read only on the first start, then taken out of .env (README step 3)
                    assert value == "${LISTMONK_ADMIN_PASSWORD:-}"
                else:
                    assert re.fullmatch(r"\$\{\w+:\?[^}]*\}", value), name


def test_env_files_are_not_committed():
    # The committed .gitignore itself has the rule: `.env` with no slash covers every folder
    rules = (FOLDER.parent.parent / ".gitignore").read_text().split()
    assert ".env" in rules and ".env.*" in rules
    # And git agrees, leaving out a global ignore file this checkout may have
    ignored = subprocess.run(["git", "-c", "core.excludesFile=/dev/null", "check-ignore", "-q",
                              str(FOLDER / ".env")], cwd=FOLDER, capture_output=True)
    if ignored.returncode == 128:
        pytest.skip("not a git checkout")
    assert ignored.returncode == 0


# ── The page ──────────────────────────────────────────────────────

def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def wait_for(port):
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            return
        except OSError:
            time.sleep(0.05)
    pytest.fail(f"nothing listens on {port}")


def run_node(tmp_path, name, script, env=None):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    (tmp_path / name).write_text(script)
    return subprocess.Popen([node, str(tmp_path / name)], env=env, stderr=subprocess.PIPE)


class Listmonk(BaseHTTPRequestHandler):
    """Stands in for Listmonk: answers every request and notes what it got. It keeps connections
    open (HTTP/1.1), as Listmonk does, so a body sent without framing would read as a request."""
    protocol_version = "HTTP/1.1"
    seen: list

    def read_body(self):
        if self.headers.get("transfer-encoding", "").lower() != "chunked":
            return self.rfile.read(int(self.headers.get("content-length") or 0))
        body = b""
        while size := int(self.rfile.readline().split(b";")[0], 16):
            body += self.rfile.read(size)
            self.rfile.readline()
        self.rfile.readline()
        return body

    def answer(self):
        body = self.read_body()
        self.seen.append((self.command, self.path, dict(self.headers), len(body)))
        if self.path == "/subscription/broken":  # stops partway through its answer
            self.send_response(200)
            self.send_header("content-length", "100")
            self.end_headers()
            self.wfile.write(b"x" * 10)
            self.wfile.flush()
            self.connection.shutdown(socket.SHUT_RDWR)
            return
        reply = b"from listmonk"
        if self.path == "/subscription/hop":
            self.send_response(200)
            self.send_header("connection", "x-secret")
            self.send_header("x-secret", "about this connection")
            self.send_header("content-length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)
            return
        self.send_response(200)
        self.send_header("content-length", str(len(reply)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(reply)

    do_GET = do_POST = do_PUT = do_DELETE = do_OPTIONS = do_HEAD = answer

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def running_page(tmp_path_factory):
    """proxy.mjs, pointed at a stand-in Listmonk and at test ports. One for all the tests here."""
    tmp_path = tmp_path_factory.mktemp("page")
    seen = []
    handler = type("Seen", (Listmonk,), {"seen": seen})
    listmonk = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=listmonk.serve_forever, daemon=True).start()
    public, admin = free_port(), free_port()
    script = (FOLDER / "page" / "proxy.mjs").read_text()
    for old, new in (('{ host: "listmonk", port: 9000 }',
                      f'{{ host: "127.0.0.1", port: {listmonk.server_address[1]} }}'),
                     ('open.listen(8000, "0.0.0.0")', f'open.listen({public}, "127.0.0.1")'),
                     ('admin.listen(8001, "0.0.0.0")', f'admin.listen({admin}, "127.0.0.1")')):
        assert old in script
        script = script.replace(old, new)
    proxy = run_node(tmp_path, "proxy.mjs", script)
    try:
        wait_for(public)
        wait_for(admin)
        yield public, admin, seen
    finally:
        proxy.kill()
        proxy.wait()
        listmonk.shutdown()


@pytest.fixture
def page(running_page):
    """The running page, with what Listmonk saw so far forgotten."""
    running_page[2].clear()
    return running_page


def ask(port, method, target, headers=(), body=b""):
    """One raw request, so a path goes out exactly as written."""
    with socket.create_connection(("127.0.0.1", port), timeout=5) as caller:
        lines = [f"{method} {target} HTTP/1.1", "Host: lists.lazerhal.dev", "Connection: close",
                 f"Content-Length: {len(body)}", *headers]
        try:
            caller.sendall(("\r\n".join(lines) + "\r\n\r\n").encode() + body)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the page may answer (413) and close before the whole body is sent
        reply = b""
        try:
            while chunk := caller.recv(65536):
                reply += chunk
        except ConnectionResetError:
            pass
    return int(reply.split(b" ", 2)[1])


SUBSCRIBER_PAGES = [
    ("GET", "/"), ("GET", "/health"), ("GET", "/robots.txt"),
    ("POST", "/subscription/form"),
    ("GET", "/subscription/optin/0b3f2a8e-1c2d-4e5f-8a9b-0c1d2e3f4a5b?l=x"),
    ("POST", "/subscription/0b3f2a8e-1c2d-4e5f-8a9b-0c1d2e3f4a5b/1c2d3e4f-5a6b-4c7d-8e9f-0a1b2c3d4e5f"),
    ("GET", "/link/a/b/c"), ("GET", "/campaign/a/b/px.png"),
    ("GET", "/archive"), ("GET", "/archive/latest"), ("GET", "/archive.xml"),
    ("GET", "/public/static/style.css"), ("GET", "/public/custom.css"),
    ("POST", "/api/public/subscription"),
    ("GET", "/api/public/captcha/altcha"), ("GET", "/uploads/logo%20big.png"),
    ("HEAD", "/health"), ("OPTIONS", "/api/public/subscription"),
]

REFUSED = [
    # Shared by every project: the hosted sign-up page and the list of lists show them all
    ("GET", "/subscription/form"), ("HEAD", "/subscription/form"), ("GET", "/api/public/lists"),
    ("GET", "/admin"), ("GET", "/admin/"), ("GET", "/admin/login"), ("POST", "/admin/login"),
    ("GET", "/admin/static/main.js"), ("GET", "/api/settings"), ("GET", "/api/health"),
    ("POST", "/api/tx"), ("POST", "/api/mcp"), ("GET", "/api/subscribers/export"),
    ("POST", "/webhooks/service/ses"), ("GET", "/auth/oidc"),
    ("GET", "//admin"), ("GET", "/subscription/../admin"), ("GET", "/subscription/./x"),
    ("GET", "/subscription/%2e%2e/admin"), ("GET", "/subscription/x%2f..%2f..%2fadmin"),
    ("GET", "/subscription/%252e%252e/admin"), ("GET", "/subscription\\..\\admin"),
    ("GET", "/%61dmin"), ("GET", "/subscription//admin"), ("GET", "/subscriptionx"),
    ("GET", "/api/publicx"), ("GET", "/uploads"), ("GET", "/subscription/%zz"),
    ("GET", "http://lists.lazerhal.dev/admin"), ("PUT", "/api/public/subscription"),
    ("DELETE", "/subscription/a/b"),
]


@pytest.mark.parametrize("method,target", SUBSCRIBER_PAGES)
def test_the_public_port_lets_subscriber_pages_through(page, method, target):
    public, _, seen = page
    assert ask(public, method, target) == 200
    assert seen[-1][:2] == (method, target)


@pytest.mark.parametrize("method,target", REFUSED)
def test_the_public_port_refuses_the_rest_without_asking_listmonk(page, method, target):
    public, _, seen = page
    assert ask(public, method, target) == 404
    assert seen == []


@pytest.mark.parametrize("method,target", REFUSED[:12] + SUBSCRIBER_PAGES[:3])
def test_the_admin_port_lets_everything_through(page, method, target):
    _, admin, seen = page
    assert ask(admin, method, target) == 200
    assert seen[-1][:2] == (method, target)


def test_listmonk_sees_cloudflares_visitor_address_only(page):
    public, admin, seen = page
    assert ask(public, "POST", "/subscription/form",
               ["CF-Connecting-IP: 203.0.113.7", "X-Forwarded-For: 198.51.100.1",
                "X-Real-IP: 198.51.100.2"]) == 200
    headers = {k.lower(): v for k, v in seen[-1][2].items()}
    assert headers["x-forwarded-for"] == "203.0.113.7"
    assert "x-real-ip" not in headers
    assert headers["host"] == "lists.lazerhal.dev"
    # Without Cloudflare (on this PC), the caller's own address
    assert ask(admin, "GET", "/admin", ["X-Forwarded-For: 198.51.100.1"]) == 200
    headers = {k.lower(): v for k, v in seen[-1][2].items()}
    assert headers["x-forwarded-for"] == "127.0.0.1"


def test_headers_named_by_connection_stay_on_their_side(page):
    public, _, seen = page
    assert ask(public, "POST", "/subscription/form", ["Connection: x-hop", "X-Hop: mine",
                                                     "X-Kept: yes"]) == 200
    headers = {k.lower() for k in seen[-1][2]}
    assert "x-hop" not in headers and "x-kept" in headers
    with socket.create_connection(("127.0.0.1", public), timeout=5) as caller:
        caller.sendall(b"GET /subscription/hop HTTP/1.1\r\nHost: lists.lazerhal.dev\r\n"
                       b"Connection: close\r\n\r\n")
        reply = b""
        while chunk := caller.recv(65536):
            reply += chunk
    head = reply.split(b"\r\n\r\n", 1)[0].lower()
    assert head.startswith(b"http/1.1 200") and b"x-secret" not in head


SMUGGLED = b"GET /api/settings HTTP/1.1\r\nHost: listmonk\r\n\r\n"


@pytest.mark.parametrize("framing", [
    # A body on a GET, sent chunked: Node sends no framing for a GET unless told to
    b"Transfer-Encoding: chunked\r\n\r\n" + f"{len(SMUGGLED):x}".encode() + b"\r\n" + SMUGGLED
    + b"\r\n0\r\n\r\n",
    # A length that Connection names, so a careless proxy drops it
    b"Connection: content-length\r\nContent-Length: " + str(len(SMUGGLED)).encode() + b"\r\n\r\n"
    + SMUGGLED,
])
def test_a_body_never_reaches_listmonk_as_a_request_of_its_own(page, framing):
    public, _, seen = page
    with socket.create_connection(("127.0.0.1", public), timeout=5) as caller:
        caller.sendall(b"GET /health HTTP/1.1\r\nHost: lists.lazerhal.dev\r\n" + framing)
        caller.recv(65536)
    time.sleep(0.3)
    assert [path for _, path, _, _ in seen] == ["/health"]
    # and the body arrived framed, as the body of that one request
    assert seen[0][3] == len(SMUGGLED)


def test_an_answer_listmonk_cuts_short_is_cut_short_for_the_caller_too(page):
    _, admin, _ = page
    with socket.create_connection(("127.0.0.1", admin), timeout=5) as caller:
        caller.sendall(b"GET /subscription/broken HTTP/1.1\r\nHost: lists.lazerhal.dev\r\n\r\n")
        reply = b""
        try:
            while chunk := caller.recv(65536):  # ends, rather than waiting for 90 more bytes
                reply += chunk
        except ConnectionResetError:
            pass
    assert reply.startswith(b"HTTP/1.1 200")
    assert len(reply.split(b"\r\n\r\n", 1)[1]) < 100


def test_the_public_port_takes_at_most_a_megabyte(page):
    public, admin, seen = page
    big = b"x" * (1024 * 1024 + 1)
    # The length alone is refused: the body isn't sent, so no reset can swallow the 413
    with socket.create_connection(("127.0.0.1", public), timeout=5) as caller:
        caller.sendall(b"POST /api/public/subscription HTTP/1.1\r\nHost: lists.lazerhal.dev\r\n"
                       b"Content-Length: " + str(len(big)).encode() + b"\r\n\r\n")
        assert caller.recv(65536).startswith(b"HTTP/1.1 413")
    assert seen == []
    assert ask(public, "POST", "/api/public/subscription", body=b"x" * 1000) == 200
    # The admin side takes a large import
    assert ask(admin, "POST", "/api/import/subscribers", body=big) == 200
    assert seen[-1][3] == len(big)


def test_the_public_port_stops_a_large_body_sent_in_chunks(page):
    public, _, seen = page
    with socket.create_connection(("127.0.0.1", public), timeout=5) as caller:
        caller.sendall(b"POST /api/public/subscription HTTP/1.1\r\nHost: lists.lazerhal.dev\r\n"
                       b"Transfer-Encoding: chunked\r\n\r\n")
        status = b""
        try:
            for _ in range(17):  # 17 chunks of 64 KB: just past the limit, then read
                caller.sendall(b"10000\r\n" + b"x" * 0x10000 + b"\r\n")
        except (BrokenPipeError, ConnectionResetError):
            pass
        try:
            while chunk := caller.recv(65536):
                status += chunk
        except ConnectionResetError:
            pass
    assert status.startswith(b"HTTP/1.1 413")
    assert ask(public, "GET", "/health") == 200  # and the page is still up


@pytest.mark.parametrize("side", [0, 1])
def test_a_caller_that_resets_halfway_does_not_stop_the_page(page, side):
    port = page[side]
    for _ in range(3):
        caller = socket.create_connection(("127.0.0.1", port), timeout=5)
        caller.sendall(b"POST /subscription/form HTTP/1.1\r\nHost: lists.lazerhal.dev\r\n"
                       b"Content-Length: 1000\r\n\r\n" + b"x" * 10)
        time.sleep(0.1)
        # A reset, not a goodbye
        caller.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        caller.close()
    time.sleep(0.3)
    assert ask(port, "GET", "/health") == 200


def test_a_listmonk_that_is_down_is_a_502(tmp_path):
    public = free_port()
    script = (FOLDER / "page" / "proxy.mjs").read_text()
    script = script.replace('{ host: "listmonk", port: 9000 }',
                            f'{{ host: "127.0.0.1", port: {free_port()} }}')
    script = script.replace('open.listen(8000, "0.0.0.0")', f'open.listen({public}, "127.0.0.1")')
    script = script.replace('admin.listen(8001, "0.0.0.0")', 'admin.listen(0, "127.0.0.1")')
    proxy = run_node(tmp_path, "proxy.mjs", script)
    try:
        wait_for(public)
        assert ask(public, "GET", "/health") == 502
    finally:
        proxy.kill()
        proxy.wait()


# ── The mail forwarder ────────────────────────────────────────────

def mail_forwarder(tmp_path, smtp_port, listen_port, host="smtp.resend.com", port="465",
                   addresses='["127.0.0.1"]'):
    """forward.mjs, with the name lookup answering `addresses` and pointed at test ports."""
    script = (FOLDER / "mail" / "forward.mjs").read_text()
    for old, new in (("resolver.resolve4(HOST)", f"Promise.resolve({addresses})"),
                     ("port: PORT, allowHalfOpen", f"port: {smtp_port}, allowHalfOpen"),
                     ('server.listen(PORT, "0.0.0.0")', f'server.listen({listen_port}, "127.0.0.1")')):
        assert old in script
        script = script.replace(old, new)
    env = {"PATH": "/usr/bin:/bin", "SMTP_HOST": host, "SMTP_PORT": port}
    return run_node(tmp_path, "forward.mjs", script, env=env)


def test_mail_looks_up_the_real_server_at_public_resolvers_only():
    script = (FOLDER / "mail" / "forward.mjs").read_text()
    assert 'const NAMESERVERS = ["1.1.1.1", "9.9.9.9"];' in script
    assert "resolver.setServers(NAMESERVERS)" in script
    # Docker's lookup (127.0.0.11) would answer with mail itself
    assert "dns.lookup" not in script and "lookup(" not in script


def test_mail_passes_the_bytes_both_ways(tmp_path):
    smtp_port, listen_port = free_port(), free_port()
    got = []
    with socket.socket() as smtp:
        smtp.bind(("127.0.0.1", smtp_port))
        smtp.listen()

        def server():
            while True:  # the first connection is wait_for's knock
                conn, _ = smtp.accept()
                with conn:
                    try:
                        conn.sendall(b"220 smtp.resend.com ESMTP\r\n")  # the server speaks first
                        said = conn.recv(65536)
                    except OSError:
                        continue
                    if said:
                        got.append(said)
                        conn.sendall(b"250 hello\r\n")
        threading.Thread(target=server, daemon=True).start()

        forward = mail_forwarder(tmp_path, smtp_port, listen_port)
        try:
            wait_for(listen_port)
            with socket.create_connection(("127.0.0.1", listen_port), timeout=5) as listmonk:
                assert listmonk.recv(65536) == b"220 smtp.resend.com ESMTP\r\n"
                listmonk.sendall(b"EHLO localhost\r\n")
                assert listmonk.recv(65536) == b"250 hello\r\n"
        finally:
            forward.kill()
            forward.wait()
    assert got == [b"EHLO localhost\r\n"]


def test_mail_tries_the_next_address_when_one_refuses(tmp_path):
    smtp_port, listen_port = free_port(), free_port()
    with socket.socket() as smtp:
        smtp.bind(("127.0.0.1", smtp_port))  # nothing on 127.0.0.2: that one refuses
        smtp.listen()

        def server():
            while True:
                conn, _ = smtp.accept()
                with conn:
                    try:
                        conn.sendall(b"220 smtp.resend.com ESMTP\r\n")
                    except OSError:
                        continue
        threading.Thread(target=server, daemon=True).start()

        forward = mail_forwarder(tmp_path, smtp_port, listen_port,
                                 addresses='["127.0.0.2", "127.0.0.1"]')
        try:
            wait_for(listen_port)
            with socket.create_connection(("127.0.0.1", listen_port), timeout=5) as listmonk:
                assert listmonk.recv(65536) == b"220 smtp.resend.com ESMTP\r\n"
        finally:
            forward.kill()
            forward.wait()


@pytest.mark.parametrize("addresses", ["[]", "[undefined]", '["not an address"]', "null"])
def test_mail_closes_the_connection_when_the_lookup_gives_no_address(tmp_path, addresses):
    smtp_port, listen_port = free_port(), free_port()
    reached = []
    with socket.socket() as smtp:
        smtp.bind(("127.0.0.1", smtp_port))
        smtp.listen()
        smtp.settimeout(0.5)
        forward = mail_forwarder(tmp_path, smtp_port, listen_port, addresses=addresses)
        try:
            wait_for(listen_port)
            with socket.create_connection(("127.0.0.1", listen_port), timeout=5) as listmonk:
                assert listmonk.recv(65536) == b""  # closed, nothing passed on
            try:
                reached.append(smtp.accept())
            except TimeoutError:
                pass
        finally:
            forward.kill()
            forward.wait()
    assert reached == []


@pytest.mark.parametrize("host,port", [("", "465"), ("smtp.resend.com", ""),
                                       ("smtp.resend.com", "8080"), ("127.0.0.1", "465"),
                                       ("smtp resend com", "465"), ("localhost", "25"),
                                       # Not changed to fit: the network alias is the raw value
                                       ("SMTP.resend.com", "465"), (" smtp.resend.com", "465")])
def test_mail_refuses_to_start_without_a_real_server(tmp_path, host, port):
    forward = mail_forwarder(tmp_path, free_port(), free_port(), host=host, port=port)
    try:
        assert forward.wait(timeout=10) == 1
    finally:
        forward.kill()
