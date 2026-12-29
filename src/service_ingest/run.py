"""The service-ingest job: reads every configured target once and stores what it read.

Every 30 minutes (src/scheduler/jobs.py). Railway, Render and Supabase are read each run; Search
Console, GA4 and Anthropic's cost report every 6 hours, since the days they read change once a
day. A target that could not be read keeps
its last good data, with the error and when it was tried. A target whose setting was removed
loses its row. Run once by hand, without waiting for the job:

    .venv/bin/python -m src.service_ingest
"""
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import and_, delete, not_, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import get_settings
from src.db.models import ApiSpendDay, Project, ServiceRead as ServiceReadRow
from src.service_ingest import anthropic_cost, ga4, railway, render, search_console, supabase
from src.service_ingest.base import (
    HEALTH, MAX_ERROR, IngestError, ServiceRead, new_client, text)
from src.service_ingest.targets import pairs

logger = logging.getLogger(__name__)

INTERVAL_MINUTES = 30
# Past this with no good read, the page calls a target's data stale (two runs missed). Search
# Console's own spacing is added to it
STALE_AFTER = timedelta(minutes=3 * INTERVAL_MINUTES)
# Kept well inside the job's 10-minute timeout: no target starts after this
RUN_SECONDS = 7 * 60
_clock = time.monotonic  # the tests move it

# Every source, in the order the page lists them, with how Hunter reads its name
SOURCES = {"railway": "Railway", "render": "Render", "supabase": "Supabase",
           "search_console": "Search Console", "ga4": "GA4", "anthropic": "Anthropic API"}
# How long a good read lasts before the next run reads that target again. Anthropic's cost data
# lands within 4 to 24 hours, so more often would read the same days again
EVERY = {"search_console": timedelta(hours=6), "ga4": timedelta(hours=6),
         "anthropic": timedelta(hours=6)}


@dataclass(frozen=True)
class Target:
    project_key: str
    source: str
    target: str  # what is stored and shown: ids or a site, never a key
    # read(client, now): the read, with the key inside
    read: Callable[[httpx.AsyncClient, datetime], Awaitable[ServiceRead]]
    # The same for a target never read well before, when its first read goes further back
    # (Anthropic's cost report fills its history). None: read is used
    read_first: Callable[[httpx.AsyncClient, datetime], Awaitable[ServiceRead]] | None = None


@dataclass(frozen=True)
class Due:
    """What the run needs of a stored row to decide whether its target is due."""
    checked_at: datetime
    ok_at: datetime | None
    error: str | None


def stale_after(source: str) -> timedelta:
    return STALE_AFTER + EVERY.get(source, timedelta())


def targets(settings=None) -> list[Target]:
    """Every target the settings name. A reader with no key set reads nothing."""
    settings = settings or get_settings()
    found = []
    tokens = dict(pairs(settings.railway_tokens))
    for key, ids in pairs(settings.railway_services):
        if key in tokens:
            project_id, environment_id, service_id = ids.split("/")
            found.append(Target(key, "railway", ids, lambda client, now, t=tokens[key],
                                p=project_id, e=environment_id, s=service_id:
                                railway.read(client, t, p, e, s)))
    if settings.render_api_key:
        for key, service_id in pairs(settings.render_services):
            found.append(Target(key, "render", service_id, lambda client, now, k=settings.render_api_key,
                                s=service_id: render.read(client, k, s)))
    if settings.supabase_access_token:
        for key, ref in pairs(settings.supabase_projects):
            found.append(Target(key, "supabase", ref, lambda client, now,
                                t=settings.supabase_access_token, r=ref:
                                supabase.read(client, t, r)))
    for key, site in pairs(settings.search_console_sites):
        found.append(Target(key, "search_console", site,
                            lambda client, now, s=site: search_console.read(s, now.date())))
    for key, property_id in pairs(settings.ga4_properties):
        found.append(Target(key, "ga4", property_id,
                            lambda client, now, p=property_id: ga4.read(p)))
    if settings.anthropic_admin_key:
        for key, target in pairs(settings.anthropic_cost_targets):
            found.append(Target(
                key, "anthropic", target,
                lambda client, now, k=settings.anthropic_admin_key, t=target:
                anthropic_cost.read(client, k, t, now),
                read_first=lambda client, now, k=settings.anthropic_admin_key, t=target:
                anthropic_cost.read(client, k, t, now, anthropic_cost.BACKFILL_DAYS)))
    return found


