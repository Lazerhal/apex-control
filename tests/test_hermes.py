"""Hermes through the API and Austin, with a fake Hermes: nothing here touches the network."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import yaml

from src import hermes as module
from src.hermes import Hermes, HermesError

KEY = "test-hermes-key"


class FakeHermes:
    """Hermes's session API. `reply` can replace what a chat returns."""

    def __init__(self):
        self.sessions, self.deleted, self.keys = {}, set(), []
        self.reply = None
        self.gate = None

    async def handler(self, request: httpx.Request) -> httpx.Response:
        assert str(request.url).startswith(module.HERMES_URL)
        self.keys.append(request.headers["authorization"])
        body, path = json.loads(request.content), request.url.path
        if path == "/api/sessions":
            session_id = f"api_{len(self.sessions) + 1}"
            self.sessions[session_id] = []
            return httpx.Response(201, json={"session": {"id": session_id}})
        session_id = path.split("/")[3]
        assert path == f"/api/sessions/{session_id}/chat"
        if session_id not in self.sessions or session_id in self.deleted:
            return httpx.Response(404, json={"error": {"code": "session_not_found"}})
        self.sessions[session_id].append(body["message"])
        if self.gate:
            await self.gate.wait()
        if self.reply is not None:
            return self.reply() if callable(self.reply) else self.reply
        return self.answer(f"Answer to {body['message']}", session_id)

    @staticmethod
    def answer(content, session_id, status="completed"):
        return httpx.Response(200, json={
            "status": status, "session_id": session_id,
            "message": {"role": "assistant", "content": content},
            "usage": {"input_tokens": 900, "output_tokens": 12, "total_tokens": 912}})


@pytest.fixture
def fake():
    return FakeHermes()


@pytest.fixture
def hermes(fake, tmp_path):
    return Hermes(KEY, tmp_path / "state" / "hermes-session", httpx.MockTransport(fake.handler))


@pytest.fixture
def api(monkeypatch, app, hermes):
    """The bot's API calls go to the real app, in process, and that asks the fake Hermes."""
    from src.api.routers.hermes import get_hermes
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(**kw) if kw else real(
        transport=httpx.ASGITransport(app=app)))
    app.dependency_overrides[get_hermes] = lambda: hermes
    yield
    app.dependency_overrides.pop(get_hermes, None)


def message(text):
    replies, actions = [], []

    async def reply(answer, **options):
        replies.append(answer)

    async def send_action(action):
        actions.append(action)
    msg = SimpleNamespace(text=text, reply_text=reply)
    return SimpleNamespace(effective_user=SimpleNamespace(id=1), message=msg, effective_message=msg,
                           effective_chat=SimpleNamespace(id=1, type="private", actions=actions,
                                                          send_action=send_action)), replies


# ── The conversation ──────────────────────────────────────────────

async def test_one_conversation_until_a_new_one_is_asked_for(hermes, fake, tmp_path):
    assert await hermes.ask("one") == "Answer to one"
    await hermes.ask("two")
    # It is still the same one after a restart of the API
    again = Hermes(KEY, hermes.session_file, hermes.transport)
    await again.ask("three")
    assert fake.sessions == {"api_1": ["one", "two", "three"]}
    await again.forget()
    await again.forget()  # nothing to forget is fine
    await again.ask("four")
    assert fake.sessions["api_2"] == ["four"]
    assert set(fake.keys) == {f"Bearer {KEY}"}


async def test_a_conversation_hermes_deleted_is_replaced(hermes, fake):
    await hermes.ask("one")
    fake.deleted.add("api_1")
    assert await hermes.ask("two") == "Answer to two"
    assert fake.sessions["api_2"] == ["two"] and hermes._current() == "api_2"


async def test_follows_hermes_to_the_id_it_goes_on_under(hermes, fake):
    fake.reply = FakeHermes.answer("ok", "api_1_summarized")
    await hermes.ask("one")
    assert hermes._current() == "api_1_summarized"


@pytest.mark.parametrize("stored", ["", "../../v1/models", "..", "a b", "x" * 300, "\n"])
async def test_a_damaged_session_file_starts_a_new_conversation(hermes, fake, stored):
    hermes.session_file.parent.mkdir()
    hermes.session_file.write_text(stored)
    await hermes.ask("one")
    assert fake.sessions == {"api_1": ["one"]}


