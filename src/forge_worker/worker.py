"""The Forge worker: takes queued change requests oldest first and builds them one at a time.

A change request goes queued -> building -> review (a PR is open) or failed (with the reason).
"""
import asyncio
import json
import logging
import os
import re
import stat
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from src.db.models import ChangeRequest, ControlState, Event, Handoff, ModelRun, Project
from src.events import emit
from src.forge_rules import FINISHED, PUBLIC_REPOS, can_transition, model_refusal
from src.forge_worker import grok, lite, pages
from src.forge_worker.runner import (ClaudeRun, CommandResult, child_env, redact, redact_command,
                                     run_claude, run_command, scrub)
from src.forge_worker.settings import WorkerSettings
from src.grok_rules import GROK_TRAILER, commits_by
from src.model_log import ON_A_PLAN, log_run

logger = logging.getLogger(__name__)

SOURCE = "forge_worker"
ACTOR = "forge-worker"
# Held while a job runs, so two workers never build at the same time
LOCK_KEY = 0x464F524745  # "FORGE"
LITE_MODEL = "nemotron"  # built by Forge Lite (see lite.py), not by Claude Code
GROK_MODEL = "grok"  # built by the Grok lane (see grok.py)
SUPPORTED_MODELS = frozenset({"claude", LITE_MODEL, GROK_MODEL})
GROK_TASK_TYPE = "forge.grok"  # in model_runs
GROK_STARTED = "forge.grok_started"  # in events
# Grok's own figure for the allowance does not move right after a job: in the trial's seven jobs it
# read the same just before and just after each one
ALLOWANCE_SETTLES_SECONDS = 600
MAX_ERROR_LENGTH = 4000
MAX_CLAUDE_MD_LENGTH = 50_000
# The only MCP configuration Claude gets: no servers
EMPTY_MCP_CONFIG = '{"mcpServers":{}}'
# The first Claude Code with --permission-prompts none
MIN_CLAUDE_VERSION = (2, 1, 259)
# Under the worktree root: one file per worktree the worker made, so it removes only its own
OWNERS_DIR = ".owners"
# Claude only edits files: the worker itself commits, pushes and opens the PR. These are added
# to the deny rules of every run.
WORKER_ONLY_DENY = ("Bash(git commit:*)", "Bash(git push:*)", "Bash(gh pr:*)")
# A refused Bash command is excused only if it is plain && between publication commands the
# worker runs itself, e.g. git add -A && git commit -m x && git push -u origin forge/APX-1.
# Any other shell syntax (& ; | $( ` < > or a newline) could hide another command.
PUBLICATION_COMMAND = re.compile(r"^(git\s+(add|commit|push)|gh\s+pr)(\s|$)")
SHELL_SYNTAX = re.compile(r"[&;|<>`\n]|\$\(")
# The first line git ls-remote --symref origin HEAD prints: origin's default branch
REMOTE_HEAD = re.compile(r"^ref:\s+refs/heads/(\S+)\s+HEAD$", re.MULTILINE)
MAX_REFUSED_LISTED = 30  # in the PR body
MAX_REFUSED_NOTED = 5  # in a failure reason
MAX_INSTALL_PROBLEM = 300  # characters of each npm ci failure in the PR body
# How deep below the worktree the worker looks for package-lock.json
NPM_SEARCH_DEPTH = 3
# Never committed or pushed by the worker: it fails the request instead
DO_NOT_COMMIT = re.compile(r"(^|/)(\.env(\.(?!example$|sample$|template$)[^/]*)?|[^/]*\.(pem|key|p12|pfx)"
                         r"|id_(rsa|dsa|ecdsa|ed25519)(\.pub)?|credentials[^/]*|\.netrc|\.pgpass)$")
PR_URL = re.compile(r"https://[^\s/@]+/[^\s@]+/pull/(\d+)")
MARKDOWN_LEAD = re.compile(r"^(#+\s+|[-*+>]\s+|\d+[.)]\s+)+")
MARKDOWN_INLINE = re.compile(r"\*\*|__|`")
CO_AUTHOR = "Co-Authored-By: Claude <noreply@anthropic.com>"
LITE_CO_AUTHOR = "Assisted-by: NVIDIA Nemotron (OpenCode)"
# Requests whose PR may still be open, and what a finished PR makes of them
PR_OPEN_STATUSES = ("review", "approved")
# git branch -D's report of the commit it deleted: "Deleted branch forge/APX-1 (was 1a2b3c4)."
DELETED_WAS = re.compile(r"\(was ([0-9a-f]{4,})\)")
# Final statuses a request can reach before any PR was opened (cancelled mid-build, or cancelled
# or rejected after a failed attempt was queued again): nothing will ever clean up after them
ENDED_WITHOUT_PR = ("cancelled", "rejected")
PR_OUTCOMES = {"MERGED": "merged", "CLOSED": "cancelled"}
# A tracked PR's URL, strictly: its parts go into a query. The number without leading zeros and
# at most 9 digits: one that GraphQL cannot read would fail the whole query
TRACKED_PR = re.compile(r"https://([\w.-]+)/([\w.-]+)/([\w.-]+)/pull/0*([1-9][0-9]{0,8})")
PRS_PER_QUERY = 50
# ssh://git@host/path, or git's short form git@host:path, also without a user (host:path, where
# host can be an alias from ~/.ssh/config): a colon before any slash, and no scheme://
SSH_REMOTE = re.compile(r"(?im)^(?:(?:\w+\+)?ssh(?:\+\w+)?://|(?![\w+.-]+://)[^/\s]+:)")
# A line of a Git LFS pointer file, which stands in for the real content
LFS_POINTER = r"^oid sha256:[0-9a-f]{64}$"
PR_CHECK_TIMEOUT_SECONDS = 60
MAX_TITLE_SUMMARY = 72


@dataclass
class Job:
    id: uuid.UUID
    key: str  # e.g. APX-12
    text: str
    model: str
    status: str  # building, or failed if it could not start
    project_id: uuid.UUID
    project_key: str
    local_path: str | None
    base_branch: str
    branch: str
    worktree: Path
    handoff: dict | None
    # From an earlier attempt at this request, if it was queued again after failing
    previous_pr: str | None = None
    # (folder, what went wrong) for each npm ci that failed; listed in the PR body
    install_problems: list[tuple[str, str]] = field(default_factory=list)
    # This attempt made the worktree (git worktree add worked), so what is uncommitted in it is
    # this build's alone
    worktree_made: bool = False
    pr_url: str | None = None  # set once this attempt opened its PR and the request is in review

    @property
    def lite(self) -> bool:
        return self.model == LITE_MODEL

    @property
    def grok(self) -> bool:
        return self.model == GROK_MODEL

    @property
    def builder(self) -> str:
        return "Forge Lite" if self.lite else "Grok" if self.grok else "Claude Code"

    def payload(self, **extra) -> dict:
        return {"change_request_id": str(self.id), "key": self.key, **extra}


@dataclass
class AllowanceDue:
    """A Grok job whose use of the allowance is still to be read."""
    job: Job
    program: str
    before: grok.Allowance
    began: datetime
    at: float  # time.monotonic()


