"""Idea intake: a rough idea is read by the local model, Austin asks about what it leaves out, and
Hunter's words stay apart from the model's guesses (src/idea_intake.py)."""
import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from telegram.error import BadRequest, NetworkError, TimedOut

from src import idea_build, idea_intake as intake
from src.llm import GpuHeldError, ProviderError
from src.telegram_bot import intake as texts
from tests.test_approvals import told  # noqa: F401 (fixture)
from tests.test_austin_plain import _ids, austin, context, message, say  # noqa: F401 (fixture)

IDEA = ("A quote tracker. It reads the emails that ask for quotes, for small machine shops like "
        "ours.\nIt drafts the answer.")


def answer(**fields) -> str:
    """The model's JSON: name=(quote, guess, question)."""
    return "Here it is:\n" + json.dumps({
        name: dict(zip(("quote", "guess", "question"), parts)) for name, parts in fields.items()})


READING = answer(
    problem=("", "quotes are answered late", "What goes wrong with quotes today?"),
    audience=("small machine shops", "", ""),
    first_version=("It drafts the answer", "", ""),
    earning=("", "a monthly fee", "How would shops pay for it?"),
    constraints=("", "", "What must it work with?"),
    reach=("", "word of mouth", "Where do shop owners look for tools?"),
    personal_fit=("shops like ours", "", ""))


class Reader:
    """The local model, as get_reader() gives it."""

    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    async def complete(self, system, user, **options):
        self.calls.append((user, options))
        said = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(said, Exception):
            raise said
        return said


class FakeTelegram:
    """The bot's own messages, and Hunter's replies to them."""

    def __init__(self):
        self.sent, self.error = [], None

    async def send_message(self, chat_id, text, **options):
        assert chat_id == 1
        if self.error:
            raise self.error
        self.sent.append(text)
        return SimpleNamespace(message_id=next(_ids))


@pytest.fixture
async def asking(austin, app, monkeypatch):  # noqa: F811
    """Austin with a local model that reads ideas, and intake_watch run by hand."""
    from src.api.routers.idea_intake import get_reader
    bot = austin.bot
    monkeypatch.setattr(bot, "asked_about_idea", None)
    austin.reader, austin.telegram = Reader(READING), FakeTelegram()
    austin.watch = bot.IntakeWatch()
    app.dependency_overrides[get_reader] = lambda: austin.reader

    async def look():
        """One look of intake_watch, with the reads it starts."""
        before = len(austin.telegram.sent)
        for _ in range(3):
            await bot.intake_once(austin.telegram, austin.watch)
            if austin.watch.reading:
                await austin.watch.reading
        return austin.telegram.sent[before:]
    austin.look = look
    yield austin
    app.dependency_overrides.pop(get_reader, None)


async def command(austin, text, edited=False):  # noqa: F811
    update, replies = message(text)
    update.edited_message = update.message if edited else None
    await austin.bot.COMMANDS[text.split()[0][1:]][0](update, context())
    return "\n---\n".join(replies)


def replying_to(text, question, is_bot=True, memo=None):
    update, replies = message(text, memo=memo)
    update.effective_message.reply_to_message = SimpleNamespace(
        text=question, from_user=SimpleNamespace(is_bot=is_bot))
    return update, replies


async def reply(austin, text, question):  # noqa: F811
    update, replies = replying_to(text, question)
    await austin.bot.chat_message(update, context())
    return replies


async def the_idea(client) -> dict:
    (idea,) = (await client.get("/api/ideas")).json()
    return idea


def known(idea) -> dict:
    return {f["name"]: (f["value"], f["source"]) for f in idea["intake"]["fields"] if f["source"]}


# ── The whole way ─────────────────────────────────────────────────

async def test_an_idea_is_kept_word_for_word_read_and_asked_about(asking, client, db):
    said = await command(asking, f"/idea {IDEA}")
    idea = await the_idea(client)
    ref = idea["id"][:6]
    assert (idea["title"], idea["raw_description"], idea["source"]) == ("A quote tracker", IDEA,
                                                                        "telegram")
    assert said.startswith(f"Idea logged ({ref})\nTitle: A quote tracker\n")

    # Read on this PC, then the first question about what the idea does not say
    first, = await asking.look()
    (prompt, options), = asking.reader.calls
    assert IDEA in prompt and options == {"task_type": "idea.intake", "sensitive": True}
    assert first == (
        "A quote tracker: What goes wrong with quotes today?\n\n"
        "Reply to this message to answer (typed or a voice memo), or reply skip or stop.\n"
        f"Question 1 of 4 · idea {ref}")
    assert await asking.look() == []  # one at a time, and never twice

    assert await reply(asking, "They sit in the inbox\nfor days.", first) == []
    second, = await asking.look()
    assert "How would shops pay for it?" in second and "Question 2 of 4" in second
    assert await reply(asking, "Skip.", second) == []
    third, = await asking.look()
    await reply(asking, "Gmail only", third)
    fourth, = await asking.look()
    asking.reader.answers = [answer(earning=("", "$20 a month", ""),
                                    problem=("", "never used", ""))]
    assert await reply(asking, "shop forums", fourth) == [
        "That was the last question. I put it together now."]

    # What is still missing is guessed once more, from the answers too
    summary, = await asking.look()
    assert "Limits: Gmail only" in asking.reader.calls[-1][0]
    idea = await the_idea(client)
    assert known(idea) == {
        "problem": ("They sit in the inbox\nfor days.", "said"),
        "audience": ("small machine shops", "said"),
        "first_version": ("It drafts the answer", "said"),
        "earning": ("$20 a month", "guess"),
        "constraints": ("Gmail only", "said"),
        "reach": ("shop forums", "said"),
        "personal_fit": ("shops like ours", "said")}
    assert idea["raw_description"] == IDEA and idea["status"] == "new"
    # Idea scoring (src/idea_score.py) reads the questions with their answers
    state = json.loads(await db.fetchval("select clarification_state from ideas"))
    assert [(q["question"], q["answer"]) for q in state["questions"]][:2] == [
        ("What goes wrong with quotes today?", "They sit in the inbox\nfor days."),
        ("How would shops pay for it?", None)]
    assert summary == (
        f"That's all I need about A quote tracker ({ref}). It is saved.\n\n"
        "In your words:\n- Problem: They sit in the inbox for days.\n"
        "- Who it's for: small machine shops\n- First version: It drafts the answer\n"
        "- Limits: Gmail only\n- How people find it: shop forums\n- Why you: shops like ours\n\n"
        "Only guessed by the local model:\n- How it could earn: $20 a month\n\n"
        f"/idea {ref} ask goes on with the questions, and /idea {ref} money <text> sets one "
        "yourself (words: money).\n\n"
        f"Next, yours to decide: /build {ref} asks for a build spec, /build {ref} backlog keeps it for later, "
        f"/build {ref} drop lets it go.")
    assert await asking.look() == []
    # The event tells that it ended, never what was said
    payload = await db.fetchval("select payload from events where kind = 'idea.intake_done'")
    assert json.loads(payload) == {"idea_id": idea["id"], "stopped": False, "said": 6}


