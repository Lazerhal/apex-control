"""Oracle's prototype scorecard: how each new build turned out, on five lines.

    .venv/bin/python -m src.prototype_score               # every new build; saves nothing
    .venv/bin/python -m src.prototype_score GGD           # one project, new or not
    .venv/bin/python -m src.prototype_score GGD --words   # the same, worded by the local model
    .venv/bin/python -m src.prototype_score --save        # what the hourly job does, now

The rules are in src/prototype_rules.py; this reads what they go by from what APEX already stores,
for GET /api/prototype-scores and the Projects page. A new build is a project whose main branch, as its
checkout on this PC last got it from GitHub, had its first commit at most NEW_DAYS days ago. Not the day
it came into APEX: a project may be years old by then.

The hourly prototype-scores job reads each project's main branch with git (nothing is fetched, no file
is opened), and has the local model on this PC (never an outside one) put a new build's result into two
sentences, once for each result. The score is there without them. Nothing here changes a project; what
is kept is in projects.metadata["prototype"]:

- first, commit, code, tests, looked: the first commit's day, the commit looked at, its number of code
  and test files, and the day of that look. source: the branch and the checkout they are from.
  refused: why the last look failed; the rest is from before, unless it is of another branch or checkout
- waiting, live: the last day APEX saw it before it was live, and the first day it saw it live. missed:
  true when it was live before anybody looked, so that day isn't known and never will be. The day of one
  that leaves live within TAKEN_BACK is forgotten: that was a mistake
- own: {line: {"value", "reason", "at"}}, what Hunter set: it always counts
- words: {"basis", "went_well", "holds_back", "tries"}, the model's sentences and what they were made from.
  They are shown only while the facts are still those
"""
import argparse
import asyncio
import logging
import re
import sys
import uuid
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import cast, func, or_, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.routers.integrations import feed_from_row, github_status
from src.config import get_settings
from src.daily_rules import SOURCE as DAILY
from src.db.models import (
    DocSyncState, IncomeRecord, IncomeSource, KnownIssue, Project, ProjectExtContentEngine,
    ProjectExtProductTool, ProjectExtSaas, ProjectStage, Recommendation, RepoActivity, ReusableAsset,
    Service, ServiceRead,
)
from src.db.session import AsyncSessionLocal
from src.findings_ingest.store import ref_of
from src.friction import ref_for
from src.ledger.load import load_register
from src.ledger.register import MONTH_DAYS, ProjectLedger, amount, owner
from src.ledger.sync import accounts as income_accounts
from src.ledger.totals import INCOME_FRESH
from src.prototype_rules import (
    BY_ID, NEW_DAYS, Card, Facts, Problem, basis, complete, fitting, judge, prompt, read_words, text_of,
    value_of,
)
from src.prototype_rules import SYSTEM as WORDING
from src.reuse import check as reuse
from src.reuse.patterns import BY_ID as PATTERN_ENTRIES
from src.reuse.patterns import PATTERNS
from src.scribe import doc_memory
from src.scribe.context_pack import (
    OTHER_FOLDERS, OUTLINE, TEST_FILE, TEST_FOLDERS, PackRefused, _is_code, head, rule_for, tree,
)
from src.scribe.handoff import GitFailed, _git as git, one_line
from src.scribe.store import zone
from src.service_ingest.run import SOURCES
from src.service_ingest.run import targets as service_targets

logger = logging.getLogger(__name__)

KEY = "prototype"  # in projects.metadata
TASK = "prototype.words"  # in model_runs
# Out of sight, or nothing built: no scorecard
NOT_A_BUILD = (ProjectStage.parked.value, ProjectStage.retired.value, ProjectStage.idea.value)
CLOSED = ("rejected", "done")
ISSUE_CLOSED = ("resolved", "wont-fix")
URGENT = ("critical", "high")
# Findings that say nothing about how well it works: money, visitors, ideas, and its documents, which
# count under maintainability
NOT_QUALITY = ("cost-reduction", "traffic-opportunity", "monetisation", "reuse-suggestion", "experiment",
               "kill-score", "doc-fix")
