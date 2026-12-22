"""Grok reviews of new PR commits, without anyone asking: the grok-review job runs this every 15
minutes, in the API process.

Each run reviews every PR that needs it, lowest number first: an open PR of this repo, not a
draft, from its own branch, by the owner or the worker, whose latest commit has no "Grok review
of …" comment yet. A new review starts only within START_WITHIN_SECONDS of the run's start, so the
run stays inside the job's time limit; the rest wait for the next run. A commit is only reviewed
once it has stayed the latest for SETTLE_SECONDS, so a quick run of pushes gets one review. A
commit whose review fails is tried again on a later run, TRIES times in all, and the PRs after it
still get theirs; the last failure fails the job, so the supervisor reports it.

At most GROK_REVIEWS_PER_DAY reviews a day (counted in model_runs since midnight in
APEX_TIMEZONE, hand runs included) protect the Grok plan. GROK_AUTO_REVIEW=false turns it off.
What has been seen and tried is kept in memory only: after a restart a commit waits once more,
and may be tried twice more.
"""
import json
import logging
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from src.config import get_settings
from src.db.models import ModelRun
from src import grok_review as gr
from src.grok_review import AUTHORS, REPO, NothingToReview, ReviewError, gh, one_session, review

logger = logging.getLogger(__name__)

SETTLE_SECONDS = 10 * 60
# New reviews start only this early in a run
START_WITHIN_SECONDS = 8 * 60
# The longest one review can take, every step at its time limit: six gh calls, two git calls (the
# code), and two Grok calls (the review and its check). Normally a few minutes
REVIEW_MOST_SECONDS = (6 * gr.GH_TIMEOUT + 2 * gr.GIT_TIMEOUT
                       + 2 * (gr.START_TIMEOUT + gr.GROK_TIMEOUT + gr.EXIT_TIMEOUT))
# The grok-review job's limit (src/scheduler/jobs.py) is at least this, so the last review started
# is never cut off before its comment: that would count as a failed try
TRIES = 2
PAGE = 100

# Keyed by (PR number, commit): two PRs can share a head commit, and each needs its own review
_first_seen: dict[tuple[int, str], float] = {}  # -> when it was first the latest of its PR
_tries: dict[tuple[int, str], int] = {}
_reviewed: set[tuple[int, str]] = set()  # those with a review comment


async def reviews_today() -> int:
    """Grok reviews since midnight, hand runs included. Only runs that reached Grok are logged."""
    midnight = datetime.now(ZoneInfo(get_settings().apex_timezone)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    async with one_session() as session:
        return await session.scalar(select(func.count()).select_from(ModelRun).where(
            ModelRun.task_type == "grok.review", ModelRun.created_at >= midnight))


async def open_prs() -> list[dict]:
    return json.loads(await gh("pr", "list", "-R", REPO, "--state", "open", "--limit", "100", "--json",
                               "number,author,headRefOid,isCrossRepository,isDraft,state"))


def wanted(pr: dict) -> bool:
    """The same PRs a hand run takes, without drafts. review() checks again, and the repo too."""
    return ((pr.get("author") or {}).get("login") in AUTHORS and pr.get("isCrossRepository") is False
            and pr.get("state") == "OPEN" and pr.get("isDraft") is False
            and isinstance(pr.get("headRefOid"), str) and len(pr["headRefOid"]) == 40)


async def has_review(number: int, commit: str) -> bool:
    """Whether the PR has a Grok review of this commit, posted by the owner or the worker (anyone
    else could post such a comment to stop the review)."""
    heading = f"### Grok review of {commit[:7]}"
    page = 1
    while True:
        comments = json.loads(await gh(
            "api", f"repos/{REPO}/issues/{number}/comments?per_page={PAGE}&page={page}"))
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
    prs = sorted((pr for pr in await open_prs() if wanted(pr)), key=lambda pr: pr["number"])
    latest = {(pr["number"], pr["headRefOid"]) for pr in prs}
    for memory in (_first_seen, _tries):
        for seen in memory.keys() - latest:
            del memory[seen]
    _reviewed.intersection_update(latest)
    due = []
    for pr in prs:
        seen = (pr["number"], pr["headRefOid"])
        first = _first_seen.setdefault(seen, now())
        if (now() - first >= SETTLE_SECONDS and seen not in _reviewed
                and _tries.get(seen, 0) < TRIES):
            due.append(pr)
    urls: list[str] = []
    final: ReviewError | None = None
    # Today's logged reviews at the first look, and the reviews this run has asked for since
    counted: int | None = None
    asked = 0
    for pr in due:
        number, commit = pr["number"], pr["headRefOid"]
        seen = (number, commit)
        if await has_review(number, commit):
            _reviewed.add(seen)
            continue
        logged = await reviews_today()
        if counted is None or logged < counted:  # the first look, or a new day began
            counted, asked = logged, 0
        # A review whose run could not be logged still counts
        if (done := max(logged, counted + asked)) >= settings.grok_reviews_per_day:
            logger.info("Grok reviews: %s today, the most for a day; the rest wait for tomorrow", done)
            break
        if now() - started >= START_WITHIN_SECONDS:  # after the count, which takes a moment too
            logger.info("Grok reviews: PR #%s and later wait for the next run", number)
            break
        _tries[seen] = _tries.get(seen, 0) + 1
        try:
            url = await review(number, settled=commit)
        except NothingToReview as e:
            # Final for this commit, and Grok was not asked
            logger.info("Grok review of PR #%s at %s skipped: %s", number, commit[:7], e)
            _reviewed.add(seen)
            continue
        except ReviewError as e:
            asked += 1  # it may have reached Grok
            logger.warning("Grok review of PR #%s at %s failed (try %s of %s): %s",
                           number, commit[:7], _tries[seen], TRIES, e)
            if _tries[seen] >= TRIES:
                final = final or e
            continue  # the PRs after it still get theirs
        asked += 1
        _reviewed.add(seen)
        logger.info("Grok reviewed PR #%s at %s: %s", number, commit[:7], url)
        urls.append(url)
    if final is not None:
        raise final
    return urls
