"""The Workflow page: every job on its way from an idea to live, where it is, and whose turn it is.

    idea -> spec -> your OK -> build -> review -> live

A job is an idea (src/idea_gates.py says where it stands), or a change request for Forge. An idea's first
build is a change request too: the two are one job here, under the idea's title. Nothing is kept for this
page, and it changes nothing: each part is read from what the steps themselves keep.

Two things APEX has no record of, so the page never claims them:

- what a pull request's reviewers said. It knows the state of GitHub's checks (Sentinel's GitHub ingestor,
  every 30 minutes) and whether the pull request is still open;
- when something went live. What it can see is which version runs: for APEX the commit in its own folder,
  for a project on Railway or Render the commit the service names. A job is live once its pull request is in
  the history of that commit. Where that can't be read, the page says so.
"""
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src import approval_rules as rules
from src import approvals, gpu_broker, idea_gates
from src.api.routers.integrations import feed_from_row, github_status
from src.db.models import ApprovalRequest, ChangeRequest, Idea, Project, RepoActivity, ServiceRead, not_parked
from src.forge_rules import PUBLIC_REPOS
from src.github_ingest import repo_name
from src.scribe.handoff import GitFailed, _git as git, one_line
from src.service_ingest import railway, render

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Stage:
    id: str
    name: str
    about: str


STAGES = (
    Stage("idea", "Idea", "Logged, and its questions"),
    Stage("spec", "Spec", "The local model drafts it"),
    Stage("approval", "Your OK", "The spec, the repo and the first build"),
    Stage("build", "Build", "Forge writes the code"),
    Stage("review", "Review", "The pull request, until you merge it"),
    Stage("live", "Live", "Merged, and running or not yet"),
)

# What a job waits for, in the order a stage lists them
APPROVAL = "approval"  # his approval, or his merge
TROUBLE = "trouble"    # something failed
MOVING = "moving"      # worked on now
WAITING = "waiting"    # APEX's turn, and not begun
YOURS = "yours"        # his move, with nothing to approve yet
LIVE = "live"          # seen in the version that runs
MERGED = "merged"      # done, and APEX can't see more
STATES = (APPROVAL, TROUBLE, MOVING, WAITING, YOURS, LIVE, MERGED)

DAYS = 14          # how long a merged or failed change request stays on the page
MAX_REQUESTS = 300
TITLE_CHARS = 140
WHY_CHARS = 160


@dataclass
class Job:
    id: str
    ref: str                       # APX-12, or the idea's short reference
    title: str
    stage: str
    state: str
    now: str
    kind: str = "request"          # or idea
    project: str | None = None     # its key
    next: str | None = None        # what he can send Austin
    request: str | None = None     # the approval request that waits for him, e.g. A-12
    url: str | None = None         # the pull request
    changed_at: datetime | None = None


# ── Which version runs ────────────────────────────────────────────

ROOT = Path(__file__).resolve().parents[1]  # APEX's own folder: apex-deploy updates it, and it is what runs
MAX_LOG = 3000
GIT_SECONDS = 5
KEEP_SECONDS = 60
HOSTS = ("railway", "render")
_DEPLOY = re.compile(r"\S+ ([0-9a-f]{7,40})(?: (.*))?", re.DOTALL)  # a service's deploy: status, commit, message
_kept: dict[tuple[Path, str], tuple[float, "History | None"]] = {}


@dataclass(frozen=True)
class History:
    """One version of a repo: the pull requests in it, those a later one took back, and the commits of its main
    branch, each with its time and its pull request. A rebase merge, or a push to main, names none."""
    numbers: frozenset[int]
    reverted: frozenset[int]
    main: tuple[tuple[datetime, int | None], ...]

    def named_since(self, at: datetime) -> bool:
        """Whether every commit on main since then is here and names its pull request, so one not found isn't
        in it. Only what was read can say so: it has to reach back past that time."""
        return self.main[-1][0] < at and all(
            number is not None for when, number in self.main if when >= at)


def pull_number(subject: str) -> int | None:
    """The pull request a commit on the main branch brought in, by what GitHub calls it."""
    found = re.match(r"Merge pull request #(\d+) ", subject) or re.search(r"\(#(\d+)\)$", subject.rstrip())
    return int(found[1]) if found else None


def taken_back(subject: str) -> int | None:
    """The pull request that the one of this commit reverts, as GitHub's Revert button names it."""
    found = re.match(r"Merge pull request #\d+ from \S+/revert-(\d+)-", subject) or re.match(
        r'Revert ".*\(#(\d+)\)"', subject)
    return int(found[1]) if found else None


