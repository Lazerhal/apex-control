"""The Plausible setup in infra/plausible: what must stay true about it, and its connection
forwarder."""
import re
import shutil
import socket
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
import yaml

FOLDER = Path(__file__).resolve().parent.parent / "infra" / "plausible"
COMPOSE = yaml.safe_load((FOLDER / "docker-compose.yml").read_text())
SERVICES = COMPOSE["services"]
CLOSED = {"internal": True,
          "driver_opts": {"com.docker.network.bridge.gateway_mode_ipv4": "isolated"}}


def test_only_reachable_from_this_machine():
    ports = {name: service["ports"] for name, service in SERVICES.items() if "ports" in service}
    assert ports == {"page": ["127.0.0.1:8130:8000"]}
    for service in SERVICES.values():
        assert not {"network_mode", "privileged", "cap_add", "pid", "extra_hosts"} & service.keys()


def test_only_the_page_forwarder_could_reach_the_internet():
    networks = {name: set(service["networks"]) for name, service in SERVICES.items()}
    assert networks == {"page": {"edge", "page"}, "plausible": {"data", "page"},
                        "events_db": {"data"}, "db": {"data"}}
    assert COMPOSE["networks"]["page"] == COMPOSE["networks"]["data"] == CLOSED


def test_containers_are_pinned_and_limited():
    for name, service in SERVICES.items():
        assert re.fullmatch(r"[a-z./-]+@sha256:[0-9a-f]{64}", service["image"]), name
        assert service["cap_drop"] == ["ALL"], name
        assert service["security_opt"] == ["no-new-privileges:true"], name
        assert service["mem_limit"], name
        assert re.fullmatch(r"\d+:\d+", service["user"]), name
    assert SERVICES["plausible"]["image"].startswith("ghcr.io/plausible/community-edition@")
    # ClickHouse kept small: Langfuse's runs on the same PC
    assert SERVICES["events_db"]["mem_limit"] == "1g"


def test_registration_is_invite_only_and_the_address_is_fixed():
    env = SERVICES["plausible"]["environment"]
    # Only the first start, on this PC, may take another address (README step 3)
    assert env["BASE_URL"] == "${SETUP_BASE_URL:-https://plausible.lazerhal.dev}"
    assert env["DISABLE_REGISTRATION"] == "invite_only"
    assert env["HTTP_PORT"] == "8000" and "HTTPS_PORT" not in env  # no Let's Encrypt


def test_no_secrets_in_the_files():
    for service in SERVICES.values():
        for name, value in service.get("environment", {}).items():
            if re.search(r"SECRET|PASSWORD|KEY|DATABASE_URL", name):
                assert re.search(r"\$\{\w+:\?", value), name


def test_clickhouse_stays_small_and_its_default_user_stays_inside():
    config = ET.parse(FOLDER / "clickhouse" / "config.d" / "apex.xml").getroot()
    assert int(config.findtext("max_server_memory_usage")) < 1024 ** 3
    assert config.findtext("listen_host") == "0.0.0.0"
    users = ET.parse(FOLDER / "clickhouse" / "users.d" / "apex.xml").getroot()
    default = users.find("users/default/networks")
    assert default.get("replace") == "replace"
    assert [ip.text for ip in default.findall("ip")] == ["127.0.0.1"]
    assert users.find("users/plausible/password").attrib == {"from_env": "CLICKHOUSE_PASSWORD"}
    assert users.findtext("profiles/default/max_threads") == "1"
    assert SERVICES["events_db"]["environment"]["CLICKHOUSE_SKIP_USER_SETUP"] == "1"


def test_env_files_are_not_committed():
    ignored = subprocess.run(["git", "check-ignore", "-q", str(FOLDER / ".env")],
                             cwd=FOLDER, capture_output=True)
    if ignored.returncode == 128:
        pytest.skip("not a git checkout")
    assert ignored.returncode == 0


# ── The forwarder ─────────────────────────────────────────────────

