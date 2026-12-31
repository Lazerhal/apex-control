"""An idea's score (src/idea_score.py, rules in src/idea_rules.py): GET shows it factor by factor,
PUT and DELETE set and drop Hunter's own value for a factor, POST has the idea scored again."""
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src import idea_rules as rules
from src import idea_score
from src.api.idea_score_schemas import FactorId, IdeaFactor, IdeaScore, OwnValue
from src.api.routers.approvals import owner
from src.auth import get_current_user_or_bot
from src.db.models import Idea
from src.db.session import get_db
from src.idea_build import SPEC_READY, ref

router = APIRouter(prefix="/api/ideas/{idea_id}/score", tags=["ideas"])


def _view(idea: Idea) -> IdeaScore:
    kept = idea.score_breakdown if isinstance(idea.score_breakdown, dict) else {}
    result = idea_score.judged(idea)
    # A breakdown is also there while a first score is only asked for, or its first tries failed
    looked_at = bool(kept.get("basis")) or any(v.value is not None for v in result.factors)
    at, problem = kept.get("scored_at"), kept.get("problem")
    return IdeaScore(
        idea_ref=ref(idea.id), state=result.state if looked_at else "none",
        total=result.total, recommendation=result.recommendation,
        low=result.low if looked_at else None, high=result.high if looked_at else None,
        explanation=result.explanation if looked_at else None,
        next_step=(rules.next_step(result, ref(idea.id), idea.status == SPEC_READY)
                   if looked_at else None),
        factors=[IdeaFactor(
            id=v.factor.id, name=v.factor.name, weight=v.factor.weight, value=v.value,
            points=v.points, by=v.by, reason=v.reason if looked_at else "Not looked at yet",
            quote=v.quote, suggested=v.suggested, suggested_reason=v.suggested_reason,
            best=v.factor.best, worst=v.factor.worst, ask=v.factor.ask) for v in result.factors],
        waiting=idea_score.waiting(idea),
        problem=problem if isinstance(problem, str) else None,
        scored_at=at if isinstance(at, str) else None)


async def _change(db: AsyncSession, idea_id: uuid.UUID, change) -> IdeaScore:
    """Makes the change on the locked idea, and answers with the score as it is then."""
    idea = await idea_score.locked(db, idea_id)
    if idea is None:
        raise HTTPException(status_code=404, detail="Idea not found")
    change(idea)
    await db.commit()
    await db.refresh(idea)
    return _view(idea)


def hunter(request: Request, user: dict = Depends(get_current_user_or_bot)) -> None:
    """His own values and his asking count as his word, so nobody else may give them."""
    try:
        owner(request, user)
    except HTTPException as e:
        raise HTTPException(status_code=e.status_code,
                            detail="Only Hunter may change an idea's score") from None


@router.get("", response_model=IdeaScore)
async def get_score(idea_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    idea = (await db.execute(select(Idea).where(Idea.id == idea_id, Idea.deleted_at.is_(None)))
            ).scalar_one_or_none()
    if idea is None:
        raise HTTPException(status_code=404, detail="Idea not found")
    return _view(idea)


@router.post("", response_model=IdeaScore, dependencies=[Depends(hunter)])
async def score_again(idea_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """The idea-scores job (every 5 minutes) asks the local model again. Hunter's own values stay.
    409 for an idea that is decided already."""
    def ask(idea: Idea) -> None:
        if idea.status in idea_score.DECIDED:
            raise HTTPException(status_code=409, detail=f"It is {idea.status}: it isn't scored again")
        idea_score.ask_again(idea)
    return await _change(db, idea_id, ask)


@router.put("/{factor_id}", response_model=IdeaScore, dependencies=[Depends(hunter)])
async def set_own_value(idea_id: uuid.UUID, factor_id: FactorId, data: OwnValue,
                        db: AsyncSession = Depends(get_db)):
    """Hunter's own value for one factor: it counts instead of the model's, also when the idea is
    scored again."""
    return await _change(db, idea_id,
                         lambda idea: idea_score.set_own(idea, factor_id, data.value, data.reason))


@router.delete("/{factor_id}", response_model=IdeaScore, dependencies=[Depends(hunter)])
async def drop_own_value(idea_id: uuid.UUID, factor_id: FactorId, db: AsyncSession = Depends(get_db)):
    """Takes Hunter's own value away: the model's suggestion counts again."""
    return await _change(db, idea_id, lambda idea: idea_score.drop_own(idea, factor_id))
