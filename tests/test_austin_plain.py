"""Plain-language requests and voice memos in Austin: the rules, the yes before anything that
changes something, the local model's answers checked by the same rules, and memos turned into
words by a fake transcriber. Nothing here touches the network or a model."""
import asyncio
from types import SimpleNamespace

import httpx
import pytest

from src import voice
from src.telegram_bot import plain
from src.telegram_bot.plain import ASK, REFUSE, RUN, UNCLEAR, Understood

KEYS = frozenset({"APX", "GGD", "DCL"})
COMMANDS = frozenset(
    "start forge scout new today inbox brief help status projects costs idea project note task "
    "missing summary approvals approve reject confirm promote pause resume gpu mode shutdown "
    "reboot ups".split())
ALIASES = plain.aliases_for([{"key": "APX", "name": "APEX Control"},
                             {"key": "GGD", "name": "GearGame Daily"},
                             {"key": "DCL", "name": "DIY Cutlist"}, {"key": None, "name": "Loose"}])


def understood(text, commands=COMMANDS):
    return plain.understand(text, KEYS, commands, ALIASES)


# ── The rules ─────────────────────────────────────────────────────

@pytest.mark.parametrize("text,command", [
    ("What's on my calendar today?", "/today"),
    ("hey Austin, what do I have today", "/today"),
    ("check my email please", "/inbox"),
    ("any new emails?", "/inbox"),
    ("status", "/status"),
    ("How are things going?", "/status"),
    ("list my projects", "/projects"),
    ("how much am I spending", "/costs"),
    ("what's waiting for me", "/approvals"),
    ("send me the brief", "/brief"),
    ("what's on the GPU", "/gpu"),
    ("what mode is the PC in", "/mode"),
    ("UPS status", "/ups"),
    ("what's Forge doing?", "/forge status"),
    ("how's APX doing", "/project APX"),
    ("tell me about gear game daily", "/project GGD"),
    ("summary of DCL", "/summary DCL"),
    ("what's missing in GGD", "/missing GGD"),
    ("show tasks for apx", "/task APX"),
    ("APX notes", "/note APX"),
    ("look up my inbox", "/inbox"),
    ("find out what's on my calendar", "/today"),
])
def test_requests_that_only_read_run_at_once(text, command):
    assert understood(text) == Understood(RUN, command)


@pytest.mark.parametrize("text,command", [
    ("Add a task to APX: Fix the login page.", "/task APX Fix the login page"),
    ("please add a task for gear game daily to update the affiliate links",
     "/task GGD update the affiliate links"),
    ("create a task Fix the footer for DCL", "/task DCL Fix the footer"),
    ("A P X task: test the brief", "/task APX test the brief"),
    ("Add a note to GGD that the sitemap is broken", "/note GGD the sitemap is broken"),
    ("note for DCL: the cutlist export is slow", "/note DCL the cutlist export is slow"),
    ("new idea: a quote tracker for the shop. It reads emails and drafts quotes.",
     "/idea a quote tracker for the shop | a quote tracker for the shop. It reads emails and "
     "drafts quotes."),
    ("I have an idea for a coolant calculator",
     "/idea a coolant calculator | a coolant calculator"),
    ("new idea: Coolant calc | works out mixes", "/idea Coolant calc | works out mixes"),
    ("have Forge add dark mode on APX", "/forge APX add dark mode"),
    ("forge APX: add a footer", "/forge APX add a footer"),
    ("research the best CNC coolant", "/scout the best CNC coolant"),
    ("privately research Tormach spindle speeds", "/scout private Tormach spindle speeds"),
    ("search X for the Tormach 1100MX recall", "/scout live the Tormach 1100MX recall"),
    ("ask Grok about the newest Nemotron release", "/scout live the newest Nemotron release"),
    ("research live on the CES keynote", "/scout live the CES keynote"),
    ("live search for the CES keynote", "/scout live the CES keynote"),
    # "live" as a topic is ordinary research
    ("search for live music in Austin", "/scout about live music in Austin"),
    ("research live music venues", "/scout about live music venues"),
    ("research private equity firms", "/scout about private equity firms"),
    ("search X for private equity", "/scout live about private equity"),
    ("privately research live music venues", "/scout private about live music venues"),
    ("ask Grok about live music offline", "/scout private about live music"),
    ("what are people on X saying about Tormach?",
     "/scout live what are people on X saying about Tormach"),
    # Private wins: never to Grok
    ("privately search X for my shop's quotes", "/scout private my shop's quotes"),
    ("offline ask grok about pricing", "/scout private pricing"),
    ("search X for my shop quotes privately", "/scout private my shop quotes"),
    ("search X for my shop quotes privately.", "/scout private my shop quotes"),
    ("ask grok about our margins, privately", "/scout private our margins"),
    ("search X for our quotes (privately)", "/scout private our quotes"),
    ("search X for our quotes, offline please", "/scout private our quotes"),
    ("what are people on X saying about our quote (offline)",
     "/scout private what are people on X saying about our quote"),
    ("ask Grok about our margins offline", "/scout private our margins"),
    ("what are people on X saying about our quote privately",
     "/scout private what are people on X saying about our quote"),
    ("switch the PC to quiet mode", "/mode quiet"),
    ("covert mode", "/mode covert"),
    ("put the machine into high performance mode", "/mode high"),
    ("shut down the computer", "/shutdown"),
    ("restart the PC", "/reboot"),
    ("pause because I'm deploying", "/pause I'm deploying"),
    ("resume", "/resume"),
    ("I'm gaming for two hours", "/gpu gaming 2"),
    ("I'm using the PC", "/gpu using"),
    ("I'm gaming for 99 hours", "/gpu gaming 24"),
    ("done gaming", "/gpu clear"),
    ("start a new conversation", "/new"),
])
def test_requests_that_change_something_are_asked_first(text, command):
    assert understood(text) == Understood(ASK, command)


