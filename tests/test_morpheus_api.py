"""APEX's side of the Windows agent: its own key, which opens only the readings and its own GPU
hold, and every action going through the approval levels (src/machine/morpheus.py)."""
import json
from datetime import timedelta
from urllib.parse import urlsplit

import httpx
import pytest

from src.config import get_settings
from src.machine import morpheus
from tests.conftest import INTERNAL_KEY, MORPHEUS_KEY, OWNER_BOT_KEY

AGENT = {"X-Bot-Auth": MORPHEUS_KEY}
READINGS = {"source": "windows", "readings": [{"sensor": "cpu.temp_c", "value": 61.5}]}


@pytest.fixture(autouse=True)
def told(monkeypatch):
    from src import approvals
    messages = []

    async def tell(text):
        messages.append(text)
    monkeypatch.setattr(approvals, "tell_owner", tell)
    return messages


class FakeAgent:
    """The agent, as an httpx transport: answers like windows/morpheus_agent/server.py."""

    def __init__(self, status=200, answer=None, down=False):
        self.calls, self.status, self.answer, self.down = [], status, answer, down
        self.timeouts, self.health = [], []  # health: the /health calls, kept apart from calls
        self.choices = {"power_plan": ["balanced"], "display_timeout": {"min": 0, "max": 240},
                        "fan_config": ["Quiet"], "rgb_profile": ["Off"], "ups_status": None}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("refused", request=request)
        body = json.loads(request.content) if request.content else None
        call = (request.method, request.url.path, request.headers.get("X-Morpheus-Key"), body)
        if request.url.path == "/health":
            self.health.append(call)
            return httpx.Response(200, json={"ok": True, "version": "1.0.0",
                                             "choices": self.choices})
        self.calls.append(call)
        return httpx.Response(self.status, json=self.answer or {"action": body["action"],
                                                                "done": True})

    def transport(self):
        return httpx.MockTransport(self)


@pytest.fixture
def agent(monkeypatch):
    """Every call to the agent goes to a FakeAgent."""
    fake = FakeAgent()
    real = morpheus.call

    async def call(method, path, body=None, transport=None, **kw):
        fake.timeouts.append(kw.get("timeout", morpheus.TIMEOUT))
        return await real(method, path, body, transport=fake.transport(), **kw)
    monkeypatch.setattr(morpheus, "call", call)
    return fake


# ── The agent's own key ───────────────────────────────────────────

async def test_the_agent_s_key_sends_readings(anon, db):
    res = await anon.post("/api/machine/readings", json=READINGS, headers=AGENT)
    assert res.status_code == 201, res.text
    assert await db.fetchval("select count(*) from machine_readings where source = 'windows'") == 1


@pytest.mark.parametrize("method,path,body", [
    ("GET", "/api/projects", None),
    ("GET", "/api/machine/now", None),
    ("GET", "/api/gpu", None),
    ("POST", "/api/machine/actions", {"action": "power_plan", "value": "balanced"}),
    ("POST", "/api/approvals/A-1/approve", None),
    ("DELETE", "/api/gpu/holds", None),
    ("DELETE", "/api/gpu/holds/morpheus", None),
])
async def test_the_agent_s_key_opens_nothing_else(anon, method, path, body):
    res = await anon.request(method, path, headers=AGENT, json=body)
    assert res.status_code == 401, f"{method} {path} -> {res.status_code}"


async def test_without_the_setting_the_agent_s_key_is_no_key(anon, monkeypatch):
    monkeypatch.setattr(get_settings(), "apex_morpheus_key", "")
    assert (await anon.post("/api/machine/readings", json=READINGS, headers=AGENT)).status_code == 401