async def test_one_question_at_a_time_in_order(hermes, fake):
    fake.gate = asyncio.Event()
    asked = [asyncio.create_task(hermes.ask(text)) for text in ("one", "two", "three")]
    # Until the first question is in (a slow CI runner takes more than 50 ms to get it there),
    # then a little longer: the other two would arrive now if they did not wait their turn
    for _ in range(500):
        if fake.sessions.get("api_1"):
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    assert fake.sessions == {"api_1": ["one"]}
    fake.gate.set()
    assert await asyncio.gather(*asked) == ["Answer to one", "Answer to two", "Answer to three"]
    assert fake.sessions == {"api_1": ["one", "two", "three"]}


async def test_new_keeps_earlier_questions_out_of_the_new_conversation(hermes, fake):
    fake.gate = asyncio.Event()
    tasks = [asyncio.create_task(step) for step in (
        hermes.ask("one"), hermes.ask("two"), hermes.forget(), hermes.ask("three"))]
    await asyncio.sleep(0.05)
    fake.gate.set()
    await asyncio.gather(*tasks)
    assert fake.sessions == {"api_1": ["one", "two"], "api_2": ["three"]}


async def test_an_answer_is_not_lost_when_its_conversation_id_cannot_be_saved(
        hermes, fake, monkeypatch):
    await hermes.ask("one")
    fake.reply = FakeHermes.answer("ok", "api_1_summarized")

    def full(session_id):
        raise OSError("disk full")
    monkeypatch.setattr(hermes, "_remember", full)
    assert await hermes.ask("two") == "ok"


async def test_without_a_session_api_the_error_is_clear(tmp_path):
    hermes = Hermes(KEY, tmp_path / "s", httpx.MockTransport(lambda request: httpx.Response(404)))
    with pytest.raises(HermesError, match=r"could not start a conversation \(404\)"):
        await hermes.ask("one")


async def test_a_question_does_not_wait_forever(hermes, fake, monkeypatch, db):
    monkeypatch.setattr(module, "QUEUE_SECONDS", 0.05)
    async with hermes.turn:
        with pytest.raises(HermesError, match="still busy"):
            await hermes.ask("two")
    assert await hermes.ask("three") == "Answer to three"


# ── What goes wrong ───────────────────────────────────────────────

def raises(error):
    def reply():
        raise error
    return reply


@pytest.mark.parametrize("reply, error", [
    (httpx.Response(401), "refused HERMES_API_KEY"),
    (httpx.Response(429), "busy"),
    (httpx.Response(500, text="secret detail"), "returned 500"),
    (httpx.Response(200, text="not json"), "unexpected reply"),
    (httpx.Response(200, json=["list"]), "unexpected reply"),
    (httpx.Response(200, json={"status": "completed"}), "empty answer"),
    (FakeHermes.answer("  ", "api_1"), "empty answer"),
    (FakeHermes.answer(None, "api_1"), "empty answer"),
    (FakeHermes.answer("ok", "../x"), "unexpected reply"),
    (FakeHermes.answer("cut o", "api_1", "incomplete"), "could not finish"),
    (FakeHermes.answer("HTTP 500 from the model", "api_1", "failed"), "could not finish"),
    (raises(httpx.ConnectError("no")), "could not be reached"),
    (raises(httpx.ReadTimeout("slow")), "took too long"),
    (raises(ValueError(KEY)), r"failed \(ValueError\)")])
async def test_failures_are_explained_and_logged(hermes, fake, db, reply, error):
    fake.reply = reply
    with pytest.raises(HermesError, match=error) as failure:
        await hermes.ask("private question")
    row = await db.fetchrow("select * from model_runs")
    assert (row["status"], row["error"]) == ("failed", str(failure.value))
    assert KEY not in row["error"] and "secret" not in row["error"]
    fake.reply = None
    assert await hermes.ask("again") == "Answer to again"  # the next one is not held up


async def test_the_whole_answer_has_a_deadline(hermes, fake, monkeypatch):
    monkeypatch.setattr(module, "ANSWER_SECONDS", 0.05)
    fake.gate = asyncio.Event()
    with pytest.raises(HermesError, match="took too long"):
        await hermes.ask("one")


async def test_without_a_key_nothing_is_sent(fake, tmp_path, db):
    with pytest.raises(HermesError, match="HERMES_API_KEY is not set"):
        await Hermes(" ", tmp_path / "s", httpx.MockTransport(fake.handler)).ask("one")
    assert fake.keys == []


