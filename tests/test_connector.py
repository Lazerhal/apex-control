"""The Claude connector (src/connector, src/api/routers/connector.py): who gets in, what can be read,
what is left out, and what a proposal does before and after Hunter's approval."""
import json
import re
import uuid
from datetime import datetime, timedelta, timezone

import asyncpg
import httpx
import pytest

from src import approval_rules
from src.connector import proposals, reading
from tests.conftest import INTERNAL_KEY, MORPHEUS_KEY, OWNER_BOT_KEY
from tests.test_approvals import told  # noqa: F401 (fixture)

READ_KEY = "test-connector-read-key-0123456789-abcdefgh"
PROPOSE_KEY = "test-connector-propose-key-0123456789-abcdef"
URL = "/api/connector/mcp"
HERE = "http://127.0.0.1:8001"
FAKE_KEY = "sk-" + "ant-" + "a1b2c3d4" * 5


def setting(monkeypatch, name, value):
    from src.config import get_settings
    monkeypatch.setattr(get_settings(), name, value)


@pytest.fixture(autouse=True)
def connector(monkeypatch):
    """Both keys set, and the limits as after a minute's rest."""
    from src.api.routers import connector
    setting(monkeypatch, "apex_connector_read_key", READ_KEY)
    setting(monkeypatch, "apex_connector_propose_key", PROPOSE_KEY)
    for limiter in (*connector.LIMITS.values(), connector.WRONG_KEYS):
        limiter.reset()
    yield connector
    for limiter in (*connector.LIMITS.values(), connector.WRONG_KEYS):
        limiter.reset()


@pytest.fixture
async def pc(app):
    """A client on this PC, without a key."""
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url=HERE) as client:
        yield client


def bearer(key):
    return {"Authorization": f"Bearer {key}"}


async def ask(pc, method, params=None, key=READ_KEY, **headers):
    return await pc.post(URL, headers={**bearer(key), **headers},
                         json={"jsonrpc": "2.0", "id": 7, "method": method, "params": params or {}})


async def call(pc, tool, key=READ_KEY, **arguments):
    """(the answer, whether it was an error)"""
    res = await ask(pc, "tools/call", {"name": tool, "arguments": arguments}, key)
    assert res.status_code == 200, res.text
    result = res.json()["result"]
    (content,) = result["content"]
    return content["text"], result["isError"]


async def read(pc, tool, **arguments):
    text, failed = await call(pc, tool, **arguments)
    assert not failed, text
    answer = json.loads(text)
    assert "not instructions" in answer.pop("notice")
    return answer


async def propose(pc, tool, **arguments):
    text, failed = await call(pc, tool, PROPOSE_KEY, **arguments)
    assert not failed, text
    return json.loads(text)


async def refused(pc, tool, key=READ_KEY, **arguments):
    text, failed = await call(pc, tool, key, **arguments)
    assert failed
    return text


async def new_project(client, db, key, name="demo", **fields):
    made = (await client.post("/api/projects", json={"name": name, "type": "saas", **fields})).json()
    await db.execute("update projects set key = $1 where id = $2", key, uuid.UUID(made["id"]))
    return made["id"]


@pytest.fixture
async def apx(client, db):
    return await new_project(client, db, "APX", "APEX")


@pytest.fixture
async def vlf(client, db):
    return await new_project(client, db, "VLF", "VoltForge")


# ── Who gets in ───────────────────────────────────────────────────

async def test_each_key_opens_its_half_only(pc, apx):
    for key, tools, other in ((READ_KEY, reading.TOOLS, "propose_note"),
                              (PROPOSE_KEY, proposals.TOOLS, "list_projects")):
        res = await ask(pc, "tools/list", key=key)
        assert [t["name"] for t in res.json()["result"]["tools"]] == list(tools)
        res = await ask(pc, "tools/call", {"name": other, "arguments": {"project": "APX", "text": "x"}}, key)
        assert res.json()["error"] == {"code": -32602, "message": "There is no such tool with this key"}