class Worker:
    def __init__(self, settings: WorkerSettings, engine: AsyncEngine):
        self.settings = settings
        self.engine = engine
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        self.recovered = False
        self.paused = False  # whether the last claim found APEX paused (/pause), to log changes once
        self.cleanup_problems: dict[str, str] = {}  # key -> why its cleanup last failed
        self.cleanup_retry_at: dict[str, float] = {}  # key -> time.monotonic() to try again
        self.allowance_due: AllowanceDue | None = None  # the last Grok job's use, still to be read

    # ── The loop ──────────────────────────────────────────────────

    async def claude_problem(self) -> str | None:
        """Why the configured Claude Code cannot be used, or None. Checked before starting."""
        try:
            result = await run_command([self.settings.claude_bin, "--version"], str(Path.home()),
                                       self.settings.command_timeout_seconds)
        except OSError as e:  # not found, not executable
            return f"could not run {self.settings.claude_bin}: {e}"
        if not result.ok:
            return f"{self.settings.claude_bin} --version failed: {result.message()}"
        found = re.search(r"(\d+)\.(\d+)\.(\d+)", result.out)
        need = ".".join(map(str, MIN_CLAUDE_VERSION))
        if not found:
            return f"could not read a version from {self.settings.claude_bin} --version: {scrub(result.out.strip())[:200]!r}"
        if tuple(map(int, found.groups())) < MIN_CLAUDE_VERSION:
            return (f"Claude Code {found.group(0)} is too old: the worker needs {need} or newer "
                    "(for --permission-prompts none)")
        return None

    async def git_identity_problem(self) -> str | None:
        """Why the worker could not commit as the user it runs as, or None."""
        for key in ("user.name", "user.email"):
            try:
                result = await run_command([self.settings.git_bin, "config", "--get", key],
                                           str(Path.home()), self.settings.command_timeout_seconds)
            except OSError as e:
                return f"could not run {self.settings.git_bin}: {e}"
            if not result.ok or not result.out.strip():
                return (f"git has no {key} for the user the worker runs as, so it cannot commit; "
                        f"set it with git config --global {key}")
        return None

    async def github_login_problem(self) -> str | None:
        """Why the worker's own GitHub login cannot be used, or None. Only whether gh has a token
        for it here (it may be in a keyring a service cannot read); the token itself is dropped.
        Not whether GitHub takes it: without a network at start, the worker would stop for good."""
        folder = self.settings.gh_config_dir
        if folder is None:
            return None
        try:
            found = await run_command([self.settings.gh_bin, "auth", "token"], str(Path.home()),
                                      self.settings.command_timeout_seconds, gh_config=folder)
        except OSError as e:
            return f"could not run {self.settings.gh_bin}: {e}"
        if not found.ok:
            return (f"no gh login in {folder}; make one with "
                    f"GH_CONFIG_DIR={folder} gh auth login --insecure-storage")
        return None

    @property
    def no_login(self) -> Path | None:
        """For what should not act on GitHub (Claude, npm, hooks on a commit): a gh config folder
        that can never exist, so no login. None without gh_config_dir: the user's own, as ever."""
        return Path("/dev/null/no-gh-login") if self.settings.gh_config_dir else None

    async def run_forever(self) -> None:
        logger.info("Forge worker started: max %d turns, %g minute timeout",
                    self.settings.max_turns, self.settings.timeout_minutes)
        while True:
            try:
                busy = await self.run_once()
            except Exception:
                logger.exception("Forge worker poll failed")
                busy = False
            if not busy:
                await asyncio.sleep(self.settings.poll_seconds)

    async def run_once(self) -> bool:
        """Builds the oldest queued change request, if no other worker is building. True if it did."""
        async with self.engine.connect() as conn:
            locked = (await conn.execute(text("select pg_try_advisory_lock(:k)"),
                                         {"k": LOCK_KEY})).scalar()
            await conn.commit()  # the lock belongs to the session, not the transaction
            if not locked:
                return False
            try:
                if not self.recovered:
                    await self.recover()
                    self.recovered = True
                try:
                    await self.sync_reviews()
                except Exception as e:  # a GitHub or database hiccup must not stop building
                    logger.warning("Forge worker could not check PRs in review: %s",
                                   type(e).__name__)
                try:
                    await self.clean_up_ended_without_pr()
                except Exception as e:  # nor must a cleanup that went wrong
                    logger.warning("Forge worker could not clean up after cancelled requests: %s",
                                   type(e).__name__)
                try:
                    await self.read_allowance_used()
                except Exception as e:  # nor a figure that is only for the trial's count
                    logger.warning("Forge worker could not read what a Grok job used: %s", type(e).__name__)
                job = await self.claim()
                if job is None:
                    return False
                if job.status == "building":
                    try:
                        await self.build(job)
                    except Exception:
                        # build() raises only when it could not record the outcome either (e.g.
                        # the database was away): the request is left building, so recover()
                        # runs again, under this lock, before the next claim
                        self.recovered = False
                        raise
                    # Forge Lite and the Grok lane install no packages, so their site can't be built
                    if job.pr_url and self.settings.look_browser and not (job.lite or job.grok):
                        await self.picture_pages(job)
                return True
            finally:
                await conn.execute(text("select pg_advisory_unlock(:k)"), {"k": LOCK_KEY})
                await conn.commit()

    # ── PRs in review ─────────────────────────────────────────────

    async def sync_reviews(self) -> None:
        """Requests whose PR was merged become merged, and those whose PR was closed without
        merging become cancelled. Either way the worker's own worktree and branch go; a cleanup
        that could not finish is tried again on later polls while the ownership record lasts.

        One gh call per project (up to PRS_PER_QUERY requests), not one per PR: GitHub's rate
        limit, and the queue waits for this."""
        owned = self.cleanups_due()
        async with self.sessions() as session:
            rows = (await session.execute(
                select(ChangeRequest, Project)
                .join(Project, Project.id == ChangeRequest.project_id)
                .where(ChangeRequest.pr_url.is_not(None),
                       ChangeRequest.status.in_(PR_OPEN_STATUSES)
                       | (ChangeRequest.status.in_(tuple(PR_OUTCOMES.values()))
                          & ChangeRequest.key.in_(owned)))
                .order_by(ChangeRequest.created_at))).all()
        by_project: dict = {}
        for cr, project in rows:
            by_project.setdefault(project.id, (project, []))[1].append(cr)
        for project, crs in by_project.values():
            prs, failed = await self.tracked_prs(project, [cr.pr_url for cr in crs])
            for problem in dict.fromkeys(failed.values()):
                logger.warning("Forge: could not check the PRs of %s (%s): %s", project.key,
                               ", ".join(cr.key for cr in crs if failed.get(cr.pr_url) == problem),
                               redact(problem))
            for cr in crs:
                state, head = prs.get(cr.pr_url, ("", ""))
                if state not in PR_OUTCOMES:
                    continue  # still open, not checked, or GitHub has no such PR
                job = self.ended_job(cr, project)
                if cr.status in PR_OPEN_STATUSES and not await self.close(job, cr.pr_url,
                                                                          PR_OUTCOMES[state]):
                    continue
                await self.clean_up(job, head)

    async def clean_up_ended_without_pr(self) -> None:
        """Requests that ended cancelled or rejected with no PR: the worker's worktree and branch
        go, but never a commit that is not on origin/<base>. Uncommitted changes are discarded
        only if the worker saw the request end during that attempt's build (discard_changes in
        the ownership record); a dirty worktree kept from a failed attempt stays. No gh call:
        there is no PR to ask about."""
        owned = self.cleanups_due()
        if not owned:
            return
        async with self.sessions() as session:
            rows = (await session.execute(
                select(ChangeRequest, Project)
                .join(Project, Project.id == ChangeRequest.project_id)
                .where(ChangeRequest.pr_url.is_(None),
                       ChangeRequest.status.in_(ENDED_WITHOUT_PR),
                       ChangeRequest.key.in_(owned))
                .order_by(ChangeRequest.created_at))).all()
        for cr, project in rows:
            await self.clean_up(self.ended_job(cr, project), None)

    def ended_job(self, cr: ChangeRequest, project: Project) -> Job:
        """A Job for cleaning up after a request that is no longer being built."""
        return Job(id=cr.id, key=cr.key, text="", model=cr.model, status=cr.status,
                   project_id=project.id, project_key=project.key, local_path=project.local_path,
                   base_branch=project.primary_branch or "main", branch=f"forge/{cr.key}",
                   worktree=self.settings.worktree_root / cr.key, handoff=None)

    async def tracked_prs(self, project, urls: list[str]) -> tuple[dict[str, tuple[str, str]],
                                                                   dict[str, str]]:
        """These PRs of the project as {url: (state, head commit)}, and {url: why} for those gh
        could not say. Asked for by number, so an old one is found however many came after it. One
        that GitHub does not have, or whose URL is not a PR's, is in neither."""
        local = str(Path(project.local_path).expanduser()) if project.local_path else None
        if not local or not (Path(local) / ".git").exists():
            return {}, dict.fromkeys(urls, "no local git checkout (local_path) to ask gh from")
        by_repo: dict[tuple, dict[str, list[str]]] = {}
        for url in urls:
            if found := TRACKED_PR.fullmatch(url):
                by_repo.setdefault(found.groups()[:3], {}).setdefault(found.group(4), []).append(url)
        prs: dict[str, tuple[str, str]] = {}
        failed: dict[str, str] = {}
        for (host, owner, name), numbers in by_repo.items():
            wanted = list(numbers)
            for start in range(0, len(wanted), PRS_PER_QUERY):
                batch = wanted[start:start + PRS_PER_QUERY]
                fields = " ".join(f"p{n}: pullRequest(number: {n}) {{ state headRefOid }}"
                                  for n in batch)
                try:
                    result = await run_command(
                        [self.settings.gh_bin, "api", "graphql", "--hostname", host,
                         "-f", f"owner={owner}", "-f", f"name={name}", "-f",
                         "query=query($owner: String!, $name: String!) "
                         f"{{ repository(owner: $owner, name: $name) {{ {fields} }} }}"],
                        local, min(self.settings.command_timeout_seconds, PR_CHECK_TIMEOUT_SECONDS),
                        gh_config=self.settings.gh_config_dir)
                except OSError as e:  # gh or the checkout is gone: other projects are still checked
                    failed.update({url: f"could not run gh: {e}" for n in batch for url in numbers[n]})
                    continue
                # gh fails if any one PR is missing, but its answer still has the others
                try:
                    answer = json.loads(result.out)["data"]["repository"]
                    prs.update({url: (str(pr["state"]), str(pr["headRefOid"]))
                                for alias, pr in answer.items() if pr for url in numbers[alias[1:]]})
                except (ValueError, KeyError, TypeError, AttributeError):
                    problem = (f"could not read gh's answer: {scrub(result.out)[:200]!r}" if result.ok
                               else f"gh api graphql failed (exit {result.code}): {result.message()}")
                    failed.update({url: problem for n in batch for url in numbers[n]})
        return prs, failed

    def cleanups_due(self) -> list[str]:
        """Keys of the requests with an ownership record, without those whose cleanup failed less
        than cleanup_retry_seconds ago. Some can only be cleaned up by hand, and each try runs
        several git commands while the queue waits."""
        now = time.monotonic()
        return [path.stem for path in (self.settings.worktree_root / OWNERS_DIR).glob("*.json")
                if self.cleanup_retry_at.get(path.stem, now) <= now]

    async def clean_up(self, job: Job, pr_head: str | None) -> None:
        """cleanup(), logged once per new reason: a failed cleanup is retried later."""
        try:
            problem = await self.cleanup(job, pr_head)
        except OSError as e:  # must not stop the other requests' checks, and waits like any other
            problem = f"cleanup failed: {type(e).__name__}: {e}"
        if problem is None:
            self.cleanup_problems.pop(job.key, None)
            self.cleanup_retry_at.pop(job.key, None)
            logger.info("Forge job %s: worktree and branch removed", job.key)
            await self.event("forge.worktree_removed", job, branch=job.branch,
                             worktree_path=str(job.worktree))
            return
        self.cleanup_retry_at[job.key] = time.monotonic() + self.settings.cleanup_retry_seconds
        if self.cleanup_problems.get(job.key) != problem:
            self.cleanup_problems[job.key] = problem
            logger.warning("Forge job %s: worktree and branch left in place: %s", job.key,
                           redact(problem))
            await self.event("forge.cleanup_skipped", job, "error", reason=redact(problem))

    async def close(self, job: Job, pr_url: str, new: str) -> bool:
        """Records that the request's PR was merged or closed, unless the request changed
        meanwhile. Not through TRANSITIONS: review -> merged is the worker's, from GitHub."""
        async with self.sessions() as session:
            cr = (await session.execute(select(ChangeRequest).where(ChangeRequest.id == job.id)
                                        .with_for_update())).scalar_one_or_none()
            if cr is None or cr.status not in PR_OPEN_STATUSES or cr.pr_url != pr_url:
                await session.rollback()
                return False
            old = cr.status
            cr.status, cr.finished_at = new, datetime.now(timezone.utc)
            if new == "cancelled":
                cr.error = "its PR was closed without being merged"
            await session.commit()
        logger.info("Forge job %s: PR %s, now %s", job.key,
                    "merged" if new == "merged" else "closed without merging", new)
        await self.status_event(job, old, new)
        trial = ({"others_commits": await self.others_commits(job, pr_url)}
                 if job.grok and new == "merged" else {})
        await self.event("forge.pr_merged" if new == "merged" else "forge.pr_closed", job,
                         pr_url=pr_url, **trial)
        return True

    async def cleanup(self, job: Job, pr_head: str | None) -> str | None:
        """Removes the worker's own worktree and branch; None, or why they were left in place.

        With pr_head (the request's PR was merged or closed): never by force, and the branch must
        be exactly the PR's head. Without (the request ended cancelled or rejected with no PR):
        uncommitted changes are discarded, but the branch may hold no commits beyond
        origin/<base>."""
        local = str(Path(job.local_path).expanduser()) if job.local_path else None
        if not local or not (Path(local) / ".git").exists():
            return f"project {job.project_key} has no local git checkout (local_path)"
        if not self.owns(job):
            return f"the worker has no record of making {job.worktree}"
        if job.worktree.exists():
            discard = pr_head is None and self.owner_record(job).get("discard_changes") is True
            if problem := await self.removal_problem(job, pr_head=pr_head, discard_changes=discard):
                return problem
            if problem := await self.git("worktree", "remove", *(["--force"] if discard else []),
                                         str(job.worktree), cwd=local):
                return problem
        else:
            await self.git("worktree", "prune", cwd=local)
        if problem := await self.delete_branch(job, local, pr_head):
            return problem  # the ownership record stays, so a later poll tries again
        self.owner_file(job).unlink(missing_ok=True)
        return None

    # ── Claiming ──────────────────────────────────────────────────

    async def recover(self) -> None:
        """Fails builds left unfinished: the worker was killed, crashed or lost power, or could
        not record a build's outcome.

        Runs holding the lock, at start and after a build whose outcome was not recorded, so no
        build is running. Only the worker moves a request to building, so every building row
        is one it abandoned. A status the API changed meanwhile is not building and is kept.
        """
        async with self.sessions() as session:
            rows = (await session.execute(
                select(ChangeRequest, Project.key)
                .join(Project, Project.id == ChangeRequest.project_id)
                .where(ChangeRequest.status == "building")
                .with_for_update(of=ChangeRequest))).all()
            for cr, _ in rows:
                cr.status, cr.error = "failed", ("the Forge worker stopped during the build or could "
                                                 "not record its outcome")
                cr.finished_at = datetime.now(timezone.utc)
            await session.commit()
        for cr, project_key in rows:
            job = Job(id=cr.id, key=cr.key, text="", model=cr.model, status="failed",
                      project_id=cr.project_id, project_key=project_key, local_path=None,
                      base_branch="", branch=cr.branch, worktree=Path(cr.worktree_path or "."),
                      handoff=None)
            logger.warning("Forge job %s was left building; marked failed", cr.key)
            await self.status_event(job, "building", "failed")
            await self.event("forge.job_failed", job, "error", error=cr.error)

    async def claim(self) -> Job | None:
        """Moves the oldest queued request to building, or to failed if its model is not supported.
        Nothing while APEX is paused (/pause): queued requests wait for /resume."""
        async with self.sessions() as session:
            # Held until the claim commits: a /pause at the same moment waits for it, so no
            # build starts after a pause it missed. The row is made first, as /pause makes it,
            # so there is always a row to hold
            await session.execute(pg_insert(ControlState).values(id=1, paused=False)
                                  .on_conflict_do_nothing(index_elements=["id"]))
            paused = bool((await session.execute(
                select(ControlState.paused).where(ControlState.id == 1)
                .with_for_update(read=True))).scalar_one_or_none())
            if paused != self.paused:
                self.paused = paused
                logger.info("APEX is paused: no new builds until /resume" if paused
                            else "APEX resumed: building queued requests again")
            if paused:
                return None
            row = (await session.execute(
                select(ChangeRequest, Project)
                .join(Project, Project.id == ChangeRequest.project_id)
                .where(ChangeRequest.status == "queued", Project.deleted_at.is_(None))
                .order_by(ChangeRequest.created_at, ChangeRequest.number, ChangeRequest.id)
                .limit(1)
                .with_for_update(of=ChangeRequest, skip_locked=True))).one_or_none()
            if row is None:
                return None
            cr, project = row
            handoff = (await session.execute(
                select(Handoff).where(Handoff.project_id == project.id)
                .order_by(Handoff.created_at.desc()).limit(1))).scalar_one_or_none()
            job = Job(
                id=cr.id, key=cr.key, text=cr.text, model=cr.model, status="building",
                project_id=project.id, project_key=project.key, local_path=project.local_path,
                base_branch=project.primary_branch or "main", branch=f"forge/{cr.key}",
                worktree=self.settings.worktree_root / cr.key,
                handoff=None if handoff is None else {
                    "date": str(handoff.session_date), "done": handoff.what_was_done,
                    "remains": handoff.what_remains, "blocked": handoff.what_is_blocked,
                    "next": handoff.next_model_should},
                previous_pr=cr.pr_url)
            error = None
            # The PR fields stay: a request whose earlier attempt opened a PR is refused, on
            # this retry and every later one, until someone clears them
            cr.turns_used = 0
            if cr.model not in SUPPORTED_MODELS:
                error = f"model '{cr.model}' is not yet supported by the Forge worker"
            elif cr.model == GROK_MODEL and not self.settings.grok:
                error = ("the Grok lane is off: set FORGE_GROK=true in the worker's settings and restart "
                         "it, or queue the request for Claude")
            else:
                # The API checked this too, but the project's key can have changed since
                error = model_refusal(cr.model, project.key)
            if error:
                job.status = "failed"
                cr.finished_at = datetime.now(timezone.utc)
            else:
                cr.branch, cr.worktree_path = job.branch, str(job.worktree)
            cr.status, cr.error = job.status, error
            await session.commit()
        logger.info("Forge job %s claimed (model %s)", job.key, job.model)
        if error:
            logger.warning("Forge job %s failed: %s", job.key, error)
        await self.status_event(job, "queued", job.status)
        if error:
            await self.event("forge.job_failed", job, "error", error=error)
        else:
            await self.event("forge.job_started", job, model=job.model, branch=job.branch,
                             worktree_path=str(job.worktree))
        return job

    # ── Building ──────────────────────────────────────────────────

    async def build(self, job: Job) -> None:
        run_rules = None
        try:
            # Forge Lite and Grok run no commands, so the rules for them are not their concern
            rules, problem = ({}, None) if job.lite or job.grok else self.load_rules()
            if problem or (problem := await self.prepare_worktree(job)):
                await self.finish(job, "failed", problem)
                return
            await self.event("forge.worktree_created", job, branch=job.branch,
                             worktree_path=str(job.worktree), base=f"origin/{job.base_branch}")
            if job.lite or job.grok:
                await (self.build_lite(job) if job.lite else self.build_grok(job))
                return
            claude_md, problem = self.read_claude_md(job.worktree)
            if problem:
                await self.finish(job, "failed", problem)
                return
            installed, problem = await self.install_dependencies(job)
            if problem:
                await self.finish(job, "failed", problem)
                return
            # Claude gets exactly the rules checked above, not whatever the file holds by now
            run_rules = self.write_run_rules(rules)
            prompt = self.prompt(job, claude_md, installed)
            if (status := await self.current_status(job)) != "building":
                logger.info("Forge job %s is now %s; Claude Code not started", job.key, status)
                await self.finish(job, "failed", f"the request became {status} before Claude Code started")
                return
            logger.info("Forge job %s: starting Claude Code in %s on %s", job.key, job.worktree,
                        job.branch)
            run, started = ClaudeRun(), time.monotonic()
            try:
                await run_claude(self.claude_args(run_rules), prompt, str(job.worktree),
                                 self.settings.timeout_minutes * 60,
                                 watch=lambda: self.wait_until_not_building(job),
                                 run=run, env=self.claude_env(job))
            finally:  # also when the worker is stopping
                await self.log_model_run(job, run, started, provider="anthropic",
                                         model=run.model or self.settings.claude_model or "claude",
                                         routing_class=ON_A_PLAN)
            cost = (run.result or {}).get("total_cost_usd")
            await self.event("forge.claude_finished", job, "ok" if run.succeeded else "error",
                             cost_usd=cost if isinstance(cost, (int, float)) else None,
                             turns_used=run.turns, timed_out=run.timed_out,
                             stopped_because=run.stopped, exit_code=run.exit_code,
                             session_id=(run.result or {}).get("session_id"))
            await self.conclude(job, run)
        except asyncio.CancelledError:
            await self.finish(job, "failed", "the Forge worker was stopped during the build")
            raise
        except Exception as e:
            logger.exception("Forge job %s failed", job.key)
            await self.finish(job, "failed", f"Forge worker error: {type(e).__name__}: {e}")
        finally:
            if run_rules is not None:
                run_rules.unlink(missing_ok=True)

    async def build_lite(self, job: Job) -> None:
        """The part of build() from the new worktree on, for Forge Lite. Its failures are
        recorded by build(). No npm ci: it cannot run anything that would need it."""
        problem = await self.public_repo_problem(job) or await self.lite_setup_problem()
        rules, key = "", ""
        if not problem:
            rules, problem = self.read_claude_md(job.worktree)
        if not problem:
            key, problem = lite.read_key(self.settings.lite_key_file)
        if not problem and (status := await self.current_status(job)) != "building":
            problem = f"the request became {status} before Forge Lite started"
        if problem:
            await self.finish(job, "failed", problem)
            return
        s = self.settings
        args = lite.opencode_command(lite.find_program(s.bwrap_bin), lite.find_program(s.lite_bin),
                                     job.worktree)
        logger.info("Forge job %s: starting Forge Lite (%s) in %s on %s", job.key, s.lite_model,
                    job.worktree, job.branch)
        run, started = lite.LiteRun(max_turns=s.max_turns, key=key), time.monotonic()
        try:
            await run_claude(args, lite.prompt(job.key, job.project_key, job.text, rules),
                             str(job.worktree), s.timeout_minutes * 60,
                             watch=lambda: lite.watch(run, self.wait_until_not_building(job)), run=run,
                             env=lite.environment(lite.config(s.lite_model, s.max_turns), key))
        finally:
            # Also when the worker is stopping: a later poll runs git in this worktree
            try:
                if nested := lite.remove_nested_git(job.worktree):
                    run.problem = f"it made {', '.join(nested)[:200]}, which the worker removed"
            finally:
                await self.log_model_run(job, run, started, provider="nvidia", model=s.lite_model,
                                         routing_class="1.5")  # as for nemotron in src/llm.py
        await self.event("forge.lite_finished", job, "ok" if run.succeeded else "error",
                         model=s.lite_model, turns_used=run.turns, timed_out=run.timed_out,
                         stopped_because=run.stopped, exit_code=run.exit_code)
        await self.conclude(job, run)

    async def build_grok(self, job: Job) -> None:
        """The part of build() from the new worktree on, for the Grok lane. As for Forge Lite."""
        s = self.settings
        rules, login, left, before = "", {}, 0.0, None
        problem = (await self.public_repo_problem(job)
                   or await grok.setup_problem(s.bwrap_bin, s.grok_bin, s.command_timeout_seconds)
                   or await self.grok_jobs_problem())
        program = grok.find_grok(s.grok_bin)
        if not problem:
            # Also renews a login that would end during the run
            before, why = await grok.read_allowance(program, s.timeout_minutes * 60 + grok.LOGIN_SPARE_SECONDS)
            if before is None and s.grok_reserve_percent:
                # What Grok said goes last: where this is cut short, what to do is still there
                problem = (f"Grok did not say how much of its allowance is used, and {s.grok_reserve_percent}% is kept "
                           "for its reviews. Run python -m src.forge_worker.grok on the build node, or set "
                           "FORGE_GROK_RESERVE_PERCENT=0 to go by the weekly number of jobs alone. "
                           f"What it said: {why}")
            elif before and before.used >= 100 - s.grok_reserve_percent:
                problem = (f"Grok's allowance is {before}, and the last {s.grok_reserve_percent}% is kept for its "
                           "reviews; queue the request again after that, or for Claude")
        if not problem:
            login, left, problem = grok.login(grok.own_folder())
        limit = min(s.timeout_minutes * 60, left - grok.LOGIN_SPARE_SECONDS)
        if not problem and limit < min(s.timeout_minutes * 60, grok.MIN_RUN_SECONDS):
            problem = "Grok's login ends too soon and was not renewed; run grok login on the build node"
        if not problem:
            rules, problem = self.read_claude_md(job.worktree)
        if not problem and (status := await self.current_status(job)) != "building":
            problem = f"the request became {status} before Grok started"
        if problem:
            await self.finish(job, "failed", problem)
            return
        logger.info("Forge job %s: starting Grok in %s on %s (allowance: %s)", job.key, job.worktree,
                    job.branch, before or "not known")
        if not await self.event(GROK_STARTED, job):  # what the weekly number of jobs is counted from
            await self.finish(job, "failed", "Grok's start could not be recorded, so it was not started; "
                                             "queue the request again")
            return
        run, started, began = grok.GrokRun(key=login["key"]), time.monotonic(), datetime.now(timezone.utc)
        try:
            await grok.start(s, run, login, job.worktree, limit, lambda: self.wait_until_not_building(job),
                             grok.prompt(job.key, job.project_key, job.text, rules))
        finally:
            # Also when the worker is stopping: a later poll runs git in this worktree
            try:
                if nested := lite.remove_nested_git(job.worktree):
                    run.problem = f"it made {', '.join(nested)[:200]}, which the worker removed"
            finally:
                await self.log_model_run(job, run, started, provider="xai",
                                         model=run.model or s.grok_model or "grok", routing_class=ON_A_PLAN)
        self.allowance_due = AllowanceDue(job, program, before, began,
                                          time.monotonic() + ALLOWANCE_SETTLES_SECONDS) if before else None
        await self.event("forge.grok_finished", job, "ok" if run.succeeded else "error",
                         turns_used=run.turns, timed_out=run.timed_out, stopped_because=run.stopped,
                         exit_code=run.exit_code, allowance_before=before and before.used,
                         allowance_ends=before and before.ends)
        if (status := await self.current_status(job)) != "building":
            # Cancelled while Grok was finishing: no PR for it. finish() leaves its status alone
            await self.finish(job, "failed", f"the request became {status} before its change was published")
            return
        await self.conclude(job, run, limit)

    async def read_allowance_used(self) -> None:
        """Asks Grok once more how much of the allowance is used, a while after a Grok job, for the
        trial's count. A restart of the worker, or another Grok job before then, skips it."""
        due = self.allowance_due
        if due is None or time.monotonic() < due.at:
            return
        self.allowance_due = None  # once, also if it fails
        after = (await grok.read_allowance(due.program))[0]
        async with self.sessions() as session:
            runs = await session.scalar(select(func.count()).select_from(ModelRun).where(
                ModelRun.provider == "xai", ModelRun.created_at >= due.began))
        # Grok's reviews use the same allowance, and its figure does not say which run used what
        await self.event("forge.grok_allowance", due.job, allowance_before=due.before.used,
                         allowance_after=after and after.used, alone=runs <= 1)

    async def grok_jobs_problem(self) -> str | None:
        """Why no Grok job may start now, or None: as many as a week may have ran in the last 7 days."""
        most = self.settings.grok_jobs_per_week
        async with self.sessions() as session:
            # Written before each start, or Grok does not start: a run's own record may be missing
            ran = await session.scalar(select(func.count()).select_from(Event).where(
                Event.kind == GROK_STARTED, Event.created_at >= datetime.now(timezone.utc) - timedelta(days=7)))
        return (f"{ran} Grok jobs ran in the last 7 days, the most allowed (FORGE_GROK_JOBS_PER_WEEK); "
                "queue the request again later, or for Claude") if ran >= most else None

    async def others_commits(self, job: Job, pr_url: str) -> int | None:
        """How many commits of a merged Grok PR someone else wrote (Claude or Hunter fixed it), for the
        trial's count of rescued jobs. None if gh could not say."""
        try:
            seen = await run_command([self.settings.gh_bin, "pr", "view", pr_url, "--json", "commits"],
                                     str(Path.home()), PR_CHECK_TIMEOUT_SECONDS,
                                     gh_config=self.settings.gh_config_dir)
            return commits_by(json.loads(seen.out)["commits"])[1] if seen.ok else None
        except (OSError, ValueError, KeyError, TypeError):
            return None

    async def public_repo_problem(self, job: Job) -> str | None:
        """Why this checkout may not be sent to an outside model, or None. Going by the project's
        key is not enough: its local_path can point to any repo."""
        cwd, repo = str(job.worktree), PUBLIC_REPOS.get(job.project_key)
        origin = await self.run_git("remote", "get-url", "--all", "origin", cwd=cwd)
        if not repo or not origin.ok or origin.out.strip().removesuffix(".git") != repo.removesuffix(".git"):
            return f"{job.builder} only works on public repos, and origin is not {job.project_key}'s public one"
        seen = await run_command([self.settings.gh_bin, "repo", "view", repo, "--json", "visibility",
                                  "--jq", ".visibility"], cwd, self.settings.command_timeout_seconds,
                                 gh_config=self.settings.gh_config_dir)
        if not seen.ok:
            return f"could not check with gh that {repo} is public: {seen.message()}"
        if seen.out.strip() != "PUBLIC":
            return f"{job.builder} only works on public repos, and GitHub does not say {repo} is public"
        # OpenCode, for one, follows symlinks, also to what the sandbox holds outside the worktree
        files = await self.run_git("ls-files", "--stage", cwd=cwd)
        if not files.ok:
            return f"git ls-files failed (exit {files.code}): {files.message()}"
        if any(line.startswith("120000 ") for line in files.out.splitlines()):
            return f"the project has symlinks, which {job.builder} does not work with"
        return None

    async def lite_setup_problem(self) -> str | None:
        """Why OpenCode cannot be used, or None. Checked for each request, not when the worker
        starts: requests for Claude do not need it."""
        s = self.settings
        for name in (s.bwrap_bin, s.lite_bin):
            if not lite.find_program(name):
                return f"{name} is not installed (see Forge Lite in the README)"
        if not lite.RIPGREP.is_file():
            return "ripgrep is not installed; run sudo apt install ripgrep"
        found = await run_command([s.lite_bin, "--version"], str(Path.home()), s.command_timeout_seconds,
                                  gh_config=self.no_login)
        if not found.ok:
            return f"{s.lite_bin} --version failed: {found.message()}"
        if found.out.strip() != lite.OPENCODE_VERSION:
            return (f"OpenCode is version {scrub(found.out.strip())[:50]!r}, but Forge Lite's limits were "
                    f"only tested with {lite.OPENCODE_VERSION} (see Forge Lite in the README)")
        return None

    async def lite_change_problem(self, job: Job, run: lite.LiteRun, outgoing: set[str]) -> str | None:
        """Why Forge Lite's staged changes may not be published, or None."""
        # The key first: whatever file it is in, the reason must say to replace it
        staged = await self.run_git("diff", "--cached", "--text", cwd=str(job.worktree))
        if not staged.ok:
            return f"git diff failed (exit {staged.code}): {staged.message()}"
        if run.key in staged.out:
            return (f"the changes hold the NVIDIA key; nothing was committed or pushed. Remove {job.worktree} "
                    "by hand and replace the key")
        if not_its_own := sorted(name for name in outgoing if name and not lite.may_change(name)):
            return (f"Forge Lite changed files it may not: {', '.join(not_its_own[:10])}; nothing was "
                    f"committed or pushed. It may only change {lite.ALLOWED_TEXT}. Queue the request "
                    "for Claude instead")
        return None

    async def grok_change_problem(self, job: Job, run: grok.GrokRun, outgoing: set[str]) -> str | None:
        """Why Grok's staged changes may not be published, or None."""
        staged = await self.run_git("diff", "--cached", "--text", "--no-ext-diff", cwd=str(job.worktree))
        if not staged.ok:
            return f"git diff failed (exit {staged.code}): {staged.message()}"
        if problem := grok.change_problem(staged.out, run.key):
            return f"{problem}. Check {job.worktree} by hand"
        if not_its_own := sorted(name for name in outgoing if name and not grok.may_change(name)):
            return (f"Grok changed files it may not: {', '.join(not_its_own[:10])}; nothing was "
                    f"committed or pushed. It may only change {grok.ALLOWED_TEXT}. Queue the request "
                    "for Claude instead")
        return None

    async def run_git(self, *args: str, cwd: str) -> CommandResult:
        """Every git call on a project. With the worker's own GitHub login, only those that may
        contact GitHub get it (worktree add: Git LFS and partial clones download files), and they
        run no hooks: a hook can be a file Claude just changed. Nor ssh, which would use the
        user's own key: a repo can name an SSH server elsewhere too (lfs.url in .lfsconfig)."""
        own = self.settings.gh_config_dir
        login = own if args[0] in ("fetch", "push", "ls-remote", "worktree") else self.no_login
        limits = (["-c", "core.hooksPath=/dev/null", "-c", "core.sshCommand=false"]
                  if own and login == own else [])
        return await run_command([self.settings.git_bin, *limits, *args], cwd,
                                 self.settings.command_timeout_seconds, gh_config=login)

    async def git(self, *args: str, cwd: str) -> str | None:
        """Runs git; None if it worked, else what went wrong."""
        result = await self.run_git(*args, cwd=cwd)
        return None if result.ok else f"git {args[0]} failed (exit {result.code}): {result.message()}"

    async def current_status(self, job: Job) -> str | None:
        async with self.sessions() as session:
            return (await session.execute(select(ChangeRequest.status).where(
                ChangeRequest.id == job.id))).scalar_one_or_none()

    async def wait_until_not_building(self, job: Job) -> str:
        """Returns the request's new status once it is no longer building (e.g. cancelled)."""
        while True:
            await asyncio.sleep(self.settings.status_check_seconds)
            try:
                status = await self.current_status(job)
            except Exception:
                logger.warning("Could not check the status of %s; build goes on", job.key)
                continue
            if status != "building":
                return str(status)

    def load_rules(self) -> tuple[dict, str | None]:
        """The rules file's contents, and why they cannot be trusted (or None).
        Claude -p silently ignores a bad file."""
        path = self.settings.rules_file
        try:
            rules = json.loads(path.read_text())
        except FileNotFoundError:
            return {}, f"rules file {path} not found; Claude will not run without it"
        except (OSError, ValueError) as e:
            return {}, f"rules file {path} could not be read as JSON ({e}); Claude will not run without it"
        permissions = rules.get("permissions") if isinstance(rules, dict) else None
        if not isinstance(permissions, dict) or not all(
                isinstance(permissions.get(k), list) for k in ("allow", "deny")):
            return {}, (f"rules file {path} has no permissions allow and deny lists; "
                        "Claude will not run without them")
        return rules, None

    def write_run_rules(self, rules: dict) -> Path:
        """The checked rules, plus the worker-only denials, in a file of their own for one run;
        deleted after it."""
        permissions = rules["permissions"]
        run_rules = {**rules, "permissions": {
            **permissions, "deny": [*permissions["deny"],
                                    *(d for d in WORKER_ONLY_DENY if d not in permissions["deny"])]}}
        # Next to the original: Claude Code reads rule paths that start with one / as relative
        # to the settings file's folder. mkstemp makes it readable only by us.
        fd, name = tempfile.mkstemp(prefix=".forge-rules-", suffix=".json",
                                    dir=self.settings.rules_file.parent)
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(run_rules, f, indent=2)
        except BaseException:
            # The caller never gets the path, so it could not clean up a partly written file
            Path(name).unlink(missing_ok=True)
            raise
        return Path(name)

    # ── Worktrees the worker owns ─────────────────────────────────

    def owner_file(self, job: Job) -> Path:
        return self.settings.worktree_root / OWNERS_DIR / f"{job.key}.json"

    def owner_record(self, job: Job) -> dict:
        """The ownership record for this request's worktree, or {} if there is none (or it is
        unreadable, or not for this request)."""
        try:
            record = json.loads(self.owner_file(job).read_text())
        except (OSError, ValueError):
            return {}
        if not isinstance(record, dict):
            return {}
        identity = {k: record.get(k) for k in ("change_request_id", "branch", "worktree")}
        if (identity != {"change_request_id": str(job.id), "branch": job.branch,
                         "worktree": str(job.worktree)}
                or set(record) - {*identity, "discard_changes"}):
            return {}
        return record

    def owns(self, job: Job) -> bool:
        """Whether this request's worktree and branch were made by an earlier worker attempt."""
        return bool(self.owner_record(job))

    def record_owner(self, job: Job, discard_changes: bool = False) -> None:
        """discard_changes: the request ended (cancelled or rejected) during this attempt's
        build, so its uncommitted changes are only that stopped build's and may go."""
        path = self.owner_file(job)
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {"change_request_id": str(job.id), "branch": job.branch,
                  "worktree": str(job.worktree)}
        if discard_changes:
            record["discard_changes"] = True
        path.write_text(json.dumps(record))

    async def removal_problem(self, job: Job, pr_head: str | None = None,
                              discard_changes: bool = False) -> str | None:
        """Why the worker's worktree may not be removed, or None if it is safe to.

        Without pr_head (a retry, or a request that ended with no PR): its branch may hold no
        commits beyond origin/<base>. With pr_head (its PR was merged or closed): its branch must
        be exactly the PR's head commit, so everything in it is on GitHub. A squash merge never
        reaches origin/<base>. Uncommitted changes block removal unless discard_changes.
        """
        cwd = str(job.worktree)
        last = (["rev-parse", "HEAD"] if pr_head
                else ["rev-list", "--count", f"origin/{job.base_branch}..HEAD"])
        checks = []
        for args in (["rev-parse", "--show-toplevel"], ["rev-parse", "--abbrev-ref", "HEAD"],
                     ["status", "--porcelain"], last):
            result = await self.run_git(*args, cwd=cwd)
            if not result.ok:
                return f"could not check {job.worktree} (git {' '.join(args)}: {result.message()})"
            checks.append(result.out.strip())
        top, branch, changes, tip = checks
        if Path(top).resolve() != job.worktree.resolve():
            return f"{job.worktree} is not the top of its own worktree"
        if branch != job.branch:
            return f"{job.worktree} is on branch {branch}, not {job.branch}"
        if changes and not discard_changes:
            return f"{job.worktree} has uncommitted changes"
        if pr_head and tip != pr_head:
            return f"{job.branch} is at {tip[:12]}, not the PR's head {pr_head[:12]}"
        if not pr_head and tip != "0":
            # Deleting the branch would lose them, and a pushed copy would block the new push
            return f"{job.branch} has {tip} commit(s) not on origin/{job.base_branch}"
        return None

    async def delete_branch(self, job: Job, local: str, pr_head: str | None = None) -> str | None:
        """Deletes the job's local branch if it exists and is safe to; None, or why it was kept.

        With pr_head: the branch must be exactly at the PR's head. Without: it may hold no commits
        beyond origin/<base>. Deleted with git branch -D, which keeps git's own guards (a branch
        checked out, or used by a rebase or bisect, in any worktree). If the branch moved between
        the check and the delete, the commit it was at is put back and the branch kept. Only a
        branch git confirms is absent counts as gone: a failed check is a problem, so the caller
        keeps its ownership record."""
        ref = f"refs/heads/{job.branch}"
        tip = await self.run_git("rev-parse", "--verify", "--quiet", ref, cwd=local)
        if tip.code == 1 and not tip.out.strip():
            return None  # no such branch
        if not tip.ok:
            return f"could not check branch {job.branch}: {tip.message()}"
        symbolic = await self.run_git("symbolic-ref", "-q", ref, cwd=local)
        if symbolic.ok:
            return f"{job.branch} is a symbolic ref to {symbolic.out.strip()}, not a branch the worker made"
        if symbolic.code != 1:  # 1: not symbolic; anything else, git could not say
            return f"could not check branch {job.branch}: {symbolic.message()}"
        checked = tip.out.strip()
        if pr_head is not None:
            if checked != pr_head:
                return f"{job.branch} is not at the PR's head {pr_head[:12]}"
        elif problem := await self.unpublished_commits(job, local, checked):
            return problem
        deleted = await self.run_git("branch", "-D", job.branch, cwd=local)
        if not deleted.ok:
            return f"git branch failed (exit {deleted.code}): {deleted.message()}"
        was = DELETED_WAS.search(deleted.out)
        if was and not checked.startswith(was.group(1)):
            # It moved after the check: put back what was deleted (git keeps the commit)
            moved = await self.run_git("rev-parse", "--verify", "--quiet",
                                       f"{was.group(1)}^{{commit}}", cwd=local)
            if not moved.ok or (problem := await self.git(
                    "update-ref", ref, moved.out.strip(), "0" * len(moved.out.strip()), cwd=local)):
                return (f"{job.branch} moved to {was.group(1)} while it was being deleted, and could "
                        f"not be put back; recover it with git branch {job.branch} {was.group(1)}")
            return f"{job.branch} moved to {was.group(1)} while it was being deleted; put back and kept"
        return None

    async def unpublished_commits(self, job: Job, local: str, commit: str) -> str | None:
        """Why the commit (the job's branch tip) may not be deleted: it has commits not on
        origin/<base>, or that could not be checked. None if it is safe to."""
        result = await self.run_git("rev-list", "--count", f"origin/{job.base_branch}..{commit}",
                                    cwd=local)
        if not result.ok:
            return f"could not check branch {job.branch}: {result.message()}"
        if (commits := result.out.strip()) != "0":
            return f"{job.branch} has {commits} commit(s) not on origin/{job.base_branch}"
        return None

    async def branch_exists(self, job: Job, local: str) -> bool:
        result = await self.run_git("rev-parse", "--verify", "--quiet", f"refs/heads/{job.branch}",
                                    cwd=local)
        return result.ok

    @staticmethod
    def npm_folders(worktree: Path) -> list[Path]:
        """Folders (at most NPM_SEARCH_DEPTH below the worktree) with a package-lock.json and no
        node_modules. Never inside node_modules or .git, and never through a symlink."""
        found = []
        for folder, dirs, files in os.walk(worktree):
            depth = len(Path(folder).relative_to(worktree).parts)
            dirs[:] = sorted(d for d in dirs if d not in ("node_modules", ".git")
                             and depth < NPM_SEARCH_DEPTH)
            if "package-lock.json" in files and not (Path(folder) / "node_modules").exists():
                found.append(Path(folder))
        return found

    async def install_dependencies(self, job: Job) -> tuple[list[str], str | None]:
        """Runs npm ci where node_modules is missing, before Claude starts: package.json is
        still exactly origin/<base>'s, so its install scripts are as trusted as the base branch.
        (The worker adds no npm rule of its own; the shared rules file may allow npm commands.)
        Returns the folders done (relative to the worktree), and why the request must stop, or
        None. A folder whose npm ci fails is only recorded in job.install_problems."""
        s, done, cwd = self.settings, [], str(job.worktree)
        # npm's launcher runs #!/usr/bin/env node: the node next to an absolute npm comes first
        npm_dir = str(Path(s.npm_bin).parent) if os.path.isabs(s.npm_bin) else None
        for folder in self.npm_folders(job.worktree):
            name = str(folder.relative_to(job.worktree)) or "."
            # An untracked node_modules would be committed by git add -A. The trailing / makes
            # git treat the not-yet-made path as a folder (node_modules/ rules).
            ignored = await self.run_git("check-ignore", "-q", f"{folder / 'node_modules'}/", cwd=cwd)
            if ignored.code == 1:
                return done, (f"{name}/node_modules is not in .gitignore, so the worker did not run "
                              "npm ci there (the commit would include it)")
            if not ignored.ok:
                return done, f"git check-ignore failed in {name} (exit {ignored.code}): {ignored.message()}"
            # A cancelled request must not keep the worker (and its lock) busy installing
            if (status := await self.current_status(job)) != "building":
                return done, f"the request became {status} before npm ci in {name}"
            logger.info("Forge job %s: npm ci in %s", job.key, name)
            install = asyncio.ensure_future(run_command(
                [s.npm_bin, "ci", "--no-audit", "--no-fund"], str(folder), s.npm_timeout_seconds,
                path_first=npm_dir, gh_config=self.no_login))
            watcher = asyncio.ensure_future(self.wait_until_not_building(job))
            try:
                await asyncio.wait({install, watcher}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                # Cancelling run_command stops npm's whole process group
                for task in (install, watcher):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(install, watcher, return_exceptions=True)
            if install.cancelled():  # the watcher saw the request change first
                status = watcher.result()
                logger.info("Forge job %s is now %s; npm ci in %s stopped", job.key, status, name)
                return done, f"the request became {status} during npm ci in {name}"
            # A failed install does not fail the request: Claude still runs, and the PR lists
            # the problem under "Install problems"
            try:
                result = install.result()
            except OSError as e:
                problem = f"could not run {s.npm_bin}: {e}"
            else:
                problem = None if result.ok else f"npm ci failed (exit {result.code}): {result.message()}"
            if problem:
                problem = redact(" ".join(problem.split()))[:MAX_INSTALL_PROBLEM]
                logger.warning("Forge job %s: %s in %s; going on without it", job.key, problem, name)
                job.install_problems.append((name, problem))
                continue
            done.append(name)
        if done or job.install_problems:
            # Install scripts must not leave files the commit would pick up
            status = await self.run_git("status", "--porcelain", cwd=cwd)
            if not status.ok or status.out.strip():
                changed = ", ".join(line[3:] for line in status.out.splitlines()[:10])
                return done, (f"npm ci left files git does not ignore ({changed or status.message()}); "
                              "add them to .gitignore, then queue the request again")
        return done, None

    async def base_branch_problem(self, job: Job, local: str) -> str | None:
        """Why the project's primary_branch is not origin's default branch, or None."""
        if self.settings.gh_config_dir:
            # All of them: git push goes to every push URL, and the fetch URL can be another one
            for which in ([], ["--push"]):
                urls = await self.run_git("remote", "get-url", "--all", *which, "origin", cwd=local)
                if not urls.ok:
                    return f"git remote get-url failed (exit {urls.code}): {urls.message()}"
                if SSH_REMOTE.search(urls.out):
                    return ("origin is an SSH remote, so git would use the SSH key of the user the "
                            "worker runs as, not its own GitHub login; use an https:// remote")
        result = await self.run_git("ls-remote", "--symref", "origin", "HEAD", cwd=local)
        if not result.ok:
            return f"git ls-remote failed (exit {result.code}): {result.message()}"
        found = REMOTE_HEAD.search(result.out)
        if not found:
            # Some remotes do not say: the fetch of origin/<base> is the check then
            logger.warning("Forge job %s: origin did not name its default branch; using %s",
                           job.key, job.base_branch)
            return None
        if found.group(1) != job.base_branch:
            return (f"project {job.project_key} has primary_branch '{job.base_branch}', but origin's "
                    f"default branch is '{found.group(1)}'; fix the project's primary_branch, then "
                    "queue the request again")
        return None

    async def prepare_worktree(self, job: Job) -> str | None:
        """Makes the job's worktree and branch from fresh origin/<base>; None, or why it could not."""
        local = str(Path(job.local_path).expanduser()) if job.local_path else None
        if not local or not (Path(local) / ".git").exists():
            return f"project {job.project_key} has no local git checkout (local_path) to work from"
        if problem := await self.base_branch_problem(job, local):
            return problem
        if job.previous_pr:
            return (f"an earlier attempt opened {job.previous_pr}; close it, remove worktree "
                    f"{job.worktree} and branch {job.branch}, and clear the request's PR before "
                    "queueing it again")
        if self.owns(job):
            # Queued again after failing: the last attempt's worktree and branch go, so it
            # starts again from fresh origin. Never by force: anything left in it stays.
            if job.worktree.exists():
                if problem := await self.removal_problem(job):
                    return (f"{problem}; the earlier attempt's worktree was left as it is. Remove "
                            f"it and branch {job.branch} by hand, then queue the request again")
                if problem := await self.git("worktree", "remove", str(job.worktree), cwd=local):
                    return problem
            else:
                await self.git("worktree", "prune", cwd=local)
            # The worktree is gone but the branch may not be. Checked against origin/<base>, not
            # its upstream: a pushed branch with no PR still holds work the base lacks. If it
            # cannot be deleted, the ownership record stays so a later retry still knows it.
            if problem := await self.delete_branch(job, local):
                return (f"{problem}; the earlier attempt's branch was left as it is. Remove it by "
                        "hand, then queue the request again")
            self.owner_file(job).unlink(missing_ok=True)
        if job.worktree.exists():
            return (f"{job.worktree} already exists and the worker did not make it; remove that "
                    f"worktree and its branch {job.branch}, then queue the request again")
        if await self.branch_exists(job, local):
            return (f"branch {job.branch} already exists and the worker did not make it; remove it "
                    "(and any worktree using it), then queue the request again")
        job.worktree.parent.mkdir(parents=True, exist_ok=True)
        if problem := await self.git("fetch", "origin", job.base_branch, cwd=local):
            return problem
        # Recorded first: if adding the worktree fails halfway, a retry can still clean up
        # what it left (once the checks in removal_problem pass)
        self.record_owner(job)
        problem = await self.git("worktree", "add", "-b", job.branch, str(job.worktree),
                                 f"origin/{job.base_branch}", cwd=local)
        job.worktree_made = problem is None
        return problem

    def claude_env(self, job) -> dict[str, str]:
        """Claude Code's environment: child_env() with gh logged out, and the labels its
        OpenTelemetry metrics carry, so Ledger's live token counts know the run (whether the
        metrics are sent at all is set in Claude Code's own settings, not here)."""
        env = child_env(gh_config=self.no_login)
        labels = ["apex.origin=worker"]
        if re.fullmatch(r"[A-Z]{2,5}", job.project_key or ""):
            labels.append(f"apex.project={job.project_key}")
        env["OTEL_RESOURCE_ATTRIBUTES"] = ",".join(labels)
        return env

    def claude_args(self, rules_file: Path) -> list[str]:
        s = self.settings
        args = [s.claude_bin, "-p", "--output-format", "stream-json", "--verbose",
                "--permission-mode", "acceptEdits",
                # Nobody is there to approve: anything that would ask is refused and reported
                "--permission-prompts", "none",
                # Only the user's settings plus the Forge rules: a repo cannot widen its own rules
                "--setting-sources", "user", "--settings", str(rules_file),
                # No MCP servers at all, plugin ones included: a headless run that started the
                # Telegram plugin would poll the same bot and knock out the live connection.
                # --strict-mcp-config skips servers from .mcp.json, ~/.claude.json and plugins,
                # and the empty --mcp-config is the only source left. Never add --channels,
                # --plugin-dir or --plugin-url here.
                "--strict-mcp-config", f"--mcp-config={EMPTY_MCP_CONFIG}",
                "--max-turns", str(s.max_turns)]
        if s.claude_model:
            args += ["--model", s.claude_model]
        return args

    @staticmethod
    def read_claude_md(worktree: Path) -> tuple[str, str | None]:
        """The worktree's CLAUDE.md (at most MAX_CLAUDE_MD_LENGTH bytes), and why it was refused.
        Never follows a symlink: its target could be any file outside the worktree."""
        path = worktree / "CLAUDE.md"
        try:
            # O_NONBLOCK: a FIFO named CLAUDE.md must not hang the worker on open
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return "(this project has no CLAUDE.md)", None
        except OSError as e:
            if path.is_symlink():
                return "", "the project's CLAUDE.md is a symlink; Forge does not follow it"
            return "", f"could not read the project's CLAUDE.md: {e}"
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return "", "the project's CLAUDE.md is not a regular file"
            data = b""
            while len(data) < MAX_CLAUDE_MD_LENGTH and (part := os.read(fd, MAX_CLAUDE_MD_LENGTH - len(data))):
                data += part
            return data.decode(errors="replace"), None
        finally:
            os.close(fd)

    def prompt(self, job: Job, rules: str, installed: list[str] | None = None) -> str:
        npm = (f"The Forge worker already ran npm ci in: {', '.join(installed)}."
               if installed else ("The Forge worker installed nothing: it runs npm ci only for a "
                                  f"package-lock.json up to {NPM_SEARCH_DEPTH} folders deep without node_modules."))
        if job.install_problems:
            npm += (" npm ci failed in: " + ", ".join(name for name, _ in job.install_problems)
                    + " (the PR lists why), so dependencies there may be missing.")
        if job.handoff:
            h = job.handoff
            handoff = (f"Session of {h['date']}\n- Done: {h['done']}\n- Remains: {h['remains']}\n"
                       f"- Blocked: {h['blocked']}\n- Next session should: {h['next']}")
        else:
            handoff = "(no handoff recorded for this project)"
        return f"""You are Forge, working unattended on change request {job.key} for project {job.project_key}.
You are in a git worktree on branch {job.branch}, made from origin/{job.base_branch}.

# The request
{job.text}

# How to work
- Work only in this worktree and on branch {job.branch}. Do not switch branches.
- Never read, print or edit .env files, tokens or other secrets.
- Keep the change small. Run the project's build or tests if they exist and fix failures.
- For a large change (security, auth, database or more than ~200 changed lines), run /code-review on the diff before you finish and fix what it finds.
- Only edit files. Do not run git add, git commit, git push or gh pr: when you finish, the Forge worker commits your changes, pushes {job.branch} and opens the PR against {job.base_branch}.
- Never merge and never deploy.
- End with a short final message. Its first line is a one-line summary of the change, under 70 characters: it becomes the commit and PR title. Put any details after it.
- Nobody can answer questions or approve commands while you run. If a command is refused, do not work around it: finish what you can and name the refused command in your last message.

# Running commands
- Run each command on its own. Never use cd, &&, ;, ||, pipes (|) or redirects (>, <): a command written that way is refused.
- You already run in the worktree, so run the project's own commands as they are, e.g. npm test or npm run build. For any other folder, use absolute paths and flags that name it, like git -C <dir> or npm --prefix <dir>, never cd.
- Do not start servers or other long-running processes.
- Do not run npm ci or npm install yourself. {npm} If a dependency is still missing, say so in your last message.

# The project's CLAUDE.md
{rules}

# The last handoff
{handoff}
"""

    async def find_pr(self, job: Job) -> tuple[str, int] | str | None:
        """The open PR for the job's branch as (url, number), None if there is none, or an error."""
        result = await run_command(
            [self.settings.gh_bin, "pr", "list", "--head", job.branch, "--state", "open",
             "--json", "number,url", "--limit", "1"],
            str(job.worktree), self.settings.command_timeout_seconds,
            gh_config=self.settings.gh_config_dir)
        if not result.ok:
            return f"could not look up the PR with gh: {result.message()}"
        try:
            prs = json.loads(result.out)
            return (str(prs[0]["url"]), int(prs[0]["number"])) if prs else None
        except (ValueError, KeyError, IndexError, TypeError):
            return f"could not read gh's answer: {scrub(result.out)[:200]!r}"

    async def conclude(self, job: Job, run: ClaudeRun, limit: float | None = None) -> None:
        """limit: how many seconds the run could take, if not the usual time (Grok's login ends)."""
        s = self.settings
        problems = []
        if run.timed_out:
            short = limit is not None and limit < s.timeout_minutes * 60
            problems.append(f"timed out after {limit / 60:.0f} minutes, when Grok's login ended" if short
                            else f"timed out after {s.timeout_minutes:g} minutes")
        if run.hit_turn_cap:
            problems.append(f"hit the turn cap ({s.max_turns} turns) before finishing")
        if not problems and not run.succeeded:
            problems.append(f"{job.builder} failed (exit code {run.exit_code}): {run.summary}")
        # A refused Bash command does not fail the request: Claude went on without it, and the
        # PR lists it. Refusing a commit, push or PR is expected: the worker does those itself.
        # Any other refused tool (an edit, a read, a fetch) still fails it, as before.
        # Redacted and cut short once, here: everything after (PR body, error, events, logs)
        # only ever sees this form
        denials = list(dict.fromkeys(redact_command(d) for d in run.denials if not self.worker_only(d)))
        refused = [d for d in denials if d.startswith("Bash(")]
        if other := [d for d in denials if not d.startswith("Bash(")]:
            problems.append(f"Grok tried what it may not do: {', '.join(other)}" if job.grok else
                            f"needs approval in headless mode: {', '.join(other)} "
                            f"(add to the allow rules in {s.rules_file} if safe)")
        fields = {"turns_used": run.turns}
        if problems:
            await self.finish(job, "failed", "; ".join(problems) + self.refused_note(refused), **fields)
            return
        pr = await self.publish(job, run, refused)
        if isinstance(pr, str):
            await self.finish(job, "failed", pr + self.refused_note(refused), **fields)
            return
        fields["pr_url"], fields["pr_number"] = pr
        if await self.finish(job, "review", None, **fields):
            job.pr_url = pr[0]

    async def picture_pages(self, job: Job) -> None:
        """Leaves pictures of the pages the PR changes for the API's forge-look job (pages.py). The
        request is in review already: whatever goes wrong here is only logged."""
        s, base = self.settings, f"origin/{job.base_branch}"
        try:
            site = await pages.site_of(s.git_bin, job.worktree, base)
            if site is None:
                return
            changed = await self.run_git("diff", "--name-only", "--no-renames", "-z", f"{base}...HEAD",
                                         cwd=str(job.worktree))  # a moved file: its old place too
            head = await self.run_git("rev-parse", "HEAD", cwd=str(job.worktree))
            if not changed.ok or not head.ok:
                raise pages.PagesError("could not see what changed")
            names = [name for name in changed.out.split("\0") if name]
            wanted, left_out = await pages.choose(s.git_bin, job.worktree, site, names)
            if not wanted:
                return
            if any(name in (site.under + package for package in pages.PACKAGES) for name in names):
                taken = pages.Taken(problem="Its packages change, and the pictures are taken with the "
                                            "ones installed before the change, so none were taken.")
            else:
                logger.info("Forge job %s: taking pictures of %d pages", job.key, len(wanted))
                taken = await pages.take(job.worktree, site, wanted, look_browser=s.look_browser,
                                         git=s.git_bin, bwrap=s.bwrap_bin, npm=s.npm_bin)
                taken.left_out = left_out
            # A folder of their own: the job may be at the ones of an earlier attempt
            pages.keep(taken, s.worktree_root / pages.PICTURES_DIR / f"{job.key}.{time.time_ns()}",
                       {"pr": job.pr_url, "commit": head.out.strip()})
        except pages.PagesError as e:
            logger.warning("Forge job %s: no pictures of its pages: %s", job.key, e)
        except Exception as e:
            logger.warning("Forge job %s: no pictures of its pages (%s)", job.key, type(e).__name__)

    @staticmethod
    def worker_only(denial: str) -> bool:
        """Whether a refused Bash(...) command only did what the worker does itself."""
        if not (denial.startswith("Bash(") and denial.endswith(")")):
            return False
        command = denial[5:-1]
        if SHELL_SYNTAX.search(command.replace("&&", " ")):
            return False
        parts = [part.strip() for part in command.split("&&")]
        return all(PUBLICATION_COMMAND.match(part) for part in parts)

    @staticmethod
    def title(job: Job, run: ClaudeRun) -> str:
        """<KEY>: <short summary>, from the first line of Claude's whole last message (never its
        error output), or else of the request."""
        # Grok's goes through its own filter for keys and tokens first
        last = run.last_message if isinstance(run, grok.GrokRun) else (run.result or {}).get("result")
        # Claude's summary may already start with the key: drop it so the title isn't "KEY: KEY: ..."
        own_key = re.compile(rf"^(?:{re.escape(job.key)}\s*:\s*)+", re.IGNORECASE)
        for source in (last if isinstance(last, str) else "", job.text):
            for line in source.splitlines():
                line = MARKDOWN_INLINE.sub("", MARKDOWN_LEAD.sub("", line.strip())).strip()
                line = own_key.sub("", line).strip()
                if line:
                    if len(line) > MAX_TITLE_SUMMARY:
                        line = line[:MAX_TITLE_SUMMARY - 3].rsplit(" ", 1)[0] + "..."
                    return f"{job.key}: {line}"
        return f"{job.key}: change request"

    @staticmethod
    def refused_note(refused: list[str]) -> str:
        """The refused commands for a failure reason: redacted, at most MAX_REFUSED_NOTED."""
        if not refused:
            return ""
        more = f", and {len(refused) - MAX_REFUSED_NOTED} more" if len(refused) > MAX_REFUSED_NOTED else ""
        return "; refused commands: " + ", ".join(redact_command(d) for d in refused[:MAX_REFUSED_NOTED]) + more

    def refused_section(self, refused: list[str]) -> str:
        """The PR body's "Refused commands" section, or "" if nothing was refused. Redacted: the
        PR can be public."""
        if not refused:
            return ""
        lines = [redact_command(d).replace("```", "'''") for d in refused[:MAX_REFUSED_LISTED]]
        if len(refused) > MAX_REFUSED_LISTED:
            lines.append(f"... and {len(refused) - MAX_REFUSED_LISTED} more")
        return (f"## Refused commands\n\n**{len(refused)} command(s) were refused**, so builds or "
                "tests among them did not run. Claude Code went on without them. Run them by hand if "
                f"they are needed, or add safe ones to the allow rules in {self.settings.rules_file}.\n\n"
                "```\n" + "\n".join(lines) + "\n```\n\n")

    @staticmethod
    def install_section(problems: list[tuple[str, str]]) -> str:
        """The PR body's "Install problems" section, or "" if every npm ci worked. Each problem
        was redacted and cut short when it was recorded."""
        if not problems:
            return ""
        lines = "\n".join(f"{name}: {problem}".replace("```", "'''") for name, problem in problems)
        return ("## Install problems\n\n**npm ci failed in "
                f"{len(problems)} folder(s)**, so Claude Code worked without those dependencies and "
                "its builds or tests there may not have run.\n\n```\n" + lines + "\n```\n\n")

    async def publish(self, job: Job, run: ClaudeRun,
                      refused: list[str] | None = None) -> tuple[str, int] | str:
        """Commits Claude's changes, pushes the branch and opens the PR: (url, number), or why
        it could not. Each step is its own git or gh call, never a shell."""
        cwd, limit = str(job.worktree), self.settings.command_timeout_seconds
        if problem := await self.git("add", "-A", cwd=cwd):
            return problem
        staged = await self.run_git("diff", "--cached", "--name-only", "-z", cwd=cwd)
        ahead = await self.run_git("rev-list", "--count", f"origin/{job.base_branch}..HEAD", cwd=cwd)
        if not staged.ok or not ahead.ok:
            return f"could not see what {job.builder} changed: {(staged if not staged.ok else ahead).message()}"
        files = [name for name in staged.out.split("\0") if name]
        # Claude should not commit, but a commit it made some other way is still its work
        if not files and ahead.out.strip() == "0":
            return f"{job.builder} finished without changing any files: {run.summary}"
        # Every file any outgoing commit touches, not only the end result: a file added in one
        # commit and removed in the next would still be pushed
        committed = await self.run_git("log", "--format=", "--name-only", "-z",
                                       f"origin/{job.base_branch}..HEAD", cwd=cwd)
        if not committed.ok:
            return f"git log failed (exit {committed.code}): {committed.message()}"
        outgoing = {name.strip("\n") for name in committed.out.split("\0")} | set(files)
        if blocked := sorted(name for name in outgoing if name and DO_NOT_COMMIT.search(name)):
            return (f"refusing to commit or push files that look like secrets: {', '.join(blocked)}; "
                    f"nothing was committed or pushed. Check {job.worktree} by hand")
        if job.lite and (problem := await self.lite_change_problem(job, run, outgoing)):
            return problem
        if job.grok and (problem := await self.grok_change_problem(job, run, outgoing)):
            return problem
        title = self.title(job, run)
        # Grok's line also tells its reviewer that this is its own PR (src/grok_review.py)
        author = LITE_CO_AUTHOR if job.lite else GROK_TRAILER if job.grok else CO_AUTHOR
        if files and (problem := await self.git("commit", "-q", "-m", title, "-m", author, cwd=cwd)):
            return problem
        if self.settings.gh_config_dir:
            # Git LFS uploads the real content in a pre-push hook, and hooks are off with the own
            # login (see run_git): the PR would point to files GitHub does not have. Merge commits
            # too, which git log skips otherwise
            lfs = await self.run_git("log", "--format=", "--name-only", "--text", "--diff-filter=d",
                                     "--diff-merges=first-parent", "-G", LFS_POINTER,
                                     f"origin/{job.base_branch}..HEAD", cwd=cwd)
            if not lfs.ok:
                return f"git log failed (exit {lfs.code}): {lfs.message()}; the commit is in {job.worktree}"
            if names := sorted(set(lfs.out.split("\n")) - {""}):
                return (f"the change has Git LFS files ({', '.join(names)}), which the worker cannot "
                        f"upload with its own GitHub login; nothing was pushed. The commit is in "
                        f"{job.worktree}: push it by hand")
        if problem := await self.git("push", "-u", "origin", job.branch, cwd=cwd):
            return f"{problem}; the commit is in {job.worktree}"
        listed = "\n".join(f"- `{name}`" for name in files[:50]) + (
            f"\n- ... and {len(files) - 50} more" if len(files) > 50 else "")
        # Refused commands first: a refused build or test run means the change is untested
        untested = (f"**Nothing was run**: {job.builder} cannot run commands, so the checks on this PR are "
                    "the change's first test.\n\n" if job.lite or job.grok else "")
        if job.grok:
            untested += ("**Grok does not review this PR**, because it wrote it: CodeRabbit's review is "
                         "the second opinion.\n\n")
        made_with = (f"OpenCode and NVIDIA Nemotron (`{self.settings.lite_model}`)" if job.lite
                     else "Grok Build" if job.grok else "[Claude Code](https://claude.com/claude-code)")
        body = (f"Forge change request {job.key}.\n\n{self.install_section(job.install_problems)}"
                f"{self.refused_section(refused or [])}{untested}"
                f"## The request\n\n{job.text}\n\n"
                f"## What {job.builder} did\n\n{run.summary or '(no summary)'}\n\n"
                f"## Files committed by the worker\n\n{listed or '(committed by Claude)'}\n\n"
                f"🤖 Built by the Forge worker with {made_with}")
        # A file, not --body: a long request would pass the argument size limit
        fd, body_file = tempfile.mkstemp(prefix="forge-pr-body-", suffix=".md")
        try:
            with os.fdopen(fd, "w") as f:
                f.write(body)
            created = await run_command(
                [self.settings.gh_bin, "pr", "create", "--base", job.base_branch, "--head",
                 job.branch, "--title", title, "--body-file", body_file], cwd, limit,
                gh_config=self.settings.gh_config_dir)
        finally:
            os.unlink(body_file)
        if not created.ok:
            return (f"gh pr create failed (exit {created.code}): {created.message()}; {job.branch} is already pushed to "
                    "origin: open the PR by hand, or delete the remote and local branch before "
                    "queueing the request again")
        if found := PR_URL.search(created.out):
            return found.group(0), int(found.group(1))
        pr = await self.find_pr(job)  # gh said something else: look the PR up
        return pr if pr is not None else f"gh pr create said {scrub(created.out.strip())[:200]!r}, but no open PR was found"

    async def finish(self, job: Job, new: str, error: str | None, **fields) -> bool:
        """Records the outcome, unless someone else changed the request's status meanwhile: then
        False."""
        error = error[:MAX_ERROR_LENGTH] if error else None
        async with self.sessions() as session:
            cr = (await session.execute(select(ChangeRequest).where(ChangeRequest.id == job.id)
                                        .with_for_update())).scalar_one_or_none()
            current = cr.status if cr else None
            if current != "building" or not can_transition(current, new):
                await session.rollback()
                logger.warning("Forge job %s ended as %s, but it is now %s; left as it is",
                               job.key, new, current)
                if current in ENDED_WITHOUT_PR and job.worktree_made and self.owns(job):
                    # Stopped by the cancel, in a worktree this attempt made: what it left
                    # uncommitted may go on the next poll. Never for a worktree kept from an
                    # earlier attempt, which this one could not remove.
                    self.record_owner(job, discard_changes=True)
                await self.event("forge.job_discarded", job, "error", outcome=new, now=current)
                return False
            for name, value in fields.items():
                setattr(cr, name, value)
            cr.status, cr.error = new, error
            cr.finished_at = datetime.now(timezone.utc) if new in FINISHED else None
            await session.commit()
        if new == "review":
            logger.info("Forge job %s: in review, PR #%s", job.key, fields.get("pr_number"))
        else:
            # The reason can hold git's or gh's output: logged only redacted and cut short
            logger.warning("Forge job %s %s: %s", job.key, new, redact(error or ""))
        # What Austin reports, as it was at this moment: the request may change before it looks
        await self.status_event(job, "building", new, **(
            {"pr_url": fields.get("pr_url")} if new == "review" else {"error": redact(error or "")}))
        turns = fields.get("turns_used")
        if new == "review":
            await self.event("forge.pr_opened", job, pr_url=fields["pr_url"],
                             pr_number=fields["pr_number"], turns_used=turns)
        else:
            await self.event("forge.job_failed", job, "error", error=redact(error or ""), turns_used=turns,
                             pr_url=fields.get("pr_url"))
        return True

    async def log_model_run(self, job: Job, run: ClaudeRun, started: float, *, provider: str,
                            model: str, routing_class: str) -> None:
        """Puts the run in model_runs, next to the calls that go through LiteLLM."""
        if not run.spawned:
            return
        failure = run.failure
        await log_run(ModelRun(
            project_id=job.project_id,
            task_type="forge.lite" if job.lite else GROK_TASK_TYPE if job.grok else "forge.build",
            provider=provider, model=model[:100], routing_class=routing_class,
            data_sensitivity="low" if job.lite or job.grok else "high",  # Claude also gets private repos
            duration_ms=int((time.monotonic() - started) * 1000),
            status="failed" if failure else "ok", error=failure and failure[:200], **run.usage),
            self.sessions)

    # ── Events ────────────────────────────────────────────────────

    async def event(self, kind: str, job: Job, status: str = "ok", cost_usd=None, **payload) -> bool:
        """Whether the event was stored."""
        return await emit(kind, SOURCE, module="forge", project_id=job.project_id, actor=ACTOR,
                          status=status, cost_usd=cost_usd, payload=job.payload(**payload),
                          session_factory=self.sessions) is not None

    async def status_event(self, job: Job, old: str, new: str, **extra) -> None:
        """The same event the API emits for a status change, so the feed shows both alike."""
        await self.event("change_request.status_changed", job,
                         "error" if new == "failed" else "ok", **{"from": old, "to": new}, **extra)
