"""A reply of Austin's that times out on the way to Telegram is sent again (sending.py)."""
import logging
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest
from telegram import Bot, Chat, Message
from telegram.error import BadRequest, NetworkError, TimedOut

from src.telegram_bot import sending

TOKEN = "123456789:" + "T" * 35


class FakeTelegram:
    """Telegram's side: each item of `answers` is an error to raise, or a (status, body)."""

    def __init__(self, *answers):
        self.answers, self.calls, self.timeouts = list(answers), [], []

    def __call__(self, request):
        self.calls.append(request.url.path.rsplit("/", 1)[-1])
        self.timeouts.append(request.extensions["timeout"])
        answer = self.answers.pop(0) if self.answers else None
        if isinstance(answer, Exception):
            raise answer
        if answer:
            return httpx.Response(answer[0], json=answer[1])
        return httpx.Response(200, json={"ok": True, "result": {
            "message_id": 100 + len(self.calls), "date": 1, "chat": {"id": 1, "type": "private"},
            "text": "hi"}})


@pytest.fixture
def waits(monkeypatch):
    waited = []

    async def sleep(seconds):
        waited.append(seconds)
    monkeypatch.setattr(sending.asyncio, "sleep", sleep)
    return waited


async def reply(telegram, handler=None, wrapped=True):
    """Runs a handler, by default one that replies "hi", with the owner's message on a bot whose
    requests go to the fake Telegram."""
    from src.telegram_bot import bot
    austin = Bot(TOKEN, request=sending.ReplyRequest(
        httpx_kwargs={"transport": httpx.MockTransport(telegram)}))
    message = Message(5, datetime.now(timezone.utc), Chat(1, "private"), text="/grok")
    message.set_bot(austin)

    async def says_hi(update, context):
        return await update.effective_message.reply_text("hi")
    update = SimpleNamespace(effective_user=SimpleNamespace(id=bot.OWNER_ID),
                             effective_chat=SimpleNamespace(id=bot.OWNER_ID, type="private"),
                             effective_message=message)
    handler = handler or says_hi
    await austin._request[1].initialize()
    try:
        return await (bot.owner_only(handler) if wrapped else handler)(update, None)
    finally:
        await austin._request[1].shutdown()


async def test_a_reply_that_never_left_is_sent_again(waits, caplog):
    telegram = FakeTelegram(httpx.ConnectTimeout("t"), httpx.ConnectError("c"))
    with caplog.at_level(logging.INFO):
        sent = await reply(telegram)
    assert sent.message_id == 103 and telegram.calls == ["sendMessage"] * 3
    assert waits == [1, 4]
    assert "Reply not sent, try 1 (ConnectTimeout); sending it again in 1 s" in caplog.text
    assert "T" * 35 not in caplog.text  # the URL with the token is not logged


async def test_it_is_given_up_after_the_last_try(waits, caplog):
    telegram = FakeTelegram(*[httpx.ConnectTimeout("t")] * 9)
    with pytest.raises(TimedOut):
        await reply(telegram)
    assert len(telegram.calls) == 1 + len(sending.WAITS)
    assert "Reply given up after 3 tries (ConnectTimeout)" in caplog.text


@pytest.mark.parametrize("error", [httpx.ReadTimeout("r"), httpx.WriteTimeout("w"),
                                   httpx.ReadError("x"), httpx.RemoteProtocolError("gone")])
async def test_a_reply_that_may_have_arrived_is_sent_again_fewer_times(waits, caplog, error):
    telegram = FakeTelegram(error)
    assert (await reply(telegram)).message_id == 102
    assert "Reply not confirmed, try 1" in caplog.text
    telegram = FakeTelegram(*[error] * 9)
    with pytest.raises(NetworkError):
        await reply(telegram)
    assert len(telegram.calls) == 1 + sending.MAX_UNCONFIRMED


async def test_the_two_kinds_are_counted_together(waits):
    lost, away = httpx.ReadTimeout("r"), httpx.ConnectTimeout("t")
    telegram = FakeTelegram(lost, away, away, away, away)
    with pytest.raises(TimedOut):
        await reply(telegram)
    assert len(telegram.calls) == 3


