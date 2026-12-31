"""Grok reviews of new PR commits, without anyone asking: the grok-review job looks every 5 minutes,
in the API process.

Each look finds every PR that needs a review: an open PR of a repo on Grok's list
(src/grok_repos.py), not a draft, from its own branch, by the owner or the worker, whose latest
commit has no "Grok review of …" comment yet. A commit is only reviewed once it has been the
latest for SETTLE_SECONDS, so a quick run of pushes gets one review. The longest waiting goes first.

The reviews run in the background, at most GROK_REVIEWS_AT_ONCE of them, so a long one never keeps
the next look from noticing new commits. When one ends, another look starts the next right away.
A PR never has two reviews at the same time, a hand run included (only_review() in
src/grok_review.py). A review that fails is tried again RETRY_SECONDS later, TRIES times in all, and
the other PRs still get theirs meanwhile. One that is given up on fails the job for REPORT_SECONDS,
so the supervisor reports it, and so does a repo whose PRs cannot be read (the others go on).

At most GROK_REVIEWS_PER_DAY reviews a day (counted in model_runs since midnight in
APEX_TIMEZONE, hand runs included, plus this process's reviews that reached Grok but could not be
logged, plus those running now) protect the Grok plan. GROK_AUTO_REVIEW=false turns it off.
GROK_REVIEWS_PER_DAY is 100 unless .env says otherwise.
What has been seen and tried is kept in memory only: a review that a restart cuts off starts over
after it, and a commit may be tried twice more.
"""
import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from src.config import get_settings
from src.db.models import ModelRun
from src import grok_review as gr
from src.grok_review import (AUTHORS, AlreadyReviewed, AlreadyRunning, NothingToReview, Repo,
                             ReviewError, gh, has_review, one_session, review)
from src.scheduler.jobs import StillFailing

logger = logging.getLogger(__name__)

SETTLE_SECONDS = 3 * 60
# About the longest one review takes with its main steps at their time limits: six gh calls, two
# git calls (the code) and two Grok calls (the review and its check). Normally a few minutes
REVIEW_MOST_SECONDS = (6 * gr.GH_TIMEOUT + 2 * gr.GIT_TIMEOUT + gr.GROK_TIMEOUT + gr.CHECK_TIMEOUT
                       + 2 * gr.EXIT_TIMEOUT)
# A review that takes longer than this is stopped, and that counts as a try. Per-file git calls and
# a wait for another run's copy of the repo come on top of the above
REVIEW_LIMIT_SECONDS = 60 * 60
LOOK_LIMIT_SECONDS = 10 * 60  # a few gh calls, 60 seconds each at most
TRIES = 2
RETRY_SECONDS = 15 * 60  # what made a review fail (Grok, GitHub) gets this long to pass
# The supervisor looks every 20 minutes at how each job's last run went, and this job runs far
# more often: the job goes on failing this long, so that one look sees it
REPORT_SECONDS = 25 * 60
STOP_SECONDS = 15  # Grok gets 10 to end by itself (STOP_GRACE_SECONDS in src/forge_worker/runner.py)

# Keyed by (repo, PR number, commit): two PRs can share a head commit, and each needs its own
# review; the repo in lower case
Seen = tuple[str, int, str]
_first_seen: dict[Seen, float] = {}  # -> since when it is known to be the latest of its PR
_tries: dict[Seen, int] = {}
_wait_until: dict[Seen, float] = {}  # -> no new try before this
_reviewed: set[Seen] = set()  # those with a review comment
_given_up: dict[Seen, tuple[float, str]] = {}  # -> when, and what the job says about it
_reported: set[str] = set()  # what the job's last run failed for
_running: set[tuple[str, int]] = set()  # the PRs being reviewed now: (repo, number)
_tasks: set[asyncio.Task] = set()  # asyncio itself keeps no hold on running tasks
_looking = asyncio.Lock()  # one look at a time, or two could start the same review


