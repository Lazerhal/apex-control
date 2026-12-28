"""Claude Code's token use, second source: its built-in OpenTelemetry metrics, for live numbers.

Every Claude Code launch on this PC sends its metrics to APEX (OTLP over HTTP, JSON) at
POST /api/claude-otel/v1/metrics, with APEX_CLAUDE_OTEL_KEY as a bearer key. Of everything a
launch can send, only claude_code.token.usage is kept: per interval, the session's id, the model,
the kind of token and how many. Prompts and code are never part of a metric; anything else in the
request (other metrics, user and account ids, the host) is dropped unread.

Claude Code sends delta points by default: each one is the tokens since the one before. A
cumulative series (OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE=cumulative) is turned into
the same, by taking each total from the one before it. A point sent twice (a retry) counts once.
"""
import math
import re
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert

from src.db.models import ClaudeOtelPoint, Project

METRIC = "claude_code.token.usage"
SERVICE = "claude-code"
# OpenTelemetry's names for the kinds, as Claude Code sends them
KINDS = {"input": "input", "output": "output", "cacheRead": "cache_read",
         "cacheCreation": "cache_creation"}
DELTA, CUMULATIVE = 1, 2
TEMPORALITY = {1: DELTA, 2: CUMULATIVE, "1": DELTA, "2": CUMULATIVE,
               "AGGREGATION_TEMPORALITY_DELTA": DELTA,
               "AGGREGATION_TEMPORALITY_CUMULATIVE": CUMULATIVE}
MAX_POINTS = 5000  # in one request; Claude Code sends a few dozen
MAX_TOKENS = 2**40
MAX_NS = 2**63 - 1
SESSION_ID = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
ORIGIN = re.compile(r"^[a-z][a-z0-9-]{0,19}$")
PROJECT_KEY = re.compile(r"^[A-Z]{2,5}$")
# A lock of its own, so two requests never take the same cumulative total from each other
LOCK_ID = 0x4C434F54  # "LCOT"


class BadRequest(ValueError):
    """The request is not OTLP JSON. The message is Ledger's own words, never the request's."""


@dataclass(frozen=True)
class Point:
    session_id: str
    model: str
    kind: str
    origin: str | None
    project_key: str | None
    start_ns: int
    time_ns: int
    value: int
    cumulative: bool


def attributes(items) -> dict[str, object]:
    """An OTLP attribute list as a dict of its simple values (strings, numbers, booleans)."""
    found = {}
    for item in items if isinstance(items, list) else ():
        if not isinstance(item, dict) or not isinstance(item.get("key"), str):
            continue
        value = item.get("value")
        if not isinstance(value, dict):
            continue
        for name in ("stringValue", "intValue", "doubleValue", "boolValue"):
            if name in value:
                found[item["key"]] = value[name]
                break
    return found


def nanos(value) -> int | None:
    """A time in nanoseconds since 1970: JSON gives int64s as strings, some senders as numbers."""
    if isinstance(value, str) and value.isdigit() and len(value) <= 19:
        value = int(value)
    elif isinstance(value, dict) and type(value.get("low")) is int and type(value.get("high")) is int:
        # OpenTelemetry JS's long bits: two 32-bit halves, low one signed
        value = (value["high"] << 32) | (value["low"] & 0xFFFFFFFF)
    if type(value) is int and 0 < value <= MAX_NS:
        return value
    return None


def number(point: dict) -> int | None:
    value = point.get("asInt", point.get("asDouble"))
    if isinstance(value, str):
        try:
            value = float(value) if "." in value or "e" in value.lower() else int(value)
        except ValueError:
            return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        value = round(value)
    return value if 0 <= value < MAX_TOKENS else None


def text_value(value, pattern: re.Pattern | None = None, limit: int = 100) -> str | None:
    if not isinstance(value, str) or not value or len(value) > limit or not value.isprintable():
        return None
    return value if pattern is None or pattern.match(value) else None


