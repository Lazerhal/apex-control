"""/api/grok: Grok's list of repos and its lessons (src/grok_repos.py, src/grok_lessons.py).

Anyone signed in can read them. Only the owner changes them (Austin with its own key, or the
dashboard's owner login): a repo on the list sends its code to xAI, and a lesson goes into every
review of its repo.
"""
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src import grok_lessons, grok_repos
from src.api.routers.approvals import owner
from src.auth import get_current_user_or_bot
from src.config import get_settings
from src.db.models import GrokLesson
from src.db.session import get_db
from src.grok_auto_review import reviews_today_in
from src.grok_rules import LESSON_STATUSES, MAX_ABOUT, MAX_DECIDED, MAX_LESSON, MAX_LESSON_ID

router = APIRouter(prefix="/api/grok", tags=["grok"])


class RepoOut(BaseModel):
    repo: str
    project_key: str | None
    about: str | None
    enabled: bool
    added_by: str
    created_at: datetime


class RepoIn(BaseModel):
    repo: str = Field(max_length=200)
    project_key: str | None = Field(None, max_length=5)
    about: str | None = Field(None, max_length=MAX_ABOUT)


class LessonOut(BaseModel):
    id: int
    ref: str
    repo: str | None
    text: str
    kind: str
    source: str
    source_url: str | None
    status: str
    created_at: datetime
    decided_at: datetime | None
    decided_by: str | None


class LessonIn(BaseModel):
    # owner/name, or None for every repo
    repo: str | None = Field(None, max_length=200)
    text: str = Field(min_length=1, max_length=2 * MAX_LESSON)
    kind: str = Field("check", pattern="^(check|false_alarm)$")


class Decision(BaseModel):
    status: str = Field(pattern="^(approved|rejected)$")


class Decisions(Decision):
    # Each a lesson's id, as the database's integer column holds it
    ids: list[Annotated[int, Field(ge=1, le=MAX_LESSON_ID)]] = Field(min_length=1, max_length=MAX_DECIDED)


class DecidedOut(BaseModel):
    id: int
    ref: str
    # approved or rejected: changed now. already: it had that decision. missing: no such lesson
    result: str
    was: str | None
    lesson: LessonOut | None


class GrokState(BaseModel):
    repos: list[RepoOut]
    reviews_today: int
    reviews_per_day: int
    auto_review: bool
    learn: bool
    lessons_per_day: int
    lessons_approved: int
    lessons_proposed: int


def _repo(row) -> RepoOut:
    return RepoOut(**{name: getattr(row, name) for name in RepoOut.model_fields})


def _lesson(row: GrokLesson) -> LessonOut:
    fields = {name: getattr(row, name) for name in LessonOut.model_fields if name != "ref"}
    return LessonOut(**fields, ref=f"L{row.id}")


@router.get("", response_model=GrokState)
async def grok_state(db: AsyncSession = Depends(get_db)):
    settings = get_settings()
    counts = dict((await db.execute(select(GrokLesson.status, func.count()).group_by(
        GrokLesson.status))).all())
    return GrokState(
        repos=[_repo(row) for row in await grok_repos.list_repos(db)],
        reviews_today=await reviews_today_in(db), reviews_per_day=settings.grok_reviews_per_day,
        auto_review=settings.grok_auto_review, learn=settings.grok_learn,
        lessons_per_day=settings.grok_lessons_per_day,
        lessons_approved=counts.get("approved", 0), lessons_proposed=counts.get("proposed", 0))


@router.post("/repos", response_model=RepoOut, status_code=201)
async def add_repo(data: RepoIn, request: Request, db: AsyncSession = Depends(get_db),
                   user: dict = Depends(get_current_user_or_bot)):
    actor, _ = owner(request, user)
    try:
        row = await grok_repos.add_repo(db, data.repo, actor, data.project_key, data.about)
    except grok_repos.RepoProblem as e:
        raise HTTPException(status_code=422, detail=str(e)) from None
    return _repo(row)


@router.delete("/repos/{owner_name}/{name}", response_model=RepoOut)
async def remove_repo(owner_name: str, name: str, request: Request,
                      db: AsyncSession = Depends(get_db),
                      user: dict = Depends(get_current_user_or_bot)):
    owner(request, user)
    try:
        row = await grok_repos.remove_repo(db, f"{owner_name}/{name}")
    except grok_repos.RepoProblem as e:
        raise HTTPException(status_code=404, detail=str(e)) from None
    return _repo(row)


@router.get("/lessons", response_model=list[LessonOut])
async def list_lessons(status: str | None = Query("proposed"), repo: str | None = None,
                       limit: int = Query(50, ge=1, le=500), db: AsyncSession = Depends(get_db)):
    if status in ("", "all"):
        status = None
    if status is not None and status not in LESSON_STATUSES:
        raise HTTPException(status_code=422, detail=f"status is one of {', '.join(LESSON_STATUSES)} or all")
    rows = await grok_lessons.list_lessons(db, status, repo, limit)
    return [_lesson(row) for row in rows]


@router.post("/lessons", response_model=LessonOut, status_code=201)
async def add_lesson(data: LessonIn, request: Request, db: AsyncSession = Depends(get_db),
                     user: dict = Depends(get_current_user_or_bot)):
    actor, _ = owner(request, user)
    repo = None if data.repo is None or data.repo.strip().lower() in ("", "all", "*") else data.repo.strip()
    if repo is not None:
        try:
            repo = grok_repos.check_name(repo)
        except grok_repos.RepoProblem as e:
            raise HTTPException(status_code=422, detail=str(e)) from None
        found = await grok_repos.find(db, repo)
        repo = found.repo if found else repo
    try:
        row, _ = await grok_lessons.add_lesson(db, repo, data.text, "hunter", actor, kind=data.kind)
    except grok_lessons.LessonProblem as e:
        raise HTTPException(status_code=422, detail=str(e)) from None
    return _lesson(row)


@router.patch("/lessons/{lesson_id}", response_model=LessonOut)
async def decide_lesson(lesson_id: int, data: Decision, request: Request,
                        db: AsyncSession = Depends(get_db),
                        user: dict = Depends(get_current_user_or_bot)):
    actor, _ = owner(request, user)
    try:
        row = await grok_lessons.decide(db, lesson_id, data.status, actor)
    except grok_lessons.LessonProblem as e:
        raise HTTPException(status_code=404, detail=str(e)) from None
    return _lesson(row)


@router.post("/lessons/decide", response_model=list[DecidedOut])
async def decide_lessons(data: Decisions, request: Request, db: AsyncSession = Depends(get_db),
                         user: dict = Depends(get_current_user_or_bot)):
    """Approve or reject several lessons at once (Austin's /grok ok L2 L3 L5): what each became,
    in the order given."""
    actor, _ = owner(request, user)
    try:
        results = await grok_lessons.decide_many(db, data.ids, data.status, actor)
    except grok_lessons.LessonProblem as e:
        raise HTTPException(status_code=422, detail=str(e)) from None
    return [DecidedOut(id=one.lesson_id, ref=f"L{one.lesson_id}", result=one.result, was=one.was,
                       lesson=_lesson(one.row) if one.row is not None else None) for one in results]
