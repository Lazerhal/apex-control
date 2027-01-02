"""Approval requests, levels and the pause switch: /api/approvals and /api/control."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from src import approval_rules as rules
from tests.conftest import INTERNAL_KEY, OWNER_BOT_KEY, USERNAME

URL = "/api/approvals"
BOT = {"X-Bot-Auth": INTERNAL_KEY}
# Austin passing on Hunter's message: its own key, and TELEGRAM_OWNER_CHAT_ID from conftest
OWNER_BOT = {"X-Bot-Auth": OWNER_BOT_KEY, "X-Telegram-User": "1"}
# A type at each level, from the master plan's table
L1, L2, L3, L4 = "oracle.finding", "test.thing", "machine.shutdown", "scribe.doc_fix"


async def file(client, kind=L2, **extra):
    body = {"type": kind, "title": "Do the thing",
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


@pytest.fixture
def told(monkeypatch):
    """What Austin tells Hunter about levels."""
    from src import approvals
    messages = []

    async def tell(text):
        messages.append(text)
        return True
    monkeypatch.setattr(approvals, "tell_owner", tell)
    return messages


# ── Levels ────────────────────────────────────────────────────────

@pytest.mark.parametrize("kind, level", [
    ("scribe.doc_fix", "L4"), ("scribe.scope_change", "L2"), ("hermes.memo_to_item", "L4"),
    ("oracle.finding", "L1"), ("oracle.park_project", "L3"), ("idea.score", "L4"),
    ("idea.to_spec", "L2"), ("idea.scaffold", "L3"), ("forge.code_change", "L2"),
    ("deploy.apx", "L3"), ("sentinel.restart", "L4"), ("machine.shutdown", "L3"),
    ("machine.ups_shutdown", "L4"), ("money.subscription_cancel", "L1"),
    ("outreach.email", "L2"), ("core.backup", "L4"), ("core.restore", "L3"),
    ("core.db_change", "L2"), ("secrets.rotate", "L1"),
    ("forge.code_change.docs", "L2"),  # a sub-type takes its parent's level
    ("test.unknown", "L2"), ("sentinel", "L2"),  # unknown: waits for an OK
])
def test_table_level(kind, level):
    assert rules.table_level(kind) == level


@pytest.mark.parametrize("base, asked, paused, level", [
    ("L4", None, False, "L4"), ("L4", None, True, "L2"), ("L4", "L3", False, "L3"),
    ("L2", "L4", False, "L2"),  # asking never gives less of Hunter
    ("L3", "L2", False, "L3"),  # an L2 asks less than an L3: the confirm code stays
    ("L2", "L3", False, "L3"), ("L3", "L1", False, "L1"), ("L3", None, True, "L3"),
])
def test_level_for(base, asked, paused, level):
    assert rules.level_for(base, asked, paused=paused) == level


def test_lists_hold_together():
    assert set(rules.ACTION_LEVELS.values()) <= set(rules.LEVELS)
    assert set(rules.LEVEL_NAMES) == set(rules.LEVELS)
    assert rules.OPEN | rules.FINISHED == set(rules.STATUSES)
    assert not rules.OPEN & rules.FINISHED
    # One level back, but never from L3 to L2, which would drop the confirm code
    assert [rules.down(level) for level in rules.LEVELS] == ["L1", "L1", "L1", "L3"]
    assert (rules.up("L1"), rules.up("L3"), rules.up("L4")) == ("L2", "L4", "L4")
    assert set(rules.DEMANDS) == set(rules.LEVELS)
    assert not set(rules.NEVER) & set(rules.ACTION_LEVELS)


@pytest.mark.parametrize("kind", ["money.trade", "money.trade.crypto", "git.push_main",
                                  "forge.merge", "outside_model.private", "secrets.use_missing"])
async def test_never_at_any_level(client, db, kind):
    res = await client.post(URL, json={"type": kind, "title": "t", "description": "d",
                                       "requested_by": "x", "max_level": "L1"})
    assert res.status_code == 422 and "Never done at any level" in res.json()["detail"]
    assert await db.fetchval("select count(*) from approval_requests") == 0


# ── Filing ────────────────────────────────────────────────────────

async def test_file_an_l2_request(client, db):
    req = await file(client, proposed_action={"do": "x"})
    assert (req["status"], req["level"], req["key"], req["requested_by"]) == (
        "pending", "L2", f"A-{req['number']}", "sentinel")
    assert req["proposed_action"] == {"do": "x"} and req["decided_by"] is None
    assert req["apex_may_act"] is False and req["outcome"] is None
    assert "confirm_code" not in req and "confirm_code_hash" not in req
    (event,) = await core_events(db)
    assert event["kind"] == "approval.requested" and event["payload"]["key"] == req["key"]
    assert event["payload"]["level"] == "L2"
    assert "Do the thing" not in str(event) and "Why it matters" not in str(event)


async def test_l4_is_approved_at_once_and_logged(client, db):
    req = await file(client, L4, undo="git revert the commit")
    assert (req["status"], req["level"], req["decided_by"]) == ("approved", "L4", "auto")
    assert req["apex_may_act"] is True and req["undo"] == "git revert the commit"
    assert [e["kind"] for e in await core_events(db)] == ["approval.requested", "approval.approved"]


async def test_l4_waits_while_paused(client):
    assert (await client.post("/api/control/pause")).status_code == 200
    req = await file(client, L4)
    assert (req["status"], req["level"]) == ("pending", "L2")


async def test_a_requester_may_ask_for_a_lower_level(client):
    req = await file(client, L4, max_level="L2")
    assert (req["status"], req["level"]) == ("pending", "L2")
    req = await file(client, L2, max_level="L4")
    assert req["level"] == "L2"
    # Not to skip a confirm code: an L3 type asked for at L2 stays L3
    req = await file(client, "deploy.apx", max_level="L2")
    assert req["level"] == "L3"
    assert (await client.post(f"{URL}/{req['key']}/approve")).json()["confirm_code"]


async def test_l1_is_seen_not_carried_out(client):
    req = await file(client, L1)
    assert (req["status"], req["level"]) == ("pending", "L1")
    res = await client.post(f"{URL}/{req['key']}/approve")
    body = res.json()
    assert res.status_code == 200 and body["confirm_code"] is None
    assert (body["status"], body["apex_may_act"]) == ("approved", False)


async def test_bot_may_file(anon):
    res = await anon.post(URL, headers=BOT, json={
        "type": "forge.code_change", "title": "t", "description": "d", "requested_by": "forge"})
    assert res.status_code == 201 and res.json()["status"] == "pending"


async def test_anonymous_is_refused(anon):
    assert (await anon.get(URL)).status_code == 401
    assert (await anon.post(URL, json={})).status_code == 401
    assert (await anon.get(f"{URL}/levels")).status_code == 401
    assert (await anon.post("/api/control/pause")).status_code == 401


@pytest.mark.parametrize("change", [
    {"type": "Not A Type"}, {"type": "x..y"}, {"risk_level": "low"}, {"title": "  "},
    {"description": ""}, {"requested_by": " "}, {"max_level": "L5"}, {"min_tier": "auto"},
    {"expires_in_minutes": 0}, {"unknown": 1}, {"title": "x" * 201}, {"undo": "x" * 501},
])
async def test_bad_requests_are_refused(client, change):
    body = {"type": "test.x", "title": "t", "description": "d",
            "requested_by": "sentinel", **change}
    assert (await client.post(URL, json=body)).status_code == 422


async def test_project_by_key(client, project, db):
    await client.patch(f"/api/projects/{project['id']}", json={"key": "DEM"})
    req = await file(client, project="dem")
    assert (req["project_key"], req["project_id"]) == ("DEM", project["id"])
    res = await client.post(URL, json={"type": "t", "title": "t",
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
    assert body["confirm_code"] is None and body["responded_at"] and body["apex_may_act"] is True
    again = await client.post(f"{URL}/{req['id']}/approve")
    assert again.status_code == 409


async def test_owner_approves_from_telegram(client, anon):
    req = await file(client)
    res = await anon.post(f"{URL}/{req['number']}/approve", headers=OWNER_BOT)
    assert res.status_code == 200 and res.json()["decided_by"] == "telegram"


@pytest.mark.parametrize("headers", [BOT, {**BOT, "X-Telegram-User": "2"},
                                     {**BOT, "X-Telegram-User": ""},
                                     # the shared key with the owner's id is no longer enough
                                     {**BOT, "X-Telegram-User": "1"},
                                     # nor Austin's own key for someone else's message
                                     {**OWNER_BOT, "X-Telegram-User": "2"},
                                     {"X-Bot-Auth": OWNER_BOT_KEY}])
async def test_only_the_owner_decides_through_the_bot(client, anon, headers):
    req = await file(client)
    for step in ("approve", "reject"):
        res = await anon.post(f"{URL}/{req['key']}/{step}", headers=headers)
        assert res.status_code == 403, step
    assert (await anon.post("/api/control/resume", headers=headers)).status_code == 403
    assert (await client.get(f"{URL}/{req['key']}")).json()["status"] == "pending"


async def owner_only_calls(client, anon, headers):
    """Status codes for every owner-only route, sent with these headers."""
    req, l3, auto = await file(client), await file(client, L3), await file(client, L4)
    return {
        "approve": (await anon.post(f"{URL}/{req['key']}/approve", headers=headers)).status_code,
        "reject": (await anon.post(f"{URL}/{req['key']}/reject", headers=headers)).status_code,
        "confirm": (await anon.post(f"{URL}/{l3['key']}/confirm", headers=headers,
                                    json={"code": "123456"})).status_code,
        "corrected": (await anon.post(f"{URL}/{auto['key']}/outcome", headers=headers,
                                      json={"outcome": "corrected"})).status_code,
        "promote": (await anon.post(f"{URL}/levels/{L2}/promote", headers=headers)).status_code,
        "resume": (await anon.post("/api/control/resume", headers=headers)).status_code,
    }


async def test_the_shared_key_never_carries_an_owner_decision(client, anon):
    """Every owner-only route refuses the shared key, even with the owner's Telegram id."""
    codes = await owner_only_calls(client, anon, {**BOT, "X-Telegram-User": "1"})
    assert codes == dict.fromkeys(codes, 403)
    res = await anon.post("/api/control/resume", headers={**BOT, "X-Telegram-User": "1"})
    assert "APEX_OWNER_BOT_KEY" in res.json()["detail"]


