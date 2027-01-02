"""The Findings page: Oracle's recommendations for every live project, and marking them.

Findings live in the recommendations table. Sentinel's findings ingestor (src/findings_ingest)
writes them hourly from Sentry errors, Plausible traffic and PostHog once those are set up,
Oracle's daily look (src/daily_findings.py) from everything else APEX stores, and
src/kill_score.py adds findings as well.
"""
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import case, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import contains_eager

from src.api.schemas import (
    FINDING_CLOSED_STATUSES, FindingItem, FindingUpdate, ProjectKeyRef, SafeText,
)
from src import daily_findings
from src.config import get_settings
from src.db.models import (
    Event, JobsRegistry, Project, Recommendation, SchedulerJob, not_parked,
)
from src.db.session import get_db
from src.events import emit

router = APIRouter(prefix="/api/findings", tags=["findings"])

# Most severe first. Any other severity sorts after these.
SEVERITY_ORDER = ("critical", "high", "medium", "low")


# The findings-ingest job in src/scheduler/jobs.py
INGEST_JOB = "findings-ingest"
# The scheduler's events for a run that did not end well, and what each says of that run
PREVIOUS_TROUBLE = {"job.failed": "failed", "job.missed": "missed", "job.interrupted": "interrupted"}


class FindingsCheckSource(BaseModel):
    on: bool
    count: int  # Sentry projects, Plausible sites or PostHog projects listed in the settings


class FindingsCheck(BaseModel):
    """How Sentinel's hourly findings check last went, for an empty Findings page: so "nothing
    to report" can be told apart from "never ran" or "failed"."""
    enabled: bool             # FINDINGS_INGEST
    last_run: datetime | None  # when the last run ended (ok or failed)
    # ok, failed, running, missed or interrupted, as the scheduler recorded it; None: never ran
    last_result: str | None
    # While a run is going (running), how the one before it ended: failed when the scheduler's
    # job.failed event for it came with its last_run, else ok. None otherwise
    previous_result: str | None = None
    next_run: datetime | None
    sentry: FindingsCheckSource
    plausible: FindingsCheckSource
    posthog: FindingsCheckSource


def _live_findings():
    return (select(Recommendation).join(Project, Recommendation.project_id == Project.id)
            .where(Project.deleted_at.is_(None))
            .options(contains_eager(Recommendation.project)))


