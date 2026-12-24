"""Reads Sentry: the unresolved issues of each project in SENTRY_PROJECTS that had events in the
last 24 hours, each as one bug-fix finding.

One GET per Sentry project: /api/0/organizations/{org}/issues/ with project={slug},
query=is:unresolved, statsPeriod=24h, sort=freq and limit=SENTRY_ISSUES. It needs a token that
can read issues and events (event:read), and nothing else.

How a finding is ranked (rank() below), from the issue's last 24 hours:

- critical: a fatal error (a crash), or at least CRITICAL_EVENTS events or CRITICAL_USERS users
- high: Sentry says it is escalating or regressed (came back after it was resolved), or it is new
  today with at least NEW_EVENTS events, or at least HIGH_EVENTS events or HIGH_USERS users
- medium: any other error, and an unhandled exception at any level
- low: a handled warning, info or debug message
"""
import logging
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlsplit

import httpx

from src.findings_ingest.sources import (
    Draft, SourceError, SourceRead, call_json, clean, count,
)

logger = logging.getLogger(__name__)

WINDOW = "24h"
# The issues read per Sentry project, most events first
SENTRY_ISSUES = 25
CRITICAL_EVENTS = 1000
CRITICAL_USERS = 100
HIGH_EVENTS = 100
HIGH_USERS = 20
NEW_EVENTS = 10
ISSUE_ID = re.compile(r"[0-9]{1,20}")
LEVELS = ("fatal", "error", "warning", "info", "debug")
MAX_TITLE = 200


