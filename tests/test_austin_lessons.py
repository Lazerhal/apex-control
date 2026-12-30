"""Austin tells Hunter when Grok lessons wait: a notice after a run, and a line in the brief."""
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
from telegram.error import RetryAfter, TimedOut

CHICAGO = ZoneInfo("America/Chicago")
MORNING = datetime(2026, 12, 30, 5, 11, tzinfo=CHICAGO)
NOON = datetime(2026, 12, 30, 12, 0, tzinfo=CHICAGO)


@pytest.fixture
def api(monkeypatch, app):
    """The bot's API calls go to the real app, in process."""
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(**kw) if kw else real(
        transport=httpx.ASGITransport(app=app)))


class FakeBot:
    def __init__(self, *errors):
        self.sent, self.errors = [], list(errors)

    async def send_message(self, chat_id, text, disable_notification):
        if self.errors:
            raise self.errors.pop(0)
        self.sent.append((text, disable_notification))


async def propose(db, count, status="proposed"):
    """What one run of the job leaves: its lessons and its event."""
    ids = [row["id"] for row in await db.fetch(
        "insert into grok_lessons (repo, text, kind, source, status) select null, "
        "'Check number ' || n, 'check', 'fix', $2 from generate_series(1, $1::int) n returning id",
        count, status)]
    await db.execute(
        "insert into events (id, kind, source, module, status, payload) values (gen_random_uuid(), "
        "'grok.lessons_proposed', 'grok-learn', 'core', 'ok', $1::jsonb)", json.dumps({"lessons": ids}))
    return ids


async def test_a_run_that_proposed_lessons_is_told_once(api, db):
    from src.telegram_bot import bot
    await propose(db, 3)  # before the bot started: the brief says it, not a notice
    watch, fake = bot.LessonWatch(), FakeBot()
    await bot.lesson_notify_once(fake, watch, MORNING)
    assert fake.sent == []
    await propose(db, 2)
    await bot.lesson_notify_once(fake, watch, MORNING)
    await bot.lesson_notify_once(fake, watch, MORNING)
    assert fake.sent == [("Grok proposed 2 new lessons. 5 Grok lessons are waiting for your OK.\n"
                          "Read them with /grok lessons", True)]  # 5:11: no sound
    # Two runs between two looks are one message
    await propose(db, 1)
    await propose(db, 1)
    await bot.lesson_notify_once(fake, watch, NOON)
    assert fake.sent[1:] == [("Grok proposed 2 new lessons. 7 Grok lessons are waiting for your OK.\n"
                              "Read them with /grok lessons", False)]


async def test_a_run_while_the_api_was_down_at_first_is_still_told(api, db, monkeypatch):
    from src.telegram_bot import bot
    watch, fake = bot.LessonWatch(), FakeBot()

    async def down(*args, **kwargs):
        raise bot.ApiProblem("Could not reach the APEX API.")
    with monkeypatch.context() as patch:
        patch.setattr(bot, "api_json", down)
        with pytest.raises(bot.ApiProblem):  # lesson_watch logs it and goes on
            await bot.lesson_notify_once(fake, watch, NOON)
    await propose(db, 1)
    await bot.lesson_notify_once(fake, watch, NOON)
    assert fake.sent == [("Grok proposed 1 new lesson. 1 Grok lesson is waiting for your OK.\n"
                          "Read them with /grok lessons", False)]


async def test_lessons_decided_already_need_no_notice(api, db):
    from src.telegram_bot import bot
    watch, fake = bot.LessonWatch(), FakeBot()
    await propose(db, 2, "approved")
    await bot.lesson_notify_once(fake, watch, NOON)
    assert fake.sent == []


async def test_a_notice_that_fails_is_tried_again_and_given_up(api, db, monkeypatch):
    from src.telegram_bot import bot
    monkeypatch.setattr(bot, "MAX_NOTIFY_ATTEMPTS", 3)
    watch, fake = bot.LessonWatch(), FakeBot(RuntimeError("away"))
    await propose(db, 1)
    await bot.lesson_notify_once(fake, watch, NOON)
    assert fake.sent == []
    await bot.lesson_notify_once(fake, watch, NOON)
    assert len(fake.sent) == 1

    await propose(db, 1)
    fake = FakeBot(*[RuntimeError("away")] * 3)
    for _ in range(4):
        await bot.lesson_notify_once(fake, watch, NOON)
    assert fake.sent == [] and fake.errors == []  # three tries, then left to the brief


