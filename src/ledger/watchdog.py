"""The credit watchdog: what each project spends on each model, set against a monthly budget, and
which cheaper model could take the work once a budget fills up.

A project's spend is the one the Costs page and Ledger show for the last 30 days: APEX's own paid
model calls (model_runs: every call that goes through LiteLLM, the same ones Langfuse charts) and
what the project's own API keys cost (api_spend_days, from the provider's cost report). Its budget
is CREDIT_WATCHDOG_BUDGET, or its own in CREDIT_WATCHDOG_BUDGETS. At 50, 80 and 100% of it:

- a finding on the project says how much, on which models, and what a cheaper one would save;
- from 80% on Austin says so in Telegram too.

Work on a plan (Claude Code, Grok) costs nothing extra, so it is never added to that spend. It is
valued at list price beside it, from Claude Code's session logs, and past
CREDIT_WATCHDOG_PLAN_BUDGET a low finding says which cheaper model would make the plan last longer.

It only suggests (oracle.finding, L1): no model, key, budget or plan is ever changed here.

Past the budget it speaks up again each time the spend doubles: at 200, 400, 800%.

What was said is remembered in what it said it with, so there is no table of its own. A finding's
ref (its last supporting signal) holds the threshold it was about. One that Hunter rejected is not
made again until the spend passes a higher threshold; one he marked done, not for REPEAT_AFTER
either. A Telegram message is an approval request (telling Hunter is ledger.track, L4) that holds
the same, and is not sent again for REPEAT_AFTER at the same threshold.
"""
import logging
import re
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import and_, case, exists, func, not_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src import approval_rules, approvals
from src.config import get_settings
from src.db.models import (
    ApprovalRequest, ClaudeLogMessage, ModelRun, Project, Recommendation)
from src.findings_ingest.sources import Draft
from src.findings_ingest.store import OPEN as FINDING_OPEN, ref_of, save
from src.ledger import prices, spend
from src.ledger.register import MONTH_DAYS, amount
from src.model_log import ON_A_PLAN

logger = logging.getLogger(__name__)

# Percent of the budget, and the severity of its finding, highest first
LEVELS = ((100, "high"), (80, "medium"), (50, "low"))
TELL_FROM = 80  # Austin says so from this percent on
# A route is worth naming when it saves at least this much a month, and this part of the cost
MIN_SAVING_USD = 0.10
MIN_SAVING_SHARE = 0.05
REPEAT_AFTER = timedelta(days=30)
# A worker's run is logged as it ends: its answers in the session logs lie between its start and
# then, give or take this much (on one PC, so on one clock)
RUN_MARGIN = timedelta(minutes=1)
# How long a finding is held as it is while the cost report can't be read: after that, what is
# known is said
HOLD_DAYS = 7
TELL_TYPE = "ledger.track.credit"
REQUESTED_BY = "ledger"
# A message that waits for an OK (APEX paused) is old news after this, and is filed again
REQUEST_EXPIRES_MINUTES = 24 * 60
SOURCE = "ledger"
PAID, PLAN = "credit-paid", "credit-plan"  # the two kinds of finding
SHARED = "shared"
MODELS_NAMED = 3  # in a finding or a message
REF = re.compile(r"^ledger (credit-paid|credit-plan) (\d+)% of (\d+(?:\.\d+)?) (\S+)$")

# Where a line's spend comes from
OWN_KEY, APEX, ON_PLAN = "api-key", "apex", "plan"
SOURCE_WORDS = {OWN_KEY: "its own API key", APEX: "APEX's own calls", ON_PLAN: "on a plan"}
LOCAL_NOTE = "free, on this PC: for work it does well enough"
LONG_NOTE = "for prompts up to 100,000 tokens"


@dataclass(frozen=True)
class Route:
    """A cheaper model for a line's work, and what it would save if it took all of it."""
    model: str
    saves_usd: float
    saves_pct: float
    note: str | None = None


@dataclass
class Line:
    """One model's spend for one project."""
    model: str
    provider: str
    source: str
    usd: float | None  # None: tokens of a model with no known price
    runs: int = 0  # calls, or requests in the provider's report
    unpriced: int = 0  # of them, how many reported no cost
    tokens: int | None = None
    tasks: list[str] = field(default_factory=list)  # what APEX's own calls were for
    routes: list[Route] = field(default_factory=list)


