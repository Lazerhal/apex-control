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
                             effective_message=SimpleNamespace(reply_text=reply))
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

    async def reply(text, **options):
        replies.append(text)

    # As Telegram sends it: /idea reads the whole message
    text = " ".join([command.replace("cmd_", "/"), *args])
    update = SimpleNamespace(effective_user=SimpleNamespace(id=1),
                             effective_chat=SimpleNamespace(id=1, type="private"),
                             effective_message=SimpleNamespace(text=text, reply_text=reply))
    await getattr(bot, command)(update, SimpleNamespace(args=args))
    # /costs asks four times: the costs, the model budgets, Claude Code's tokens, what was bought
    assert len(statuses) == (4 if command == "cmd_costs" else 1), (statuses, replies)
    assert all(s in (200, 201) for s in statuses), (statuses, replies)


def test_bot_refuses_to_run_without_the_internal_key(monkeypatch):
    from src.telegram_bot import bot
    monkeypatch.setattr(bot.settings, "apex_internal_key", "")
    monkeypatch.setattr(bot, "build_app", lambda: pytest.fail("the bot started"))
    with pytest.raises(SystemExit, match="APEX_INTERNAL_KEY"):
        bot.run()


async def test_owner_calls_send_austin_s_own_key_and_others_the_shared_one(monkeypatch):
    from src.telegram_bot import bot
    from tests.conftest import INTERNAL_KEY, OWNER_BOT_KEY
    sent = []

    def handler(request):
        sent.append(dict(request.headers))
        return httpx.Response(200, json={})
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda: real(transport=httpx.MockTransport(handler)))
    await bot.api_json("POST", "/api/approvals/A-1/approve", "approve A-1", owner=True)
    await bot.api_json("GET", "/api/approvals", "list approvals")
    assert sent[0]["x-bot-auth"] == OWNER_BOT_KEY and sent[0]["x-telegram-user"] == "1"
    assert sent[1]["x-bot-auth"] == INTERNAL_KEY and "x-telegram-user" not in sent[1]


async def test_without_its_own_key_austin_does_not_send_owner_decisions(monkeypatch):
    from src.telegram_bot import bot
    monkeypatch.setattr(bot.settings, "apex_owner_bot_key", "")
    monkeypatch.setattr(httpx, "AsyncClient", lambda: pytest.fail("the API was called"))
    with pytest.raises(bot.ApiProblem, match="APEX_OWNER_BOT_KEY is not set"):
        await bot.api_json("POST", "/api/control/resume", "resume APEX", owner=True)


async def test_without_its_own_key_austin_still_pauses_as_the_bot(monkeypatch):
    """Stopping work is always allowed, so /pause does not need Austin's own key."""
    from src.telegram_bot import bot
    from tests.conftest import INTERNAL_KEY
    monkeypatch.setattr(bot.settings, "apex_owner_bot_key", "")
    sent, replies = [], []

    def handler(request):
        sent.append(dict(request.headers))
        return httpx.Response(200, json={"changed": True})
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda: real(transport=httpx.MockTransport(handler)))

    async def reply(text):
        replies.append(text)
    update = SimpleNamespace(effective_user=SimpleNamespace(id=1),
                             effective_chat=SimpleNamespace(id=1, type="private"),
                             effective_message=SimpleNamespace(text="/pause", reply_text=reply),
                             edited_message=None)
    await bot.cmd_pause(update, SimpleNamespace(args=[]))
    assert sent[0]["x-bot-auth"] == INTERNAL_KEY and "x-telegram-user" not in sent[0]
    assert replies[0].startswith("APEX paused."), replies


async def test_every_command_in_the_bot_help_exists():
    from src.telegram_bot import bot
    replies = []

    async def reply(text):
        replies.append(text)

    await bot.cmd_start(SimpleNamespace(effective_user=SimpleNamespace(id=1),
                                        effective_chat=SimpleNamespace(id=1, type="private"),
                                        effective_message=SimpleNamespace(reply_text=reply)), None)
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


async def test_forge_lite_queues_for_nemotron(api, apx, db):
    from src.telegram_bot import bot
    update, replies = message("/forge Lite apx Fix a typo\nin README.md")
    await bot.cmd_forge(update, SimpleNamespace(args=None))
    assert replies == ["APX-1 queued for Forge Lite"]
    row = await db.fetchrow("select model, text from change_requests")
    assert (row["model"], row["text"]) == ("nemotron", "Fix a typo\nin README.md")


async def test_forge_lite_is_refused_for_a_private_repo(api, client, db):
    from src.telegram_bot import bot
    res = await client.post("/api/projects", json={"name": "Private", "type": "saas", "key": "GGD"})
    assert res.status_code == 201, res.text
    update, replies = message("/forge lite GGD Fix a typo")
    await bot.cmd_forge(update, SimpleNamespace(args=None))
    assert "may only be used on public repos" in replies[0]
    assert await db.fetchval("select count(*) from change_requests") == 0