def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def forwarder(tmp_path, plausible_port, page_port, idle_ms=None):
    """forward.mjs, pointed at test ports."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    script = (FOLDER / "page" / "forward.mjs").read_text()
    backend = 'port: 8000, host: "plausible"'
    assert backend in script and 'listen(8000, "0.0.0.0")' in script
    assert "IDLE_MS = 120_000" in script and "server.maxConnections = MOST_CONNECTIONS" in script
    script = script.replace(backend, f'port: {plausible_port}, host: "127.0.0.1"')
    script = script.replace('listen(8000, "0.0.0.0")', f'listen({page_port}, "127.0.0.1")')
    if idle_ms:
        script = script.replace("IDLE_MS = 120_000", f"IDLE_MS = {idle_ms}")
    (tmp_path / "forward.mjs").write_text(script)
    return subprocess.Popen([node, str(tmp_path / "forward.mjs")])


def connect(port):
    for _ in range(50):
        try:
            return socket.create_connection(("127.0.0.1", port), timeout=5)
        except ConnectionRefusedError:
            time.sleep(0.1)
    pytest.fail("the forwarder did not start")


def test_forward_closes_a_connection_that_stops_talking(tmp_path):
    plausible_port, page_port = free_port(), free_port()
    with socket.socket() as server:
        server.bind(("127.0.0.1", plausible_port))
        server.listen()
        forward = forwarder(tmp_path, plausible_port, page_port, idle_ms=300)
        try:
            with connect(page_port) as visitor:
                started = time.monotonic()
                backend, _ = server.accept()  # the forwarder did reach Plausible
                with backend:
                    # closed by the forwarder's idle timer: not at once, and not by the test's timeout
                    assert visitor.recv(1) == b""
                    waited = time.monotonic() - started
                    assert 0.25 < waited < 4
                    assert backend.recv(1) == b""  # Plausible's side is closed too
        finally:
            forward.kill()
            forward.wait()


def test_forward_delivers_all_of_a_big_answer_before_closing(tmp_path):
    """Plausible closes right after a large answer: every byte still reaches the caller."""
    plausible_port, page_port = free_port(), free_port()
    body = b"x" * (8 * 1024 * 1024)
    with socket.socket() as server:
        server.bind(("127.0.0.1", plausible_port))
        server.listen()

        def answer():
            conn, _ = server.accept()
            conn.recv(65536)
            conn.sendall(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n" + body)
            conn.close()
        threading.Thread(target=answer, daemon=True).start()

        forward = forwarder(tmp_path, plausible_port, page_port)
        try:
            with connect(page_port) as visitor:
                visitor.sendall(b"GET /js/script.js HTTP/1.1\r\nHost: plausible.lazerhal.dev\r\n\r\n")
                time.sleep(0.5)  # let Plausible finish and close before the caller reads
                reply = b""
                while chunk := visitor.recv(1 << 20):
                    reply += chunk
        finally:
            forward.kill()
            forward.wait()
    assert reply.endswith(body)


def test_forward_answers_a_caller_that_closed_its_side(tmp_path):
    """A caller that sends its request and then half-closes still gets the late answer."""
    plausible_port, page_port = free_port(), free_port()
    with socket.socket() as server:
        server.bind(("127.0.0.1", plausible_port))
        server.listen()

        def answer():
            conn, _ = server.accept()
            with conn:
                while conn.recv(65536):  # until the caller's end arrives
                    pass
                time.sleep(0.3)
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        threading.Thread(target=answer, daemon=True).start()

        forward = forwarder(tmp_path, plausible_port, page_port)
        try:
            with connect(page_port) as visitor:
                visitor.sendall(b"GET /js/script.js HTTP/1.1\r\nHost: plausible.lazerhal.dev\r\n\r\n")
                visitor.shutdown(socket.SHUT_WR)
                reply = b""
                while chunk := visitor.recv(65536):
                    reply += chunk
        finally:
            forward.kill()
            forward.wait()
    assert reply.endswith(b"ok")


def test_forward_passes_bytes_on_as_they_are(tmp_path):
    """The headers, CF-Connecting-IP among them, reach Plausible unchanged."""
    plausible_port, page_port = free_port(), free_port()

    got = []
    with socket.socket() as server:
        server.bind(("127.0.0.1", plausible_port))
        server.listen()

        def answer():
            conn, _ = server.accept()
            with conn:
                got.append(conn.recv(65536))
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        threading.Thread(target=answer, daemon=True).start()

        forward = forwarder(tmp_path, plausible_port, page_port)
        try:
            request = (b"POST /api/event HTTP/1.1\r\nHost: plausible.lazerhal.dev\r\n"
                       b"CF-Connecting-IP: 203.0.113.7\r\nContent-Length: 0\r\n\r\n")
            with connect(page_port) as visitor:
                visitor.sendall(request)
                reply = visitor.recv(65536)
        finally:
            forward.kill()
            forward.wait()
    assert got == [request]
    assert reply.endswith(b"ok")