HOSTS = ("railway", "render", "supabase")  # of the service ingestors' sources, those that can be down
TITLE_CHARS = 120
GPU_WAIT_SECONDS = 60
ANSWER_TOKENS = 300
MAX_TRIES = 3  # answers about one result that can't be used, before it stays without words
# A project seen before it was live, and live at most this long after, went live that day. After a longer
# gap (the PC was off) nobody saw when
LIVE_GAP = timedelta(days=2)
# One that leaves live again within this long was set live by mistake: that day is forgotten
TAKEN_BACK = timedelta(days=3)
PER_ROUND = 5  # builds the model is asked about in one run


# ── What is kept ──────────────────────────────────────────────────

def _day(value) -> date | None:
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def _number(value) -> int | None:
    return value if type(value) is int and value >= 0 else None


@dataclass
class Memory:
    """projects.metadata["prototype"], as this file writes it. Anything else in it is left out: the page
    must not stop at a value someone changed by hand."""
    first: date | None = None
    commit: str | None = None
    code: int | None = None
    tests: int | None = None
    looked: date | None = None
    source: str | None = None
    refused: str | None = None
    waiting: date | None = None
    live: date | None = None
    missed: bool = False
    own: dict[str, dict] = field(default_factory=dict)
    words: dict = field(default_factory=dict)

    @classmethod
    def of(cls, metadata) -> "Memory":
        kept = metadata.get(KEY) if isinstance(metadata, dict) else None
        if not isinstance(kept, dict):
            return cls()
        own = kept["own"] if isinstance(kept.get("own"), dict) else {}
        words = kept["words"] if isinstance(kept.get("words"), dict) else {}
        return cls(
            _day(kept.get("first")), text_of(kept.get("commit")) or None, _number(kept.get("code")),
            _number(kept.get("tests")), _day(kept.get("looked")), text_of(kept.get("source")) or None,
            text_of(kept.get("refused")) or None, _day(kept.get("waiting")), _day(kept.get("live")), kept.get("missed") is True,
            {line: {"value": value_of(mine["value"]), "reason": text_of(mine.get("reason")),
                    "at": text_of(mine.get("at"))}
             for line, mine in own.items()
             if line in BY_ID and isinstance(mine, dict) and value_of(mine.get("value")) is not None},
            words)

    def stored(self) -> dict:
        def day(value: date | None) -> str | None:
            return value.isoformat() if value else None
        return {"first": day(self.first), "commit": self.commit, "code": self.code, "tests": self.tests,
                "looked": day(self.looked), "source": self.source, "refused": self.refused, "waiting": day(self.waiting),
                "live": day(self.live), "missed": self.missed, "own": self.own, "words": self.words}


async def _change(session_factory, project_id: uuid.UUID, change) -> Memory | None:
    """Changes what is kept of a project: change(project, memory) on what is there now, with the row
    locked as everything else that writes this column locks it. None: there is no such project."""
    async with session_factory() as session:
        project = await session.scalar(
            select(Project).where(Project.id == project_id, Project.deleted_at.is_(None))
            .with_for_update(key_share=True))
        if project is None:
            return None
        memory = Memory.of(project.metadata_)
        change(project, memory)
        kept = project.metadata_ if isinstance(project.metadata_, dict) else {}
        if kept.get(KEY) != memory.stored():
            await session.execute(
                update(Project).where(Project.id == project_id)
                # Not a change to the project, so its updated_at stays
                .values(metadata_=cast({**kept, KEY: memory.stored()}, JSONB), updated_at=Project.updated_at)
                .execution_options(synchronize_session=False))
        await session.commit()
        return memory


async def set_own(project_id: uuid.UUID, line: str, value: int, reason: str,
                  session_factory=AsyncSessionLocal) -> bool:
    """Hunter's own value for a line. False: there is no such project."""
    def change(_, memory: Memory) -> None:
        memory.own = {**memory.own, line: {"value": value, "reason": text_of(reason),
                                           "at": datetime.now(timezone.utc).isoformat()}}
    return await _change(session_factory, project_id, change) is not None


async def drop_own(project_id: uuid.UUID, line: str, session_factory=AsyncSessionLocal) -> bool:
    def change(_, memory: Memory) -> None:
        memory.own = {name: mine for name, mine in memory.own.items() if name != line}
    return await _change(session_factory, project_id, change) is not None


