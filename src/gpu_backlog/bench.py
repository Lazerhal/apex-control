"""The sample jobs (samples.py) on this PC's models, and what the answers say about where each kind
of work can run.

Each model on this PC gets every sample ROUNDS times, since the same question can go well once and
badly the next time, and once more each time RETEST_AFTER has passed. Its marks are set against Claude's on the same
samples (claude.py), when there are any. The result names the kinds of work a model on this PC does
as well as Claude, with the marks behind that and the money it is about.

It only recommends: nothing here changes which model does a job. Answers are kept as events, so
there is no table of their own, and are marked when they are read.
"""
import logging
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from pydantic import BaseModel, ValidationError
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src import gpu_broker, llm
from src.db.models import Event, ModelRun
from src.events import emit
from src.gpu_backlog import claude
from src.gpu_backlog.samples import BY_KEY, TYPES, JobType, Sample
from src.ledger import prices
from src.ledger.register import MONTH_DAYS
from src.model_log import ON_A_PLAN

logger = logging.getLogger(__name__)

KIND, SOURCE = "backlog.tested", claude.SOURCE
TASK = "backlog.sample"  # in model_runs, and the calls' name in the GPU's queue
ROUNDS = 3
RETEST_AFTER = timedelta(days=30)
MAX_ANSWER_TOKENS = 2048  # gpt-oss thinks first, and that counts
MAX_KEPT = 4_000          # characters of an answer
GPU_WAIT = 60  # seconds for a turn on the GPU: longer means that something else has it

# A kind of work is done well from this mark on (0 to 1, the mean of all samples and rounds)
GOOD = 0.8
# And as well as Claude does it, with a mark at most this much under Claude's
MARGIN = 0.05

# What is said of a model on this PC and a kind of work, the best first
CAN_MOVE, UNCOMPARED, BEHIND, TESTING, NOT_YET = (
    "can_move", "uncompared", "behind", "testing", "not_yet")
VERDICTS = (CAN_MOVE, UNCOMPARED, BEHIND, TESTING, NOT_YET)
# Samples Claude has to have an answer to before it is compared with. It is compared on those alone
COMPARED = 4


class LocalModel(llm.RoutedModel):
    """The models on this PC that answer questions. "agent" is Hermes's: APEX asks it only here."""
    run: ModelRun | None = None  # the last call's: its tokens say whether the model replied at all
    models = {
        "local": llm.MODELS["local"],
        "agent": llm.Model("local", "gpt-oss:20b", "1", on_this_pc=True, deadline=125, free=True),
    }

    async def _post(self, path: str, payload: dict, run: ModelRun) -> dict:
        self.run = run
        return await super()._post(path, payload, run)


MODELS = tuple(spec.model for spec in LocalModel.models.values())


class ModelAway(Exception):
    """The model gave no reply at all: nothing is known about how well it does the work."""


class Answer(BaseModel):
    sample: str
    asked: str  # what was asked, as a hash (JobType.asked)
    said: str   # empty: it replied without an answer, which is a wrong one
    seconds: float


class Tested(BaseModel):
    """One round of a kind of work on one model: the event's payload."""
    job: str
    model: str
    answers: list[Answer]


def local_model(name: str, settings, session_factory=None) -> LocalModel:
    return LocalModel(name, settings.litellm_apex_key, session_factory=session_factory,
                      max_tokens=MAX_ANSWER_TOKENS, gpu_kind=gpu_broker.BATCH, gpu_wait=GPU_WAIT,
                      gpu_stop_on_hold=True)


