"""Austin's /approvals, /approve, /reject, /confirm, /promote, /pause and /resume, approval
notices, and the automatic actions in the morning brief."""
import re
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest

from src import approval_rules as rules
from tests.test_approvals import BOT, L1, L3, L4, file, told  # noqa: F401 (told is a fixture)
from tests.test_austin_projects import bot, message, send  # noqa: F401 (fixtures)


def code_in(reply: str) -> str:
    return re.search(r"/confirm (A-\d+) (\d+)", reply).group(2)


async def stranger_sends(bot, text, user=2, chat=2, chat_type="private"):
    replies = []

    async def reply(answer, **kwargs):
        replies.append(answer)
    msg = SimpleNamespace(text=text, reply_text=reply)
    update = SimpleNamespace(effective_user=SimpleNamespace(id=user),
                             effective_chat=SimpleNamespace(id=chat, type=chat_type),
                             message=msg, edited_message=None, effective_message=msg)
    name, *args = text.split()
    await bot.COMMANDS[name[1:]][0](update, SimpleNamespace(args=args))
    return replies


async def test_approve_from_telegram(bot, client):
    req = await file(client)
    assert await send(bot, f"/approve {req['key'].lower()} looks fine") == (
        f"{req['key']} approved: Do the thing")
    shown = (await client.get(f"/api/approvals/{req['key']}")).json()
    assert (shown["status"], shown["decided_by"], shown["response_note"]) == (
        "approved", "telegram", "looks fine")
    assert "Could not approve" in await send(bot, f"/approve {req['number']}")


async def test_reject_from_telegram(bot, client):
    req = await file(client)
    assert await send(bot, f"/reject {req['key']} not now") == f"{req['key']} rejected: Do the thing"
    shown = (await client.get(f"/api/approvals/{req['key']}")).json()
    assert (shown["status"], shown["response_note"]) == ("rejected", "not now")


async def test_l1_is_marked_seen(bot, client):
    req = await file(client, L1)
    reply = await send(bot, f"/approve {req['key']}")
    assert reply.startswith(f"{req['key']} marked as seen") and "yours to do" in reply


async def test_l3_needs_confirm_within_the_window(bot, client):
    req = await file(client, L3)
    reply = await send(bot, f"/approve {req['key']}")
    assert "is L3" in reply and "within 60 seconds" in reply
    code = code_in(reply)
    assert (await client.get(f"/api/approvals/{req['key']}")).json()["status"] == "awaiting_confirm"
    wrong = "000000" if code != "000000" else "111111"
    assert "Wrong code" in await send(bot, f"/confirm {req['key']} {wrong}")
    code = code_in(await send(bot, f"/approve {req['key']}"))
    assert await send(bot, f"/confirm {req['key']} {code}") == f"{req['key']} approved: Do the thing"
    shown = (await client.get(f"/api/approvals/{req['key']}")).json()
    assert (shown["status"], shown["decided_by"]) == ("approved", "telegram")


async def test_a_code_from_telegram_does_not_work_on_the_dashboard(bot, client):
    req = await file(client, L3)
    code = code_in(await send(bot, f"/approve {req['key']}"))
    res = await client.post(f"/api/approvals/{req['key']}/confirm", json={"code": code})
    assert res.status_code == 409


@pytest.mark.parametrize("text", ["/approve", "/approve nonsense", "/reject", "/reject x1",
                                  "/confirm", "/confirm A-1", "/confirm A-1 abc", "/promote",
                                  "/promote not..type", "/promote a b"])
async def test_usage(bot, text):
    assert "Usage" in await send(bot, text)


async def test_unknown_request(bot):
    assert "Could not approve A-99 (404)" in await send(bot, "/approve A-99")


@pytest.mark.parametrize("text", ["/approve {key}", "/reject {key}", "/confirm {key} 123456",
                                  "/promote scribe.doc_fix", "/pause", "/resume"])
async def test_edited_messages_decide_nothing(bot, client, text):
    req = await file(client, L3)
    reply = await send(bot, text.format(key=req["key"]), edited=True)
    assert "Edited messages are not acted on" in reply
    assert (await client.get(f"/api/approvals/{req['key']}")).json()["status"] == "pending"
    assert (await client.get("/api/control")).json()["paused"] is False


@pytest.mark.parametrize("user, chat, chat_type", [(2, 2, "private"), (1, 5, "group"),
                                                   (2, 1, "private")])
async def test_only_the_owner_in_private(bot, client, user, chat, chat_type):
    req = await file(client)
    for text in (f"/approve {req['key']}", f"/reject {req['key']}", "/pause", "/resume",
                 "/approvals", "/promote scribe.scope_change"):
        assert await stranger_sends(bot, text, user, chat, chat_type) == []
    assert (await client.get(f"/api/approvals/{req['key']}")).json()["status"] == "pending"
    assert (await client.get("/api/control")).json()["paused"] is False


