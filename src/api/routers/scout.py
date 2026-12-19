"""Scout: research a question on the web and answer it with sources."""
import logging
import time
from functools import lru_cache

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.schemas import ScoutResearchRequest, ScoutResearchResponse
from src.auth import get_current_user_or_bot
from src.config import get_settings
from src.db.models import Project, ScoutReport
from src.db.session import get_db
from src.events import emit
from src.scout.pipeline import Scout, ScoutError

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
    details = {"project": data.project, "sensitive": data.sensitive}
    async def failed(reason: str):
        await emit("scout.research.failed", "api", module="scout", project_id=project_id,
                   actor=actor[:50], status="error",
                   latency_ms=int((time.monotonic() - started) * 1000),
                   payload={**details, "error": reason[:500]})

    try:
        report = await scout.research(data.question, data.project, data.sensitive, project_id)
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
                                 provider_used=row.provider_used, offline=report.offline)