async def test(job: JobType, model: LocalModel, session_factory=None) -> Tested:
    """One round. Kept only when it is whole, so one that is cut off costs a minute, no more.
    Raises ModelAway, and GpuHeldError or GpuBusyError when the GPU isn't free."""
    answers = []
    for sample in job.samples:
        model.run = None
        try:
            said = await model.complete(job.system, sample.question, task_type=TASK, sensitive=False)
        except (llm.GpuHeldError, llm.GpuBusyError):
            raise
        except llm.ProviderError as e:
            if model.run is None or model.run.output_tokens is None:
                raise ModelAway(str(e)) from None
            said = ""  # it did reply, with nothing to use
        answers.append(Answer(sample=sample.key, asked=job.asked(sample), said=said[:MAX_KEPT],
                              seconds=round((model.run.duration_ms or 0) / 1000, 1)))
    tested = Tested(job=job.key, model=model.model, answers=answers)
    if await emit(KIND, SOURCE, module="ledger", target=f"{job.key}/{model.model}"[:50],
                  payload=tested.model_dump(mode="json"), session_factory=session_factory) is None:
        raise ModelAway("the answers could not be saved")
    return tested


# ── What there is ─────────────────────────────────────────────────

@dataclass
class Marks:
    """One model's marks on one kind of work, for the samples as they are now."""
    by_sample: dict[str, list[float]] = field(default_factory=lambda: defaultdict(list))
    seconds: list[float] = field(default_factory=list)
    last_at: datetime | None = None

    def of(self, samples: tuple[Sample, ...]) -> float | None:
        """The mean over these samples, or None while one has no answer."""
        if not samples or any(not self.by_sample.get(s.key) for s in samples):
            return None
        return sum(sum(self.by_sample[s.key]) / len(self.by_sample[s.key])
                   for s in samples) / len(samples)

    def rounds(self, job: JobType) -> int:
        return min(len(self.by_sample.get(s.key, ())) for s in job.samples)

    def right(self, job: JobType) -> int:
        """How many samples it has right every time."""
        return sum(bool(marks := self.by_sample.get(s.key)) and min(marks) == 1
                   for s in job.samples)


def marked(sample: Sample, said: str) -> float:
    return min(1.0, max(0.0, sample.mark(said))) if said.strip() else 0.0


async def local_marks(db: AsyncSession) -> dict[tuple[str, str], Marks]:
    """{(kind of work, model): marks}, from the last ROUNDS rounds with the samples as they are."""
    found: dict[tuple[str, str], Marks] = defaultdict(Marks)
    rows = await db.execute(select(Event.payload, Event.created_at).where(
        Event.kind == KIND, Event.source == SOURCE).order_by(Event.seq.desc()))
    for payload, at in rows:
        try:
            tested = Tested.model_validate(payload)
        except ValidationError:  # POST /api/events takes any payload
            continue
        if (job := BY_KEY.get(tested.job)) is None:
            continue
        marks = found[tested.job, tested.model]
        samples = {(s.key, job.asked(s)): s for s in job.samples}
        for answer in tested.answers:
            sample = samples.get((answer.sample, answer.asked))
            if sample is None or len(marks.by_sample[sample.key]) >= ROUNDS:
                continue
            marks.by_sample[sample.key].append(marked(sample, answer.said))
            marks.seconds.append(answer.seconds)
            marks.last_at = marks.last_at or at
    return found


def due(marks: Marks | None, job: JobType, now: datetime) -> bool:
    """Whether a model needs another round of this kind of work."""
    if marks is None or marks.last_at is None or marks.rounds(job) < ROUNDS:
        return True
    return marks.last_at <= now - RETEST_AFTER


def tries_of(job: JobType, sample: Sample, asked: list[claude.Asked]) -> list[claude.Asked]:
    """How often Claude was asked this sample, as it is now."""
    return [a for a in asked if a.job == job.key and a.sample == sample.key
            and a.asked == job.asked(sample) and a.model == claude.MODEL]


def given_up(tries: list[claude.Asked]) -> bool:
    """Whether it was paid for often enough without an answer. One that was turned down cost
    nothing, so it doesn't count."""
    return not any(a.said is not None for a in tries) \
        and sum(a.counted > 0 for a in tries) >= claude.MAX_TRIES