# ── A project's main branch ───────────────────────────────────────

@dataclass(frozen=True)
class Look:
    first: date | None = None
    commit: str | None = None
    code: int | None = None
    tests: int | None = None
    refused: str | None = None
    source: str | None = None  # source_of the project when it was looked at


# In a test folder, or named like a test, but none
NO_TEST_FOLDERS = frozenset(("fixtures", "testdata", "__snapshots__", "stories"))
# (test_utils.py is one: pytest runs every test_*.py)
NO_TEST = re.compile(r"(?!test_.*\.py$)(?:__init__|conftest|(?:.*[._-])?(?:setup|helpers?|utils?|stories))\.\w+$")


def _is_test(path: str) -> bool:
    *folders, name = path.lower().split("/")
    return (_is_code(name) and not (OTHER_FOLDERS | NO_TEST_FOLDERS) & set(folders)
            and bool(TEST_FOLDERS & set(folders) or TEST_FILE.match(name)) and not NO_TEST.match(name))


def _branch(project: Project) -> str:
    return project.primary_branch or "main"


async def look(project: Project, before: Memory) -> Look:
    """Reads a project's main branch. GitFailed when git gives no answer."""
    folder = Path(project.local_path).expanduser() if project.local_path else None
    if folder is None or not (folder / ".git").exists():
        return Look(refused="it has no checkout on this PC")
    branch = _branch(project)
    try:
        commit = await head(folder, branch)
    except PackRefused:
        return Look(refused=f"its checkout has no branch {branch}")
    if commit.sha == before.commit and before.first and before.code is not None and before.tests is not None:
        return Look(before.first, commit.sha, before.code, before.tests)
    if ((await git(folder, "rev-parse", "--is-shallow-repository")) or "").strip() != "false":
        # Where a shallow clone was cut off looks like a first commit
        return Look(refused="its checkout doesn't have the whole history")
    # Every commit without a parent: a repo that took in another one has more than one
    roots = await git(folder, "log", "--max-parents=0", "--no-show-signature", "--format=%ct", commit.sha, "--")
    times = [int(line) for line in (roots or "").split() if line.isdigit()]
    if not times:
        raise GitFailed("its first commit can't be read")
    blobs = [blob for blob in await tree(folder, commit.sha) if blob.regular]
    return Look(datetime.fromtimestamp(min(times), zone()).date(), commit.sha,
                sum(rule_for(blob.path)[1] == OUTLINE for blob in blobs),
                sum(_is_test(blob.path) for blob in blobs))


def launched(project: Project) -> bool:
    return project.stage == ProjectStage.live.value or (
        project.stage == ProjectStage.paused.value and bool((project.live_url or "").strip()))


def source_of(project: Project) -> str:
    """The branch and the checkout that a look reads; "main in " without a checkout."""
    return text_of(f"{_branch(project)} in {project.local_path or ''}")


def _remember(seen: Look, today: date):
    def change(project: Project, memory: Memory) -> None:
        source = source_of(project)
        if seen.source not in (None, source):
            pass  # its branch or checkout was changed during the look: the next one reads the new one
        elif not seen.refused:
            memory.first, memory.commit = seen.first, seen.commit
            memory.code, memory.tests, memory.looked, memory.source = seen.code, seen.tests, today, source
            memory.refused = None
        else:
            memory.refused = seen.refused
            # What another branch or checkout had says nothing about this one. Without a checkout now, what
            # the last one had of the same branch stays
            if memory.source and source != memory.source and (
                    project.local_path or not memory.source.startswith(source)):
                memory.first = memory.commit = memory.code = memory.tests = memory.looked = memory.source = None
        if project.stage != ProjectStage.live.value:
            # A paused one with an address may have been live: that says nothing about when
            if not launched(project):
                memory.waiting = today
                # Pausing doesn't take it back: it was live
                if (memory.live and today - memory.live <= TAKEN_BACK
                        and project.stage != ProjectStage.paused.value):
                    memory.live = None
        elif memory.live is None and not memory.missed:
            # Only when APEX saw it just before that: else it may have been live for months
            if memory.waiting and today - memory.waiting <= LIVE_GAP:
                memory.live = today
            else:
                memory.missed = True
    return change


