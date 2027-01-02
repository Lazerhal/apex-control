"""What a Claude session may propose to APEX (the propose key), and the job that does what Hunter
approved. See src/connector/__init__.py.

A proposal is an approval request like any other: Austin tells Hunter, and nothing changes until he
approves it. Its types (connector.note, connector.task, connector.change) are not in the master
plan's table on purpose: a type that isn't there is L2 (waits for his OK) and can never be moved up.

Once approved, the connector-proposals job makes the note, the task or the change request, through
the same functions as the dashboard. A change request then goes the way of every other one: Forge
builds it and opens a PR, which Hunter merges or not. While APEX is paused nothing is made.
"""
import logging
import re
import unicodedata
import uuid
from datetime import timedelta
from typing import Literal

from fastapi import HTTPException
from pydantic import Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src import approval_rules as rules
from src import approvals
from src.api.schemas import ChangeRequestCreate, NoteCreate, TaskCreate
from src.connector import Tool, ToolProblem, find_project, label, not_left_out
from src.connector.reading import PROJECT, Arguments, NoArguments, shown
from src.db.models import ApprovalRequest, Project, TaskPriority, TaskType
from src.scribe.prompt_archive import PrivateKeyError, safe

logger = logging.getLogger(__name__)

PREFIX = "connector"
NOTE, TASK, CHANGE = f"{PREFIX}.note", f"{PREFIX}.task", f"{PREFIX}.change"
REQUESTED_BY = "Claude (connector)"
SOURCE = "claude-connector"    # a note's source, and who a change request was asked by
MAX_NOTE, MAX_TASK, MAX_CHANGE = 4_000, 4_000, 8_000
# So that a session gone wrong can't bury Hunter in requests
MOST_WAITING, MOST_AN_HOUR = 20, 10
EXPIRES = timedelta(days=14)
LISTED = 20
LOCK_ID = 4_150_582            # filings take turns; next to the scheduler's LOCK_ID
# Austin's notice shows this much of a description (APPROVAL_DESCRIPTION_CHARS in the bot)
NOTICE_SHOWS = 600


class Proposal(Arguments):
    project: str = PROJECT

    @field_validator("*")
    @classmethod
    def what_he_reads_is_what_is_there(cls, value):
        """No characters that hide text or turn it round: Hunter decides on what he sees."""
        if isinstance(value, str) and hides_something(value):
            raise ValueError("cannot hold invisible or direction-changing characters")
        return value


# Characters that show as nothing but don't count as format characters: fillers, the blank braille
# cell, and the selectors that pick how the character before them looks (text can be coded in those)
BLANKS = re.compile("[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2065\u2800\u3164\ufe00-\ufe0d\uffa0"
                    "\ufff0-\ufff8\U0001d159\U000e0000-\U000e0fff]")
# The joiners and emoji selectors that emoji and several languages need: each one between or after what
# it is for, never two in a row
JOINERS = "\u200c\u200d"
MISPLACED = re.compile("(?:^|[\x00-\x7f\u200c\u200d])[\u200c\u200d]|[\u200c\u200d](?:$|[\x00-\x7f])"
                       "|(?:^|[^\u0023\u002a\u0030-\u0039\u00a9\u00ae\u203c-\u3299\U0001f000-\U0001faff])[\ufe0e\ufe0f]")


def hides_something(text: str) -> bool:
    return bool(BLANKS.search(text) or MISPLACED.search(text)) or any(
        unicodedata.category(c) in ("Cf", "Co") and c not in JOINERS
        or unicodedata.category(c) == "Cc" and c not in "\n\r\t"
        or unicodedata.category(c) in ("Zl", "Zp", "Zs") and c not in " \u00a0\u202f\u3000" for c in text)


class ANote(Proposal):
    text: str = Field(min_length=1, max_length=MAX_NOTE, description="The note, as it will be kept")


