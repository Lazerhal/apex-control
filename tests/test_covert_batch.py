"""The overnight batch as Covert mode's night shift (src/night_batch.py): it starts when the PC
switches to Covert Sleep, once for each switch, and a run going in Covert stops when it leaves."""
import asyncio
import dataclasses
from datetime import datetime, timedelta, timezone

import pytest

from src import night_batch
from src.config import get_settings
from src.machine import modes, morpheus
from src.scheduler import service
from src.scheduler.jobs import JOBS
from tests.test_machine_modes import agent  # noqa: F401 (a fixture)


def now():
    return datetime.now(timezone.utc)


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    """Each test starts as a new API process would: nothing started yet, no state file."""
    settings = get_settings()
    monkeypatch.setattr(settings, "night_batch_enabled", True)
    monkeypatch.setattr(settings, "night_batch_covert", True)
    monkeypatch.setattr(settings, "telegram_bot_token", "token")
    monkeypatch.setattr(settings, "telegram_owner_chat_id", "42")
    monkeypatch.setattr(night_batch, "_started", None)
    monkeypatch.setattr(night_batch, "_current", None)
    monkeypatch.setattr(night_batch, "_last_began", None)
    monkeypatch.setattr(night_batch, "_finished", None)
    monkeypatch.setattr(night_batch, "COVERT_STATE_FILE", tmp_path / "state/covert-batch")
    monkeypatch.setattr(night_batch, "COVERT_CHECK_SECONDS", 0.01)
    monkeypatch.setattr(night_batch, "READ_RETRY_SECONDS", 0)

    async def no_hold():
        return None
    monkeypatch.setattr(night_batch, "check_gpu", no_hold)


class Mode:
    """What covert_stay sees: a switch to Covert (key, when) or None, changeable mid-test."""

    def __init__(self, key="APR-0007", at=None, covert=True):
        self.key, self.at, self.covert = key, at or now(), covert
        self.reads, self.error, self.delay = 0, None, 0

    async def __call__(self):
        self.reads += 1
        if self.delay:
            await asyncio.sleep(self.delay)  # a slow database
        if self.error:
            raise self.error
        return {"mode": "covert_sleep", "label": "Covert Sleep", "key": self.key,
                "status": "approved", "at": self.at} if self.covert else None


@pytest.fixture
def mode(monkeypatch):
    fake = Mode()
    monkeypatch.setattr(night_batch, "covert_stay", fake)
    return fake


@pytest.fixture
def started(monkeypatch, slow_work, sent):
    """The runs of the night-batch job that start_in_covert starts, each run to its end."""
    runs = []

    async def run_job(job_id):
        runs.append(job_id)
        await night_batch.run_night_batch()
        await asyncio.sleep(0.05)  # a slow write of the job's end, as run_job's record can be
        await service.record(job_id, "ok")
    monkeypatch.setattr(service, "run_job", run_job)
    slow_work["go_on"].set()
    return runs


async def start():
    await night_batch.start_in_covert()
    await asyncio.gather(*night_batch._background)


@pytest.fixture
def sent(monkeypatch):
    messages = []

    async def send(token, chat, text):
        messages.append(text)
        return True
    monkeypatch.setattr(night_batch, "send", send)
    return messages


@pytest.fixture
def slow_work(monkeypatch):
    """Local reviews that go on until they are stopped; the drafts find nothing to do."""
    state = {"started": asyncio.Event(), "stopped": False, "go_on": asyncio.Event(),
             "fail": False, "runs": 0}

    async def review(report):
        state["runs"] += 1
        state["started"].set()
        try:
            await state["go_on"].wait()
            report.reviewed.append(5)
            if state["fail"]:
                report.failed.append("review of #6: down")
        except asyncio.CancelledError:
            state["stopped"] = True
            raise

    async def no_projects():
        return []
    monkeypatch.setattr(night_batch, "review_open_prs", review)
    monkeypatch.setattr(night_batch, "projects", no_projects)
    return state


# ── The job ───────────────────────────────────────────────────────

