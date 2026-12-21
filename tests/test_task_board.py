"""The cross-project Tasks page's list: GET /api/tasks."""
import pytest


async def new_project(client, name, key):
    res = await client.post("/api/projects", json={"name": name, "type": "saas", "key": key})
    assert res.status_code == 201, res.text
    return res.json()


async def new_task(client, project, **fields):
    res = await client.post(f"/api/projects/{project['id']}/tasks", json={"title": "t", **fields})
    assert res.status_code == 201, res.text
    return res.json()


async def set_status(client, project, task, status):
    res = await client.patch(f"/api/projects/{project['id']}/tasks/{task['id']}",
                             json={"status": status})
    assert res.status_code == 200, res.text


async def titles(client, query=""):
    res = await client.get("/api/tasks" + query)
    assert res.status_code == 200, res.text
    return [t["title"] for t in res.json()]


async def test_lists_every_project_with_its_project(client):
    apx = await new_project(client, "apex", "APX")
    ggd = await new_project(client, "games", "GGD")
    await new_task(client, apx, title="a")
    await new_task(client, ggd, title="g")
    res = await client.get("/api/tasks")
    assert res.status_code == 200
    by_title = {t["title"]: t for t in res.json()}
    assert set(by_title) == {"a", "g"}
    assert by_title["a"]["project"] == {"id": apx["id"], "apex_id": apx["apex_id"],
                                        "key": "APX", "name": "apex"}
    assert by_title["g"]["project"]["key"] == "GGD"
    assert by_title["a"]["apex_task_id"] == "T-001"


async def test_most_urgent_first_then_newest(client, project, db):
    await new_task(client, project, title="low", priority="low")
    await new_task(client, project, title="old high", priority="high")
    await new_task(client, project, title="odd", priority="someday")
    await new_task(client, project, title="new high", priority="high")
    await new_task(client, project, title="critical", priority="critical")
    await new_task(client, project, title="medium")
    # Set apart explicitly, so the order cannot fall back to the ids
    await db.execute("update tasks set created_at = now() - interval '1 day' where title = 'old high'")
    await db.execute("update tasks set created_at = now() where title = 'new high'")
    assert await titles(client) == ["critical", "new high", "old high", "medium", "low", "odd"]


async def test_finished_tasks_are_left_out_unless_asked(client, project):
    await new_task(client, project, title="open")
    done = await new_task(client, project, title="done")
    cancelled = await new_task(client, project, title="cancelled")
    blocked = await new_task(client, project, title="blocked")
    await set_status(client, project, done, "done")
    await set_status(client, project, cancelled, "cancelled")
    await set_status(client, project, blocked, "blocked")
    assert sorted(await titles(client)) == ["blocked", "open"]
    assert sorted(await titles(client, "?include_finished=true")) == [
        "blocked", "cancelled", "done", "open"]
    # Naming a status shows exactly that status, finished or not
    assert await titles(client, "?status=done") == ["done"]
    assert await titles(client, "?status=blocked") == ["blocked"]


async def test_finished_task_shows_when_it_was_completed(client, project):
    task = await new_task(client, project, title="x")
    await set_status(client, project, task, "done")
    [row] = (await client.get("/api/tasks?status=done")).json()
    assert row["completed_at"] is not None and row["status"] == "done"


async def test_filters_by_priority_and_project_key(client):
    apx = await new_project(client, "apex", "APX")
    ggd = await new_project(client, "games", "GGD")
    await new_task(client, apx, title="apx high", priority="high")
    await new_task(client, apx, title="apx low", priority="low")
    await new_task(client, ggd, title="ggd high", priority="high")
    assert await titles(client, "?priority=high&project=APX") == ["apx high"]
    # Lower case keys are accepted
    assert sorted(await titles(client, "?project=apx")) == ["apx high", "apx low"]
    assert await titles(client, "?project=ZZZ") == []


async def test_task_without_a_status_counts_as_unfinished(client, project, db):
    await new_task(client, project, title="no status")
    await db.execute("update tasks set status = null")
    res = await client.get("/api/tasks")
    assert res.status_code == 200, res.text
    assert [(t["title"], t["status"]) for t in res.json()] == [("no status", None)]


async def test_blockers_are_shown(client, project):
    task = await new_task(client, project, title="waiting")
    res = await client.patch(f"/api/projects/{project['id']}/tasks/{task['id']}",
                             json={"status": "blocked", "blocked_by": ["T-009", "parts order"]})
    assert res.status_code == 200, res.text
    [row] = (await client.get("/api/tasks")).json()
    assert row["blocked_by"] == ["T-009", "parts order"]


async def test_deleted_projects_tasks_are_hidden(client, project):
    await new_task(client, project, title="gone")
    assert await titles(client) == ["gone"]
    assert (await client.delete(f"/api/projects/{project['id']}")).status_code in (200, 204)
    assert await titles(client) == []
    assert await titles(client, "?include_finished=true") == []


async def test_limit(client, project):
    for n in range(3):
        await new_task(client, project, title=f"t{n}")
    assert len(await titles(client, "?limit=2")) == 2
    assert (await client.get("/api/tasks?limit=0")).status_code == 422
    assert (await client.get("/api/tasks?limit=501")).status_code == 422


@pytest.mark.parametrize("query", ["?project=TOOLONGKEY", "?project=A1", "?status=%00"])
async def test_bad_filters_are_rejected(client, query):
    assert (await client.get("/api/tasks" + query)).status_code == 422


async def test_needs_a_login(anon):
    assert (await anon.get("/api/tasks")).status_code == 401