async def test_a_wrong_key_is_not_let_in(client, anon):
    for wrong in (OWNER_BOT_KEY + "x", OWNER_BOT_KEY[:-1], "guess"):
        codes = await owner_only_calls(client, anon, {"X-Bot-Auth": wrong, "X-Telegram-User": "1"})
        assert codes == dict.fromkeys(codes, 401), wrong


async def test_austin_s_own_key_reaches_every_owner_only_route(client, anon):
    codes = await owner_only_calls(client, anon, OWNER_BOT)
    # 403 or 401 would mean the key was refused; the rest is each route's own answer
    assert not {code for code in codes.values() if code in (401, 403)}, codes
    assert codes["approve"] == 200 and codes["resume"] == 200


async def test_austin_s_own_key_also_works_as_the_bot(client, anon):
    """Austin's own key is the bot too, so it is not refused where the shared key works."""
    res = await anon.post("/api/control/pause", headers={"X-Bot-Auth": OWNER_BOT_KEY})
    assert res.status_code == 200 and res.json()["changed_by"] == "apex-telegram-bot"
    req = await file(client)
    res = await anon.post(f"{URL}/{req['key']}/notified", headers={"X-Bot-Auth": OWNER_BOT_KEY},
                          json={"message_id": "7"})
    assert res.status_code == 200
    assert (await anon.get("/api/projects", headers={"X-Bot-Auth": OWNER_BOT_KEY})).status_code == 200