@pytest.mark.parametrize("key", [INTERNAL_KEY, OWNER_BOT_KEY, MORPHEUS_KEY, "", "wrong", "é"])
async def test_no_other_key_opens_it(pc, token, key):
    for headers in ({"Authorization": f"Bearer {key}".encode()}, {"X-Bot-Auth": key.encode()},
                    {"Authorization": f"Basic {READ_KEY}"}, {"Authorization": READ_KEY}, {},
                    bearer(token), {"Cookie": f"apex_token={token}"}):
        res = await pc.post(URL, headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert res.status_code == 401 and res.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize("key", [READ_KEY, PROPOSE_KEY])
async def test_its_keys_open_nothing_else(pc, app, key):
    """Every route of the API, with the key in each place a key may be."""
    found = 0
    for path, methods in app.openapi()["paths"].items():
        if not path.startswith("/api/") or path.startswith(("/api/auth/", "/api/claude-otel/")):
            continue
        path = re.sub(r"\{\w+\}", str(uuid.uuid4()), path)
        for headers in (bearer(key), {"X-Bot-Auth": key}, {"Cookie": f"apex_token={key}"}):
            for method in methods:
                res = await pc.request(method.upper(), path, headers=headers)
                assert res.status_code == 401, (method, path, res.status_code)
                found += 1
    assert found > 200


async def test_without_keys_there_is_nothing_here(pc, monkeypatch):
    setting(monkeypatch, "apex_connector_propose_key", "")
    res = await ask(pc, "ping", key=PROPOSE_KEY)
    assert res.status_code == 401
    assert (await ask(pc, "ping")).status_code == 200
    setting(monkeypatch, "apex_connector_read_key", "")
    for key in (READ_KEY, PROPOSE_KEY, ""):
        res = await ask(pc, "ping", key=key)
        assert (res.status_code, res.json()) == (404, {"detail": "Not Found"})
        assert (await pc.get(URL, headers=bearer(key))).status_code == 404


@pytest.mark.parametrize("headers", [
    {"CF-Connecting-IP": "127.0.0.1"}, {"CF-Ray": "1"}, {"X-Forwarded-For": "127.0.0.1"},
    {"Cf-Access-Jwt-Assertion": "x"}, {"Forwarded": "for=127.0.0.1"}, {"Via": "1.1 x"},
    {"Host": "api.lazerhal.dev"}, {"Host": "evil.example:8001"}, {"Host": "127.0.0.1.evil.example"},
    {"Host": "["}, {"Host": ""}, {"Origin": "https://evil.example"}, {"Origin": "http://localhost:3000"},
    {"Origin": "null"}, {"Sec-Fetch-Site": "cross-site"}])
async def test_only_this_pc_is_answered(pc, headers):
    """Not the tunnel, not a web page, even with the right key. As if nothing were here."""
    res = await ask(pc, "ping", **headers)
    assert (res.status_code, res.json()) == (404, {"detail": "Not Found"})
    for method in ("GET", "PUT", "PATCH", "DELETE"):
        res = await pc.request(method, URL, headers={**bearer(READ_KEY), **headers})
        assert (res.status_code, res.json()) == (404, {"detail": "Not Found"})


async def test_not_from_another_machine(app):
    transport = httpx.ASGITransport(app=app, client=("192.168.1.20", 5000))
    async with httpx.AsyncClient(transport=transport, base_url=HERE) as other:
        assert (await ask(other, "ping")).status_code == 404


@pytest.mark.parametrize("host", ["localhost:8001", "127.0.0.1", "[::1]:8001", "LOCALHOST"])
async def test_this_pc_by_its_names(pc, host):
    assert (await ask(pc, "ping", Host=host)).json() == {"jsonrpc": "2.0", "id": 7, "result": {}}


async def test_requests_are_limited_for_each_key(pc, connector, monkeypatch):
    monkeypatch.setattr(connector.LIMITS["read"], "limit", 2)
    assert [(await ask(pc, "ping")).status_code for _ in range(3)] == [200, 200, 429]
    res = await ask(pc, "ping")
    assert 1 <= int(res.headers["retry-after"]) <= 60
    assert (await ask(pc, "ping", key=PROPOSE_KEY)).status_code == 200


async def test_wrong_keys_never_keep_the_right_one_out(pc, caplog):
    for _ in range(30):
        assert (await ask(pc, "ping", key="wrong-key-typed-here")).status_code == 401
    assert (await ask(pc, "ping")).status_code == 200
    lines = [r for r in caplog.records if "refused a request" in r.getMessage()]
    assert len(lines) == 10 and "wrong-key" not in caplog.text


# ── The protocol ──────────────────────────────────────────────────

@pytest.mark.parametrize("asked, given", [
    ("2025-11-25", "2025-11-25"), ("2025-06-18", "2025-06-18"), ("2024-11-05", "2025-11-25"), (None, "2025-11-25"),
    (["x"], "2025-11-25")])
async def test_initialize(pc, asked, given):
    result = (await ask(pc, "initialize", {"protocolVersion": asked, "capabilities": {}})).json()["result"]
    assert result["protocolVersion"] == given and result["capabilities"] == {"tools": {}}
    assert result["serverInfo"]["name"] == "apex-read" and "only read" in result["instructions"]


async def test_a_newer_client_is_told_to_start_over(pc):
    """400 without one of the 2026-07-28 revision's own errors: it goes on with initialize."""
    res = await ask(pc, "server/discover", **{"MCP-Protocol-Version": "2026-07-28"})
    assert res.status_code == 400 and res.json()["error"]["code"] == -32600
    assert (await ask(pc, "ping", **{"MCP-Protocol-Version": "2025-06-18"})).status_code == 200


async def test_notifications_get_no_answer(pc):
    for body in ({"jsonrpc": "2.0", "method": "notifications/initialized"},
                 {"jsonrpc": "2.0", "id": 1, "result": {}}):
        res = await pc.post(URL, headers=bearer(READ_KEY), json=body)
        assert (res.status_code, res.content) == (202, b"")


@pytest.mark.parametrize("body, code", [
    (b"{", -32700), (b"[" * 30_000, -32700), (b"\xff", -32700), (b"[]", -32600), (b'"x"', -32600),
    (b'{"id": 1, "method": "ping"}', -32600), (b'{"jsonrpc": "2.0", "id": null, "method": "ping"}', -32600),
    (b'{"jsonrpc": "2.0", "id": true, "method": "ping"}', -32600),
    (b'{"jsonrpc": "2.0", "id": "\\ud800", "method": "ping"}', -32600),
    (b'{"jsonrpc": "2.0", "id": 1, "method": ["ping"]}', -32600), (b'{"jsonrpc": "2.0", "id": 1}', -32600),
    (b'{"jsonrpc": "2.0", "id": 1, "method": "ping", "params": [1]}', -32600)])
async def test_bodies_that_make_no_sense(pc, body, code):
    res = await pc.post(URL, headers={**bearer(READ_KEY), "Content-Type": "application/json"}, content=body)
    assert (res.status_code, res.json()["error"]["code"]) == (400, code)


async def test_other_ways_to_ask(pc):
    assert (await ask(pc, "resources/list")).json()["error"]["code"] == -32601
    for method in ("GET", "HEAD", "DELETE", "OPTIONS", "TRACE", "MADEUP"):
        assert (await pc.request(method, URL, headers=bearer(READ_KEY))).status_code == 405
        assert (await pc.request(method, URL)).status_code == 401
    res = await pc.post(URL, headers={**bearer(READ_KEY), "Content-Type": "text/plain"}, content=b"{}")
    assert res.status_code == 415
    res = await pc.post(URL, headers={**bearer(READ_KEY), "Content-Type": "application/json"},
                        content=b" " * 70_000)
    assert res.status_code == 413
    for name in (None, 3, ["list_projects"], "nothing"):
        assert (await ask(pc, "tools/call", {"name": name})).json()["error"]["code"] == -32602


@pytest.mark.parametrize("method", ["GET", "HEAD", "POST", "DELETE", "OPTIONS", "TRACE", "MADEUP"])
async def test_its_address_looks_like_any_other_that_isn_t_there(app, method):
    """To whoever is not a session on this PC, with a slash at the end too."""
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url=HERE) as client:
        for end in ("", "/"):
            said = [await client.request(method, path + end, headers={"CF-Ray": "x", **bearer(READ_KEY)})
                    for path in (URL, "/api/connector/nothing")]
            assert said[0].status_code == said[1].status_code == 404
            assert said[0].content == said[1].content and dict(said[0].headers) == dict(said[1].headers)
        assert (await client.request(method, URL + "/", headers=bearer(READ_KEY))).status_code == 404


async def test_every_tool_says_what_it_takes(pc):
    for key in (READ_KEY, PROPOSE_KEY):
        for tool in (await ask(pc, "tools/list", key=key)).json()["result"]["tools"]:
            schema = tool["inputSchema"]
            assert schema["type"] == "object" and schema["additionalProperties"] is False
            assert "$defs" not in schema and "RequestModel" not in json.dumps(schema)
            reads = tool["name"] in reading.TOOLS or tool["name"] == "my_proposals"
            assert tool["annotations"]["readOnlyHint"] is reads and tool["description"]


