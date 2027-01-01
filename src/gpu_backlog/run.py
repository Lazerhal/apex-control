"""The nightly GPU backlog: work for the GPU in the hours nobody wants it, the least urgent there is.

The gpu-backlog job calls run_job every 10 minutes. In the hours of GPU_BACKLOG_HOURS, and only while
nothing else wants the GPU, a round takes the next pieces of work, in this order:

1. The vectors of semantic search are checked and brought up to date (embeddings.py), once a night.
2. The sample jobs run on each model on this PC that needs another round of them (bench.py).
3. With GPU_BACKLOG_CLAUDE on, Claude is asked the samples it has no answer to yet, within its
   limits (claude.py).

It gives way to everything. A round doesn't start, and one that is going stops within seconds, in
the middle of an answer, when: APEX is paused (/pause), a hold is on the GPU (/gpu, gaming, the PC in
use, a power loss), the overnight batch runs, or any other job runs on or waits for the GPU. Between
two pieces of work it also looks at the card itself, for a game or program that set no hold. What
was cut off is done again in a later round; nothing waits in between, and nothing is lost but that
one piece.
"""
import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import text

from src import gpu_broker, night_batch
from src.config import get_settings
from src.gpu_backlog import bench, claude, embeddings
from src.llm import GpuBusyError, GpuHeldError, ProviderError
from src.machine.collect import read_gpus
from src.scheduler.jobs import SKIPPED
from src.semantic.embedder import Embedder
from src.semantic.index import NotSetUpError, SemanticError

logger = logging.getLogger(__name__)

WATCH_SECONDS = 5          # between two looks at whether something else wants the GPU
START_WITHIN = 8 * 60      # seconds: no new piece of work after this, the next round goes on
LOOKS, LOOK_SECONDS = 3, 2  # at how busy the card is: busy only when every look says so
BUSY_PCT = 20
FAILURES = 2               # of a model in one night, before it is left alone until the next
INDEX_SECONDS = 30 * 60    # for the index in one round: inside the job's own limit
INDEX_MODEL = "the search index's model"  # in Night.failures
INDEXING = "semantic.index"  # the index's own name in the GPU's queue (semantic/embedder.py)


HOURS_OVER = "its hours are over"


class Yielded(Exception):
    """Something else wants the GPU, or work is to stop. The message says what."""


@dataclass
class Night:
    """What is done with for tonight. Kept in this process only: after a restart it is tried again."""
    night: str
    indexed: bool = False
    failures: dict[str, int] = field(default_factory=dict)  # by model, "claude" too
    claude_done: str | None = None  # why it is asked nothing more tonight
    broken: bool = False  # a round failed in a way nobody foresaw: one failed job a night is enough


@dataclass
class Round:
    done: list[str] = field(default_factory=list)
    stopped: str | None = None  # why it didn't start, or stopped
    notes: list[str] = field(default_factory=list)


_tonight: Night | None = None
last: tuple[datetime, Round] | None = None  # the last round that looked for work, in this process


def in_hours(now: datetime, hours: tuple[int, int]) -> bool:
    start, end = hours
    return start <= now.hour < end if start < end else now.hour >= start or now.hour < end


def hours_over(settings, any_hour: bool) -> bool:
    now = datetime.now(ZoneInfo(settings.apex_timezone))
    return not any_hour and not in_hours(now, settings.gpu_backlog_window)


async def wanted(ours: frozenset[str] = frozenset()) -> str | None:
    """Why the backlog can't use the GPU now, or None. ours: the names in the GPU's queue of what it
    is doing itself. With no way to know, it stops: nobody waits for this work, and the next round
    looks again."""
    try:
        return await _wanted(ours)
    except Exception as e:
        logger.warning("Whether the GPU is wanted could not be told (%s)", type(e).__name__)
        return f"APEX couldn't tell whether the GPU is wanted ({type(e).__name__})"


async def _wanted(ours: frozenset[str]) -> str | None:
    if await night_batch.apex_paused():
        return "APEX is paused (/pause)"
    if night_batch.running():
        return "the overnight batch is running"
    broker = gpu_broker.get_broker()
    if held := await broker.batch_held():
        return held
    status = broker.status()
    other = next((job for job in (*status["running"], *status["waiting"])
                  if job["name"] not in ours), None)
    return f"another job wants the GPU ({other['name']})" if other else None


