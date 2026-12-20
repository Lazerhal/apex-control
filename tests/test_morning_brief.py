"""Austin's morning brief: today's calendar, new emails, tasks and document scores."""
import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest

from src.config import Settings
from src.integrations import google
from src.integrations.google import GoogleAuthError

CHICAGO = ZoneInfo("America/Chicago")
# Wednesday 9 Dec 2026, 7:00 in Chicago (13:00 UTC)
NOW = datetime(2026, 12, 9, 7, 0, tzinfo=CHICAGO)
EVENTS = [
    {"summary": "Standup", "start": "2026-12-09T16:00:00Z", "end": "2026-12-09T16:15:00Z",
     "all_day": False, "location": "Zoom"},
    {"summary": "Flight", "start": "2026-12-10T13:05:00-05:00", "end": "2026-12-10T15:00:00-05:00",
     "all_day": False, "location": None},  # tomorrow: not in the brief
]


def mail(sender, subject, date):
    return {"from": sender, "subject": subject, "date": date, "snippet": "hidden"}


EMAILS = [mail("Ann <ann@example.com>", "Quote", "Wed, 09 Dec 2026 06:30:00 -0600"),
          mail("bob@example.com", "", "Tue, 08 Dec 2026 08:00:00 -0600"),
          mail("Old <old@example.com>", "Last week", "Tue, 01 Dec 2026 08:00:00 -0600")]


@pytest.fixture
def bot(monkeypatch, app):
    """The bot, with its API calls going to the real app, in process, and a fake Google."""
    from src.telegram_bot import bot
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(**kw) if kw else real(
        transport=httpx.ASGITransport(app=app)))
    monkeypatch.setattr(bot, "OWNER_ID", 1)
    fake = SimpleNamespace(error=None, calls=[])

    def between(start, end, creds=None):
        fake.calls.append(("events", start, end))
        if fake.error:
            raise fake.error
        return EVENTS

    def recent(n=10, creds=None):
        fake.calls.append(("emails", n))
        return EMAILS
    monkeypatch.setattr(google, "list_events_between", between)
    monkeypatch.setattr(google, "list_recent_emails", recent)
    bot.fake_google = fake
    return bot


@pytest.fixture
async def projects(client):
    for key, name in (("APX", "APEX Control"), ("GGD", "Hunt Fish Daily")):
        res = await client.post("/api/projects", json={"name": name, "type": "saas", "key": key})
        assert res.status_code == 201, res.text
    res = await client.post("/api/projects", json={"name": "No key", "type": "saas"})
    assert res.status_code == 201, res.text


async def test_the_brief(bot, projects):
    text = await bot.morning_brief_text(NOW)
    assert text == (
        "Good morning. Wednesday, December 9\n\n"
        "Calendar:\n10:00 AM — Standup @ Zoom\n\n"
        "Email, last 24 hours (2):\n• Ann — Quote\n• bob@example.com — (no subject)\n\n"
        "Tasks: 0 open, 0 critical. Ideas: 0 new\n"
        "Documents: APX 0, GGD 0")
    (_, start, end), _ = bot.fake_google.calls
    assert (start.hour, end - start) == (0, timedelta(days=1)) and start.tzinfo is CHICAGO


async def test_all_new_emails_say_there_may_be_more(bot, projects):
    lines = bot.brief_email_lines(EMAILS[:2], NOW)
    assert lines[0] == "Email, last 24 hours (2+):"
    assert bot.brief_email_lines(EMAILS[2:], NOW) == ["Email: nothing new in the last 24 hours"]


@pytest.mark.parametrize("error,expected", [
    (GoogleAuthError("expired"), "Google login expired"),
    (RuntimeError("boom"), "Could not read Google (calendar and email) this morning.")])
async def test_google_trouble_is_one_line_and_the_rest_still_comes(bot, projects, error, expected):
    bot.fake_google.error = error
    text = await bot.morning_brief_text(NOW)
    assert expected in text and "Calendar:" not in text and "boom" not in text
    assert text.endswith("Documents: APX 0, GGD 0")