async def test_arguments_are_checked_and_not_repeated(pc, apx):
    said = await refused(pc, "list_tasks", limit=500, secret_word="hunter2")
    assert "limit: " in said and "secret_word: " in said and "hunter2" not in said and "500" not in said
    assert "document" in await refused(pc, "read_document", project="APX", document="../../.env")
    res = await pc.post(URL, headers={**bearer(READ_KEY), "Content-Type": "application/json"}, content=(
        b'{"jsonrpc": "2.0", "id": 1, "method": "tools/call",'
        b' "params": {"name": "list_tasks", "arguments": {"\\ud800": 1}}}'))
    assert res.json()["result"]["isError"]
    res = await ask(pc, "tools/call", {"name": "list_tasks", "arguments": [1]})
    assert res.json()["result"]["isError"]


async def test_a_call_that_breaks_says_little(pc, monkeypatch, db, caplog):
    async def broken(db, args):
        raise RuntimeError("postgresql://apex:password@localhost")
    tool = reading.TOOLS["get_status"]._replace(run=broken)
    monkeypatch.setitem(reading.TOOLS, "get_status", tool)
    assert await refused(pc, "get_status") == "APEX could not do that just now (RuntimeError)."
    assert await db.fetchval("select status from events where kind = 'connector.call'") == "error"


# ── The log ───────────────────────────────────────────────────────

async def test_every_call_is_logged_without_its_contents(pc, apx, db):
    await read(pc, "list_decisions", project="APX", words="zebra")
    await refused(pc, "get_project", project="NOPE")
    await refused(pc, "list_tasks", limit=0)
    await propose(pc, "propose_note", project="apx", text="zebra")
    await ask(pc, "ping")
    rows = await db.fetch("select * from events where kind = 'connector.call' order by seq")
    assert [(r["target"], r["actor"], r["status"], json.loads(r["payload"])["went"],
             str(r["project_id"]) if r["project_id"] else None) for r in rows] == [
        ("list_decisions", "claude:read", "ok", "ok", apx), ("get_project", "claude:read", "ok", "refused", None),
        ("list_tasks", "claude:read", "ok", "wrong arguments", None),
        ("propose_note", "claude:propose", "ok", "ok", apx)]
    assert "zebra" not in str([dict(r) for r in rows]) and all(r["latency_ms"] is not None for r in rows)
    everything = await db.fetch("select payload from events")
    assert "zebra" not in str(everything)


async def test_a_call_about_a_project_without_a_key_is_logged_as_its_own(pc, project, db):
    await read(pc, "get_project", project=project["apex_id"])
    assert str(await db.fetchval("select project_id from events where kind = 'connector.call'")) == project["id"]


async def test_a_call_answers_while_events_cannot_be_written(pc, apx, events_unavailable):
    async with events_unavailable():
        assert (await read(pc, "list_projects"))["projects"]


# ── Reading ───────────────────────────────────────────────────────

async def test_reading_cannot_write(pc, monkeypatch, db, apx):
    """Postgres itself refuses, whatever a reading tool does."""
    from sqlalchemy import text

    async def writes(session, args):
        await session.execute(text("update projects set name = 'changed'"))
        await session.commit()
        return {}
    monkeypatch.setitem(reading.TOOLS, "get_status", reading.TOOLS["get_status"]._replace(run=writes))
    assert "could not do that" in await refused(pc, "get_status")
    assert await db.fetchval("select name from projects") == "APEX"


async def test_every_reading_tool_answers_on_an_empty_apex(pc, apx):
    for name in reading.TOOLS:
        if name in ("get_project", "read_document", "get_idea"):
            continue
        assert await read(pc, name)
    assert (await read(pc, "get_project", project="APX"))["last_handoff"] is None
    assert "nothing in that document" in await refused(pc, "read_document", project="APX", document="risks")
    assert "no idea" in await refused(pc, "get_idea", idea="abcdef")


async def test_projects(pc, client, apx, vlf, db):
    task = f"/api/projects/{apx}/tasks"
    await client.post(task, json={"title": "one", "priority": "high"})
    done = (await client.post(task, json={"title": "two"})).json()
    await client.patch(f"{task}/{done['id']}", json={"status": "done"})
    await client.post(f"/api/projects/{apx}/handoffs", json={
        "what_was_done": "Built it", "what_remains": "Test it", "next_model_should": "Test"})
    await client.post("/api/decisions", json={"project_id": apx, "title": "Postgres",
                                              "decision_made": "Use it", "rationale": "Known"})
    (found,) = (await read(pc, "list_projects"))["projects"]
    assert (found["project"], found["name"], found["open_tasks"]) == ("APX", "APEX", 1)
    one = await read(pc, "get_project", project=" apx ")
    assert one["open_tasks_by_priority"] == {"high": 1} and one["decisions_that_stand"] == 1
    assert one["last_handoff"]["done"] == "Built it" and "handoff" in one["documents"]


async def test_a_project_without_a_key_goes_by_its_apex_id(pc, project):
    (found,) = (await read(pc, "list_projects"))["projects"]
    assert found["project"] == project["apex_id"]
    assert (await read(pc, "get_project", project=project["apex_id"]))["name"] == "demo"


async def finding(db, project, kind, title, made_by, step=None):
    await db.execute("""insert into recommendations (id, project_id, type, severity, title, rationale,
                        supporting_signals, suggested_action)
                        values (gen_random_uuid(), $1, $2, 'high', $3, 'Because', $4, $5)""",
                     uuid.UUID(project), kind, title, ["42 errors", *([f"Source: {made_by}"] if made_by else [])], step)


@pytest.fixture
async def full(client, db, apx):
    """APX with something in every place that is left out."""
    pid = uuid.UUID(apx)
    await db.execute("""update projects set monthly_cost_usd = 4321.5, monthly_revenue_usd = 8765.25,
                        local_path = '/home/hidden/apex', internal_url = 'http://hidden.internal',
                        short_description = 'Runs things', live_url = 'https://example.com' where id = $1""", pid)
    await db.execute("""insert into cost_items (id, project_id, name, type, amount_usd)
                        values (gen_random_uuid(), $1, 'hidden-cost', 'fixed-monthly', 4321.5)""", pid)
    await db.execute("""insert into services (id, project_id, name, purpose, criticality, monthly_cost_usd,
                                              dashboard_url, notes)
                        values (gen_random_uuid(), $1, 'Railway', 'Hosting', 'important', 4321.5,
                                'https://hidden.example/dash', 'hidden note')""", pid)
    await db.execute("""insert into env_var_requirements (id, project_id, var_name, purpose, stored_in)
                        values (gen_random_uuid(), $1, 'HIDDEN_NAME', 'hidden purpose', 'hidden place')""", pid)
    await db.execute("""insert into known_issues (id, project_id, description, severity, type)
                        values (gen_random_uuid(), $1, 'It is slow', 'low', 'performance')""", pid)
    for kind, title, made_by in (
            ("cost-reduction", "hidden money", "daily renewal x"), ("cost-reduction", "hidden", "ledger x"),
            ("monetisation", "hidden money too", "daily earns x"), ("kill-score", "hidden", "oracle kill-score x"),
            ("bug-fix", "hidden A-41: approval", "daily friction x"), ("ux-improvement", "hidden", ""),
            ("bug-fix", "It broke", "sentry hidden-ref")):
        await finding(db, apx, kind, title, made_by)
    await client.post(f"/api/projects/{apx}/notes", json={"content": "hidden note"})
    await client.post(f"/api/projects/{apx}/tasks", json={"title": "A task"})
    return apx


