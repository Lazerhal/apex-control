"""Austin's /today and /inbox: Google Calendar and Gmail, read-only, owner only."""
from datetime import datetime, timedelta, timezone
from threading import get_ident
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest

from src.config import Settings
from src.integrations import google
from src.integrations.google import GoogleAuthError

CHICAGO = ZoneInfo("America/Chicago")
# Wednesday 9 Dec 2026, 10:00 in Chicago (16:00 UTC)
NOW = datetime(2026, 12, 9, 10, 0, tzinfo=CHICAGO)


def event(summary, start, end, location=None, all_day=False):
    return {"summary": summary, "start": start, "end": end, "all_day": all_day, "location": location}


EVENTS = [
    event("Standup", "2026-12-09T16:00:00+00:00", "2026-12-09T16:15:00+00:00", "Zoom"),  # 10:00 Chicago
    event("Dentist", "2026-12-09T20:30:00Z", "2026-12-09T21:30:00Z", "12 Main St"),  # 2:30 PM
    event("Birthday", "2026-12-10", "2026-12-11", all_day=True),
    event("Flight", "2026-12-10T13:05:00-05:00", "2026-12-10T15:00:00-05:00", "AUS"),  # 12:05 PM
]


def message(text="/today", user_id=1, chat_id=1, chat_type="private"):
    replies = []

    async def reply(answer, **options):
        replies.append(answer)
    msg = SimpleNamespace(text=text, reply_text=reply)
    return SimpleNamespace(effective_user=SimpleNamespace(id=user_id),
                           effective_chat=SimpleNamespace(id=chat_id, type=chat_type),
                           message=msg, effective_message=msg), replies


@pytest.fixture
def bot(monkeypatch):
    from src.telegram_bot import bot
    monkeypatch.setattr(bot, "OWNER_ID", 1)
    return bot


@pytest.fixture
def freeze_bot_time(bot, monkeypatch):
    def freeze(moment):
        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return moment.astimezone(tz)

        monkeypatch.setattr(bot, "datetime", FixedDateTime)
    return freeze


@pytest.fixture
def fake_google(monkeypatch):
    fake = SimpleNamespace(events=list(EVENTS), emails=[], error=None, calls=[])

    def between(start, end, creds=None):
        fake.calls.append(("events", start, end))
        if fake.error:
            raise fake.error
        return fake.events

    def recent(n=10, creds=None):
        fake.calls.append(("emails", n))
        if fake.error:
            raise fake.error
        return fake.emails
    monkeypatch.setattr(google, "list_events_between", between)
    monkeypatch.setattr(google, "list_recent_emails", recent)
    return fake


def mail(sender, subject, date, snippet=""):
    return {"from": sender, "subject": subject, "date": date, "snippet": snippet}


# ── /today ────────────────────────────────────────────────────────

def test_today_lists_today_and_tomorrow_in_chicago_time(bot):
    text = bot.today_reply(EVENTS, NOW)
    assert text == (
        "Today, Wed Dec 9\n"
        "10:00 AM — Standup @ Zoom\n"
        "2:30 PM — Dentist @ 12 Main St\n\n"
        "Tomorrow, Thu Dec 10\n"
        "All day — Birthday\n"
        "12:05 PM — Flight @ AUS\n\n"
        "(times in America/Chicago)")


def test_an_empty_day_says_so(bot):
    text = bot.today_reply([], NOW)
    assert text.count("Nothing on the calendar") == 2


def test_an_event_that_began_yesterday_is_still_on_today(bot):
    long = event("Conference", "2026-12-08T09:00:00-06:00", "2026-12-09T12:00:00-06:00")
    over = event("Retreat", "2026-12-08T09:00:00-06:00", "2026-12-11T12:00:00-06:00")
    text = bot.today_reply([long, over], NOW)
    today, tomorrow = text.split("\n\n")[:2]
    assert "Until 12:00 PM — Conference" in today and "All day — Retreat" in today
    assert "Conference" not in tomorrow and "All day — Retreat" in tomorrow