@pytest.mark.parametrize("text", ["approve A-3", "Approve 12", "reject request a-4", "confirm A-9 123456",
                                  "promote 3"])
def test_decisions_on_approvals_are_never_taken_from_plain_words(text):
    found = understood(text)
    assert found.kind == REFUSE and "only taken as typed commands" in found.reply


@pytest.mark.parametrize("text,start", [
    ("add a task: buy coolant", "Which project is the task for? Send just its key (APX, DCL, GGD)."),
    ("add a note: call the supplier", "Which project is the note for?"),
    ("add a task to XYZ: thing", "There is no project with the key XYZ. Which project"),
])
def test_a_missing_or_unknown_project_is_asked_back(text, start):
    found = understood(text)
    assert found.kind == UNCLEAR and found.reply.startswith(start)


@pytest.mark.parametrize("text", [
    "What is 2+2?", "tell me a joke", "what do you think about the plan?", "thanks", "yes", "hi",
    "approve the plan", "forge ahead with the plan", "/task APX typed", "", "   ", "go on",
    "carry on", "restart", "reboot", "shut down", "turn off", "power off",
])
def test_everything_else_is_for_hermes(text):
    assert understood(text) is None


def test_only_commands_the_bot_has_are_used():
    assert understood("send me the brief", COMMANDS - {"brief"}) is None
    assert understood("weekly review") is None
    assert understood("weekly summary", COMMANDS | {"weekly"}) == Understood(RUN, "/weekly")
    for said in ("weekly review", "show me my weekly review", "send me the weekly review"):
        assert understood(said, COMMANDS | {"weekly"}) == Understood(RUN, "/weekly review"), said


def test_a_project_named_like_a_rule_word_keeps_the_rules():
    aliases = plain.aliases_for([{"key": "STA", "name": "Status"}, {"key": "NTE", "name": "Notes"},
                                 {"key": "THE", "name": "The"}, {"key": "FOR", "name": "For"}])
    assert not {"status", "notes", "the", "for"} & aliases.keys()
    keys = frozenset({"STA", "NTE"})
    assert plain.understand("status", keys, COMMANDS, aliases) == Understood(RUN, "/status")


def test_a_name_that_is_another_projects_key_stays_that_key():
    aliases = plain.aliases_for([{"key": "APX", "name": "APEX Control"}, {"key": "GGD", "name": "APX"}])
    assert "apx" not in aliases
    keys = frozenset({"APX", "GGD"})
    assert plain.understand("show tasks for APX", keys, COMMANDS, aliases) == Understood(RUN, "/task APX")
    assert plain.key_answer("APX", keys, aliases) == "APX"


