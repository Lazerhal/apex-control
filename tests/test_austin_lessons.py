"""Austin tells Hunter when Grok lessons wait: a notice after a run, and a line in the brief."""
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TimedOut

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
        self.sent, self.errors, self.tried = [], list(errors), 0

    async def send_message(self, chat_id, text, disable_notification):
        self.tried += 1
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
    watch, fake = bot.LessonWatch(), FakeBot()
    await propose(db, 3)
    await bot.lesson_notify_once(fake, watch, MORNING)
    await bot.lesson_notify_once(fake, watch, MORNING)
    assert fake.sent == [("Grok proposed 3 new lessons. 3 Grok lessons are waiting for your OK.\n"
                          "Read them with /grok lessons", True)]  # 5:11: no sound
    # Two runs between two looks are one message
    await propose(db, 1)
    await propose(db, 1)
    await bot.lesson_notify_once(fake, watch, NOON)
    assert fake.sent[1:] == [("Grok proposed 2 new lessons. 5 Grok lessons are waiting for your OK.\n"
                              "Read them with /grok lessons", False)]


async def test_a_restart_neither_loses_nor_repeats_a_notice(api, db):
    from src.telegram_bot import bot
    fake = FakeBot()
    await propose(db, 1)
    await bot.lesson_notify_once(fake, bot.LessonWatch(), NOON)
    assert fake.sent == [("Grok proposed 1 new lesson. 1 Grok lesson is waiting for your OK.\n"
                          "Read them with /grok lessons", False)]
    row = await db.fetchrow("select source, module, target from events where kind = $1", bot.LESSONS_TOLD)
    assert tuple(row) == ("bot", "austin", "1 lesson")
    await propose(db, 2)  # the bot is off
    watch = bot.LessonWatch()
    await bot.lesson_notify_once(fake, watch, NOON)
    await bot.lesson_notify_once(fake, watch, NOON)
    assert [text.split(".")[0] for text, _ in fake.sent[1:]] == ["Grok proposed 2 new lessons"]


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
    assert len(fake.sent) == 1


async def test_a_notice_that_could_not_be_recorded_is_not_repeated(api, db, monkeypatch):
    from src.telegram_bot import bot
    watch, fake, real = bot.LessonWatch(), FakeBot(), bot.api_json

    async def no_post(method, *args, **kwargs):
        if method == "POST":
            raise bot.ApiProblem("Could not reach the APEX API.")
        return await real(method, *args, **kwargs)
    monkeypatch.setattr(bot, "api_json", no_post)
    await propose(db, 1)
    await bot.lesson_notify_once(fake, watch, NOON)
    await bot.lesson_notify_once(fake, watch, NOON)
    assert len(fake.sent) == 1


async def test_only_lessons_still_undecided_are_told(api, db):
    from src.telegram_bot import bot
    watch, fake = bot.LessonWatch(), FakeBot()
    await propose(db, 4)
    await bot.lesson_notify_once(fake, watch, NOON)
    # All of a run decided before the next look, while older ones wait: nothing to tell
    await propose(db, 2, "approved")
    await bot.lesson_notify_once(fake, watch, NOON)
    assert len(fake.sent) == 1
    ids = await propose(db, 3)
    await db.execute("update grok_lessons set status = 'rejected' where id = $1", ids[0])
    await bot.lesson_notify_once(fake, watch, NOON)
    assert fake.sent[1][0].startswith("Grok proposed 2 new lessons. 6 Grok lessons are waiting")


async def poll(bot, fake, watch, start, hours):
    """The watch's polls, one a minute, on a clock that starts at `start`."""
    for minute in range(int(hours * 60)):
        await bot.lesson_notify_once(fake, watch, start + timedelta(minutes=minute))


async def test_an_outage_of_hours_does_not_lose_the_notice(api, db):
    from src.telegram_bot import bot
    watch, fake = bot.LessonWatch(), FakeBot(*[TimedOut(), NetworkError("down")] * 3)
    await propose(db, 1)
    await poll(bot, fake, watch, MORNING, 1.3)
    assert fake.sent == [] and fake.tried == 4  # at 0, 1, 6 and 21 minutes, then hourly
    await poll(bot, fake, watch, MORNING + timedelta(hours=1.3), 3.5)
    assert len(fake.sent) == 1 and fake.tried == 7


async def test_a_notice_is_given_up_in_the_end(api, db, monkeypatch):
    from src.telegram_bot import bot
    monkeypatch.setattr(bot, "LESSON_WAITS", (60, 60))
    watch, fake = bot.LessonWatch(), FakeBot(*[TimedOut()] * 9)
    await propose(db, 1)
    await poll(bot, fake, watch, NOON, 0.2)
    assert fake.sent == [] and fake.tried == 3
    # Not recorded as told: after a restart it is tried again
    fake = FakeBot()
    await bot.lesson_notify_once(fake, bot.LessonWatch(), NOON)
    assert len(fake.sent) == 1


@pytest.mark.parametrize("error", [Forbidden("blocked"), BadRequest("no"), RuntimeError("bug")])
async def test_a_refused_notice_is_not_tried_again(api, db, error):
    from src.telegram_bot import bot
    watch, fake = bot.LessonWatch(), FakeBot(error)
    await propose(db, 1)
    await poll(bot, fake, watch, NOON, 0.1)
    assert fake.sent == [] and fake.tried == 1
    await propose(db, 1)  # the next run is told all the same
    await bot.lesson_notify_once(fake, watch, NOON + timedelta(hours=1))
    assert len(fake.sent) == 1


async def test_a_run_during_the_retries_gets_its_own_tries(api, db, monkeypatch):
    from src.telegram_bot import bot
    monkeypatch.setattr(bot, "LESSON_WAITS", (60, 60))
    watch, fake = bot.LessonWatch(), FakeBot(*[TimedOut()] * 3)
    await propose(db, 1)
    await poll(bot, fake, watch, NOON, 2 / 60)
    await propose(db, 1)
    await poll(bot, fake, watch, NOON + timedelta(minutes=2), 2 / 60)  # the third failure is its first
    assert [text.split(".")[0] for text, _ in fake.sent] == ["Grok proposed 2 new lessons"]


async def test_the_pause_telegram_asks_for_is_kept(api, db, monkeypatch):
    from src.telegram_bot import bot
    monkeypatch.setattr(bot, "LESSON_WAITS", ())  # no failed try is allowed, and a pause is none
    watch, fake = bot.LessonWatch(), FakeBot(RetryAfter(3600))
    await propose(db, 1)
    await poll(bot, fake, watch, NOON, 1)
    assert fake.sent == [] and fake.tried == 1  # nothing for the whole hour
    await bot.lesson_notify_once(fake, watch, NOON + timedelta(hours=1))
    assert len(fake.sent) == 1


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
    for name in ("forge_watch", "approval_watch", "intake_watch"):
        monkeypatch.setattr(bot, name, idle)
    application = SimpleNamespace(bot_data={}, bot=object())
    await bot.start_background(application)
    await asyncio.wait_for(started.wait(), 5)
    await bot.stop_background(application)
    assert application.bot_data["lesson_watch"].cancelled()