async def test_an_api_that_is_down_is_one_line(bot, monkeypatch):
    real = httpx.AsyncClient

    def down(request):
        raise httpx.ConnectError("no")
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(down)))
    text = await bot.morning_brief_text(NOW)
    assert "Calendar:" in text and text.endswith("Could not reach the APEX API.")


@pytest.mark.parametrize("now,clock_time,hours", [
    (NOW, "07:30", 0.5),
    (NOW, "07:00", 24),  # just sent: the next one is tomorrow
    (NOW, "06:59", 24 - 1 / 60),
    # Clocks go forward at 2:00 on 8 Mar 2026: 7:00 the day before to 7:00 is 23 hours
    (datetime(2026, 3, 7, 7, 0, tzinfo=CHICAGO), "07:01", 1 / 60),
    (datetime(2026, 3, 7, 7, 1, tzinfo=CHICAGO), "07:01", 23),
    # 2:30 does not exist that day: it comes at 3:30, an hour after 1:30
    (datetime(2026, 3, 8, 1, 30, tzinfo=CHICAGO), "02:30", 1),
    # Clocks go back at 2:00 on 1 Nov 2026: 25 hours
    (datetime(2026, 10, 31, 7, 0, tzinfo=CHICAGO), "07:00", 25),
])
def test_seconds_until_the_next_brief(bot, now, clock_time, hours):
    assert bot.seconds_until(clock_time, now) == pytest.approx(hours * 3600)


async def test_sending_retries_then_gives_up(bot, monkeypatch, projects):
    sent, tries = [], []

    class Bot:
        async def send_message(self, chat_id, text, **options):
            tries.append(chat_id)
            if len(tries) < 2:
                raise RuntimeError("telegram down")
            sent.append(text)
    monkeypatch.setattr(bot, "BRIEF_RETRY_SECONDS", 0)
    await bot.send_morning_brief(Bot())
    assert tries == [1, 1] and len(sent) == 1 and sent[0].startswith("Good morning.")

    class Down:
        async def send_message(self, chat_id, text, **options):
            tries.append(chat_id)
            raise RuntimeError("telegram down")
    tries.clear()
    await bot.send_morning_brief(Down())
    assert len(tries) == bot.BRIEF_TRIES


async def test_the_brief_starts_only_when_a_time_is_set(bot, monkeypatch):
    started = []

    async def loop(_bot, clock_time):
        started.append(clock_time)
        await asyncio.sleep(3600)

    async def watch(_bot, interval=0):
        await asyncio.sleep(3600)
    monkeypatch.setattr(bot, "morning_brief_loop", loop)
    monkeypatch.setattr(bot, "forge_watch", watch)
    for clock_time, expected in (("", []), ("07:00", ["07:00"])):
        monkeypatch.setattr(bot.settings, "morning_brief_time", clock_time)
        application = SimpleNamespace(bot_data={}, bot=object())
        await bot.start_background(application)
        await asyncio.sleep(0)
        assert started == expected
        tasks = list(application.bot_data.values())
        await bot.stop_background(application)
        for task in tasks:
            with pytest.raises(asyncio.CancelledError):
                await task
    assert set(application.bot_data) == {"forge_watch", "morning_brief"}


@pytest.mark.parametrize("value,expected", [("", ""), ("  ", ""), ("7:00", "07:00"),
                                            ("07:05", "07:05"), ("23:59", "23:59")])
def test_the_brief_time_setting(value, expected):
    base = {"database_url": "postgresql://x", "apex_session_secret": "s", "jwt_secret_key": "j" * 40,
            "_env_file": None}
    assert Settings(**base, morning_brief_time=value).morning_brief_time == expected


@pytest.mark.parametrize("value", ["24:00", "7", "7:5", "07:60", "seven", "07:00:00", "０7:00",
                                   "-1:00", "007:00"])
def test_a_wrong_brief_time_stops_startup(value):
    base = {"database_url": "postgresql://x", "apex_session_secret": "s", "jwt_secret_key": "j" * 40,
            "_env_file": None}
    with pytest.raises(ValueError, match="MORNING_BRIEF_TIME must be a time as HH:MM"):
        Settings(**base, morning_brief_time=value)
