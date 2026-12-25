"""Search Console: a site's clicks, impressions, click rate and position over the last 7 days of
data, the 7 days before, and the top queries.

Read with the Google login of scripts/google_auth.py, which asks for Search Console read
(webmasters.readonly) beside Calendar and Gmail. Only searchanalytics.query, which reads. Google's
data is two to three days behind, so the 7 days end 3 days ago.
"""
import asyncio
from datetime import date, timedelta
from urllib.parse import quote

from src.integrations import google
from src.service_ingest.base import TIMEOUT_SECONDS, Fact, IngestError, ServiceRead, text

NAME = "Search Console"
LAG_DAYS = 3
DAYS = 7
TOP_QUERIES = 3


def windows(today: date) -> tuple[tuple[date, date], tuple[date, date]]:
    """(this window, the one before), each (first day, last day)."""
    end = today - timedelta(days=LAG_DAYS)
    start = end - timedelta(days=DAYS - 1)
    return (start, end), (start - timedelta(days=DAYS), start - timedelta(days=1))


def _totals(answer) -> dict | None:
    rows = answer.get("rows") if isinstance(answer, dict) else None
    if not rows or not isinstance(rows[0], dict):
        return None
    row = rows[0]
    values = {k: row.get(k) for k in ("clicks", "impressions", "ctr", "position")}
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in values.values()):
        return None
    return values


def _change(now: float, before: float | None) -> str:
    if not before:
        return ""
    pct = round((now - before) / before * 100)
    return f" ({'+' if pct >= 0 else ''}{pct}% on the 7 days before)"


def summarize(site: str, this: dict | None, before: dict | None, top: list[str],
              window: tuple[date, date]) -> ServiceRead:
    url = f"https://search.google.com/search-console?resource_id={quote(site, safe='')}"
    days = f"{window[0]:%b} {window[0].day} to {window[1]:%b} {window[1].day}"
    if this is None:
        return ServiceRead(status="no data", health="unknown", name=site, url=url,
                           note=f"Search Console has no data for {days}.")
    clicks, shown = int(this["clicks"]), int(this["impressions"])
    facts = [
        Fact(label="Clicks", value=f"{clicks:,}" + _change(clicks, before and before["clicks"])),
        Fact(label="Impressions", value=f"{shown:,}" + _change(shown, before and before["impressions"])),
        Fact(label="Click rate", value=f"{this['ctr'] * 100:.1f}%"),
        Fact(label="Average position", value=f"{this['position']:.1f}"),
    ]
    if top:
        facts.append(Fact(label="Top queries", value=", ".join(top)))
    return ServiceRead(status=f"{days}", health="good", name=site, url=url, facts=facts)


def _query(service, site: str, start: date, end: date, dimensions: list[str] | None = None,
           limit: int = 1):
    body = {"startDate": start.isoformat(), "endDate": end.isoformat(), "rowLimit": limit}
    if dimensions:
        body["dimensions"] = dimensions
    return google._execute(service.searchanalytics().query(siteUrl=site, body=body))


def read_sync(site: str, today: date, creds=None) -> ServiceRead:
    import httplib2
    from google.auth.exceptions import GoogleAuthError as GoogleLibraryError
    from google.auth.exceptions import RefreshError, TransportError
    from googleapiclient.errors import HttpError

    window, before_window = windows(today)
    try:
        with google._login(creds) as login:
            if google.SEARCH_CONSOLE_SCOPE not in set(login.scopes or ()):
                raise IngestError("The Google login has no Search Console read: rerun "
                                  "scripts/google_auth.py and allow it")
            service = google._service("searchconsole", "v1", login, timeout=TIMEOUT_SECONDS)
            this = _totals(_query(service, site, *window))
            before = _totals(_query(service, site, *before_window))
            top = []
            if this is not None:
                answer = _query(service, site, *window, dimensions=["query"], limit=TOP_QUERIES)
                for row in (answer.get("rows") or []) if isinstance(answer, dict) else []:
                    keys = row.get("keys") if isinstance(row, dict) else None
                    if isinstance(keys, list) and keys and (q := text(keys[0], 60)):
                        top.append(q)
    except google.GoogleAuthError as e:
        raise IngestError(str(e)) from None  # its words never hold a token
    except HttpError as e:
        status = getattr(e.resp, "status", None)
        if status == 403:
            raise IngestError("Search Console refused: the Google account can't see this site, or "
                              "the Search Console API is off in the Google Cloud project") from None
        if status == 404:
            raise IngestError("Search Console has no such site") from None
        raise IngestError(f"Search Console answered {status or 'with an error'}") from None
    except RefreshError:
        # A refresh can also fail inside build(), which _execute does not wrap
        raise IngestError(google.EXPIRED) from None
    except (OSError, httplib2.HttpLib2Error, TransportError) as e:
        # TransportError: google-auth's, a token refresh that could not reach Google
        # DNS, TLS and connection errors (httplib2's are not OSErrors): its type, never its words
        raise IngestError(f"Could not reach Search Console ({type(e).__name__})") from None
    except GoogleLibraryError as e:
        # Any other google-auth error is the login itself, not the network
        raise IngestError(f"The Google login could not be used ({type(e).__name__}); "
                          f"{google.RERUN}") from None
    return summarize(site, this, before, top, window)


async def read(site: str, today: date) -> ServiceRead:
    # The Google client is synchronous
    return await asyncio.to_thread(read_sync, site, today)
