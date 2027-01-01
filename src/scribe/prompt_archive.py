"""Scribe's prompt archive: prompts that worked, what they gave, and which model did it.

model_runs holds a row for every model call and never what was said. This is the other half, for
the few that proved good (master plan 12.5: effective prompts, routing choices and successful
outputs):

- A Forge request whose PR was merged comes in by itself (the prompt-archive job): the request, what
  the builder said it did (from the PR), and the model, tries, tokens and cost.
- A Scout report comes in when Hunter keeps it on the Scout page. Never a private one.
- Anything else, such as a prompt from a Claude chat, he types in on the Reuse page.

Every text passes safe() first: anything shaped like a key or token is replaced, and a text with a
private key in it is not stored. No model is asked, and nothing here is sent anywhere. Look at what a
run would add, without saving it:

    .venv/bin/python -m src.scribe.prompt_archive
"""
import asyncio
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, case, exists, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import ChangeRequest, Event, ModelRun, Project, PromptArchive, ScoutReport
from src.events import emit
from src.forge_worker.runner import cut_text
from src.github_ingest import GitHubError, NotFound, gh_api, one_line
from src.grok_guard import REDACTED, guard, unsafe
from src.log_safety import redact_tokens
from src.scribe.prompt_rules import (
    MAX_LINK, MAX_MODEL, MAX_NOTE, MAX_PROMPT, MAX_PROVIDER, MAX_RESULT, MAX_TAG, MAX_TITLE)
from src.scribe.validate import SECRETS

logger = logging.getLogger(__name__)

# Requests taken in at once. The first run finds every merged one there is; the rest wait an hour
COLLECT_LIMIT = 200
# PRs read in one run, a gh call each (30 seconds at most)
READ_LIMIT = 15
# After this many failed calls in a row the run stops asking: gh is signed out, or GitHub is down
FAILURES_IN_A_ROW = 3
# How long an entry's PR is tried before it stays without what the builder said
READ_FOR = timedelta(days=14)
LEFT_OUT = "[left out: it held a private key]"

PR_LINK = re.compile(r"https://github\.com/([A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100})/pull/(\d{1,9})")
_PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z0-9 ]{0,60}PRIVATE KEY")
# Who built a request in each lane, when its row in model_runs can't be found
LANE_PROVIDERS = {"claude": "anthropic", "nemotron": "nvidia", "local": "local", "grok": "xai"}
SCOUT_PROVIDERS = {"grok": "xai"}  # as model_runs names it; the others have one name
# The two headings the Forge worker puts around the builder's own words (publish() in worker.py)
_REQUEST = "## The request\n\n"
_DID = re.compile(r"^## What [^\n]{1,40} did\n\n", re.MULTILINE)
_FILES = "\n\n## Files committed by the worker\n"
# Where a code example starts or ends: the marks, and what follows them on the line
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$", re.MULTILINE)
NO_SUMMARY = "(no summary)"


class ArchiveError(Exception):
    """Why something could not be archived, in words to show. status: the API's answer."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class PrivateKeyError(ArchiveError):
    def __init__(self):
        super().__init__(422, "That text holds a private key, so nothing was saved.")


# ── Texts ─────────────────────────────────────────────────────────

def storable(text: str) -> str:
    """The text as Postgres can hold it, with one kind of line end."""
    text = text.replace("\r\n", "\n").replace("\x00", "")
    return text.encode("utf-8", "replace").decode("utf-8")


def safe(text: str, limit: int) -> tuple[str, bool]:
    """The text with nothing in it shaped like a key or token, cut to the limit, and whether
    anything was taken out. Raises PrivateKeyError for one with a private key in it."""
    text = storable(text).strip()
    if unsafe(text) or _PRIVATE_KEY.search(text):
        raise PrivateKeyError()
    clean = redact_tokens(SECRETS.sub(REDACTED, guard(text)))
    # Cut last: a cut first could leave half a key, which no longer looks like one
    return clean if len(clean) <= limit else cut_text(clean, limit - 1), clean != text


def safe_or_left_out(text: str, limit: int) -> tuple[str, bool]:
    """safe(), for a text nobody typed just now: one with a private key becomes a note."""
    try:
        return safe(text, limit)
    except PrivateKeyError:
        return LEFT_OUT, True


def title_of(prompt: str) -> str:
    """A prompt's first line with something in it, as its title."""
    for line in prompt.split("\n"):
        if title := one_line(line.strip().lstrip("#").strip(), MAX_TITLE):
            return title
    return "Prompt"