async def test_a_voice_memo_logs_an_idea_and_answers_a_question(asking, client):
    from tests.test_austin_plain import FakeMemo
    asking.words = "I have an idea for a coolant calculator. It is for GearGame Daily readers."
    update, replies = message(memo=FakeMemo())
    await asking.bot.voice_message(update, context())
    assert replies[1].startswith("I read that as:\n/idea a coolant calculator | a coolant calculator. "
                                 "It is for GearGame Daily readers.\n")
    await say(asking, "yes")
    idea = await the_idea(client)
    assert idea["raw_description"] == "a coolant calculator. It is for GearGame Daily readers."
    question, = await asking.look()
    asking.words = "Mixing it by hand goes wrong."
    update, replies = replying_to(None, question, memo=FakeMemo())
    await asking.bot.voice_message(update, context())
    assert replies == ["Heard: Mixing it by hand goes wrong."]
    assert known(await the_idea(client))["problem"] == ("Mixing it by hand goes wrong.", "said")
    assert asking.hermes.asked == []


async def test_a_slow_memo_never_replaces_what_was_sent_after_it(asking, client):
    from tests.test_austin_plain import FakeMemo
    await command(asking, f"/idea {IDEA}")
    question, = await asking.look()
    memo, replies = replying_to(None, question, memo=FakeMemo())  # sent first
    await reply(asking, "Lost quotes", question)
    asking.words = "Late quotes."
    await asking.bot.voice_message(memo, context())
    assert replies == ["Heard: Late quotes.",
                       "You sent something newer about this (problem), so I kept that."]
    assert known(await the_idea(client))["problem"] == ("Lost quotes", "said")
    # A slow stop is older too: the questions go on
    memo, replies = replying_to(None, question, memo=FakeMemo())
    await reply(asking, "Lost quotes, mostly", question)
    asking.words = "Stop."
    await asking.bot.voice_message(memo, context())
    assert replies[1].startswith("You sent something newer")
    assert (await the_idea(client))["intake"]["status"] == "asking"
    asking.words = "Late quotes."
    # Set by hand counts as newer too, and always goes through
    second, = await asking.look()
    memo, replies = replying_to(None, second, memo=FakeMemo())
    ref = (await the_idea(client))["id"][:6]
    await command(asking, f"/idea {ref} money A fee")
    await asking.bot.voice_message(memo, context())
    assert known(await the_idea(client))["earning"] == ("A fee", "said")


# ── Only a reply to the question answers it ───────────────────────

async def test_no_other_message_is_taken_for_an_answer(asking, client, db):
    await command(asking, f"/idea {IDEA}")
    question, = await asking.look()
    before = await db.fetchval("select clarification_state from ideas")
    # A chat with Hermes, with a word once about how to answer
    assert await say(asking, "They are answered late") == [
        "This goes to Hermes. If it was your answer about A quote tracker, reply to my question's "
        "message with it: only then do I keep it.", "Hermes: They are answered late"]
    assert await say(asking, "skip") == ["Hermes: skip"]
    assert (await say(asking, "show tasks for APX"))[0] == "→ /task APX"
    # A reply to something else, and to a message of his own that only looks like the question
    assert await reply(asking, "yes, that one", "Hermes: anything\nelse") == ["Hermes: yes, that one"]
    update, replies = replying_to("late", question, is_bot=False)
    await asking.bot.chat_message(update, context())
    assert replies == ["Hermes: late"]
    # A request that waits for a yes keeps working with a question open
    await say(asking, "add a task to APX: one")
    await say(asking, "yes")
    assert await db.fetchval("select title from tasks") == "one"
    assert await db.fetchval("select clarification_state from ideas") == before
    assert await asking.look() == []


async def test_a_question_to_hermes_gets_no_hint(asking):
    await command(asking, f"/idea {IDEA}")
    await asking.look()
    assert await say(asking, "What is 2+2?") == ["Hermes: What is 2+2?"]


async def test_what_cannot_be_an_answer_gets_no_hint(asking, client):
    early = next(_ids)
    await command(asking, f"/idea {IDEA}")
    question, = await asking.look()
    # Sent before the question, and handled after it: Hermes was busy
    assert await say(asking, "Tell me more", message_id=early) == ["Hermes: Tell me more"]
    # A reply to something else
    assert await reply(asking, "that one", "Hermes: anything") == ["Hermes: that one"]
    # Another part of the idea set by hand: the question is still open
    ref = (await the_idea(client))["id"][:6]
    await command(asking, f"/idea {ref} limits No budget")
    assert (await say(asking, "They come late"))[0].startswith("This goes to Hermes.")
    # The questions are over
    await reply(asking, "Lost quotes", question)
    await asking.look()
    await command(asking, f"/idea {ref} stop")
    assert await say(asking, "Good morning") == ["Hermes: Good morning"]


async def test_a_yes_after_an_answer_runs_nothing_asked_before_it(asking, db):
    await command(asking, f"/idea {IDEA}")
    question, = await asking.look()
    await say(asking, "add a task to APX: one")
    await reply(asking, "late answers", question)
    assert await say(asking, "yes") == ["Hermes: yes"]
    assert await db.fetchval("select count(*) from tasks") == 0


# ── Skip, stop, change, go on ─────────────────────────────────────

