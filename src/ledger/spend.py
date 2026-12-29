"""Paid model spend the projects' own API keys ran up, from the providers' cost reports
(api_spend_days, written by src/service_ingest/anthropic_cost.py).

model_runs holds the calls APEX makes itself. A project's own backend (DCL's, for one) calls the
API with its own key, and only the provider's cost report sees that: these rows. Ledger and the
Costs page add both up as the project's paid model spend.
"""
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select

from src.config import get_settings
from src.db.models import ApiSpendDay, ApiSpendRead, Project
from src.service_ingest.targets import pairs

# Anthropic's data lands within 24 hours and is read every 6, so a target's complete history
# normally reaches today or yesterday. Further back than this and it is behind
BEHIND_DAYS = 2


def by_model(since: datetime):
    """(project_id, source, model, cost, requests) for every day from since's day on: each UTC
    day is either in the window or not, as the report gives whole days."""
    return (select(ApiSpendDay.project_id, ApiSpendDay.source, ApiSpendDay.model,
                   func.coalesce(func.sum(ApiSpendDay.amount_usd), 0).label("cost"),
                   func.coalesce(func.sum(ApiSpendDay.requests), 0).label("requests"))
            .where(ApiSpendDay.day >= since.date())
            .group_by(ApiSpendDay.project_id, ApiSpendDay.source, ApiSpendDay.model))


def by_project(since: datetime):
    """(project_id, cost) for every project with spend from since's day on."""
    return (select(ApiSpendDay.project_id,
                   func.coalesce(func.sum(ApiSpendDay.amount_usd), 0).label("cost"))
            .where(ApiSpendDay.day >= since.date())
            .group_by(ApiSpendDay.project_id))


def named(settings=None) -> list[tuple[str, str]]:
    """(project key, target) for every target ANTHROPIC_COST_TARGETS names."""
    return pairs((settings or get_settings()).anthropic_cost_targets)


async def behind(db, now: datetime, settings=None) -> dict:
    """{project_id: [targets]} for each target ANTHROPIC_COST_TARGETS names whose stored history
    isn't complete up to recent days: never read well, newly added, or its reads failing. Its
    missing days would count as $0, so the project's spend isn't known yet."""
    targets = named(settings)
    if not targets:
        return {}
    projects = dict((await db.execute(select(Project.key, Project.id).where(
        Project.deleted_at.is_(None), Project.key.in_({k for k, _ in targets})))).all())
    reads = {(pid, target): read_to for pid, target, read_to in (await db.execute(
        select(ApiSpendRead.project_id, ApiSpendRead.target, ApiSpendRead.read_to)
        .where(ApiSpendRead.source == "anthropic"))).all()}
    due = now.astimezone(timezone.utc).date() - timedelta(days=BEHIND_DAYS)
    found: dict = {}
    for key, target in targets:
        pid = projects.get(key)
        if pid is None:
            continue
        read_to = reads.get((pid, target))
        if read_to is None or read_to < due:
            found.setdefault(pid, []).append(target)
    return found
