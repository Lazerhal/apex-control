"""The UPS watch, the power event log and the UPS-safe shutdown flow (src/machine/power.py and
src/machine/ups.py), proven with a simulated power loss: a fake UPS, a clock the test moves, and
steps that record what they were asked to do."""
import asyncio
import json
import re
import struct
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from src.config import Settings, get_settings
from src.machine import power, ups
from src.machine.power_rules import EVENT_KINDS, STEPS
from src.machine.ups import UpsReading, UpsUnreadable
from tests.test_austin_projects import bot, message  # noqa: F401 (bot is a fixture)
from tests.test_morpheus_api import FakeAgent, approve, told  # noqa: F401 (told is a fixture)

START = datetime(2026, 12, 22, 21, 0, tzinfo=timezone.utc)
OWNER_BOT = {"X-Bot-Auth": "test-owner-bot-key-0123456789-abcdefgh", "X-Telegram-User": "1"}


class Clock:
    def __init__(self, at=START):
        self.at = at

    def __call__(self):
        return self.at

    def move(self, **kw):
        self.at += timedelta(**kw)


class FakeUps:
    """A UPS the test sets: on mains, on battery, low, or not answering."""

    def __init__(self, clock):
        self.clock, self.reading, self.problem = clock, None, None
        self.mains()

    def mains(self, charge=100.0, runtime=45.0):
        self.reading, self.problem = dict(on_battery=False, charge_pct=charge,
                                          runtime_min=runtime), None

    def battery(self, charge=80.0, runtime=30.0, low=False):
        self.reading, self.problem = dict(on_battery=True, charge_pct=charge, runtime_min=runtime,
                                          low_battery=low), None

    def gone(self, why="nut did not answer"):
        self.problem = why

    async def __call__(self, db):
        if self.problem:
            raise UpsUnreadable(self.problem)
        return UpsReading(source="nut", read_at=self.clock(), **self.reading)


class FakeSteps(power.Steps):
    """Records each step; the shutdown answers as the test says."""

    def __init__(self):
        super().__init__(dry=False)
        self.done, self.answer, self.fail, self.started = [], None, set(), []

    async def pause(self, db):
        return await self._step("pause")

    async def save(self, db):
        return await self._step("save")

    async def stop(self, db):
        return await self._step("stop")

    async def _step(self, name):
        self.done.append(name)
        if name in self.fail:
            raise power.StepFailed(f"{name} broke")
        return f"{name} done"

    async def shutdown(self, db, key):
        self.done.append("shutdown")
        return self.answer or power.ShutdownAnswer(True, "Windows shuts down in 60 seconds")

    async def start_stopped(self):
        self.started.append(True)
        return ["litellm-litellm-1"]


@pytest.fixture
def settings(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "ups_source", "nut")
    monkeypatch.setattr(s, "ups_shutdown", True)
    monkeypatch.setattr(s, "ups_cancel_minutes", 5)
    monkeypatch.setattr(s, "ups_critical_charge_pct", 30)
    monkeypatch.setattr(s, "ups_critical_runtime_min", 8)
    # The machine booted before the test's clock: no flow counts as followed by a reboot
    monkeypatch.setattr(power, "booted_at", lambda: START - timedelta(hours=1))
    monkeypatch.setattr(power, "windows_booted_at", windows_booted(START - timedelta(hours=1)))
    return s


def windows_booted(when):
    """Windows' boot time as the agent's /health would give it (None: no answer)."""
    async def booted():
        return when
    return booted


@pytest.fixture
def sim(settings, told):
    clock = Clock()
    fake = FakeUps(clock)
    steps = FakeSteps()
    run = power.Round(read=fake, steps=steps, clock=clock)

    async def round_():
        from src.db.session import AsyncSessionLocal
        async with AsyncSessionLocal() as db:
            return await power.watch_round(db, run)
    return SimpleNamespace(clock=clock, ups=fake, steps=steps, run=run, round=round_, told=told)


async def kinds(db):
    return [r["kind"] for r in await db.fetch("select kind from power_events order by id")]


async def row(db):
    return await db.fetchrow("select * from power_state where id = 1")


# ── Reading the UPS ───────────────────────────────────────────────

def test_nut_s_answer():
    lines = ['BEGIN LIST VAR ups', 'VAR ups battery.charge "64"', 'VAR ups battery.runtime "750"',
             'VAR ups ups.status "OB DISCHRG LB"', 'END LIST VAR ups']
    reading = ups.parse_nut(lines, "ups")
    assert (reading.on_battery, reading.charge_pct, reading.runtime_min, reading.low_battery) \
        == (True, 64.0, 12.5, True)
    assert ups.parse_nut(['VAR ups ups.status "OL CHRG"'], "ups").on_battery is False
    assert ups.parse_nut(['VAR ups ups.status "WAIT"'], "ups").on_battery is None
    with pytest.raises(UpsUnreadable, match="UNKNOWN-UPS"):
        ups.parse_nut(["ERR UNKNOWN-UPS"], "ups")
    with pytest.raises(UpsUnreadable, match="no ups.status"):
        ups.parse_nut(['VAR other ups.status "OB"'], "ups")


def test_apcupsd_s_report():
    report = ["APC      : 001,036,0866", "STATUS   : ONBATT LOWBATT", "BCHARGE  : 64.0 Percent",
              "TIMELEFT : 12.5 Minutes", "MODEL    : Smart-UPS 1500"]
    reading = ups.parse_apcupsd(report)
    assert (reading.on_battery, reading.charge_pct, reading.runtime_min, reading.low_battery) \
        == (True, 64.0, 12.5, True)
    assert ups.parse_apcupsd(["STATUS : ONLINE"]).on_battery is False
    with pytest.raises(UpsUnreadable, match="COMMLOST"):
        ups.parse_apcupsd(["STATUS : COMMLOST"])
    with pytest.raises(UpsUnreadable, match="no STATUS"):
        ups.parse_apcupsd(["BCHARGE : 1"])


async def _serve(handler):
    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


async def test_reading_a_nut_upsd(monkeypatch, settings):
    asked = []

    async def upsd(reader, writer):
        asked.append((await reader.readline()).decode())
        writer.write(b'BEGIN LIST VAR ups\nVAR ups ups.status "OL"\nVAR ups battery.charge "100"\n'
                     b'VAR ups battery.runtime "2700"\nEND LIST VAR ups\n')
        await writer.drain()
        await reader.readline()  # LOGOUT
        writer.close()
    server, port = await _serve(upsd)
    monkeypatch.setattr(settings, "ups_port", port)
    async with server:
        reading = await ups.read()
    assert asked == ["LIST VAR ups\n"]
    assert (reading.source, reading.on_battery, reading.charge_pct, reading.runtime_min) \
        == ("nut", False, 100.0, 45.0)
    assert reading.read_at is not None


