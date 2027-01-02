from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from src.db.session import get_db, db_url, AsyncSessionLocal
from src.db.models import Event, Project
from src.api.schemas import EventCreate, EventResponse, Module, SafeText
from src.events import emit
from src.forge_rules import DEFAULT_MODULE
import anyio
import asyncio
import asyncpg
import gc
import logging
import uuid

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/events", tags=["events"])

# Channel the database trigger on events notifies with the new row's id
NOTIFY_CHANNEL = "apex_events"
HEARTBEAT_SECONDS = 15
DB_TIMEOUT_SECONDS = 5
# How long the connection then has to close
DB_CLOSE_SECONDS = 5
# Most notifications one stream may have waiting before it is ended
QUEUE_MAXSIZE = 1000
LISTEN_DSN = db_url.replace("postgresql+asyncpg://", "postgresql://")

async def _read_event_json(event_id: str) -> str | None:
    async with AsyncSessionLocal() as session:
        # Only the query: a close that is cut off now and then leaves its connection's place in the
        # pool taken. So not anyio's timeout either, which cancels again and again
        async with asyncio.timeout(DB_TIMEOUT_SECONDS):
            event = await session.get(Event, uuid.UUID(event_id))
    if event is None:
        return None
    return EventResponse.model_validate(event).model_dump_json()

# Loads still running and when each is cut off, also those no stream waits for any more: asyncio
# itself keeps no hold on them
_loads: dict[asyncio.Task, asyncio.TimerHandle] = {}

def _cut_off_after(seconds: float, task: asyncio.Task) -> None:
    _loads[task] = asyncio.get_running_loop().call_later(seconds, _cut_off, task)

def _cut_off(task: asyncio.Task) -> None:
    """End a load whose connection doesn't close, and try again until it has ended."""
    task.cancel()
    # One try can be lost: when the whole app stood still past both limits, the query's own timeout
    # and this come at the same moment and count as one, and the close after it then never ends.
    # Far enough apart that a close that works is over by then
    _cut_off_after(DB_CLOSE_SECONDS, task)

def _load_done(task: asyncio.Task) -> None:
    _loads.pop(task).cancel()
    if task.cancelled():
        # The cut-off left its connection to garbage collection, which alone gives its place in the
        # pool back and may be hours away. A second later, as the stream's own error must be gone too.
        # Costly, but only a database that went silent gets here
        asyncio.get_running_loop().call_later(1, gc.collect)
    else:
        task.exception()  # seen, so asyncio doesn't log it as never retrieved

async def _load_event_json(event_id: str) -> str | None:
    """JSON for one event, or None if it no longer exists. Raises if it cannot be loaded."""
    # Its own task: a connection to a database that stopped answering may never close, and the
    # stream must not wait for that
    task = asyncio.create_task(_read_event_json(event_id))
    task.add_done_callback(_load_done)
    limit = DB_TIMEOUT_SECONDS + DB_CLOSE_SECONDS
    # Cut off after all, whether or not a stream still waits: a query's connection that went silent
    # would otherwise keep its place in the pool until a restart. _load_done gets it back
    _cut_off_after(limit, task)
    # Shielded so a client disconnect leaves no load behind that ends in time
    with anyio.CancelScope(shield=True):
        await asyncio.wait({task}, timeout=limit)
    if not task.done() or task.cancelled():
        raise TimeoutError("The database did not answer, and its connection did not close")
    return task.result()

class _Backlog:
    """Notifications waiting to be sent on one stream. Overflowing it ends the stream."""

    def __init__(self):
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=QUEUE_MAXSIZE)
        # Cancelling this stops the response even while it is blocked sending to a slow client
        self.end_scope = anyio.CancelScope()

    def put(self, event_id: str | None) -> None:
        try:
            self.queue.put_nowait(event_id)
        except asyncio.QueueFull:
            if not self.end_scope.cancel_called:
                logger.warning("Ending event stream: %d notifications waiting", self.queue.qsize())
                self.end_scope.cancel()

