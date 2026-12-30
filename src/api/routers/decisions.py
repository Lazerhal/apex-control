"""The decision journal's API: the Decisions page, and /decide in Telegram (src/scribe/decisions.py)."""
import uuid
from datetime import date as Day  # a field here is called date
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.schemas import MessageResponse, RequestModel, SafeText, TaskBoardProject
from src.db.models import Decision, Project
from src.db.session import get_db
from src.events import emit
from src.scribe import decisions as journal

router = APIRouter(prefix="/api/decisions", tags=["decisions"])

MAX_LISTED = 500


class DecisionUpdate(RequestModel):
    """Only the fields sent change. How long each may be is checked in src/scribe/decisions.py."""
    model_config = ConfigDict(extra="forbid")

    title: Optional[str] = None
    decision_made: Optional[str] = None
    rationale: Optional[str] = None
    context: Optional[str] = None
    options_considered: Optional[list[str]] = None
    revisit_trigger: Optional[str] = None
    made_by: Optional[str] = None
    date: Optional[Day] = None


class DecisionCreate(DecisionUpdate):
    project_id: uuid.UUID
    # The ID (D-012) of the project's earlier decision whose place this one takes
    instead_of: Optional[str] = None


class DecisionItem(BaseModel):
    id: uuid.UUID
    ref: Optional[str]            # D-012. None until the first sync, for a row an import added
    project: TaskBoardProject
    date: Day
    title: str
    decision_made: str
    rationale: str
    context: Optional[str]
    options_considered: list[str]
    revisit_trigger: Optional[str]
    made_by: Optional[str]
    replaced_by: Optional[str]    # None: it stands
    replaces: list[str]


class DecisionList(BaseModel):
    total: int                    # how many there are; `decisions` holds at most `limit`
    decisions: list[DecisionItem]


async def _items(db: AsyncSession, rows: list[tuple[Decision, Project]]) -> list[DecisionItem]:
    replaces = await journal.replaced_ones(db, {project.id for _, project in rows})
    return [DecisionItem(
        id=d.id, ref=d.apex_decision_id, project=TaskBoardProject.model_validate(project), date=d.date,
        title=d.title, decision_made=d.decision_made, rationale=d.rationale, context=d.context,
        options_considered=list(d.options_considered or []), revisit_trigger=d.revisit_trigger,
        made_by=d.made_by, replaced_by=d.replaced_by,
        replaces=replaces.get((project.id, d.apex_decision_id), [])) for d, project in rows]


def _refused(problem: journal.DecisionProblem) -> HTTPException:
    return HTTPException(status_code=problem.status, detail=str(problem))


@router.get("", response_model=DecisionList)
async def list_decisions(project_id: uuid.UUID | None = None, q: SafeText = "", standing: bool = False,
                         limit: int = Query(default=MAX_LISTED, ge=1, le=MAX_LISTED),
                         offset: int = Query(default=0, ge=0, le=1_000_000),
                         db: AsyncSession = Depends(get_db)):
    """The decisions of every project that isn't deleted, or of one, the newest first. q: words that
    must all be in it. standing: without those a later decision replaced."""
    query = journal.listing(project_id, q, standing)
    total = await db.scalar(select(func.count()).select_from(query.order_by(None).subquery()))
    rows = [(d, project) for d, project in await db.execute(query.limit(limit).offset(offset))]
    return DecisionList(total=total, decisions=await _items(db, rows))


@router.get("/{ref}", response_model=DecisionItem)
async def get_decision(ref: SafeText, project_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """One of a project's decisions by its ID, also written as d-12 or 12."""
    project = await db.scalar(select(Project).where(Project.id == project_id, Project.deleted_at.is_(None)))
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found")
    decision = await journal.find(db, project.id, ref)
    if decision is None:
        raise HTTPException(status_code=404, detail="There is no such decision on this project.")
    return (await _items(db, [(decision, project)]))[0]


@router.post("", response_model=DecisionItem, status_code=201)
async def create_decision(data: DecisionCreate, db: AsyncSession = Depends(get_db)):
    project = await journal.locked_project(db, Project.id == data.project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found")
    try:
        decision = await journal.record(
            db, project, data.model_dump(exclude={"project_id", "instead_of"}), data.instead_of)
    except journal.DecisionProblem as e:
        raise _refused(e) from None
    await db.commit()
    await emit("decision.created", "api", module="scribe", project_id=project.id,
               payload={"decision_id": str(decision.id), "ref": decision.apex_decision_id})
    return (await _items(db, [(decision, project)]))[0]


async def _to_change(db: AsyncSession, decision_id: uuid.UUID) -> tuple[Decision, Project]:
    """The decision and its project, which is locked first, as every write to it does."""
    project = await journal.locked_project(db, Project.id == select(Decision.project_id).where(
        Decision.id == decision_id).scalar_subquery())
    decision = await db.get(Decision, decision_id) if project else None
    if decision is None:
        raise HTTPException(status_code=404, detail="Decision not found")
    return decision, project


@router.patch("/{decision_id}", response_model=DecisionItem)
async def update_decision(decision_id: uuid.UUID, data: DecisionUpdate, db: AsyncSession = Depends(get_db)):
    """Corrects how it is written down. To decide otherwise, add one with instead_of."""
    decision, project = await _to_change(db, decision_id)
    try:
        journal.change(project, decision, data.model_dump(exclude_unset=True))
    except journal.DecisionProblem as e:
        raise _refused(e) from None
    await db.commit()
    await emit("decision.updated", "api", module="scribe", project_id=project.id,
               payload={"decision_id": str(decision.id), "ref": decision.apex_decision_id,
                        "fields": sorted(data.model_fields_set)})
    return (await _items(db, [(decision, project)]))[0]


@router.delete("/{decision_id}", response_model=MessageResponse)
async def delete_decision(decision_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """For one logged by mistake. What it had replaced stands again."""
    decision, project = await _to_change(db, decision_id)
    ref = decision.apex_decision_id
    await journal.remove(db, project, decision)
    await db.commit()
    await emit("decision.deleted", "api", module="scribe", project_id=project.id,
               payload={"decision_id": str(decision_id), "ref": ref})
    return {"message": "Decision deleted"}
