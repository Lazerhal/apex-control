"""When each document that describes the code last changed, for the freshness monitor (freshness.py).

The files' own times can't say: APEX writes them again whenever anything in them moves. So every
sync takes a digest of what each of these documents says, and notes the time when it is another one.
Kept in projects.metadata["doc_freshness"]:

- docs: {path: {digest, at, from, commit}}. at: when the document last changed. from: the code from
  before then counts as known to it. That is when APEX began to watch it, or the code the last check
  saw (commit) when someone said that the documents are right
- stale: {path: {digest, why}}, what the last check found. It counts while the document is still the
  one that was checked: changing it takes the mark away until the next check
- seen: {commit, at}, the code the last check looked at, and from when that is
- round: goes up each time someone says that the documents are right
"""
import hashlib
import json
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
EVENTS_LOOKED_AT = 200


def of(project: Project) -> dict:
    return (project.metadata_ or {}).get(KEY) or {}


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
        if (mark := digest(data, path)) is None:
            continue
        was = (known or {}).get(path)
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
    docs = memory.get("docs") or {}
    return {path: found["why"] for path, found in (memory.get("stale") or {}).items()
            if path in docs and docs[path]["digest"] == found["digest"]}


def reviewed(memory: dict) -> dict:
    """Someone said that the documents are right as they are: from now on the code that the last
    check saw counts as known to them."""
    docs = memory.get("docs") or {}
    if seen := memory.get("seen"):
        docs = {path: {"digest": doc["digest"], "at": doc["at"], "from": seen["at"],
                       **({"commit": seen["commit"]} if seen.get("commit") else {})}
                for path, doc in docs.items()}
    return {**memory, "docs": docs, "stale": {}, "round": memory.get("round", 0) + 1}
