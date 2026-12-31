"""GA4: a property's users, sessions, page views and engagement over the last 7 days, the change
on the 7 days before, its top pages and where its visits came from.

Read with the Google login of scripts/google_auth.py, which asks for Analytics read
(analytics.readonly) beside Calendar, Gmail and Search Console, through the Google Analytics
Data API. Only runReport, which reads. The days are GA4's own "7daysAgo" to "yesterday", in the
property's time zone, so today's unfinished day is left out.
"""
import asyncio

from src.integrations import google
from src.service_ingest.base import TIMEOUT_SECONDS, Fact, IngestError, ServiceRead, change, text, week_before
from src.service_ingest.google_read import google_errors, need_scope

NAME = "GA4"
THIS_WEEK = {"startDate": "7daysAgo", "endDate": "yesterday"}
WEEK_BEFORE = {"startDate": "14daysAgo", "endDate": "8daysAgo"}
TOTALS = ("activeUsers", "sessions", "screenPageViews", "engagementRate")
TOP = 3


def property_url(property_id: str) -> str:
    return f"https://analytics.google.com/analytics/web/#/p{property_id}/reports/intelligenthome"


def _number(value) -> float | None:
    """GA4 sends every metric value as a string."""
    if not isinstance(value, str):
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    return number if number == number and abs(number) != float("inf") else None


def _odd() -> IngestError:
    return IngestError(f"{NAME}'s answer was not in the shape expected")


def _metric_names(headers) -> list | None:
    """The names in a report's metricHeaders or dimensionHeaders, or None if not a list."""
    if not isinstance(headers, list):
        return None
    return [h.get("name") if isinstance(h, dict) else None for h in headers]


def _no_rows(answer: dict) -> bool:
    """Whether a report has no rows. A report that says it has rows (rowCount above 0) but sends
    none is not in the shape expected."""
    if answer.get("rows") not in (None, []):
        return False
    if answer.get("rowCount", 0) not in (0, "0"):
        raise _odd()
    return True


def _totals(answer) -> dict | None:
    """{metric: number} from a report with no dimensions and one row, or None for a report of
    the metrics asked for with no row (GA4 leaves rows out when the days have no data). An
    answer in any other shape is an IngestError, so the last good read stays rather than being
    taken for a week with no visits."""
    if not isinstance(answer, dict) or answer.get("dimensionHeaders") not in (None, []):
        raise _odd()
    headers, rows = answer.get("metricHeaders"), answer.get("rows")
    names = _metric_names(headers)
    if names is None or sorted(map(str, names)) != sorted(TOTALS):
        raise _odd()
    if _no_rows(answer):
        return None
    odd = _odd()
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise odd
    values = rows[0].get("metricValues")
    if not isinstance(values, list) or len(values) != len(headers):
        raise odd
    found = {}
    for header, value in zip(headers, values):
        name = header.get("name") if isinstance(header, dict) else None
        number = _number(value.get("value") if isinstance(value, dict) else None)
        if name in TOTALS and number is not None:
            found[name] = number
    if set(found) != set(TOTALS):
        raise odd
    return found


def _top(answer, dimension: str, metric: str) -> list[tuple[str, int]]:
    """(dimension value, count) of each row of a report with the one dimension and one metric
    asked for, [] for such a report with no row. An answer in any other shape is an IngestError,
    so the last good read keeps its top pages and channels."""
    if not isinstance(answer, dict) \
            or _metric_names(answer.get("dimensionHeaders")) != [dimension] \
            or _metric_names(answer.get("metricHeaders")) != [metric]:
        raise _odd()
    rows = answer.get("rows")
    if _no_rows(answer):
        return []
    if not isinstance(rows, list):
        raise _odd()
    found = []
    for row in rows[:TOP]:
        dims = row.get("dimensionValues") if isinstance(row, dict) else None
        metrics = row.get("metricValues") if isinstance(row, dict) else None
        if not (isinstance(dims, list) and dims and isinstance(dims[0], dict)
                and isinstance(metrics, list) and metrics and isinstance(metrics[0], dict)):
            raise _odd()
        value, count = dims[0].get("value"), _number(metrics[0].get("value"))
        if not isinstance(value, str) or count is None:
            raise _odd()
        if not value.strip():
            continue  # an empty page path or channel says nothing
        name = text(value, 60)
        if not name:  # a name that was only control characters
            raise _odd()
        found.append((name, int(count)))
    return found