async def reviews_today_in(session) -> int:
    """Grok reviews since midnight, hand runs included. Only runs that reached Grok are logged."""
    midnight = datetime.now(ZoneInfo(get_settings().apex_timezone)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    return await session.scalar(select(func.count()).select_from(ModelRun).where(
        ModelRun.task_type == "grok.review", ModelRun.created_at >= midnight))


async def reviews_today() -> int:
    async with one_session() as session:
        return await reviews_today_in(session)


async def open_prs(repo: str) -> list[dict]:
    """The repo's open PRs, each with its repo."""
    prs = json.loads(await gh("pr", "list", "-R", repo, "--state", "open", "--limit", "100", "--json",
                              "number,author,headRefOid,isCrossRepository,isDraft,state,updatedAt"))
    return [{**pr, "repo": repo} for pr in prs]


def wanted(pr: dict) -> bool:
    """The same PRs a hand run takes, without drafts. review() checks again, and the repo too."""
    return ((pr.get("author") or {}).get("login") in AUTHORS and pr.get("isCrossRepository") is False
            and pr.get("state") == "OPEN" and pr.get("isDraft") is False
            and isinstance(pr.get("headRefOid"), str) and len(pr["headRefOid"]) == 40)


def _seen(pr: dict) -> Seen:
    return (pr["repo"].lower(), pr["number"], pr["headRefOid"])


def _name(pr: dict) -> str:
    return f"{pr['repo']} PR #{pr['number']} at {pr['headRefOid'][:7]}"


def _untouched(pr: dict) -> float:
    """How many seconds nothing has happened to the PR. A push is an update of the PR, so its
    latest commit has been there at least this long. 0 if GitHub does not say."""
    try:
        updated = datetime.fromisoformat(pr["updatedAt"])
        return max(0.0, (datetime.now(timezone.utc) - updated).total_seconds())
    except (KeyError, TypeError, ValueError):
        return 0.0


async def review_new_commits(now=time.monotonic) -> None:
    """What the grok-review job runs: one look. Raises for the reviews given up on lately and the
    repos that could not be read, so that the supervisor reports them all."""
    try:
        problems = await _look(now)
    except Exception as e:
        # Something else stopped the look (gh, the database): the PRs given up on are named too
        if given_up := _given_up_lately(now()):
            raise ReviewError("; ".join([*given_up, f"then {type(e).__name__}: {e}"])) from e
        raise
    problems = [*_given_up_lately(now()), *problems]
    new = set(problems) - _reported
    _reported.clear()
    _reported.update(problems)
    if problems:
        raise (ReviewError if new else StillFailing)("; ".join(problems))


def _given_up_lately(at: float) -> list[str]:
    for seen in [seen for seen, (when, _) in _given_up.items() if at - when >= REPORT_SECONDS]:
        del _given_up[seen]
    return [text for _, text in _given_up.values()]


async def _look(now) -> list[str]:
    """Starts a review of each PR that needs one, as many as may run at once and within the daily
    limit. Returns what to say about each repo whose PRs could not be read. Its time limit starts
    when its turn comes: a look that hangs would keep all others waiting."""
    async with _looking, asyncio.timeout(LOOK_LIMIT_SECONDS):
        settings = get_settings()
        if not settings.grok_auto_review or settings.grok_reviews_per_day <= 0:
            return []
        allowed = await gr.allowed_repos()
        prs: list[dict] = []
        unread: list[str] = []
        read: set[str] = set()  # the repos that could be read, their names in lower case
        for repo in sorted(allowed.values(), key=lambda repo: repo.name.lower()):
            try:
                prs += sorted((pr for pr in await open_prs(repo.name) if wanted(pr)),
                              key=lambda pr: pr["number"])
                read.add(repo.name.lower())
            except (ReviewError, ValueError) as e:
                logger.warning("Grok reviews: the PRs of %s could not be read: %s", repo.name, e)
                unread.append(f"{repo.name}: its PRs could not be read ({e})")
        # What is out of date is forgotten. What is known of a repo that was not read stays: also of
        # one missing from allowed_repos(), which has only one repo while the database is down
        latest = {_seen(pr) for pr in prs}
        for memory in (_first_seen, _tries, _wait_until, _given_up):
            for seen in memory.keys() - latest:
                if seen[0] in read:
                    del memory[seen]
        for seen in _reviewed - latest:
            if seen[0] in read:
                _reviewed.discard(seen)
        for pr in prs:
            _first_seen.setdefault(_seen(pr), now() - _untouched(pr))
        # The longest waiting first, across repos: a busy repo early in the list can't keep the
        # others waiting (sort keeps repo order for a tie)
        for pr in sorted(filter(lambda pr: _due(pr, now()), prs), key=lambda pr: _first_seen[_seen(pr)]):
            if not await _start(pr, settings, allowed, now):
                break  # no room, or the day's limit: the rest wait
        return unread


def _due(pr: dict, at: float) -> bool:
    seen = _seen(pr)
    return (at - _first_seen[seen] >= SETTLE_SECONDS and seen not in _reviewed
            and _tries.get(seen, 0) < TRIES and at >= _wait_until.get(seen, at)
            and seen[:2] not in _running)


async def _start(pr: dict, settings, allowed: dict[str, Repo], now) -> bool:
    """Starts the PR's review in the background, unless it has one by now. False when no more
    reviews can start for now."""
    seen = _seen(pr)
    if len(_running) >= settings.grok_reviews_at_once:
        return False
    try:
        reviewed = await has_review(pr["repo"], pr["number"], pr["headRefOid"])
    except (ReviewError, ValueError) as e:
        _tries[seen] = _tries.get(seen, 0) + 1
        _failed(pr, f"its comments could not be read ({e})", now)
        return True
    if reviewed:
        _reviewed.add(seen)
        return True
    # One that runs may be logged already (while its points are checked): then it counts twice for
    # a moment, which can only make a review wait. They are counted first: one that is logged and
    # ends during the query would be in neither count
    running = len(_running)
    done = await reviews_today() + gr.unlogged_today() + running
    if done >= settings.grok_reviews_per_day:
        logger.info("Grok reviews: %s today, the most for a day; the rest wait", done)
        return False
    _tries[seen] = _tries.get(seen, 0) + 1
    _running.add(seen[:2])
    task = asyncio.create_task(_review_then_look(pr, allowed, now))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return True


async def _review_then_look(pr: dict, allowed: dict[str, Repo], now) -> None:
    try:
        await _review_one(pr, allowed, now)
    finally:
        _running.discard(_seen(pr)[:2])
    try:
        await _look(now)  # there is room for the next one now
    except Exception as e:
        # The job's next run meets the same trouble if it lasts, and reports it
        logger.warning("Grok reviews: the look after %s failed (%s)", _name(pr), type(e).__name__)


async def _review_one(pr: dict, allowed: dict[str, Repo], now) -> None:
    seen = _seen(pr)
    try:
        url = await asyncio.wait_for(
            review(pr["number"], settled=pr["headRefOid"], repo=pr["repo"], allowed=allowed),
            REVIEW_LIMIT_SECONDS)
    except AlreadyReviewed:
        _reviewed.add(seen)
    except AlreadyRunning:
        # A hand run has it: not a try. Unless that one posts its review, a later look starts it
        if seen in _tries:
            _tries[seen] -= 1
            _wait_until[seen] = now() + SETTLE_SECONDS
    except NothingToReview as e:
        # Final for this commit, and Grok was not asked
        logger.info("Grok review of %s skipped: %s", _name(pr), e)
        _reviewed.add(seen)
    except TimeoutError:
        _failed(pr, f"it took longer than {REVIEW_LIMIT_SECONDS // 60} minutes", now)
    except ReviewError as e:
        _failed(pr, str(e), now)
    except Exception as e:
        logger.exception("Grok review of %s broke", _name(pr))
        _failed(pr, type(e).__name__, now)
    else:
        _reviewed.add(seen)
        logger.info("Grok reviewed %s: %s", _name(pr), url)


def _failed(pr: dict, why: str, now) -> None:
    """Notes a failed try: the next one waits a while, and after the last one the PR is given up
    on, until it gets a new commit."""
    seen = _seen(pr)
    tries = _tries.get(seen)
    if tries is None:  # it is no longer the PR's latest commit, or the PR was closed
        logger.info("Grok review of %s failed, and it is out of date: %s", _name(pr), why)
        return
    logger.warning("Grok review of %s failed (try %s of %s): %s", _name(pr), tries, TRIES, why)
    _wait_until[seen] = now() + RETRY_SECONDS
    if tries >= TRIES:
        _given_up[seen] = (now(), f"{_name(pr)}: {why}")


async def stop_reviews() -> None:
    """When the scheduler stops: the reviews are no scheduler jobs, so they are stopped here. The
    next start reviews those commits again."""
    if not _tasks:
        return
    for task in list(_tasks):
        task.cancel()
    _, pending = await asyncio.wait(list(_tasks), timeout=STOP_SECONDS)
    if pending:
        logger.warning("%s Grok reviews didn't stop within %s s", len(pending), STOP_SECONDS)
