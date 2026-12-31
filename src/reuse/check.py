"""Seeds and checks the reuse registry:

    .venv/bin/python -m src.reuse          # what every project has of each pattern; saves nothing
    .venv/bin/python -m src.reuse GGD      # one project
    .venv/bin/python -m src.reuse --save   # what the hourly job does, now

1. Each known pattern (patterns.py) gets a registry entry, once. From then on it is Hunter's: he may
   change it or delete it, and a deleted one doesn't come back.
2. Each project's main branch, as its checkout on this PC last got it from GitHub, is looked through
   for those patterns. It is only read, with git: nothing is fetched, the working folder and .env
   files are never opened, and no model is involved. Only paths are kept, never code.
3. Each entry that points to a file or folder of a project is checked against that same branch. There:
   the entry's "last checked" is today. Gone: the page says so.

What was found is kept in projects.metadata["reuse"]:

- commit, day (of the commit), checked (the day it was last looked at), rules (patterns.RULES)
- found: {pattern: {"places": [path, ...], "more": how many others}}
- missing: {entry id: path} of the entries whose path is not on the main branch
- refused: why it couldn't be looked at the last time. The rest is then from before
"""
import argparse
import asyncio
import logging
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from sqlalchemy import case, cast, func, or_, select, update
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import Event, Project, ReusableAsset
from src.db.session import AsyncSessionLocal
from src.events import emit
from src.grok_guard import secret_path
from src.reuse.patterns import BY_ID, ENOUGH, NAMESPACE, PATTERNS, RULES, points
from src.scribe.context_pack import (
    MAX_FILE_BYTES, OTHER_FOLDERS, OUTLINE, TEST_FILE, TEST_FOLDERS, Blob, PackRefused, contents,
    head, rule_for, tree,
)
from src.scribe.handoff import GitFailed
from src.scribe.store import live_projects, zone

logger = logging.getLogger(__name__)

KEY = "reuse"                     # in projects.metadata
DELETED = "reuse.asset.deleted"   # the event that keeps a deleted pattern away
PLACES_SHOWN = 3                  # of one pattern in one project; the others are counted
READ_AT_ONCE = 200                # files in memory at a time


# ── What a project has ────────────────────────────────────────────

@dataclass
class Found:
    places: list[str]
    more: int = 0


@dataclass
class Memory:
    """projects.metadata["reuse"], as this file writes it."""
    commit: str | None = None
    day: str | None = None
    checked: date | None = None
    rules: str | None = None
    found: dict[str, Found] = field(default_factory=dict)
    missing: dict[str, str] = field(default_factory=dict)
    refused: str | None = None

    def stored(self) -> dict:
        return {"commit": self.commit, "day": self.day,
                "checked": self.checked.isoformat() if self.checked else None, "rules": self.rules,
                "found": {slug: {"places": f.places, "more": f.more} for slug, f in self.found.items()},
                "missing": self.missing, "refused": self.refused}


def _text(value) -> str | None:
    return value if isinstance(value, str) else None


def memory_of(project: Project) -> Memory:
    """What the last check kept, without anything in it that isn't as this file writes it: the page
    must not stop at a value someone changed by hand."""
    kept = project.metadata_.get(KEY) if isinstance(project.metadata_, dict) else None
    if not isinstance(kept, dict):
        return Memory()
    memory = Memory(commit=_text(kept.get("commit")), day=_text(kept.get("day")),
                    rules=_text(kept.get("rules")), refused=_text(kept.get("refused")))
    try:
        memory.checked = date.fromisoformat(kept.get("checked"))
    except (TypeError, ValueError):
        pass
    if isinstance(found := kept.get("found"), dict):
        for slug, one in found.items():
            if not isinstance(one, dict) or not isinstance(one.get("places"), list):
                continue
            more = one.get("more")
            if places := [p for p in one["places"] if isinstance(p, str)]:
                memory.found[slug] = Found(places, more if isinstance(more, int) and more > 0 else 0)
    if isinstance(missing := kept.get("missing"), dict):
        memory.missing = {i: path for i, path in missing.items() if isinstance(path, str)}
    return memory


def inside(repo_path: str | None) -> str | None:
    """A registry entry's path as git names it, or None when it is a web address, climbs out of the
    repo or names nothing."""
    path = (repo_path or "").strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    parts = [part for part in path.split("/") if part]
    if not parts or any(part in (".", "..") for part in parts) or ":" in parts[0]:
        return None
    return "/".join(parts)


def own_file(path: str) -> bool:
    """Not a test or a story, and not something the repo only contains."""
    *folders, name = path.lower().split("/")
    return not (OTHER_FOLDERS | TEST_FOLDERS) & set(folders) and not TEST_FILE.match(name)


