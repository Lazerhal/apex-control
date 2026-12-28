"""Claude Code's token use as an APEX metric (Ledger): tokens per project, session and day for
every Claude Code run on this PC, from its session logs (src/ledger/claude_tokens.py) and its
OpenTelemetry metrics (src/ledger/claude_otel.py), side by side so each checks the other.

GET /api/costs/claude-code is read only and has the app's usual auth. The metrics come in at
POST /api/claude-otel/v1/metrics, which takes APEX_CLAUDE_OTEL_KEY and nothing else.
"""
import hmac
import json
import zlib
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.claude_token_schemas import (
    BySource, ClaudeTokensResponse, DayTokens, LiveState, LogsState, ModelTokens, OriginTokens,
    ProjectTokens, SessionTokens, SourceCheck, Tokens)
from src.api.routers.costs import ref
from src.config import get_settings
from src.db.models import ClaudeLogFile, ClaudeLogMessage, ClaudeOtelPoint, Project
from src.db.session import get_db
from src.ledger.claude_otel import BadRequest, points_of, store
from src.ledger.claude_tokens import log_dirs

router = APIRouter(prefix="/api/costs/claude-code", tags=["costs"])
otel_router = APIRouter(prefix="/api/claude-otel", tags=["costs"])

MAX_SESSIONS = 25
# Two sources differ when their totals for a session are this share apart, and more than
# CHECK_TOKENS. Claude Code's small background calls (titles, summaries) are in its metrics but
# not its logs, so live runs a little higher
CHECK_SHARE = 0.05
CHECK_TOKENS = 5000
MAX_BODY = 4 * 1024 * 1024
MAX_UNZIPPED = 16 * 1024 * 1024
FIELDS = ("input", "output", "cache_read", "cache_creation")
# How the report keys live points sent with no session id (a session id never has a colon)
UNNAMED = "unnamed:"


def live_key(row) -> str:
    return row.session_id or f"{UNNAMED}{row.origin or ''}:{row.project_id or ''}"


# ── Taking in the metrics ─────────────────────────────────────────

def _key_matches(request: Request) -> bool:
    key = get_settings().apex_claude_otel_key
    scheme, _, sent = (request.headers.get("authorization") or "").partition(" ")
    return bool(key) and scheme.lower() == "bearer" and hmac.compare_digest(
        sent.strip().encode(), key.encode())


async def _body(request: Request) -> bytes:
    data = bytearray()
    async for part in request.stream():
        data += part
        if len(data) > MAX_BODY:
            raise HTTPException(413, f"A metrics request may be at most {MAX_BODY} bytes")
    encoding = (request.headers.get("content-encoding") or "identity").strip().lower()
    if encoding == "identity":
        return bytes(data)
    if encoding != "gzip":
        raise HTTPException(415, "Send the metrics uncompressed or gzip")
    unzip = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        out = unzip.decompress(bytes(data), MAX_UNZIPPED + 1)
    except zlib.error:
        raise HTTPException(400, "The gzip body could not be read") from None
    if len(out) > MAX_UNZIPPED or unzip.unconsumed_tail:
        raise HTTPException(413, f"A metrics request may be at most {MAX_UNZIPPED} bytes unzipped")
    return out


@otel_router.post("/v1/metrics")
async def take_metrics(request: Request, db: AsyncSession = Depends(get_db)):
    """OTLP over HTTP, JSON only (OTEL_EXPORTER_OTLP_PROTOCOL=http/json). Keeps Claude Code's
    token points and drops the rest of the request unread."""
    # Off (no APEX_CLAUDE_OTEL_KEY): no key matches, so nothing is taken in
    if not _key_matches(request):
        raise HTTPException(401, "Not authenticated")
    kind = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    if kind != "application/json":
        raise HTTPException(415, "Send OTLP as JSON: OTEL_EXPORTER_OTLP_PROTOCOL=http/json")
    try:
        body = json.loads(await _body(request))
        points, refused = points_of(body)
    except (ValueError, RecursionError) as e:
        # BadRequest is Ledger's own words; a JSON error would quote the body
        raise HTTPException(400, str(e) if isinstance(e, BadRequest)
                            else "The body is not JSON") from None
    await store(db, points)
    if refused:
        return JSONResponse({"partialSuccess": {
            "rejectedDataPoints": str(refused),
            "errorMessage": "token points without a known type, model, time or count"}})
    return JSONResponse({})


# ── The report ────────────────────────────────────────────────────

