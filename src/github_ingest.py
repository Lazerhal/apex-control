"""Sentinel's GitHub ingestor: commits, open PRs and CI of each project's repo, for the
Integrations page.

Every 30 minutes (the github-ingest job in src/scheduler/jobs.py) it reads, for each live project
whose github_repo is a GitHub repo: the repo (default branch, visibility, last push), the commits
on the default branch in the last 7 days, the newest commit and its CI, and the open PRs with the
CI of each one's newest commit. What it read goes into repo_activity, one row per project. A
repo that could not be read keeps its last good data, with the error and when it was tried.

It only reads, through `gh api` with the gh login of the user APEX runs as (the same login the
Grok reviews use; GH_CONFIG_DIR picks another one). It needs no token of its own. Off when
GITHUB_INGEST=false. Run once by hand, without waiting for the job:

    .venv/bin/python -m src.github_ingest
"""
import asyncio
import json
import logging
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import get_settings
from src.db.models import Project, RepoActivity
from src.forge_worker.runner import cut_text, run_command, scrub

logger = logging.getLogger(__name__)

INTERVAL_MINUTES = 30
# Past this, the page calls a repo's data stale: two runs missed
STALE_AFTER = timedelta(minutes=3 * INTERVAL_MINUTES)
GH_TIMEOUT = 30
COMMIT_DAYS = 7
# One page of commits: a repo with more in 7 days shows "100+"
COMMITS_PAGE = 100
PRS_PAGE = 100
# Open PRs whose CI is read, newest updated first; the others show without it
PRS_WITH_CI = 20
CHECK_RUNS_PAGE = 100
CHECK_RUNS_PAGES = 2
# Past this many seconds on one repo, the remaining PRs' CI is left unread (None), so one slow
# repo can't hold up the others or run the job past its timeout
REPO_SECONDS = 180
# The whole run: past this no further repo is started, and PRs' CI is left unread. Kept well
# inside the job's 20-minute timeout (src/scheduler/jobs.py), since a repo in progress can
# still take a few gh calls of GH_TIMEOUT each
RUN_SECONDS = 14 * 60
MAX_ERROR = 300
_clock = time.monotonic  # the tests move it

# owner/name, from https://github.com/owner/name(.git)(/), git@github.com:owner/name(.git) or
# owner/name. GitHub's own rules: an owner is letters, digits and single hyphens, a name letters,
# digits, ".", "_" and "-"
_REPO = re.compile(
    # The host in any letter case (a pasted https://GitHub.com/...); owner/name kept as written
    r"(?i:(?:https?://)?(?:www\.)?github\.com/|git@github\.com:)?"
    r"(?P<owner>[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38})/"
    r"(?P<name>[A-Za-z0-9._-]{1,100}?)(?:\.git)?/?")

# Check-run conclusions that count as failed. success, neutral, skipped and stale don't
FAILED_CONCLUSIONS = {"failure", "cancelled", "timed_out", "action_required", "startup_failure"}
# What ci_state gives, plus two of commit_ci's: partial (more check runs than were read, all of
# the read ones passed) and unknown (GitHub has no checks for that commit, say a fork PR's head)
CI_STATES = ("success", "failure", "pending", "none", "partial", "unknown")


class GitHubError(Exception):
    """Why a repo could not be read, in words safe to store and show."""


class NotFound(GitHubError):
    """GitHub's 404: no such repo or commit, or one the gh login can't see."""


class EmptyRepo(GitHubError):
    """GitHub's 409 "Git Repository is empty.": a repo with no commits yet."""


def repo_name(github_repo: str | None) -> str | None:
    """owner/name of a GitHub repo address, or None for anything else."""
    match = _REPO.fullmatch((github_repo or "").strip())
    if not match or match["name"] in (".", ".."):
        return None
    return f"{match['owner']}/{match['name']}"


def ci_state(check_runs: list[dict], status: dict | None) -> str:
    """One state for a commit, from its check runs (GitHub Actions and apps) and its commit
    statuses (the older API some services use): failure if anything failed, else pending if
    anything still runs, else success if anything ran, else none."""
    states = set()
    for run in check_runs:
        if run.get("status") != "completed":
            states.add("pending")
        elif run.get("conclusion") in FAILED_CONCLUSIONS:
            states.add("failure")
        else:
            states.add("success")
    if status and status.get("total_count"):
        combined = status.get("state")
        states.add({"failure": "failure", "error": "failure", "pending": "pending",
                    "success": "success"}.get(combined, "pending"))
    for state in ("failure", "pending", "success"):
        if state in states:
            return state
    return "none"


