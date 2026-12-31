"""Oracle's kill score: which projects should be paused, simplified or retired, and why.

    .venv/bin/python -m src.kill_score          # every project, saves nothing
    .venv/bin/python -m src.kill_score GGD      # one
    .venv/bin/python -m src.kill_score --save   # what the daily job does, now

The rules are in src/kill_rules.py; this reads what they go by from what APEX already stores
(nothing is called, no model is asked), for GET /api/kill-scores, the Reports page and the daily
kill-scores job. Parked and retired projects are left out: that is decided.

The job makes one finding (type kill-score) for each project that is flagged, and keeps it up to
date; it is marked quiet when the project isn't flagged any more. It only suggests: nothing here
changes a project. A finding Hunter answered (rejected or done) is his decision for ASK_AGAIN days;
after that a project that is still flagged gets a new one.
"""
import argparse
import asyncio
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import Text, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.routers.integrations import feed_from_row, github_status
from src.db.models import (
    ChangeRequest, ClaudeLogMessage, Decision, Event, Handoff, IncomeRecord, IncomeSource, KnownIssue,
    Note, Project, ProjectStage, Recommendation, RepoActivity, ServiceRead, Task,
)
from src.db.session import AsyncSessionLocal
from src.findings_ingest.sources import REF_PREFIX, Draft
from src.findings_ingest.store import ref_of, take_turns
from src.findings_ingest.store import save as save_findings
from src.kill_rules import (
    BEFORE_CODE, FLAGGED, INCOME_DAYS, RETIRE_AT, WEIGHTS, Facts, Judged, Problem, judge, leading_count,
)
from src.ledger.load import load_register
from src.ledger.register import MONTH_DAYS, ProjectLedger, amount
from src.ledger.sync import accounts as income_accounts
from src.ledger.totals import INCOME_FRESH
from src.scribe.handoff import one_line
from src.scribe.store import AUTO_TOOL, zone
from src.service_ingest.run import SOURCES
from src.service_ingest.run import targets as service_targets

# Decided already: no score, and an open finding says nothing any more
DECIDED = (ProjectStage.parked.value, ProjectStage.retired.value)
TYPE = "kill-score"
SOURCE = "oracle"
FAMILY = f"{SOURCE} {TYPE} "  # and the day its finding was made
ASK_AGAIN = timedelta(days=90)
CLOSED = ("rejected", "done")
ISSUE_CLOSED = ("resolved", "wont-fix")
URGENT = ("critical", "high")
HOSTS = ("railway", "render", "supabase")  # of the service ingestors' sources, those that can be down
TASKS_BACK = timedelta(days=90)
TITLE_CHARS = 120

SUGGESTED = {
    "retire": ("Consider retiring {}", "set its stage to retired on its page, and cancel what it costs"),
    "pause": ("Consider pausing {}", "set its stage to paused on its page (or parked, to keep its tasks "
                                     "and findings out of sight)"),
    "simplify": ("Consider simplifying {}", "cut what it costs or what needs upkeep: drop a service or "
                                            "a feature"),
}


@dataclass
class Scored:
    project: Project
    judged: Judged
    # Its newest kill-score finding, if there is one
    finding: Recommendation | None = None

    def answered_at(self, now: datetime) -> datetime | None:
        """When Hunter answered its finding, while that still counts."""
        if self.finding is None or self.finding.status not in CLOSED:
            return None
        at = self.finding.reviewed_at or self.finding.updated_at
        return at if at is not None and now - at < ASK_AGAIN else None


@dataclass
class Scores:
    at: datetime
    projects: list[Scored] = field(default_factory=list)
    decided: list[Project] = field(default_factory=list)  # parked or retired


def _bot(author: str | None) -> bool:
    return bool(author) and author.endswith("[bot]")


# ── Reading ───────────────────────────────────────────────────────

