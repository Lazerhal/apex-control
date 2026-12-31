"""The prototype scorecard (src/prototype_score.py, rules in src/prototype_rules.py): GET lists the new
builds, each with its five lines; PUT and DELETE set and drop Hunter's own value for a line."""
import uuid
from datetime import date, datetime
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictInt
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from src import prototype_rules as rules
from src import prototype_score
from src.api.routers.approvals import owner
from src.api.schemas import RequestModel, TaskBoardProject
from src.auth import get_current_user_or_bot
from src.db.models import Project
from src.db.session import get_db
from src.events import emit

router = APIRouter(prefix="/api/prototype-scores", tags=["prototype-scores"])

LineId = Literal[tuple(rules.BY_ID)]


class OwnValue(RequestModel):
    """Hunter's own value for one line. Higher is better."""
    model_config = ConfigDict(extra="forbid")

    value: StrictInt = Field(ge=rules.LOWEST, le=rules.HIGHEST)
    reason: str = Field(default="", max_length=rules.MAX_REASON)


class PrototypeLine(BaseModel):
    id: LineId
    name: str
    about: str
    value: Optional[int]  # None: not known, or it doesn't count
    by: Optional[Literal["hunter", "apex"]]
    counts: bool  # False: it makes no sense for this build
    reason: str  # what APEX goes by, also when Hunter's own value counts
    evidence: list[str]
    worked_out: Optional[int]  # what APEX makes of it
    own_reason: str


class PrototypeScore(BaseModel):
    project: TaskBoardProject
    stage: str
    started: date  # its first commit
    days: int  # since then
    looked: Optional[date]  # when its code was last looked at
    result: Literal[rules.RESULTS]
    score: Optional[int]  # None: too little to go on
    # Where the score would land with the lowest and highest values for what isn't known
    low: int
    high: int
    summary: str
    # The local model's sentences, when it wrote ones that can stand
    went_well: Optional[str]
    holds_back: Optional[str]
    next_step: str
    lines: list[PrototypeLine]


class UnsureProject(BaseModel):
    """One that may be a new build: APEX can't tell when its first commit was."""
    project: TaskBoardProject
    why: str


class PrototypeScoresResponse(BaseModel):
    at: datetime
    new_days: int
    builds: list[PrototypeScore]  # the newest first
    unsure: list[UnsureProject]


def _ref(p: Project) -> TaskBoardProject:
    return TaskBoardProject(id=p.id, apex_id=p.apex_id, key=p.key, name=p.name)


def _item(build: prototype_score.Build) -> PrototypeScore:
    card, words = build.card, build.words
    return PrototypeScore(
        project=_ref(build.project), stage=build.project.stage, started=build.facts.started,
        days=build.days, looked=build.memory.looked, result=card.result, score=card.score, low=card.low,
        high=card.high, summary=card.summary, went_well=words.get(rules.GOOD),
        holds_back=words.get(rules.BAD), next_step=card.next_step,
        lines=[PrototypeLine(
            id=one.line.id, name=one.line.name, about=one.line.about, value=one.value, by=one.by,
            counts=one.counts, reason=one.reason, evidence=one.evidence, worked_out=one.worked_out,
            own_reason=one.own_reason) for one in card.lines])


async def _all(db: AsyncSession) -> PrototypeScoresResponse:
    # One snapshot for every query, as GET /api/reports
    await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    found = await prototype_score.scorecards(db)
    return PrototypeScoresResponse(
        at=found.at, new_days=rules.NEW_DAYS, builds=[_item(build) for build in found.builds],
        unsure=[UnsureProject(project=_ref(project), why=why) for project, why in found.unsure])


def hunter(request: Request, user: dict = Depends(get_current_user_or_bot)) -> None:
    """His own values count as his word, so nobody else may give them."""
    try:
        owner(request, user)
    except HTTPException as e:
        raise HTTPException(status_code=e.status_code,
                            detail="Only Hunter may change a scorecard") from None


async def _changed(project_id: uuid.UUID, found: bool, line: str, value: int | None,
                   db: AsyncSession) -> PrototypeScoresResponse:
    if not found:
        raise HTTPException(status_code=404, detail="Project not found")
    await emit("prototype.value_set" if value else "prototype.value_dropped", "api", module="oracle",
               project_id=project_id, target=line, payload={"line": line, "value": value})
    return await _all(db)


@router.get("", response_model=PrototypeScoresResponse)
async def list_scores(db: AsyncSession = Depends(get_db)):
    """Every new build's scorecard, worked out now from what APEX stores."""
    return await _all(db)


@router.put("/{project_id}/{line}", response_model=PrototypeScoresResponse,
            dependencies=[Depends(hunter)])
async def set_own_value(project_id: uuid.UUID, line: LineId, data: OwnValue,
                        db: AsyncSession = Depends(get_db)):
    """Hunter's own value for one line: it counts instead of the one worked out, until he drops it."""
    return await _changed(project_id, await prototype_score.set_own(project_id, line, data.value, data.reason),
                          line, data.value, db)


@router.delete("/{project_id}/{line}", response_model=PrototypeScoresResponse,
               dependencies=[Depends(hunter)])
async def drop_own_value(project_id: uuid.UUID, line: LineId, db: AsyncSession = Depends(get_db)):
    """Takes Hunter's own value away: the one worked out counts again."""
    return await _changed(project_id, await prototype_score.drop_own(project_id, line), line, None, db)
