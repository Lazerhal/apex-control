"""Taking a project out of APEX, after Hunter's OK, and bringing it back.

A removal is a soft delete (projects.deleted_at), and every part of APEX leaves such a project out: the
pages, lists, counts, searches, the morning brief and the scheduled jobs. Nothing of it is deleted. Its
rows stay as they are, its folder on this PC and its repo on GitHub are never touched, and no service is
cancelled.

It is a request (KIND, under oracle.park_project, L3 in the master plan's "Approval levels by action type"
table: /approve, then /confirm with a code), and never more automatic than that, whatever level the type
has. Once it is confirmed, the project-removals job does it within a minute, not while APEX is paused.
Something Forge is building, or about to, has to end first: APEX says so instead of stopping it.

Bringing it back (restore) needs no OK of its own, since it only undoes: Hunter alone can, at any time.
What a removal changed beside deleted_at is kept in the project's metadata (KEY), and put back with it.
Only what was waiting for his OK and was cancelled stays cancelled.
"""
import logging
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from src import approval_rules as rules
from src import approvals, first_build, idea_spec, scaffold
from src.db.models import ApprovalRequest, ChangeRequest, GrokRepo, Idea, Project
from src.events import emit
from src.forge_rules import CANCELLABLE_FROM_TELEGRAM
from src.friction import APEX_KEY
from src.idea_build import ref

logger = logging.getLogger(__name__)

KIND = "oracle.park_project.remove"  # shares oracle.park_project's level
LEVEL = "L3"
ACTOR = "project-removals"
KEY = "removed"  # in projects.metadata, while it is out of APEX
# Forge has these in hand, or is about to
UNDER_WAY = ("queued", "planning", "building")
PR_OPEN = ("review", "approved")
# Requests that act on a project by themselves once they are approved
CARRIED_OUT = (scaffold.GITHUB_KIND, first_build.KIND)


class RemovalRefused(Exception):
    """It can't be done, with why, for Hunter. status: the HTTP status."""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


def name_of(project: Project) -> str:
    return f"{project.name} ({project.key})" if project.key else project.name


def how_back(project: Project) -> str:
    page = "Removed projects on the Projects page"
    return f"/project {project.key} restore, or {page}" if project.key else page


def _keys(requests) -> str:
    return ", ".join(rules.key(req.number) for req in requests)


# ── What a removal would do ───────────────────────────────────────

def _about(project_id: uuid.UUID):
    """An approval request about the project."""
    return or_(ApprovalRequest.project_id == project_id,
               ApprovalRequest.proposed_action["project_id"].astext == str(project_id))


def _waiting(project_id: uuid.UUID):
    """The project's requests that wait for Hunter: a removal cancels them."""
    return (select(ApprovalRequest)
            .where(_about(project_id), ApprovalRequest.status.in_(tuple(rules.OPEN)))
            .order_by(ApprovalRequest.number))


async def _ideas(db: AsyncSession, project_id: uuid.UUID) -> list[Idea]:
    return list(await db.scalars(select(Idea).where(
        Idea.promoted_to_project_id == project_id, Idea.status == "promoted", Idea.deleted_at.is_(None))))


async def in_the_way(db: AsyncSession, project: Project) -> str | None:
    """What has to end before the project can leave, or None."""
    if cr := await db.scalar(select(ChangeRequest).where(
            ChangeRequest.project_id == project.id, ChangeRequest.status.in_(UNDER_WAY))
            .order_by(ChangeRequest.number).limit(1)):
        cancel = (f"/forge cancel {cr.key}" if cr.status in CANCELLABLE_FROM_TELEGRAM
                  else f"cancel {cr.key} on the Forge page")
        return f"Forge has {cr.key} in hand ({cr.status}). Wait until it is done, or {cancel}"
    if req := await db.scalar(select(ApprovalRequest).where(
            _about(project.id), ApprovalRequest.type.in_(CARRIED_OUT), ApprovalRequest.status == "approved",
            ApprovalRequest.level != "L1", ApprovalRequest.outcome.is_(None)).limit(1)):
        return f"{rules.key(req.number)} is approved and being carried out. Try again when Austin says it is done"
    return None


