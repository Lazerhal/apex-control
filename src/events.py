"""Event bus: record what happens across APEX in the events table."""
import asyncio
import logging
import uuid
from typing import Optional

from src.db.models import Event
from src.forge_rules import DEFAULT_MODULE

logger = logging.getLogger(__name__)

# Upper bound on how long a slow database can delay the caller.
EMIT_TIMEOUT_SECONDS = 5

# The app's sessions, loaded on first use: the Forge worker imports this module without the
# app's settings and passes its own sessions instead
AsyncSessionLocal = None


def _app_sessions():
    global AsyncSessionLocal
    if AsyncSessionLocal is None:
        from src.db.session import AsyncSessionLocal as sessions
        AsyncSessionLocal = sessions
    return AsyncSessionLocal


async def _store(event: Event, session_factory) -> None:
    async with session_factory() as session:
        session.add(event)
        await session.commit()


async def emit(
    kind: str,
    source: str,
    module: str = DEFAULT_MODULE,
    target: Optional[str] = None,
    project_id: Optional[uuid.UUID] = None,
    actor: Optional[str] = None,
    status: str = "ok",
    payload: Optional[dict] = None,
    latency_ms: Optional[int] = None,
    cost_usd: Optional[float] = None,
    session_factory=None,
) -> Optional[Event]:
    """Store one event in its own session. Never raises.

    module says which part of APEX the event belongs to (see forge_rules.MODULES).
    session_factory defaults to the app's sessions.

    Returns the stored event, or None if it could not be stored.
    """
    try:
        event = Event(
            kind=kind,
            source=source,
            module=module,
            target=target,
            project_id=project_id,
            actor=actor,
            status=status,
            payload=payload or {},
            latency_ms=latency_ms,
            cost_usd=cost_usd,
        )
        await asyncio.wait_for(_store(event, session_factory or _app_sessions()),
                               timeout=EMIT_TIMEOUT_SECONDS)
        return event
    except Exception:
        logger.exception("Failed to emit event kind=%s source=%s module=%s", kind, source, module)
        return None