async def test_forge_grok_queues_for_grok_and_shows_the_trial(api, apx, db):
    from src.telegram_bot import bot
    update, replies = message("/forge grok")
    await bot.cmd_forge(update, SimpleNamespace(args=None))
    assert replies == ["No Grok jobs yet. Queue one with /forge grok APX <request>."]
    update, replies = message("/forge Grok apx Sort the ideas\nby score")
    await bot.cmd_forge(update, SimpleNamespace(args=None))
    assert replies == ["APX-1 queued for Grok"]
    row = await db.fetchrow("select model, text from change_requests")
    assert (row["model"], row["text"]) == ("grok", "Sort the ideas\nby score")
    await db.execute("update change_requests set status = 'failed'")
    update, replies = message("/forge grok")
    await bot.cmd_forge(update, SimpleNamespace(args=None))
    assert "0 of 1 jobs finished" in replies[0] and "Rescued" not in replies[0]
    assert "Failed before Grok started, not counted: 1" in replies[0]
    assert "Allowance used: not measured yet" in replies[0] and "after v1" not in replies[0]


def test_the_trial_text_says_when_to_stop():
    from src.telegram_bot import bot
    text = bot.grok_trial_text({
        "jobs": 7, "finished": 6, "waiting": 0, "in_review": 1, "merged": 5, "merged_with_help": 2,
        "merged_unknown": 1, "failed": 1, "cut_off": 1, "not_started": 0, "closed": 0, "rescued": 3, "judged": 5,
        "over_limit": True, "runs": 7,
        "input_tokens": 1_000_000, "output_tokens": 50_000, "allowance_used": 12.5, "allowance_jobs": 4})
    assert "Merged as Grok wrote it: 2" in text and "could not check who fixed what: 1" in text
    assert "Rescued: 3 of 5" in text and "before Grok started" not in text
    assert "Cut off by a restart of the worker, not counted: 1" in text
    assert "about 12.5% of a period for the 4 measured. Tokens: 1,050,000 in 7 runs" in text and "More than 3 in 10" in text


@pytest.mark.parametrize("text", ["/forge", "/forge APX", "/forge APX   ", "/forge ZZZ Add a thing",
                                  "/forge not-a-key Add a thing", "/forge lite", "/forge lite APX",
                                  "/forge lite ZZZ Add a thing", "/forge grok APX", "/forge grok ZZZ Add a thing"])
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


# ── /forge cancel ─────────────────────────────────────────────────

async def queue(client, text="Change"):
    res = await client.post("/api/change-requests", json={"project": "APX", "text": text})
    assert res.status_code == 201, res.text
    return res.json()["key"]


@pytest.mark.parametrize("status", ["queued", "building"])
@pytest.mark.parametrize("text", ["/forge cancel APX-1", "/forge cancel apx-1", "/forge  CANCEL   APX-1  "])
async def test_forge_cancel_cancels_a_queued_or_building_request(api, apx, client, db, status, text):
    from src.telegram_bot import bot
    await queue(client)
    await db.execute("update change_requests set status = $1 where key = 'APX-1'", status)
    update, replies = message(text)
    await bot.cmd_forge(update, SimpleNamespace(args=None))
    assert replies == ["APX-1 is now cancelled"]
    row = await db.fetchrow("select status, finished_at from change_requests where key = 'APX-1'")
    assert row["status"] == "cancelled" and row["finished_at"] is not None
    event = await db.fetchrow("select payload, actor from events where kind = 'change_request.status_changed'")
    assert json.loads(event["payload"])["from"] == status and json.loads(event["payload"])["to"] == "cancelled"


@pytest.mark.parametrize("status", ["planning", "review", "approved", "merged", "rejected", "failed",
                                    "cancelled"])
async def test_forge_cancel_leaves_other_requests_alone(api, apx, client, db, status):
    from src.telegram_bot import bot
    await queue(client)
    await db.execute("update change_requests set status = $1 where key = 'APX-1'", status)
    update, replies = message("/forge cancel APX-1")
    await bot.cmd_forge(update, SimpleNamespace(args=None))
    assert replies == [f"APX-1 is {status}: only queued or building requests can be cancelled."]
    assert await db.fetchval("select status from change_requests where key = 'APX-1'") == status
    assert await db.fetchval("select count(*) from events where kind = 'change_request.status_changed'") == 0


async def test_forge_cancel_only_cancels_the_named_request(api, apx, client, db):
    from src.telegram_bot import bot
    await queue(client)
    await queue(client)
    update, replies = message("/forge cancel APX-2")
    await bot.cmd_forge(update, SimpleNamespace(args=None))
    assert replies == ["APX-2 is now cancelled"]
    assert dict(await db.fetch("select key, status from change_requests")) == {
        "APX-1": "queued", "APX-2": "cancelled"}


async def test_forge_cancel_unknown_request(api, apx, db):
    from src.telegram_bot import bot
    update, replies = message("/forge cancel APX-99")
    await bot.cmd_forge(update, SimpleNamespace(args=None))
    assert replies == ["No change request APX-99."]