def for_claude(local: dict[tuple[str, str], Marks], asked: list[claude.Asked],
               night: str) -> list[tuple[JobType, Sample]]:
    """What to ask Claude now, what was never tried first. Only of the kinds of work a model on this
    PC does well: for the others Claude's answer would change nothing, and it costs money."""
    missing = []
    for job in TYPES:
        if not any((marks := local.get((job.key, model))) is not None
                   and marks.rounds(job) >= ROUNDS and marks.of(job.samples) >= GOOD for model in MODELS):
            continue
        for sample in job.samples:
            tries = tries_of(job, sample, asked)
            if not any(a.said is not None or a.night == night for a in tries) and not given_up(tries):
                missing.append((len(tries), job, sample))
    return [(job, sample) for _, job, sample in sorted(missing, key=lambda m: m[0])]


# ── What it comes to ──────────────────────────────────────────────

@dataclass
class ModelResult:
    model: str
    verdict: str
    mark: float | None    # 0 to 1; None until every sample has an answer
    right: int            # samples it has right every time
    rounds: int
    seconds: float | None  # an answer, on average


@dataclass
class Use:
    """How often a kind of work ran in the last MONTH_DAYS days, and what it cost."""
    here: int = 0              # runs on this PC that gave an answer
    elsewhere: int = 0
    paid_usd: float = 0.0      # paid for them: what moving them here would save
    on_claude_usd: float = 0.0  # what the runs on this PC would have cost on Claude


@dataclass
class TypeResult:
    job: JobType
    models: list[ModelResult]     # the best first
    claude_mark: float | None
    claude_right: int
    claude_answers: int           # of the samples as they are now
    claude_usd: float | None      # an answer, on average
    use: Use

    @property
    def best(self) -> ModelResult:
        return self.models[0]


def verdict(job: JobType, marks: Marks, theirs: Marks, compared: tuple[Sample, ...]) -> str:
    """compared: the samples to set against Claude's."""
    mark, claude_mark = marks.of(job.samples), theirs.of(compared)
    if mark is None or marks.rounds(job) < ROUNDS:
        return TESTING
    if mark < GOOD:
        return NOT_YET
    if claude_mark is None:
        return UNCOMPARED
    return CAN_MOVE if marks.of(compared) >= claude_mark - MARGIN else BEHIND


async def uses(db: AsyncSession, now: datetime) -> dict[str, Use]:
    """By kind of work, from model_runs. A run on a plan is left out: nothing was paid for it, and
    it is no small job (Forge, Grok)."""
    kinds = {task: job.key for job in TYPES for task in job.tasks}
    cost = case((ModelRun.cost_usd == Decimal("NaN"), 0), else_=func.coalesce(ModelRun.cost_usd, 0))
    rows = await db.execute(
        select(ModelRun.task_type, ModelRun.provider,
               func.count().filter(ModelRun.status == "ok"), func.sum(cost),
               func.coalesce(func.sum(ModelRun.input_tokens), 0),
               func.coalesce(func.sum(ModelRun.output_tokens), 0))
        .where(ModelRun.task_type.in_(kinds), ModelRun.routing_class != ON_A_PLAN,
               ModelRun.created_at >= now - timedelta(days=MONTH_DAYS))
        .group_by(ModelRun.task_type, ModelRun.provider))
    found: dict[str, Use] = defaultdict(Use)
    price = prices.PRICES[claude.MODEL]
    for task, provider, runs, paid, sent, answered in rows:
        use = found[kinds[task]]
        if provider == "local":
            use.here += runs
            use.on_claude_usd += prices.cost(price, [prices.Tokens(input=int(sent),
                                                                   output=int(answered))])
        else:
            use.elsewhere += runs
            use.paid_usd += float(paid)
    return found