async def why_not(db: AsyncSession, project: Project) -> str | None:
    """Why the project can't be removed now, or None."""
    if project.key == APEX_KEY:
        return "This is APEX itself: Forge, Grok's reviews and the deploys go by this project"
    return await in_the_way(db, project)


async def describe(db: AsyncSession, project: Project) -> str:
    """What Hunter reads before he decides."""
    waiting = list(await db.scalars(_waiting(project.id)))
    in_review = list(await db.scalars(select(ChangeRequest.key).where(
        ChangeRequest.project_id == project.id, ChangeRequest.status.in_(PR_OPEN)).order_by(ChangeRequest.number)))
    repo = (project.github_repo or "").rstrip("/").removesuffix(".git").split("github.com/")[-1]
    grok = repo and await db.scalar(select(GrokRepo.repo).where(
        GrokRepo.enabled.is_(True), func.lower(GrokRepo.repo) == repo.lower()))
    lines = [
        f"Takes {name_of(project)} out of APEX. Nothing is deleted, and you can bring it back at any time.",
        "",
        "What leaves: the project, its tasks, findings, notes and Forge requests, from every page, list, count "
        "and search, and from the morning brief. The scheduled jobs leave it alone.",
        f"On this PC: {project.local_path} stays as it is, and APEX stops updating the documents in it."
        if project.local_path else "On this PC: nothing changes.",
        f"On GitHub: {project.github_repo} stays as it is."
        if project.github_repo else "On GitHub: nothing changes. APEX knows of no repo for it.",
        "Money: APEX cancels nothing, so what it pays for elsewhere goes on. Its monthly costs leave the "
        "totals, and a bill in Ledger that only it used counts as shared. What it cost until now stays on the "
        "Costs page.",
    ]
    if project.key:
        lines.append(f"Its key: {project.key} stays taken, so that it can come back with it.")
    if in_review:
        lines.append(f"Forge: the pull request of {', '.join(in_review)} stays open on GitHub.")
    if grok:
        lines.append(f"Grok: it goes on reviewing {grok}. /grok remove {grok} stops that.")
    for idea in await _ideas(db, project.id):
        lines.append(f"Its idea: {idea.title} ({ref(idea.id)}) goes back to its approved spec.")
    lines.append("Cancelled for good: what still waits for your OK about it by then. Now that is "
                 f"{_keys(waiting) or 'nothing'}.")
    return "\n".join([*lines, "", f"To bring it back: {how_back(project)}."])


# ── The request ───────────────────────────────────────────────────

async def open_request(db: AsyncSession, project_id: uuid.UUID) -> ApprovalRequest | None:
    """The project's removal that waits for Hunter, or is approved and not done."""
    return (await db.execute(
        select(ApprovalRequest)
        .where(ApprovalRequest.type == KIND, ApprovalRequest.project_id == project_id, ApprovalRequest.level != "L1",
               ApprovalRequest.status.in_(tuple(rules.OPEN))
               | ((ApprovalRequest.status == "approved") & ApprovalRequest.outcome.is_(None)))
        .order_by(ApprovalRequest.created_at.desc()).limit(1))).scalar_one_or_none()


async def _project(db: AsyncSession, project_id: uuid.UUID, removed: bool = False, lock: bool = False) -> Project | None:
    query = select(Project).where(Project.id == project_id, Project.deleted_at.is_not(None) if removed
                                  else Project.deleted_at.is_(None))
    # Locked against its tasks, requests and other changes too: each of those holds this row
    return await db.scalar(query.with_for_update() if lock else query)


