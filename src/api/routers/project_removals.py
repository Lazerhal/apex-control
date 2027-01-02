"""Taking a project out of APEX and bringing it back (src/project_removal.py). GET removed lists those that
are out, GET removal says what it would do or what is waiting, POST removal files the request for it, and POST
restore brings one back. Nothing is removed here: the project-removals job does that, once Hunter approved and
confirmed."""
import uuid
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from src import approval_rules, approvals, idea_build, project_removal
from src.api.dependencies import require_project
from src.api.routers.approvals import owner
from src.auth import get_current_user_or_bot
from src.db.models import Project
from src.db.session import get_db

router = APIRouter(prefix="/api/projects", tags=["projects"])


class RemovedProject(BaseModel):
    id: uuid.UUID
    apex_id: str
    key: Optional[str]
    name: str
    type: str
    stage: str
    local_path: Optional[str]
    github_repo: Optional[str]
    removed_at: datetime
    in_the_way: Optional[str]  # why it can't come back now


class RemovalRequest(BaseModel):
    """A removal that isn't carried out yet."""
    key: str
    approved: bool  # False: it waits for Hunter's OK and code. True: it starts within a minute


class Removal(BaseModel):
    description: str  # what it does, word for word as in the request
    why_not: Optional[str]  # what has to end first. None while a request is under way
    request: Optional[RemovalRequest]


class RemovalFiled(BaseModel):
    key: str
    level: str
    description: str


class Restored(BaseModel):
    id: uuid.UUID
    key: Optional[str]
    name: str
    stage: str
    ideas_left: list[str]  # the refs of its ideas that moved on meanwhile, and stay as they are


def hunter(request: Request, user: dict = Depends(get_current_user_or_bot)) -> str:
    """The dashboard's owner, or Austin passing on his message: what APEX keeps is his to decide."""
    try:
        return owner(request, user)[0]
    except HTTPException as e:
        raise HTTPException(status_code=e.status_code,
                            detail="Only Hunter may remove a project or bring one back") from None


@router.get("/removed", response_model=list[RemovedProject])
async def list_removed(db: AsyncSession = Depends(get_db)):
    """The projects that are out of APEX, the last one removed first."""
    return [RemovedProject(
        id=p.id, apex_id=p.apex_id, key=p.key, name=p.name, type=p.type, stage=p.stage, local_path=p.local_path,
        github_repo=p.github_repo, removed_at=p.deleted_at, in_the_way=why)
        for p, why in await project_removal.list_removed(db)]


@router.get("/{project_id}/removal", response_model=Removal)
async def get_removal(project_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """What removing the project would do, or the request for it that is under way. Changes nothing."""
    await require_project(db, project_id)
    if (req := await project_removal.open_request(db, project_id)) is not None:
        return Removal(description=req.description, why_not=None, request=RemovalRequest(
            key=approval_rules.key(req.number), approved=req.status == "approved"))
    project = await db.get(Project, project_id)
    return Removal(description=await project_removal.describe(db, project),
                   why_not=await project_removal.why_not(db, project), request=None)


@router.post("/{project_id}/removal", response_model=RemovalFiled, status_code=status.HTTP_201_CREATED,
             dependencies=[Depends(hunter)])
async def ask_for_removal(project_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """Files the request to take the project out of APEX (L3)."""
    try:
        req = await project_removal.request(db, project_id, requested_by="hunter")
    except (project_removal.RemovalRefused, approvals.Refused) as e:
        raise HTTPException(status_code=e.status, detail=e.detail) from None
    return RemovalFiled(key=approval_rules.key(req.number), level=req.level, description=req.description)


@router.post("/{project_id}/restore", response_model=Restored)
async def restore_project(project_id: uuid.UUID, actor: str = Depends(hunter), db: AsyncSession = Depends(get_db)):
    """Brings a removed project back as it was."""
    try:
        project, left = await project_removal.restore(db, project_id, actor)
    except project_removal.RemovalRefused as e:
        raise HTTPException(status_code=e.status, detail=e.detail) from None
    return Restored(id=project.id, key=project.key, name=project.name, stage=project.stage,
                    ideas_left=[idea_build.ref(idea.id) for idea in left])
