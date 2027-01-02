from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func
from src.api.routers.task_board import FINISHED_STATUSES
from src.db.session import get_db
from src.db.models import Project, Task, Idea, Recommendation, not_parked

router = APIRouter(prefix="/api/dashboard", tags=["dashboard"])

@router.get("/summary")
async def get_summary(db: AsyncSession = Depends(get_db)):
    proj_result = await db.execute(select(Project.stage, func.count(Project.id)).where(Project.deleted_at.is_(None)).group_by(Project.stage))
    projects_by_stage = {row[0]: row[1] for row in proj_result}
    total_proj = await db.execute(select(func.count(Project.id)).where(Project.deleted_at.is_(None)))
    # A parked project still counts as a project (by_stage names it) and its costs are still
    # money spent; its tasks and findings are left out
    # A task that is not done or cancelled counts as open, also with no status, as on the Tasks page
    live_tasks = select(func.count(Task.id)).join(Project, Task.project_id == Project.id).where(
        Project.deleted_at.is_(None), not_parked(),
        Task.status.is_(None) | Task.status.not_in(FINISHED_STATUSES))
    open_tasks = await db.execute(live_tasks)
    critical_tasks = await db.execute(live_tasks.where(Task.priority == "critical"))
    new_ideas = await db.execute(select(func.count(Idea.id)).where(Idea.status == "new", Idea.deleted_at.is_(None)))
    # A finding with no status at all counts as new, as on the Findings page
    new_recs = await db.execute(
        select(func.count(Recommendation.id)).join(Project, Recommendation.project_id == Project.id)
        .where(Project.deleted_at.is_(None), not_parked(),
               (Recommendation.status == "new") | Recommendation.status.is_(None)))
    total_cost = await db.execute(select(func.sum(Project.monthly_cost_usd)).where(Project.deleted_at.is_(None)))
    total_revenue = await db.execute(select(func.sum(Project.monthly_revenue_usd)).where(Project.deleted_at.is_(None)))
    cost = float(total_cost.scalar() or 0)
    revenue = float(total_revenue.scalar() or 0)
    return {
        "projects": {"total": total_proj.scalar() or 0, "by_stage": projects_by_stage},
        "tasks": {"open": open_tasks.scalar() or 0, "critical": critical_tasks.scalar() or 0},
        "ideas": {"new": new_ideas.scalar() or 0},
        "recommendations": {"new": new_recs.scalar() or 0},
        "financials": {
            "monthly_cost_usd": cost,
            "monthly_revenue_usd": revenue,
            "monthly_profit_usd": revenue - cost,
        }
    }
