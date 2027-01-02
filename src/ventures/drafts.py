"""Ventures drafts: words a role prepared for somebody outside, waiting for Hunter.

A draft is an approval request of type outreach.<kind>, with its parts in proposed_action["draft"].
So it has one status, the request's own, and /approve, /reject, the Approvals page and the expiry
work on it like on any other:

    waiting   pending: Hunter approves it, changes it or turns it down
    ready     approved: his to copy. Nothing here sends it
    posted    approved, and he said that it went out (the request's outcome is ok)
    rejected  turned down
    failed    approved, and it went wrong after that (an outcome of failed or corrected)
    ended     expired or withdrawn

A role files one with file(). Only Hunter changes the words after that (change()), and only while it
waits, so what he approved is what is there to copy.
"""
import re
from datetime import datetime, timedelta, timezone
from typing import Literal

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src import approval_rules as rules
from src import approvals
from src.db.models import ApprovalRequest, Project
from src.scribe.handoff import one_line
from src.scribe.validate import SECRETS
from src.ventures.base import Role
from src.ventures.roles import BY_ID

TYPE = "outreach"
MAX_TEXT = 8_000
MAX_SUBJECT = 200
EXPIRES = timedelta(days=30)     # a draft about this month's news is no use next season
READY_FOR = timedelta(days=30)   # how long an approved one stays on the page
DONE_FOR = timedelta(days=14)    # and one that is over
MOST = 100                       # of those that are ready, and of those that are over

State = Literal["waiting", "ready", "posted", "rejected", "failed", "ended"]


class Source(BaseModel):
    """What a draft rests on, so that Hunter can check it."""
    label: str  # where it is from: "APEX's project page", "#131 merged Dec 31"
    text: str = ""
    url: str | None = None


class Draft(BaseModel):
    role: str
    kind: str                     # one of the role's kinds
    where: str                    # where it would go, in words
    subject: str | None = Field(None, max_length=MAX_SUBJECT)  # of an email
    text: str = Field(min_length=1, max_length=MAX_TEXT)
    why: str = ""                 # why the role suggests it
    sources: list[Source] = []
    # The role's own, such as which list or lead it is for. Shown nowhere, kept as it is
    details: dict = {}


class Handed(BaseModel):
    """Where APEX put an approved draft. It is still Hunter's to send from there."""
    words: str | None = None      # "In Listmonk, as a draft campaign". None: it isn't there yet
    url: str | None = None        # where he finds it, made by code
    problem: str | None = None    # why it isn't there. It is tried again


class Stored(Draft):
    version: int = 1              # goes up with each change of Hunter's
    # The words as they were filed, once he changed them
    filed_text: str | None = None
    filed_subject: str | None = None
    handed: Handed | None = None  # of a kind that APEX puts somewhere once it is approved
    notice: str | None = None     # what Hunter is to hear about that, until Austin got it to him
    try_after: datetime | None = None  # it was refused, and isn't tried again before this


class DraftRefused(Exception):
    """The step doesn't fit the draft as it is now. The message is for Hunter."""


def of(req: ApprovalRequest) -> Stored | None:
    """The request's draft, or None when it is no draft of a role there is."""
    if not req.type.startswith(f"{TYPE}."):
        return None
    try:
        draft = Stored.model_validate((req.proposed_action or {}).get("draft"))
    except ValidationError:  # any part of APEX can file an outreach request through the API
        return None
    return draft if draft.role in BY_ID else None


def state(req: ApprovalRequest) -> State:
    if req.status in rules.OPEN:
        return "waiting"
    if req.status == "approved":
        return {None: "ready", "ok": "posted"}.get(req.outcome, "failed")
    return "rejected" if req.status == "rejected" else "ended"


def kind_name(draft: Draft) -> str:
    """A kind may have been dropped since: then its own word does."""
    return BY_ID[draft.role].kinds.get(draft.kind) or draft.kind.replace("_", " ").capitalize()


# ── What the request says ─────────────────────────────────────────

# A place the writer left for Hunter: [fill in: the price], or [check: We can do that.]
MARK = re.compile(r"\[(?:fill in|check): [^\[\]]+\]")


# The requests whose words are for Hunter alone. By their type, so that it holds for one whose draft
# can't be read any more as well
PRIVATE_TYPES = frozenset(f"{TYPE}.{kind}" for role in BY_ID.values() if role.private for kind in role.kinds)


def is_private(draft: Draft) -> bool:
    return BY_ID[draft.role].private


def for_everyone(req: ApprovalRequest) -> dict:
    """The request's action as anyone signed in may read it: a private draft's words are left out."""
    if req.type not in PRIVATE_TYPES:
        return req.proposed_action
    draft = of(req)
    return {"draft": {"kind": req.type.removeprefix(f"{TYPE}."), "private": True,
                      "version": draft.version if draft else 1}}


def _title(draft: Draft, project: str | None) -> str:
    what = f"{BY_ID[draft.role].name}: {kind_name(draft)}" + (f" for {project}" if project else "")
    if is_private(draft):
        return what
    return one_line(f"{what}: {draft.subject or draft.text}", 200)


