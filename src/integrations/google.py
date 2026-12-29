"""Google Calendar and Gmail (and Search Console and GA4, for src/service_ingest), read-only.

The login comes from scripts/google_auth.py, which saves it to ~/.config/apex/google-token.json.
These helpers only read: no sending, no editing. The Google client libraries are synchronous;
call them from async code with asyncio.to_thread.

While the Google app is in Testing mode, a login (its refresh token) lasts 7 days. Publishing it
(infra/site/README.md) removes that limit, but Google can still end a login, for example after
six months unused, a password change or a revoke. A login that has run out or was revoked makes
every helper raise GoogleAuthError saying to rerun scripts/google_auth.py.
"""
import html
import os
import tempfile
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

SCOPES = ("https://www.googleapis.com/auth/calendar.readonly",
          "https://www.googleapis.com/auth/gmail.readonly")
# Asked for too, but not needed by Calendar and Gmail: a login without them still works for them,
# and the Search Console and GA4 ingestors (src/service_ingest/search_console.py and ga4.py) say
# to sign in again
SEARCH_CONSOLE_SCOPE = "https://www.googleapis.com/auth/webmasters.readonly"
ANALYTICS_SCOPE = "https://www.googleapis.com/auth/analytics.readonly"
OPTIONAL_SCOPES = (SEARCH_CONSOLE_SCOPE, ANALYTICS_SCOPE)
CONFIG_DIR = Path.home() / ".config" / "apex"
CLIENT_FILE = CONFIG_DIR / "google-client.json"
TOKEN_FILE = CONFIG_DIR / "google-token.json"
RERUN = "rerun scripts/google_auth.py"
EXPIRED = ("the Google login has expired or was revoked (while the app is in Testing mode, a "
           f"login lasts 7 days); {RERUN}")
PAGE_SIZE = 250  # events per Calendar request
MAX_EVENTS = 2500  # pages are followed up to this many
MAX_EMAILS = 100
EMAIL_HEADERS = ("Subject", "From", "Date")


class GoogleAuthError(Exception):
    """There is no usable Google login. The message says what to do; it never holds a token."""


def save_token(creds: Credentials, path: Path = TOKEN_FILE) -> None:
    """Writes the login readable by its owner only (600), replacing any old one in one step."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".google-token-", suffix=".json")  # 600
    try:
        with os.fdopen(fd, "w") as f:
            f.write(creds.to_json())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    os.chmod(path, 0o600)


def load_credentials(path: Path = TOKEN_FILE) -> Credentials:
    """The saved login, refreshed (and saved again) if its access token has expired."""
    if not path.exists():
        raise GoogleAuthError(f"no Google login at {path}; {RERUN}")
    try:
        creds = Credentials.from_authorized_user_file(str(path))
    except (OSError, ValueError) as e:
        # Only the error type: the message could quote the file
        raise GoogleAuthError(f"the Google login at {path} could not be read ({type(e).__name__}); "
                              f"{RERUN}") from None
    if missing := sorted(set(SCOPES) - set(creds.scopes or ())):
        raise GoogleAuthError(f"the Google login lacks {', '.join(missing)}; {RERUN}")
    if not creds.valid:
        if not creds.refresh_token:
            raise GoogleAuthError(EXPIRED)
        try:
            creds.refresh(Request())
        except RefreshError:
            raise GoogleAuthError(EXPIRED) from None
        save_token(creds, path)
    return creds


@contextmanager
def _login(creds: Credentials | None):
    """The given login, or the saved one. A saved login the Google client refreshed during the
    calls is saved again afterwards, so the next call does not refresh it once more."""
    if creds is not None:
        yield creds
        return
    creds = load_credentials(TOKEN_FILE)
    before = creds.token
    try:
        yield creds
    finally:
        if creds.token != before and creds.valid:
            save_token(creds, TOKEN_FILE)


def _service(name: str, version: str, creds: Credentials, timeout: float | None = None):
    """A Google API client. timeout: seconds for each socket wait, so a stuck call fails (the
    client's own default waits for ever)."""
    if timeout is None:
        return build(name, version, credentials=creds, cache_discovery=False)
    import httplib2
    from google_auth_httplib2 import AuthorizedHttp
    return build(name, version, cache_discovery=False,
                 http=AuthorizedHttp(creds, http=httplib2.Http(timeout=timeout)))


def _execute(request) -> dict:
    """Runs a Google API request; a login that expires on the way is a GoogleAuthError."""
    try:
        return request.execute()
    except RefreshError:
        raise GoogleAuthError(EXPIRED) from None


def account_email(creds: Credentials) -> str:
    """The Google account the login belongs to."""
    return str(_execute(_service("gmail", "v1", creds).users().getProfile(userId="me"))["emailAddress"])


def list_events(days: int = 7, creds: Credentials | None = None) -> list[dict]:
    """Events on the primary calendar from now until `days` days ahead, soonest first: summary,
    start, end (ISO dateTime, or a date for all-day events), all_day and location."""
    if not 1 <= days <= 366:
        raise ValueError("days must be between 1 and 366")
    now = datetime.now(timezone.utc)
    return list_events_between(now, now + timedelta(days=days), creds)


def list_events_between(start: datetime, end: datetime, creds: Credentials | None = None) -> list[dict]:
    """Events on the primary calendar that overlap start..end (timezone-aware datetimes), soonest
    first, in the same shape as list_events."""
    if start.tzinfo is None or end.tzinfo is None:
        raise ValueError("start and end must have a timezone")
    if end <= start:
        raise ValueError("end must be after start")
    with _login(creds) as creds:
        calendar, items, page = _service("calendar", "v3", creds).events(), [], None
        while True:
            found = _execute(calendar.list(
                calendarId="primary", timeMin=start.isoformat(), timeMax=end.isoformat(),
                singleEvents=True, orderBy="startTime", maxResults=PAGE_SIZE,
                **({"pageToken": page} if page else {})))
            items += found.get("items", [])
            page = found.get("nextPageToken")
            if not page or len(items) >= MAX_EVENTS:
                break
    events = []
    for item in items[:MAX_EVENTS]:
        start_at, end_at = item.get("start", {}), item.get("end", {})
        events.append({
            "summary": item.get("summary") or "(no title)",
            "start": start_at.get("dateTime") or start_at.get("date"),
            "end": end_at.get("dateTime") or end_at.get("date"),
            "all_day": "dateTime" not in start_at,
            "location": item.get("location"),
        })
    return events


def list_recent_emails(n: int = 10, creds: Credentials | None = None) -> list[dict]:
    """The newest `n` emails in the inbox, newest first: subject, from, date and snippet only,
    never the body."""
    if not 1 <= n <= MAX_EMAILS:
        raise ValueError(f"n must be between 1 and {MAX_EMAILS}")
    with _login(creds) as creds:
        messages = _service("gmail", "v1", creds).users().messages()
        listed = _execute(messages.list(userId="me", labelIds=["INBOX"], maxResults=n))
        found = [_execute(messages.get(userId="me", id=ref["id"], format="metadata",
                                       metadataHeaders=list(EMAIL_HEADERS)))
                 for ref in listed.get("messages", [])[:n]]
    emails = []
    for message in found:
        headers = {h.get("name", "").lower(): h.get("value", "")
                   for h in message.get("payload", {}).get("headers", [])}
        emails.append({
            "subject": headers.get("subject") or "(no subject)",
            "from": headers.get("from", ""),
            "date": headers.get("date", ""),
            # Gmail sends the snippet HTML-escaped
            "snippet": html.unescape(message.get("snippet", "")),
        })
    return emails
