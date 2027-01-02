"""Forge change requests: /api/change-requests, numbering, status rules and the model rule."""
import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from src.forge_rules import CR_STATUSES, TRANSITIONS
from tests.conftest import USERNAME, INTERNAL_KEY
from tests.test_projects import NOWHERE
from tests.test_tasks import requests_waiting_on_locks

URL = "/api/change-requests"


async def new_project(client, key, name=None):
    res = await client.post("/api/projects", json={"name": name or key.lower(), "type": "saas",
                                                   "key": key})
    assert res.status_code == 201, res.text
    return res.json()


async def new_cr(client, project="APX", text="Add a button", **extra):
    res = await client.post(URL, json={"project": project, "text": text, **extra})
    assert res.status_code == 201, res.text
    return res.json()


async def forge_events(db):
    # The order they were written in: not created_at, the clock can step backwards
    found = await db.fetch("select * from events where module = 'forge' order by seq")
    return [{**dict(r), "payload": json.loads(r["payload"])} for r in found]


@pytest.fixture
async def apx(client):
    return await new_project(client, "APX", "APEX Control")


@pytest.fixture
async def ggd(client):
    return await new_project(client, "GGD", "GearGame Daily")


async def move(client, cr, *statuses):
    """Walks a change request through statuses; returns the last response."""
    for s in statuses:
        res = await client.patch(f"{URL}/{cr['id']}", json={"status": s})
        assert res.status_code == 200, (s, res.text)
    return res.json()


# ── Create ────────────────────────────────────────────────────────

async def test_create(client, apx, db):
    cr = await new_cr(client)
    assert cr["key"] == "APX-1" and cr["project_key"] == "APX" and cr["project_id"] == apx["id"]
    assert (cr["status"], cr["model"], cr["requested_by"], cr["turns_used"]) == (
        "queued", "claude", USERNAME, 0)
    assert cr["text"] == "Add a button" and cr["finished_at"] is None
    for field in ("branch", "worktree_path", "pr_url", "pr_number", "error"):
        assert cr[field] is None
    (event,) = await forge_events(db)
    assert (event["kind"], event["source"], event["actor"], str(event["project_id"])) == (
        "change_request.created", "api", USERNAME, apx["id"])
    assert event["payload"] == {"change_request_id": cr["id"], "key": "APX-1", "model": "claude",
                                "to": "queued"}
    assert "Add a button" not in str(event)


async def test_bot_can_create(anon, apx):
    res = await anon.post(URL, headers={"X-Bot-Auth": INTERNAL_KEY},
                          json={"project": "APX", "text": "x"})
    assert res.status_code == 201 and res.json()["requested_by"] == "apex-telegram-bot"


async def test_unknown_or_deleted_project_is_404(client, apx, db):
    res = await client.post(URL, json={"project": "ZZZ", "text": "x"})
    assert res.status_code == 404 and "ZZZ" in res.json()["detail"]
    await client.delete(f"/api/projects/{apx['id']}")
    assert (await client.post(URL, json={"project": "APX", "text": "x"})).status_code == 404
    assert await db.fetchval("select count(*) from change_requests") == 0


@pytest.mark.parametrize("body", [
    {"text": "x"},                                       # no project
    {"project": "APX"},                                  # no text
    {"project": "APX", "text": ""},
    {"project": "APX", "text": "   \n"},
    {"project": "APX", "text": "x" * 20_001},
    {"project": "APX", "text": "a\x00b"},
    {"project": "apx1", "text": "x"},
    {"project": "APX-1", "text": "x"},
    {"project": "APX", "text": "x", "model": "gpt"},
    {"project": "APX", "text": "x", "model": None},
    {"project": "APX", "text": "x", "status": "merged"},  # cannot be set on create
    {"project": "APX", "text": "x", "requested_by": "someone"},
])
async def test_create_validation(client, apx, body, db):
    res = await client.post(URL, json=body)
    assert res.status_code == 422, res.text
    assert await db.fetchval("select count(*) from change_requests") == 0


