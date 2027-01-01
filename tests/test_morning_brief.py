"""Austin's morning brief: today's calendar, new emails, tasks and document scores."""
import asyncio
from datetime import datetime, timedelta, timezone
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
        "Needs attention:\nNothing that APEX can see\n\n"
        "Forge: nothing open, nothing finished since yesterday\n\n"
        "Pull requests: none open\n\n"
        "Tasks: 0 open, 0 critical. Ideas: 0 new\n"
        "Documents: APX 0, GGD 0")
    (_, start, end), _ = bot.fake_google.calls
    assert (start.hour, end - start) == (0, timedelta(days=1)) and start.tzinfo is CHICAGO


def test_only_a_full_page_of_new_emails_says_there_may_be_more(bot):
    assert bot.brief_email_lines(EMAILS[:2], NOW)[0] == "Email, last 24 hours (2):"
    ten = [EMAILS[0]] * bot.INBOX_SIZE
    assert bot.brief_email_lines(ten, NOW)[0] == "Email, last 24 hours (10+):"
    assert bot.brief_email_lines(EMAILS[2:], NOW) == ["Email: nothing new in the last 24 hours"]


def test_an_email_dated_in_the_future_is_not_new(bot):
    future = mail("Spam <s@example.com>", "Win", "Fri, 01 Jan 2027 08:00:00 -0600")
    assert bot.brief_email_lines([future, EMAILS[0]], NOW) == [
        "Email, last 24 hours (1):", "• Ann — Quote"]


async def test_an_expired_login_is_one_line_and_the_rest_still_comes(bot, projects):
    bot.fake_google.error = GoogleAuthError("expired")
    text = await bot.morning_brief_text(NOW)
    assert "Google login expired" in text and "Calendar:" not in text and "Email" not in text
    assert text.endswith("Documents: APX 0, GGD 0")


async def test_a_calendar_that_cannot_be_read_still_leaves_the_email(bot, projects):
    bot.fake_google.error = RuntimeError("boom")
    text = await bot.morning_brief_text(NOW)
    assert "\n\nCould not read the calendar this morning.\n\nEmail, last 24 hours (2):\n" in text
    assert "boom" not in text and text.endswith("Documents: APX 0, GGD 0")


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


class FakeTelegram:
    def __init__(self, *errors):
        self.errors, self.tries, self.sent = list(errors), 0, []

    async def send_message(self, chat_id, text, **options):
        assert chat_id == 1
        self.tries += 1
        if self.errors and (error := self.errors.pop(0)):
            raise error
        self.sent.append(text)


async def test_sending_retries_only_what_may_work(bot, monkeypatch, projects):
    from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TimedOut
    waits = []

    async def sleep(seconds):
        waits.append(seconds)
    monkeypatch.setattr(bot.asyncio, "sleep", sleep)
    telegram = FakeTelegram(TimedOut(), RetryAfter(7))
    await bot.send_morning_brief(telegram)
    assert telegram.tries == 3 and len(telegram.sent) == 1 and waits == [300, 7]
    assert telegram.sent[0].startswith("Good morning.")
    for error in (Forbidden("blocked"), BadRequest("chat not found"), RuntimeError("bug")):
        telegram, waits[:] = FakeTelegram(error), []
        await bot.send_morning_brief(telegram)
        assert (telegram.tries, telegram.sent, waits) == (1, [], [])
    telegram = FakeTelegram(*[NetworkError("down")] * 5)
    await bot.send_morning_brief(telegram)
    assert telegram.tries == bot.BRIEF_TRIES and telegram.sent == [] and len(waits) == 2


async def test_a_piece_that_was_sent_is_not_sent_again(bot, monkeypatch):
    from telegram.error import BadRequest, NetworkError

    async def text(now):
        return "a" * 4000 + "\n\n" + "b" * 100

    async def sleep(seconds):
        pass
    monkeypatch.setattr(bot, "morning_brief_text", text)
    monkeypatch.setattr(bot.asyncio, "sleep", sleep)
    telegram = FakeTelegram(None, NetworkError("down"))
    await bot.send_morning_brief(telegram)
    assert telegram.tries == 3 and [s[0] for s in telegram.sent] == ["a", "b"]
    # A piece that is refused does not stop the next one
    telegram = FakeTelegram(BadRequest("bad"))
    await bot.send_morning_brief(telegram)
    assert telegram.tries == 2 and [s[0] for s in telegram.sent] == ["b"]


