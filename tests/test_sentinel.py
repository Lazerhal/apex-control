"""Sentinel's restarts, in supervisor rounds with the supervisor tests' fake systemctl, pages and
Telegram, and the test database for the approval requests: the failure tests that come before
SENTINEL_RESTART goes on."""
import json
import time

import pytest

from src import sentinel, supervisor
from src.config import get_settings
from tests.test_supervisor import add_job, world  # noqa: F401  (fixtures)

DASHBOARD = sentinel.PAGES["apex-dashboard"]


@pytest.fixture
def on(world, monkeypatch):  # noqa: F811
    monkeypatch.setattr(get_settings(), "sentinel_restart", True)
    for name in ("SETTLE_SECONDS", "CHECK_EVERY", "COME_BACK_SECONDS"):
        monkeypatch.setattr(sentinel, name, 0)
    monkeypatch.setattr(sentinel, "deploy_running", lambda: False)
    return world


async def requests(db):
    return [dict(row) for row in await db.fetch(
        "select number, type, status, level, decided_by, requested_by, outcome, outcome_by, "
        "proposed_action from approval_requests order by number")]


async def level(db):
    return await db.fetchval("select level from action_levels where type = 'sentinel.restart'")


async def test_a_service_systemd_gave_up_on_is_restarted(on, db):
    on.units["apex-bot"] = {"ActiveState": "failed"}
    [message] = await on.round()
    assert on.restarted() == ["apex-bot"]
    [req] = await requests(db)
    assert message == (
        "🔁 Sentinel:\n• Austin (apex-bot) had stopped: systemd gave up restarting it. Sentinel "
        f"restarted it and it is back (A-{req['number']})")
    assert req["type"] == "sentinel.restart" and req["level"] == "L4"
    assert (req["status"], req["decided_by"], req["requested_by"]) == ("approved", "auto", "sentinel")
    assert (req["outcome"], req["outcome_by"]) == ("ok", "sentinel")
    assert json.loads(req["proposed_action"]) == {"unit": "apex-bot", "why": "failed"}
    assert await on.round() == []


async def test_a_stuck_dashboard_is_restarted(on, db):
    # Running, but it stopped answering: the failure the drill makes by freezing it
    on.pages[DASHBOARD] = None
    [message] = await on.round()
    assert on.restarted() == ["apex-dashboard"]
    assert message.startswith("🔁 Sentinel:\n• The dashboard (apex-dashboard) was running but did "
                              "not answer. Sentinel restarted it and it is back (A-")
    assert "needs a look" not in message
    [req] = await requests(db)
    assert req["outcome"] == "ok"


async def test_an_open_problem_restarted_later_is_told_over(world, on, monkeypatch):  # noqa: F811
    monkeypatch.setattr(get_settings(), "sentinel_restart", False)
    on.pages[DASHBOARD] = 500
    [alert] = await on.round()
    assert alert == "⚠️ APEX needs a look:\n• The dashboard answers with an error (500)"
    monkeypatch.setattr(get_settings(), "sentinel_restart", True)
    [message] = await on.round()
    assert "Sentinel restarted it and it is back" in message
    assert message.endswith("✅ Over now:\n• The dashboard answers with an error (500)")