def test_the_job_looks_every_minute_and_ends_at_once():
    (job,) = [job for job in JOBS if job.id == "covert-batch"]
    assert "interval[0:01:00]" in str(job.trigger(night_batch_tz()))
    assert job.quiet and job.timeout_seconds <= 60
    assert night_batch.JOB in {job.id for job in JOBS}


def night_batch_tz():
    from zoneinfo import ZoneInfo
    return ZoneInfo("America/Chicago")


# ── Starting it ───────────────────────────────────────────────────

async def test_a_switch_to_covert_starts_the_batch_once(mode, started):
    await start()
    await start()
    assert started == ["night-batch"]
    assert night_batch.COVERT_STATE_FILE.read_text().split() == ["APR-0007", "finished"]


async def test_a_restart_does_not_start_it_again_for_the_same_switch(mode, started, monkeypatch):
    await start()
    monkeypatch.setattr(night_batch, "_started", None)  # a new process
    await start()
    assert started == ["night-batch"]


async def test_a_state_file_that_cannot_be_written_still_starts_it_once(mode, started,
                                                                         monkeypatch, tmp_path):
    (tmp_path / "file").write_text("")
    monkeypatch.setattr(night_batch, "COVERT_STATE_FILE", tmp_path / "file/covert-batch")
    await start()
    await start()
    assert started == ["night-batch"]


async def test_the_next_switch_to_covert_starts_it_again(mode, started):
    await start()
    mode.key, mode.at = "APR-0009", now()
    await start()
    assert started == ["night-batch", "night-batch"]


async def test_a_1_30_run_after_the_switch_s_own_run_is_skipped(mode, started, slow_work, sent):
    await start()
    await night_batch.run_night_batch()  # 1:30, same switch
    assert slow_work["runs"] == 1 and len(sent) == 1


@pytest.mark.parametrize("stop", ["gpu", "left", "restart"])
async def test_a_switch_run_that_did_not_finish_leaves_the_rest_to_1_30(mode, started, slow_work,
                                                                        sent, monkeypatch, stop):
    if stop == "gpu":
        holds = iter(["gaming"])

        async def check_gpu():
            if reason := next(holds, None):
                raise night_batch.GpuHeld(reason)
        monkeypatch.setattr(night_batch, "check_gpu", check_gpu)
        await start()
    elif stop == "left":
        slow_work["go_on"].clear()
        await night_batch.start_in_covert()
        await slow_work["started"].wait()
        mode.covert = False
        await asyncio.gather(*night_batch._background)
        mode.covert, slow_work["go_on"] = True, asyncio.Event()
        slow_work["go_on"].set()
    else:  # the API stopped halfway
        slow_work["go_on"].clear()
        await night_batch.start_in_covert()
        await slow_work["started"].wait()
        await night_batch.stop_background()
        monkeypatch.setattr(night_batch, "_started", None)
        monkeypatch.setattr(night_batch, "_finished", None)
        slow_work["go_on"].set()
    await start()
    assert started == ["night-batch"]  # the switch itself starts nothing more
    reviewed = slow_work["runs"]
    await night_batch.run_night_batch()  # 1:30
    assert slow_work["runs"] == reviewed + 1


async def test_a_1_30_run_in_a_switch_days_old_runs_again(mode, slow_work, sent):
    mode.at = now() - night_batch.COVERT_START_WITHIN - timedelta(hours=1)
    slow_work["go_on"].set()
    await night_batch.run_night_batch()
    await night_batch.run_night_batch()  # the next night, still in Covert
    assert slow_work["runs"] == 2


async def test_a_run_that_could_not_read_the_mode_counts_for_the_switch(mode, started,
                                                                        slow_work):
    mode.error = RuntimeError("database down")
    await night_batch.run_night_batch()  # 1:30, unwatched
    mode.error = None
    await start()
    assert started == [] and slow_work["runs"] == 1


async def test_another_mode_starts_nothing(mode, started):
    mode.covert = False
    await start()
    assert started == []