async def _signs(db: AsyncSession, ids: list, now: datetime) -> dict:
    """The newest of each kind of work APEX itself keeps, by project: [(when, what)]. Not what APEX
    does on its own, like its automatic handoffs."""
    kinds = (
        ("a task finished", Task, Task.completed_at, Task.status == "done"),
        ("a task added", Task, Task.created_at, None),
        ("a Forge request", ChangeRequest, ChangeRequest.created_at, None),
        ("a note", Note, Note.created_at, None),
        ("a decision", Decision, Decision.created_at, None),
        ("a handoff", Handoff, Handoff.created_at, Handoff.session_tool.is_distinct_from(AUTO_TOOL)),
        # Not the Forge worker's (origin_of in src/ledger/claude_tokens.py): what was asked of it counts
        # from its request, not from when it got to it
        ("a Claude Code session", ClaudeLogMessage, ClaudeLogMessage.at,
         ClaudeLogMessage.origin != "worker"),
        # A decision too: one that was just paused starts afresh (src/api/routers/projects.py)
        ("its stage set", Event, Event.created_at,
         and_(Event.kind == "project.updated", Event.payload["fields"].contains(["stage"]))),
    )
    signs = defaultdict(list)
    for what, model, when, only in kinds:
        query = (select(model.project_id, func.max(when))
                 .where(model.project_id.in_(ids), when <= now).group_by(model.project_id))
        for project_id, newest in await db.execute(query if only is None else query.where(only)):
            signs[project_id].append((newest, what))
    return signs


def _on_github(project: Project, row: RepoActivity | None,
               now: datetime) -> tuple[list, list, str | None, bool]:
    """(signs of work, what may or may not be one, why newer ones may be missing, whether its checks
    fail)."""
    gh = github_status(project, row, now)
    if gh.state == "not_set":
        return [], [], None if project.stage in BEFORE_CODE else "no GitHub repo is set for it", False
    if gh.state == "unsupported":
        return [], [], "its repo isn't on GitHub", False
    signs, maybe, unseen = [], [], None
    if gh.state == "waiting":
        unseen = "its GitHub repo hasn't been read yet"
    elif gh.state != "ok":
        unseen = "its GitHub repo couldn't be read lately"
    commit = gh.last_commit
    if commit and commit.at:
        if _bot(commit.author):  # only the newest one is kept, so when a person last did isn't known
            maybe.append((min(commit.at, now), "a bot's commit on the main branch"))
        else:
            signs.append((min(commit.at, now), "a commit on the main branch"))
    # GitHub's time of a pull request also moves when a bot comments on it
    pulls = [pr.updated_at for pr in gh.open_prs if pr.updated_at and not _bot(pr.author)]
    if pulls:
        maybe.append((min(max(pulls), now), "a change or a comment on an open pull request"))
    # As last read, however long ago: a read that fails since puts nothing right
    return signs, maybe, unseen, gh.ci == "failure"


async def _income(db: AsyncSession, projects: list[Project], now: datetime) -> dict:
    """{project id: (US dollars a month or None, where from, why some may be missing)}."""
    since = now - timedelta(days=INCOME_DAYS)
    ids = {p.key: p.id for p in projects if p.key}
    needed = defaultdict(set)
    for account in income_accounts():
        keys = [account.account] if account.products is None else account.products.values()
        for key in keys:
            if key in ids:
                needed[ids[key]].add((account.source, account.account))
    # Read up to now, and back to the start of the window
    whole = {(s.source, s.account) for s in await db.scalars(select(IncomeSource))
             if s.read_through is not None and s.read_through >= now - INCOME_FRESH
             and (s.backfilled_at is not None
                  or (s.backfill_until is not None and s.backfill_until <= since))}
    dollars, lately = IncomeRecord.currency == "usd", IncomeRecord.occurred_at >= since
    # Gumroad doesn't say how much of such a sale went back, so only what is sure is added up
    partly = IncomeRecord.partly_refunded
    minor, foreign, earned = defaultdict(int), set(), {}  # earned: since when, in US dollars
    in_part = set()
    for project_id, source, account, net, first, others, unsure, recent in await db.execute(
            select(IncomeRecord.project_id, IncomeRecord.source, IncomeRecord.account,
                   func.coalesce(func.sum(IncomeRecord.net_minor).filter(dollars, lately, ~partly), 0),
                   func.min(IncomeRecord.occurred_at).filter(dollars),
                   func.count().filter(~dollars, lately), func.count().filter(partly, lately),
                   func.count().filter(lately))
            .where(IncomeRecord.project_id.is_not(None))
            .group_by(IncomeRecord.project_id, IncomeRecord.source, IncomeRecord.account)):
        if first is not None:
            earned[project_id] = min(first, earned.get(project_id, first))
        minor[project_id] += int(net)
        if others:
            foreign.add(project_id)
        if unsure:
            in_part.add(project_id)
        if recent:  # one whose key was taken out since may have had more sales
            needed[project_id].add((source, account))
    found = {}
    for project in projects:
        read = needed.get(project.id)
        # A project of 45 days has had 45 days to earn in, unless it sold before APEX knew it. Not
        # under a month: a first good day would count thirtyfold
        began = [at for at in (project.created_at, earned.get(project.id)) if at is not None]
        days = min(INCOME_DAYS, max(MONTH_DAYS, (now - min(began)).days)) if began else INCOME_DAYS
        monthly = minor[project.id] / 100 * MONTH_DAYS / days
        unseen = None
        if project.id in foreign:
            unseen = "some of its income isn't in US dollars"
        elif project.id in in_part:
            unseen = "part of a sale was paid back, and Gumroad doesn't say how much"
        elif project.id in earned and not read:
            unseen = "no key for its income is set any more"
        elif read and not read <= whole:
            unseen = f"Ledger hasn't read all of the last {INCOME_DAYS} days"
        # What the documents say is Ledger's own figure of 30 days once it has read any income in US
        # dollars (src/ledger/totals.py). Before that it is what somebody wrote, for what Ledger has no key
        # for, such as affiliate links
        written = 0.0 if project.id in earned else amount(project.monthly_revenue_usd) or 0.0
        if written > 0:
            found[project.id] = (written, "as written in its documents", unseen)
        elif read or project.id in earned:
            found[project.id] = (monthly, f"the average of the last {days} days", unseen)
        else:
            found[project.id] = (None, "", None)
    return found


