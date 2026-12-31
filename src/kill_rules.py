"""The rules behind Oracle's kill score (original plan §12.12: "flags projects that should be paused,
simplified, or retired").

A score from 0 (keep going) to 100 (the strongest case for stopping), added up from four parts:

- work, 35: how long since anyone worked on it
- money, 25: what it costs a month beyond what it brings in, once it is live
- use, 25: how many people visit it, once it is live
- upkeep, 15: what is broken and waiting

Each part says why it got its points and what that rests on. A part APEX has no data for is unknown,
never 0: the score is worked out from the parts that could be judged, and with too few of them there
is no score, only a list of what is missing. A part that makes no sense for a project (visitors of
the server's own code) is left out of its score.

Plain rules, no model and no database here: src/kill_score.py reads the facts. The score only
informs (oracle.finding, L1); parking or closing a project is Hunter's (oracle.park_project, L3).
"""
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

WORK, MONEY, USE, UPKEEP = "work", "money", "use", "upkeep"
WEIGHTS = {WORK: 35, MONEY: 25, USE: 25, UPKEEP: 15}

# From this score a project is flagged
FLAG_AT = 50
# From this one, with nobody working on it either, retiring it is worth a thought
RETIRE_AT = 75
# The share of a project's parts (by weight) that must be judged before there is a score. Work and
# upkeep alone are half of a live project's: not enough to say it should stop
ENOUGH = 0.6
# A project younger than this isn't judged: no visitors yet says nothing in its first weeks
NEW_FOR = timedelta(days=30)

VERDICTS = ("retire", "pause", "simplify", "keep", "too-little-data", "new")
FLAGGED = ("retire", "pause", "simplify")

# Days without work, by stage: (no points up to, all points from). A live project may run by itself
# for months; one in development that stands still for weeks has stopped
IDLE_DAYS = {"active-development": (14, 90), "live": (60, 240), "paused": (30, 180)}
IDLE_DAYS_ELSE = (30, 120)  # idea, planning
# These have nothing in a repo yet, so one that isn't set says nothing
BEFORE_CODE = ("idea", "planning")

# Not made to earn or to be visited: APEX itself, a trading system
NOT_FOR_VISITORS = ("infrastructure", "governed-system")
# A shortfall of this much a month gets all the points, if nothing comes in
SHORTFALL_FULL_USD = 20.0
INCOME_DAYS = 90  # what its average is taken over, or as long as the project exists
# Visitors in 7 days from which a site counts as used: where the traffic findings start too
VISITORS_ENOUGH = 50
# With GA4 at zero, this many search clicks mean that its tag is gone, not the visitors
CLICKS_SAY_OTHERWISE = 10

UPKEEP_POINTS = {"critical": 5, "high": 3, "ci": 4, "down": 5}
SHOWN = 3  # things named of a longer list


@dataclass(frozen=True)
class Problem:
    severity: str  # critical or high
    text: str


@dataclass(frozen=True)
class Facts:
    """What APEX holds about one project, as src/kill_score.py read it."""
    type: str
    stage: str
    created_at: datetime | None = None
    has_live_url: bool = False
    # Work: (when, what) of the newest of each kind of work
    signs: list[tuple[datetime, str]] = field(default_factory=list)
    # The same for what may or may not be somebody's work: a bot's commit (people's are older than
    # the newest one), a pull request that somebody, or a bot's comment, changed. They only tell that
    # there was no work after them
    maybe: list[tuple[datetime, str]] = field(default_factory=list)
    # Why newer work may be missing from the signs, or None when they are whole
    work_unseen: str | None = None
    open_tasks: int = 0
    finished_tasks: int = 0  # in the last 90 days
    # Money, a month in US dollars
    cost_usd: float | None = None  # None: some of it isn't known, or nothing is recorded
    cost_unknown: str | None = None  # why
    top_costs: list[tuple[str, float]] = field(default_factory=list)
    income_usd: float | None = None  # None: APEX doesn't know it
    income_from: str = ""  # where that figure is from
    # Why some of the income may be missing from it, or None when it is whole
    income_unseen: str | None = None
    # Use, over 7 days. None: not read, or not lately
    visitors: int | None = None
    search_clicks: int | None = None
    # Upkeep
    problems: list[Problem] = field(default_factory=list)
    ci_failing: bool = False
    down: list[str] = field(default_factory=list)  # hosted parts that are down
    not_read: list[str] = field(default_factory=list)  # hosts that couldn't be read lately

    @property
    def launched(self) -> bool:
        return self.stage == "live" or (self.stage == "paused" and self.has_live_url)