async def test_an_old_switch_to_covert_starts_nothing(mode, started):
    mode.at = now() - night_batch.COVERT_START_WITHIN - timedelta(minutes=1)
    await start()
    assert started == []


@pytest.mark.parametrize("setting", ["night_batch_enabled", "night_batch_covert"])
async def test_turned_off_it_starts_nothing(mode, started, monkeypatch, setting):
    monkeypatch.setattr(get_settings(), setting, False)
    await start()
    assert started == [] and mode.reads == 0


async def test_while_paused_nothing_starts_and_it_starts_after_resume(mode, started, monkeypatch):
    paused = [True]

    async def apex_paused():
        return paused[0]
    monkeypatch.setattr(night_batch, "apex_paused", apex_paused)
    await start()
    assert started == []
    paused[0] = False
    await start()
    assert started == ["night-batch"]


async def test_nothing_starts_while_a_run_is_going(mode, started, slow_work, sent):
    slow_work["go_on"].clear()
    run = asyncio.create_task(night_batch.run_night_batch())
    await slow_work["started"].wait()
    mode.key = "APR-0009"  # a new switch while it runs
    await start()
    assert started == []
    slow_work["go_on"].set()
    await run


async def test_a_1_30_run_that_begins_in_covert_counts_for_the_switch(mode, started, sent):
    await night_batch.run_night_batch()  # the scheduled one
    await start()
    assert started == [] and len(sent) == 1


async def test_a_run_that_never_began_is_started_again(mode, started, sent, monkeypatch):
    answers = iter([False, True, False, False])  # paused just as the first one would begin

    async def apex_paused():
        return next(answers)
    monkeypatch.setattr(night_batch, "apex_paused", apex_paused)
    await start()
    assert sent == []
    await start()
    assert started == ["night-batch", "night-batch"]
    assert sent == ["🌙 Overnight batch\nLocal reviews: #5"]


async def test_the_run_it_starts_is_the_night_batch_job_itself(mode, monkeypatch, slow_work,
                                                               sent):
    """Through the scheduler's run_job: its result is where the supervisor looks."""
    recorded = []

    async def record(job_id, result, error=None):
        recorded.append((job_id, result))
    events = []

    async def emit_event(what, spec, **kwargs):
        events.append((what, spec.id))
    monkeypatch.setattr(service, "record", record)
    monkeypatch.setattr(service, "emit_event", emit_event)
    slow_work["go_on"].set()
    await start()
    assert recorded == [("night-batch", "running"), ("night-batch", "ok")]
    assert events == [("completed", "night-batch")]
    assert sent == ["🌙 Overnight batch\nLocal reviews: #5"]


async def test_the_night_batch_job_s_time_limit_stops_the_run_it_starts(mode, monkeypatch,
                                                                         slow_work, sent):
    (spec,) = [spec for spec in JOBS if spec.id == "night-batch"]
    monkeypatch.setattr(service, "JOBS", (dataclasses.replace(spec, timeout_seconds=1),))
    recorded = []

    async def record(job_id, result, error=None):
        recorded.append((job_id, result, error))

    async def emit_event(*args, **kwargs):
        pass
    monkeypatch.setattr(service, "record", record)
    monkeypatch.setattr(service, "emit_event", emit_event)
    await start()
    assert recorded == [("night-batch", "running", None), ("night-batch", "failed", "TimeoutError")]
    assert slow_work["stopped"] and not night_batch.running()


async def test_a_start_for_a_switch_the_pc_has_left_runs_nothing(mode, monkeypatch, slow_work,
                                                                 sent):
    async def run_job(job_id):
        mode.covert = False  # switched away between the look and the run's beginning
        await night_batch.run_night_batch()
    monkeypatch.setattr(service, "run_job", run_job)
    slow_work["go_on"].set()
    await start()
    assert not slow_work["started"].is_set() and sent == []
    assert night_batch._started is None  # not noted: a later switch to Covert still starts it


# ── Stopping it ───────────────────────────────────────────────────