async def test_the_agent_holds_only_its_own_row_and_may_change_it(anon, client):
    res = await anon.put("/api/gpu/holds/morpheus", headers=AGENT,
                         json={"level": "gaming", "minutes": 3, "reason": "game.exe is running"})
    assert res.status_code == 200, res.text
    assert res.json()["hold"]["set_by"] == "morpheus" and res.json()["hold"]["level"] == "gaming"
    # Its own hold, weaker and shorter: the row is the agent's own
    res = await anon.put("/api/gpu/holds/morpheus", headers=AGENT,
                         json={"level": "in_use", "minutes": 1})
    assert res.status_code == 200 and res.json()["hold"]["level"] == "in_use"
    # Never for longer than its few minutes ahead, whatever it asks for
    from datetime import datetime, timezone
    res = await anon.put("/api/gpu/holds/morpheus", headers=AGENT,
                         json={"level": "in_use", "minutes": 1440})
    until = datetime.fromisoformat(res.json()["hold"]["until"])
    assert res.status_code == 200 and until - datetime.now(timezone.utc) <= timedelta(minutes=3)
    # Never Hunter's
    res = await anon.put("/api/gpu/holds/manual", headers=AGENT, json={"level": "gaming"})
    assert res.status_code == 403
    # Others still may not weaken it
    await anon.put("/api/gpu/holds/morpheus", headers=AGENT, json={"level": "gaming"})
    res = await anon.put("/api/gpu/holds/morpheus", headers={"X-Bot-Auth": INTERNAL_KEY},
                         json={"level": "in_use"})
    assert res.status_code == 403


def test_the_agent_s_key_must_be_its_own(monkeypatch):
    from pydantic import ValidationError

    import src.config as config
    from src.config import Settings
    # Whatever this machine's own gateway is, it isn't one of the addresses refused below
    monkeypatch.setattr(config, "default_gateway", lambda: None)
    for other in ("apex_internal_key", "jwt_secret_key", "telegram_bot_token"):
        with pytest.raises(ValidationError, match="APEX_MORPHEUS_KEY must be a new key"):
            Settings(apex_morpheus_key="m" * 40, apex_owner_bot_key="o" * 40, **{other: "m" * 40})
    # The owner key's own check says it first
    with pytest.raises(ValidationError, match="must be a new key of its own"):
        Settings(apex_morpheus_key="m" * 40, apex_owner_bot_key="m" * 40)
    with pytest.raises(ValidationError, match="APEX_MORPHEUS_KEY must be at least 32"):
        Settings(apex_morpheus_key="short")
    for bad in ("127.0.0.1:8766", "http://127.0.0.1:bad", "http://:8766", "http://h/path",
                "http://user@127.0.0.1:8766", "ftp://127.0.0.1", "http://127.0.0.1",
                "http://8.8.8.8:8766", "http://example.com:8766", "http://0.0.0.0:8766",
                "http://169.254.1.1:8766", "http://224.0.0.1:8766", "http://[fd00::1]:8766"):
        with pytest.raises(ValidationError, match="MORPHEUS_URL"):
            Settings(morpheus_url=bad)
    assert Settings(morpheus_url="http://127.0.0.1:8766/").morpheus_url == "http://127.0.0.1:8766"
    for good in ("http://localhost:8766", "http://[::1]:8766", "http://127.0.0.2:8766"):
        assert Settings(morpheus_url=good).morpheus_url == good


def test_with_wsl_nat_only_the_windows_host_is_taken(monkeypatch, tmp_path):
    from pydantic import ValidationError

    import src.config as config
    route = tmp_path / "route"
    # /proc/net/route as WSL shows it: default via 172.24.16.1 (hex, little-endian), flags UG
    route.write_text("Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\n"
                     "eth0\t00000000\t011018AC\t0003\t0\t0\t0\t00000000\n"
                     "eth0\t001018AC\t00000000\t0001\t0\t0\t0\t00F0FFFF\n")
    assert str(config.default_gateway(str(route))) == "172.24.16.1"
    assert config.default_gateway(str(tmp_path / "none")) is None
    # A VPN's default route comes first: only WSL's own card counts
    vpn = tmp_path / "vpn"
    vpn.write_text("Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\n"
                   "tun0\t00000000\t0100000A\t0003\t0\t0\t0\t00000000\n"
                   "eth0\t00000000\t011018AC\t0003\t0\t0\t0\t00000000\n")
    assert str(config.default_gateway(str(vpn))) == "172.24.16.1"
    vpn_only = tmp_path / "vpn_only"
    vpn_only.write_text("Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\n"
                        "tun0\t00000000\t0100000A\t0003\t0\t0\t0\t00000000\n")
    assert config.default_gateway(str(vpn_only)) is None
    monkeypatch.setattr(config, "default_gateway", lambda: config.ipaddress.ip_address("172.24.16.1"))
    assert config.Settings(morpheus_url="http://172.24.16.1:8766").morpheus_url \
        == "http://172.24.16.1:8766"
    # A private address that isn't the gateway now (a Docker bridge, a home network device, or
    # last boot's gateway) still loads, so APEX starts after the gateway moves; it is never
    # sent the key (call() checks the gateway each time)
    for other in ("http://172.17.0.1:8766", "http://172.24.16.2:8766",
                  "http://192.168.1.20:8766", "http://10.0.0.5:8766"):
        assert config.Settings(morpheus_url=other).morpheus_url == other
        assert config.agent_host_is_local(urlsplit(other).hostname) is False


