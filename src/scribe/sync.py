"""Keeps each project's documents as files next to the database, in a folder of APEX's own
(SCRIBE_DOCS_DIR): never in the projects' repos.

The database is the source: the files are written from it. A file someone changed is read back first.
Only what differs from the file as APEX wrote it counts as changed, field by field and row by row, so
a change made in APEX meanwhile isn't undone. A file with anything doubtful in it (a conflict, a
wrong value, something that looks like a secret, a row that was taken out) is not read in, not even
partly, and not overwritten either: doc_sync_states says why, without what the file says.
"""
import logging
import os
import re
import tempfile
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from sqlalchemy import select, update

from src.config import get_settings
from src.db.models import DocSyncState, Project
from src.db.session import AsyncSessionLocal
from src.events import emit
from src.scribe.markdown import ROOT_FILE, parse, write
from src.scribe.schema import FILES, SCHEMA_VERSION, Field, is_missing, load
from src.scribe.store import (
    TABLES, TODAY_COLUMNS, Store, Table, column_of, live_projects, too_big, zone,
)
from src.scribe.validate import SECRET, Report, validate

logger = logging.getLogger(__name__)

MAX_FILE_BYTES = 1_000_000
MAX_DETAILS = 20
IN_SYNC, MARKDOWN_AHEAD, DB_AHEAD, CONFLICT = "in_sync", "markdown_ahead", "db_ahead", "conflict"
CHANGED_IN_BOTH = "was changed both in APEX and in the file"
# Sections that can't be changed in a file
READ_ONLY = {"project-identity", "recommendations"}


# ── What was changed in a file ────────────────────────────────────

@dataclass
class Changes:
    """What one file changes."""
    fields: dict[tuple[str, str], object] = field(default_factory=dict)
    rows: list[tuple[str, int, dict]] = field(default_factory=list)   # section, index, values
    new_rows: list[tuple[str, dict]] = field(default_factory=list)
    handoff: dict | None = None
    problems: list[str] = field(default_factory=list)
    conflict: bool = False

    def __bool__(self) -> bool:
        return bool(self.fields or self.rows or self.new_rows or self.handoff)

    def clash(self, where: str) -> None:
        self.problems.append(f"{where} {CHANGED_IN_BOTH}")
        self.conflict = True


def _same(one, other) -> bool:
    return one == other or is_missing(one) and is_missing(other)


def compare(old: dict, new: dict, now: dict, today: str) -> Changes:
    """old: the file as APEX wrote it; new: as it is; now: what APEX would write. All as read from
    markdown: {section: {field: value}}."""
    changes = Changes()
    for name, values in new.items():
        section = load()[name]
        before, current = old.get(name, {}), now.get(name, {})
        for field_name, value in values.items():
            spec, table = section.fields[field_name], TABLES.get(name)
            was, is_now = before.get(field_name), current.get(field_name)
            where = f"{section.title}, {spec.title}:"
            if _same(value, was) or _same(value, is_now):
                continue
            if name in READ_ONLY:
                changes.problems.append(f"{where} can't be changed in this file")
            elif table and table.field == field_name:
                _compare_rows(changes, name, table, spec, was, value, is_now, where, today)
            elif not _same(is_now, was):
                changes.clash(where)
            elif name == "handoff":
                changes.handoff = {**current, **values}
            else:
                changes.fields[name, field_name] = value
    return changes


def _compare_rows(changes: Changes, name: str, table: Table, spec: Field, was, value, is_now,
                  where: str, today: str) -> None:
    key = table.key
    if not value and not is_now:  # no rows on either side, only "None" or "Missing"
        changes.fields[name, spec.name] = value
        return
    indexes = []
    for rows in (was or [], value or [], is_now or []):
        keys = [row.get(key) for row in rows if row.get(key)]
        if len(keys) != len(set(keys)):
            changes.problems.append(f"{where} two rows have the same {key}")
            return
        indexes.append({row[key]: row for row in rows if row.get(key)})
    old, new, now = indexes
    places = {row.get(key): n for n, row in enumerate(is_now or [])}
    pairs = [(k, k) for k in new if k in old]
    gone = [k for k in old if k not in new and k in now]
    added = [row for row in value or [] if row.get(key) not in old]
    if not table.prefix and gone and len(gone) == len(added):
        pairs += [(k, row.get(key)) for k, row in zip(gone, added)]  # the key itself was changed
        if not all(new_key for _, new_key in pairs):
            changes.problems.append(f"{where} a row has no {key}")
            return
        gone, added = [], []
    if gone:
        changes.problems.append(
            f"{where} {len(gone)} row(s) were taken out. Put them back: rows can't be removed here")
    for old_key, new_key in pairs:
        before, after, current = old[old_key], new[new_key], now.get(old_key)
        differing = {c.name: after.get(c.name) for c in spec.columns
                     if not _same(after.get(c.name), before.get(c.name))}
        if not differing:
            continue
        if current is None or any(
                not _same(current.get(c), before.get(c)) and not _same(current.get(c), v)
                for c, v in differing.items()):
            changes.clash(f"{where} a row")
            continue
        changes.rows.append((name, places[old_key], differing))
    for row in added:
        if row.get(key) in now:
            if row != now[row[key]]:
                changes.clash(f"{where} a row")
            continue
        if table.prefix and row.get(key) and not re.fullmatch(rf"{table.prefix}-\d{{1,5}}", row[key]):
            changes.problems.append(f"{where} a new row's ID must look like {table.prefix}-001. "
                                    "Leave it empty to get the next one")
            continue
        changes.new_rows.append((name, {
            **{c: today for section, c in TODAY_COLUMNS if section == name and not row.get(c)},
            **row}))


