"""Austin's /project, /note and /task, and commands in an edited message."""
from types import SimpleNamespace

import httpx
import pytest


@pytest.fixture
def bot(monkeypatch, app):
    """The bot, with its API calls going to the real app, in process."""
    from src.telegram_bot import bot
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(**kw) if kw else real(
        transport=httpx.ASGITransport(app=app)))
    return bot


@pytest.fixture
async def apx(client):
    res = await client.post("/api/projects", json={
        "name": "APEX Control", "type": "saas", "key": "APX", "status_note": "Stage 1",
        "monthly_cost_usd": 5})
    assert res.status_code == 201, res.text
    return res.json()


def message(text, edited=False):
    replies = []

    async def reply(answer, **kwargs):
        replies.append(answer)
    msg = SimpleNamespace(text=text, reply_text=reply)
    return SimpleNamespace(effective_user=SimpleNamespace(id=1),
                           effective_chat=SimpleNamespace(id=1, type="private"),
                           message=None if edited else msg, edited_message=msg if edited else None,
                           effective_message=msg), replies


async def send(bot, text, edited=False):
    update, replies = message(text, edited)
    name, *args = text.split()
    await bot.COMMANDS[name[1:]][0](update, SimpleNamespace(args=args))
    return "\n---\n".join(replies)


async def test_task_adds_a_task_and_lists_the_open_ones(bot, apx, client, db):
    assert await send(bot, "/task APX Fix the header") == "T-001 added to APEX Control: Fix the header"
    assert "T-002 added" in await send(bot, "/task apx Second\nwith more\n\nlines")
    tasks = {t["title"]: t for t in await db.fetch("select * from tasks")}
    assert tasks["Second"]["description"] == "with more\n\nlines"
    assert tasks["Fix the header"]["description"] is None
    path = f"/api/projects/{apx['id']}/tasks"
    await client.patch(f"{path}/{tasks['Second']['id']}", json={"priority": "critical",
                                                                "status": "in-progress"})
    for title, status in (("Old", "done"), ("Dropped", "cancelled")):
        made = (await client.post(path, json={"title": title})).json()
        await client.patch(f"{path}/{made['id']}", json={"status": status})
    assert await send(bot, "/task APX") == (
        "APEX Control\nUnfinished tasks (2):\nT-002 [critical, in-progress] Second\n"
        "T-001 [medium] Fix the header")


async def test_a_long_list_of_tasks_is_cut(bot, apx, client):
    for n in range(17):
        await client.post(f"/api/projects/{apx['id']}/tasks", json={"title": f"Task {n}"})
    reply = await send(bot, "/task APX")
    assert "Unfinished tasks (17):" in reply and reply.endswith("… and 2 more")


async def test_a_title_that_is_too_long_is_not_added(bot, apx, db):
    assert "Not added" in await send(bot, "/task APX " + "x" * 301)
    assert "T-001 added" in await send(bot, "/task APX " + "x" * 300)
    assert await db.fetchval("select count(*) from tasks") == 1


async def test_note_adds_a_note_and_lists_the_last_ones(bot, apx, db):
    assert await send(bot, "/note APX") == "APEX Control has no notes yet."
    assert await send(bot, "/note APX First line\nsecond line") == "Note added to APEX Control"
    (note,) = await db.fetch("select content, source from notes")
    assert tuple(note) == ("First line\nsecond line", "telegram")
    for n in range(5):
        await send(bot, f"/note APX Note {n}")
    reply = await send(bot, "/note APX")
    assert "Note 4" in reply and "Note 0" in reply and "First line" not in reply
    assert reply.index("Note 4") < reply.index("Note 0")


async def test_project_shows_the_project_and_its_tasks(bot, apx):
    await send(bot, "/task APX Fix the header")
    assert await send(bot, "/project apx") == (
        "APEX Control (APX)\nStage: planning\nStatus: Stage 1\n"
        "Cost: $5.00/mo, revenue: $0.00/mo\n\nUnfinished tasks (1):\nT-001 [medium] Fix the header")


@pytest.mark.parametrize("command", ["project", "note", "task"])
async def test_usage_and_unknown_keys(bot, apx, command):
    assert await send(bot, f"/{command}") == getattr(bot, f"{command.upper()}_USAGE")
    assert await send(bot, f"/{command} NOPE") == "No project with the key NOPE. Keys: APX"


async def test_project_with_a_text_explains_itself(bot, apx):
    for edited in (False, True):
        assert await send(bot, "/project APX add something", edited) == bot.PROJECT_USAGE


@pytest.mark.parametrize("text,table", [("/task APX Fix it", "tasks"),
                                        ("/note APX Remember", "notes"),
                                        ("/idea Title | Text", "ideas")])
async def test_an_edited_message_adds_nothing_twice(bot, apx, db, text, table):
    await send(bot, text)
    assert await send(bot, text + " now", edited=True) == bot.NOT_ADDED_AGAIN
    assert await db.fetchval(f"select count(*) from {table}") == 1


@pytest.mark.parametrize("text,expected", [
    ("/start", "Commands:"), ("/help", "Commands:"), ("/status", "Portfolio"),
    ("/projects", "APEX Control"), ("/costs", "Total: $5.00"), ("/idea", "Usage"),
    ("/project APX", "Stage: planning"), ("/task APX", "No unfinished tasks"), ("/note APX", "no notes")])
async def test_an_edited_command_is_answered(bot, apx, text, expected):
    assert expected in await send(bot, text, edited=True)


async def test_an_edited_unknown_command_is_answered(bot):
    update, replies = message("/nope", edited=True)
    await bot.unknown_command(update, None)
    assert "Unknown command" in replies[0]


@pytest.mark.parametrize("text", ["/project APX", "/note APX", "/task APX"])
async def test_an_api_that_is_down_or_refuses_is_reported(bot, monkeypatch, text):
    real = httpx.AsyncClient

    def answer(how):
        monkeypatch.setattr(httpx, "AsyncClient",
                            lambda **kw: real(transport=httpx.MockTransport(how)))

    def down(request):
        raise httpx.ConnectError("no")
    answer(down)
    assert await send(bot, text) == "Could not reach the APEX API."
    answer(lambda request: httpx.Response(500, json={"detail": "broken"}))
    assert await send(bot, text) == "Could not fetch the projects (500): broken"
    answer(lambda request: httpx.Response(200, text="<html>"))
    assert await send(bot, text) == "Could not read the APEX API's answer."


@pytest.mark.parametrize("answer", [None, httpx.Response(500), httpx.Response(201, text="?")])
async def test_an_add_that_may_have_worked_says_to_check_first(bot, monkeypatch, answer):
    real = httpx.AsyncClient

    def handler(request):
        if request.method == "POST":
            if answer is None:
                raise httpx.ReadTimeout("slow")
            return answer
        return httpx.Response(200, json=[{"id": "1", "key": "APX", "name": "APEX"}])
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler)))
    for text in ("/note APX Remember", "/idea Title | Text"):
        assert "Check whether it was added" in await send(bot, text)