async def test_reading_apcupsd(monkeypatch, settings):
    asked = []

    async def nis(reader, writer):
        (size,) = struct.unpack(">H", await reader.readexactly(2))
        asked.append(await reader.readexactly(size))
        for line in (b"STATUS   : ONBATT\n", b"BCHARGE  : 77.0 Percent\n",
                     b"TIMELEFT : 20.0 Minutes\n"):
            writer.write(struct.pack(">H", len(line)) + line)
        writer.write(struct.pack(">H", 0))
        await writer.drain()
        writer.close()
    server, port = await _serve(nis)
    monkeypatch.setattr(settings, "ups_source", "apcupsd")
    monkeypatch.setattr(settings, "ups_port", port)
    async with server:
        reading = await ups.read()
    assert asked == [b"status"]
    assert (reading.on_battery, reading.charge_pct, reading.runtime_min) == (True, 77.0, 20.0)


async def test_a_daemon_that_does_not_answer_is_unreadable(monkeypatch, settings):
    server, port = await _serve(lambda r, w: None)
    server.close()
    await server.wait_closed()
    monkeypatch.setattr(settings, "ups_port", port)
    with pytest.raises(UpsUnreadable, match="did not answer"):
        await ups.read()


async def test_a_host_that_is_no_longer_this_pc_is_never_read(monkeypatch, settings):
    monkeypatch.setattr(settings, "ups_host", "192.168.1.50")
    monkeypatch.setattr(ups, "agent_host_is_local", lambda host: False)
    with pytest.raises(UpsUnreadable, match="no longer this PC"):
        await ups.read()


@pytest.mark.parametrize("host,ok", [("127.0.0.1", True), ("localhost", True),
                                     ("172.24.16.1", True), ("8.8.8.8", False),
                                     ("ups.example.com", False)])
def test_ups_host_must_be_this_pc(host, ok):
    if ok:
        assert Settings(ups_host=host).ups_host == host
    else:
        with pytest.raises(ValueError, match="UPS_HOST"):
            Settings(ups_host=host)


def test_ups_name_and_projects():
    with pytest.raises(ValueError, match="UPS_NAME"):
        Settings(ups_name="ups\nLOGOUT")
    assert Settings(ups_stop_projects=" litellm, ,hermes,litellm").ups_stop_project_list == [
        "litellm", "hermes"]


async def test_the_windows_agent_s_readings(anon, settings, monkeypatch):
    from tests.conftest import MORPHEUS_KEY
    monkeypatch.setattr(settings, "ups_source", "morpheus")
    res = await anon.post("/api/machine/readings", headers={"X-Bot-Auth": MORPHEUS_KEY}, json={
        "source": "windows", "readings": [{"sensor": "ups.on_battery", "value": 1},
                                          {"sensor": "ups.charge_pct", "value": 71},
                                          {"sensor": "ups.runtime_min", "value": 18.5}]})
    assert res.status_code == 201, res.text
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        reading = await ups.read(db)
    assert (reading.source, reading.on_battery, reading.charge_pct, reading.runtime_min) \
        == ("morpheus", True, 71.0, 18.5)


async def test_no_recent_readings_from_the_agent_is_no_signal(settings, monkeypatch):
    monkeypatch.setattr(settings, "ups_source", "morpheus")
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        with pytest.raises(UpsUnreadable, match="no UPS readings"):
            await ups.read(db)


# ── A simulated power loss ────────────────────────────────────────

async def test_a_power_loss_runs_the_whole_flow_after_the_cancel_window(sim, db):
    assert await sim.round() == "watching"
    assert await kinds(db) == ["signal_found"]
    assert sim.told == []  # the first reading is no news

    sim.ups.battery(charge=80, runtime=30)
    assert await sim.round() == "power lost"
    assert sim.told[-1] == ("Power lost: the UPS is on battery, 80% charged, about 30 minutes of "
                            "runtime. APEX shuts the PC down safely at 3:05 PM unless power "
                            "comes back first. /ups cancel to stop it.")
    state = await row(db)
    assert state["due_at"] == START + timedelta(minutes=5) and state["stage"] is None

    sim.clock.move(minutes=4, seconds=59)
    sim.ups.battery(charge=72, runtime=26)
    assert await sim.round() == "watching"
    assert sim.steps.done == []  # nothing inside the window

    sim.clock.move(seconds=1)
    assert await sim.round() == "ran"
    assert sim.steps.done == list(STEPS)
    req = await db.fetchrow("select * from approval_requests")
    assert (req["type"], req["level"], req["status"], req["decided_by"], req["outcome"]) == (
        "machine.ups_shutdown", "L4", "approved", "auto", "ok")
    assert (await row(db))["stage"] == "done"
    assert await kinds(db) == [
        "signal_found", "on_battery", "shutdown_scheduled", "shutdown_filed", "shutdown_started",
        "step_ok", "step_ok", "step_ok", "step_ok", "shutdown_done"]
    assert "APEX shuts down safely now (A-" in sim.told[-2]
    assert sim.told[-1].startswith("Windows shuts down in 60 seconds. When the PC is back")
    # Every kind the flow logs is one the database takes
    assert set(await kinds(db)) <= set(EVENT_KINDS)
    events = await db.fetch("select kind, charge_pct, on_battery from power_events "
                            "where kind = 'on_battery'")
    assert (events[0]["charge_pct"], events[0]["on_battery"]) == (80.0, True)

    # Rounds after it, while Windows shuts down, do nothing more
    sim.clock.move(seconds=15)
    await sim.round()
    assert sim.steps.done == list(STEPS)
    assert await db.fetchval("select count(*) from approval_requests") == 1


async def test_power_back_inside_the_window_calls_it_off(sim, db):
    await sim.round()
    sim.ups.battery()
    await sim.round()
    sim.clock.move(minutes=2)
    sim.ups.mains()
    assert await sim.round() == "power back"
    assert sim.told[-1] == "Power back after 2 minutes. The shutdown is off."
    sim.clock.move(minutes=10)
    await sim.round()
    assert sim.steps.done == [] and await db.fetchval("select count(*) from approval_requests") == 0
    assert await kinds(db) == ["signal_found", "on_battery", "shutdown_scheduled", "on_mains",
                               "shutdown_cancelled"]
    state = await row(db)
    assert state["outage_started_at"] is None and state["due_at"] is None