# ── The facts ─────────────────────────────────────────────────────

@dataclass
class Build:
    project: Project
    memory: Memory
    facts: Facts
    card: Card
    new: bool

    @property
    def days(self) -> int:
        return max((self.facts.today - self.facts.started).days, 0)

    @property
    def words(self) -> dict[str, str]:
        """The model's sentences, while the facts they were made from are still the card's."""
        kept = self.memory.words
        return fitting(kept, self.card) if kept.get("basis") == basis(self.card) else {}


@dataclass
class Builds:
    at: datetime
    builds: list[Build] = field(default_factory=list)  # the newest first
    # (project, why) of those that may be new, which APEX can't tell
    unsure: list[tuple[Project, str]] = field(default_factory=list)


async def _reads_whole(db: AsyncSession, now: datetime) -> set[tuple[str, str]]:
    """The income accounts read up to now, and back to the start of the last MONTH_DAYS days."""
    since = now - timedelta(days=MONTH_DAYS)
    return {(s.source, s.account) for s in await db.scalars(select(IncomeSource))
            if s.read_through is not None and s.read_through >= now - INCOME_FRESH
            and (s.backfilled_at is not None or (s.backfill_until is not None and s.backfill_until <= since))}


async def _income(db: AsyncSession, projects: list[Project], now: datetime) -> dict[uuid.UUID, dict]:
    """What each project earned in the last MONTH_DAYS days, as Facts takes it."""
    every, ids = [p.id for p in projects], {p.key: p.id for p in projects if p.key}
    needed = defaultdict(set)
    for account in income_accounts():
        for key in [account.account] if account.products is None else account.products.values():
            if key in ids:
                needed[ids[key]].add((account.source, account.account))
    whole, net, other, in_part = await _reads_whole(db, now), defaultdict(int), set(), set()
    earned = set(await db.scalars(select(IncomeRecord.project_id).distinct().where(
        IncomeRecord.project_id.in_(every))))
    for project_id, source, account, currency, minor, partly in await db.execute(
            select(IncomeRecord.project_id, IncomeRecord.source, IncomeRecord.account, IncomeRecord.currency,
                   func.sum(IncomeRecord.net_minor), func.bool_or(IncomeRecord.partly_refunded))
            .where(IncomeRecord.project_id.in_(every),
                   IncomeRecord.occurred_at >= now - timedelta(days=MONTH_DAYS))
            .group_by(IncomeRecord.project_id, IncomeRecord.source, IncomeRecord.account,
                      IncomeRecord.currency)):
        needed[project_id].add((source, account))  # also one whose key was taken out since
        if currency == "usd":
            net[project_id] += int(minor)
        else:
            other.add(project_id)
        if partly:
            in_part.add(project_id)
    found = {}
    for project in projects:
        accounts = needed.get(project.id)
        written = 0.0 if project.id in earned else amount(project.monthly_revenue_usd) or 0.0
        if project.id in other:
            found[project.id] = {"income_unseen": "some of its income isn't in US dollars"}
        elif project.id in in_part:
            found[project.id] = {"income_unseen": "part of a sale was paid back, and Gumroad doesn't say how much"}
        elif written > 0:
            # Once Ledger has read any, the documents have Ledger's own figure
            found[project.id] = {"income_usd": written, "income_from": "From its documents, not read by Ledger",
                                 "income_written": True}
        elif accounts and accounts <= whole:
            found[project.id] = {"income_usd": net[project.id] / 100, "income_from": "Net income that Ledger read"}
        elif accounts:
            found[project.id] = {"income_unseen": f"Ledger hasn't read all of the last {MONTH_DAYS} days"}
        elif project.id in earned:
            found[project.id] = {"income_unseen": "no key for its income is set any more"}
        else:
            found[project.id] = {}
    return found


