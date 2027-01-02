"""Scheduled jobs, with the real APScheduler and the test database."""
import asyncio
import dataclasses
import time
from datetime import datetime, timedelta, timezone

import pytest
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import create_engine, inspect

from src.scheduler import jobs, service
from src.scheduler.jobs import HEARTBEAT, JOBS, SKIPPED, JobSpec
from tests.conftest import DATABASE_URL


async def until(check, seconds=10):
    """Waits until check() gives something, and returns it."""
    for _ in range(seconds * 20):
        if found := await check():
            return found
        await asyncio.sleep(0.05)
    raise AssertionError("it did not happen in time")


class Work:
    """What the test job does, and how often it ran."""

    def __init__(self):
        self.runs = 0
        self.error = None
        self.seconds = 0
        self.outcome = None

    async def __call__(self):
        self.runs += 1
        await asyncio.sleep(self.seconds)
        if self.error:
            raise self.error
        return self.outcome


@pytest.fixture
def work():
    return Work()


@pytest.fixture
def use_jobs(monkeypatch, work):
    """Replaces the job list with one job, changed as asked."""
    def use(**changes):
        spec = JobSpec(id="nightly", name="Nightly", description="A test job",
                       trigger=lambda tz: CronTrigger(hour=3, timezone=tz),
                       run=work, timeout_seconds=5)
        spec = dataclasses.replace(spec, **changes)
        monkeypatch.setattr(service, "JOBS", (spec,))
        return spec
    return use


@pytest.fixture
async def start():
    """Starts schedulers as the API does, and stops them after the test."""
    started = []

    async def begin():
        started.append(await service.start_scheduler())
        return started[-1]
    yield begin
    for scheduler in started:
        await service.stop_scheduler(scheduler)


async def set_next_run(db, when: datetime, job_id="nightly"):
    """As if the job had been due then: both the column and the stored job say so."""
    scheduler = await service.start_scheduler()
    scheduler.pause()
    scheduler.modify_job(job_id, next_run_time=when)
    await service.stop_scheduler(scheduler)


async def registry(db, job_id="nightly"):
    return await db.fetchrow("select * from jobs_registry where apscheduler_id = $1", job_id)


def now():
    return datetime.now(timezone.utc)


# ── The list ──────────────────────────────────────────────────────

def test_job_list():
    ids = [spec.id for spec in JOBS]
    assert HEARTBEAT in ids and len(set(ids)) == len(ids)
    for spec in JOBS:
        assert len(spec.id) <= 50 and len(spec.name) <= 100  # they go into events and a column


def test_table_is_the_one_apscheduler_expects(database):
    from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
    engine = create_engine(DATABASE_URL)
    try:
        expected = SQLAlchemyJobStore(engine=engine).jobs_t
        inspector = inspect(engine)
        assert {c["name"]: (str(c["type"]), c["nullable"])
                for c in inspector.get_columns("apscheduler_jobs")} == {
            c.name: (str(c.type.compile(engine.dialect)).replace("FLOAT(25)", "DOUBLE PRECISION"), c.nullable)
            for c in expected.columns}
        assert [i["name"] for i in inspector.get_indexes("apscheduler_jobs")] == [
            i.name for i in expected.indexes]
    finally:
        engine.dispose()


# ── Persistence ───────────────────────────────────────────────────

async def test_first_start_stores_and_registers(start, db, use_jobs):
    use_jobs()
    scheduler = await start()
    assert scheduler.get_job("nightly").next_run_time > now()
    row = await registry(db)
    assert (row["name"], row["description"], row["last_run"], row["last_result"]) == (
        "Nightly", "A test job", None, None)
    assert "hour='3'" in row["schedule"] and "America/Chicago" in row["schedule"]


async def test_run_missed_while_down_happens_once(start, db, use_jobs, work):
    use_jobs()
    await set_next_run(db, now() - timedelta(days=3))
    scheduler = await start()
    await until(lambda: registry_result(db, "ok"))
    await asyncio.sleep(0.2)
    assert work.runs == 1  # not once for every night
    assert scheduler.get_job("nightly").next_run_time > now()
    event = await db.fetchrow("select * from events where kind = 'job.completed'")
    assert (event["source"], event["target"], event["module"], event["status"]) == (
        "scheduler", "nightly", "core", "ok")


async def registry_result(db, result):
    row = await registry(db)
    return row["last_result"] == result