def configured_sources(settings=None) -> list[str]:
    """The sources that have something to read, in SOURCES order."""
    have = {t.source for t in targets(settings)}
    return [s for s in SOURCES if s in have]


def _facts(read: ServiceRead) -> list[dict]:
    return [{k: v for k, v in asdict(f).items() if v is not None} for f in read.facts]


async def store(db: AsyncSession, project_id, target: Target, now: datetime,
                read: ServiceRead | None, error: str | None) -> None:
    """Saves one target's read. A failed one keeps the last good data."""
    if read is not None:
        values = dict(name=text(read.name, 100), status=text(read.status, 40),
                      health=read.health if read.health in HEALTH else "unknown",
                      url=read.url if read.url and len(read.url) <= 500 else None,
                      facts=_facts(read), note=text(read.note, 300),
                      checked_at=now, ok_at=now, error=None)
    else:
        values = dict(checked_at=now, error=error)
    # Only over a row read at the same time or before: of two runs that overlap (the scheduled
    # one and one by hand), the one that started first and ends last can't write older data
    written = await db.scalar(insert(ServiceReadRow)
                              .values(project_id=project_id, source=target.source,
                                      target=target.target, **values)
                              .on_conflict_do_update(constraint="uq_service_reads_target",
                                                     set_={**values, "updated_at": now},
                                                     where=ServiceReadRow.checked_at <= now)
                              .returning(ServiceReadRow.id))
    if written is not None and read is not None and read.spend is not None:
        await store_spend(db, project_id, target, now, read)
    await db.commit()


async def store_spend(db: AsyncSession, project_id, target: Target, now: datetime,
                      read: ServiceRead) -> None:
    """A cost report's days replace the ones stored for the days it covered (in the caller's
    transaction, with the read itself)."""
    mine = and_(ApiSpendDay.project_id == project_id, ApiSpendDay.source == target.source,
                ApiSpendDay.target == target.target)
    await db.execute(delete(ApiSpendDay).where(
        mine, ApiSpendDay.day >= read.spend_from, ApiSpendDay.day < read.spend_to))
    if read.spend:
        await db.execute(insert(ApiSpendDay), [
            dict(project_id=project_id, source=target.source, target=target.target, day=s.day,
                 model=s.model, amount_usd=s.amount_usd, requests=s.requests, read_at=now)
            for s in read.spend])


async def _forget_unlisted(db: AsyncSession, listed: set[tuple], spend_kept: set[tuple]) -> None:
    """Drops the rows of targets no longer in the settings (or of deleted projects), and the
    spend days of targets no longer named, so a key ID taken out (or moved to another project)
    stops counting. spend_kept: the targets still named, read or not: an admin key taken out
    or being changed stops the reads, but never loses the history older than one read holds."""
    for model, kept in ((ServiceReadRow, listed), (ApiSpendDay, spend_kept)):
        gone = delete(model)
        if kept:
            gone = gone.where(not_(or_(*(and_(model.project_id == pid, model.source == source,
                                              model.target == target)
                                         for pid, source, target in kept))))
        await db.execute(gone)
    await db.commit()