def summarize(property_id: str, this: dict | None, before: dict | None,
              pages: list[tuple[str, int]], channels: list[tuple[str, int]]) -> ServiceRead:
    url = property_url(property_id)
    # Only a well-formed report with no row, or a week of zero sessions: _totals raises for
    # anything else
    if this is None or not this["sessions"]:
        return ServiceRead(status="no visits", health="warn", url=url,
                           facts=week_before("Users", 0, before and before["activeUsers"]),
                           note="GA4 recorded no visits in the last 7 days: check that the site "
                                "still loads the GA4 tag.")
    users, sessions, views = (int(this[k]) for k in ("activeUsers", "sessions", "screenPageViews"))

    def before_of(key):
        return before[key] if before else None
    facts = [
        Fact(label="Users", value=f"{users:,}" + change(users, before_of("activeUsers"))),
        *week_before("Users", users, before_of("activeUsers")),
        Fact(label="Sessions", value=f"{sessions:,}" + change(sessions, before_of("sessions"))),
        Fact(label="Page views", value=f"{views:,}" + change(views, before_of("screenPageViews"))),
        Fact(label="Engagement rate", value=f"{this['engagementRate'] * 100:.1f}%"),
    ]
    if pages:
        facts.append(Fact(label="Top pages", value=", ".join(f"{p} ({n:,})" for p, n in pages)))
    if channels:
        facts.append(Fact(label="Visits from", value=", ".join(f"{c} ({n:,})" for c, n in channels)))
    return ServiceRead(status="last 7 days", health="good", url=url, facts=facts)


def _report(service, property_id: str, body: dict):
    return google._execute(service.properties().runReport(property=f"properties/{property_id}",
                                                           body=body))


def read_sync(property_id: str, creds=None) -> ServiceRead:
    with google_errors(
            NAME,
            refused="GA4 refused: the Google account can't see this property, or the Google "
                    "Analytics Data API is off in the Google Cloud project",
            missing="GA4 has no such property",
            statuses={400: "GA4 refused the request (400): check the property ID in "
                           "GA4_PROPERTIES (the number, not the G-... measurement ID)",
                      429: "GA4's quota for this property is used up for now (429): the next "
                           "run tries again"}):
        with google._login(creds) as login:
            need_scope(login, google.ANALYTICS_SCOPE, "Analytics")
            service = google._service("analyticsdata", "v1beta", login, timeout=TIMEOUT_SECONDS)
            metrics = [{"name": m} for m in TOTALS]
            this = _totals(_report(service, property_id, {"dateRanges": [THIS_WEEK],
                                                          "metrics": metrics}))
            before = _totals(_report(service, property_id, {"dateRanges": [WEEK_BEFORE],
                                                            "metrics": metrics}))
            pages, channels = [], []
            if this is not None and this["sessions"]:
                pages = _top(_report(service, property_id, {
                    "dateRanges": [THIS_WEEK], "dimensions": [{"name": "pagePath"}],
                    "metrics": [{"name": "screenPageViews"}], "limit": TOP,
                    "orderBys": [{"metric": {"metricName": "screenPageViews"}, "desc": True}]}),
                             "pagePath", "screenPageViews")
                channels = _top(_report(service, property_id, {
                    "dateRanges": [THIS_WEEK],
                    "dimensions": [{"name": "sessionDefaultChannelGroup"}],
                    "metrics": [{"name": "sessions"}], "limit": TOP,
                    "orderBys": [{"metric": {"metricName": "sessions"}, "desc": True}]}),
                                "sessionDefaultChannelGroup", "sessions")
    return summarize(property_id, this, before, pages, channels)


async def read(property_id: str) -> ServiceRead:
    # The Google client is synchronous
    return await asyncio.to_thread(read_sync, property_id)
