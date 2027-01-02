from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func
from sqlalchemy.exc import IntegrityError
from src.db.session import get_db
from src.db.models import Project, DocSyncState
from src.api.schemas import ProjectCreate, ProjectUpdate, ProjectResponse, MessageResponse, SafeText
from src.events import emit
from src.forge_rules import key_refusal
from src import project_removal
from src.api.routers.project_removals import hunter
from datetime import datetime, timezone
from typing import NoReturn
import uuid

router = APIRouter(prefix="/api/projects", tags=["projects"])

# Postgres's name for the unique constraint on projects.apex_id (initial schema)
APEX_ID_TAKEN = "projects_apex_id_key"
# The random part of an apex_id has 65,536 values a month, so a clash is rare and five in a
# row is next to impossible; a fresh id is drawn for each try
APEX_ID_TRIES = 5


def _check_new_key(key: str | None) -> None:
    """A project may not get a key that Austin reads as a word of a command."""
    if key and (refusal := key_refusal(key)):
        raise HTTPException(status_code=422, detail=refusal)


async def _key_taken(db: AsyncSession, e: IntegrityError, key: str | None) -> NoReturn:
    """Rolls back; a key another live project already has is a 409, anything else re-raised."""
    await db.rollback()
    if "uq_projects_key_live" in str(e.orig):
        raise HTTPException(status_code=409, detail=f"Project key {key} is already in use")
    raise e


async def _key_is_free(db: AsyncSession, key: str | None) -> None:
    """A removed project keeps its key, so that it can come back with it: nobody gets it by accident."""
    if key and (gone := await project_removal.removed_with_key(db, key)):
        raise HTTPException(status_code=409, detail=(
            f"{key} belongs to {gone.name}, which was removed from APEX. Bring that one back, or choose another key"))


async def _write_or_key_taken(db: AsyncSession, key: str | None) -> None:
    """Commits; a key another live project already has is a 409."""
    try:
        await db.commit()
    except IntegrityError as e:
        await _key_taken(db, e, key)


async def _add_with_free_apex_id(db: AsyncSession, data: ProjectCreate) -> Project:
    """Adds and flushes the new project, drawing another apex_id if the random one is taken.

    Each try runs in a savepoint, so a clash undoes only that insert and the session goes on.
    """
    for attempt in range(1, APEX_ID_TRIES + 1):
        project = Project(apex_id=generate_apex_id(data.type), **data.model_dump())
        try:
            async with db.begin_nested():
                db.add(project)
            return project
        except IntegrityError as e:
            if APEX_ID_TAKEN in str(e.orig) and attempt < APEX_ID_TRIES:
                continue
            await _key_taken(db, e, data.key)
    raise AssertionError("unreachable")  # the last try returns or raises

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
    _check_new_key(data.key)
    await _key_is_free(db, data.key)
    project = await _add_with_free_apex_id(db, data)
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
    if project.key is None:
        _check_new_key(changes.get("key"))
        await _key_is_free(db, changes.get("key"))
    for field, value in changes.items():
        setattr(project, field, value)
    await _write_or_key_taken(db, changes.get("key"))
    await db.refresh(project)
    await emit("project.updated", "api", module="core", project_id=project.id,
               payload={"apex_id": project.apex_id, "fields": sorted(changes)})
    return project

@router.delete("/{project_id}", response_model=MessageResponse)
async def delete_project(project_id: uuid.UUID, actor: str = Depends(hunter), db: AsyncSession = Depends(get_db)):
    """Takes the project out of APEX at once, by Hunter's own hand. The dashboard and Austin file a request
    instead (POST .../removal). POST .../restore brings it back."""
    result = await db.execute(select(Project).where(Project.id == project_id, Project.deleted_at.is_(None))
                              .with_for_update())
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    try:
        removed = await project_removal.take_out(db, project, actor)
    except project_removal.RemovalRefused as e:
        raise HTTPException(status_code=e.status, detail=e.detail) from None
    await db.commit()
    await project_removal.told(removed, actor)
    return {"message": f"Project {removed.name} deleted"}