def _costs(ledger: ProjectLedger | None) -> dict:
    if ledger is None or not ledger.recorded:
        return {"cost_unknown": "none are recorded"}
    if ledger.unknown:
        return {"cost_unknown": "one has no figure yet" if ledger.unknown == 1
                else f"{ledger.unknown} have no figure yet"}
    costs = [(line.vendor.name, line.monthly_usd) for line in ledger.dependencies
             if line.dependency.status == "in-use" and line.monthly_usd]
    costs += [(name, usd) for name, usd in (("model calls", ledger.model_paid_usd),
                                            ("costs only its documents name", ledger.docs_usd))
              if usd >= 0.01]
    return {"cost_usd": round(ledger.total_usd, 2),
            "top_costs": sorted(costs, key=lambda cost: (-cost[1], cost[0]))}


def _count(rows: list[ServiceRead], listed: set[tuple[str, str]], source: str, label: str, none_as: str,
           now: datetime) -> int | None:
    """What a source counted in its 7 days, over all of the project's sites. None: one of them
    wasn't read lately, or there is none. listed: the (source, target) of every site the settings
    name for it: one that was never read has no row yet, and may be the busy one."""
    if any(target not in {row.target for row in rows if row.source == source}
           for named, target in listed if named == source):
        return None
    total = None
    for row in rows:
        if row.source != source:
            continue
        feed = feed_from_row(row, now)
        count = 0 if feed.status == none_as else next(
            (leading_count(fact.value) for fact in feed.facts if fact.label == label), None)
        if feed.state != "ok" or count is None:
            return None
        total = (total or 0) + count
    return total


async def _problems(db: AsyncSession, ids: list) -> dict:
    problems = defaultdict(list)
    for project_id, severity, title in await db.execute(
            select(Recommendation.project_id, Recommendation.severity, Recommendation.title)
            .where(Recommendation.project_id.in_(ids), Recommendation.severity.in_(URGENT),
                   Recommendation.type != TYPE,  # its own finding is no reason for itself
                   or_(Recommendation.status.is_(None), Recommendation.status.not_in(CLOSED)))
            .order_by(Recommendation.created_at.desc(), Recommendation.id)):
        problems[project_id].append(Problem(severity, one_line(title, TITLE_CHARS)))
    for project_id, severity, said in await db.execute(
            select(KnownIssue.project_id, KnownIssue.severity, KnownIssue.description)
            .where(KnownIssue.project_id.in_(ids), KnownIssue.severity.in_(URGENT),
                   or_(KnownIssue.fix_status.is_(None), KnownIssue.fix_status.not_in(ISSUE_CLOSED)))
            .order_by(KnownIssue.created_at.desc(), KnownIssue.id)):
        problems[project_id].append(Problem(severity, one_line(said, TITLE_CHARS)))
    return problems


async def _findings(db: AsyncSession, ids: list, hold: bool = False) -> dict:
    """Each project's newest kill-score finding that this module made. An open one counts before a
    closed one: it is the one that is kept up to date. hold: locked until the commit."""
    query = (
        select(Recommendation)
        .where(Recommendation.project_id.in_(ids), Recommendation.type == TYPE,
               func.array_to_string(Recommendation.supporting_signals, "\n", type_=Text)
               .contains(REF_PREFIX + FAMILY, autoescape=True))
        .order_by(Recommendation.status.in_(CLOSED).is_(True), Recommendation.created_at.desc(),
                  Recommendation.id))
    found = {}
    for finding in await db.scalars(query.with_for_update() if hold else query):
        found.setdefault(finding.project_id, finding)
    return found


