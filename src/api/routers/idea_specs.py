"""An idea's build spec (src/idea_spec.py): GET shows it, PUT saves Hunter's own text, and the POSTs
approve it or ask for another draft (src/idea_build.py). The first draft is asked for with
POST /api/ideas/{id}/build."""
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src import approval_rules, approvals, idea_aside, idea_build, idea_spec
from src.api.idea_spec_schemas import (IdeaSpec, SpecApprove, SpecChange, SpecRedraft,
                                       SpecRedraftFiled, SpecRequest, SpecVersion, SpecVersionText)
from src.api.routers.approvals import owner
from src.auth import get_current_user_or_bot
from src.db.models import Idea
from src.db.session import get_db
from src.events import emit

router = APIRouter(prefix="/api/ideas/{idea_id}/spec", tags=["ideas"])


def hunter(request: Request, user: dict = Depends(get_current_user_or_bot)) -> str:
    """Who decided: the dashboard's owner or Austin passing on his message. His text, his approval and
    his comments count as his word, so nobody else may give them."""
    try:
        return owner(request, user)[0]
    except HTTPException as e:
        raise HTTPException(status_code=e.status_code,
                            detail="Only Hunter may change or approve a spec") from None


async def _idea(db: AsyncSession, idea_id: uuid.UUID, lock: bool = False) -> Idea:
    query = select(Idea).where(Idea.id == idea_id, Idea.deleted_at.is_(None))
    idea = (await db.execute(query.with_for_update() if lock else query)).scalar_one_or_none()
    if idea is None:
        raise HTTPException(status_code=404, detail="Idea not found")
    return idea


def _fields(version: idea_spec.Version) -> dict:
    return {"number": version.number, "at": version.at, "comment": version.comment,
            "by": idea_spec.HUNTER if version.by == idea_spec.HUNTER else idea_spec.MODEL}


def _now(idea: Idea) -> idea_spec.Version | None:
    """The newest version. A text on an idea that has no spec by its status is none yet, as every
    step here has it."""
    has_one = idea.status in idea_build.NO_NEW_SPEC or (
        idea.status == idea_aside.BACKLOG and idea_aside.before(idea) in idea_spec.WITH_SPEC)
    return idea_spec.current(idea) if has_one else None


async def _view(db: AsyncSession, idea: Idea) -> IdeaSpec:
    now = _now(idea)
    # One in the backlog without a spec can still get one: asking for it takes the idea out of there
    closed = idea.status in idea_build.NO_NEW_SPEC - idea_spec.WITH_SPEC or (
        idea.status == idea_aside.BACKLOG and now is not None)
    # One that is only there to read still says that he approved it
    given = idea_spec.stands(idea) if closed else idea_spec.approval(idea)
    req = None if closed else await idea_build.open_request(db, idea.id)
    if req and idea_build.gone(idea, req.proposed_action or {}):
        req = None  # left over: no draft would come of it
    return IdeaSpec(
        idea_ref=idea_build.ref(idea.id), idea_status=idea.status or "new",
        state="none" if now is None else "approved" if given else "ready", closed=closed,
        now=now and SpecVersionText(text=now.text, **_fields(now)),
        missing=idea_spec.missing(now.text) if now else [],
        approved_at=given.get("at") if given else None,
        earlier=[SpecVersion(**_fields(one)) for one in idea_spec.earlier(idea)],
        request=req and SpecRequest(key=approval_rules.key(req.number), level=req.level,
                                    approved=req.status == "approved",
                                    comment=(req.proposed_action or {}).get("comment")))


@router.get("", response_model=IdeaSpec)
async def get_spec(idea_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    return await _view(db, await _idea(db, idea_id))


@router.get("/versions/{number}", response_model=SpecVersionText)
async def get_version(idea_id: uuid.UUID, number: int, db: AsyncSession = Depends(get_db)):
    idea = await _idea(db, idea_id)
    now = _now(idea)
    kept = {one.number: one for one in [*reversed(idea_spec.earlier(idea)), *([now] if now else [])]}
    if number not in kept:
        raise HTTPException(status_code=404, detail=(
            f"No version {number} of the spec for {idea_build.ref(idea_id)}. "
            + (f"Kept: {', '.join(map(str, kept))}" if kept else "It has no spec yet")))
    return SpecVersionText(text=kept[number].text, **_fields(kept[number]))


async def _change(db: AsyncSession, idea_id: uuid.UUID, change) -> IdeaSpec:
    """Hunter's own step. A draft he asked for before it isn't wanted any more."""
    idea = await _idea(db, idea_id, lock=True)
    before = idea.clarification_state
    try:
        change(idea)
    except idea_spec.SpecRefused as e:
        raise HTTPException(status_code=409, detail=f"{idea_build.ref(idea_id)}: {e}") from None
    if idea.clarification_state != before:
        await idea_build.end_redrafts(db, idea)
    await db.commit()
    await db.refresh(idea)
    return await _view(db, idea)


@router.put("", response_model=IdeaSpec, dependencies=[Depends(hunter)])
async def change_spec(idea_id: uuid.UUID, data: SpecChange, db: AsyncSession = Depends(get_db)):
    """Hunter's own text becomes the next version, and waits for his approval. 409 when another
    version came in since the one he started from."""
    return await _change(db, idea_id, lambda idea: idea_spec.change(idea, data.text, data.base))


@router.post("/approve", response_model=IdeaSpec)
async def approve_spec(idea_id: uuid.UUID, data: SpecApprove, who: str = Depends(hunter),
                       db: AsyncSession = Depends(get_db)):
    """Hunter approves the version he read: the scaffold step may start from it, with its own
    approval (idea.scaffold, L3). Nothing else happens. Safe to send again."""
    before = None

    def approve(idea: Idea) -> None:
        nonlocal before
        before = idea_spec.approval(idea)
        idea_spec.approve(idea, data.version, who)
    view = await _change(db, idea_id, approve)
    if before is None:
        await emit("idea.spec_approved", "api", module="core", actor=who[:50],
                   payload={"idea_id": str(idea_id), "version": data.version})
    return view


@router.post("/redraft", response_model=SpecRedraftFiled, status_code=status.HTTP_201_CREATED)
async def redraft_spec(idea_id: uuid.UUID, data: SpecRedraft, who: str = Depends(hunter),
                       db: AsyncSession = Depends(get_db)):
    """Asks for another draft (idea.to_spec, at its level): with a comment the spec there is with that
    changed, without one a new one from the idea as it is now."""
    idea = await _idea(db, idea_id, lock=True)
    was_approved = idea_spec.approval(idea) is not None
    try:
        req = await idea_build.request_redraft(db, idea, data.comment, requested_by="hunter",
                                               base=data.base)
    except (idea_build.BuildRefused, approvals.Refused) as e:
        raise HTTPException(status_code=e.status, detail=e.detail) from None
    return SpecRedraftFiled(key=approval_rules.key(req.number), level=req.level, status=req.status,
                            idea_ref=idea_build.ref(idea_id), base=req.proposed_action["base"],
                            reopened=was_approved and idea_spec.approval(idea) is None)