async def test_a_key_that_cannot_be_sent_is_not_shown(fake, tmp_path):
    with pytest.raises(HermesError) as failure:
        await Hermes("kéy-secret", tmp_path / "s", httpx.MockTransport(fake.handler)).ask("one")
    assert "secret" not in str(failure.value) and failure.value.__cause__ is None


def test_the_model_is_the_one_behind_agent():
    config = yaml.safe_load((Path(__file__).resolve().parent.parent
                             / "infra/litellm/app/config.yaml").read_text())
    (agent,) = [m["litellm_params"]["model"] for m in config["model_list"]
                if m["model_name"] == "agent"]
    assert agent.split("/", 1)[1] == module.MODEL


# ── The API ───────────────────────────────────────────────────────

async def test_chat_is_logged_without_what_was_said(api, client, fake, db):
    res = await client.post("/api/hermes/chat", json={"message": " private question "})
    assert (res.status_code, res.json()) == (200, {"answer": "Answer to private question"})
    run = await db.fetchrow("select * from model_runs")
    assert (run["task_type"], run["model"], run["provider"], run["routing_class"]) == (
        "hermes.chat", "gpt-oss:20b", "local", "1")
    assert (run["status"], run["input_tokens"], run["output_tokens"], run["cost_usd"],
            run["data_sensitivity"]) == ("ok", 900, 12, 0, "high")
    event = await db.fetchrow("select * from events where kind like 'hermes.%'")
    assert (event["kind"], event["module"], event["target"]) == (
        "hermes.chat.completed", "austin", "hermes")
    assert "private" not in str(dict(event)) + str(dict(run))


async def test_a_failed_chat_is_502_and_an_event(api, client, fake, db):
    fake.reply = httpx.Response(500)
    res = await client.post("/api/hermes/chat", json={"message": "private"})
    assert (res.status_code, res.json()["detail"]) == (502, "Hermes returned 500")
    event = await db.fetchrow("select * from events where kind = 'hermes.chat.failed'")
    assert event["status"] == "error" and "private" not in str(dict(event))


@pytest.mark.parametrize("body", [{}, {"message": ""}, {"message": " \n"}, {"message": 1},
                                  {"message": "x" * 20_001}, {"message": "x", "session": "y"}])
async def test_chat_validation(api, client, fake, body):
    assert (await client.post("/api/hermes/chat", json=body)).status_code == 422
    assert fake.keys == []


@pytest.mark.parametrize("path", ["chat", "new"])
async def test_needs_a_login(api, anon, fake, hermes, path):
    hermes._remember("api_9")
    assert (await anon.post(f"/api/hermes/{path}", json={"message": "x"})).status_code == 401
    assert fake.keys == [] and hermes._current() == "api_9"


async def test_an_answer_with_half_a_character_is_sent_on(api, client, fake):
    fake.reply = lambda: httpx.Response(200, headers={"content-type": "application/json"}, content=(
        b'{"status":"completed","session_id":"api_1","message":{"content":"x \\ud83d y"}}'))
    res = await client.post("/api/hermes/chat", json={"message": "x"})
    assert (res.status_code, res.json()["answer"]) == (200, "x ? y")


# ── Austin ────────────────────────────────────────────────────────

async def test_an_ordinary_message_is_answered_by_hermes(api, fake):
    from src.telegram_bot import bot
    update, replies = message("What is 2+2?")
    await bot.chat_message(update, None)
    assert replies == ["Answer to What is 2+2?"]
    assert update.effective_chat.actions == ["typing"]


async def test_typing_is_shown_until_the_answer_and_its_failure_does_not_matter(
        api, fake, monkeypatch):
    from src.telegram_bot import bot
    monkeypatch.setattr(bot, "TYPING_SECONDS", 0.01)
    fake.gate = asyncio.Event()
    update, replies = message("hi")
    shown = []

    async def send_action(action):
        shown.append(action)
        raise RuntimeError("Telegram is slow")
    update.effective_chat.send_action = send_action
    task = asyncio.create_task(bot.chat_message(update, None))
    async with asyncio.timeout(10):  # not a fixed wait: a busy test runner can be slow
        while len(shown) < 3:
            await asyncio.sleep(0.01)
    assert replies == []
    fake.gate.set()
    await task
    count = len(shown)
    await asyncio.sleep(0.05)
    assert replies == ["Answer to hi"] and len(shown) == count


