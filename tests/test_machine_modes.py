"""The four machine modes (src/machine/modes.py): one approval request each, carried out by the
Windows agent step by step, from the API, Austin's /mode and the Machine page."""
import json

import httpx
import pytest

from src.api.schemas import MachineModeIn
from src.machine import modes, morpheus
from tests.conftest import MORPHEUS_KEY
from tests.test_austin_projects import bot, send  # noqa: F401 (bot is a fixture)
from tests.test_morpheus_api import FakeAgent, approve, told  # noqa: F401 (told is a fixture)

ALL_CHOICES = {"power_plan": ["balanced", "high_performance", "power_saver"],
               "display_timeout": {"min": 0, "max": 240}, "fan_config": [], "rgb_profile": [],
               "ups_status": None}


class ModesAgent(FakeAgent):
    """The agent with settings like morpheus.example.json, and a step that can be refused."""

    def __init__(self):
        super().__init__()
        self.choices, self.refuse, self.busy = dict(ALL_CHOICES), None, None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        response = super().__call__(request)
        if request.url.path == "/health":
            return response
        action = self.calls[-1][3]["action"]
        if action == self.refuse:
            # 422: the agent's settings refused it (server.py), the answer that counts
            return httpx.Response(422, json={"refused": f"{action}: not allowed"})
        if action == self.busy:
            return httpx.Response(503, json={"failed": "another action is still running"})
        return response

    def posted(self):
        return [(c[3]["action"], c[3]["value"]) for c in self.calls if c[1] == "/actions"]


@pytest.fixture
def agent(monkeypatch):
    fake = ModesAgent()
    real = morpheus.call

    async def call(method, path, body=None, transport=None, **kw):
        return await real(method, path, body, transport=fake.transport(), **kw)
    monkeypatch.setattr(morpheus, "call", call)
    return fake


async def carry_out():
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        return await morpheus.carry_out_approved(session)


# ── The modes themselves ──────────────────────────────────────────

def test_the_four_modes_use_only_the_agent_s_own_actions():
    from windows.morpheus_agent.actions import ALLOWED
    assert [m.label for m in modes.MODES.values()] == [
        "Normal", "Quiet Build", "Covert", "High Performance"]
    for mode in modes.MODES.values():
        steps = mode.steps()
        assert [s["action"] for s in steps[:2]] == ["power_plan", "display_timeout"]
        assert {s["action"] for s in steps} <= set(ALLOWED) - {"ups_status"}
        # The example settings' plans, and a timeout the agent's default maximum allows
        assert mode.power_plan in ALL_CHOICES["power_plan"] and 0 <= mode.display_timeout <= 240


def test_the_api_takes_exactly_the_modes_names():
    assert set(MachineModeIn.model_fields["mode"].annotation.__args__) == set(modes.MODES)


def test_fans_and_lights_join_a_mode_once_the_agent_lists_them():
    mode = modes.Mode("x", "X", "x", power_plan="balanced", display_timeout=5,
                      fan_config="Quiet", rgb_profile="Off")
    actions = lambda steps: [s["action"] for s in steps]  # noqa: E731
    base = ["power_plan", "display_timeout"]
    # The agent not reached, or nothing set up: the base steps only
    assert actions(mode.steps()) == base
    assert actions(mode.steps(ALL_CHOICES)) == base
    assert actions(mode.left_out(ALL_CHOICES)) == ["fan_config", "rgb_profile"]
    assert actions(mode.steps({**ALL_CHOICES, "rgb_profile": ["Off"]})) == base + ["rgb_profile"]
    full = {**ALL_CHOICES, "fan_config": ["Quiet", "Loud"], "rgb_profile": ["Off"]}
    assert actions(mode.steps(full)) == base + ["fan_config", "rgb_profile"]
    assert mode.steps(full) == mode.all_steps() and mode.left_out(full) == []
    # A name the agent lists under another action doesn't count
    assert actions(mode.steps({**ALL_CHOICES, "fan_config": ["Off"]})) == base