async def request(db: AsyncSession, project_id: uuid.UUID, *, requested_by: str) -> ApprovalRequest:
    """Files the request to remove a project. Nothing changes until Hunter confirms it."""
    # Held, in create()'s order, so that the level can't drop between here and the filing
    await approvals.control_state(db, share=True)
    record = await approvals.type_level(db, KIND, share=True)
    project = await _project(db, project_id, lock=True)
    if project is None:
        raise RemovalRefused(404, "Project not found")
    if record.level == "L1":
        raise RemovalRefused(409, f"{record.type} is at L1 (suggest only) after a failure or a correction. "
                                  f"/promote {record.type} moves it back to {LEVEL}; then ask again")
    if (old := await open_request(db, project.id)) is not None:
        name = rules.key(old.number)
        raise RemovalRefused(409, f"{name} is approved and starts within a minute (not while APEX is paused)"
                             if old.status == "approved" else
                             f"{name} asks for that already: /approve {name}, or /reject {name}")
    if why := await why_not(db, project):
        raise RemovalRefused(409, f"{name_of(project)} can't be removed now. {why}")
    return await approvals.create(
        db, kind=KIND, max_level=LEVEL, title=f"Remove {name_of(project)} from APEX"[:200],
        description=await describe(db, project), requested_by=requested_by, project_id=project.id,
        proposed_action={"step": "remove", "project_id": str(project.id)},
        undo=f"Bring it back: {how_back(project)}")


# ── Removing ──────────────────────────────────────────────────────

@dataclass(frozen=True)
class Removed:
    id: uuid.UUID
    apex_id: str
    label: str
    name: str
    back: str
    cancelled: list[ApprovalRequest]


async def take_out(db: AsyncSession, project: Project, by: str) -> Removed:
    """Takes a project out of APEX. project must be locked. The caller commits, then calls told()."""
    # The idea before the requests, as its own steps take them. And both before anything is decided: an OK
    # at the same moment is over by now, and in_the_way() sees it, or it waits and finds the request cancelled
    await db.execute(select(Idea.id).where(Idea.promoted_to_project_id == project.id).with_for_update())
    cancelled = list(await db.scalars(_waiting(project.id).with_for_update()))
    if why := await in_the_way(db, project):
        raise RemovalRefused(409, f"{name_of(project)} can't be removed now. {why}")
    ideas = await scaffold.release_idea(db, project.id)
    for req in cancelled:
        req.status, req.decided_by, req.responded_at = "cancelled", by[:100], approvals.now()
        req.response_note = req.response_note or "Its project was removed from APEX"
        req.confirm_code_hash = req.confirm_channel = req.confirm_expires_at = None
    project.deleted_at = datetime.now(timezone.utc)
    _keep(project, {"by": by, "ideas": {str(idea.id): _spec(idea) for idea in ideas}})
    return Removed(project.id, project.apex_id, name_of(project), project.name, how_back(project), cancelled)


def _spec(idea: Idea) -> int | None:
    """The number of the idea's approved spec."""
    now = idea_spec.approved(idea)
    return now.number if now else None


def _keep(project: Project, what: dict | None) -> None:
    now = project.metadata_ if isinstance(project.metadata_, dict) else {}
    kept = {name: value for name, value in now.items() if name != KEY}
    project.metadata_ = {**kept, KEY: what} if what is not None else kept
    flag_modified(project, "updated_at")  # written as it is: this is no change to the project itself


async def told(removed: Removed, by: str) -> None:
    """The events of a removal that is committed."""
    for req in removed.cancelled:
        await approvals.approval_event("approval.cancelled", req, by, to="cancelled")
    await emit("project.deleted", "api", module="core", project_id=removed.id, actor=by[:50],
               payload={"apex_id": removed.apex_id, "name": removed.name})


# ── Bringing it back ──────────────────────────────────────────────

def _place(path: str | None) -> str | None:
    return os.path.normpath(os.path.expanduser(path)) if path else None