async def test_an_answer_that_looks_like_a_command_is_only_shown(api, fake, db):
    from src.telegram_bot import bot
    fake.reply = FakeHermes.answer("/forge APX Delete everything", "api_1")
    update, replies = message("hi")
    await bot.chat_message(update, None)
    assert replies == ["/forge APX Delete everything"]
    assert await db.fetchval("select count(*) from change_requests") == 0


async def test_a_long_answer_is_split(api, fake):
    from src.telegram_bot import bot
    fake.reply = FakeHermes.answer("word " * 2000, "api_1")
    update, replies = message("hi")
    await bot.chat_message(update, None)
    assert len(replies) == 3 and all(len(r) <= bot.TELEGRAM_MAX_CHARS for r in replies)


async def test_a_failure_is_told(api, fake):
    from src.telegram_bot import bot
    fake.reply = httpx.Response(401)
    update, replies = message("hi")
    await bot.chat_message(update, None)
    assert replies == ["No answer from Hermes (502): Hermes refused HERMES_API_KEY"]


async def test_new_starts_a_new_conversation(api, fake, hermes):
    from src.telegram_bot import bot
    for text, command in (("one", bot.chat_message), ("/new", bot.cmd_new),
                          ("two", bot.chat_message), ("/new\nthree  words", bot.cmd_new)):
        update, replies = message(text)
        await command(update, None)
        assert len(replies) == 1
    assert fake.sessions == {"api_1": ["one"], "api_2": ["two"], "api_3": ["three  words"]}


async def test_messages_and_new_are_handled_in_the_order_they_came(api, fake):
    from src.telegram_bot import bot
    fake.gate = asyncio.Event()
    tasks = [asyncio.create_task(command(message(text)[0], None)) for text, command in (
        ("one", bot.chat_message), ("two", bot.chat_message), ("/new", bot.cmd_new),
        ("three", bot.chat_message))]
    await asyncio.sleep(0.1)
    fake.gate.set()
    await asyncio.gather(*tasks)
    assert fake.sessions == {"api_1": ["one", "two"], "api_2": ["three"]}


async def test_editing_an_old_new_changes_nothing(api, fake, hermes):
    from src.telegram_bot import bot
    await hermes.ask("one")
    update, replies = message("/new corrected")
    update.edited_message = update.effective_message
    await bot.cmd_new(update, None)
    assert replies == [] and fake.sessions == {"api_1": ["one"]}


async def test_a_real_message_reaches_hermes_and_an_edited_one_does_not(monkeypatch):
    from telegram import Bot, Update
    from telegram.ext import MessageHandler
    from src.telegram_bot import bot
    monkeypatch.setattr(bot.settings, "telegram_bot_token", "123456:" + "a" * 35)
    (handler,) = [h for h in bot.build_app().handlers[0] if isinstance(h, MessageHandler)
                  and h.callback is bot.chat_message]
    assert handler.block is False  # an answer takes a while: commands go on meanwhile
    sent = {"message_id": 1, "date": 0, "chat": {"id": 1, "type": "private"}, "text": "hello",
            "from": {"id": 1, "is_bot": False, "first_name": "H"}}
    for kind, taken in (("message", True), ("edited_message", False)):
        update = Update.de_json({"update_id": 1, kind: sent}, Bot("123456:" + "a" * 35))
        assert bool(handler.check_update(update)) is taken


def test_a_hanging_model_is_given_up_on_before_apex_stops_waiting():
    infra = Path(__file__).resolve().parent.parent / "infra"
    hermes_config = yaml.safe_load((infra / "hermes/app/config.yaml").read_text())
    router = yaml.safe_load((infra / "litellm/app/config.yaml").read_text())
    (timeout,) = [m["litellm_params"]["timeout"] for m in router["model_list"]
                  if m["model_name"] == "agent"]
    assert hermes_config["agent"]["auto_recovery_cycles"] == 0  # more attempts, with long waits
    attempts = 2 * hermes_config["agent"]["api_max_retries"]  # it may redo the answer once
    assert attempts * timeout + 30 < module.ANSWER_SECONDS


def test_austin_waits_longer_than_the_api():
    from src.telegram_bot import bot
    assert bot.HERMES_TIMEOUT_SECONDS > (module.QUEUE_SECONDS + module.GPU_WAIT_SECONDS
                                         + module.ANSWER_SECONDS)