def test_each_mode_names_its_fan_config_and_rgb_profile_after_itself():
    for mode in modes.MODES.values():
        assert mode.extra_steps() == [{"action": "fan_config", "value": mode.name},
                                      {"action": "rgb_profile", "value": mode.name}]
        # Names the agent's settings take (config.CHOICE)
        from windows.morpheus_agent.config import CHOICE
        assert CHOICE.match(mode.name)


def test_a_request_s_steps_must_be_the_mode_s_own():
    mode = modes.MODES["covert_sleep"]
    base, (fan, rgb) = mode.base_steps(), mode.extra_steps()
    for steps in (base, base + [fan], base + [rgb], base + [fan, rgb]):
        assert mode.allows(steps)
    for steps in (None, [], base[:1], base[::-1], base + [rgb, fan], base + [fan, fan],
                  base + [{"action": "fan_config", "value": "high_performance"}],
                  base + [{"action": "ups_status", "value": None}],
                  [{"action": "fan_config", "value": "covert_sleep"}] + base):
        assert not mode.allows(steps), steps


@pytest.mark.parametrize("word,name", [
    ("normal", "normal"), ("Quiet", "quiet_build"), ("quiet build", "quiet_build"),
    ("covert", "covert_sleep"), ("Covert-Sleep", "covert_sleep"), ("high", "high_performance"),
    ("HIGH_PERFORMANCE", "high_performance"), ("turbo", None), ("", None)])
def test_find(word, name):
    found = modes.find(word)
    assert (found.name if found else None) == name


# ── Asking for a mode ─────────────────────────────────────────────

async def test_the_modes_are_listed(client, agent):
    state = (await client.get("/api/machine/modes")).json()
    assert [m["name"] for m in state["modes"]] == list(modes.MODES)
    assert state["modes"][2]["steps"] == [{"action": "power_plan", "value": "power_saver"},
                                          {"action": "display_timeout", "value": 1}]
    assert (state["current"], state["waiting"]) == (None, None)


async def test_a_mode_waits_for_hunter_then_runs_its_steps_in_order(client, agent, db):
    res = await client.post("/api/machine/mode", json={"mode": "quiet_build", "reason": "build"})
    assert res.status_code == 201, res.text
    filed = res.json()
    assert (filed["level"], filed["status"], filed["outcome"]) == ("L2", "pending", None)
    assert agent.posted() == []  # nothing before the OK
    state = (await client.get("/api/machine/modes")).json()
    assert state["waiting"]["mode"] == "quiet_build" and state["waiting"]["status"] == "pending"
    await approve(client, filed["key"])
    assert (await carry_out())["ok"] == 1
    assert (await carry_out())["ok"] == 0  # once
    assert agent.posted() == [("power_plan", "balanced"), ("display_timeout", 10)]
    assert all(c[2] == MORPHEUS_KEY for c in agent.calls)
    row = await db.fetchrow("select type, title, description, outcome from approval_requests")
    assert (row["type"], row["outcome"]) == ("machine.mode", "ok")
    assert row["title"] == "Morpheus: switch to Quiet Build mode"
    assert "Switch the Windows power plan: balanced, then Set when the display turns off: 10" \
        in row["description"] and "build" in row["description"]
    state = (await client.get("/api/machine/modes")).json()
    assert (state["current"]["mode"], state["current"]["key"]) == ("quiet_build", filed["key"])
    assert state["waiting"] is None


@pytest.mark.parametrize("mode,choices,why", [
    ("covert_sleep", {"power_plan": ["balanced"]}, "power_plan must be one of: balanced"),
    ("normal", {"display_timeout": {"min": 0, "max": 5}}, "display_timeout must be 0 to 5"),
])
async def test_a_mode_the_agent_s_settings_lack_is_turned_down_before_filing(client, agent, db,
                                                                             mode, choices, why):
    agent.choices.update(choices)
    res = await client.post("/api/machine/mode", json={"mode": mode})
    assert res.status_code == 422 and why in res.json()["detail"]
    assert "morpheus.json" in res.json()["detail"]
    assert await db.fetchval("select count(*) from approval_requests") == 0
    assert agent.posted() == []