async def test_needs_auth(anon, apx):
    assert (await anon.post(URL, json={"project": "APX", "text": "x"})).status_code == 401
    assert (await anon.get(URL)).status_code == 401
    assert (await anon.get(f"{URL}/APX-1")).status_code == 401
    assert (await anon.patch(f"{URL}/APX-1", json={"status": "planning"})).status_code == 401
    assert (await anon.post(f"{URL}/APX-1/cancel")).status_code == 401


# ── The nemotron rule ─────────────────────────────────────────────

async def test_nemotron_allowed_on_apx(client, apx):
    assert (await new_cr(client, "APX", model="nemotron"))["model"] == "nemotron"


@pytest.mark.parametrize("key", ["GGD", "DCL", "VLF", "BAT", "NEW"])
async def test_nemotron_refused_elsewhere(client, key, db):
    await new_project(client, key)
    res = await client.post(URL, json={"project": key, "text": "x", "model": "nemotron"})
    assert res.status_code == 422
    detail = res.json()["detail"]
    assert "nemotron" in detail and "public" in detail and key in detail
    assert await db.fetchval("select count(*) from change_requests") == 0
    assert await forge_events(db) == []


@pytest.mark.parametrize("model", ["claude", "local"])
async def test_other_models_allowed_on_private_repos(client, ggd, model):
    assert (await new_cr(client, "GGD", model=model))["model"] == model


# ── Numbering ─────────────────────────────────────────────────────

async def test_numbering_is_per_project(client, apx, ggd):
    assert [(await new_cr(client, "APX"))["key"] for _ in range(3)] == ["APX-1", "APX-2", "APX-3"]
    assert (await new_cr(client, "GGD"))["key"] == "GGD-1"


async def test_concurrent_creates_get_distinct_numbers(client, apx, db):
    async with db.transaction():
        # Holds back every insert until all three requests are under way and waiting
        await db.execute("lock table change_requests in share mode")
        requests = [asyncio.create_task(client.post(URL, json={"project": "APX", "text": "x"}))
                    for _ in range(3)]
        for _ in range(200):
            if await requests_waiting_on_locks(db) == 3:
                break
            await asyncio.sleep(0.05)
        else:
            raise TimeoutError("the three requests did not all reach a lock")
    responses = await asyncio.gather(*requests)
    assert sorted(r.json()["key"] for r in responses) == ["APX-1", "APX-2", "APX-3"]


async def test_many_concurrent_creates(client, apx):
    responses = await asyncio.gather(*(client.post(URL, json={"project": "APX", "text": "x"})
                                       for _ in range(10)))
    assert [r.status_code for r in responses] == [201] * 10
    assert sorted(int(r.json()["key"].split("-")[1]) for r in responses) == list(range(1, 11))


async def test_numbering_continues_when_a_key_moves(client, apx, db):
    await new_cr(client, "APX")
    # Its key is given to a new project: APX-1 must not be reused
    await db.execute("update projects set key = null")
    await new_project(client, "APX", "apex two")
    assert (await new_cr(client, "APX"))["key"] == "APX-2"


async def test_lower_case_project_key_is_accepted(client, apx):
    assert (await new_cr(client, "apx"))["key"] == "APX-1"


async def test_key_swap_cannot_get_nemotron_onto_a_private_repo(client, apx, db):
    ggd = await new_project(client, "GGD")
    assert (await client.patch(f"/api/projects/{apx['id']}", json={"key": None})).status_code == 409
    assert (await client.patch(f"/api/projects/{ggd['id']}", json={"key": "APX"})).status_code == 409
    res = await client.post(URL, json={"project": "GGD", "text": "x", "model": "nemotron"})
    assert res.status_code == 422


# ── Read ──────────────────────────────────────────────────────────

async def test_get_by_id_or_key(client, apx):
    cr = await new_cr(client)
    for ref in (cr["id"], "APX-1", "apx-1"):
        res = await client.get(f"{URL}/{ref}")
        assert res.status_code == 200 and res.json() == cr
    for ref in (NOWHERE, "APX-2", "nothing"):
        assert (await client.get(f"{URL}/{ref}")).status_code == 404