async def test_one_that_does_not_come_back_drops_the_level(on, db):
    on.units["apex-api"] = {"ActiveState": "failed"}
    on.stays_broken = ["apex-api"]
    sent = await on.round()
    assert on.restarted() == ["apex-api"]
    [req] = await requests(db)
    name = f"A-{req['number']}"
    assert req["outcome"] == "failed"
    assert await level(db) == "L3"
    # Austin says the level dropped, then the round's own message
    assert sent[0].startswith(f"{name} (sentinel.restart) failed: sentinel.restart drops back from "
                              "L4 to L3")
    assert sent[1].startswith(
        "🔁 Sentinel:\n• The API (apex-api) had stopped: systemd gave up restarting it. Sentinel "
        f"restarted it, but it is not back ({name}): it needs a look\n\n⚠️ APEX needs a look:\n"
        "• The API is not running (apex-api: failed)")

    # Not again within the cooldown
    assert await on.round() == []
    assert on.restarted() == ["apex-api"]

    # After it, the level is L3: Sentinel only says what to do
    state = json.loads(on.state_file.read_text())
    state["sentinel"]["apex-api"] -= sentinel.COOLDOWN_SECONDS
    on.state_file.write_text(json.dumps(state))
    [message] = await on.round()
    assert on.restarted() == ["apex-api"]
    assert message == (
        "🔁 Sentinel:\n• The API (apex-api) had stopped: systemd gave up restarting it. Sentinel "
        "did not restart it: its restarts wait for your OK now (L3). To restart it yourself: "
        "sudo systemctl restart apex-api")
    assert [r["status"] for r in await requests(db)] == ["approved", "cancelled"]


async def test_nothing_is_restarted_while_apex_is_paused(on, db):
    await db.execute("insert into control_state (id, paused) values (1, true)")
    on.units["apex-bot"] = {"ActiveState": "failed"}
    [message] = await on.round()
    assert on.restarted() == []
    assert "Sentinel did not restart it: APEX is paused" in message
    assert "• Austin is not running (apex-bot: failed)" in message
    [req] = await requests(db)
    assert req["status"] == "cancelled"
    assert await level(db) == "L4"

    # Nothing was restarted, so no wait: once APEX resumes, the next round restarts it
    await db.execute("update control_state set paused = false")
    [message] = await on.round()
    assert on.restarted() == ["apex-bot"]
    assert "Sentinel restarted it and it is back" in message


async def test_a_slow_restart_that_worked_is_ok(on, db):
    # systemctl gave up waiting, but systemd finished the restart
    on.units["apex-bot"] = {"ActiveState": "failed"}
    on.restart_slow = True
    [message] = await on.round()
    assert "Sentinel restarted it and it is back" in message
    [req] = await requests(db)
    assert req["outcome"] == "ok"
    assert await level(db) == "L4"


async def test_what_it_did_is_told_once_telegram_is_back(on):
    on.units["apex-bot"] = {"ActiveState": "failed"}
    on.telegram_status = 500
    assert await on.round() == []
    on.telegram_status = 200
    [message] = await on.round()
    assert message.startswith("🔁 Sentinel:\n• Austin (apex-bot) had stopped")
    assert await on.round() == []


async def test_no_restart_starts_after_the_time_is_up(on, monkeypatch, db):
    monkeypatch.setattr(sentinel, "BUDGET_SECONDS", -1)
    on.units["apex-bot"] = {"ActiveState": "failed"}
    [message] = await on.round()
    assert on.restarted() == []
    assert "Sentinel had no time left this round" in message
    assert await requests(db) == []
    # Not counted as a restart: the next round tries
    monkeypatch.setattr(sentinel, "BUDGET_SECONDS", 900)
    await on.round()
    assert on.restarted() == ["apex-bot"]


async def test_a_request_that_cannot_be_filed_restarts_nothing(on, monkeypatch):
    from src import approvals

    async def broken(*args, **options):
        raise OSError("no database")
    monkeypatch.setattr(approvals, "create", broken)
    on.units["apex-bot"] = {"ActiveState": "failed"}
    [message] = await on.round()
    assert on.restarted() == []
    assert "Sentinel could not file its restart request, so it did not restart it" in message