async def test_no_owner_key_set_means_no_owner_decisions_from_telegram(client, anon, monkeypatch):
    from src.config import get_settings
    monkeypatch.setattr(get_settings(), "apex_owner_bot_key", "")
    codes = await owner_only_calls(client, anon, OWNER_BOT)
    assert codes == dict.fromkeys(codes, 401)
    # the shared key still works as the bot, and the dashboard owner still decides
    assert (await anon.get(URL, headers=BOT)).status_code == 200
    req = await file(client)
    assert (await client.post(f"{URL}/{req['key']}/approve")).status_code == 200


async def test_other_dashboard_users_cannot_decide(client, stranger):
    req = await file(client, L3)
    for step in ("approve", "reject"):
        assert (await stranger.post(f"{URL}/{req['key']}/{step}")).status_code == 403
    assert (await stranger.post(f"{URL}/{req['key']}/confirm", json={"code": "1"})).status_code == 403
    assert (await stranger.post("/api/control/resume")).status_code == 403
    assert (await stranger.post(f"{URL}/levels/{L4}/promote")).status_code == 403
    # Nor move a type's level with an outcome
    auto = await file(client, L4)
    for outcome in ("ok", "failed"):
        res = await stranger.post(f"{URL}/{auto['key']}/outcome", json={"outcome": outcome})
        assert res.status_code == 403
    # They may still look, file and pause
    assert (await stranger.get(URL)).status_code == 200
    # but what they file at L4 waits for an OK instead of being approved at once
    res = await stranger.post(URL, json={"type": L4, "title": "t", "description": "d",
                                         "requested_by": "someone"})
    assert res.status_code == 201 and (res.json()["status"], res.json()["level"]) == ("pending", "L2")


