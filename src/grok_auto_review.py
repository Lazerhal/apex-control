"""Grok reviews of new PR commits, without anyone asking: the grok-review job runs this every 15
minutes, in the API process.

Each run reviews every PR that needs it, repo by repo, lowest number first: an open PR of a repo
on Grok's list (src/grok_repos.py), not a draft, from its own branch, by the owner or the worker,
whose latest commit has no "Grok review of …" comment yet. A repo whose PRs cannot be read does not
stop the others; it is named when the run ends, so the supervisor reports it. A new review starts only within START_WITHIN_SECONDS of the run's start, so the
run stays inside the job's time limit; the rest wait for the next run. A commit is only reviewed
once it has stayed the latest for SETTLE_SECONDS, so a quick run of pushes gets one review. A
commit whose review fails is tried again on a later run, TRIES times in all, and the PRs after it
still get theirs; the last failure fails the job, so the supervisor reports it.

At most GROK_REVIEWS_PER_DAY reviews a day (counted in model_runs since midnight in
APEX_TIMEZONE, hand runs included, plus this process's reviews that reached Grok but could not be
logged) protect the Grok plan. GROK_AUTO_REVIEW=false turns it off.
GROK_REVIEWS_PER_DAY is 100 unless .env says otherwise.
What has been seen and tried is kept in memory only: after a restart a commit waits once more,
and may be tried twice more.
"""
import asyncio
import json
import logging
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from src.config import get_settings
from src.db.models import ModelRun
from src import grok_review as gr
from src.grok_review import AUTHORS, NothingToReview, Repo, ReviewError, gh, one_session, review

logger = logging.getLogger(__name__)

SETTLE_SECONDS = 10 * 60
# New reviews start only this early in a run
START_WITHIN_SECONDS = 8 * 60
# About the longest one review takes with its main steps at their time limits: six gh calls, two
# git calls (the code) and two Grok calls (the review and its check). Normally a few minutes. The
# grok-review job's limit (src/scheduler/jobs.py) leaves room for this after the start window. It
# is not a hard bound (per-file git calls come on top): a review the limit still cuts off counts
# as a try
REVIEW_MOST_SECONDS = (6 * gr.GH_TIMEOUT + 2 * gr.GIT_TIMEOUT
                       + 2 * (gr.START_TIMEOUT + gr.GROK_TIMEOUT + gr.EXIT_TIMEOUT))
TRIES = 2
PAGE = 100

# Keyed by (repo, PR number, commit): two PRs can share a head commit, and each needs its own
# review; the repo in lower case
Seen = tuple[str, int, str]
_first_seen: dict[Seen, float] = {}  # -> when it was first the latest of its PR
_tries: dict[Seen, int] = {}
_reviewed: set[Seen] = set()  # those with a review comment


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
                              "number,author,headRefOid,isCrossRepository,isDraft,state"))
    return [{**pr, "repo": repo} for pr in prs]


def wanted(pr: dict) -> bool:
    """The same PRs a hand run takes, without drafts. review() checks again, and the repo too."""
    return ((pr.get("author") or {}).get("login") in AUTHORS and pr.get("isCrossRepository") is False
            and pr.get("state") == "OPEN" and pr.get("isDraft") is False
            and isinstance(pr.get("headRefOid"), str) and len(pr["headRefOid"]) == 40)


def _seen(pr: dict) -> Seen:
    return (pr["repo"].lower(), pr["number"], pr["headRefOid"])


async def has_review(repo: str, number: int, commit: str) -> bool:
    """Whether the PR has a Grok review of this commit, posted by the owner or the worker (anyone
    else could post such a comment to stop the review)."""
    heading = f"### Grok review of {commit[:7]}"
    page = 1
    while True:
        comments = json.loads(await gh(
            "api", f"repos/{repo}/issues/{number}/comments?per_page={PAGE}&page={page}"))
        if any((comment.get("user") or {}).get("login") in AUTHORS
               and str(comment.get("body", "")).startswith(heading) for comment in comments):
            return True
        if len(comments) < PAGE:
            return False
        page += 1


