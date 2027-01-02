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
from src import approvals, gpu_broker, idea_gates, nexus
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
LOOK_SECONDS = 8  # for all of git's answers to one look: the page waits 15 seconds (LOAD_MS in lib/workflow.ts)
HOSTS = ("railway", "render")
_DEPLOY = re.compile(r"\S+ ([0-9a-f]{7,40})(?: (.*))?", re.DOTALL)  # a service's deploy: status, commit, message
_kept: dict[tuple[Path, str], "History"] = {}  # by the commit's full hash: what it has never changes


@dataclass(frozen=True)
class History:
    """One version of a repo: the pull requests in it, those a later one took back, and the commits of its main
    branch, each with its time and its pull request. A rebase merge, or a push to main, names none."""
    numbers: frozenset[int]
    reverted: frozenset[int]
    main: tuple[tuple[datetime, int | None], ...]

    def named_since(self, at: datetime) -> bool:
        """Whether every commit on main since then is here and names its pull request, so one not found isn't
        in it."""
        return self.reaches(at) and all(number is not None for when, number in self.main if when >= at)

    def reaches(self, at: datetime) -> bool:
        """Whether what was read goes back past that time. If not, what is missing may be further back."""
        return self.main[-1][0] < at


def pull_number(subject: str) -> int | None:
    """The pull request a commit on the main branch brought in, by what GitHub calls it."""
    found = re.match(r"Merge pull request #(\d+) ", subject) or re.search(r"\(#(\d+)\)$", subject.rstrip())
    return int(found[1]) if found else None


def undone(subject: str) -> tuple[int, bool] | None:
    """The pull request that a commit takes back (True), or puts back after that (False). GitHub's Revert button
    and git name it: Revert "...", Revert "Revert ..." and git's Reapply "..."."""
    if found := re.match(r"Merge pull request #\d+ from \S+/revert-(\d+)-", subject):
        return int(found[1]), True
    taken = True
    while found := re.fullmatch(r'(Revert|Reapply) "(.*)"(?: \(#\d+\))?', subject.rstrip()):
        kind, subject = found.groups()
        if (number := pull_number(subject)) is not None:
            return number, taken == (kind == "Revert")
        taken = taken == (kind == "Reapply")  # a revert of what the words inside did
    return None


class Repos:
    """The repos on this PC, for one look at the board. Git is asked everything once, however many jobs need
    it, and for LOOK_SECONDS in all: with a slow disk the page says less, and isn't late."""

    def __init__(self):
        self.until = time.monotonic() + LOOK_SECONDS
        self.said: dict[tuple, str | None] = {}

    async def ask(self, folder: Path, *arguments: str) -> str | None:
        """What git prints, or None: it says no, doesn't answer, or the time is up."""
        key = (folder, *arguments)
        if key not in self.said:
            try:
                left = self.until - time.monotonic()
                if left <= 0:
                    raise GitFailed("no time left")
                self.said[key] = await git(folder, *arguments, timeout=min(left, GIT_SECONDS))
            except (GitFailed, OSError) as e:
                logger.warning("Workflow: git %s in %s failed (%s)", arguments[0], folder, type(e).__name__)
                self.said[key] = None
        return self.said[key]

    async def pulls_in(self, folder: Path, commit: str) -> History | None:
        """What the version of the repo in this folder has. None: the folder doesn't say."""
        sha = (await self.ask(folder, "rev-parse", "--verify", "--quiet", commit + "^{commit}") or "").strip()
        if not sha:
            return None
        if (folder, sha) in _kept:
            return _kept[folder, sha]
        # Newest first, and never a commit before one that builds on it
        log = await self.ask(folder, "log", "--no-show-signature", "--date-order", f"-n{MAX_LOG}",
                             "--format=%H%x1f%P%x1f%ct%x1f%s", sha, "--")
        lines = [line.split("\x1f", 3) for line in (log or "").split("\n") if line]
        if not lines:
            return None
        seen = {one: (parents.split(), datetime.fromtimestamp(int(when), timezone.utc), subject)
                for one, parents, when, subject in lines}
        line, at = [], sha
        while at in seen:
            line.append(at)
            at = seen[at][0][0] if seen[at][0] else None
        # Which commit of the main branch brought each one in: the oldest that builds on it
        by: dict[str, int] = {}
        for place in reversed(range(len(line))):
            todo = [line[place]]
            while todo:
                if (one := todo.pop()) in seen and one not in by:
                    by[one] = place
                    todo += seen[one][0]
        # The newest word on a pull request counts, unless what says it was itself taken back
        gone: dict[int, bool] = {}
        for one in sorted(seen, key=by.__getitem__):
            subject = seen[one][2]
            if not any(gone.get(pull_number(text)) for text in (subject, seen[line[by[one]]][2])) and (
                    found := undone(subject)):
                gone.setdefault(*found)
        numbers = {one: pull_number(subject) for one, (_, _, subject) in seen.items()}
        found = History(frozenset(n for n in numbers.values() if n is not None),
                        frozenset(n for n, taken in gone.items() if taken),
                        tuple((seen[one][1], numbers[one]) for one in line))
        if len(_kept) >= 50:
            _kept.clear()
        _kept[folder, sha] = found
        return found