async def test_an_api_answer_in_another_shape_is_one_line(bot, monkeypatch):
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"odd": 1}))))
    text = await bot.morning_brief_text(NOW)
    assert "Calendar:" in text and text.endswith("Could not read the tasks and documents this morning.")


class Stop(Exception):
    pass


async def run_loop(bot, monkeypatch, start, sleeps, until):
    """Runs the loop on a fake clock: each sleep moves it on by what `sleeps` gives for the
    asked seconds. Returns the local times the brief was sent at."""
    clock, sent = [start], []

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz)

    async def sleep(seconds):
        clock[0] += timedelta(seconds=sleeps(seconds, clock[0]))
        if clock[0] > until:
            raise Stop

    async def send(_bot):
        sent.append(clock[0])
        clock[0] -= timedelta(milliseconds=90)  # the WSL clock steps back now and then
    monkeypatch.setattr(bot, "datetime", Clock)
    monkeypatch.setattr(bot.asyncio, "sleep", sleep)
    monkeypatch.setattr(bot, "send_morning_brief", send)
    with pytest.raises(Stop):
        await bot.morning_brief_loop(None, "07:00")
    return [moment.astimezone(CHICAGO) for moment in sent]


async def test_the_loop_sends_once_a_day_at_the_time(bot, monkeypatch):
    start = datetime(2026, 12, 8, 23, 0, tzinfo=CHICAGO)
    sent = await run_loop(bot, monkeypatch, start, lambda seconds, now: seconds,
                          until=start + timedelta(days=2, hours=1))
    assert [(s.day, s.hour, s.minute) for s in sent] == [(9, 7, 0), (10, 7, 0)]
    assert all(s.second == 0 for s in sent)


async def test_a_pc_that_slept_through_the_morning_skips_that_brief(bot, monkeypatch):
    start = datetime(2026, 12, 8, 23, 0, tzinfo=CHICAGO)

    def sleeps(seconds, now):  # asleep from 1:00 to 12:30 on the 9th
        if now.astimezone(CHICAGO).replace(tzinfo=None) == datetime(2026, 12, 9, 1, 0):
            return seconds + 11.5 * 3600
        return seconds
    sent = await run_loop(bot, monkeypatch, start, sleeps, until=start + timedelta(days=2, hours=1))
    assert [(s.day, s.hour) for s in sent] == [(10, 7)]


@pytest.mark.parametrize("start", [datetime(2026, 3, 7, 6, 0, tzinfo=CHICAGO),
                                   datetime(2026, 10, 31, 6, 0, tzinfo=CHICAGO)])
async def test_the_loop_keeps_the_time_across_clock_changes(bot, monkeypatch, start):
    until = (start.astimezone(timezone.utc) + timedelta(days=2, hours=2)).astimezone(CHICAGO)
    sent = await run_loop(bot, monkeypatch, start, lambda seconds, now: seconds, until=until)
    assert [(s.date(), s.hour, s.minute) for s in sent] == [
        (start.date() + timedelta(days=n), 7, 0) for n in range(3)]


async def test_a_pc_asleep_for_a_whole_day_still_sends_todays_brief(bot, monkeypatch):
    start = datetime(2026, 12, 8, 23, 0, tzinfo=CHICAGO)

    def sleeps(seconds, now):  # asleep from 1:00 on the 9th to 7:02 on the 10th
        if now.astimezone(CHICAGO).replace(tzinfo=None) == datetime(2026, 12, 9, 1, 0):
            return seconds + 30 * 3600 + 60
        return seconds
    sent = await run_loop(bot, monkeypatch, start, sleeps, until=start + timedelta(days=2, hours=1))
    # The 9th's brief is skipped; the 10th's goes, 2 minutes late, and only once
    assert [(s.day, s.hour, s.minute) for s in sent] == [(10, 7, 2)]


def test_the_email_window_is_24_real_hours_across_a_clock_change(bot):
    now = datetime(2026, 3, 8, 7, 0, tzinfo=CHICAGO)  # CDT; a day before was CST
    recent = mail("A <a@example.com>", "23.5 hours old", "Sat, 07 Mar 2026 06:30:00 -0600")
    old = mail("B <b@example.com>", "24.5 hours old", "Sat, 07 Mar 2026 05:30:00 -0600")
    assert bot.brief_email_lines([recent, old], now) == ["Email, last 24 hours (1):",
                                                         "• A — 23.5 hours old"]