@dataclass
class Part:
    id: str
    # judged, unknown (no data) or left-out (makes no sense for this project)
    state: str
    reason: str
    points: float = 0.0
    evidence: list[str] = field(default_factory=list)
    # Unknown only: what would let APEX judge it
    fix: str | None = None

    @property
    def weight(self) -> int:
        return WEIGHTS[self.id]

    @property
    def share(self) -> float:
        """How much of its points it got, 0 to 1."""
        return self.points / self.weight


@dataclass
class Judged:
    verdict: str
    score: int | None  # None with too little data, or when the project is new
    parts: list[Part]
    summary: str

    @property
    def missing(self) -> list[str]:
        return [part.fix for part in self.parts if part.state == "unknown" and part.fix]

    def part(self, name: str) -> Part:
        return next(part for part in self.parts if part.id == name)


def _ramp(value: float, start: float, full: float) -> float:
    return min(1.0, max(0.0, (value - start) / (full - start)))


def _points(name: str, share: float) -> float:
    return round(WEIGHTS[name] * share, 1)


def plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n:,} {one if n == 1 else many or one + 's'}"


def usd(value: float) -> str:
    return f"{'-' if value < 0 else ''}${abs(value):,.2f}"


def _named(things: list[str]) -> str:
    more = len(things) - SHOWN
    return ", ".join(things[:SHOWN]) + (f" and {more} more" if more > 0 else "")


def _days(now: datetime, when: datetime) -> int:
    return max(0, (now - when).days)


# ── The parts ─────────────────────────────────────────────────────

def judge_work(f: Facts, now: datetime) -> Part:
    start, full = IDLE_DAYS.get(f.stage, IDLE_DAYS_ELSE)
    newest_first = sorted(f.signs + f.maybe, key=lambda sign: sign[0], reverse=True)
    evidence = [f"{what[0].upper()}{what[1:]}: {when:%Y-%m-%d} ({plural(_days(now, when), 'day')} ago)"
                for when, what in newest_first[:SHOWN]]
    if f.open_tasks or f.finished_tasks:
        evidence.append(f"{plural(f.open_tasks, 'open task')}, {f.finished_tasks} finished in the last "
                        "90 days")

    def unknown(why: str, fix: str) -> Part:
        return Part(WORK, "unknown", f"When it was last worked on isn't known: {why}",
                    evidence=evidence, fix=fix)
    # Recent work settles it, whatever else is missing or in doubt
    when, what = max(f.signs, key=lambda sign: sign[0], default=(None, ""))
    if when is None or _days(now, when) > start:
        if f.work_unseen:
            return unknown(f.work_unseen, "its GitHub repo read on the Integrations page, so that APEX "
                                          "sees its commits")
        if not newest_first:
            return unknown("nothing APEX keeps says so", "a commit, a task or a note to go by")
        # What is in doubt counts as the last work once it is old itself: there was none after it
        when, what = newest_first[0]
        if (when, what) not in f.signs and _days(now, when) <= start:
            return unknown(f"the newest thing is {what}, which may be nobody's work",
                           "a commit, a task or a note of somebody's own to go by")
    idle = _days(now, when)
    share = _ramp(idle, start, full)
    if share:
        reason = f"Nobody has worked on it for {plural(idle, 'day')} (last: {what})"
    else:
        reason = (f"Last worked on {plural(idle, 'day')} ago ({what})" if idle
                  else f"Worked on in the last day ({what})")
    return Part(WORK, "judged", reason, _points(WORK, share), evidence)