@router.get("", response_model=list[FindingItem])
async def list_findings(
    status: SafeText | None = None,
    severity: SafeText | None = None,
    type: SafeText | None = None,
    project: ProjectKeyRef | None = None,
    include_closed: bool = False,
    include_parked: bool = False,
    limit: int = Query(200, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
):
    """Findings of every live project, most severe first, then newest first.

    Open findings only (not rejected or done), unless `include_closed` is set or a
    `status` is named. `project` is a project key such as APX (lower case is accepted). A parked
    project's findings are left out, unless `include_parked` is set or `project` names it.
    """
    query = _live_findings()
    if status:
        query = query.where(Recommendation.status == status)
    elif not include_closed:
        # A finding with no status at all counts as new, so as open
        query = query.where(Recommendation.status.is_(None)
                            | Recommendation.status.not_in(FINDING_CLOSED_STATUSES))
    if severity:
        query = query.where(Recommendation.severity == severity)
    if type:
        query = query.where(Recommendation.type == type)
    if project:
        query = query.where(Project.key == project)
    elif not include_parked:
        query = query.where(not_parked())
    rank = case({name: n for n, name in enumerate(SEVERITY_ORDER)},
                value=Recommendation.severity, else_=len(SEVERITY_ORDER))
    newest = Recommendation.generated_at.desc().nulls_last()
    result = await db.execute(
        query.order_by(rank, newest, Recommendation.created_at.desc(), Recommendation.id)
        .limit(limit))
    return result.scalars().all()


@router.get("/check", response_model=FindingsCheck)
async def findings_check(db: AsyncSession = Depends(get_db)):
    """The findings job's last run, next run and which sources are set up. Reads only; holds no
    error text (the scheduler keeps only the error's kind, and the supervisor reports it)."""
    settings = get_settings()
    job = (await db.execute(select(JobsRegistry.last_run, JobsRegistry.last_result,
                                   JobsRegistry.last_error)
                            .where(JobsRegistry.apscheduler_id == INGEST_JOB))).first()
    next_at = await db.scalar(select(SchedulerJob.next_run_time)
                              .where(SchedulerJob.id == INGEST_JOB))
    previous = None
    if job and job.last_result == "running":
        # The scheduler's record says only "running" now. last_run is when the last run that did
        # its work ended; a run after it that failed, was missed or was cut off sent an event,
        # and the newest one says how the run before this one ended. A failed run's error kind
        # also stays in the record, or "missed" or "interrupted", so a lost event alone doesn't
        # hide the trouble.
        # (Both times are the database's: the event is written after last_run is.) With no
        # last_run yet, any such event counts: no run has done its work so far.
        trouble = select(Event.kind).where(Event.kind.in_(PREVIOUS_TROUBLE),
                                           Event.target == INGEST_JOB)
        if job.last_run:
            trouble = trouble.where(Event.created_at >= job.last_run)
        kind = await db.scalar(trouble.order_by(Event.created_at.desc()).limit(1))
        if kind:
            previous = PREVIOUS_TROUBLE[kind]
        elif job.last_error:
            previous = job.last_error if job.last_error in ("missed", "interrupted") else "failed"
        elif job.last_run:
            previous = "ok"
    next_run = None
    if isinstance(next_at, (int, float)):
        try:
            next_run = datetime.fromtimestamp(next_at, timezone.utc)
        except (OverflowError, OSError, ValueError):
            next_run = None
    return FindingsCheck(
        enabled=settings.findings_ingest,
        last_run=job.last_run if job else None,
        last_result=job.last_result if job else None,
        previous_result=previous,
        next_run=next_run,
        sentry=FindingsCheckSource(on=settings.sentry_ready,
                                   count=len(settings.sentry_project_list)),
        plausible=FindingsCheckSource(on=settings.plausible_ready,
                                      count=len(settings.plausible_site_list)),
        posthog=FindingsCheckSource(on=settings.posthog_ready,
                                    count=len(settings.posthog_project_list)))


@router.get("/daily", response_model=daily_findings.ShownList | None)
async def the_daily_list(db: AsyncSession = Depends(get_db)):
    """Oracle's newest daily list: what it named, why, on what evidence, and what it could not look at,
    each finding with its status now. Null until the first one."""
    return await daily_findings.newest(db)


@router.patch("/{finding_id}", response_model=FindingItem)
async def update_finding(finding_id: uuid.UUID, data: FindingUpdate,
                         db: AsyncSession = Depends(get_db)):
    """Mark a finding: reviewed, accepted, rejected, in progress, done, or new again."""
    result = await db.execute(
        _live_findings().where(Recommendation.id == finding_id)
        # The project row stays locked until commit, so it cannot be deleted in between
        .with_for_update(of=Project, key_share=True))
    finding = result.scalar_one_or_none()
    if finding is None:
        raise HTTPException(status_code=404, detail="Finding not found")
    previous = finding.status
    finding.status = data.status
    # New again means nobody has looked at it yet
    finding.reviewed_at = None if data.status == "new" else datetime.now(timezone.utc)
    project_id = finding.project_id
    await db.commit()
    # The change this request committed, whatever happens after: another change, or the
    # project's deletion, may follow before the read below
    await emit("finding.updated", "api", module="oracle", project_id=project_id,
               payload={"finding_id": str(finding_id), "from_status": previous,
                        "finding_status": data.status})
    # Read back with its project loaded; populate_existing takes the stored values
    finding = (await db.execute(
        _live_findings().where(Recommendation.id == finding_id)
        .execution_options(populate_existing=True))).scalar_one_or_none()
    if finding is None:  # its project was deleted just now
        raise HTTPException(status_code=404, detail="Finding not found")
    return finding