@dataclass
class Watch:
    """One project (None: what belongs to no live project) and its models."""
    project: Project | None
    budget_usd: float  # 0: not watched
    plan_budget_usd: float
    lines: list[Line] = field(default_factory=list)
    incomplete: bool = False  # its API cost report isn't all read yet
    held: bool = False  # and was a few days ago, so its spend may only look lower

    def total(self, on_plan: bool) -> float:
        return round(sum(line.usd or 0.0 for line in self.lines
                         if (line.source == ON_PLAN) == on_plan), 6)

    @property
    def paid_usd(self) -> float:
        return self.total(on_plan=False)

    @property
    def plan_usd(self) -> float:
        return self.total(on_plan=True)

    @property
    def level(self) -> int | None:
        """The highest threshold the paid spend has reached: one of LEVELS, or 200, 400, 800...%
        once it has doubled past the budget. None: under them all."""
        # A budget too small for a threshold of its own (rounded to nothing) counts as none
        if threshold(self.budget_usd, LEVELS[-1][0]) <= 0 or self.paid_usd <= 0:
            return None
        reached = next((pct for pct, _ in LEVELS
                        if self.paid_usd >= threshold(self.budget_usd, pct)), None)
        if reached == 100:
            while self.paid_usd >= threshold(self.budget_usd, reached * 2):
                reached *= 2
        return reached

    @property
    def over_plan_budget(self) -> bool:
        return 0 < self.plan_budget_usd <= self.plan_usd

    @property
    def label(self) -> str:
        return SHARED if self.project is None else self.project.key or self.project.apex_id


@dataclass
class Result:
    findings: dict = field(default_factory=dict)  # findings_ingest.store.save's counts
    told: list[str] = field(default_factory=list)
    waiting: list[str] = field(default_factory=list)
    unsent: list[str] = field(default_factory=list)


class MessagesNotSent(Exception):
    """Telegram took no message: the job's run counts as failed, as the machine alerts' does."""


def threshold(budget: float, pct: int) -> float:
    return round(budget * pct / 100, 6)


def dealt_with(level: int, budget: float, known_level: int, known_budget: float) -> bool:
    """Whether what was said at known_level percent of known_budget covers this too: as high a
    percent, and as many dollars, of a budget that hasn't been lowered since (Hunter then wants to
    spend less, so reaching the new one is news)."""
    return (known_level >= level and budget >= known_budget
            and threshold(known_budget, known_level) >= threshold(budget, level))


def in_ref(budget: float) -> str:
    """A budget as a finding's ref holds it: whole, so that it reads back as the same one."""
    return f"{budget:.6f}".rstrip("0").rstrip(".")


def dollars(value: float) -> str:
    """$1,234.50; under a cent, enough places not to read as nothing."""
    return f"${value:.2g}" if 0 < value < 0.01 else f"${value:,.2f}"


# ── What each model costs each project ────────────────────────────

def routes_for(line: Line, parts: list[prices.Tokens] | None = None) -> list[Route]:
    """The cheaper models for a line's work, the smallest change first: the newest model of the
    same kind, then of the next kind down, then the model on this PC. parts: its tokens, when they
    are known (the provider's cost report gives none)."""
    if not line.usd:
        return []
    found = []
    for name in prices.cheaper(line.model):
        left = prices.share_left(line.model, name, parts)
        # A price for long prompts of its own: what it saves holds for the short ones
        note = LONG_NOTE if parts is None and prices.PRICES[name].long else None
        if left is not None:
            found.append(Route(name, round(line.usd * (1 - left), 4), round(100 * (1 - left), 1),
                               note))
    if line.source == APEX:
        # Only APEX's own calls can go there: a project's backend runs elsewhere
        from src.llm import MODELS
        found.append(Route(MODELS["local"].model, round(line.usd, 4), 100.0, LOCAL_NOTE))
    return [r for r in found
            if r.saves_usd >= MIN_SAVING_USD and r.saves_pct >= 100 * MIN_SAVING_SHARE]