def test_a_multi_day_all_day_event_covers_each_day_it_spans(bot):
    trip = event("Trip", "2026-12-09", "2026-12-12", all_day=True)
    text = bot.today_reply([trip], NOW)
    assert text.count("All day — Trip") == 2


def test_an_event_ending_at_midnight_is_not_on_the_next_day(bot):
    late = event("Late", "2026-12-09T22:00:00-06:00", "2026-12-10T00:00:00-06:00")
    today, tomorrow = bot.today_reply([late], NOW).split("\n\n")[:2]
    assert "10:00 PM — Late" in today and "Late" not in tomorrow


def test_an_instantaneous_event_at_midnight_only_appears_on_the_new_day(bot):
    # 06:00 UTC is midnight the following day in Chicago.
    moment = "2026-12-10T06:00:00Z"
    reminder = event("Reminder", moment, moment)
    today, tomorrow = bot.today_reply([reminder], NOW).split("\n\n")[:2]
    assert "Nothing on the calendar" in today
    assert "12:00 AM — Reminder" in tomorrow


def test_times_come_from_the_setting_not_the_event_offset(bot):
    # 09:00 in New York is 8:00 AM in Chicago
    ny = event("Call", "2026-12-09T09:00:00-05:00", "2026-12-09T09:30:00-05:00")
    assert "8:00 AM — Call" in bot.today_reply([ny], NOW)


def test_event_text_is_one_plain_line_and_cut(bot):
    odd = event("Line one\nline two\x07", "2026-12-09T16:00:00Z", "2026-12-09T17:00:00Z", "x" * 500)
    line = bot.today_reply([odd], NOW).splitlines()[1]
    assert line.startswith("10:00 AM — Line one line two @ x") and len(line) < 150


async def test_today_asks_for_two_days_from_local_midnight(bot, fake_google, monkeypatch):
    monkeypatch.setattr(bot.settings, "apex_timezone", "America/Chicago")
    update, replies = message()
    await bot.cmd_today(update, None)
    ((_, start, end),) = fake_google.calls
    assert (start.hour, start.minute, start.utcoffset().total_seconds() / 3600) in {(0, 0, -6.0), (0, 0, -5.0)}
    assert start.tzinfo.key == "America/Chicago"
    assert (end.date() - start.date()).days == 2 and end.hour == 0
    assert replies and "Today," in replies[0] and "Tomorrow," in replies[0]


@pytest.mark.parametrize("month,day,elapsed_hours", [(3, 8, 47), (11, 1, 49)])
async def test_today_uses_local_midnights_across_clock_changes(
        bot, fake_google, freeze_bot_time, monkeypatch, month, day, elapsed_hours):
    freeze_bot_time(datetime(2026, month, day, 12, tzinfo=CHICAGO))
    monkeypatch.setattr(bot.settings, "apex_timezone", CHICAGO.key)
    update, _ = message()
    await bot.cmd_today(update, None)

    ((kind, start, end),) = fake_google.calls
    assert kind == "events"
    assert start.isoformat() == datetime(2026, month, day, tzinfo=CHICAGO).isoformat()
    assert end.date() == start.date() + timedelta(days=2)
    assert (end.hour, end.minute, end.second) == (0, 0, 0)
    assert end.astimezone(timezone.utc) - start.astimezone(timezone.utc) == timedelta(hours=elapsed_hours)


async def test_the_timezone_setting_is_used(bot, fake_google, monkeypatch):
    monkeypatch.setattr(bot.settings, "apex_timezone", "Asia/Tokyo")
    update, replies = message()
    await bot.cmd_today(update, None)
    assert fake_google.calls[0][1].tzinfo.key == "Asia/Tokyo"
    assert "(times in Asia/Tokyo)" in replies[-1]


def test_the_timezone_setting_defaults_to_chicago_and_is_checked(monkeypatch):
    monkeypatch.delenv("APEX_TIMEZONE", raising=False)
    base = {"database_url": "postgresql://x", "apex_session_secret": "s", "jwt_secret_key": "j" * 40,
            "_env_file": None}
    assert Settings(**base).apex_timezone == "America/Chicago"
    assert Settings(**base, apex_timezone="  ").apex_timezone == "America/Chicago"
    assert Settings(**base, apex_timezone="Europe/Paris").apex_timezone == "Europe/Paris"
    with pytest.raises(ValueError, match="IANA time zone"):
        Settings(**base, apex_timezone="Mars/Olympus")


