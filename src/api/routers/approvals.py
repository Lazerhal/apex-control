"""Approval requests and the pause switch. The rules: src/approval_rules.py and src/approvals.py.

Anyone signed in (the dashboard, or Austin with the internal key) may file, list and cancel a
request, report how an approved one went (ok or failed), and pause APEX. Only the owner may
approve, confirm, reject, mark a result corrected, move a type up a level, or resume: the
dashboard user named APEX_DASHBOARD_USERNAME, or Austin passing on a message from
TELEGRAM_OWNER_CHAT_ID: with its own key APEX_OWNER_BOT_KEY (not the shared APEX_INTERNAL_KEY)
and the sender in X-Telegram-User. Austin itself drops everyone else.
"""
import re
import uuid
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import case, select
from sqlalchemy.ext.asyncio import AsyncSession

from src import approval_rules as rules
from src import approvals
from src.api.schemas import (ActionLevelResponse, ApprovalConfirm, ApprovalCreate,
                             ApprovalDecision, ApprovalDecisionResponse, ApprovalLevel,
                             ApprovalNotified, ApprovalOutcomeReport, ApprovalResponse,
                             ApprovalStatus, ControlResponse, PauseRequest, SafeText)
from src.auth import get_current_user_or_bot
from src.config import get_settings
from src.db.models import ActionLevel, ApprovalRequest, Project
from src.db.session import get_db
from src.ventures import drafts

router = APIRouter(prefix="/api/approvals", tags=["approvals"])
control_router = APIRouter(prefix="/api/control", tags=["control"])

REF_PATTERN = re.compile(r"^(?:a-?)?(\d{1,9})$", re.IGNORECASE)


def _actor(user: dict) -> str:
    return str(user.get("sub") or "unknown")[:100]


def owner(request: Request, user: dict) -> tuple[str, str]:
    """(who decided, the channel) for the owner; 403 for anyone else."""
    settings = get_settings()
    if (user.get("type") == "dashboard" and settings.apex_dashboard_username
            and user.get("sub") == settings.apex_dashboard_username):
        return f"dashboard:{user['sub']}"[:100], "dashboard"
    if user.get("type") == "bot":
        # The shared key, with or without X-Telegram-User, is never enough: only Austin's own key
        if user.get("owner_key") is not True:
            detail = ("Owner decisions from Telegram need Austin's own key (APEX_OWNER_BOT_KEY)"
                      if request.headers.get("X-Telegram-User") else
                      "Only the owner may decide on approvals")
            raise HTTPException(status_code=403, detail=detail)
        owner_id = settings.telegram_owner_chat_id.strip()
        sender = (request.headers.get("X-Telegram-User") or "").strip()
        if owner_id and sender == owner_id:
            return "telegram", "telegram"
    raise HTTPException(status_code=403, detail="Only the owner may decide on approvals")


def _response(req: ApprovalRequest, project_key: str | None, code: str | None = None):
    fields = {name: getattr(req, name) for name in ApprovalResponse.model_fields
              if name not in ("key", "project_key", "apex_may_act")}
    # A private Ventures draft's words, and what Hunter said of them, are only on /api/ventures
    if req.type in drafts.PRIVATE_TYPES:
        fields |= {"proposed_action": drafts.for_everyone(req), "response_note": None}
    model = ApprovalDecisionResponse if code else ApprovalResponse
    extra = {"confirm_code": code} if code else {}
    return model(**fields, key=rules.key(req.number), project_key=project_key,
                 apex_may_act=req.status == "approved" and req.level != "L1", **extra)


def _level(row) -> ActionLevelResponse:
    return ActionLevelResponse(
        type=row.type, level=row.level, level_name=rules.LEVEL_NAMES[row.level],
        table_level=rules.table_level(row.type), fixed=rules.is_fixed(row.type),
        clean_runs=row.clean_runs, promote_after=rules.PROMOTE_AFTER,
        changed_by=row.changed_by, changed_at=row.changed_at, reason=row.reason)


def _query():
    return (select(ApprovalRequest, Project.key)
            .outerjoin(Project, Project.id == ApprovalRequest.project_id))