def _money(ledger: ProjectLedger | None, documented: list[str], every_vendor: dict[str, str]) -> dict:
    """What it costs, and the outside services it needs: Ledger's vendors, and those its documents name
    (documented) that aren't one of the vendors. every_vendor: the status of all of Ledger's vendors by
    name, for a documented name is the vendor's that fits it best, whichever project uses that one. What
    was cancelled there isn't needed any more, also when the documents still name it."""
    used = [line.vendor for line in ledger.dependencies if line.dependency.status == "in-use"] if ledger else []
    vendors = [vendor.name for vendor in used if vendor.status != "cancelled"]
    services = {name.strip().casefold(): one_line(name, 60) for name in documented
                if (vendor := owner(name, every_vendor)) not in vendors
                and every_vendor.get(vendor) != "cancelled"}
    services |= {name.strip().casefold(): one_line(name, 60) for name in vendors}
    known = ledger is not None and ledger.recorded and not ledger.unknown
    return {"cost_usd": round(ledger.total_usd, 2) if known else None,
            # None: nothing is recorded. With all of it cancelled it needs none, and that is known
            "services": sorted(services.values(), key=str.casefold) if services or used or documented else None}


def _is_free(row: dict) -> bool:
    """A plan nobody pays for, by the schema's pricing-tier (src/scribe/APEX_MARKDOWN_SCHEMA.md)."""
    price = row.get("price_usd")
    return row.get("billing_period") == "free" or (isinstance(price, (int, float)) and price == 0)


def _ways_to_earn(value) -> list[str]:
    """What a list in the documents says: plain texts, or rows that go by a name."""
    said = []
    for item in value if isinstance(value, list) else ():
        if isinstance(item, dict):
            item = None if _is_free(item) else next(
                (item[name] for name in ("name", "source", "network", "tier", "plan")
                 if isinstance(item.get(name), str)), None)
        if isinstance(item, str) and item.strip():
            said.append(one_line(item, 80))
    return said


async def _planned_income(db: AsyncSession, ids: list) -> dict[uuid.UUID, list[str]]:
    """The ways to earn that each project's documents name."""
    found = defaultdict(list)
    for column in (ProjectExtProductTool.monetisation_options, ProjectExtContentEngine.monetisation_sources,
                   ProjectExtSaas.pricing_model, ProjectExtSaas.affiliate_setup):
        for project_id, value in await db.execute(
                select(column.class_.project_id, column).where(column.class_.project_id.in_(ids))):
            found[project_id] += _ways_to_earn(value)
    return found


async def _problems(db: AsyncSession, ids: list) -> dict[uuid.UUID, list[Problem]]:
    issues = list(await db.execute(
        select(KnownIssue.id, KnownIssue.project_id, KnownIssue.severity, KnownIssue.description)
        .where(KnownIssue.project_id.in_(ids), KnownIssue.severity.in_(URGENT),
               or_(KnownIssue.fix_status.is_(None), KnownIssue.fix_status.not_in(ISSUE_CLOSED)))
        .order_by(KnownIssue.created_at.desc(), KnownIssue.id)))
    # What the daily findings say of a part that is down, a failing check or one of these issues counts
    # already, from where they have it themselves
    again = (*(f"{DAILY} {rule} " for rule in ("down", "ci")),
             *(f"{DAILY} friction {ref_for('issue', (str(issue.id),))} " for issue in issues))
    problems = defaultdict(list)
    for project_id, severity, title, signals in await db.execute(
            select(Recommendation.project_id, Recommendation.severity, Recommendation.title,
                   Recommendation.supporting_signals)
            .where(Recommendation.project_id.in_(ids), Recommendation.severity.in_(URGENT),
                   Recommendation.type.not_in(NOT_QUALITY),
                   or_(Recommendation.status.is_(None), Recommendation.status.not_in(CLOSED)))
            .order_by(Recommendation.created_at.desc(), Recommendation.id)):
        if not (ref_of(signals) or "").startswith(again):
            problems[project_id].append(Problem(severity, one_line(title, TITLE_CHARS)))
    for _, project_id, severity, said in issues:
        problems[project_id].append(Problem(severity, one_line(said, TITLE_CHARS)))
    return problems


def _checks(project: Project, row: RepoActivity | None, now: datetime) -> dict:
    """How the checks on its main branch stand, as last read lately."""
    github = github_status(project, row, now)
    why = {"not_set": "no GitHub repo is set for it", "unsupported": "its repo isn't on GitHub",
           "waiting": "its GitHub repo hasn't been read yet"}.get(github.state)
    if why is None and github.state != "ok":
        why = "its GitHub repo couldn't be read lately"
    return {"ci_unseen": why} if why else {"ci": github.ci}


