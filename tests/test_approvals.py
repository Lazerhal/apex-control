"""Approval requests and the pause switch: /api/approvals and /api/control."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from src import approval_rules as rules
from tests.conftest import INTERNAL_KEY, USERNAME

URL = "/api/approvals"
BOT = {"X-Bot-Auth": INTERNAL_KEY}
OWNER_BOT = {**BOT, "X-Telegram-User": "1"}  # TELEGRAM_OWNER_CHAT_ID in conftest


async def file(client, risk="medium", kind="test.thing", **extra):
    body = {"type": kind, "risk_level": risk, "title": "Do the thing",
            "description": "Why it matters", "requested_by": "sentinel", **extra}
    res = await client.post(URL, json=body)
    assert res.status_code == 201, res.text
    return res.json()


async def core_events(db):
    found = await db.fetch("select * from events where module = 'core' "
                           "and kind like 'approval.%' order by seq")
    return [{**dict(r), "payload": json.loads(r["payload"])} for r in found]


@pytest.fixture
async def stranger(app):
    """Signed in to the dashboard, but not as the owner."""
    import httpx
    from src.auth import create_access_token
    token = create_access_token({"sub": "someone-else", "type": "dashboard"})
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="https://test",
                                 headers={"Authorization": f"Bearer {token}"}) as c:
        yield c


# ── Tiers ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("risk, kind, asked, paused, tier", [
    ("low", "test.x", None, False, "auto"),
    ("low", "test.x", None, True, "approve"),
    ("medium", "test.x", None, False, "approve"),
    ("high", "test.x", None, False, "confirm"),
    ("low", "test.x", "confirm", False, "confirm"),
    ("high", "test.x", "auto", False, "confirm"),  # asking never lowers it
    ("low", "outreach.email", None, False, "approve"),
    ("low", "deploy.apx", None, False, "approve"),
    ("low", "money.pay", None, False, "confirm"),
    ("medium", "machine.shutdown", None, False, "confirm"),
    ("low", "machine.mode", None, False, "approve"),
    ("low", "secrets.rotate", None, False, "confirm"),
])
def test_tier_for(risk, kind, asked, paused, tier):
    assert rules.tier_for(risk, kind, asked, paused=paused) == tier


def test_lists_match_risk_tiers():
    assert set(rules.RISK_TIER) == set(rules.RISK_LEVELS)
    assert set(rules.RISK_TIER.values()) <= set(rules.TIERS)
    assert rules.OPEN | rules.FINISHED == set(rules.STATUSES)
    assert not rules.OPEN & rules.FINISHED


# ── Filing ────────────────────────────────────────────────────────

async def test_file_a_medium_request(client, db):
    req = await file(client, proposed_action={"do": "x"})
    assert (req["status"], req["tier"], req["key"], req["requested_by"]) == (
        "pending", "approve", f"A-{req['number']}", "sentinel")
    assert req["proposed_action"] == {"do": "x"} and req["decided_by"] is None
    assert "confirm_code" not in req and "confirm_code_hash" not in req
    (event,) = await core_events(db)
    assert event["kind"] == "approval.requested" and event["payload"]["key"] == req["key"]
    assert "Do the thing" not in str(event) and "Why it matters" not in str(event)


async def test_low_risk_is_approved_at_once_and_logged(client, db):
    req = await file(client, risk="low")
    assert (req["status"], req["tier"], req["decided_by"]) == ("approved", "auto", "auto")
    assert [e["kind"] for e in await core_events(db)] == ["approval.requested", "approval.approved"]


async def test_low_risk_waits_while_paused(client):
    assert (await client.post("/api/control/pause")).status_code == 200
    req = await file(client, risk="low")
    assert (req["status"], req["tier"]) == ("pending", "approve")


async def test_bot_may_file(anon):
    res = await anon.post(URL, headers=BOT, json={
        "type": "forge.retry", "risk_level": "medium", "title": "t", "description": "d",
        "requested_by": "forge"})
    assert res.status_code == 201 and res.json()["status"] == "pending"


async def test_anonymous_is_refused(anon):
    assert (await anon.get(URL)).status_code == 401
    assert (await anon.post(URL, json={})).status_code == 401
    assert (await anon.post("/api/control/pause")).status_code == 401


@pytest.mark.parametrize("change", [
    {"type": "Not A Type"}, {"type": "x..y"}, {"risk_level": "extreme"}, {"title": "  "},
    {"description": ""}, {"requested_by": " "}, {"min_tier": "never"},
    {"expires_in_minutes": 0}, {"unknown": 1}, {"title": "x" * 201},
])
async def test_bad_requests_are_refused(client, change):
    body = {"type": "test.x", "risk_level": "medium", "title": "t", "description": "d",
            "requested_by": "sentinel", **change}
    assert (await client.post(URL, json=body)).status_code == 422


async def test_project_by_key(client, project, db):
    await client.patch(f"/api/projects/{project['id']}", json={"key": "DEM"})
    req = await file(client, project="dem")
    assert (req["project_key"], req["project_id"]) == ("DEM", project["id"])
    res = await client.post(URL, json={"type": "t", "risk_level": "low", "title": "t",
                                       "description": "d", "requested_by": "x", "project": "ZZZ"})
    assert res.status_code == 404


# ── Deciding ──────────────────────────────────────────────────────

async def test_owner_approves_from_the_dashboard(client, db):
    req = await file(client)
    res = await client.post(f"{URL}/{req['key']}/approve", json={"note": "fine"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert (body["status"], body["decided_by"], body["response_note"]) == (
        "approved", f"dashboard:{USERNAME}", "fine")
    assert body["confirm_code"] is None and body["responded_at"]
    again = await client.post(f"{URL}/{req['id']}/approve")
    assert again.status_code == 409


async def test_owner_approves_from_telegram(client, anon):
    req = await file(client)
    res = await anon.post(f"{URL}/{req['number']}/approve", headers=OWNER_BOT)
    assert res.status_code == 200 and res.json()["decided_by"] == "telegram"


@pytest.mark.parametrize("headers", [BOT, {**BOT, "X-Telegram-User": "2"},
                                     {**BOT, "X-Telegram-User": ""}])
async def test_only_the_owner_decides_through_the_bot(client, anon, headers):
    req = await file(client)
    for step in ("approve", "reject"):
        res = await anon.post(f"{URL}/{req['key']}/{step}", headers=headers)
        assert res.status_code == 403, step
    assert (await anon.post("/api/control/resume", headers=headers)).status_code == 403
    assert (await client.get(f"{URL}/{req['key']}")).json()["status"] == "pending"


async def test_other_dashboard_users_cannot_decide(client, stranger):
    req = await file(client, risk="high")
    for step in ("approve", "reject"):
        assert (await stranger.post(f"{URL}/{req['key']}/{step}")).status_code == 403
    assert (await stranger.post(f"{URL}/{req['key']}/confirm", json={"code": "1"})).status_code == 403
    assert (await stranger.post("/api/control/resume")).status_code == 403
    # They may still look, file and pause
    assert (await stranger.get(URL)).status_code == 200


async def test_an_empty_owner_id_lets_no_bot_decide(client, anon, monkeypatch):
    from src.config import get_settings
    monkeypatch.setattr(get_settings(), "telegram_owner_chat_id", "")
    req = await file(client)
    res = await anon.post(f"{URL}/{req['key']}/approve", headers={**BOT, "X-Telegram-User": ""})
    assert res.status_code == 403


async def test_reject(client, db):
    req = await file(client)
    res = await client.post(f"{URL}/{req['key']}/reject", json={"note": "not now"})
    assert res.status_code == 200
    assert (res.json()["status"], res.json()["response_note"]) == ("rejected", "not now")
    assert (await client.post(f"{URL}/{req['key']}/approve")).status_code == 409
    assert (await client.post(f"{URL}/{req['key']}/reject")).status_code == 409


async def test_cancel_by_the_requester(client, anon):
    req = await file(client)
    res = await anon.post(f"{URL}/{req['key']}/cancel", headers=BOT)
    assert res.status_code == 200
    assert (res.json()["status"], res.json()["decided_by"]) == ("cancelled", "apex-telegram-bot")
    assert (await client.post(f"{URL}/{req['key']}/approve")).status_code == 409


async def test_unknown_refs_are_404(client):
    for ref in ("A-999", "999", "not-a-ref", "00000000-0000-0000-0000-000000000000"):
        assert (await client.get(f"{URL}/{ref}")).status_code == 404
        assert (await client.post(f"{URL}/{ref}/approve")).status_code == 404


# ── The confirm window ────────────────────────────────────────────

async def test_high_risk_needs_the_code(client, db):
    req = await file(client, risk="high")
    assert req["tier"] == "confirm"
    res = await client.post(f"{URL}/{req['key']}/approve")
    body = res.json()
    assert res.status_code == 200 and body["status"] == "awaiting_confirm"
    code = body["confirm_code"]
    assert len(code) == rules.CONFIRM_CODE_DIGITS and code.isdigit()
    left = datetime.fromisoformat(body["confirm_expires_at"]) - datetime.now(timezone.utc)
    assert timedelta(seconds=rules.CONFIRM_SECONDS - 5) < left <= timedelta(seconds=rules.CONFIRM_SECONDS)
    # The code is never shown again or stored as it is
    shown = await client.get(f"{URL}/{req['key']}")
    assert code not in shown.text and "confirm_code" not in shown.json()
    row = await db.fetchrow("select confirm_code_hash from approval_requests where id = $1::uuid",
                            req["id"])
    assert row["confirm_code_hash"] and code not in row["confirm_code_hash"]
    # A second approve does not hand out another code
    assert (await client.post(f"{URL}/{req['key']}/approve")).status_code == 409
    res = await client.post(f"{URL}/{req['key']}/confirm", json={"code": code})
    assert res.status_code == 200, res.text
    assert (res.json()["status"], res.json()["decided_by"]) == ("approved", f"dashboard:{USERNAME}")
    kinds = [e["kind"] for e in await core_events(db)]
    assert kinds == ["approval.requested", "approval.awaiting_confirm", "approval.approved"]
    assert code not in str(await core_events(db))


async def test_a_wrong_code_ends_the_confirmation(client):
    req = await file(client, risk="high")
    code = (await client.post(f"{URL}/{req['key']}/approve")).json()["confirm_code"]
    wrong = "0" * 6 if code != "0" * 6 else "1" * 6
    res = await client.post(f"{URL}/{req['key']}/confirm", json={"code": wrong})
    assert res.status_code == 409 and "Wrong code" in res.json()["detail"]
    assert (await client.get(f"{URL}/{req['key']}")).json()["status"] == "pending"
    # The right code no longer works either: approving again gives a new one
    assert (await client.post(f"{URL}/{req['key']}/confirm", json={"code": code})).status_code == 409


async def test_a_late_code_does_not_approve(client, db):
    req = await file(client, risk="high")
    code = (await client.post(f"{URL}/{req['key']}/approve")).json()["confirm_code"]
    await db.execute("update approval_requests set confirm_expires_at = now() - interval '1 second'")
    res = await client.post(f"{URL}/{req['key']}/confirm", json={"code": code})
    assert res.status_code == 409
    shown = (await client.get(f"{URL}/{req['key']}")).json()
    assert (shown["status"], shown["confirm_expires_at"]) == ("pending", None)


async def test_a_lapsed_window_is_seen_on_reading(client, db):
    req = await file(client, risk="high")
    await client.post(f"{URL}/{req['key']}/approve")
    await db.execute("update approval_requests set confirm_expires_at = now() - interval '1 second'")
    assert (await client.get(f"{URL}/{req['key']}")).json()["status"] == "pending"
    assert "approval.confirm_lapsed" in [e["kind"] for e in await core_events(db)]


async def test_confirm_where_it_was_approved(client, anon):
    req = await file(client, risk="high")
    code = (await anon.post(f"{URL}/{req['key']}/approve", headers=OWNER_BOT)).json()["confirm_code"]
    res = await client.post(f"{URL}/{req['key']}/confirm", json={"code": code})
    assert res.status_code == 409 and "where it was approved" in res.json()["detail"]
    code = (await anon.post(f"{URL}/{req['key']}/approve", headers=OWNER_BOT)).json()["confirm_code"]
    res = await anon.post(f"{URL}/{req['key']}/confirm", headers=OWNER_BOT, json={"code": code})
    assert res.status_code == 200 and res.json()["decided_by"] == "telegram"


async def test_confirm_needs_a_confirmation(client):
    req = await file(client)
    res = await client.post(f"{URL}/{req['key']}/confirm", json={"code": "123456"})
    assert res.status_code == 409


async def test_reject_while_awaiting_confirm(client):
    req = await file(client, risk="high")
    code = (await client.post(f"{URL}/{req['key']}/approve")).json()["confirm_code"]
    assert (await client.post(f"{URL}/{req['key']}/reject")).json()["status"] == "rejected"
    assert (await client.post(f"{URL}/{req['key']}/confirm", json={"code": code})).status_code == 409


# ── Expiry and the list ───────────────────────────────────────────

async def test_expired_requests_cannot_be_approved(client, db):
    req = await file(client, expires_in_minutes=5)
    await db.execute("update approval_requests set expires_at = now() - interval '1 second'")
    assert (await client.post(f"{URL}/{req['key']}/approve")).status_code == 409
    shown = (await client.get(f"{URL}/{req['key']}")).json()
    assert (shown["status"], shown["decided_by"]) == ("expired", "timeout")


async def test_list_shows_waiting_first(client):
    first = await file(client)
    done = await file(client)
    await client.post(f"{URL}/{done['key']}/reject")
    second = await file(client, risk="high")
    auto = await file(client, risk="low")
    keys = [r["key"] for r in (await client.get(URL)).json()]
    assert keys == [first["key"], second["key"], auto["key"], done["key"]]
    open_keys = [r["key"] for r in (await client.get(f"{URL}?status=open")).json()]
    assert open_keys == [first["key"], second["key"]]
    rejected = (await client.get(f"{URL}?status=rejected")).json()
    assert [r["key"] for r in rejected] == [done["key"]]
    assert (await client.get(f"{URL}?status=nope")).status_code == 422
    assert len((await client.get(f"{URL}?limit=1")).json()) == 1


async def test_notified_is_for_the_bot(client, anon):
    req = await file(client)
    assert (await client.post(f"{URL}/{req['key']}/notified", json={"message_id": "5"})).status_code == 403
    res = await anon.post(f"{URL}/{req['key']}/notified", headers=BOT, json={"message_id": "5"})
    assert res.status_code == 200 and res.json()["telegram_message_id"] == "5"


# ── Pause and resume ──────────────────────────────────────────────

async def test_pause_and_resume(client, anon, db):
    state = (await client.get("/api/control")).json()
    assert state["paused"] is False and state["changed_at"] is None
    res = await anon.post("/api/control/pause", headers=OWNER_BOT, json={"reason": "gaming"})
    assert res.status_code == 200
    assert (res.json()["paused"], res.json()["reason"], res.json()["changed_by"], res.json()["changed"]) == (
        True, "gaming", "telegram", True)
    again = (await client.post("/api/control/pause")).json()
    assert again["changed"] is False and again["reason"] == "gaming"
    res = await client.post("/api/control/resume")
    assert (res.json()["paused"], res.json()["changed_by"], res.json()["reason"]) == (
        False, f"dashboard:{USERNAME}", None)
    kinds = [r["kind"] for r in await db.fetch(
        "select kind from events where kind like 'control.%' order by seq")]
    assert kinds == ["control.paused", "control.resumed"]


async def test_any_signed_in_caller_may_pause(stranger, anon):
    assert (await stranger.post("/api/control/pause")).json()["paused"] is True
    assert (await anon.post("/api/control/pause", headers=BOT)).status_code == 200
    # but a bot message from someone else is refused, not taken as the bot's own
    res = await anon.post("/api/control/pause", headers={**BOT, "X-Telegram-User": "2"})
    assert res.status_code == 403


async def test_the_dashboard_proxy_s_empty_json_body_is_accepted(client):
    """The dashboard proxy sends an empty body with a JSON content type for a bare POST."""
    req = await file(client)
    empty = {"content": b"", "headers": {"Content-Type": "application/json"}}
    assert (await client.post(f"{URL}/{req['key']}/approve", **empty)).status_code == 200
    req = await file(client)
    assert (await client.post(f"{URL}/{req['key']}/reject", **empty)).status_code == 200
    assert (await client.post("/api/control/pause", **empty)).status_code == 200
    assert (await client.post("/api/control/resume", **empty)).status_code == 200