async def test_while_the_agent_is_down_no_mode_is_filed(client, agent, db):
    agent.down = True
    res = await client.post("/api/machine/mode", json={"mode": "normal"})
    assert res.status_code == 503 and "isn't answering" in res.json()["detail"]
    assert await db.fetchval("select count(*) from approval_requests") == 0


async def test_a_scheduled_mode_is_filed_while_the_agent_is_down(agent):
    agent.down = True
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        req = await morpheus.request_mode(session, modes.MODES["normal"], requested_by="test",
                                          scheduled=True)
    assert (req.status, req.outcome) == ("approved", None)  # it waits for the agent


async def test_without_the_key_no_mode_is_filed(client, agent, monkeypatch):
    from src.config import get_settings
    monkeypatch.setattr(get_settings(), "apex_morpheus_key", "")
    assert (await client.post("/api/machine/mode", json={"mode": "normal"})).status_code == 409
    assert agent.calls == []


@pytest.mark.parametrize("body", [{"mode": "turbo"}, {}, {"mode": "normal", "steps": []},
                                  {"mode": "normal", "reason": "x" * 301}])
async def test_a_bad_mode_request_is_refused(client, agent, body):
    assert (await client.post("/api/machine/mode", json=body)).status_code == 422


async def test_a_refused_step_fails_the_mode_and_stops_the_rest(client, agent, db, told):
    agent.refuse = "power_plan"
    key = (await client.post("/api/machine/mode", json={"mode": "high_performance"})).json()["key"]
    await approve(client, key)
    assert (await carry_out())["failed"] == 1
    assert agent.posted() == [("power_plan", "high_performance")]
    # Refused on its first step: nothing was set, so no halfway note
    assert not any("stopped halfway" in m for m in told)
    assert await db.fetchval("select level from action_levels where type = 'machine.mode'") == "L1"
    assert (await client.get("/api/machine/modes")).json()["current"] is None


async def test_a_mode_refused_halfway_says_what_was_set(client, agent, told):
    agent.refuse = "display_timeout"
    key = (await client.post("/api/machine/mode", json={"mode": "quiet_build"})).json()["key"]
    await approve(client, key)
    assert (await carry_out())["failed"] == 1
    halfway = [m for m in told if "stopped halfway" in m]
    assert len(halfway) == 1 and key in halfway[0]
    assert "Switch the Windows power plan: balanced" in halfway[0]
    assert "Asking for the mode again does every step again." in halfway[0]


@pytest.mark.parametrize("step, fans", [("power_plan", None), ("fan_config", None), ("rgb_profile", True)])
async def test_a_failed_mode_says_what_became_of_its_fans(client, agent, db, step, fans):
    """The fan curve check goes by it: after a mode that failed, which profile is on?"""
    agent.choices |= {"fan_config": ["quiet_build"], "rgb_profile": ["quiet_build"]}
    agent.refuse = step
    key = (await client.post("/api/machine/mode", json={"mode": "quiet_build"})).json()["key"]
    await approve(client, key)
    assert (await carry_out())["failed"] == 1
    said = await db.fetch("select payload from events where kind = $1", morpheus.FAN_STEP)
    request = str(await db.fetchval("select id from approval_requests"))
    assert [json.loads(r["payload"]) for r in said] == (
        [{"request": request, "profile": "quiet_build", "done": True}] if fans else [])


async def test_a_fan_step_taken_out_of_the_settings_is_said_to_be_skipped(client, agent, db, monkeypatch):
    agent.choices |= {"fan_config": ["quiet_build"]}
    key = (await client.post("/api/machine/mode", json={"mode": "quiet_build"})).json()["key"]
    await approve(client, key)
    agent.choices |= {"fan_config": []}

    async def lost(*args, **kw):
        return None
    with monkeypatch.context() as down:  # not written down: an "ok" alone would read as done
        down.setattr(morpheus, "emit", lost)
        assert (await carry_out())["waiting"] == 1
    assert (await carry_out())["ok"] == 1
    said = json.loads(await db.fetchval("select payload from events where kind = $1", morpheus.FAN_STEP))
    assert said["skipped"] is True and said["done"] is False