async def test_a_brief_a_little_late_still_goes(bot, monkeypatch):
    start = datetime(2026, 12, 9, 6, 0, tzinfo=CHICAGO)
    # The first 60-second sleep takes an hour and a minute: the brief is a minute late
    sent = await run_loop(bot, monkeypatch, start, lambda seconds, now: seconds + 3600,
                          until=start + timedelta(hours=2))
    assert [(s.hour, s.minute) for s in sent] == [(7, 1)]


async def test_the_brief_starts_only_when_a_time_is_set(bot, monkeypatch):
    started = []

    async def loop(_bot, clock_time):
        started.append(clock_time)
        await asyncio.sleep(3600)

    async def watch(_bot, interval=0):
        await asyncio.sleep(3600)
    monkeypatch.setattr(bot, "morning_brief_loop", loop)
    monkeypatch.setattr(bot, "forge_watch", watch)
    monkeypatch.setattr(bot, "approval_watch", watch)
    monkeypatch.setattr(bot, "lesson_watch", watch)
    monkeypatch.setattr(bot, "intake_watch", watch)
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
    assert set(application.bot_data) == {"forge_watch", "approval_watch", "lesson_watch",
                                         "intake_watch", "morning_brief"}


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


# ── Across projects: what needs attention, Forge's work, open pull requests ──

def canned(monkeypatch, bot, answers: dict):
    """api_json answers from `answers` by path; a path that is an exception is raised."""
    asked = []

    async def api_json(method, path, what, owner=False, **kwargs):
        asked.append((path, kwargs.get("params")))
        answer = answers[path]
        if callable(answer):
            answer = answer(kwargs.get("params") or {})
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(bot, "api_json", api_json)
    return asked


def project(key, state="ok", ci="success", prs=(), count=None, capped=False):
    return {"project": {"id": "x", "apex_id": "a", "key": key, "name": f"{key} name"},
            "services": [],
            "github": {"state": state, "ci": ci, "default_branch": "main", "open_prs": list(prs),
                       "open_pr_count": len(prs) if count is None else count,
                       "open_pr_count_capped": capped}}


def pr(number, title, ci="success", draft=False):
    return {"number": number, "title": title, "ci": ci, "draft": draft, "url": "u"}


async def test_what_needs_attention(bot, monkeypatch):
    asked = canned(monkeypatch, bot, {
        "/api/machine/alerts": [{"severity": "critical", "rule": "gpu_hot", "sensor": "gpu.temp",
                                 "value": 91.5}],
        "/api/integrations": {"projects": [project("APX", ci="failure"), project("GGD", "error"),
                                           project("DCL", "stale"), project("VLF", "not_set")]},
        "/api/approvals": [{"key": "A-1"}, {"key": "A-2"}],
        "/api/grok": {"lessons_proposed": 74}})
    assert await bot.brief_attention_lines(NOW) == [
        "Needs attention:",
        "Machine critical: gpu_hot on gpu.temp (91.5)",
        "APX: CI failing on main",
        "GGD: the last GitHub read failed",
        "DCL: GitHub not read for a while",
        "2 approval requests are waiting for you: /approvals",
        "74 Grok lessons are waiting for your OK: /grok lessons"]
    assert ("/api/machine/alerts", {"include_ended": "false", "limit": 6}) in asked
    assert ("/api/approvals", {"status": "open", "limit": 100}) in asked


async def test_a_part_that_fails_is_one_line_and_the_others_still_come(bot, monkeypatch):
    canned(monkeypatch, bot, {"/api/machine/alerts": bot.ApiProblem("Could not reach the APEX API."),
                              "/api/integrations": {"projects": "not a list of projects"},
                              "/api/approvals": [{"key": "A-1"}],
                              "/api/grok": {"lessons_proposed": 0}})
    assert await bot.brief_attention_lines(NOW) == [
        "Needs attention:", "Could not reach the APEX API.",
        "Could not read the GitHub status this morning.",
        "1 approval request is waiting for you: /approvals"]


def cr(key, status, text="Add a footer", updated="2026-12-09T12:00:00Z", finished=None, pr_number=None):
    return {"key": key, "status": status, "text": text, "updated_at": updated,
            "finished_at": finished, "pr_number": pr_number}


def by_status(requests):
    """The API's answer to ?status=...: only that status's requests, and with ended_since only
    those finished since then. Requests come in the order given (the API's newest asked first)."""
    def answer(params):
        found = [r for r in requests if r["status"] == params["status"]]
        if "ended_since" in params:
            since = datetime.fromisoformat(params["ended_since"])
            found = [r for r in found if datetime.fromisoformat(
                (r["finished_at"] or r["updated_at"]).replace("Z", "+00:00")) >= since]
        return found[:params["limit"]]
    return answer


