"""The Workflow page's data: every job from idea to live, and whose turn it is. All of it is in
src/workflow.py. Read only: he approves on the Approvals and Ideas pages, and merges on GitHub."""
from datetime import datetime
from typing import Literal, Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from src import workflow
from src.db.session import get_db

router = APIRouter(prefix="/api/workflow", tags=["workflow"])

StageId = Literal["idea", "spec", "approval", "build", "review", "live"]


class WorkflowStage(BaseModel):
    id: StageId
    name: str
    about: str


class WorkflowJob(BaseModel):
    id: str
    ref: str
    title: str
    kind: Literal["idea", "request"]
    project: Optional[str]
    stage: StageId
    state: Literal["approval", "trouble", "moving", "waiting", "yours", "live", "merged"]
    now: str
    next: Optional[str]  # what to send Austin
    request: Optional[str]  # the approval request that waits for Hunter
    url: Optional[str]  # the pull request
    changed_at: Optional[datetime]


class Workflow(BaseModel):
    days: int  # how long merged and failed jobs stay
    cut: bool  # there were too many change requests: the oldest of those that are over are left out
    paused: bool
    rest: Optional[str]  # why the page should do as little as it can, or null
    backlog: int  # ideas kept for later, which are in no stage
    other_approvals: int  # approval requests that wait for him and belong to no job here
    stages: list[WorkflowStage]
    jobs: list[WorkflowJob]


@router.get("", response_model=Workflow)
async def get_workflow(db: AsyncSession = Depends(get_db)):
    return await workflow.build(db)
