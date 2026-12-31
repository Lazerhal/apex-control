"""GET /api/kill-scores: each project's kill score with its reasons and evidence, for the Reports page.

Worked out on request (src/kill_score.py, rules in src/kill_rules.py) and only read: nothing here
parks, pauses or closes a project.
"""
import uuid
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.schemas import TaskBoardProject
from src.db.models import Project
from src.db.session import get_db
from src.kill_rules import FLAG_AT, RETIRE_AT, VERDICTS
from src.kill_score import Scored, score_all

router = APIRouter(prefix="/api/kill-scores", tags=["kill-scores"])


class KillPart(BaseModel):
    id: Literal["work", "money", "use", "upkeep"]
    state: Literal["judged", "unknown", "left-out"]
    points: float  # 0 unless judged
    weight: int
    reason: str
    evidence: list[str]


class KillFinding(BaseModel):
    """The project's newest kill-score finding on the Findings page."""
    id: uuid.UUID
    status: str
    # When Hunter rejected it or marked it done, while the job goes by that answer
    answered_at: datetime | None


class KillScore(BaseModel):
    project: TaskBoardProject
    stage: str
    verdict: Literal[VERDICTS]
    score: int | None  # None: too little data, or a new project
    summary: str
    parts: list[KillPart]
    missing: list[str]  # what APEX would need to judge the unknown parts
    finding: KillFinding | None


class KillScoresResponse(BaseModel):
    at: datetime
    flag_at: int
    retire_at: int
    projects: list[KillScore]  # flagged ones first, the highest score first
    decided: list[TaskBoardProject]  # parked or retired: not scored


def _ref(p: Project) -> TaskBoardProject:
    return TaskBoardProject(id=p.id, apex_id=p.apex_id, key=p.key, name=p.name)


def _item(scored: Scored, now: datetime) -> KillScore:
    judged, finding = scored.judged, scored.finding
    return KillScore(
        project=_ref(scored.project), stage=scored.project.stage, verdict=judged.verdict,
        score=judged.score, summary=judged.summary, missing=judged.missing,
        parts=[KillPart(id=p.id, state=p.state, points=p.points, weight=p.weight, reason=p.reason,
                        evidence=p.evidence) for p in judged.parts],
        finding=KillFinding(id=finding.id, status=finding.status or "new",
                            answered_at=scored.answered_at(now)) if finding else None)


@router.get("", response_model=KillScoresResponse)
async def get_kill_scores(db: AsyncSession = Depends(get_db)):
    # One snapshot for every query, as GET /api/reports
    await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    scores = await score_all(db)
    return KillScoresResponse(at=scores.at, flag_at=FLAG_AT, retire_at=RETIRE_AT,
                              projects=[_item(s, scores.at) for s in scores.projects],
                              decided=[_ref(p) for p in scores.decided])
