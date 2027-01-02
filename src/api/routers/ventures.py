"""The Ventures page's data: each business role's view, and the drafts it prepared (src/ventures).

A draft is an approval request, so it is approved, rejected and marked as posted (an outcome of ok)
through /api/approvals. Here Hunter reads and changes its words. Nothing here sends anything."""
import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src import approval_rules as rules
from src import approvals
from src.api.routers.approvals import _find, owner
from src.api.schemas import SafeText
from src.api.ventures_schemas import DraftChange, VentureDraft, VentureRequest, VentureRole, Ventures
from src.auth import get_current_user_or_bot
from src.db.models import ApprovalRequest, Project
from src.db.session import AsyncSessionLocal, get_db
from src.ventures import drafts
from src.ventures.base import Line, Role
from src.ventures.roles import BY_ID, ROLES

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/ventures", tags=["ventures"])


def _draft(req: ApprovalRequest, project_key: str | None, draft: drafts.Stored) -> VentureDraft:
    role = BY_ID[draft.role]
    return VentureDraft(
        id=req.id, key=rules.key(req.number), state=drafts.state(req), status=req.status, level=req.level,
        role=role.id, role_name=role.name, kind_name=drafts.kind_name(draft), project_key=project_key,
        private=role.private, after=role.what_follows(draft.kind, req.level), created_at=req.created_at,
        expires_at=req.expires_at,
        responded_at=req.responded_at, response_note=req.response_note,
        **draft.model_dump(include={"kind", "where", "subject", "text", "why", "sources", "version", "handed",
                                    "filed_text", "filed_subject"}))


def _is_hunter(request: Request, user: dict) -> bool:
    try:
        owner(request, user)
    except HTTPException:
        return False
    return True


def _for(request: Request, user: dict, found: list[VentureDraft]) -> list[VentureDraft]:
    """The drafts there are for who asks: the private ones are Hunter's alone."""
    hunter = _is_hunter(request, user)
    return [draft for draft in found if hunter or not draft.private]


async def _lines(role: Role) -> tuple[list[Line], bool]:
    """The role's view, and whether it could not be made."""
    if role.view is None:
        return [], False
    try:
        async with AsyncSessionLocal() as db:
            return await role.view(db), False
    except Exception:  # one role's trouble must not cost the page the others, or the drafts
        logger.exception("The view of the Ventures role %s could not be made", role.name)
        return [], True


@router.get("", response_model=Ventures)
async def get_ventures(request: Request, db: AsyncSession = Depends(get_db),
                       user: dict = Depends(get_current_user_or_bot)):
    await approvals.expire_due(db)
    found = [_draft(*one) for one in await drafts.listed(db)]
    waiting = [(req, key) for req, key in (await db.execute(
        select(ApprovalRequest, Project.key).outerjoin(Project, Project.id == ApprovalRequest.project_id)
        .where(ApprovalRequest.status.in_(tuple(rules.OPEN))).order_by(ApprovalRequest.number))).all()
        # A draft that isn't listed is a deleted project's: no use any more
        if drafts.of(req) is None]
    roles = []
    for role in ROLES:
        lines, unread = await _lines(role)
        roles.append(VentureRole(
            id=role.id, name=role.name, title=role.title, who=role.who, about=role.about,
            kinds=list(role.kinds.values()), lines=lines, unread=unread,
            requests=[VentureRequest(key=rules.key(req.number), type=req.type, level=req.level, title=req.title,
                                     project_key=key, created_at=req.created_at)
                      for req, key in waiting if role.takes(req.type)]))
    return Ventures(roles=roles, drafts=_for(request, user, found))


@router.get("/drafts", response_model=list[VentureDraft])
async def list_drafts(request: Request, db: AsyncSession = Depends(get_db),
                      user: dict = Depends(get_current_user_or_bot)):
    """The drafts alone, in the page's order."""
    await approvals.expire_due(db)
    return _for(request, user, [_draft(*one) for one in await drafts.listed(db)])


async def _one(db: AsyncSession, ref: str, lock: bool = False):
    req, key = await _find(db, ref, lock=lock)
    if (draft := drafts.of(req)) is None:
        raise HTTPException(status_code=404, detail=f"{rules.key(req.number)} is no Ventures draft")
    return req, key, draft


@router.get("/drafts/{ref}", response_model=VentureDraft)
async def get_draft(ref: SafeText, request: Request, db: AsyncSession = Depends(get_db),
                    user: dict = Depends(get_current_user_or_bot)):
    await approvals.expire_due(db)
    req, key, draft = await _one(db, ref)
    if drafts.is_private(draft) and not _is_hunter(request, user):
        raise HTTPException(status_code=403, detail="Only Hunter may read this draft")
    return _draft(req, key, draft)


@router.patch("/drafts/{ref}", response_model=VentureDraft)
async def change_draft(ref: SafeText, data: DraftChange, request: Request, db: AsyncSession = Depends(get_db),
                       user: dict = Depends(get_current_user_or_bot)):
    """Hunter's own words for a draft that waits. It goes on waiting for his approval. 409 when it
    was changed since the version he started from, or doesn't wait any more."""
    try:
        actor, _ = owner(request, user)
    except HTTPException as e:
        raise HTTPException(status_code=e.status_code, detail="Only Hunter may change a draft") from None
    await approvals.expire_due(db)
    req, key, _ = await _one(db, ref, lock=True)
    try:
        draft = await drafts.change(db, req, key, text=data.text, subject=data.subject, base=data.base,
                                    actor=actor)
    except drafts.DraftRefused as e:
        raise HTTPException(status_code=409, detail=str(e)) from None
    return _draft(req, key, draft)
