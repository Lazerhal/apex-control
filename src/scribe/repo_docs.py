"""Brings the documents kept in a project's repo into APEX, by hand, in ~/repos/apex-control:

    .venv/bin/python -m src.scribe.repo_docs check ~/repos/voltforge       # reads the files only
    .venv/bin/python -m src.scribe.repo_docs diff VLF ~/repos/voltforge    # what an import takes in
    .venv/bin/python -m src.scribe.repo_docs import VLF ~/repos/voltforge  # takes it in

The repo has the same files as Scribe's folder (docs/project-overview.md and the others, in the
format of APEX_MARKDOWN_SCHEMA.md); APEX.md is never read back. Nothing is written to the repo.

An import only adds: a field APEX has no value for, a row APEX doesn't have, and a handoff newer
than APEX's last one. What APEX already has stays, and is listed; --replace takes the file's value
for fields and rows too, never an older or same-day handoff. Rows the files leave out are kept, and the project's identity (its ID, type, stage
and dates) is never changed from a file. Files that name no apex_id are taken as the project the
command names; a file whose ID is another project's is refused, and so is
a set of files with anything doubtful in it: then nothing is imported. Section and field names are
printed, never what is written in them.
"""
import asyncio
import re
import sys
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from sqlalchemy import select

from src.db.models import DocSyncState, Project
from src.db.session import AsyncSessionLocal
from src.events import emit
from src.scribe.markdown import parse, write
from src.scribe.schema import FILES, PATTERNS, is_missing, load
from src.scribe.store import TABLES, TODAY_COLUMNS, Store, zone
from src.scribe.sync import (
    IN_SYNC, Changes, _apply, _same, check, compare, folder_of, read_files, sync_project,
)
from src.scribe.validate import SECRET, as_day, validate

USAGE = ("Usage: python -m src.scribe.repo_docs check PATH | diff KEY PATH | "
         "import KEY PATH [--replace]")
IDENTITY = "project-identity"
MANAGED = ("recommendations", "doc-sync-status")


# ── The repo's files ──────────────────────────────────────────────

def read_repo(path: Path) -> tuple[dict[str, str], list[str]]:
    """The repo's documents: ({path: text}, why some can't be read). APEX.md is left out."""
    if not (path / "docs").is_dir():
        return {}, [f"{path} has no docs folder"]
    # APEX.md is never read back, so it isn't even opened
    files, unreadable = read_files(path, tuple(FILES))
    problems = list(unreadable.values())
    if not files and not problems:
        problems.append("docs/ has none of the files APEX knows (docs/project-overview.md and the others)")
    return files, problems


@dataclass
class Checked:
    apex_id: str | None
    project_type: str | None
    stage: str | None
    score: int | None = None
    missing: dict[str, list[str]] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)   # the files can't be imported
    warnings: list[str] = field(default_factory=list)


def check_files(files: dict[str, str], today: date) -> Checked:
    """The files on their own, as Scribe would read them."""
    parsed = parse(files)
    identity = parsed.data.get(IDENTITY) or {}
    checked = Checked(parsed.apex_id, identity.get("type"), identity.get("stage"),
                      problems=list(parsed.problems))
    if not parsed.apex_id:
        # Not a problem: an import takes the files as the project its command names
        checked.warnings.append("no file names the project's apex_id: import them with the project's key")
    sections = load()
    known = True
    if checked.project_type not in sections[IDENTITY].fields["type"].values:
        checked.problems.append("docs/project-overview.md doesn't give a project type APEX knows")
        known = False
    if checked.stage not in sections[IDENTITY].fields["stage"].values:
        checked.problems.append("docs/project-overview.md doesn't give a stage APEX knows")
        known = False
    if not known:
        # Without them there is no score, but a wrong value or a secret elsewhere is still said
        report = validate(_as_stored(parsed.data, today), "infrastructure", "idea", today)
        checked.problems += [str(p) for p in report.problems if p.severity != "warning"
                             and not (p.section == IDENTITY and p.field in ("type", "stage"))]
        return checked
    checked.problems += [f"{sections[n].title} is not for a {checked.project_type} project"
                         for n in parsed.data if not sections[n].applies(checked.project_type)]
    report = validate(_as_stored(parsed.data, today), checked.project_type, checked.stage, today)
    checked.score, checked.missing = report.score, report.missing
    for problem in report.problems:
        (checked.warnings if problem.severity == "warning" else checked.problems).append(str(problem))
    return checked


# ── What an import takes in ───────────────────────────────────────

