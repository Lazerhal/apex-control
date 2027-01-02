"""Reads PostHog (PostHog Cloud, the free tier): each project in POSTHOG_PROJECTS, its app's
funnel events over the last 7 whole days (in APEX_TIMEZONE, up to yesterday) against the 7 days
before them.

PostHog's query API: POST {POSTHOG_URL}/api/projects/{id}/query/ with a personal API key that has
only Query: Read on that project. One HogQL query a project, which only reads: how many of each
funnel event fell in each week. Until POSTHOG_KEY and POSTHOG_PROJECTS are both set, nothing is
read and nothing fails.

The events are the ones DIY Cut List sends (project-planner, client/src/lib/analytics.js):
$pageview, plan_generated, upgrade_prompt_shown, upgrade_clicked and checkout_started. Nothing is
said about a project with fewer than MIN_PAGEVIEWS page views in the earlier week: small numbers
move a lot. Otherwise, at most one finding of each kind a week:

- critical (bug-fix): page views fell to NEAR_ZERO of the week before or less: the PostHog key
  may be gone from the site, or the site down
- high (bug-fix): page views held up but plans made fell to NEAR_ZERO or less: making plans
  may be broken
- high (ux-improvement): plans made down by BIG_DROP or more, page views not
- medium (ux-improvement): plans made down by DROP or more, page views not
- medium (monetisation): of the people shown the upgrade prompt, the share who started checkout
  fell by CHECKOUT_POINTS percentage points or more (with MIN_PROMPTS prompts in each week)
- low (traffic-opportunity): plans made up by RISE or more: worth seeing what drove it

A finding keeps being updated through its ISO week; the next week a new one may be made. A
finding of the same kind still open from an earlier week is updated rather than made again.
"""
import asyncio
import logging
from fractions import Fraction
from time import monotonic  # datetime's time is imported below
from collections.abc import Container
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx

from src.findings_ingest.plausible import percent, week_key, weeks
from src.findings_ingest.sources import Draft, SourceError, SourceRead, call_json, count

logger = logging.getLogger(__name__)

PAGEVIEW = "$pageview"
PLANS = "plan_generated"
PROMPTS = "upgrade_prompt_shown"
CLICKS = "upgrade_clicked"
CHECKOUTS = "checkout_started"
EVENTS = (PAGEVIEW, PLANS, PROMPTS, CLICKS, CHECKOUTS)
# PostHog may hold a query up to 30 seconds in its queue and then run it for up to 10, so the
# shared 20-second wait would fail a query that was about to answer. It is the whole call's
# limit, from connecting to the last byte
QUERY_TIMEOUT_SECONDS = 60
# From the start of the hour's read (Sentry and Plausible included) to the last PostHog query:
# no PostHog query starts unless it can end by then, so the save keeps half the job's 10 minutes
READ_BUDGET_SECONDS = 300

MIN_PAGEVIEWS = 50
MIN_PLANS = 10
MIN_PROMPTS = 10
NEAR_ZERO = 0.05
BIG_DROP = 0.40
DROP = 0.25
RISE = 0.50
CHECKOUT_POINTS = 15


def bounds(span: tuple[date, date], zone: ZoneInfo) -> tuple[datetime, datetime]:
    """The span's first day at midnight and the day after its last at midnight, in APEX's time
    zone, as UTC: the query compares PostHog's timestamps (UTC) with these."""
    start = datetime.combine(span[0], time(), zone).astimezone(timezone.utc)
    end = datetime.combine(span[1] + timedelta(days=1), time(), zone).astimezone(timezone.utc)
    return start, end


def utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def hogql(this_week: tuple[datetime, datetime], last_week: tuple[datetime, datetime]) -> str:
    """The one query: each funnel event's count in each week. Every value in it is APEX's own
    (the event names above and the two weeks' bounds), never anything read from elsewhere."""
    events = ", ".join(f"'{e}'" for e in EVENTS)
    return (
        f"SELECT if(timestamp >= toDateTime('{utc(this_week[0])}', 'UTC'), 'now', 'before') "
        f"AS span, event, count() AS n FROM events "
        f"WHERE timestamp >= toDateTime('{utc(last_week[0])}', 'UTC') "
        f"AND timestamp < toDateTime('{utc(this_week[1])}', 'UTC') "
        f"AND event IN ({events}) "
        f"GROUP BY span, event"
    )