async def test_hunter_cancels_from_telegram_and_a_low_battery_still_shuts_down(sim, db, bot,
                                                                               client):
    await sim.round()
    sim.ups.battery()
    await sim.round()
    update, replies = message("/ups cancel")
    await bot.cmd_ups(update, SimpleNamespace(args=["cancel"]))
    assert replies == ["Cancelled: APEX won't shut down for this outage, unless the battery gets "
                       "low. /ups shows where things stand."]
    state = await row(db)
    assert state["cancelled_by"] == "telegram" and state["cancelled_at"] is not None

    sim.clock.move(minutes=10)
    sim.ups.battery(charge=45, runtime=15)
    await sim.round()
    assert sim.steps.done == []  # cancelled: the window's end changes nothing

    # Twice is refused, with the reason
    res = await client.post("/api/machine/power/cancel")
    assert res.status_code == 409 and "already off" in res.json()["detail"]

    sim.ups.battery(charge=28, runtime=9)
    assert await sim.round() == "ran"
    assert "Battery low" in sim.told[-3] and "though it was cancelled" in sim.told[-3]
    assert sim.steps.done == list(STEPS)


async def test_the_runtime_limit_and_the_ups_s_own_low_flag_start_it_at_once(sim, db):
    await sim.round()
    sim.ups.battery(charge=90, runtime=7)  # under UPS_CRITICAL_RUNTIME_MIN at once
    assert await sim.round() == "ran"
    assert sim.steps.done == list(STEPS)


async def test_the_low_flag_alone_starts_it(sim, db, settings, monkeypatch):
    monkeypatch.setattr(settings, "ups_critical_charge_pct", 0)
    monkeypatch.setattr(settings, "ups_critical_runtime_min", 0)
    await sim.round()
    sim.ups.battery(charge=90, runtime=40, low=True)
    assert await sim.round() == "ran"


async def test_with_shutdown_off_a_power_loss_is_only_logged_and_told(sim, db, settings,
                                                                     monkeypatch):
    monkeypatch.setattr(settings, "ups_shutdown", False)
    await sim.round()
    sim.ups.battery(charge=25, runtime=5)
    await sim.round()
    sim.clock.move(minutes=30)
    await sim.round()
    assert sim.steps.done == []
    assert "Automatic shutdown is off (UPS_SHUTDOWN=false)" in sim.told[0]
    assert "Battery low" in sim.told[1]
    assert await kinds(db) == ["signal_found", "on_battery", "battery_low"]


async def test_while_paused_the_shutdown_waits_for_hunter_s_ok(sim, db, client):
    res = await client.post("/api/control/pause", json={"reason": "testing"})
    assert res.status_code == 200, res.text
    await sim.round()
    sim.ups.battery()
    await sim.round()
    sim.clock.move(minutes=5)
    assert await sim.round() == "waiting"
    req = await db.fetchrow("select number, status, level from approval_requests")
    # Filed while paused, an L4 type waits like an L2 (src/approval_rules.py level_for)
    assert (req["status"], req["level"]) == ("pending", "L2")
    key = f"A-{req['number']}"
    assert f"{key} waits for your OK (L2, since APEX is paused): /approve {key}" in sim.told[-1]
    assert sim.steps.done == []
    await approve(client, key)
    sim.clock.move(seconds=15)
    assert await sim.round() == "ran"
    assert sim.steps.done == list(STEPS)


async def test_power_back_withdraws_a_waiting_request(sim, db, client):
    await client.post("/api/control/pause")
    await sim.round()
    sim.ups.battery()
    await sim.round()
    sim.clock.move(minutes=5)
    await sim.round()
    sim.ups.mains()
    await sim.round()
    req = await db.fetchrow("select status, decided_by, response_note from approval_requests")
    assert (req["status"], req["decided_by"], req["response_note"]) == (
        "cancelled", "ups", "power came back")


async def test_a_rejected_request_stops_it_for_the_outage(sim, db, client):
    await client.post("/api/control/pause")
    await sim.round()
    sim.ups.battery()
    await sim.round()
    sim.clock.move(minutes=5)
    await sim.round()
    number = await db.fetchval("select number from approval_requests")
    res = await client.post(f"/api/approvals/A-{number}/reject")
    assert res.status_code == 200, res.text
    assert await sim.round() == "turned down"
    assert "was rejected, so APEX won't shut down for this outage" in sim.told[-1]
    assert (await row(db))["stage"] == "cancelled"
    sim.clock.move(minutes=5)
    await sim.round()
    assert sim.steps.done == []


async def test_a_refused_shutdown_drops_the_level_and_starts_the_containers_again(sim, db):
    sim.steps.answer = power.ShutdownAnswer(False, "Morpheus: shutdown ended with 1190")
    sim.steps.fail = {"save"}
    await sim.round()
    sim.ups.battery(runtime=5)
    assert await sim.round() == "ran"
    assert sim.steps.done == list(STEPS)  # a failed step doesn't stop the next
    assert sim.steps.started == [True]
    assert (await row(db))["stage"] == "failed"
    req = await db.fetchrow("select outcome from approval_requests")
    assert req["outcome"] == "failed"
    level = await db.fetchrow("select level from action_levels where type = 'machine.ups_shutdown'")
    assert level["level"] == "L3"
    message_ = sim.told[-1]
    assert message_.startswith("The safe shutdown didn't finish: Save each project's markdown "
                               "documents: save broke; Ask Windows to shut down: Morpheus:")
    assert "started the containers again (litellm-litellm-1)" in message_ and "/resume" in message_
    assert "step_failed" in await kinds(db) and "containers_started" in await kinds(db)


async def test_power_back_at_the_last_moment_is_not_counted(sim, db):
    sim.steps.answer = power.ShutdownAnswer(False, "the PC is not on the UPS's battery",
                                            counts=False)
    await sim.round()
    sim.ups.battery(runtime=5)
    await sim.round()
    assert await db.fetchval("select outcome_by from approval_requests") == "ups (not counted)"
    level = await db.fetchrow("select level, clean_runs from action_levels")
    assert (level["level"], level["clean_runs"]) == ("L4", 0)