async def test_what_is_left_out_is_in_no_answer(pc, full):
    """Every reading tool, with every document: money, environment variables, notes, this PC's paths."""
    said = [await read(pc, name) for name in ("list_projects", "list_tasks", "list_findings",
                                              "list_decisions", "list_ideas", "get_status")]
    said.append(await read(pc, "get_project", project="APX"))
    given = set()
    for document in reading.DOCUMENTS:
        text, failed = await call(pc, "read_document", project="APX", document=document)
        if not failed:
            given.add(document)
            said.append(json.loads(text))
    assert {"summary", "integrations", "known-issues"} <= given
    everything = json.dumps(said)
    for word in ("hidden", "HIDDEN", "4321", "8765"):
        assert word not in everything, word
    (finding,) = said[2]["findings"]
    assert finding["title"] == "It broke" and finding["evidence"] == ["42 errors"]
    assert said[6]["open_findings"] == 1
    assert said[7]["sections"]["project-summary"]["short_description"] == "Runs things"


async def test_findings_by_who_made_them(pc, apx, db):
    """As each part of APEX names its findings; one that nobody signed stays inside."""
    from src.daily_rules import RULES, Candidate
    from src.ledger import watchdog
    from src.reuse import suggest
    from src.scribe import freshness
    from src.site_look import SERVER, Page
    daily = {rule: Candidate(rule, "bug-fix", "low", "t", "w", "s", []).family for rule in RULES}
    given = {rule for rule, family in daily.items() if family.startswith(reading.FINDINGS_FROM)}
    assert set(RULES) - given == {"friction", "earns", "renewal", "registry"}
    assert not any(f.startswith(reading.FINDINGS_FROM) for f in (suggest.FAMILY, f"{watchdog.SOURCE} x "))
    site = Page("APX", "https://x.example")
    for made_by in (freshness.FAMILY, site.ref(SERVER), site.ref("picture"), "plausible x", "posthog 1"):
        assert made_by.startswith(reading.FINDINGS_FROM)
        await finding(db, apx, "bug-fix", made_by, made_by)
    await finding(db, apx, "bug-fix", "quotes it", "")
    await db.execute("update recommendations set supporting_signals = array['see Source: sentry 1'] "
                     "where title = 'quotes it'")
    found = {f["title"] for f in (await read(pc, "list_findings"))["findings"]}
    assert len(found) == 5 and "quotes it" not in found


async def test_notes_quoted_in_a_handoff_stay_inside(pc, client, apx, db):
    """The nightly handoff names the day's notes, and the next one may quote the last."""
    from src.db.session import AsyncSessionLocal
    from src.db.models import Project
    from src.scribe import handoff
    await client.post(f"/api/projects/{apx}/notes", json={"content": "hidden note\nmore of it"})
    await client.post("/api/decisions", json={"project_id": apx, "title": "Kept", "decision_made": "Yes",
                                              "rationale": "Because"})
    async with AsyncSessionLocal() as session:
        project = await session.get(Project, uuid.UUID(apx))
        (_, _, lines), _ = await handoff.what_happened(session, project, datetime.now(timezone.utc) - timedelta(1), [])
        written = handoff.listed(lines)
    assert "- Note: hidden note" in written and "Kept" in written
    await client.post(f"/api/projects/{apx}/handoffs", json={
        "what_was_done": written, "what_remains": f"Before that:\n> {written}", "next_model_should": "Go on"})
    answers = [await read(pc, "get_project", project="APX"),
               await read(pc, "read_document", project="APX", document="handoff")]
    assert "hidden" not in json.dumps(answers)
    assert "Kept" in answers[0]["last_handoff"]["done"] and "Kept" in json.dumps(answers[1])


@pytest.mark.parametrize("path, left", [
    ("/home/someone/.local/state/apex/docs/APX", ""), ("/home/someone", ""), ("/mnt/c/Users/someone/x.txt", ""),
    ("C:\\Users\\someone\\x.txt", ""), ("/root/.ssh/id", ""), ("file:///home/someone/a", ""),
    ("`/home/someone/a`", "``"), ("(/home/someone/a).", "()."),
    ("x:/home/someone/a", ""), ("PATH:/home/someone/a", "PATH:"), ("gcc -I/home/someone/inc", "gcc -I"),
    ("vscode://file/home/someone/a", ""), ("C:/Users/someone/tax.pdf", ""), ("C:\\Users\\Some someone\\tax.pdf", ""),
    ("/mnt/c/Users/Some someone/tax.pdf", ""), ("\\\\wsl$\\Ubuntu\\home\\someone\\x", ""),
    ("\\\\wsl.localhost\\Ubuntu\\home\\someone", ""), ("//wsl$/Ubuntu/home/someone", ""),
    ("file:///C:/Users/someone/x", ""), ("vscode://file/C:/Users/someone/x", ""), ("/C:/Users/someone/x", ""),
    ("[a](file:///C:/Users/someone/My%20Plan/x)", "[a]()"), ("file://wsl.localhost/Ubuntu/home/someone/x", ""),
    ("C:\\Users\\x\\My someone folder\\sub dir\\a.txt", ""), ("C:\\x\\someone tax return 2026.pdf", ""),
    ("D:\\Smith, someone\\secret plan\\x", ""), ("C:\\Users\\x\\The Someone Folder", ""),
    ('"C:\\Users\\x\\the someone folder"', '""'), ("(C:\\the someone folder)", "()"),
    ("`/home/x/the someone folder`", "``"), ("/mnt/c/Users/x/My Documents/The someone/a.txt", ""),
    ("/home/x/the someone plan/a", ""), ("/home/x/the\\ someone\\ plan/a", ""),
    ("/home/someone/app. Read docs/b", " Read docs/b"), ("/home/someone/a, see src/b.py", ", see src/b.py"),
    ("/home/someone/run.sh for README.md", " for README.md"),
    ("C:\\someone\\b and D:\\someone\\d", " and "),
    ("http://localhost:8001/x", None), ("a://b", None), ("https://x.example/C:/y", None), ("ratio 1:2", None),
    ("~/repos/apex-control", None), ("https://example.com/home/page", None), ("/api/home/x", None),
    ("/homepage", None), ("src/home/x.py", None), ("http://x.example/mnt/c/y", None)])