async def test_list_filters(client, apx, ggd, db):
    a1 = await new_cr(client, "APX")
    a2 = await new_cr(client, "APX")
    g1 = await new_cr(client, "GGD")
    for n, cr in enumerate((a1, a2, g1)):  # set here: the clock can step back between requests
        await db.execute("update change_requests set created_at = now() + make_interval(secs => $1) "
                         "where key = $2", n, cr["key"])
    await move(client, a2, "planning")
    keys = lambda res: [c["key"] for c in res.json()]
    assert keys(await client.get(URL)) == ["GGD-1", "APX-2", "APX-1"]
    assert keys(await client.get(URL, params={"project": "APX"})) == ["APX-2", "APX-1"]
    assert keys(await client.get(URL, params={"status": "queued"})) == ["GGD-1", "APX-1"]
    assert keys(await client.get(URL, params={"status": "planning", "project": "APX"})) == ["APX-2"]
    assert keys(await client.get(URL, params={"project": "VLF"})) == []
    assert keys(await client.get(URL, params={"limit": 1})) == ["GGD-1"]
    assert keys(await client.get(URL, params={"project": "apx"})) == ["APX-2", "APX-1"]
    for bad in ({"status": "done"}, {"project": "apx1"}, {"limit": 0}, {"limit": 501}):
        assert (await client.get(URL, params=bad)).status_code == 422
    assert a1 and g1


async def test_list_what_ended_since_whenever_it_was_asked(client, apx, db):
    old, new, open_ = [await new_cr(client, "APX") for _ in range(3)]
    await db.execute("update change_requests set created_at = now() - interval '30 days', "
                     "finished_at = now() - interval '1 hour', status = 'merged' where key = $1",
                     old["key"])
    await db.execute("update change_requests set finished_at = now() - interval '3 days', "
                     "status = 'merged' where key = $1", new["key"])
    keys = lambda res: [c["key"] for c in res.json()]
    since = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    assert keys(await client.get(URL, params={"ended_since": since})) == [old["key"]]
    assert keys(await client.get(URL, params={"status": "merged", "ended_since": since})) == [
        old["key"]]
    assert (await client.get(URL, params={"ended_since": "yesterday"})).status_code == 422
    assert open_


async def test_deleted_projects_requests_are_hidden(client, apx):
    await new_cr(client)
    await client.post(f"{URL}/APX-1/cancel")
    assert (await client.delete(f"/api/projects/{apx['id']}")).status_code == 200
    assert (await client.get(URL)).json() == []
    assert (await client.get(f"{URL}/APX-1")).status_code == 404
    assert (await client.patch(f"{URL}/APX-1", json={"status": "planning"})).status_code == 404


# ── Status changes ────────────────────────────────────────────────

async def test_happy_path_to_merged(client, apx, db):
    cr = await new_cr(client)
    await move(client, cr, "planning", "queued")
    await put_in(db, cr, "building")  # only the Forge worker starts a build
    done = await move(client, cr, "review", "approved", "merged")
    assert done["status"] == "merged" and done["finished_at"] is not None
    events = await forge_events(db)
    assert [(e["kind"], e["payload"].get("from"), e["payload"]["to"]) for e in events] == [
        ("change_request.created", None, "queued"),
        ("change_request.status_changed", "queued", "planning"),
        ("change_request.status_changed", "planning", "queued"),
        ("change_request.status_changed", "building", "review"),
        ("change_request.status_changed", "review", "approved"),
        ("change_request.status_changed", "approved", "merged"),
    ]
    assert all(e["payload"]["key"] == "APX-1" and e["module"] == "forge" for e in events)


@pytest.mark.parametrize("old", ["queued", "planning", "review"])
async def test_only_the_worker_moves_a_request_to_building(client, apx, db, old):
    # review -> building (a rebuild) stays closed until the worker supports rebuilds
    cr = await new_cr(client)
    await put_in(db, cr, old)
    before = await forge_events(db)
    res = await client.patch(f"{URL}/{cr['id']}", json={"status": "building"})
    assert res.status_code == 409, res.text
    assert await db.fetchval("select status from change_requests") == old
    assert await forge_events(db) == before