class Count:
    """Tokens added up, as a Tokens once done."""
    __slots__ = FIELDS

    def __init__(self):
        for name in FIELDS:
            setattr(self, name, 0)

    def add(self, **values) -> None:
        for name in FIELDS:
            setattr(self, name, getattr(self, name) + int(values.get(name) or 0))

    @property
    def total(self) -> int:
        return sum(getattr(self, name) for name in FIELDS)

    def out(self) -> Tokens:
        return Tokens(**{name: getattr(self, name) for name in FIELDS}, total=self.total)


class Pair:
    __slots__ = ("logs", "live")

    def __init__(self):
        self.logs, self.live = Count(), Count()

    def out(self) -> dict:
        return {"logs": self.logs.out(), "live": self.live.out()}

    @property
    def size(self) -> int:
        return max(self.logs.total, self.live.total)


class Session(Pair):
    # project_id: the first live point's project; log_project: the logs' project
    __slots__ = ("project_id", "log_project", "origin", "log_origin", "entrypoint", "models",
                 "first_at", "last_at")

    def __init__(self):
        super().__init__()
        self.project_id = self.log_project = self.origin = self.log_origin = None
        self.entrypoint = None
        self.models = set()
        self.first_at = self.last_at = None

    def seen(self, first: datetime, last: datetime) -> None:
        self.first_at = first if self.first_at is None else min(self.first_at, first)
        self.last_at = last if self.last_at is None else max(self.last_at, last)

    def agree(self) -> bool | None:
        if not (self.logs.total and self.live.total):
            return None
        gap = abs(self.logs.total - self.live.total)
        return gap <= CHECK_TOKENS or gap <= CHECK_SHARE * self.size