async def test_stop_ends_the_questions_and_keeps_the_idea(asking, client):
    await command(asking, f"/idea {IDEA}")
    question, = await asking.look()
    assert await reply(asking, "Stop!", question) == []
    summary, = await asking.look()
    ref = (await the_idea(client))["id"][:6]
    assert summary.startswith(f"No more questions about A quote tracker ({ref}). It is saved.\n")
    assert "- Problem: quotes are answered late" in summary.split("Only guessed")[1]
    assert "Still open: limits" in summary
    assert await reply(asking, "stop", question) == [
        "Nothing to change: that question (problem) is over already."]
    # An answer that comes after all is still kept, and starts nothing again
    assert await reply(asking, "They sit for days", question) == ["Kept. Problem: They sit for days"]
    assert known(await the_idea(client))["problem"] == ("They sit for days", "said")
    assert await asking.look() == []


async def test_a_second_reply_changes_the_answer_and_says_what_it_was(asking, client):
    await command(asking, f"/idea {IDEA}")
    question, = await asking.look()
    await reply(asking, "Late quotes", question)
    await asking.look()
    assert await reply(asking, "Lost quotes", question) == [
        "Kept. Problem: Lost quotes\n\nIt was: Late quotes"]
    assert await reply(asking, "skip", question) == [
        "Nothing to change: that question (problem) is over already."]
    assert known(await the_idea(client))["problem"] == ("Lost quotes", "said")


async def test_idea_ref_shows_asks_stops_and_sets(asking, client):
    await command(asking, f"/idea {IDEA}")
    ref = (await the_idea(client))["id"][:6]
    assert "The local model reads it now" in await command(asking, f"/idea {ref}")
    assert await command(asking, f"/idea {ref} stop") == "OK, no more questions about A quote tracker."
    summary, = await asking.look()
    assert asking.reader.calls == []  # stopped before it was read
    assert "no questions are open for it" in await command(asking, f"/idea {ref} stop")
    assert await command(asking, f"/idea {ref} money A fee\nper shop") == (
        "Kept for A quote tracker. How it could earn: A fee\nper shop")
    assert (await command(asking, f"/idea {ref} money A fee")).endswith("It was: A fee\nper shop")
    assert await command(asking, f"/idea {ref} money", ) == texts.USAGE
    assert await command(asking, f"/idea {ref} ask me") == texts.USAGE
    # A slip of the pen never becomes an idea of its own
    for slip in (f"/idea {ref} price $20 a month", f"/idea {ref[:4]} mony $20"):
        assert "Nothing was changed." in await command(asking, slip)
    assert len((await client.get("/api/ideas")).json()) == 1
    assert "Kept for" in await command(asking, f"/idea {ref[:4]} reach: forums")
    await client.post(f"/api/ideas/{(await the_idea(client))['id']}/intake/field",
                      json={"field": "reach", "value": "shop forums"})
    assert "Edited messages" in await command(asking, f"/idea {ref} money none", edited=True)
    assert await command(asking, f"/idea {ref} ask") == "I go on with the questions about A quote tracker."
    shown = await command(asking, f"/idea {ref}")
    assert "The local model reads it now" in shown and "- How it could earn: A fee" in shown
    question, = await asking.look()
    assert "What goes wrong with quotes today?" in question
    shown = await command(asking, f"/idea {ref}")
    assert shown.startswith(f"A quote tracker ({ref}, new)\n\n{IDEA}\n\nWaiting for your answer to "
                            "question 1 of 2: What goes wrong with quotes today?")
    assert "- How it could earn: A fee\n" in shown and f"/idea {ref} ask" not in shown
    assert "under way already" in await command(asking, f"/idea {ref} ask")


async def test_a_first_word_that_only_looks_like_a_ref_is_an_idea(asking, client):
    await command(asking, "/idea facade money calculator for painters")
    assert (await the_idea(client))["title"] == "facade money calculator for painters"
    assert await command(asking, "/idea facade") == "No idea facade."
    assert await command(asking, "/idea 3fa2c7 money $20 a month") == "No idea 3fa2c7."
    for text in ("/idea", "/idea word", "/idea |"):
        assert await command(asking, text) == texts.USAGE
    assert "Edited messages" in await command(asking, "/idea one more thing", edited=True)
    assert len((await client.get("/api/ideas")).json()) == 1


@pytest.mark.parametrize("ref", ["fadcab", "123456"])
async def test_a_slip_after_a_ref_without_digits_or_letters(asking, client, db, ref):
    """About 1 in 50 ideas has a ref that begins with four letters, and 1 in 350 has only letters."""
    await db.execute("insert into ideas (id, title, raw_description, status, source) values "
                     f"('{ref}00-0000-4000-8000-000000000001', 'A quote tracker', 'x', 'new', 'telegram')")
    for slip in (f"/idea {ref} price $20 a month", f"/idea {ref[:4]} mony $20"):
        said = await command(asking, slip)
        assert "is the idea A quote tracker, and I don't know" in said and "Nothing was changed." in said
        assert ("If that was a new idea" in said) == ref.isalpha()
    assert len((await client.get("/api/ideas")).json()) == 1
    assert "Kept for A quote tracker." in await command(asking, f"/idea {ref[:4]} reach: forums")


async def test_a_word_that_two_refs_begin_with_is_an_idea(asking, client, db):
    for n in (1, 2):
        await db.execute("insert into ideas (id, title, raw_description, status, source) values "
                         f"('face000{n}-0000-4000-8000-000000000001', 'Other', 'x', 'new', 'telegram')")
    assert "More than one idea starts with face" in await command(asking, "/idea face money a fee")
    await command(asking, "/idea face shields for the shop")
    assert "face shields for the shop" in [i["title"] for i in (await client.get("/api/ideas")).json()]


async def test_an_ordinary_word_that_is_also_a_ref(asking, client, db):
    await db.execute("insert into ideas (id, title, raw_description, status, source) values "
                     "('facade00-0000-4000-8000-000000000001', 'Other', 'x', 'new', 'telegram')")
    # An idea has it: he is told, and how to log it as a new one
    assert "If that was a new idea" in await command(asking, "/idea facade painting quotes")
    assert len((await client.get("/api/ideas")).json()) == 1
    await command(asking, "/idea Facade painting quotes | For painters")
    ideas = {i["title"]: i for i in (await client.get("/api/ideas")).json()}
    assert ideas["Facade painting quotes"]["raw_description"] == "For painters"
    # No idea has it: a word like any other
    await command(asking, "/idea decade planner for shops")
    assert "decade planner for shops" in [i["title"] for i in (await client.get("/api/ideas")).json()]
    # With a word that goes after a ref, it is that idea
    assert "Kept for Other." in await command(asking, "/idea facade money a fee")