async def test_approvals_lists_what_waits(bot, client):
    assert await send(bot, "/approvals") == "Nothing is waiting for approval."
    first = await file(client)
    second = await file(client, L3, title="Shut it down")
    await file(client, L4)  # approved automatically, not waiting
    reply = await send(bot, "/approvals")
    assert reply.startswith("Waiting for you (2):")
    assert f"{first['key']} [L2] Do the thing — from sentinel" in reply
    assert f"{second['key']} [L3] Shut it down" in reply


async def test_promote_after_a_clean_record(bot, client, anon, told):
    kind = "scribe.scope_change"
    assert "can move up after" in await send(bot, f"/promote {kind}")
    for _ in range(rules.PROMOTE_AFTER):
        req = await file(client, kind)
        await client.post(f"/api/approvals/{req['key']}/approve")
        await anon.post(f"/api/approvals/{req['key']}/outcome", headers=BOT, json={"outcome": "ok"})
    assert told and told[-1].endswith(f"/promote {kind}")
    reply = await send(bot, f"/promote {kind.upper()}")
    assert reply.startswith(f"{kind} is now L3 (Confirm, then execute).")
    assert "does not let it move up" in await send(bot, "/promote money")


async def test_approvals_cuts_a_long_list(bot, client):
    for _ in range(12):
        await file(client)
    reply = await send(bot, "/approvals")
    assert reply.startswith("Waiting for you (10+):") and "and more on the dashboard" in reply


async def test_pause_and_resume(bot, client):
    reply = await send(bot, "/pause gaming tonight")
    assert reply.startswith("APEX paused.") and "/resume" in reply
    state = (await client.get("/api/control")).json()
    assert (state["paused"], state["reason"], state["changed_by"]) == (True, "gaming tonight", "telegram")
    assert (await send(bot, "/pause")).startswith("APEX was already paused.")
    assert (await send(bot, "/approvals")).startswith("APEX is paused (gaming tonight).")
    assert await send(bot, "/resume") == "APEX resumed: queued builds start again."
    assert await send(bot, "/resume") == "APEX was not paused."


async def test_an_api_that_is_down_is_reported(bot, monkeypatch):
    real = httpx.AsyncClient

    def down(request):
        raise httpx.ConnectError("no")
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(down)))
    reply = await send(bot, "/approve A-1")
    assert reply == "Could not reach the APEX API. Check /approvals before sending it again."


# ── Notices ───────────────────────────────────────────────────────

class FakeBot:
    def __init__(self, fail=0):
        self.sent, self.fail = [], fail

    async def send_message(self, chat_id, text, **kwargs):
        if self.fail:
            self.fail -= 1
            raise RuntimeError("telegram away")
        self.sent.append((chat_id, text))
        return SimpleNamespace(message_id=len(self.sent))


async def test_each_new_request_is_told_once(bot, client):
    first = await file(client, description="Line one\nLine two")
    high = await file(client, L3, expires_in_minutes=30)
    await file(client, L4)  # nothing to decide
    fake, watch = FakeBot(), bot.ApprovalWatch()
    await bot.approval_notify_once(fake, watch)
    assert [chat for chat, _ in fake.sent] == [bot.OWNER_ID, bot.OWNER_ID]
    one, two = (text for _, text in fake.sent)
    assert one.startswith(f"Approval needed: {first['key']} (L2, test.thing)\nDo the thing\nFrom sentinel")
    assert "Line one\nLine two" in one and f"/approve {first['key']}" in one
    assert "/confirm within 60 seconds" in two and "Expires" in two
    await bot.approval_notify_once(fake, bot.ApprovalWatch())  # as after a restart
    assert len(fake.sent) == 2
    assert (await client.get(f"/api/approvals/{high['key']}")).json()["telegram_message_id"] == "2"


async def test_a_notice_that_fails_is_tried_again_then_given_up(bot, client, monkeypatch):
    req = await file(client)
    monkeypatch.setattr(bot, "MAX_NOTIFY_ATTEMPTS", 2)
    fake, watch = FakeBot(fail=2), bot.ApprovalWatch()
    await bot.approval_notify_once(fake, watch)
    assert (await client.get(f"/api/approvals/{req['key']}")).json()["telegram_message_id"] is None
    await bot.approval_notify_once(fake, watch)
    await bot.approval_notify_once(fake, watch)  # given up while the bot runs
    shown = (await client.get(f"/api/approvals/{req['key']}")).json()
    assert shown["telegram_message_id"] is None and fake.sent == []
    # Not marked as told, so after a restart it is tried again
    await bot.approval_notify_once(fake, bot.ApprovalWatch())
    assert len(fake.sent) == 1


async def test_newer_requests_are_told_after_many_waiting_ones(bot, client, db):
    """Only those not yet told are fetched, so 100 old ones never hide a new one."""
    for _ in range(3):
        await file(client)
    await db.execute("update approval_requests set telegram_message_id = 'old'")
    new = await file(client)
    fake = FakeBot()
    await bot.approval_notify_once(fake, bot.ApprovalWatch())
    assert len(fake.sent) == 1 and new["key"] in fake.sent[0][1]