async def test_the_drill_turns_it_on_for_its_one_service(world, monkeypatch):  # noqa: F811
    for name in ("SETTLE_SECONDS", "CHECK_EVERY", "COME_BACK_SECONDS"):
        monkeypatch.setattr(sentinel, name, 0)
    monkeypatch.setattr(sentinel, "deploy_running", lambda: False)
    sentinel.DRILL_FILE.write_text(json.dumps({"unit": "apex-dashboard", "until": time.time() + 60}))
    world.pages[DASHBOARD] = None
    world.units["apex-bot"] = {"ActiveState": "failed"}
    [message] = await world.round()
    assert world.restarted() == ["apex-dashboard"]
    assert ("The dashboard (apex-dashboard) was running but did not answer. Sentinel restarted "
            "it and it is back") in message
    assert "• Austin is not running (apex-bot: failed)" in message

    # Never for another service, and not after its time
    sentinel.DRILL_FILE.write_text(json.dumps({"unit": "apex-api", "until": time.time() + 60}))
    world.pages[sentinel.PAGES["apex-api"]] = None
    await world.round()
    sentinel.DRILL_FILE.write_text(json.dumps({"unit": "apex-dashboard", "until": time.time() - 1}))
    world.pages[DASHBOARD] = None
    state = json.loads(world.state_file.read_text())
    state["sentinel"] = {}
    world.state_file.write_text(json.dumps(state))
    await world.round()
    assert world.restarted() == ["apex-dashboard"]


async def test_without_the_polkit_rule_nothing_drops(on, db):
    on.units["apex-bot"] = {"ActiveState": "failed"}
    on.restart_refused = True
    [message] = await on.round()
    assert on.restarted() == ["apex-bot"]
    assert "Sentinel may not restart it: the polkit rule" in message
    assert "• Austin is not running (apex-bot: failed)" in message
    [req] = await requests(db)
    assert req["outcome"] is None
    assert await level(db) == "L4"

    # Nothing was restarted, so no 6-hour wait: once the rule is in place, the next round does it
    on.restart_refused = False
    [message] = await on.round()
    assert on.restarted() == ["apex-bot", "apex-bot"]
    assert "Sentinel restarted it and it is back" in message


async def test_a_stuck_dashboard_that_stays_stuck(on, db):
    # Its page keeps failing after the restart (the fake pages, not the real dashboard, answer)
    on.pages[DASHBOARD] = None
    on.stays_broken = ["apex-dashboard"]
    [_, message] = await on.round()
    assert "Sentinel restarted it, but it is not back" in message
    [req] = await requests(db)
    assert req["outcome"] == "failed"


@pytest.mark.parametrize("unit, state", [
    ("apex-bot", "inactive"),         # stopped by hand: left alone
    ("apex-bot", "activating"),       # systemd is restarting it itself
    ("apex-forge", "failed"),         # a restart would end Forge's work
    ("apex-rc", "failed"),
    ("cloudflared", "failed"),        # not APEX's own
])
async def test_what_sentinel_leaves_alone(on, db, unit, state):
    on.units[unit] = {"ActiveState": state}
    [message] = await on.round()
    assert on.restarted() == []
    assert "Sentinel" not in message
    assert await requests(db) == []


async def test_a_stuck_page_of_a_service_that_is_not_running_is_not_stuck(on):
    on.units["apex-dashboard"] = {"ActiveState": "inactive"}
    on.pages[DASHBOARD] = None
    await on.round()
    assert on.restarted() == []


async def test_off_by_default(world, db):  # noqa: F811
    world.units["apex-bot"] = {"ActiveState": "failed"}
    [message] = await world.round()
    assert world.restarted() == []
    assert message == "⚠️ APEX needs a look:\n• Austin is not running (apex-bot: failed)"
    assert await requests(db) == []


async def test_not_during_a_deploy(on, monkeypatch):
    monkeypatch.setattr(sentinel, "deploy_running", lambda: True)
    on.pages[DASHBOARD] = None
    await on.round()
    assert on.restarted() == []


async def test_not_while_the_database_does_not_answer(on, monkeypatch):
    async def down(database_url, previous, seen):
        return {"database": "The database does not answer"}
    monkeypatch.setattr(supervisor, "check_requests", down)
    on.units["apex-bot"] = {"ActiveState": "failed"}
    await on.round()
    assert on.restarted() == []


async def test_not_in_a_dry_run(on):
    on.units["apex-bot"] = {"ActiveState": "failed"}
    await on.round(dry_run=True)
    assert on.restarted() == []