def tallies(answer) -> tuple[dict[str, int], dict[str, int]]:
    """This week's and last week's count of each event. An event that didn't happen is 0.
    Raises SourceError for an answer in another shape, or a count that is not a whole number:
    read as 0, that would be a false "almost nothing happened"."""
    if not isinstance(answer, dict) or not isinstance(answer.get("results"), list):
        raise SourceError("PostHog's answer was not in the shape expected")
    # An answer that says it failed, or that more rows are left, holds no full counts
    if answer.get("error"):
        raise SourceError("PostHog said the query failed")
    if answer.get("hasMore") is True:
        raise SourceError("PostHog's answer was cut short")
    # A query PostHog has not finished comes back with a status that is not complete. Its
    # results, if any, are not the counts: read as 0 they would be a false collapse
    status = answer.get("query_status")
    if status is not None and not (isinstance(status, dict) and status.get("complete") is True):
        raise SourceError("PostHog had not finished the query")
    found = {"now": dict.fromkeys(EVENTS, 0), "before": dict.fromkeys(EVENTS, 0)}
    seen = set()
    for row in answer["results"]:
        if not isinstance(row, list) or len(row) != 3:
            raise SourceError("PostHog's answer was not in the shape expected")
        week, event, n = row
        # GROUP BY span, event gives each pair once: a second row means another shape
        # Strings first: a list or dict here can't be looked up, and would raise TypeError
        if not isinstance(week, str) or not isinstance(event, str) \
                or week not in found or event not in EVENTS or (week, event) in seen:
            raise SourceError("PostHog's answer was not in the shape expected")
        seen.add((week, event))
        value = count(n)
        if value is None:
            raise SourceError(f"PostHog's count of {event} was not a whole number")
        found[week][event] = value
    return found["now"], found["before"]


def change(now: int, before: int) -> float:
    return (now - before) / before


def checkout_rate(m: dict[str, int]) -> Fraction | None:
    """Of the upgrade prompts shown, the share that led to a checkout, in percent, exactly (a
    float would make an exact 15-point drop read as 14.999...). None with too few prompts to
    say."""
    if m[PROMPTS] < MIN_PROMPTS:
        return None
    return Fraction(min(m[CHECKOUTS], m[PROMPTS]) * 100, m[PROMPTS])


def week_line(label: str, span: tuple[date, date], m: dict[str, int]) -> str:
    return (f"{label} ({span[0]:%b %d} to {span[1]:%b %d}): {m[PAGEVIEW]:,} page views, "
            f"{m[PLANS]:,} plans made, {m[PROMPTS]:,} upgrade prompts shown, "
            f"{m[CLICKS]:,} upgrade clicks, {m[CHECKOUTS]:,} checkouts started")


def has_baseline(before: dict[str, int]) -> bool:
    """Whether the earlier week has enough page views for the two weeks to say anything."""
    return before[PAGEVIEW] >= MIN_PAGEVIEWS


def collapsed(now: dict[str, int], before: dict[str, int]) -> bool:
    """Page views all but gone: the site or its PostHog key, not the funnel."""
    return now[PAGEVIEW] <= before[PAGEVIEW] * NEAR_ZERO