async def test_a_lost_signal_is_told_once_and_the_countdown_goes_on(sim, db):
    await sim.round()
    sim.ups.battery()
    await sim.round()
    sim.ups.gone()
    sim.clock.move(minutes=1)
    assert await sim.round() == "no signal"
    assert len(sim.told) == 1  # not lost yet: one missed read is no news
    sim.clock.move(minutes=2)
    await sim.round()
    assert sim.told[-1] == ("APEX can't read the UPS any more (nut did not answer), so a power "
                            "loss would go unnoticed until it can. The shutdown countdown goes on.")
    sim.clock.move(minutes=2)
    assert await sim.round() == "ran"  # still on battery as far as APEX knows
    sim.ups.mains()
    await sim.round()
    assert sim.told[-2].startswith("APEX reads the UPS again: on mains power")
    assert sim.told[-1].startswith("Power back, but Windows was asked to shut down at 3:05 PM")


async def test_a_flow_cut_off_by_a_restart_is_failed_and_cleaned_up(sim, db):
    await sim.round()
    await db.execute("update power_state set stage = 'running', stage_at = now(), "
                     "outage_started_at = now()")
    assert await sim.round() == "cut off"
    assert (await row(db))["stage"] == "failed"
    assert sim.steps.started == [True]
    assert sim.told[-1].startswith("The safe shutdown was cut off")


async def test_back_after_the_shutdown(sim, db, monkeypatch, tmp_path, settings):
    monkeypatch.setattr(settings, "ups_state_dir", str(tmp_path))
    monkeypatch.setattr(power, "booted_at", lambda: START - timedelta(hours=1))
    await sim.round()
    sim.ups.battery(runtime=5)
    await sim.round()
    assert (await row(db))["stage"] == "done"
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        # Seconds later, in the same process: Windows is still shutting down, nothing to do
        assert await power.back_after_shutdown(session, sim.run) is None
    # The PC booted again after the shutdown: WSL and Windows both booted since
    monkeypatch.setattr(power, "booted_at", lambda: START + timedelta(hours=1))
    monkeypatch.setattr(power, "windows_booted_at", windows_booted(START + timedelta(hours=1)))
    async with AsyncSessionLocal() as session:
        assert await power.back_after_shutdown(session, sim.run) == "back"
    assert sim.told[-1].startswith("APEX is back after the UPS shutdown at ")
    assert "Started again: litellm-litellm-1." in sim.told[-1]
    state = await row(db)
    assert state["outage_started_at"] is None and state["stage"] is None
    # Still on battery after the restart: a new outage, with a new window
    sim.ups.battery(runtime=20)
    assert await sim.round() == "power lost"


async def test_cancel_with_no_outage_is_refused(client):
    res = await client.post("/api/machine/power/cancel")
    assert res.status_code == 409 and "no power outage" in res.json()["detail"]


async def test_only_hunter_cancels(anon, sim):
    from tests.conftest import INTERNAL_KEY
    await sim.round()
    sim.ups.battery()
    await sim.round()
    res = await anon.post("/api/machine/power/cancel", headers={"X-Bot-Auth": INTERNAL_KEY})
    assert res.status_code in (401, 403)
    res = await anon.post("/api/machine/power/cancel", headers=OWNER_BOT)
    assert res.status_code == 200, res.text
    assert res.json()["now"]["cancelled_by"] == "telegram"


async def _ups_hold(db):
    await db.execute("insert into gpu_presence (source, level, reason, until, set_by) values "
                     "('ups', 'gaming', 'x', now() + interval '3 hours', 'ups')")


async def test_a_cancel_just_before_filing_wins(sim, db):
    await sim.round()
    sim.ups.battery()
    await sim.round()
    sim.clock.move(minutes=5)
    await db.execute("update power_state set cancelled_at = now(), cancelled_by = 'telegram'")
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        assert await power._file(session, sim.run, None) is None
    assert await db.fetchval("select count(*) from approval_requests") == 0
    assert (await row(db))["stage"] is None


async def test_a_cancel_while_the_request_is_filed_stops_the_flow(sim, db, monkeypatch, client):
    from src import approvals
    real = approvals.create

    async def create(*a, **kw):
        req = await real(*a, **kw)
        res = await client.post("/api/machine/power/cancel")  # lands between the two
        assert res.status_code == 200, res.text
        return req
    monkeypatch.setattr(approvals, "create", create)
    await sim.round()
    sim.ups.battery()
    await sim.round()
    sim.clock.move(minutes=5)
    await sim.round()
    assert sim.steps.done == []
    req = await db.fetchrow("select status, outcome, outcome_by, response_note "
                            "from approval_requests")
    assert (req["status"], req["outcome"], req["outcome_by"], req["response_note"]) == (
        "approved", "failed", "ups (not counted)", "cancelled before it ran")
    assert (await row(db))["stage"] == "cancelled"


async def test_a_request_never_noted_is_filed_again(sim, db):
    await sim.round()
    sim.ups.battery()
    await sim.round()
    # As if APEX stopped between filing the request and noting it
    await db.execute("update power_state set stage = 'filed', stage_at = $1, request_id = null",
                     START)
    sim.clock.move(minutes=1)
    assert await sim.round() == "waiting"
    assert (await row(db))["stage"] == "filed"
    sim.clock.move(minutes=2)
    await sim.round()
    assert (await row(db))["stage"] is None
    sim.clock.move(minutes=3)
    assert await sim.round() == "ran"


async def test_a_failed_flow_ends_the_gpu_hold_and_a_low_battery_tries_again(sim, db, client):
    sim.steps.answer = power.ShutdownAnswer(False, "Morpheus did not answer", counts=False)
    await sim.round()
    sim.ups.battery(charge=80, runtime=30)
    await sim.round()
    await _ups_hold(db)
    sim.clock.move(minutes=5)
    await sim.round()
    assert (await row(db))["stage"] == "failed"
    assert await db.fetchval("select count(*) from gpu_presence where source = 'ups'") == 0
    # The flow paused APEX for real: the second try waits for Hunter's OK
    await client.post("/api/control/pause")
    sim.steps.answer = None
    sim.ups.battery(charge=25, runtime=7)
    assert await sim.round() == "waiting"
    number = await db.fetchval("select max(number) from approval_requests")
    assert f"A-{number} waits for your OK" in sim.told[-1]
    await approve(client, f"A-{number}")
    assert await sim.round() == "ran"
    assert (await row(db))["stage"] == "done"


async def test_power_back_after_a_failed_flow_ends_the_hold(sim, db):
    sim.steps.answer = power.ShutdownAnswer(False, "Morpheus did not answer", counts=False)
    await sim.round()
    sim.ups.battery(runtime=5)
    await sim.round()
    await _ups_hold(db)
    sim.ups.mains()
    await sim.round()
    assert await db.fetchval("select count(*) from gpu_presence where source = 'ups'") == 0
    assert sim.told[-1] == ("Power back after under a minute. APEX stays paused: /resume once "
                            "you've checked the PC.")