IN, OUT, REVERTED = "in", "out", "reverted"


async def _look_up(repos: Repos, folder: Path, commit: str, cr: ChangeRequest, project: Project) -> str | None:
    """Whether that version has the merged request: IN, OUT, REVERTED, or None when its history can't tell."""
    there = await repos.pulls_in(folder, commit)
    if there is None or cr.pr_number is None:
        return None
    if cr.pr_number in there.numbers:
        return REVERTED if cr.pr_number in there.reverted else IN
    if there.named_since(cr.created_at):  # it was merged after that
        return OUT
    if not there.reaches(cr.created_at):
        return None
    newest = await repos.pulls_in(folder, f"refs/remotes/origin/{project.primary_branch or 'main'}")
    return OUT if newest and cr.pr_number in newest.numbers else None


def _checkout(project: Project) -> Path | None:
    """The project's folder on this PC, if that is what its record names."""
    try:
        folder = Path(project.local_path or "").expanduser()
        return folder if folder.is_absolute() and folder.is_dir() else None
    except (OSError, RuntimeError, ValueError):  # no such user, a name that is too long, a folder that is shut
        return None


async def _noted(repos: Repos, folder: Path, name: str) -> list[str] | None:
    """The versions in a note that infra/pc/apex-deploy keeps in .git. Empty for one that can't be told.
    None: there is no such note."""
    path = (await repos.ask(folder, "rev-parse", "--git-path", name) or "").strip()
    if not path:
        return [""]
    try:
        noted = (folder / path).read_text(errors="replace").split()
    except FileNotFoundError:
        return None
    except OSError:
        return [""]
    return [one if re.fullmatch(r"[0-9a-f]{40}", one) else "" for one in noted or [""]]


def is_apex(project: Project) -> bool:
    name = repo_name(project.github_repo)
    return bool(name) and name.lower() == (repo_name(PUBLIC_REPOS["APX"]) or "").lower()


async def _merged(cr: ChangeRequest, project: Project, known: "Known") -> tuple[str, str]:
    """(state, words) for a merged request: whether it runs yet, as far as APEX can see."""
    repos, hosts = known.on_disk, known.hosts.get(project.id, [])
    back = MERGED, "Merged, and reverted since."
    if is_apex(project):
        there = await _look_up(repos, ROOT, "HEAD", cr, project)
        if there is None:
            return MERGED, "Merged. APEX can’t tell whether it is deployed."
        if there == REVERTED:
            return back
        if there == OUT:
            return YOURS, f"Merged, not deployed yet. “deploy {project.key}” puts it live."
        # While a deploy is at work, or stopped halfway, the services may run any version in its note, of which
        # the last is the one that it brings (an older apex-deploy notes only the one from before). Otherwise
        # they run what the last deploy left, whatever was pulled by hand since
        under_way = await _noted(repos, ROOT, "apex-deploy-unfinished")
        if under_way is not None:
            may_run = under_way[:-1] or under_way
        else:
            may_run = await _noted(repos, ROOT, "apex-deploy-done") or []
        had = {await _look_up(repos, ROOT, one, cr, project) if one else None for one in may_run}
        if had - {IN, None}:
            if under_way is not None:
                return WAITING, "Merged. The deploy that brings it isn’t finished."
            return YOURS, f"Merged and in APEX’s folder, but not deployed. “deploy {project.key}” puts it live."
        if None in had:
            return MERGED, "Merged. APEX can’t tell whether it is deployed."
        return LIVE, "Live: it is in the version that runs on this PC."
    if not hosts:
        return MERGED, "Merged. APEX has no record of this project’s deploys."
    folder = _checkout(project)

    async def has(feed, label: str) -> str | None:
        """What is known of one of the service's deploys."""
        fact = next((f for f in feed.facts if f.label == label), None)
        found = _DEPLOY.fullmatch(fact.value) if fact else None
        if not found or cr.pr_number is None:
            return None
        if pull_number(found[2] or "") == cr.pr_number:
            return IN
        return await _look_up(repos, folder, found[1], cr, project) if folder else None

    runs, ran, older, failed, rid, was_rid = [], [], [], [], [], []
    for row in hosts:
        feed = feed_from_row(row, known.now)
        name = f"{feed.name} on {feed.source_name}" if len(hosts) > 1 and feed.name else feed.source_name
        there = await has(feed, "Live")
        # A read that failed keeps what the last good one said
        if there == REVERTED:
            (rid if feed.state == "ok" else was_rid).append(name)
        elif there == IN:
            (runs if feed.state == "ok" else ran).append(name)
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
        rest += f" {' and '.join(rid)} ran one it was taken out of." if rid else ""
        return LIVE, f"Live: {' and '.join(runs)} {'runs' if len(runs) == 1 else 'run'} it.{rest}"
    if rid:
        return back
    if ran:
        return MERGED, f"Merged. {' and '.join(ran)} ran it, but APEX couldn’t look again lately."
    if older:
        return WAITING, f"Merged. {' and '.join(older)} ran an older version when APEX last looked."
    if was_rid:
        return MERGED, (f"Merged. {' and '.join(was_rid)} ran a version it was taken out of, but APEX couldn’t look "
                        "again lately.")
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
    on_disk: Repos = field(default_factory=Repos)


