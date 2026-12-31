"""What semantic search covers: one entry in SOURCES per kind of item, each a query for all of its
items. read_items leaves out what goes with a deleted project.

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
    # The numbers in its text change by themselves (Sentry's event counts, every hour): a change in
    # those alone is not indexed again
    ignore_digits: bool = False
    # Stays when its project is deleted, without a project, as its own page shows it. The others
    # go with their project
    outlives_project: bool = False


def _join(*parts: str | None) -> str:
    return "\n\n".join(part.strip() for part in parts if part and part.strip())


def _line(text: str) -> str:
    return " ".join(text.split())[:TITLE_CHARS].rstrip()


SOURCES: dict[str, Source] = {
    "project": Source(
        lambda: select(Project),
        lambda p: (p.id, p.name, _join(p.short_description, p.goal))),
    "asset": Source(
        lambda: select(ReusableAsset),
        lambda a: (a.source_project_id, a.name,
                   _join(a.description, f"Type: {a.type}",
                         a.tags and "Tags: " + ", ".join(t for t in a.tags if t))),
        outlives_project=True),
    "finding": Source(
        lambda: select(Recommendation),
        lambda f: (f.project_id, f.title,
                   _join(f.rationale, f.suggested_action, f.expected_benefit)),
        ignore_digits=True),
    "idea": Source(
        lambda: select(Idea).where(Idea.deleted_at.is_(None)),
        lambda i: (i.promoted_to_project_id, i.title,
                   _join(i.raw_description, i.structured_description)),
        outlives_project=True),
    "task": Source(
        lambda: select(Task),
        lambda t: (t.project_id, t.title, _join(t.description))),
    "note": Source(
        lambda: select(Note),
        lambda n: (n.project_id, n.content[:TITLE_CHARS].strip().split("\n", 1)[0],
                   _join(n.content))),
    "decision": Source(
        lambda: select(Decision),
        lambda d: (d.project_id, d.title,
                   _join(d.replaced_by and f"No longer stands: {d.replaced_by} took its place.",
                         d.decision_made, d.rationale, d.context))),
    "issue": Source(
        lambda: select(KnownIssue),
        lambda k: (k.project_id, k.description[:TITLE_CHARS].strip().split("\n", 1)[0],
                   _join(k.description, k.workaround))),
    "risk": Source(
        lambda: select(Risk),
        lambda r: (r.project_id, r.title, _join(r.description, r.mitigation))),
    "scout": Source(
        lambda: select(ScoutReport).where(ScoutReport.sensitive.is_(False)),
        # A question can be longer than a title: then all of it is in the text
        lambda s: (s.project_id, s.question, _join(
            s.question if len(s.question) > TITLE_CHARS else None, s.answer)),
        outlives_project=True),
}
KINDS = tuple(SOURCES)


async def read_items(db: AsyncSession) -> list[Item]:
    """Every item there is to search, in a fixed order."""
    items = []
    live = set((await db.scalars(select(Project.id).where(Project.deleted_at.is_(None)))).all())
    for kind, source in SOURCES.items():
        for row in (await db.scalars(source.query())).all():
            project_id, title, body = source.read(row)
            if project_id is not None and project_id not in live:
                if not source.outlives_project:
                    continue
                project_id = None
            title = _line(title)
            if not title and not body:
                continue
            # A number in the title says what it is about (HTTP 404), so it always counts
            seen = re.sub(r"\d+(?:[.,]\d+)*", "0", body) if source.ignore_digits else body
            items.append(Item(kind=kind, id=row.id, project_id=project_id, title=title or kind,
                              text=body, fingerprint=f"{title}\n{seen}"))
    return sorted(items, key=lambda i: (i.kind, str(i.id)))