async def test_the_key_never_goes_to_a_private_address_that_is_not_the_gateway(agent,
                                                                               monkeypatch):
    import src.config as config
    monkeypatch.setattr(config, "default_gateway", lambda: config.ipaddress.ip_address("172.24.16.1"))
    monkeypatch.setattr(get_settings(), "morpheus_url", "http://192.168.1.20:8766")
    state = await morpheus.status()
    assert state["reachable"] is False and "no longer this PC" in state["error"]
    assert agent.health == []


# ── Status and actions ────────────────────────────────────────────

async def test_the_status_says_whether_the_agent_answers(client, agent):
    res = await client.get("/api/machine/agent")
    assert res.status_code == 200
    assert res.json() == {"configured": True, "reachable": True, "version": "1.0.0",
                          "actions": morpheus.ACTIONS, "choices": agent.choices,
                          "error": None}
    assert agent.health[0][:3] == ("GET", "/health", MORPHEUS_KEY)
    # A stalled host ties up a status check for seconds, not an action's minute
    assert agent.timeouts == [morpheus.HEALTH_TIMEOUT] and morpheus.HEALTH_TIMEOUT.read <= 5
    agent.down = True
    state = (await client.get("/api/machine/agent")).json()
    assert state["reachable"] is False and "did not answer" in state["error"]


async def test_without_the_key_apex_never_calls_the_agent(client, agent, monkeypatch):
    monkeypatch.setattr(get_settings(), "apex_morpheus_key", "")
    assert (await client.get("/api/machine/agent")).json()["configured"] is False
    res = await client.post("/api/machine/actions", json={"action": "power_plan", "value": "balanced"})
    assert res.status_code == 409 and agent.calls == []


@pytest.mark.parametrize("body", [
    {"action": "shutdown"},
    {"action": "power_plan"},
    {"action": "power_plan", "value": 5},
    {"action": "display_timeout", "value": "ten"},
    {"action": "display_timeout", "value": 601},
    {"action": "ups_status", "value": "now"},
    {"action": "power_plan", "value": "balanced", "command": "x"},
])
async def test_a_bad_action_is_refused(client, agent, body):
    assert (await client.post("/api/machine/actions", json=body)).status_code == 422
    assert agent.calls == []


@pytest.mark.parametrize("body", [
    {"action": "power_plan", "value": "turbo"},
    {"action": "display_timeout", "value": 300},
    {"action": "rgb_profile", "value": "Rainbow"},
])
async def test_a_value_the_agent_would_refuse_is_never_filed(client, agent, db, body):
    """Filed, it would fail and drop machine.control to L1, and every later request with it."""
    res = await client.post("/api/machine/actions", json=body)
    assert res.status_code == 422 and "must be" in res.json()["detail"]
    assert agent.calls == [] and await db.fetchval("select count(*) from approval_requests") == 0