async def score_all(db: AsyncSession, now: datetime | None = None) -> Scores:
    """Every live project's score, flagged ones first and the highest score first. Only reads; the
    caller sets the transaction's isolation if it wants one snapshot."""
    now = now or datetime.now(timezone.utc)
    everyone = list(await db.scalars(select(Project).where(Project.deleted_at.is_(None))
                                     .order_by(Project.key.is_(None), Project.key, Project.name,
                                               Project.id)))
    projects = [p for p in everyone if p.stage not in DECIDED]
    scores = Scores(now, decided=[p for p in everyone if p.stage in DECIDED])
    if not projects:
        return scores
    ids = [p.id for p in projects]
    signs = await _signs(db, ids, now)
    repos = {row.project_id: row for row in await db.scalars(
        select(RepoActivity).where(RepoActivity.project_id.in_(ids)))}
    tasks = {row[0]: row[1:] for row in await db.execute(
        select(Task.project_id,
               func.count().filter(or_(Task.status.is_(None), Task.status.not_in(("done", "cancelled")))),
               func.count().filter(Task.status == "done", Task.completed_at >= now - TASKS_BACK))
        .where(Task.project_id.in_(ids)).group_by(Task.project_id))}
    ledgers = {pl.project.id: pl for pl in (await load_register(db, now, MONTH_DAYS)).projects}
    income = await _income(db, projects, now)
    services = defaultdict(list)
    for row in await db.scalars(select(ServiceRead).where(ServiceRead.project_id.in_(ids))
                                .order_by(ServiceRead.source, ServiceRead.target)):
        services[row.project_id].append(row)
    listed = defaultdict(set)
    for target in service_targets():
        listed[target.project_key].add((target.source, target.target))
    problems = await _problems(db, ids)
    findings = await _findings(db, ids)

    for project in projects:
        on_github, maybe, unseen, ci_failing = _on_github(project, repos.get(project.id), now)
        created = [(min(project.created_at, now), "the project was created")] if project.created_at else []
        open_tasks, finished_tasks = tasks.get(project.id, (0, 0))
        income_usd, income_from, income_unseen = income[project.id]
        # The evidence names the day it was here
        dated = [[(at.astimezone(zone()), what) for at, what in found]
                 for found in (on_github + signs.get(project.id, []) + created, maybe)]
        rows = services[project.id]
        read_well = {(row.source, row.target) for row in rows if feed_from_row(row, now).state == "ok"}
        # One that was never read has no row yet, only its place in the settings
        hosted = {(source, target) for source, target in
                  listed[project.key] | {(row.source, row.target) for row in rows} if source in HOSTS}
        facts = Facts(
            type=project.type, stage=project.stage, created_at=project.created_at,
            has_live_url=bool((project.live_url or "").strip()),
            signs=dated[0], maybe=dated[1], work_unseen=unseen,
            open_tasks=open_tasks, finished_tasks=finished_tasks,
            **_costs(ledgers.get(project.id)),
            income_usd=income_usd, income_from=income_from, income_unseen=income_unseen,
            visitors=_count(rows, listed[project.key], "ga4", "Users", "no visits", now),
            search_clicks=_count(rows, listed[project.key], "search_console", "Clicks", "no data", now),
            problems=problems.get(project.id, []), ci_failing=ci_failing,
            # As last read, like the checks
            down=[one_line(row.name or row.source, 60) for row in rows if row.health == "bad"],
            not_read=sorted({SOURCES.get(source, source) for source, _ in hosted - read_well}))
        scores.projects.append(Scored(project, judge(facts, now), findings.get(project.id)))
    scores.projects.sort(key=lambda s: (s.judged.verdict not in FLAGGED, s.judged.score is None,
                                        -(s.judged.score or 0)))  # stable: by key within a score
    return scores


# ── Findings ──────────────────────────────────────────────────────