async def test_windows_taking_the_shutdown_but_staying_up_is_a_failure(sim, db, monkeypatch):
    monkeypatch.setattr(power, "booted_at", lambda: START - timedelta(hours=1))
    await sim.round()
    sim.ups.battery(runtime=20)
    await sim.round()
    sim.ups.battery(runtime=7)
    await sim.round()
    assert (await row(db))["stage"] == "done"
    await _ups_hold(db)
    sim.clock.move(minutes=11)
    await sim.round()
    assert (await row(db))["stage"] == "done"  # still inside the shutdown's delay
    sim.clock.move(minutes=2)
    await sim.round()
    assert (await row(db))["stage"] == "failed"
    assert sim.told[-1].startswith("Windows was asked to shut down at 3:00 PM, but the PC is "
                                   "still running, so APEX started the containers again")
    assert sim.steps.started == [True]
    assert await db.fetchval("select count(*) from gpu_presence where source = 'ups'") == 0
    # Recorded ok when Windows took it, corrected now: the level drops
    req = await db.fetchrow("select outcome from approval_requests")
    assert req["outcome"] == "corrected"
    level = await db.fetchval("select level from action_levels where type = 'machine.ups_shutdown'")
    assert level == "L3"


async def test_power_back_after_windows_took_the_shutdown_keeps_everything_held(sim, db):
    await sim.round()
    sim.ups.battery(runtime=7)
    await sim.round()
    await _ups_hold(db)
    sim.ups.mains()
    sim.clock.move(seconds=15)
    await sim.round()
    state = await row(db)
    assert (state["stage"], state["outage_started_at"] is not None) == ("done", True)
    assert sim.told[-1] == ("Power back, but Windows was asked to shut down at 3:00 PM and may "
                            "still do it. If it hasn't by 3:12 PM, APEX starts the containers "
                            "again.")
    sim.clock.move(seconds=15)
    await sim.round()
    assert [k for k in await kinds(db) if k == "on_mains"] == ["on_mains"]  # told once
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        assert await power.back_after_shutdown(session, sim.run) is None
    assert sim.steps.started == []
    assert await db.fetchval("select count(*) from gpu_presence where source = 'ups'") == 1
    # Still up past the delay: a failure, and with mains the outage ends
    sim.clock.move(minutes=12)
    await sim.round()
    state = await row(db)
    assert (state["stage"], state["outage_started_at"]) == (None, None)
    assert sim.steps.started == [True]
    assert await db.fetchval("select count(*) from gpu_presence where source = 'ups'") == 0


async def test_an_apex_restart_is_not_a_reboot(sim, db, monkeypatch):
    await sim.round()
    sim.ups.battery(runtime=7)
    await sim.round()
    # A new process, the same boot: the shutdown Windows took may still be pending
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        assert await power.back_after_shutdown(session, sim.run) is None
    assert (await row(db))["stage"] == "done" and sim.steps.started == []


async def test_wsl_and_the_agent_restarting_without_windows_is_not_a_reboot(sim, db, monkeypatch):
    await sim.round()
    sim.ups.battery(runtime=7)
    await sim.round()
    await _ups_hold(db)
    # wsl --shutdown and an agent restart during the delay: WSL's kernel is new, but Windows'
    # boot time (its uptime, which no agent restart changes) is still from before
    monkeypatch.setattr(power, "booted_at", lambda: START + timedelta(minutes=1))
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        assert await power.back_after_shutdown(session, sim.run) is None
    state = await row(db)
    assert (state["stage"], state["outage_started_at"] is not None) == ("done", True)
    assert sim.steps.started == []
    assert await db.fetchval("select count(*) from gpu_presence where source = 'ups'") == 1
    # Windows never went down: past the delay it is a failure, as with no restart at all
    sim.clock.move(minutes=13)
    await sim.round()
    assert (await row(db))["stage"] == "failed"
    assert sim.steps.started == [True]
    assert await db.fetchval("select count(*) from gpu_presence where source = 'ups'") == 0


async def test_a_reboot_waits_for_the_windows_agent_to_answer(sim, db, monkeypatch):
    await sim.round()
    sim.ups.battery(runtime=7)
    await sim.round()
    await _ups_hold(db)
    # WSL booted again, but the agent doesn't answer yet: neither back nor still up
    monkeypatch.setattr(power, "booted_at", lambda: START + timedelta(minutes=5))
    monkeypatch.setattr(power, "windows_booted_at", windows_booted(None))
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        assert await power.back_after_shutdown(session, sim.run) is None
    sim.clock.move(minutes=13)
    await sim.round()
    assert (await row(db))["stage"] == "done" and sim.steps.started == []
    # The agent answers: Windows booted after the shutdown, so the PC came back
    monkeypatch.setattr(power, "windows_booted_at", windows_booted(START + timedelta(minutes=4)))
    async with AsyncSessionLocal() as session:
        assert await power.back_after_shutdown(session, sim.run) == "back"
    assert await db.fetchval("select count(*) from gpu_presence where source = 'ups'") == 0


async def test_no_wsl_boot_time_decides_nothing(sim, db, monkeypatch):
    await sim.round()
    sim.ups.battery(runtime=7)
    await sim.round()
    await _ups_hold(db)
    # /proc/stat unreadable: even a Windows boot after the shutdown isn't taken as one
    monkeypatch.setattr(power, "booted_at", lambda: None)
    monkeypatch.setattr(power, "windows_booted_at", windows_booted(START + timedelta(minutes=4)))
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        assert await power.back_after_shutdown(session, sim.run) is None
    sim.clock.move(minutes=13)
    await sim.round()
    assert (await row(db))["stage"] == "done" and sim.steps.started == []
    assert await db.fetchval("select count(*) from gpu_presence where source = 'ups'") == 1