async def test_while_the_agent_is_down_nothing_is_filed_by_hand(client, agent, db):
    agent.down = True
    res = await client.post("/api/machine/actions", json={"action": "rgb_profile", "value": "Off"})
    assert res.status_code == 503 and "isn't answering" in res.json()["detail"]
    assert await db.fetchval("select count(*) from approval_requests") == 0


async def approve(client, key):
    res = await client.post(f"/api/approvals/{key}/approve")
    assert res.status_code == 200, res.text


async def test_an_action_waits_for_hunter_then_runs_once(client, agent, db):
    res = await client.post("/api/machine/actions",
                            json={"action": "power_plan", "value": "balanced", "reason": "test"})
    assert res.status_code == 201, res.text
    filed = res.json()
    assert (filed["level"], filed["status"], filed["outcome"]) == ("L2", "pending", None)
    assert agent.calls == []  # nothing before the OK
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        assert await morpheus.carry_out_approved(session) == {"ok": 0, "failed": 0, "waiting": 0}
    await approve(client, filed["key"])
    async with AsyncSessionLocal() as session:
        assert await morpheus.carry_out_approved(session) == {"ok": 1, "failed": 0, "waiting": 0}
        assert await morpheus.carry_out_approved(session) == {"ok": 0, "failed": 0, "waiting": 0}
    assert agent.calls == [("POST", "/actions", MORPHEUS_KEY,
                            {"action": "power_plan", "value": "balanced", "request": filed["key"]})]
    row = await db.fetchrow("select type, outcome, outcome_by from approval_requests")
    assert tuple(row) == ("machine.control", "ok", "morpheus")


async def test_while_the_agent_works_no_row_is_locked_and_no_other_round_runs_it(client, agent, db,
                                                                                  monkeypatch):
    key = (await client.post("/api/machine/actions",
                             json={"action": "rgb_profile", "value": "Off"})).json()["key"]
    await approve(client, key)
    from src.db.session import AsyncSessionLocal
    request_id = await db.fetchval("select id from approval_requests")
    seen = {}
    real = morpheus.call

    async def slow_call(method, path, body=None, transport=None, **kw):
        # Hunter's /approve or /deny on this row must not wait on the agent
        seen["locked"] = await db.fetchval(
            "select id from approval_requests where id = $1 for update skip locked",
            request_id) is None
        async with AsyncSessionLocal() as other:
            seen["other round"] = await morpheus.carry_out(other, request_id)
        return await real(method, path, body, transport)
    monkeypatch.setattr(morpheus, "call", slow_call)
    async with AsyncSessionLocal() as session:
        assert await morpheus.carry_out(session, request_id) == "ok"
    assert seen == {"locked": False, "other round": None}
    assert len(agent.calls) == 1


async def test_a_refusal_fails_the_request_and_drops_its_level(client, agent, db, told):
    # The agent listed turbo when it was filed, then its settings changed and it refuses it
    agent.choices["power_plan"] = ["balanced", "turbo"]
    key = (await client.post("/api/machine/actions",
                             json={"action": "power_plan", "value": "turbo"})).json()["key"]
    agent.status, agent.answer = 422, {"refused": "power_plan must be one of: balanced"}
    await approve(client, key)
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        assert (await morpheus.carry_out_approved(session))["failed"] == 1
    assert await db.fetchval("select outcome from approval_requests") == "failed"
    assert await db.fetchval("select level from action_levels where type = 'machine.control'") == "L1"
    assert any("machine.control" in m and "L1" in m for m in told)


def test_a_ups_read_takes_no_value_even_through_the_generic_route():
    choices = {"ups_status": None, "power_plan": ["balanced"]}
    assert morpheus.value_problem(choices, "ups_status", "now") == "ups_status takes no value"
    assert morpheus.value_problem(choices, "ups_status", None) is None
    # An older agent that lists nothing for an action: it still checks for itself
    assert morpheus.value_problem({}, "ups_status", "now") is None