def judge(project_key: str, project_id: str, today: date, now: dict, before: dict) -> list[Draft]:
    """The findings for one PostHog project's two weeks."""
    this_week, last_week = weeks(today)
    if not has_baseline(before):
        return []
    key = week_key(this_week[1])
    lines = [week_line("This week", this_week, now), week_line("The week before", last_week, before)]
    drafts = []

    def add(kind: str, type_: str, severity: str, title: str, rationale: str, action: str,
            benefit: str):
        drafts.append(Draft(
            source="posthog", project_key=project_key,
            ref=f"posthog {project_id} {kind} {key}", family=f"posthog {project_id} {kind} ",
            type=type_, severity=severity, title=title, rationale=rationale, signals=lines,
            suggested_action=action, expected_benefit=benefit))
        logger.debug("PostHog %s: %s (%s)", project_id, kind, severity)

    if collapsed(now, before):
        add("pageviews", "bug-fix", "critical",
            f"{project_key}: PostHog saw almost no page views this week",
            f"PostHog counted {now[PAGEVIEW]:,} page views in the last 7 days, against "
            f"{before[PAGEVIEW]:,} the week before. A fall this big usually means the PostHog "
            "key is gone from the site (VITE_POSTHOG_KEY), or the site is down.",
            "Open the site and check that it loads, then check VITE_POSTHOG_KEY on the static "
            "site and the latest deploy.",
            "Gets back the app's numbers, or the site.")
        return drafts

    pageviews = change(now[PAGEVIEW], before[PAGEVIEW])
    if before[PLANS] >= MIN_PLANS:
        plans = change(now[PLANS], before[PLANS])
        if now[PLANS] <= before[PLANS] * NEAR_ZERO and pageviews > -DROP:
            add("plans", "bug-fix", "high",
                f"{project_key}: almost no plans made this week",
                f"PostHog counted {now[PLANS]:,} plans made in the last 7 days, against "
                f"{before[PLANS]:,} the week before, while page views held up "
                f"({now[PAGEVIEW]:,} against {before[PAGEVIEW]:,}). Making plans may be broken.",
                "Make a plan on the site yourself, then look at Sentry for errors from the API "
                "and the frontend.",
                "Finds a broken plan generator before more visitors leave without a plan.")
        elif plans <= -DROP and pageviews > -DROP:
            add("plans", "ux-improvement", "high" if plans <= -BIG_DROP else "medium",
                f"{project_key}: plans made down {percent(plans)} this week",
                f"PostHog counted {now[PLANS]:,} plans made in the last 7 days, "
                f"{percent(plans)} fewer than the {before[PLANS]:,} the week before, while page "
                f"views changed less ({now[PAGEVIEW]:,} against {before[PAGEVIEW]:,}).",
                "Watch a few of this week's session replays in PostHog to see where visitors "
                "stop before making a plan.",
                "Finds what keeps visitors from making a plan, while it can still be fixed.")
        elif plans >= RISE:
            add("plans-up", "traffic-opportunity", "low",
                f"{project_key}: plans made up {percent(plans)} this week",
                f"PostHog counted {now[PLANS]:,} plans made in the last 7 days, "
                f"{percent(plans)} more than the {before[PLANS]:,} the week before.",
                "See in PostHog which pages or sources brought the extra plans, and do more of "
                "what worked.",
                "Builds on what is already bringing people in.")

    rate_now, rate_before = checkout_rate(now), checkout_rate(before)
    if rate_now is not None and rate_before is not None \
            and rate_before - rate_now >= CHECKOUT_POINTS:
        add("checkout", "monetisation", "medium",
            f"{project_key}: fewer upgrade prompts lead to checkout",
            f"{float(rate_now):.0f}% of the upgrade prompts shown in the last 7 days led to a "
            f"checkout ({now[CHECKOUTS]:,} of {now[PROMPTS]:,}), against "
            f"{float(rate_before):.0f}% the week before "
            f"({before[CHECKOUTS]:,} of {before[PROMPTS]:,}).",
            "Try the upgrade button and Stripe checkout yourself, and watch replays of visitors "
            "who saw the prompt and left.",
            "Wins back Pro sign-ups that stopped at the upgrade prompt.")
    return drafts


async def read_project(client: httpx.AsyncClient, base_url: str, key: str, project_key: str,
                       project_id: str, today: date, zone: ZoneInfo) -> tuple[list[Draft], list[str]]:
    """The project's findings, and the refs whose open findings this read covers (store.save's
    covered): one for each kind compared() says was judged."""
    this_week, last_week = weeks(today)
    name = f"PostHog (project {project_id})"
    # httpx's timeout holds for each phase (connect, then each read) and not the whole call
    try:
        answer = await asyncio.wait_for(query(client, base_url, key, project_id, name,
                                              this_week, last_week, zone),
                                        QUERY_TIMEOUT_SECONDS)
    except (TimeoutError, asyncio.TimeoutError):  # one class from Python 3.11, two before
        raise SourceError(f"{name} did not answer in {QUERY_TIMEOUT_SECONDS} seconds") from None
    try:
        now, before = tallies(answer)
    except SourceError as e:
        raise SourceError(f"{name}: {e}") from None  # which project's answer was wrong
    cover = [f"posthog {project_id} {kind} " for kind in compared(now, before)]
    return judge(project_key, project_id, today, now, before), cover


