"""Austin: the update debug log, and commands pasted with something invisible in front."""
import logging
from types import SimpleNamespace

import pytest
from telegram import Bot, Message, Update

OWNER = 1
ZWSP, BOM, NBSP = "​", "﻿", " "
BOT_USERNAME = "austin_bot"


@pytest.fixture
def bot(monkeypatch):
    from src.telegram_bot import bot
    monkeypatch.setattr(bot, "OWNER_ID", OWNER)
    monkeypatch.setattr(bot.settings, "telegram_bot_token", "123456:" + "a" * 35)
    # The command handlers ask the bot for its username, which needs a network call
    monkeypatch.setattr(Bot, "username", property(lambda self: BOT_USERNAME))
    return bot


@pytest.fixture
def replies(monkeypatch):
    """Every reply the real Message objects would send."""
    sent = []

    async def reply_text(self, text, *args, **kwargs):
        sent.append(text)
    monkeypatch.setattr(Message, "reply_text", reply_text)
    return sent


def make_update(text, user_id=OWNER, chat_id=OWNER, chat_type="private", update_id=7, command=True):
    """A real Update. Telegram marks a bot_command entity only when the / is the first character."""
    message = {"message_id": 1, "date": 0, "chat": {"id": chat_id, "type": chat_type},
               "from": {"id": user_id, "is_bot": False, "first_name": "H"}}
    if text is not None:
        message["text"] = text
        if command and text.startswith("/"):
            message["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
    return Update.de_json({"update_id": update_id, "message": message}, Bot("123456:" + "a" * 35))


async def dispatch(bot, update, context=None):
    """Runs an update through the app's handlers as PTB does: groups in order, the first
    matching handler of each group. Returns [(group, callback name)] of the handlers that ran."""
    app = bot.build_app()
    context = context or SimpleNamespace(args=None, bot=SimpleNamespace(username=BOT_USERNAME))
    ran = []
    for group in sorted(app.handlers):
        for handler in app.handlers[group]:
            check = handler.check_update(update)
            if check is not None and check is not False:
                handler.collect_additional_context(context, update, app, check)
                ran.append((group, handler.callback.__name__))
                await handler.callback(update, context)
                break
    return ran


# ── 1. The update log ─────────────────────────────────────────────

def test_the_log_handler_is_in_group_minus_one_and_the_commands_in_group_zero(bot):
    from telegram.ext import CommandHandler, TypeHandler
    app = bot.build_app()
    assert sorted(app.handlers) == [-1, 0]
    (logger_handler,) = app.handlers[-1]
    assert isinstance(logger_handler, TypeHandler) and logger_handler.callback is bot.log_update
    assert any(isinstance(h, CommandHandler) for h in app.handlers[0])


async def test_every_update_is_logged_with_id_chat_type_owner_and_the_first_word_only(
        bot, replies, caplog):
    caplog.set_level(logging.INFO)
    update = make_update("/forge APX Add the secret thing to the README", update_id=4242)
    await bot.log_update(update, None)
    (line,) = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Update ")]
    assert line == "Update 4242: chat_type=private owner=True first_word='/forge'"
    assert "secret" not in caplog.text and "README" not in caplog.text and "APX" not in caplog.text
    assert replies == []


@pytest.mark.parametrize("kwargs,expected", [
    (dict(user_id=OWNER, chat_id=-100, chat_type="supergroup"), "chat_type=supergroup owner=True"),
    (dict(user_id=99, chat_id=99), "chat_type=private owner=False"),
    (dict(user_id=99, chat_id=-5, chat_type="group"), "chat_type=group owner=False"),
])
async def test_the_log_says_where_it_came_from_and_whether_the_sender_is_the_owner(
        bot, caplog, kwargs, expected):
    caplog.set_level(logging.INFO)
    await bot.log_update(make_update("hello there", **kwargs), None)
    assert expected in caplog.text and "there" not in caplog.text


async def test_an_update_without_text_is_logged_too(bot, caplog):
    caplog.set_level(logging.INFO)
    await bot.log_update(make_update(None), None)
    assert "first_word=None" in caplog.text


async def test_invisible_characters_before_the_first_word_are_shown_as_escapes(bot, caplog):
    caplog.set_level(logging.INFO)
    await bot.log_update(make_update(f"{ZWSP}{NBSP}/forge APX hidden"), None)
    assert "first_word='\\u200b\\xa0/forge'" in caplog.text and "hidden" not in caplog.text
    assert ZWSP not in caplog.text and NBSP not in caplog.text  # no raw invisible characters


def test_the_first_word_is_cut_and_never_more_than_one_word(bot):
    assert bot.first_word_for_log("x" * 500) == repr("x" * bot.LOGGED_WORD_CHARS)
    assert bot.first_word_for_log("one two three") == "'one'"
    assert bot.first_word_for_log("line\nbreak") == "'line'"
    assert bot.first_word_for_log("") == "''" and bot.first_word_for_log("   ") == "'   '"
    assert bot.first_word_for_log(None) is None


@pytest.mark.parametrize("text,user,chat,type_", [
    ("/status", OWNER, OWNER, "private"), ("hello", 99, 99, "private"),
    ("/forge x", OWNER, -100, "supergroup"), ("/status", 99, -5, "group")])
async def test_the_log_runs_before_the_commands_for_everyone_and_blocks_nothing(
        bot, replies, caplog, monkeypatch, text, user, chat, type_):
    caplog.set_level(logging.INFO)
    monkeypatch.setitem(bot.COMMANDS, "status", (_recorder([]), True))
    ran = await dispatch(bot, make_update(text, user, chat, type_))
    assert ran[0] == (-1, "log_update")
    assert "Update 7:" in caplog.text


def _recorder(calls):
    async def handler(update, context):
        calls.append((update.effective_message.text, list(context.args or [])))
    handler.__name__ = "recorder"
    return handler


# ── 2. Pasted commands ────────────────────────────────────────────

@pytest.mark.parametrize("prefix", [
    ZWSP, BOM, NBSP, " ", "  ", "\t", "\n", f"{ZWSP}{BOM}", f"{NBSP} {ZWSP}", "⁠", "‎",
    "­", " ", "　"])
async def test_a_command_with_something_invisible_in_front_is_handled_as_typed(bot, replies, prefix):
    update = make_update(f"{prefix}/help", command=False)
    assert not update.effective_message.entities  # Telegram does not see a command here
    ran = await dispatch(bot, update)
    assert ran == [(-1, "log_update"), (0, "wrapper")]
    assert len(replies) == 1 and replies[0].startswith("APEX Control Bot online")


async def test_a_typed_command_is_handled_once_by_its_own_handler(bot, replies):
    ran = await dispatch(bot, make_update("/help"))
    assert ran == [(-1, "log_update"), (0, "wrapper")] and len(replies) == 1


async def test_the_command_gets_its_text_and_arguments(bot, replies, monkeypatch):
    calls = []
    monkeypatch.setitem(bot.COMMANDS, "forge", (_recorder(calls), True))
    await dispatch(bot, make_update(f"{ZWSP}/forge APX Add a line\nKeep it short.", command=False))
    assert calls == [("/forge APX Add a line\nKeep it short.", ["APX", "Add", "a", "line", "Keep", "it",
                                                                 "short."])]
    await dispatch(bot, make_update(f"{BOM}  /Forge   status", command=False))
    assert calls[-1] == ("/Forge   status", ["status"])


async def test_the_real_forge_command_works_with_a_pasted_prefix(bot, replies, monkeypatch):
    """cmd_forge reads the message text and replies through the message."""
    import httpx

    def handler(request):
        return httpx.Response(200, json=[])
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))
    await dispatch(bot, make_update(f"{ZWSP}/forge status", command=False))
    assert replies == ["No change requests yet."]