def _count(batch: dict[str, str], scores: dict[str, dict[str, int]]) -> None:
    for path, text in batch.items():
        if str(NAMESPACE) in text:  # patterns.py, which has every sign in it
            continue
        for pattern in PATTERNS:
            if (pattern.names or pattern.signs) and (n := points(pattern, path, text)) >= ENOUGH:
                scores[pattern.slug][path] = n


async def look_for(folder: Path, blobs: list[Blob]) -> dict[str, Found]:
    """Where these files of a commit have each pattern: the plainest place first."""
    scores: dict[str, dict[str, int]] = {pattern.slug: {} for pattern in PATTERNS}
    code = []
    for blob in blobs:
        if not blob.regular or secret_path(blob.path):
            continue
        if rule_for(blob.path)[1] == OUTLINE and blob.size <= MAX_FILE_BYTES:  # its own code
            code.append(blob)
        for pattern in PATTERNS:
            if pattern.files and own_file(blob.path) and pattern.files.search(blob.path.lower()):
                scores[pattern.slug][blob.path] = ENOUGH
    for start in range(0, len(code), READ_AT_ONCE):
        texts = await contents(folder, code[start:start + READ_AT_ONCE])
        await asyncio.to_thread(_count, texts, scores)
    found = {}
    for pattern in PATTERNS:
        places = scores[pattern.slug]
        if pattern.by_folder:
            places = Counter(path.rpartition("/")[0] for path in places)
        if places:
            ranked = sorted(places, key=lambda p: (-places[p], p.count("/"), p))
            found[pattern.slug] = Found(ranked[:PLACES_SHOWN], max(0, len(ranked) - PLACES_SHOWN))
    return found


@dataclass
class Look:
    """One look at a project."""
    project: Project
    memory: Memory
    paths: frozenset[str] = frozenset()  # every file and folder on its main branch

    @property
    def name(self) -> str:
        return self.project.key or self.project.apex_id

    @property
    def lines(self) -> list[str]:
        if self.memory.refused:
            return [f"{self.name}: not looked at, {self.memory.refused}"]
        lines = [f"{self.name}, {self.memory.commit[:7]} of {self.memory.day}:"]
        for pattern in PATTERNS:
            if found := self.memory.found.get(pattern.slug):
                more = f" and {found.more} more" if found.more else ""
                lines.append(f"  - {pattern.name}: {', '.join(found.places)}{more}")
        return lines if len(lines) > 1 else [f"{lines[0]} none of the known patterns"]


def _refused(project: Project, why: str) -> Look:
    """With what the last check that could look found."""
    memory = memory_of(project)
    memory.refused = why
    return Look(project, memory)


async def look(project: Project, today: date) -> Look:
    """Compares a project's main branch with the patterns. Only reads."""
    before = memory_of(project)
    folder = Path(project.local_path).expanduser() if project.local_path else None
    if folder is None or not (folder / ".git").exists():
        return _refused(project, "it has no checkout on this PC")
    branch = project.primary_branch or "main"
    try:
        commit = await head(folder, branch)
    except PackRefused:
        return _refused(project, f"its checkout has no branch {branch}")
    blobs = await tree(folder, commit.sha)
    # Not when memory_of had to leave something out: that would be gone for as long as the code stays
    whole = before.stored() == (project.metadata_ or {}).get(KEY) if before.commit else False
    if whole and before.commit == commit.sha and before.rules == RULES:
        found = before.found  # the same code and the same patterns: nothing can be different
    else:
        found = await look_for(folder, blobs)
    paths = set()
    for blob in blobs:
        path = blob.path
        while path and path not in paths:
            paths.add(path)
            path = path.rpartition("/")[0]
    return Look(project, Memory(commit.sha, commit.day, today, RULES, found), frozenset(paths))


# ── Saving it ─────────────────────────────────────────────────────

async def seed(session: AsyncSession) -> list[str]:
    """Puts each known pattern in the registry that never was in it. Returns their names."""
    # In this order: whoever deletes an entry writes its event in the same transaction, so one that
    # goes away between these two has its event by the second
    there = set(await session.scalars(select(ReusableAsset.id).where(ReusableAsset.id.in_(BY_ID))))
    deleted = set(await session.scalars(
        select(Event.payload["asset_id"].astext).where(Event.kind == DELETED)))
    new = [p for p in PATTERNS if p.id not in there and str(p.id) not in deleted]
    if not new:
        return []
    keys = {p.source[0] for p in new if p.source}
    projects = {key: project_id for key, project_id in await session.execute(
        select(Project.key, Project.id).where(Project.key.in_(keys), Project.deleted_at.is_(None)))}
    added = set(await session.scalars(
        insert(ReusableAsset).on_conflict_do_nothing(index_elements=["id"])
        .returning(ReusableAsset.id), [{
            "id": p.id, "name": p.name, "type": p.type, "description": p.description,
            "source_project_id": projects.get(p.source[0]) if p.source else None,
            # A path says nothing without the project it is in
            "repo_path": p.source[1] if p.source and p.source[0] in projects else None,
            "used_by_projects": [], "tags": list(p.tags)} for p in new]))
    await session.commit()
    return [p.name for p in new if p.id in added]


