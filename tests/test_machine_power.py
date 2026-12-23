"""Shutdown and restart (/shutdown, /reboot, the Machine page): one L3 request each, carried out by
the Windows agent only after Hunter approves and confirms the code, soon after, and only once."""
import asyncio
from datetime import timedelta

import httpx
import pytest

from src import approval_rules as rules
from src.api.schemas import MachinePowerIn
from src.machine import morpheus
from tests.conftest import MORPHEUS_KEY
from tests.test_austin_projects import bot, send  # noqa: F401 (bot is a fixture)
from tests.test_machine_modes import ALL_CHOICES, ModesAgent
from tests.test_morpheus_api import approve, told  # noqa: F401 (told is a fixture)

POWER_CHOICES = {**ALL_CHOICES, "shutdown": None, "reboot": None}


class PowerAgent(ModesAgent):
    """The agent with shutdown and restart turned on, answering as actions.Runner does."""

    def __init__(self):
        super().__init__()
        self.choices = dict(POWER_CHOICES)
        self.failed = self.unsure = self.not_added = None
        self.repeated = False
        self.on_health = None  # called on each /health: a slow answer, say

    def __call__(self, request: httpx.Request) -> httpx.Response:
        response = super().__call__(request)
        if request.url.path == "/health":
            if self.on_health:
                self.on_health()
            return response
        if response.status_code != 200:
            return response
        action = self.calls[-1][3]["action"]
        if action == self.failed:
            # 502: allowed, but shutdown.exe did not take it (Failed in actions.py)
            return httpx.Response(502, json={"failed": "shutdown.exe ended with 5: denied"})
        if action == self.unsure:
            # 500: shutdown.exe never answered, so nobody knows (Unsure in actions.py)
            return httpx.Response(500, json={"failed": "shutdown.exe did not finish in 20 "
                                                       "seconds, so it may or may not be scheduled"})
        if action == self.not_added:
            # 409 with not_added: Windows already had one on its way (NotAdded in actions.py)
            return httpx.Response(409, json={"refused": "a shutdown or restart was already on its "
                                                        f"way on this PC, so this {action} wasn't "
                                                        "added to it", "not_added": True})
        if action in ("shutdown", "reboot"):
            return httpx.Response(200, json={"action": action, "value": None, "done": True,
                                             "in_seconds": 60,
                                             **({"repeated": True} if self.repeated else {})})
        return response


@pytest.fixture
def agent(monkeypatch):
    fake = PowerAgent()
    real = morpheus.call

    async def call(method, path, body=None, transport=None, **kw):
        return await real(method, path, body, transport=fake.transport(), **kw)
    monkeypatch.setattr(morpheus, "call", call)
    return fake


async def carry_out():
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        return await morpheus.carry_out_approved(session)


async def approve_and_confirm(client, key):
    res = await client.post(f"/api/approvals/{key}/approve")
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "awaiting_confirm"
    res = await client.post(f"/api/approvals/{key}/confirm", json={"code": res.json()["confirm_code"]})
    assert res.status_code == 200, res.text


async def file(client, action="shutdown", **extra):
    res = await client.post("/api/machine/power", json={"action": action, **extra})
    assert res.status_code == 201, res.text
    return res.json()


# ── The rules ─────────────────────────────────────────────────────

def test_shutdown_and_restart_are_l3_and_never_move_up():
    for kind in (morpheus.SHUTDOWN_KIND, morpheus.REBOOT_KIND):
        assert rules.table_level(kind) == "L3" and rules.is_fixed(kind)
        # Asked for at a level that asks less of Hunter, it stays L3, with its code (a request
        # filed at L2 is checked below, in test_filed_by_the_generic_route_as_its_own_type_it_runs)
        base = rules.table_level(kind)
        assert rules.level_for(base, "L2") == rules.level_for(base, "L4") == "L3"
    assert set(MachinePowerIn.model_fields["action"].annotation.__args__) == set(
        morpheus.POWER.values())


def test_the_agent_allows_both_actions():
    from windows.morpheus_agent.actions import ALLOWED
    assert set(morpheus.POWER.values()) <= set(ALLOWED)
    # Never a single action through machine.control
    assert not set(morpheus.POWER.values()) & set(morpheus.ACTIONS)


# ── Asking ────────────────────────────────────────────────────────