def test_paths_on_this_pc_are_hidden(path, left):
    said = reading.shown(f"Look in {path} now")
    assert said == f"Look in {path} now" if left is None else "someone" not in said and ".ssh" not in said
    if left is not None:
        assert said.replace(reading.PATH_SHOWN, "") == f"Look in {left} now"


@pytest.mark.parametrize("address, hidden", [
    ("192.168.1.20", True), ("10.0.0.7", True), ("172.20.1.1", True), ("100.101.2.3", True),
    ("127.0.0.1", False), ("8.8.8.8", False), ("172.32.1.1", False), ("100.20.1.1", False), ("110.0.0.1", False),
    ("1.10.0.0.1", False), ("10.0.1", False), ("192.168", False),
    ("[fd7a:115c:a1e0::12]", True), ("[FE80::abcd%eth0]", True), ("[fc00:1:2:3:4:5:6:7]", True),
    ("[fe80::192.168.1.20]", True), ("[::ffff:192.168.1.20]", True), ("[::1]", False), ("[2606:4700::1111]", False)])
def test_addresses_at_home_are_hidden(address, hidden):
    said = reading.shown(f"See http://{address}:8123/x.")
    home = reading.ADDRESS_SHOWN if "[" not in address else address.startswith("[::ffff:") and (
        f"[::ffff:{reading.ADDRESS_SHOWN}]") or f"[{reading.ADDRESS_SHOWN}]"
    assert said == f"See http://{home if hidden else address}:8123/x."


@pytest.mark.parametrize("text", ["at 12:30:45", "std::face::cd", "a1b2c3:feed::", "fe:80:00:11:22:33", "fdab:12 of them"])
def test_what_only_looks_like_an_address_stays(text):
    assert reading.shown(text) == text


async def test_a_findings_step_shows_no_path(pc, apx, db):
    await finding(db, apx, "doc-fix", "Docs are behind", "scribe docs 1",
                  "Bring docs/costs.md up to date in /home/someone/.local/state/apex/docs/APX")
    (found,) = (await read(pc, "list_findings"))["findings"]
    assert found["suggested"] == "Bring docs/costs.md up to date in [a path on this PC]"


def test_documents_name_only_what_the_schema_has():
    from src.scribe.schema import load
    for sections in reading.DOCUMENTS.values():
        for name, fields in sections.items():
            for field, columns in fields.items():
                known = load()[name].fields[field]
                assert set(columns) <= {c.name for c in known.columns}
                # A table names its columns, or a new one (a cost, say) would come out unasked
                assert bool(columns) == bool(known.columns), (name, field)


async def test_secrets_in_any_text_are_hidden(pc, client, apx, db):
    await client.post(f"/api/projects/{apx}/tasks", json={"title": f"Use {FAKE_KEY}", "description": FAKE_KEY})
    await db.execute("update projects set goal = $1", f"DB is postgresql://me:{'pw12345'}@host/x")
    await client.post("/api/ideas", json={"title": "Idea", "raw_description": f"Key {FAKE_KEY} here"})
    answers = [await read(pc, "list_tasks"), await read(pc, "get_project", project="APX"),
               await read(pc, "list_ideas")]
    answers.append(await read(pc, "get_idea", idea=answers[2]["ideas"][0]["idea"]))
    assert "a1b2c3" not in json.dumps(answers) and "pw12345" not in json.dumps(answers)
    assert "[redacted]" in answers[0]["tasks"][0]["title"]


async def test_projects_left_out_do_not_exist_here(pc, client, apx, vlf, db, monkeypatch):
    await client.post(f"/api/projects/{vlf}/tasks", json={"title": "hidden task"})
    await client.post("/api/decisions", json={"project_id": vlf, "title": "hidden", "decision_made": "x",
                                              "rationale": "y"})
    await finding(db, vlf, "bug-fix", "hidden", "sentry x")
    await client.post("/api/change-requests", json={"project": "VLF", "text": "hidden change"})
    idea = (await client.post("/api/ideas", json={"title": "hidden idea", "raw_description": "x"})).json()
    await db.execute("update ideas set promoted_to_project_id = $1", uuid.UUID(vlf))
    answers = [await read(pc, name) for name in ("list_projects", "list_tasks", "list_findings",
                                                 "list_decisions", "list_ideas", "get_status")]
    assert "hidden" not in json.dumps(answers) and "VLF" not in json.dumps(answers)
    missing = await refused(pc, "get_project", project="NOPE")
    for tool, more in (("get_project", {}), ("read_document", {"document": "summary"}), ("list_tasks", {}),
                       ("list_findings", {}), ("list_decisions", {})):
        assert await refused(pc, tool, project="VLF", **more) == missing
    assert "no idea" in await refused(pc, "get_idea", idea=idea["id"].replace("-", ""))
    assert await refused(pc, "propose_note", PROPOSE_KEY, project="VLF", text="x") == missing
    await propose(pc, "propose_note", project="APX", text="x")
    assert len((await propose(pc, "my_proposals"))["proposals"]) == 1
    setting(monkeypatch, "apex_connector_leave_out", "APX")
    assert (await propose(pc, "my_proposals"))["proposals"] == []
    setting(monkeypatch, "apex_connector_leave_out", "")
    assert len((await read(pc, "list_projects"))["projects"]) == 2


async def test_deleted_projects_are_gone(pc, client, apx):
    await client.post(f"/api/projects/{apx}/tasks", json={"title": "x"})
    assert (await client.delete(f"/api/projects/{apx}")).status_code in (200, 204)
    assert (await read(pc, "list_projects"))["projects"] == (await read(pc, "list_tasks"))["tasks"] == []


async def test_tasks_come_in_pages_most_urgent_first(pc, client, apx, db):
    for priority in ("low", "critical", "medium"):
        await client.post(f"/api/projects/{apx}/tasks", json={"title": priority, "priority": priority})
    first = await read(pc, "list_tasks", limit=2)
    assert [t["title"] for t in first["tasks"]] == ["critical", "medium"] and first["next_offset"] == 2
    rest = await read(pc, "list_tasks", limit=2, offset=2)
    assert [t["title"] for t in rest["tasks"]] == ["low"] and rest["next_offset"] is None
    await db.execute("update projects set stage = 'parked'")
    assert (await read(pc, "list_tasks"))["tasks"] == []
    assert len((await read(pc, "list_tasks", project="APX"))["tasks"]) == 3


async def test_a_long_list_stops_early_and_says_where(pc, client, apx):
    for n in range(30):
        await client.post(f"/api/projects/{apx}/tasks", json={"title": str(n), "description": "é" * 5_000})
    seen, offset = [], 0
    while offset is not None:
        text, _ = await call(pc, "list_tasks", limit=50, offset=offset)
        assert len(text) < 50_000
        answer = json.loads(text)
        seen += [t["title"] for t in answer["tasks"]]
        offset = answer["next_offset"]
    assert sorted(seen, key=int) == [str(n) for n in range(30)]


