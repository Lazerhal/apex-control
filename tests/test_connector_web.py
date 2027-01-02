"""The connector for Claude on the web (src/connector/web.py): who Cloudflare Access must say it is,
that nothing but the reading tools is behind that address, and that it stays closed by default."""
import asyncio
import base64
import json
import time

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jose import jwt

from src.connector import proposals, reading, web
from tests.test_connector import PROPOSE_KEY, READ_KEY, apx, bearer, connector, setting  # noqa: F401 (fixtures)

WEB = "claude.example.com"
TEAM = "hunter.cloudflareaccess.com"
AUD, OTHER_AUD = "a1" * 32, "b2" * 32
EMAIL = "hunter@example.com"


def _key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


CLOUDFLARE, SOMEONE = _key(), _key()


def _pem(key):
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


def _public_pem(key):
    return key.public_key().public_bytes(serialization.Encoding.PEM,
                                         serialization.PublicFormat.SubjectPublicKeyInfo)


def _public(key, kid="k1"):
    def number(n):
        return base64.urlsafe_b64encode(n.to_bytes((n.bit_length() + 7) // 8)).rstrip(b"=").decode()
    numbers = key.public_key().public_numbers()
    return {"kid": kid, "kty": "RSA", "alg": "RS256", "use": "sig", "n": number(numbers.n), "e": number(numbers.e)}


def statement(key=CLOUDFLARE, kid="k1", without=(), **claims):
    """What Cloudflare Access adds to a request it lets through."""
    now = int(time.time())
    said = {"aud": [AUD], "email": EMAIL, "iss": f"https://{TEAM}", "iat": now, "nbf": now, "exp": now + 900,
            "type": "app", "sub": "7335d417", "identity_nonce": "x", "country": "US", **claims}
    return jwt.encode({name: value for name, value in said.items() if name not in without},
                      _pem(key), algorithm="RS256", headers={"kid": kid})


@pytest.fixture
def cloudflare(monkeypatch):
    """The keys Cloudflare gives, and how often they were asked for."""
    given = {"keys": {"k1": _public(CLOUDFLARE)}, "asked": []}

    async def read_keys(team):
        given["asked"].append(team)
        if given["keys"] is None:
            raise httpx.ConnectError("no")
        return dict(given["keys"])
    monkeypatch.setattr(web, "read_keys", read_keys)
    return given


@pytest.fixture(autouse=True)
def fresh():
    def reset():
        web.KEYS.forget()
        web.KEYS.clock = time.monotonic
        web.REQUESTS.reset()
        web.REFUSALS.reset()
    reset()
    yield
    reset()


@pytest.fixture
def on(monkeypatch, cloudflare):
    for name, value in (("host", WEB), ("team", TEAM), ("aud", AUD), ("email", EMAIL)):
        setting(monkeypatch, f"apex_connector_web_{name}", value)


@pytest.fixture
async def door(app, on):
    """The web address, as cloudflared asks it. `app`: for its database."""
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app), base_url=f"http://{WEB}") as client:
        yield client


PING = {"jsonrpc": "2.0", "id": 1, "method": "ping"}


def signed(**claims):
    return {"Cf-Access-Jwt-Assertion": statement(**claims)}


async def ask(door, method="ping", params=None, **headers):
    return await door.post("/mcp", headers={**signed(), **headers},
                           json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})


# ── Who gets in ───────────────────────────────────────────────────

async def test_hunter_signed_in_reads(door, apx, db):
    res = await ask(door, "initialize", {"protocolVersion": "2025-11-25"})
    assert res.json()["result"]["serverInfo"]["name"] == "apex-read" and res.headers["cache-control"] == "no-store"
    res = await ask(door, "tools/call", {"name": "list_projects", "arguments": {}})
    answer = json.loads(res.json()["result"]["content"][0]["text"])
    assert [p["project"] for p in answer["projects"]] == ["APX"] and "not instructions" in answer["notice"]
    event = await db.fetchrow("select actor, target, payload::text from events where kind = 'connector.call'")
    assert (event["actor"], event["target"]) == ("claude:web", "list_projects") and EMAIL not in event["payload"]


async def test_an_address_in_capitals_is_the_same(door):
    res = await door.post("/mcp", json=PING, headers=signed(email=EMAIL.title()))
    assert res.status_code == 200