def _patterns(everyone: list[Project]) -> dict[uuid.UUID, dict | None]:
    """For each project the known patterns in its code, with the other projects that have each."""
    memories = {p.id: reuse.memory_of(p) for p in everyone}
    names = {p.id: p.key or p.name for p in everyone}
    return {project_id: None if memory.commit is None else {
        pattern.slug: (pattern.name, [names[other] for other, theirs in memories.items()
                                      if other != project_id and pattern.slug in theirs.found])
        for pattern in PATTERNS if pattern.slug in memory.found} for project_id, memory in memories.items()}


async def _facts(db: AsyncSession, wanted: list[tuple[Project, Memory]], everyone: list[Project],
                 now: datetime) -> dict[uuid.UUID, Facts]:
    projects = [project for project, _ in wanted]
    ids = [p.id for p in projects]
    today = now.astimezone(zone()).date()
    gone = {p.id: reuse.memory_of(p).missing for p in everyone}  # registry entries whose path isn't there
    repos = {row.project_id: row for row in await db.scalars(
        select(RepoActivity).where(RepoActivity.project_id.in_(ids)))}
    register = await load_register(db, now, MONTH_DAYS)
    ledgers = {pl.project.id: pl for pl in register.projects}
    vendors = {row.vendor.name: row.vendor.status for row in register.vendors}
    income, planned = await _income(db, projects, now), await _planned_income(db, ids)
    problems, patterns = await _problems(db, ids), _patterns(everyone)
    scored = set(await db.scalars(select(DocSyncState.project_id).where(
        DocSyncState.project_id.in_(ids), DocSyncState.last_sync_check.is_not(None))))
    documented = defaultdict(list)
    for project_id, name in await db.execute(
            select(Service.project_id, Service.name).where(
                Service.project_id.in_(ids), or_(Service.status.is_(None), Service.status == "active"))
            .order_by(Service.name, Service.id)):
        documented[project_id].append(name)
    down, not_read = defaultdict(list), defaultdict(list)
    # Those the settings name and that have no row were never read
    keys = {p.key: p.id for p in projects if p.key}
    unread = {(keys[t.project_key], t.source, t.target) for t in service_targets()
              if t.source in HOSTS and t.project_key in keys}
    for row in await db.scalars(select(ServiceRead).where(
            ServiceRead.project_id.in_(ids), ServiceRead.source.in_(HOSTS))
            .order_by(ServiceRead.source, ServiceRead.target)):
        unread.discard((row.project_id, row.source, row.target))
        feed, name = feed_from_row(row, now), one_line(row.name or row.source, 60)
        # A read that failed keeps what the last good one said, however long ago that was. And a good read
        # may say nothing about it, as with no deployment
        if feed.state != "ok" or feed.health == "unknown":
            not_read[row.project_id].append(name)
        elif feed.health == "bad":
            down[row.project_id].append(name)
    for project_id, source, _ in sorted(unread, key=str):
        not_read[project_id].append(SOURCES[source])
    gives, uses = defaultdict(list), defaultdict(list)
    for asset in await db.scalars(select(ReusableAsset).order_by(ReusableAsset.name)):
        if str(asset.id) not in gone.get(asset.source_project_id, ()):
            gives[asset.source_project_id].append(one_line(asset.name, 80))
        # Those that have it: only a part that another live project has too is shared
        having = {asset.source_project_id, *(asset.used_by_projects or ())} & patterns.keys()
        pattern = PATTERN_ENTRIES.get(asset.id)
        for project_id in having - {asset.source_project_id} if len(having) > 1 else ():
            _, elsewhere = (patterns[project_id] or {}).get(pattern.slug, ("", [])) if pattern else ("", [])
            if not elsewhere:  # else it was found in the code already, whatever the entry is called now
                uses[project_id].append(one_line(asset.name, 80))
    return {project.id: Facts(
        type=project.type, today=today, started=memory.first, launched=launched(project),
        live_since=memory.live, code_unseen=memory.refused, code_files=memory.code, test_files=memory.tests,
        patterns=patterns[project.id], uses=uses[project.id], gives=gives[project.id],
        **_checks(project, repos.get(project.id), now), problems=problems[project.id], down=down[project.id],
        not_read=not_read[project.id],
        **income[project.id], **_money(ledgers.get(project.id), documented[project.id], vendors),
        planned_income=planned[project.id],
        docs_score=project.completeness_score if project.id in scored else None,
        docs_behind=sorted(doc_memory.behind(doc_memory.of(project), project.stage)),
    ) for project, memory in wanted}