async def pulls_in(folder: Path, commit: str) -> History | None:
    """What the version of the repo in this folder has. None: the folder doesn't say."""
    key = (folder, commit)
    kept = _kept.get(key)
    if kept and time.monotonic() - kept[0] < KEEP_SECONDS:
        return kept[1]
    try:
        log = await git(folder, "log", "--no-show-signature", f"-n{MAX_LOG}", "--format=%H%x1f%P%x1f%ct%x1f%s",
                        commit, "--", timeout=GIT_SECONDS)
    except (GitFailed, OSError) as e:
        logger.warning("Workflow: the history in %s can't be read (%s)", folder, type(e).__name__)
        log = None
    lines = [line.split("\x1f", 3) for line in (log or "").split("\n") if line]
    found = None
    if lines:
        seen = {sha: (parents.split(), datetime.fromtimestamp(int(when), timezone.utc), pull_number(subject))
                for sha, parents, when, subject in lines}
        main, at = [], lines[0][0]
        while at in seen:
            parents, when, number = seen[at]
            main.append((when, number))
            at = parents[0] if parents else None
        backs = [(pull_number(line[3]), back) for line in lines if (back := taken_back(line[3])) is not None]
        again = {back for _, back in backs}  # a revert among them was itself taken back
        gone = frozenset(back for by, back in backs if by not in again)
        found = History(frozenset(n for _, _, n in seen.values() if n is not None), gone, tuple(main))
    if len(_kept) > 200:
        _kept.clear()
    _kept[key] = time.monotonic(), found
    return found


IN, OUT, REVERTED = "in", "out", "reverted"


async def _look_up(folder: Path, commit: str, cr: ChangeRequest, project: Project) -> str | None:
    """Whether that version has the merged request: IN, OUT, REVERTED, or None when its history can't tell."""
    there = await pulls_in(folder, commit)
    if there is None or cr.pr_number is None:
        return None
    if cr.pr_number in there.numbers:
        return REVERTED if cr.pr_number in there.reverted else IN
    if there.named_since(cr.created_at):  # it was merged after that
        return OUT
    newest = await pulls_in(folder, f"refs/remotes/origin/{project.primary_branch or 'main'}")
    return OUT if newest and cr.pr_number in newest.numbers else None


async def _left_from(folder: Path) -> str | None:
    """While a deploy is at work, or stopped halfway: the version from before it, which
    infra/pc/apex-deploy notes until all is done. Empty: the note can't be read."""
    try:
        path = await git(folder, "rev-parse", "--git-path", "apex-deploy-unfinished", timeout=GIT_SECONDS)
        note = folder / (path or "").strip()
        if not path or not note.exists():
            return None
        found = note.read_text(errors="replace").strip()
    except FileNotFoundError:  # it just ended
        return None
    except (GitFailed, OSError):
        return ""
    return found if re.fullmatch(r"[0-9a-f]{40}", found) else ""


def is_apex(project: Project) -> bool:
    name = repo_name(project.github_repo)
    return bool(name) and name.lower() == (repo_name(PUBLIC_REPOS["APX"]) or "").lower()


async def _merged(cr: ChangeRequest, project: Project, hosts: list[ServiceRead], now: datetime) -> tuple[str, str]:
    """(state, words) for a merged request: whether it runs yet, as far as APEX can see."""
    back = MERGED, "Merged, and reverted since."
    if is_apex(project):
        there = await _look_up(ROOT, "HEAD", cr, project)
        if there is None:
            return MERGED, "Merged. APEX can’t tell whether it is deployed."
        if there == REVERTED:
            return back
        if there == OUT:
            return YOURS, f"Merged, not deployed yet. “deploy {project.key}” puts it live."
        before = await _left_from(ROOT)
        if before is not None and not (before and await _look_up(ROOT, before, cr, project) == IN):
            return WAITING, "Merged. The deploy that brings it isn’t finished."
        return LIVE, "Live: it is in the version that runs on this PC."
    if not hosts:
        return MERGED, "Merged. APEX has no record of this project’s deploys."
    folder = Path(project.local_path).expanduser() if project.local_path else None

    async def has(feed, label: str) -> str | None:
        """What is known of one of the service's deploys."""
        fact = next((f for f in feed.facts if f.label == label), None)
        found = _DEPLOY.fullmatch(fact.value) if fact else None
        if not found or cr.pr_number is None:
            return None
        if pull_number(found[2] or "") == cr.pr_number:
            return IN
        return await _look_up(folder, found[1], cr, project) if folder and folder.is_dir() else None

    runs, ran, older, failed = [], [], [], []
    for row in hosts:
        feed = feed_from_row(row, now)
        name = f"{feed.name} on {feed.source_name}" if len(hosts) > 1 and feed.name else feed.source_name
        there = await has(feed, "Live")
        if there == REVERTED:
            return back
        if there == IN:
            (runs if feed.state == "ok" else ran).append(name)  # a read that failed keeps the last good one
        elif feed.state == "ok":
            # Only a deploy that had it: one that failed before the merge, or after, says nothing about it
            if feed.status in railway.FAILED | render.FAILED and await has(feed, "Latest") == IN:
                failed.append(name)
            elif there == OUT:
                older.append(name)
    if failed:
        return TROUBLE, f"Merged, and the newest deploy of {' and '.join(failed)} failed."
    if runs:
        rest = f" {' and '.join(older)} ran an older version when APEX last looked." if older else ""
        return LIVE, f"Live: {' and '.join(runs)} {'runs' if len(runs) == 1 else 'run'} it.{rest}"
    if ran:
        return MERGED, f"Merged. {' and '.join(ran)} ran it, but APEX couldn’t look again lately."
    if older:
        return WAITING, f"Merged. {' and '.join(older)} ran an older version when APEX last looked."
    return MERGED, "Merged. APEX can’t tell whether the version that runs has it."