async def test_a_notice_is_recorded_once(client, anon):
    req = await file(client)
    path = f"{URL}/{req['key']}/notified"
    assert (await anon.post(path, headers=BOT, json={"message_id": "7"})).status_code == 200
    assert (await anon.post(path, headers=BOT, json={"message_id": "7"})).status_code == 200
    assert (await anon.post(path, headers=BOT, json={"message_id": "8"})).status_code == 409


async def test_an_older_failure_does_not_drop_the_type_again(client, anon, told):
    old, failing = await file(client, L4), await file(client, L4)
    await anon.post(f"{URL}/{failing['key']}/outcome", headers=BOT, json={"outcome": "failed"})
    await anon.post(f"{URL}/{old['key']}/outcome", headers=BOT, json={"outcome": "failed"})
    assert (await levels(client))[L4]["level"] == "L3"
    assert "stays at L3: its level changed since" in told[1]


async def test_an_empty_owner_id_lets_no_bot_decide(client, anon, monkeypatch):
    from src.config import get_settings
    monkeypatch.setattr(get_settings(), "telegram_owner_chat_id", "")
    req = await file(client)
    res = await anon.post(f"{URL}/{req['key']}/approve", headers={**BOT, "X-Telegram-User": ""})
    assert res.status_code == 403
    res = await anon.post(f"{URL}/{req['key']}/approve", headers={**OWNER_BOT, "X-Telegram-User": ""})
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


# ── The confirm window (L3) ───────────────────────────────────────

async def test_l3_needs_the_code(client, db):
    req = await file(client, L3)
    assert req["level"] == "L3"
    res = await client.post(f"{URL}/{req['key']}/approve")
    body = res.json()
    assert res.status_code == 200 and body["status"] == "awaiting_confirm"
    assert body["apex_may_act"] is False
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
    assert res.json()["apex_may_act"] is True
    kinds = [e["kind"] for e in await core_events(db)]
    assert kinds == ["approval.requested", "approval.awaiting_confirm", "approval.approved"]
    assert code not in str(await core_events(db))