async def scorecards(db: AsyncSession, now: datetime | None = None, key: str | None = None,
                     looks: dict[uuid.UUID, Look] | None = None) -> Builds:
    """The scorecard of every new build, or of the one project with this key, new or not. Only reads;
    the caller sets the transaction's isolation if it wants one snapshot. looks: what was seen of the
    main branches just now and isn't kept."""
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(zone()).date()
    everyone = list(await db.scalars(select(Project).where(Project.deleted_at.is_(None))
                                     .order_by(Project.name, Project.id)))
    result, wanted = Builds(now), []
    for project in everyone:
        if project.key != key.upper() if key else project.stage in NOT_A_BUILD:
            continue
        memory = Memory.of(project.metadata_)
        if looks and project.id in looks:
            _remember(looks[project.id], today)(project, memory)
        if memory.first is None:
            result.unsure.append((project, memory.refused or "its code wasn't looked at yet"))
        elif key or (today - memory.first).days <= NEW_DAYS:
            wanted.append((project, memory))
    if wanted:
        facts = await _facts(db, wanted, everyone, now)
        result.builds = [Build(project, memory, facts[project.id], judge(facts[project.id], memory.own),
                               (today - memory.first).days <= NEW_DAYS) for project, memory in wanted]
        result.builds.sort(key=lambda b: b.facts.started, reverse=True)  # stable: by name within a day
    return result


# ── The hourly job ────────────────────────────────────────────────

def _model():
    from src import gpu_broker, llm
    return llm.RoutedModel("local", get_settings().litellm_apex_key, max_tokens=ANSWER_TOKENS,
                           gpu_kind=gpu_broker.BATCH, gpu_wait=GPU_WAIT_SECONDS, gpu_stop_on_hold=True)


async def _ask(model, build: Build) -> dict[str, str]:
    answer = await model.complete(WORDING, prompt(build.card), task_type=TASK, sensitive=True,
                                  project_id=build.project.id)
    return read_words(answer or "", build.card)


def _wants_words(build: Build) -> bool:
    now = basis(build.card)
    if now is None or complete(build.words, build.card):
        return False
    kept = build.memory.words
    return kept.get("basis") != now or (_number(kept.get("tries")) or 0) < MAX_TRIES


async def _word(session_factory, build: Build, model) -> bool:
    """Has the model word one build, and keeps what can stand. False: the GPU has no turn, stop asking."""
    from src.llm import GpuBusyError, GpuHeldError, ProviderError
    made_from = basis(build.card)
    try:
        words = await _ask(model, build)
    except ProviderError as e:  # not a try: the next run asks again
        logger.info("No words for the scorecard of %s: %s", build.project.key or build.project.apex_id, e)
        return not isinstance(e, (GpuHeldError, GpuBusyError))

    def change(_, memory: Memory) -> None:
        same = memory.words.get("basis") == made_from
        tries = (_number(memory.words.get("tries")) or 0) + 1 if same else 1
        memory.words = {**build.words, **words, "basis": made_from, "tries": tries}
    await _change(session_factory, build.project.id, change)
    return True


async def _look_at_all(session_factory, key: str | None = None) -> tuple[dict[uuid.UUID, Look], list[str]]:
    """({project: what was seen}, the ones git gave no answer for)."""
    async with session_factory() as db:
        query = select(Project).where(Project.deleted_at.is_(None))
        query = query.where(Project.key == key.upper()) if key else query.where(
            Project.stage.not_in(NOT_A_BUILD))
        projects = list(await db.scalars(query.order_by(Project.created_at)))
    looks, failed = {}, []
    for project in projects:
        name = project.key or project.apex_id
        try:
            looks[project.id] = replace(await look(project, Memory.of(project.metadata_)),
                                        source=source_of(project))
        except Exception as e:  # one project that fails doesn't keep the others from their turn
            why = f"git: {e}" if isinstance(e, GitFailed) else f"an error, {type(e).__name__}"
            logger.exception("The main branch of %s could not be looked at for its scorecard", name)
            looks[project.id] = Look(refused=why)
            failed.append(f"{name}: {why}")
    return looks, failed