async def test_forge_lists_what_is_open_and_what_ended_since_yesterday(bot, monkeypatch):
    asked = canned(monkeypatch, bot, {"/api/change-requests": by_status([
        cr("APX-9", "review", "Dark mode\nfor the dashboard", pr_number=93),
        cr("GGD-2", "building"),
        cr("APX-8", "merged", finished="2026-12-09T03:00:00Z"),
        cr("APX-7", "failed", finished="2026-12-07T03:00:00Z"),  # two days ago: left out
    ])})
    assert await bot.brief_forge_lines(NOW) == [
        "Forge (3):",
        "GGD-2 building: Add a footer",
        "APX-9 waiting for your review, PR #93: Dark mode for the dashboard",
        "APX-8 merged: Add a footer"]
    # One status at a time: old closed requests never crowd the open ones out of a page
    assert [p["status"] for _, p in asked] == [*bot.FORGE_OPEN, *bot.FORGE_ENDED]


async def test_forge_with_nothing_is_one_line_and_many_are_cut(bot, monkeypatch):
    canned(monkeypatch, bot, {"/api/change-requests": by_status([
        cr("APX-1", "cancelled", finished="2026-12-01T00:00:00Z")])})
    assert await bot.brief_forge_lines(NOW) == [
        "Forge: nothing open, nothing finished since yesterday"]
    canned(monkeypatch, bot, {"/api/change-requests": by_status([
        cr(f"APX-{n}", "queued") for n in range(10)])})
    lines = await bot.brief_forge_lines(NOW)
    assert lines[0] == "Forge (10):" and len(lines) == 1 + bot.BRIEF_FORGE_SHOWN + 1
    assert lines[-1] == "… and 2 more: /forge status"


async def test_a_full_page_says_there_may_be_more(bot, monkeypatch):
    queued = [cr(f"APX-{n}", "queued") for n in range(bot.FORGE_PAGE)]
    canned(monkeypatch, bot, {"/api/change-requests": by_status(queued)})
    lines = await bot.brief_forge_lines(NOW)
    assert lines[0] == f"Forge ({bot.FORGE_PAGE}+):"
    assert lines[-1] == "There may be more: the dashboard's Forge page lists them all"


async def test_one_asked_long_ago_and_merged_today_is_not_lost(bot, monkeypatch):
    # The API lists newest asked first: without its ended_since filter, a request asked before
    # a full page of others would sit on the next page however recently it finished
    old = [cr(f"APX-{n}", "merged", finished="2026-11-01T00:00:00Z")
           for n in range(100, 100 + bot.FORGE_PAGE)]
    late = cr("APX-1", "merged", finished="2026-12-09T03:00:00Z")
    canned(monkeypatch, bot, {"/api/change-requests": by_status([*old, late])})
    assert await bot.brief_forge_lines(NOW) == ["Forge (1):", "APX-1 merged: Add a footer"]


async def test_open_pull_requests_by_project(bot, monkeypatch):
    many = [pr(n, f"PR {n}") for n in range(1, 7)]
    canned(monkeypatch, bot, {"/api/integrations": {"projects": [
        project("APX", prs=[pr(89, "Austin /recommend", "failure"), pr(90, "Pages", None, True)]),
        project("GGD", prs=many, count=30, capped=True),
        project("DCL")]}})
    assert await bot.brief_pr_lines(NOW) == [
        "Pull requests:",
        "APX (2 open):", "#89 Austin /recommend (CI failing)", "#90 Pages (draft)",
        "GGD (30+ open):", "#1 PR 1 (CI passing)", "#2 PR 2 (CI passing)", "#3 PR 3 (CI passing)",
        "#4 PR 4 (CI passing)", "#5 PR 5 (CI passing)", "… and 25+ more"]


async def test_the_brief_command_sends_it_now(bot, projects, monkeypatch):
    replies = []

    async def reply(text, **options):
        replies.append(text)
    msg = SimpleNamespace(text="/brief", reply_text=reply)
    update = SimpleNamespace(effective_user=SimpleNamespace(id=1), effective_message=msg,
                             message=msg, effective_chat=SimpleNamespace(id=1, type="private"))
    await bot.cmd_brief(update, None)
    assert len(replies) == 1 and replies[0].startswith("Good morning.")
    assert "Needs attention:" in replies[0] and replies[0].endswith("Documents: APX 0, GGD 0")
