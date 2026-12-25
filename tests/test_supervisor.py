"""The supervisor, with fake systemctl and tmux programs and a fake Telegram."""
import json
import os
import sys
import time

import httpx
import pytest

from src import sentinel, supervisor
from src.forge_worker.runner import CommandResult
from tests.conftest import TELEGRAM_TOKEN

FAKE = """#!{python}
import json, pathlib, sys
state = json.loads(pathlib.Path({state!r}).read_text())
args = sys.argv[1:]
if {name!r} == "systemctl":
    if "restart" in args:
        unit = args[-1]
        with open(pathlib.Path({state!r}).with_name("restarts.log"), "a") as log:
            log.write(unit + "\\n")
        if state.get("restart_refused"):
            sys.exit(f"Failed to restart {{unit}}.service: Access denied")
        if unit not in state.get("stays_broken", []):
            state["units"].pop(unit, None)
            pathlib.Path({state!r}).write_text(json.dumps(state))
        if state.get("restart_slow"):
            sys.exit("Job for " + unit + ".service canceled")
    elif "apex-backup-offsite" in args:
        for key, value in state["offsite"].items():
            print(f"{{key}}={{value}}")
    elif "apex-backup" in args:
        for key, value in state["backup"].items():
            print(f"{{key}}={{value}}")
    else:
        blocks = []
        for unit in args[3:]:
            values = {{"ActiveState": "active", "NRestarts": "0", **state["units"].get(unit, {{}})}}
            full = unit if "." in unit else unit + ".service"
            blocks.append("\\n".join([f"Id={{full}}"] + [f"{{k}}={{v}}" for k, v in values.items()]))
        print("\\n\\n".join(blocks))
else:
    screen = state["screens"][args[1]]
    if screen is None:
        sys.exit("no server running")
    print(screen)
"""
QUESTION = "Bash command\n  secret-command\nDo you want to proceed?\n ❯ 1. Yes\n   2. No\n"