def test_a_long_idea_title_is_cut_to_what_an_idea_takes():
    words = "word " * 40
    command = plain.check_command("/idea " + words, KEYS, COMMANDS).command
    title, description = command.removeprefix("/idea ").split(" | ")
    assert len(title) <= plain.IDEA_TITLE_CHARS and description == words.strip()


def test_other_names_for_a_project():
    assert ALIASES["gear game daily"] == ALIASES["geargame daily"] == "GGD"
    assert ALIASES["a p x"] == ALIASES["a.p.x."] == "APX"
    assert "loose" not in ALIASES
    shared = plain.aliases_for([{"key": "AAA", "name": "Same"}, {"key": "BBB", "name": "Same"}])
    assert "same" not in shared  # a name two projects share means neither


@pytest.mark.parametrize("text,looks", [
    ("jot this down for APX: check the spindle", True),
    ("remind me about the coolant", True),
    ("the GGD sitemap looks odd", True),  # names a project
    ("book a shared purchase of $19 at Example Hardware", True),
    ("I bought a drill for $19 at Example Hardware", True),
    ("what is 2+2", False),
    ("tell me a joke", False),
    ("x" * 700, False),
])
def test_what_is_worth_asking_the_local_model(text, looks):
    assert plain.looks_like_request(text, KEYS, ALIASES) is looks


@pytest.mark.parametrize("command,expected", [
    ("/task APX Fix the login", Understood(ASK, "/task APX Fix the login")),
    ("`/note ggd The sitemap`", Understood(ASK, "/note GGD The sitemap")),
    ("/today", Understood(RUN, "/today")),
    ("/project dcl", Understood(RUN, "/project DCL")),
    ("/task APX", Understood(RUN, "/task APX")),
    ("/forge status", Understood(RUN, "/forge status")),
    ("/mode Quiet", Understood(ASK, "/mode quiet")),
    ("/gpu gaming 2", Understood(ASK, "/gpu gaming 2")),
    ("/scout best coolant", Understood(ASK, "/scout best coolant")),
    ("/shutdown", Understood(ASK, "/shutdown")),
    ("/approve A-1", Understood(REFUSE, reply=plain.TYPED_ONLY_REPLY.format(name="approve"))),
    ("/Shutdown", Understood(ASK, "/shutdown")),
    ("/PAUSE deploying", Understood(ASK, "/pause deploying")),
    ("/idea a coolant calculator", Understood(ASK, "/idea a coolant calculator | a coolant calculator")),
    ("/idea Quotes | drafts them", Understood(ASK, "/idea Quotes | drafts them")),
])
def test_the_models_answer_is_checked_by_the_same_rules(command, expected):
    assert plain.check_command(command, KEYS, COMMANDS) == expected


@pytest.mark.parametrize("command", [
    "/task XYZ Fix it", "/forge lite APX x", "/forge grok APX x", "/forge grok", "/forge cancel APX-1", "/forge APX",
    "/forge hide APX-1", "/forge unhide APX-1",
    "/mode turbo", "/gpu melt", "/today now", "/project", "/project XYZ", "/summary APX GGD",
    "/unknown thing", "/weekly", "task APX x", "", "/resume now", "/new please", "/idea",
    "/scout", "/Status!", "/gpu gaming 999", "/gpu gaming 0", "/gpu gaming soon",
    "/gpu using 2 because", "/gpu clear now",
])
def test_a_model_answer_that_is_not_one_good_command_is_dropped(command):
    assert plain.check_command(command, KEYS, COMMANDS) is None


def test_the_model_may_ask_for_the_weekly_review():
    def checked(command):
        return plain.check_command(command, KEYS, COMMANDS | {"weekly"})
    assert checked("/weekly review") == checked("/weekly Review") == Understood(RUN, "/weekly review")
    assert checked("/weekly") == Understood(RUN, "/weekly")
    assert checked("/weekly 14") is None and checked("/weekly review now") is None


# ── In Austin ─────────────────────────────────────────────────────

class FakeModel:
    """Stands in for the local model behind /api/austin/understand."""

    def __init__(self):
        self.answer, self.error, self.asked = "CHAT", None, []

    async def complete(self, system, user, **options):
        self.asked.append((user, options))
        if self.error:
            raise self.error
        return self.answer