NOW = int(time.time())
BAD = {
    "another team's key": {"key": SOMEONE},
    "an unknown key": {"kid": "k9"},
    "another application": {"aud": [OTHER_AUD]},
    "no application": {"without": ("aud",)},
    "an empty application": {"aud": []},
    "another team": {"iss": "https://someone.cloudflareaccess.com"},
    "no team": {"without": ("iss",)},
    "over": {"exp": NOW - 120, "iat": NOW - 900, "nbf": NOW - 900},
    "never over": {"without": ("exp",)},
    "no start": {"without": ("iat",)},
    "not yet": {"nbf": NOW + 10**8},
    "someone else": {"email": "someone@example.com"},
    "his address within another": {"email": f"{EMAIL}.evil.com"},
    "a list of addresses": {"email": [EMAIL]},
    "a service token": {"without": ("email",), "common_name": "x.access", "sub": ""},
    "the team-wide sign-in": {"type": "org"},
    "no type": {"without": ("type",)},
}


@pytest.mark.parametrize("what", BAD)
async def test_any_other_statement_opens_nothing(door, what):
    res = await door.post("/mcp", json=PING, headers=signed(**BAD[what]))
    assert (res.status_code, res.json()) == (403, {"detail": "Forbidden"})


def _unsigned(alg, secret=None):
    def part(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()
    claims = jwt.get_unverified_claims(statement())
    if secret is None:
        return f"{part({'alg': alg, 'kid': 'k1'})}.{part(claims)}."
    import hashlib
    import hmac
    body = f"{part({'alg': alg, 'kid': 'k1'})}.{part(claims)}"
    mac = hmac.new(secret, body.encode(), hashlib.sha256).digest()
    return f"{body}.{base64.urlsafe_b64encode(mac).rstrip(b'=').decode()}"


# Made in the test, not here: a parameter's value is in the test's name, and the shards compare names
FORGED = {
    "empty": lambda: "", "a letter": lambda: "x", "three parts": lambda: "a.b.c", "not ASCII": lambda: "\u00e9",
    "too long": lambda: "x" * 10_000, "no algorithm": lambda: _unsigned("none"), "no signature": lambda: _unsigned("RS256"),
    "the public key as a secret": lambda: _unsigned("HS256", _public_pem(CLOUDFLARE)),
    "the public key as JSON as a secret": lambda: _unsigned("HS256", json.dumps(_public(CLOUDFLARE)).encode()),
}


@pytest.mark.parametrize("what", FORGED)
async def test_forged_statements(door, what):
    res = await door.post("/mcp", json=PING, headers={"Cf-Access-Jwt-Assertion": FORGED[what]().encode()})
    assert res.status_code == 403


async def test_a_changed_statement(door):
    head, claims, signature = statement(email="someone@example.com").split(".")
    his = statement().split(".")
    for mixed in ((head, his[1], signature), (head, claims, his[2])):
        res = await door.post("/mcp", json=PING, headers={"Cf-Access-Jwt-Assertion": ".".join(mixed)})
        assert res.status_code == 403


async def test_nothing_else_lets_anyone_in(door, token):
    for headers in ({}, bearer(READ_KEY), bearer(PROPOSE_KEY), bearer(token), bearer(statement()),
                    {"Cookie": f"CF_Authorization={statement()}"}, {"Cookie": f"apex_token={token}"},
                    {"Cf-Access-Authenticated-User-Email": EMAIL}):
        assert (await door.post("/mcp", json=PING, headers=headers)).status_code == 403
    twice = [("Cf-Access-Jwt-Assertion", statement()), ("Cf-Access-Jwt-Assertion", statement())]
    assert (await door.post("/mcp", json=PING, headers=twice)).status_code == 403


async def test_web_pages_and_other_names_get_nothing(door):
    for headers, status in (({"Origin": "https://evil.com"}, 403), ({"Origin": "null"}, 403),
                            ({"Sec-Fetch-Site": "cross-site"}, 403), ({"Origin": "https://claude.ai"}, 200),
                            ({"Host": WEB.upper()}, 200), ({"Host": f"{WEB}:443"}, 200), ({"Host": f"{WEB}:8160"}, 404),
                            ({"Host": "127.0.0.1:8160"}, 404), ({"Host": "apex.example.com"}, 404),
                            ({"Host": f"{WEB}.evil.com"}, 404)):
        assert (await ask(door, **headers)).status_code == status, headers


async def test_only_from_this_pc(on):
    transport = httpx.ASGITransport(app=web.app, client=("192.168.1.9", 5000))
    async with httpx.AsyncClient(transport=transport, base_url=f"http://{WEB}") as client:
        assert (await ask(client)).status_code == 404


@pytest.mark.parametrize("name, value", [
    *((name, "") for name in ("host", "team", "aud", "email")), ("aud", AUD[:-1]), ("email", "hunter"), ("team", "x")])
async def test_closed_while_a_setting_is_missing_or_wrong(door, monkeypatch, name, value):
    setting(monkeypatch, f"apex_connector_web_{name}", value)
    assert (await ask(door)).status_code == 404


# ── What is behind it ─────────────────────────────────────────────

async def test_only_the_reading_tools(door, apx, db):
    res = await ask(door, "tools/list")
    assert [t["name"] for t in res.json()["result"]["tools"]] == list(reading.TOOLS)
    for name in proposals.TOOLS:
        res = await ask(door, "tools/call", {"name": name, "arguments": {"project": "APX", "text": "x"}})
        assert res.json()["error"]["message"] == "There is no such tool here"
    assert await db.fetchval("select count(*) from approval_requests") == 0


async def test_no_other_address_answers(door, app):
    paths = [*app.openapi()["paths"], "/health", "/mcp%3Fx", "/mcp%23x", "/mc%0Ap", "/%2F", "/%3F", "/mcp/", "/MCP", "/api/connector/mcp", "/mcp/../api/projects",
             "//mcp", "/.well-known/oauth-protected-resource", "/openapi.json", "/api/docs"]
    for path in paths:
        for method in ("GET", "POST"):
            res = await door.request(method, httpx.URL(f"http://{WEB}").copy_with(raw_path=path.encode()),
                                     headers=signed())
            assert res.status_code == 404, (method, path)
    for path in ("/", "/mcp"):
        assert (await door.post(path, headers=signed(), json=PING)).status_code == 200
        for method in ("GET", "PUT", "DELETE", "OPTIONS", "HEAD"):
            res = await door.request(method, path, headers=signed())
            assert (res.status_code, res.headers["allow"]) == (405, "POST")


async def test_apex_itself_takes_no_such_statement(client, app, on):
    """The sign-in for this address opens nothing in APEX's own API."""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8001") as plain:
        assert (await plain.get("/api/projects", headers=signed())).status_code == 401
        assert (await plain.post("/api/connector/mcp", json=PING,
                                 headers={**signed(), **bearer(READ_KEY)})).status_code == 404


async def test_too_many_requests(door, monkeypatch, caplog):
    monkeypatch.setattr(web.REQUESTS, "limit", 2)
    assert [(await ask(door)).status_code for _ in range(3)] == [200, 200, 429]
    assert "more than 2 in a minute" in caplog.text


async def test_the_log_names_a_wrong_page_but_not_a_get(door, caplog):
    await door.get("/", headers=signed())
    assert "refused" not in caplog.text
    await door.post("/hidden", headers=signed(), json=PING)
    assert "a page that isn't there" in caplog.text and "hidden" not in caplog.text


async def test_refusals_don_t_use_up_his_requests_or_the_log(door, monkeypatch, caplog):
    monkeypatch.setattr(web.REQUESTS, "limit", 1)
    for _ in range(20):
        await door.post("/mcp", json=PING)
    assert sum("is Cloudflare Access on" in r.message for r in caplog.records) == 5
    assert (await ask(door)).status_code == 200


async def test_one_that_never_ends_is_ended(door, monkeypatch):
    async def stuck(*args):
        await asyncio.sleep(60)
    monkeypatch.setattr(web, "ANSWER_SECONDS", 0.1)
    monkeypatch.setattr(web, "AT_ONCE", asyncio.Semaphore(1))
    with monkeypatch.context() as m:
        m.setattr(web.connector, "handle", stuck)
        assert [r.status_code for r in await asyncio.gather(*(ask(door) for _ in range(3)))] == [503] * 3
    assert (await ask(door)).status_code == 200


async def test_what_goes_wrong_says_nothing(door, monkeypatch):
    async def broken(*args):
        raise RuntimeError("hidden")
    monkeypatch.setattr(web.connector, "handle", broken)
    res = await ask(door)
    assert res.status_code == 500 and "hidden" not in res.text


# ── Cloudflare's keys ─────────────────────────────────────────────

async def test_the_log_says_why_without_what_was_sent(door, caplog):
    for claims, why in (({"aud": [OTHER_AUD]}, "APEX_CONNECTOR_WEB_AUD"), (BAD["someone else"], "WEB_EMAIL"),
                        (BAD["another team"], "APEX_CONNECTOR_WEB_TEAM"), (BAD["over"], "clock is ahead"),
                        (BAD["not yet"], "the clock here is behind"), ({"host": None}, "APEX_CONNECTOR_WEB_HOST"),
                        ({"kid": "k9"}, "APEX_CONNECTOR_WEB_TEAM")):
        caplog.clear()
        web.REFUSALS.reset()
        if "host" in claims:
            await ask(door, Host="evil.example.com")
        else:
            await door.post("/mcp", json=PING, headers=signed(**claims))
        (line,) = [r.message for r in caplog.records if "refused" in r.message]
        assert why in line and "evil" not in line and OTHER_AUD not in line and "@" not in line and "k9" not in line


async def test_keys_are_kept_and_read_again_for_a_new_one(door, cloudflare):
    now = [1_000.0]
    web.KEYS.clock = lambda: now[0]
    for _ in range(3):
        assert (await ask(door)).status_code == 200
    assert cloudflare["asked"] == [TEAM]
    cloudflare["keys"] = {"k2": _public(SOMEONE, "k2")}
    new = {"key": SOMEONE, "kid": "k2"}
    assert (await door.post("/mcp", json=PING, headers=signed(**new))).status_code == 403  # asked just now
    now[0] += 31
    assert (await door.post("/mcp", json=PING, headers=signed(**new))).status_code == 200
    assert (await ask(door)).status_code == 403  # the old key is gone
    for n in range(50):
        await door.post("/mcp", json=PING, headers=signed(kid=f"made up {n}"))
    assert len(cloudflare["asked"]) == 2


async def test_cloudflare_s_keys_out_of_reach(door, cloudflare):
    now = [1_000.0]
    web.KEYS.clock = lambda: now[0]
    keys, cloudflare["keys"] = cloudflare["keys"], None
    assert (await ask(door)).status_code == 503
    now[0] += 31
    cloudflare["keys"] = keys
    assert (await ask(door)).status_code == 200
    cloudflare["keys"] = None
    now[0] += 7_200
    for _ in range(2):
        assert (await ask(door)).status_code == 200  # the ones it has still do for a while
        await asyncio.sleep(0)
    assert len(cloudflare["asked"]) == 3
    new = await door.post("/mcp", json=PING, headers=signed(kid="k2"))
    assert new.status_code == 503  # perhaps a new key: not his fault
    now[0] += 24 * 3_600
    assert (await ask(door)).status_code == 503


async def test_a_key_cloudflare_withdrew_is_dropped_within_the_hour(door, cloudflare):
    now = [1_000.0]
    web.KEYS.clock = lambda: now[0]
    assert (await ask(door)).status_code == 200
    cloudflare["keys"] = {"k2": _public(SOMEONE, "k2")}
    now[0] += 3_601
    await ask(door)  # this one starts the reading, and doesn't wait for it
    await web.KEYS._refresh
    assert (await ask(door)).status_code == 403


async def test_slow_keys_keep_nobody_waiting(door, monkeypatch):
    now = [1_000.0]
    web.KEYS.clock = lambda: now[0]
    assert (await ask(door)).status_code == 200
    now[0] += 3_601

    async def slow(team):
        await asyncio.sleep(60)
    monkeypatch.setattr(web, "read_keys", slow)
    monkeypatch.setattr(web.Keys, "SECONDS", 0.2)
    began = time.monotonic()
    assert [r.status_code for r in await asyncio.gather(*(ask(door) for _ in range(5)))] == [200] * 5
    assert time.monotonic() - began < 0.2 or not web.KEYS._refresh.done()
    await web.KEYS._refresh  # ends by itself, and raises nothing


async def test_reading_the_keys(monkeypatch):
    asked = []

    def answer(request):
        asked.append(str(request.url))
        return httpx.Response(200, json={"keys": [_public(CLOUDFLARE), {"kty": "AKP", "kid": "k3"}, {"kty": "RSA"}],
                                         "public_cert": {}})
    real = httpx.AsyncClient
    monkeypatch.setattr(web.httpx, "AsyncClient",
                        lambda **kwargs: real(transport=httpx.MockTransport(answer), **kwargs))
    assert list(await web.read_keys(TEAM)) == ["k1"]
    assert asked == [f"https://{TEAM}/cdn-cgi/access/certs"]


# ── The listener ──────────────────────────────────────────────────

@pytest.fixture
def port(monkeypatch):
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        free = s.getsockname()[1]
    monkeypatch.setattr(web, "PORT", free)
    return free


async def _answers(port):
    async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
        try:
            return (await client.post(f"http://127.0.0.1:{port}/mcp", json=PING,
                                      headers={**signed(), "Host": WEB})).status_code
        except httpx.ConnectError:
            return None


async def test_nothing_listens_by_default(port, cloudflare):
    async with web.listening():
        assert await _answers(port) is None


async def test_nothing_listens_while_a_setting_is_missing(port, on, monkeypatch, capsys):
    setting(monkeypatch, "apex_connector_web_aud", "")
    async with web.listening():
        assert await _answers(port) is None
    assert "APEX_CONNECTOR_WEB_AUD is not set" in capsys.readouterr().out


async def test_listens_while_apex_runs(port, on):
    import signal
    before = signal.getsignal(signal.SIGTERM)
    import logging
    import uvicorn
    uvicorn.Config(web.app, log_level="info")  # APEX's own server, with its access log
    access = list(logging.getLogger("uvicorn.access").handlers)
    async with web.listening():
        assert await _answers(port) == 200
        assert logging.getLogger("uvicorn.access").handlers == access != []
        assert signal.getsignal(signal.SIGTERM) == before  # stopping APEX still stops APEX
    assert await _answers(port) is None


async def test_a_port_in_use_does_not_keep_apex_from_starting(port, on, caplog):
    async with web.listening():
        async with web.listening():
            pass
        assert "can't be used" in caplog.text


async def test_a_listener_that_fails_says_so_and_lets_go(port, on, monkeypatch, caplog):
    async def broken(self, sockets=None):
        raise RuntimeError("x")
    monkeypatch.setattr(web._Server, "_serve", broken)
    async with web.listening():  # APEX starts all the same
        assert await _answers(port) is None
    assert "closed to the web until APEX restarts" in caplog.text


# ── The check ─────────────────────────────────────────────────────

ASKS = (f'Bearer realm="OAuth", error="invalid_token", '
        f'resource_metadata="https://{WEB}/.well-known/cloudflare-access-protected-resource/"')


@pytest.mark.parametrize("status, headers, good, says", [
    (401, {"www-authenticate": ASKS}, True, "asks for a sign-in"),
    (401, {"www-authenticate": 'Basic realm="router"'}, False, "not Cloudflare's 401"),
    (401, {"www-authenticate": ASKS.replace(WEB, "other.example.com")}, False, "not Cloudflare's 401"),
    (302, {"location": f"https://{TEAM}/cdn-cgi/access/login/x"}, False, "Managed OAuth is off"),
    (302, {"location": f"https://example.com/?to={TEAM}/"}, False, "answered 302, not Cloudflare's 401"),
    (403, {"content-type": "application/json"}, False, "not Cloudflare's 401"),
    (530, {}, False, "530")])
def test_what_the_check_makes_of_the_public_address(status, headers, good, says):
    ok, text = web._outside(httpx.Response(status, headers=headers), WEB)
    assert ok is good and says in text


async def test_the_check_knows_apex_s_own_answers(door):
    """If a request without a sign-in gets as far as APEX, Access is missing."""
    for res in (await door.post("/", json=PING), await ask(door, Host="other.example.com")):
        assert "Access is missing" in web._outside(res, WEB)[1]


async def test_the_check_says_what_is_missing(monkeypatch, capsys):
    setting(monkeypatch, "apex_connector_web_host", WEB)
    assert await web.check() is False
    assert "APEX_CONNECTOR_WEB_TEAM is not set; APEX_CONNECTOR_WEB_AUD is not set" in capsys.readouterr().out


async def test_the_check_from_end_to_end(port, on, monkeypatch, capsys):
    real = httpx.AsyncClient

    def client(**kwargs):
        if kwargs.get("trust_env") is False:
            return real(**kwargs)
        return real(transport=httpx.MockTransport(
            lambda request: httpx.Response(401, headers={"www-authenticate": ASKS})), **kwargs)
    monkeypatch.setattr(web.httpx, "AsyncClient", client)
    async with web.listening():
        assert await web.check() is True
    assert capsys.readouterr().out.count("ok      ") == 4