async def test_an_answer_that_is_not_the_agents_is_never_taken_as_done(client, agent, db, told):
    key = (await client.post("/api/machine/actions",
                             json={"action": "rgb_profile", "value": "Off"})).json()["key"]
    await approve(client, key)
    agent.answer = {"something": "else"}  # a 200 from whatever listens there
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        assert (await morpheus.carry_out_approved(session))["failed"] == 1
    assert await db.fetchval("select outcome_by from approval_requests") == "morpheus (not counted)"
    # A redirect is no answer either: it waits
    key2 = (await client.post("/api/machine/actions",
                              json={"action": "rgb_profile", "value": "Off"})).json()["key"]
    await approve(client, key2)
    agent.status, agent.answer = 302, {"done": True}
    async with AsyncSessionLocal() as session:
        assert (await morpheus.carry_out_approved(session))["waiting"] == 1


async def test_a_health_answer_that_is_not_morpheus_is_not_reachable(agent, monkeypatch):
    real = agent.__call__

    def other(request):
        if request.url.path == "/health":
            return httpx.Response(200, json={"hello": "world"})
        return real(request)
    monkeypatch.setattr(agent, "transport", lambda: httpx.MockTransport(other))
    state = await morpheus.status()
    assert state["reachable"] is False and "isn't Morpheus" in state["error"]


async def test_no_action_is_sent_where_morpheus_is_not_confirmed(client, agent, db, monkeypatch):
    key = (await client.post("/api/machine/actions",
                             json={"action": "rgb_profile", "value": "Off"})).json()["key"]
    await approve(client, key)
    real = agent.__call__

    def other(request):  # a listener that isn't Morpheus, but would say done
        if request.url.path == "/health":
            return httpx.Response(200, json={"hello": "world"})
        return real(request)
    monkeypatch.setattr(agent, "transport", lambda: httpx.MockTransport(other))
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        assert (await morpheus.carry_out_approved(session))["waiting"] == 1
    assert agent.calls == []
    assert await db.fetchval("select outcome from approval_requests") is None


def test_true_and_false_are_no_minutes():
    choices = {"display_timeout": {"min": 0, "max": 240}}
    assert morpheus.value_problem(choices, "display_timeout", False)
    assert morpheus.value_problem(choices, "display_timeout", True)
    assert morpheus.value_problem(choices, "display_timeout", 0) is None


async def test_a_bad_value_filed_through_the_generic_route_is_never_sent_or_counted(client, agent,
                                                                                    db, told):
    res = await client.post("/api/approvals", json={
        "type": "machine.control", "title": "odd", "description": "odd", "requested_by": "test",
        "proposed_action": {"action": "power_plan", "value": "turbo"}})
    await approve(client, res.json()["key"])
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        assert (await morpheus.carry_out_approved(session))["failed"] == 1
    assert agent.calls == []
    assert await db.fetchval("select level from action_levels where type = 'machine.control'") \
        in (None, "L2")
    assert any("power_plan must be one of: balanced" in m for m in told)


async def test_the_key_never_goes_to_an_address_that_stopped_being_this_pc(agent, monkeypatch):
    import src.config as config
    monkeypatch.setattr(config, "default_gateway", lambda: config.ipaddress.ip_address("172.24.16.1"))
    monkeypatch.setattr(get_settings(), "morpheus_url", "http://172.24.16.1:8766")
    assert (await morpheus.status())["reachable"] is True
    # Windows restarted, the gateway moved (or a VPN took the route): nothing is sent
    monkeypatch.setattr(config, "default_gateway", lambda: None)
    state = await morpheus.status()
    assert state["reachable"] is False and "no longer this PC" in state["error"]
    assert len(agent.health) == 1


async def test_a_malformed_request_from_the_generic_route_fails_and_blocks_nothing(client, agent,
                                                                                   db):
    res = await client.post("/api/approvals", json={
        "type": "machine.control", "title": "odd", "description": "odd", "requested_by": "test",
        "proposed_action": {"action": ["power_plan"]}})
    assert res.status_code == 201, res.text
    await approve(client, res.json()["key"])
    good = (await client.post("/api/machine/actions",
                              json={"action": "rgb_profile", "value": "Off"})).json()["key"]
    await approve(client, good)
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        counts = await morpheus.carry_out_approved(session)
    assert (counts["failed"], counts["ok"]) == (1, 1)
    assert [c[3]["action"] for c in agent.calls] == ["rgb_profile"]