# ── A change request ──────────────────────────────────────────────

MODELS = {"claude": "Claude", "nemotron": "Nemotron", "local": "the local model", "grok": "Grok"}


@dataclass
class Known:
    """What the change requests' words go by, besides the requests themselves."""
    now: datetime
    paused: bool = False
    repos: dict = field(default_factory=dict)  # project id -> RepoActivity
    hosts: dict = field(default_factory=dict)  # project id -> [ServiceRead]


def _review(cr: ChangeRequest, project: Project, known: Known) -> tuple[str, str]:
    github = github_status(project, known.repos.get(project.id), known.now)
    fresh = github.state == "ok" and (cr.pr_url or "").lower().startswith(f"{github.url}/pull/".lower())
    pull = next((p for p in github.open_prs if p.number == cr.pr_number), None) if fresh else None
    if (fresh and pull is None and cr.pr_number is not None and github.ok_at > cr.updated_at
            and github.open_pr_count == len(github.open_prs) and not github.open_pr_count_capped):
        return WAITING, "Its pull request isn’t open any more. Forge hasn’t taken note of that yet."
    checks = pull.ci if pull else None
    if checks == "failure":
        return TROUBLE, "GitHub’s checks failed on its pull request."
    if checks == "pending":
        return WAITING, "GitHub’s checks still ran on its pull request when APEX last looked."
    passed = " passed GitHub’s checks and" if checks == "success" else ""
    if cr.status == "approved":
        return APPROVAL, f"You approved it. Its pull request{passed} waits for your merge."
    some = " Only some of GitHub’s checks were read." if checks == "partial" else ""
    return APPROVAL, f"Its pull request{passed} waits for you.{some}"


async def _place(cr: ChangeRequest, project: Project, known: Known) -> tuple[str, str, str]:
    """(stage, state, words) of a change request."""
    if cr.status == "merged":
        return "live", *await _merged(cr, project, known.hosts.get(project.id, []), known.now)
    if cr.status in ("review", "approved"):
        return "review", *_review(cr, project, known)
    if cr.status == "failed":
        why = one_line(cr.error, WHY_CHARS)
        return ("review" if cr.pr_url else "build"), TROUBLE, f"Failed: {why}" if why else "Failed."
    if cr.status == "building":
        return "build", MOVING, f"Forge builds it with {MODELS.get(cr.model, cr.model)}."
    if known.paused:
        return "build", WAITING, "Waits for Forge, which starts nothing while APEX is paused."
    return "build", WAITING, "Is being planned." if cr.status == "planning" else "Waits for Forge."


async def _of_request(cr: ChangeRequest, project: Project, known: Known) -> Job:
    stage, state, now = await _place(cr, project, known)
    return Job(id=f"request:{cr.id}", ref=cr.key, title=one_line(cr.text, TITLE_CHARS), stage=stage, state=state,
               now=now, project=project.key, url=cr.pr_url, changed_at=cr.finished_at or cr.updated_at)


# ── An idea ───────────────────────────────────────────────────────

def _of_idea(idea: Idea, at: idea_gates.Standing, paused: bool, held: bool, failed: bool) -> Job:
    """An idea that Forge has no build for. The gates he opens between its spec and the build are all in
    one stage. held: the local model waits for the graphics card. failed: its last build did, lately."""
    # A spec that is there waits for him to read it: that is an approval too, without a request
    to_read = at.stage == "spec" and at.waits_for == idea_gates.YOU and not at.request
    stage = at.stage if at.stage == "spec" and not to_read else "idea" if at.stage in ("idea", "asked") else "approval"
    if at.waits_for == idea_gates.APEX:
        by_model = stage in ("idea", "spec")
        # A paused APEX still reads new ideas; what he approved waits for /resume
        state = WAITING if (held and by_model) or (paused and stage != "idea") else MOVING
    else:
        state = APPROVAL if at.request or to_read else YOURS
    if failed and idea_gates.START in at.can:  # until he asks for it again
        stage, state = "build", TROUBLE
    return Job(id=f"idea:{idea.id}", ref=idea_gates.ref(idea.id), title=one_line(idea.title, TITLE_CHARS),
               kind="idea", stage=stage, state=state, now=at.now, next=at.next, request=at.request,
               changed_at=idea.updated_at or idea.created_at)