def compared(now: dict[str, int], before: dict[str, int]) -> list[str]:
    """The kinds of finding judge() actually judged for these two weeks. Only their open
    findings may be marked quiet as back in range: a kind it skipped (too few plans or prompts
    the week before, or plans falling with the traffic) says nothing about its open finding.
    It follows judge()'s conditions, so change the two together."""
    if not has_baseline(before):
        # The week after a collapse: the site is back, so the page-view finding is over
        return ["pageviews"] if now[PAGEVIEW] >= MIN_PAGEVIEWS else []
    if collapsed(now, before):
        return []
    # Not all but gone, but still too few to call the site back: the outage finding stays open
    kinds = ["pageviews"] if now[PAGEVIEW] >= MIN_PAGEVIEWS else []
    if before[PLANS] >= MIN_PLANS:
        kinds.append("plans-up")
        if change(now[PAGEVIEW], before[PAGEVIEW]) > -DROP:
            kinds.append("plans")
    if checkout_rate(now) is not None and checkout_rate(before) is not None:
        kinds.append("checkout")
    return kinds


async def query(client: httpx.AsyncClient, base_url: str, key: str, project_id: str, name: str,
                this_week, last_week, zone: ZoneInfo):
    """The one HogQL query, and PostHog's answer to it."""
    return await call_json(
        client, name, "POST",
        f"{base_url}/api/projects/{project_id}/query/", key,
        body={"query": {"kind": "HogQLQuery",
                        "query": hogql(bounds(this_week, zone), bounds(last_week, zone))},
              # blocking: PostHog answers once the query has run, or from its cache when
              # that is fresh. It is PostHog's default, set here so the answer is never a
              # status to poll
              "refresh": "blocking",
              "name": "APEX findings"},
        statuses={400: "PostHog did not take the query",
                  404: "no such project; check the id in POSTHOG_PROJECTS"},
        timeout=QUERY_TIMEOUT_SECONDS)


async def read(client: httpx.AsyncClient, settings, now: datetime | None = None,
               started: float | None = None, skip: Container[str] = ()) -> SourceRead:
    """Every project in POSTHOG_PROJECTS but those of the APEX projects in skip (keys). One that
    fails is an error of its own; the others are still read. started is when the hour's read
    began (monotonic()); READ_BUDGET_SECONDS counts from it."""
    found = SourceRead()
    if not settings.posthog_ready:
        return found
    now = now or datetime.now(timezone.utc)
    zone = ZoneInfo(settings.apex_timezone)
    today = now.astimezone(zone).date()
    base_url = settings.posthog_url.rstrip("/")
    started = monotonic() if started is None else started
    for project_key, project_id in settings.posthog_project_list:
        if project_key.upper() in skip:
            continue
        # Projects are read one after another, each allowed QUERY_TIMEOUT_SECONDS in all: none
        # starts unless it can end inside the budget, so what was read is still saved
        if monotonic() - started + QUERY_TIMEOUT_SECONDS > READ_BUDGET_SECONDS:
            found.errors.append(f"PostHog (project {project_id}) was not read: this hour's read "
                                f"had used up its {READ_BUDGET_SECONDS} seconds")
            continue
        try:
            drafts, cover = await read_project(client, base_url, settings.posthog_key,
                                               project_key, project_id, today, zone)
        except SourceError as e:
            logger.warning("Findings ingestor: %s", e)
            found.errors.append(str(e))
            continue
        found.drafts.extend(drafts)
        found.read += 1
        found.keys.append(project_key)
        found.covered.extend((project_key, start) for start in cover)
    return found
