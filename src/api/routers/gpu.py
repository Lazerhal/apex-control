"""The GPU broker (src/gpu_broker.py): what runs on the GPU, what waits, and the holds.

Anyone signed in (the dashboard, or Austin with the internal key) may look and set a hold: holding
GPU work back is always safe. Only the owner clears one, as with /resume, or makes one weaker
(gaming to in_use) or shorter. The "morpheus" source is
the Windows-side agent's (windows/morpheus_agent): with its own key (APEX_MORPHEUS_KEY) it sets
that hold, and nothing else, while a game runs, renewing it every minute with a 3-minute end.
"""
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import delete, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from src import gpu_broker
from src.api.routers.approvals import owner
from src.api.schemas import GpuHold, GpuHoldRequest, GpuStatusResponse
from src.auth import get_current_user_bot_or_morpheus, get_current_user_or_bot
from src.db.models import GpuPresence
from src.db.session import get_db
from src.events import emit

router = APIRouter(prefix="/api/gpu", tags=["gpu"])
# Setting a hold: the one route here the Windows agent's own key opens, and only for its own
# source (src/main.py includes it with that key)
agent_router = APIRouter(prefix="/api/gpu", tags=["gpu"])

Source = Literal["manual", "morpheus"]
DEFAULT_MINUTES = {"manual": 4 * 60, "morpheus": 3}


def _is_owner(request: Request, user: dict) -> bool:
    try:
        owner(request, user)
        return True
    except HTTPException:
        return False


def _actor(request: Request, user: dict) -> str:
    """Who set it: "telegram" for the owner's message through Austin, else the signed-in user."""
    if user.get("type") == "bot" and request.headers.get("X-Telegram-User"):
        return owner(request, user)[0]
    return str(user.get("sub") or "unknown")[:100]


async def _status(db: AsyncSession, changed: bool | None = None) -> GpuStatusResponse:
    """The holds from one read, and the one that counts among them: the same rule as the broker's."""
    rows = (await db.scalars(select(GpuPresence)
                             .where(GpuPresence.until > datetime.now(timezone.utc))
                             .order_by(GpuPresence.source))).all()
    await db.commit()
    holds = [GpuHold(source=r.source, level=r.level, reason=r.reason, until=r.until,
                     set_by=r.set_by) for r in rows]
    counts = gpu_broker.strongest([gpu_broker.Hold(level=h.level, source=h.source, until=h.until)
                                   for h in holds])
    hold = next((h for h in holds if counts and h.source == counts.source), None)
    status = gpu_broker.get_broker().status()
    return GpuStatusResponse(**{**status, "hold": hold}, holds=holds, changed=changed)


async def _one_writer(db: AsyncSession, source: str) -> None:
    """Changes to a source's hold take turns, also while it has no row to lock yet."""
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                     {"key": f"gpu_presence:{source}"})


@router.get("", response_model=GpuStatusResponse)
async def get_status(db: AsyncSession = Depends(get_db)):
    return await _status(db)


@agent_router.put("/holds/{source}", response_model=GpuStatusResponse)
async def set_hold(source: Source, data: GpuHoldRequest, request: Request,
                   db: AsyncSession = Depends(get_db),
                   user: dict = Depends(get_current_user_bot_or_morpheus)):
    """Sets or moves a source's hold. The Windows agent sets only the morpheus one, and may
    change it as it likes within DEFAULT_MINUTES["morpheus"]: the row is its own, and the
    owner's holds are in other rows."""
    agent = user.get("type") == "morpheus"
    if agent and source != "morpheus":
        raise HTTPException(status_code=403, detail="The Windows agent sets only its own hold")
    actor = _actor(request, user)
    minutes = data.minutes or DEFAULT_MINUTES[source]
    if agent:
        # The agent renews every 30 seconds for a few minutes ahead: its key can never park
        # GPU jobs for longer than that, whatever it asks for
        minutes = min(minutes, DEFAULT_MINUTES["morpheus"])
    reason = (data.reason or "").strip() or None
    now = datetime.now(timezone.utc)
    values = {"level": data.level, "reason": reason, "until": gpu_broker.hold_until(minutes),
              "set_by": actor, "set_at": now}
    await _one_writer(db, source)
    row = (await db.execute(select(GpuPresence.level, GpuPresence.until).where(
        GpuPresence.source == source, GpuPresence.until > now).with_for_update())).first()
    before = row.level if row else None
    if row and not agent and not _is_owner(request, user) and (
            gpu_broker.HOLD_LEVELS.index(data.level) < gpu_broker.HOLD_LEVELS.index(row.level)
            or values["until"] < row.until):
        await db.rollback()
        raise HTTPException(status_code=403,
                            detail="Only the owner may make a hold weaker or shorter")
    await db.execute(insert(GpuPresence).values(source=source, **values)
                     .on_conflict_do_update(index_elements=["source"], set_=values))
    await db.commit()
    gpu_broker.get_broker().forget_hold()  # at once: the next job must see it
    changed = before != data.level
    # Morpheus renews its hold every minute or so: only a new level is worth an event
    if changed:
        await emit("gpu.hold.set", "api", module="core", actor=actor[:50],
                   payload={"source": source, "level": data.level, "minutes": minutes})
    return await _status(db, changed=changed)


async def _clear(request: Request, user: dict, db: AsyncSession,
                 sources: tuple[str, ...]) -> GpuStatusResponse:
    actor, _ = owner(request, user)
    for source in sorted(sources):  # in one order, so two clears never wait on each other
        await _one_writer(db, source)
    gone = (await db.execute(delete(GpuPresence).where(GpuPresence.source.in_(sources))
                             .returning(GpuPresence.source, GpuPresence.until))).all()
    await db.commit()
    gpu_broker.get_broker().forget_hold()
    cleared = sorted(source for source, until in gone if until > datetime.now(timezone.utc))
    for source in cleared:
        await emit("gpu.hold.cleared", "api", module="core", actor=actor[:50],
                   payload={"source": source})
    return await _status(db, changed=bool(cleared))


@router.delete("/holds", response_model=GpuStatusResponse)
async def clear_holds(request: Request, db: AsyncSession = Depends(get_db),
                      user: dict = Depends(get_current_user_or_bot)):
    """Every hold, from every source: what /gpu clear does. Morpheus sets its own again on its next
    report if Hunter is still gaming."""
    return await _clear(request, user, db, gpu_broker.SOURCES)


@router.delete("/holds/{source}", response_model=GpuStatusResponse)
async def clear_hold(source: Source, request: Request, db: AsyncSession = Depends(get_db),
                     user: dict = Depends(get_current_user_or_bot)):
    return await _clear(request, user, db, (source,))