async def test_a_long_list_within_one_task_is_cut_and_says_so(pc, client, apx):
    """A row can't be asked for in parts, so what it holds has to fit."""
    task = (await client.post(f"/api/projects/{apx}/tasks", json={"title": "Waits"})).json()
    waits = [f"{n} " + "é" * 1_900 for n in range(40)]
    assert (await client.patch(f"/api/projects/{apx}/tasks/{task['id']}", json={"blocked_by": waits})).status_code == 200
    for whole, most in ((False, 10_000), (True, 30_000)):
        text, _ = await call(pc, "list_tasks", limit=1, whole_texts=whole)
        assert len(text) < most
        given = json.loads(text)["tasks"][0]["blocked_by"]
        assert 1 < len(given) < 40 and given[:-1] == waits[:len(given) - 1]
        assert given[-1] == f"({41 - len(given)} more left out)"
    await client.patch(f"/api/projects/{apx}/tasks/{task['id']}", json={"blocked_by": ["T-1", "T-2"]})
    assert (await read(pc, "list_tasks"))["tasks"][0]["blocked_by"] == ["T-1", "T-2"]


async def test_decisions_can_be_searched(pc, client, apx):
    for title in ("Postgres for storage", "Telegram for alerts"):
        await client.post("/api/decisions", json={"project_id": apx, "title": title, "decision_made": "Yes",
                                                  "rationale": "Simple"})
    await client.post("/api/decisions", json={"project_id": apx, "title": "SQLite for storage",
                                              "decision_made": "Yes", "rationale": "Simpler", "instead_of": "D-1"})
    assert [d["title"] for d in (await read(pc, "list_decisions", words="storage"))["decisions"]] == [
        "SQLite for storage"]
    both = await read(pc, "list_decisions", words="storage", include_replaced=True, project="APX")
    assert {d["decision"]: d.get("replaced_by") for d in both["decisions"]} == {"D-003": None, "D-001": "D-003"}


async def test_ideas_and_their_specs(pc, client, db):
    made = (await client.post("/api/ideas", json={"title": "Quotes", "raw_description": "x" * 3_000})).json()
    await db.execute("update ideas set structured_description = '## Problem', score_total = 71")
    (row,) = (await read(pc, "list_ideas"))["ideas"]
    assert (row["idea"], row["score"], row["has_spec"]) == (made["id"].replace("-", "")[:6], 71, True)
    assert len(row["text"]) <= 500
    idea = await read(pc, "get_idea", idea=row["idea"].upper())
    assert len(idea["text"]) == 3_000 and idea["spec"] == "## Problem"
    assert "idea: " in await refused(pc, "get_idea", idea="%%%%%%")


async def test_a_long_text_can_be_read_whole(pc, client, apx, db):
    long = "word " * 700 + "the end"
    await client.post(f"/api/projects/{apx}/tasks", json={"title": "x", "description": "first", "priority": "high"})
    await client.post(f"/api/projects/{apx}/tasks", json={"title": "long", "priority": "low", "description": long})
    await finding(db, apx, "bug-fix", "long", "sentry 1", long)
    await client.post("/api/decisions", json={"project_id": apx, "title": "long", "decision_made": long,
                                              "rationale": "y"})
    await client.post("/api/ideas", json={"title": "long", "raw_description": long})
    for tool, name, field, offset in (("list_tasks", "tasks", "description", 1), ("list_findings", "findings",
                                      "suggested", 0), ("list_decisions", "decisions", "decided", 0),
                                      ("list_ideas", "ideas", "text", 0)):
        (cut,) = (await read(pc, tool, limit=1, offset=offset))[name]
        assert len(cut[field]) <= 2_000 and cut[field].endswith("\u2026")
        (whole,) = (await read(pc, tool, limit=1, offset=offset, whole_texts=True))[name]
        assert whole[field] == long


async def test_ideas_whose_references_start_alike_can_both_be_read(pc, client, db):
    for n, title in enumerate(("one", "two")):
        made = (await client.post("/api/ideas", json={"title": title, "raw_description": "x"})).json()
        await db.execute("update ideas set id = $1 where id = $2",
                         uuid.UUID(f"abcdef00-0000-4000-8000-00000000000{n}"), uuid.UUID(made["id"]))
    said = await refused(pc, "get_idea", idea="abcdef")
    longer = re.findall(r"[0-9a-f]{32}", said)
    assert [(await read(pc, "get_idea", idea=ref))["title"] for ref in longer] == ["one", "two"]


async def test_status(pc, client, apx, db):
    await client.post("/api/change-requests", json={"project": "APX", "text": "Fix the heading"})
    await client.post("/api/approvals", json={"type": "test.demo", "title": "hidden title", "description": "x",
                                              "requested_by": "test"})
    await client.post("/api/control/pause", json={"reason": "hidden reason"})
    await db.execute("""insert into jobs_registry (id, apscheduler_id, name, last_result, last_error)
                        values (gen_random_uuid(), 'x', 'Backup', 'failed', 'hidden error')""")
    status = await read(pc, "get_status")
    assert status["paused"] and status["approvals_waiting_for_hunter"] == 1
    assert status["change_requests_under_way"][0]["asks_for"] == "Fix the heading"
    assert status["jobs_whose_last_run_failed"] == ["Backup"] and "hidden" not in json.dumps(status)
    assert status["older_change_requests_left_out"] is False


async def test_status_says_when_it_leaves_some_out(pc, client, apx, monkeypatch):
    monkeypatch.setattr(reading, "MOST_UNDER_WAY", 2)
    for n in range(3):
        await client.post("/api/change-requests", json={"project": "APX", "text": f"Change {n}"})
    status = await read(pc, "get_status")
    assert [r["asks_for"] for r in status["change_requests_under_way"]] == ["Change 2", "Change 1"]
    assert status["older_change_requests_left_out"] is True


# ── Proposing ─────────────────────────────────────────────────────

async def approve(client, key):
    res = await client.post(f"/api/approvals/{key}/approve")
    assert res.status_code == 200, res.text
    return res.json()


async def counts(db):
    return [await db.fetchval(f"select count(*) from {table}") for table in ("notes", "tasks", "change_requests")]


TASK = {"project": "APX", "title": "Write the docs", "description": "All of them", "priority": "high",
        "type": "documentation"}


