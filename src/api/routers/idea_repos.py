"""From an idea's approved spec to a repo and a project (src/scaffold.py): GET says where it stands, POST
/preview shows what would be made, POST files the request for it, and POST /github the one to put it on
GitHub. Nothing is made here: that is the idea-scaffolds job, once Hunter approved and confirmed."""
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src import approval_rules, approvals, idea_build, idea_spec, scaffold, scaffold_files
from src.api.idea_repo_schemas import (IdeaRepo, RepoAsk, RepoFailure, RepoFile, RepoOptions, RepoPreview, RepoProject,
                                       RepoRequest, RepoType)
from src.api.routers.approvals import owner
from src.api.routers.idea_specs import _idea
from src.api.schemas import IdeaBuildFiled
from src.auth import get_current_user_or_bot
from src.db.models import Idea, Project
from src.db.session import get_db

router = APIRouter(prefix="/api/ideas/{idea_id}/repo", tags=["ideas"])


def hunter(request: Request, user: dict = Depends(get_current_user_or_bot)) -> None:
    """The dashboard's owner, or Austin passing on his message: a request for a repo is his own."""
    try:
        owner(request, user)
    except HTTPException as e:
        raise HTTPException(status_code=e.status_code, detail="Only Hunter may ask for a repo") from None


@router.get("", response_model=IdeaRepo)
async def get_repo(idea_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    idea = await _idea(db, idea_id)
    project = idea.promoted_to_project_id and await db.scalar(select(Project).where(
        Project.id == idea.promoted_to_project_id, Project.deleted_at.is_(None)))
    req = await scaffold.open_request(db, idea.id)
    failed = None if req else await scaffold.last_failure(db, idea.id)
    return IdeaRepo(
        idea_ref=idea_build.ref(idea.id),
        state="made" if project else "ready" if idea_spec.approved(idea) else "no_spec",
        project=RepoProject(id=str(project.id), key=project.key, name=project.name,
                            local_path=project.local_path, github_repo=project.github_repo) if project else None,
        request=req and RepoRequest(
            key=approval_rules.key(req.number), level=req.level, approved=req.status == "approved",
            step="github" if req.type == scaffold.GITHUB_KIND else "scaffold", description=req.description),
        failed=failed and RepoFailure(
            key=approval_rules.key(failed.number),
            said=str((failed.proposed_action or {}).get("said") or "It failed. Austin said why in Telegram.")))


def _options(data: RepoOptions) -> scaffold.Options:
    return scaffold.Options(**data.model_dump(exclude={"seen"}))


@router.post("/preview", response_model=RepoPreview, dependencies=[Depends(hunter)])
async def preview_repo(idea_id: uuid.UUID, data: RepoOptions, db: AsyncSession = Depends(get_db)):
    """What a request with these options would make, every file included. Changes nothing."""
    idea = await _idea(db, idea_id)
    try:
        plan = await scaffold.make_plan(db, idea, _options(data))
        types = await scaffold.known_types()
    except idea_build.BuildRefused as e:
        raise HTTPException(status_code=e.status, detail=e.detail) from None
    project = plan.project
    return RepoPreview(
        name=project.name, key=project.key, type=project.type, guessed_type=plan.guessed_type,
        folder=project.folder, description=plan.describe(),
        files=[RepoFile(path=path, text=_shown(content)) for path, content in plan.shown.items()],
        types=[RepoType(type=name, about=scaffold_files.TYPES[name][0]) for name in types],
        contents=plan.contents)


def _shown(content: bytes) -> str:
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        return "(not a text file)"
    return "(not a text file)" if "\x00" in text else text


async def _filed(db: AsyncSession, idea_id: uuid.UUID, make_plan) -> IdeaBuildFiled:
    idea: Idea = await _idea(db, idea_id, lock=True)
    try:
        req = await scaffold.request(db, idea, await make_plan(idea), requested_by="hunter")
    except (idea_build.BuildRefused, approvals.Refused) as e:
        raise HTTPException(status_code=e.status, detail=e.detail) from None
    return IdeaBuildFiled(key=approval_rules.key(req.number), level=req.level, status=req.status,
                          idea_ref=idea_build.ref(idea_id))


@router.post("", response_model=IdeaBuildFiled, status_code=status.HTTP_201_CREATED,
             dependencies=[Depends(hunter)])
async def ask_for_repo(idea_id: uuid.UUID, data: RepoAsk, db: AsyncSession = Depends(get_db)):
    """Files the request for the repo and project (idea.scaffold, L3). One that still waits gives way."""
    async def make_plan(idea: Idea) -> scaffold.Plan:
        plan = await scaffold.make_plan(db, idea, _options(data))
        if data.seen and data.seen != plan.contents:
            raise idea_build.BuildRefused(409, "The spec, the templates or APEX changed since you looked. "
                                               "Close this and look again")
        return plan
    return await _filed(db, idea_id, make_plan)


@router.post("/github", response_model=IdeaBuildFiled, status_code=status.HTTP_201_CREATED,
             dependencies=[Depends(hunter)])
async def ask_for_github(idea_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """Files the request to put the project's repo on GitHub, private (idea.scaffold.github, L3)."""
    return await _filed(db, idea_id, lambda idea: scaffold.make_github_plan(db, idea))