async def test_windows_boot_time_comes_from_the_agent_s_health(monkeypatch):
    from src.machine import morpheus

    async def health(method, path, **kw):
        assert (method, path) == ("GET", "/health")
        return {"ok": True, "booted_at": "2026-12-23T01:00:00+00:00"}
    monkeypatch.setattr(morpheus, "call", health)
    assert await power.windows_booted_at() == datetime(2026, 12, 23, 1, tzinfo=timezone.utc)

    async def old_agent(method, path, **kw):
        return {"ok": True}
    monkeypatch.setattr(morpheus, "call", old_agent)
    assert await power.windows_booted_at() is None

    async def off_windows(method, path, **kw):
        return {"ok": True, "booted_at": None}
    monkeypatch.setattr(morpheus, "call", off_windows)
    assert await power.windows_booted_at() is None

    async def down(method, path, **kw):
        raise morpheus.AgentError("Morpheus did not answer")
    monkeypatch.setattr(morpheus, "call", down)
    assert await power.windows_booted_at() is None


async def test_a_request_filed_before_shutdown_was_turned_off_never_runs(sim, db, client,
                                                                        settings, monkeypatch):
    await client.post("/api/control/pause")
    await sim.round()
    sim.ups.battery()
    await sim.round()
    sim.clock.move(minutes=5)
    await sim.round()
    number = await db.fetchval("select number from approval_requests")
    await approve(client, f"A-{number}")
    monkeypatch.setattr(settings, "ups_shutdown", False)
    await sim.round()
    assert sim.steps.done == []
    assert (await row(db))["stage"] == "cancelled"
    assert await db.fetchval("select outcome_by from approval_requests") == "ups (not counted)"
    assert "automatic shutdown is off now" in sim.told[-1]


async def test_containers_a_failed_flow_could_not_start_are_tried_again(sim, db, monkeypatch,
                                                                       tmp_path, settings):
    monkeypatch.setattr(settings, "ups_state_dir", str(tmp_path))
    sim.steps.answer = power.ShutdownAnswer(False, "Morpheus did not answer", counts=False)
    tries = []

    async def start_stopped():
        tries.append(True)
        if len(tries) == 1:
            raise power.StepFailed("docker start: daemon not ready")
        return ["litellm-litellm-1"]
    sim.steps.start_stopped = start_stopped
    power._write_stopped(["litellm-litellm-1"])
    await sim.round()
    sim.ups.battery(runtime=5)
    await sim.round()
    assert (await row(db))["stage"] == "failed" and len(tries) == 1
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as session:  # still on battery, the flow failed
        assert await power.back_after_shutdown(session, sim.run) == "back"
    assert len(tries) == 2
    assert sim.told[-1] == ("The containers the UPS shutdown stopped are running again: "
                            "litellm-litellm-1.")


async def test_only_the_agent_s_newest_round_counts(anon, settings, monkeypatch):
    from tests.conftest import MORPHEUS_KEY
    monkeypatch.setattr(settings, "ups_source", "morpheus")
    now = datetime.now(timezone.utc)
    for taken, readings in ((now - timedelta(seconds=15), [("ups.on_battery", 1),
                                                           ("ups.charge_pct", 60)]),
                            (now, [("ups.charge_pct", 25)])):
        res = await anon.post("/api/machine/readings", headers={"X-Bot-Auth": MORPHEUS_KEY},
                              json={"source": "windows", "taken_at": taken.isoformat(),
                                    "readings": [{"sensor": s, "value": v} for s, v in readings]})
        assert res.status_code == 201, res.text
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        reading = await ups.read(db)
    # Windows didn't know the power source in the newest round: unknown, not the older "battery"
    assert (reading.on_battery, reading.charge_pct) == (None, 25.0)


def test_the_status_command_parses(monkeypatch):
    import sys
    seen = []

    async def cli(args):
        seen.append(args.command)
        return 0
    monkeypatch.setattr(power, "_cli", cli)
    monkeypatch.setattr(sys, "argv", ["power", "status"])
    with pytest.raises(SystemExit) as done:
        power.main()
    assert done.value.code == 0 and seen == ["status"]


async def test_the_bot_key_cannot_send_ups_readings(anon):
    from tests.conftest import INTERNAL_KEY
    res = await anon.post("/api/machine/readings", headers={"X-Bot-Auth": INTERNAL_KEY}, json={
        "source": "windows", "readings": [{"sensor": "ups.on_battery", "value": 1}]})
    assert res.status_code == 403 and "own key" in res.json()["detail"]
    res = await anon.post("/api/machine/readings", headers={"X-Bot-Auth": INTERNAL_KEY}, json={
        "source": "windows", "readings": [{"sensor": "cpu.temp_c", "value": 50}]})
    assert res.status_code == 201, res.text


async def test_the_power_page_data_and_the_ups_command(sim, client, bot):
    await sim.round()
    sim.ups.battery(charge=64, runtime=12.4)
    await sim.round()
    res = await client.get("/api/machine/power")
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["settings"] == {"source": "nut", "shutdown": True, "cancel_minutes": 5,
                                "critical_charge_pct": 30, "critical_runtime_min": 8,
                                "stop_projects": ["hermes", "langfuse", "litellm", "searxng"]}
    assert data["now"]["on_battery"] is True and data["now"]["due_at"]
    assert [e["kind"] for e in data["events"]] == ["shutdown_scheduled", "on_battery",
                                                   "signal_found"]
    update, replies = message("/ups")
    await bot.cmd_ups(update, SimpleNamespace(args=[]))
    reply = replies[0]
    assert reply.startswith("UPS on battery, 64% charged, about 12 minutes of runtime (nut).")
    assert "Power out since 3:00 PM." in reply
    assert "APEX shuts down safely at 3:05 PM. /ups cancel to stop it." in reply
    assert "Automatic shutdown: on, 5 minutes to cancel." in reply
    # The log's times are the database's own (now), not the test's clock
    assert re.search(r"^- [A-Z][a-z]{2} \d+ \d+:\d\d [AP]M: power lost$", reply, re.M)
    update, replies = message("/ups now")
    await bot.cmd_ups(update, SimpleNamespace(args=["now"]))
    assert replies[0].startswith("Usage:")


async def test_the_ups_command_when_nothing_is_watched(bot, settings, monkeypatch):
    monkeypatch.setattr(settings, "ups_source", "off")
    update, replies = message("/ups")
    await bot.cmd_ups(update, SimpleNamespace(args=[]))
    assert replies[0].startswith("The UPS isn't watched (UPS_SOURCE=off).")


def test_ups_is_in_the_bot_s_commands_and_help():
    from src.telegram_bot import bot as module
    assert "ups" in module.COMMANDS
    readme = open("README.md", encoding="utf-8").read()
    assert "ups - " in readme  # BotFather's list


# ── The real steps, with docker and the agent faked ───────────────