async def test_a_run_during_the_retries_gets_its_own_tries(api, db, monkeypatch):
    from src.telegram_bot import bot
    monkeypatch.setattr(bot, "MAX_NOTIFY_ATTEMPTS", 3)
    watch, fake = bot.LessonWatch(), FakeBot(*[RuntimeError("away")] * 3)
    await propose(db, 1)
    await bot.lesson_notify_once(fake, watch, NOON)
    await bot.lesson_notify_once(fake, watch, NOON)
    await propose(db, 1)
    await bot.lesson_notify_once(fake, watch, NOON)  # the third failure in all, its first
    await bot.lesson_notify_once(fake, watch, NOON)
    assert [text.split(".")[0] for text, _ in fake.sent] == ["Grok proposed 2 new lessons"]


async def test_a_pause_telegram_asks_for_is_not_a_failed_try(api, db, monkeypatch):
    from src.telegram_bot import bot
    monkeypatch.setattr(bot, "MAX_NOTIFY_ATTEMPTS", 2)
    watch, fake = bot.LessonWatch(), FakeBot(*[RetryAfter(3600)] * 5)
    await propose(db, 1)
    for _ in range(6):
        await bot.lesson_notify_once(fake, watch, NOON)
    assert len(fake.sent) == 1


async def test_a_notice_that_may_have_arrived_is_not_sent_over_and_over(api, db):
    from src.telegram_bot import bot, sending
    watch = bot.LessonWatch()
    await propose(db, 1)
    fake = FakeBot(*[TimedOut()] * 10)
    for _ in range(10):
        await bot.lesson_notify_once(fake, watch, NOON)
    assert 10 - len(fake.errors) == 1 + sending.MAX_UNCONFIRMED


async def test_the_brief_says_lessons_wait_until_they_are_decided(api, db):
    from src.telegram_bot import bot
    assert await bot.brief_attention_lines(NOON) == ["Needs attention:", "Nothing that APEX can see"]
    await propose(db, 1)
    assert await bot.brief_attention_lines(NOON) == [
        "Needs attention:", "1 Grok lesson is waiting for your OK: /grok lessons"]
    await propose(db, 73)
    # Days later too, and with no notice sent
    assert (await bot.brief_attention_lines(NOON + timedelta(days=3)))[1:] == [
        "74 Grok lessons are waiting for your OK: /grok lessons"]
    await db.execute("update grok_lessons set status = 'approved'")
    assert await bot.brief_attention_lines(NOON) == ["Needs attention:", "Nothing that APEX can see"]


async def test_the_brief_still_comes_when_grok_cannot_be_read(api, monkeypatch):
    from src.telegram_bot import bot
    real = bot.api_json

    async def odd(method, path, *args, **kwargs):
        return {} if path == "/api/grok" else await real(method, path, *args, **kwargs)
    monkeypatch.setattr(bot, "api_json", odd)
    assert await bot.brief_attention_lines(NOON) == [
        "Needs attention:", "Could not read the Grok lessons this morning."]


async def test_the_watch_starts_and_stops_with_the_bot(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from src.telegram_bot import bot
    started = asyncio.Event()

    async def watch(_bot, interval=0):
        started.set()
        await asyncio.sleep(3600)

    async def idle(*args):
        await asyncio.sleep(3600)
    monkeypatch.setattr(bot, "lesson_watch", watch)
    for name in ("forge_watch", "approval_watch"):
        monkeypatch.setattr(bot, name, idle)
    application = SimpleNamespace(bot_data={}, bot=object())
    await bot.start_background(application)
    await asyncio.wait_for(started.wait(), 5)
    await bot.stop_background(application)
    assert application.bot_data["lesson_watch"].cancelled()