def _not_asked(name: str, f: Facts, so: str, evidence: list[str]) -> Part | None:
    """The money or use part of a project that has neither to show. None for one that has."""
    if f.type in NOT_FOR_VISITORS:
        # Live, it does its job without them, so they count as nothing against it. Left out, half of
        # its score would be work, and one that simply runs would be flagged for being left alone
        return Part(name, "judged" if f.stage == "live" else "left-out",
                    f"It isn't made to earn or to be visited, so {so}", evidence=evidence)
    if not f.launched:
        return Part(name, "left-out", f"It isn't live yet, so {so}", evidence=evidence)
    return None


def judge_money(f: Facts) -> Part:
    evidence = []
    if f.cost_usd is not None:
        evidence.append(f"Costs: {usd(f.cost_usd)} a month")
        if f.top_costs:
            evidence.append("Mostly: " + _named([f"{name} {usd(cost)}" for name, cost in f.top_costs]))
    if f.income_usd is not None:
        evidence.append(f"Income: {usd(f.income_usd)} a month ({f.income_from})")
    if part := _not_asked(MONEY, f, "what it earns isn't held against it", evidence):
        return part
    # Whatever it earns, nothing is short of nothing
    if f.cost_usd is not None and f.cost_usd <= 0:
        return Part(MONEY, "judged", "It costs nothing to keep", evidence=evidence)
    if f.cost_usd is None:
        return Part(MONEY, "unknown", f"What it costs isn't known: {f.cost_unknown}", evidence=evidence,
                    fix="its costs filled in on the Costs page")
    if f.income_usd is not None and f.income_usd >= f.cost_usd:
        return Part(MONEY, "judged", f"It pays for itself: {usd(f.income_usd)} in, {usd(f.cost_usd)} "
                                     "out a month", evidence=evidence)
    if f.income_usd is None or f.income_unseen:
        why = f.income_unseen or "APEX reads no income for it, and its documents name none"
        return Part(MONEY, "unknown", f"It costs {usd(f.cost_usd)} a month, and whether it earns that "
                                      f"back isn't known: {why}", evidence=evidence,
                    fix="its income: a Stripe or Gumroad key for Ledger, or what it earns a month in "
                        "docs/metrics-kpis.md (a 0 there doesn't count: it may be one nobody filled in)")
    income = max(f.income_usd, 0.0)
    short = f.cost_usd - f.income_usd
    # A small loss is little reason to stop, and so is one on a project that earns nearly all of it
    share = min(1.0, short / SHORTFALL_FULL_USD) * (f.cost_usd - income) / f.cost_usd
    reason = (f"It costs {usd(f.cost_usd)} a month and earns nothing" if income <= 0
              else f"It costs {usd(f.cost_usd)} a month and earns {usd(income)}")
    return Part(MONEY, "judged", reason, _points(MONEY, share), evidence)


def judge_use(f: Facts) -> Part:
    evidence = []
    if f.visitors is not None:
        evidence.append(f"GA4: {plural(f.visitors, 'visitor')} in 7 days")
    if f.search_clicks is not None:
        evidence.append(f"Search Console: {plural(f.search_clicks, 'click')} from Google in 7 days")
    if part := _not_asked(USE, f, "visitors aren't counted against it", evidence):
        return part
    # Whichever saw more: GA4 misses who blocks it, and Search Console sees only Google's
    seen = max(f.visitors or 0, f.search_clicks or 0)
    if seen >= VISITORS_ENOUGH:
        what = ("visitors" if (f.visitors or 0) >= VISITORS_ENOUGH else "clicks from Google")
        return Part(USE, "judged", f"People use it: {seen:,} {what} in 7 days", evidence=evidence)
    if f.visitors is None:
        why = ("only its clicks from Google are read, and those are a part of its visitors"
               if f.search_clicks is not None else "its visitors aren't read, or not lately")
        return Part(USE, "unknown", f"How many people use it isn't known: {why}", evidence=evidence,
                    fix="its visitors: its GA4 property in GA4_PROPERTIES")
    if f.visitors == 0 and (f.search_clicks is None or f.search_clicks >= CLICKS_SAY_OTHERWISE):
        return Part(USE, "unknown", "GA4 counted no visitors in 7 days, which may as well mean that "
                                    "its tag is gone from the site", evidence=evidence,
                    fix="a look whether the site still loads its GA4 tag")
    share = 1 - _ramp(seen, 0, VISITORS_ENOUGH)
    what = (plural(seen, "visitor") if seen == f.visitors
            else f"{plural(seen, 'click')} from Google")
    return Part(USE, "judged", f"Few people use it: {what} in 7 days" if seen
                else "Nobody visited it in 7 days", _points(USE, share), evidence)