def budget_for(settings, key: str | None) -> float:
    return settings.credit_budgets.get(key or "", settings.credit_watchdog_budget)


async def load(db: AsyncSession, now: datetime, settings=None) -> list[Watch]:
    """Every live project's models over the last MONTH_DAYS days, and one Watch with no project
    for the rest (shared calls, and a project deleted since). Reads only; the caller sets the
    transaction's isolation if it wants one snapshot."""
    settings = settings or get_settings()
    since = now - timedelta(days=MONTH_DAYS)
    projects = list(await db.scalars(
        select(Project).where(Project.deleted_at.is_(None)).order_by(Project.name, Project.id)))
    watches = {p.id: Watch(p, budget_for(settings, p.key), settings.credit_watchdog_plan_budget)
               for p in projects}
    shared = Watch(None, settings.credit_watchdog_budget, settings.credit_watchdog_plan_budget)

    def of(project_id) -> Watch:
        return watches.get(project_id, shared)

    # The projects' own API keys, by the same rules as Ledger and the Costs page. A deleted
    # project's report rows are gone with it, and named_ids leaves its targets out
    kept = await spend.named_ids(db, settings)
    read = await spend.reads(db)
    held_from = now.astimezone(timezone.utc).date() - timedelta(days=HOLD_DAYS)
    for pid, targets in (await spend.behind(db, now, settings, kept=kept, read=read)).items():
        if pid in watches:  # a deleted project's report is nobody's to wait for
            watches[pid].incomplete = True
            # With no target named, or none read lately, there is nothing to wait for either
            watches[pid].held = any(read.get((pid, spend.SOURCE, t), held_from) > held_from
                                    for t in targets)
    spans = spend.windows(kept, read, now, MONTH_DAYS)
    for row in (await db.execute(spend.by_model(spans))).all():
        of(row.project_id).lines.append(Line(
            model=row.model or "other", provider=row.source, source=OWN_KEY,
            usd=round(amount(row.cost) or 0.0, 6), runs=int(row.requests or 0)))

    for (pid, model), tokens in (await _claude_code(db, since, set(watches))).items():
        price = prices.price_of(model)
        line = Line(model=model, provider="anthropic", source=ON_PLAN,
                    usd=None if price is None else round(prices.cost(price, tokens), 6),
                    tokens=sum(t.total for t in tokens))
        line.routes = routes_for(line, tokens)
        of(pid).lines.append(line)

    # APEX's own calls. The Forge worker's Claude Code runs are in the session logs too, and count
    # once: from the logs when those hold the run, else (logs off, or not read since) from here
    runs: dict[tuple, Line] = {}
    on_plan = (ModelRun.routing_class == ON_A_PLAN).label("on_plan")
    in_logs = and_(_worker_run(), exists().where(
        _answer_of_run(), ClaudeLogMessage.project_id.is_not_distinct_from(ModelRun.project_id)))
    cost = case((ModelRun.cost_usd == Decimal("NaN"), None), else_=ModelRun.cost_usd)
    for row in (await db.execute(
            select(ModelRun.project_id, ModelRun.provider, ModelRun.model, ModelRun.task_type,
                   on_plan, func.count().label("runs"),
                   func.count().filter(cost.is_(None)).label("unpriced"),
                   func.coalesce(func.sum(cost), 0).label("cost"))
            .where(ModelRun.created_at >= since, not_(in_logs))
            .group_by(ModelRun.project_id, ModelRun.provider, ModelRun.model, ModelRun.task_type,
                      on_plan)
            .order_by(ModelRun.task_type))).all():
        pid = row.project_id if row.project_id in watches else None
        source = ON_PLAN if row.on_plan else APEX
        key = (pid, row.provider, row.model, source)
        if key not in runs:
            runs[key] = Line(model=row.model, provider=row.provider, source=source, usd=0.0)
            of(pid).lines.append(runs[key])
        line = runs[key]
        line.usd = round(line.usd + (amount(row.cost) or 0.0), 6)
        line.runs += row.runs
        line.unpriced += row.unpriced
        line.tasks.append(row.task_type)

    found = [*watches.values(), shared]
    for watch in found:
        for line in watch.lines:
            if line.tokens is None:  # from tokens they were worked out above, even if to none
                line.routes = routes_for(line)
        watch.lines.sort(key=lambda x: (x.source == ON_PLAN, -(x.usd or 0.0), -(x.tokens or 0),
                                        -x.runs, x.provider, x.model))
    return found


