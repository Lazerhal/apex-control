"""Forge change requests: a request to change one project, followed from queue to merge."""
from datetime import datetime, timezone
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src import grok_trial
from src.api.schemas import (ChangeRequestCreate, ChangeRequestResponse, ChangeRequestUpdate,
                             CRStatus, ProjectKeyRef, SafeText)
from src.auth import get_current_user_or_bot
from src.db.models import ChangeRequest, Project, not_parked
from src.db.session import get_db
from src.events import emit
from src.forge_rules import FINISHED, TRANSITIONS, can_transition, model_refusal

router = APIRouter(prefix="/api/change-requests", tags=["change-requests"])


def _response(cr: ChangeRequest, project_key: str) -> ChangeRequestResponse:
    fields = {name: getattr(cr, name) for name in ChangeRequestResponse.model_fields
              if name != "project_key"}
    return ChangeRequestResponse(**fields, project_key=project_key)


def _requester(user: dict) -> str:
    return str(user.get("sub") or "unknown")[:100]


async def _find(db: AsyncSession, ref: str, lock: bool = False) -> tuple[ChangeRequest, str]:
    """The change request with this id or key (e.g. GGD-14), and its project's key. 404 if none."""
    query = (select(ChangeRequest, Project.key)
             .join(Project, Project.id == ChangeRequest.project_id)
             .where(Project.deleted_at.is_(None)))
    try:
        query = query.where(ChangeRequest.id == uuid.UUID(ref))
    except ValueError:
        query = query.where(ChangeRequest.key == ref.upper())
    if lock:
        # Status changes to one request take turns, so each is checked against the latest status
        query = query.with_for_update(of=ChangeRequest)
    row = (await db.execute(query)).one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Change request not found")
    return row[0], row[1]


# Only a person signed in to the dashboard may approve: the bot cannot
HUMAN_ONLY = frozenset({"approved"})
# Only the worker starts a build, from the queue: a request set to building by hand would
# never be picked up
WORKER_ONLY = frozenset({"building"})


async def _change_status(db: AsyncSession, cr: ChangeRequest, project_key: str, new: str | None,
                         user: dict, changes: dict | None = None) -> ChangeRequestResponse:
    old = cr.status
    actor = _requester(user)
    if new is not None and not can_transition(old, new):
        raise HTTPException(status_code=409, detail=f"Cannot change status from {old} to {new}")
    if new in WORKER_ONLY:
        raise HTTPException(status_code=409,
                            detail=f"Only the Forge worker changes status from {old} to {new}")
    if new in HUMAN_ONLY and user.get("type") == "bot":
        raise HTTPException(status_code=403, detail=f"Only a dashboard user may set {new}")
    if new is None and not TRANSITIONS[old]:
        raise HTTPException(status_code=409, detail=f"A {old} change request cannot be edited")
    if new == "queued":
        cr.error = None  # a retry starts clean, unless this same change sets an error
    for field, value in (changes or {}).items():
        setattr(cr, field, value)
    if new is not None:
        cr.status = new
        cr.finished_at = datetime.now(timezone.utc) if new in FINISHED else None
        if new not in FINISHED:
            cr.hidden_at = None  # a hidden request queued again is work under way: shown
    await db.commit()
    await db.refresh(cr)
    if new is not None:
        await emit("change_request.status_changed", "api", module="forge",
                   project_id=cr.project_id, actor=actor[:50],
                   status="error" if new == "failed" else "ok",
                   payload={"change_request_id": str(cr.id), "key": cr.key,
                            "from": old, "to": new})
    return _response(cr, project_key)


@router.post("", response_model=ChangeRequestResponse, status_code=status.HTTP_201_CREATED)
async def create_change_request(data: ChangeRequestCreate, db: AsyncSession = Depends(get_db),
                                user: dict = Depends(get_current_user_or_bot)):
    # The lock makes creates for one project take turns, so two cannot pick the same number
    project = (await db.execute(
        select(Project).where(Project.key == data.project, Project.deleted_at.is_(None))
        .with_for_update(key_share=True))).scalar_one_or_none()
    if project is None:
        raise HTTPException(status_code=404, detail=f"No project with key {data.project}")
    if refusal := model_refusal(data.model, project.key):
        raise HTTPException(status_code=422, detail=refusal)
    # Counting this key's earlier requests too keeps numbers unique if a key moves to a project
    prefix = f"{project.key}-"
    last = (await db.execute(
        select(func.max(ChangeRequest.number))
        .where(or_(ChangeRequest.project_id == project.id,
                   func.left(ChangeRequest.key, len(prefix)) == prefix))
    )).scalar_one()
    number = (last or 0) + 1
    cr = ChangeRequest(key=f"{prefix}{number}", number=number, project_id=project.id,
                       requested_by=_requester(user), text=data.text, model=data.model)
    db.add(cr)
    try:
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        if not any(name in str(e.orig) for name in ("uq_change_requests_project_number",
                                                    "change_requests_key_key")):
            raise
        raise HTTPException(status_code=409, detail="Change request number already taken; try again")
    await db.refresh(cr)
    await emit("change_request.created", "api", module="forge", project_id=project.id,
               actor=cr.requested_by[:50],
               payload={"change_request_id": str(cr.id), "key": cr.key, "model": cr.model,
                        "to": cr.status})
    return _response(cr, project.key)