async def test_a_new_idea_never_changes_one_that_is_there(asking, client, db):
    await db.execute("insert into ideas (id, title, raw_description, status, source) values "
                     "('cafe0000-0000-4000-8000-000000000001', 'Other', 'x', 'new', 'telegram')")
    await command(asking, "/idea Cafe fit tracker | Records training")
    await say(asking, "I have an idea for cafe money tips. It helps.")
    await say(asking, "yes")
    ideas = {i["title"]: i for i in (await client.get("/api/ideas")).json()}
    assert set(ideas) == {"Other", "Cafe fit tracker", "cafe money tips"}
    assert ideas["Other"]["intake"] is None


async def test_a_short_ref_in_plain_words(asking, client, db):
    await db.execute("insert into ideas (id, title, raw_description, status, source) values "
                     "('3fa20000-0000-4000-8000-000000000001', 'Other', 'x', 'new', 'telegram')")
    assert "/idea 3fa2 money sell it\n" in (await say(asking, "idea 3fa2 money sell it"))[0]
    await say(asking, "yes")
    assert known(await the_idea(client))["earning"] == ("sell it", "said")
    # No idea has that ref: a new one
    await say(asking, "idea 2027 reach goals")
    await say(asking, "yes")
    assert "2027 reach goals" in [i["title"] for i in (await client.get("/api/ideas")).json()]


@pytest.mark.parametrize("told", ["I have an idea for 2027 reach goals", "idea for 2027 reach goals",
                                  "new idea: 2027 reach goals"])
async def test_telling_an_idea_never_changes_one_with_such_a_ref(asking, client, db, told):  # noqa: F811
    await db.execute("insert into ideas (id, title, raw_description, status, source) values "
                     "('20270000-0000-4000-8000-000000000001', 'Other', 'x', 'new', 'telegram')")
    await say(asking, told)
    await say(asking, "yes")
    ideas = {i["title"]: i for i in (await client.get("/api/ideas")).json()}
    assert set(ideas) == {"Other", "2027 reach goals"} and ideas["Other"]["intake"] is None


async def test_spaces_and_line_breaks_in_the_opening_change_nothing(asking, client):
    await say(asking, "can  you log an\nidea for a quote tracker for the shop. It reads emails.")
    await say(asking, "yes")
    idea = await the_idea(client)
    assert idea["raw_description"] == "a quote tracker for the shop. It reads emails."


async def test_a_title_of_its_own_and_one_that_is_too_long(asking, client):
    await command(asking, "/idea New tool | A calculator for X")
    await command(asking, "/idea " + "word " * 40 + "| and more")
    long, short = (await client.get("/api/ideas")).json()
    assert (short["title"], short["raw_description"]) == ("New tool", "A calculator for X")
    assert len(long["title"]) <= 120 and long["raw_description"].endswith("word | and more")


async def test_a_bar_with_nothing_beside_it_is_no_part_of_the_idea(asking, client):
    await command(asking, "/idea | foo bar")
    idea = await the_idea(client)
    assert (idea["title"], idea["raw_description"]) == ("foo bar", "foo bar")


async def test_plain_words_about_an_idea_that_is_there(asking, client):
    await command(asking, f"/idea {IDEA}")
    ref = (await the_idea(client))["id"][:6]
    assert (await say(asking, f"idea {ref} money sell it"))[0].startswith(
        f"I read that as:\n/idea {ref} money sell it\n")
    await say(asking, "yes")
    assert known(await the_idea(client))["earning"] == ("sell it", "said")


async def test_plain_words_with_a_ref_of_letters_only(asking, client, db):
    await db.execute("insert into ideas (id, title, raw_description, status, source) values "
                     "('fadcab00-0000-4000-8000-000000000001', 'Other', 'x', 'new', 'telegram')")
    assert (await say(asking, "idea fadcab money sell it"))[0].startswith(
        "I read that as:\n/idea fadcab money sell it\n")
    await say(asking, "yes")
    assert known(await the_idea(client))["earning"] == ("sell it", "said")
    # No idea has it, or it is too short to be sure: a new idea
    for said in ("facade money calculator", "fadc money tips"):
        await say(asking, f"idea {said}")
        await say(asking, "yes")
        assert said in [i["title"] for i in (await client.get("/api/ideas")).json()]


async def test_the_models_reading_of_a_request_never_rewords_the_idea(asking, client):
    asking.model.answer = "/idea Coolant app | An application for coolants"
    said = "jot this down: something that mixes coolant for APEX Control"
    await say(asking, said)
    await say(asking, "yes")
    idea = await the_idea(client)
    assert idea["raw_description"] == said and idea["title"] == said


# ── Without the local model ───────────────────────────────────────

@pytest.mark.parametrize("problem", [
    ProviderError("down"), GpuHeldError("held"), ValueError("a bug"), "Sorry, no.", "[1, 2]", "",
    '{"problem": "late"}', '{"problem": {"quote"'])
async def test_the_fixed_questions_are_asked_without_a_model(asking, client, problem):
    asking.reader = Reader(problem)
    await command(asking, f"/idea {IDEA}")
    for n, field in enumerate(intake.FIELDS[:intake.MAX_QUESTIONS], 1):
        question, = await asking.look()
        assert question.startswith(f"A quote tracker: {field.question}\n")
        assert f"Question {n} of 5" in question
        replies = await reply(asking, "skip", question)
    assert replies == ["That was the last question. I put it together now."]
    summary, = await asking.look()
    assert "In your words" not in summary and "guessed" not in summary
    assert (await the_idea(client))["intake"]["status"] == "done"
    ref = (await the_idea(client))["id"][:6]
    await command(asking, f"/idea {ref} ask")
    question, = await asking.look()
    # First what was never asked about, then what he skipped
    assert "Question 6 of 10" in question and intake.BY_NAME["reach"].question in question