async def _claude_code(db: AsyncSession, since: datetime, live: set
                       ) -> dict[tuple, list[prices.Tokens]]:
    """{(project_id, model): tokens} of Claude Code's session logs, requests with long prompts
    apart. A project that isn't live counts as none."""
    m = ClaudeLogMessage
    prompt = m.input_tokens + m.cache_read_tokens + m.cache_creation_tokens
    long = (prompt > prices.LONG_PROMPT_TOKENS).label("long")
    recounted = (prompt * prices.NEW_TOKENIZER > prices.LONG_PROMPT_TOKENS).label("recounted")
    # The worker's answers from a worktree the logs could give no project: the run itself says
    # whose it was, so its own figure counts
    from_run = and_(m.project_id.is_(None), exists().where(
        _worker_run(), ModelRun.project_id.is_not(None), _answer_of_run()))
    rows = (await db.execute(
        select(m.project_id, m.model, long, recounted, func.sum(m.input_tokens).label("input"),
               func.sum(m.output_tokens).label("output"),
               func.sum(m.cache_read_tokens).label("cache_read"),
               func.sum(m.cache_creation_tokens).label("cache_write"))
        .where(m.at >= since, not_(from_run))
        .group_by(m.project_id, m.model, long, recounted))).all()
    found = defaultdict(list)
    for row in rows:
        found[(row.project_id if row.project_id in live else None, row.model)].append(prices.Tokens(
            int(row.input), int(row.output), int(row.cache_read), int(row.cache_write),
            bool(row.long), bool(row.recounted)))
    return dict(found)


def _worker_run():
    """The Forge worker's Claude Code runs, on the plan."""
    return and_(ModelRun.routing_class == ON_A_PLAN, ModelRun.provider == "anthropic")


def _answer_of_run():
    """An answer in the worker's session logs from between a run's start and its end."""
    started = ModelRun.created_at - func.make_interval(
        0, 0, 0, 0, 0, 0, func.coalesce(ModelRun.duration_ms, 0) / 1000.0)
    return and_(ClaudeLogMessage.origin == "worker", ClaudeLogMessage.at.between(
        started - RUN_MARGIN, ModelRun.created_at + RUN_MARGIN))


# ── What it says ──────────────────────────────────────────────────

def _named(lines: list[Line]) -> list[Line]:
    return [line for line in lines if line.usd][:MODELS_NAMED]


def _saving(lines: list[Line]) -> tuple[Line, Route] | None:
    """The first change to try: the smallest one (its first route) of the model that costs most
    and has one."""
    return next(((line, line.routes[0]) for line in _named(lines) if line.routes), None)


def _route_words(route: Route, plan: bool) -> str:
    note = f" ({route.note})" if route.note else ""
    amount_words = (f"about {route.saves_pct:.0f}% less of the plan" if plan
                    else f"about {dollars(route.saves_usd)} less a month")
    return f"{route.model}{note}: {amount_words}"


def _saves(route: Route) -> str:
    """"about $1.08 less a month", with what that holds for."""
    return f"about {dollars(route.saves_usd)} less a month" + (f" ({route.note})" if route.note
                                                               else "")


def suggestion(lines: list[Line], plan: bool = False) -> str | None:
    """What to try for the models that cost most, or None with nothing cheaper to name."""
    said = [f"For {line.model}, try " + "; or ".join(_route_words(r, plan) for r in line.routes)
            for line in _named(lines) if line.routes]
    return ". ".join(said) if said else None


def paid_lines(watch: Watch) -> list[Line]:
    return [line for line in watch.lines if line.source != ON_PLAN]


def plan_lines(watch: Watch) -> list[Line]:
    return [line for line in watch.lines if line.source == ON_PLAN]


def percent(watch: Watch) -> int:
    return int(100 * watch.paid_usd / watch.budget_usd + 1e-9)


