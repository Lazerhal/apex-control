"""The idea pipeline as a whole: where each idea stands, whose turn it is, and what comes next.

    idea -> backlog -> spec -> repo -> GitHub -> first build

Nothing moves from one step to the next by itself: between any two stands a gate that only Hunter opens.
The steps are elsewhere, each with its own request or approval:

    the questions about it   src/idea_intake.py   he answers them, or not
    spec                     src/idea_build.py    idea.to_spec, L2; he then approves the text (src/idea_spec.py)
    repo and project         src/scaffold.py      idea.scaffold, L3
    on GitHub                src/scaffold.py      idea.scaffold.github, L3
    first build              src/first_build.py   forge.code_change.first_build, L2, and he merges the PR

This module adds the way out of it (the backlog, or dropped: src/idea_aside.py) and back in, and reads where
an idea is from what those steps keep. It keeps nothing of its own, so what it says can't go out of date.
"""
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src import approval_rules as rules
from src import first_build, idea_aside, idea_build, idea_intake, idea_spec, scaffold
from src.db.models import ApprovalRequest, ChangeRequest, Idea, Project, Task
from src.idea_build import BuildRefused, ref

YOU, APEX = "you", "apex"
# In the order an idea goes through them. closed: dropped, or its project is gone. asked: Austin waits for
# his answer about it
STAGES = ("closed", "backlog", "idea", "asked", "spec", "repo", "github", "build", "built")
KINDS = (idea_build.KIND, scaffold.KIND, scaffold.GITHUB_KIND, first_build.KIND)

TO_BACKLOG, DROP, RESUME = "backlog", "drop", "resume"
MOVES = {TO_BACKLOG: idea_aside.BACKLOG, DROP: idea_aside.DROPPED, RESUME: None}
START = "start"


# ── Setting an idea aside, and picking it up ──────────────────────

async def move(db: AsyncSession, idea: Idea, to: str) -> bool:
    """Hunter puts the idea in the backlog, drops it or picks it up again (MOVES). False: it was there
    already. What he was still asked about it ends. idea must be locked. Commits."""
    name, status = ref(idea.id), idea.status or idea_aside.NEW
    if status == "promoted" or idea.promoted_to_project_id is not None:
        raise BuildRefused(409, f"{name} is a project now, so it is the project that you park or go on with")
    if to == RESUME:
        if status not in idea_aside.ASIDE:
            return False
        idea_aside.bring_back(idea)
        await db.commit()
        return True
    there = status == MOVES[to] or (to == DROP and status in idea_aside.CLOSED)
    making = await scaffold.open_request(db, idea.id)
    if making is not None and making.status == "approved":
        raise BuildRefused(409, f"{rules.key(making.number)} is approved, so {name} becomes a project within a "
                                "minute (not while APEX is paused)")
    # Also when it is there already: questions can have started again since
    idea_aside.set_aside(idea, status if there else MOVES[to])
    # Later steps' too, of a deleted project. Then again for one that an /approve held at that moment
    for held in (False, True):
        await idea_build.end_requests(db, idea, "Not needed any more: you set the idea aside",
                                      ApprovalRequest.type.in_(KINDS), held=held)
    return not there


# ── Where they stand ──────────────────────────────────────────────

@dataclass(frozen=True)
class Standing:
    """Where one idea stands, in words for Hunter."""
    stage: str                     # one of STAGES
    waits_for: str | None          # YOU, APEX, or None: nothing is going on
    now: str
    next: str | None = None        # what he can send Austin
    request: str | None = None     # the approval request that waits for him, e.g. A-12
    url: str | None = None         # the pull request to look at
    build: str | None = None       # the change request of its first build, e.g. QUO-1
    lost: tuple[str, ...] = ()     # those before it that came to nothing, oldest first
    can: tuple[str, ...] = ()      # of MOVES and START: the steps the Ideas page has a button for


@dataclass(frozen=True)
class Known:
    """What the other steps keep about one idea."""
    requests: dict[str, ApprovalRequest]  # by type: it waits for Hunter, or is approved and not done
    project: Project | None = None
    builds: tuple[ChangeRequest, ...] = ()  # of the project, oldest first
    started: frozenset[str] = frozenset()   # the keys of those that a first-build approval queued
    tasks: dict[str, Task] = field(default_factory=dict)  # of the project, if a first build is asked for


def _asked(req: ApprovalRequest, stage: str, what: str, doing: str, **more) -> Standing:
    """An approval request that isn't done: it waits for his OK, or for its job."""
    key = rules.key(req.number)
    if req.status == "approved":
        return Standing(stage, APEX, f"{doing} ({key}).", **more)
    code = f", then /confirm {key} and the code" if req.level == "L3" else ""
    return Standing(stage, YOU, f"{key} waits for your OK to {what}.", f"/approve {key}{code}", request=key, **more)