def draft_of(scored: Scored, now: datetime) -> Draft | None:
    """The finding there should be about a project: None if it isn't flagged, if Hunter has answered
    it lately, or if the project has no key to find it by."""
    judged, project = scored.judged, scored.project
    if judged.verdict not in FLAGGED or not project.key or scored.answered_at(now):
        return None
    finding = scored.finding
    still_open = finding is not None and finding.status not in CLOSED
    ref = ref_of(finding.supporting_signals) if still_open else f"{FAMILY}{now:%Y-%m-%d}"
    signals = []
    for part in judged.parts:
        if part.state == "left-out":
            continue
        points = (f"{part.points:g} of {part.weight} points" if part.state == "judged" else "not known")
        signals += [f"{part.id.capitalize()}, {points}: {part.reason}", *part.evidence]
    title, action = SUGGESTED[judged.verdict]
    return Draft(
        source=SOURCE, project_key=project.key, ref=ref, family=FAMILY, type=TYPE,
        # Never high: that would make the project's health worse, and the score with it
        severity="low" if judged.verdict == "simplify" else "medium",
        title=f"{title.format(project.name)}: kill score {judged.score} of 100",
        rationale=f"{judged.summary}. 0 means keep going, 100 is the strongest case for stopping.",
        signals=signals,
        suggested_action=f"If you agree, {action}. APEX changes nothing by itself. To keep it as it is, "
                         f"reject this: it isn't brought up again for {ASK_AGAIN.days} days.",
        expected_benefit="Time and money go to the projects that are worth them")


async def save(session_factory=AsyncSessionLocal, now: datetime | None = None) -> tuple[Scores, dict]:
    """Scores every project and writes the findings. Returns the scores and store.save's counts."""
    async with session_factory() as db:
        scores = await score_all(db, now)
    # With too little data nothing is known to be better: an open finding stays as it is
    settled = [p.key for p in scores.decided if p.key] + [
        s.project.key for s in scores.projects if s.project.key and s.judged.verdict in ("keep", "new")]
    async with session_factory() as db:
        # The findings once more, held until they are saved: Hunter may have answered one since
        await take_turns(db)
        findings = await _findings(db, [s.project.id for s in scores.projects], hold=True)
        for scored in scores.projects:
            scored.finding = findings.get(scored.project.id)
        drafts = [draft for s in scores.projects if (draft := draft_of(s, scores.at))]
        counts = await save_findings(db, drafts, scores.at, covered=[(key, FAMILY) for key in settled],
                                     made_by=TYPE)
    return scores, counts


async def run_job() -> None:
    await save()


# ── By hand ───────────────────────────────────────────────────────

def lines_of(scored: Scored, now: datetime) -> list[str]:
    judged = scored.judged
    name = scored.project.key or scored.project.apex_id
    score = f"{judged.score} of 100, " if judged.score is not None else ""
    lines = [f"{name}: {score}{judged.verdict.replace('-', ' ')}. {judged.summary}"]
    for part in judged.parts:
        points = {"judged": f"{part.points:g}/{part.weight}", "unknown": "?"}.get(part.state, "-")
        lines.append(f"  {part.id:<7} {points:>7}  {part.reason}")
        lines += [f"{'':<18} {said}" for said in part.evidence]
    if judged.missing:
        lines.append(f"  To judge it, APEX lacks {'; '.join(judged.missing)}")
    if at := scored.answered_at(now):
        lines.append(f"  You answered its finding on {at.astimezone(zone()):%Y-%m-%d} "
                     f"({scored.finding.status})")
    return lines


async def _main(key: str | None, write: bool) -> int:
    counts = None
    if write:
        scores, counts = await save()
    else:
        async with AsyncSessionLocal() as db:
            scores = await score_all(db)
    chosen = [s for s in scores.projects if key is None or s.project.key == key.upper()]
    for scored in chosen:
        print("\n".join(lines_of(scored, scores.at)))
    if key and not chosen:
        print(f"There is no project {key.upper()} to score")
        return 1
    if key is None and scores.decided:
        print("Not scored, parked or retired: "
              + ", ".join(p.key or p.apex_id for p in scores.decided))
    if counts:
        print(f"Findings: {counts['made']} made, {counts['updated']} updated, "
              f"{counts['quieted']} marked quiet")
    else:
        print("Nothing was saved.")
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m src.kill_score",
        description="Which projects should be paused, simplified or retired: 0 (keep) to 100. The "
                    f"parts are {', '.join(f'{name} {weight}' for name, weight in WEIGHTS.items())}; "
                    f"retiring is suggested from {RETIRE_AT}.")
    parser.add_argument("key", nargs="?", help="a project's key, such as GGD. None: every one")
    parser.add_argument("--save", action="store_true",
                        help="also make the findings of every project, as the daily job does")
    args = parser.parse_args(argv)
    return asyncio.run(_main(args.key, args.save))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