async def taken_by(db: AsyncSession, projects: list[Project]) -> dict[uuid.UUID, str]:
    """Why each of these removed projects can't come back now: another one in APEX has its key or its folder."""
    live = (await db.execute(select(Project.key, Project.name, Project.local_path)
                             .where(Project.deleted_at.is_(None)))).all()
    keys = {key: name for key, name, _ in live if key}
    folders = {_place(path): name for _, name, path in live if path}
    found = {}
    for project in projects:
        if project.key in keys:
            found[project.id] = f"{project.key} is {keys[project.key]}'s key now"
        elif (folder := _place(project.local_path)) in folders:
            found[project.id] = f"{project.local_path} is {folders[folder]}'s folder in APEX now"
    return found


async def list_removed(db: AsyncSession) -> list[tuple[Project, str | None]]:
    """The projects that are out of APEX, the last one removed first, and why one can't come back now."""
    projects = list(await db.scalars(select(Project).where(Project.deleted_at.is_not(None))
                                     .order_by(Project.deleted_at.desc(), Project.id)))
    taken = await taken_by(db, projects) if projects else {}
    return [(project, taken.get(project.id)) for project in projects]


async def restore(db: AsyncSession, project_id: uuid.UUID, actor: str) -> tuple[Project, list[Idea]]:
    """Brings a project back as it was. Returns it, and its ideas that didn't come along since they moved on."""
    # One at a time: two that had the same folder would both find it free
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext('apex.project_restore'))"))
    # An approved removal that never got its turn, since the project left another way meanwhile (DELETE while
    # APEX is paused): it would take the project out again. Locked before the project, as carry_out() takes them
    late = list(await db.scalars(select(ApprovalRequest).where(
        ApprovalRequest.type == KIND, ApprovalRequest.project_id == project_id, ApprovalRequest.level != "L1",
        ApprovalRequest.status == "approved", ApprovalRequest.outcome.is_(None))
        .order_by(ApprovalRequest.number).with_for_update()))
    project = await _project(db, project_id, removed=True, lock=True)
    if project is None:
        there = await _project(db, project_id) is not None
        raise RemovalRefused(409 if there else 404, "It is in APEX already" if there else "Project not found")
    if why := (await taken_by(db, [project])).get(project.id):
        raise RemovalRefused(409, f"{name_of(project)} can't come back: {why}")
    kept = project.metadata_.get(KEY) if isinstance(project.metadata_, dict) else None
    specs = (kept.get("ideas") if isinstance(kept, dict) else None) or {}
    elsewhere = []
    for idea in list(await db.scalars(select(Idea).where(
            Idea.id.in_([uuid.UUID(one) for one in specs]), Idea.deleted_at.is_(None))
            .order_by(Idea.id).with_for_update())):
        # As the removal left it, and nobody has asked for another repo from it
        if (idea.status == idea_spec.SPEC_APPROVED and idea.promoted_to_project_id is None
                and _spec(idea) == specs[str(idea.id)] and await scaffold.open_request(db, idea.id) is None):
            idea.status, idea.promoted_to_project_id = "promoted", project.id
        else:
            elsewhere.append(idea)
    for req in late:  # as carry_out() ends one whose project is gone: not counted either way
        req.outcome, req.outcome_by, req.outcome_at = "failed", ACTOR + approvals.NOT_COUNTED, approvals.now()
    project.deleted_at = None
    _keep(project, None)
    key, label = project.key, name_of(project)
    try:
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        if "uq_projects_key_live" in str(e.orig):  # taken in this very moment
            raise RemovalRefused(409, f"{label} can't come back: {key} is another project's key now") from None
        raise
    await db.refresh(project)
    for idea in elsewhere:
        await db.refresh(idea)
    await emit("project.restored", "api", module="core", project_id=project.id, actor=actor[:50],
               payload={"apex_id": project.apex_id, "name": project.name})
    for req in late:
        await approvals.approval_event("approval.outcome_failed", req, ACTOR)
        await _tell(f"{rules.key(req.number)} is over: {name_of(project)} had left APEX before its turn came, and "
                    "you brought it back.")
    return project, elsewhere