def when(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def events_in_window(issue: dict) -> int | None:
    """The issue's events in the last 24 hours: the sum of its stats for the window, else the
    count Sentry gives for the period asked."""
    stats = issue.get("stats")
    points = stats.get(WINDOW) if isinstance(stats, dict) else None
    if isinstance(points, list) and points:
        total = 0
        for point in points:
            if not isinstance(point, list) or len(point) != 2 or count(point[1]) is None:
                break
            total += point[1]
        else:
            return total
    return count(issue.get("count"))


def rank(level: str, events: int, users: int, substatus: str | None, is_new: bool,
         unhandled: bool) -> str:
    if (level == "fatal" and events) or events >= CRITICAL_EVENTS or users >= CRITICAL_USERS:
        return "critical"
    if substatus in ("escalating", "regressed") or (is_new and events >= NEW_EVENTS) \
            or events >= HIGH_EVENTS or users >= HIGH_USERS:
        return "high"
    if level in ("fatal", "error") or unhandled:
        return "medium"
    return "low"


def issue_link(base_url: str, org: str, issue_id: str) -> str:
    """The issue's page in Sentry, made here from the org and the id (never a link from the
    answer)."""
    host = urlsplit(base_url).hostname or ""
    if host == "sentry.io" or host.endswith(".sentry.io"):
        return f"https://{org}.sentry.io/issues/{issue_id}/"
    return f"{base_url}/organizations/{org}/issues/{issue_id}/"


def plural(n: int, word: str) -> str:
    return f"{n:,} {word}{'' if n == 1 else 's'}"


def draft(project_key: str, org: str, slug: str, issue, base_url: str,
          now: datetime) -> Draft | None:
    """The finding for one issue, or None when it had no events in the window or is not in the
    shape Sentry documents."""
    if not isinstance(issue, dict):
        return None
    issue_id = issue.get("id")
    if not isinstance(issue_id, str) or not ISSUE_ID.fullmatch(issue_id):
        return None
    events = events_in_window(issue)
    if not events:
        return None
    users = count(issue.get("userCount")) or 0
    level = issue.get("level") if issue.get("level") in LEVELS else "error"
    substatus = issue.get("substatus") if isinstance(issue.get("substatus"), str) else None
    first_seen = when(issue.get("firstSeen"))
    last_seen = when(issue.get("lastSeen"))
    is_new = bool(first_seen and now - first_seen <= timedelta(hours=24))
    unhandled = issue.get("isUnhandled") is True
    severity = rank(level, events, users, substatus, is_new, unhandled)

    title = clean(issue.get("title"), 150) or "An error with no title"
    short_id = clean(issue.get("shortId"), 40) or issue_id
    culprit = clean(issue.get("culprit"), 200)
    lifetime = issue.get("lifetime") if isinstance(issue.get("lifetime"), dict) else {}
    total = count(lifetime.get("count"))

    who = f" for {plural(users, 'user')}" if users else ""
    rationale = (f"Sentry counted {plural(events, 'event')}{who} of this {level} in the last 24 "
                 f"hours ({slug}).")
    if substatus == "regressed":
        rationale += " It had been resolved in Sentry and came back."
    elif substatus == "escalating":
        rationale += " Sentry says it is escalating: far more events than usual."
    elif is_new:
        rationale += " It first happened in the last 24 hours."
    signals = [f"Sentry {short_id} in {org}/{slug}: {level}"
               + (", unhandled" if unhandled else "")
               + (f", {substatus.replace('_', ' ')}" if substatus else "")]
    events_line = f"Events in the last 24 hours: {events:,}"
    if total is not None and total > events:
        events_line += f" ({total:,} in all)"
    signals.append(events_line)
    if users:
        signals.append(f"Users affected in the last 24 hours: {users:,}")
    if first_seen and last_seen:
        signals.append(f"First seen {first_seen:%Y-%m-%d %H:%M} UTC, "
                       f"last seen {last_seen:%Y-%m-%d %H:%M} UTC")
    if culprit:
        signals.append(f"Where: {culprit}")
    signals.append(issue_link(base_url, org, issue_id))
    return Draft(
        source="sentry", project_key=project_key, ref=f"sentry {org}/{issue_id}",
        type="bug-fix", severity=severity,
        title=clean(f"Sentry: {title}", MAX_TITLE),
        rationale=rationale, signals=signals,
        suggested_action=("Open the issue in Sentry, find the cause from its stack trace and "
                          "fix it in a PR. Then resolve it in Sentry and mark this finding done."),
        expected_benefit=(f"Stops an error that reached {plural(users, 'user')} in a day."
                          if users else "Stops an error that keeps happening."),
        seen_again_at=last_seen, regressed=substatus == "regressed")


async def read_project(client: httpx.AsyncClient, base_url: str, token: str, project_key: str,
                       org: str, slug: str, now: datetime) -> list[Draft]:
    name = f"Sentry ({org}/{slug})"
    answer = await call_json(
        client, name, "GET", f"{base_url}/api/0/organizations/{quote(org)}/issues/", token,
        params={"project": slug, "query": "is:unresolved", "statsPeriod": WINDOW,
                "sort": "freq", "limit": SENTRY_ISSUES},
        statuses={400: "Sentry did not take the query; check the project in SENTRY_PROJECTS",
                  404: "no such organization or project, or the token can't see it"})
    if not isinstance(answer, list):
        raise SourceError(f"{name}'s answer was not a list of issues")
    drafts = []
    for issue in answer:
        found = draft(project_key, org, slug, issue, base_url, now)
        if found:
            drafts.append(found)
    return drafts


async def read(client: httpx.AsyncClient, settings, now: datetime | None = None) -> SourceRead:
    """Every Sentry project in SENTRY_PROJECTS. One that fails is an error of its own; the others
    are still read."""
    now = now or datetime.now(timezone.utc)
    found = SourceRead()
    if not settings.sentry_ready:
        return found
    base_url = settings.sentry_url.rstrip("/")
    for project_key, org, slug in settings.sentry_project_list:
        try:
            found.drafts.extend(await read_project(client, base_url, settings.sentry_token,
                                                   project_key, org, slug, now))
            found.read += 1
        except SourceError as e:
            logger.warning("Findings ingestor: %s", e)
            found.errors.append(str(e))
    return found
