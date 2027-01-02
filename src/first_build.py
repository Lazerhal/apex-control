"""/build <idea> start: the first build of a project that came from an idea, by Forge, after Hunter's OK.

The last step of the idea pipeline (src/idea_gates.py has all of it). The request (KIND, a code change, so
L2 in the master plan's "Approval levels by action type" table) shows word for word what Forge would be
told: the project's first open task, or another one he names, to be built from the approved spec. It always
waits for his OK, also if forge.code_change is ever moved up. Once he approves it, the idea-scaffolds job
queues it as a change request like any /forge, and Forge opens a pull request that only he merges.

What he read is what is queued: the job works the request out again, and if the task or the project changed
since, it queues nothing and says so. Nothing is queued while APEX is paused. From the second build on he
uses /forge.
"""
import logging
import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src import approval_rules as rules
from src import approvals, forge_requests, idea_build
from src.db.models import ApprovalRequest, ChangeRequest, Idea, Project, ProjectStage, Task
from src.idea_build import BuildRefused, ref

logger = logging.getLogger(__name__)

KIND = "forge.code_change.first_build"
LEVEL = "L2"
ACTOR = "idea-scaffolds"
TASK_DONE = ("done", "cancelled")
# Change requests that came to nothing: another first build may follow them
GAVE_UP = ("failed", "rejected", "cancelled")
# Stages in which nothing is built
OVER = (ProjectStage.paused.value, ProjectStage.parked.value, ProjectStage.retired.value)
OTHERS_SHOWN = 5
MAX_CHARS = 20_000  # of a request's text, here as for one that comes in through the API

_TEXT = """\
Build {task} of {name}: {title}
{description}
This is the project's first change: so far the repo has only its documents. docs/spec.md is the spec Hunter \
approved, and docs/tasks.md lists the tasks. Do this one task, in a way the next ones can build on, and \
nothing beyond it. Keep out what the spec puts under "Out of scope for now".

Where the spec leaves something open, take the simplest choice that is easy to change, and name it in your \
last message. If the task can't be done by changing files in this repo, change nothing and say why."""


@dataclass(frozen=True)
class Plan:
    idea_id: uuid.UUID
    project: Project
    task: Task
    others: list[Task]  # open too, in order

    @property
    def action(self) -> dict:
        return {"idea_id": str(self.idea_id), "step": "build", "project_id": str(self.project.id),
                "repo": self.project.github_repo, "task": self.task.apex_task_id, "text": self.text}

    @property
    def text(self) -> str:
        """What Forge is told."""
        about = f"\n{self.task.description.strip()}\n" if (self.task.description or "").strip() else ""
        return _TEXT.format(task=self.task.apex_task_id, name=self.project.name, title=self.task.title,
                            description=about)

    def describe(self) -> str:
        """What Hunter reads before he decides."""
        project, name = self.project, ref(self.idea_id)
        listed = [f"{task.apex_task_id} {task.title}" for task in self.others[:OTHERS_SHOWN]]
        return "\n".join([
            f"The first build of {project.name} ({project.key}). Forge works on "
            f"{self.task.apex_task_id}: {self.task.title}",
            "",
            f"It opens a pull request at {project.github_repo}, and only you merge it. Forge uses its own "
            "GitHub login, so that one needs write access to the repo.",
            "",
            *(["Another task first? " + "; ".join(listed) + f". Send /build {name} start and its number",
               ""] if listed else []),
            "What Forge is told, word for word:",
            "",
            self.text,
        ])


async def make_plan(db: AsyncSession, idea: Idea, task_id: str | None = None, lock: bool = False) -> Plan:
    """What would be built. BuildRefused if nothing can be, with why. Changes nothing. lock: holds the
    project until the transaction ends."""
    name = ref(idea.id)
    query = select(Project).where(Project.id == idea.promoted_to_project_id, Project.deleted_at.is_(None))
    project = idea.promoted_to_project_id and await db.scalar(
        query.with_for_update(key_share=True) if lock else query)
    if not project or not project.key:
        raise BuildRefused(409, f"{name} isn't a project yet: /build {name} shows its next step")
    if project.stage in OVER:
        raise BuildRefused(409, f"{project.key} is {project.stage}. Move it to another stage first")
    if not project.github_repo:
        raise BuildRefused(409, f"{project.key} isn't on GitHub yet, and Forge works from there: "
                                f"/build {name} repo github")
    under_way = await db.scalar(
        select(ChangeRequest).where(ChangeRequest.project_id == project.id, ChangeRequest.status.not_in(GAVE_UP))
        .order_by(ChangeRequest.number.desc()).limit(1))
    if under_way is not None:
        raise BuildRefused(409, f"Forge has built for {project.key} already, or is at it: {under_way.key} is "
                                f"{under_way.status}. For more: /forge {project.key} <what to change>")
    tasks = list(await db.scalars(
        select(Task).where(Task.project_id == project.id, Task.apex_task_id.is_not(None),
                           Task.status.is_(None) | Task.status.not_in(TASK_DONE))))
    tasks.sort(key=lambda task: (len(task.apex_task_id), task.apex_task_id))  # T-2 before T-10
    if not tasks:
        raise BuildRefused(409, f"{project.key} has no open task. Add one with /task {project.key} <title>")
    task = tasks[0] if task_id is None else next(
        (one for one in tasks if one.apex_task_id.upper() == task_id.upper()), None)
    if task is None:
        raise BuildRefused(409, f"{project.key} has no open task {task_id.upper()}. Open: "
                                + ", ".join(one.apex_task_id for one in tasks[:20]))
    plan = Plan(idea.id, project, task, [one for one in tasks if one is not task])
    if len(plan.describe()) > MAX_CHARS:  # not cut: he reads every word that Forge is told
        raise BuildRefused(409, f"The description of {task.apex_task_id} is too long to ask about. Make it "
                                f"shorter, or start with another task: /build {name} start <task>")
    return plan