def test_apex_timezone_is_loaded_and_trimmed_from_the_environment(monkeypatch):
    monkeypatch.setenv("APEX_TIMEZONE", "  Pacific/Auckland  ")
    assert Settings(_env_file=None).apex_timezone == "Pacific/Auckland"


# ── /inbox ────────────────────────────────────────────────────────

def test_inbox_shows_sender_subject_time_and_a_snippet(bot):
    emails = [
        mail("Ada Lovelace <ada@example.com>", "Engine notes", "Wed, 09 Dec 2026 15:41:00 +0000", "See the attached"),
        mail("bob@example.com", "Lunch?", "Tue, 08 Dec 2026 23:05:00 -0500", ""),
    ]
    assert bot_text(emails) == (
        "1. Ada Lovelace — Engine notes (9:41 AM)\n"
        "   See the attached\n"
        "2. bob@example.com — Lunch? (Dec 8, 10:05 PM)\n\n"
        "(times in America/Chicago)")


def bot_text(emails):
    from src.telegram_bot import bot
    return bot.inbox_reply(emails, NOW)


def test_an_empty_inbox_says_so():
    assert bot_text([]) == "The inbox is empty."


def test_odd_mail_does_not_break_the_list():
    text = bot_text([mail("", "", "not a date"), mail(None, None, None, None)])
    assert "(unknown sender) — (no subject) (unknown time)" in text


def test_mail_text_is_one_plain_line_and_the_snippet_is_cut():
    text = bot_text([mail("Eve\n<e@x.example>", "Hi\r\nthere", "Wed, 09 Dec 2026 15:41:00 +0000", "word " * 100)])
    first, snippet = text.splitlines()[:2]
    assert first.startswith("1. Eve — Hi there (")
    assert len(snippet) <= 3 + 120 and snippet.endswith("…")


async def test_inbox_reads_ten_emails(bot, fake_google):
    fake_google.emails = [mail("a@x.example", "S", "Wed, 09 Dec 2026 15:41:00 +0000", "snip")]
    update, replies = message("/inbox")
    await bot.cmd_inbox(update, None)
    assert fake_google.calls == [("emails", 10)]
    assert "1. a@x.example — S" in replies[0] and "snip" in replies[0]


async def test_all_ten_long_inbox_entries_fit_in_the_telegram_reply(bot, fake_google):
    fake_google.emails = [
        mail(f"{'A' * 95} <a@x.example>", f"Subject {n:02d} " + "S" * 85,
             "Wed, 09 Dec 2026 15:41:00 +0000", f"Snippet {n:02d} " + "w " * 50)
        for n in range(10)
    ]
    update, replies = message("/inbox")
    await bot.cmd_inbox(update, None)
    (reply,) = replies
    assert 0 < len(reply) <= 4096
    lines = reply.splitlines()
    for n in range(10):
        assert lines[2 * n].startswith(f"{n + 1}. ")
        assert f"Subject {n:02d} " in lines[2 * n]
        assert lines[2 * n + 1].startswith(f"   Snippet {n:02d} ")


async def test_a_long_calendar_is_split_without_losing_events(bot, fake_google, freeze_bot_time, monkeypatch):
    freeze_bot_time(NOW)
    monkeypatch.setattr(bot.settings, "apex_timezone", CHICAGO.key)
    day = NOW.date()
    titles = [f"Calendar event {n:02d} " + "y" * 70 for n in range(30)]
    fake_google.events = [
        event(title, day.isoformat(), (day + timedelta(days=1)).isoformat(), "x" * 100, all_day=True)
        for title in titles
    ]
    update, replies = message()
    await bot.cmd_today(update, None)

    assert len(replies) > 1
    assert all(0 < len(reply) <= 4096 for reply in replies)
    lines = "\n".join(replies).splitlines()
    assert [line for line in lines if line.startswith("All day — ")] == [
        f"All day — {title} @ {'x' * 100}" for title in titles
    ]
    assert "Tomorrow," in replies[-1]


