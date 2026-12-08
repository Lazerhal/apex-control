from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func
from sqlalchemy.exc import IntegrityError
from src.db.session import get_db
from src.db.models import Project, DocSyncState
from src.api.schemas import ProjectCreate, ProjectUpdate, ProjectResponse, MessageResponse, SafeText
from src.events import emit
from datetime import datetime, timezone
import uuid

router = APIRouter(prefix="/api/projects", tags=["projects"])

async def _write_or_key_taken(db: AsyncSession, key: str | None, flush: bool = False) -> None:
    """Commits (or flushes); a key another live project already has is a 409."""
    try:
        await (db.flush() if flush else db.commit())
    except IntegrityError as e:
        await db.rollback()
        if "uq_projects_key_live" in str(e.orig):
            raise HTTPException(status_code=409, detail=f"Project key {key} is already in use")
        raise

def generate_apex_id(project_type: str) -> str:
    type_codes = {
        "product-tool": "PROD",
        "content-engine": "CONT",
        "saas": "SAAS",
        "governed-system": "GOV",
        "infrastructure": "INFRA",
        "idea": "IDEA",
    }
    code = type_codes.get(project_type, "PROJ")
    now = datetime.now(timezone.utc)
    seq = str(uuid.uuid4())[:4].upper()
    return f"APEX-{code}-{now.strftime('%Y%m')}-{seq}"

@router.get("", response_model=list[ProjectResponse])
async def list_projects(stage: SafeText | None = None, type: SafeText | None = None, db: AsyncSession = Depends(get_db)):
    query = select(Project).where(Project.deleted_at.is_(None))
    if stage:
        query = query.where(Project.stage == stage)
    if type:
        query = query.where(Project.type == type)
    query = query.order_by(Project.created_at.desc())
    result = await db.execute(query)
    return result.scalars().all()

@router.post("", response_model=ProjectResponse, status_code=status.HTTP_201_CREATED)
async def create_project(data: ProjectCreate, db: AsyncSession = Depends(get_db)):
    project = Project(apex_id=generate_apex_id(data.type), **data.model_dump())
    db.add(project)
    await _write_or_key_taken(db, data.key, flush=True)
    doc_sync = DocSyncState(project_id=project.id, sync_status="in_sync", last_db_write=datetime.now(timezone.utc))
    db.add(doc_sync)
    await db.commit()
    await db.refresh(project)
    await emit("project.created", "api", module="core", project_id=project.id,
               payload={"apex_id": project.apex_id, "name": project.name})
    return project

@router.get("/apex/{apex_id}", response_model=ProjectResponse)
async def get_project_by_apex_id(apex_id: SafeText, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Project).where(Project.apex_id == apex_id, Project.deleted_at.is_(None)))
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    return project

@router.get("/{project_id}", response_model=ProjectResponse)
async def get_project(project_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Project).where(Project.id == project_id, Project.deleted_at.is_(None)))
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    return project

@router.patch("/{project_id}", response_model=ProjectResponse)
async def update_project(project_id: uuid.UUID, data: ProjectUpdate, db: AsyncSession = Depends(get_db)):
    # Locked, so two updates cannot both see the key as unset
    result = await db.execute(select(Project).where(Project.id == project_id, Project.deleted_at.is_(None))
                              .with_for_update())
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    changes = data.model_dump(exclude_unset=True)
    # A key is fixed once set: the nemotron rule and change request numbers rely on it
    if "key" in changes and project.key is not None and changes["key"] != project.key:
        raise HTTPException(status_code=409,
                            detail=f"Project key {project.key} cannot be changed once set")
    for field, value in changes.items():
        setattr(project, field, value)
    await _write_or_key_taken(db, changes.get("key"))
    await db.refresh(project)
    await emit("project.updated", "api", module="core", project_id=project.id,
               payload={"apex_id": project.apex_id, "fields": sorted(changes)})
    return project

@router.delete("/{project_id}", response_model=MessageResponse)
async def delete_project(project_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Project).where(Project.id == project_id, Project.deleted_at.is_(None)))
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    project.deleted_at = datetime.now(timezone.utc)
    await db.commit()
    await emit("project.deleted", "api", module="core", project_id=project.id,
               payload={"apex_id": project.apex_id, "name": project.name})
    return {"message": f"Project {project.name} deleted"}