def _caveats(watch: Watch) -> str:
    """What the paid figure leaves out, when it can be more than it says."""
    text = ""
    if watch.incomplete:
        text += " Its API cost report isn't all read yet, so it can be more."
    if unpriced := sum(line.unpriced for line in paid_lines(watch)):
        text += (f" {unpriced:,} {'call' if unpriced == 1 else 'calls'} reported no cost, so it "
                 "can be more.")
    return text


def _nothing_cheaper(lines: list[Line]) -> str:
    unknown = [line.model for line in _named(lines) if prices.price_of(line.model) is None]
    if unknown:
        return ("APEX has no price for " + ", ".join(unknown) + ", so it can't name a cheaper "
                "model (src/ledger/prices.py). ")
    if any(prices.cheaper(line.model) for line in _named(lines)):
        return "A cheaper Claude model would save next to nothing here. "
    return "No cheaper Claude model is known for this work. "


def _signal(line: Line) -> str:
    words = [SOURCE_WORDS[line.source]]
    if line.runs:
        words.append(f"{line.runs:,} {'request' if line.source == OWN_KEY else 'run'}"
                     + ("" if line.runs == 1 else "s"))
    if line.tasks:
        words.append(", ".join(line.tasks[:3]))
    return f"{dollars(line.usd or 0.0)} {line.model} ({'; '.join(words)})"


def draft_of(watch: Watch, kind: str, moment: str) -> Draft | None:
    """The finding a project's paid spend, or its use of a plan, calls for now. None: none.
    moment: when, as its ref says it, so that no two findings share a ref."""
    if watch.project is None or not watch.project.key:
        return None
    key = watch.project.key
    if kind == PAID:
        if watch.level is None:
            return None
        lines, level, budget = paid_lines(watch), watch.level, watch.budget_usd
        severity = dict(LEVELS).get(level, "high")
        title = f"Model spend at {percent(watch)}% of its {dollars(budget)} a month"
        rationale = (f"{key} paid {dollars(watch.paid_usd)} for models in the last {MONTH_DAYS} "
                     f"days, {percent(watch)}% of its {dollars(budget)} budget.{_caveats(watch)}")
        advice = suggestion(lines)
        action = (f"{advice}. Check a few real requests on it first. " if advice
                  else _nothing_cheaper(lines))
        action += (f"If the spend is right, raise {key}'s budget in CREDIT_WATCHDOG_BUDGETS.")
        best = _saving(lines)
        benefit = best and "A" + _saves(best[1])[1:]
    else:
        lines = plan_lines(watch)
        advice = suggestion(lines, plan=True)
        if not watch.over_plan_budget or advice is None:
            return None  # nothing extra is paid, so with nothing cheaper there is nothing to say
        severity, level, budget = "low", 100, watch.plan_budget_usd
        title = f"Plan use worth {dollars(budget)}+ a month at list price"
        rationale = (f"{key}'s work on a plan (Claude Code, Grok) in the last {MONTH_DAYS} days "
                     f"would have cost {dollars(watch.plan_usd)} at the API's list price. Nothing "
                     "extra was paid, but it uses up the plan's limits.")
        action = (f"{advice}. For small jobs only: keep the bigger model for judgment and "
                  "architecture. The Forge worker's model is FORGE_CLAUDE_MODEL; in a session it "
                  "is /model.")
        benefit = "The plan's limits last longer"
    return Draft(source=SOURCE, project_key=key,
                 ref=f"{SOURCE} {kind} {level}% of {in_ref(budget)} {moment}",
                 type="cost-reduction", severity=severity, title=title, rationale=rationale,
                 signals=[_signal(line) for line in _named(lines)], suggested_action=action,
                 expected_benefit=benefit or None, family=f"{SOURCE} {kind} ")


def message(watch: Watch) -> str:
    """What Austin says at TELL_FROM percent and up."""
    who = "Shared model calls have" if watch.project is None else f"{watch.label} has"
    text = (f"💸 {who} used {dollars(watch.paid_usd)} of {dollars(watch.budget_usd)} a month on "
            f"models ({percent(watch)}%).")
    if top := _named(paid_lines(watch)):
        text += " Most: " + ", ".join(f"{x.model} {dollars(x.usd)}" for x in top) + "."
    if best := _saving(paid_lines(watch)):
        line, route = best
        text += f" {route.model} instead of {line.model}: {_saves(route)}."
    return text + _caveats(watch)