async def test_a_run_in_covert_stops_when_the_pc_leaves_it(mode, slow_work, sent):
    run = asyncio.create_task(night_batch.run_night_batch())
    await slow_work["started"].wait()
    mode.covert = False
    await asyncio.wait_for(run, 5)
    assert slow_work["stopped"]
    assert sent == ["🌙 Overnight batch\nStopped early, the rest is for the next night: "
                    "the PC left Covert mode"]


async def test_a_run_in_covert_that_ends_first_is_not_stopped(mode, slow_work, sent):
    slow_work["go_on"].set()
    await night_batch.run_night_batch()
    assert not slow_work["stopped"] and sent == ["🌙 Overnight batch\nLocal reviews: #5"]


async def test_a_run_outside_covert_is_not_watched(mode, slow_work, sent):
    mode.covert = False
    run = asyncio.create_task(night_batch.run_night_batch())
    await slow_work["started"].wait()
    await asyncio.sleep(0.1)
    assert mode.reads == 1 and not run.done()
    slow_work["go_on"].set()
    await run
    assert sent == ["🌙 Overnight batch\nLocal reviews: #5"]


async def test_a_mode_that_cannot_be_read_never_stops_a_run(mode, slow_work, sent):
    run = asyncio.create_task(night_batch.run_night_batch())
    await slow_work["started"].wait()
    mode.error = RuntimeError("database down")
    await asyncio.sleep(0.1)
    assert not run.done()
    slow_work["go_on"].set()
    await run
    assert not slow_work["stopped"]


async def test_a_mode_that_cannot_be_read_at_the_start_is_tried_again(mode, slow_work, sent):
    mode.error = RuntimeError("database down")
    slow_work["go_on"].set()
    await night_batch.run_night_batch()
    assert mode.reads >= night_batch.READ_TRIES
    assert sent == ["🌙 Overnight batch\nLocal reviews: #5"]


async def test_a_run_begun_with_the_mode_unknown_is_watched_once_it_reads_covert(mode, slow_work,
                                                                                sent):
    mode.error = RuntimeError("database down")
    run = asyncio.create_task(night_batch.run_night_batch())
    await slow_work["started"].wait()
    mode.error = None  # reads again: in Covert
    for _ in range(100):
        if night_batch._started == mode.key:
            break
        await asyncio.sleep(0.01)
    assert night_batch._started == mode.key  # noted: the switch doesn't start a second run
    mode.covert = False
    await asyncio.wait_for(run, 5)
    assert slow_work["stopped"] and "the PC left Covert mode" in sent[0]


async def test_a_run_begun_with_the_mode_unknown_outside_covert_runs_on(mode, slow_work, sent):
    mode.error = RuntimeError("database down")
    run = asyncio.create_task(night_batch.run_night_batch())
    await slow_work["started"].wait()
    mode.error, mode.covert = None, False  # reads again: not in Covert
    await asyncio.sleep(0.1)
    assert not run.done()
    slow_work["go_on"].set()
    await run
    assert not slow_work["stopped"] and sent == ["🌙 Overnight batch\nLocal reviews: #5"]


async def test_a_1_30_run_waiting_on_a_switch_run_that_left_covert_does_the_rest(mode, started,
                                                                                 slow_work, sent,
                                                                                 monkeypatch):
    recorded = []

    async def record(job_id, result, error=None):
        recorded.append((job_id, result))
    monkeypatch.setattr(service, "record", record)
    slow_work["go_on"].clear()
    await night_batch.start_in_covert()
    await slow_work["started"].wait()
    at_1_30 = asyncio.create_task(night_batch.run_night_batch())
    await asyncio.sleep(0.05)
    mode.covert = False
    for _ in range(200):
        if slow_work["stopped"]:
            break
        await asyncio.sleep(0.01)
    slow_work["go_on"].set()
    await asyncio.wait_for(at_1_30, 5)
    await asyncio.gather(*night_batch._background)
    assert slow_work["stopped"] and slow_work["runs"] == 2
    assert sent == ["🌙 Overnight batch\nStopped early, the rest is for the next night: "
                    "the PC left Covert mode", "🌙 Overnight batch\nLocal reviews: #5"]
    # The job's row says running again while the rest is done, after the first run's end
    # The first run's job writes its end first, then the row says running while the rest is done
    assert recorded == [("night-batch", "ok"), ("night-batch", "running")]