async def test_a_wrong_code_ends_the_confirmation(client):
    req = await file(client, L3)
    code = (await client.post(f"{URL}/{req['key']}/approve")).json()["confirm_code"]
    wrong = "0" * 6 if code != "0" * 6 else "1" * 6
    res = await client.post(f"{URL}/{req['key']}/confirm", json={"code": wrong})
    assert res.status_code == 409 and "Wrong code" in res.json()["detail"]
    assert (await client.get(f"{URL}/{req['key']}")).json()["status"] == "pending"
    # The right code no longer works either: approving again gives a new one
    assert (await client.post(f"{URL}/{req['key']}/confirm", json={"code": code})).status_code == 409


async def test_a_late_code_does_not_approve(client, db):
    req = await file(client, L3)
    code = (await client.post(f"{URL}/{req['key']}/approve")).json()["confirm_code"]
    await db.execute("update approval_requests set confirm_expires_at = now() - interval '1 second'")
    res = await client.post(f"{URL}/{req['key']}/confirm", json={"code": code})
    assert res.status_code == 409
    shown = (await client.get(f"{URL}/{req['key']}")).json()
    assert (shown["status"], shown["confirm_expires_at"]) == ("pending", None)


async def test_a_lapsed_window_is_seen_on_reading(client, db):
    req = await file(client, L3)
    await client.post(f"{URL}/{req['key']}/approve")
    await db.execute("update approval_requests set confirm_expires_at = now() - interval '1 second'")
    assert (await client.get(f"{URL}/{req['key']}")).json()["status"] == "pending"
    assert "approval.confirm_lapsed" in [e["kind"] for e in await core_events(db)]


async def test_confirm_where_it_was_approved(client, anon):
    req = await file(client, L3)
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
    req = await file(client, L3)
    code = (await client.post(f"{URL}/{req['key']}/approve")).json()["confirm_code"]
    assert (await client.post(f"{URL}/{req['key']}/reject")).json()["status"] == "rejected"
    assert (await client.post(f"{URL}/{req['key']}/confirm", json={"code": code})).status_code == 409


# ── Outcomes: moving between levels ───────────────────────────────

async def levels(client) -> dict:
    return {row["type"]: row for row in (await client.get(f"{URL}/levels")).json()}


async def test_levels_list_the_master_plan_table(client):
    rows = await levels(client)
    assert rows[L4]["level"] == rows[L4]["table_level"] == "L4"
    assert rows["money"]["fixed"] is True and rows[L4]["fixed"] is False
    assert rows[L4]["promote_after"] == rules.PROMOTE_AFTER and rows[L4]["clean_runs"] == 0
    assert not any(kind.startswith("test.") for kind in rows)


async def test_a_failure_drops_the_type_back_one_level(client, anon, db, told):
    req = await file(client, L4)
    res = await anon.post(f"{URL}/{req['key']}/outcome", headers=BOT, json={"outcome": "failed"})
    assert res.status_code == 200 and res.json()["outcome"] == "failed"
    assert (await levels(client))[L4]["level"] == "L3"
    assert told == [f"{req['key']} ({L4}) failed: {L4} drops back from L4 to L3 (Confirm, then execute)."]
    # The next request of that type waits for the confirm window
    assert (await file(client, L4))["level"] == "L3"
    # An outcome is given once
    again = await anon.post(f"{URL}/{req['key']}/outcome", headers=BOT, json={"outcome": "ok"})
    assert again.status_code == 409
    assert "approval.outcome_failed" in [e["kind"] for e in await core_events(db)]


async def test_hunter_corrects_after_an_ok(client, anon, told):
    req = await file(client, L4)
    await anon.post(f"{URL}/{req['key']}/outcome", headers=BOT, json={"outcome": "ok"})
    assert (await levels(client))[L4]["clean_runs"] == 1
    # Only the owner says it was corrected
    res = await anon.post(f"{URL}/{req['key']}/outcome", headers=BOT, json={"outcome": "corrected"})
    assert res.status_code == 403
    res = await anon.post(f"{URL}/{req['key']}/outcome", headers=OWNER_BOT, json={"outcome": "corrected"})
    assert res.status_code == 200
    row = (await levels(client))[L4]
    assert (row["level"], row["clean_runs"]) == ("L3", 0) and "corrected" in told[0]


