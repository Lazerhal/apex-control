import uuid

import pytest

from src.forge_rules import RESERVED_KEYS
from src.telegram_bot import bot

NOWHERE = "00000000-0000-0000-0000-000000000000"


async def with_a_removed_projects_key(client, db, key, **fields):
    """A new project with the key of a removed one, as a repo from a spec can get it. The API itself refuses."""
    made = (await client.post("/api/projects", json={"type": "saas", **fields})).json()
    await db.execute("update projects set key = $1 where id = $2", key, uuid.UUID(made["id"]))
    return {**made, "key": key}


async def test_create(client, db):
    res = await client.post("/api/projects", json={
        "name": "alpha", "type": "saas", "goal": "ship", "monthly_cost_usd": 12.5})
    body = res.json()
    assert res.status_code == 201
    assert body["apex_id"].startswith("APEX-SAAS-") and body["stage"] == "planning"
    assert body["monthly_cost_usd"] == 12.5 and body["goal"] == "ship"
    sync = await db.fetchrow("select sync_status from doc_sync_states where project_id = $1",
                             uuid.UUID(body["id"]))
    assert sync["sync_status"] == "in_sync"


async def test_create_requires_name_and_type(client):
    assert (await client.post("/api/projects", json={"name": "x"})).status_code == 422
    assert (await client.post("/api/projects", json={"type": "saas"})).status_code == 422


async def test_read_by_id_apex_id_and_list_filters(client, project):
    await client.post("/api/projects", json={"name": "beta", "type": "idea", "stage": "live"})
    assert (await client.get(f"/api/projects/{project['id']}")).json()["name"] == "demo"
    assert (await client.get(f"/api/projects/apex/{project['apex_id']}")).json()["id"] == project["id"]
    assert [p["name"] for p in (await client.get("/api/projects")).json()] == ["beta", "demo"]
    assert [p["name"] for p in (await client.get("/api/projects?stage=live")).json()] == ["beta"]
    assert [p["name"] for p in (await client.get("/api/projects?type=saas")).json()] == ["demo"]


async def test_update_changes_only_sent_fields(client, project):
    res = await client.patch(f"/api/projects/{project['id']}", json={"stage": "live", "goal": "g"})
    assert res.status_code == 200
    assert (res.json()["stage"], res.json()["goal"], res.json()["name"]) == ("live", "g", "demo")
    assert res.json()["updated_at"] > project["updated_at"]


async def test_delete_is_soft(client, project, db):
    res = await client.delete(f"/api/projects/{project['id']}")
    assert res.status_code == 200 and "demo" in res.json()["message"]
    assert (await client.get("/api/projects")).json() == []
    assert (await client.get(f"/api/projects/{project['id']}")).status_code == 404
    assert (await client.get(f"/api/projects/apex/{project['apex_id']}")).status_code == 404
    assert (await client.delete(f"/api/projects/{project['id']}")).status_code == 404
    assert await db.fetchval("select deleted_at is not null from projects")


async def test_unknown_project(client):
    assert (await client.get(f"/api/projects/{NOWHERE}")).status_code == 404
    assert (await client.patch(f"/api/projects/{NOWHERE}", json={})).status_code == 404
    assert (await client.delete(f"/api/projects/{NOWHERE}")).status_code == 404
    assert (await client.get("/api/projects/apex/NOPE")).status_code == 404
    assert (await client.get("/api/projects/not-a-uuid")).status_code == 422


AMOUNTS = ["monthly_cost_usd", "monthly_revenue_usd"]


@pytest.mark.parametrize("field", AMOUNTS + ["cost_efficiency_flag"])
async def test_null_is_rejected_and_projects_stay_readable(client, project, field):
    res = await client.patch(f"/api/projects/{project['id']}", json={field: None})
    assert res.status_code == 422 and "cannot be null" in res.text
    assert (await client.get("/api/projects")).status_code == 200


@pytest.mark.parametrize("field", AMOUNTS)
@pytest.mark.parametrize("value", ["NaN", '"NaN"', "Infinity", "-Infinity"])
async def test_non_finite_amounts_are_rejected(client, project, field, value):
    headers = {"Content-Type": "application/json"}
    patched = await client.patch(f"/api/projects/{project['id']}", headers=headers,
                                 content=f'{{"{field}": {value}}}')
    created = await client.post("/api/projects", headers=headers,
                                content=f'{{"name": "n", "type": "saas", "{field}": {value}}}')
    assert (patched.status_code, created.status_code) == (422, 422)
    assert (await client.get("/api/projects")).status_code == 200
    assert (await client.get("/api/dashboard/summary")).status_code == 200


@pytest.mark.parametrize("assignment", [
    "monthly_cost_usd = null", "monthly_revenue_usd = null", "monthly_cost_usd = 'NaN'",
    "cost_efficiency_flag = null", "completeness_score = null"])
async def test_rows_already_holding_bad_values_can_be_read(client, project, db, assignment):
    await db.execute(f"update projects set {assignment}")
    listed = await client.get("/api/projects")
    assert listed.status_code == 200, listed.text
    assert (await client.get(f"/api/projects/{project['id']}")).status_code == 200


async def test_omitted_amounts_are_left_alone(client, project):
    url = f"/api/projects/{project['id']}"
    await client.patch(url, json={"monthly_cost_usd": 7})
    res = await client.patch(url, json={"goal": "g"})
    assert res.status_code == 200 and res.json()["monthly_cost_usd"] == 7


# ── Project keys ──────────────────────────────────────────────────

