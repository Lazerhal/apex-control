"""The COO role: whether everything runs, from Sentinel and Forge."""
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import ChangeRequest, JobsRegistry, Project, RepoActivity, not_parked
from src.ventures.base import Line, Role

BAD_RUNS = ("failed", "missed", "interrupted")
MOST = 3  # names in one line


def some(names: list[str]) -> str:
    return ", ".join(names[:MOST]) + (f" and {len(names) - MOST} more" if len(names) > MOST else "")


def count(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else many or one + 's'}"


async def unread(db: AsyncSession, now: datetime) -> list[str]:
    """The projects with a repo that was never read well: nothing is known of their checks."""
    from src.api.routers.integrations import github_status
    rows = (await db.execute(
        select(Project, RepoActivity).outerjoin(RepoActivity, RepoActivity.project_id == Project.id)
        .where(Project.deleted_at.is_(None), not_parked()).order_by(Project.key, Project.name))).all()
    found = [(p, github_status(p, row, now)) for p, row in rows]
    return [p.key or p.name for p, gh in found if gh.state not in ("not_set", "unsupported") and gh.ok_at is None]


async def view(db: AsyncSession) -> list[Line]:
    from src.api.routers.reports import report_of  # the routers import this package
    from src.scheduler.jobs import JOBS
    now = datetime.now(timezone.utc)
    report = await report_of(db, "day", now - timedelta(days=1), now)
    lines = []

    def look(text: str, page: str) -> None:
        lines.append(Line(text=text, tone="attention", page=page))
    if failing := [p.key or p.name for p in report.stuck.ci_failing]:
        look(f"Checks fail on the main branch of {some(failing)}.", "/dashboard/integrations")
    if n := report.machine.open_alerts:
        look(f"{count(n, 'machine alert')} open.", "/dashboard/machine")
    names = {job.id: job.name for job in JOBS}
    jobs = await db.scalars(select(JobsRegistry.apscheduler_id).where(
        JobsRegistry.apscheduler_id.in_(names), JobsRegistry.last_result.in_(BAD_RUNS)))
    if bad := sorted(names[job] for job in jobs):
        # No page lists the jobs: the supervisor tells Hunter about them
        lines.append(Line(text=f"The last run went wrong: {some(bad)}.", tone="attention"))
    if n := report.stuck.forge_failed_count:
        look(f"{count(n, 'Forge request')} failed and not queued again.", "/dashboard/forge")
    review = await db.scalar(
        select(func.count()).select_from(ChangeRequest).join(Project, ChangeRequest.project_id == Project.id)
        .where(ChangeRequest.status == "review", ChangeRequest.hidden_at.is_(None), Project.deleted_at.is_(None),
               not_parked()))
    if review:
        look(f"{count(review, 'Forge pull request')} {'waits' if review == 1 else 'wait'} for your review.",
             "/dashboard/forge")
    if n := report.stuck.blocked_count:
        lines.append(Line(text=f"{count(n, 'blocked task')}.", page="/dashboard/tasks"))
    unknown = await unread(db, now)
    if not any(line.tone == "attention" for line in lines):
        lines.insert(0, Line(text=f"As last read: no {'' if unknown else 'failing checks, '}machine alerts, failed "
                                  "jobs or failed Forge requests, and no Forge pull request to review."))
    if unknown:
        lines.append(Line(text=f"Checks unknown, GitHub wasn't read yet: {some(unknown)}.",
                          page="/dashboard/integrations"))
    return lines


COO = Role(
    id="coo", name="COO", title="Operations", who="Sentinel and Forge",
    about="What runs, what is stuck and what Forge has ready for you.",
    approvals=("forge", "sentinel", "machine", "deploy", "core", "scribe", "hermes", "secrets",
               "connector"), view=view)