async def test_a_correction_may_follow_a_failure_without_a_second_drop(client, anon, told):
    req = await file(client, L4)
    await anon.post(f"{URL}/{req['key']}/outcome", headers=BOT, json={"outcome": "failed"})
    res = await anon.post(f"{URL}/{req['key']}/outcome", headers=OWNER_BOT, json={"outcome": "corrected"})
    assert res.status_code == 200 and res.json()["outcome"] == "corrected"
    assert (await levels(client))[L4]["level"] == "L3" and len(told) == 1
    # And nothing after a correction
    res = await anon.post(f"{URL}/{req['key']}/outcome", headers=OWNER_BOT, json={"outcome": "corrected"})
    assert res.status_code == 409


async def test_an_l3_failure_drops_to_l1_not_l2(client, anon, db, told):
    kind = "core.restore"  # L3
    await db.execute("insert into action_levels (type, level, clean_runs) values ($1, 'L3', 0)", kind)
    req = await file(client, kind)
    code = (await client.post(f"{URL}/{req['key']}/approve")).json()["confirm_code"]
    await client.post(f"{URL}/{req['key']}/confirm", json={"code": code})
    await anon.post(f"{URL}/{req['key']}/outcome", headers=BOT, json={"outcome": "failed"})
    assert (await levels(client))[kind]["level"] == "L1"
    assert "drops back from L3 to L1 (Suggest)" in told[0]


async def test_the_lowest_level_stays(client, anon, told):
    # Two filed at L2; the first failure drops the type to L1, the second finds it there
    first, second = await file(client, "outreach"), await file(client, "outreach")
    for req in (first, second):
        await client.post(f"{URL}/{req['key']}/approve")
    for req in (first, second):
        await anon.post(f"{URL}/{req['key']}/outcome", headers=BOT, json={"outcome": "failed"})
    assert (await levels(client))["outreach"]["level"] == "L1" and "lowest level" in told[1]


async def test_a_suggestion_has_no_outcome(client):
    req = await file(client, L1)
    await client.post(f"{URL}/{req['key']}/approve")
    res = await client.post(f"{URL}/{req['key']}/outcome", json={"outcome": "ok"})
    assert res.status_code == 409 and "suggestion" in res.json()["detail"]


async def test_only_runs_at_the_current_level_count(client, anon):
    # Filed lower than the type's level: says nothing about L4
    low = await file(client, L4, max_level="L2")
    await client.post(f"{URL}/{low['key']}/approve")
    await anon.post(f"{URL}/{low['key']}/outcome", headers=BOT, json={"outcome": "ok"})
    assert (await levels(client))[L4]["clean_runs"] == 0
    # Filed before a drop: says nothing about the level after it
    old, failing = await file(client, L4), await file(client, L4)
    await anon.post(f"{URL}/{failing['key']}/outcome", headers=BOT, json={"outcome": "failed"})
    res = await anon.post(f"{URL}/{old['key']}/outcome", headers=BOT, json={"outcome": "ok"})
    assert res.status_code == 200 and res.json()["outcome"] == "ok"
    assert (await levels(client))[L4]["clean_runs"] == 0


async def test_a_sub_type_shares_its_parents_record(client, anon):
    req = await file(client, L4)
    await anon.post(f"{URL}/{req['key']}/outcome", headers=BOT, json={"outcome": "failed"})
    # A new name does not get the table's L4 back
    assert (await file(client, f"{L4}.retry"))["level"] == "L3"
    sub = await file(client, f"{L4}.again")
    code = (await client.post(f"{URL}/{sub['key']}/approve")).json()["confirm_code"]
    await client.post(f"{URL}/{sub['key']}/confirm", json={"code": code})
    await anon.post(f"{URL}/{sub['key']}/outcome", headers=BOT, json={"outcome": "ok"})
    rows = await levels(client)
    assert rows[L4]["clean_runs"] == 1 and f"{L4}.again" not in rows


