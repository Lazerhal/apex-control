"""When each document that describes the code last changed, for the freshness monitor (freshness.py).

The files' own times can't say: APEX writes them again whenever anything in them moves. So every
sync takes a digest of what each of these documents says, and notes the time when it is another one.
Kept in projects.metadata["doc_freshness"]:

- docs: {path: {digest, at, from, commit, known, leaving}}. digest: None while nothing is in it. at: when the
  document last changed. from: when APEX began to watch it, or the time of the code (commit) that
  someone said it is right for. known: the last commit that a check found it in line with. leaving:
  what it names that was only half out of that code
- stale: {path: {digest, why, serious, shown}}, what the last check found, and in which code (shown:
  {line, commit, at}). It counts while the document is still the one that was checked: changing it
  takes the mark away until the next check
- round: goes up each time someone says that the documents are right
"""
import hashlib
import json
import re
from datetime import datetime

from sqlalchemy import select

from src.db.models import Event, Project
from src.scribe.schema import FILES, is_missing

KEY = "doc_freshness"
# The documents that say something about the code which the code itself can contradict. The others
# are plans, money and history, or APEX's own
WATCHED = ("docs/tech-stack.md", "docs/environment-variables.md", "docs/integrations.md",
           "docs/what-works.md")
# Projects whose code is expected to move
STAGES = ("active-development", "live")
# Columns that say nothing about the code, and that other parts of APEX fill in
NOT_ABOUT_CODE = {"services-integrations": {"monthly_cost_usd"}}
EVENTS_LOOKED_AT = 5000  # once for each project, when its documents are first watched


def _is_time(value) -> bool:
    try:
        return datetime.fromisoformat(value).tzinfo is not None
    except (TypeError, ValueError):
        return False


def _is_commit(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40,64}", value) is not None


def _are_words(value) -> bool:
    return isinstance(value, list) and all(isinstance(word, str) for word in value)


def _is_shown(value) -> bool:
    return (isinstance(value, dict) and isinstance(value.get("line"), str) and _is_time(value.get("at"))
            and "commit" in value and (value["commit"] is None or _is_commit(value["commit"])))


def of(project: Project) -> dict:
    """The memory, without anything in it that isn't as this file writes it: a sync must not stop at
    a value someone changed by hand."""
    kept = (project.metadata_ or {}).get(KEY)
    if not isinstance(kept, dict):
        return {}
    memory = {}
    if isinstance(docs := kept.get("docs"), dict):
        memory["docs"] = {
            path: {name: value for name, value in doc.items()
                   if (name not in ("commit", "known") or _is_commit(value))
                   and (name != "leaving" or _are_words(value))}
            for path, doc in docs.items() if path in WATCHED and isinstance(doc, dict)
            and isinstance(doc.get("digest", 0), (str, type(None)))
            and _is_time(doc.get("at")) and _is_time(doc.get("from"))}
    if isinstance(stale := kept.get("stale"), dict):
        memory["stale"] = {
            path: {name: value for name, value in found.items() if name != "shown" or _is_shown(value)}
            for path, found in stale.items() if path in WATCHED and isinstance(found, dict)
            and isinstance(found.get("digest"), str) and found.get("why") and _are_words(found["why"])}
    if type(kept.get("round")) is int:
        memory["round"] = kept["round"]
    return memory


def filled_in(memory: dict) -> dict[str, dict]:
    return {path: doc for path, doc in (memory.get("docs") or {}).items() if doc["digest"]}


def contents(data: dict[str, dict], path: str) -> dict:
    """What a document says, by section, without what is missing and what isn't about the code."""
    said = {}
    for section in FILES[path]:
        left_out = NOT_ABOUT_CODE.get(section, set())
        values = {}
        for name, value in (data.get(section) or {}).items():
            if is_missing(value):
                continue
            if left_out and isinstance(value, list):
                value = [{k: v for k, v in row.items() if k not in left_out}
                         if isinstance(row, dict) else row for row in value]
            values[name] = value
        if values:
            said[section] = values
    return said


def digest(data: dict[str, dict], path: str) -> str | None:
    """None: nothing is in it, so it can't be out of date."""
    said = contents(data, path)
    if not said:
        return None
    return hashlib.sha256(json.dumps(said, sort_keys=True, default=str).encode()).hexdigest()[:16]


async def _last_changes(session, project: Project) -> dict[str, datetime]:
    """When each document was last read in from a file or imported, for as far as APEX noted it."""
    rows = (await session.execute(
        select(Event.kind, Event.created_at, Event.payload)
        .where(Event.project_id == project.id, Event.kind.in_(("docs.read_in", "docs.imported")))
        .order_by(Event.seq.desc()).limit(EVENTS_LOOKED_AT))).all()
    found: dict[str, datetime] = {}
    for kind, at, payload in rows:
        # An import doesn't say which files it changed: it had all of them in hand
        paths = WATCHED if kind == "docs.imported" else (payload or {}).get("files") or ()
        for path in paths:
            found.setdefault(path, at)
    return found


async def remember(session, project: Project, data: dict[str, dict], now: datetime) -> dict:
    """The project's memory with the documents as they are now. The same one if none changed."""
    memory = of(project)
    known = memory.get("docs")
    earlier = await _last_changes(session, project) if known is None else {}
    docs = {}
    for path in WATCHED:
        mark, was = digest(data, path), (known or {}).get(path)
        if was is None and mark is None:
            continue
        if was is None:
            at = earlier.get(path, now).isoformat()
            docs[path] = {"digest": mark, "at": at, "from": at}
        else:
            docs[path] = was if was["digest"] == mark else {**was, "digest": mark, "at": now.isoformat()}
    return memory if docs == known else {**memory, "docs": docs}


def behind(memory: dict, stage: str) -> dict[str, list[str]]:
    """{path: why} of the documents that the last check found behind the code, and that have not
    been changed since."""
    if stage not in STAGES:
        return {}
    docs = filled_in(memory)
    return {path: found["why"] for path, found in (memory.get("stale") or {}).items()
            if path in docs and docs[path]["digest"] == found["digest"]}


def reviewed(memory: dict, commit: str | None, at: datetime) -> dict:
    """Someone said that the documents are right as they are, going by a finding about the code at
    that commit: that code counts as known to the ones that were behind."""
    docs = dict(memory.get("docs") or {})
    for path in memory.get("stale") or {}:
        if path in docs:
            docs[path] = {"digest": docs[path]["digest"], "at": docs[path]["at"], "from": at.isoformat(),
                          **({"commit": commit, "known": commit} if commit else {})}
    return {**memory, "docs": docs, "stale": {}, "round": memory.get("round", 0) + 1}


def agreed(memory: dict, checked: dict[str, dict], behind, commit: str,
           leaving: dict[str, list[str]]) -> dict:
    """The check found these documents (as it had them, in checked) in line with that commit, but for
    the ones behind: what comes or goes from then on is what counts, and what was half gone."""
    docs = {path: {**doc, "known": commit, "leaving": leaving.get(path) or []} if path not in behind and doc["digest"]
            and doc["digest"] == checked.get(path, {}).get("digest") else doc
            for path, doc in (memory.get("docs") or {}).items()}
    return {**memory, "docs": docs}