async def card_busy() -> str | None:
    """Why the card isn't idle, for a program that set no hold, or None. Only asked while the
    backlog itself runs nothing on it."""
    used = 0.0
    for look in range(LOOKS):
        if look:
            await asyncio.sleep(LOOK_SECONDS)
        try:
            gpus = await read_gpus()
        except Exception as e:  # nvidia-smi is there and fails: better not than on top of a game
            return f"the GPU can't be read ({type(e).__name__})"
        if not gpus or any(gpu.util_pct is None for gpu in gpus):
            return "nvidia-smi doesn't say how busy the GPU is"
        used = max(gpu.util_pct for gpu in gpus)
        if used < BUSY_PCT:
            return None
    return f"something else is using the GPU ({used:.0f}%)"


async def _until_wanted(settings, ours: frozenset[str], any_hour: bool) -> str:
    while True:
        await asyncio.sleep(WATCH_SECONDS)
        if hours_over(settings, any_hour):
            return HOURS_OVER
        if reason := await wanted(ours):
            return reason


async def give_way(work, settings, ours: frozenset[str], any_hour: bool = False):
    """The result of work (a coroutine), which is stopped where it is once something else wants the
    GPU, or its hours are over: then Yielded is raised."""
    task = asyncio.ensure_future(work)
    watch = asyncio.ensure_future(_until_wanted(settings, ours, any_hour))
    try:
        await asyncio.wait({task, watch}, return_when=asyncio.FIRST_COMPLETED)
        if task.done():
            return task.result()
        raise Yielded(watch.result())
    finally:  # also when this is stopped itself (the job's time limit): nothing goes on behind it
        for running in (task, watch):
            running.cancel()
        await asyncio.gather(task, watch, return_exceptions=True)


# ── The pieces of work ────────────────────────────────────────────

async def _index(round_: Round, night: Night, settings, any_hour: bool) -> None:
    if night.indexed or not settings.semantic_search:
        return
    try:
        async with asyncio.timeout(INDEX_SECONDS):
            outcome = await give_way(embeddings.refresh(Embedder.for_index(settings)), settings,
                                     frozenset({INDEXING}), any_hour)
    except TimeoutError:  # all vectors made again, say: what is done is kept
        round_.notes.append("search index: not done yet, the next round goes on")
        return
    except NotSetUpError as e:
        night.indexed = True
        round_.notes.append(f"search index: {e}")
        return
    except SemanticError as e:  # the hourly job is at it: the next round looks again
        round_.notes.append(f"search index: {e}")
        return
    except GpuHeldError as e:
        raise Yielded(str(e)) from None
    except ProviderError as e:
        await _no_answer(round_, night, settings, INDEX_MODEL, str(e))
        night.indexed = night.failures[INDEX_MODEL] >= FAILURES
        return
    if outcome.indexed or outcome.removed:
        round_.done.append(f"search index: {outcome.indexed} brought up to date"
                           + (f", {outcome.removed} removed" if outcome.removed else ""))
    if outcome.stopped:  # by a hold or another job, or because the model is down
        await _no_answer(round_, night, settings, INDEX_MODEL, outcome.stopped)
        night.indexed = night.failures[INDEX_MODEL] >= FAILURES
        return
    # What the model gave nothing for is the hourly job's to report
    night.indexed = True


async def _samples(round_: Round, night: Night, settings, now: datetime, may_start, sessions,
                   any_hour: bool) -> None:
    async with sessions() as db:
        marks = await bench.local_marks(db)
    # All of one model before the next: the card holds one, and changing it takes a while
    for name, spec in bench.LocalModel.models.items():
        for job in bench.TYPES:
            if night.failures.get(spec.model, 0) >= FAILURES or not may_start():
                break
            if not bench.due(marks.get((job.key, spec.model)), job, now):
                continue
            if busy := await card_busy():
                raise Yielded(busy)
            try:
                await give_way(bench.test(job, bench.local_model(name, settings)), settings,
                               frozenset({bench.TASK}), any_hour)
            except GpuHeldError as e:
                raise Yielded(str(e)) from None
            except (GpuBusyError, bench.ModelAway) as e:
                await _no_answer(round_, night, settings, spec.model, str(e))
                break  # the next model may do better, and the next round tries this one again
            round_.done.append(f"{job.key} on {spec.model}")


