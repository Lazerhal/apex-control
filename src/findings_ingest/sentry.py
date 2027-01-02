"""Reads Sentry: the unresolved issues of each project in SENTRY_PROJECTS that had events in the
last 24 hours, each as one bug-fix finding.

One GET per Sentry project: /api/0/projects/{org}/{project}/issues/ with
query="is:unresolved lastSeen:-24h", statsPeriod=24h, sort=freq and limit=SENTRY_ISSUES. That is
the endpoint that takes the project by its slug with nothing but event:read (Sentry calls it
deprecated in favour of the organization's issues, which wants the project's numeric id and so
one more scope to look it up). The token needs event:read and nothing else.

Events in the last 24 hours come from the issue's 24h stats only. Sentry's userCount is not
limited to that window, so users count towards the rank only for an issue first seen in the last
24 hours, when all of them are. How a finding is ranked (rank() below):

- critical: a fatal error (a crash), or at least CRITICAL_EVENTS events in 24 hours, or a new
  issue with at least CRITICAL_USERS users
- high: Sentry says it is escalating or regressed (came back after it was resolved), or it is new
  with at least NEW_EVENTS events or HIGH_USERS users, or at least HIGH_EVENTS events in 24 hours
- medium: any other error, and an unhandled exception at any level
- low: a handled warning, info or debug message
"""
import logging
import re
from collections.abc import Container
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlsplit

import httpx

from src.findings_ingest.sources import (
    Draft, SourceError, SourceRead, call_json, clean, count,
)

logger = logging.getLogger(__name__)

WINDOW = "24h"
# The issues read per Sentry project, most events first. A project with this many is "partly
# read": an open finding whose issue is not among them may still be happening
SENTRY_ISSUES = 100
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
    """The issue's events in the last 24 hours: the sum of its 24h stats. None when they are
    missing or not counts: the issue's other counts are not for that window."""
    stats = issue.get("stats")
    points = stats.get(WINDOW) if isinstance(stats, dict) else None
    if not isinstance(points, list):
        return None
    total = 0
    for point in points:
        n = count(point[1]) if isinstance(point, list) and len(point) == 2 else None
        if n is None:
            return None
        total += n
    return total


def rank(level: str, events: int, users: int, substatus: str | None, is_new: bool,
         unhandled: bool) -> str:
    """users counts only for a new issue: otherwise Sentry's count reaches past the 24 hours."""
    recent_users = users if is_new else 0
    if (level == "fatal" and events) or events >= CRITICAL_EVENTS \
            or recent_users >= CRITICAL_USERS:
        return "critical"
    if substatus in ("escalating", "regressed") or (is_new and events >= NEW_EVENTS) \
            or events >= HIGH_EVENTS or recent_users >= HIGH_USERS:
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


class Unreadable(ValueError):
    """An issue not in the shape Sentry documents: its events can't be told."""


def draft(project_key: str, org: str, slug: str, issue, base_url: str,
          now: datetime) -> Draft | None:
    """The finding for one issue, or None when it had no events in the window. Raises
    Unreadable for an issue not in the shape Sentry documents."""
    if not isinstance(issue, dict):
        raise Unreadable("not an object")
    issue_id = issue.get("id")
    if not isinstance(issue_id, str) or not ISSUE_ID.fullmatch(issue_id):
        raise Unreadable("no id")
    events = events_in_window(issue)
    if events is None:
        raise Unreadable("no 24h stats")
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

    who = f" for {plural(users, 'user')}" if users and is_new else ""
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
        signals.append(f"Users affected: {users:,}"
                       + (" (all in the last 24 hours)" if is_new else " (Sentry's count, not only today)"))
    if first_seen and last_seen:
        signals.append(f"First seen {first_seen:%Y-%m-%d %H:%M} UTC, "
                       f"last seen {last_seen:%Y-%m-%d %H:%M} UTC")
    if culprit:
        signals.append(f"Where: {culprit}")
    signals.append(issue_link(base_url, org, issue_id))
    return Draft(
        source="sentry", project_key=project_key, ref=f"sentry {org}/{slug}/{issue_id}",
        type="bug-fix", severity=severity,
        title=clean(f"Sentry: {title}", MAX_TITLE),
        rationale=rationale, signals=signals,
        suggested_action=("Open the issue in Sentry, find the cause from its stack trace and "
                          "fix it in a PR. Then resolve it in Sentry and mark this finding done."),
        expected_benefit=(f"Stops an error that has reached {plural(users, 'user')}."
                          if users else "Stops an error that keeps happening."),
        seen_again_at=last_seen, regressed=substatus == "regressed")


async def read_project(client: httpx.AsyncClient, base_url: str, token: str, project_key: str,
                       org: str, slug: str, now: datetime) -> tuple[list[Draft], bool]:
    """The project's findings, and whether every issue it had in the window was read: fewer
    than SENTRY_ISSUES came back, and each of them could be read."""
    name = f"Sentry ({org}/{slug})"
    answer = await call_json(
        client, name, "GET", f"{base_url}/api/0/projects/{quote(org)}/{quote(slug)}/issues/", token,
        params={"query": f"is:unresolved lastSeen:-{WINDOW}", "statsPeriod": WINDOW,
                "sort": "freq", "limit": SENTRY_ISSUES},
        statuses={400: "Sentry did not take the query; check the project in SENTRY_PROJECTS",
                  404: "no such organization or project, or the token can't see it"})
    if not isinstance(answer, list):
        raise SourceError(f"{name}'s answer was not a list of issues")
    drafts, unreadable = [], 0
    for issue in answer:
        try:
            found = draft(project_key, org, slug, issue, base_url, now)
        except Unreadable as e:
            unreadable += 1
            logger.warning("Findings ingestor: %s: an issue not read (%s)", name, e)
            continue
        except (AttributeError, TypeError, KeyError, IndexError, ValueError, OverflowError):
            # One issue in another shape than Sentry documents: that issue, not the project.
            # The traceback goes to the log, so a bug here doesn't hide as Sentry's
            unreadable += 1
            logger.warning("Findings ingestor: %s: an issue in an unexpected shape", name,
                           exc_info=True)
            continue
        if found:
            drafts.append(found)
    # An issue that could not be read may be one of the open findings: then nothing here says
    # the others have stopped
    return drafts, len(answer) < SENTRY_ISSUES and not unreadable


def scope(org: str, slug: str) -> str:
    """The start of the ref of every finding of one Sentry project."""
    return f"sentry {org}/{slug}/"


async def read(client: httpx.AsyncClient, settings, now: datetime | None = None,
               skip: Container[str] = ()) -> SourceRead:
    """Every Sentry project in SENTRY_PROJECTS but those of the APEX projects in skip (keys). One that
    fails is an error of its own; the others are still read."""
    now = now or datetime.now(timezone.utc)
    found = SourceRead()
    if not settings.sentry_ready:
        return found
    base_url = settings.sentry_url.rstrip("/")
    for project_key, org, slug in settings.sentry_project_list:
        if project_key.upper() in skip:
            continue
        try:
            drafts, whole = await read_project(client, base_url, settings.sentry_token,
                                               project_key, org, slug, now)
        except SourceError as e:
            logger.warning("Findings ingestor: %s", e)
            found.errors.append(str(e))
            continue
        found.drafts.extend(drafts)
        found.read += 1
        found.keys.append(project_key)
        if whole:
            found.covered.append((project_key, scope(org, slug)))
    return found