async def test_a_busy_agent_is_tried_again_not_failed(client, agent, db):
    agent.status, agent.answer = 503, {"failed": "another action is still running"}
    key = (await client.post("/api/machine/actions",
                             json={"action": "rgb_profile", "value": "Off"})).json()["key"]
    await approve(client, key)
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        assert (await morpheus.carry_out_approved(session))["waiting"] == 1
    assert await db.fetchval("select outcome from approval_requests") is None
    assert await db.fetchval("select level from action_levels where type = 'machine.control'") \
        in (None, "L2")
    agent.status, agent.answer = 200, None
    async with AsyncSessionLocal() as session:
        assert (await morpheus.carry_out_approved(session))["ok"] == 1


async def test_an_l4_request_survives_an_agent_that_is_down(agent, db):
    agent.down = True
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        req = await morpheus.request(session, "rgb_profile", "Off", requested_by="test",
                                     scheduled=True)
    assert (req.status, req.outcome, req.responded_at is not None) == ("approved", None, True)
    assert await db.fetchval("select status from approval_requests") == "approved"


async def test_an_agent_that_is_down_is_waited_for_then_too_late_fails(client, agent, db, told):
    key = (await client.post("/api/machine/actions",
                             json={"action": "display_timeout", "value": 10})).json()["key"]
    agent.down = True
    await approve(client, key)
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        assert (await morpheus.carry_out_approved(session))["waiting"] == 1
    assert await db.fetchval("select outcome from approval_requests") is None
    await db.execute("update approval_requests set responded_at = now() - $1::interval",
                     timedelta(minutes=31))
    async with AsyncSessionLocal() as session:
        assert (await morpheus.carry_out_approved(session))["failed"] == 1
    assert await db.fetchval("select outcome from approval_requests") == "failed"
    # Never tried: not counted against machine.control, so later requests still run
    assert await db.fetchval("select level from action_levels where type = 'machine.control'") \
        in (None, "L2")
    # An earlier try's answer may only have been lost, so it isn't called not done
    assert any("couldn't confirm it" in m and "check the PC" in m and "keeps its level" in m
               for m in told)


@pytest.mark.parametrize("status,answer", [
    (401, {"refused": "no key or a wrong key"}),
    (403, {"refused": "not from an allowed address"}),
    (404, {"refused": "unknown path"}),
])
async def test_a_call_the_agent_did_not_take_waits_and_is_not_counted(client, agent, db, status,
                                                                      answer):
    """A wrong key or an address the agent doesn't allow says nothing about the action."""
    key = (await client.post("/api/machine/actions",
                             json={"action": "rgb_profile", "value": "Off"})).json()["key"]
    await approve(client, key)
    agent.status, agent.answer = status, answer
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        assert (await morpheus.carry_out_approved(session))["waiting"] == 1
    assert await db.fetchval("select outcome from approval_requests") is None
    assert await db.fetchval("select level from action_levels where type = 'machine.control'") \
        in (None, "L2")


async def test_an_error_inside_the_agent_is_unsure_not_counted(client, agent, db, told):
    key = (await client.post("/api/machine/actions",
                             json={"action": "rgb_profile", "value": "Off"})).json()["key"]
    await approve(client, key)
    agent.status, agent.answer = 500, {"failed": "the agent hit an error (see its log)"}
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        assert (await morpheus.carry_out_approved(session))["failed"] == 1
    assert await db.fetchval("select outcome_by from approval_requests") == "morpheus (not counted)"
    assert any("couldn't say that it was done" in m and "the agent hit an error" in m for m in told)