def standing(idea: Idea, known: Known) -> Standing:
    status, name = idea.status or idea_aside.NEW, ref(idea.id)
    build = f"/build {name}"
    if status == "promoted":
        return _as_project(known, build)
    if status in idea_aside.ASIDE:
        had = idea_aside.before(idea)
        spec = idea_spec.current(idea) if had in idea_spec.WITH_SPEC else None
        with_spec = spec and (f"with version {spec.number} of its spec"
                              + (", which you approved" if had == idea_spec.SPEC_APPROVED else ""))
        if status == idea_aside.BACKLOG:
            return Standing("backlog", None, f"In the backlog{f', {with_spec}' if spec else ''}.",
                            f"{build} resume goes on with it" if spec else f"{build} asks for its spec",
                            can=(RESUME, DROP))
        return Standing("closed", None, f"{'Archived' if status == 'archived' else 'Dropped'}"
                                        f"{f', {with_spec}' if spec else ''}.",
                        f"{build} resume picks it up again", can=(RESUME,))
    aside = (TO_BACKLOG, DROP)
    draft = known.requests.get(idea_build.KIND)
    if draft is not None and not idea_build.gone(idea, draft.proposed_action or {}):
        return _asked(draft, "spec", "draft its spec", "The local model drafts its spec", can=aside)
    if status not in idea_spec.WITH_SPEC:
        return _new(idea, build, aside)
    spec = idea_spec.current(idea)
    if spec is None:  # the text was taken out by hand
        return Standing("idea", YOU, "It has no spec any more.", build, can=aside)
    if idea_spec.approval(idea) is None:
        empty = idea_spec.missing(spec.text)
        return Standing("spec", YOU, f"Version {spec.number} of its spec " + (
            f"has nothing under {idea_spec.listed(empty)}." if empty else "waits for you to read it."),
            f"{build} shows it, to {'change' if empty else 'approve or change'}", can=aside)
    making = known.requests.get(scaffold.KIND)
    # From another version of the spec nothing would be made, even if he approves it
    if making and (making.proposed_action or {}).get("spec") == spec.number:
        # Approved, it becomes a project within a minute: it can't be set aside any more
        return _asked(making, "repo", "make its repo and project", "Its repo and project are being made",
                      can=() if making.status == "approved" else aside)
    return Standing("repo", YOU, f"You approved version {spec.number} of its spec.",
                    f"{build} repo shows what its repo and project would be, and asks for your OK", can=aside)


def _new(idea: Idea, build: str, aside: tuple[str, ...]) -> Standing:
    """An idea without a spec."""
    asked = idea_intake.state_of(idea)
    if asked and asked["status"] in (idea_intake.TO_READ, idea_intake.TO_FINISH):
        return Standing("idea", APEX, "The local model reads it.", can=aside)
    decide = (f"{build} asks for a spec, {build} backlog keeps it for later, {build} drop lets it go")
    if asked and (number := idea_intake.open_question(asked)):
        return Standing("asked", YOU, f"Austin waits for your answer to question {number} of "
                                      f"{len(idea_intake.asked(asked))} about it.",
                        f"Reply to the question, or decide already: {decide}", can=aside)
    return Standing("idea", YOU, "Yours to decide.", decide, can=aside)