def _in_code(text: str) -> bool:
    """Whether the text stops inside a code example. One ends at the same mark, at least as long
    as the one it began with, so a longer one can show a shorter one."""
    fence = ""
    for marks, rest in _FENCE.findall(text):
        if not fence:
            fence = marks if marks[0] == "~" or "`" not in rest else ""
        elif marks.startswith(fence) and not rest.strip():
            fence = ""
    return bool(fence)


def builder_said(body: str | None, request: str) -> str | None:
    """What the builder said it did, from the PR text the Forge worker wrote. The request comes
    before it in that text and may hold any heading, so it is stepped over first."""
    body, request = storable(body or ""), storable(request)
    before = body.find(_REQUEST + request + "\n\n")
    found = _DID.match(body, before + len(_REQUEST) + len(request) + 2) if before >= 0 else None
    if found is None:  # edited on GitHub: the last such heading, not one in a code example if there is another
        headings = list(_DID.finditer(body))
        found = next((m for m in reversed(headings) if not _in_code(body[:m.start()])),
                     headings[-1] if headings else None)
    if found is None:
        return None
    end = body.rfind(_FILES, found.end())
    said = body[found.end():end if end >= 0 else None].strip()
    return said if said and said != NO_SUMMARY else None


# ── Merged Forge requests ─────────────────────────────────────────

async def _routing(db: AsyncSession, cr: ChangeRequest) -> dict:
    """Which model built a merged request, and what all its builds took, the failed ones too.

    A row in model_runs doesn't name its request. The worker builds one request at a time, so a
    build's row is the one between its start and the project's next start, or the PR."""
    marks = (await db.execute(
        select(Event.kind, Event.created_at, Event.payload["change_request_id"].astext)
        .where(Event.project_id == cr.project_id, Event.created_at >= cr.created_at,
               Event.kind.in_(("forge.job_started", "forge.pr_opened")))
        .order_by(Event.created_at))).all()
    opened = next((at for kind, at, request in reversed(marks)
                   if kind == "forge.pr_opened" and request == str(cr.id)), None)
    starts = [(at, request) for kind, at, request in marks
              if kind == "forge.job_started" and (opened is None or at <= opened)]
    builds = [(at, starts[n][0] if n < len(starts) else opened)
              for n, (at, request) in enumerate(starts, 1) if request == str(cr.id)]
    routing = {"model": cr.model, "provider": LANE_PROVIDERS.get(cr.model),
               "tries": len(builds) or None}
    if opened is None or not builds:
        return routing
    runs = (await db.execute(
        select(ModelRun)
        .where(ModelRun.project_id == cr.project_id, ModelRun.task_type.startswith("forge."),
               or_(*(ModelRun.created_at.between(start, end) for start, end in builds)))
        .order_by(ModelRun.created_at))).scalars().all()
    if not runs or runs[-1].status != "ok" or runs[-1].created_at < builds[-1][0]:
        return routing
    routing |= {name: getattr(runs[-1], name) for name in ("model", "provider", "routing_class")}
    # A build that was stopped has no tokens or cost, and one cut off with the worker not even a
    # row: then the total isn't known either
    all_there = all(any(start <= run.created_at <= end for run in runs) for start, end in builds)
    for name in ("input_tokens", "output_tokens", "cost_usd", "duration_ms"):
        amounts = [getattr(run, name) for run in runs]
        routing[name] = sum(amounts) if all_there and None not in amounts else None
    return routing


def _waiting():
    """Merged Forge requests with no entry yet, nor one that was deleted. One Hunter took out of
    the lists on the Forge page counts nowhere, here neither."""
    return (select(ChangeRequest).join(Project, Project.id == ChangeRequest.project_id)
            .where(ChangeRequest.status == "merged", ChangeRequest.hidden_at.is_(None),
                   Project.deleted_at.is_(None),
                   ~exists().where(PromptArchive.source == "forge",
                                   PromptArchive.source_id == ChangeRequest.id))
            .order_by(ChangeRequest.finished_at, ChangeRequest.id))