class Docker:
    def __init__(self, running):
        self.calls, self.running, self.fail = [], running, None

    async def __call__(self, *args):
        from src.forge_worker.runner import CommandResult
        self.calls.append(args)
        if self.fail and args[0] == self.fail:
            return CommandResult(1, "", "permission denied")
        if args[0] == "ps":
            # As Docker does: every label filter must match (AND), "label=key" matching any
            # value; the format prints the project and the name
            filters = [a[len("label="):] for a in args if a.startswith("label=")]
            assert "--format" in args and "\t" in args[args.index("--format") + 1]
            rows = []
            for project, names in self.running.items():
                labels = {power.COMPOSE_PROJECT: project}
                if all((f in labels) if "=" not in f else
                       labels.get(f.split("=", 1)[0]) == f.split("=", 1)[1] for f in filters):
                    rows += [f"{project}\t{n}\n" for n in names]
            return CommandResult(0, "".join(rows), "")
        return CommandResult(0, "", "")


@pytest.fixture
def docker(monkeypatch, tmp_path, settings):
    monkeypatch.setattr(settings, "ups_state_dir", str(tmp_path))
    monkeypatch.setattr(settings, "ups_stop_projects", "litellm,hermes,searxng")
    # dashboard isn't in the list: its containers are left running
    fake = Docker({"litellm": ["litellm-db-1", "litellm-litellm-1"], "hermes": ["hermes"],
                   "dashboard": ["dashboard-web-1"]})
    monkeypatch.setattr(power, "_docker", fake)
    return fake


async def test_stop_notes_the_containers_then_stops_them_and_starts_them_again(docker):
    steps = power.Steps()
    assert await steps.stop(None) == ("stopped 3 containers: litellm-db-1, litellm-litellm-1, "
                                      "hermes")
    assert docker.calls[-1] == ("stop", "-t", "30", "litellm-db-1", "litellm-litellm-1", "hermes")
    assert power.read_stopped() == ["litellm-db-1", "litellm-litellm-1", "hermes"]
    assert await steps.start_stopped() == ["litellm-db-1", "litellm-litellm-1", "hermes"]
    assert docker.calls[-1] == ("start", "litellm-db-1", "litellm-litellm-1", "hermes")
    assert power.read_stopped() == []


async def test_a_failed_docker_stop_keeps_the_note(docker):
    docker.fail = "stop"
    with pytest.raises(power.StepFailed, match="permission denied"):
        await power.Steps().stop(None)
    assert power.read_stopped()  # so the next start still tries them


async def test_nothing_running_stops_nothing(docker):
    docker.running = {}
    assert await power.Steps().stop(None) == "no containers of litellm, hermes, searxng were running"
    assert [c[0] for c in docker.calls] == ["ps"]  # one listing for every project


async def test_a_dry_step_changes_nothing(docker):
    steps = power.Steps(dry=True)
    assert (await steps.stop(None)).startswith("would stop")
    assert (await steps.pause(None)).startswith("would pause")
    assert (await steps.shutdown(None, "A-1")).ok
    assert docker.calls == []


async def test_pause_pauses_apex_and_holds_the_gpu(db):
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        assert await power.Steps().pause(session) == "APEX paused, all GPU work held"
    control = await db.fetchrow("select paused, changed_by, reason from control_state")
    assert (control["paused"], control["changed_by"]) == (True, "ups")
    hold = await db.fetchrow("select level, set_by from gpu_presence where source = 'ups'")
    assert (hold["level"], hold["set_by"]) == ("gaming", "ups")


async def test_the_shutdown_step_asks_the_agent(monkeypatch):
    from src.machine import morpheus
    fake = FakeAgent(answer={"action": "ups_shutdown", "done": True, "seconds": 60})
    real = morpheus.call

    async def call(method, path, body=None, transport=None, **kw):
        return await real(method, path, body, transport=fake.transport(), **kw)
    monkeypatch.setattr(morpheus, "call", call)
    answer = await power.Steps().shutdown(None, "A-5")
    assert (answer.ok, answer.detail) == (True, "Windows shuts down in 60 seconds")
    assert fake.calls[-1][3] == {"action": "ups_shutdown", "value": None, "request": "A-5"}

    fake.status, fake.answer = 502, {"failed": "the PC is not on the UPS's battery as Windows "
                                               "sees it, so it is not shut down"}
    answer = await power.Steps().shutdown(None, "A-6")
    assert (answer.ok, answer.counts) == (False, False)
    fake.answer = {"failed": "shutdown ended with 1190"}
    answer = await power.Steps().shutdown(None, "A-7")
    assert (answer.ok, answer.counts) == (False, True)
    fake.down = True
    answer = await power.Steps().shutdown(None, "A-8")
    assert (answer.ok, answer.counts) == (False, False)


async def test_no_agent_key_means_no_shutdown_and_says_why(monkeypatch):
    monkeypatch.setattr(get_settings(), "apex_morpheus_key", "")
    answer = await power.Steps().shutdown(None, "A-1")
    assert not answer.ok and "APEX_MORPHEUS_KEY" in answer.detail and not answer.counts


# ── The drill and the job ─────────────────────────────────────────

async def test_the_dry_drill_runs_every_step_and_changes_nothing(settings, told, db, docker):
    clock = Clock()

    def ticking():
        clock.move(seconds=20)
        return clock.at
    run = power.Round(read=power.SimulatedUps(clock=clock), steps=power.Steps(dry=True),
                      clock=ticking)
    assert await power.drill(cancel_minutes=1, tick=0, run=run) == "done"
    assert told[0].startswith("Drill: A simulated power loss starts now (dry")
    assert any("Drill: Power lost: the UPS is on battery" in t for t in told)
    assert told[-2] == "Drill: Would ask the Windows agent to shut Windows down."
    assert told[-1] == "Drill: Drill over: done."
    assert await db.fetchval("select count(*) from approval_requests") == 0
    assert await db.fetchval("select bool_and(drill) from power_events")
    assert docker.calls == []
    assert not await db.fetchval("select paused from control_state")
    state = await row(db)
    assert (state["outage_started_at"], state["stage"], state["drill"]) == (None, None, False)


async def test_a_drill_cancelled_from_telegram(settings, told, db, client):
    clock = Clock()

    def ticking():
        clock.move(seconds=20)
        return clock.at
    cancelled = []

    async def tell(text):
        told.append(text)
        if "Power lost" in text and not cancelled:
            cancelled.append(True)
            res = await client.post("/api/machine/power/cancel")
            assert res.status_code == 200, res.text
    run = power.Round(read=power.SimulatedUps(clock=clock), steps=power.Steps(dry=True),
                      clock=ticking, tell=tell)
    assert await power.drill(cancel_minutes=1, tick=0, run=run) == "cancelled"
    assert not any("shuts down safely now" in t for t in told)


