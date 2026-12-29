"""Paid model spend the projects' own API keys ran up, from the providers' cost reports
(api_spend_days, written by src/service_ingest/anthropic_cost.py).

model_runs holds the calls APEX makes itself. A project's own backend (DCL's, for one) calls the
API with its own key, and only the provider's cost report sees that: these rows. Ledger and the
Costs page add both up as the project's paid model spend.

Only the targets ANTHROPIC_COST_TARGETS names now count: a target taken out stops counting at
once, even before the next ingest run deletes its rows (or with the ingest switched off). A
named target still counts with the admin key taken out, so its history isn't lost.
"""
from datetime import datetime, timedelta, timezone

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


def _kept(kept: set[tuple]):
    if not kept:
        return false()
    return or_(*(and_(ApiSpendDay.project_id == pid, ApiSpendDay.source == source,
                      ApiSpendDay.target == target) for pid, source, target in kept))


def by_model(since: datetime, kept: set[tuple]):
    """(project_id, source, model, cost, requests) for every day from since's day on, of the
    targets kept (named_ids): each UTC day is in the window or not, as the report gives whole
    days."""
    return (select(ApiSpendDay.project_id, ApiSpendDay.source, ApiSpendDay.model,
                   func.coalesce(func.sum(ApiSpendDay.amount_usd), 0).label("cost"),
                   func.coalesce(func.sum(ApiSpendDay.requests), 0).label("requests"))
            .where(ApiSpendDay.day >= since.date(), _kept(kept))
            .group_by(ApiSpendDay.project_id, ApiSpendDay.source, ApiSpendDay.model))


def by_project(since: datetime, kept: set[tuple]):
    """(project_id, cost) for every project with spend of the targets kept, from since's day."""
    return (select(ApiSpendDay.project_id,
                   func.coalesce(func.sum(ApiSpendDay.amount_usd), 0).label("cost"))
            .where(ApiSpendDay.day >= since.date(), _kept(kept))
            .group_by(ApiSpendDay.project_id))


async def behind(db, now: datetime, settings=None, kept: set[tuple] | None = None) -> dict:
    """{project_id: [targets]} for each named target whose stored history isn't complete up to
    recent days: never read well, newly added, or its reads failing. Its missing days would
    count as $0, so the project's spend isn't known yet. A project that uses the register's
    Anthropic API vendor (whose spend comes from the report; still billed: active or
    cancelling) with no target named is in it too, with no targets: its spend isn't read at
    all. kept: named_ids, when the caller has it."""
    kept = await named_ids(db, settings) if kept is None else kept
    users = set(await db.scalars(
        select(LedgerDependency.project_id).join(LedgerVendor)
        .where(func.lower(LedgerVendor.name) == REPORTED_VENDOR,
               LedgerVendor.status.in_(BILLED_STATUSES), LedgerDependency.status == "in-use")))
    found: dict = {pid: [] for pid in users - {pid for pid, _, _ in kept}}
    if not kept:
        return found
    reads = {(pid, target): read_to for pid, target, read_to in (await db.execute(
        select(ApiSpendRead.project_id, ApiSpendRead.target, ApiSpendRead.read_to)
        .where(ApiSpendRead.source == SOURCE))).all()}
    due = now.astimezone(timezone.utc).date() - timedelta(days=BEHIND_DAYS)
    for pid, _, target in sorted(kept, key=str):
        read_to = reads.get((pid, target))
        if read_to is None or read_to < due:
            found.setdefault(pid, []).append(target)
    return found
