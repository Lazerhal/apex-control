"""Runs the jobs in jobs.py inside the API process, with APScheduler.

When each job runs next is kept in Postgres (apscheduler_jobs), so a restart keeps the schedule: a
run that came due while APEX was down happens once at the next start, unless it is later than the
job allows. A job that was running when APEX stopped is not started again: it is marked as
interrupted, and the supervisor reports it. How each job's last run went is in jobs_registry.

Only one process at a time runs the scheduler (a lock in Postgres sees to that): two would run
every job twice, and remove jobs the other one knows.
"""
import asyncio
import contextlib
import logging
import time
from zoneinfo import ZoneInfo

import psycopg2
from apscheduler.events import EVENT_JOB_MISSED
from apscheduler.executors.asyncio import AsyncIOExecutor
from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import delete, func, update
from sqlalchemy.dialects.postgresql import insert

from src.config import get_settings, migration_database_url
from src.db.models import JobsRegistry
from src.db.session import AsyncSessionLocal
from src.events import emit
from src.scheduler.jobs import JOBS, SKIPPED, JobSpec, StillFailing

logger = logging.getLogger(__name__)

RETRY_SECONDS = 30
RECORD_TIMEOUT_SECONDS = 10
LOCK_ID = 4_150_581  # any number, as long as nothing else in this database locks it
# The job store blocks the API while it waits for the database, so it must not wait long
CONNECT_ARGS = {"connect_timeout": 5, "options": "-c statement_timeout=5000"}

_background: set[asyncio.Task] = set()  # asyncio itself keeps no hold on running tasks


class Executor(AsyncIOExecutor):
    """Starts each run once. A run stays due until its next time is saved, so while the database
    refuses writes APScheduler would start the same run again and again."""

    def __init__(self):
        super().__init__()
        self._submitted = {}

    def submit_job(self, job, run_times):
        if self._submitted.get(job.id) == run_times[-1]:
            return
        super().submit_job(job, run_times)
        self._submitted[job.id] = run_times[-1]


class Scheduler(AsyncIOScheduler):
    lock = None  # the connection that holds the lock

    def _process_jobs(self):
        """APScheduler tries again when the database fails as it looks for due jobs, but not when
        it fails just after that: then it would never wake up again."""
        try:
            return super()._process_jobs()
        except Exception as e:
            logger.error("The scheduler could not save its jobs, trying again: %s", type(e).__name__)
            return self.jobstore_retry_interval


# ── Running a job ─────────────────────────────────────────────────

async def run_job(job_id: str) -> None:
    """What every stored job calls. The database refers to it by name: don't move or rename it."""
    spec = next((spec for spec in JOBS if spec.id == job_id), None)
    if spec is None:
        logger.warning("There is no job %s any more", job_id)
        return
    await record(job_id, "running")
    started = time.monotonic()
    error = outcome = None
    told = False
    try:
        outcome = await asyncio.wait_for(spec.run(), spec.timeout_seconds)
    except StillFailing as e:
        logger.warning("The job %s still fails: %s", job_id, e)
        error, told = type(e).__name__, True
    except Exception as e:
        # The message may hold private text: it goes to the log only
        logger.exception("The job %s failed", job_id)
        error = type(e).__name__
    latency_ms = max(0, int((time.monotonic() - started) * 1000))
    await record(job_id, "failed" if error else SKIPPED if outcome == SKIPPED else "ok", error)
    if error:
        if not told:
            await emit_event("failed", spec, error=error, latency_ms=latency_ms)
    elif not spec.quiet and outcome != SKIPPED:
        await emit_event("completed", spec, latency_ms=latency_ms)


async def emit_event(what: str, spec: JobSpec, error: str | None = None,
                     latency_ms: int | None = None) -> None:
    await emit(f"job.{what}", "scheduler", module=spec.module, target=spec.id[:50],
               status="ok" if what == "completed" else "error",
               payload={"job": spec.name, **({"error": error} if error else {})},
               latency_ms=latency_ms)


async def record(job_id: str, result: str, error: str | None = None) -> None:
    """Never raises: a job counts even when it can't be written down. last_run is when the last
    run that did its work ended (not a skipped one). While a job runs, last_error still holds
    the kind of error the run before ended with, or "missed" or "interrupted", if any."""
    values = {"last_result": result}
    if result != "running":
        values["last_error"] = error
    if result in ("ok", "failed"):
        values["last_run"] = func.now()

    async def save():
        async with AsyncSessionLocal() as session:
            await session.execute(update(JobsRegistry).where(JobsRegistry.apscheduler_id == job_id)
                                  .values(**values))
            await session.commit()
    try:
        await asyncio.wait_for(save(), RECORD_TIMEOUT_SECONDS)
    except Exception as e:
        logger.error("The run of job %s could not be recorded: %s", job_id, type(e).__name__)


def _on_missed(event) -> None:
    async def tell():
        await record(event.job_id, "missed", error="missed")  # kept while the next run is under way
        for spec in JOBS:
            if spec.id == event.job_id:
                await emit_event("missed", spec)
    task = asyncio.get_running_loop().create_task(tell())
    _background.add(task)
    task.add_done_callback(_background.discard)


# ── Starting and stopping ─────────────────────────────────────────