async def test_a_reply_never_holds_up_the_next_command_for_long(monkeypatch):
    clock = [100.0]

    async def sleep(seconds):
        clock[0] += seconds

    class Slow(FakeTelegram):
        """Every try takes as long as it can: a lost answer, or a connection never made."""
        def __call__(self, request):
            error = self.answers[0] if self.answers else None
            clock[0] += sending.READ_TIMEOUT if isinstance(error, httpx.ReadTimeout) else 5
            return super().__call__(request)
    monkeypatch.setattr(sending.asyncio, "sleep", sleep)
    monkeypatch.setattr(sending, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    lost, away = httpx.ReadTimeout("r"), httpx.ConnectTimeout("t")
    for errors in ([away] * 9, [lost] * 9, [lost, away, away], [away, lost, away], [away, away, lost]):
        clock[0], telegram = 100.0, Slow(*errors)
        with pytest.raises(TimedOut):
            await reply(telegram)
        assert len(telegram.calls) >= 2 and clock[0] - 100 <= 26


@pytest.mark.parametrize("command", ["status", "projects"])
async def test_a_command_whose_reply_failed_does_not_say_its_data_did(waits, monkeypatch, client, app, command):
    from src.telegram_bot import bot
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(**kw) if kw else real(
        transport=httpx.ASGITransport(app=app)))
    telegram = FakeTelegram(*[httpx.ReadTimeout("r")] * 2)
    # The handler is wrapped in owner_only already
    with pytest.raises(TimedOut):
        await reply(telegram, bot.COMMANDS[command][0], wrapped=False)
    assert telegram.calls == ["sendMessage"] * 2  # the reply and its one copy, and no error reply


async def test_a_cancel_whose_reply_failed_does_not_say_the_api_did(waits, monkeypatch, client, app):
    from src.telegram_bot import bot
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(**kw) if kw else real(
        transport=httpx.ASGITransport(app=app)))
    telegram = FakeTelegram(*[httpx.ReadTimeout("r")] * 2)

    async def cancel(update, context):
        await bot.forge_cancel(update, "APX-99")
    with pytest.raises(TimedOut):
        await reply(telegram, cancel)
    assert telegram.calls == ["sendMessage"] * 2


async def test_an_answer_from_telegram_is_never_sent_again(waits):
    telegram = FakeTelegram((400, {"ok": False, "error_code": 400, "description": "Bad Request: no"}))
    with pytest.raises(BadRequest):
        await reply(telegram)
    telegram_502 = FakeTelegram((502, {"ok": False, "error_code": 502, "description": "Bad Gateway"}))
    with pytest.raises(NetworkError):
        await reply(telegram_502)
    assert len(telegram.calls) == len(telegram_502.calls) == 1 and waits == []


async def test_only_replies_are_sent_again(waits):
    async def typing(update, context):
        await update.effective_message.chat.send_action("typing")

    async def with_chat(update, context):
        update.effective_message.chat.set_bot(update.effective_message.get_bot())
        await typing(update, context)
    telegram = FakeTelegram(httpx.ConnectTimeout("t"))
    with pytest.raises(TimedOut):
        await reply(telegram, with_chat)
    assert telegram.calls == ["sendChatAction"]
    # A notice, sent outside a handler, has its own retries
    telegram = FakeTelegram(httpx.ConnectTimeout("t"))

    async def notice(update, context):
        await update.effective_message.get_bot().send_message(1, "APX-1 is building")
    with pytest.raises(TimedOut):
        await reply(telegram, notice, wrapped=False)
    assert telegram.calls == ["sendMessage"] and waits == []


async def test_a_slow_answer_is_waited_for_and_the_bot_uses_it(waits):
    from src.telegram_bot import bot
    telegram = FakeTelegram()
    await reply(telegram)
    assert telegram.timeouts[0]["read"] == sending.READ_TIMEOUT == 10
    assert isinstance(bot.build_app().bot.request, sending.ReplyRequest)


def test_what_may_have_arrived():
    def caused(error, cause):
        error.__cause__ = cause
        return error
    assert sending.may_have_arrived(caused(TimedOut(), httpx.ReadTimeout("r")))
    assert not sending.may_have_arrived(caused(TimedOut(), httpx.ConnectTimeout("t")))
    assert not sending.may_have_arrived(BadRequest("no"))
    assert not sending.may_have_arrived(RuntimeError("bug"))