async def forge_entry(db: AsyncSession, cr: ChangeRequest) -> dict:
    """The entry a merged request makes, without what the builder said."""
    prompt, hidden = safe_or_left_out(cr.text, MAX_PROMPT)
    link = cr.pr_url if PR_LINK.fullmatch(cr.pr_url or "") else None
    return {"id": uuid.uuid4(), "project_id": cr.project_id, "source": "forge", "source_id": cr.id,
            "source_ref": cr.key, "kind": "build", "title": title_of(prompt), "prompt": prompt,
            "link": link, "redacted": hidden, "result_pending": link is not None,
            "worked_at": cr.finished_at or cr.updated_at, "tags": [], **await _routing(db, cr)}


async def collect(db: AsyncSession) -> int:
    """Adds the merged Forge requests that have no entry yet. Returns how many."""
    added = 0
    for cr in (await db.execute(_waiting().limit(COLLECT_LIMIT))).scalars().all():
        made = await db.execute(
            insert(PromptArchive).values(**await forge_entry(db, cr))
            .on_conflict_do_nothing(constraint="uq_prompt_archive_source"))
        added += made.rowcount
    await db.commit()
    return added


async def read_results(db: AsyncSession, now: datetime) -> int:
    """Reads the PRs of entries that wait for what the builder said. Returns how many it read.

    A PR that can't be read now is tried again in the next runs, those not tried yet first, so one
    that never works doesn't keep the others waiting."""
    await db.execute(update(PromptArchive).where(
        PromptArchive.result_pending, PromptArchive.created_at <= now - READ_FOR,
        PromptArchive.checked_at.is_not(None))  # one never tried, as after a long stop, still is
        .values(result_pending=False))
    # The request's own PR: the entry's link is Hunter's to change
    waiting = (await db.execute(
        select(PromptArchive.id, ChangeRequest.pr_url, ChangeRequest.text)
        .join(ChangeRequest, ChangeRequest.id == PromptArchive.source_id)
        .where(PromptArchive.result_pending, PromptArchive.dropped_at.is_(None))
        .order_by(PromptArchive.checked_at.nulls_first(), PromptArchive.created_at,
                  PromptArchive.worked_at, PromptArchive.id)  # one run's entries share created_at
        .limit(READ_LIMIT))).all()
    await db.commit()
    read = failures = 0
    for entry_id, link, request in waiting:  # each committed: nothing stays open while gh runs
        values = {"checked_at": now}
        try:
            if found := PR_LINK.fullmatch(link or ""):
                pull = await gh_api(f"repos/{found[1]}/pulls/{found[2]}")
                if not isinstance(pull, dict):
                    raise GitHubError("GitHub's answer was not a PR.")
            else:
                pull = {}  # the request lost its PR since: nothing to read
        except NotFound as e:
            failures = 0
            # GitHub works, but the login may not see this repo yet: tried again like the others
            logger.info("Prompt archive: %s not read: %s", link, e)
        except GitHubError as e:
            failures += 1
            logger.warning("Prompt archive: %s could not be read: %s", link, e)
        else:
            failures = 0
            read += 1
            values |= {"result_pending": False, **_from_pull(pull, request)}
        # One Hunter filled in, emptied or deleted meanwhile keeps what he did
        if "result" in values:
            if values.pop("redacted"):
                values["redacted"] = or_(PromptArchive.redacted, ~PromptArchive.result_edited)
            values["result"] = case((PromptArchive.result_edited, PromptArchive.result),
                                    else_=values["result"])
        await db.execute(update(PromptArchive).where(
            PromptArchive.id == entry_id, PromptArchive.dropped_at.is_(None)).values(**values))
        await db.commit()
        if failures >= FAILURES_IN_A_ROW:
            break
    return read


def _from_pull(pull: dict, request: str) -> dict:
    values = {}
    if type(commits := pull.get("commits")) is int and 0 < commits < 2**31:
        values["pr_commits"] = commits
    body = pull.get("body")
    if said := builder_said(body if isinstance(body, str) else None, request):
        values["result"], values["redacted"] = safe_or_left_out(said, MAX_RESULT)
    return values


async def run_job() -> None:
    """The prompt-archive job: new entries, then what their builders said."""
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        if added := await collect(db):
            await emit("prompt.collected", "scheduler", module="scribe", payload={"added": added})
        await read_results(db, datetime.now(timezone.utc))


# ── By hand ───────────────────────────────────────────────────────

