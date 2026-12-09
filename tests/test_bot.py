import asyncio
import json
import re
from types import SimpleNamespace

import httpx
import pytest

from tests.conftest import INTERNAL_KEY


async def test_status_uses_only_the_bot_header(monkeypatch):
    from src.telegram_bot import bot
    calls, replies = [], []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={
            "projects": {"total": 1, "by_stage": {"live": 1}}, "tasks": {"open": 0, "critical": 0},
            "ideas": {"new": 0}, "financials": {
                "monthly_cost_usd": 0, "monthly_revenue_usd": 0, "monthly_profit_usd": 0}})

    real = httpx.AsyncClient
    # Every request goes to the mock: the bot's URL is the live API's address
    monkeypatch.setattr(httpx, "AsyncClient", lambda: real(transport=httpx.MockTransport(handler)))

    async def reply(text):
        replies.append(text)

    update = SimpleNamespace(effective_user=SimpleNamespace(id=1),
                             effective_chat=SimpleNamespace(id=1, type="private"),
                             message=SimpleNamespace(reply_text=reply))
    await bot.cmd_status(update, None)
    (request,) = calls
    assert (request.method, request.url.path) == ("GET", "/api/dashboard/summary")
    assert request.headers["x-bot-auth"] == INTERNAL_KEY
    assert "authorization" not in request.headers and "cookie" not in request.headers
    assert replies[0].startswith("APEX Portfolio Summary")


@pytest.mark.parametrize("command,args", [
    ("cmd_status", []), ("cmd_projects", []), ("cmd_costs", []), ("cmd_idea", ["t", "|", "d"])])
async def test_every_api_command_authenticates(monkeypatch, app, command, args):
    """The real API accepts what each command sends."""
    from src.telegram_bot import bot
    statuses, replies = [], []
    real = httpx.AsyncClient

    async def record(response):
        statuses.append(response.status_code)

    monkeypatch.setattr(httpx, "AsyncClient", lambda: real(
        transport=httpx.ASGITransport(app=app), event_hooks={"response": [record]}))

    async def reply(text):
        replies.append(text)

    update = SimpleNamespace(effective_user=SimpleNamespace(id=1),
                             effective_chat=SimpleNamespace(id=1, type="private"),
                             message=SimpleNamespace(reply_text=reply))
    await getattr(bot, command)(update, SimpleNamespace(args=args))
    assert len(statuses) == 1 and statuses[0] in (200, 201), (statuses, replies)


def test_bot_refuses_to_run_without_the_internal_key(monkeypatch):
    from src.telegram_bot import bot
    monkeypatch.setattr(bot.settings, "apex_internal_key", "")
    monkeypatch.setattr(bot, "build_app", lambda: pytest.fail("the bot started"))
    with pytest.raises(SystemExit, match="APEX_INTERNAL_KEY"):
        bot.run()


async def test_every_command_in_the_bot_help_exists():
    from src.telegram_bot import bot
    replies = []

    async def reply(text):
        replies.append(text)

    await bot.cmd_start(SimpleNamespace(effective_user=SimpleNamespace(id=1),
                                        effective_chat=SimpleNamespace(id=1, type="private"),
                                        message=SimpleNamespace(reply_text=reply)), None)
    advertised = set(re.findall(r"^/(\w+)", replies[0], re.MULTILINE))
    handled = {c for h in bot.build_app().handlers[0] for c in getattr(h, "commands", ())}
    assert not advertised - handled, sorted(advertised - handled)
    assert advertised


# ── /forge ────────────────────────────────────────────────────────

@pytest.fixture
def api(monkeypatch, app):
    """The bot's API calls go to the real app, in process."""
    real = httpx.AsyncClient
    # The bot calls AsyncClient() with no arguments; the tests' own client passes its own
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(**kw) if kw else real(
        transport=httpx.ASGITransport(app=app)))


