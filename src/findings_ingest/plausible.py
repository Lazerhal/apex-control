"""Reads Plausible (self-hosted Community Edition, or Plausible's own): each site in
PLAUSIBLE_SITES, its last 7 whole days (in APEX_TIMEZONE, up to yesterday) against the 7 days
before them.

Plausible's Stats API v2: POST {PLAUSIBLE_URL}/api/v2/query with a Stats API key. The query only
reads. Two queries a site (this week, last week), and one more for the top sources when a
finding is made. Until PLAUSIBLE_URL, PLAUSIBLE_KEY and PLAUSIBLE_SITES are all set, nothing is
read and nothing fails.

Nothing is said about a site with fewer than MIN_VISITORS visitors in the earlier week: small
numbers move a lot. Otherwise, at most one visitors finding and one bounce-rate finding a week:

- critical (bug-fix): the visitors fell to NEAR_ZERO of the week before or less: the script may
  be missing, or the site down
- high (traffic-opportunity): visitors down by BIG_DROP or more
- medium (traffic-opportunity): visitors down by DROP or more
- medium (ux-improvement): bounce rate up by BOUNCE_POINTS percentage points or more
- low (traffic-opportunity): visitors up by RISE or more: worth seeing what drove it

A finding keeps being updated through its ISO week; the next week a new one may be made. A
visitors finding still open from an earlier week is updated rather than made again.
"""
import logging
from collections.abc import Container
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx

from src.findings_ingest.sources import (
    Draft, SourceError, SourceRead, call_json, clean, number,
)

logger = logging.getLogger(__name__)

METRICS = ("visitors", "pageviews", "bounce_rate", "visit_duration")
MIN_VISITORS = 50
NEAR_ZERO = 0.05
BIG_DROP = 0.40
DROP = 0.25
RISE = 0.50
BOUNCE_POINTS = 15
TOP_SOURCES = 5


def weeks(today: date) -> tuple[tuple[date, date], tuple[date, date]]:
    """This week (the 7 days up to yesterday) and the 7 days before it, as first and last day."""
    end = today - timedelta(days=1)
    start = end - timedelta(days=6)
    return (start, end), (start - timedelta(days=7), start - timedelta(days=1))


def week_key(day: date) -> str:
    year, week, _ = day.isocalendar()
    return f"{year}-W{week:02d}"


def totals(answer) -> dict[str, float]:
    """The metrics of a query with no dimensions, by name. A site with no visits at all may
    come back with no row: then every metric is 0. Raises SourceError for another shape."""
    if not isinstance(answer, dict) or not isinstance(answer.get("results"), list):
        raise SourceError("Plausible's answer was not in the shape expected")
    rows = answer["results"]
    if not rows:
        return {name: 0.0 for name in METRICS}
    values = rows[0].get("metrics") if isinstance(rows[0], dict) else None
    if not isinstance(values, list) or len(values) != len(METRICS):
        raise SourceError("Plausible's answer was not in the shape expected")
    found = {}
    for name, value in zip(METRICS, values):
        n = number(value)
        if n is None and value is None and name in ("bounce_rate", "visit_duration") \
                and found.get("visitors") == 0:
            n = 0.0  # null with no visits; with visitors a null rate is no rate at all
        if n is None or n < 0:
            # Never read as 0: against last week that would be a false "almost no visitors"
            raise SourceError(f"Plausible's {name} was not a number")
        found[name] = n
    return found


def percent(change: float) -> str:
    return f"{abs(change) * 100:.0f}%"


def duration(seconds: float) -> str:
    seconds = int(round(seconds))
    return f"{seconds // 60} min {seconds % 60} s" if seconds >= 60 else f"{seconds} s"


def week_line(label: str, span: tuple[date, date], m: dict[str, float]) -> str:
    return (f"{label} ({span[0]:%b %d} to {span[1]:%b %d}): {int(m['visitors']):,} visitors, "
            f"{int(m['pageviews']):,} pageviews, bounce rate {m['bounce_rate']:.0f}%, "
            f"visits {duration(m['visit_duration'])}")