# The texts an entry can hold, and how long each may be
TEXTS = {"title": MAX_TITLE, "prompt": MAX_PROMPT, "result": MAX_RESULT, "note": MAX_NOTE,
         "link": MAX_LINK, "model": MAX_MODEL, "provider": MAX_PROVIDER,
         "fallback_reason": MAX_NOTE}


def _clean_fields(fields: dict) -> tuple[dict, bool]:
    """The fields with each text among them made safe, and whether anything was taken out."""
    cleaned, hidden = dict(fields), False
    for name, limit in TEXTS.items():
        if fields.get(name):
            cleaned[name], found = safe(fields[name], limit)
            hidden = hidden or found
    if fields.get("tags"):
        tags = [safe(tag, MAX_TAG) for tag in fields["tags"]]
        # Small letters only now: some keys are known by their capitals
        cleaned["tags"] = list(dict.fromkeys(tag.lower() for tag, _ in tags))
        hidden = hidden or any(found for _, found in tags)
    return cleaned, hidden


async def keep_report(db: AsyncSession, report_id: uuid.UUID) -> tuple[PromptArchive, bool]:
    """Archives a Scout report, and says whether it is new: one kept already stays as it is."""
    report = await db.get(ScoutReport, report_id)
    if report is None:
        raise ArchiveError(404, "Scout report not found")
    if report.sensitive:
        raise ArchiveError(422, "A private question is never archived.")
    sources = [s for s in (report.sources if isinstance(report.sources, list) else [])
               if isinstance(s, dict)]
    listed = "\n".join(f"[{n}] {s.get('title') or ''} {s.get('url') or ''}".rstrip()
                       for n, s in enumerate(sources, 1))
    result = report.answer + (f"\n\nSources:\n{listed}" if listed else "")
    texts, hidden = _clean_fields({"prompt": report.question, "result": result,
                                   "fallback_reason": report.fallback_reason})
    made = await db.execute(insert(PromptArchive).values(
        id=uuid.uuid4(), project_id=report.project_id, source="scout", source_id=report.id,
        kind="research", title=title_of(texts["prompt"]), **texts, redacted=hidden,
        model=report.model, provider=SCOUT_PROVIDERS.get(report.provider_used, report.provider_used),
        duration_ms=report.latency_ms, tags=[], worked_at=report.created_at,
    ).on_conflict_do_nothing(constraint="uq_prompt_archive_source"))
    await db.commit()
    entry = (await db.execute(select(PromptArchive).where(
        PromptArchive.source == "scout", PromptArchive.source_id == report.id))).scalar_one_or_none()
    if entry is None:  # deleted in between
        raise ArchiveError(409, "The entry was just deleted; try again.")
    return entry, bool(made.rowcount)


async def add(db: AsyncSession, project_id: uuid.UUID | None, fields: dict) -> PromptArchive:
    """Archives a prompt typed in by hand."""
    cleaned, hidden = _clean_fields(fields)
    cleaned["title"] = cleaned.get("title") or title_of(cleaned["prompt"])
    entry = PromptArchive(source="manual", project_id=project_id, redacted=hidden, **cleaned)
    db.add(entry)
    await db.commit()
    await db.refresh(entry)
    return entry


async def find(db: AsyncSession, entry_id: uuid.UUID, lock: bool = False) -> PromptArchive:
    query = select(PromptArchive).where(PromptArchive.id == entry_id, _shown())
    entry = (await db.execute(query.with_for_update() if lock else query)).scalar_one_or_none()
    if entry is None:
        raise ArchiveError(404, "Archive entry not found")
    return entry


async def change(db: AsyncSession, entry_id: uuid.UUID, fields: dict) -> PromptArchive:
    """Changes only the fields given."""
    entry = await find(db, entry_id, lock=True)
    cleaned, hidden = _clean_fields(fields)
    for name, value in cleaned.items():
        setattr(entry, name, value)
    if "result" in cleaned:
        entry.result_edited = True
    # One whose [redacted] part was written over is whole again
    texts = [getattr(entry, name) or "" for name in TEXTS] + list(entry.tags or [])
    entry.redacted = hidden or (entry.redacted and any(
        REDACTED in text or LEFT_OUT in text for text in texts))
    await db.commit()
    await db.refresh(entry)
    return entry