def still_fits(action: dict, project: Project, task: Task | None) -> bool:
    """Whether a request's task is open and still says what Hunter read: if not, approving it does nothing."""
    return task is not None and task.status not in TASK_DONE and Plan(
        uuid.UUID(str(action["idea_id"])), project, task, []).action == action


async def open_request(db: AsyncSession, idea_id: uuid.UUID) -> ApprovalRequest | None:
    """The idea's request that waits for Hunter, or is approved and not queued yet."""
    return (await db.execute(
        select(ApprovalRequest)
        .where(ApprovalRequest.type == KIND, ApprovalRequest.level != "L1",
               ApprovalRequest.status.in_(tuple(rules.OPEN))
               | ((ApprovalRequest.status == "approved") & ApprovalRequest.outcome.is_(None)),
               ApprovalRequest.proposed_action["idea_id"].astext == str(idea_id))
        .order_by(ApprovalRequest.created_at.desc()).limit(1))).scalar_one_or_none()


async def request(db: AsyncSession, idea: Idea, plan: Plan, *, requested_by: str) -> ApprovalRequest:
    """Files the request for a plan. One for the idea that still waits for Hunter gives way to it. idea must
    be locked."""
    # Held, in create()'s order, so that the level can't drop between here and the filing
    await approvals.control_state(db, share=True)
    record = await approvals.type_level(db, KIND, share=True)  # a parent's, unless it has its own
    if record.level == "L1":
        raise BuildRefused(409, f"{record.type} is at L1 (suggest only) after a failure or a correction. "
                                f"/promote {record.type} moves it back to L2; then ask again")
    # Locked before anything is decided: an /approve of one at the same moment is over by now, or waits
    waiting = (await db.execute(
        select(ApprovalRequest)
        .where(ApprovalRequest.type == KIND, ApprovalRequest.status.in_(tuple(rules.OPEN)),
               ApprovalRequest.proposed_action["idea_id"].astext == str(idea.id))
        .with_for_update())).scalars().all()
    under_way = await open_request(db, idea.id)
    if under_way is not None and under_way.status == "approved":
        raise BuildRefused(409, f"{rules.key(under_way.number)} is approved, and Forge gets it within a minute "
                                "(not while APEX is paused)")
    for old in waiting:
        idea_build._cancel(old)
    req = await approvals.create(
        db, kind=KIND, max_level=LEVEL,
        title=f"First build of {plan.project.key}: {plan.task.apex_task_id} {plan.task.title}"[:200],
        description=plan.describe(), requested_by=requested_by, proposed_action=plan.action)
    for old in waiting:
        await approvals.approval_event("approval.cancelled", old, idea_build.REQUESTED_BY, to="cancelled")
    return req


# ── Once he approved it ───────────────────────────────────────────

async def _queue(db: AsyncSession, request_id: uuid.UUID) -> str:
    """Queues one approved request for Forge. Returns what happened, for the log."""
    req = (await db.execute(select(ApprovalRequest).where(ApprovalRequest.id == request_id)
                            .with_for_update())).scalar_one_or_none()
    if req is None or req.status != "approved" or req.outcome is not None:
        return "already done"
    # Held until this transaction ends, so a /pause at the same moment waits for it
    if (await approvals.control_state(db, share=True)).paused:
        return "paused"
    action, name = req.proposed_action or {}, rules.key(req.number)
    try:
        if req.decided_by == "auto":
            raise BuildRefused(409, "nobody approved it, and a first build always waits for your OK")
        idea = await idea_build._idea(db, action.get("idea_id"))
        if idea is None or idea.deleted_at is not None:
            raise BuildRefused(409, "the idea was deleted")
        plan = await make_plan(db, idea, action.get("task"), lock=True)
        if plan.action != action:
            raise BuildRefused(409, "the task or the project changed since you read the request. "
                                    f"/build {ref(idea.id)} start asks again")
    except BuildRefused as e:
        await approvals.record_outcome(db, req, "failed", ACTOR, counts=False)
        await idea_build._tell(f"{name}: nothing was given to Forge: {e.detail}.")
        return "refused"
    cr = await forge_requests.add(db, plan.project, plan.text, "claude", req.requested_by)
    await db.flush()
    await db.refresh(cr)  # before the commit: Forge can take it right after, and it was created as queued
    req.proposed_action = {**action, "change_request": cr.key}
    key, task = cr.key, plan.task.apex_task_id
    # Commits both together. Not counted: that a build was queued says nothing about the change itself
    await approvals.record_outcome(db, req, "ok", ACTOR, counts=False)
    await forge_requests.created(cr)
    await idea_build._tell(f"{name}: Forge has it as {key} ({task}). I tell you when its pull request is there.")
    return f"queued as {key}"


async def run_job(session_factory=None) -> None:
    """A part of the idea-scaffolds job: queues the approved first builds, oldest first."""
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
            async with session_factory() as db:
                logger.info("First build %s: %s", request_id, await _queue(db, request_id))
        except Exception:  # nothing was queued: it is tried again in the next round, and the others go on
            logger.exception("First build %s could not be queued", request_id)