def message(text):
    replies = []

    async def reply(answer):
        replies.append(answer)
    msg = SimpleNamespace(text=text, reply_text=reply)
    update = SimpleNamespace(effective_user=SimpleNamespace(id=1),
                             effective_chat=SimpleNamespace(id=1, type="private"), message=msg,
                             effective_message=msg)
    return update, replies


@pytest.fixture
async def apx(client):
    res = await client.post("/api/projects", json={"name": "APEX Control", "type": "saas",
                                                   "key": "APX"})
    assert res.status_code == 201, res.text


async def test_forge_queues_a_change_request(api, apx, db):
    from src.telegram_bot import bot
    update, replies = message("/forge apx Add one line to README.md\nKeep it short.")
    await bot.cmd_forge(update, SimpleNamespace(args=None))
    assert replies == ["APX-1 queued"]
    row = await db.fetchrow("select status, text, requested_by from change_requests")
    assert (row["status"], row["text"]) == ("queued", "Add one line to README.md\nKeep it short.")


@pytest.mark.parametrize("text", ["/forge", "/forge APX", "/forge APX   ", "/forge ZZZ Add a thing",
                                  "/forge not-a-key Add a thing"])
async def test_forge_usage(api, apx, db, text):
    from src.telegram_bot import bot
    update, replies = message(text)
    await bot.cmd_forge(update, SimpleNamespace(args=None))
    (reply,) = replies
    assert "Usage:\n/forge <KEY> <request>" in reply
    assert await db.fetchval("select count(*) from change_requests") == 0


async def test_forge_status_shows_the_last_five(api, apx, client, db):
    from src.telegram_bot import bot
    for n in range(6):
        res = await client.post("/api/change-requests", json={"project": "APX", "text": f"Change {n}"})
        assert res.status_code == 201
    await db.execute("update change_requests set status = 'review', "
                     "pr_url = 'https://github.com/x/y/pull/9' where key = 'APX-6'")
    update, replies = message("/forge status")
    await bot.cmd_forge(update, SimpleNamespace(args=None))
    (reply,) = replies
    for key in ("APX-6", "APX-5", "APX-4", "APX-3", "APX-2"):
        assert key in reply
    assert "APX-1 " not in reply and "Change 0" not in reply
    assert "APX-6 — review" in reply and "https://github.com/x/y/pull/9" in reply
    assert "APX-5 — queued" in reply


class FakeBot:
    def __init__(self, fail=False):
        self.sent, self.fail = [], fail

    async def send_message(self, chat_id, text):
        if self.fail:
            raise RuntimeError("Telegram is away")
        self.sent.append((chat_id, text))


async def status_change(db, key, old, new, **extra):
    await db.execute(
        "insert into events (id, kind, source, module, status, payload) values (gen_random_uuid(), "
        "'change_request.status_changed', 'forge_worker', 'forge', 'ok', $1::jsonb)",
        json.dumps({"key": key, "from": old, "to": new, **extra}))


async def test_forge_notifications(api, apx, client, db):
    from src.telegram_bot import bot
    await client.post("/api/change-requests", json={"project": "APX", "text": "Add a thing"})
    await status_change(db, "APX-1", "queued", "building")  # before the bot started
    watch = bot.ForgeWatch()
    fake = FakeBot()
    await bot.forge_notify_once(fake, watch)
    assert fake.sent == []  # what happened before the bot started is not repeated

    await status_change(db, "APX-1", "queued", "building")
    await status_change(db, "APX-1", "building", "review", pr_url="https://github.com/x/y/pull/9")
    await status_change(db, "APX-1", "review", "approved")  # not one Hunter hears about
    await bot.forge_notify_once(fake, watch)
    assert fake.sent == [(bot.OWNER_ID, "APX-1 is building"),
                         (bot.OWNER_ID, "APX-1 is in review: https://github.com/x/y/pull/9")]

    token = "ghp_" + "T" * 36
    await status_change(db, "APX-1", "building", "failed",
                        error=f"gh pr create failed (exit 1): bad token {token}")
    await db.execute("update change_requests set error = null")  # requeued since: the event says
    await bot.forge_notify_once(FakeBot(fail=True), watch)  # not sent: tried again next time
    await bot.forge_notify_once(fake, watch)
    assert fake.sent[-1][1].startswith("APX-1 failed: gh pr create failed (exit 1): bad token")
    assert token not in fake.sent[-1][1]
    count = len(fake.sent)
    await bot.forge_notify_once(fake, watch)
    assert len(fake.sent) == count  # nothing twice