def check(changes: Changes, project_type: str, stage: str, now: dict, today) -> None:
    """Adds what is wrong with the new values. Not with the others: those are not being changed."""
    data: dict[str, dict] = {}
    for (name, field_name), value in changes.fields.items():
        data.setdefault(name, {})[field_name] = value
    for name, index, values in changes.rows:
        table = TABLES[name]
        row = {**now[name][table.field][index], **values}
        data.setdefault(name, {}).setdefault(table.field, []).append(row)
    for name, row in changes.new_rows:
        table = TABLES[name]
        # It gets its ID when it is stored
        row = {**row, table.key: row.get(table.key) or (f"{table.prefix}-000" if table.prefix else None)}
        data.setdefault(name, {}).setdefault(table.field, []).append(row)
    if changes.handoff:
        data["handoff"] = {**changes.handoff, "last_session_date":
                           changes.handoff.get("last_session_date") or today.isoformat()}
        changes.problems += [
            f"Handoff, {spec.title}: is missing" for spec in load()["handoff"].fields.values()
            if spec.required and is_missing(data["handoff"].get(spec.name))]
    # The rules about more than one value are about the project, not about this change
    changes.problems += [re.sub(r"\brow \d+, ", "a new or changed row, ", str(p))
                         for p in validate(data, project_type, stage, today).problems
                         if p.severity == "error" or p.message == SECRET]
    for name, values in data.items():
        for field_name, value in values.items():
            cells = [(c, v) for row in value for c, v in row.items()] if (
                name in TABLES and TABLES[name].field == field_name and value) else [(field_name, value)]
            for cell, text in cells:
                column = column_of(name, cell)
                if column is not None and too_big(column, text):
                    changes.problems.append(f"{load()[name].title}, {cell}: is too long or too large")


# ── The files ─────────────────────────────────────────────────────

def folder_of(project: Project) -> Path:
    return Path(get_settings().scribe_docs_dir).expanduser() / (project.key or project.apex_id)


def make_folder(project: Project) -> Path:
    """The project's folder. One made before the project had a key is renamed."""
    folder = folder_of(project)
    folder.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    earlier = folder.with_name(project.apex_id)
    if not folder.exists() and earlier.is_dir():
        earlier.rename(folder)
    return folder


def read_files(folder: Path) -> tuple[dict[str, str], dict[str, str]]:
    """({path: text}, {path: why it can't be read}) of the files APEX knows."""
    files, problems = {}, {}
    for path in (*FILES, ROOT_FILE):
        try:
            with open(folder / path, "rb") as file:
                content = file.read(MAX_FILE_BYTES + 1)
            text = content.decode("utf-8")
        except FileNotFoundError:
            continue
        except (OSError, UnicodeDecodeError) as e:
            problems[path] = f"{path}: can't be read ({type(e).__name__})"
            continue
        if len(content) > MAX_FILE_BYTES or "\x00" in text:
            problems[path] = f"{path}: is too large, or not a text file"
        else:
            files[path] = text
    return files, problems


def write_file(file: Path, text: str, expected: str | None) -> bool:
    """Puts the text in the file, all of it or nothing. False if the file is not as it was when it
    was read: someone is working on it."""
    file.parent.mkdir(parents=True, exist_ok=True)
    try:
        current = file.read_bytes()
    except FileNotFoundError:
        current = None
    if current != (None if expected is None else expected.encode()):
        return False
    handle, name = tempfile.mkstemp(dir=file.parent, prefix=f".{file.name}.")
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="") as temporary:
            temporary.write(text)
        os.replace(name, file)
    except BaseException:
        os.unlink(name)
        raise
    return True


# ── One project ───────────────────────────────────────────────────

@dataclass
class Synced:
    report: Report
    status: str
    details: list[str]
    read_in: list[str]   # the files whose changes are now in the database
    written: list[str]   # the files that were written


