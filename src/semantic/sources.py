"""What semantic search covers: one entry in SOURCES per kind of item, each a query for all of its
items in live projects.

Left out on purpose:
- private Scout reports (sensitive): the Scout page only shows one when it is opened by itself,
  so a search must not quote it
- handoffs: one is written for every active project every night, and they would crowd out the rest
- Scribe's files: they are written from the same tables that are searched here
"""
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import (
    Decision, Idea, KnownIssue, Note, Project, Recommendation, ReusableAsset, Risk, ScoutReport,
    Task,
)

TITLE_CHARS = 300


@dataclass(frozen=True)
class Item:
    kind: str
    id: uuid.UUID
    project_id: uuid.UUID | None
    title: str
    text: str           # what is searched, without the title
    # Changes when the item should be indexed again, beside its title and text (index.py)
    fingerprint: str


@dataclass(frozen=True)
class Source:
    query: Callable[[], Select]
    # The item's project, title and text, from its row
    read: Callable[[object], tuple[uuid.UUID | None, str, str]]
    # Its numbers change by themselves (Sentry's event counts, every hour): a change in digits
    # alone is not indexed again
    ignore_digits: bool = False


def _join(*parts: str | None) -> str:
    return "\n\n".join(part.strip() for part in parts if part and part.strip())


def _line(text: str) -> str:
    return " ".join(text.split())[:TITLE_CHARS].rstrip()


def _of_live_project(model, project_id):
    """The model's rows, without those of a deleted project."""
    return (select(model).outerjoin(Project, project_id == Project.id)
            .where(Project.deleted_at.is_(None)))


SOURCES: dict[str, Source] = {
    "project": Source(
        lambda: select(Project).where(Project.deleted_at.is_(None)),
        lambda p: (p.id, p.name, _join(p.short_description, p.goal))),
    "asset": Source(
        lambda: _of_live_project(ReusableAsset, ReusableAsset.source_project_id),
        lambda a: (a.source_project_id, a.name,
                   _join(a.description, f"Type: {a.type}",
                         a.tags and "Tags: " + ", ".join(t for t in a.tags if t)))),
    "finding": Source(
        lambda: _of_live_project(Recommendation, Recommendation.project_id),
        lambda f: (f.project_id, f.title,
                   _join(f.rationale, f.suggested_action, f.expected_benefit)),
        ignore_digits=True),
    "idea": Source(
        lambda: select(Idea).where(Idea.deleted_at.is_(None)),
        lambda i: (i.promoted_to_project_id, i.title,
                   _join(i.raw_description, i.structured_description))),
    "task": Source(
        lambda: _of_live_project(Task, Task.project_id),
        lambda t: (t.project_id, t.title, _join(t.description))),
    "note": Source(
        lambda: _of_live_project(Note, Note.project_id),
        lambda n: (n.project_id, n.content[:TITLE_CHARS].strip().split("\n", 1)[0],
                   _join(n.content))),
    "decision": Source(
        lambda: _of_live_project(Decision, Decision.project_id),
        lambda d: (d.project_id, d.title, _join(d.decision_made, d.rationale, d.context))),
    "issue": Source(
        lambda: _of_live_project(KnownIssue, KnownIssue.project_id),
        lambda k: (k.project_id, k.description[:TITLE_CHARS].strip().split("\n", 1)[0],
                   _join(k.description, k.workaround))),
    "risk": Source(
        lambda: _of_live_project(Risk, Risk.project_id),
        lambda r: (r.project_id, r.title, _join(r.description, r.mitigation))),
    "scout": Source(
        lambda: _of_live_project(ScoutReport, ScoutReport.project_id)
        .where(ScoutReport.sensitive.is_(False)),
        lambda s: (s.project_id, s.question, _join(s.answer))),
}
KINDS = tuple(SOURCES)


async def read_items(db: AsyncSession) -> list[Item]:
    """Every item there is to search, in a fixed order."""
    items = []
    for kind, source in SOURCES.items():
        for row in (await db.scalars(source.query())).all():
            project_id, title, body = source.read(row)
            title = _line(title)
            if not title and not body:
                continue
            seen = f"{title}\n{body}"
            items.append(Item(
                kind=kind, id=row.id, project_id=project_id, title=title or kind, text=body,
                fingerprint=re.sub(r"\d+", "0", seen) if source.ignore_digits else seen))
    return sorted(items, key=lambda i: (i.kind, str(i.id)))