@pytest.mark.parametrize("action,kind,title", [
    ("shutdown", "machine.shutdown", "Morpheus: shut the PC down"),
    ("reboot", "machine.reboot", "Morpheus: restart the PC"),
])
async def test_it_waits_for_the_ok_and_the_code_then_runs_once(client, agent, db, told,
                                                              action, kind, title):
    filed = await file(client, action, reason="driver update")
    assert (filed["level"], filed["status"], filed["outcome"]) == ("L3", "pending", None)
    assert await carry_out() == {"ok": 0, "failed": 0, "waiting": 0}
    # Approved but not confirmed: still nothing
    res = await client.post(f"/api/approvals/{filed['key']}/approve")
    assert res.json()["status"] == "awaiting_confirm"
    assert await carry_out() == {"ok": 0, "failed": 0, "waiting": 0}
    assert agent.posted() == []
    await client.post(f"/api/approvals/{filed['key']}/confirm",
                      json={"code": res.json()["confirm_code"]})
    assert (await carry_out())["ok"] == 1
    assert (await carry_out())["ok"] == 0  # once
    assert agent.calls[-1] == ("POST", "/actions", MORPHEUS_KEY,
                               {"action": action, "value": None, "request": filed["key"]})
    row = await db.fetchrow("select type, title, description, outcome, expires_at - created_at "
                            "as waits from approval_requests")
    assert (row["type"], row["title"], row["outcome"]) == (kind, title, "ok")
    assert "driver update" in row["description"] and "unsaved work" in row["description"]
    assert abs(row["waits"] - timedelta(minutes=morpheus.POWER_EXPIRES_MINUTES)) < timedelta(seconds=5)
    said = [m for m in told if filed["key"] in m]
    assert len(said) == 1 and "60 seconds after Windows scheduled it" in said[0]
    assert ("restarts" if action == "reboot" else "shuts down") in said[0]


async def test_a_wrong_code_runs_nothing(client, agent):
    filed = await file(client)
    await client.post(f"/api/approvals/{filed['key']}/approve")
    res = await client.post(f"/api/approvals/{filed['key']}/confirm", json={"code": "0"})
    assert res.status_code == 409
    assert await carry_out() == {"ok": 0, "failed": 0, "waiting": 0}
    assert agent.posted() == []


@pytest.mark.parametrize("action", ["shutdown", "reboot"])
async def test_an_agent_that_does_not_allow_it_gets_no_request(client, agent, db, action):
    del agent.choices[action]
    res = await client.post("/api/machine/power", json={"action": action})
    assert res.status_code == 422
    assert f"allow_{action} to true" in res.json()["detail"] and "morpheus.json" in res.json()["detail"]
    assert await db.fetchval("select count(*) from approval_requests") == 0


async def test_while_the_agent_is_down_nothing_is_filed(client, agent, db):
    agent.down = True
    res = await client.post("/api/machine/power", json={"action": "reboot"})
    assert res.status_code == 503 and "isn't answering" in res.json()["detail"]
    assert await db.fetchval("select count(*) from approval_requests") == 0


async def test_without_the_key_nothing_is_filed(client, agent, monkeypatch):
    from src.config import get_settings
    monkeypatch.setattr(get_settings(), "apex_morpheus_key", "")
    assert (await client.post("/api/machine/power", json={"action": "shutdown"})).status_code == 409
    assert agent.calls == []


@pytest.mark.parametrize("body", [{"action": "halt"}, {}, {"action": "shutdown", "value": 5},
                                  {"action": "shutdown", "reason": "x" * 301}])
async def test_a_bad_request_is_refused(client, agent, body):
    assert (await client.post("/api/machine/power", json=body)).status_code == 422


@pytest.mark.parametrize("action", ["shutdown", "reboot"])
async def test_a_single_action_can_never_be_a_shutdown(client, agent, action):
    res = await client.post("/api/machine/actions", json={"action": action})
    assert res.status_code == 422


# ── Carrying it out ───────────────────────────────────────────────

async def test_it_is_given_up_untried_long_after_the_confirm(client, agent, db, told):
    filed = await file(client)
    await approve_and_confirm(client, filed["key"])
    late = morpheus.POWER_WITHIN + timedelta(seconds=30)
    await db.execute("update approval_requests set responded_at = responded_at - $1::interval",
                     late)
    assert (await carry_out())["failed"] == 1
    assert agent.posted() == []
    said = [m for m in told if filed["key"] in m]
    assert len(said) == 1 and "was dropped" in said[0]
    assert f"within {int(morpheus.POWER_WITHIN.total_seconds() // 60)} minutes" in said[0]
    assert "If Morpheus was down the whole time, it was never sent" in said[0]
    # Not counted: nothing was tried
    assert await db.fetchval("select level from action_levels where type = 'machine.shutdown'") \
        in (None, "L3")