async def test_a_fan_step_that_couldn_t_be_written_down_runs_again(client, agent, db, monkeypatch):
    """The lights fail after it: with the request closed, nobody would know which profile is on."""
    agent.choices |= {"fan_config": ["quiet_build"], "rgb_profile": ["quiet_build"]}
    agent.refuse = "rgb_profile"
    key = (await client.post("/api/machine/mode", json={"mode": "quiet_build"})).json()["key"]
    await approve(client, key)
    emit = morpheus.emit

    async def lost(kind, *args, **kw):
        return None if kind == morpheus.FAN_STEP else await emit(kind, *args, **kw)
    monkeypatch.setattr(morpheus, "emit", lost)
    assert (await carry_out())["waiting"] == 1
    monkeypatch.setattr(morpheus, "emit", emit)
    assert (await carry_out())["failed"] == 1
    assert json.loads(await db.fetchval("select payload from events where kind = $1", morpheus.FAN_STEP))["done"] is True


async def test_no_answer_to_the_fan_step_is_said_too(client, agent, db):
    agent.choices |= {"fan_config": ["normal"]}
    agent.busy = "fan_config"
    key = (await client.post("/api/machine/mode", json={"mode": "normal"})).json()["key"]
    await approve(client, key)
    assert (await carry_out())["waiting"] == 1
    assert json.loads(await db.fetchval("select payload from events where kind = $1", morpheus.FAN_STEP))["done"] is False


async def test_a_busy_agent_halfway_gets_every_step_again(client, agent, db):
    agent.busy = "display_timeout"
    key = (await client.post("/api/machine/mode", json={"mode": "normal"})).json()["key"]
    await approve(client, key)
    assert (await carry_out())["waiting"] == 1
    assert await db.fetchval("select outcome from approval_requests") is None
    agent.busy = None
    assert (await carry_out())["ok"] == 1
    assert agent.posted() == [("power_plan", "balanced"), ("display_timeout", 15),
                              ("power_plan", "balanced"), ("display_timeout", 15)]


async def test_a_later_request_never_overtakes_a_mode_switched_halfway(client, agent, db):
    agent.busy = "display_timeout"
    first = (await client.post("/api/machine/mode", json={"mode": "normal"})).json()["key"]
    second = (await client.post("/api/machine/mode", json={"mode": "high_performance"})).json()["key"]
    await approve(client, first)
    await approve(client, second)
    assert await carry_out() == {"ok": 0, "failed": 0, "waiting": 2}
    # The display step was answered "busy", and the second mode waits behind the first
    assert agent.posted() == [("power_plan", "balanced"), ("display_timeout", 15)]
    agent.busy = None
    assert (await carry_out())["ok"] == 2
    assert agent.posted()[2:] == [("power_plan", "balanced"), ("display_timeout", 15),
                                  ("power_plan", "high_performance"), ("display_timeout", 30)]
    state = (await client.get("/api/machine/modes")).json()
    assert (state["current"]["key"], state["waiting"]) == (second, None)


async def test_the_waiting_mode_shown_is_the_one_that_runs_next(client, agent):
    agent.busy = "display_timeout"
    first = (await client.post("/api/machine/mode", json={"mode": "normal"})).json()["key"]
    second = (await client.post("/api/machine/mode", json={"mode": "high_performance"})).json()["key"]
    await approve(client, first)
    await approve(client, second)
    await carry_out()
    waiting = (await client.get("/api/machine/modes")).json()["waiting"]
    assert (waiting["key"], waiting["status"]) == (first, "approved")


async def test_an_automatic_single_action_waits_behind_a_mode_switched_halfway(client, agent, db):
    agent.busy = "display_timeout"
    key = (await client.post("/api/machine/mode", json={"mode": "normal"})).json()["key"]
    await approve(client, key)
    assert (await carry_out())["waiting"] == 1
    agent.busy = None
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        # An L4 change filed now runs only after the mode before it, never between its steps
        req = await morpheus.request(session, "power_plan", "high_performance",
                                     requested_by="test", scheduled=True)
    assert (req.status, req.outcome) == ("approved", "ok")
    assert agent.posted()[2:] == [("power_plan", "balanced"), ("display_timeout", 15),
                                  ("power_plan", "high_performance")]