async def test_forge_notice_falls_back_to_the_request(api, apx, client, db):
    """Events from the API's own status changes carry no PR link or reason."""
    from src.telegram_bot import bot
    await client.post("/api/change-requests", json={"project": "APX", "text": "Add a thing"})
    await db.execute("update change_requests set status = 'review', "
                     "pr_url = 'https://github.com/x/y/pull/3'")
    async with httpx.AsyncClient() as http:
        text = await bot.forge_notice(http, {"key": "APX-1", "to": "review"})
    assert text == "APX-1 is in review: https://github.com/x/y/pull/3"


async def test_a_notice_that_keeps_failing_does_not_block_the_rest(api, apx, db, monkeypatch):
    from src.telegram_bot import bot
    monkeypatch.setattr(bot, "MAX_NOTIFY_ATTEMPTS", 2)
    watch = bot.ForgeWatch()
    await bot.forge_notify_once(FakeBot(), watch)
    await status_change(db, "APX-1", "queued", "building")
    await status_change(db, "APX-2", "queued", "building")

    class Picky(FakeBot):
        async def send_message(self, chat_id, text):
            if text.startswith("APX-1"):
                raise RuntimeError("Telegram refuses this one")
            self.sent.append((chat_id, text))
    picky = Picky()
    await bot.forge_notify_once(picky, watch)
    assert picky.sent == [(bot.OWNER_ID, "APX-2 is building")]  # the one after still went
    await bot.forge_notify_once(picky, watch)  # second try: given up
    await bot.forge_notify_once(picky, watch)
    assert picky.sent == [(bot.OWNER_ID, "APX-2 is building")]
    assert not watch.attempts


async def test_events_after_start_are_sent_even_if_the_api_was_down(api, apx, db):
    from src.telegram_bot import bot
    watch = bot.ForgeWatch()  # the bot started; the API was not up for its first polls
    await status_change(db, "APX-1", "queued", "building")
    fake = FakeBot()
    await bot.forge_notify_once(fake, watch)  # first poll that reaches the API
    assert fake.sent == [(bot.OWNER_ID, "APX-1 is building")]


async def test_forge_reports_api_errors_for_a_good_key(monkeypatch):
    from src.telegram_bot import bot
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda: real(transport=httpx.MockTransport(
        lambda request: httpx.Response(500, json=["not", "an", "object"]))))
    update, replies = message("/forge APX Add a thing")
    await bot.cmd_forge(update, SimpleNamespace(args=None))
    assert replies == ["Could not queue the request (500):"]


async def test_an_edited_forge_message_is_answered(api, apx, db):
    from src.telegram_bot import bot
    update, replies = message("/forge APX Add a thing")
    update.message, update.effective_message = None, update.message
    await bot.cmd_forge(update, SimpleNamespace(args=None))
    assert replies == ["APX-1 queued"]


async def test_the_bot_starts_and_stops_the_notification_watch(monkeypatch):
    from src.telegram_bot import bot
    started = asyncio.Event()

    async def watch(_bot, interval=0):
        started.set()
        await asyncio.sleep(3600)
    monkeypatch.setattr(bot, "forge_watch", watch)
    application = SimpleNamespace(bot_data={}, bot=object())
    await bot.start_forge_watch(application)
    await asyncio.wait_for(started.wait(), 5)
    await bot.stop_forge_watch(application)
    task = application.bot_data["forge_watch"]
    with pytest.raises(asyncio.CancelledError):
        await task
    assert task.cancelled()
    built = bot.build_app()
    assert built.post_init is bot.start_forge_watch and built.post_shutdown is bot.stop_forge_watch