async def test_a_planned_request_goes_back_to_the_queue(client, apx):
    cr = await new_cr(client)
    assert (await move(client, cr, "planning", "queued"))["status"] == "queued"


async def test_failed_can_be_queued_again(client, apx, db):
    cr = await new_cr(client)
    failed = await move(client, cr, "planning", "failed")
    assert failed["finished_at"] is not None
    (event,) = [e for e in await forge_events(db) if e["payload"]["to"] == "failed"]
    assert event["status"] == "error"
    await client.patch(f"{URL}/{cr['id']}", json={"error": "build broke"})
    again = await move(client, cr, "queued")
    assert (again["status"], again["finished_at"], again["error"]) == ("queued", None, None)


INVALID = sorted((old, new) for old in CR_STATUSES for new in CR_STATUSES
                 if new not in TRANSITIONS[old])


async def put_in(db, cr, status):
    await db.execute("update change_requests set status = $1 where id = $2::uuid", status, cr["id"])


@pytest.mark.parametrize("old,new", INVALID)
async def test_invalid_transitions_are_409(client, apx, db, old, new):
    cr = await new_cr(client)
    await put_in(db, cr, old)
    before = await forge_events(db)
    res = await client.patch(f"{URL}/{cr['id']}", json={"status": new, "error": "x"})
    assert res.status_code == 409, res.text
    assert res.json()["detail"] == f"Cannot change status from {old} to {new}"
    row = await db.fetchrow("select status, error from change_requests")
    assert (row["status"], row["error"]) == (old, None)  # nothing else changed either
    assert await forge_events(db) == before


def test_rules_cover_every_status():
    assert set(TRANSITIONS) == set(CR_STATUSES)
    assert all(targets <= set(CR_STATUSES) for targets in TRANSITIONS.values())
    for final in ("merged", "rejected", "cancelled"):
        assert TRANSITIONS[final] == frozenset()


@pytest.mark.parametrize("body", [
    {}, {"status": "done"}, {"status": None}, {"turns_used": None}, {"turns_used": -1},
    {"pr_number": 0}, {"branch": "b" * 201}, {"key": "APX-9"}, {"model": "nemotron"},
    {"text": "changed"}, {"project_id": NOWHERE}, {"finished_at": None},
])
async def test_update_validation(client, apx, body, db):
    cr = await new_cr(client)
    res = await client.patch(f"{URL}/{cr['id']}", json=body)
    assert res.status_code == 422, res.text
    assert await db.fetchval("select count(*) from events where kind = 'change_request.status_changed'") == 0


async def test_run_details_are_recorded(client, apx, db):
    cr = await new_cr(client)
    details = {"branch": "forge/APX-1", "worktree_path": "/w/APX-1", "turns_used": 12,
               "pr_url": "https://github.com/x/y/pull/3", "pr_number": 3, "error": None}
    res = await client.patch(f"{URL}/{cr['id']}", json={"status": "planning", **details})
    assert res.status_code == 200
    assert {k: res.json()[k] for k in details} == details
    # Details alone, with no status change, emit no event
    res = await client.patch(f"{URL}/{cr['id']}", json={"turns_used": 20})
    assert res.json()["turns_used"] == 20 and res.json()["status"] == "planning"
    assert len(await forge_events(db)) == 2


async def test_cancel(client, apx, db):
    cr = await new_cr(client)
    res = await client.post(f"{URL}/APX-1/cancel")
    assert res.status_code == 200
    assert res.json()["status"] == "cancelled" and res.json()["finished_at"] is not None
    again = await client.post(f"{URL}/{cr['id']}/cancel")
    assert again.status_code == 409
    assert again.json()["detail"] == "Cannot change status from cancelled to cancelled"
    assert (await client.post(f"{URL}/APX-2/cancel")).status_code == 404
    assert [e["payload"]["to"] for e in await forge_events(db)] == ["queued", "cancelled"]