class FakeHermes:
    def __init__(self):
        self.asked = []

    async def ask(self, message):
        self.asked.append(message)
        return f"Hermes: {message}"

    async def forget(self):
        self.asked.append("(forget)")


class FakeMemo:
    def __init__(self, data=b"OggS memo", duration=4, error=None):
        self.data, self.duration, self.mime_type, self.error = data, duration, "audio/ogg", error
        self.downloads = 0

    async def get_file(self):
        memo = self

        class File:
            async def download_as_bytearray(self):
                memo.downloads += 1
                if memo.error:
                    raise memo.error
                return bytearray(memo.data)
        return File()


@pytest.fixture
async def austin(monkeypatch, app, client):
    """The bot, its API calls to the real app in process, with a fake Hermes, local model and
    transcriber, and the projects APX and GGD."""
    from src.api.routers.austin import get_transcriber, get_understander
    from src.api.routers.hermes import get_hermes
    from src.telegram_bot import bot
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(**kw) if set(kw) - {"trust_env"}
                        else real(transport=httpx.ASGITransport(app=app)))
    monkeypatch.setattr(bot, "OWNER_ID", 1)
    monkeypatch.setattr(bot, "pending", None)
    monkeypatch.setattr(bot, "last_command_id", None)
    monkeypatch.setattr(bot.settings, "plain_language", True)
    monkeypatch.setattr(bot.settings, "plain_language_model", True)
    fakes = SimpleNamespace(model=FakeModel(), hermes=FakeHermes(), heard=[], words="")

    def run(data, model, device, language):
        fakes.heard.append((data, model, device, language))
        if isinstance(fakes.words, Exception):
            raise fakes.words
        return voice.Heard(text=fakes.words, device=device, seconds=3.0, language="en")
    transcriber = voice.Transcriber("tiny", device="cpu", run=run)
    app.dependency_overrides[get_hermes] = lambda: fakes.hermes
    app.dependency_overrides[get_understander] = lambda: fakes.model
    app.dependency_overrides[get_transcriber] = lambda: transcriber
    for key, name in (("APX", "APEX Control"), ("GGD", "GearGame Daily")):
        res = await client.post("/api/projects", json={"name": name, "type": "saas", "key": key})
        assert res.status_code == 201, res.text
    fakes.bot = bot
    yield fakes
    for dependency in (get_hermes, get_understander, get_transcriber):
        app.dependency_overrides.pop(dependency, None)


_ids = iter(range(1000, 10**6))


def message(text=None, memo=None, message_id=None):
    """A message from the owner. Ids go up as in a real chat, the bot's replies included."""
    replies = []

    async def reply(answer, **options):
        replies.append(answer)
        return SimpleNamespace(message_id=next(_ids))

    async def send_action(action):
        pass
    msg = SimpleNamespace(text=text, reply_text=reply, voice=memo, audio=None,
                          message_id=next(_ids) if message_id is None else message_id)
    return SimpleNamespace(effective_user=SimpleNamespace(id=1), message=msg, effective_message=msg,
                           effective_chat=SimpleNamespace(id=1, type="private",
                                                          send_action=send_action)), replies


def context():
    return SimpleNamespace(args=[], bot=SimpleNamespace(username="austin_bot"))


async def say(austin, text, message_id=None):
    update, replies = message(text, message_id=message_id)
    await austin.bot.chat_message(update, context())
    return replies


async def tasks(client, key="APX"):
    projects = (await client.get("/api/projects")).json()
    project = next(p for p in projects if p["key"] == key)
    return [t["title"] for t in (await client.get(f"/api/projects/{project['id']}/tasks")).json()]


async def test_a_reading_request_runs_its_command(austin, client):
    replies = await say(austin, "show tasks for APX")
    assert replies[0] == "→ /task APX"
    assert "No unfinished tasks." in replies[1]
    assert austin.hermes.asked == [] and austin.model.asked == []