async def test_run_too_late_for_its_grace_is_missed(start, db, use_jobs, work):
    use_jobs(grace_seconds=60)
    await set_next_run(db, now() - timedelta(hours=5))
    await start()
    await until(lambda: registry_result(db, "missed"))
    await until(lambda: db.fetchval("select 1 from events where kind = 'job.missed'"))
    await service.record("nightly", "running")
    assert (await registry(db))["last_error"] == "missed"  # until this run has ended
    assert work.runs == 0
    assert (await registry(db))["last_run"] is None


async def test_restart_keeps_the_next_run_and_the_last_result(start, db, use_jobs):
    use_jobs()
    later = now() + timedelta(minutes=90)
    await set_next_run(db, later)
    await db.execute("update jobs_registry set last_result = 'ok', last_run = now()")
    use_jobs(name="New name", grace_seconds=7)
    scheduler = await start()
    job = scheduler.get_job("nightly")
    assert abs(job.next_run_time - later) < timedelta(seconds=1)
    assert (job.name, job.misfire_grace_time) == ("New name", 7)
    row = await registry(db)
    assert (row["name"], row["last_result"]) == ("New name", "ok") and row["last_run"]


@pytest.mark.parametrize("trigger", [
    lambda tz: CronTrigger(hour=4, timezone=tz),
    lambda tz: CronTrigger(hour=3, timezone="Asia/Tokyo"),
    lambda tz: CronTrigger(hour=3, timezone=tz, jitter=600),
    lambda tz: CronTrigger(hour=3, timezone=tz, end_date="2100-01-01"),
    lambda tz: IntervalTrigger(hours=5, timezone=tz)])
async def test_changed_schedule_replaces_the_next_run(start, db, use_jobs, work, trigger):
    use_jobs()
    await set_next_run(db, now() - timedelta(hours=1))
    use_jobs(trigger=trigger)
    scheduler = await start()
    assert scheduler.get_job("nightly").next_run_time > now()
    await asyncio.sleep(0.2)
    assert work.runs == 0


async def test_unchanged_interval_keeps_its_next_run(start, db, use_jobs):
    use_jobs(trigger=lambda tz: IntervalTrigger(hours=5, timezone=tz))
    soon = now() + timedelta(minutes=2)
    await set_next_run(db, soon)
    scheduler = await start()
    assert abs(scheduler.get_job("nightly").next_run_time - soon) < timedelta(seconds=1)


async def test_only_one_scheduler_at_a_time(start, db, use_jobs):
    use_jobs()
    await start()
    use_jobs(id="other")
    with pytest.raises(RuntimeError, match="another process"):
        await service.start_scheduler()
    assert [r[0] for r in await db.fetch("select id from apscheduler_jobs")] == ["nightly"]
    assert [r[0] for r in await db.fetch("select apscheduler_id from jobs_registry")] == ["nightly"]


async def test_dropped_job_is_removed(start, db, use_jobs):
    use_jobs(id="old")
    await service.stop_scheduler(await service.start_scheduler())
    use_jobs()
    scheduler = await start()
    assert [job.id for job in scheduler.get_jobs()] == ["nightly"]
    assert [r[0] for r in await db.fetch("select apscheduler_id from jobs_registry")] == ["nightly"]


# ── Running a job ─────────────────────────────────────────────────

async def test_failure_is_recorded_without_its_message(start, db, use_jobs, work):
    use_jobs(quiet=True)
    await start()
    work.error = ValueError("private text")
    await service.run_job("nightly")
    row = await registry(db)
    assert (row["last_result"], row["last_error"]) == ("failed", "ValueError") and row["last_run"]
    event = await db.fetchrow("select * from events where kind = 'job.failed'")
    assert event["status"] == "error" and "private text" not in str(dict(event))

    work.error = None
    await service.run_job("nightly")
    row = await registry(db)
    assert (row["last_result"], row["last_error"]) == ("ok", None)
    assert await db.fetchval("select count(*) from events") == 1  # quiet


async def test_a_job_that_still_fails_sends_no_second_event(start, db, use_jobs, work):
    use_jobs(quiet=True)
    await start()
    for work.error in (ValueError("private text"), jobs.StillFailing("private text")):
        await service.run_job("nightly")
    row = await registry(db)
    assert (row["last_result"], row["last_error"]) == ("failed", "StillFailing")  # the supervisor's
    assert await db.fetchval("select count(*) from events where kind = 'job.failed'") == 1


async def test_running_keeps_the_error_of_the_run_before(start, db, use_jobs, work):
    use_jobs(quiet=True)
    await start()
    work.error = ValueError("private text")
    await service.run_job("nightly")
    await service.record("nightly", "running")
    row = await registry(db)
    assert (row["last_result"], row["last_error"]) == ("running", "ValueError")