async def _find(db: AsyncSession, ref: str, lock: bool = False) -> tuple[ApprovalRequest, str | None]:
    """The request with this id, number or key (A-12). 404 if none."""
    query = _query()
    match = REF_PATTERN.match(ref.strip())
    if match:
        query = query.where(ApprovalRequest.number == int(match.group(1)))
    else:
        try:
            query = query.where(ApprovalRequest.id == uuid.UUID(ref))
        except ValueError:
            raise HTTPException(status_code=404, detail="Approval request not found") from None
    if lock:
        # Decisions on one request take turns, so each sees the latest status
        query = query.with_for_update(of=ApprovalRequest)
    row = (await db.execute(query)).one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Approval request not found")
    return row[0], row[1]


async def _decide(db: AsyncSession, ref: str, step):
    await approvals.expire_due(db)
    req, project_key = await _find(db, ref, lock=True)
    try:
        code = await step(req)
    except approvals.Refused as e:
        await db.rollback()
        raise HTTPException(status_code=e.status, detail=e.detail) from None
    return _response(req, project_key, code)


@router.post("", response_model=ApprovalResponse, status_code=status.HTTP_201_CREATED)
async def create_approval(data: ApprovalCreate, request: Request, db: AsyncSession = Depends(get_db),
                          user: dict = Depends(get_current_user_or_bot)):
    # An idea's spec request is filed only by /build (POST /api/ideas/{id}/build), which lets
    # only Hunter's own request through at once; the idea-specs job acts on every approved one
    # A repo's is filed by /build too (POST /api/ideas/{id}/repo): the job makes what its text says
    # And its project's first build (POST /api/idea-gates/{id}/start), for the same reason
    # A project's removal by its own page or Austin (POST /api/projects/{id}/removal): the job acts on it
    from src.first_build import KIND as FIRST_BUILD
    from src.idea_build import KIND as IDEA_SPEC
    from src.project_removal import KIND as REMOVAL
    from src.scaffold import KIND as IDEA_REPO
    for kind, path in ((IDEA_SPEC, "ideas/{id}/build"), (IDEA_REPO, "ideas/{id}/repo"),
                       (FIRST_BUILD, "idea-gates/{id}/start"), (REMOVAL, "projects/{id}/removal")):
        if data.type == kind or data.type.startswith(kind + "."):
            command = "/project KEY remove" if kind == REMOVAL else "/build"
            raise HTTPException(status_code=422, detail=f"{kind} is filed with {command} "
                                                        f"(POST /api/{path})")
    # So is a Claude session's proposal: the connector files it, and its job does what it says
    from src.connector.proposals import PREFIX as CONNECTOR
    if data.type == CONNECTOR or data.type.startswith(CONNECTOR + "."):
        raise HTTPException(status_code=422, detail=f"{data.type} is filed only through the Claude "
                                                    "connector")
    # A Ventures draft is filed only by its role (src/ventures/drafts.py), so that the words Austin
    # shows Hunter are always the ones he approves
    if data.type in drafts.PRIVATE_TYPES or data.type.startswith("outreach.") and "draft" in data.proposed_action:
        raise HTTPException(status_code=422, detail="Only a Ventures role files a draft")
    # An L4 is approved as it is filed, so only APEX's own parts (the bot key) and the owner
    # file one that way; anyone else's waits for an OK
    automatic = user.get("type") == "bot"
    if not automatic:
        try:
            owner(request, user)
            automatic = True
        except HTTPException:
            pass
    project = None
    if data.project:
        project = (await db.execute(select(Project).where(
            Project.key == data.project, Project.deleted_at.is_(None)))).scalar_one_or_none()
        if project is None:
            raise HTTPException(status_code=404, detail=f"No project with key {data.project}")
    try:
        req = await approvals.create(
            db, kind=data.type, title=data.title.strip(),
            description=data.description, requested_by=data.requested_by.strip(),
            proposed_action=data.proposed_action, project_id=project.id if project else None,
            expires_in_minutes=data.expires_in_minutes, max_level=data.max_level,
            undo=(data.undo or "").strip() or None, automatic=automatic)
    except approvals.Refused as e:
        raise HTTPException(status_code=e.status, detail=e.detail) from None
    return _response(req, project.key if project else None)


