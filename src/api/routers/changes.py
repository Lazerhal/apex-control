"""What was merged into a project lately, in plain words (src/scribe/diff_summary.py). Read only: the
overnight batch makes the summaries."""
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.dependencies import require_project
from src.db.session import get_db
from src.scribe.diff_summary import ChangeSummary, summaries

router = APIRouter(prefix="/api/projects/{project_id}/changes", tags=["changes"])


@router.get("", response_model=list[ChangeSummary])
async def list_changes(project_id: uuid.UUID, days: int = Query(30, ge=1, le=365),
                       db: AsyncSession = Depends(get_db)):
    """What was merged in the last `days` days and has a summary, the newest first."""
    await require_project(db, project_id)
    return await summaries(db, project_id, datetime.now(timezone.utc) - timedelta(days=days))