@pytest.mark.parametrize("text", [
    f"{ZWSP}/nosuchcommand", f"{ZWSP}/", f"{NBSP}/ forge", f"{ZWSP}/forge-x", f"{ZWSP}//help",
    f"{ZWSP}/{'a' * 40}", f"{BOM}/help@someone_else_bot"])
async def test_an_unknown_command_with_an_invisible_prefix_gets_the_explanation(bot, replies, text):
    await dispatch(bot, make_update(text, command=False))
    assert replies == ["That looks like a command, but something invisible was in front of the /. "
                       "Try typing the / yourself."]


async def test_a_command_addressed_to_this_bot_is_accepted(bot, replies):
    await dispatch(bot, make_update(f"{ZWSP}/help@{BOT_USERNAME.upper()}", command=False))
    assert replies[0].startswith("APEX Control Bot online")


@pytest.mark.parametrize("text", ["hello", f"{ZWSP}hello", " hello /help", "  ", ZWSP,
                                  f"{ZWSP}text with / inside", "a/help"])
async def test_ordinary_messages_go_to_hermes_not_to_a_command(bot, replies, monkeypatch, text):
    asked = []

    async def ask_hermes(update, text):
        asked.append(text)
    monkeypatch.setattr(bot, "ask_hermes", ask_hermes)
    await dispatch(bot, make_update(text, command=False))
    shown = text.strip(f"{ZWSP} ")
    assert asked == ([shown] if shown else []) and replies == []


@pytest.mark.parametrize("kwargs", [
    dict(user_id=99, chat_id=99), dict(user_id=99, chat_id=OWNER),
    dict(user_id=OWNER, chat_id=-100, chat_type="supergroup"),
    dict(user_id=OWNER, chat_id=OWNER, chat_type="group")])
async def test_only_the_owner_in_the_private_chat_gets_pasted_commands(bot, replies, kwargs):
    await dispatch(bot, make_update(f"{ZWSP}/help", command=False, **kwargs))
    assert replies == []
    await dispatch(bot, make_update(f"{ZWSP}/nosuch", command=False, **kwargs))
    assert replies == []


async def test_the_pasted_command_handler_does_not_hold_up_other_commands(bot):
    from telegram.ext import MessageHandler
    app = bot.build_app()
    (pasted,) = [h for h in app.handlers[0] if isinstance(h, MessageHandler)
                 and h.callback is bot.cmd_pasted]
    assert pasted.block is False


async def test_a_pasted_message_that_is_a_real_command_to_telegram_is_not_touched(bot, replies):
    # Telegram marked it as a command: only the command handlers see it, once
    ran = await dispatch(bot, make_update("/help"))
    assert [name for _, name in ran].count("wrapper") == 1


# ── The characters ────────────────────────────────────────────────

@pytest.mark.parametrize("char", [ZWSP, BOM, NBSP, " ", "\t", "\n", "\r", "‌", "‍", "‎",
                                  "⁠", "­", " ", " ", "　", " ", "\x00"])
def test_these_are_invisible(bot, char):
    assert bot.is_invisible(char)


@pytest.mark.parametrize("char", ["/", "a", "1", "é", "-", "@", "😀", "⠀x"[1]])
def test_these_are_not(bot, char):
    assert not bot.is_invisible(char)


def test_split_invisible_prefix(bot):
    assert bot.split_invisible_prefix(f"{ZWSP}{NBSP}/x y") == (f"{ZWSP}{NBSP}", "/x y")
    assert bot.split_invisible_prefix("/x") == ("", "/x")
    assert bot.split_invisible_prefix("") == ("", "")
    assert bot.split_invisible_prefix("  \n") == ("  \n", "")
