import uuid
from tests.test_projects import NOWHERE


async def rows(db):
    import json
    found = await db.fetch("select * from events order by seq")
    return [{**dict(r), "payload": json.loads(r["payload"])} for r in found]


async def test_create_emits_event(client, db, project):
    url = f"/api/projects/{project['id']}/notes"
    res = await client.post(url, json={"content": "test note", "source": "telegram"})
    assert res.status_code == 201
    note = res.json()
    found = await rows(db)
    assert len(found) == 1
    assert found[0]["kind"] == "note.created"
    assert found[0]["payload"] == {"note_id": note["id"], "note_source": "telegram"}
    assert found[0]["source"] == "api"
    assert found[0]["module"] == "core"
    assert found[0]["project_id"] == uuid.UUID(project["id"])


async def test_create_and_list(client, project):
    url = f"/api/projects/{project['id']}/notes"
    first = await client.post(url, json={"content": "first"})
    second = await client.post(url, json={"content": "second", "source": "telegram", "tags": ["a", "b"]})
    assert first.status_code == second.status_code == 201
    assert (first.json()["source"], first.json()["tags"]) == ("dashboard", [])
    assert second.json()["tags"] == ["a", "b"]
    assert [n["content"] for n in (await client.get(url)).json()] == ["second", "first"]


async def test_validation_and_not_found(client, project):
    assert (await client.post(f"/api/projects/{project['id']}/notes", json={})).status_code == 422
    res = await client.post(f"/api/projects/{NOWHERE}/notes", json={"content": "x"})
    assert res.status_code == 404
