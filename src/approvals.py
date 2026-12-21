"""Approval requests and the pause switch: the rules in one place, for the API and for parts of
APEX that file requests themselves. Tiers and statuses: src/approval_rules.py.

Try it at the keyboard (needs the database; Austin tells you about the request):

    python -m src.approvals demo                # a medium-risk test request: /approve A-n
    python -m src.approvals demo --risk high    # high risk: /approve A-n, then /confirm A-n <code>
"""
import argparse
import asyncio
import hashlib
import hmac
import secrets
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from src import approval_rules as rules
from src.db.models import ApprovalRequest, ControlState
from src.events import emit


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
            "risk_level": req.risk_level, "tier": req.tier, **extra}


async def approval_event(kind: str, req: ApprovalRequest, actor: str, status: str = "ok",
                         **extra) -> None:
    await emit(kind, "api", module="core", project_id=req.project_id, actor=actor[:50],
               status=status, payload=event_payload(req, **extra))


# ── The pause switch ──────────────────────────────────────────────

async def control_state(db: AsyncSession, lock: bool = False) -> ControlState:
    """The one control row, made on first use."""
    await db.execute(insert(ControlState).values(id=1, paused=False)
                     .on_conflict_do_nothing(index_elements=["id"]))
    query = select(ControlState).where(ControlState.id == 1)
    if lock:
        query = query.with_for_update()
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


async def create(db: AsyncSession, *, kind: str, risk_level: str, title: str, description: str,
                 requested_by: str, proposed_action: dict | None = None,
                 project_id: uuid.UUID | None = None, expires_in_minutes: int | None = None,
                 min_tier: str | None = None) -> ApprovalRequest:
    """Files a request. A low-risk one whose type allows it is approved at once, unless paused."""
    paused = await is_paused(db)
    tier = rules.tier_for(risk_level, kind, min_tier, paused=paused)
    moment = now()
    req = ApprovalRequest(
        type=kind, risk_level=risk_level, tier=tier, title=title, description=description,
        proposed_action=proposed_action or {}, requested_by=requested_by[:100],
        project_id=project_id, status="pending",
        expires_at=moment + timedelta(minutes=expires_in_minutes) if expires_in_minutes else None)
    if tier == "auto":
        req.status, req.decided_by, req.responded_at = "approved", "auto", moment
    db.add(req)
    await db.commit()
    await db.refresh(req)
    await approval_event("approval.requested", req, requested_by, to="pending")
    if tier == "auto":
        await approval_event("approval.approved", req, "auto", to="approved")
    return req


class Refused(Exception):
    """A decision that cannot be made: status is the HTTP code to answer with."""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


async def approve(db: AsyncSession, req: ApprovalRequest, actor: str, channel: str,
                  note: str | None = None) -> str | None:
    """Approves a pending request, or for the confirm tier starts its confirm window.
    req must be locked. Returns the confirm code when one is needed (shown once, never stored)."""
    name = rules.key(req.number)
    if req.status == "awaiting_confirm":
        raise Refused(409, f"{name} is waiting for its confirm code. Confirm it, or let the "
                           f"{rules.CONFIRM_SECONDS} seconds pass and approve it again")
    if req.status != "pending":
        raise Refused(409, f"{name} is {req.status}: only a pending request can be approved")
    if note is not None:
        req.response_note = note
    if req.tier == "confirm":
        code = new_code()
        req.status = "awaiting_confirm"
        req.confirm_code_hash, req.confirm_channel = hash_code(code), channel
        req.confirm_expires_at = now() + timedelta(seconds=rules.CONFIRM_SECONDS)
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
    """Completes a high-risk approval with its code. A wrong code, another channel or a late one
    ends the confirmation: the request waits again. req must be locked."""
    name = rules.key(req.number)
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

async def _demo(risk: str) -> None:
    from src.db.session import AsyncSessionLocal, engine
    try:
        async with AsyncSessionLocal() as db:
            req = await create(
                db, kind="test.demo", risk_level=risk, title=f"Test approval ({risk} risk)",
                description="A test request from python -m src.approvals demo. Approving or "
                            "rejecting it does nothing.",
                requested_by="demo", expires_in_minutes=60)
        print(f"{rules.key(req.number)}: {req.status}, tier {req.tier}")
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m src.approvals")
    sub = parser.add_subparsers(dest="command", required=True)
    demo = sub.add_parser("demo", help="file a test request that does nothing when decided")
    demo.add_argument("--risk", choices=rules.RISK_LEVELS, default="medium")
    args = parser.parse_args()
    asyncio.run(_demo(args.risk))


if __name__ == "__main__":
    main()
