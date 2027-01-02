"""Scout: research a question on the web and answer it with sources, and the scans of the live
projects (src/scout/scans.py).

Reading the scans from other code or another module:

- GET /api/scout/scans: the newest scan of each live project and kind, whole. ?project=KEY and
  ?kind=growth|competitors narrow it down
- GET /api/scout/scans/history: the earlier ones too, newest first
- in Python: scans.latest(db, project_id, kind) and scans.history(db, project_id, kind, limit)

A scan's fields are in src/scout/scan_rules.py (Scan). Every claim in it is a quote with its url, its
page and read_on, the day it was read; fit, why a place fits, is the model's reading and no claim.
"""
import logging
import time
import uuid
from datetime import datetime, timezone
from functools import lru_cache

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.routers.integrations import web_link
from src.api.schemas import (
    ProjectKeyRef, ScoutReportDetail, ScoutReportItem, ScoutResearchRequest,
    ScoutResearchResponse, ScoutScanRequest, ScoutSource, TaskBoardProject,
)
from src.auth import get_current_user_or_bot
from src.config import get_settings
from src.db.models import Project, ScoutReport
from src.db.session import get_db
from src.events import emit
from src.scout import scans
from src.scout.pipeline import Scout, ScoutError, may_ask_grok

router = APIRouter(prefix="/api/scout", tags=["scout"])
logger = logging.getLogger(__name__)


@lru_cache()
def get_scout() -> Scout:
    return Scout.from_settings(get_settings())


@router.post("/research", response_model=ScoutResearchResponse)
async def research(data: ScoutResearchRequest, db: AsyncSession = Depends(get_db),
                   user: dict = Depends(get_current_user_or_bot),
                   scout: Scout = Depends(get_scout)):
    actor = str(user.get("sub") or "unknown")[:100]
    project_id = None
    if data.project:
        project_id = (await db.execute(
            select(Project.id).where(Project.key == data.project, Project.deleted_at.is_(None))
        )).scalar_one_or_none()
        if project_id is None:
            raise HTTPException(status_code=404, detail=f"No project with key {data.project}")
    await db.commit()  # gives the connection back while the research runs

    started = time.monotonic()
    # The question itself stays out of events: it may be sensitive
    # live as it is used: a private question, or a local-only project's, is never sent to Grok
    details = {"project": data.project, "sensitive": data.sensitive,
               "live": data.live and may_ask_grok(data.project, data.sensitive) is None}
    async def failed(reason: str):
        await emit("scout.research.failed", "api", module="scout", project_id=project_id,
                   actor=actor[:50], status="error",
                   latency_ms=int((time.monotonic() - started) * 1000),
                   payload={**details, "error": reason[:500]})

    try:
        report = await scout.research(data.question, data.project, data.sensitive, project_id,
                                      live=data.live)
        latency_ms = int((time.monotonic() - started) * 1000)
        row = ScoutReport(question=data.question, project_id=project_id,
                          sensitive=data.sensitive, provider_used=report.provider_used,
                          model=report.model[:100], answer=report.answer, sources=report.sources,
                          fallback_reason=report.fallback_reason, requested_by=actor,
                          latency_ms=latency_ms)
        db.add(row)
        await db.commit()
        await db.refresh(row)
    except ScoutError as e:
        await failed(str(e))
        raise HTTPException(status_code=502, detail=f"Scout could not answer: {e}")
    except Exception as e:
        logger.exception("Scout research failed")
        await failed(f"internal error ({type(e).__name__})")
        raise HTTPException(status_code=500, detail="Scout failed with an internal error")
    await emit("scout.research.completed", "api", module="scout", project_id=project_id,
               actor=actor[:50], latency_ms=latency_ms,
               payload={**details, "report_id": str(row.id), "provider_used": report.provider_used,
                        "model": report.model, "offline": report.offline,
                        "sources": len(report.sources), "fallback_reason": report.fallback_reason})
    return ScoutResearchResponse(id=row.id, answer=row.answer, sources=row.sources,
                                 provider_used=row.provider_used, offline=report.offline,
                                 fallback_reason=report.fallback_reason)


# How much of an answer the Scout page's list shows
PREVIEW_CHARS = 280


def _preview(answer: str) -> str:
    text = " ".join(answer.split())
    return text if len(text) <= PREVIEW_CHARS else text[:PREVIEW_CHARS - 1].rstrip() + "…"


def _sources(stored) -> list[ScoutSource]:
    """Every stored source, in the order the answer numbers them. One that is not an http(s)
    address, or not in the shape Scout writes, keeps its place without a link, so [n] in the
    answer still points at the right entry."""
    sources = []
    for item in stored if isinstance(stored, list) else []:
        item = item if isinstance(item, dict) else {}
        url = item.get("url") if isinstance(item.get("url"), str) else ""
        title = item.get("title") if isinstance(item.get("title"), str) else ""
        sources.append(ScoutSource(title=title or url, url=web_link(url) or ""))
    return sources


def _project(row: Project | None) -> TaskBoardProject | None:
    # A deleted project's reports stay, without the project
    if row is None or row.deleted_at is not None:
        return None
    return TaskBoardProject(id=row.id, apex_id=row.apex_id, key=row.key, name=row.name)