async def test_a_1_30_run_waiting_on_a_switch_run_that_did_nothing_does_the_night_s_run(
        mode, started, slow_work, sent):
    await night_batch.start_in_covert()  # the switch is seen...
    mode.covert, mode.delay = False, 0.05  # ...and is gone by the time its run reads the mode
    for _ in range(200):
        if night_batch.running():
            break
        await asyncio.sleep(0.005)
    assert night_batch.running()
    at_1_30 = asyncio.create_task(night_batch.run_night_batch())  # waits on it
    await asyncio.wait_for(at_1_30, 5)
    await asyncio.gather(*night_batch._background)
    assert started == ["night-batch"] and slow_work["runs"] == 1
    assert sent == ["🌙 Overnight batch\nLocal reviews: #5"]


async def test_a_switch_run_with_a_failed_part_leaves_a_retry_to_1_30(mode, started, slow_work,
                                                                      sent):
    slow_work["fail"] = True
    await night_batch.start_in_covert()
    await asyncio.gather(*night_batch._background, return_exceptions=True)
    assert night_batch._started == mode.key and night_batch._finished is None
    slow_work["fail"] = False
    await night_batch.run_night_batch()  # 1:30
    assert slow_work["runs"] == 2 and night_batch._finished == mode.key


async def test_a_switch_run_whose_report_did_not_arrive_leaves_a_retry_to_1_30(mode, started,
                                                                               slow_work,
                                                                               monkeypatch):
    async def refused(token, chat, text):
        return False
    monkeypatch.setattr(night_batch, "send", refused)
    await night_batch.start_in_covert()
    results = await asyncio.gather(*night_batch._background, return_exceptions=True)
    assert [type(r) for r in results] == [RuntimeError] and night_batch._finished is None
    assert night_batch.COVERT_STATE_FILE.read_text().split() == [mode.key]
    sent = []

    async def send(token, chat, text):
        sent.append(text)
        return True
    monkeypatch.setattr(night_batch, "send", send)
    await night_batch.run_night_batch()  # 1:30
    assert slow_work["runs"] == 2 and night_batch._finished == mode.key


async def test_a_run_begun_with_the_mode_unknown_counts_for_the_switch_it_found(mode, slow_work,
                                                                               sent):
    mode.error = RuntimeError("database down")
    run = asyncio.create_task(night_batch.run_night_batch())
    await slow_work["started"].wait()
    mode.error = None  # in Covert
    for _ in range(100):
        if night_batch._started == mode.key:
            break
        await asyncio.sleep(0.01)
    slow_work["go_on"].set()
    await run
    assert night_batch._finished == mode.key
    await night_batch.run_night_batch()  # 1:30: this switch has had its run
    assert slow_work["runs"] == 1


async def test_stopping_the_scheduler_waits_only_so_long(monkeypatch):
    monkeypatch.setattr(night_batch, "STOP_SECONDS", 0.05)
    release = asyncio.Event()

    async def stubborn():
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            await release.wait()  # work that doesn't end on a cancel
    task = asyncio.create_task(stubborn())
    night_batch._background.add(task)
    await asyncio.sleep(0)  # started, so the cancel lands inside its try
    try:
        await asyncio.wait_for(night_batch.stop_background(), 1)
    finally:
        release.set()
        await task
        night_batch._background.discard(task)


async def test_turned_off_a_run_in_covert_is_not_watched(mode, slow_work, sent, monkeypatch):
    monkeypatch.setattr(get_settings(), "night_batch_covert", False)
    slow_work["go_on"].set()
    await night_batch.run_night_batch()
    assert mode.reads == 0