@pytest.mark.parametrize("command,reader", [
    ("cmd_today", "list_events_between"), ("cmd_inbox", "list_recent_emails"),
])
async def test_google_commands_run_the_blocking_read_on_a_worker_thread(bot, monkeypatch, command, reader):
    event_loop_thread = get_ident()
    reader_threads = []

    def read(*args):
        reader_threads.append(get_ident())
        return []

    monkeypatch.setattr(google, reader, read)
    update, replies = message()
    await getattr(bot, command)(update, None)
    (worker_thread,) = reader_threads
    assert worker_thread != event_loop_thread
    assert len(replies) == 1


# ── Expired login, errors, owner only ─────────────────────────────

@pytest.mark.parametrize("command", ["cmd_today", "cmd_inbox"])
async def test_an_expired_login_gets_the_plain_message(bot, fake_google, command):
    fake_google.error = GoogleAuthError("the Google login has expired ...; rerun scripts/google_auth.py")
    update, replies = message()
    await getattr(bot, command)(update, None)
    assert replies == ["Google login expired. Run scripts/google_auth.py at the keyboard"]


@pytest.mark.parametrize("command", ["cmd_today", "cmd_inbox"])
async def test_other_failures_are_short_and_log_only_the_error_type(bot, fake_google, command, caplog):
    fake_google.error = RuntimeError("secret-subject-line from the API")
    update, replies = message()
    await getattr(bot, command)(update, None)
    assert replies == ["Could not read Google right now. Try again in a moment."]
    assert "secret-subject-line" not in caplog.text and "RuntimeError" in caplog.text


@pytest.mark.parametrize("command", ["cmd_today", "cmd_inbox"])
async def test_only_the_owner_can_use_them(bot, fake_google, command):
    update, replies = message(user_id=2)
    await getattr(bot, command)(update, None)
    assert replies == [] and fake_google.calls == []


# The owner's own messages in any chat but their private chat with the bot get nothing
OTHER_CHATS = [
    pytest.param(-100123, "supergroup", id="supergroup"),
    pytest.param(-5, "group", id="group"),
    pytest.param(-100124, "channel", id="channel"),
    pytest.param(1, "group", id="owner-id-but-group-type"),
    pytest.param(1, "supergroup", id="owner-id-but-supergroup-type"),
    pytest.param(2, "private", id="private-but-another-chat"),
]
ALL_COMMANDS = ["cmd_start", "cmd_help", "cmd_status", "cmd_projects", "cmd_costs", "cmd_idea",
                "cmd_forge", "cmd_scout", "cmd_today", "cmd_inbox", "cmd_new",
                "cmd_project", "cmd_note", "cmd_task", "cmd_missing", "cmd_summary",
                "cmd_recommend", "cmd_weekly", "cmd_build", "cmd_decide", "cmd_friction",
                "chat_message", "unknown_command"]


@pytest.mark.parametrize("chat_id,chat_type", OTHER_CHATS)
@pytest.mark.parametrize("command", ["cmd_today", "cmd_inbox"])
async def test_the_owner_in_a_group_gets_no_google_reply_and_no_google_call(
        bot, fake_google, command, chat_id, chat_type, caplog):
    update, replies = message("/inbox", user_id=1, chat_id=chat_id, chat_type=chat_type)
    await getattr(bot, command)(update, None)
    assert replies == [] and fake_google.calls == []
    assert "outside the owner's private chat" in caplog.text and chat_type in caplog.text


@pytest.mark.parametrize("chat_id,chat_type", OTHER_CHATS)
@pytest.mark.parametrize("command", ALL_COMMANDS)
async def test_every_command_ignores_the_owner_outside_the_private_chat(
        bot, fake_google, monkeypatch, command, chat_id, chat_type, caplog):
    def no_network(*args, **kwargs):
        raise AssertionError("no command may call the API from another chat")
    monkeypatch.setattr(httpx, "AsyncClient", no_network)
    update, replies = message("/x a | b", chat_id=chat_id, chat_type=chat_type)
    await getattr(bot, command)(update, SimpleNamespace(args=["a", "|", "b"]))
    assert replies == [] and fake_google.calls == []
    assert "Blocked owner message outside the owner's private chat" in caplog.text


