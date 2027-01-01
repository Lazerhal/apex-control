"""Approval requests, the levels of action types, and the pause switch: the rules in one place,
for the API and for parts of APEX that file requests themselves. Levels and statuses:
src/approval_rules.py.

Try it at the keyboard (needs the database; Austin tells you about the request):

    python -m src.approvals demo                # L2: /approve A-n
    python -m src.approvals demo --level L3     # /approve A-n, then /confirm A-n <code>
"""
import argparse
import asyncio
import hashlib
import hmac
import logging
import secrets
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from src import approval_rules as rules
from src.config import get_settings
from src.db.models import ActionLevel, ApprovalRequest, ControlState
from src.events import emit

logger = logging.getLogger(__name__)


def now() -> datetime:
    return datetime.now(timezone.utc)


def hash_code(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def new_code() -> str:
    return f"{secrets.randbelow(10 ** rules.CONFIRM_CODE_DIGITS):0{rules.CONFIRM_CODE_DIGITS}d}"


def code_matches(code: str, stored_hash: str | None) -> bool:
    return bool(stored_hash) and hmac.compare_digest(hash_code(code), stored_hash)


def event_payload(req: ApprovalRequest, **extra) -> dict:
    # No title, description or action: those can say more than the activity feed should
    return {"approval_id": str(req.id), "key": rules.key(req.number), "type": req.type,
            "level": req.level, **extra}


async def approval_event(kind: str, req: ApprovalRequest, actor: str, status: str = "ok",
                         **extra) -> None:
    await emit(kind, "api", module="core", project_id=req.project_id, actor=actor[:50],
               status=status, payload=event_payload(req, **extra))


# ── The pause switch ──────────────────────────────────────────────

async def control_state(db: AsyncSession, lock: bool = False, share: bool = False) -> ControlState:
    """The one control row, made on first use. lock: for changing it; share: so it cannot change
    (a /pause waits) until this transaction ends."""
    await db.execute(insert(ControlState).values(id=1, paused=False)
                     .on_conflict_do_nothing(index_elements=["id"]))
    query = select(ControlState).where(ControlState.id == 1)
    if lock or share:
        query = query.with_for_update(read=share and not lock)
    return (await db.execute(query)).scalar_one()


async def is_paused(db: AsyncSession) -> bool:
    row = (await db.execute(select(ControlState.paused).where(ControlState.id == 1))).scalar_one_or_none()
    return bool(row)


async def set_paused(db: AsyncSession, paused: bool, actor: str, reason: str | None = None) -> tuple[ControlState, bool]:
    """Pauses or resumes APEX. Returns the state and whether it changed."""
    state = await control_state(db, lock=True)
    changed = state.paused != paused
    if changed:
        state.paused = paused
        state.reason = reason if paused else None
        state.changed_by = actor[:100]
        state.changed_at = now()
    await db.commit()
    await db.refresh(state)
    if changed:
        await emit("control.paused" if paused else "control.resumed", "api", module="core",
                   actor=actor[:50], payload={"paused": paused})
    return state, changed


# ── Requests ──────────────────────────────────────────────────────

async def expire_due(db: AsyncSession) -> None:
    """Requests past their expiry become expired; confirmations past their window end, and
    those requests wait again. Commits."""
    moment = now()
    expired = (await db.execute(
        update(ApprovalRequest)
        .where(ApprovalRequest.status.in_(rules.OPEN), ApprovalRequest.expires_at <= moment)
        .values(status="expired", decided_by="timeout", responded_at=moment,
                confirm_code_hash=None, confirm_channel=None, confirm_expires_at=None)
        .returning(ApprovalRequest))).scalars().all()
    lapsed = (await db.execute(
        update(ApprovalRequest)
        .where(ApprovalRequest.status == "awaiting_confirm",
               ApprovalRequest.confirm_expires_at <= moment)
        .values(status="pending", confirm_code_hash=None, confirm_channel=None,
                confirm_expires_at=None)
        .returning(ApprovalRequest))).scalars().all()
    await db.commit()
    for req in expired:
        await approval_event("approval.expired", req, "timeout", to="expired")
    for req in lapsed:
        await approval_event("approval.confirm_lapsed", req, "timeout", to="pending")


class Refused(Exception):
    """A decision that cannot be made: status is the HTTP code to answer with."""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


# ── Levels of action types ────────────────────────────────────────

async def type_level(db: AsyncSession, kind: str, lock: bool = False,
                     share: bool = False) -> ActionLevel:
    """The type's level and clean runs. A sub-type (sentinel.restart.retry) shares its parent's
    record, so a dropped level cannot be dodged with a new name: the nearest stored row of the
    type or a parent, but never above the master plan's entry for it (a row for "core" says
    nothing about core.restore), else the plan's level, kept under the entry's name.

    lock: for changing the record; share: so it cannot change until this transaction ends.
    Either way the row is made first if it is not there yet, so there is always a row to hold;
    without them a row not yet stored is returned unsaved."""
    parts = kind.split(".")
    entry = rules._entry(kind, rules.ACTION_LEVELS)
    depth = len(entry.split(".")) if entry else 1
    names = [".".join(parts[:end]) for end in range(len(parts), depth - 1, -1)]
    mode = {"read": share and not lock} if lock or share else None

    def held(query):
        return query.with_for_update(**mode) if mode else query

    rows = {row.type: row for row in
            (await db.execute(held(select(ActionLevel).where(ActionLevel.type.in_(names))))).scalars()}
    if found := next((rows[name] for name in names if name in rows), None):
        return found
    name = entry or kind
    level = rules.table_level(kind)
    if mode is None:
        return ActionLevel(type=name, level=level, clean_runs=0)
    # Two first uses of a type at once: the second waits here for the first
    await db.execute(insert(ActionLevel).values(type=name, level=level, clean_runs=0)
                     .on_conflict_do_nothing(index_elements=["type"]))
    return (await db.execute(held(select(ActionLevel).where(ActionLevel.type == name)))).scalar_one()


async def tell_owner(text: str) -> bool:
    """A message from Austin to Hunter. Best effort: the change it reports is already made. False when
    Telegram didn't take it, so that a caller who can may try again."""
    from src.supervisor import send  # imported late: the supervisor's module is heavier
    settings = get_settings()
    if not (settings.telegram_bot_token and settings.telegram_owner_chat_id):
        return True  # there is no one to tell
    if await send(settings.telegram_bot_token, settings.telegram_owner_chat_id, text):
        return True
    logger.warning("Austin could not send: %s", text.split("\n")[0])
    return False


async def set_level(db: AsyncSession, kind: str, level: str, actor: str, reason: str) -> ActionLevel:
    """Moves a type to a level, with no clean runs yet at it. Commits."""
    row = await type_level(db, kind, lock=True)
    before = row.level
    row.level, row.clean_runs, row.offered_at = level, 0, None
    row.changed_by, row.changed_at, row.reason = actor[:100], now(), reason
    await db.commit()
    await emit("approval.level_changed", "api", module="core", actor=actor[:50],
               payload={"type": kind, "from": before, "to": level, "reason": reason})
    return row


async def promote(db: AsyncSession, kind: str, actor: str) -> ActionLevel:
    """Hunter moves a type up one level after a clean record. From L1 there can be no record
    (APEX does not act at L1), so there Hunter's word is enough."""
    if rules.never_reason(kind):
        raise Refused(409, f"{kind} is never done at any level")
    if rules.is_fixed(kind) and rules.back_from_l1(kind):
        # Dropped to L1 by a failure, it goes back to the master plan's level, and no further
        row = await type_level(db, kind, lock=True)
        kind, level, target = row.type, row.level, rules.table_level(row.type)
        if level == "L1":
            return await set_level(db, kind, target, actor,
                                   f"brought back from L1 to {target} by Hunter")
        await db.rollback()
        raise Refused(409, f"{kind} is at {level}: it moves up only from L1 after a failure, "
                           f"back to {target}, and never higher")
    if rules.is_fixed(kind):
        raise Refused(409, f"{kind} stays at its level: the master plan does not let it move up")
    if not rules.in_table(kind):
        # Dropped to L1 by a failure, it may go back to the default, and no further
        row = await type_level(db, kind, lock=True)
        if row.level == "L1":
            return await set_level(db, row.type, rules.DEFAULT_LEVEL, actor,
                                   f"moved back up from L1 to the default, {rules.DEFAULT_LEVEL}, "
                                   "by Hunter")
        await db.rollback()
        raise Refused(409, f"{kind} is not in the master plan's table, so it stays at "
                           f"{rules.DEFAULT_LEVEL}")
    row = await type_level(db, kind, lock=True)
    kind = row.type  # a sub-type moves with its parent
    level, runs = row.level, row.clean_runs  # read before a rollback expires them
    if level == rules.LEVELS[-1]:
        await db.rollback()
        raise Refused(409, f"{kind} is already {level}, automatic")
    if level != "L1" and runs < rules.PROMOTE_AFTER:
        await db.rollback()
        raise Refused(409, f"{kind} has {runs} clean runs at {level}: it can move up after "
                           f"{rules.PROMOTE_AFTER} in a row")
    return await set_level(db, kind, rules.up(level, kind), actor,
                           "moved up from L1 by Hunter" if level == "L1"
                           else f"moved up by Hunter after {runs} clean runs")


NOT_COUNTED = " (not counted)"  # on outcome_by: recorded with counts=False


async def record_outcome(db: AsyncSession, req: ApprovalRequest, outcome: str, actor: str,
                         counts: bool = True) -> None:
    """The requester reports how an approved action went, or Hunter corrects it. A failure or a
    correction drops the type back one level, and Austin says so; a clean run counts towards
    moving up, and Austin offers that once the record is long enough. req must be locked.
    A correction may follow an ok or a failure (Hunter checks later; after a failure the level
    is not dropped twice); nothing else replaces an outcome.

    Only a request filed at the type's current level, after its last change, counts towards
    moving up: one filed lower, or before a drop, says nothing about the level it has now.

    counts=False records the outcome without counting it either way: the requester could not
    tell how it went, or never got to try (the caller tells Hunter why)."""
    name = rules.key(req.number)
    if req.status != "approved":
        raise Refused(409, f"{name} is {req.status}: only an approved request has an outcome")
    if req.level == "L1":
        raise Refused(409, f"{name} was a suggestion (L1): APEX did not act, Hunter did")
    if req.outcome and not (req.outcome in ("ok", "failed") and outcome == "corrected"):
        raise Refused(409, f"{name} already has its outcome: {req.outcome}"
                      + (". Only Hunter's correction may follow it" if req.outcome != "corrected"
                         else ""))
    # A failure that wasn't counted dropped nothing, so Hunter's correction after it still does
    after_failure = req.outcome == "failed" and not (req.outcome_by or "").endswith(NOT_COUNTED)
    actor = f"{actor[:100 - len(NOT_COUNTED)]}{NOT_COUNTED}" if not counts else actor[:100]
    req.outcome, req.outcome_by, req.outcome_at = outcome, actor, now()
    row = await type_level(db, req.type, lock=True)
    current = req.level == row.level and (row.changed_at is None or req.created_at >= row.changed_at)
    message = None
    if not counts:
        pass  # recorded, not counted: nothing showed how the action itself went
    elif after_failure:
        pass  # the failure already dropped the level and reset the record
    elif outcome == "ok" and not current:
        pass  # recorded, but not counted
    elif outcome == "ok":
        row.clean_runs += 1
        if (row.clean_runs >= rules.PROMOTE_AFTER and row.offered_at is None
                and row.level != rules.LEVELS[-1] and not rules.is_fixed(row.type)
                and rules.in_table(row.type)):
            row.offered_at = now()
            message = (f"{row.type} has {row.clean_runs} clean runs in a row at {row.level}. "
                       f"To let it move up to {rules.up(row.level)} "
                       f"({rules.LEVEL_NAMES[rules.up(row.level)]}): /promote {row.type}")
    else:
        before = row.level
        row.clean_runs, row.offered_at = 0, None
        # One drop per level: a request filed lower, or before the last change, already
        # counted against the level it was filed at
        if current and before != rules.LEVELS[0]:
            row.level = rules.down(before)
            row.changed_by, row.changed_at = actor[:100], now()
            row.reason = f"{name} {outcome}"
        message = (f"{name} ({req.type}) {outcome}: " + (
            f"{row.type} drops back from {before} to {row.level} "
            f"({rules.LEVEL_NAMES[row.level]})."
            + (f" To bring it back to {rules.table_level(row.type)}: /promote {row.type}"
               if row.level == "L1" and rules.back_from_l1(row.type) else "")
            if row.level != before
            else f"{row.type} stays at {before}, the lowest level." if before == rules.LEVELS[0]
            else f"{row.type} stays at {before}: its level changed since {name} was filed, "
                 "and its clean runs start again."))
    await db.commit()
    await db.refresh(req)
    await approval_event(f"approval.outcome_{outcome}", req, actor, level_now=row.level)
    if message:
        await tell_owner(message)


# ── Requests ──────────────────────────────────────────────────────

async def create(db: AsyncSession, *, kind: str, title: str, description: str,
                 requested_by: str, proposed_action: dict | None = None,
                 project_id: uuid.UUID | None = None, expires_in_minutes: int | None = None,
                 max_level: str | None = None, undo: str | None = None,
                 automatic: bool = True) -> ApprovalRequest:
    """Files a request at its type's level (or max_level, if lower). An L4 one is approved at
    once, unless APEX is paused or automatic is False (filed by someone who is neither APEX
    nor Hunter): then it waits for an OK like an L2. A type that is never done is refused."""
    if why := rules.never_reason(kind):
        raise Refused(422, f"Never done at any level: {why}")
    # Held until the request is saved: a /pause at the same moment waits, so it is never
    # approved automatically by a pause it missed
    paused = (await control_state(db, share=True)).paused
    # The level is held the same way: a drop at the same moment waits, so no request is
    # approved automatically at a level that was just taken away
    level = rules.level_for((await type_level(db, kind, share=True)).level, max_level,
                            paused=paused or not automatic)
    moment = now()
    req = ApprovalRequest(
        type=kind, level=level, title=title, description=description,
        proposed_action=proposed_action or {}, requested_by=requested_by[:100],
        project_id=project_id, status="pending", undo=undo,
        expires_at=moment + timedelta(minutes=expires_in_minutes) if expires_in_minutes else None)
    if level == "L4":
        req.status, req.decided_by, req.responded_at = "approved", "auto", moment
    db.add(req)
    await db.commit()
    await db.refresh(req)
    await approval_event("approval.requested", req, requested_by, to="pending")
    if level == "L4":
        await approval_event("approval.approved", req, "auto", to="approved")
    return req


async def _refuse_if_expired(db: AsyncSession, req: ApprovalRequest) -> None:
    """A request whose deadline passed after the last sweep, checked now that it is locked:
    it expires here instead of being approved late."""
    if req.status in rules.OPEN and req.expires_at is not None and req.expires_at <= now():
        req.status, req.decided_by, req.responded_at = "expired", "timeout", now()
        req.confirm_code_hash = req.confirm_channel = req.confirm_expires_at = None
        await db.commit()
        await db.refresh(req)
        await approval_event("approval.expired", req, "timeout", to="expired")
        raise Refused(409, f"{rules.key(req.number)} is expired: only a pending request can be "
                           "approved")


async def approve(db: AsyncSession, req: ApprovalRequest, actor: str, channel: str,
                  note: str | None = None) -> str | None:
    """Approves a pending request, or for an L3 one starts its confirm window. Approving an L1
    only records that Hunter has seen it: he acts himself. req must be locked. Returns the confirm
    code when one is needed (shown once, never stored)."""
    name = rules.key(req.number)
    await _refuse_if_expired(db, req)
    if req.status == "awaiting_confirm":
        raise Refused(409, f"{name} is waiting for its confirm code. Confirm it, or let the "
                           f"{rules.CONFIRM_SECONDS} seconds pass and approve it again")
    if req.status != "pending":
        raise Refused(409, f"{name} is {req.status}: only a pending request can be approved")
    if note is not None:
        req.response_note = note
    if req.level == "L3":
        code = new_code()
        req.status = "awaiting_confirm"
        req.confirm_code_hash, req.confirm_channel = hash_code(code), channel
        req.confirm_expires_at = now() + timedelta(seconds=rules.CONFIRM_SECONDS)
        # Approved in its last minute, a request still lives out its confirm window: a code
        # sent in time is never refused because the filing ran out first
        if req.expires_at is not None and req.expires_at < req.confirm_expires_at:
            req.expires_at = req.confirm_expires_at
        await db.commit()
        await db.refresh(req)
        await approval_event("approval.awaiting_confirm", req, actor, to="awaiting_confirm")
        return code
    req.status, req.decided_by, req.responded_at = "approved", actor[:100], now()
    await db.commit()
    await db.refresh(req)
    await approval_event("approval.approved", req, actor, to="approved")
    return None


async def confirm(db: AsyncSession, req: ApprovalRequest, actor: str, channel: str, code: str) -> None:
    """Completes an L3 approval with its code. A wrong code, another channel or a late one
    ends the confirmation: the request waits again. req must be locked."""
    name = rules.key(req.number)
    await _refuse_if_expired(db, req)
    if req.status != "awaiting_confirm":
        raise Refused(409, f"{name} is {req.status}: there is nothing to confirm")
    late = req.confirm_expires_at is None or req.confirm_expires_at <= now()
    why = ("late" if late else "other_channel" if channel != req.confirm_channel
           else None if code_matches(code, req.confirm_code_hash) else "wrong_code")
    if why:
        req.status = "pending"
        req.confirm_code_hash = req.confirm_channel = req.confirm_expires_at = None
        await db.commit()
        await db.refresh(req)
        await approval_event("approval.confirm_failed", req, actor, status="error", reason=why,
                             to="pending")
        if late:
            raise Refused(409, f"The {rules.CONFIRM_SECONDS} seconds to confirm {name} ran out. "
                               "It waits again: approve it again to get a new code")
        if why == "other_channel":
            raise Refused(409, f"{name} must be confirmed where it was approved. It waits again")
        raise Refused(409, f"Wrong code for {name}. It waits again: approve it again to get a new code")
    req.status, req.decided_by, req.responded_at = "approved", actor[:100], now()
    req.confirm_code_hash = req.confirm_channel = req.confirm_expires_at = None
    await db.commit()
    await db.refresh(req)
    await approval_event("approval.approved", req, actor, to="approved", confirmed=True)


async def reject(db: AsyncSession, req: ApprovalRequest, actor: str, note: str | None = None) -> None:
    """Rejects a request that is still waiting. req must be locked."""
    if req.status not in rules.OPEN:
        raise Refused(409, f"{rules.key(req.number)} is {req.status}: it can no longer be rejected")
    req.status, req.decided_by, req.responded_at = "rejected", actor[:100], now()
    req.response_note = note
    req.confirm_code_hash = req.confirm_channel = req.confirm_expires_at = None
    await db.commit()
    await db.refresh(req)
    await approval_event("approval.rejected", req, actor, to="rejected")


async def cancel(db: AsyncSession, req: ApprovalRequest, actor: str) -> None:
    """The requester withdraws a request that is still waiting. req must be locked."""
    if req.status not in rules.OPEN:
        raise Refused(409, f"{rules.key(req.number)} is {req.status}: it can no longer be cancelled")
    req.status, req.decided_by, req.responded_at = "cancelled", actor[:100], now()
    req.confirm_code_hash = req.confirm_channel = req.confirm_expires_at = None
    await db.commit()
    await db.refresh(req)
    await approval_event("approval.cancelled", req, actor, to="cancelled")


# ── A test request from the keyboard ──────────────────────────────

async def _demo(level: str) -> None:
    from src.db.session import AsyncSessionLocal, engine
    try:
        async with AsyncSessionLocal() as db:
            req = await create(
                db, kind="test.demo_confirm" if level == "L3" else "test.demo",
                max_level=level, title=f"Test approval ({level})",
                description="A test request from python -m src.approvals demo. Approving or "
                            "rejecting it does nothing.",
                requested_by="demo", expires_in_minutes=60)
        print(f"{rules.key(req.number)}: {req.status}, level {req.level}")
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m src.approvals")
    sub = parser.add_subparsers(dest="command", required=True)
    demo = sub.add_parser("demo", help="file a test request that does nothing when decided")
    demo.add_argument("--level", choices=("L1", "L2", "L3"), default="L2")
    args = parser.parse_args()
    asyncio.run(_demo(args.level))


if __name__ == "__main__":
    main()