async def test_a_parent_outside_the_table_does_not_set_a_named_type(client, db):
    # A record for "core" (not in the table) says nothing about core.restore (L3)
    await db.execute("insert into action_levels (type, level, clean_runs) values ('core', 'L2', 0)")
    assert (await file(client, "core.restore"))["level"] == "L3"
    await db.execute("insert into action_levels (type, level, clean_runs) values ('oracle', 'L4', 0)")
    assert (await file(client, "oracle.finding"))["level"] == "L1"


async def test_filing_stores_the_record_it_holds(client, db):
    await file(client, L4)
    assert await db.fetchval("select level from action_levels where type = $1", L4) == "L4"
    # Sub-types are kept under their table entry
    await file(client, f"{L4}.more")
    assert await db.fetchval("select count(*) from action_levels where type like $1", f"{L4}%") == 1


async def test_hunter_moves_a_type_up_from_l1(client, anon, db):
    kind = "core.restore"  # L3 in the table
    await db.execute("insert into action_levels (type, level, clean_runs) values ($1, 'L1', 0)", kind)
    res = await anon.post(f"{URL}/levels/{kind}/promote", headers=OWNER_BOT)
    # No record is possible at L1; back to L3 with its confirm code, never L2
    assert res.status_code == 200 and res.json()["level"] == "L3"
    kind = "outreach"  # fixed: never moves up
    assert (await client.post(f"{URL}/levels/{kind}/promote")).status_code == 409
    kind = "scribe.scope_change"  # L2
    await db.execute("insert into action_levels (type, level, clean_runs) values ($1, 'L1', 0)", kind)
    assert (await client.post(f"{URL}/levels/{kind}/promote")).json()["level"] == "L2"


async def test_a_deadline_passed_since_the_sweep_is_checked_under_the_lock(client, db, monkeypatch):
    from src import approvals as service
    req = await file(client, L3, expires_in_minutes=5)
    code = (await client.post(f"{URL}/{req['key']}/approve")).json()["confirm_code"]
    await db.execute("update approval_requests set expires_at = now() - interval '1 second'")

    async def no_sweep(db):
        return None
    monkeypatch.setattr(service, "expire_due", no_sweep)  # the deadline passes after the sweep
    res = await client.post(f"{URL}/{req['key']}/confirm", json={"code": code})
    assert res.status_code == 409 and "expired" in res.json()["detail"]
    assert (await client.get(f"{URL}/{req['key']}")).json()["status"] == "expired"


async def test_a_type_outside_the_table_cannot_be_promoted(client, db):
    await db.execute("insert into action_levels (type, level, clean_runs) values ('custom.thing', 'L2', 50)")
    res = await client.post(f"{URL}/levels/custom.thing/promote")
    assert res.status_code == 409 and "not in the master plan's table" in res.json()["detail"]


async def test_a_type_outside_the_table_dropped_to_l1_goes_back_to_the_default_only(client, db):
    await db.execute("insert into action_levels (type, level, clean_runs) values ('custom.thing', 'L1', 0)")
    res = await client.post(f"{URL}/levels/custom.thing/promote")
    assert res.status_code == 200, res.text
    assert await db.fetchval("select level from action_levels where type = 'custom.thing'") == "L2"
    res = await client.post(f"{URL}/levels/custom.thing/promote")
    assert res.status_code == 409 and "not in the master plan's table" in res.json()["detail"]


async def test_only_approved_requests_have_an_outcome(client):
    req = await file(client)
    res = await client.post(f"{URL}/{req['key']}/outcome", json={"outcome": "ok"})
    assert res.status_code == 409


