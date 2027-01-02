from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from src.db.session import get_db
from src.db.models import Note
from src.api.dependencies import require_project
from src.api.schemas import NoteCreate, NoteResponse
from src.events import emit
import uuid

router = APIRouter(prefix="/api/projects/{project_id}/notes", tags=["notes"])

@router.get("", response_model=list[NoteResponse])
async def list_notes(project_id: uuid.UUID, limit: int | None = Query(None, ge=1, le=500), db: AsyncSession = Depends(get_db)):
    await require_project(db, project_id)
    query = select(Note).where(Note.project_id == project_id).order_by(Note.created_at.desc())
    if limit is not None:
        query = query.limit(limit)
    result = await db.execute(query)
    return result.scalars().all()

@router.post("", response_model=NoteResponse, status_code=status.HTTP_201_CREATED)
async def create_note(project_id: uuid.UUID, data: NoteCreate, db: AsyncSession = Depends(get_db)):
    await require_project(db, project_id, lock=True)
    note = Note(project_id=project_id, **data.model_dump())
    db.add(note)
    await db.commit()
    await db.refresh(note)
    await emit("note.created", "api", module="core", project_id=project_id,
               payload={"note_id": str(note.id), "note_source": note.source})
    return note