def _review(cr: ChangeRequest, project: Project, known: Known) -> tuple[str, str]:
    github = github_status(project, known.repos.get(project.id), known.now)
    fresh = github.state == "ok" and (cr.pr_url or "").lower().startswith(f"{github.url}/pull/".lower())
    pull = next((p for p in github.open_prs if p.number == cr.pr_number), None) if fresh else None
    if (fresh and pull is None and cr.pr_number is not None and github.ok_at > cr.updated_at
            and github.open_pr_count == len(github.open_prs) and not github.open_pr_count_capped):
        return WAITING, "Its pull request isn’t open any more. Forge hasn’t taken note of that yet."
    checks = pull.ci if pull else None
    # The ingestor ran out of time for this one and kept what it knew of the same commit
    earlier = " APEX has that from an earlier look." if pull and pull.ci_carried else ""
    if checks == "failure":
        return TROUBLE, f"GitHub’s checks failed on its pull request.{earlier}"
    if checks == "pending":
        return WAITING, f"GitHub’s checks still ran on its pull request when APEX last looked.{earlier}"
    passed = " passed GitHub’s checks and" if checks == "success" else ""
    some = " Only some of GitHub’s checks were read." if checks == "partial" else ""
    if not passed and not some:  # nothing is said of them
        earlier = ""
    if cr.status == "approved":
        return APPROVAL, f"You approved it. Its pull request{passed} waits for your merge.{some}{earlier}"
    return APPROVAL, f"Its pull request{passed} waits for you.{some}{earlier}"


async def _place(cr: ChangeRequest, project: Project, known: Known) -> tuple[str, str, str]:
    """(stage, state, words) of a change request."""
    if cr.status == "merged":
        return "live", *await _merged(cr, project, known)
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


async def _requests(db: AsyncSession, now: datetime, *which) -> tuple[dict[str, tuple[ChangeRequest, Project]], bool]:
    """The change requests under way, and those merged or failed lately, without the hidden ones. And whether
    there are more than MAX_REQUESTS, so that some are left out."""
    over = ChangeRequest.status.in_(("merged", "failed"))
    ended = func.coalesce(ChangeRequest.finished_at, ChangeRequest.updated_at)
    found = (await db.execute(
        select(ChangeRequest, Project).join(Project, Project.id == ChangeRequest.project_id)
        .where(Project.deleted_at.is_(None), not_parked(), ChangeRequest.hidden_at.is_(None), *which,
               or_(ChangeRequest.status.not_in(("merged", "failed", "rejected", "cancelled")),
                   and_(over, ended >= now - timedelta(days=DAYS))))
        # Those under way first: the limit never leaves one out for the sake of one that is over
        .order_by(over, ChangeRequest.created_at.desc(), ChangeRequest.number.desc()).limit(MAX_REQUESTS + 1))).all()
    return {cr.key: (cr, project) for cr, project in found[:MAX_REQUESTS]}, len(found) > MAX_REQUESTS


async def build(db: AsyncSession) -> dict:
    """Everything the page shows, for GET /api/workflow."""
    now = datetime.now(timezone.utc)
    requests, cut = await _requests(db, now)
    ideas = list(await db.scalars(select(Idea).where(Idea.deleted_at.is_(None))))
    standings = await idea_gates.standings(db, ideas)
    # One queued between the two reads, so that its idea is not left out
    if late := {at.build for _, at in standings if at.build} - requests.keys():
        requests |= (await _requests(db, now, ChangeRequest.key.in_(late)))[0]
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
        claimed |= {at.build, *at.lost}  # also of one that is set aside: they are no jobs of their own
        if at.stage == "backlog" or (at.stage == "closed" and not at.build):
            backlog += at.stage == "backlog"
            continue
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

    # A game, or a PC that is shutting down: where the map draws nothing, this page moves nothing and asks rarely
    pace = nexus.pace(hold, 0, None, None)
    return {
        "days": DAYS, "cut": cut, "paused": known.paused, "rest": pace.why if pace.level == "off" else None,
        "backlog": backlog,
        "other_approvals": await _others_waiting(db, {job.request for job in jobs if job.request}, now),
        "stages": [vars(stage) for stage in STAGES], "jobs": [vars(job) for job in jobs],
    }
