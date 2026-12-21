"""Grok reviews of new PR commits, without anyone asking: the grok-review job runs this every 15
minutes, in the API process.

Each run reviews at most one PR, the lowest-numbered one that needs it: an open PR of this repo,
not a draft, from its own branch, by the owner or the worker, whose latest commit has no "Grok
review of …" comment yet. A commit is only reviewed once it has stayed the latest for
SETTLE_SECONDS, so a quick run of pushes gets one review. A commit whose review fails is tried
again on a later run, TRIES times in all; the last failure fails the job, so the supervisor reports
it.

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
from src.grok_review import AUTHORS, REPO, NothingToReview, ReviewError, gh, one_session, review

logger = logging.getLogger(__name__)

SETTLE_SECONDS = 10 * 60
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


async def review_new_commits(now=time.monotonic) -> str | None:
    """Reviews one PR if one needs it. Returns the comment's URL, or None."""
    settings = get_settings()
    if not settings.grok_auto_review or settings.grok_reviews_per_day <= 0:
        return None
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
    if not due:
        return None
    if (done := await reviews_today()) >= settings.grok_reviews_per_day:
        logger.info("Grok reviews: %s today, the most for a day; the rest wait for tomorrow", done)
        return None
    for pr in due:
        number, commit = pr["number"], pr["headRefOid"]
        seen = (number, commit)
        if await has_review(number, commit):
            _reviewed.add(seen)
            continue
        _tries[seen] = _tries.get(seen, 0) + 1
        try:
            url = await review(number, settled=commit)
        except NothingToReview as e:
            # Final for this commit: the next due PR gets this run instead
            logger.info("Grok review of PR #%s at %s skipped: %s", number, commit[:7], e)
            _reviewed.add(seen)
            continue
        except ReviewError as e:
            logger.warning("Grok review of PR #%s at %s failed (try %s of %s): %s",
                           number, commit[:7], _tries[seen], TRIES, e)
            if _tries[seen] >= TRIES:
                raise
            return None
        _reviewed.add(seen)
        logger.info("Grok reviewed PR #%s at %s: %s", number, commit[:7], url)
        return url  # one a run: a review takes minutes
    return None
