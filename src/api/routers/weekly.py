"""/weekly: what happened across APEX in the last days, counted from what APEX already stores.

Each live project that isn't parked, with anything in the window gets its counts (tasks finished and added, notes,
handoffs, Forge change requests opened, merged and failed, new findings), with the titles of the
tasks finished; then the ideas logged, the approval requests decided, and the model calls with
their cost. Nothing is written and no model is asked. The review Oracle writes every Monday
(src/weekly_review.py) builds on these numbers; GET /api/weekly/reviews gives the ones there are.
"""
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import (
    ApprovalRequest, ChangeRequest, Handoff, Idea, ModelRun, Note, Project, Recommendation, Task,
    not_parked,
)
from src import approval_rules
from src.db.session import get_db
from src.model_log import ON_A_PLAN
from src.weekly_review import StoredReview, reviews

router = APIRouter(prefix="/api/weekly", tags=["weekly"])

DEFAULT_DAYS = 7
MAX_DAYS = 31
# Titles of finished tasks listed per project; the count covers them all
DONE_TITLES = 10
# A year of Oracle's reviews
MAX_REVIEWS = 52


class WeeklyTask(BaseModel):
    apex_task_id: str | None
    title: str


class WeeklyProject(BaseModel):
    key: str | None
    name: str
    tasks_done: int = 0
    tasks_done_titles: list[WeeklyTask] = []
    tasks_added: int = 0
    notes: int = 0
    handoffs: int = 0
    changes_opened: int = 0
    changes_merged: int = 0
    changes_failed: int = 0
    findings_new: int = 0


class WeeklyResponse(BaseModel):
    since: datetime
    until: datetime
    days: int
    projects: list[WeeklyProject]
    ideas_logged: int
    approvals: dict[str, int]  # approved (by Hunter), automatic (L4), rejected, expired
    model_calls: int
    model_calls_failed: int
    # Money spent, as GET /api/costs counts it; calls on a plan store a list price, kept apart
    model_cost_usd: float
    model_plan_usd: float


def _per_project(rows) -> dict:
    return {project_id: n for project_id, n in rows}


@router.get("", response_model=WeeklyResponse)
async def weekly(days: int = Query(DEFAULT_DAYS, ge=1, le=MAX_DAYS),
                 db: AsyncSession = Depends(get_db)):
    until = datetime.now(timezone.utc)
    return await counted(db, until - timedelta(days=days), until)


@router.get("/reviews", response_model=list[StoredReview])
async def weekly_reviews(limit: int = Query(1, ge=1, le=MAX_REVIEWS),
                         db: AsyncSession = Depends(get_db)):
    """The weekly reviews Oracle wrote, the newest first."""
    return await reviews(db, limit)


async def counted(db: AsyncSession, since: datetime, until: datetime) -> WeeklyResponse:
    """What happened from since up to until."""
    def count(model, when, *where):
        return (select(model.project_id, func.count(model.id))
                .where(when >= since, when <= until, *where).group_by(model.project_id))

    done = await db.execute(
        select(Task.project_id, Task.apex_task_id, Task.title)
        .where(Task.status == "done", Task.completed_at >= since, Task.completed_at <= until)
        .order_by(Task.completed_at.desc()))
    done_by: dict = {}
    for project_id, task_id, title in done:
        done_by.setdefault(project_id, []).append(WeeklyTask(apex_task_id=task_id, title=title))
    shown = ChangeRequest.hidden_at.is_(None)  # a hidden request counts nowhere
    ended = func.coalesce(ChangeRequest.finished_at, ChangeRequest.updated_at)  # as the report counts
    counts = {
        "tasks_added": _per_project(await db.execute(count(Task, Task.created_at))),
        "notes": _per_project(await db.execute(count(Note, Note.created_at))),
        "handoffs": _per_project(await db.execute(count(Handoff, Handoff.created_at))),
        "changes_opened": _per_project(await db.execute(
            count(ChangeRequest, ChangeRequest.created_at, shown))),
        "changes_merged": _per_project(await db.execute(
            count(ChangeRequest, ended, shown,
                  ChangeRequest.status == "merged"))),
        "changes_failed": _per_project(await db.execute(
            count(ChangeRequest, ended, shown,
                  ChangeRequest.status == "failed"))),
        "findings_new": _per_project(await db.execute(
            count(Recommendation, func.coalesce(Recommendation.generated_at,
                                                Recommendation.created_at)))),
    }
    projects = []
    live = await db.execute(select(Project).where(Project.deleted_at.is_(None), not_parked())
                            .order_by(Project.key.nulls_last(), Project.name))
    for project in live.scalars():
        titles = done_by.get(project.id, [])
        row = WeeklyProject(key=project.key, name=project.name, tasks_done=len(titles),
                            tasks_done_titles=titles[:DONE_TITLES],
                            **{name: by.get(project.id, 0) for name, by in counts.items()})
        if titles or any(by.get(project.id) for by in counts.values()):
            projects.append(row)

    ideas = await db.execute(select(func.count(Idea.id)).where(
        Idea.deleted_at.is_(None), Idea.created_at >= since, Idea.created_at <= until))
    decided = await db.execute(
        select(ApprovalRequest.status, ApprovalRequest.decided_by, func.count(ApprovalRequest.id))
        .where(ApprovalRequest.responded_at >= since, ApprovalRequest.responded_at <= until)
        .group_by(ApprovalRequest.status, ApprovalRequest.decided_by))
    approvals = dict.fromkeys(("approved", "automatic", "rejected", "expired"), 0)
    for state, decided_by, n in decided:
        # An L4 request is approved by "auto" (src/approvals.py create)
        name = "automatic" if state == "approved" and decided_by == "auto" else state
        if name in approvals:
            approvals[name] += n
    # Still waiting past their expiry: expired, though no sweep has marked them yet (this route
    # writes nothing, so it doesn't sweep)
    unswept = await db.execute(
        select(func.count(ApprovalRequest.id))
        .where(ApprovalRequest.status.in_(tuple(approval_rules.OPEN)),
               ApprovalRequest.expires_at >= since, ApprovalRequest.expires_at <= until))
    approvals["expired"] += unswept.scalar() or 0
    on_plan = ModelRun.routing_class == ON_A_PLAN
    calls = (await db.execute(
        select(func.count(ModelRun.id), func.count(ModelRun.id).filter(ModelRun.status != "ok"),
               func.coalesce(func.sum(ModelRun.cost_usd).filter(~on_plan), 0),
               func.coalesce(func.sum(ModelRun.cost_usd).filter(on_plan), 0))
        .where(ModelRun.created_at >= since, ModelRun.created_at <= until))).one()
    return WeeklyResponse(since=since, until=until, days=(until - since).days, projects=projects,
                          ideas_logged=ideas.scalar() or 0, approvals=approvals,
                          model_calls=calls[0], model_calls_failed=calls[1],
                          model_cost_usd=float(calls[2]), model_plan_usd=float(calls[3]))