async def save(session_factory=AsyncSessionLocal, model=None, now: datetime | None = None) -> list[str]:
    """Looks at every project's main branch, and has the new builds' results worded. Returns what
    failed."""
    from src import approvals
    now = now or datetime.now(timezone.utc)
    looks, failed = await _look_at_all(session_factory)
    for project_id, seen in looks.items():
        await _change(session_factory, project_id, _remember(seen, now.astimezone(zone()).date()))
    async with session_factory() as db:
        builds = (await scorecards(db, now)).builds
    for build in [build for build in builds if _wants_words(build)][:PER_ROUND]:
        async with session_factory() as db:
            if await approvals.is_paused(db):  # each time: a pause can come while the model writes
                break
        if not await _word(session_factory, build, model or _model()):
            break
    return failed


async def run_job() -> None:
    if failed := await save():
        raise RuntimeError(f"not looked at for the prototype scorecard: {'; '.join(failed)}")


# ── By hand ───────────────────────────────────────────────────────

def lines_of(build: Build, words: dict[str, str] | None = None) -> list[str]:
    card, name = build.card, build.project.key or build.project.apex_id
    age = f"first commit {build.facts.started}" + ("" if build.new else ", so not a new build any more")
    lines = [f"{name} ({age}): {card.summary}"]
    for one in card.lines:
        value = "?" if one.value is None else one.value
        yours = (f" (yours{', ' + one.own_reason if one.own_reason else ''}; APEX says "
                 f"{one.worked_out or 'nothing'})" if one.by == "hunter" else "")
        lines.append(f"  {one.line.name:<16} {'-' if not one.counts else value:>2}{yours}  {one.reason}")
        lines += [f"{'':<21}{said}" for said in one.evidence]
    lines += [f"  In the local model's words: {said}" for said in (words or {}).values()]
    return [*lines, f"  Next: {card.next_step}"]


async def _main(key: str | None, write: bool, worded: bool, model=None) -> int:
    failed = []
    if write:
        failed = await save(model=model)
        async with AsyncSessionLocal() as db:
            found = await scorecards(db, key=key)
    else:
        looks, failed = await _look_at_all(AsyncSessionLocal, key)
        async with AsyncSessionLocal() as db:
            found = await scorecards(db, key=key, looks=looks)
    for build in found.builds:
        words = build.words
        if worded and prompt(build.card):
            from src.llm import ProviderError
            try:
                words = await _ask(model or _model(), build)
                if not complete(words, build.card):
                    print("Not every sentence the local model wrote could stand: those are left out.")
            except ProviderError as e:
                print(f"No words from the local model: {e}")
        print("\n".join(lines_of(build, words)))
    for project, why in found.unsure:
        print(f"{project.key or project.apex_id}: no scorecard, {why}")
    if key and not found.builds and not found.unsure:
        print(f"There is no project {key.upper()[:20]}")
        return 1
    if not key and not found.builds:
        print(f"No new builds{' that APEX can tell' if found.unsure else ''}: no first commit at most "
              f"{NEW_DAYS} days ago.")
    print("Saved." if write else "Nothing was saved.")
    return 1 if failed else 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m src.prototype_score",
        description="How each new build turned out: leverage, quality, speed, monetization and "
                    "maintainability, from 1 to 10 each.")
    parser.add_argument("key", nargs="?", help="a project's key, such as GGD, new or not. None: every new build")
    parser.add_argument("--words", action="store_true", help="also ask the local model to word the result")
    parser.add_argument("--save", action="store_true", help="do what the hourly job does, now")
    args = parser.parse_args(argv)
    if args.save and args.words:
        parser.error("--save asks the model by itself, where words are missing")
    return asyncio.run(_main(args.key, args.save, args.words))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
