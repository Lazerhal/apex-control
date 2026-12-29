"""The public pages in infra/site (the homepage and privacy page on lazerhal.dev that the Google
app needs): what must stay true about them, and the server that serves them."""
import http.client
import os
import re
import shutil
import socket
import subprocess
import time
from html.parser import HTMLParser
from pathlib import Path

import pytest
import yaml

from src.integrations import google

ROOT = Path(__file__).resolve().parent.parent
FOLDER = ROOT / "infra" / "site"
PUBLIC = FOLDER / "public"
COMPOSE = yaml.safe_load((FOLDER / "docker-compose.yml").read_text())
SERVICES = COMPOSE["services"]
PAGES = ("index.html", "privacy.html")
# The only other sites the pages may link to
LINKED_SITES = {"developers.google.com", "myaccount.google.com", "telegram.org"}


class Links(HTMLParser):
    """Every link, script, frame and loaded file a page names, as (tag, attribute, value)."""

    def __init__(self):
        super().__init__()
        self.found = []

    def handle_starttag(self, tag, attrs):
        for name, value in attrs:
            if name in {"href", "src", "srcset", "action", "data", "poster"}:
                self.found.append((tag, name, value or ""))
        if tag in {"script", "iframe", "object", "embed", "form", "img"}:
            self.found.append((tag, "", ""))


def links(page: str) -> list[tuple[str, str, str]]:
    parser = Links()
    parser.feed((PUBLIC / page).read_text())
    return parser.found


# ── The container ─────────────────────────────────────────────────

def test_only_reachable_from_this_machine():
    assert list(SERVICES) == ["site"]
    site = SERVICES["site"]
    assert site["ports"] == ["127.0.0.1:8140:8000"]
    assert not {"network_mode", "privileged", "cap_add", "pid", "extra_hosts", "networks"} & site.keys()


def test_container_is_pinned_read_only_and_limited():
    site = SERVICES["site"]
    assert re.fullmatch(r"node@sha256:[0-9a-f]{64}", site["image"])
    # The same image as Plausible's forwarder: one Node image on the PC to keep up to date
    plausible = yaml.safe_load((ROOT / "infra" / "plausible" / "docker-compose.yml").read_text())
    assert site["image"] == plausible["services"]["page"]["image"]
    assert site["cap_drop"] == ["ALL"]
    assert site["security_opt"] == ["no-new-privileges:true"]
    assert site["read_only"] is True
    assert site["user"] == "1000:1000"
    assert site["mem_limit"] and site["pids_limit"]
    assert site["entrypoint"] == ["node", "/site/serve.mjs"]
    assert sorted(site["volumes"]) == ["./public:/site/public:ro", "./serve.mjs:/site/serve.mjs:ro"]
    assert "environment" not in site and "env_file" not in site


# ── The pages ─────────────────────────────────────────────────────

def test_privacy_page_names_every_scope_the_google_login_asks_for():
    """A scope added to the Google helpers must be added to the privacy page too."""
    privacy = (PUBLIC / "privacy.html").read_text()
    asked = set(google.SCOPES + google.OPTIONAL_SCOPES)
    assert asked  # the helpers' scopes were found
    for scope in asked:
        assert f"<code>{scope}</code>" in privacy, scope
    named = set(re.findall(r"https://www\.googleapis\.com/auth/[\w.]+", privacy))
    assert named == asked  # and names none that APEX doesn't ask for


def test_pages_run_no_script_and_load_nothing_from_other_sites():
    for page in PAGES:
        for tag, attribute, value in links(page):
            assert tag not in {"script", "iframe", "object", "embed", "form", "img"}, (page, tag)
            if tag == "link":
                assert value == "/style.css", (page, value)
            elif value.startswith("https://"):
                assert tag == "a", (page, tag, value)
                assert value.split("/")[2] in LINKED_SITES, (page, value)
            else:
                assert value in {"/", "/privacy"}, (page, tag, attribute, value)


def test_homepage_links_to_the_privacy_page_and_back():
    assert ("a", "href", "/privacy") in links("index.html")
    assert ("a", "href", "/") in links("privacy.html")