async def test_an_action_cut_short_by_a_restart_is_not_counted_and_not_run_again(client, agent,
                                                                                  db, told):
    """The agent had started it and restarted before it could say how it went: its 409."""
    key = (await client.post("/api/machine/actions",
                             json={"action": "rgb_profile", "value": "Off"})).json()["key"]
    await approve(client, key)
    agent.status = 409
    agent.answer = {"refused": "it may already have been done before the agent restarted: "
                               "not run again"}
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        assert (await morpheus.carry_out_approved(session))["failed"] == 1
    row = await db.fetchrow("select outcome, outcome_by from approval_requests")
    assert tuple(row) == ("failed", "morpheus (not counted)")
    assert await db.fetchval("select level from action_levels where type = 'machine.control'") \
        in (None, "L2")
    assert any("may or may not have happened" in m for m in told)
    # The next one still runs
    agent.status, agent.answer = 200, None
    nxt = (await client.post("/api/machine/actions",
                             json={"action": "rgb_profile", "value": "Off"})).json()["key"]
    await approve(client, nxt)
    async with AsyncSessionLocal() as session:
        assert (await morpheus.carry_out_approved(session))["ok"] == 1
    # Hunter's correction after an uncounted failure still drops the level: it did go wrong
    res = await client.post(f"/api/approvals/{key}/outcome", json={"outcome": "corrected"})
    assert res.status_code == 200, res.text
    assert await db.fetchval("select level from action_levels where type = 'machine.control'") \
        == "L1"


async def test_a_ups_read_tells_hunter_what_it_found(client, agent, told):
    agent.answer = {"action": "ups_status", "done": True,
                    "ups": {"on_battery": True, "charge_pct": 83.0, "runtime_min": 21.0}}
    res = await client.post("/api/machine/actions", json={"action": "ups_status"})
    await approve(client, res.json()["key"])
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        assert (await morpheus.carry_out_approved(session))["ok"] == 1
    assert any("UPS on battery, 83% charged, about 21 minutes of runtime." in m for m in told)
    assert morpheus.ups_summary(None).startswith("the agent sees no UPS")
    assert morpheus.ups_summary({"on_battery": False}) == "UPS on mains power."


async def test_a_scheduled_mode_change_runs_at_once(agent, db):
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        req = await morpheus.request(session, "rgb_profile", "Off", requested_by="test",
                                     scheduled=True)
    assert (req.type, req.level, req.status, req.outcome) == (
        "machine.scheduled_mode", "L4", "approved", "ok")
    assert agent.calls[0][3] == {"action": "rgb_profile", "value": "Off",
                                 "request": f"A-{req.number}"}


async def test_while_paused_a_scheduled_change_waits(client, agent):
    from src.db.session import AsyncSessionLocal
    assert (await client.post("/api/control/pause", json={})).status_code == 200
    async with AsyncSessionLocal() as session:
        req = await morpheus.request(session, "rgb_profile", "Off", requested_by="test",
                                     scheduled=True)
    assert req.status == "pending" and agent.calls == []


async def test_austin_s_owner_key_files_a_request_too(anon, agent):
    res = await anon.post("/api/machine/actions", json={"action": "ups_status"},
                          headers={"X-Bot-Auth": OWNER_BOT_KEY, "X-Telegram-User": "1"})
    assert res.status_code == 201 and res.json()["status"] == "pending"


def test_the_actions_job_is_scheduled():
    from src.scheduler.jobs import JOBS
    spec = next(s for s in JOBS if s.id == "morpheus-actions")
    # Long enough for at least two of the slowest calls to the agent
    assert spec.quiet and spec.timeout_seconds >= 2 * morpheus.TIMEOUT.read


def test_apex_s_list_is_the_agent_s_list():
    from windows.morpheus_agent.actions import ALLOWED
    # Shutdown and restart are their own types (machine.shutdown, machine.reboot), and the UPS
    # flow's shutdown is never one that can be asked for by hand: neither is machine.control's
    assert set(morpheus.ACTIONS) | set(morpheus.POWER_ACTIONS) | set(morpheus.FLOW_ACTIONS) \
        == set(ALLOWED)
    assert not set(morpheus.ACTIONS) & set(morpheus.POWER_ACTIONS)
    assert not set(morpheus.ACTIONS) & set(morpheus.FLOW_ACTIONS)
    assert not set(morpheus.POWER_ACTIONS) & set(morpheus.FLOW_ACTIONS)