async def test_nothing_but_the_local_model_reads_an_idea():
    from src.api.routers.idea_intake import get_reader
    assert get_reader().spec.on_this_pc


# ── Restarts and bad connections ──────────────────────────────────

async def test_an_answer_after_a_restart_is_kept(asking, client, monkeypatch):
    await command(asking, f"/idea {IDEA}")
    question, = await asking.look()
    # A new bot process remembers nothing
    asking.watch = asking.bot.IntakeWatch()
    monkeypatch.setattr(asking.bot, "asked_about_idea", None)
    assert await asking.look() == []  # the API knows the question went out
    await reply(asking, "Late quotes", question)
    assert "Question 2 of 4" in (await asking.look())[0]


async def test_what_telegram_did_not_take_is_sent_later(asking):
    await command(asking, f"/idea {IDEA}")
    asking.telegram.error = NetworkError("no connection")
    asking.telegram.error.__cause__ = httpx.ConnectError("no connection")
    for _ in range(3):  # however often: it can't have arrived
        assert await asking.look() == []
    asking.telegram.error = None
    assert len(await asking.look()) == 1
    # Refused for what it says: not tried for ever
    asking.telegram.error = BadRequest("no")
    await command(asking, "/idea another good idea")
    await asking.look()
    asking.telegram.error = None
    assert await asking.look() == []


async def test_a_question_that_may_have_arrived_is_sent_again_ever_more_seldom(asking, monkeypatch):
    now, tries = [1000.0], []
    monkeypatch.setattr(asking.bot, "_monotonic", lambda: now[0])
    await command(asking, f"/idea {IDEA}")
    real = asking.telegram.send_message

    async def lost(chat_id, text, **options):
        tries.append(now[0] - 1000)
        raise TimedOut()  # it may be in the chat, only the answer never came
    asking.telegram.send_message = lost
    for _ in range(3 * 240):  # three hours of looks
        await asking.bot.intake_once(asking.telegram, asking.watch)
        if asking.watch.reading:
            await asking.watch.reading
        now[0] += asking.bot.INTAKE_POLL_SECONDS
    assert tries == [15, 75, 675, 4275, 7875]
    # It counts as sent only once Telegram has taken it
    asking.telegram.send_message = real
    now[0] += 3600
    assert "Question 1 of 4" in (await asking.look())[0]
    assert await asking.look() == []


async def test_a_question_the_api_could_not_record_is_not_sent_twice(asking, monkeypatch):
    await command(asking, f"/idea {IDEA}")
    real = asking.bot.api_json

    async def flaky(method, path, *args, **kwargs):
        if path.endswith("/sent"):
            raise asking.bot.ApiProblem("Could not reach the APEX API.")
        return await real(method, path, *args, **kwargs)
    monkeypatch.setattr(asking.bot, "api_json", flaky)
    assert len(await asking.look()) == 1
    assert await asking.look() == [] and len(asking.watch.unrecorded) == 1
    monkeypatch.setattr(asking.bot, "api_json", real)
    assert await asking.look() == [] and not asking.watch.unrecorded


async def test_an_answer_the_api_did_not_take_is_asked_for_again(asking, monkeypatch):
    await command(asking, f"/idea {IDEA}")
    question, = await asking.look()

    async def down(*args, **kwargs):
        raise asking.bot.ApiProblem("Could not reach the APEX API." + kwargs["check_first"])
    monkeypatch.setattr(asking.bot, "api_json", down)
    assert await reply(asking, "Late", question) == [
        "Could not reach the APEX API. Reply to the question once more."]
    assert asking.hermes.asked == []


async def test_the_watch_looks_at_once_when_woken(asking, monkeypatch):
    looks = []

    async def once(bot, watch):
        looks.append(1)
        if len(looks) == 1:
            raise RuntimeError("a bad look does not end the watch")
    monkeypatch.setattr(asking.bot, "intake_once", once)
    task = asyncio.create_task(asking.bot.intake_watch(asking.telegram, interval=60))
    while not looks:
        await asyncio.sleep(0)
    asking.bot.intake_wake.set()
    async with asyncio.timeout(5):
        while len(looks) < 2:
            await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_a_read_the_api_fails_at_is_tried_later(asking, app, monkeypatch):
    from src.api.routers.idea_intake import get_reader
    now, tries = [1000.0], []
    monkeypatch.setattr(asking.bot, "_monotonic", lambda: now[0])

    def broken():
        tries.append(1)
        raise RuntimeError("the API is ill")
    app.dependency_overrides[get_reader] = broken
    await command(asking, f"/idea {IDEA}")
    assert await asking.look() == [] and len(tries) == 1  # not again at once
    # and it holds up no other idea
    app.dependency_overrides[get_reader] = lambda: asking.reader
    await command(asking, "/idea another good idea")
    assert (await asking.look())[0].startswith("another good idea:")
    app.dependency_overrides[get_reader] = lambda: asking.reader
    now[0] += asking.bot.INTAKE_READ_AGAIN_SECONDS
    assert len(await asking.look()) == 1


# ── The API ───────────────────────────────────────────────────────

async def new(client, ask=True, **fields) -> dict:
    res = await client.post("/api/ideas", json={"title": "T", "raw_description": "d d", "ask": ask,
                                                **fields})
    assert res.status_code == 201, res.text
    return res.json()


async def due(client) -> list:
    return [(d["what"], d["idea_id"]) for d in (await client.get("/api/ideas/intake/due")).json()]


async def test_ideas_logged_before_intake_are_left_alone(client, db):
    old = await new(client, ask=False)
    assert old["intake"] is None
    await db.execute("insert into ideas (id, title, raw_description) "
                     "values (gen_random_uuid(), 'older', 'x')")  # clarification_state null
    assert await due(client) == []
    path = f"/api/ideas/{old['id']}/intake"
    assert (await client.post(f"{path}/stop")).status_code == 409
    assert (await client.post(f"{path}/read")).status_code == 409
    assert (await client.post(f"{path}/field", json={"field": "reach", "value": " forums "})
            ).json()["intake"]["status"] == "done"
    assert await due(client) == []  # one field set by hand asks nothing
    assert await db.fetchval("select count(*) from events where kind = 'idea.intake_done'") == 0
    assert (await client.post(f"{path}/ask")).json()["status"] == "to_read"
    assert await due(client) == [("read", old["id"])]
    assert (await client.get(f"/api/ideas/{old['id']}")).json()["intake"]["fields"][5] == {
        "name": "reach", "word": "reach", "label": "How people find it", "value": "forums",
        "source": "said"}