def test_pages_hold_no_email_address():
    """The pages are public: the contact is the one Google's sign-in screen shows."""
    for name in (*PAGES, "style.css"):
        assert not re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", (PUBLIC / name).read_text()), name


# ── The server ────────────────────────────────────────────────────

def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture(scope="module")
def site():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    port = free_port()
    server = subprocess.Popen([node, str(FOLDER / "serve.mjs")],
                              env={**os.environ, "SITE_PORT": str(port), "SITE_HOST": "127.0.0.1"})
    try:
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except ConnectionRefusedError:
                if server.poll() is not None:
                    pytest.fail("serve.mjs stopped at start")
                time.sleep(0.05)
        else:
            pytest.fail("serve.mjs did not start")
        yield port
    finally:
        server.kill()
        server.wait()


def get(port, path, method="GET"):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, path, headers={"Host": "lazerhal.dev"})
        reply = conn.getresponse()
        return reply.status, {k.lower(): v for k, v in reply.getheaders()}, reply.read()
    finally:
        conn.close()


@pytest.mark.parametrize("path, page", [("/", "index.html"), ("/privacy", "privacy.html"),
                                         ("/privacy?from=google", "privacy.html")])
def test_serves_the_pages(site, path, page):
    status, headers, body = get(site, path)
    assert status == 200
    assert headers["content-type"] == "text/html; charset=utf-8"
    assert body == (PUBLIC / page).read_bytes()
    assert "script-src" not in headers["content-security-policy"]
    assert headers["content-security-policy"].startswith("default-src 'none'; style-src 'self'")
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["x-frame-options"] == "DENY"
    assert "set-cookie" not in headers


def test_serves_the_style_sheet_and_robots(site):
    status, headers, body = get(site, "/style.css")
    assert (status, headers["content-type"]) == (200, "text/css; charset=utf-8")
    assert body == (PUBLIC / "style.css").read_bytes()
    status, headers, body = get(site, "/robots.txt")
    assert (status, body) == (200, b"User-agent: *\nAllow: /\n")


@pytest.mark.parametrize("path, to", [("/privacy/", "/privacy"), ("/privacy.html", "/privacy"),
                                       ("/index.html", "/")])
def test_other_spellings_move_to_one_address(site, path, to):
    status, headers, _ = get(site, path)
    assert (status, headers["location"]) == (301, to)


@pytest.mark.parametrize("path", ["/serve.mjs", "/public/index.html", "/../serve.mjs",
                                  "/%2e%2e/serve.mjs", "/PRIVACY", "/docker-compose.yml", "//"])
def test_nothing_else_is_served(site, path):
    status, headers, body = get(site, path)
    assert status == 404
    assert b"Not found" in body and b"import" not in body
    assert headers["cache-control"] == "no-store"


def test_head_has_no_body_and_other_methods_are_refused(site):
    status, headers, body = get(site, "/privacy", "HEAD")
    assert (status, body) == (200, b"")
    assert int(headers["content-length"]) == (PUBLIC / "privacy.html").stat().st_size
    status, headers, _ = get(site, "/privacy", "POST")
    assert (status, headers["allow"]) == (405, "GET, HEAD")


def test_a_broken_request_is_refused_with_the_same_headers(site):
    with socket.create_connection(("127.0.0.1", site), timeout=5) as conn:
        conn.sendall(b"NOT HTTP AT ALL\r\n\r\n")
        reply = b""
        while chunk := conn.recv(65536):  # the server closes once the whole answer is sent
            reply += chunk
    head, body = reply.split(b"\r\n\r\n", 1)
    lines = head.decode().split("\r\n")
    assert lines[0] == "HTTP/1.1 400 Bad Request"
    headers = {k.lower(): v for k, v in (line.split(": ", 1) for line in lines[1:])}
    assert headers["content-security-policy"].startswith("default-src 'none'; style-src 'self'")
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["x-frame-options"] == "DENY"
    assert headers["connection"] == "close"
    assert body == b"Bad request\n" and int(headers["content-length"]) == len(body)
