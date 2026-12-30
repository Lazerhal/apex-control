"""Austin's /project, /note, /task, /missing and /summary, and commands in an edited message."""
import re
from datetime import datetime, timedelta, timezone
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


async def test_missing_lists_what_the_documents_lack(bot, apx):
    reply = await send(bot, "/missing apx")
    assert reply.startswith("APEX Control (APX)\nDocuments: ")
    assert "/100, APEX has changes not yet written to the files" in reply  # no folder yet
    assert "\nMissing:\n• " in reply and "Nothing is missing" not in reply


async def test_summary_shows_the_last_handoff(bot, apx, client):
    await send(bot, "/task APX Fix the header")
    reply = await send(bot, "/summary APX")
    assert reply.startswith("APEX Control (APX)\nStage: planning\nStatus: Stage 1\nDocuments: ")
    assert "\n\nNo handoff yet.\n\nUnfinished tasks (1):\nT-001 [medium] Fix the header" in reply
    for done in ("First", "Second"):
        res = await client.post(f"/api/projects/{apx['id']}/handoffs", json={
            "session_tool": "Claude Code", "what_was_done": done, "what_remains": "Tests",
            "next_model_should": "Run them"})
        assert res.status_code == 201, res.text
    reply = await send(bot, "/summary APX")
    assert re.search(r"\n\nLast handoff, \d{4}-\d\d-\d\d \(Claude Code\):\nDone: Second\n"
                     r"Remains: Tests\nBlocked: Nothing\nNext: Run them\n\n", reply), reply
    assert "Done: First" not in reply


async def test_summary_shows_what_was_merged(bot, apx, client):
    now = datetime.now(timezone.utc)
    for n in range(7):  # as src/scribe/diff_summary.py stores them
        res = await client.post("/api/events", json={
            "kind": "change.summarized", "source": "scribe", "module": "scribe",
            "project_id": apx["id"], "payload": {
                "commit": f"{n}" * 40, "number": n or None, "title": "T", "files": 1, "files_read": 1,
                "merged_at": (now - timedelta(days=n)).isoformat(), "added": 1, "deleted": 0,
                "headline": f"Change {n}", "points": [], "model": "qwen3:14b" if n != 1 else None}})
        assert res.status_code == 201, res.text
    reply = await send(bot, "/summary APX")
    assert ("\n\nMerged in the last 14 days, summed up by the local model:\n0000000 Change 0\n"
            "#1 Change 1 (its own title)\n#2 Change 2\n#3 Change 3\n#4 Change 4\n… and 2 more\n\n"
            "No unfinished tasks.") in reply


def fake_docs(monkeypatch, docs):
    real = httpx.AsyncClient

    def handler(request):
        if request.url.path.endswith("/docs"):
            return httpx.Response(200, json=docs)
        return httpx.Response(200, json=[{"id": "1", "key": "APX", "name": "APEX"}])
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler)))


DOCS = {"score": 100, "accepted": True, "missing": [], "problems": [], "sync_status": "in_sync",
        "sync_details": [], "last_sync_check": None, "last_markdown_write": None, "folder": "/x"}


async def test_missing_when_nothing_is_missing(bot, monkeypatch):
    fake_docs(monkeypatch, DOCS)
    assert await send(bot, "/missing APX") == (
        "APEX (APX)\nDocuments: 100/100, in sync\n\nNothing is missing.")


async def test_missing_shows_errors_first_and_cuts_the_list(bot, monkeypatch):
    problems = [{"severity": "warning", "text": f"Warn {n}"} for n in range(11)]
    problems.append({"severity": "error", "text": "Tasks, Status: not a status"})
    problems += [{"severity": "error", "text": f"Err {n}"} for n in range(10)]
    problems.append({"severity": "critical", "text": "Env, Value: looks like a secret"})
    fake_docs(monkeypatch, {**DOCS, "score": 60, "sync_status": "conflict",
                            "sync_details": [f"file{n}.md: changed in both" for n in range(12)],
                            "missing": [{"section": "Handoff", "fields": ["What was done", "Next"]},
                                        {"section": "Risks", "fields": []}],
                            "problems": problems})
    reply = await send(bot, "/missing APX")
    assert reply.startswith("APEX (APX)\nDocuments: 60/100, conflict\n\nMissing:\n"
                            "• Handoff: What was done, Next\n• Risks\n\nProblems (23):\n"
                            "• Env, Value: looks like a secret\n• Tasks, Status: not a status\n"
                            "• Err 0\n")
    assert "Err 7\n… and 13 more\n\nSync:\n• file0.md: changed in both\n" in reply
    assert reply.endswith("• file9.md: changed in both\n… and 2 more")
    assert "Warn" not in reply and "Err 8" not in reply and "file10" not in reply


@pytest.mark.parametrize("command", ["missing", "summary"])
async def test_missing_and_summary_with_a_text_explain_themselves(bot, apx, command):
    usage = getattr(bot, f"{command.upper()}_USAGE")
    assert await send(bot, f"/{command} APX something") == usage


@pytest.mark.parametrize("command", ["project", "note", "task", "missing", "summary"])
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
    ("/projects", "APEX Control"), ("/costs", "Costs: $5.00/mo"), ("/idea", "Usage"),
    ("/project APX", "Stage: planning"), ("/task APX", "No unfinished tasks"), ("/note APX", "no notes"),
    ("/missing APX", "Documents: "), ("/summary APX", "No handoff yet")])
async def test_an_edited_command_is_answered(bot, apx, text, expected):
    assert expected in await send(bot, text, edited=True)


async def test_an_edited_unknown_command_is_answered(bot):
    update, replies = message("/nope", edited=True)
    await bot.unknown_command(update, None)
    assert "Unknown command" in replies[0]


@pytest.mark.parametrize("text", ["/project APX", "/note APX", "/task APX", "/missing APX",
                                  "/summary APX"])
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