@pytest.mark.parametrize("change", ["status = 'archived'", "deleted_at = now()"])
async def test_nothing_is_asked_about_an_idea_that_moved_on(client, db, change):
    idea = await new(client)
    state = {**intake.begin(), "status": "asking", "questions": [
        {"field": "problem", "question": "What?", "sent": False, "state": "open"}]}
    await db.execute(f"update ideas set clarification_state = $1, {change}", json.dumps(state))
    assert await due(client) == []
    body = {"ref": idea["id"][:6], "number": 1, "text": "x"}
    assert (await client.post("/api/ideas/intake/reply", json=body)).status_code in (404, 409)


async def test_replies_are_checked(client, db):
    idea = await new(client)
    ref = idea["id"][:6]
    for body, status in (({"ref": ref, "number": 1, "text": "x"}, 404),
                         ({"ref": "zzzzzz", "number": 1, "text": "x"}, 422),
                         ({"ref": ref, "number": 0, "text": "x"}, 422),
                         ({"ref": ref, "number": 1, "text": "  "}, 422),
                         ({"ref": ref, "number": 1, "text": "x" * 5001}, 422)):
        assert (await client.post("/api/ideas/intake/reply", json=body)).status_code == status
    path = f"/api/ideas/{idea['id']}/intake"
    assert (await client.post(f"{path}/field", json={"field": "colour", "value": "x"})).status_code == 422
    assert (await client.post(f"{path}/sent", json={"number": 3})).status_code == 409
    # Two ideas with one ref: refused, never given to the wrong one
    state = json.dumps({**intake.begin(), "status": "asking", "questions": [
        {"field": "problem", "question": "What?", "sent": True, "state": "open"}]})
    for tail in ("1", "2"):
        await db.execute("insert into ideas (id, title, raw_description, clarification_state) "
                         "values ($1, 't', 'd', $2)", f"abcdef00-0000-4000-8000-00000000000{tail}",
                         state)
    res = await client.post("/api/ideas/intake/reply", json={"ref": "abcdef", "number": 1, "text": "x"})
    assert res.status_code == 409 and "More than one" in res.json()["detail"]


async def test_the_routes_need_a_login(anon):
    assert (await anon.get("/api/ideas/intake/due")).status_code == 401
    assert (await anon.post("/api/ideas/intake/reply", json={})).status_code == 401


async def test_what_he_does_while_the_model_reads_wins(client, app, db):
    from src.api.routers.idea_intake import get_reader
    idea = await new(client, raw_description=IDEA)
    path = f"/api/ideas/{idea['id']}/intake"

    class Slow(Reader):
        async def complete(self, *args, **options):
            if len(self.calls) == 0:
                await client.post(f"{path}/field", json={"field": "audience", "value": "welders"})
            else:
                await client.post(f"{path}/stop")
            return await super().complete(*args, **options)
    model = Slow(READING)
    app.dependency_overrides[get_reader] = lambda: model
    try:
        body = (await client.post(f"{path}/read")).json()
        assert body["status"] == "asking" and body["fields"][1]["value"] == "welders"
        await db.execute("update ideas set clarification_state = $1", json.dumps(intake.begin()))
        body = (await client.post(f"{path}/read")).json()
        assert (body["status"], body["stopped"], body["question"]) == ("done", True, None)
        assert all(f["value"] is None for f in body["fields"])
    finally:
        app.dependency_overrides.pop(get_reader)


async def test_words_taken_back_while_the_model_reads_are_not_his(client, app, db):
    from src.api.routers.idea_intake import get_reader
    idea = await new(client, raw_description="An app for quotes")
    path = f"/api/ideas/{idea['id']}/intake"
    await client.post(f"{path}/field", json={"field": "problem", "value": "Late at machine shops"})

    class Slow(Reader):
        async def complete(self, *args, **options):
            await client.post(f"{path}/field", json={"field": "problem", "value": "Late at bakeries"})
            return await super().complete(*args, **options)
    app.dependency_overrides[get_reader] = lambda: Slow(answer(
        audience=("machine shops", "", ""), first_version=("for quotes", "", "")))
    try:
        fields = {f["name"]: (f["value"], f["source"])
                  for f in (await client.post(f"{path}/read")).json()["fields"]}
    finally:
        app.dependency_overrides.pop(get_reader)
    assert fields["audience"] == ("machine shops", "guess")
    assert fields["problem"] == ("Late at bakeries", "said")
    assert fields["first_version"] == ("for quotes", "said")
    # What he said meanwhile is read at the end
    assert json.loads(await db.fetchval("select clarification_state from ideas"))["fresh"] is True


async def test_an_answer_changed_during_the_last_reading_is_read_too(client, app, db):
    from src.api.routers.idea_intake import get_reader
    idea = await new(client, raw_description="An app for quotes")
    path = f"/api/ideas/{idea['id']}/intake"
    await client.post(f"{path}/field", json={"field": "problem", "value": "Late at machine shops"})
    state = json.loads(await db.fetchval("select clarification_state from ideas"))
    await db.execute("update ideas set clarification_state = $1",
                     json.dumps({**state, "status": "to_finish"}))

    class Slow(Reader):
        async def complete(self, *args, **options):
            if not self.calls:
                await client.post(f"{path}/field",
                                  json={"field": "problem", "value": "Late at bakeries"})
            return await super().complete(*args, **options)
    model = Slow(*(answer(audience=("", guess, "")) for guess in ("shop owners", "bakers")))
    app.dependency_overrides[get_reader] = lambda: model
    try:
        assert (await client.post(f"{path}/read")).json()["status"] == "to_finish"
        assert [what for what, _ in await due(client)] == ["read"]
        body = (await client.post(f"{path}/read")).json()
    finally:
        app.dependency_overrides.pop(get_reader)
    assert (body["status"], body["fields"][1]["value"]) == ("done", "bakers")
    assert [what for what, _ in await due(client)] == ["summary"]