async def test_after_a_failure_modes_are_suggestions_until_promoted(client, agent, bot):
    agent.refuse = "display_timeout"
    key = (await client.post("/api/machine/mode", json={"mode": "normal"})).json()["key"]
    await approve(client, key)
    assert (await carry_out())["failed"] == 1
    agent.refuse = None
    reply = await send(bot, "/mode quiet")
    assert "is only a suggestion (L1)" in reply and "/promote machine.mode" in reply
    # An L1 request waits for nothing, approved or not
    assert (await client.get("/api/machine/modes")).json()["waiting"] is None
    res = await client.post("/api/approvals/levels/machine.mode/promote")
    assert res.status_code == 200, res.text
    filed = (await client.post("/api/machine/mode", json={"mode": "quiet_build"})).json()
    assert (filed["level"], filed["status"]) == ("L2", "pending")


@pytest.mark.parametrize("proposed", [
    {"mode": "normal", "steps": [{"action": "power_plan", "value": "high_performance"}]},
    {"mode": "turbo", "steps": []},
    {"mode": ["normal"]},
])
async def test_a_mode_with_other_steps_from_the_generic_route_does_not_run(client, agent, db,
                                                                         proposed):
    res = await client.post("/api/approvals", json={
        "type": "machine.mode", "title": "odd", "description": "odd", "requested_by": "test",
        "proposed_action": proposed})
    assert res.status_code == 201, res.text
    await approve(client, res.json()["key"])
    assert (await carry_out())["failed"] == 1
    assert agent.posted() == []


@pytest.mark.parametrize("mode", [["normal"], 5, "turbo", None])
async def test_an_odd_mode_from_the_generic_route_never_breaks_the_modes_page(client, agent,
                                                                             mode):
    res = await client.post("/api/approvals", json={
        "type": "machine.mode", "title": "odd", "description": "odd", "requested_by": "test",
        "proposed_action": {"mode": mode}})
    assert res.status_code == 201, res.text
    state = await client.get("/api/machine/modes")
    assert state.status_code == 200, state.text
    assert (state.json()["current"], state.json()["waiting"]) == (None, None)


async def test_a_scheduled_mode_runs_at_once(agent, db):
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        req = await morpheus.request_mode(session, modes.MODES["covert_sleep"],
                                          requested_by="test", scheduled=True)
    assert (req.type, req.level, req.status, req.outcome) == (
        "machine.scheduled_mode", "L4", "approved", "ok")
    assert agent.posted() == [("power_plan", "power_saver"), ("display_timeout", 1)]


# ── Austin ────────────────────────────────────────────────────────

async def test_mode_lists_the_modes(bot, agent):
    reply = await send(bot, "/mode")
    assert reply.startswith("No mode switched to yet.\nModes:\n/mode normal — Everyday use")
    assert "/mode quiet — " in reply and "/mode covert — " in reply and "/mode high — " in reply


async def test_mode_files_a_request_for_hunter_s_ok(bot, agent, client, db):
    reply = await send(bot, "/mode quiet long build tonight")
    row = await db.fetchrow("select number, type, requested_by, description from approval_requests")
    key = f"A-{row['number']}"
    assert reply == (f"Asked for Quiet Build mode: {key} (L2). /approve {key} to switch; it runs "
                     "within a minute of your OK.")
    assert (row["type"], row["requested_by"]) == ("machine.mode", "hunter")
    assert "long build tonight" in row["description"]
    assert f"Waiting: Quiet Build ({key}" in await send(bot, "/mode")
    await approve(client, key)
    await carry_out()
    assert (await send(bot, "/mode")).startswith(f"Last mode: Quiet Build ({key}, ")


@pytest.mark.parametrize("text", ["/mode turbo", "/mode on"])
async def test_mode_usage(bot, agent, text):
    assert (await send(bot, text)).startswith("Usage:\n/mode")