@router.get("", response_model=list[ApprovalResponse])
async def list_approvals(
    status: ApprovalStatus | Literal["open"] | None = None,
    level: ApprovalLevel | None = None,
    # Only requests filed at or after this time, e.g. the automatic ones of the last day
    since: datetime | None = None,
    # false: only those Austin has not told Hunter about yet
    notified: bool | None = None,
    # Only requests numbered above this: the next page of waiting ones (they are oldest first)
    after: int | None = Query(None, ge=0),
    limit: int = Query(100, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
):
    """Waiting requests first (oldest first: the longest wait), then the rest, newest first."""
    await approvals.expire_due(db)
    query = _query()
    if status == "open":
        query = query.where(ApprovalRequest.status.in_(rules.OPEN))
    elif status:
        query = query.where(ApprovalRequest.status == status)
    if level:
        query = query.where(ApprovalRequest.level == level)
    if since:
        if since.tzinfo is None:
            raise HTTPException(status_code=422, detail="since needs a time zone, e.g. ...Z")
        query = query.where(ApprovalRequest.created_at >= since)
    if notified is not None:
        told = ApprovalRequest.telegram_message_id.is_not(None)
        query = query.where(told if notified else ~told)
    if after is not None:
        query = query.where(ApprovalRequest.number > after)
    waiting = case((ApprovalRequest.status.in_(rules.OPEN), 0), else_=1)
    query = query.order_by(
        waiting,
        case((ApprovalRequest.status.in_(rules.OPEN), ApprovalRequest.number), else_=None),
        ApprovalRequest.number.desc(),
    ).limit(limit)
    return [_response(req, key) for req, key in (await db.execute(query)).all()]


@router.get("/levels", response_model=list[ActionLevelResponse])
async def list_levels(db: AsyncSession = Depends(get_db)):
    """Every type in the master plan's table, and any other type that has moved, with its level
    now and its clean runs towards moving up."""
    stored = {row.type: row for row in (await db.execute(select(ActionLevel))).scalars()}
    rows = [stored.get(kind) or ActionLevel(type=kind, level=level, clean_runs=0)
            for kind, level in rules.ACTION_LEVELS.items() if not kind.startswith("test.")]
    # Filing stores a row for every type it sees; another type shows once it has a record
    rows += [row for kind, row in stored.items()
             if kind not in rules.ACTION_LEVELS and not kind.startswith("test.")
             and (row.changed_at is not None or row.clean_runs)]
    return [_level(row) for row in rows]


@router.post("/levels/{kind}/promote", response_model=ActionLevelResponse)
async def promote_level(kind: str, request: Request, db: AsyncSession = Depends(get_db),
                        user: dict = Depends(get_current_user_or_bot)):
    """Hunter moves a type up one level once it has a clean record."""
    actor, _ = owner(request, user)
    if not re.fullmatch(rules.TYPE_PATTERN, kind) or len(kind) > 50:
        raise HTTPException(status_code=404, detail="No such action type")
    try:
        row = await approvals.promote(db, kind, actor)
    except approvals.Refused as e:
        raise HTTPException(status_code=e.status, detail=e.detail) from None
    return _level(row)


@router.get("/{ref}", response_model=ApprovalResponse)
async def get_approval(ref: SafeText, db: AsyncSession = Depends(get_db)):
    await approvals.expire_due(db)
    return _response(*await _find(db, ref))


@router.post("/{ref}/approve", response_model=ApprovalDecisionResponse)
async def approve_approval(ref: SafeText, request: Request,
                           data: ApprovalDecision | None = None,
                           db: AsyncSession = Depends(get_db),
                           user: dict = Depends(get_current_user_or_bot)):
    actor, channel = owner(request, user)
    data = data or ApprovalDecision()

    async def step(req: ApprovalRequest) -> str | None:
        # A page that is a little old still shows a draft's words from before they were changed
        if data.draft_version is not None and req.status == "pending":
            draft = drafts.of(req)
            if draft is not None and draft.version != data.draft_version:
                raise approvals.Refused(409, f"{rules.key(req.number)} has other words by now. Read them "
                                             "before you approve it")
        return await approvals.approve(db, req, actor, channel, data.note)
    return await _decide(db, ref, step)


@router.post("/{ref}/confirm", response_model=ApprovalResponse)
async def confirm_approval(ref: SafeText, data: ApprovalConfirm, request: Request,
                           db: AsyncSession = Depends(get_db),
                           user: dict = Depends(get_current_user_or_bot)):
    actor, channel = owner(request, user)
    await approvals.expire_due(db)
    req, project_key = await _find(db, ref, lock=True)
    try:
        await approvals.confirm(db, req, actor, channel, data.code.strip())
    except approvals.Refused as e:
        # The failed confirmation itself is kept: the request waits again
        raise HTTPException(status_code=e.status, detail=e.detail) from None
    return _response(req, project_key)


@router.post("/{ref}/reject", response_model=ApprovalResponse)
async def reject_approval(ref: SafeText, request: Request,
                          data: ApprovalDecision | None = None,
                          db: AsyncSession = Depends(get_db),
                          user: dict = Depends(get_current_user_or_bot)):
    actor, _ = owner(request, user)
    note = data.note if data else None
    return await _decide(db, ref, lambda req: approvals.reject(db, req, actor, note))


@router.post("/{ref}/cancel", response_model=ApprovalResponse)
async def cancel_approval(ref: SafeText, db: AsyncSession = Depends(get_db),
                          user: dict = Depends(get_current_user_or_bot)):
    actor = _actor(user)
    return await _decide(db, ref, lambda req: approvals.cancel(db, req, actor))


@router.post("/{ref}/outcome", response_model=ApprovalResponse)
async def report_outcome(ref: SafeText, data: ApprovalOutcomeReport, request: Request,
                         db: AsyncSession = Depends(get_db),
                         user: dict = Depends(get_current_user_or_bot)):
    """How an approved action went: the requester reports ok or failed once it has acted, and
    Hunter may mark it corrected, also after an ok. A failure or a correction drops its type back
    one level."""
    # ok and failed move a type's level, so they come from APEX's own parts (the bot key) or
    # the owner, never another dashboard sign-in; corrected is the owner's alone
    if data.outcome == "corrected" or user.get("type") != "bot":
        actor, _ = owner(request, user)
    else:
        actor = _actor(user)
    req, project_key = await _find(db, ref, lock=True)
    try:
        await approvals.record_outcome(db, req, data.outcome, actor)
    except approvals.Refused as e:
        await db.rollback()
        raise HTTPException(status_code=e.status, detail=e.detail) from None
    return _response(req, project_key)


@router.post("/{ref}/notified", response_model=ApprovalResponse)
async def mark_notified(ref: SafeText, data: ApprovalNotified, db: AsyncSession = Depends(get_db),
                        user: dict = Depends(get_current_user_or_bot)):
    """Austin records that it told Hunter, so a restart does not tell him again."""
    if user.get("type") != "bot":
        raise HTTPException(status_code=403, detail="Only Austin records its notices")
    req, project_key = await _find(db, ref, lock=True)
    # Once only: a notice already recorded is not replaced
    if req.telegram_message_id is not None and req.telegram_message_id != data.message_id:
        raise HTTPException(status_code=409, detail=f"{rules.key(req.number)}'s notice is "
                                                    "already recorded")
    req.telegram_message_id = data.message_id
    await db.commit()
    await db.refresh(req)
    return _response(req, project_key)


# ── The pause switch ──────────────────────────────────────────────

def _control(state, changed: bool | None = None) -> ControlResponse:
    return ControlResponse(paused=state.paused, reason=state.reason, changed_by=state.changed_by,
                           changed_at=state.changed_at, changed=changed)


@control_router.get("", response_model=ControlResponse)
async def get_control(db: AsyncSession = Depends(get_db)):
    state = await approvals.control_state(db)
    await db.commit()
    return _control(state)


@control_router.post("/pause", response_model=ControlResponse)
async def pause(request: Request, data: PauseRequest | None = None,
                db: AsyncSession = Depends(get_db),
                user: dict = Depends(get_current_user_or_bot)):
    """Anyone signed in may pause: stopping work is always safe. Only the owner resumes."""
    if user.get("type") == "bot" and request.headers.get("X-Telegram-User"):
        actor, _ = owner(request, user)
    else:
        actor = _actor(user)
    reason = ((data.reason or "").strip() or None) if data else None
    state, changed = await approvals.set_paused(db, True, actor, reason)
    return _control(state, changed)


@control_router.post("/resume", response_model=ControlResponse)
async def resume(request: Request, db: AsyncSession = Depends(get_db),
                 user: dict = Depends(get_current_user_or_bot)):
    actor, _ = owner(request, user)
    state, changed = await approvals.set_paused(db, False, actor)
    return _control(state, changed)