async def _save(project_id: uuid.UUID, looked: Look, today: date) -> None:
    async with AsyncSessionLocal() as session:
        memory = looked.memory
        if not memory.refused:
            there = []
            for asset_id, repo_path in (await session.execute(
                    select(ReusableAsset.id, ReusableAsset.repo_path).where(
                        ReusableAsset.source_project_id == project_id,
                        ReusableAsset.repo_path.is_not(None)))).all():
                if (path := inside(repo_path)) is None:
                    continue
                if path not in looked.paths:
                    memory.missing[str(asset_id)] = repo_path
                    continue
                there.append((asset_id, repo_path))
            for asset_id, repo_path in there:
                await session.execute(
                    update(ReusableAsset)
                    # As it was read: an edit meanwhile is not what was checked
                    .where(ReusableAsset.id == asset_id, ReusableAsset.repo_path == repo_path,
                           ReusableAsset.source_project_id == project_id,
                           or_(ReusableAsset.last_validated.is_(None),
                               ReusableAsset.last_validated < today))
                    # Not a change to the entry, so its updated_at stays
                    .values(last_validated=today, updated_at=ReusableAsset.updated_at)
                    .execution_options(synchronize_session=False))
        # Only this key, in one step: other parts of APEX keep theirs in the same column
        kept = case((func.jsonb_typeof(Project.metadata_) == "object", Project.metadata_),
                    else_=cast({}, JSONB))  # none, or a JSON null
        new = cast({KEY: memory.stored()}, JSONB)
        await session.execute(
            update(Project).where(Project.id == project_id, Project.deleted_at.is_(None),
                                  Project.metadata_[KEY].is_distinct_from(new[KEY]))
            .values(metadata_=kept.op("||")(new), updated_at=Project.updated_at)
            .execution_options(synchronize_session=False))
        await session.commit()


@dataclass
class Result:
    looks: list[Look] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    seeded: list[str] = field(default_factory=list)


async def check_all(save: bool = False, key: str | None = None, today: date | None = None) -> Result:
    """Every project that isn't deleted, also a parked one: its code can still be used. Or one."""
    today, result = today or datetime.now(zone()).date(), Result()
    async with AsyncSessionLocal() as session:
        if save:
            result.seeded = await seed(session)
        ids = await live_projects(session)
        projects = [project for project in await session.scalars(
            select(Project).where(Project.id.in_(ids)).order_by(Project.created_at))
            if key is None or project.key == key.upper()]
    for project in projects:
        name = project.key or project.apex_id
        # When it can't be looked at, the page says so too, next to what is still there from before
        try:
            looked = await look(project, today)
            result.looks.append(looked)
        except GitFailed as e:
            logger.warning("%s could not be looked through for the reuse registry: %s", name, e)
            result.failed.append(f"{name}: {e}")
            looked = _refused(project, f"git: {e}")
        except Exception as e:
            logger.exception("%s could not be looked through for the reuse registry", name)
            result.failed.append(f"{name}: {type(e).__name__}")
            looked = _refused(project, f"an error, {type(e).__name__}: APEX's log has the rest")
        if save:
            try:
                await _save(project.id, looked, today)
            except Exception as e:
                logger.exception("What %s has could not be saved for the reuse registry", name)
                result.failed.append(f"{name}: not saved, {type(e).__name__}")
    if result.seeded:
        await emit("reuse.registry.seeded", "oracle", module="oracle",
                   payload={"entries": result.seeded})
    return result


async def run_job() -> None:
    """The scheduled job. One project that fails doesn't keep the others from their turn."""
    result = await check_all(save=True)
    if result.failed:
        raise RuntimeError(f"not looked through for the reuse registry: {'; '.join(result.failed)}")


# ── By hand ───────────────────────────────────────────────────────

async def _main(key: str | None, save: bool) -> int:
    result = await check_all(save, key)
    if result.seeded:
        print(f"New in the registry: {', '.join(result.seeded)}")
    for looked in result.looks:
        print("\n".join(looked.lines))
    for line in result.failed:
        print(f"Not looked through, {line}")
    if not result.looks and not result.failed:
        print(f"There is no project {key.upper()[:20]}" if key else "There are no projects")
        return 1
    return 1 if result.failed else 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m src.reuse", description="Where each project has the known patterns.")
    parser.add_argument("key", nargs="?", help="a project's key, such as GGD. None: every project")
    parser.add_argument("--save", action="store_true",
                        help="also seed the registry and keep what was found, as the job does")
    args = parser.parse_args(argv)
    return asyncio.run(_main(args.key, args.save))