async def test_key_is_optional_and_fixed_once_set(client, project):
    assert project["key"] is None
    url = f"/api/projects/{project['id']}"
    assert (await client.patch(url, json={"key": None})).json()["key"] is None
    assert (await client.patch(url, json={"key": "APX"})).json()["key"] == "APX"
    assert (await client.patch(url, json={"key": "APX", "goal": "g"})).status_code == 200
    for change in ("BAT", None):
        res = await client.patch(url, json={"key": change, "goal": "other"})
        assert res.status_code == 409 and "APX" in res.json()["detail"]
    assert (await client.get(url)).json()["goal"] == "g"
    res = await client.post("/api/projects", json={"name": "v", "type": "saas", "key": "VLF"})
    assert res.status_code == 201 and res.json()["key"] == "VLF"


@pytest.mark.parametrize("key", ["", "A", "ABCDEF", "apx", "AP1", "AP-X", " APX"])
async def test_key_format(client, project, key):
    assert (await client.post("/api/projects", json={"name": "v", "type": "saas", "key": key})
            ).status_code == 422
    assert (await client.patch(f"/api/projects/{project['id']}", json={"key": key})).status_code == 422


@pytest.mark.parametrize("key", sorted(RESERVED_KEYS))
async def test_a_word_of_austins_commands_is_no_key(client, project, key):
    created = await client.post("/api/projects", json={"name": "v", "type": "saas", "key": key})
    patched = await client.patch(f"/api/projects/{project['id']}", json={"key": key})
    for res in (created, patched):
        assert res.status_code == 422 and "a word in Austin's commands" in res.json()["detail"]
    assert len((await client.get("/api/projects")).json()) == 1


async def test_a_project_that_has_such_a_key_already_can_still_be_changed(client, project, db):
    await db.execute("update projects set key = 'GROK'")
    res = await client.patch(f"/api/projects/{project['id']}", json={"key": "GROK", "goal": "g"})
    assert res.status_code == 200 and res.json()["goal"] == "g"


def test_every_builder_austin_can_name_is_reserved():
    """/forge GROK Add a page is Grok's job, never one for a project GROK."""
    assert {lane.upper() for lane in bot.FORGE_LANES} <= RESERVED_KEYS


async def test_key_is_unique_among_live_projects(client, project, db):
    await client.patch(f"/api/projects/{project['id']}", json={"key": "APX"})
    res = await client.post("/api/projects", json={"name": "two", "type": "saas", "key": "APX"})
    assert res.status_code == 409 and "APX" in res.json()["detail"]
    other = (await client.post("/api/projects", json={"name": "two", "type": "saas"})).json()
    res = await client.patch(f"/api/projects/{other['id']}", json={"key": "APX"})
    assert res.status_code == 409
    assert await db.fetchval("select count(*) from projects where key = 'APX'") == 1
    # A removed project keeps its key: it may come back with it
    await client.delete(f"/api/projects/{project['id']}")
    for res in (await client.patch(f"/api/projects/{other['id']}", json={"key": "APX"}),
                await client.post("/api/projects", json={"name": "three", "type": "saas", "key": "APX"})):
        assert res.status_code == 409 and "APX belongs to demo, which was removed" in res.json()["detail"]
    assert await db.fetchval("select count(*) from projects") == 2


# ── apex_id clashes ───────────────────────────────────────────────

def _ids_in_turn(monkeypatch, *ids):
    """Has generate_apex_id hand out these ids in order, and returns how many it gave.

    The fresh ids end in Z, which the real generator (hex digits) never makes, so the
    fixture's random id can never match one of them.
    """
    from src.api.routers import projects
    given = iter(ids)
    calls = []
    monkeypatch.setattr(projects, "generate_apex_id", lambda kind: calls.append(kind) or next(given))
    return calls


async def test_a_taken_apex_id_is_drawn_again(client, project, db, monkeypatch):
    calls = _ids_in_turn(monkeypatch, project["apex_id"], project["apex_id"], "APEX-SAAS-202612-ZZZ1")
    res = await client.post("/api/projects", json={"name": "second", "type": "saas", "key": "SEC"})
    assert res.status_code == 201, res.text
    assert res.json()["apex_id"] == "APEX-SAAS-202612-ZZZ1" and len(calls) == 3
    assert await db.fetchval("select count(*) from projects") == 2
    assert await db.fetchval("select count(*) from doc_sync_states") == 2
    assert (await client.get(f"/api/projects/apex/{project['apex_id']}")).json()["name"] == "demo"


async def test_a_deleted_projects_apex_id_is_not_reused(client, project, monkeypatch):
    await client.delete(f"/api/projects/{project['id']}")
    _ids_in_turn(monkeypatch, project["apex_id"], "APEX-SAAS-202612-ZZZ2")
    res = await client.post("/api/projects", json={"name": "second", "type": "saas"})
    assert res.status_code == 201 and res.json()["apex_id"] == "APEX-SAAS-202612-ZZZ2"


async def test_a_taken_key_is_still_a_409_after_an_apex_id_clash(client, project, db, monkeypatch):
    await client.patch(f"/api/projects/{project['id']}", json={"key": "APX"})
    _ids_in_turn(monkeypatch, project["apex_id"], "APEX-SAAS-202612-ZZZ3")
    res = await client.post("/api/projects", json={"name": "two", "type": "saas", "key": "APX"})
    assert res.status_code == 409 and "APX" in res.json()["detail"]
    assert await db.fetchval("select count(*) from projects") == 1


async def test_creating_stops_after_five_clashes(client, project, db, monkeypatch):
    from src.api.routers.projects import APEX_ID_TRIES
    calls = _ids_in_turn(monkeypatch, *[project["apex_id"]] * 10)
    res = await client.post("/api/projects", json={"name": "two", "type": "saas"})
    assert res.status_code == 500 and len(calls) == APEX_ID_TRIES == 5
    assert await db.fetchval("select count(*) from projects") == 1
    assert (await client.post("/api/projects", json={"name": "two", "type": "saas"})).status_code == 500