@pytest.mark.parametrize("text", ["/forge cancel", "/forge cancel   ", "/forge cancel APX", "/forge cancel 12",
                                  "/forge cancel APX-1 now", "/forge cancel ../x", "/forge cancel APX-1/cancel"])
async def test_forge_cancel_needs_a_request_key(api, apx, client, db, text):
    from src.telegram_bot import bot
    await queue(client)
    update, replies = message(text)
    await bot.cmd_forge(update, SimpleNamespace(args=None))
    (reply,) = replies
    assert reply.startswith("Say which request to cancel, like APX-12.") and "/forge cancel <KEY-n>" in reply
    assert await db.fetchval("select status from change_requests") == "queued"


async def test_a_request_that_reaches_review_during_the_cancel_is_not_cancelled(
        monkeypatch, app, client, apx, db):
    """The status is checked again, locked, by the API: the build finishes between the lookup
    and the cancel, and the request (with its PR) must stay in review."""
    from src.telegram_bot import bot
    await queue(client)
    await db.execute("update change_requests set status = 'building' where key = 'APX-1'")

    async def finish_build(response):
        if response.request.method == "GET":
            await db.execute("update change_requests set status = 'review' where key = 'APX-1'")
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda: real(
        transport=httpx.ASGITransport(app=app), event_hooks={"response": [finish_build]}))
    update, replies = message("/forge cancel APX-1")
    await bot.cmd_forge(update, SimpleNamespace(args=None))
    assert replies == ["Could not cancel APX-1: APX-1 is now review: it can only be cancelled "
                       "from queued, building"]
    assert await db.fetchval("select status from change_requests where key = 'APX-1'") == "review"


async def test_the_cancel_request_carries_the_statuses_it_may_cancel(monkeypatch):
    from src.telegram_bot import bot
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path, request.url.params.get_list("only_from")))
        if request.method == "GET":
            return httpx.Response(200, json={"key": "APX-1", "status": "queued"})
        return httpx.Response(200, json={"key": "APX-1", "status": "cancelled"})
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda: real(transport=httpx.MockTransport(handler)))
    update, replies = message("/forge cancel APX-1")
    await bot.cmd_forge(update, SimpleNamespace(args=None))
    assert replies == ["APX-1 is now cancelled"]
    assert seen == [("GET", "/api/change-requests/APX-1", []),
                    ("POST", "/api/change-requests/APX-1/cancel", ["queued", "building"])]


@pytest.mark.parametrize("answer", [
    httpx.Response(200, text="<html>proxy page</html>"), httpx.Response(200, json={"key": "APX-1"}),
    httpx.Response(200, json=["not", "an", "object"])])
async def test_an_unreadable_lookup_answer_is_reported_as_such(monkeypatch, answer):
    from src.telegram_bot import bot
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda: real(transport=httpx.MockTransport(
        lambda request: answer)))
    update, replies = message("/forge cancel APX-1")
    await bot.cmd_forge(update, SimpleNamespace(args=None))
    assert replies == ["Could not read the answer for APX-1 from the APEX API."]


def test_the_key_pattern_follows_the_project_key_rule():
    import re as regex
    from src.forge_rules import PROJECT_KEY_PATTERN
    from src.telegram_bot import bot
    assert not bot.CR_KEY_PATTERN.startswith("^") and PROJECT_KEY_PATTERN.strip("^$") in bot.CR_KEY_PATTERN
    assert regex.fullmatch(bot.CR_KEY_PATTERN, "APX-12") and not regex.fullmatch(bot.CR_KEY_PATTERN, "A-1")


async def test_forge_cancel_uses_the_bot_header_and_the_api_unreachable_is_reported(monkeypatch):
    from src.telegram_bot import bot
    headers = []

    def handler(request):
        headers.append(request.headers.get("x-bot-auth"))
        raise httpx.ConnectError("down")
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda: real(transport=httpx.MockTransport(handler)))
    update, replies = message("/forge cancel APX-1")
    await bot.cmd_forge(update, SimpleNamespace(args=None))
    assert replies == ["Could not reach the APEX API."] and headers == [INTERNAL_KEY]


async def test_forge_cancel_is_only_for_the_owners_private_chat(api, apx, client, db):
    from src.telegram_bot import bot
    await queue(client)
    update, replies = message("/forge cancel APX-1")
    update.effective_chat = SimpleNamespace(id=-100, type="supergroup")
    await bot.cmd_forge(update, SimpleNamespace(args=None))
    assert replies == [] and await db.fetchval("select status from change_requests") == "queued"


async def test_the_help_and_usage_mention_forge_cancel():
    from src.telegram_bot import bot
    assert "/forge cancel <KEY-n>" in bot.FORGE_USAGE
    replies = []

    async def reply(text):
        replies.append(text)
    await bot.cmd_start(SimpleNamespace(effective_user=SimpleNamespace(id=1),
                                        effective_chat=SimpleNamespace(id=1, type="private"),
                                        effective_message=SimpleNamespace(reply_text=reply)), None)
    assert "/forge cancel <KEY-n>" in replies[0]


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
    assert built.post_init is bot.start_background and built.post_shutdown is bot.stop_background