async def test_a_mode_is_not_asked_for_by_an_edited_message(bot, agent, db):
    assert (await send(bot, "/mode high", edited=True)).startswith("Edited messages are not acted on")
    assert await db.fetchval("select count(*) from approval_requests") == 0


async def test_mode_says_why_the_agent_cannot_do_it(bot, agent):
    agent.choices["power_plan"] = ["balanced"]
    reply = await send(bot, "/mode high")
    assert reply.startswith("Could not ask for the mode (422)") and "high_performance" in reply


def test_the_filed_reply():
    from src.telegram_bot.bot import mode_filed_reply
    filed = {"key": "A-3", "level": "L4", "status": "approved"}
    assert mode_filed_reply("Normal", {**filed, "outcome": "ok"}) == "Switched to Normal mode (A-3)."
    assert "failed" in mode_filed_reply("Normal", {**filed, "outcome": "failed"})
    assert "runs within a minute" in mode_filed_reply("Normal", {**filed, "outcome": None})


def test_every_mode_has_a_word_in_austin():
    from src.telegram_bot.bot import MODE_WORDS
    assert set(MODE_WORDS) == set(modes.MODES)
    assert all(modes.find(word).name == name for name, word in MODE_WORDS.items())


# ── Fans and lights in the modes ──────────────────────────────────

SET_UP = {"fan_config": ["normal", "quiet_build", "covert_sleep", "high_performance"],
          "rgb_profile": ["normal", "quiet_build", "covert_sleep", "high_performance"]}


async def test_a_mode_with_fans_and_lights_set_up_runs_them_last(client, agent, db):
    agent.choices.update(SET_UP)
    key = (await client.post("/api/machine/mode", json={"mode": "covert_sleep"})).json()["key"]
    row = await db.fetchrow("select description, proposed_action from approval_requests")
    assert "Switch the Fan Control config: covert_sleep, then Load an OpenRGB profile: " \
           "covert_sleep" in row["description"] and "Left out" not in row["description"]
    await approve(client, key)
    assert (await carry_out())["ok"] == 1
    assert agent.posted() == [("power_plan", "power_saver"), ("display_timeout", 1),
                              ("fan_config", "covert_sleep"), ("rgb_profile", "covert_sleep")]


async def test_a_mode_runs_without_the_fans_and_lights_windows_lacks_and_says_so(client, agent, db):
    agent.choices.update({"fan_config": ["quiet_build"], "rgb_profile": ["something_else"]})
    key = (await client.post("/api/machine/mode", json={"mode": "quiet_build"})).json()["key"]
    description = await db.fetchval("select description from approval_requests")
    assert "Left out, since it isn't in the Windows agent's settings yet: the OpenRGB profile " \
           "(quiet_build)" in description
    await approve(client, key)
    assert (await carry_out())["ok"] == 1
    assert agent.posted() == [("power_plan", "balanced"), ("display_timeout", 10),
                              ("fan_config", "quiet_build")]


async def test_a_scheduled_mode_filed_while_the_agent_is_down_sends_only_the_base_steps(agent, db):
    agent.choices.update(SET_UP)
    agent.down = True
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        req = await morpheus.request_mode(session, modes.MODES["normal"], requested_by="test",
                                          scheduled=True)
    assert "can't be checked while the agent isn't answering" in req.description
    agent.down = False
    assert (await carry_out())["ok"] == 1
    assert agent.posted() == [("power_plan", "balanced"), ("display_timeout", 15)]


async def test_a_fan_config_taken_out_of_windows_after_filing_is_left_out(client, agent, db, told):
    agent.choices.update(SET_UP)
    key = (await client.post("/api/machine/mode", json={"mode": "normal"})).json()["key"]
    agent.choices["fan_config"] = []
    await approve(client, key)
    # The rest of the mode runs, as filing it now would; Hunter is told what was left out
    assert (await carry_out())["ok"] == 1
    assert agent.posted() == [("power_plan", "balanced"), ("display_timeout", 15),
                              ("rgb_profile", "normal")]
    assert any(m.startswith(f"{key} (Morpheus: switch to Normal mode) ran without the Fan "
                            "Control config (normal)") for m in told)