class ATask(Proposal):
    title: str = Field(min_length=1, max_length=150, description="One line that says what to do")
    description: str = Field(default="", max_length=MAX_TASK,
                             description="What a person needs to do it, and how to tell it's done")
    priority: Literal[tuple(p.value for p in TaskPriority)] = "medium"
    type: Literal[tuple(t.value for t in TaskType)] = "feature"


class AChange(Proposal):
    request: str = Field(min_length=1, max_length=MAX_CHANGE,
                         description="What to change in the project's code and why, for the builder "
                                     "who does it: it sees this text and the repo, nothing else")


def _words(text: str, limit: int) -> str:
    """The text as it will be stored. Refused when it is blank or holds something like a key."""
    try:
        clean, hidden = safe(text, limit)
    except PrivateKeyError:
        clean, hidden = "", True
    if hidden:
        raise ToolProblem("The text looks like it holds a key, token or password. Take that out and "
                          "propose it again.")
    if not clean:
        raise ToolProblem("The text is blank.")
    return clean


async def _file(db: AsyncSession, project: Project, kind: str, what: str, title: str, then: str,
                text: str, action: dict) -> dict:
    await approvals.expire_due(db)
    await db.execute(select(func.pg_advisory_xact_lock(LOCK_ID)))
    ours = ApprovalRequest.type.startswith(f"{PREFIX}.", autoescape=True)
    waiting = list(await db.scalars(select(ApprovalRequest).where(
        ours, ApprovalRequest.status.in_(tuple(rules.OPEN)))))
    under_way = await db.scalars(select(ApprovalRequest).where(
        ours, ApprovalRequest.status == "approved", ApprovalRequest.level != "L1",
        ApprovalRequest.outcome.is_(None)))
    for req in (*waiting, *under_way):
        # Not by what the project was called then: one that gets its first key is still the same
        proposed = {name: value for name, value in req.proposed_action.items() if name not in ("project", "made")}
        if req.type == kind and req.project_id == project.id and proposed == action:
            return _filed(req)  # the same again, as after a lost answer: one request is enough
    if len(waiting) >= MOST_WAITING:
        raise ToolProblem(f"{len(waiting)} proposals already wait for Hunter. Nothing was filed: wait "
                          "until he has looked at them.")
    lately = await db.scalar(select(func.count()).select_from(ApprovalRequest).where(
        ours, ApprovalRequest.created_at > func.now() - timedelta(hours=1)))
    if lately >= MOST_AN_HOUR:
        raise ToolProblem(f"At most {MOST_AN_HOUR} proposals an hour. Nothing was filed: tell the "
                          "person you work with, and try again later.")
    if (await approvals.type_level(db, kind)).level == "L1":  # after a correction of Hunter's
        then = (f"APEX only suggests this: approving marks it as seen and makes nothing. /promote {kind} "
                "lets APEX do such proposals again once you approve them.")
    then += " A Claude session wrote this through the connector."
    if len(then) + len(text) + 2 > NOTICE_SHOWS:
        then += f" Its {len(text):,} characters don't fit in Telegram: read it whole on the Approvals page."
    req = await approvals.create(
        db, kind=kind, title=f"Claude proposes {what} for {label(project)}: {title}"[:200],
        description=f"{then}\n\n{text}",
        requested_by=REQUESTED_BY, proposed_action={"project": label(project), **action}, project_id=project.id,
        expires_in_minutes=int(EXPIRES.total_seconds() // 60),
        # L2 whatever happens to the type's level, and never approved as it is filed
        max_level="L2", automatic=False)
    return _filed(req)


def _filed(req: ApprovalRequest) -> dict:
    return {"proposal": rules.key(req.number), "state": _state(req),
            "next": ("APEX only suggests this to him at the moment: he does it himself."
                     if req.level == "L1" else
                     "He approved it: it is done within a minute or so." if req.status == "approved" else
                     "Nothing is changed until he approves it. my_proposals says what came of it.")}


def _first_line(text: str) -> str:
    return " ".join(text.split("\n", 1)[0].split())[:120]


async def propose_note(db: AsyncSession, args: ANote) -> dict:
    project, text = await find_project(db, args.project), _words(args.text, MAX_NOTE)
    return await _file(db, project, NOTE, "a note", _first_line(text),
                       "Approve it and APEX keeps it with the project's notes.", text, {"text": text})


async def propose_task(db: AsyncSession, args: ATask) -> dict:
    project = await find_project(db, args.project)
    title = " ".join(_words(args.title, 150).split())
    about = _words(args.description, MAX_TASK) if args.description.strip() else ""
    return await _file(
        db, project, TASK, "a task", title, "Approve it and APEX adds it to the project's open tasks.",
        f"{title}\nPriority {args.priority}, type {args.type}" + (f"\n\n{about}" if about else ""),
        {"title": title, "description": about, "priority": args.priority, "type": args.type})


async def propose_change(db: AsyncSession, args: AChange) -> dict:
    project, text = await find_project(db, args.project), _words(args.request, MAX_CHANGE)
    if not project.key:
        raise ToolProblem("This project has no key yet, so Forge can't take a change request for it.")
    return await _file(
        db, project, CHANGE, "a code change", _first_line(text),
        "Approve it and Forge builds it with Claude and opens a PR, which only you merge.",
        text, {"text": text})


async def my_proposals(db: AsyncSession, args: NoArguments) -> dict:
    await approvals.expire_due(db)
    found = await db.scalars(
        select(ApprovalRequest).outerjoin(Project, Project.id == ApprovalRequest.project_id)
        .where(ApprovalRequest.type.startswith(f"{PREFIX}.", autoescape=True), not_left_out())
        .order_by(ApprovalRequest.number.desc()).limit(LISTED))
    return {"proposals": [
        {"proposal": rules.key(req.number), "title": shown(req.title), "state": _state(req),
         "made": (req.proposed_action or {}).get("made"), "hunter_says": shown(req.response_note),
         "filed": shown(req.created_at)} for req in found]}


def _state(req: ApprovalRequest) -> str:
    if req.status in rules.OPEN:
        return "waits for Hunter"
    if req.status != "approved":
        return req.status
    if req.level == "L1":
        return "seen by Hunter, who does it himself"
    return {None: "approved, not done yet", "ok": "done", "corrected": "done, then corrected by Hunter",
            "failed": "approved, but it could not be done"}[req.outcome]


TOOLS = {tool.name: tool for tool in (
    Tool("propose_note", "Propose a note",
         "Proposes a note on a project. Hunter is asked, and it is kept only if he approves.",
         ANote, propose_note),
    Tool("propose_task", "Propose a task",
         "Proposes a task for a project. Hunter is asked, and it is added only if he approves.",
         ATask, propose_task),
    Tool("propose_change", "Propose a code change",
         "Proposes a change to a project's code. If Hunter approves, Forge builds it and opens a PR, "
         "which he merges or not.", AChange, propose_change),
    Tool("my_proposals", "See what came of the proposals",
         "The newest proposals made through this connector, by any session: whether each still waits, "
         "was approved or rejected, and what Hunter said.", NoArguments, my_proposals),
)}


# ── The connector-proposals job ───────────────────────────────────

async def _locked(db: AsyncSession, request_id: uuid.UUID) -> ApprovalRequest | None:
    """The request, locked, if it is approved and not done yet."""
    req = (await db.execute(
        select(ApprovalRequest).where(ApprovalRequest.id == request_id).with_for_update()
        .execution_options(populate_existing=True))).scalar_one_or_none()
    return req if req and req.status == "approved" and req.outcome is None else None


async def _make(db: AsyncSession, req: ApprovalRequest) -> str:
    """Makes what was proposed, as the dashboard would. Commits. Returns what to call it."""
    from src.api.routers.change_requests import create_change_request
    from src.api.routers.notes import create_note
    from src.api.routers.tasks import create_task
    action = req.proposed_action
    if req.type == NOTE:
        await create_note(req.project_id, NoteCreate(content=action["text"], source=SOURCE), db)
        return "the note"
    if req.type == TASK:
        task = await create_task(req.project_id, TaskCreate(
            title=action["title"], description=action["description"] or None,
            priority=action["priority"], type=action["type"]), db)
        return task.apex_task_id
    if req.type == CHANGE:
        # The project by its ID, as approved: its key may have gone to another one since. Locked, so it
        # can't be deleted, and its key taken, before the request is made from that key
        key = await db.scalar(select(Project.key).where(
            Project.id == req.project_id, Project.deleted_at.is_(None)).with_for_update(key_share=True))
        if key is None:
            raise HTTPException(404, "Project not found")
        made = await create_change_request(ChangeRequestCreate(project=key, text=action["text"]), db,
                                           {"sub": SOURCE, "type": "bot"})
        return made.key
    raise HTTPException(422, f"{req.type} is not a kind of proposal")


async def do_one(request_id: uuid.UUID, session_factory) -> str:
    """Does one approved proposal. Returns what happened: done, later, paused or why not."""
    async with session_factory() as db:
        req = await _locked(db, request_id)
        if req is None:
            return "done meanwhile"
        name, made = rules.key(req.number), (req.proposed_action or {}).get("made")
        if made is None:
            # Held until what is made is committed: a /pause at the same moment waits for it
            if (await approvals.control_state(db, share=True)).paused:
                await db.rollback()
                return "paused"
            # Committed together with what is made. Should APEX stop right after that, the next run
            # finds it and only records the outcome, so nothing is made twice
            req.proposed_action = {**req.proposed_action, "made": "yes"}
            try:
                made = await _make(db, req)
            except HTTPException as e:
                await db.rollback()
                if e.status_code == 409:
                    return "later"  # a number was taken at the same moment
                return await _failed(db, request_id, name, str(e.detail))
            except (KeyError, TypeError, ValueError):
                await db.rollback()
                logger.exception("%s: the proposal could not be read", name)
                return await _failed(db, request_id, name, "what was proposed could not be read")
        req = await _locked(db, request_id)
        if req is None:
            return "done meanwhile"
        req.proposed_action = {**req.proposed_action, "made": made}
        await approvals.record_outcome(db, req, "ok", SOURCE)
    return "done"


async def _failed(db: AsyncSession, request_id: uuid.UUID, name: str, why: str) -> str:
    """Not counted against the type: nothing was tried that could have gone wrong."""
    req = await _locked(db, request_id)
    if req is None:
        return "done meanwhile"
    title = req.title
    await approvals.record_outcome(db, req, "failed", SOURCE, counts=False)
    try:
        await approvals.tell_owner(f"{name} was not done: {why}.\n{title}")
    except Exception:
        logger.exception("Austin could not be told about %s", name)
    return why


async def do_approved(session_factory=None) -> None:
    """The connector-proposals job."""
    if session_factory is None:
        from src.db.session import AsyncSessionLocal as session_factory
    async with session_factory() as db:
        due = list(await db.scalars(
            select(ApprovalRequest.id).where(
                ApprovalRequest.type.startswith(f"{PREFIX}.", autoescape=True),
                ApprovalRequest.status == "approved", ApprovalRequest.level != "L1",
                ApprovalRequest.outcome.is_(None))
            .order_by(ApprovalRequest.responded_at, ApprovalRequest.number).limit(MOST_WAITING)))
    problem = None
    for request_id in due:
        try:
            result = await do_one(request_id, session_factory)
        except Exception as e:  # the others still get their turn, and the run counts as failed
            logger.exception("Connector proposal %s failed", request_id)
            problem = problem or e
            continue
        logger.info("Connector proposal %s: %s", request_id, result)
        if result == "paused":
            break
    if problem:
        raise problem
