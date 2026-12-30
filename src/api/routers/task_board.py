"""The cross-project Tasks page: every live project's tasks in one list."""
from fastapi import APIRouter, Depends, Query
from sqlalchemy import case, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import contains_eager

from src.api.schemas import ProjectKeyRef, SafeText, TaskBoardItem
from src.db.models import Project, Task, not_parked
from src.db.session import get_db

router = APIRouter(prefix="/api/tasks", tags=["tasks"])

# Statuses that mean a task needs nothing more; the page leaves them out unless asked
FINISHED_STATUSES = ("done", "cancelled")
# Most urgent first. Any other priority sorts after these.
PRIORITY_ORDER = ("critical", "high", "medium", "low")


@router.get("", response_model=list[TaskBoardItem])
async def list_all_tasks(
    status: SafeText | None = None,
    priority: SafeText | None = None,
    project: ProjectKeyRef | None = None,
    include_finished: bool = False,
    include_parked: bool = False,
    limit: int = Query(200, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
):
    """Tasks of every live project, most urgent first, then newest first.

    Unfinished tasks only, unless `include_finished` is set or a `status` is named.
    `project` is a project key such as APX (lower case is accepted). A parked project's tasks are
    left out, unless `include_parked` is set or `project` names it.
    """
    query = (select(Task).join(Project, Task.project_id == Project.id)
             .where(Project.deleted_at.is_(None))
             .options(contains_eager(Task.project)))
    if status:
        query = query.where(Task.status == status)
    elif not include_finished:
        # A task with no status at all counts as unfinished
        query = query.where(Task.status.is_(None) | Task.status.not_in(FINISHED_STATUSES))
    if priority:
        query = query.where(Task.priority == priority)
    if project:
        query = query.where(Project.key == project)
    elif not include_parked:
        query = query.where(not_parked())
    rank = case({name: n for n, name in enumerate(PRIORITY_ORDER)}, value=Task.priority,
                else_=len(PRIORITY_ORDER))
    result = await db.execute(
        query.order_by(rank, Task.created_at.desc(), Task.id).limit(limit))
    return result.scalars().all()