def judge(project_key: str, site: str, today: date, now: dict, before: dict,
          sources: list[str] | None = None) -> list[Draft]:
    """The findings for one site's two weeks. sources: the top sources of this week, as lines."""
    this_week, last_week = weeks(today)
    if not has_baseline(before):
        return []
    key = week_key(this_week[1])
    change = (now["visitors"] - before["visitors"]) / before["visitors"]
    lines = [week_line("This week", this_week, now), week_line("The week before", last_week, before)]
    lines += sources or []
    drafts = []

    def add(kind: str, family_kind: str, type_: str, severity: str, title: str, rationale: str,
            action: str, benefit: str):
        drafts.append(Draft(
            source="plausible", project_key=project_key,
            ref=f"plausible {site} {family_kind} {key}", family=f"plausible {site} {family_kind} ",
            type=type_, severity=severity, title=clean(title, 200), rationale=rationale,
            signals=lines, suggested_action=action, expected_benefit=benefit))
        logger.debug("Plausible %s: %s (%s)", site, kind, severity)

    if now["visitors"] <= before["visitors"] * NEAR_ZERO:
        add("near zero", "visitors", "bug-fix", "critical",
            f"{site}: almost no visitors this week",
            f"Plausible counted {int(now['visitors']):,} visitors on {site} in the last 7 days, "
            f"against {int(before['visitors']):,} the week before. A fall this big usually means "
            "the Plausible script is missing from the pages, or the site is down.",
            "Open the site and check that it loads and that its pages still have the Plausible "
            "script. Then look at the latest deploy.",
            "Gets back the traffic, or the counting of it.")
    elif change <= -DROP:
        add("drop", "visitors", "traffic-opportunity",
            "high" if change <= -BIG_DROP else "medium",
            f"{site}: visitors down {percent(change)} this week",
            f"Plausible counted {int(now['visitors']):,} visitors on {site} in the last 7 days, "
            f"{percent(change)} fewer than the {int(before['visitors']):,} the week before.",
            "See which sources and pages lost the most in Plausible, and check Search Console "
            "for lost rankings.",
            "Finds out early why fewer people come, while it can still be won back.")
    elif change >= RISE:
        add("rise", "visitors-up", "traffic-opportunity", "low",
            f"{site}: visitors up {percent(change)} this week",
            f"Plausible counted {int(now['visitors']):,} visitors on {site} in the last 7 days, "
            f"{percent(change)} more than the {int(before['visitors']):,} the week before.",
            "See which source or page drove it in Plausible, and do more of what worked.",
            "Builds on what is already bringing people in.")
    if now["visitors"] >= MIN_VISITORS \
            and now["bounce_rate"] - before["bounce_rate"] >= BOUNCE_POINTS:
        add("bounce", "bounce", "ux-improvement", "medium",
            f"{site}: bounce rate up {now['bounce_rate'] - before['bounce_rate']:.0f} points",
            f"On {site}, {now['bounce_rate']:.0f}% of visits left after one page in the last 7 "
            f"days, against {before['bounce_rate']:.0f}% the week before.",
            "Check the main landing pages for a slow load, a broken layout or a change that "
            "made them less useful.",
            "Keeps more visitors on the site.")
    return drafts


async def query(client: httpx.AsyncClient, base_url: str, key: str, site: str, body: dict):
    return await call_json(
        client, f"Plausible ({site})", "POST", f"{base_url}/api/v2/query", key,
        body={"site_id": site, **body},
        statuses={400: "Plausible did not take the query; check the site in PLAUSIBLE_SITES",
                  404: "no Stats API v2 at PLAUSIBLE_URL (Plausible CE 2.1 or newer has it)"})


async def top_sources(client: httpx.AsyncClient, base_url: str, key: str, site: str,
                      span: tuple[date, date]) -> list[str]:
    """This week's top sources, as one line. Empty if they could not be read: they only add to
    a finding that is made anyway."""
    try:
        answer = await query(client, base_url, key, site, {
            "metrics": ["visitors"], "dimensions": ["visit:source"],
            "date_range": [span[0].isoformat(), span[1].isoformat()],
            "order_by": [["visitors", "desc"]]})
    except SourceError as e:
        logger.info("Findings ingestor: top sources of %s not read: %s", site, e)
        return []
    rows = answer.get("results") if isinstance(answer, dict) else None
    parts = []
    for row in (rows if isinstance(rows, list) else [])[:TOP_SOURCES]:
        if not isinstance(row, dict):
            continue
        dims, values = row.get("dimensions"), row.get("metrics")
        if isinstance(dims, list) and dims and isinstance(values, list) and values:
            visitors = number(values[0])
            name = clean(dims[0], 60)
            if name and visitors is not None:
                parts.append(f"{name} {int(visitors):,}")
    return [f"Top sources this week: {', '.join(parts)}"] if parts else []


def has_baseline(before: dict) -> bool:
    """Whether the earlier week has enough visitors for the two weeks to say anything. Without
    it, no finding also means nothing: the site is not "back to normal"."""
    return before["visitors"] >= MIN_VISITORS


async def read_site(client: httpx.AsyncClient, base_url: str, key: str, project_key: str,
                    site: str, today: date) -> tuple[list[Draft], bool]:
    """The site's findings, and whether its two weeks could be compared (has_baseline)."""
    this_week, last_week = weeks(today)
    numbers = []
    for span in (this_week, last_week):
        answer = await query(client, base_url, key, site, {
            "metrics": list(METRICS), "date_range": [span[0].isoformat(), span[1].isoformat()]})
        numbers.append(totals(answer))
    drafts = judge(project_key, site, today, *numbers)
    if drafts:
        sources = await top_sources(client, base_url, key, site, this_week)
        if sources:
            drafts = judge(project_key, site, today, *numbers, sources=sources)
    return drafts, has_baseline(numbers[1])


async def read(client: httpx.AsyncClient, settings, now: datetime | None = None,
               skip: Container[str] = ()) -> SourceRead:
    """Every site in PLAUSIBLE_SITES but those of the APEX projects in skip (keys). One that fails is
    an error of its own; the others are still read."""
    found = SourceRead()
    if not settings.plausible_ready:
        return found
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(ZoneInfo(settings.apex_timezone)).date()
    base_url = settings.plausible_url.rstrip("/")
    for project_key, site in settings.plausible_site_list:
        if project_key.upper() in skip:
            continue
        try:
            drafts, compared = await read_site(client, base_url, settings.plausible_key,
                                               project_key, site, today)
        except SourceError as e:
            logger.warning("Findings ingestor: %s", e)
            found.errors.append(str(e))
            continue
        found.drafts.extend(drafts)
        found.read += 1
        found.keys.append(project_key)
        if compared:
            found.covered.append((project_key, f"plausible {site} "))
    return found