async def review_new_commits(now=time.monotonic) -> list[str]:
    """Reviews every PR that needs it, within the daily limit. Returns the comments' URLs."""
    settings = get_settings()
    if not settings.grok_auto_review or settings.grok_reviews_per_day <= 0:
        return []
    started = now()
    allowed = await gr.allowed_repos()
    prs: list[dict] = []
    unread: list[str] = []  # repos whose PRs could not be read
    kept: set[str] = set()  # their names in lower case: what is known of them stays
    for repo in sorted(allowed.values(), key=lambda repo: repo.name.lower()):
        try:
            prs += sorted((pr for pr in await open_prs(repo.name) if wanted(pr)),
                          key=lambda pr: pr["number"])
        except (ReviewError, ValueError) as e:
            logger.warning("Grok reviews: the PRs of %s could not be read: %s", repo.name, e)
            unread.append(f"{repo.name}: its PRs could not be read ({e})")
            kept.add(repo.name.lower())
    latest = {_seen(pr) for pr in prs}
    for memory in (_first_seen, _tries):
        for seen in memory.keys() - latest:
            if seen[0] not in kept:
                del memory[seen]
    for seen in _reviewed - latest:
        if seen[0] not in kept:
            _reviewed.discard(seen)
    due = []
    for pr in prs:
        seen = _seen(pr)
        first = _first_seen.setdefault(seen, now())
        if (now() - first >= SETTLE_SECONDS and seen not in _reviewed
                and _tries.get(seen, 0) < TRIES):
            due.append(pr)
    # The longest waiting first, across repos: a busy repo early in the list can't keep the
    # others waiting for the next run, and the next (sort keeps repo order for a tie)
    due.sort(key=lambda pr: _first_seen[_seen(pr)])
    urls: list[str] = []
    final: list[str] = list(unread)  # the PRs whose last try failed, and the repos not read
    try:
        for pr in due:
            if url := await _review_one(pr, settings, now, started, final, allowed):
                urls.append(url)
            elif url is None:
                break  # the day's limit, or the start window: the rest wait
    except Exception as e:
        # Something else stopped the run (gh, the database): the PRs given up on are named too
        if final:
            raise ReviewError("; ".join([*final, f"then {type(e).__name__}: {e}"])) from e
        raise
    except BaseException:
        if final:  # cut off by the job's limit
            logger.error("Grok reviews given up on: %s", "; ".join(final))
        raise
    if final:
        # Every PR that is given up on is named, so the supervisor reports them all
        raise ReviewError("; ".join(final))
    return urls


async def _review_one(pr: dict, settings, now, started: float, final: list[str],
                      allowed: dict[str, Repo]) -> str | None:
    """Reviews one due PR. Returns the comment's URL; "" when this PR is done with for this run
    (reviewed already, nothing to review, or failed); None when no more reviews start in it."""
    repo, number, commit = pr["repo"], pr["number"], pr["headRefOid"]
    seen = _seen(pr)
    name = f"{repo} PR #{number}"
    try:
        reviewed = await has_review(repo, number, commit)
    except ReviewError as e:
        # Its comments could not be read: a try used up, and the PRs after it still get theirs
        _tries[seen] = _tries.get(seen, 0) + 1
        logger.warning("Grok review of %s at %s: its comments could not be read (try %s of %s): %s",
                       name, commit[:7], _tries[seen], TRIES, e)
        if _tries[seen] >= TRIES:
            final.append(f"{name} at {commit[:7]}: its comments could not be read ({e})")
        return ""
    if reviewed:
        _reviewed.add(seen)
        return ""
    # A review that reached Grok but could not be logged still counts
    if (done := await reviews_today() + gr.unlogged_today()) >= settings.grok_reviews_per_day:
        logger.info("Grok reviews: %s today, the most for a day; the rest wait for tomorrow", done)
        return None
    if now() - started >= START_WITHIN_SECONDS:  # after the count, which takes a moment too
        logger.info("Grok reviews: %s and later wait for the next run", name)
        return None
    _tries[seen] = _tries.get(seen, 0) + 1
    try:
        url = await review(number, settled=commit, repo=repo, allowed=allowed)
    except NothingToReview as e:
        # Final for this commit, and Grok was not asked
        logger.info("Grok review of %s at %s skipped: %s", name, commit[:7], e)
        _reviewed.add(seen)
        return ""
    except ReviewError as e:
        logger.warning("Grok review of %s at %s failed (try %s of %s): %s",
                       name, commit[:7], _tries[seen], TRIES, e)
        if _tries[seen] >= TRIES:
            final.append(f"{name} at {commit[:7]}: {e}")
        return ""  # the PRs after it still get theirs
    except asyncio.CancelledError:
        # Cut off by the job's limit: a try all the same, so a review that always runs too long
        # is given up on, not started again on every run ahead of the others
        logger.error("Grok review of %s at %s cut off by the job's limit (try %s of %s)",
                     name, commit[:7], _tries[seen], TRIES)
        raise
    _reviewed.add(seen)
    logger.info("Grok reviewed %s at %s: %s", name, commit[:7], url)
    return url