async def sync_project(project_id: uuid.UUID) -> Synced | None:
    """None if there is no such project."""
    async with AsyncSessionLocal() as session:
        # Locked: changes to one project, also those through the API, take turns
        project = await session.scalar(
            select(Project).where(Project.id == project_id, Project.deleted_at.is_(None))
            .with_for_update(key_share=True))
        if project is None:
            return None
        state = await session.scalar(
            select(DocSyncState).where(DocSyncState.project_id == project_id))
        if state is None:
            state = DocSyncState(project_id=project_id)
            session.add(state)
        before = state.sync_status, state.conflict_details
        result = await _sync(session, project, state)
        # Before the commit: if that fails, the next sync reads the files again
        # and finds the same changes
        apex_id = project.apex_id
        changed = (state.sync_status, state.conflict_details) != before
        await session.execute(
            update(Project).where(Project.id == project_id)
            # Not a change to the project, so its updated_at stays
            .values(completeness_score=result.report.score, updated_at=Project.updated_at)
            .execution_options(synchronize_session=False))
        await session.commit()
    if result.read_in:
        await emit("docs.read_in", "scribe", module="scribe", project_id=project_id,
                   payload={"apex_id": apex_id, "files": result.read_in})
    if changed and result.status != IN_SYNC:
        await emit("docs.not_in_sync", "scribe", module="scribe", project_id=project_id,
                   payload={"apex_id": apex_id, "sync_status": result.status,
                            "details": result.details})
    return result


async def _sync(session, project: Project, state: DocSyncState) -> Synced:
    now, today = datetime.now(zone()), datetime.now(zone()).date()
    store = await Store(session, project).load()
    folder = make_folder(project)
    last = dict(state.written_files or {})   # the files as APEX last wrote them
    on_disk, unreadable = read_files(folder)
    files = write(store.data, project.type, project.stage)

    left, conflict, read_in = {path: [why] for path, why in unreadable.items()}, False, []
    for path in FILES:
        text = on_disk.get(path)
        if text is None or text == last.get(path) or text == files.get(path):
            continue
        changes = _changes_in(path, text, last.get(path), files.get(path), project, today)
        if changes.problems:
            left[path] = [f"{path}: {problem}" for problem in changes.problems]
            conflict = conflict or changes.conflict
        elif changes:
            await _apply(store, changes, today)
            read_in.append(path)
    if read_in:
        project.updated_at = now
        await session.flush()
        session.expire_all()  # what the database made of it counts, e.g. rounded amounts
        await session.refresh(project)
        await session.refresh(state)
        store = await Store(session, project).load()
        files = write(store.data, project.type, project.stage)

    report = validate(store.data, project.type, project.stage, today)
    secret_in = {p.section for p in report.problems if p.message == SECRET}
    written, waiting = [], []
    for path, text in files.items():
        if path in left:
            continue
        # APEX.md repeats parts of the others
        if secret_in and (path == ROOT_FILE or secret_in & set(FILES[path])):
            waiting.append(f"{path}: not written, it {SECRET}")
        elif on_disk.get(path) == text:
            last[path] = text
        elif write_file(folder / path, text, on_disk.get(path)):
            last[path] = text
            written.append(path)
        else:
            waiting.append(f"{path}: not written, it was being changed just then")

    details = [detail for why in left.values() for detail in why] + waiting
    status = (CONFLICT if conflict else MARKDOWN_AHEAD if left else DB_AHEAD if waiting else IN_SYNC)
    if last != (state.written_files or {}):
        state.last_db_write = now
    if written:
        state.last_markdown_write = now
    state.written_files = last
    state.sync_status, state.last_sync_check = status, now
    more = len(details) - MAX_DETAILS
    state.conflict_details = "\n".join(
        details[:MAX_DETAILS] + ([f"and {more} more"] if more > 0 else [])) or None
    state.freshness_warning = any(p.severity == "warning" and p.section == "handoff"
                                  for p in report.problems)
    state.schema_version = SCHEMA_VERSION
    return Synced(report, status, details, read_in, written)


def _changes_in(path: str, text: str, last: str | None, current: str | None, project: Project,
                today) -> Changes:
    new = parse({path: text})
    if new.apex_id not in (None, project.apex_id):
        return Changes(problems=["belongs to another project"])
    if new.problems:
        # They name the file themselves where that helps
        return Changes(problems=[p.removeprefix(f"{path}: ") for p in new.problems])
    if wrong := [name for name in new.data if not load()[name].applies(project.type)]:
        return Changes(problems=[f"{load()[name].title} is not for this type of project"
                                 for name in wrong])
    old = parse({path: last}).data if last else {}
    now = parse({path: current}).data if current else {}
    changes = compare(old, new.data, now, today.isoformat())
    if not changes.problems:
        check(changes, project.type, project.stage, now, today)
    return changes


async def _apply(store: Store, changes: Changes, today) -> None:
    for (section, name), value in changes.fields.items():
        await store.set_field(section, name, value)
    for section, index, values in changes.rows:
        store.change_row(section, index, values)
    # The ones that bring their own ID first, so that no other row is given it
    for section, values in sorted(changes.new_rows,
                                  key=lambda new: not new[1].get(TABLES[new[0]].key)):
        await store.add_row(section, values)
    if changes.handoff:
        store.set_handoff(changes.handoff, today)


async def sync_all() -> None:
    """The scheduled job. One project that fails doesn't keep the others from their turn."""
    async with AsyncSessionLocal() as session:
        ids = await live_projects(session)
    failed = 0
    for project_id in ids:
        try:
            await sync_project(project_id)
        except Exception:
            logger.exception("The documents of project %s could not be synced", project_id)
            failed += 1
    if failed:
        raise RuntimeError(f"{failed} of {len(ids)} projects could not be synced")