@dataclass
class Plan:
    changes: Changes                                   # what an import stores
    added: list[str] = field(default_factory=list)     # in words, for the owner
    kept: list[str] = field(default_factory=list)      # APEX has its own (--replace: fields, rows)
    identity: list[str] = field(default_factory=list)  # differs, and stays as APEX has it
    problems: list[str] = field(default_factory=list)  # nothing can be imported

    @property
    def empty(self) -> bool:
        return not self.changes


def _same_row(row: dict, theirs: dict, name: str, key: str) -> bool:
    """Whether a row the file gives without an ID is one APEX has: every other cell the same, and
    a date left empty that an import would have filled in counts as the same too."""
    for column in (set(row) | set(theirs)) - {key}:
        if is_missing(row.get(column)) and (name, column) in TODAY_COLUMNS:
            continue
        if not _same(row.get(column), theirs.get(column)):
            return False
    return True


def _from_file(new: dict, now: dict, matched: list | None = None) -> dict:
    """The file's data as an import takes it. A field or a row's cell marked missing clears
    nothing; a row without an ID that APEX already has (imported before) is that row, and goes in
    matched as (section, its ID); and the rows APEX has that the file leaves out stay."""
    new = {name: {f: v for f, v in values.items() if not is_missing(v)} for name, values in new.items()}
    for name, table in TABLES.items():
        rows, theirs = new.get(name, {}).get(table.field), (now.get(name) or {}).get(table.field)
        if not isinstance(rows, list) or not isinstance(theirs, list):
            continue
        by_key = {row.get(table.key): row for row in theirs if row.get(table.key)}
        named = {row.get(table.key) for row in rows if isinstance(row, dict) and row.get(table.key)}
        used, merged = set(), []
        for row in rows:
            if isinstance(row, dict):
                given = {c: v for c, v in row.items() if not is_missing(v)}
                found = by_key.get(row.get(table.key))
                if found is None and table.prefix and not row.get(table.key):
                    found = next((r for k, r in by_key.items() if k not in named | used
                                  and _same_row(row, r, name, table.key)), None)
                    if found is not None and matched is not None:
                        matched.append((name, found[table.key]))
                if found is not None:
                    used.add(found[table.key])
                    row = {**found, **given, table.key: found[table.key]}
            merged.append(row)
        new[name][table.field] = merged + [row for k, row in by_key.items() if k not in named | used]
    return new


def _as_stored(data: dict, today: date) -> dict:
    """The files' data with what an import fills in for a new row: its ID, and today where a
    date may be left out (as sync.check does)."""
    data = {name: dict(values) for name, values in data.items()}
    for name, table in TABLES.items():
        rows = (data.get(name) or {}).get(table.field)
        if not isinstance(rows, list):
            continue
        filled = []
        for row in rows:
            if isinstance(row, dict):
                row = {**{c: today.isoformat() for section, c in TODAY_COLUMNS
                          if section == name and is_missing(row.get(c))}, **{
                          k: v for k, v in row.items() if not is_missing(v)}}
                if table.prefix and not row.get(table.key):
                    row[table.key] = f"{table.prefix}-000"
            filled.append(row)
        data[name][table.field] = filled
    return data


def _shown_id(apex_id: str | None) -> str:
    """An APEX ID as it may be printed: a value of another shape may be anything, a secret too."""
    if apex_id is None:
        return "no project"
    return apex_id if re.fullmatch(PATTERNS["apex_id"], apex_id) else "an ID APEX can't read"


def _row(section: str, row: dict, place: int) -> str:
    """Which row, in words. Only the IDs APEX hands out are printed: other keys, like a known
    issue's description, are what is written in the row."""
    table = TABLES[section]
    return row.get(table.key) if table.prefix and row.get(table.key) else f"row {place}"


def _title(section: str, name: str | None = None) -> str:
    spec = load()[section]
    return f"{spec.title}, {spec.fields[name].title}" if name else spec.title