async def test_skipped_run_keeps_the_last_run(start, db, use_jobs, work):
    use_jobs()
    await start()
    await service.run_job("nightly")
    ran = (await registry(db))["last_run"]
    work.outcome = SKIPPED
    await service.run_job("nightly")
    row = await registry(db)
    assert (row["last_result"], row["last_error"], row["last_run"]) == ("skipped", None, ran)
    # Only the run that did its work sent job.completed
    assert await db.fetchval("select count(*) from events where kind = 'job.completed'") == 1


async def test_job_that_hangs_is_stopped(start, db, use_jobs, work):
    use_jobs(timeout_seconds=0.1)
    await start()
    work.seconds = 60
    await service.run_job("nightly")
    assert (await registry(db))["last_error"] == "TimeoutError"


async def test_unknown_job_does_nothing(db):
    await service.run_job("gone")
    assert await db.fetchval("select count(*) from events") == 0


async def test_run_that_cannot_be_recorded_does_not_raise(start, db, use_jobs, work):
    use_jobs()
    await start()
    await db.execute("alter table jobs_registry rename to hidden")
    try:
        await service.run_job("nightly")
    finally:
        await db.execute("alter table hidden rename to jobs_registry")
    assert work.runs == 1


# ── Trouble with the database ─────────────────────────────────────

async def test_failing_save_does_not_stop_the_scheduler(start, db, use_jobs, work, monkeypatch):
    use_jobs(trigger=lambda tz: IntervalTrigger(seconds=1, timezone=tz))
    scheduler = await start()
    scheduler.jobstore_retry_interval = 0.1
    store = scheduler._jobstores["default"]
    real, failures = store.update_job, []

    def broken(job):
        if not failures:
            failures.append(job.id)
            raise OSError("the database went away")
        real(job)
    monkeypatch.setattr(store, "update_job", broken)

    async def ran_again():
        return failures and work.runs >= 3
    await until(ran_again)


async def test_run_is_not_repeated_while_the_database_refuses_writes(
        start, db, use_jobs, work, monkeypatch):
    use_jobs()
    await set_next_run(db, now() - timedelta(minutes=1))
    tries = []

    def broken(self, job):
        tries.append(job.id)
        raise OSError("disk full")
    real = service.SQLAlchemyJobStore.update_job

    def only_when_running(self, job):  # the start itself also updates the job
        (broken if self._scheduler.state == 1 else real)(self, job)
    monkeypatch.setattr(service.SQLAlchemyJobStore, "update_job", only_when_running)
    scheduler = await start()
    scheduler.jobstore_retry_interval = 0.1
    scheduler.wakeup()

    async def tried_often():
        return len(tries) >= 5
    await until(tried_often)
    assert work.runs == 1


async def test_api_starts_without_the_database(app, db, monkeypatch):
    real, tries = service.start_scheduler, []

    async def start_scheduler():
        tries.append(1)
        if len(tries) < 3:
            raise OSError("connection refused")
        return await real()
    monkeypatch.setattr(service, "start_scheduler", start_scheduler)
    monkeypatch.setattr(service, "RETRY_SECONDS", 0.05)
    async with app.router.lifespan_context(app):
        await until(lambda: registry(db, HEARTBEAT))
    assert len(tries) == 3


async def test_database_down_at_start(monkeypatch):
    # Nothing listens on port 1
    monkeypatch.setattr(service, "migration_database_url", lambda: "postgresql://me@127.0.0.1:1/x")
    with pytest.raises(Exception, match="refused"):
        await service.start_scheduler()


async def test_job_cut_off_by_a_restart_is_marked(db, start, use_jobs, work):
    use_jobs()
    work.seconds = 60
    await set_next_run(db, now() - timedelta(minutes=1))
    started = time.monotonic()
    async with service.scheduler_running():
        async def running():
            return work.runs
        await until(running)
    assert time.monotonic() - started < 30
    await asyncio.sleep(0.1)
    assert (await registry(db))["last_result"] == "running"
    await start()
    row = await registry(db)
    assert (row["last_result"], row["last_error"], row["last_run"]) == ("interrupted", "interrupted", None)
    assert await db.fetchval("select status from events where kind = 'job.interrupted'") == "error"
    assert work.runs == 1


async def test_heartbeat_through_the_api(app, db):
    """The real list, started with the API, due now."""
    await set_next_run(db, now() - timedelta(minutes=1), HEARTBEAT)
    async with app.router.lifespan_context(app):
        async def beat():
            return (await registry(db, HEARTBEAT))["last_run"]
        await until(beat)
    assert jobs.JOBS is service.JOBS
