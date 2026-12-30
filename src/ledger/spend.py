"""Paid model spend the projects' own API keys ran up, from the providers' cost reports
(api_spend_days, written by src/service_ingest/anthropic_cost.py).

model_runs holds the calls APEX makes itself. A project's own backend (DCL's, for one) calls the
API with its own key, and only the provider's cost report sees that: these rows. Ledger and the
Costs page add both up as the project's paid model spend.

Only the targets ANTHROPIC_COST_TARGETS names now count: a target taken out stops counting at
once, even before the next ingest run deletes its rows (or with the ingest switched off). A
named target still counts with the admin key taken out, so its history isn't lost.
"""
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import and_, false, func, or_, select

from src.config import get_settings
from src.db.models import (ApiSpendDay, ApiSpendRead, LedgerDependency, LedgerVendor,
                           Project)
from src.ledger.rules import BILLED_STATUSES
from src.service_ingest.anthropic_cost import LAG_DAYS
from src.service_ingest.targets import pairs

# A target's complete history normally reaches today or yesterday. Further back than this and
# it is behind
BEHIND_DAYS = LAG_DAYS
# The register's vendor whose spend comes from Anthropic's cost report, not from its amount
REPORTED_VENDOR = "anthropic api"
SOURCE = "anthropic"


def named(settings=None) -> list[tuple[str, str]]:
    """(project key, target) for every target ANTHROPIC_COST_TARGETS names."""
    return pairs((settings or get_settings()).anthropic_cost_targets)


async def named_ids(db, settings=None) -> set[tuple]:
    """(project_id, source, target) for every named target of a live project."""
    targets = named(settings)
    if not targets:
        return set()
    projects = dict((await db.execute(select(Project.key, Project.id).where(
        Project.deleted_at.is_(None), Project.key.in_({k for k, _ in targets})))).all())
    return {(projects[key], SOURCE, target) for key, target in targets if key in projects}


async def reads(db) -> dict[tuple, date]:
    """{(project_id, source, target): the day after its last complete day} for every target whose
    history is stored."""
    return {(pid, source, target): read_to for pid, source, target, read_to in (await db.execute(
        select(ApiSpendRead.project_id, ApiSpendRead.source, ApiSpendRead.target,
               ApiSpendRead.read_to))).all()}


def _due(now: datetime) -> date:
    """The day a target's history has to reach to be up to date."""
    return now.astimezone(timezone.utc).date() - timedelta(days=BEHIND_DAYS)


def windows(kept: set[tuple], read: dict[tuple, date], now: datetime, days: int) -> dict:
    """{target: (first day, the day after the last one)}: the days its spend is counted over.

    The report gives whole days and lags, so a target's window is its last `days` complete days,
    ending where its history does (`read`, from reads()), not the `days` days before now: those
    would hold a day or two nobody has read yet, and count them as $0. A target that is behind
    has no such window. What it has since `days` days ago is counted (no last day: None), and
    behind() says that it isn't all."""
    since = (now - timedelta(days=days)).astimezone(timezone.utc).date()
    found = {}
    for target in kept:
        read_to = read.get(target)
        found[target] = ((since, None) if read_to is None or read_to < _due(now)
                         else (read_to - timedelta(days=days), read_to))
    return found


def _counted(spans: dict):
    if not spans:
        return false()
    return or_(*(and_(ApiSpendDay.project_id == pid, ApiSpendDay.source == source,
                      ApiSpendDay.target == target, ApiSpendDay.day >= first,
                      *(() if end is None else (ApiSpendDay.day < end,)))
                 for (pid, source, target), (first, end) in spans.items()))


def by_model(spans: dict):
    """(project_id, source, model, cost, requests) of each target's days in its window
    (windows())."""
    return (select(ApiSpendDay.project_id, ApiSpendDay.source, ApiSpendDay.model,
                   func.coalesce(func.sum(ApiSpendDay.amount_usd), 0).label("cost"),
                   func.coalesce(func.sum(ApiSpendDay.requests), 0).label("requests"))
            .where(_counted(spans))
            .group_by(ApiSpendDay.project_id, ApiSpendDay.source, ApiSpendDay.model))


def by_project(spans: dict):
    """(project_id, cost) of each target's days in its window (windows())."""
    return (select(ApiSpendDay.project_id,
                   func.coalesce(func.sum(ApiSpendDay.amount_usd), 0).label("cost"))
            .where(_counted(spans))
            .group_by(ApiSpendDay.project_id))


async def behind(db, now: datetime, settings=None, kept: set[tuple] | None = None,
                 read: dict[tuple, date] | None = None) -> dict:
    """{project_id: [targets]} for each named target whose stored history isn't complete up to
    recent days: never read well, newly added, or its reads failing. Its missing days would
    count as $0, so the project's spend isn't known yet. A project that uses the register's
    Anthropic API vendor (whose spend comes from the report; still billed: active or
    cancelling) with no target named is in it too, with no targets: its spend isn't read at
    all. kept: named_ids, and read: reads(), when the caller has them."""
    kept = await named_ids(db, settings) if kept is None else kept
    users = set(await db.scalars(
        select(LedgerDependency.project_id).join(LedgerVendor)
        .where(func.lower(LedgerVendor.name) == REPORTED_VENDOR,
               LedgerVendor.status.in_(BILLED_STATUSES), LedgerDependency.status == "in-use")))
    found: dict = {pid: [] for pid in users - {pid for pid, _, _ in kept}}
    if not kept:
        return found
    read = await reads(db) if read is None else read
    for pid, source, target in sorted(kept, key=str):
        read_to = read.get((pid, source, target))
        if read_to is None or read_to < _due(now):
            found.setdefault(pid, []).append(target)
    return found
