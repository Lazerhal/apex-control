"""Austin's /approvals, /approve, /reject, /confirm, /pause and /resume, and approval notices."""
import re
from types import SimpleNamespace

import httpx
import pytest

from tests.test_approvals import file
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


async def test_high_risk_needs_confirm_within_the_window(bot, client):
    req = await file(client, risk="high")
    reply = await send(bot, f"/approve {req['key']}")
    assert "high risk" in reply and "within 60 seconds" in reply
    code = code_in(reply)
    assert (await client.get(f"/api/approvals/{req['key']}")).json()["status"] == "awaiting_confirm"
    wrong = "000000" if code != "000000" else "111111"
    assert "Wrong code" in await send(bot, f"/confirm {req['key']} {wrong}")
    code = code_in(await send(bot, f"/approve {req['key']}"))
    assert await send(bot, f"/confirm {req['key']} {code}") == f"{req['key']} approved: Do the thing"
    shown = (await client.get(f"/api/approvals/{req['key']}")).json()
    assert (shown["status"], shown["decided_by"]) == ("approved", "telegram")


async def test_a_code_from_telegram_does_not_work_on_the_dashboard(bot, client):
    req = await file(client, risk="high")
    code = code_in(await send(bot, f"/approve {req['key']}"))
    res = await client.post(f"/api/approvals/{req['key']}/confirm", json={"code": code})
    assert res.status_code == 409


@pytest.mark.parametrize("text", ["/approve", "/approve nonsense", "/reject", "/reject x1",
                                  "/confirm", "/confirm A-1", "/confirm A-1 abc"])
async def test_usage(bot, text):
    assert "Usage" in await send(bot, text)


async def test_unknown_request(bot):
    assert "Could not approve A-99 (404)" in await send(bot, "/approve A-99")


@pytest.mark.parametrize("text", ["/approve {key}", "/reject {key}", "/confirm {key} 123456",
                                  "/pause", "/resume"])
async def test_edited_messages_decide_nothing(bot, client, text):
    req = await file(client, risk="high")
    reply = await send(bot, text.format(key=req["key"]), edited=True)
    assert "Edited messages are not acted on" in reply
    assert (await client.get(f"/api/approvals/{req['key']}")).json()["status"] == "pending"
    assert (await client.get("/api/control")).json()["paused"] is False


@pytest.mark.parametrize("user, chat, chat_type", [(2, 2, "private"), (1, 5, "group"),
                                                   (2, 1, "private")])
async def test_only_the_owner_in_private(bot, client, user, chat, chat_type):
    req = await file(client)
    for text in (f"/approve {req['key']}", f"/reject {req['key']}", "/pause", "/resume",
                 "/approvals"):
        assert await stranger_sends(bot, text, user, chat, chat_type) == []
    assert (await client.get(f"/api/approvals/{req['key']}")).json()["status"] == "pending"
    assert (await client.get("/api/control")).json()["paused"] is False


async def test_approvals_lists_what_waits(bot, client):
    assert await send(bot, "/approvals") == "Nothing is waiting for approval."
    first = await file(client)
    second = await file(client, risk="high", title="Shut it down")
    await file(client, risk="low")  # approved automatically, not waiting
    reply = await send(bot, "/approvals")
    assert reply.startswith("Waiting for you (2):")
    assert f"{first['key']} [medium risk] Do the thing — from sentinel" in reply
    assert f"{second['key']} [high risk] Shut it down" in reply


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
    high = await file(client, risk="high", expires_in_minutes=30)
    await file(client, risk="low")  # nothing to decide
    fake, watch = FakeBot(), bot.ApprovalWatch()
    await bot.approval_notify_once(fake, watch)
    assert [chat for chat, _ in fake.sent] == [bot.OWNER_ID, bot.OWNER_ID]
    one, two = (text for _, text in fake.sent)
    assert one.startswith(f"Approval needed: {first['key']} (medium risk)\nDo the thing\nFrom sentinel")
    assert "Line one\nLine two" in one and f"/approve {first['key']}" in one
    assert "/confirm within 60 seconds" in two and "Expires" in two
    await bot.approval_notify_once(fake, bot.ApprovalWatch())  # as after a restart
    assert len(fake.sent) == 2
    assert (await client.get(f"/api/approvals/{high['key']}")).json()["telegram_message_id"] == "2"


async def test_a_notice_that_fails_is_tried_again_then_given_up(bot, client, monkeypatch):
    req = await file(client)
    monkeypatch.setattr(bot, "MAX_NOTIFY_ATTEMPTS", 2)
    fake, watch = FakeBot(fail=5), bot.ApprovalWatch()
    await bot.approval_notify_once(fake, watch)
    assert (await client.get(f"/api/approvals/{req['key']}")).json()["telegram_message_id"] is None
    await bot.approval_notify_once(fake, watch)
    shown = (await client.get(f"/api/approvals/{req['key']}")).json()
    assert shown["telegram_message_id"] == "not-sent" and fake.sent == []


async def test_a_long_description_is_cut(bot, client):
    await file(client, description="x" * 2000)
    fake = FakeBot()
    await bot.approval_notify_once(fake, bot.ApprovalWatch())
    assert "x" * 599 + "…" in fake.sent[0][1] and "x" * 601 not in fake.sent[0][1]