async def test_what_others_keep_in_the_state_stays(client, app, db):
    """The versions of an idea's spec are there too, also for an idea from before intake."""
    from src.api.routers.idea_intake import get_reader
    spec = {"spec": {"version": 2, "earlier": [{"text": "one"}]}}
    idea = await new(client, ask=False)
    path = f"/api/ideas/{idea['id']}/intake"
    app.dependency_overrides[get_reader] = lambda: Reader(READING)

    async def kept():
        return {"spec": json.loads(await db.fetchval("select clarification_state from ideas"))["spec"]}
    try:
        await db.execute("update ideas set clarification_state = $1", json.dumps(spec))
        assert (await client.get(f"/api/ideas/{idea['id']}")).json()["intake"] is None
        assert await due(client) == []
        for step, body in (("field", {"field": "reach", "value": "forums"}), ("ask", None),
                           ("read", None), ("sent", {"number": 1}), ("stop", None)):
            res = await client.post(f"{path}/{step}", json=body)
            assert res.status_code == 200, res.text
            assert await kept() == spec, step
    finally:
        app.dependency_overrides.pop(get_reader)


async def test_a_status_of_another_part_is_no_intake(client, db):
    idea = await new(client, ask=False)
    await db.execute("update ideas set clarification_state = $1", json.dumps({"status": "scored"}))
    listed, = (await client.get("/api/ideas")).json()
    assert listed["id"] == idea["id"] and listed["intake"] is None
    assert await due(client) == []


async def test_only_set_by_hand_was_never_asked_about(client):
    idea = await new(client, ask=False)
    path = f"/api/ideas/{idea['id']}/intake"
    body = (await client.post(f"{path}/field", json={"field": "problem", "value": "late"})).json()
    assert (body["intake"]["status"], body["intake"]["asked"]) == ("done", False)


async def test_a_summary_says_when_the_spec_came_first(asking, client, db):
    await command(asking, f"/idea {IDEA}")
    question, = await asking.look()
    late = "The build spec was drafted before the questions were over"
    await db.execute("update ideas set status = 'spec_ready', structured_description = 'A spec'")
    await reply(asking, "stop", question)
    summary, = await asking.look()
    assert late in summary and f"/build {(await the_idea(client))['id'][:6]} redo" in summary
    await db.execute("update ideas set status = 'new', structured_description = null")
    await command(asking, f"/idea {(await the_idea(client))['id'][:6]} ask")
    question, = await asking.look()
    await reply(asking, "stop", question)
    summary, = await asking.look()
    assert late not in summary


async def test_a_spec_says_when_he_said_more_while_it_was_drafted(client, told):  # noqa: F811
    from tests.test_austin_build_weekly import FakeModel, sessions
    for more in (True, False):
        path = f"/api/ideas/{(await new(client))['id']}"
        key = (await client.post(f"{path}/build")).json()["key"]
        await client.post(f"/api/approvals/{key}/approve")

        class Slow(FakeModel):
            async def complete(self, *args, **options):
                if more:
                    await client.post(f"{path}/intake/field", json={"field": "earning", "value": "a fee"})
                return await super().complete(*args, **options)
        await idea_build.draft_specs(sessions(), Slow())
        assert told[-1].startswith("Spec ready")
        assert ("while it was drafted is not in it" in told[-1]) is more
        assert (" redo drafts it again" in told[-1]) is more


async def test_an_earlier_summary_says_nothing_about_the_next(client):
    idea = await new(client)
    path = f"/api/ideas/{idea['id']}/intake"

    async def summary():
        return [d["round"] for d in (await client.get("/api/ideas/intake/due")).json()
                if d["what"] == "summary"]
    await client.post(f"{path}/stop")
    assert await summary() == [1]
    await client.post(f"{path}/ask")
    await client.post(f"{path}/stop")
    assert await summary() == [2]
    await client.post(f"{path}/sent", json={"round": 1})  # late
    assert await summary() == [2]
    await client.post(f"{path}/sent", json={"round": 2})
    assert await summary() == []
    for body in ({}, {"number": 1, "round": 1}):
        assert (await client.post(f"{path}/sent", json=body)).status_code == 422


async def test_the_answers_reach_the_build_spec(client, db, told):  # noqa: F811
    from tests.test_austin_build_weekly import FakeModel, sessions
    idea = await new(client, raw_description="Track quotes for shops")
    path = f"/api/ideas/{idea['id']}"
    await client.post(f"{path}/intake/field", json={"field": "constraints", "value": "Gmail only"})
    await client.post(f"{path}/intake/field", json={"field": "audience", "value": "shops"})
    key = (await client.post(f"{path}/build")).json()["key"]
    await client.post(f"/api/approvals/{key}/approve")
    model = FakeModel()
    await idea_build.draft_specs(sessions(), model)
    (prompt, _, sensitive), = model.calls
    assert prompt == ("Idea: T\n\nTrack quotes for shops\n\nWhat the owner also said:\n"
                      "Who it's for: shops\nLimits: Gmail only")
    assert sensitive and (await client.get(path)).json()["status"] == "spec_ready"


# ── His words and the model's ─────────────────────────────────────

def parsed(**fields):
    return intake.parse_reading(answer(**fields), ["Quote tracker", IDEA])


def test_only_words_that_are_in_the_text_count_as_said():
    reading = parsed(audience=("Small  MACHINE shops", "", ""),
                     problem=("shops lose money", "", "Why?"),
                     earning=("hop", "", ""), reach=("unknown", "N/A", ""),
                     first_version=("Quote tracker", "", ""))
    # As it stands in his text, not as the model wrote it
    assert reading.quotes == {"audience": "small machine shops"}
    # Made up, part of a word, or the whole title: a guess at most
    assert reading.guesses == {"problem": "shops lose money", "earning": "hop",
                               "first_version": "Quote tracker"}


def test_the_first_sentence_of_the_idea_may_answer_a_field():
    """It is the title too, but no less his answer. All of the idea is no answer."""
    raw = "Shops waste coolant because mixes are guessed. An app that works out the mix for us."
    title = "Shops waste coolant because mixes are guessed"
    reading = intake.parse_reading(answer(problem=(title + ".", "", ""), reach=(raw, "", "")),
                                   [title, raw])
    assert reading.quotes == {"problem": title} and set(reading.guesses) == {"reach"}


