"""Claude's answers to the sample jobs, under two hard limits: so much a night, and so much in all.

This is the one place in APEX that calls a paid Claude model itself. It is off until
GPU_BACKLOG_CLAUDE is true, and what keeps the cost down is here, not in whoever calls it:

- Before a call, the most it could cost is written down (reserved) and saved. If that would go past
  either limit, or can't be saved, there is no call.
- After it, the real cost takes the reservation's place. A call that was cut off, or whose cost is
  unknown, goes on counting as the most it could have cost.
- Each question is asked once, and its answer kept: the next nights use that one. Two runs at the
  same time can't both ask it.

Each call is also a row in model_runs with its cost, as every call through LiteLLM, so Ledger, the
Costs page and the credit watchdog count it. The limits count each call once, from either record: a
call that only model_runs knows of (its event is gone) is spent money too.
The key it uses (LITELLM_CLAUDE_KEY) opens nothing but this model and has a budget of its own in
LiteLLM (infra/litellm/app/keys.py), which holds if everything here fails.
"""
import re
import uuid
from datetime import datetime, time, timedelta
from decimal import Decimal

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import Event, ModelRun
from src.gpu_backlog.samples import TYPES, JobType, Sample
from src.ledger import prices
from src.llm import Model, ProviderError, RoutedModel

KIND, SOURCE = "backlog.claude", "gpu_backlog"
TASK = "backlog.claude"  # in model_runs
# With room to think first: this model always does, and what it thinks is paid for as output
MAX_ANSWER_TOKENS = 4096
# What a request holds beside our own words (roles and the like), more than it takes
OVERHEAD_TOKENS = 500
MAX_KEPT = 4_000  # characters of an answer
# Tries for a question that got no answer, on different nights
MAX_TRIES = 2
# LiteLLM or Anthropic turned the call down, or it never got there: nothing was charged. Not 408 or 499:
# LiteLLM gave up waiting, and Anthropic may have gone on
NOT_CHARGED = re.compile(r"returned 4(?!08|99)\d\d$|\(429\)$|\(ConnectError\)$|\(ConnectTimeout\)$")


class LimitReached(Exception):
    """The next call could go past a limit. The message is safe to show."""


class AlreadyAsked(Exception):
    """This question needs no call: another run asked it meanwhile. The message is safe to show."""


class Unanswered(Exception):
    """Claude gave no reply, or none that is whole. The message is safe to show."""


class ClaudeModel(RoutedModel):
    """Claude through LiteLLM. Not one of llm.MODELS, so nothing else in APEX can ask it."""
    run: ModelRun | None = None  # the last call's
    run_id: uuid.UUID | None = None  # for the next call: its question names it, so both count once
    unusable: str | None = None  # why its reply can't be marked, though it came and was paid for
    models = {"claude": Model("anthropic", "claude-sonnet-5-6", "2", on_this_pc=False, deadline=125)}

    async def _post(self, path: str, payload: dict, run: ModelRun) -> dict:
        self.run, self.unusable = run, None
        run.id = self.run_id
        # This model turns down a request with a temperature
        body = await super()._post(path, {k: v for k, v in payload.items() if k != "temperature"}, run)
        if (listed := list_price(run)) is not None:
            run.cost_usd = max(run.cost_usd or Decimal(0), listed)
        # Marked as wrong, either would make Claude's mark too low to compare with. An empty answer in
        # a whole reply is another thing: it refused
        choices = body.get("choices")
        first = choices[0] if isinstance(choices, list) and choices else None
        if not isinstance(first, dict) or not isinstance(first.get("message"), dict):
            self.unusable = "its reply held no answer"
        elif first.get("finish_reason") == "length":
            self.unusable = "its answer was cut off by the token limit"
        return body


MODEL = ClaudeModel.models["claude"].model


def list_price(run: ModelRun) -> Decimal | None:
    """What the run's tokens cost at Anthropic's list price, or None without their number."""
    if run.input_tokens is None or run.output_tokens is None:
        return None
    return usd(prices.cost(prices.PRICES[MODEL], [
        prices.Tokens(input=run.input_tokens, output=run.output_tokens)]))