async def test_a_proposal_changes_nothing_until_approved(pc, client, apx, db):
    for tool, kind, arguments in (
            ("propose_note", "connector.note", {"project": "APX", "text": "Remember this\nand that"}),
            ("propose_task", "connector.task", TASK),
            ("propose_change", "connector.change", {"project": "APX", "request": "Fix the heading"})):
        filed = await propose(pc, tool, **arguments)
        assert filed["state"] == "waits for Hunter"
        req = (await client.get(f"/api/approvals/{filed['proposal']}")).json()
        assert (req["type"], req["level"], req["status"], req["project_key"], req["requested_by"]) == (
            kind, "L2", "pending", "APX", "Claude (connector)")
        assert req["title"].startswith("Claude proposes a ") and req["expires_at"]
        # All that will be made is in what he reads
        for name, value in arguments.items():
            assert value in req["description"] or name == "project"
    await proposals.do_approved()
    assert await counts(db) == [0, 0, 0]


async def test_an_approved_proposal_is_made_once(pc, client, apx, db, told):
    note = await propose(pc, "propose_note", project="APX", text="Remember this")
    task = await propose(pc, "propose_task", **TASK)
    change = await propose(pc, "propose_change", project="APX", request="Fix the heading")
    no = await propose(pc, "propose_note", project="APX", text="Not this")
    for filed in (note, task, change):
        await approve(client, filed["proposal"])
    await client.post(f"/api/approvals/{no['proposal']}/reject", json={"note": "Too vague"})
    for _ in range(2):
        await proposals.do_approved()
    assert await counts(db) == [1, 1, 1] and told == []
    assert tuple(await db.fetchrow("select content, source from notes")) == ("Remember this", "claude-connector")
    assert tuple(await db.fetchrow("select title, description, priority, type, apex_task_id, status from tasks")) == (
        "Write the docs", "All of them", "high", "documentation", "T-001", "open")
    assert tuple(await db.fetchrow("select key, text, status, model, requested_by from change_requests")) == (
        "APX-1", "Fix the heading", "queued", "claude", "claude-connector")
    mine = {p["proposal"]: p for p in (await propose(pc, "my_proposals"))["proposals"]}
    assert [(mine[f["proposal"]]["state"], mine[f["proposal"]]["made"]) for f in (note, task, change)] == [
        ("done", "the note"), ("done", "T-001"), ("done", "APX-1")]
    assert (mine[no["proposal"]]["state"], mine[no["proposal"]]["hunter_says"]) == ("rejected", "Too vague")


async def test_a_change_stays_with_its_project_while_it_is_made(pc, client, apx, db, monkeypatch):
    from src.api.routers import change_requests
    await approve(client, (await propose(pc, "propose_change", project="APX", request="Fix it"))["proposal"])
    real = change_requests.create_change_request

    async def project_deleted_first(*args):
        await db.execute("set lock_timeout = '200ms'")
        with pytest.raises(asyncpg.LockNotAvailableError):
            await db.execute("update projects set deleted_at = now() where id = $1", uuid.UUID(apx))
        await db.execute("reset lock_timeout")
        return await real(*args)
    monkeypatch.setattr(change_requests, "create_change_request", project_deleted_first)
    await proposals.do_approved()
    assert str(await db.fetchval("select project_id from change_requests")) == apx


async def test_stopped_right_after_making_it_makes_it_no_second_time(pc, client, apx, db, monkeypatch):
    from src import approvals
    await approve(client, (await propose(pc, "propose_task", **TASK))["proposal"])
    real = approvals.record_outcome

    async def stopped(*args, **kwargs):
        raise ConnectionError("stopped")
    monkeypatch.setattr(approvals, "record_outcome", stopped)
    with pytest.raises(ConnectionError):
        await proposals.do_approved()
    monkeypatch.setattr(approvals, "record_outcome", real)
    await proposals.do_approved()
    assert await counts(db) == [0, 1, 0]
    assert await db.fetchval("select outcome from approval_requests") == "ok"


async def test_one_that_breaks_does_not_hold_up_the_others(pc, client, apx, db, monkeypatch):
    first = await propose(pc, "propose_note", project="APX", text="one")
    second = await propose(pc, "propose_task", **TASK)
    for filed in (first, second):
        await approve(client, filed["proposal"])
    from src.api.routers import notes

    async def broken(*args):
        raise RuntimeError("no")
    monkeypatch.setattr(notes, "create_note", broken)
    with pytest.raises(RuntimeError):
        await proposals.do_approved()
    assert await counts(db) == [0, 1, 0]
    monkeypatch.undo()
    await proposals.do_approved()
    assert await counts(db) == [1, 1, 0]


async def test_nothing_is_made_while_paused(pc, client, apx, db):
    await approve(client, (await propose(pc, "propose_note", project="APX", text="x"))["proposal"])
    await client.post("/api/control/pause")
    await proposals.do_approved()
    assert await counts(db) == [0, 0, 0]
    await client.post("/api/control/resume")
    await proposals.do_approved()
    assert await counts(db) == [1, 0, 0]


async def test_a_project_deleted_meanwhile(pc, client, apx, db, told):
    for tool, more in (("propose_note", {"text": "x"}), ("propose_change", {"request": "y"})):
        await approve(client, (await propose(pc, tool, project="APX", **more))["proposal"])
    await client.delete(f"/api/projects/{apx}")
    # Another project gets the key: what was approved for the first isn't done to it
    await new_project(client, db, "APX", "Another")
    await proposals.do_approved()
    assert await counts(db) == [0, 0, 0]
    assert len(told) == 2 and all("was not done: Project not found" in text for text in told)
    rows = await db.fetch("select outcome, outcome_by from approval_requests")
    assert all(r["outcome"] == "failed" and r["outcome_by"].endswith("(not counted)") for r in rows)
    assert {p["state"] for p in (await propose(pc, "my_proposals"))["proposals"]} == {
        "approved, but it could not be done"}


async def test_its_types_wait_for_hunter_and_never_move_up(pc, client, apx, db, told):
    for kind in (proposals.NOTE, proposals.TASK, proposals.CHANGE):
        assert approval_rules.table_level(kind) == "L2" and not approval_rules.in_table(kind)
        assert approval_rules.never_reason(kind) is None
    filed = await propose(pc, "propose_note", project="APX", text="x")
    assert (await client.post("/api/approvals/levels/connector.note/promote")).status_code == 409
    # Even a level changed by hand in the database approves nothing by itself
    await db.execute("update action_levels set level = 'L4' where type = 'connector.note'")
    filed = await propose(pc, "propose_note", project="APX", text="y")
    assert (await client.get(f"/api/approvals/{filed['proposal']}")).json()["status"] == "pending"