def points_of(body) -> tuple[list[Point], int]:
    """The token points in an OTLP ExportMetricsServiceRequest (JSON), and how many token points
    were refused as not readable. Everything else in it is skipped."""
    if not isinstance(body, dict):
        raise BadRequest("the body is not an OTLP metrics request")
    found, refused = [], 0
    resources = body.get("resourceMetrics")
    for resource in resources if isinstance(resources, list) else ():
        if not isinstance(resource, dict):
            continue
        own = attributes((resource.get("resource") or {}).get("attributes")
                         if isinstance(resource.get("resource"), dict) else None)
        if own.get("service.name") != SERVICE:
            continue
        origin = text_value(own.get("apex.origin"), ORIGIN, 20)
        project_key = text_value(own.get("apex.project"), PROJECT_KEY, 5)
        scopes = resource.get("scopeMetrics")
        for scope in scopes if isinstance(scopes, list) else ():
            metrics = scope.get("metrics") if isinstance(scope, dict) else None
            for metric in metrics if isinstance(metrics, list) else ():
                if not isinstance(metric, dict) or metric.get("name") != METRIC:
                    continue
                data = metric.get("sum")
                if not isinstance(data, dict):
                    continue
                temporality = TEMPORALITY.get(scalar(data.get("aggregationTemporality")))
                given = data.get("dataPoints")
                for point in given if isinstance(given, list) else ():
                    if len(found) + refused >= MAX_POINTS:
                        raise BadRequest(f"more than {MAX_POINTS} token points in one request")
                    made = point_of(point, temporality, origin, project_key)
                    if made is None:
                        refused += 1
                    else:
                        found.append(made)
    return found, refused


def scalar(value) -> int | str | None:
    """A value fit to look up in a dict: a list or an object sent in its place is not."""
    return value if isinstance(value, (int, str)) and not isinstance(value, bool) else None


def point_of(point, temporality, origin, project_key) -> Point | None:
    if not isinstance(point, dict) or temporality is None:
        return None
    own = attributes(point.get("attributes"))
    kind = KINDS.get(scalar(own.get("type")))
    model = text_value(own.get("model"))
    start, end, value = nanos(point.get("startTimeUnixNano")), nanos(point.get("timeUnixNano")), \
        number(point)
    if kind is None or model is None or start is None or end is None or value is None \
            or end < start:
        return None
    return Point(session_id=text_value(own.get("session.id"), SESSION_ID) or "", model=model,
                 kind=kind, origin=origin, project_key=project_key, start_ns=start, time_ns=end,
                 value=value, cumulative=temporality == CUMULATIVE)


def at_of(ns: int) -> datetime:
    return datetime.fromtimestamp(ns / 1e9, timezone.utc)


def since(total: int, before: int | None) -> int:
    """A cumulative total's tokens since the one before it. A total that fell is a series that
    started again: all of it is new."""
    return total if before is None or total < before else total - before


async def store(db, points: list[Point]) -> int:
    """Saves the points and commits. Returns how many were new. Cumulative totals become the
    tokens since the series' point before; a point that arrives late, between two stored ones,
    takes its share from the point after it, so each interval keeps its own tokens whatever the
    order they came in. Each point gets the live project its launch's key names now."""
    if not points:
        return 0
    await db.execute(text("SELECT pg_advisory_xact_lock(:id)"), {"id": LOCK_ID})
    keys = {p.project_key for p in points if p.project_key}
    projects = dict((await db.execute(
        select(Project.key, Project.id).where(Project.key.in_(keys), Project.deleted_at.is_(None))
    )).all()) if keys else {}
    new = 0
    for p in sorted(points, key=lambda p: p.time_ns):
        tokens, total = p.value, None
        if p.cumulative:
            total = p.value
            series = (ClaudeOtelPoint.session_id == p.session_id, ClaudeOtelPoint.model == p.model,
                      ClaudeOtelPoint.kind == p.kind, ClaudeOtelPoint.start_ns == p.start_ns,
                      ClaudeOtelPoint.total.is_not(None))
            if await db.scalar(select(ClaudeOtelPoint.id).where(
                    *series, ClaudeOtelPoint.time_ns == p.time_ns)) is not None:
                continue  # sent again
            before = await db.scalar(
                select(ClaudeOtelPoint.total).where(*series, ClaudeOtelPoint.time_ns < p.time_ns)
                .order_by(ClaudeOtelPoint.time_ns.desc()).limit(1))
            after = (await db.execute(
                select(ClaudeOtelPoint.id, ClaudeOtelPoint.total)
                .where(*series, ClaudeOtelPoint.time_ns > p.time_ns)
                .order_by(ClaudeOtelPoint.time_ns).limit(1))).first()
            tokens = since(total, before)
            if after is not None:
                await db.execute(update(ClaudeOtelPoint).where(ClaudeOtelPoint.id == after.id)
                                 .values(tokens=since(after.total, total)))
        stmt = insert(ClaudeOtelPoint).values(
            session_id=p.session_id, model=p.model, kind=p.kind, origin=p.origin,
            project_key=p.project_key, project_id=projects.get(p.project_key),
            start_ns=p.start_ns, time_ns=p.time_ns, at=at_of(p.time_ns),
            tokens=tokens, total=total).on_conflict_do_nothing(
            constraint="uq_claude_otel_points_point").returning(ClaudeOtelPoint.id)
        if (await db.execute(stmt)).first() is not None:
            new += 1
    await db.commit()
    return new