# ── Findings and Telegram ─────────────────────────────────────────

@dataclass
class Known:
    """A finding the watchdog made before, and the threshold its ref says it was about."""
    finding: Recommendation
    ref: str
    kind: str
    level: int
    budget: float

    @property
    def open(self) -> bool:
        return self.finding.status is None or self.finding.status in FINDING_OPEN


def closed_for(known: list[Known], kind: str, level: int, budget: float, now: datetime) -> bool:
    """Whether Hunter has dealt with this threshold: he rejected a finding about it or a higher
    one, or marked one done less than REPEAT_AFTER ago. One still open says it itself, so then
    no."""
    known = [k for k in known if k.kind == kind]
    if any(k.open for k in known):
        return False
    for k in known:
        finding = k.finding
        if not dealt_with(level, budget, k.level, k.budget):
            continue
        if finding.status == "rejected":
            return True
        closed_at = finding.reviewed_at or finding.updated_at
        if closed_at is not None and closed_at > now - REPEAT_AFTER:
            return True
    return False


async def _findings(db: AsyncSession) -> dict[uuid.UUID, list[Known]]:
    found = defaultdict(list)
    for finding in await db.scalars(
            select(Recommendation).where(Recommendation.type == "cost-reduction")
            .execution_options(populate_existing=True)):
        ref = ref_of(finding.supporting_signals) or ""
        if match := REF.match(ref):
            found[finding.project_id].append(
                Known(finding, ref, match[1], int(match[2]), float(match[3])))
    return found


def can_send() -> bool:
    settings = get_settings()
    return bool(settings.telegram_bot_token and settings.telegram_owner_chat_id)


async def _send(text: str) -> bool:
    from src.supervisor import send  # Austin's token, straight to Telegram, as the supervisor does
    settings = get_settings()
    return await send(settings.telegram_bot_token, settings.telegram_owner_chat_id, text)


async def _last_request(db: AsyncSession, who: str, watch: Watch, now: datetime
                        ) -> tuple[ApprovalRequest | None, list[ApprovalRequest]]:
    """The newest message that covers this threshold, else one never sent, which can still carry
    it; and those that wait for an OK about less, which it replaces. One that expired before
    Austin's notice of it went out, or that was withdrawn here, doesn't count."""
    waiting, unsent = [], None
    for req in await db.scalars(
            select(ApprovalRequest).where(ApprovalRequest.type == TELL_TYPE,
                                          ApprovalRequest.created_at > now - REPEAT_AFTER)
            .order_by(ApprovalRequest.created_at.desc(), ApprovalRequest.number.desc())
            .execution_options(populate_existing=True)):
        about = req.proposed_action or {}
        if about.get("who") != who or req.decided_by == REQUESTED_BY \
                or (req.status == "expired" and req.telegram_message_id is None):
            continue
        if _unsent(req):
            unsent = unsent or req
        elif dealt_with(watch.level, watch.budget_usd, int(about.get("level") or 0),
                        float(about.get("budget_usd") or 0)):
            return req, waiting
        elif req.status in approval_rules.OPEN and req.telegram_message_id is None:
            waiting.append(req)
    return unsent, waiting


def _unsent(req: ApprovalRequest) -> bool:
    return req.status == "approved" and req.level == "L4" and req.outcome is None