# ── All of them ───────────────────────────────────────────────────

async def _others_waiting(db: AsyncSession, shown: set[str], now: datetime) -> int:
    """The approval requests that wait for him and belong to no job here."""
    numbers = await db.scalars(select(ApprovalRequest.number).where(
        ApprovalRequest.status.in_(tuple(rules.OPEN)), ApprovalRequest.level != "L1",
        or_(ApprovalRequest.expires_at.is_(None), ApprovalRequest.expires_at > now)))
    return sum(1 for number in numbers if rules.key(number) not in shown)


async def _requests(db: AsyncSession, now: datetime, *which) -> dict[str, tuple[ChangeRequest, Project]]:
    """The change requests under way, and those merged or failed lately, without the hidden ones."""
    over = ChangeRequest.status.in_(("merged", "failed"))
    ended = func.coalesce(ChangeRequest.finished_at, ChangeRequest.updated_at)
    return {cr.key: (cr, project) for cr, project in await db.execute(
        select(ChangeRequest, Project).join(Project, Project.id == ChangeRequest.project_id)
        .where(Project.deleted_at.is_(None), not_parked(), ChangeRequest.hidden_at.is_(None), *which,
               or_(ChangeRequest.status.not_in(("merged", "failed", "rejected", "cancelled")),
                   and_(over, ended >= now - timedelta(days=DAYS))))
        # Those under way first: the limit never leaves one out for the sake of one that is over
        .order_by(over, ChangeRequest.created_at.desc(), ChangeRequest.number.desc()).limit(MAX_REQUESTS))}


async def build(db: AsyncSession) -> dict:
    """Everything the page shows, for GET /api/workflow."""
    now = datetime.now(timezone.utc)
    requests = await _requests(db, now)
    ideas = list(await db.scalars(select(Idea).where(Idea.deleted_at.is_(None))))
    standings = await idea_gates.standings(db, ideas)
    # One queued between the two reads, so that its idea is not left out
    if late := {at.build for _, at in standings if at.build} - requests.keys():
        requests |= await _requests(db, now, ChangeRequest.key.in_(late))
    hold = await gpu_broker.get_broker().hold()
    known = Known(now=now, paused=await approvals.is_paused(db))
    ids = {project.id for _, project in requests.values()}
    if ids:
        known.repos = {row.project_id: row for row in await db.scalars(
            select(RepoActivity).where(RepoActivity.project_id.in_(ids)))}
        for row in await db.scalars(select(ServiceRead).where(
                ServiceRead.project_id.in_(ids), ServiceRead.source.in_(HOSTS))
                .order_by(ServiceRead.source, ServiceRead.target)):
            known.hosts.setdefault(row.project_id, []).append(row)

    jobs, backlog, claimed = [], 0, set()
    for idea, at in standings:
        if at.stage == "backlog" or (at.stage == "closed" and not at.build):
            backlog += at.stage == "backlog"
            continue
        claimed |= {at.build, *at.lost}
        if not at.build:
            last = requests.get(at.lost[-1]) if at.lost else None
            failed = last is not None and last[0].status == "failed"
            jobs.append(_of_idea(idea, at, known.paused, hold is not None, failed))
        elif at.build in requests:  # else it is hidden, or was merged too long ago
            cr, project = requests[at.build]
            job = await _of_request(cr, project, known)
            job.id, job.kind, job.title = f"idea:{idea.id}", "idea", one_line(idea.title, TITLE_CHARS)
            jobs.append(job)
    for key, (cr, project) in requests.items():
        if key not in claimed:
            jobs.append(await _of_request(cr, project, known))
    jobs.sort(key=lambda job: (STATES.index(job.state), -(job.changed_at.timestamp() if job.changed_at else 0), job.id))

    # A game, or a PC that is shutting down: the page then moves nothing and asks rarely
    rest = hold is not None and (hold.level == gpu_broker.GAMING or hold.source == "ups")
    return {
        "days": DAYS, "paused": known.paused, "rest": hold.describe() if rest else None, "backlog": backlog,
        "other_approvals": await _others_waiting(db, {job.request for job in jobs if job.request}, now),
        "stages": [vars(stage) for stage in STAGES], "jobs": [vars(job) for job in jobs],
    }
