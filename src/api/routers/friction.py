"""Oracle's friction log: GET lists it, POST adds what Hunter says bugs him, PATCH marks an item
fixed, ignored or open. All of it is in src/friction.py."""
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from src import friction
from src.api.friction_schemas import (
    NOTE_PATTERN, REF_PATTERN, FrictionItem, FrictionKind, FrictionLog, FrictionMark,
    FrictionReport, FrictionReported, FrictionSaid, ProjectName,
)
from src.api.schemas import TaskBoardProject
from src.auth import get_current_user_or_bot
from src.db.session import get_db
from src.events import emit

router = APIRouter(prefix="/api/friction", tags=["friction"])


def _item(item: friction.Item) -> FrictionItem:
    return FrictionItem(
        ref=item.ref, source=item.source, kind=item.kind, severity=item.severity,
        title=item.title, detail=item.detail,
        project=TaskBoardProject.model_validate(item.project) if item.project else None,
        times=item.times, days=item.days, first_at=item.first_at, last_at=item.last_at,
        status=item.status, came_back=item.came_back,
        said=[FrictionSaid(at=at, text=said) for at, said in item.said], close_in=item.close_in)


@router.get("", response_model=FrictionLog)
async def list_friction(
    days: int = Query(friction.DEFAULT_DAYS, ge=1, le=friction.MAX_DAYS),
    project: ProjectName | None = None,
    kind: FrictionKind | None = None,
    include_closed: bool = False,
    include_parked: bool = False,
    include_findings: bool = True,
    limit: int = Query(200, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
):
    """What keeps getting in the way, worst first. Open items only, unless `include_closed`.

    `days` is how far back repeated errors, refusals and alerts are counted. `project` is a key
    such as APX, or the APEX id of a project without one. A parked project's items are left out, unless `include_parked` is set or `project` names it. The Findings page
    lists the findings itself, so it asks for the rest (`include_findings=false`)."""
    items = await friction.friction_log(db, days, project, kind, include_closed, include_parked,
                                        include_findings)
    return FrictionLog(days=days, items=[_item(i) for i in items[:limit]],
                       more=max(0, len(items) - limit))


@router.post("", response_model=FrictionReported, status_code=status.HTTP_201_CREATED)
async def report_friction(data: FrictionReport, db: AsyncSession = Depends(get_db)):
    """Adds what bugs Hunter about a project. In words like an earlier report's, it counts for
    that one, and opens it again if it was closed."""
    try:
        item, counted, note = await friction.report(
            db, data.project, data.text, data.kind, data.source, data.again)
    except friction.FrictionError as e:
        raise HTTPException(status_code=e.status, detail=str(e)) from None
    answer = FrictionReported(item=_item(item), counted=counted, note_id=note.id)
    await emit("friction.reported", "api", module="oracle", target=item.ref,
               project_id=note.project_id,
               payload={"note_id": str(note.id), "kind": item.kind, "times": item.times})
    return answer


@router.post("/{ref}/split", response_model=FrictionItem)
async def split_friction(ref: Annotated[str, Path(pattern=REF_PATTERN)],
                         note: str | None = Query(None, pattern=NOTE_PATTERN),
                         db: AsyncSession = Depends(get_db)):
    """Undoes a wrong guess: what was counted for this report becomes an item of its own.

    `note` is the `note_id` POST answered with, or its start; without it, the last thing said."""
    try:
        return _item(await friction.split(db, ref, note))
    except friction.FrictionError as e:
        raise HTTPException(status_code=e.status, detail=str(e)) from None


@router.patch("/{ref}", response_model=FrictionItem)
async def mark_friction(ref: Annotated[str, Path(pattern=REF_PATTERN)], data: FrictionMark,
                        user: dict = Depends(get_current_user_or_bot),
                        db: AsyncSession = Depends(get_db)):
    """Marks an item. Fixed: it comes back only if it happens again. Ignored: it stays away,
    except a report that Hunter makes again."""
    try:
        marked = await friction.mark(db, ref, data.status, user["sub"])
        # Read again: what it is now, not what it was
        return _item(friction.find(await friction.friction_log(
            db, friction.MAX_DAYS, include_closed=True, include_parked=True), marked.ref))
    except friction.FrictionError as e:
        raise HTTPException(status_code=e.status, detail=str(e)) from None