def describe(draft: Draft, level: str = "L2") -> str:
    """The request's description. The words themselves come first: they are what Hunter approves.
    But for a private one, which only says where they are."""
    if is_private(draft):
        open_marks = len(MARK.findall(f"{draft.subject or ''}\n{draft.text}"))
        left = ([f"It has {open_marks} place{'' if open_marks == 1 else 's'} for you to fill in or check."]
                if open_marks else [])
        return "\n".join(["Its words are for you alone, so they aren't shown here. Read them on the Ventures page "
                          "before you approve.", *left, BY_ID[draft.role].what_follows(draft.kind, level)])
    lines = [draft.text, ""]
    if draft.subject:
        lines = [f"Subject: {draft.subject}", "", *lines]
    lines.append(f"Where: {draft.where}")
    if draft.why:
        lines.append(f"Why: {draft.why}")
    if draft.sources:
        lines.append("From: " + "; ".join(s.label for s in draft.sources))
    return "\n".join([*lines, BY_ID[draft.role].what_follows(draft.kind, level)])


# ── Filing and changing ───────────────────────────────────────────

def _secret(draft: Draft) -> bool:
    return any(SECRETS.search(text) for text in (draft.text, draft.subject or ""))


async def file(db: AsyncSession, draft: Draft, project: Project | None = None,
               expires: timedelta = EXPIRES) -> ApprovalRequest:
    """Files a role's draft for Hunter's word. Commits. Austin tells him, like of any request."""
    role: Role | None = BY_ID.get(draft.role)
    if role is None or draft.kind not in role.kinds:
        raise ValueError(f"no {draft.kind} drafts by a role {draft.role}")
    if _secret(draft):
        raise ValueError("something in the draft looks like a key or password")
    stored = Stored.model_validate(draft.model_dump(include=set(Draft.model_fields)))
    kind = f"{TYPE}.{draft.kind}"
    # L1 after a failure: then APEX carries nothing out. Held, so that the description fits the level it is filed at
    level = (await approvals.type_level(db, kind, share=True)).level
    return await approvals.create(
        db, kind=kind, title=_title(draft, project and (project.key or project.name)),
        description=describe(draft, level), requested_by=f"Ventures {role.name}",
        proposed_action={"draft": stored.model_dump(mode="json")}, project_id=project and project.id,
        expires_in_minutes=int(expires.total_seconds() // 60),
        # Never more automatic than this, whatever the stored level says
        max_level="L2")


async def change(db: AsyncSession, req: ApprovalRequest, project_key: str | None, *, text: str | None,
                 subject: str | None, base: int | None, actor: str) -> Stored:
    """Hunter's own words for a draft that still waits. None: that part stays. base: the version he
    was looking at, or None for whichever it is now. req must be locked. Commits."""
    name, draft = rules.key(req.number), of(req)
    if draft is None:
        raise DraftRefused(f"{name} is no Ventures draft")
    if req.status != "pending" or (req.expires_at is not None and req.expires_at <= approvals.now()):
        raise DraftRefused(f"{name} doesn't wait any more: its words stay as they are")
    if base is not None and base != draft.version:
        raise DraftRefused(f"{name} was changed since you opened it. Read it again first")
    if subject is not None and draft.subject is None:
        raise DraftRefused(f"{name} has no subject")
    new = draft.model_copy(update={
        "text": draft.text if text is None else text,
        "subject": draft.subject if subject is None else subject})
    if (new.text, new.subject) == (draft.text, draft.subject):
        return draft
    if _secret(new):
        raise DraftRefused("Something in these words looks like a key or password, so they weren't saved")
    new.version = draft.version + 1
    if draft.version == 1:
        new.filed_text, new.filed_subject = draft.text, draft.subject
    req.proposed_action = {**req.proposed_action, "draft": new.model_dump(mode="json")}
    req.title, req.description = _title(new, project_key), describe(new, req.level)
    await db.commit()
    await db.refresh(req)
    await approvals.approval_event("approval.draft_changed", req, actor, version=new.version)
    return new


def hand(req: ApprovalRequest, handed: Handed, notice: str | None = None,
         try_after: datetime | None = None) -> None:
    """Notes where an approved draft is now, and what Hunter is still to hear about it. req must be locked;
    the caller commits. The request keeps no outcome: that it went out is Hunter's to say."""
    draft = of(req).model_copy(update={"handed": handed, "notice": notice, "try_after": try_after})
    req.proposed_action = {**req.proposed_action, "draft": draft.model_dump(mode="json")}


# ── Listing ───────────────────────────────────────────────────────

def _query():
    return (select(ApprovalRequest, Project.key)
            .outerjoin(Project, Project.id == ApprovalRequest.project_id)
            .where(ApprovalRequest.type.like(f"{TYPE}.%"), ApprovalRequest.proposed_action.has_key("draft"),
                   # A deleted project's drafts are no use any more
                   or_(ApprovalRequest.project_id.is_(None), Project.deleted_at.is_(None))))


async def listed(db: AsyncSession, now: datetime | None = None
                 ) -> list[tuple[ApprovalRequest, str | None, Stored]]:
    """The drafts there are to see: all that wait, the longest wait first, then those ready to copy and
    those that are over, the newest answer first."""
    now = now or datetime.now(timezone.utc)
    waiting = ApprovalRequest.status.in_(tuple(rules.OPEN))
    ready = and_(ApprovalRequest.status == "approved", ApprovalRequest.outcome.is_(None))
    since = func.coalesce(ApprovalRequest.outcome_at, ApprovalRequest.responded_at)
    found = []
    for where, order, most in (
            (waiting, ApprovalRequest.number, None),
            (and_(ready, since >= now - READY_FOR), since.desc(), MOST),
            (and_(~waiting, ~ready, since >= now - DONE_FOR), since.desc(), MOST)):
        rows = (await db.execute(_query().where(where).order_by(order).limit(most))).all()
        found += [(req, key, draft) for req, key in rows if (draft := of(req)) is not None]
    return found