def usd(amount: float) -> Decimal:
    """In model_runs' own six places, never rounded down to nothing."""
    return Decimal(str(amount)).quantize(Decimal("0.000001"), rounding="ROUND_UP")


def most(job: JobType, sample: Sample) -> Decimal:
    """The most one call can cost. A token is at least one byte, so the bytes are never too few."""
    sent = len(f"{job.system}{sample.question}".encode()) + OVERHEAD_TOKENS
    return usd(prices.cost(prices.PRICES[MODEL], [
        prices.Tokens(input=sent, output=MAX_ANSWER_TOKENS)]))


class Asked(BaseModel):
    """One question to Claude: the event's payload."""
    job: str
    sample: str
    asked: str  # what was asked, as a hash (JobType.asked)
    model: str
    night: str
    reserved_usd: Decimal = Field(ge=0, allow_inf_nan=False)
    # None: the call is going, was cut off, or its cost is unknown. It counts as reserved_usd
    usd: Decimal | None = Field(None, ge=0, allow_inf_nan=False)
    said: str | None = None  # None: no whole reply
    seconds: float | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    error: str | None = None
    run: str | None = None  # its id in model_runs

    @property
    def counted(self) -> Decimal:
        return self.reserved_usd if self.usd is None else self.usd


def night_of(now: datetime) -> str:
    """The night a moment belongs to, by the day it began on: noon to noon, in now's time zone."""
    return (now - timedelta(hours=12)).date().isoformat()


async def questions(db: AsyncSession) -> list[Asked]:
    """Every question asked so far, the oldest first. Raises LimitReached when one can't be read:
    what was spent is then unknown, so nothing more is."""
    rows = await db.scalars(select(Event.payload).where(
        Event.kind == KIND, Event.source == SOURCE).order_by(Event.seq))
    try:
        return [Asked.model_validate(row) for row in rows]
    except ValidationError:
        raise LimitReached(f"an event of kind {KIND} can't be read, so what was spent is not "
                           "known") from None


def tries_of(job: JobType, sample: Sample, asked: list[Asked]) -> list[Asked]:
    """How often Claude was asked this sample, as it is now."""
    return [a for a in asked if a.job == job.key and a.sample == sample.key
            and a.asked == job.asked(sample) and a.model == MODEL]


def given_up(tries: list[Asked]) -> bool:
    """Whether it was paid for often enough without an answer. One that was turned down cost
    nothing, so it doesn't count."""
    return not any(a.said is not None for a in tries) \
        and sum(a.counted > 0 for a in tries) >= MAX_TRIES


def settled(tries: list[Asked], night: str) -> str | None:
    """Why a sample with these tries must not be asked now, or None when it may be."""
    if any(a.said is not None for a in tries):
        return "Claude has answered this one"
    if given_up(tries):
        return f"Claude gave no answer to this one {MAX_TRIES} times"
    # With no end written: it is going, or the program was stopped in the middle of it
    if any(a.usd is None and a.error is None and a.night == night for a in tries):
        return "Claude is being asked this one"
    return None


async def spent(db: AsyncSession, now: datetime) -> tuple[Decimal, Decimal]:
    """(tonight, in all): each question at the higher of its own cost and the one model_runs has for
    it, and the calls in model_runs that no question names. One of those without a cost counts as the
    most a call can cost."""
    asked = await questions(db)
    began = datetime.combine((now - timedelta(hours=12)).date(), time(12), tzinfo=now.tzinfo)
    unknown = max(most(job, sample) for job in TYPES for sample in job.samples)
    rows = await db.execute(select(ModelRun.id, ModelRun.cost_usd, ModelRun.created_at)
                            .where(ModelRun.task_type == TASK))
    logged = {str(id_): (None if cost is None or cost.is_nan() else cost, at)
              for id_, cost, at in rows}
    calls = [(max(a.counted, logged.pop(a.run, (None, None))[0] or Decimal(0)),
              a.night == night_of(now)) for a in asked]
    calls += [(unknown if cost is None else cost, at >= began) for cost, at in logged.values()]
    return (sum((cost for cost, tonight in calls if tonight), Decimal(0)),
            sum((cost for cost, _ in calls), Decimal(0)))