def schedule_jobs(scheduler: Scheduler, specs: tuple[JobSpec, ...]) -> None:
    """Makes the stored jobs match specs. A job whose schedule is unchanged keeps its next run:
    adding it again would drop a run that came due while APEX was down."""
    stored = {job.id: job for job in scheduler.get_jobs()}
    for job_id in stored.keys() - {spec.id for spec in specs}:
        scheduler.remove_job(job_id)
    for spec in specs:
        trigger = spec.trigger(scheduler.timezone)
        options = {"args": [spec.id], "name": spec.name, "misfire_grace_time": spec.grace_seconds,
                   "coalesce": True, "max_instances": 1}
        job = stored.get(spec.id)
        if job and _schedule(job.trigger) == _schedule(trigger):
            scheduler.modify_job(spec.id, func=run_job, **options)
        else:
            scheduler.add_job(run_job, trigger, id=spec.id, replace_existing=True, **options)


def _schedule(trigger) -> tuple:
    """What makes two triggers the same. An interval's start is left out: unless the job sets it,
    it is the moment the trigger was made. (So a change to only that start is not noticed.)"""
    state = trigger.__getstate__()
    if "interval" in state:
        del state["start_date"]
    return str(trigger), sorted((name, str(value)) for name, value in state.items())


async def register_jobs(specs: tuple[JobSpec, ...], timezone: ZoneInfo) -> None:
    """Makes jobs_registry match specs; how the last runs went is kept."""
    async with AsyncSessionLocal() as session:
        # This process has started nothing yet, so what still runs was cut off
        interrupted = set(await session.scalars(
            update(JobsRegistry).where(JobsRegistry.last_result == "running")
            .values(last_result="interrupted", last_error="interrupted").returning(JobsRegistry.apscheduler_id)))
        await session.execute(delete(JobsRegistry).where(
            JobsRegistry.apscheduler_id.not_in([spec.id for spec in specs])))
        for spec in specs:
            trigger = spec.trigger(timezone)
            values = {"name": spec.name, "description": spec.description,
                      "schedule": f"{trigger} {trigger.timezone}"[:100]}
            await session.execute(
                insert(JobsRegistry).values(apscheduler_id=spec.id, **values)
                .on_conflict_do_update(index_elements=["apscheduler_id"], set_=values))
        await session.commit()
    for spec in specs:
        if spec.id in interrupted:
            await emit_event("interrupted", spec)


def take_lock(url: str):
    """The connection that holds the lock: it is free again once that closes, however that comes."""
    connection = psycopg2.connect(url, **CONNECT_ARGS)
    try:
        connection.autocommit = True
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_lock(%s)", (LOCK_ID,))
            if not cursor.fetchone()[0]:
                raise RuntimeError("another process runs the scheduler")
    except BaseException:
        connection.close()
        raise
    return connection


async def start_scheduler() -> Scheduler:
    timezone = ZoneInfo(get_settings().apex_timezone)
    url = migration_database_url()
    store = SQLAlchemyJobStore(
        url=url, engine_options={"pool_pre_ping": True, "connect_args": CONNECT_ARGS})
    scheduler = Scheduler(jobstores={"default": store}, executors={"default": Executor()},
                          timezone=timezone)
    scheduler.add_listener(_on_missed, EVENT_JOB_MISSED)
    try:
        scheduler.lock = take_lock(url)
        await register_jobs(JOBS, timezone)
        scheduler.start(paused=True)  # nothing runs until the stored jobs match the list
        schedule_jobs(scheduler, JOBS)
        scheduler.resume()
    except BaseException:
        await stop_scheduler(scheduler)
        store.engine.dispose()
        raise
    return scheduler


async def stop_scheduler(scheduler: Scheduler) -> None:
    """Cancels what is running; the next start marks it as interrupted."""
    if scheduler.running:
        scheduler.shutdown(wait=False)
        await asyncio.sleep(0)  # the shutdown happens in the event loop's next round
    # The overnight batch that Covert mode started runs outside APScheduler: stopped here too,
    # while this process still holds the lock
    from src.night_batch import stop_background
    try:
        await stop_background()
    except Exception as e:  # stopping must go on: the lock is given up either way
        logger.error("The overnight batch could not be stopped: %s", type(e).__name__)
    # Grok's reviews run in the background too
    from src.grok_auto_review import stop_reviews
    try:
        await stop_reviews()
    except Exception as e:
        logger.error("Grok's reviews could not be stopped: %s", type(e).__name__)
    # A scan that Hunter asked Scout for, too
    from src.scout.scans import stop_background as stop_scans
    try:
        await stop_scans()
    except Exception as e:
        logger.error("Scout's scan could not be stopped: %s", type(e).__name__)
    if scheduler.lock:
        scheduler.lock.close()


@contextlib.asynccontextmanager
async def scheduler_running():
    """Runs the scheduler for as long as the API runs. The API starts without it when the
    database is down, and the scheduler follows once it answers."""
    scheduler = None

    async def keep_trying():
        nonlocal scheduler
        while scheduler is None:
            try:
                scheduler = await start_scheduler()
            except Exception as e:
                logger.error("The scheduler could not start, trying again: %s",
                             e if isinstance(e, RuntimeError) else type(e).__name__)
                await asyncio.sleep(RETRY_SECONDS)

    starting = asyncio.create_task(keep_trying())
    try:
        yield
    finally:
        starting.cancel()
        await asyncio.gather(starting, return_exceptions=True)
        if scheduler:
            await stop_scheduler(scheduler)
