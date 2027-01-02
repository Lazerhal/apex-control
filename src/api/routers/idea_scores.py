"""An idea's score (src/idea_score.py, rules in src/idea_rules.py): GET shows it factor by factor,
PUT and DELETE set and drop Hunter's own value for a factor, POST has the idea scored again."""
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src import approvals, idea_aside, idea_score
from src import idea_rules as rules
from src.api.idea_score_schemas import FactorId, IdeaFactor, IdeaScore, OwnValue
from src.api.routers.approvals import owner
from src.auth import get_current_user_or_bot
from src.db.models import Idea
from src.db.session import get_db
from src.idea_build import ref

router = APIRouter(prefix="/api/ideas/{idea_id}/score", tags=["ideas"])


async def _view(db: AsyncSession, idea: Idea) -> IdeaScore:
    kept = idea.score_breakdown if isinstance(idea.score_breakdown, dict) else {}
    result, known = idea_score.judged(idea), idea_score.looked_at(idea)
    automatic = (await approvals.type_level(db, idea_score.KIND)).level == "L4"
    at, problem = kept.get("scored_at"), kept.get("problem")
    return IdeaScore(
        idea_ref=ref(idea.id), state=result.state if known else "none",
        total=result.total, recommendation=result.recommendation,
        low=result.low if known else None, high=result.high if known else None,
        explanation=result.explanation if known else None,
        # Nothing to do any more for an idea that is decided
        next_step=(rules.next_step(result, ref(idea.id), idea_aside.with_spec(idea))
                   if known and idea.status not in idea_score.DECIDED else None),
        factors=[IdeaFactor(
            id=v.factor.id, name=v.factor.name, weight=v.factor.weight, value=v.value,
            points=v.points, by=v.by, reason=v.reason, quote=v.quote, suggested=v.suggested,
            suggested_reason=v.suggested_reason, best=v.factor.best, worst=v.factor.worst,
            ask=v.factor.ask) for v in result.factors],
        waiting=idea_score.waiting(idea, automatic), asked=idea_score.was_asked(idea),
        questions_open=idea_score.questions_open(idea), decided=idea.status in idea_score.DECIDED,
        problem=problem if isinstance(problem, str) else None,
        scored_at=at if isinstance(at, str) else None)


async def _change(db: AsyncSession, idea_id: uuid.UUID, change) -> IdeaScore:
    """Makes the change on the locked idea, and answers with the score as it is then. 409 for an idea
    that is decided: its score stays as it was then."""
    idea = await idea_score.locked(db, idea_id)
    if idea is None:
        raise HTTPException(status_code=404, detail="Idea not found")
    if idea.status in idea_score.DECIDED:
        raise HTTPException(status_code=409, detail=f"The idea is {idea.status}: its score stays as it is")
    change(idea)
    await db.commit()
    await db.refresh(idea)
    return await _view(db, idea)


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
    return await _view(db, idea)


@router.post("", response_model=IdeaScore, dependencies=[Depends(hunter)])
async def score_again(idea_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """The idea-scores job (every 5 minutes) asks the local model again. Hunter's own values stay."""
    return await _change(db, idea_id, idea_score.ask_again)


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