async def results(db: AsyncSession, now: datetime) -> list[TypeResult]:
    """Every kind of work, in the order of samples.py."""
    local, use = await local_marks(db), await uses(db, now)
    try:
        asked = await claude.questions(db)
    except claude.LimitReached as e:  # an event that can't be read: no comparison, not no page
        logger.warning("Claude's answers can't be compared: %s", e)
        asked = []
    found = []
    for job in TYPES:
        theirs, costs = Marks(), []
        tries = {s: tries_of(job, s, asked) for s in job.samples}
        for sample, those in tries.items():
            for a in those:
                if a.said is not None:
                    theirs.by_sample[sample.key].append(marked(sample, a.said))
                    if a.usd is not None:
                        costs.append(float(a.usd))
        # Without a sample Claude never answered, or it would never be compared
        compared = tuple(s for s in job.samples if not given_up(tries[s]))
        if len(compared) < COMPARED:
            compared = job.samples
        models = []
        for name in MODELS:
            marks = local.get((job.key, name), Marks())
            models.append(ModelResult(
                model=name, verdict=verdict(job, marks, theirs, compared), mark=marks.of(job.samples),
                right=marks.right(job), rounds=marks.rounds(job),
                seconds=round(sum(marks.seconds) / len(marks.seconds), 1) if marks.seconds else None))
        models.sort(key=lambda m: (VERDICTS.index(m.verdict), -(m.mark or 0), m.seconds or 0))
        found.append(TypeResult(
            job=job, models=models, claude_mark=theirs.of(compared), claude_right=theirs.right(job),
            claude_answers=len(theirs.by_sample),
            claude_usd=sum(costs) / len(costs) if costs else None, use=use.get(job.key, Use())))
    return found


def dollars(value: float) -> str:
    """$1,234.50; under a cent, enough places not to read as nothing."""
    return f"${value:.2g}" if 0 < value < 0.01 else f"${value:,.2f}"


def money_words(result: TypeResult) -> str:
    """The money it is about: what moving it would save, or what running it here saves already."""
    use, said = result.use, []
    if use.paid_usd > 0:
        said.append(f"The last {MONTH_DAYS} days cost {dollars(use.paid_usd)} elsewhere"
                    + (", which moving it here would save." if result.best.verdict == CAN_MOVE
                       else "."))
    if use.here:
        said.append(f"It ran here {use.here:,} time{'' if use.here == 1 else 's'} in {MONTH_DAYS} "
                    f"days, which would have cost about {dollars(use.on_claude_usd)} on Claude.")
    if not said and result.claude_usd:
        said.append(f"On Claude, 1,000 of these cost about {dollars(1000 * result.claude_usd)}.")
    if not said and use.elsewhere:
        said.append(f"It ran {use.elsewhere:,} time{'' if use.elsewhere == 1 else 's'} on a free "
                    f"model elsewhere in {MONTH_DAYS} days.")
    return " ".join(said)


def in_words(result: TypeResult) -> str:
    """What to make of a kind of work, in a sentence or two."""
    best, count = result.best, len(result.job.samples)
    if best.verdict == TESTING:
        weak = "".join(f" {m.model} isn't good enough: {m.mark:.0%}." for m in result.models
                       if m.verdict == NOT_YET)
        return f"{best.model} is still being tested: {best.rounds} of {ROUNDS} rounds done.{weak}"
    if best.verdict == CAN_MOVE:
        return (f"{best.model} on this PC does it as well as Claude: {best.mark:.0%} against "
                f"{result.claude_mark:.0%}.")
    if best.verdict == UNCOMPARED:
        return f"{best.model} on this PC gets {best.mark:.0%}. Not compared with Claude yet."
    if best.verdict == BEHIND:
        return (f"Claude does it better: {result.claude_mark:.0%}, against {best.mark:.0%} for "
                f"{best.model} on this PC.")
    return (f"Not good enough on this PC: {best.model}, the best, gets {best.mark:.0%} and has "
            f"{best.right} of {count} right every time.")