async def test_one_run_at_a_time_and_a_second_ends_with_the_first(mode, slow_work, sent):
    first = asyncio.create_task(night_batch.run_night_batch())
    await slow_work["started"].wait()
    second = asyncio.create_task(night_batch.run_night_batch())
    await asyncio.sleep(0.05)
    assert not second.done()  # waits: its job's result must not say it ended
    slow_work["go_on"].set()
    await asyncio.gather(first, second)
    assert sent == ["🌙 Overnight batch\nLocal reviews: #5"]


async def test_a_second_run_gets_the_first_one_s_failure(mode, slow_work, sent):
    slow_work["fail"] = True
    first = asyncio.create_task(night_batch.run_night_batch())
    await slow_work["started"].wait()
    second = asyncio.create_task(night_batch.run_night_batch())
    await asyncio.sleep(0.05)
    slow_work["go_on"].set()
    results = await asyncio.gather(first, second, return_exceptions=True)
    assert [type(r) for r in results] == [RuntimeError, RuntimeError] and len(sent) == 1


async def test_a_second_run_s_time_limit_never_stops_the_first(mode, slow_work, sent):
    first = asyncio.create_task(night_batch.run_night_batch())
    await slow_work["started"].wait()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(night_batch.run_night_batch(), 0.05)
    assert not first.done()
    slow_work["go_on"].set()
    await first
    assert not slow_work["stopped"] and sent == ["🌙 Overnight batch\nLocal reviews: #5"]


async def test_a_run_while_paused_still_waits_for_the_one_going(mode, slow_work, sent,
                                                                 monkeypatch):
    first = asyncio.create_task(night_batch.run_night_batch())
    await slow_work["started"].wait()

    async def paused():
        return True
    monkeypatch.setattr(night_batch, "apex_paused", paused)  # /pause stops no run that goes
    second = asyncio.create_task(night_batch.run_night_batch())
    await asyncio.sleep(0.05)
    assert not second.done()
    slow_work["go_on"].set()
    await asyncio.gather(first, second)


async def test_a_waiting_run_fails_when_the_run_it_waits_for_is_stopped(mode, slow_work, sent):
    first = asyncio.create_task(night_batch.run_night_batch())
    await slow_work["started"].wait()
    second = asyncio.create_task(night_batch.run_night_batch())
    await asyncio.sleep(0.05)
    first.cancel()
    with pytest.raises(RuntimeError, match="was stopped"):
        await second
    assert first.cancelled() and slow_work["stopped"]


async def test_stopping_the_scheduler_stops_the_run_covert_started(mode, started, slow_work,
                                                                    sent):
    slow_work["go_on"].clear()
    await night_batch.start_in_covert()
    await slow_work["started"].wait()
    await night_batch.stop_background()
    assert slow_work["stopped"] and not night_batch.running() and not night_batch._background


async def test_the_job_s_time_limit_stops_the_work_behind_the_watch(mode):
    stopped = []

    async def forever():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            stopped.append(True)
            raise
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(night_batch.until_left_covert(forever()), 0.05)
    assert stopped == [True]


async def test_the_work_s_own_error_comes_through_the_watch(mode):
    async def broken():
        raise ValueError("broken")
    with pytest.raises(ValueError, match="broken"):
        await night_batch.until_left_covert(broken())


# ── What counts as Covert ─────────────────────────────────────────

async def test_covert_is_the_mode_last_switched_to(agent):  # noqa: F811 (the fixture)
    from src.db.session import AsyncSessionLocal
    assert await night_batch.covert_stay() is None
    async with AsyncSessionLocal() as session:
        req = await morpheus.request_mode(session, modes.MODES["covert_sleep"],
                                          requested_by="test", scheduled=True)
    stay = await night_batch.covert_stay()
    assert stay["mode"] == "covert_sleep" and stay["key"] == morpheus.rules.key(req.number)
    assert now() - stay["at"] < timedelta(minutes=1)
    async with AsyncSessionLocal() as session:
        await morpheus.request_mode(session, modes.MODES["normal"], requested_by="test",
                                    scheduled=True)
    assert await night_batch.covert_stay() is None