async def test_given_up_notices_are_paged_past(bot, client, monkeypatch):
    monkeypatch.setattr(bot, "APPROVAL_PAGE", 2)
    stuck = [await file(client) for _ in range(3)]
    new = await file(client)
    watch = bot.ApprovalWatch()
    watch.sent.update(req["id"] for req in stuck)  # given up earlier, still unnotified
    fake = FakeBot()
    await bot.approval_notify_once(fake, watch)
    assert len(fake.sent) == 1 and new["key"] in fake.sent[0][1]


async def test_a_notice_not_recorded_is_recorded_later_not_sent_again(bot, client, monkeypatch):
    req = await file(client)
    real = bot.record_notice
    failing = {"on": True}

    async def record(request_id, message_id):
        return False if failing["on"] else await real(request_id, message_id)
    monkeypatch.setattr(bot, "record_notice", record)
    fake, watch = FakeBot(), bot.ApprovalWatch()
    await bot.approval_notify_once(fake, watch)
    assert len(fake.sent) == 1 and req["id"] in watch.unrecorded
    failing["on"] = False
    await bot.approval_notify_once(fake, watch)
    assert len(fake.sent) == 1 and not watch.unrecorded
    assert (await client.get(f"/api/approvals/{req['key']}")).json()["telegram_message_id"] == "1"


async def test_a_request_withdrawn_after_the_page_is_not_told(bot, client, monkeypatch):
    """The page is fetched, then the request is cancelled (an alert that ended first): no notice."""
    req = await file(client)
    real = bot.api_json

    async def api(method, path, *args, **kwargs):
        answer = await real(method, path, *args, **kwargs)
        if method == "GET" and path == "/api/approvals":
            await client.post(f"/api/approvals/{req['key']}/cancel")
        return answer
    monkeypatch.setattr(bot, "api_json", api)
    fake, watch = FakeBot(), bot.ApprovalWatch()
    await bot.approval_notify_once(fake, watch)
    assert fake.sent == [] and req["id"] in watch.sent


async def test_a_request_being_confirmed_is_looked_at_again_later(bot, client, db, monkeypatch):
    req = await file(client)
    real = bot.api_json

    async def api(method, path, *args, **kwargs):
        answer = await real(method, path, *args, **kwargs)
        if method == "GET" and path == "/api/approvals":
            await db.execute("update approval_requests set status = 'awaiting_confirm'")
        return answer
    monkeypatch.setattr(bot, "api_json", api)
    fake, watch = FakeBot(), bot.ApprovalWatch()
    await bot.approval_notify_once(fake, watch)
    # Not sent, and not given up: once it is pending again it is told
    assert fake.sent == [] and req["id"] not in watch.sent
    monkeypatch.setattr(bot, "api_json", real)
    await db.execute("update approval_requests set status = 'pending'")
    await bot.approval_notify_once(fake, watch)
    assert len(fake.sent) == 1 and req["key"] in fake.sent[0][1]


async def test_a_suggestion_notice_says_hunter_acts(bot, client):
    req = await file(client, L1)
    fake = FakeBot()
    await bot.approval_notify_once(fake, bot.ApprovalWatch())
    text = fake.sent[0][1]
    assert text.startswith(f"Suggestion: {req['key']} (L1, oracle.finding)")
    assert "you act on it yourself" in text


# ── The morning brief ─────────────────────────────────────────────

async def test_the_brief_lists_the_automatic_actions(bot, client, db):
    first = await file(client, L4, title="Fixed the docs table", undo="restore docs from git")
    await file(client)  # waiting, not automatic
    old = await file(client, L4, title="Old one")
    await db.execute("update approval_requests set created_at = now() - interval '2 days' "
                     "where id = $1::uuid", old["id"])
    lines = await bot.brief_automatic_lines(datetime.now(timezone.utc))
    # Approved is not done: it says how it went once the requester reports it
    assert lines == ["Approved automatically since yesterday (1):",
                     f"{first['key']} Fixed the docs table (no result reported yet) — undo: "
                     "restore docs from git"]
    await client.post(f"/api/approvals/{first['key']}/outcome", json={"outcome": "ok"})
    lines = await bot.brief_automatic_lines(datetime.now(timezone.utc))
    assert lines[1] == f"{first['key']} Fixed the docs table (done) — undo: restore docs from git"
    assert await bot.brief_automatic_lines(datetime(2020, 1, 1, tzinfo=timezone.utc)) != []


async def test_the_brief_has_no_automatic_section_without_any(bot, client):
    assert await bot.brief_automatic_lines(datetime.now(timezone.utc)) == []


async def test_a_long_description_is_cut(bot, client):
    await file(client, description="x" * 2000)
    fake = FakeBot()
    await bot.approval_notify_once(fake, bot.ApprovalWatch())
    assert "x" * 599 + "…" in fake.sent[0][1] and "x" * 601 not in fake.sent[0][1]