async def test_moving_up_needs_a_clean_record_and_hunter(client, anon, db, told):
    kind = "scribe.scope_change"  # L2
    for _ in range(rules.PROMOTE_AFTER - 1):
        req = await file(client, kind)
        await client.post(f"{URL}/{req['key']}/approve")
        await anon.post(f"{URL}/{req['key']}/outcome", headers=BOT, json={"outcome": "ok"})
    res = await anon.post(f"{URL}/levels/{kind}/promote", headers=OWNER_BOT)
    assert res.status_code == 409 and f"after {rules.PROMOTE_AFTER}" in res.json()["detail"]
    assert told == []
    req = await file(client, kind)
    await client.post(f"{URL}/{req['key']}/approve")
    await anon.post(f"{URL}/{req['key']}/outcome", headers=BOT, json={"outcome": "ok"})
    assert told == [f"{kind} has {rules.PROMOTE_AFTER} clean runs in a row at L2. To let it move "
                    f"up to L3 (Confirm, then execute): /promote {kind}"]
    # Not by the bot on its own
    assert (await anon.post(f"{URL}/levels/{kind}/promote", headers=BOT)).status_code == 403
    res = await anon.post(f"{URL}/levels/{kind}/promote", headers=OWNER_BOT)
    assert res.status_code == 200, res.text
    assert (res.json()["level"], res.json()["clean_runs"], res.json()["changed_by"]) == ("L3", 0, "telegram")
    assert (await file(client, kind))["level"] == "L3"


@pytest.mark.parametrize("kind,why", [
    ("money", "does not let it move up"), ("secrets.rotate", "does not let it move up"),
    ("deploy.apx", "does not let it move up"), ("outreach.email", "does not let it move up"),
    # Shutdown and restart come back from L1 only, to L3: never past their table level
    ("machine.shutdown", "never higher"), ("machine.reboot", "never higher")])
async def test_fixed_types_never_move_up(client, db, kind, why):
    await db.execute("insert into action_levels (type, level, clean_runs) values ($1, $2, 50)",
                     kind, rules.table_level(kind))
    res = await client.post(f"{URL}/levels/{kind}/promote")
    assert res.status_code == 409 and why in res.json()["detail"]
    assert await db.fetchval("select level from action_levels where type = $1", kind) \
        == rules.table_level(kind)


@pytest.mark.parametrize("kind", ["money", "deploy.apx"])
async def test_other_fixed_types_stay_at_l1_after_a_failure(client, db, kind):
    await db.execute("insert into action_levels (type, level) values ($1, 'L1')", kind)
    res = await client.post(f"{URL}/levels/{kind}/promote")
    assert res.status_code == 409 and "does not let it move up" in res.json()["detail"]
    assert await db.fetchval("select level from action_levels where type = $1", kind) == "L1"


async def test_never_types_cannot_be_promoted(client):
    assert (await client.post(f"{URL}/levels/forge.merge/promote")).status_code == 409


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
    second = await file(client, L3)
    auto = await file(client, L4)
    keys = [r["key"] for r in (await client.get(URL)).json()]
    assert keys == [first["key"], second["key"], auto["key"], done["key"]]
    open_keys = [r["key"] for r in (await client.get(f"{URL}?status=open")).json()]
    assert open_keys == [first["key"], second["key"]]
    rejected = (await client.get(f"{URL}?status=rejected")).json()
    assert [r["key"] for r in rejected] == [done["key"]]
    assert (await client.get(f"{URL}?status=nope")).status_code == 422
    assert len((await client.get(f"{URL}?limit=1")).json()) == 1


async def test_list_the_automatic_ones_of_a_day(client, db):
    old = await file(client, L4)
    await db.execute("update approval_requests set created_at = now() - interval '2 days' "
                     "where id = $1::uuid", old["id"])
    new = await file(client, L4)
    await file(client)
    since = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    found = (await client.get(URL, params={"level": "L4", "status": "approved", "since": since})).json()
    assert [r["key"] for r in found] == [new["key"]]
    assert (await client.get(URL, params={"since": "2026-12-21T00:00:00"})).status_code == 422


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