async def test_a_page_whose_check_failed_is_not_stuck(on, monkeypatch):
    on.pages[DASHBOARD] = None
    await on.round()  # restarted, and the page answers again
    state = json.loads(on.state_file.read_text())
    state["sentinel"] = {}
    state["open"][f"page:{DASHBOARD}"] = {"text": "The dashboard does not answer", "since": 1, "told": 1e12}
    on.state_file.write_text(json.dumps(state))

    async def broken():
        raise RuntimeError("no")
    monkeypatch.setattr(supervisor, "check_pages", broken)
    await on.round()
    assert on.restarted() == ["apex-dashboard"]  # only the first time


async def test_the_restart_time_is_kept_before_the_restart(on, monkeypatch):
    on.units["apex-bot"] = {"ActiveState": "failed"}

    async def killed(unit, why, label, starting, not_run):
        starting()
        raise SystemExit("the round was stopped")
    monkeypatch.setattr(sentinel, "restart", killed)
    with pytest.raises(SystemExit):
        await on.round()
    assert "apex-bot" in json.loads(on.state_file.read_text())["sentinel"]


async def test_no_restart_when_its_time_cannot_be_saved(on, monkeypatch):
    def full(*args):
        raise OSError("disk full")
    monkeypatch.setattr(supervisor, "save_state", full)
    on.units["apex-bot"] = {"ActiveState": "failed"}
    [message] = await on.round()
    assert on.restarted() == []
    assert "Sentinel did not restart it: the supervisor can't save its state" in message


async def test_a_page_that_failed_at_only_one_look_is_not_restarted(on, monkeypatch):
    # The dashboard's problem is already open; this round it answers at the first look and
    # fails only at the second (a new problem elsewhere makes the round look twice)
    state = {"open": {f"page:{DASHBOARD}": {"text": "The dashboard does not answer", "since": 1,
                                             "told": 1e12}}, "sentinel": {}}
    on.state_file.parent.mkdir(parents=True, exist_ok=True)
    on.state_file.write_text(json.dumps(state))
    on.units["apex-bot"] = {"ActiveState": "inactive"}

    async def fails_now(seconds):
        on.pages[DASHBOARD] = None
    monkeypatch.setattr(supervisor.asyncio, "sleep", fails_now)
    await on.round()
    assert on.restarted() == []


async def test_what_was_not_told_is_kept_short(on):
    state = {"sentinel_lines": [f"line {n}" for n in range(30)]}
    on.state_file.parent.mkdir(parents=True, exist_ok=True)
    on.state_file.write_text(json.dumps(state))
    [message] = await on.round()
    assert message.count("• line") == supervisor.SENTINEL_LINES_KEPT
    assert "• line 29" in message


async def test_a_restart_whose_result_is_unknown_drops_nothing(on, db, monkeypatch):
    async def silent(unit):
        raise sentinel.Unknown(unit)
    monkeypatch.setattr(sentinel, "unit_state", silent)
    on.units["apex-bot"] = {"ActiveState": "failed"}
    [message] = await on.round()
    assert on.restarted() == ["apex-bot"]
    assert "Something went wrong while Sentinel restarted it" in message
    [req] = await requests(db)
    assert req["outcome"] is None
    assert await level(db) == "L4"
    # No 6-hour wait: the next round looks again
    assert "apex-bot" not in json.loads(on.state_file.read_text())["sentinel"]


def test_stuck_services():
    states = {"apex-api": "active", "apex-bot": "failed", "apex-dashboard": "active"}
    problems = {"service:apex-bot": "", f"page:{sentinel.PAGES['apex-api']}": "",
                "page:http://elsewhere/": ""}
    assert sentinel.stuck_services(problems, states) == {"apex-bot": "failed", "apex-api": "stuck"}
    assert sentinel.stuck_services({**problems, "check:pages": ""}, states) == {"apex-bot": "failed"}