@router.get("", response_model=list[ChangeRequestResponse])
async def list_change_requests(
    status: CRStatus | None = None,
    project: ProjectKeyRef | None = None,
    limit: int = Query(100, ge=1, le=500),
    ended_since: datetime | None = None,
    include_hidden: bool = False,
    include_parked: bool = True,
    db: AsyncSession = Depends(get_db),
):
    """Change requests, newest asked first. Hidden ones only with `include_hidden`. A parked
    project's requests are listed unless `include_parked` is false (the morning brief)."""
    query = (select(ChangeRequest, Project.key)
             .join(Project, Project.id == ChangeRequest.project_id)
             .where(Project.deleted_at.is_(None)))
    if not include_hidden:
        query = query.where(ChangeRequest.hidden_at.is_(None))
    if not include_parked:
        query = query.where(not_parked())
    if status:
        query = query.where(ChangeRequest.status == status)
    if project:
        query = query.where(Project.key == project)
    if ended_since:
        # Finished since then, whenever it was asked for: the list is newest-asked first
        query = query.where(ChangeRequest.status.in_(FINISHED),
                            func.coalesce(ChangeRequest.finished_at, ChangeRequest.updated_at)
                            >= ended_since)
    query = query.order_by(ChangeRequest.created_at.desc(), ChangeRequest.number.desc()).limit(limit)
    return [_response(cr, key) for cr, key in (await db.execute(query)).all()]


@router.get("/grok-trial")  # before /{ref}, which would take it for a request's key
async def get_grok_trial(db: AsyncSession = Depends(get_db)) -> dict:
    """What the trial of Forge's Grok lane counts so far."""
    return await grok_trial.summary(db)


@router.get("/{ref}", response_model=ChangeRequestResponse)
async def get_change_request(ref: SafeText, db: AsyncSession = Depends(get_db)):
    return _response(*await _find(db, ref))


@router.patch("/{ref}", response_model=ChangeRequestResponse)
async def update_change_request(ref: SafeText, data: ChangeRequestUpdate,
                                db: AsyncSession = Depends(get_db),
                                user: dict = Depends(get_current_user_or_bot)):
    changes = data.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(status_code=422, detail="Nothing to change")
    new = changes.pop("status", None)
    cr, project_key = await _find(db, ref, lock=True)
    return await _change_status(db, cr, project_key, new, user, changes)


@router.post("/{ref}/cancel", response_model=ChangeRequestResponse)
async def cancel_change_request(ref: SafeText, db: AsyncSession = Depends(get_db),
                                user: dict = Depends(get_current_user_or_bot),
                                only_from: list[CRStatus] | None = Query(
                                    None, description="Cancel only if the status is one of these "
                                    "now (checked with the request locked); otherwise 409")):
    cr, project_key = await _find(db, ref, lock=True)
    if only_from and cr.status not in only_from:
        raise HTTPException(status_code=409, detail=(
            f"{cr.key} is now {cr.status}: it can only be cancelled from {', '.join(only_from)}"))
    return await _change_status(db, cr, project_key, "cancelled", user)


async def _set_hidden(db: AsyncSession, ref: str, hide: bool, user: dict) -> ChangeRequestResponse:
    """Hides a finished request, or shows it again. Nothing is deleted: the request and its events
    stay stored. One already that way is answered as it is, with no second event."""
    cr, project_key = await _find(db, ref, lock=True)
    if hide and cr.status not in FINISHED:
        raise HTTPException(status_code=409, detail=(
            f"{cr.key} is {cr.status}: only a request that is over (merged, rejected, failed or "
            "cancelled) can be hidden"))
    if (cr.hidden_at is not None) == hide:
        return _response(cr, project_key)
    # updated_at stays as it was: hiding is not news about the request
    await db.execute(update(ChangeRequest).where(ChangeRequest.id == cr.id)
                     .values(hidden_at=datetime.now(timezone.utc) if hide else None,
                             updated_at=ChangeRequest.updated_at)
                     .execution_options(synchronize_session=False))
    await db.commit()
    await db.refresh(cr)
    await emit("change_request.hidden" if hide else "change_request.unhidden", "api",
               module="forge", project_id=cr.project_id, actor=_requester(user)[:50],
               payload={"change_request_id": str(cr.id), "key": cr.key})
    return _response(cr, project_key)


@router.post("/{ref}/hide", response_model=ChangeRequestResponse)
async def hide_change_request(ref: SafeText, db: AsyncSession = Depends(get_db),
                              user: dict = Depends(get_current_user_or_bot)):
    """Takes a finished request out of the lists, the counts, the Reports page and /weekly."""
    return await _set_hidden(db, ref, True, user)


@router.post("/{ref}/unhide", response_model=ChangeRequestResponse)
async def unhide_change_request(ref: SafeText, db: AsyncSession = Depends(get_db),
                                user: dict = Depends(get_current_user_or_bot)):
    return await _set_hidden(db, ref, False, user)