class World:
    """What the fakes answer, and what was sent."""

    def __init__(self, folder):
        self.folder = folder
        self.units, self.screens = {}, {"apex-forge": "❯ type here", "apex-rc": "✔ Connected · repos"}
        self.backup = {"Result": "success"}
        self.offsite = {"LoadState": "not-found", "Result": "success"}  # not installed
        self.dump = folder / "apex-2026-12-18.dump"
        self.dump.write_text("backup")
        self.pages = {}
        self.telegram_status = 200
        self.sent = []
        self.state_file = folder / "state" / "supervisor.json"
        # What a systemctl restart does: refused (no polkit rule), or the service stays broken
        # or it ends with an error although the service came back (systemd took long to stop it)
        self.restart_refused, self.stays_broken, self.restart_slow = False, [], False
        self.past_restarts = []

    def save(self):
        (self.folder / "world.json").write_text(json.dumps(
            {"units": self.units, "screens": self.screens, "backup": self.backup, "offsite": self.offsite,
             "restart_refused": self.restart_refused, "stays_broken": self.stays_broken,
             "restart_slow": self.restart_slow}))

    def this_round(self) -> list[str]:
        log = self.folder / "restarts.log"
        return log.read_text().split() if log.exists() else []

    def restarted(self) -> list[str]:
        """Every restart so far, in order."""
        return self.past_restarts + self.this_round()

    def fixed(self, url: str) -> bool:
        """A stuck page answers again once its service was restarted in this round. A page
        made to fail in a later round fails again."""
        unit = next((unit for unit, page in sentinel.PAGES.items() if page == url), None)
        return (unit in self.this_round() and unit not in self.stays_broken
                and not self.restart_refused)

    def answer(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.telegram.org":
            assert request.url.path == f"/bot{TELEGRAM_TOKEN}/sendMessage"
            body = json.loads(request.content)
            assert body["chat_id"] == "1"
            if self.telegram_status == 200:
                self.sent.append(body["text"])
            return httpx.Response(self.telegram_status)
        status = 200 if self.fixed(str(request.url)) else self.pages.get(str(request.url), 200)
        if status is None:
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(status)

    async def round(self, **options) -> list[str]:
        """One round; returns what it sent."""
        self.save()
        self.sent = []
        self.code = await supervisor.run_round(self.state_file, **options)
        # What a restart changed
        self.units = json.loads((self.folder / "world.json").read_text())["units"]
        for url in list(self.pages):
            if self.fixed(url):
                del self.pages[url]
        self.past_restarts += self.this_round()
        (self.folder / "restarts.log").unlink(missing_ok=True)
        return self.sent


@pytest.fixture
async def add_job(db):
    async def add(job_id, result="ok", minutes=5, name="Nightly job"):
        await db.execute(
            "insert into jobs_registry (id, apscheduler_id, name, last_result, last_run) "
            "values (gen_random_uuid(), $1, $2, $3, now() - $4 * interval '1 minute')",
            job_id, name, result, minutes)
    return add


@pytest.fixture
async def world(tmp_path, monkeypatch, add_job):
    await add_job("heartbeat", name="Scheduler heartbeat")
    world = World(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("systemctl", "tmux"):
        (bin_dir / name).write_text(FAKE.format(
            python=sys.executable, name=name, state=str(tmp_path / "world.json")))
        (bin_dir / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(supervisor, "RECHECK_SECONDS", 0)
    monkeypatch.setattr(sentinel, "DRILL_FILE", tmp_path / "sentinel-drill.json")
    monkeypatch.setattr(supervisor, "BACKUP_FOLDER", tmp_path)
    monkeypatch.setattr(supervisor, "OFFSITE_STATUS", tmp_path / "offsite.json")
    real = httpx.AsyncClient
    monkeypatch.setattr(supervisor.httpx, "AsyncClient",
                        lambda **options: real(**{"transport": httpx.MockTransport(world.answer), **options}))
    return world


@pytest.fixture
async def add_request(project, db):
    async def add(number, status, minutes):
        await db.execute(
            "insert into change_requests (id, key, number, project_id, requested_by, text, status, "
            "created_at, updated_at) values (gen_random_uuid(), $1, $2, $3, 'me', 'private text', $4, "
            "now() - $5 * interval '1 minute', now() - $5 * interval '1 minute')",
            f"APX-{number}", number, project["id"], status, minutes)
    return add


async def test_all_well_sends_nothing(world):
    assert await world.round() == []
    assert world.code == 0


async def test_told_once_then_daily_then_over(world):
    world.units["apex-bot"] = {"ActiveState": "failed"}
    assert await world.round() == ["⚠️ APEX needs a look:\n• Austin is not running (apex-bot: failed)"]
    assert await world.round() == []

    state = json.loads(world.state_file.read_text())
    state["open"]["service:apex-bot"]["told"] -= supervisor.REMIND_SECONDS
    world.state_file.write_text(json.dumps(state))
    [reminder] = await world.round()
    assert reminder.startswith("⏳ Still not fixed:\n• Austin is not running (apex-bot: failed) (since ")
    assert await world.round() == []

    world.units.clear()
    assert await world.round() == ["✅ Over now:\n• Austin is not running (apex-bot: failed)"]
    assert await world.round() == []


async def test_gone_at_the_second_look_is_no_alarm(world, monkeypatch):
    # A deploy restarts the API
    world.units["apex-api"] = {"ActiveState": "activating"}

    async def restarted(seconds):
        world.units.clear()
        world.save()
    monkeypatch.setattr(supervisor.asyncio, "sleep", restarted)
    assert await world.round() == []


@pytest.mark.parametrize("unit, label", supervisor.SERVICES.items())
async def test_each_service_is_checked(world, unit, label):
    world.units[unit] = {"ActiveState": "inactive"}
    [text] = await world.round()
    assert f"• {label} is not running ({unit}: inactive)" in text


async def test_a_service_that_keeps_restarting(world):
    world.units["apex-api"] = {"NRestarts": "7"}  # from before the first round
    assert await world.round() == []
    world.units["apex-api"] = {"NRestarts": "9"}
    assert await world.round() == []
    world.units["apex-api"] = {"NRestarts": "12"}
    [text] = await world.round()
    assert "The API restarted 3 times since the last check (apex-api)" in text


async def test_restarts_after_a_boot(world):
    world.units["apex-api"] = {"NRestarts": "10"}
    await world.round()
    world.units["apex-api"] = {"NRestarts": "8"}
    [text] = await world.round()
    assert "The API restarted 8 times" in text


async def test_restarts_are_told_once_telegram_is_back(world):
    await world.round()
    world.units["apex-api"] = {"NRestarts": "12"}
    world.telegram_status = 500
    await world.round()
    world.telegram_status = 200
    [text] = await world.round()
    assert "The API restarted 12 times" in text


async def test_restarts_between_the_two_looks_count_next_time(world, monkeypatch):
    await world.round()
    world.units = {"apex-api": {"NRestarts": "2"}, "apex-bot": {"ActiveState": "failed"}}

    async def restarts_go_on(seconds):
        world.units["apex-api"] = {"NRestarts": "8"}
        world.save()
    with monkeypatch.context() as patch:
        patch.setattr(supervisor.asyncio, "sleep", restarts_go_on)
        [text] = await world.round()
    assert "The API" not in text
    [text] = await world.round()
    assert "The API restarted 6 times" in text


async def test_an_open_problem_seen_only_at_the_second_look_is_not_over(world, monkeypatch):
    world.units["apex-bot"] = {"ActiveState": "activating"}
    await world.round()
    world.units = {"apex-dashboard": {"ActiveState": "failed"}}

    async def bot_crashes_again(seconds):
        world.units["apex-bot"] = {"ActiveState": "activating"}
        world.save()
    monkeypatch.setattr(supervisor.asyncio, "sleep", bot_crashes_again)
    [text] = await world.round()
    assert "The dashboard is not running" in text and "Over now" not in text


@pytest.mark.parametrize("status, trouble", [
    (None, "does not answer"), (500, "answers with an error (500)")])
async def test_pages(world, status, trouble):
    world.pages[supervisor.PAGES["The dashboard"]] = status
    assert await world.round() == [f"⚠️ APEX needs a look:\n• The dashboard {trouble}"]


async def test_claude_code_gone_from_tmux(world):
    # systemd still calls the service active
    world.screens["apex-forge"] = None
    [text] = await world.round()
    assert "Forge has stopped: Claude Code is not running" in text


async def test_remote_control_disconnected(world):
    world.screens["apex-rc"] = "· Reconnecting · repos"
    [text] = await world.round()
    assert "Remote Control is not connected" in text


async def test_remote_control_session_title_is_not_its_status(world):
    world.screens["apex-rc"] = "\n✔ Connected · repos\n   Fix the reconnecting websocket"
    assert await world.round() == []


async def test_an_unanswered_question(world):
    world.screens["apex-forge"] = QUESTION
    assert await world.round() == []  # Hunter may be answering it right now
    [text] = await world.round()
    assert "Forge is waiting for an answer to a question" in text
    # What is on the screen is neither sent nor saved
    assert "secret-command" not in text + world.state_file.read_text()


async def test_a_question_is_the_same_while_the_rest_of_the_screen_changes(world):
    world.screens["apex-forge"] = "8 lines up\n" * 9 + QUESTION.replace("❯ 1.", "  1.").replace("  2.", "❯ 2.")
    await world.round()
    world.screens["apex-forge"] = "changed\n" + world.screens["apex-forge"] + "\n3m 12s"
    [text] = await world.round()
    assert "waiting for an answer" in text


async def test_two_different_questions_are_no_problem(world):
    world.screens["apex-forge"] = QUESTION
    await world.round()
    world.screens["apex-forge"] = QUESTION.replace("secret", "other")
    assert await world.round() == []


async def test_stuck_build(world, add_request):
    await add_request(1, "building", supervisor.BUILDING_MAX_MINUTES + 1)
    await add_request(2, "queued", 500)  # it waits for the build, which is told already
    assert await world.round() == ["⚠️ APEX needs a look:\n• APX-1 has been building for 91 minutes"]


async def test_stuck_queue(world, add_request):
    await add_request(1, "queued", supervisor.QUEUED_MAX_MINUTES + 1)
    [text] = await world.round()
    assert "APX-1 has been queued for 31 minutes and nothing is being built" in text
    assert "private text" not in text


async def test_a_paused_queue_is_not_stuck(world, add_request, db):
    await add_request(1, "queued", supervisor.QUEUED_MAX_MINUTES + 1)
    await db.execute("insert into control_state (id, paused) values (1, true) "
                     "on conflict (id) do update set paused = true")
    assert await world.round() == []


async def test_the_next_stuck_request_is_told_too(world, add_request, db):
    await add_request(1, "queued", 60)
    await add_request(2, "queued", 50)
    await world.round()
    await db.execute("update change_requests set status = 'cancelled' where key = 'APX-1'")
    [text] = await world.round()
    assert "look:\n• APX-2 has been queued" in text and "now:\n• APX-1 has been queued" in text


async def test_no_answer_about_the_backup(world):
    world.backup.clear()
    [text] = await world.round()
    assert "could not check the backup" in text and "failed" not in text


async def test_queued_in_a_deleted_project(world, add_request, db):
    # The worker leaves it alone, and it can't be cancelled
    await add_request(1, "queued", 500)
    await db.execute("update projects set deleted_at = now()")
    assert await world.round() == []


async def test_requests_that_are_fine(world, add_request):
    await add_request(1, "building", 40)
    await add_request(2, "queued", 500)
    await add_request(3, "review", 5000)
    assert await world.round() == []


async def test_scheduler_stopped(world, db):
    await db.execute("update jobs_registry set last_run = now() - interval '45 minutes'")
    assert await world.round() == []  # the PC may have just woken up
    assert await world.round() == [
        "⚠️ APEX needs a look:\n• The scheduler has run no jobs for 45 minutes"]


async def test_scheduler_waiting_for_its_first_run(world, db):
    await db.execute("update jobs_registry set last_run = null")
    assert await world.round() == []
    await db.execute("update jobs_registry set created_at = now() - interval '45 minutes'")
    assert await world.round() == []
    assert len(await world.round()) == 1


async def test_late_heartbeat_that_came_after_all(world, db):
    for _ in range(2):  # late in two rounds, but fine in between
        await db.execute("update jobs_registry set last_run = now() - interval '8 hours'")
        assert await world.round() == []
        await db.execute("update jobs_registry set last_run = now()")
        assert await world.round() == []


async def test_scheduler_never_started(world, db):
    await db.execute("delete from jobs_registry")
    [text] = await world.round()
    assert "The scheduler has never started" in text


async def test_failed_and_missed_jobs(world, add_job, db):
    await add_job("a", "failed", name="Job A")
    await add_job("b", "missed", name="Job B", minutes=5000)
    await add_job("c", minutes=5000, name="Job C")
    await add_job("d", "interrupted", name="Job D")
    await add_job("e", "running", name="Job E")
    assert await world.round() == ['⚠️ APEX needs a look:\n• The scheduled job "Job A" failed\n'
                                   '• The scheduled job "Job B" missed its last run\n'
                                   '• The scheduled job "Job D" was cut off when the API stopped']
    await db.execute("update jobs_registry set last_result = 'running'")
    assert await world.round() == []  # not over before the new run went well
    await db.execute("update jobs_registry set last_result = 'ok'")
    [text] = await world.round()
    assert text.startswith("✅ Over now:") and "Job A" in text and "Job B" in text


async def test_database_down_does_not_end_a_stopped_scheduler(world, db, monkeypatch):
    await db.execute("update jobs_registry set last_run = now() - interval '45 minutes'")
    await world.round()
    assert len(await world.round()) == 1
    with monkeypatch.context() as patch:
        patch.setattr(supervisor.get_settings(), "database_url", "postgresql://me@127.0.0.1:1/x")
        await world.round()
    assert await world.round() == ["✅ Over now:\n• The database does not answer"]


async def test_database_down_does_not_end_a_stuck_build(world, add_request, db, monkeypatch):
    await add_request(1, "building", 200)
    assert len(await world.round()) == 1
    with monkeypatch.context() as patch:
        # Nothing listens on port 1
        patch.setattr(supervisor.get_settings(), "database_url", "postgresql://me:hunter2@127.0.0.1:1/x")
        [text] = await world.round()
        assert text == "⚠️ APEX needs a look:\n• The database does not answer"
    await db.execute("update change_requests set status = 'review'")
    [text] = await world.round()
    assert "Over now" in text and "The database" in text and "APX-1" in text


async def test_failed_backup(world):
    world.backup["Result"] = "exit-code"
    [text] = await world.round()
    assert "The last backup failed" in text


async def test_old_backup(world):
    # systemd says success: it knows only about this boot
    thirty_hours_ago = time.time() - 30 * 3600
    os.utime(world.dump, (thirty_hours_ago, thirty_hours_ago))
    (world.folder / "apex-2026-12-19.dump").touch()  # an empty one is no backup
    [text] = await world.round()
    assert "The newest backup is 30 hours old" in text


async def test_no_backup_at_all(world):
    world.dump.unlink()
    [text] = await world.round()
    assert "There is no backup in" in text


def offsite_ran(world, hours_ago=1.0, result="ok"):
    """apex-backup-offsite is installed and wrote its status file."""
    world.offsite = {"LoadState": "loaded", "Result": "success"}
    finished = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - hours_ago * 3600))
    (world.folder / "offsite.json").write_text(json.dumps(
        {"finished": finished, "day": "2026-12-24", "result": result, "message": "", "files": [],
         "pruned": []}))


async def test_offsite_not_installed_says_nothing(world):
    assert await world.round() == []


async def test_offsite_installed_and_fresh(world):
    offsite_ran(world)
    assert await world.round() == []


async def test_offsite_failed(world):
    offsite_ran(world)
    world.offsite["Result"] = "exit-code"
    [text] = await world.round()
    assert "The last off-site backup failed" in text


async def test_offsite_status_says_failed(world):
    offsite_ran(world, result="failed")
    [text] = await world.round()
    assert "The last off-site backup failed" in text


async def test_offsite_old(world):
    offsite_ran(world, hours_ago=40)
    [text] = await world.round()
    assert "The newest off-site backup is 40 hours old" in text


async def test_offsite_masked_unit_is_a_problem(world):
    world.offsite = {"LoadState": "masked", "Result": "success"}
    [text] = await world.round()
    assert "The off-site backup unit can't run (LoadState=masked)" in text


async def test_offsite_installed_but_never_ran(world):
    world.offsite = {"LoadState": "loaded", "Result": "success"}
    [text] = await world.round()
    assert "There is no off-site backup yet" in text


async def test_offsite_problem_is_over_once_it_runs(world):
    offsite_ran(world, hours_ago=40)
    await world.round()
    offsite_ran(world)
    [text] = await world.round()
    assert "Over now" in text and "off-site" in text


async def test_offsite_status_unreadable_is_a_failed_check(world):
    world.offsite = {"LoadState": "loaded", "Result": "success"}
    (world.folder / "offsite.json").write_text("{not json")
    [text] = await world.round()
    assert "could not check the off-site backup" in text


def failing_scandir(monkeypatch, failures):
    """os.scandir in the supervisor fails `failures` times, as the F: drive does now and then."""
    real, calls = os.scandir, []

    def scandir(path):
        calls.append(path)
        if len(calls) <= failures:
            raise OSError(12, "Cannot allocate memory")
        return real(path)
    monkeypatch.setattr(supervisor.os, "scandir", scandir)
    monkeypatch.setattr(supervisor, "BACKUP_READ_WAIT", 0)
    return calls


async def test_a_short_read_failure_of_the_backup_folder_is_tried_again(world, monkeypatch):
    calls = failing_scandir(monkeypatch, 2)
    assert await world.round() == []
    assert len(calls) == 3


async def test_a_folder_that_cannot_be_read_is_not_called_empty(world, monkeypatch):
    failing_scandir(monkeypatch, 99)
    [text] = await world.round()
    assert "could not check the backup" in text and "There is no backup" not in text


async def test_a_broken_check_is_told_and_hides_nothing(world, monkeypatch):
    async def broken():
        raise RuntimeError("private detail")
    monkeypatch.setattr(supervisor, "check_pages", broken)
    world.units["apex-bot"] = {"ActiveState": "failed"}
    [text] = await world.round()
    assert "The supervisor could not check the pages" in text and "Austin is not running" in text
    assert "private detail" not in text


async def test_a_broken_check_does_not_end_its_problems(world, monkeypatch):
    world.units["apex-bot"] = {"ActiveState": "failed", "NRestarts": "5"}
    await world.round()

    async def broken(previous, seen):
        raise OSError
    with monkeypatch.context() as patch:
        patch.setattr(supervisor, "check_services", broken)
        assert await world.round() == [
            "⚠️ APEX needs a look:\n• The supervisor could not check the services"]
    assert json.loads(world.state_file.read_text())["restarts"]["apex-bot"] == 5


async def test_no_answer_about_the_services(world, monkeypatch):
    world.units["apex-api"] = {"NRestarts": "7"}
    await world.round()
    real = supervisor.run_command

    async def timed_out(args, **options):
        if "Id,ActiveState,NRestarts" in args:
            return CommandResult(-1, "", "systemctl timed out")
        return await real(args, **options)
    with monkeypatch.context() as patch:
        patch.setattr(supervisor, "run_command", timed_out)
        assert await world.round() == [
            "⚠️ APEX needs a look:\n• The supervisor could not check the services"]
    assert await world.round() == ["✅ Over now:\n• The supervisor could not check the services"]


async def test_a_question_outlasts_a_broken_check(world, monkeypatch):
    world.screens["apex-forge"] = QUESTION
    await world.round()
    assert len(await world.round()) == 1

    async def broken(previous, seen):
        raise OSError
    with monkeypatch.context() as patch:
        patch.setattr(supervisor, "check_screens", broken)
        await world.round()
    assert await world.round() == ["✅ Over now:\n• The supervisor could not check the screens"]


async def test_a_new_question_is_told_after_a_failed_message(world):
    world.screens["apex-forge"] = QUESTION
    await world.round()
    await world.round()
    world.screens["apex-forge"] = QUESTION.replace("secret", "other")
    world.telegram_status = 500
    await world.round()
    world.telegram_status = 200
    [text] = await world.round()
    assert "needs a look:\n• Forge is waiting" in text and "Over now:\n• Forge is waiting" in text


async def test_state_that_cannot_be_saved(world, monkeypatch):
    def full(*args):
        raise OSError("No space left on device")
    world.units["apex-bot"] = {"ActiveState": "failed"}
    monkeypatch.setattr(supervisor.os, "replace", full)
    [text] = await world.round()
    assert "Austin is not running" in text and "repeats its messages" in text
    assert world.code == 1
    assert list(world.state_file.parent.iterdir()) == []


@pytest.mark.parametrize("status", [401, 500])
async def test_a_message_that_failed_is_sent_next_time(world, status):
    world.units["apex-bot"] = {"ActiveState": "failed"}
    world.telegram_status = status
    assert await world.round() == []
    assert world.code == 1
    world.telegram_status = 200
    assert len(await world.round()) == 1
    assert world.code == 0


async def test_the_token_is_not_logged(world, monkeypatch, caplog):
    def refuse(request):
        if request.url.host == "api.telegram.org":
            raise httpx.ConnectError(f"failed for {request.url}", request=request)
        return httpx.Response(200)
    monkeypatch.setattr(world, "answer", refuse)
    world.units["apex-bot"] = {"ActiveState": "failed"}
    await world.round()
    assert world.code == 1
    assert "Telegram could not be reached" in caplog.text
    assert TELEGRAM_TOKEN not in caplog.text


async def test_dry_run_sends_and_saves_nothing(world, caplog):
    world.units["apex-bot"] = {"ActiveState": "failed"}
    assert await world.round(dry_run=True) == []
    assert "Austin is not running" in caplog.text
    assert not world.state_file.exists()


@pytest.mark.parametrize("text", ["{", "[]", '{"open": {"x": {}}}', '{"open": []}'])
async def test_unreadable_state_starts_afresh(world, text):
    world.state_file.parent.mkdir()
    world.state_file.write_text(text)
    world.units["apex-bot"] = {"ActiveState": "failed"}
    assert len(await world.round()) == 1
    assert await world.round() == []