async def plan_import(store: Store, files: dict[str, str], apex_id: str, project_type: str,
                      stage: str, today: date, replace: bool = False) -> Plan:
    parsed = parse(files)
    plan = Plan(Changes(), problems=list(parsed.problems))
    # Files that name no project are taken as the one the command names, as a sync takes them
    if parsed.apex_id not in (None, apex_id):
        plan.problems.append(f"the files are for {_shown_id(parsed.apex_id)}, and this project is {apex_id}")
    if wrong := [n for n in parsed.data if not load()[n].applies(project_type)]:
        plan.problems += [f"{_title(n)} is not for a {project_type} project" for n in wrong]
    # Every value in the files, also those an import would leave out: one wrong value or secret
    # anywhere and nothing is taken in. The rules about the whole project are not about the files
    plan.problems += [str(p) for p in validate(_as_stored(parsed.data, today), project_type, stage,
                                               today).problems
                      if p.severity == "error" or p.message == SECRET]
    if plan.problems:
        return plan
    now = parse(write(store.data, project_type, stage)).data
    new = {n: v for n, v in parsed.data.items() if n not in (IDENTITY, *MANAGED)}
    plan.identity = [_title(IDENTITY, f) for f, v in (parsed.data.get(IDENTITY) or {}).items()
                     if f in (now.get(IDENTITY) or {}) and not is_missing(v) and v != now[IDENTITY][f]]
    # APEX's documents as they are count as what was there before: nothing is a clash
    matched = []
    found = compare(now, _from_file(new, now, matched), now, today.isoformat())
    if found.problems:
        plan.problems = found.problems
        return plan
    taken = plan.changes
    plan.kept += [f"{_title(section)}, {key} (APEX has it already)" for section, key in matched]
    for (section, name), value in found.fields.items():
        if replace or is_missing((now.get(section) or {}).get(name)):
            taken.fields[section, name] = value
            plan.added.append(_title(section, name))
        else:
            plan.kept.append(_title(section, name))
    for section, index, values in found.rows:
        row = now[section][TABLES[section].field][index]
        where = f"{_title(section)}, {_row(section, row, index + 1)}"
        if replace:
            taken.rows.append((section, index, values))
            plan.added.append(f"{where} (changed)")
        else:
            plan.kept.append(where)
    unnamed: dict[str, int] = {}
    for section, row in found.new_rows:
        table = TABLES[section]
        if table.prefix and row.get(table.key) and await store.has_id(section, row[table.key]):
            plan.problems.append(f"{_title(section)}: {row[table.key]} is used by a row that APEX "
                                 "keeps out of the files, or was one's that is deleted. Leave the ID "
                                 "empty to get the next one")
            continue
        taken.new_rows.append((section, row))
        if table.prefix and row.get(table.key):
            shown = row[table.key]
        else:  # a number, for rows that are told apart by what is written in them
            unnamed[section] = unnamed.get(section, 0) + 1
            shown = str(unnamed[section])
        plan.added.append(f"{_title(section)}, new row {shown}")
    if found.handoff:
        theirs = as_day(found.handoff.get("last_session_date"))
        ours = as_day((now.get("handoff") or {}).get("last_session_date"))
        # Only a newer one, also with --replace: one of the same day would be stored as today's
        # (Store.set_handoff), not as the file's
        if ours is None or (theirs and theirs > ours):
            taken.handoff = found.handoff
            plan.added.append(f"{_title('handoff')} of {theirs or today}")
        else:
            plan.kept.append(f"{_title('handoff')} (APEX's is as new or newer)")
    check(taken, project_type, stage, now, today)
    if taken.problems:
        plan.problems += taken.problems
        plan.changes = Changes()
    return plan


async def _project(session, key: str, lock: bool = False) -> Project | None:
    query = select(Project).where(Project.key == key.upper(), Project.deleted_at.is_(None))
    # FOR UPDATE, not a sync's FOR KEY SHARE: key-share locks don't wait for each other, and a sync
    # must not write the folder between the import's check and its commit
    return await session.scalar(query.with_for_update() if lock else query)


async def diff(key: str, files: dict[str, str], replace: bool = False) -> tuple[Plan | None, str]:
    """(the plan, the project's ID). Saves nothing. None: there is no such project."""
    today = datetime.now(zone()).date()
    async with AsyncSessionLocal() as session:
        project = await _project(session, key)
        if project is None:
            return None, ""
        store = await Store(session, project).load()
        return await plan_import(store, files, project.apex_id, project.type, project.stage,
                                 today, replace), project.apex_id


@dataclass
class Imported:
    plan: Plan | None
    sync_status: str | None = None
    details: list[str] = field(default_factory=list)
    written: list[str] = field(default_factory=list)
    refused: str | None = None


