"""The idea pipeline (src/idea_gates.py): GET says where every idea stands and what comes next, POST /move
sets one aside or picks it up again, and POST /start asks for its project's first build (src/first_build.py)."""
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src import approval_rules, approvals, first_build, idea_build, idea_gates
from src.api.idea_gate_schemas import IdeaGate, IdeaMove, IdeaMoved, IdeaStart
from src.api.routers.approvals import owner
from src.api.routers.idea_specs import _idea
from src.api.schemas import IdeaBuildFiled
from src.auth import get_current_user_or_bot
from src.db.models import Idea
from src.db.session import get_db
from src.events import emit

router = APIRouter(prefix="/api/idea-gates", tags=["ideas"])


def hunter(request: Request, user: dict = Depends(get_current_user_or_bot)) -> str:
    """Who decided: the dashboard's owner, or Austin passing on his message."""
    try:
        return owner(request, user)[0]
    except HTTPException as e:
        raise HTTPException(status_code=e.status_code,
                            detail="Only Hunter decides what becomes of an idea") from None


def _view(idea: Idea, now: idea_gates.Standing) -> IdeaGate:
    return IdeaGate(
        idea_id=str(idea.id), ref=idea_build.ref(idea.id), title=idea.title, status=idea.status or "new",
        score_total=idea.score_total, recommendation=idea.recommendation, stage=now.stage,
        waits_for=now.waits_for, now=now.now, next=now.next, request=now.request, url=now.url, can=list(now.can))


@router.get("", response_model=list[IdeaGate])
async def list_gates(db: AsyncSession = Depends(get_db)):
    """Every idea: those that wait for Hunter first, then those APEX works on, then the rest."""
    ideas = list(await db.scalars(select(Idea).where(Idea.deleted_at.is_(None))))
    return [_view(idea, now) for idea, now in await idea_gates.standings(db, ideas)]


async def _gate(db: AsyncSession, idea: Idea) -> IdeaGate:
    ((_, now),) = await idea_gates.standings(db, [idea])
    return _view(idea, now)


@router.get("/{idea_id}", response_model=IdeaGate)
async def get_gate(idea_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    return await _gate(db, await _idea(db, idea_id))


@router.post("/{idea_id}/move", response_model=IdeaMoved)
async def move_idea(idea_id: uuid.UUID, data: IdeaMove, who: str = Depends(hunter),
                    db: AsyncSession = Depends(get_db)):
    """To the backlog, dropped, or picked up again. Safe to send again."""
    idea = await _idea(db, idea_id, lock=True)
    before = idea.status or "new"
    try:
        changed = await idea_gates.move(db, idea, data.to)
    except idea_build.BuildRefused as e:
        raise HTTPException(status_code=e.status, detail=e.detail) from None
    after = idea.status  # before it is read again: another step can have come since
    await db.refresh(idea)
    if changed:
        await emit("idea.moved", "api", module="core", actor=who[:50],
                   payload={"idea_id": str(idea_id), "from": before, "to": after})
    return IdeaMoved(changed=changed, gate=await _gate(db, idea))


@router.post("/{idea_id}/start", response_model=IdeaBuildFiled, status_code=status.HTTP_201_CREATED,
             dependencies=[Depends(hunter)])
async def start_build(idea_id: uuid.UUID, data: IdeaStart, db: AsyncSession = Depends(get_db)):
    """Files the request for the first build (L2). Forge gets it once he approves, and opens a PR."""
    idea = await _idea(db, idea_id, lock=True)
    try:
        plan = await first_build.make_plan(db, idea, data.task)
        req = await first_build.request(db, idea, plan, requested_by="hunter")
    except (idea_build.BuildRefused, approvals.Refused) as e:
        raise HTTPException(status_code=e.status, detail=e.detail) from None
    return IdeaBuildFiled(key=approval_rules.key(req.number), level=req.level, status=req.status,
                          idea_ref=idea_build.ref(idea_id))