async def _reserve(db: AsyncSession, job: JobType, sample: Sample, settings, now: datetime,
                   run_id: uuid.UUID) -> Event:
    """Saves the most the call can cost, or raises LimitReached or AlreadyAsked. One at a time, a run
    by hand included: the lock holds from the look at what was asked and spent until the reservation
    counts."""
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext('apex.gpu_backlog.claude'))"))
    if reason := settled(tries_of(job, sample, await questions(db)), night_of(now)):
        raise AlreadyAsked(reason)
    tonight, total = await spent(db, now)
    cost = most(job, sample)
    for so_far, limit, name in (
            (tonight, settings.gpu_backlog_claude_night_usd, "GPU_BACKLOG_CLAUDE_NIGHT_USD"),
            (total, settings.gpu_backlog_claude_total_usd, "GPU_BACKLOG_CLAUDE_TOTAL_USD")):
        if so_far + cost > Decimal(str(limit)):
            raise LimitReached(f"${so_far:.2f} of ${limit:.2f} is used, and one more call could "
                               f"cost ${cost:.2f} ({name})")
    event = Event(kind=KIND, source=SOURCE, module="ledger", target=f"{job.key}/{sample.key}"[:50],
                  payload=Asked(job=job.key, sample=sample.key, asked=job.asked(sample), model=MODEL,
                                night=night_of(now), reserved_usd=cost,
                                run=str(run_id)).model_dump(mode="json"))
    db.add(event)
    await db.commit()
    return event


async def ask(job: JobType, sample: Sample, settings, now: datetime, model: ClaudeModel | None = None,
              session_factory=None) -> Asked:
    """Asks Claude one sample and keeps the answer. Raises LimitReached before a call that could go
    past a limit, AlreadyAsked before one that would pay for the same thing twice, and Unanswered
    when no reply came. Never cancelled for the GPU's sake: it doesn't
    use it, and an answer that is thrown away was paid for."""
    if not settings.gpu_backlog_claude:
        raise LimitReached("GPU_BACKLOG_CLAUDE is false")
    if not settings.litellm_claude_key.strip():
        raise LimitReached("LITELLM_CLAUDE_KEY is not set")
    if session_factory is None:
        from src.db.session import AsyncSessionLocal as session_factory
    model = model or ClaudeModel("claude", settings.litellm_claude_key, max_tokens=MAX_ANSWER_TOKENS)
    model.run_id = uuid.uuid4()
    async with session_factory() as db:
        event_id = (await _reserve(db, job, sample, settings, now, model.run_id)).id
    model.run, model.unusable, problem, said = None, None, None, ""
    try:
        said = await model.complete(job.system, sample.question, task_type=TASK, sensitive=False)
    except ProviderError as e:
        problem = str(e)[:200]
    run = model.run
    replied = run is not None and run.output_tokens is not None
    problem = model.unusable or problem
    usable = replied and not model.unusable
    if replied:
        cost = run.cost_usd
    else:
        cost = Decimal(0) if NOT_CHARGED.search(problem or "") else None
    async with session_factory() as db:
        event = await db.get(Event, event_id, with_for_update=True)
        done = Asked.model_validate(event.payload).model_copy(update={
            "usd": cost, "said": said[:MAX_KEPT] if usable else None, "error": problem,
            "seconds": run.duration_ms / 1000 if replied else None,
            "input_tokens": run.input_tokens if replied else None,
            "output_tokens": run.output_tokens if replied else None})
        event.payload = done.model_dump(mode="json")
        await db.commit()
    if not usable:
        raise Unanswered(problem or "no reply")
    return done