def one_line(text: str | None, limit: int) -> str | None:
    """The first line of a commit message or title, with its spaces evened out, cut to fit.
    NUL and half a surrogate pair can't be stored, and other control characters only garble
    the page."""
    if not isinstance(text, str) or not text:
        return None
    line = re.sub(r"[\x00-\x1f\x7f]", " ", text.split("\n", 1)[0])
    line = line.encode("utf-8", "replace").decode("utf-8")  # a lone surrogate becomes "?"
    return cut_text(" ".join(line.split()), limit - 1) or None


def when(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


async def gh_api(path: str):
    """GET one GitHub REST path through gh, as JSON."""
    config = os.environ.get("GH_CONFIG_DIR")
    try:
        result = await run_command(
            ["gh", "api", "-H", "Accept: application/vnd.github+json",
             "-H", "X-GitHub-Api-Version: 2022-11-28", path],
            cwd=tempfile.gettempdir(), timeout=GH_TIMEOUT,
            gh_config=Path(config) if config else None)
    except OSError as e:
        raise GitHubError(f"gh could not be started ({e.strerror}).") from None
    if not result.ok:
        message = result.message()
        if "HTTP 409" in message and "Git Repository is empty" in message:
            raise EmptyRepo("The repo has no commits yet.")
        if "HTTP 404" in message:
            raise NotFound("GitHub has no such repo, or the gh login can't see it.")
        if "HTTP 401" in message or "gh auth login" in message:
            raise GitHubError("gh is not logged in for the user APEX runs as (gh auth login).")
        raise GitHubError(f"gh api failed: {cut_text(scrub(message), MAX_ERROR - 20, keep_end=True)}")
    try:
        return json.loads(result.out)
    except ValueError:
        raise GitHubError("GitHub's answer was not JSON.") from None


async def commit_ci(repo: str, sha: str) -> str:
    """The commit's CI from its check runs (at most CHECK_RUNS_PAGES pages) and statuses. When
    more runs exist than were read and none of the read ones failed, it is partial: the unread
    ones may have failed."""
    runs: list[dict] = []
    total = 0
    complete = False
    for page in range(1, CHECK_RUNS_PAGES + 1):
        # filter=latest (GitHub's default, said here): only the newest run of each check, so a
        # failed attempt that a re-run passed doesn't count
        answer = await gh_api(f"repos/{repo}/commits/{sha}/check-runs?filter=latest"
                              f"&per_page={CHECK_RUNS_PAGE}&page={page}") or {}
        batch = answer.get("check_runs") or []
        runs.extend(batch)
        total = max(total, answer.get("total_count") or 0)
        # The end: a page that is not full, or as many as GitHub says there are. A missing or
        # zero total says nothing, so then only a short page ends the list
        if len(batch) < CHECK_RUNS_PAGE or (total and len(runs) >= total):
            complete = True
            break
    status = await gh_api(f"repos/{repo}/commits/{sha}/status")
    state = ci_state(runs, status)
    # Not all read and nothing failed among the read ones: the unread ones may have
    return "partial" if state in ("success", "pending") and not complete else state


async def ci_or_unknown(repo: str, sha: str) -> str:
    """One commit's CI, or unknown when GitHub has no checks for that commit (a 404, say a fork
    PR's head commit). Any other error (login, rate limit, GitHub down) fails the repo's read as
    usual, so the page and the supervisor see it."""
    try:
        return await commit_ci(repo, sha)
    except NotFound as e:
        logger.info("GitHub ingestor: CI of %s@%s not read: %s", repo, sha[:12], e)
        return "unknown"


async def count_open_prs(repo: str, first_page: int) -> tuple[int, bool]:
    """(count, capped). A first page that is not full is the count. A full one asks GitHub's
    search for the total in one call; if that fails, the count is the page, marked capped."""
    if first_page < PRS_PAGE:
        return first_page, False
    try:
        found = await gh_api("search/issues?per_page=1&q=" + quote(f"repo:{repo} is:pr is:open"))
        total = found.get("total_count") if isinstance(found, dict) else None
        # A search that timed out on GitHub's side says incomplete_results: its total may be short
        if isinstance(total, int) and total >= first_page and found.get("incomplete_results") is not True:
            return total, False
    except NotFound:
        pass
    except GitHubError as e:
        logger.info("GitHub ingestor: open PRs of %s not counted: %s", repo, e)
    return first_page, True


@dataclass
class RepoRead:
    """One repo as it was read."""
    default_branch: str
    visibility: str | None
    pushed_at: datetime | None
    last_commit_sha: str | None = None
    last_commit_message: str | None = None
    last_commit_author: str | None = None
    last_commit_at: datetime | None = None
    commits_7d: int = 0
    ci_state: str = "none"
    open_pr_count: int = 0
    open_prs_capped: bool = False  # the count is only the first page: there may be more
    open_prs: list[dict] = field(default_factory=list)


def _author(commit: dict) -> str | None:
    login = (commit.get("author") or {}).get("login")
    name = ((commit.get("commit") or {}).get("author") or {}).get("name")
    return one_line(login or name, 100)


async def read_repo(repo: str, now: datetime, run_deadline: float | None = None,
                    before: list | None = None) -> RepoRead:
    """run_deadline: when the whole run stops reading PRs' CI (see RUN_SECONDS), if sooner
    than this repo's own REPO_SECONDS. before: the open PRs as stored by the last read of this
    same repo. Those whose CI it skipped at a time limit get theirs read first, the ones
    skipped most often first; a PR skipped now keeps the CI last read for the same head
    commit."""
    skipped_before = ci_skipped(before)
    known = {(p.get("number"), p.get("sha")): p.get("ci") for p in (before or [])
             if isinstance(p, dict) and isinstance(p.get("sha"), str) and p.get("ci") in CI_STATES}
    deadline = _clock() + REPO_SECONDS
    if run_deadline is not None:
        deadline = min(deadline, run_deadline)
    info = await gh_api(f"repos/{repo}")
    branch = info.get("default_branch") or "main"
    # Stored cut to their columns; the branch is still asked for as GitHub wrote it
    read = RepoRead(default_branch=one_line(branch, 255), visibility=one_line(info.get("visibility"), 20),
                    pushed_at=when(info.get("pushed_at")))
    since = (now - timedelta(days=COMMIT_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    ref = quote(branch, safe="")
    try:
        commits = await gh_api(f"repos/{repo}/commits?sha={ref}&since={since}&per_page={COMMITS_PAGE}")
        read.commits_7d = len(commits or [])
        if not commits:  # nothing in 7 days: the newest commit is older
            commits = await gh_api(f"repos/{repo}/commits?sha={ref}&per_page=1")
    except EmptyRepo:  # no commits at all yet: a good read with nothing in it
        commits = []
    if commits:
        head = commits[0]
        read.last_commit_sha = head.get("sha")
        read.last_commit_message = one_line((head.get("commit") or {}).get("message"), 300)
        read.last_commit_author = _author(head)
        read.last_commit_at = when(((head.get("commit") or {}).get("committer") or {}).get("date"))
        if read.last_commit_sha:
            read.ci_state = await ci_or_unknown(repo, read.last_commit_sha)
    pulls = await gh_api(f"repos/{repo}/pulls?state=open&sort=updated&direction=desc"
                         f"&per_page={PRS_PAGE}") or []
    read.open_pr_count, read.open_prs_capped = await count_open_prs(repo, len(pulls))
    heads = []
    for pull in pulls:
        updated = when(pull.get("updated_at"))
        read.open_prs.append({
            "number": pull.get("number"),
            "title": one_line(pull.get("title"), 200) or "",
            "author": one_line((pull.get("user") or {}).get("login"), 100),
            "draft": bool(pull.get("draft")),
            "updated_at": updated.isoformat() if updated else None,
            "ci": None,  # not read: past PRS_WITH_CI, no head commit, or past the time limit
        })
        sha = (pull.get("head") or {}).get("sha")
        sha = sha[:64] if isinstance(sha, str) and sha else None
        read.open_prs[-1]["sha"] = sha  # what a skipped CI may be carried over for
        heads.append(sha)
    # The newest PRS_WITH_CI get their CI read: first those a time limit skipped most runs in
    # a row, then newest first, so every PR gets its turn. The list keeps GitHub's order.
    want = [n for n in range(min(len(pulls), PRS_WITH_CI)) if heads[n]]
    want.sort(key=lambda n: (-skipped_before.get(read.open_prs[n]["number"], 0), n))
    for n in want:
        pr = read.open_prs[n]
        if _clock() < deadline:
            pr["ci"] = await ci_or_unknown(repo, heads[n])
        else:
            # The time limit, not the PR (see ci_deferred). The last read's CI of this same
            # commit still shows, so a known failure doesn't vanish; a new commit shows none
            pr["ci"] = known.get((pr["number"], heads[n]))
            if pr["ci"] is not None:
                pr["ci_carried"] = True  # shown as from an earlier read
            pr["ci_skipped"] = skipped_before.get(pr["number"], 0) + 1  # runs in a row
    return read


def ci_skipped(open_prs) -> dict:
    """{PR number: runs in a row} of the PRs whose CI a stored read skipped at a time limit.
    An older read stored true for one skip."""
    if not isinstance(open_prs, list):
        return {}
    skipped = {}
    for p in open_prs:
        times = p.get("ci_skipped") if isinstance(p, dict) else None
        if times is True:
            times = 1
        if type(times) is int and times > 0:
            skipped[p.get("number")] = times
    return skipped


def ci_deferred(open_prs) -> bool:
    """True if a stored read skipped some PR's CI at a time limit (see ci_skipped in
    read_repo), so the next run reads that repo a little earlier."""
    if not isinstance(open_prs, list):
        return False
    return bool(ci_skipped(open_prs))


async def tracked_repos(db: AsyncSession) -> dict:
    """{project id: owner/name} of every live project with a GitHub repo."""
    rows = await db.execute(select(Project.id, Project.github_repo)
                            .where(Project.deleted_at.is_(None), Project.github_repo.is_not(None)))
    return {pid: name for pid, url in rows if (name := repo_name(url))}


async def store(db: AsyncSession, project_id, repo: str, now: datetime,
                read: RepoRead | None, error: str | None) -> None:
    """Saves one repo's read. A failed one keeps the last good data, unless that was of
    another repo (the project's github_repo changed)."""
    if read is not None:
        values = dict(repo=repo, default_branch=read.default_branch, visibility=read.visibility,
                      pushed_at=read.pushed_at, last_commit_sha=read.last_commit_sha,
                      last_commit_message=read.last_commit_message,
                      last_commit_author=read.last_commit_author,
                      last_commit_at=read.last_commit_at, commits_7d=read.commits_7d,
                      ci_state=read.ci_state, open_pr_count=read.open_pr_count,
                      open_prs_capped=read.open_prs_capped,
                      open_prs=read.open_prs, checked_at=now, ok_at=now, error=None)
        update = values
    else:
        values = dict(repo=repo, checked_at=now, error=error)
        old = await db.scalar(select(RepoActivity.repo).where(RepoActivity.project_id == project_id))
        # GitHub's owner/name ignore case: Lazerhal/X and lazerhal/x are the same repo
        update = values if old is None or old.lower() == repo.lower() else dict(
            values, default_branch=None, visibility=None, pushed_at=None, last_commit_sha=None,
            last_commit_message=None, last_commit_author=None, last_commit_at=None,
            commits_7d=None, ci_state=None, open_pr_count=None, open_prs_capped=False,
            open_prs=[], ok_at=None)
    # Only over a row read at the same time or before: when two runs overlap (the scheduled one
    # and a manual one), the one that started first and ends last can't write older data
    await db.execute(insert(RepoActivity).values(project_id=project_id, **values)
                     .on_conflict_do_update(index_elements=[RepoActivity.project_id],
                                            set_={**update, "updated_at": now},
                                            where=RepoActivity.checked_at <= now))
    await db.commit()


async def ingest(db: AsyncSession, now: datetime | None = None) -> dict:
    """Reads every tracked repo once. Returns {"ok": n, "failed": n}, with "left": n when the
    run's time limit stopped it before n projects."""
    now = now or datetime.now(timezone.utc)
    repos = await tracked_repos(db)
    # A project that no longer has a GitHub repo (or was deleted) keeps no row
    gone = delete(RepoActivity)
    await db.execute(gone.where(RepoActivity.project_id.not_in(list(repos))) if repos else gone)
    await db.commit()
    counts = {"ok": 0, "failed": 0}
    # Never read first, then the longest unread: if a run stops at RUN_SECONDS, the next one
    # starts with what it left. A repo whose PRs' CI a time limit skipped counts as read one
    # run earlier: it moves up, but never ahead of a repo left out for longer (a slow repo
    # that always hits the limit doesn't keep the rest from being read)
    rows = (await db.execute(select(RepoActivity.project_id, RepoActivity.checked_at,
                                    RepoActivity.open_prs, RepoActivity.repo,
                                    RepoActivity.ok_at))).all()
    head_start = timedelta(minutes=INTERVAL_MINUTES)
    checked = {pid: at - head_start if ci_deferred(prs) else at for pid, at, prs, _, _ in rows}
    # The last stored PRs of each repo (owner/name ignore case), from its newest good read
    # (ok_at; a failed read keeps the good data it had): a new project on a repo already read
    # gets them, and a project whose repo changed gets the new repo's, never its old one's
    before: dict[str, list] = {}
    for _, _, prs, name, ok_at in sorted((r for r in rows if r[4] is not None),
                                         key=lambda r: r[4]):
        before[name.lower()] = prs
    order = sorted(repos, key=lambda pid: (checked.get(pid) is not None,
                                           checked.get(pid) or now, str(pid)))
    run_deadline = _clock() + RUN_SECONDS
    # Two projects may share a repo, also written in other letter cases: it is read once
    read_cache: dict[str, RepoRead | GitHubError] = {}
    left = 0
    for project_id in order:
        repo = repos[project_id]
        key = repo.lower()
        if key not in read_cache and _clock() >= run_deadline:
            # Inside the job's timeout: this one keeps its last read and goes first next time.
            # A later project on a repo already read this run still gets that read.
            left += 1
            continue
        if key not in read_cache:
            try:
                read_cache[key] = await read_repo(repo, now, run_deadline, before.get(key))
            except GitHubError as e:
                read_cache[key] = e
            except (AttributeError, TypeError, KeyError, IndexError):
                # An answer in another shape than GitHub documents: one repo, not the whole run.
                # The traceback goes to the log, so a bug here doesn't hide as GitHub's
                logger.warning("GitHub ingestor: %s: unexpected answer", repo, exc_info=True)
                read_cache[key] = GitHubError("GitHub's answer was not in the shape expected.")
        found = read_cache[key]
        failed = isinstance(found, GitHubError)
        if failed:
            logger.warning("GitHub ingestor: %s: %s", repo, found)
        try:
            await store(db, project_id, repo, now, None if failed else found,
                        str(found)[:MAX_ERROR] if failed else None)
        except SQLAlchemyError as e:
            # One row the database refused: that project fails, the rest of the run goes on
            await db.rollback()
            failed = True
            logger.warning("GitHub ingestor: %s: could not be saved (%s)", repo, type(e).__name__)
        counts["failed" if failed else "ok"] += 1
    if left:
        # Not "every repo failed": these were not tried (run_job reads this)
        counts["left"] = left
        logger.warning("GitHub ingestor: stopped after %d s, %d project(s) left for the next run",
                       RUN_SECONDS, left)
    return counts


async def run_job() -> None:
    """The scheduled job. Raises (so the supervisor says so) only when every repo failed: then
    the cause is likely gh itself. One repo's error shows on the Integrations page."""
    if not get_settings().github_ingest:
        return
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        counts = await ingest(db)
    if all_failed(counts):
        left = f" ({counts['left']} more not tried)" if counts.get("left") else ""
        raise GitHubError(f"None of the {counts['failed']} GitHub repos tried could be read{left}; "
                          "see the Integrations page.")
    if counts["failed"]:
        logger.info("GitHub ingestor: %s", counts)


def all_failed(counts: dict) -> bool:
    """No repo could be read: every one tried failed. That holds also when the run's time limit
    left some untried, since slow failures (gh hanging until GH_TIMEOUT) are what use the time
    up; one good read is enough to say gh itself works."""
    return bool(counts["failed"]) and not counts["ok"]


async def _main() -> None:
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        counts = await ingest(db)
    left = f", {counts['left']} left for the next run" if counts.get("left") else ""
    print(f"GitHub ingestor: {counts['ok']} repo(s) read, {counts['failed']} failed{left}. "
          "Details on the Integrations page.")
    if all_failed(counts):
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(_main())