@pytest.mark.parametrize("command", ["cmd_today", "cmd_inbox"])
async def test_the_owner_in_the_private_chat_still_works(bot, fake_google, command):
    fake_google.emails = [mail("a@x.example", "Hello", "Wed, 09 Dec 2026 15:41:00 +0000")]
    update, replies = message(user_id=1, chat_id=1, chat_type="private")
    await getattr(bot, command)(update, None)
    assert len(replies) == 1 and len(fake_google.calls) == 1


async def test_an_update_without_a_chat_is_ignored(bot, fake_google):
    update, replies = message()
    update.effective_chat = None
    await bot.cmd_today(update, None)
    assert replies == [] and fake_google.calls == []


def test_every_registered_command_handler_is_owner_only(bot, monkeypatch):
    monkeypatch.setattr(bot.settings, "telegram_bot_token", "123456:" + "a" * 35)
    from telegram.ext import CommandHandler, MessageHandler
    handlers = [h for h in bot.build_app().handlers[0]
                if isinstance(h, (CommandHandler, MessageHandler))]
    assert handlers
    for handler in handlers:
        # The decorator's wrapper is the one function in the module named "wrapper"
        assert handler.callback.__name__ == "wrapper", handler.callback


def test_the_commands_are_registered_and_do_not_block_other_commands(bot, monkeypatch):
    monkeypatch.setattr(bot.settings, "telegram_bot_token", "123456:" + "a" * 35)
    handlers = [h for h in bot.build_app().handlers[0] if hasattr(h, "commands")]
    found = {next(iter(h.commands)): h for h in handlers}
    for name in ("today", "inbox"):
        assert found[name].block is False


async def test_help_lists_the_new_commands(bot):
    update, replies = message("/help")
    await bot.cmd_start(update, None)
    assert "/today" in replies[0] and "/inbox" in replies[0]


# ── Email stays out of the database, Scout and NVIDIA ─────────────

async def test_email_content_goes_nowhere_but_the_reply(bot, fake_google, db, monkeypatch):
    def no_network(*args, **kwargs):
        raise AssertionError("the Google commands must not call the API, Scout or NVIDIA")
    monkeypatch.setattr(httpx, "AsyncClient", no_network)
    fake_google.emails = [mail("Zed <z@x.example>", "Quarterly numbers", "Wed, 09 Dec 2026 15:41:00 +0000",
                               "private snippet text")]
    before = {t: await db.fetchval(f"select count(*) from {t}") for t in ("scout_reports", "events")}
    update, replies = message("/inbox")
    await bot.cmd_inbox(update, None)
    await bot.cmd_today(*message("/today"))
    assert "Quarterly numbers" in replies[0]
    for table, count in before.items():
        assert await db.fetchval(f"select count(*) from {table}") == count
    for table in ("scout_reports", "events", "ideas"):
        rows = await db.fetch(f"select * from {table}")
        assert "private snippet text" not in str([dict(r) for r in rows])


def test_a_date_with_no_zone_is_read_as_utc():
    text = bot_text([mail("a@x.example", "S", "Wed, 09 Dec 2026 15:41:00 -0000")])
    assert "(9:41 AM)" in text


def test_encoded_headers_are_decoded():
    text = bot_text([mail("=?UTF-8?B?Sm9zw6k=?= <j@x.example>", "=?UTF-8?Q?Caf=C3=A9?=",
                          "Wed, 09 Dec 2026 15:41:00 +0000")])
    assert "1. José — Café (" in text


def test_an_event_with_unreadable_times_does_not_break_today(bot):
    broken = {"summary": "Odd", "start": None, "end": None, "all_day": False, "location": None}
    text = bot.today_reply([broken], datetime.now(CHICAGO))
    assert "Time unknown — Odd" in text and "Tomorrow," in text
