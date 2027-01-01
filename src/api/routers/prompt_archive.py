"""Scribe's prompt archive: prompts that worked, what they gave and which model did it. The work is
in src/scribe/prompt_archive.py."""
import contextlib
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.prompt_archive_schemas import (
    KeptReport, ModelRouting, PromptCreate, PromptDetail, PromptKind, PromptList, PromptSource,
    PromptUpdate)
from src.api.routers.integrations import web_link
from src.api.schemas import MessageResponse, ProjectKeyRef, SafeText, TaskBoardProject
from src.db.models import Project, PromptArchive
from src.db.session import get_db
from src.events import emit
from src.model_log import ON_A_PLAN
from src.scribe import prompt_archive as archive

router = APIRouter(prefix="/api/prompts", tags=["prompts"])

PREVIEW_CHARS = 280
# As they are in the row
SAME_NAME = ("id", "source", "source_ref", "kind", "title", "model", "provider", "fallback_reason",
             "tries", "pr_commits", "input_tokens", "output_tokens", "cost_usd", "duration_ms",
             "rating", "note", "used_count", "last_used_at", "redacted", "result_pending",
             "worked_at")


@contextlib.contextmanager
def archive_errors():
    try:
        yield
    except archive.ArchiveError as e:
        raise HTTPException(status_code=e.status, detail=str(e)) from None


def _preview(text: str | None) -> str | None:
    if text is None:
        return None
    text = " ".join(text[:PREVIEW_CHARS * 4].split())
    return text if len(text) <= PREVIEW_CHARS else text[:PREVIEW_CHARS - 1].rstrip() + "…"


def _item(entry: PromptArchive, projects: dict, whole: bool = False) -> dict:
    project = projects.get(entry.project_id)
    item = {name: getattr(entry, name) for name in SAME_NAME} | {
        "tags": list(entry.tags or []), "link": web_link(entry.link),
        "project": TaskBoardProject.model_validate(project, from_attributes=True) if project else None,
        "on_a_plan": entry.routing_class == ON_A_PLAN,
        "prompt_preview": _preview(entry.prompt), "result_preview": _preview(entry.result)}
    return item | {"prompt": entry.prompt, "result": entry.result} if whole else item


async def _projects(db: AsyncSession, entries) -> dict:
    """The live projects of the entries. A deleted project's entries stay, without it."""
    ids = {e.project_id for e in entries} - {None}
    if not ids:
        return {}
    return {p.id: p for p in (await db.execute(select(Project).where(
        Project.id.in_(ids), Project.deleted_at.is_(None)))).scalars()}


async def _detail(db: AsyncSession, entry: PromptArchive) -> PromptDetail:
    return PromptDetail(**_item(entry, await _projects(db, [entry]), whole=True))


async def _project_id(db: AsyncSession, key: str | None) -> uuid.UUID | None:
    if key is None:
        return None
    found = (await db.execute(select(Project.id).where(
        Project.key == key, Project.deleted_at.is_(None)))).scalar_one_or_none()
    if found is None:
        raise HTTPException(status_code=422, detail=f"No live project with key {key}")
    return found


@router.get("", response_model=PromptList)
async def list_prompts(q: SafeText | None = Query(None, max_length=200),
                       kind: PromptKind | None = None, project: ProjectKeyRef | None = None,
                       source: PromptSource | None = None, best: bool = False,
                       limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0, le=100_000),
                       db: AsyncSession = Depends(get_db)):
    """Archived prompts, newest first, or with `best` the highest rated and most used first. `q`:
    words that must all be somewhere in one."""
    entries, total = await archive.search(db, q, kind, project, source, best, limit, offset)
    projects = await _projects(db, entries)
    routing = [ModelRouting(**{**row, "on_a_plan": bool(row["on_a_plan"])})
               for row in await archive.routing_table(db)]
    return PromptList(items=[_item(e, projects) for e in entries], total=total, routing=routing)


@router.get("/{entry_id}", response_model=PromptDetail)
async def get_prompt(entry_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    with archive_errors():
        return await _detail(db, await archive.find(db, entry_id))


@router.post("", response_model=PromptDetail, status_code=201)
async def add_prompt(data: PromptCreate, db: AsyncSession = Depends(get_db)):
    """Archives a prompt by hand. Anything shaped like a key is replaced first (`redacted`)."""
    project_id = await _project_id(db, data.project)
    with archive_errors():
        entry = await archive.add(db, project_id, data.model_dump(exclude={"project"}))
    answer = await _detail(db, entry)
    await _emit("prompt.archived", entry)
    return answer


@router.post("/scout/{report_id}", response_model=KeptReport)
async def keep_scout_report(report_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """Archives a Scout report. One that is there already stays as it is; a private one is
    refused."""
    with archive_errors():
        entry, created = await archive.keep_report(db, report_id)
    answer = KeptReport(entry=await _detail(db, entry), created=created)
    if created:
        await _emit("prompt.archived", entry)
    return answer


@router.post("/{entry_id}/used", response_model=PromptDetail)
async def prompt_used(entry_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """Counts one more use of a prompt."""
    with archive_errors():
        return await _detail(db, await archive.mark_used(db, entry_id))


@router.patch("/{entry_id}", response_model=PromptDetail)
async def change_prompt(entry_id: uuid.UUID, data: PromptUpdate,
                        db: AsyncSession = Depends(get_db)):
    """Changes only the fields sent."""
    fields = data.model_dump(exclude_unset=True)
    if "project" in fields:
        fields["project_id"] = await _project_id(db, fields.pop("project"))
    with archive_errors():
        return await _detail(db, await archive.change(db, entry_id, fields))


@router.delete("/{entry_id}", response_model=MessageResponse)
async def delete_prompt(entry_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """Deletes an entry and its texts. A merged Forge request deleted here is not added again."""
    with archive_errors():
        entry = await archive.remove(db, entry_id)
    await _emit("prompt.deleted", entry)
    return {"message": "Archive entry deleted"}


async def _emit(kind: str, entry: PromptArchive) -> None:
    # Never what is in it
    await emit(kind, "api", module="scribe", project_id=entry.project_id,
               payload={"prompt_id": str(entry.id), "source": entry.source, "kind": entry.kind})