async def tell(db: AsyncSession, watch: Watch, now: datetime) -> str | None:
    """Tells Hunter once per threshold and REPEAT_AFTER, through an approval request at
    ledger.track's level, as the machine alerts do (src/machine/alerts.py). Commits. "told",
    "waiting" (APEX is paused, or the level was lowered: Austin's approval notice is the message),
    "unsent" (tried again next time), or None when it was told before."""
    who = str(watch.project.id) if watch.project else SHARED
    text = message(watch)
    about = {"notify_only": True, "who": who, "level": watch.level, "budget_usd": watch.budget_usd,
             "paid_usd": watch.paid_usd}
    req, waiting = await _last_request(db, who, watch, now)
    if req is None:
        for old in [r.id for r in waiting]:
            locked = await db.scalar(select(ApprovalRequest).where(ApprovalRequest.id == old)
                                     .with_for_update().execution_options(populate_existing=True))
            if locked.status in approval_rules.OPEN and locked.telegram_message_id is None:
                await approvals.cancel(db, locked, REQUESTED_BY)
        req = await approvals.create(
            db, kind=TELL_TYPE, title=text[:200], description=text, requested_by=REQUESTED_BY,
            project_id=watch.project.id if watch.project else None, proposed_action=about,
            expires_in_minutes=REQUEST_EXPIRES_MINUTES)
    if req.status in approval_rules.OPEN:
        return "waiting"
    if not _unsent(req):
        return None
    if (await approvals.control_state(db)).paused:
        await db.commit()
        return "waiting"  # approved before the pause but never sent: it goes out once APEX resumes
    number = req.id
    # One that couldn't be sent before goes out with today's figures, not those of back then
    req.title, req.description, req.proposed_action = text[:200], text, about
    await db.commit()  # nothing stays held while Telegram answers
    # Sent first, written down after: should that fail, the next run says it once more, which is
    # better than a message that never went out counting as said
    if not await _send(text):
        return "unsent"
    req = await db.scalar(select(ApprovalRequest).where(ApprovalRequest.id == number)
                          .with_for_update().execution_options(populate_existing=True))
    if req is not None and req.outcome is None:
        await approvals.record_outcome(db, req, "ok", REQUESTED_BY)
    await db.commit()
    return "told"


def unused_budgets(watches: list[Watch], settings) -> list[str]:
    """Keys in CREDIT_WATCHDOG_BUDGETS that no live project has (a typo, or a key since changed)."""
    return sorted(set(settings.credit_budgets) - {w.project.key for w in watches if w.project})


async def look(db: AsyncSession, now: datetime | None = None, settings=None) -> Result:
    """One look: findings made, brought up to date and marked quiet, then the messages."""
    now = now or datetime.now(timezone.utc)
    settings = settings or get_settings()
    result = Result()
    watches = await load(db, now, settings)
    known = await _findings(db)
    moment = now.astimezone(timezone.utc).isoformat(timespec="seconds")
    drafts, covered, silent = [], [], set()
    for watch in watches:
        if watch.project is None or not watch.project.key:
            continue
        for kind in (PAID, PLAN):
            mine = [k for k in known[watch.project.id] if k.kind == kind]
            draft = draft_of(watch, kind, moment)
            # While its report isn't all read the spend may only look lower: for some days a finding
            # about more stays as it is, and none is marked quiet
            unread = kind == PAID and watch.held
            if draft is None:
                if not unread:
                    covered.append((watch.project.key, f"{SOURCE} {kind} "))
                continue
            about = REF.match(draft.ref)
            level, budget = int(about[2]), float(about[3])
            if unread and any(k.open and k.budget == budget and k.level > level for k in mine):
                continue
            if closed_for(mine, kind, level, budget, now):
                if kind == PAID:
                    silent.add(watch.project.id)
                continue
            # The moment it was first said stays in the ref, so an unchanged finding is left be
            draft.ref = next((k.ref for k in mine
                              if k.open and (k.level, k.budget) == (level, budget)), draft.ref)
            drafts.append(draft)
    result.findings = await save(db, drafts, now, covered, made_by="credit-watchdog")
    if unused := unused_budgets(watches, settings):
        logger.warning("CREDIT_WATCHDOG_BUDGETS names no live project: %s", ", ".join(unused))

    if can_send():
        for watch in watches:
            if watch.level is None or watch.level < TELL_FROM \
                    or (watch.project is not None and watch.project.id in silent):
                continue
            label = watch.label
            said = await tell(db, watch, now)
            {"told": result.told, "waiting": result.waiting,
             "unsent": result.unsent}.get(said, []).append(label)
    return result


async def run_job() -> str | None:
    if not get_settings().credit_watchdog:
        return "skipped"  # src.scheduler.jobs.SKIPPED
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        result = await look(db)
    if result.told:
        logger.info("Credit watchdog: told Hunter about %s", ", ".join(result.told))
    if result.unsent:
        raise MessagesNotSent(f"No message about {', '.join(result.unsent)} could be sent; the "
                              "next run tries again")
