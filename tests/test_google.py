"""Google Calendar and Gmail helpers, and the one-time login script, with fake Google services."""
import importlib.util
import json
import os
import stat
from datetime import datetime, timedelta, timezone

import pytest
from google.auth.exceptions import RefreshError
from google.oauth2.credentials import Credentials

from src.integrations import google
from src.integrations.google import EXPIRED, RERUN, SCOPES, GoogleAuthError
from tests.conftest import ROOT

ACCESS, REFRESH, SECRET = "access-token-x", "refresh-token-x", "client-secret-x"


def creds(expiry=None, refresh_token=REFRESH, scopes=SCOPES, granted=None) -> Credentials:
    return Credentials(
        token=ACCESS, refresh_token=refresh_token, token_uri="https://oauth2.googleapis.com/token",
        client_id="client-id", client_secret=SECRET, scopes=list(scopes),
        granted_scopes=list(scopes if granted is None else granted),
        # google-auth keeps expiry as naive UTC
        expiry=expiry or (datetime.now(timezone.utc) + timedelta(hours=1)).replace(tzinfo=None))


def expired() -> datetime:
    return (datetime.now(timezone.utc) - timedelta(hours=1)).replace(tzinfo=None)


def mode(path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def no_secrets(text: str) -> bool:
    return not any(s in text for s in (ACCESS, REFRESH, SECRET))


# ── Fake Google services ──────────────────────────────────────────

class FakeRequest:
    def __init__(self, result):
        self.result = result

    def execute(self):
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class FakeGoogle:
    """One object for Calendar and Gmail: records each call as (method, kwargs)."""

    def __init__(self, events=(), messages=None, email="hunter@example.com", error=None):
        self.calls, self.built = [], []
        self._events, self._messages, self._email, self._error = list(events), messages or {}, email, error

    def _answer(self, result):
        return FakeRequest(self._error or result)

    # Calendar: events().list(...)
    def events(self):
        return self

    # Gmail: users().messages().list(...) / get(...), users().getProfile(...)
    def users(self):
        return self

    def messages(self):
        return self

    def list(self, **kw):
        self.calls.append(("list", kw))
        if "calendarId" in kw:
            return self._answer({"items": self._events})
        return self._answer({"messages": [{"id": i} for i in self._messages]})

    def get(self, **kw):
        self.calls.append(("get", kw))
        return self._answer(self._messages[kw["id"]])

    def getProfile(self, **kw):
        self.calls.append(("getProfile", kw))
        return self._answer({"emailAddress": self._email})


@pytest.fixture
def fake(monkeypatch):
    fake = FakeGoogle()

    def service(name, version, c):
        fake.built.append((name, version, c))
        return fake
    monkeypatch.setattr(google, "_service", service)
    return fake


@pytest.fixture
def no_refresh(monkeypatch):
    def refresh(self, request):
        raise AssertionError("refresh() was not expected")
    monkeypatch.setattr(Credentials, "refresh", refresh)


# ── Saving and loading the login ──────────────────────────────────

def test_save_token_is_owner_only_and_replaces_an_old_file(tmp_path):
    path = tmp_path / "apex" / "google-token.json"
    path.parent.mkdir()
    path.write_text("old")
    path.chmod(0o644)
    google.save_token(creds(), path)
    assert mode(path) == 0o600
    assert json.loads(path.read_text())["refresh_token"] == REFRESH
    assert [p.name for p in path.parent.iterdir()] == ["google-token.json"]  # no temp file left


def test_save_token_makes_the_folder(tmp_path):
    path = tmp_path / "new" / "google-token.json"
    google.save_token(creds(), path)
    assert mode(path) == 0o600


def test_a_valid_login_is_loaded_without_refreshing(tmp_path, no_refresh):
    path = tmp_path / "t.json"
    google.save_token(creds(), path)
    loaded = google.load_credentials(path)
    assert loaded.token == ACCESS and set(loaded.scopes) == set(SCOPES)


def test_an_expired_access_token_is_refreshed_and_saved(tmp_path, monkeypatch):
    path = tmp_path / "t.json"
    google.save_token(creds(expiry=expired()), path)

    def refresh(self, request):
        self.token = "new-access-token"
        self.expiry = (datetime.now(timezone.utc) + timedelta(hours=1)).replace(tzinfo=None)
    monkeypatch.setattr(Credentials, "refresh", refresh)
    assert google.load_credentials(path).token == "new-access-token"
    assert json.loads(path.read_text())["token"] == "new-access-token"
    assert mode(path) == 0o600


@pytest.mark.parametrize("setup,phrase", [
    ("missing", "no Google login at"),
    ("corrupt", "could not be read (JSONDecodeError)"),
    ("not_a_login", "could not be read (ValueError)"),
    ("one_scope", "lacks https://www.googleapis.com/auth/gmail.readonly"),
])
def test_unusable_logins_say_to_rerun_the_script(tmp_path, setup, phrase, no_refresh):
    path = tmp_path / "t.json"
    if setup == "corrupt":
        path.write_text('{"refresh_token": "' + REFRESH + '", oops')
    elif setup == "not_a_login":
        path.write_text(json.dumps({"refresh_token": REFRESH}))
    elif setup == "one_scope":
        google.save_token(creds(scopes=SCOPES[:1]), path)
    with pytest.raises(GoogleAuthError) as e:
        google.load_credentials(path)
    assert phrase in str(e.value) and RERUN in str(e.value)
    assert no_secrets(str(e.value)) and e.value.__cause__ is None


def test_an_expired_login_says_to_rerun_the_script(tmp_path, monkeypatch):
    # Testing-mode apps: the refresh token itself stops working after 7 days
    path = tmp_path / "t.json"
    google.save_token(creds(expiry=expired()), path)

    def refresh(self, request):
        raise RefreshError(f"invalid_grant: Token has been expired or revoked. {REFRESH}")
    monkeypatch.setattr(Credentials, "refresh", refresh)
    with pytest.raises(GoogleAuthError) as e:
        google.load_credentials(path)
    assert str(e.value) == EXPIRED
    assert "7 days" in EXPIRED and "rerun scripts/google_auth.py" in EXPIRED
    assert e.value.__cause__ is None and e.value.__suppress_context__  # RefreshError's text stays out


def test_an_expired_login_without_a_refresh_token(tmp_path, no_refresh):
    path = tmp_path / "t.json"
    google.save_token(creds(expiry=expired(), refresh_token=None), path)
    with pytest.raises(GoogleAuthError, match="rerun scripts/google_auth.py"):
        google.load_credentials(path)


# ── Calendar ──────────────────────────────────────────────────────

EVENTS = [
    {"summary": "Standup", "start": {"dateTime": "2026-12-09T09:00:00-05:00"},
     "end": {"dateTime": "2026-12-09T09:15:00-05:00"}, "location": "Zoom",
     "description": "private notes", "attendees": [{"email": "x@example.com"}]},
    {"start": {"date": "2026-12-10"}, "end": {"date": "2026-12-11"}},
]


def test_list_events_reads_the_next_days_of_the_primary_calendar(fake):
    fake._events = EVENTS
    c = creds()
    before = datetime.now(timezone.utc)
    events = google.list_events(days=3, creds=c)
    assert fake.built == [("calendar", "v3", c)]
    ((method, kw),) = fake.calls
    assert method == "list"
    assert (kw["calendarId"], kw["singleEvents"], kw["orderBy"], kw["maxResults"]) == (
        "primary", True, "startTime", 250)
    start, end = datetime.fromisoformat(kw["timeMin"]), datetime.fromisoformat(kw["timeMax"])
    assert before <= start <= datetime.now(timezone.utc)
    assert end - start == timedelta(days=3)
    assert events == [
        {"summary": "Standup", "start": "2026-12-09T09:00:00-05:00",
         "end": "2026-12-09T09:15:00-05:00", "all_day": False, "location": "Zoom"},
        {"summary": "(no title)", "start": "2026-12-10", "end": "2026-12-11", "all_day": True,
         "location": None},
    ]


def test_list_events_between_asks_for_the_given_range(fake):
    fake._events = EVENTS
    start = datetime.fromisoformat("2026-12-09T00:00:00-06:00")
    end = datetime.fromisoformat("2026-12-11T00:00:00-05:00")
    events = google.list_events_between(start, end, creds=creds())
    ((_, kw),) = fake.calls
    assert (kw["timeMin"], kw["timeMax"]) == (start.isoformat(), end.isoformat())
    assert [e["summary"] for e in events] == ["Standup", "(no title)"]


@pytest.mark.parametrize("naive_endpoint", ["start", "end"])
def test_list_events_between_needs_timezones(fake, naive_endpoint):
    start = datetime(2026, 12, 9, tzinfo=timezone.utc)
    end = datetime(2026, 12, 10, tzinfo=timezone.utc)
    if naive_endpoint == "start":
        start = start.replace(tzinfo=None)
    else:
        end = end.replace(tzinfo=None)
    with pytest.raises(ValueError, match="timezone"):
        google.list_events_between(start, end, creds=creds())
    assert fake.built == []


@pytest.mark.parametrize("end", [
    pytest.param("2026-12-09T07:00:00+01:00", id="same-instant"),
    pytest.param("2026-12-09T06:30:00+01:00", id="earlier-instant"),
])
def test_list_events_between_needs_a_forward_range(fake, end):
    start = datetime(2026, 12, 9, 6, tzinfo=timezone.utc)
    with pytest.raises(ValueError, match="after start"):
        google.list_events_between(start, datetime.fromisoformat(end), creds=creds())
    assert fake.built == []


def test_list_events_defaults_to_seven_days(fake):
    google.list_events(creds=creds())
    kw = fake.calls[0][1]
    assert datetime.fromisoformat(kw["timeMax"]) - datetime.fromisoformat(kw["timeMin"]) == timedelta(days=7)


@pytest.mark.parametrize("days", [0, -1, 367])
def test_list_events_checks_days(fake, days):
    with pytest.raises(ValueError):
        google.list_events(days=days, creds=creds())
    assert fake.calls == []


def test_list_events_loads_the_saved_login(fake, monkeypatch, tmp_path, no_refresh):
    path = tmp_path / "t.json"
    google.save_token(creds(), path)
    monkeypatch.setattr(google, "TOKEN_FILE", path)
    google.list_events()
    assert fake.built[0][2].token == ACCESS


def test_list_events_follows_pages(fake, monkeypatch):
    pages = {None: {"items": [EVENTS[0]], "nextPageToken": "p2"},
             "p2": {"items": [EVENTS[1]]}}
    monkeypatch.setattr(fake, "list", lambda **kw: (fake.calls.append(("list", kw)),
                                                    FakeRequest(pages[kw.get("pageToken")]))[1])
    events = google.list_events(creds=creds())
    assert [e["summary"] for e in events] == ["Standup", "(no title)"]
    assert "pageToken" not in fake.calls[0][1] and fake.calls[1][1]["pageToken"] == "p2"


def test_list_events_stops_at_its_cap(fake, monkeypatch):
    monkeypatch.setattr(google, "MAX_EVENTS", 3)
    monkeypatch.setattr(fake, "list", lambda **kw: (fake.calls.append(("list", kw)), FakeRequest(
        {"items": [EVENTS[0]] * 2, "nextPageToken": "more"}))[1])
    assert len(google.list_events(creds=creds())) == 3
    assert len(fake.calls) == 2


def test_a_login_refreshed_during_a_call_is_saved_again(fake, monkeypatch, tmp_path, no_refresh):
    # The Google client refreshes an access token that runs out between loading and the call
    path = tmp_path / "t.json"
    google.save_token(creds(), path)
    monkeypatch.setattr(google, "TOKEN_FILE", path)
    real_list = fake.list

    def list_and_refresh(**kw):
        fake.built[-1][2].token = "refreshed-on-the-way"
        return real_list(**kw)
    monkeypatch.setattr(fake, "list", list_and_refresh)
    google.list_recent_emails()
    assert json.loads(path.read_text())["token"] == "refreshed-on-the-way"
    assert mode(path) == 0o600


def test_a_login_passed_in_is_never_saved(fake, monkeypatch, tmp_path):
    monkeypatch.setattr(google, "TOKEN_FILE", tmp_path / "t.json")
    c = creds()

    def list_and_refresh(**kw):
        c.token = "changed"
        return FakeRequest({"items": []})
    monkeypatch.setattr(fake, "list", list_and_refresh)
    google.list_events(creds=c)
    assert not (tmp_path / "t.json").exists()


# ── Gmail ─────────────────────────────────────────────────────────

def message(subject=None, sender="Ann <ann@example.com>", snippet="See you at 5 &amp; don&#39;t be late"):
    headers = [{"name": "From", "value": sender}, {"name": "date", "value": "Tue, 8 Dec 2026 10:00:00 -0500"}]
    if subject:
        headers.append({"name": "Subject", "value": subject})
    return {"id": "x", "snippet": snippet, "payload": {"headers": headers, "body": {"data": "Ym9keQ=="},
                                                        "parts": [{"body": {"data": "c2VjcmV0"}}]}}


def test_list_recent_emails_reads_headers_and_snippets_only(fake):
    fake._messages = {"m1": message("Dinner"), "m2": message()}
    c = creds()
    emails = google.list_recent_emails(n=2, creds=c)
    assert fake.built == [("gmail", "v1", c)]
    assert fake.calls[0] == ("list", {"userId": "me", "labelIds": ["INBOX"], "maxResults": 2})
    for (method, kw), id_ in zip(fake.calls[1:], ("m1", "m2")):
        # metadata: Gmail sends headers and the snippet, never the body
        assert (method, kw) == ("get", {"userId": "me", "id": id_, "format": "metadata",
                                        "metadataHeaders": ["Subject", "From", "Date"]})
    assert emails == [
        {"subject": "Dinner", "from": "Ann <ann@example.com>", "date": "Tue, 8 Dec 2026 10:00:00 -0500",
         "snippet": "See you at 5 & don't be late"},
        {"subject": "(no subject)", "from": "Ann <ann@example.com>",
         "date": "Tue, 8 Dec 2026 10:00:00 -0500", "snippet": "See you at 5 & don't be late"},
    ]


def test_list_recent_emails_defaults_to_ten(fake):
    google.list_recent_emails(creds=creds())
    assert fake.calls[0][1]["maxResults"] == 10


@pytest.mark.parametrize("n", [0, -3, 101])
def test_list_recent_emails_checks_n(fake, n):
    with pytest.raises(ValueError):
        google.list_recent_emails(n=n, creds=creds())
    assert fake.calls == []


def test_an_inbox_with_no_mail(fake):
    assert google.list_recent_emails(creds=creds()) == []


@pytest.mark.parametrize("helper", [google.list_events, google.list_recent_emails])
def test_a_login_that_expires_during_a_call_says_to_rerun(fake, helper):
    fake._error = RefreshError(f"invalid_grant {REFRESH}")
    with pytest.raises(GoogleAuthError) as e:
        helper(creds=creds())
    assert str(e.value) == EXPIRED and no_secrets(str(e.value))


def test_the_module_can_only_read():
    # The scopes are the only thing between these helpers and the account: read-only, two of them
    assert SCOPES == ("https://www.googleapis.com/auth/calendar.readonly",
                      "https://www.googleapis.com/auth/gmail.readonly")
    source = (ROOT / "src" / "integrations" / "google.py").read_text()
    for call in (".send(", ".insert(", ".update(", ".patch(", ".delete(", ".modify(", ".trash("):
        assert call not in source


# ── The login script ──────────────────────────────────────────────

def load_script():
    spec = importlib.util.spec_from_file_location("google_auth_script", ROOT / "scripts" / "google_auth.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeFlow:
    calls = []

    def __init__(self, result):
        self.result = result

    @classmethod
    def returning(cls, result):
        cls.calls = []

        class Flow(cls):
            @classmethod
            def from_client_secrets_file(klass, path, scopes):
                cls.calls.append(("from_client_secrets_file", path, tuple(scopes)))
                return klass(result)
        return Flow

    def run_local_server(self, **kw):
        type(self).calls.append(("run_local_server", kw))
        return self.result


@pytest.fixture
def script(monkeypatch):
    module = load_script()
    monkeypatch.setattr(module, "account_email", lambda c: "hunter@example.com")
    # main() sets this for oauthlib: monkeypatch takes it away again after the test
    monkeypatch.setenv("OAUTHLIB_RELAX_TOKEN_SCOPE", "")
    monkeypatch.delenv("OAUTHLIB_RELAX_TOKEN_SCOPE")
    return module


def test_the_script_saves_the_login_and_names_account_and_scopes(script, tmp_path, monkeypatch, capsys):
    client, token = tmp_path / "google-client.json", tmp_path / "google-token.json"
    client.write_text("{}")
    flow = FakeFlow.returning(creds())
    monkeypatch.setattr(script, "InstalledAppFlow", flow)
    assert script.main(client, token) == 0
    # Search Console and Analytics read are asked for too, but Calendar and Gmail don't need them
    assert flow.calls[0] == ("from_client_secrets_file", str(client),
                             SCOPES + google.OPTIONAL_SCOPES)
    run = flow.calls[1][1]
    assert (run["host"], run["port"], run["prompt"]) == ("localhost", 8765, "consent")
    assert mode(token) == 0o600
    assert json.loads(token.read_text())["refresh_token"] == REFRESH
    out = capsys.readouterr().out
    assert "Signed in as hunter@example.com" in out
    for scope in SCOPES:
        assert f"  - {scope}" in out
    assert "7 days" in out and "scripts/google_auth.py" in out
    assert ("Not granted (Calendar and Gmail still work): "
            + ", ".join(sorted(google.OPTIONAL_SCOPES))) in out
    assert no_secrets(out)


def test_the_script_says_nothing_when_search_console_is_granted(script, tmp_path, monkeypatch,
                                                                 capsys):
    client, token = tmp_path / "google-client.json", tmp_path / "google-token.json"
    client.write_text("{}")
    every = SCOPES + google.OPTIONAL_SCOPES
    monkeypatch.setattr(script, "InstalledAppFlow",
                        FakeFlow.returning(creds(scopes=every, granted=every)))
    assert script.main(client, token) == 0
    out = capsys.readouterr().out
    assert "Not granted" not in out and f"  - {google.SEARCH_CONSOLE_SCOPE}" in out
    assert f"  - {google.ANALYTICS_SCOPE}" in out
    # A login with it still loads for Calendar and Gmail
    assert set(google.load_credentials(token).scopes) == set(every)


def test_the_script_saves_only_the_scopes_granted(script, tmp_path, monkeypatch, capsys):
    """Asked for all three, allowed Calendar and Gmail: the saved login must not claim Search
    Console, so its ingestor says to sign in again instead of blaming the site."""
    client, token = tmp_path / "google-client.json", tmp_path / "google-token.json"
    client.write_text("{}")
    every = SCOPES + google.OPTIONAL_SCOPES
    monkeypatch.setattr(script, "InstalledAppFlow",
                        FakeFlow.returning(creds(scopes=every, granted=SCOPES)))
    assert script.main(client, token) == 0
    saved = json.loads(token.read_text())
    assert set(saved["scopes"]) == set(SCOPES) and saved["refresh_token"] == REFRESH
    assert google.SEARCH_CONSOLE_SCOPE not in set(google.load_credentials(token).scopes)
    assert google.ANALYTICS_SCOPE not in set(google.load_credentials(token).scopes)
    assert no_secrets(capsys.readouterr().out)


def test_the_script_saves_nothing_if_a_scope_was_not_granted(script, tmp_path, monkeypatch, capsys):
    client, token = tmp_path / "google-client.json", tmp_path / "google-token.json"
    client.write_text("{}")
    monkeypatch.setattr(script, "InstalledAppFlow", FakeFlow.returning(creds(granted=SCOPES[:1])))
    assert script.main(client, token) == 1
    assert not token.exists()
    out = capsys.readouterr().out
    assert "not granted" in out and "gmail.readonly" in out and no_secrets(out)


def test_the_script_saves_nothing_without_a_refresh_token(script, tmp_path, monkeypatch, capsys):
    client, token = tmp_path / "google-client.json", tmp_path / "google-token.json"
    client.write_text("{}")
    monkeypatch.setattr(script, "InstalledAppFlow", FakeFlow.returning(creds(refresh_token=None)))
    assert script.main(client, token) == 1
    assert not token.exists()


def test_the_script_lets_oauthlib_accept_fewer_scopes(script, tmp_path, monkeypatch):
    # Otherwise oauthlib raises on an unticked scope before the script can say which one
    monkeypatch.delenv("OAUTHLIB_RELAX_TOKEN_SCOPE", raising=False)
    client = tmp_path / "google-client.json"
    client.write_text("{}")
    seen = {}

    class Flow(FakeFlow.returning(creds())):
        def run_local_server(self, **kw):
            seen["relax"] = os.environ.get("OAUTHLIB_RELAX_TOKEN_SCOPE")
            return super().run_local_server(**kw)
    monkeypatch.setattr(script, "InstalledAppFlow", Flow)
    script.main(client, tmp_path / "token.json")
    assert seen["relax"] == "1"


def test_the_script_explains_a_busy_port(script, tmp_path, monkeypatch, capsys):
    client = tmp_path / "google-client.json"
    client.write_text("{}")

    class Flow(FakeFlow.returning(creds())):
        def run_local_server(self, **kw):
            raise OSError(98, "Address already in use")
    monkeypatch.setattr(script, "InstalledAppFlow", Flow)
    assert script.main(client, tmp_path / "token.json") == 1
    assert "Could not listen on localhost:8765 (Address already in use)" in capsys.readouterr().out
    assert not (tmp_path / "token.json").exists()


def test_the_script_needs_the_client_file(script, tmp_path, monkeypatch, capsys):
    flow = FakeFlow.returning(creds())
    monkeypatch.setattr(script, "InstalledAppFlow", flow)
    assert script.main(tmp_path / "missing.json", tmp_path / "token.json") == 1
    assert "No OAuth client file" in capsys.readouterr().out
    assert flow.calls == []


def test_the_script_keeps_the_login_if_the_account_cannot_be_read(script, tmp_path, monkeypatch,
                                                                     capsys):
    client, token = tmp_path / "google-client.json", tmp_path / "google-token.json"
    client.write_text("{}")
    monkeypatch.setattr(script, "InstalledAppFlow", FakeFlow.returning(creds()))

    def broken(c):
        raise RuntimeError(f"boom {ACCESS}")
    monkeypatch.setattr(script, "account_email", broken)
    assert script.main(client, token) == 0
    assert token.exists()
    out = capsys.readouterr().out
    assert "could not read the account: RuntimeError" in out and no_secrets(out)


def test_account_email_asks_gmail(fake):
    fake._email = "someone@example.com"
    assert google.account_email(creds()) == "someone@example.com"
    assert fake.calls == [("getProfile", {"userId": "me"})]