@router.get("", response_model=ClaudeTokensResponse)
async def get_claude_tokens(days: int = Query(30, ge=1, le=365), db: AsyncSession = Depends(get_db)):
    """Claude Code's tokens over the last `days` days, by project, kind of run, day, model and
    session, with each source's figures side by side."""
    settings = get_settings()
    tz = settings.apex_timezone
    since = datetime.now(timezone.utc) - timedelta(days=days)
    await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))

    m = ClaudeLogMessage
    log_day = func.date(func.timezone(tz, m.at)).label("day")
    log_rows = (await db.execute(
        select(m.session_id, m.project_id, m.origin, m.entrypoint, m.model, log_day,
               func.sum(m.input_tokens).label("input"), func.sum(m.output_tokens).label("output"),
               func.sum(m.cache_read_tokens).label("cache_read"),
               func.sum(m.cache_creation_tokens).label("cache_creation"),
               func.min(m.at).label("first"), func.max(m.at).label("last"))
        .where(m.at >= since)
        .group_by(m.session_id, m.project_id, m.origin, m.entrypoint, m.model, log_day)
        # Newest first: a session's project, kind of run and entrypoint are its latest ones
        .order_by(func.max(m.at).desc()))).all()

    p = ClaudeOtelPoint
    live_day = func.date(func.timezone(tz, p.at)).label("day")
    live_rows = (await db.execute(
        select(p.session_id, p.origin, p.project_id, p.model, p.kind, live_day,
               func.sum(p.tokens).label("tokens"),
               func.min(p.at).label("first"), func.max(p.at).label("last"))
        .where(p.at >= since)
        .group_by(p.session_id, p.origin, p.project_id, p.model, p.kind, live_day))).all()

    sessions: dict[str, Session] = defaultdict(Session)
    by_day, by_model = defaultdict(Pair), defaultdict(Pair)
    totals = Pair()
    for row in log_rows:
        values = {name: getattr(row, name) for name in FIELDS}
        s = sessions[row.session_id]
        s.logs.add(**values)
        s.log_project = s.log_project or row.project_id
        s.log_origin = s.log_origin or row.origin
        s.entrypoint = s.entrypoint or row.entrypoint
        s.models.add(row.model)
        s.seen(row.first, row.last)
        by_day[row.day].logs.add(**values)
        by_model[row.model].logs.add(**values)
        totals.logs.add(**values)
    unnamed = 0
    for row in live_rows:
        values = {row.kind: row.tokens}
        # Points with no session id: their tokens count wherever their labels put them, but
        # they are no session of their own (several launches can share one label)
        if not row.session_id:
            unnamed += int(row.tokens or 0)
        s = sessions[live_key(row)]
        s.live.add(**values)
        s.origin = s.origin or row.origin
        s.project_id = s.project_id or row.project_id
        s.models.add(row.model)
        s.seen(row.first, row.last)
        by_day[row.day].live.add(**values)
        by_model[row.model].live.add(**values)
        totals.live.add(**values)

    # A live session seen in the logs before this window still gets its project from them
    unplaced = [sid for sid, s in sessions.items()
                if s.logs.total == 0 and not sid.startswith(UNNAMED)]
    if unplaced:
        for row in (await db.execute(
                select(m.session_id, m.project_id, m.origin, m.entrypoint)
                .where(m.session_id.in_(unplaced)).distinct(m.session_id)
                .order_by(m.session_id, m.at.desc()))).all():
            s = sessions[row.session_id]
            s.log_project = row.project_id
            s.log_origin, s.entrypoint = row.origin, row.entrypoint

    ids = {s.log_project for s in sessions.values() if s.log_project} \
        | {row.project_id for row in (*log_rows, *live_rows) if row.project_id}
    projects = {pr.id: pr for pr in await db.scalars(select(Project).where(Project.id.in_(ids)))} \
        if ids else {}

    def known(pid):
        return pid if pid in projects else None

    # By project, row by row: a live point counts for the project it was stored with (its logs'
    # project when it has none), so one session's tokens can fall to two projects
    by_project = defaultdict(Pair)
    project_sessions = defaultdict(set)
    for row in log_rows:
        pid = known(row.project_id)
        by_project[pid].logs.add(**{name: getattr(row, name) for name in FIELDS})
        project_sessions[pid].add(row.session_id)
    for row in live_rows:
        sid = live_key(row)
        pid = known(row.project_id or sessions[sid].log_project)
        by_project[pid].live.add(**{row.kind: row.tokens})
        if not sid.startswith(UNNAMED):
            project_sessions[pid].add(sid)

    by_origin, origin_sessions = defaultdict(Pair), defaultdict(int)
    check = SourceCheck(both=0, logs_only=0, live_only=0, differ=0)
    for sid, s in sessions.items():
        origin = s.origin or s.log_origin or "other"
        named = not sid.startswith(UNNAMED)
        by_origin[origin].logs.add(**{n: getattr(s.logs, n) for n in FIELDS})
        by_origin[origin].live.add(**{n: getattr(s.live, n) for n in FIELDS})
        origin_sessions[origin] += named
        if not named:
            continue
        agree = s.agree()
        if agree is None:
            if s.logs.total:
                check.logs_only += 1
            else:
                check.live_only += 1
        else:
            check.both += 1
            check.differ += not agree

    def project_ref(pid):
        return ref(projects[pid]) if pid in projects else None

    named_sessions = [(sid, s) for sid, s in sessions.items() if not sid.startswith(UNNAMED)]
    largest = sorted(named_sessions, key=lambda item: (-item[1].size, item[0]))[:MAX_SESSIONS]
    files, last_scan = (await db.execute(
        select(func.count(), func.max(ClaudeLogFile.scanned_at)))).one()
    newest_log = await db.scalar(select(func.max(m.at)))
    newest_live, received = (await db.execute(select(func.max(p.at), func.max(p.received_at)))).one()

    return ClaudeTokensResponse(
        days=days, since=since, timezone=tz,
        logs_state=LogsState(on=settings.claude_usage_logs.strip().lower() != "off",
                             folders=[str(d) for d in log_dirs()], files=files,
                             last_scan_at=last_scan, newest_at=newest_log),
        live_state=LiveState(on=bool(settings.apex_claude_otel_key), newest_at=newest_live,
                             received_at=received),
        totals=BySource(**totals.out()),
        projects=sorted(
            (ProjectTokens(project=project_ref(pid), sessions=len(project_sessions[pid]),
                           **pair.out())
             for pid, pair in by_project.items()),
            key=lambda r: (-max(r.logs.total, r.live.total), r.project is None,
                           r.project.name if r.project else "")),
        origins=sorted(
            (OriginTokens(origin=o, sessions=origin_sessions[o], **pair.out())
             for o, pair in by_origin.items()),
            key=lambda r: (-max(r.logs.total, r.live.total), r.origin)),
        by_day=[DayTokens(day=d, **by_day[d].out()) for d in sorted(by_day)],
        models=sorted((ModelTokens(model=name, **pair.out()) for name, pair in by_model.items()),
                      key=lambda r: (-max(r.logs.total, r.live.total), r.model)),
        sessions=[SessionTokens(
            session=sid[:8],
            project=project_ref(s.log_project or s.project_id),
            origin=s.origin or s.log_origin or "other",
            entrypoint=s.entrypoint, models=sorted(s.models), first_at=s.first_at,
            last_at=s.last_at, agree=s.agree(), **s.out()) for sid, s in largest],
        session_count=len(named_sessions), live_unnamed=unnamed, check=check)
