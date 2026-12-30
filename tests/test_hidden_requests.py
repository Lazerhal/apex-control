"""Hiding finished Forge requests: out of the lists, the counts, the Reports page and /weekly, never
deleted, and back with unhide (or when the request is queued again)."""
from types import SimpleNamespace

import pytest

from src.forge_rules import CR_STATUSES, FINISHED
from tests.conftest import INTERNAL_KEY
from tests.test_bot import api, apx, message  # noqa: F401 (fixtures)
from tests.test_change_requests import URL, forge_events, new_cr


async def set_status(db, cr, status):
    await db.execute("update change_requests set status = $1, finished_at = case when $2 then now() end "
                     "where key = $3", status, status in FINISHED, cr["key"])


async def keys(client, query=""):
    res = await client.get(URL + query)
    assert res.status_code == 200, res.text
    return [cr["key"] for cr in res.json()]


@pytest.fixture
async def failed(client, apx, db):  # noqa: F811
    cr = await new_cr(client, text="An early test")
    await set_status(db, cr, "failed")
    return cr


async def test_a_hidden_request_leaves_the_list_and_comes_back(client, failed, db):
    other = await new_cr(client)
    before = await db.fetchrow("select * from change_requests where key = 'APX-1'")
    res = await client.post(f"{URL}/{failed['id']}/hide")
    assert res.status_code == 200 and res.json()["hidden_at"] is not None
    assert await keys(client) == [other["key"]]
    assert await keys(client, "?status=failed") == []
    assert await keys(client, "?ended_since=2020-01-01T00:00:00Z") == []
    assert await keys(client, "?include_hidden=true") == [other["key"], "APX-1"]
    # Still there by its key, and only hidden_at has changed
    assert (await client.get(f"{URL}/APX-1")).json()["status"] == "failed"
    after = await db.fetchrow("select * from change_requests where key = 'APX-1'")
    assert {k for k in dict(after) if after[k] != before[k]} == {"hidden_at"}
    res = await client.post(f"{URL}/apx-1/unhide")
    assert res.status_code == 200 and res.json()["hidden_at"] is None
    assert await keys(client) == [other["key"], "APX-1"]
    assert dict(await db.fetchrow("select * from change_requests where key = 'APX-1'")) == dict(before)


async def test_each_change_is_one_event_and_the_old_events_stay(client, failed, db):
    for action in ("hide", "hide", "unhide", "unhide"):
        assert (await client.post(f"{URL}/APX-1/{action}")).status_code == 200
    events = await forge_events(db)
    assert [e["kind"] for e in events] == [
        "change_request.created", "change_request.hidden", "change_request.unhidden"]
    assert events[1]["payload"] == {"change_request_id": failed["id"], "key": "APX-1"}


@pytest.mark.parametrize("status", CR_STATUSES)
async def test_only_a_request_that_is_over_can_be_hidden(client, apx, db, status):  # noqa: F811
    cr = await new_cr(client)
    await set_status(db, cr, status)
    res = await client.post(f"{URL}/APX-1/hide")
    if status in FINISHED:
        assert res.status_code == 200 and await keys(client) == []
    else:
        assert res.status_code == 409 and f"APX-1 is {status}" in res.json()["detail"]
        assert await keys(client) == ["APX-1"]


async def test_a_hidden_request_queued_again_shows_again(client, failed):
    await client.post(f"{URL}/APX-1/hide")
    res = await client.patch(f"{URL}/APX-1", json={"status": "queued"})
    assert res.status_code == 200 and res.json()["hidden_at"] is None
    assert await keys(client) == ["APX-1"]


async def test_reports_and_weekly_leave_it_out(client, failed, db):
    merged = await new_cr(client)
    await set_status(db, merged, "merged")

    async def seen():
        report = (await client.get("/api/reports?period=week")).json()
        [project] = (await client.get("/api/weekly")).json()["projects"] or [None]
        week = project and tuple(project[f"changes_{k}"] for k in ("opened", "merged", "failed"))
        return (report["stuck"]["forge_failed_count"], len(report["stuck"]["forge_failed"]),
                report["shipped"]["forge_merged_count"], len(report["shipped"]["forge_merged"]), week)
    assert await seen() == (1, 1, 1, 1, (2, 1, 1))
    await client.post(f"{URL}/APX-1/hide")
    assert await seen() == (0, 0, 1, 1, (1, 1, 0))
    await client.post(f"{URL}/{merged['key']}/hide")
    assert await seen() == (0, 0, 0, 0, None)


async def test_needs_a_login_and_a_request_that_exists(client, anon, apx):  # noqa: F811
    for action in ("hide", "unhide"):
        assert (await anon.post(f"{URL}/APX-1/{action}")).status_code == 401
        assert (await client.post(f"{URL}/APX-1/{action}")).status_code == 404
        res = await anon.post(f"{URL}/APX-1/{action}", headers={"X-Bot-Auth": INTERNAL_KEY})
        assert res.status_code == 404  # the bot may


# ── In Austin ─────────────────────────────────────────────────────

async def forge(text):
    from src.telegram_bot import bot
    update, replies = message(text)
    await bot.cmd_forge(update, SimpleNamespace(args=None))
    [reply] = replies
    return reply


async def test_forge_hide_and_unhide(api, client, failed):  # noqa: F811
    assert await forge("/forge hide apx-1") == (
        "APX-1 is hidden from the lists and counts. /forge unhide APX-1 brings it back.")
    assert await keys(client) == []
    assert await forge("/forge status") == "No change requests yet."
    assert await forge("/forge UNHIDE APX-1") == "APX-1 is back in the lists and counts."
    assert await keys(client) == ["APX-1"]


async def test_forge_hide_says_why_not(api, client, apx, db):  # noqa: F811
    await new_cr(client)
    reply = await forge("/forge hide APX-1")
    assert "Could not hide APX-1 (409)" in reply and "APX-1 is queued" in reply
    assert "(404)" in await forge("/forge hide APX-99")
    assert await keys(client) == ["APX-1"]


@pytest.mark.parametrize("text", ["/forge hide", "/forge hide APX", "/forge hide APX-1 now",
                                  "/forge unhide ../x"])
async def test_forge_hide_needs_a_request_key(api, client, failed, db, text):  # noqa: F811
    reply = await forge(text)
    assert reply.startswith("Say which request to") and "/forge hide <KEY-n>" in reply
    assert await keys(client) == ["APX-1"]
    assert await db.fetchval("select count(*) from change_requests") == 1  # none queued by mistake