def _item(report: ScoutReport, project: Project | None, whole: bool = False) -> dict:
    """The list leaves a sensitive report's question and answer out: only the report itself,
    asked for one at a time, shows them."""
    hidden = report.sensitive and not whole
    return dict(id=report.id, created_at=report.created_at,
                question=None if hidden else report.question,
                project=_project(project), sensitive=report.sensitive,
                provider_used=report.provider_used, model=report.model,
                answer_preview=None if hidden else _preview(report.answer),
                source_count=len(_sources(report.sources)),
                fallback_reason=report.fallback_reason, requested_by=report.requested_by,
                latency_ms=report.latency_ms)


@router.get("/reports", response_model=list[ScoutReportItem])
async def list_reports(project: ProjectKeyRef | None = None,
                       limit: int = Query(50, ge=1, le=200),
                       db: AsyncSession = Depends(get_db)):
    """Stored reports, newest first, with the answer cut to a preview. `project` is a live
    project's key."""
    query = (select(ScoutReport, Project)
             .outerjoin(Project, ScoutReport.project_id == Project.id))
    if project:
        query = query.where(Project.key == project, Project.deleted_at.is_(None))
    rows = (await db.execute(
        query.order_by(ScoutReport.created_at.desc(), ScoutReport.id.desc()).limit(limit))).all()
    return [ScoutReportItem(**_item(r, p)) for r, p in rows]


@router.get("/reports/{report_id}", response_model=ScoutReportDetail)
async def get_report(report_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    row = (await db.execute(
        select(ScoutReport, Project).outerjoin(Project, ScoutReport.project_id == Project.id)
        .where(ScoutReport.id == report_id))).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Report not found")
    report, project = row
    return ScoutReportDetail(**_item(report, project, whole=True), answer=report.answer,
                             sources=_sources(report.sources))


# ── Scans of the live projects ────────────────────────────────────

class ScanProject(BaseModel):
    """A live project, and whether it can be scanned."""
    key: str
    name: str
    by_itself: bool     # the daily job scans it too
    why_not: str | None  # why it can't be scanned


class ScanGoing(BaseModel):
    project: str
    kind: scans.Kind
    since: datetime


class ScanFailure(BaseModel):
    """The newest scan of this kind gave nothing."""
    project: str
    kind: scans.Kind
    at: datetime
    error: str


class ScansPage(BaseModel):
    on: bool            # SCOUT_SCANS: whether the daily job scans
    every_days: int     # SCOUT_SCAN_DAYS
    going: ScanGoing | None
    projects: list[ScanProject]
    latest: list[scans.StoredScan]
    failures: list[ScanFailure]


@router.get("/scans", response_model=ScansPage)
async def newest_scans(project: ProjectKeyRef | None = None, kind: scans.Kind | None = None,
                       db: AsyncSession = Depends(get_db)):
    """The newest scan of each live project and kind, whole, and how the scans are set."""
    settings = get_settings()
    live = [p for p in await scans.live_projects(db) if project in (None, p.key)]
    pairs = [(p, one) for p in live for one in ([kind] if kind else scans.KINDS)]
    found = [await scans.latest(db, p.id, one) for p, one in pairs]
    failed = [(p, one, await scans.last_failure(db, p.id, one)) for p, one in pairs]
    going = scans.running()
    return ScansPage(
        on=settings.scout_scans, every_days=settings.scout_scan_days,
        going=going and ScanGoing(project=going.project, kind=going.kind, since=going.since),
        projects=[ScanProject(key=p.key, name=p.name, by_itself=scans.by_itself(p), why_not=scans.refusal(p))
                  for p in live],
        latest=[one for one in found if one is not None],
        failures=[ScanFailure(project=p.key, kind=one, at=why[0], error=why[1]) for p, one, why in failed if why])


@router.get("/scans/history", response_model=list[scans.StoredScan])
async def scan_history(project: ProjectKeyRef | None = None, kind: scans.Kind | None = None,
                       limit: int = Query(20, ge=1, le=100), db: AsyncSession = Depends(get_db)):
    """Every scan kept, newest first. `project` is a project's key."""
    project_id = None
    if project:
        project_id = await db.scalar(select(Project.id).where(Project.key == project,
                                                              Project.deleted_at.is_(None)))
        if project_id is None:
            raise HTTPException(status_code=404, detail=f"No project with key {project}")
    return await scans.history(db, project_id, kind, limit)


@router.post("/scans", response_model=ScanGoing, status_code=202)
async def start_scan(data: ScoutScanRequest, db: AsyncSession = Depends(get_db),
                     user: dict = Depends(get_current_user_or_bot)):
    """Starts a scan and answers at once: it takes some minutes. 409 while another one is going."""
    project = (await db.execute(select(Project).where(
        Project.key == data.project, Project.deleted_at.is_(None)))).scalar_one_or_none()
    if project is None:
        raise HTTPException(status_code=404, detail=f"No project with key {data.project}")
    db.expunge(project)  # the scan outlives this request's session
    try:
        scans.start(project, data.kind, str(user.get("sub") or "unknown"), tell=data.tell)
    except scans.Busy as e:
        raise HTTPException(status_code=409, detail=f"Scout does one scan at a time: {e}")
    except scans.ScanError as e:
        raise HTTPException(status_code=422, detail=f"Scout can't scan it: {e}")
    return ScanGoing(project=project.key, kind=data.kind, since=datetime.now(timezone.utc))