async def test_a_changing_request_waits_for_a_typed_yes(austin, client):
    replies = await say(austin, "Add a task to APEX Control: Fix the login page.")
    assert replies == ["I read that as:\n/task APX Fix the login page\n\nSend yes to do it, or no."]
    assert await tasks(client) == []
    replies = await say(austin, "Yes")
    assert await tasks(client) == ["Fix the login page"]
    assert len(replies) == 1 and "Fix the login page" in replies[0]
    # The yes was used up: another one is for Hermes
    await say(austin, "yes")
    assert await tasks(client) == ["Fix the login page"] and austin.hermes.asked == ["yes"]


async def test_no_does_nothing(austin, client):
    await say(austin, "add a task to APX: one")
    assert await say(austin, "no") == ["OK, nothing done."]
    assert await tasks(client) == [] and austin.hermes.asked == []


@pytest.mark.parametrize("word", ["Yes,", "yes?", "YES!!"])
async def test_yes_with_punctuation_confirms(austin, client, word):
    await say(austin, "add a task to APX: one")
    await say(austin, word)
    assert await tasks(client) == ["one"]


@pytest.mark.parametrize("word", ["ok", "sure", "y", "confirm", "yes please"])
async def test_only_yes_confirms(austin, client, word):
    await say(austin, "add a task to APX: one")
    assert await say(austin, word) == [f"Hermes: {word}"]
    await say(austin, "yes")
    assert await tasks(client) == []


async def test_a_yes_sent_before_the_question_never_answers_it(austin, client):
    early = next(_ids)  # typed while the question was still being worked out
    await say(austin, "add a task to APX: one")
    replies = await say(austin, "yes", message_id=early)
    assert replies == [austin.bot.EARLY_YES_REPLY] and await tasks(client) == []
    await say(austin, "yes")  # the question is still open
    assert await tasks(client) == ["one"]


async def test_a_command_drops_the_waiting_request(austin, client):
    await say(austin, "add a task to APX: one")
    update, _ = message("\u200b/status")  # a pasted one too
    update.update_id = 7
    await austin.bot.log_update(update, context())  # the handler that runs before every command
    assert austin.bot.pending is None
    assert await say(austin, "yes") == ["Hermes: yes"] and await tasks(client) == []


async def test_only_the_owners_own_command_drops_it(austin):
    await say(austin, "add a task to APX: one")
    for user, chat, text in ((2, 1, "/status"), (1, -5, "/status"), (1, 1, "not a command")):
        update, _ = message(text)
        update.effective_user = SimpleNamespace(id=user)
        update.effective_chat = SimpleNamespace(id=chat, type="private" if chat == 1 else "group")
        await austin.bot.drop_pending_on_command(update, context())
        assert austin.bot.pending is not None


async def test_another_message_drops_the_waiting_request(austin, client):
    await say(austin, "add a task to APX: one")
    assert await say(austin, "What is 2+2?") == ["Hermes: What is 2+2?"]
    await say(austin, "yes")
    assert await tasks(client) == []