async def removed_with_key(db: AsyncSession, key: str) -> Project | None:
    """The project out of APEX that has this key, if no project in APEX has it. Of several, the last one removed.
    Its row is held until the transaction ends, so a removal at the same moment is over by now, or waits until
    the key is written somewhere else or not."""
    found = list(await db.scalars(select(Project).where(Project.key == key)
                                  .order_by(Project.deleted_at.desc().nulls_first()).limit(1).with_for_update(read=True)))
    return found[0] if found and found[0].deleted_at is not None else None


# ── The project-removals job ──────────────────────────────────────

async def _tell(text: str) -> None:
    """Best effort: what it reports is already saved."""
    try:
        await approvals.tell_owner(text)
    except Exception:
        logger.exception("Austin could not be told: %s", text.split("\n")[0])


async def carry_out(request_id: uuid.UUID, session_factory) -> str:
    """Carries out one approved request. Returns what happened, for the log."""
    async with session_factory() as db:
        req = await db.scalar(select(ApprovalRequest).where(ApprovalRequest.id == request_id).with_for_update())
        if req is None or req.type != KIND or req.status != "approved" or req.outcome is not None:
            return "already done"
        # Held until this transaction ends, so a /pause at the same moment waits for it
        if (await approvals.control_state(db, share=True)).paused:
            return "paused"
        await approvals.type_level(db, KIND, lock=True)  # before the project, as request() takes them
        name = rules.key(req.number)
        try:
            if req.level != LEVEL:
                raise RemovalRefused(409, f"It was approved as {req.level}, and this takes {LEVEL}: an OK and a code")
            project = await _project(db, req.project_id, lock=True)
            if project is None:
                raise RemovalRefused(404, "The project was removed already")
            if project.key == APEX_KEY:
                raise RemovalRefused(409, str(await why_not(db, project)))
            removed = await take_out(db, project, name)
        except RemovalRefused as e:
            # Not the action's failure: it never got to act
            await approvals.record_outcome(db, req, "failed", ACTOR, counts=False)
            await _tell(f"{name}: nothing was removed. {e.detail}.")
            return "refused"
        # Commits both together. Not counted: that Hunter took one out himself says nothing about how well
        # APEX would choose the ones to park
        await approvals.record_outcome(db, req, "ok", ACTOR, counts=False)
        await told(removed, name)
    ended = f"\nCancelled with it: {_keys(removed.cancelled)}." if removed.cancelled else ""
    await _tell(f"{name}: {removed.label} is out of APEX. Its data is kept, and its folder and its repo stay as "
                f"they are.{ended}\nTo bring it back: {removed.back}.")
    return "removed"


async def _failed(request_id: uuid.UUID, session_factory, why: str) -> None:
    """An error, not a refusal: nothing was changed, and the type drops a level as after any failure."""
    async with session_factory() as db:
        req = await db.scalar(select(ApprovalRequest).where(ApprovalRequest.id == request_id).with_for_update())
        if req is None or req.status != "approved" or req.outcome is not None:
            return
        name = rules.key(req.number)
        await approvals.record_outcome(db, req, "failed", ACTOR)
    await _tell(f"{name}: nothing was removed, it failed ({why}). APEX's log says more.")


async def run_job(session_factory=None) -> None:
    """The project-removals job: carries out the approved requests, oldest first."""
    if session_factory is None:
        from src.db.session import AsyncSessionLocal as session_factory
    async with session_factory() as db:
        due = list(await db.scalars(
            select(ApprovalRequest.id)
            .where(ApprovalRequest.type == KIND, ApprovalRequest.status == "approved",
                   ApprovalRequest.level != "L1", ApprovalRequest.outcome.is_(None))
            .order_by(ApprovalRequest.responded_at, ApprovalRequest.number)))
    for request_id in due:
        try:
            logger.info("Removal %s: %s", request_id, await carry_out(request_id, session_factory))
        except Exception as e:  # not a CancelledError (APEX stops): the next round does it
            logger.exception("Removal %s could not be carried out", request_id)
            await _failed(request_id, session_factory, type(e).__name__)