def judge_upkeep(f: Facts) -> Part:
    points, reasons, evidence = 0, [], []
    for severity in ("critical", "high"):
        texts = [p.text for p in f.problems if p.severity == severity]
        if texts:
            points += UPKEEP_POINTS[severity] * len(texts)
            reasons.append(plural(len(texts), f"{severity} problem") + " open")
            evidence.append(f"{severity.capitalize()}: {_named(texts)}")
    if f.down and f.stage != "paused":  # there it was most likely switched off on purpose
        points += UPKEEP_POINTS["down"] * len(f.down)
        reasons.append(f"{_named(f.down)} down")
    if f.ci_failing:
        points += UPKEEP_POINTS["ci"]
        reasons.append("its checks fail on the main branch")
    if f.not_read:
        evidence.append(f"Not read lately, so this may be out of date: {', '.join(f.not_read)}")
    if not reasons:
        # Still judged: the findings, issues and checks are known, and calling all of it unknown
        # would raise the score over a host that didn't answer
        unread = f", but it can't see {_named(f.not_read)} lately" if f.not_read else ""
        return Part(UPKEEP, "judged", f"Nothing urgent is broken or waiting that APEX knows of{unread}",
                    evidence=evidence)
    said = "; ".join(reasons)
    return Part(UPKEEP, "judged", said[0].upper() + said[1:],
                float(min(points, WEIGHTS[UPKEEP])), evidence)


# ── The score ─────────────────────────────────────────────────────

def _suggestion(score: int, work: Part, f: Facts) -> str:
    if score < FLAG_AT:
        return "keep"
    earns = bool(f.income_usd and f.income_usd > 0 and f.cost_usd is not None
                 and f.income_usd >= f.cost_usd)
    # Paused a short while ago, maybe on this very advice: that is a decision, give it time
    if f.stage == "paused" and not work.points:
        return "keep"
    # Someone works on it, or it pays its way: stopping isn't what it needs
    if earns or not work.points:
        return "simplify"
    # What is paused already can only go on or go
    if f.stage == "paused" or (score >= RETIRE_AT and work.share >= 1):
        return "retire"
    return "pause"


def judge(f: Facts, now: datetime) -> Judged:
    parts = [judge_work(f, now), judge_money(f), judge_use(f), judge_upkeep(f)]
    if f.created_at is not None and now - f.created_at < NEW_FOR:
        return Judged("new", None, parts, f"Too new to judge: {plural(_days(now, f.created_at), 'day')} "
                                          f"old, and it takes {NEW_FOR.days}")
    judged = [p for p in parts if p.state == "judged"]
    known = sum(p.weight for p in judged)
    possible = sum(p.weight for p in parts if p.state != "left-out")
    work = parts[0]
    if work.state != "judged" or known < ENOUGH * possible:
        return Judged("too-little-data", None, parts, "Too little data to judge it: "
                      + " and ".join(p.id for p in parts if p.state == "unknown") + " unknown")
    score = round(100 * sum(p.points for p in judged) / known)
    verdict = _suggestion(score, work, f)
    counted = sorted((p for p in judged if p.points), key=lambda p: -p.points)
    if verdict in FLAGGED:
        summary = ". ".join(p.reason for p in counted)
    elif score >= FLAG_AT:
        summary = ("It is paused and was looked at lately, so it is left alone for now. Against it: "
                   + ". ".join(p.reason for p in counted))
    else:
        summary = "Nothing much speaks against it" + (
            f". Most of its score: {counted[0].reason}" if counted else "")
    return Judged(verdict, score, parts, summary)


def leading_count(text) -> int | None:
    """The count a service ingestor's fact begins with: 1234 of "1,234 (+20% on the 7 days
    before)". None for anything else."""
    found = re.match(r"(\d{1,3}(?:,\d{3})+|\d+)(?=$|\s)", text) if isinstance(text, str) else None
    return int(found[1].replace(",", "")) if found else None