def spec_text(raw, **fields):
    state = intake.begin()
    for name, value in fields.items():
        state, _ = intake.set_field(state, name, value)
    return intake.answers_text(SimpleNamespace(raw_description=raw, clarification_state=state))


def test_short_and_long_answers_all_reach_the_spec():
    # Words that are also in the idea, or inside one of its words
    assert spec_text("An app for us, because", audience="us", earning="app") == (
        "\n\nWhat the owner also said:\nWho it's for: us\nHow it could earn: app")
    text = spec_text("x", problem="a" * 4000, reach="forums")
    assert "How people find it: forums" in text and len(text) < intake.SPEC_ANSWER_CHARS


def test_words_from_an_answer_go_with_it():
    state = intake.begin()
    state, _ = intake.set_field(state, "problem", "Late quotes at machine shops")
    own = ["Quotes", "an app for quotes", "Late quotes at machine shops"]
    reading = intake.parse_reading(answer(audience=("machine shops", "", ""),
                                          first_version=("an app", "", "")), own)
    intake.apply_reading(state, reading)
    assert intake.said(state, "audience") and intake.said(state, "first_version")
    state, was = intake.set_field(state, "problem", "Late quotes at bakeries")
    assert was == own[2]
    # No longer his words, so a guess again; what the idea says stays
    assert state["fields"]["audience"] == {"value": "machine shops", "source": "guess"}
    assert intake.said(state, "first_version")


def test_words_used_for_two_fields_are_not_taken_as_said():
    reading = parsed(audience=("machine shops", "", ""), personal_fit=("machine shops", "", ""))
    assert reading.quotes == {} and set(reading.guesses) == {"audience", "personal_fit"}


def test_a_quote_may_run_over_a_line_break():
    assert intake.found_in("like ours. It drafts", IDEA) == "like ours.\nIt drafts"
    assert intake.found_in("(a+", "a (a+ b") == "(a+"


@pytest.mark.parametrize("question,kept", [
    ("Who would pay for it?", True), ("Tell me more.", False), ("Why?", False),
    ("See https://example.com ok?", False), ("x" * 200 + "?", False)])
def test_a_strange_question_gives_way_to_the_fixed_one(question, kept):
    state = intake.begin()
    intake.apply_reading(state, parsed(problem=("", "", question)))
    assert (state["questions"][0]["question"] == question) is kept
    assert kept or state["questions"][0]["question"] == intake.FIELDS[0].question


def test_what_the_database_cannot_hold_is_left_out():
    reading = intake.parse_reading('{"problem": {"guess": "a\\u0000b \\ud800c", "quote": 5}}', ["x", "y"])
    assert reading.guesses == {"problem": "ab c"}


def test_every_field_said_leaves_nothing_to_ask():
    state = intake.begin()
    for field in intake.FIELDS:
        state, _ = intake.set_field(state, field.name, "x")
    intake.apply_reading(state, None)
    assert state["status"] == "done"
    assert all(q["state"] == "answered" and q["answer"] == "x" for q in state["questions"])
    with pytest.raises(intake.IntakeRefused, match="every field"):
        intake.ask_again(state)


def test_an_older_field_never_makes_a_later_answer_old():
    state = {**intake.begin(), "status": "asking"}
    intake.set_field(state, "problem", "newest", message=20)
    intake.set_field(state, "problem", "sent before, handled later", message=10)
    assert state["messages"]["problem"] == 20


def test_an_idea_that_moved_on_is_never_offered_questions():
    idea = {"title": "Old", "status": "archived", "raw_description": "x", "intake": None}
    assert texts.idea_text(idea, "3fa2c1") == "Old (3fa2c1, archived)\n\nx"
    assert "ask starts" in texts.idea_text({**idea, "status": "new"}, "3fa2c1")


def test_words_that_another_answer_has_too_stay_his():
    state = {**intake.begin(), "status": "asking"}
    for name, value in (("problem", "Quotes for machine shops are late"),
                        ("reach", "Forums where machine shops talk")):
        intake.set_field(state, name, value)
    state["fields"]["audience"] = {"value": "machine shops", "source": "said", "quoted": "answer"}
    intake.set_field(state, "problem", "Quotes are late")
    assert state["fields"]["audience"]["source"] == "said"
    intake.set_field(state, "reach", "Forums")
    assert state["fields"]["audience"] == {"value": "machine shops", "source": "guess"}


@pytest.mark.parametrize("told, title", [
    ("A tool for shop supplies, e.g. coolant. It saves time.", "A tool for shop supplies, e.g. coolant"),
    ("Quotes for shops (i.e. small ones). More later.", "Quotes for shops (i.e. small ones)"),
    ("Coolant, oil, etc. in one list! Nice.", "Coolant, oil, etc. in one list"),
    ("Sell it in the U.S. first. Then abroad.", "Sell it in the U.S. first"),
    ("A quote tracker. It drafts.", "A quote tracker"), ("A list for etc.", "A list for etc")])
def test_an_abbreviation_does_not_end_the_title(told, title):  # noqa: F811
    from src.telegram_bot import plain
    assert plain.idea_title(told) == title


def test_the_words_austin_takes_are_the_fields():
    assert texts.WORDS == {f.word: f.name for f in intake.FIELDS}


def test_only_the_last_line_makes_it_a_question():
    def marked(text, is_bot=True):
        return texts.question_replied_to(SimpleNamespace(reply_to_message=SimpleNamespace(
            text=text, from_user=SimpleNamespace(is_bot=is_bot))))
    line = "Question 2 of 5 · idea 3fa2c1"
    assert marked(f"T: What?\n\nReply\n{line}") == ("3fa2c1", 2)
    assert marked(f"{line}\nT: What?") is None and marked(line) is None
    assert marked(None) is None and marked(f"T\n{line}", is_bot=False) is None
    assert texts.question_replied_to(SimpleNamespace()) is None


async def test_an_idea_that_moved_on_waits_for_nothing(asking, client, db):
    assert set(texts.MOVED_ON) == intake.MOVED_ON
    await command(asking, f"/idea {IDEA}")
    await asking.look()
    await db.execute("update ideas set status = 'archived'")
    shown = await command(asking, f"/idea {(await the_idea(client))['id'][:6]}")
    assert "archived" in shown and "Waiting" not in shown and "goes on with" not in shown