async def _claude(round_: Round, night: Night, settings, now: datetime, may_start, sessions) -> None:
    """Only looks between two calls whether to stop: a call uses no GPU, and one that is cut off is
    paid for without an answer."""
    if not settings.gpu_backlog_claude or night.claude_done:
        return
    try:
        async with sessions() as db:
            asked = await claude.questions(db)
            todo = bench.for_claude(await bench.local_marks(db), asked, night.night)
        for job, sample in todo:
            if not may_start():
                return
            if reason := await wanted():
                raise Yielded(reason)
            now = datetime.now(now.tzinfo)  # a run by hand can take hours: the limit is this night's
            if claude.night_of(now) != night.night:
                return
            try:
                answer = await claude.ask(job, sample, settings, now)
            except claude.AlreadyAsked:
                continue
            except claude.Unanswered as e:
                _failed(round_, night, "claude", str(e))
                if night.failures["claude"] >= FAILURES:
                    night.claude_done = f"Claude gave no answer: {e}"
                    return
                continue
            round_.done.append(f"{job.key}/{sample.key} on Claude, ${answer.counted:.4f}")
    except claude.LimitReached as e:
        night.claude_done = str(e)
        round_.notes.append(f"Claude: {e}")


async def _no_answer(round_: Round, night: Night, settings, who: str, why: str) -> None:
    """A model gave nothing. When something else wants the GPU, that is why: then Yielded is raised.
    Else it is the model's own trouble (it is down, or the card has no room for it), and what doesn't
    need it goes on."""
    if await wanted():
        raise Yielded(why)
    _failed(round_, night, who, why)


def _failed(round_: Round, night: Night, who: str, why: str) -> None:
    night.failures[who] = night.failures.get(who, 0) + 1
    round_.notes.append(f"{who}: {why}")


# ── A round ───────────────────────────────────────────────────────

async def run_round(settings=None, any_hour: bool = False) -> Round:
    """One round. any_hour: a run by hand, which goes on until all is done or something wants the
    GPU."""
    global _tonight, last
    from src.db.session import AsyncSessionLocal as sessions
    settings = settings or get_settings()
    now = datetime.now(ZoneInfo(settings.apex_timezone))
    if hours_over(settings, any_hour):
        return Round(stopped="it isn't one of its hours")
    if not settings.gpu_broker:
        last = (now, Round(stopped="the GPU broker is off (GPU_BROKER), so it can't tell when the GPU "
                                   "is free"))
        return last[1]
    round_ = Round()
    async with sessions() as holder:
        # One round at a time, a run by hand included: held by this connection's transaction, which
        # nothing else uses, until the round ends however it ends
        if not await holder.scalar(text("SELECT pg_try_advisory_xact_lock(hashtext('apex.gpu_backlog'))")):
            return Round(stopped="another round is going")
        if _tonight is None or _tonight.night != claude.night_of(now):
            _tonight = Night(claude.night_of(now))
        if _tonight.broken and not any_hour:
            return Round(stopped="a round failed earlier tonight")
        started = time.monotonic()

        def may_start() -> bool:
            return any_hour or (time.monotonic() - started < START_WITHIN
                                and not hours_over(settings, any_hour))
        try:
            if reason := await wanted() or await card_busy():
                raise Yielded(reason)
            await _index(round_, _tonight, settings, any_hour)
            while True:
                before = len(round_.done)
                await _samples(round_, _tonight, settings, now, may_start, sessions, any_hour)
                if not any_hour or len(round_.done) == before:
                    break  # at night the next round goes on
            await _claude(round_, _tonight, settings, now, may_start, sessions)
        except Yielded as e:
            round_.stopped = str(e)
        except Exception as e:
            _tonight.broken = True
            round_.stopped = f"it failed ({type(e).__name__}), and is left alone until the next night"
            last = (now, round_)
            raise
    last = (now, round_)
    if round_.done or round_.notes:
        logger.info("GPU backlog: %s", round_)
    return round_


async def run_job() -> str | None:
    """The gpu-backlog job. A round that gave way, or found nothing to do, is no failure."""
    settings = get_settings()
    if not settings.gpu_backlog:
        return SKIPPED
    return None if (await run_round(settings)).done else SKIPPED