async def test_no_drill_during_a_real_outage(sim, db):
    await sim.round()
    sim.ups.battery()
    await sim.round()
    assert await power.drill(tick=0) == "a real power outage is going on: no drill now"


def test_the_watch_job_is_scheduled():
    from src.scheduler.jobs import JOBS
    spec = next(s for s in JOBS if s.id == "ups-watch")
    assert spec.quiet and spec.timeout_seconds >= power.SAVE_SECONDS + 3 * power.DOCKER_SECONDS


async def test_the_job_reads_nothing_while_off(monkeypatch, db):
    monkeypatch.setattr(get_settings(), "ups_source", "off")

    async def never(db):
        raise AssertionError("read while off")
    monkeypatch.setattr(ups, "read", never)
    await power.watch()
    assert await db.fetchval("select count(*) from power_events") == 0


async def test_the_job_takes_a_round(monkeypatch, settings, db):
    async def mains(db):
        return UpsReading(source="nut", on_battery=False, charge_pct=100.0)
    monkeypatch.setattr(ups, "read", mains)
    await power.watch()
    assert await kinds(db) == ["signal_found"]


def test_the_shutdown_type_is_the_master_plan_s_l4_exception():
    from src import approval_rules
    assert approval_rules.table_level(power.KIND) == "L4"
    assert not approval_rules.is_fixed(power.KIND)


# ── The agent's side ──────────────────────────────────────────────

def _agent_cfg(**kw):
    from windows.morpheus_agent.config import parse
    return parse({"apex_url": "http://127.0.0.1:8001", "log_dir": "C:\\logs", **kw},
                 "k" * 40)


def test_the_agent_shuts_down_only_on_battery():
    from windows.morpheus_agent import actions, power as agent_power
    cfg = _agent_cfg()
    plan = actions.check(cfg, "ups_shutdown", None)
    assert plan.argv == ("shutdown", "/s", "/t", "60", "/c", actions.SHUTDOWN_COMMENT)
    ran = []

    def command(argv, timeout=20):
        ran.append(argv)
        return 0, ""
    on_mains = actions.Runner(cfg, command=command, ups=lambda: agent_power.UpsState(False, 100.0, 40))
    with pytest.raises(actions.Failed, match="not on the UPS's battery"):
        on_mains.run(plan)
    unknown = actions.Runner(cfg, command=command, ups=lambda: agent_power.UpsState(None, 90.0, 30))
    with pytest.raises(actions.Failed):
        unknown.run(plan)
    no_ups = actions.Runner(cfg, command=command, ups=lambda: None)
    with pytest.raises(actions.Failed):
        no_ups.run(plan)
    assert ran == []
    on_battery = actions.Runner(cfg, command=command,
                                ups=lambda: agent_power.UpsState(True, 61.0, 12))
    assert on_battery.run(plan)["seconds"] == 60
    assert ran == [plan.argv]
    failing = actions.Runner(cfg, command=lambda argv, timeout=20: (1190, "already pending"),
                             ups=lambda: agent_power.UpsState(True, 61.0, 12))
    with pytest.raises(actions.Failed, match="1190"):
        failing.run(plan)


def test_on_battery_the_ups_shutdown_replaces_a_restart_on_its_way():
    from windows.morpheus_agent import actions, power as agent_power
    cfg = _agent_cfg()
    plan = actions.check(cfg, "ups_shutdown", None)
    ran, pending = [], ["reboot"]

    def command(argv, timeout=20):
        ran.append(argv)
        if argv[1] == "/a":
            pending.clear()
            return 0, ""
        return (actions.ALREADY_SCHEDULED, "already pending") if pending else (0, "")
    runner = actions.Runner(cfg, command=command, ups=lambda: agent_power.UpsState(True, 61.0, 12))
    assert runner.run(plan)["seconds"] == 60
    # The restart Hunter asked for is cancelled, then the UPS's shutdown is scheduled
    assert ran == [plan.argv, ("shutdown", "/a"), plan.argv]

    # If the UPS's shutdown then fails, the step says that nothing is scheduled any more
    calls = []

    def fails_after_cancel(argv, timeout=20):
        calls.append(argv)
        if argv[1] == "/a":
            return 0, ""
        return (actions.ALREADY_SCHEDULED, "pending") if len(calls) == 1 else (5, "denied")
    runner = actions.Runner(cfg, command=fails_after_cancel,
                            ups=lambda: agent_power.UpsState(True, 61.0, 12))
    with pytest.raises(actions.Failed, match="Nothing is scheduled now"):
        runner.run(plan)

    # Each other ending says what it leaves behind
    def then(second):
        seen = []

        def command(argv, timeout=20):
            seen.append(argv)
            if argv[1] == "/a":
                return 0, ""
            if len(seen) == 1:
                return actions.ALREADY_SCHEDULED, "pending"
            return second()
        return actions.Runner(cfg, command=command, ups=lambda: agent_power.UpsState(True, 61.0, 12))

    def stalls():
        raise actions.TimedOut("shutdown did not finish in 20 seconds")
    with pytest.raises(actions.Failed, match="may or may not be scheduled"):
        then(stalls).run(plan)
    with pytest.raises(actions.Failed, match="that one is on its way now"):
        then(lambda: (actions.ALREADY_SCHEDULED, "pending")).run(plan)


def test_the_agent_s_shutdown_takes_no_value_and_follows_its_settings():
    from windows.morpheus_agent import actions
    with pytest.raises(actions.Refused, match="takes no value"):
        actions.check(_agent_cfg(), "ups_shutdown", 5)
    with pytest.raises(actions.Refused, match="ups is off"):
        actions.check(_agent_cfg(ups=False), "ups_shutdown", None)
    assert actions.check(_agent_cfg(ups_shutdown_seconds=120), "ups_shutdown", None).argv[3] == "120"
    from windows.morpheus_agent.config import ConfigError
    with pytest.raises(ConfigError):
        _agent_cfg(ups_shutdown_seconds=5)
    assert actions.choices(_agent_cfg())["ups_shutdown"] is None


def test_the_example_settings_still_load():
    from pathlib import Path
    from windows.morpheus_agent.config import parse
    raw = json.loads(Path("windows/morpheus_agent/morpheus.example.json").read_text())
    assert parse(raw, "k" * 40).ups_shutdown_seconds == 60