async def ingest(db: AsyncSession, now: datetime | None = None, settings=None,
                 client: httpx.AsyncClient | None = None) -> dict:
    """Reads every target due once. Returns {"ok": n, "failed": n, "not_due": n}, with
    "unknown_keys": [...] for keys that name no live project and "left": n when the run's time
    limit stopped it."""
    now = now or datetime.now(timezone.utc)
    found = targets(settings)
    rows = await db.execute(select(Project.key, Project.id)
                            .where(Project.deleted_at.is_(None), Project.key.is_not(None)))
    projects = {key: pid for key, pid in rows}
    unknown = sorted({t.project_key for t in found if t.project_key not in projects})
    found = [t for t in found if t.project_key in projects]
    listed = {(projects[t.project_key], t.source, t.target) for t in found}
    named = {(projects[key], "anthropic", target)
             for key, target in pairs((settings or get_settings()).anthropic_cost_targets)
             if key in projects}
    await _forget_unlisted(db, listed, listed | named)
    # Plain values, not ORM rows: a rollback after a failed save expires the rows, and reading
    # one again would need the database outside the session's await
    stored = {(pid, source, target): Due(checked_at, ok_at, error) for pid, source, target,
              checked_at, ok_at, error in (await db.execute(select(
                  ServiceReadRow.project_id, ServiceReadRow.source, ServiceReadRow.target,
                  ServiceReadRow.checked_at, ServiceReadRow.ok_at, ServiceReadRow.error))).all()}
    counts = {"ok": 0, "failed": 0, "not_due": 0}
    if unknown:
        counts["unknown_keys"] = unknown
        logger.warning("Service ingestors: %s name no project: check the project keys in the "
                       "settings", ", ".join(unknown))
    # Never read first, then the longest unread, so a run cut short starts with what it left
    found.sort(key=lambda t: (stored.get((projects[t.project_key], t.source, t.target)) is not None,
                              getattr(stored.get((projects[t.project_key], t.source, t.target)),
                                      "checked_at", None) or now))
    deadline = _clock() + RUN_SECONDS
    own_client = client is None
    client = client or new_client()
    left = 0
    try:
        for target in found:
            project_id = projects[target.project_key]
            row = stored.get((project_id, target.source, target.target))
            every = EVERY.get(target.source)
            if every and row is not None and row.error is None and row.ok_at is not None \
                    and now - row.ok_at < every:
                counts["not_due"] += 1
                continue
            if _clock() >= deadline:
                left += 1
                continue
            error = None
            first = row is None or row.ok_at is None
            reader = target.read_first if first and target.read_first else target.read
            try:
                read = await reader(client, now)
            except IngestError as e:
                read, error = None, str(e)[:MAX_ERROR]
            except (AttributeError, TypeError, KeyError, IndexError, ValueError):
                # An answer in another shape than documented: this target, not the whole run
                logger.warning("Service ingestors: %s %s: unexpected answer", target.source,
                               target.target, exc_info=True)
                read, error = None, f"{SOURCES[target.source]}'s answer was not in the shape expected"
            except Exception as e:  # noqa: BLE001 - one target never stops the others
                # Its type only: a library's words can quote an answer or an address
                logger.warning("Service ingestors: %s %s: %s", target.source, target.target,
                               type(e).__name__)
                read, error = None, f"{SOURCES[target.source]} could not be read ({type(e).__name__})"
            if error:
                logger.warning("Service ingestors: %s %s: %s", target.source, target.target, error)
            try:
                await store(db, project_id, target, now, read, error)
            except SQLAlchemyError as e:
                await db.rollback()
                error = error or "could not be saved"
                logger.warning("Service ingestors: %s %s: could not be saved (%s)",
                               target.source, target.target, type(e).__name__)
            counts["failed" if error else "ok"] += 1
    finally:
        if own_client:
            await client.aclose()
    if left:
        counts["left"] = left
    return counts


def all_failed(counts: dict) -> bool:
    return bool(counts["failed"]) and not counts["ok"]


async def run_job() -> None:
    """The scheduled job. Raises (so the supervisor says so) only when every target tried
    failed. One target's error shows on the Integrations page."""
    if not get_settings().service_ingest:
        return
    # With nothing set up it still runs: rows of targets taken out of the settings go
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        counts = await ingest(db)
    if all_failed(counts):
        raise IngestError(f"None of the {counts['failed']} services tried could be read; see "
                          "the Integrations page.")
    if counts["failed"] or counts.get("unknown_keys"):
        logger.info("Service ingestors: %s", counts)


async def _main() -> int:
    from src.db.session import AsyncSessionLocal
    if not targets():
        async with AsyncSessionLocal() as db:
            await ingest(db)  # reads nothing, and drops the rows of targets taken out
        print("Service ingestors: nothing to read. Set RAILWAY_SERVICES and RAILWAY_TOKENS, "
              "RENDER_SERVICES and RENDER_API_KEY, SUPABASE_PROJECTS and SUPABASE_ACCESS_TOKEN, "
              "SEARCH_CONSOLE_SITES, GA4_PROPERTIES, or ANTHROPIC_COST_TARGETS and "
              "ANTHROPIC_ADMIN_KEY in .env (README: Service ingestors).")
        return 0
    async with AsyncSessionLocal() as db:
        counts = await ingest(db)
    extra = ""
    if counts.get("unknown_keys"):
        extra += f"; no project has the key {', '.join(counts['unknown_keys'])}"
    if counts.get("left"):
        extra += f"; {counts['left']} left for the next run"
    print(f"Service ingestors: {counts['ok']} read, {counts['failed']} failed, "
          f"{counts['not_due']} not due yet{extra}. Details on the Integrations page.")
    return 1 if all_failed(counts) else 0