async def _sse_messages(queue: asyncio.Queue):
    yield ": connected\n\n"
    while True:
        try:
            event_id = await asyncio.wait_for(queue.get(), timeout=HEARTBEAT_SECONDS)
        except asyncio.TimeoutError:
            yield ": heartbeat\n\n"
            continue
        if event_id is None:  # listener connection lost: end so the client reconnects
            return
        try:
            data = await _load_event_json(event_id)
        except Exception:  # includes the timeout: end rather than silently skip an event
            logger.exception("Ending event stream: could not load event %s", event_id)
            return
        if data:
            yield f"id: {event_id}\ndata: {data}\n\n"

async def _close_listener(conn: asyncpg.Connection, callback) -> None:
    with anyio.move_on_after(DB_TIMEOUT_SECONDS, shield=True):
        try:
            if not conn.is_closed():
                await conn.remove_listener(NOTIFY_CHANNEL, callback)
                await conn.close()
        except Exception:
            logger.warning("Event stream listener did not close cleanly", exc_info=True)
    if not conn.is_closed():
        conn.terminate()

class _ListenerStreamingResponse(StreamingResponse):
    """Closes the listener however the response ends, including client disconnect."""

    def __init__(self, content, conn: asyncpg.Connection, callback,
                 end_scope: anyio.CancelScope, **kwargs):
        super().__init__(content, **kwargs)
        self.conn = conn
        self.callback = callback
        self.end_scope = end_scope

    async def __call__(self, scope, receive, send) -> None:
        try:
            with self.end_scope:
                await super().__call__(scope, receive, send)
        finally:
            await _close_listener(self.conn, self.callback)

@router.get("", response_model=list[EventResponse])
async def list_events(
    limit: int = Query(50, ge=1, le=500),
    kind: SafeText | None = None,
    module: Module | None = None,
    project_id: uuid.UUID | None = None,
    db: AsyncSession = Depends(get_db),
):
    query = select(Event)
    if kind:
        query = query.where(Event.kind == kind)
    if module:
        query = query.where(Event.module == module)
    if project_id:
        query = query.where(Event.project_id == project_id)
    # In the order they were written, whatever the clock said (see Event.seq)
    result = await db.execute(query.order_by(Event.seq.desc()).limit(limit))
    return result.scalars().all()

@router.get("/stream")
async def stream_events():
    """Server-Sent Events: each new event as JSON. Events missed while disconnected are not replayed."""
    backlog = _Backlog()

    def on_notify(conn, pid, channel, payload):
        backlog.put(payload)

    conn = None
    try:
        # A dedicated connection: LISTEN has to hold it for the life of the stream
        conn = await asyncpg.connect(LISTEN_DSN, timeout=DB_TIMEOUT_SECONDS,
                                     command_timeout=DB_TIMEOUT_SECONDS)
        conn.add_termination_listener(lambda _: backlog.put(None))
        await conn.add_listener(NOTIFY_CHANNEL, on_notify)
    except Exception:
        logger.exception("Could not start the event stream listener")
        if conn:
            conn.terminate()
        raise HTTPException(status_code=503, detail="Event stream unavailable")
    return _ListenerStreamingResponse(
        _sse_messages(backlog.queue), conn, on_notify, backlog.end_scope,
        media_type="text/event-stream",
        # no-transform stops proxies (including Next.js compression) from buffering
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
    )

@router.post("", response_model=EventResponse, status_code=status.HTTP_201_CREATED)
async def create_event(data: EventCreate, db: AsyncSession = Depends(get_db)):
    if data.project_id:
        proj = await db.execute(select(Project.id).where(Project.id == data.project_id))
        if not proj.scalar_one_or_none():
            raise HTTPException(status_code=404, detail="Project not found")
    fields = data.model_dump()
    if fields["module"] is None:
        # Events the Telegram bot posts belong to Austin
        fields["module"] = "austin" if data.source == "bot" else DEFAULT_MODULE
    event = await emit(**fields)
    if not event:
        raise HTTPException(status_code=503, detail="Event could not be stored")
    return event