async def test_the_modes_page_says_which_fans_and_lights_are_set_up(client, agent):
    agent.choices.update({"fan_config": ["high_performance"], "rgb_profile": []})
    state = (await client.get("/api/machine/modes")).json()
    assert state["agent_reachable"] is True
    high = state["modes"][3]
    assert high["steps"][-1] == {"action": "fan_config", "value": "high_performance"}
    assert high["extras"] == [
        {"action": "fan_config", "value": "high_performance", "set_up": True},
        {"action": "rgb_profile", "value": "high_performance", "set_up": False}]
    agent.down = True
    state = (await client.get("/api/machine/modes")).json()
    assert state["agent_reachable"] is False
    assert [e["set_up"] for e in state["modes"][3]["extras"]] == [None, None]
    assert [s["action"] for s in state["modes"][3]["steps"]] == ["power_plan", "display_timeout"]


async def test_a_halfway_note_still_names_what_was_left_out(client, agent, told):
    agent.choices.update(SET_UP)
    key = (await client.post("/api/machine/mode", json={"mode": "normal"})).json()["key"]
    agent.choices["fan_config"] = []
    agent.refuse = "rgb_profile"
    await approve(client, key)
    assert (await carry_out())["failed"] == 1
    halfway = [m for m in told if "stopped halfway" in m]
    assert halfway and "Left out before it started, no longer in the Windows agent's settings: " \
                       "the Fan Control config (normal)." in halfway[0]


async def test_an_agent_that_lists_no_fan_configs_at_all_is_sent_none(client, agent, db):
    agent.choices.update(SET_UP)
    key = (await client.post("/api/machine/mode", json={"mode": "normal"})).json()["key"]
    del agent.choices["fan_config"]  # an agent whose /health has no such key
    await approve(client, key)
    assert (await carry_out())["ok"] == 1
    assert ("fan_config", "normal") not in agent.posted()
    assert agent.posted()[:2] == [("power_plan", "balanced"), ("display_timeout", 15)]


async def test_a_base_step_windows_no_longer_allows_still_stops_the_mode(client, agent, db):
    agent.choices.update(SET_UP)
    key = (await client.post("/api/machine/mode", json={"mode": "normal"})).json()["key"]
    agent.choices["power_plan"] = ["power_saver"]
    await approve(client, key)
    assert (await carry_out())["failed"] == 1
    assert agent.posted() == []  # nothing sent, and not counted against the mode's level
    assert await db.fetchval(
        "select count(*) from action_levels where type = 'machine.mode' and level = 'L1'") == 0


async def test_a_mode_refused_on_its_first_step_tells_hunter_why(client, agent, told):
    agent.refuse = "power_plan"
    key = (await client.post("/api/machine/mode", json={"mode": "normal"})).json()["key"]
    await approve(client, key)
    assert (await carry_out())["failed"] == 1
    assert any(m.startswith(f"{key} (Morpheus: switch to Normal mode) failed. Morpheus: "
                            "power_plan: not allowed") for m in told)


@pytest.mark.parametrize("extra", [
    [{"action": "rgb_profile", "value": "normal"}, {"action": "fan_config", "value": "normal"}],
    [{"action": "fan_config", "value": "covert_sleep"}],
    [{"action": "rgb_profile", "value": "Rainbow"}],
])
async def test_a_mode_with_fans_or_lights_not_its_own_does_not_run(client, agent, extra):
    agent.choices.update({**SET_UP, "rgb_profile": SET_UP["rgb_profile"] + ["Rainbow"]})
    steps = modes.MODES["normal"].base_steps() + extra
    res = await client.post("/api/approvals", json={
        "type": "machine.mode", "title": "odd", "description": "odd", "requested_by": "test",
        "proposed_action": {"mode": "normal", "steps": steps}})
    assert res.status_code == 201, res.text
    await approve(client, res.json()["key"])
    assert (await carry_out())["failed"] == 1
    assert agent.posted() == []
