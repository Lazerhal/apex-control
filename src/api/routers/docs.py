import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.schemas import DocsResponse
from src.db.models import DocSyncState, Project
from src.db.session import get_db
from src.scribe import doc_memory
from src.scribe.schema import load
from src.scribe.store import Store, zone
from src.scribe.sync import folder_of, sync_project
from src.scribe.validate import validate

router = APIRouter(prefix="/api/projects/{project_id}/docs", tags=["docs"])


async def _state(db: AsyncSession, project_id: uuid.UUID) -> dict:
    project = await db.scalar(
        select(Project).where(Project.id == project_id, Project.deleted_at.is_(None)))
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found")
    state = await db.scalar(select(DocSyncState).where(DocSyncState.project_id == project_id))
    with db.no_autoflush:  # only looking: nothing here is stored
        store = await Store(db, project).load()
    report = validate(store.data, project.type, project.stage, datetime.now(zone()).date())
    folder = folder_of(project)
    return {
        "score": report.score, "accepted": report.accepted,
        "missing": [{"section": load()[name].title, "fields": [
            load()[name].fields[f].title for f in fields]} for name, fields in report.missing.items()],
        "problems": [{"severity": p.severity, "text": str(p)} for p in report.problems] + [
            {"severity": "warning", "text": f"{path}: behind the code: {'; '.join(why)}"}
            for path, why in doc_memory.behind(doc_memory.of(project), project.stage).items()],
        # Without files nothing is in sync: a new project, or one whose folder gets its new key's name
        "sync_status": state.sync_status if state and folder.is_dir() else "db_ahead",
        "sync_details": (state.conflict_details or "").splitlines() if state else [],
        "last_sync_check": state.last_sync_check if state else None,
        "last_markdown_write": state.last_markdown_write if state else None,
        "folder": str(folder),
    }


@router.get("", response_model=DocsResponse)
async def get_docs(project_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """How complete the project's documents are now, and how the last sync with its files went."""
    return await _state(db, project_id)


@router.post("/sync", response_model=DocsResponse)
async def sync_docs(project_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """Syncs now instead of at the next run of the scheduled job."""
    if await sync_project(project_id) is None:
        raise HTTPException(status_code=404, detail="Project not found")
    return await _state(db, project_id)