async def import_files(key: str, files: dict[str, str], replace: bool = False) -> Imported:
    """Syncs first, so that nothing waiting in Scribe's folder is lost, then stores the plan and
    syncs again to write the files."""
    async with AsyncSessionLocal() as session:
        project = await _project(session, key)
    if project is None:
        return Imported(None, refused=f"there is no project {key.upper()}")
    first = await sync_project(project.id)
    if first is None:
        return Imported(None, refused=f"there is no project {key.upper()}")
    if first.status != IN_SYNC:
        return Imported(None, first.status, first.details,
                        refused="Scribe's folder isn't in sync: sort that out first")
    today = datetime.now(zone()).date()
    async with AsyncSessionLocal() as session:
        # Locked: a sync, scheduled or through the API, waits until the import is stored
        project = await _project(session, key, lock=True)
        if project is None:
            return Imported(None, refused=f"there is no project {key.upper()}")
        # The folder again, now that the project is locked: a file changed since the first sync would
        # be overwritten by the closing one
        state = await session.scalar(
            select(DocSyncState).where(DocSyncState.project_id == project.id))
        written = (state.written_files if state else None) or {}
        # APEX.md too: the closing sync reads it, so an unreadable one would leave the import half done
        on_disk, unreadable = await asyncio.to_thread(read_files, folder_of(project))
        if unreadable or any(on_disk.get(path) not in (None, written.get(path)) for path in FILES):
            return Imported(None, refused="a file in Scribe's folder changed during the import")
        store = await Store(session, project).load()
        plan = await plan_import(store, files, project.apex_id, project.type, project.stage,
                                 today, replace)
        if plan.problems:
            return Imported(plan, refused="the files can't be imported")
        if plan.empty:
            return Imported(plan, first.status)
        await _apply(store, plan.changes, today)
        project.updated_at = datetime.now(zone())
        await session.commit()
        project_id, apex_id = project.id, project.apex_id
    done = await sync_project(project_id)
    await emit("docs.imported", "scribe", module="scribe", project_id=project_id,
               payload={"apex_id": apex_id, "changes": len(plan.added)})
    if done is None:
        # What was taken in is stored: only the files weren't written
        return Imported(plan, None, ["the project was deleted after the import was stored, so its "
                                     "files weren't written"])
    return Imported(plan, done.status, done.details, done.written)


# ── By hand ───────────────────────────────────────────────────────

def _listed(title: str, lines: list[str]) -> list[str]:
    return [f"{title}:", *(f"  - {line}" for line in lines)] if lines else []


def _plan_lines(plan: Plan) -> list[str]:
    lines = (_listed("Would take in" if plan.problems else "Takes in", plan.added)
             + _listed("Kept as APEX has it (--replace takes the file's fields and rows)", plan.kept)
             + _listed("Identity differs (APEX's stays)", plan.identity)
             + _listed("Can't be imported", plan.problems))
    return lines or ["Nothing to take in: APEX has all of it."]


def _say(lines: list[str]) -> None:
    print("\n".join(lines))


def run_check(path: Path) -> int:
    files, problems = read_repo(path)
    if not files:
        _say(problems)
        return 1
    checked = check_files(files, datetime.now(zone()).date())
    sections = load()
    kind = checked.project_type if checked.project_type in sections[IDENTITY].fields["type"].values else "?"
    stage = checked.stage if checked.stage in sections[IDENTITY].fields["stage"].values else "?"
    _say([f"{_shown_id(checked.apex_id) if checked.apex_id else 'no apex_id'}: {kind}, {stage}, "
          f"{len(files)} files"
          + (f", score {checked.score}" if checked.score is not None else ""),
          *_listed("Missing", [f"{_title(s)}: " + ", ".join(load()[s].fields[f].title for f in fs)
                               for s, fs in checked.missing.items()]),
          *_listed("Problems", problems + checked.problems),
          *_listed("Warnings", checked.warnings)])
    return 1 if problems or checked.problems else 0


async def run_diff(key: str, path: Path, replace: bool) -> int:
    files, problems = read_repo(path)
    if problems:
        _say(problems)
        return 1
    plan, apex_id = await diff(key, files, replace)
    if plan is None:
        print(f"There is no project {key.upper()}")
        return 1
    _say([f"{key.upper()} ({apex_id}) from {path}", *_plan_lines(plan)])
    return 1 if plan.problems else 0


async def run_import(key: str, path: Path, replace: bool) -> int:
    files, problems = read_repo(path)
    if problems:
        _say(problems)
        return 1
    result = await import_files(key, files, replace)
    lines = [f"{key.upper()} from {path}"]
    if result.plan:
        lines += _plan_lines(result.plan)
    if result.refused:
        lines.append(f"Nothing was imported: {result.refused}.")
    else:
        lines.append(f"Scribe's folder: {result.sync_status or 'not written'}"
                     + (f", wrote {', '.join(result.written)}" if result.written else ""))
    lines += _listed("Sync details", result.details)
    _say(lines)
    return 1 if result.refused or result.sync_status != IN_SYNC else 0


def main(argv: list[str]) -> int:
    replace = "--replace" in argv
    args = [a for a in argv if a != "--replace"]
    if args[:1] == ["check"] and len(args) == 2 and not replace:
        return run_check(Path(args[1]).expanduser())
    if args[:1] in (["diff"], ["import"]) and len(args) == 3:
        key, path = args[1], Path(args[2]).expanduser()
        runner = run_diff if args[0] == "diff" else run_import
        return asyncio.run(runner(key, path, replace))
    print(USAGE)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