async def test_a_late_yes_does_nothing(austin, client, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(austin.bot, "_monotonic", lambda: now[0])
    await say(austin, "add a task to APX: one")
    now[0] += austin.bot.PENDING_SECONDS + 1
    replies = await say(austin, "yes")
    assert replies[0].startswith("That was more than 5 minutes ago, so I did nothing.")
    assert replies[0].endswith("/task APX one") and await tasks(client) == []


async def test_a_yes_runs_the_command_with_its_own_checks(austin, client, db):
    await say(austin, "shut down the computer")
    replies = await say(austin, "yes")
    # /shutdown's own check: APEX must reach Morpheus before it files the request (here it can't)
    assert replies == [r for r in replies if r.startswith("Could not ask to shut the PC down (503)")]
    assert len(replies) == 1
    assert await db.fetchval("select count(*) from approval_requests") == 0


async def test_a_decision_is_never_taken_from_plain_words(austin, client, db):
    replies = await say(austin, "approve A-1")
    assert "only taken as typed commands" in replies[0]
    assert await say(austin, "yes") == ["Hermes: yes"]  # nothing was waiting


async def test_a_missing_project_is_asked_back(austin):
    replies = await say(austin, "add a task: buy coolant")
    assert replies == ["Which project is the task for? Send just its key (APX, GGD)."]
    assert austin.hermes.asked == [] and austin.model.asked == []


@pytest.mark.parametrize("answer", ["APX", "apx.", "apex control"])
async def test_a_bare_key_answers_which_project(austin, client, answer):
    await say(austin, "add a task: buy coolant")
    replies = await say(austin, answer)
    assert replies == ["I read that as:\n/task APX buy coolant\n\nSend yes to do it, or no."]
    assert await tasks(client) == []  # still waits for the yes
    await say(austin, "yes")
    assert await tasks(client) == ["buy coolant"]


async def test_anything_else_after_which_project_is_a_new_message(austin, client):
    await say(austin, "add a task: buy coolant")
    assert await say(austin, "What is 2+2?") == ["Hermes: What is 2+2?"]
    assert (await say(austin, "APX"))[0] == "→ /project APX"  # no longer an answer: the project


async def test_no_to_which_project_drops_it(austin, client):
    await say(austin, "add a task: buy coolant")
    assert await say(austin, "No.") == ["OK, nothing done."]
    assert austin.bot.pending is None and austin.hermes.asked == []


async def test_a_key_sent_before_which_project_leaves_it_open(austin, client):
    early = next(_ids)
    await say(austin, "add a task: buy coolant")
    replies = await say(austin, "APX", message_id=early)  # sent before the question
    assert replies == [austin.bot.EARLY_KEY_REPLY]  # not run as /project APX either
    assert austin.bot.pending is not None and austin.bot.pending.needs_key
    await say(austin, "APX")
    await say(austin, "yes")
    assert await tasks(client) == ["buy coolant"]


async def test_lateness_goes_by_telegrams_times(austin, client, monkeypatch):
    from datetime import datetime, timedelta, timezone
    sent = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
    now = [1000.0]
    monkeypatch.setattr(austin.bot, "_monotonic", lambda: now[0])
    update, _ = message("add a task to APX: one")

    async def reply(answer, **options):
        return SimpleNamespace(message_id=next(_ids), date=sent)
    update.effective_message.reply_text = reply
    await austin.bot.chat_message(update, context())
    now[0] += 3600  # handled an hour later, behind a slow memo
    yes, replies = message("yes")
    yes.effective_message.date = sent + timedelta(minutes=2)  # but sent on time
    await austin.bot.chat_message(yes, context())
    assert await tasks(client) == ["one"]


async def test_a_command_handled_while_the_question_is_sent_drops_it(austin, client):
    update, _ = message("shut down the computer")

    async def reply(answer, **options):
        # Meanwhile the owner's /status arrives and is handled (handlers don't wait on each other)
        command, _ = message("/status")
        command.update_id = 9
        await austin.bot.log_update(command, context())
        return SimpleNamespace(message_id=next(_ids))
    update.effective_message.reply_text = reply
    await austin.bot.chat_message(update, context())
    assert await say(austin, "yes") == ["Hermes: yes"]


async def test_a_late_key_is_told_and_not_run(austin, client, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(austin.bot, "_monotonic", lambda: now[0])
    await say(austin, "add a task: buy coolant")
    now[0] += austin.bot.PENDING_SECONDS + 1
    replies = await say(austin, "APX")
    assert replies == ["That was more than 5 minutes after my question, so I did nothing. "
                       "Send the whole request again."]


async def test_projects_that_cannot_be_read_leave_which_project_open(austin, client, monkeypatch):
    await say(austin, "add a task: buy coolant")
    real, down = austin.bot.project_names, [True]

    async def names():
        return (frozenset(), {}) if down[0] else await real()
    monkeypatch.setattr(austin.bot, "project_names", names)
    assert (await say(austin, "APX"))[0].startswith("I couldn't read the projects just now")
    down[0] = False
    await say(austin, "APX")
    await say(austin, "yes")
    assert await tasks(client) == ["buy coolant"]


def test_the_template_keeps_the_owners_words():
    found = understood("add a task: fix {the} footer")
    assert found.needs_key == "/task {key} fix (the) footer"
    assert plain.key_answer("A P X", KEYS, ALIASES) == "APX"
    assert plain.key_answer("APX please do", KEYS, ALIASES) is None


async def test_new_from_plain_words_does_not_wait_on_itself(austin):
    await say(austin, "start a new conversation")
    replies = await asyncio.wait_for(say(austin, "yes"), 5)
    assert austin.hermes.asked == ["(forget)"] and len(replies) == 1


async def test_off_sends_everything_to_hermes(austin, monkeypatch):
    monkeypatch.setattr(austin.bot.settings, "plain_language", False)
    assert await say(austin, "show tasks for APX") == ["Hermes: show tasks for APX"]


async def test_a_long_request_is_shown_whole_in_pieces(austin, db):
    words = " ".join(["spindle"] * 510)  # over 4,096 characters once the question is added
    replies = await say(austin, f"add a note to APX: {words}")
    assert len(replies) == 2 and all(len(r) <= austin.bot.TELEGRAM_MAX_CHARS for r in replies)
    assert " ".join(replies).count("spindle") == 510 and replies[-1].endswith("or no.")
    await say(austin, "yes")
    assert await db.fetchval("select content from notes") == words


async def test_a_one_sentence_idea_is_saved(austin, db):
    await say(austin, "I have an idea for a coolant calculator")
    await say(austin, "yes")
    assert await db.fetchval("select title from ideas") == "a coolant calculator"


async def test_the_local_model_reads_what_the_rules_did_not(austin, client, db):
    austin.model.answer = "/note APX check the spindle"
    replies = await say(austin, "jot this down for apex control: check the spindle")
    assert replies == ["I read that as:\n/note APX check the spindle\n\nSend yes to do it, or no."]
    (user, options), = austin.model.asked
    assert "Project keys: APX, GGD" in user and "for APX: check the spindle" in user
    assert options == {"task_type": "austin.understand", "sensitive": True}
    await say(austin, "yes")
    assert await db.fetchval("select content from notes") == "check the spindle"
    assert await db.fetchval(
        "select count(*) from model_runs where task_type = 'austin.understand'") == 0  # faked


@pytest.mark.parametrize("answer,error", [
    ("CHAT", None),
    ("/forge XYZ delete everything", None),
    ("UNCLEAR", None),  # with no question to ask back
    ("I think you mean a task", None),
    ("", None),
    (None, "the model is down"),
])
async def test_a_model_answer_that_is_not_a_good_command_goes_to_hermes(austin, answer, error):
    from src import llm
    austin.model.answer = answer
    austin.model.error = llm.ProviderError(error) if error else None
    text = "remind me about the coolant"
    assert await say(austin, text) == [f"Hermes: {text}"]
    assert austin.bot.pending is None


async def test_even_a_reading_command_from_the_model_is_shown_first(austin):
    austin.model.answer = "/inbox"
    replies = await say(austin, "remind me what mail came")
    assert replies == ["I read that as:\n/inbox\n\nSend yes to do it, or no."]


async def test_the_model_can_ask_back_and_refuse(austin):
    austin.model.answer = "UNCLEAR: Which project is that for?"
    assert await say(austin, "remind me about the coolant") == [
        "Which project is that for? (Send the whole request again with the answer.)"]
    austin.model.answer = "/approve A-1"
    assert "only taken as typed commands" in (await say(austin, "remind me to approve one"))[0]


async def test_without_the_model_setting_only_rules(austin, monkeypatch):
    monkeypatch.setattr(austin.bot.settings, "plain_language_model", False)
    austin.model.answer = "/note APX x"
    assert await say(austin, "jot this for APX: x") == ["Hermes: jot this for APX: x"]
    assert austin.model.asked == []


# ── Voice memos ───────────────────────────────────────────────────

async def memo(austin, memo_):
    update, replies = message(memo=memo_)
    await austin.bot.voice_message(update, context())
    return replies


async def test_a_voice_memo_is_heard_then_handled_like_text(austin, client):
    austin.words = "Add a note to gear game daily that the sitemap is broken."
    sent = FakeMemo(b"OggS the memo")
    replies = await memo(austin, sent)
    assert replies == [
        "Heard: Add a note to gear game daily that the sitemap is broken.",
        "I read that as:\n/note GGD the sitemap is broken\n\nSend yes to do it, or no."]
    assert austin.heard == [(b"OggS the memo", "tiny", "cpu", None)]
    await say(austin, "yes")
    projects = (await client.get("/api/projects")).json()
    ggd = next(p for p in projects if p["key"] == "GGD")
    notes = (await client.get(f"/api/projects/{ggd['id']}/notes")).json()
    assert [n["content"] for n in notes] == ["the sitemap is broken"]


async def test_a_spoken_yes_confirms_nothing(austin, client):
    await say(austin, "add a task to APX: one")
    austin.words = "Yes."
    replies = await memo(austin, FakeMemo())
    assert replies == ["Heard: Yes.", "Hermes: Yes."]
    assert await tasks(client) == []
    assert await say(austin, "yes") == ["Hermes: yes"]


async def test_a_memo_that_fails_keeps_what_was_waiting(austin, client):
    await say(austin, "add a task to APX: one")
    await memo(austin, FakeMemo(error=RuntimeError("telegram")))
    austin.words = ""
    await memo(austin, FakeMemo())
    await say(austin, "yes")
    assert await tasks(client) == ["one"]


async def test_a_spoken_key_answers_which_project(austin, client):
    await say(austin, "add a note: call the supplier")
    austin.words = "GearGame Daily."
    replies = await memo(austin, FakeMemo())
    assert replies[-1] == "I read that as:\n/note GGD call the supplier\n\nSend yes to do it, or no."


async def test_a_typed_yes_is_not_held_up_by_a_memo(austin, client):
    import threading
    release = threading.Event()
    await say(austin, "add a task to APX: one")

    def slow(data, model, device, language):
        release.wait(5)
        return voice.Heard(text="What is the weather?", device=device, seconds=1, language=None)
    from src.api.routers.austin import get_transcriber
    from src.main import app
    app.dependency_overrides[get_transcriber] = lambda: voice.Transcriber("tiny", device="cpu", run=slow)
    task = asyncio.create_task(memo(austin, FakeMemo()))
    await asyncio.sleep(0.2)
    await asyncio.wait_for(say(austin, "yes"), 5)  # answered while the memo is worked out
    assert await tasks(client) == ["one"]
    release.set()
    await task


async def test_a_memo_that_is_chat_goes_to_hermes(austin):
    austin.words = "What do you think about the quote tracker?"
    replies = await memo(austin, FakeMemo())
    assert replies[-1] == "Hermes: What do you think about the quote tracker?"


async def test_memo_problems_are_told(austin):
    assert (await memo(austin, FakeMemo(duration=301)))[0].startswith("That memo is longer than 5")
    assert (await memo(austin, FakeMemo(duration=None)))[0].startswith("I couldn't tell how long")
    assert austin.heard == []
    sent = FakeMemo(error=RuntimeError("telegram"))
    assert await memo(austin, sent) == ["Could not download the memo from Telegram. Try again."]
    austin.words = ""
    assert await memo(austin, FakeMemo()) == ["I couldn't make out any words in that memo."]
    austin.words = voice.VoiceError("Voice memos are off: faster-whisper is not installed.")
    assert await memo(austin, FakeMemo()) == [
        "Could not work out the memo's words (502): Voice memos are off: faster-whisper is not "
        "installed."]


async def test_voice_memos_reach_the_handler(monkeypatch):
    from telegram import Bot, Update
    from telegram.ext import MessageHandler
    from src.telegram_bot import bot
    monkeypatch.setattr(bot.settings, "telegram_bot_token", "123456:" + "a" * 35)
    (handler,) = [h for h in bot.build_app().handlers[0] if isinstance(h, MessageHandler)
                  and h.callback is bot.voice_message]
    assert handler.block is False
    sent = {"message_id": 1, "date": 0, "chat": {"id": 1, "type": "private"},
            "from": {"id": 1, "is_bot": False, "first_name": "H"},
            "voice": {"file_id": "f", "file_unique_id": "u", "duration": 3}}
    for kind, taken in (("message", True), ("edited_message", False)):
        update = Update.de_json({"update_id": 1, kind: sent}, Bot("123456:" + "a" * 35))
        assert bool(handler.check_update(update)) is taken
    # An audio file (a forwarded track) is not a memo, and neither is a text message
    track = {**sent, "audio": {"file_id": "f", "file_unique_id": "u", "duration": 3}}
    del track["voice"]
    assert not handler.check_update(Update.de_json({"update_id": 3, "message": track},
                                                   Bot("123456:" + "a" * 35)))
    text = {**sent, "text": "hi"}
    del text["voice"]
    assert not handler.check_update(Update.de_json({"update_id": 2, "message": text},
                                                   Bot("123456:" + "a" * 35)))