def _as_project(known: Known, build: str) -> Standing:
    project = known.project
    if project is None or not project.key:
        return Standing("closed", None, "It became a project that was removed from APEX.")
    key = project.key
    alive = [cr for cr in known.builds if cr.status not in first_build.GAVE_UP]
    merged = next((cr for cr in alive if cr.status == "merged"), None)
    cr = merged or next((cr for cr in alive if cr.status in ("review", "approved")), None) or next(iter(alive), None)
    # Which ones are the idea's own, for the Workflow page: another request of the project may be merged first
    own = [one for one in known.builds if one.key in known.started]
    its = next((one for one in reversed(own) if one.status not in first_build.GAVE_UP), cr)
    builds = {"build": its and its.key, "lost": tuple(
        one.key for one in own or known.builds
        if one.status in first_build.GAVE_UP and (not its or one.number < its.number))}
    if project.stage in first_build.OVER:
        return Standing("closed", None, f"Its project {key} is {project.stage}.", **builds)
    if merged:
        return Standing("built", None, f"It is {key} now, and its first build is merged ({merged.key}).",
                        f"/forge {key} <what to change> asks for more", url=merged.pr_url, **builds)
    if cr and cr.status in ("review", "approved"):
        return Standing("build", YOU, f"{cr.key} is built, and its pull request waits for you.",
                        f"Look at it, and merge it on GitHub: {cr.pr_url}" if cr.pr_url else None, url=cr.pr_url,
                        **builds)
    if cr:
        return Standing("build", APEX, f"Forge has its first build, {cr.key} ({cr.status}).", **builds)
    # Not one that a deleted project of the same idea left behind
    requests = {kind: req for kind, req in known.requests.items()
                if (req.proposed_action or {}).get("project_id") == str(project.id)}
    if not project.github_repo:
        if req := requests.get(scaffold.GITHUB_KIND):
            return _asked(req, "github", f"put {key} on GitHub", f"{key} is being put on GitHub")
        return Standing("github", YOU, f"It is {key} now, on this PC only. Forge builds from GitHub.",
                        f"{build} repo github asks to put it there, private")
    req = requests.get(first_build.KIND)
    if req and first_build.still_fits(req.proposed_action, project, known.tasks.get(req.proposed_action.get("task"))):
        return _asked(req, "build", "have Forge build its first task", "Forge gets its first build within a minute",
                      **builds)
    last = known.builds[-1] if known.builds else None
    return Standing("build", YOU, f"The first build, {last.key}, came to nothing ({last.status})." if last
                    else f"{key} is on GitHub, and nothing is built yet.",
                    f"{build} start shows what Forge would build first, and asks for your OK", can=(START,),
                    **builds)


async def all_known(db: AsyncSession, ideas: list[Idea]) -> dict[uuid.UUID, Known]:
    """What the other steps keep about these ideas, in a handful of queries however many there are."""
    requests: dict[str, dict[str, ApprovalRequest]] = defaultdict(dict)
    for req in await db.scalars(
            select(ApprovalRequest)
            .where(ApprovalRequest.type.in_(KINDS), ApprovalRequest.level != "L1",
                   ApprovalRequest.status.in_(tuple(rules.OPEN))
                   | ((ApprovalRequest.status == "approved") & ApprovalRequest.outcome.is_(None)))
            .order_by(ApprovalRequest.created_at)):
        # The newest of a type, as each step's own open_request() has it
        requests[str((req.proposed_action or {}).get("idea_id"))][req.type] = req
    ids = [idea.promoted_to_project_id for idea in ideas if idea.promoted_to_project_id]
    projects, builds, started, tasks = {}, defaultdict(list), defaultdict(set), defaultdict(dict)
    if ids:
        for idea_id, key in await db.execute(
                select(ApprovalRequest.proposed_action["idea_id"].astext,
                       ApprovalRequest.proposed_action["change_request"].astext)
                .where(ApprovalRequest.type == first_build.KIND,
                       ApprovalRequest.proposed_action["change_request"].astext.is_not(None))):
            started[idea_id].add(key)
        projects = {project.id: project for project in await db.scalars(
            select(Project).where(Project.id.in_(ids), Project.deleted_at.is_(None)))}
        for cr in await db.scalars(select(ChangeRequest).where(ChangeRequest.project_id.in_(ids))
                                   .order_by(ChangeRequest.project_id, ChangeRequest.number)):
            builds[cr.project_id].append(cr)
        for task in await db.scalars(select(Task).where(Task.project_id.in_(
                [idea.promoted_to_project_id for idea in ideas
                 if first_build.KIND in requests.get(str(idea.id), {}) and idea.promoted_to_project_id]))):
            tasks[task.project_id][task.apex_task_id] = task
    return {idea.id: Known(requests.get(str(idea.id), {}), projects.get(idea.promoted_to_project_id),
                           tuple(builds.get(idea.promoted_to_project_id, ())),
                           frozenset(started.get(str(idea.id), ())),
                           tasks.get(idea.promoted_to_project_id, {})) for idea in ideas}


async def standings(db: AsyncSession, ideas: list[Idea]) -> list[tuple[Idea, Standing]]:
    """Those that wait for Hunter first, then those APEX works on, then the rest; the furthest along first
    among them, and the newest of those."""
    known = await all_known(db, ideas)
    found = [(idea, standing(idea, known[idea.id])) for idea in ideas]

    def order(one: tuple[Idea, Standing]):
        idea, now = one
        created: datetime | None = idea.created_at
        return ((YOU, APEX, None).index(now.waits_for), -STAGES.index(now.stage),
                -(created.timestamp() if created else 0), str(idea.id))
    return sorted(found, key=order)