async def mark_used(db: AsyncSession, entry_id: uuid.UUID) -> PromptArchive:
    """Counts one more use: the page's Copy button."""
    entry = await find(db, entry_id, lock=True)
    entry.used_count += 1
    entry.last_used_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(entry)
    return entry


async def remove(db: AsyncSession, entry_id: uuid.UUID) -> PromptArchive:
    """Deletes an entry. An automatic one leaves an empty row, or the next run would add it again."""
    entry = await find(db, entry_id, lock=True)
    if entry.source == "forge":
        entry.dropped_at = datetime.now(timezone.utc)
        entry.title, entry.prompt, entry.result, entry.note, entry.tags = "", "", None, None, []
        entry.result_pending = False
    else:
        await db.delete(entry)
    await db.commit()
    return entry


# ── Finding them again ────────────────────────────────────────────

def _shown():
    """The entries that are neither deleted nor made from a request that is hidden on the Forge
    page now, though it was archived before."""
    return and_(PromptArchive.dropped_at.is_(None), ~exists().where(
        PromptArchive.source == "forge", ChangeRequest.id == PromptArchive.source_id,
        ChangeRequest.hidden_at.is_not(None)))


def _matching(q: str | None, kind: str | None, project: str | None, source: str | None):
    query = select(PromptArchive).where(_shown())
    if kind:
        query = query.where(PromptArchive.kind == kind)
    if source:
        query = query.where(PromptArchive.source == source)
    if project:
        query = query.where(PromptArchive.project_id.in_(
            select(Project.id).where(Project.key == project, Project.deleted_at.is_(None))))
    for word in (q or "").split():
        # Every word somewhere in it, whatever the letter case
        query = query.where(or_(*(column.icontains(word, autoescape=True) for column in (
            PromptArchive.title, PromptArchive.prompt, PromptArchive.result, PromptArchive.note,
            PromptArchive.model, PromptArchive.source_ref,
            func.array_to_string(PromptArchive.tags, " ")))))
    return query


async def search(db: AsyncSession, q: str | None = None, kind: str | None = None,
                 project: str | None = None, source: str | None = None, best: bool = False,
                 limit: int = 50, offset: int = 0) -> tuple[list[PromptArchive], int]:
    """Matching entries and how many there are in all. Newest first, or with best the highest
    rated, then the most used."""
    query = _matching(q, kind, project, source)
    total = (await db.execute(select(func.count()).select_from(query.subquery()))).scalar_one()
    order = [PromptArchive.worked_at.desc(), PromptArchive.id]
    if best:
        order = [PromptArchive.rating.desc().nulls_last(), PromptArchive.used_count.desc(), *order]
    return list((await db.execute(
        query.order_by(*order).limit(limit).offset(offset))).scalars()), total


async def routing_table(db: AsyncSession) -> list[dict]:
    """For each kind of work, which models did what is in the archive: how many, how many Forge
    builds were merged as first built, the average rating, and the median cost."""
    clean = (PromptArchive.tries == 1) & (PromptArchive.pr_commits == 1)
    known = PromptArchive.tries.is_not(None) & PromptArchive.pr_commits.is_not(None)
    kept = func.count().label("kept")
    rows = await db.execute(
        select(PromptArchive.kind, PromptArchive.model, kept,
               func.count(case((known, 1))).label("builds"),
               func.count(case((clean, 1))).label("first_time"),
               func.avg(PromptArchive.rating).label("rating"),
               func.percentile_cont(0.5).within_group(PromptArchive.cost_usd).label("cost_usd"),
               func.bool_and(PromptArchive.routing_class == "plan").label("on_a_plan"))
        .where(_shown(), PromptArchive.model.is_not(None))
        .group_by(PromptArchive.kind, PromptArchive.model)
        .order_by(PromptArchive.kind, kept.desc(), PromptArchive.model))
    return [dict(row._mapping) for row in rows]


async def _main() -> None:
    """Prints what the next run would add. Saves nothing."""
    from src.db.session import AsyncSessionLocal, engine
    async with AsyncSessionLocal() as db:
        requests = (await db.execute(_waiting().limit(COLLECT_LIMIT))).scalars().all()
        for cr in requests:
            entry = await forge_entry(db, cr)
            print(f"{cr.key}  {entry['title']}  ({entry['model']}, tries: {entry['tries'] or '?'})")
        print(f"{len(requests)} merged Forge requests would be added.")
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(_main())