async def test_the_window_is_checked_again_after_a_slow_health_check(client, agent, db, told,
                                                                  monkeypatch):
    from src import approvals
    filed = await file(client)
    await approve_and_confirm(client, filed["key"])
    real, shift = approvals.now, []
    monkeypatch.setattr(approvals, "now", lambda: real() + sum(shift, timedelta()))
    # Within the window when the round starts; past it once /health has answered
    agent.on_health = lambda: shift.append(morpheus.POWER_WITHIN + timedelta(seconds=1))
    assert (await carry_out())["failed"] == 1
    assert agent.posted() == []
    # Not sent in this round: Hunter isn't told the PC may be going down
    said = [m for m in told if filed["key"] in m]
    assert len(said) == 1 and "wasn't sent" in said[0]
    assert "may or may not have happened" not in said[0]
    assert await db.fetchval("select outcome_by from approval_requests") == "morpheus (not counted)"


async def test_an_approved_request_runs_past_its_filing_expiry(client, agent, db):
    # expires_at only ends a request still waiting for Hunter; once confirmed, only the
    # 5 minutes after the confirm count
    filed = await file(client)
    await approve_and_confirm(client, filed["key"])
    await db.execute("update approval_requests set expires_at = now() - interval '1 minute'")
    assert (await carry_out())["ok"] == 1


async def test_approved_in_its_last_seconds_the_confirm_still_counts(client, agent, db):
    filed = await file(client)
    await db.execute("update approval_requests set expires_at = now() + interval '5 seconds'")
    res = await client.post(f"/api/approvals/{filed['key']}/approve")
    assert res.json()["status"] == "awaiting_confirm"
    # The filing would have run out before the code's 60 seconds: it now lasts as long
    assert await db.fetchval("select expires_at >= confirm_expires_at from approval_requests")
    # Past the old deadline (5 seconds on), the code sent in time still confirms it
    await asyncio.sleep(6)
    from src import approvals
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        await approvals.expire_due(session)
    assert await db.fetchval("select status from approval_requests") == "awaiting_confirm"
    res = await client.post(f"/api/approvals/{filed['key']}/confirm",
                            json={"code": res.json()["confirm_code"]})
    assert res.status_code == 200, res.text
    assert (await carry_out())["ok"] == 1


async def test_an_answer_that_may_not_be_true_is_not_counted(client, agent, db, told):
    agent.unsure = "reboot"
    filed = await file(client, "reboot")
    await approve_and_confirm(client, filed["key"])
    assert (await carry_out())["failed"] == 1
    assert await db.fetchval("select level from action_levels where type = 'machine.reboot'") \
        in (None, "L3")
    assert any("may or may not have happened" in m for m in told)
    # The agent's own reason goes to Hunter too
    assert any("shutdown.exe did not finish in 20 seconds" in m for m in told)


async def test_one_windows_already_had_is_told_as_not_added_and_not_counted(client, agent, db,
                                                                          told):
    agent.not_added = "reboot"
    filed = await file(client, "reboot")
    await approve_and_confirm(client, filed["key"])
    assert (await carry_out())["failed"] == 1
    assert await db.fetchval("select level from action_levels where type = 'machine.reboot'") \
        in (None, "L3")
    said = [m for m in told if filed["key"] in m]
    assert len(said) == 1 and "wasn't done" in said[0] and "wasn't added" in said[0]
    assert "may or may not" not in said[0]
    # Not sent again in a later round
    assert (await carry_out()) == {"ok": 0, "failed": 0, "waiting": 0}
    assert agent.posted().count(("reboot", None)) == 1


async def test_a_repeated_answer_gives_no_new_countdown(client, agent, told):
    agent.repeated = True
    filed = await file(client)
    await approve_and_confirm(client, filed["key"])
    assert (await carry_out())["ok"] == 1
    said = [m for m in told if filed["key"] in m]
    assert len(said) == 1 and "seconds" not in said[0]
    assert "once the notice that began when the agent scheduled it ends" in said[0]