async def test_cancel_only_from_checks_the_current_status(client, apx, db):
    cr = await new_cr(client)
    only = "?only_from=queued&only_from=building"
    await put_in(db, cr, "review")
    refused = await client.post(f"{URL}/APX-1/cancel{only}")
    assert refused.status_code == 409
    assert refused.json()["detail"] == "APX-1 is now review: it can only be cancelled from queued, building"
    assert (await client.get(f"{URL}/APX-1")).json()["status"] == "review"
    assert [e["payload"]["to"] for e in await forge_events(db)] == ["queued"]  # nothing changed
    await db.execute("update change_requests set status = 'building' where key = 'APX-1'")
    ok = await client.post(f"{URL}/APX-1/cancel{only}")
    assert ok.status_code == 200 and ok.json()["status"] == "cancelled"


async def test_cancel_only_from_rejects_an_unknown_status(client, apx):
    await new_cr(client)
    assert (await client.post(f"{URL}/APX-1/cancel?only_from=nope")).status_code == 422
    # Without it, cancel works from any status that allows it, as before
    assert (await client.post(f"{URL}/APX-1/cancel")).status_code == 200


async def test_cancel_after_merge_is_409(client, apx, db):
    cr = await new_cr(client)
    await put_in(db, cr, "review")
    await move(client, cr, "approved", "merged")
    assert (await client.post(f"{URL}/{cr['id']}/cancel")).status_code == 409


async def test_concurrent_status_changes_take_turns(client, apx, db):
    cr = await new_cr(client)
    await put_in(db, cr, "review")
    await move(client, cr, "approved")
    async with db.transaction():
        await db.execute("select 1 from change_requests for update")
        requests = [
            asyncio.create_task(client.patch(f"{URL}/{cr['id']}", json={"status": "merged"})),
            asyncio.create_task(client.post(f"{URL}/{cr['id']}/cancel")),
        ]
        for _ in range(200):
            if await requests_waiting_on_locks(db) == 2:
                break
            await asyncio.sleep(0.05)
        else:
            raise TimeoutError("the two requests did not both reach the lock")
    responses = await asyncio.gather(*requests)
    # Whichever went first wins; the other sees a final status and is refused
    assert sorted(r.status_code for r in responses) == [200, 409]
    final = await db.fetchval("select status from change_requests")
    assert final in ("merged", "cancelled")
    changes = [e for e in await forge_events(db) if e["kind"] == "change_request.status_changed"]
    assert changes[-1]["payload"] == {"change_request_id": cr["id"], "key": "APX-1",
                                      "from": "approved", "to": final}


BOT = {"X-Bot-Auth": INTERNAL_KEY}


async def test_only_a_dashboard_user_can_approve(client, anon, apx, db):
    cr = await new_cr(client)
    res = await anon.patch(f"{URL}/{cr['id']}", headers=BOT, json={"status": "planning"})
    assert res.status_code == 200, res.text
    await put_in(db, cr, "building")
    res = await anon.patch(f"{URL}/{cr['id']}", headers=BOT, json={"status": "review"})
    assert res.status_code == 200, res.text  # the bot may run the work
    res = await anon.patch(f"{URL}/{cr['id']}", headers=BOT, json={"status": "approved"})
    assert res.status_code == 403
    assert await db.fetchval("select status from change_requests") == "review"
    assert (await move(client, cr, "approved"))["status"] == "approved"


@pytest.mark.parametrize("final", ["merged", "rejected", "cancelled"])
async def test_final_requests_cannot_be_edited(client, apx, db, final):
    cr = await new_cr(client)
    await put_in(db, cr, final)
    res = await client.patch(f"{URL}/{cr['id']}", json={"pr_url": "https://elsewhere", "turns_used": 0})
    assert res.status_code == 409
    assert await db.fetchval("select pr_url from change_requests") is None


async def test_failed_request_details_can_still_be_recorded(client, apx):
    cr = await new_cr(client)
    await move(client, cr, "failed")
    res = await client.patch(f"{URL}/{cr['id']}", json={"error": "boom"})
    assert res.status_code == 200 and res.json()["error"] == "boom"