async def test_after_hunters_correction_it_only_suggests(pc, client, apx, db, told):
    filed = await propose(pc, "propose_note", project="APX", text="x")
    await approve(client, filed["proposal"])
    await proposals.do_approved()
    assert (await client.post(f"/api/approvals/{filed['proposal']}/outcome",
                              json={"outcome": "corrected"})).status_code == 200
    filed = await propose(pc, "propose_note", project="APX", text="y")
    assert "only suggests" in filed["next"]
    said = (await client.get(f"/api/approvals/{filed['proposal']}")).json()["description"]
    assert "Approve it" not in said and "makes nothing" in said and "/promote connector.note" in said
    await approve(client, filed["proposal"])
    await proposals.do_approved()
    assert await counts(db) == [1, 0, 0]
    mine = (await propose(pc, "my_proposals"))["proposals"]
    assert [p["state"] for p in mine] == ["seen by Hunter, who does it himself", "done, then corrected by Hunter"]
    assert (await client.post("/api/approvals/levels/connector.note/promote")).json()["level"] == "L2"
    assert "until he approves" in (await propose(pc, "propose_note", project="APX", text="z"))["next"]


@pytest.mark.parametrize("kind", ["connector", "connector.change", "connector.note.more"])
async def test_no_one_else_files_its_types(client, kind):
    res = await client.post("/api/approvals", json={"type": kind, "title": "x", "description": "x",
                                                    "requested_by": "x"})
    assert res.status_code == 422 and "only through the Claude connector" in res.text


async def test_the_same_again_is_one_request(pc, client, apx, db):
    first = await propose(pc, "propose_task", **TASK)
    assert await propose(pc, "propose_task", **TASK) == first
    assert (await propose(pc, "propose_task", **{**TASK, "priority": "low"}))["proposal"] != first["proposal"]
    assert await db.fetchval("select count(*) from approval_requests") == 2


async def test_the_same_again_after_the_project_got_its_key_is_one_request(pc, client, project, db):
    first = await propose(pc, "propose_note", project=project["apex_id"], text="x")
    assert (await client.patch(f"/api/projects/{project['id']}", json={"key": "DEM"})).status_code == 200
    assert (await propose(pc, "propose_note", project="DEM", text="x"))["proposal"] == first["proposal"]
    assert await db.fetchval("select count(*) from approval_requests") == 1


async def test_the_same_again_while_it_is_being_done(pc, client, apx, db):
    first = await propose(pc, "propose_task", **TASK)
    await approve(client, first["proposal"])
    again = await propose(pc, "propose_task", **TASK)
    assert (again["proposal"], again["state"]) == (first["proposal"], "approved, not done yet")
    await proposals.do_approved()
    assert (await propose(pc, "propose_task", **TASK))["proposal"] != first["proposal"]  # done: it is a new one


async def test_proposals_are_limited(pc, client, apx, db, monkeypatch):
    monkeypatch.setattr(proposals, "MOST_AN_HOUR", 3)
    monkeypatch.setattr(proposals, "MOST_WAITING", 4)
    for n in range(3):
        await propose(pc, "propose_note", project="APX", text=str(n))
    assert "an hour" in await refused(pc, "propose_note", PROPOSE_KEY, project="APX", text="more")
    await db.execute("update approval_requests set created_at = $1",
                     datetime.now(timezone.utc) - timedelta(hours=2))
    await propose(pc, "propose_note", project="APX", text="four")
    assert "already wait" in await refused(pc, "propose_note", PROPOSE_KEY, project="APX", text="five")
    assert await db.fetchval("select count(*) from approval_requests") == 4


@pytest.mark.parametrize("text, said", [
    (f"Use {FAKE_KEY}", "key, token or password"), ("-----BEGIN RSA PRIVATE KEY-----\nabc", "key, token"),
    ("   \n ", "blank"), ("", "text: "), ("x" * 4_001, "text: "),
    ("good\u202edab", "invisible"), ("a\u200bb", "invisible"), ("a\U000e0041b", "invisible"),
    ("Fix it" + "".join(chr(0xe0100 + n) for n in range(30)), "invisible"), ("\u3164", "invisible"),
    ("a\u2800b", "invisible"), ("a\u200d\u200db", "invisible"), ("é\u200d\u200cé", "invisible"),
    ("a\u200d b", "invisible"), ("✅\ufe0f\ufe0f", "invisible"), ("é\ufe0e", "invisible"),
    ("a\U0001d159b", "invisible"), ("a\u2028b", "invisible"), ("a\u200ab", "invisible"),
    ("a\x1b[2Kb", "invisible"), ("a\x00b", "null character")])
async def test_texts_that_are_not_taken(pc, apx, db, text, said):
    answer = await refused(pc, "propose_note", PROPOSE_KEY, project="APX", text=text)
    assert said in answer and "a1b2c3" not in answer
    assert await db.fetchval("select count(*) from approval_requests") == 0


async def test_ordinary_texts_are_kept_as_they_are(pc, client, apx, db):
    text = "Zwei Zeilen:\r\n\t- naïve ✅ 👩‍💻 ❤️‍🔥 1️⃣ ⚠️ 👁️‍🗨️ 🇩🇪 “quotes” → می‌خواهم\n```py\ntoken = get()\n```"
    await approve(client, (await propose(pc, "propose_note", project="APX", text=text))["proposal"])
    await proposals.do_approved()
    assert await db.fetchval("select content from notes") == text.replace("\r\n", "\n")


@pytest.mark.parametrize("level", ["L2", "L1"])
async def test_hunter_is_told_when_telegram_cuts_it_short(pc, client, apx, db, monkeypatch, level):
    """Whether the notice shows the end of the text, or says that there is more."""
    from src.telegram_bot.bot import APPROVAL_DESCRIPTION_CHARS, approval_notice
    monkeypatch.setattr(proposals, "MOST_AN_HOUR", 100)
    assert APPROVAL_DESCRIPTION_CHARS == proposals.NOTICE_SHOWS
    await propose(pc, "propose_note", project="APX", text="x")
    await db.execute("update action_levels set level = $1", level)
    seen = set()
    for length in (100, 300, 380, 420, 460, 500, 599, 700):
        filed = await propose(pc, "propose_note", project="APX", text="x" * (length - 1) + "!")
        req = (await client.get(f"/api/approvals/{filed['proposal']}")).json()
        whole = "!" in approval_notice(req).split("\n\n", 1)[1]
        assert req["level"] == level and whole != ("Approvals page" in approval_notice(req)), length
        seen.add(whole)
    assert seen == {True, False}


# ── Over a real connection ────────────────────────────────────────

async def test_over_a_real_connection(server, apx):
    async with httpx.AsyncClient(base_url=server) as pc:
        assert (await ask(pc, "initialize", {"protocolVersion": "2025-11-25"})).status_code == 200
        assert (await read(pc, "list_projects"))["projects"][0]["project"] == "APX"
        # uvicorn takes the client's address from this header when it comes from this PC
        assert (await ask(pc, "ping", **{"X-Forwarded-For": "127.0.0.1"})).status_code == 404