async def test_within_the_window_it_still_runs(client, agent, db):
    filed = await file(client)
    await approve_and_confirm(client, filed["key"])
    await db.execute("update approval_requests set responded_at = responded_at - $1::interval",
                     morpheus.POWER_WITHIN - timedelta(seconds=30))
    assert (await carry_out())["ok"] == 1


async def test_an_agent_down_at_the_time_makes_it_wait(client, agent, db):
    filed = await file(client)
    await approve_and_confirm(client, filed["key"])
    agent.down = True
    assert (await carry_out())["waiting"] == 1
    assert await db.fetchval("select outcome from approval_requests") is None
    agent.down = False
    assert (await carry_out())["ok"] == 1


async def test_turned_off_at_the_agent_since_filing_it_is_not_sent(client, agent, db, told):
    filed = await file(client)
    await approve_and_confirm(client, filed["key"])
    del agent.choices["shutdown"]
    assert (await carry_out())["failed"] == 1
    assert agent.posted() == []
    assert any("allow_shutdown" in m and "keeps its level" in m for m in told)
    assert await db.fetchval("select level from action_levels where type = 'machine.shutdown'") \
        in (None, "L3")


async def test_a_failure_drops_it_to_l1_until_hunter_brings_it_back_to_l3(client, agent, db,
                                                                         told, bot):
    agent.failed = "shutdown"
    filed = await file(client)
    await approve_and_confirm(client, filed["key"])
    assert (await carry_out())["failed"] == 1
    assert await db.fetchval("select level from action_levels where type = 'machine.shutdown'") == "L1"
    assert any("machine.shutdown drops back from L3 to L1" in m
               and "To bring it back to L3: /promote machine.shutdown" in m for m in told)
    # Only a suggestion now: filed, but never carried out
    agent.failed = None
    reply = await send(bot, "/shutdown")
    assert "is only a suggestion (L1)" in reply and "Do it at the PC yourself" in reply
    assert "/promote machine.shutdown" in reply
    key = reply.split()[0]
    assert (await client.post(f"/api/approvals/{key}/approve")).json()["status"] == "approved"
    assert await carry_out() == {"ok": 0, "failed": 0, "waiting": 0}
    # The other one keeps its own level
    assert (await file(client, "reboot"))["level"] == "L3"
    # Hunter brings it back from L1, to L3 with its confirm code, with no clean runs needed
    res = await client.post("/api/approvals/levels/machine.shutdown/promote")
    assert res.status_code == 200, res.text
    assert res.json()["level"] == "L3"
    assert await db.fetchval("select level from action_levels where type = 'machine.shutdown'") == "L3"
    again = await file(client)
    assert again["level"] == "L3"
    await approve_and_confirm(client, again["key"])
    assert (await carry_out())["ok"] == 1
    # And never higher: at L3 /promote is refused
    res = await client.post("/api/approvals/levels/machine.shutdown/promote")
    assert res.status_code == 409 and "never higher" in res.json()["detail"]
    assert await db.fetchval("select level from action_levels where type = 'machine.shutdown'") == "L3"


@pytest.mark.parametrize("kind", ["machine.shutdown", "machine.reboot"])
async def test_promote_never_moves_it_past_l3(client, kind):
    res = await client.post(f"/api/approvals/levels/{kind}/promote")
    assert res.status_code == 409 and "never higher" in res.json()["detail"]
    assert rules.back_from_l1(kind) and rules.is_fixed(kind)


def test_only_shutdown_and_restart_come_back_from_l1():
    # The other fixed types still never move up
    for kind in ("money.spend", "secrets.rotate", "deploy.apex", "outreach.email"):
        assert rules.is_fixed(kind) and not rules.back_from_l1(kind)


@pytest.mark.parametrize("kind,proposed", [
    ("machine.shutdown", {"action": "reboot"}),
    ("machine.shutdown", {"action": "shutdown", "value": "now"}),
    ("machine.reboot", {"action": "power_plan", "value": "balanced"}),
    ("machine.reboot", {"mode": "normal"}),
    ("machine.control", {"action": "shutdown"}),
    ("machine.control", {"action": "reboot", "value": None}),
    ("machine.scheduled_mode", {"action": "shutdown"}),
])
async def test_from_the_generic_route_only_its_own_action_runs(client, agent, db, kind, proposed):
    res = await client.post("/api/approvals", json={
        "type": kind, "title": "odd", "description": "odd", "requested_by": "test",
        "proposed_action": proposed})
    assert res.status_code == 201, res.text
    key = res.json()["key"]
    if res.json()["level"] == "L3":
        await approve_and_confirm(client, key)
    elif res.json()["status"] == "pending":  # an L4 is approved at once
        await approve(client, key)
    assert (await carry_out())["failed"] == 1
    assert agent.posted() == []


@pytest.mark.parametrize("kind,action", [("machine.shutdown", "shutdown"),
                                         ("machine.reboot", "reboot")])
@pytest.mark.parametrize("asked", ["L2", "L4"])
async def test_filed_by_the_generic_route_as_its_own_type_it_runs(client, agent, kind, action,
                                                                  asked):
    res = await client.post("/api/approvals", json={
        "type": kind, "title": "Power", "description": "Power",
        "requested_by": "test", "proposed_action": {"action": action}, "max_level": asked})
    assert res.json()["level"] == "L3"  # never less of Hunter, with its code
    await approve_and_confirm(client, res.json()["key"])
    assert (await carry_out())["ok"] == 1
    assert agent.posted() == [(action, None)]


async def test_it_waits_behind_a_mode_approved_before_it(client, agent):
    agent.busy = "display_timeout"
    mode = (await client.post("/api/machine/mode", json={"mode": "normal"})).json()["key"]
    await approve(client, mode)
    power = (await file(client))["key"]
    await approve_and_confirm(client, power)
    assert await carry_out() == {"ok": 0, "failed": 0, "waiting": 2}
    assert ("shutdown", None) not in agent.posted()
    agent.busy = None
    assert (await carry_out())["ok"] == 2
    assert agent.posted()[-1] == ("shutdown", None)


def test_what_hunter_is_told():
    assert morpheus.power_summary("shutdown", 90).startswith(
        "the PC shuts down 90 seconds after Windows scheduled it")
    assert morpheus.power_summary("reboot", None).startswith(
        "the PC restarts after the notice in the agent's settings")
    assert "seconds" not in morpheus.power_summary("shutdown", True)


# ── Austin ────────────────────────────────────────────────────────

@pytest.mark.parametrize("text,kind,what", [
    ("/shutdown", "machine.shutdown", "shut the PC down"),
    ("/reboot new driver", "machine.reboot", "restart the PC"),
])
async def test_austin_files_it_and_says_what_comes_next(bot, agent, db, text, kind, what):
    reply = await send(bot, text)
    row = await db.fetchrow("select number, type, level, requested_by, description "
                            "from approval_requests")
    key = f"A-{row['number']}"
    assert (row["type"], row["level"], row["requested_by"]) == (kind, "L3", "hunter")
    assert reply == (f"Asked to {what}: {key} (L3). To go ahead, /approve {key}, then send the "
                     f"/confirm line it gives you within 60 seconds. APEX then sends it to the "
                     f"Windows agent at a once-a-minute round, after any older approved request. "
                     f"If APEX hasn't sent it 5 minutes after the confirm, it drops it. "
                     f"Windows gives its notice before it goes. /reject {key} drops it.")
    if "driver" in text:
        assert "new driver" in row["description"]
    assert agent.posted() == []


async def test_austin_s_approve_and_confirm_carry_it_out(bot, agent, db):
    reply = await send(bot, "/reboot")
    key = reply.split(": ")[1].split()[0]
    approved = await send(bot, f"/approve {key}")
    assert f"/confirm {key} " in approved
    code = approved.rsplit(" ", 1)[1]
    assert (await send(bot, f"/confirm {key} {code}")).startswith(f"{key} approved")
    assert (await carry_out())["ok"] == 1
    assert agent.posted() == [("reboot", None)]


async def test_an_edited_message_asks_for_nothing(bot, agent, db):
    assert (await send(bot, "/shutdown", edited=True)).startswith("Edited messages are not acted on")
    assert await db.fetchval("select count(*) from approval_requests") == 0


async def test_austin_says_why_the_agent_cannot_do_it(bot, agent):
    del agent.choices["reboot"]
    reply = await send(bot, "/reboot")
    assert reply.startswith("Could not ask to restart the PC (422)") and "allow_reboot" in reply


def test_both_commands_are_in_the_command_list_and_the_readme():
    from pathlib import Path
    from src.telegram_bot.bot import COMMANDS
    readme = (Path(__file__).resolve().parent.parent / "README.md").read_text()
    for name in ("shutdown", "reboot"):
        assert name in COMMANDS
        assert f"\n{name} - " in readme
