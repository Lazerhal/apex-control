"""The Reuse page's API: the reuse registry (reusable_assets) and Oracle's reuse suggestions."""
import json
import uuid

import pytest

from src.api.routers.reuse import repo_url
from src.db.models import Project


async def new_project(client, name, key, **extra):
    res = await client.post("/api/projects", json={"name": name, "type": "saas", "key": key, **extra})
    assert res.status_code == 201, res.text
    return res.json()


async def add(client, **body):
    res = await client.post("/api/reuse", json={"name": "Auth helper", "type": "code",
                                                "description": "JWT login", **body})
    assert res.status_code == 201, res.text
    return res.json()


async def test_empty(client):
    assert (await client.get("/api/reuse")).json() == {
        "assets": [], "checks": [], "suggestions": []}


async def test_add_list_and_resolve_projects(client, db):
    apx = await new_project(client, "apex", "APX", github_repo="https://github.com/Lazerhal/apex-control")
    ggd = await new_project(client, "games", "GGD")
    item = await add(client, source_project="apx", repo_path="src/auth.py", used_by=["GGD", "ggd"],
                     tags=[" Auth", "auth", "jwt"], quality_score=4, last_validated="2026-12-20")
    assert item["source_project"]["key"] == "APX"
    assert item["repo_url"] == "https://github.com/Lazerhal/apex-control/blob/main/src/auth.py"
    assert [p["key"] for p in item["used_by"]] == ["GGD"] and item["used_by_gone"] == 0
    assert item["tags"] == ["auth", "jwt"] and item["quality_score"] == 4
    assert item["last_validated"] == "2026-12-20"
    await add(client, name="a prompt", type="prompt")
    names = [a["name"] for a in (await client.get("/api/reuse")).json()["assets"]]
    assert names == ["a prompt", "Auth helper"]  # by name, ignoring case
    event = await db.fetchrow("select * from events where kind = 'reuse.asset.created' "
                              "order by seq limit 1")
    assert event["module"] == "oracle" and str(event["project_id"]) == apx["id"]
    assert ggd  # used above by key


async def test_unknown_project_keys_are_named(client):
    res = await client.post("/api/reuse", json={"name": "x", "type": "code", "description": "d",
                                                "used_by": ["ZZZ", "YYY"]})
    assert res.status_code == 422 and res.json()["detail"] == "No live project with key ZZZ, YYY"
    assert (await client.get("/api/reuse")).json()["assets"] == []


@pytest.mark.parametrize("body", [
    {}, {"name": "", "type": "code", "description": "d"},
    {"name": "  ", "type": "code", "description": "d"},
    {"name": "x", "type": "spaceship", "description": "d"},
    {"name": "x", "type": "code", "description": "d", "quality_score": 6},
    {"name": "x", "type": "code", "description": "d", "quality_score": 0},
    {"name": "x", "type": "code", "description": "d", "tags": ["t" * 41]},
    {"name": "x", "type": "code", "description": "d", "tags": ["auth,jwt"]},
    {"name": "x", "type": "code", "description": "d", "tags": [str(n) for n in range(21)]},
    {"name": "x", "type": "code", "description": "d", "extra": 1},
    {"name": "x\x00", "type": "code", "description": "d"},
    {"name": "x" * 101, "type": "code", "description": "d"},
])
async def test_validation(client, body):
    assert (await client.post("/api/reuse", json=body)).status_code == 422


async def test_update_only_what_is_sent_and_clear(client):
    await new_project(client, "apex", "APX")
    await new_project(client, "games", "GGD")
    item = await add(client, source_project="APX", repo_path="src/x.py", used_by=["APX"],
                     quality_score=3)
    res = await client.patch(f"/api/reuse/{item['id']}", json={"used_by": ["GGD"], "tags": ["a"]})
    assert res.status_code == 200, res.text
    body = res.json()
    assert [p["key"] for p in body["used_by"]] == ["GGD"] and body["tags"] == ["a"]
    assert body["source_project"]["key"] == "APX" and body["quality_score"] == 3
    res = await client.patch(f"/api/reuse/{item['id']}",
                             json={"source_project": None, "repo_path": None, "quality_score": None})
    body = res.json()
    assert body["source_project"] is None and body["repo_path"] is None
    assert body["quality_score"] is None and body["name"] == "Auth helper"
    for bad in ({"name": None}, {"used_by": None}, {"type": "nope"}, {"source_project": "ZZZ"}):
        assert (await client.patch(f"/api/reuse/{item['id']}", json=bad)).status_code == 422, bad


async def test_deleted_projects_drop_out(client):
    apx = await new_project(client, "apex", "APX", github_repo="https://github.com/o/r")
    ggd = await new_project(client, "games", "GGD")
    item = await add(client, source_project="APX", repo_path="a.py", used_by=["APX", "GGD"])
    assert (await client.delete(f"/api/projects/{apx['id']}")).status_code == 200
    body = (await client.get("/api/reuse")).json()["assets"][0]
    assert body["source_project"] is None and body["repo_url"] is None
    assert [p["key"] for p in body["used_by"]] == ["GGD"] and body["used_by_gone"] == 1
    assert ggd and item


async def test_editing_used_by_keeps_projects_no_key_can_name(client, db):
    apx = await new_project(client, "apex", "APX")
    ggd = await new_project(client, "games", "GGD")
    keyless = await new_project(client, "no key", None)
    item = await add(client, used_by=["APX", "GGD"])
    await db.execute("update reusable_assets set used_by_projects = used_by_projects || $1::uuid",
                     uuid.UUID(keyless["id"]))
    assert (await client.delete(f"/api/projects/{ggd['id']}")).status_code == 200
    res = await client.patch(f"/api/reuse/{item['id']}", json={"used_by": []})
    assert res.status_code == 200
    body = res.json()
    # APX was named and taken out; GGD (deleted) and the keyless project cannot be named, so stay
    assert [p["name"] for p in body["used_by"]] == ["no key"] and body["used_by_gone"] == 1
    stored = await db.fetchval("select used_by_projects from reusable_assets")
    assert set(map(str, stored)) == {ggd["id"], keyless["id"]}
    assert apx


async def test_delete(client, db):
    item = await add(client)
    res = await client.delete(f"/api/reuse/{item['id']}")
    assert res.status_code == 200 and res.json() == {"message": "Registry entry deleted"}
    assert (await client.get("/api/reuse")).json()["assets"] == []
    assert (await client.delete(f"/api/reuse/{item['id']}")).status_code == 404
    assert (await client.patch(f"/api/reuse/{uuid.uuid4()}", json={"tags": []})).status_code == 404
    assert await db.fetchval("select count(*) from events where kind = 'reuse.asset.deleted'") == 1


async def test_suggestions_are_open_reuse_findings(client, db):
    apx = await new_project(client, "apex", "APX")
    for title, kind, status, severity in [
            ("share auth", "reuse-suggestion", "new", "medium"),
            ("share urgently", "reuse-suggestion", None, "high"),
            ("done already", "reuse-suggestion", "done", "high"),
            ("a bug", "bug-fix", "new", "critical")]:
        await db.execute(
            """insert into recommendations (id, project_id, type, severity, title, rationale, status)
               values ($1, $2, $3, $4, $5, 'why', $6)""",
            uuid.uuid4(), uuid.UUID(apx["id"]), kind, severity, title, status)
    body = (await client.get("/api/reuse")).json()
    assert [s["title"] for s in body["suggestions"]] == ["share urgently", "share auth"]
    assert body["suggestions"][0]["project"]["key"] == "APX"
    json.dumps(body)


def test_repo_url():
    p = Project(github_repo="https://github.com/o/r", primary_branch="dev")
    assert repo_url("src/a b.py", p) == "https://github.com/o/r/blob/dev/src/a%20b.py"
    assert repo_url("./src\\x.py", p) == "https://github.com/o/r/blob/dev/src/x.py"
    assert repo_url("https://gist.github.com/x", None) == "https://gist.github.com/x"
    for bad in ("../secret", "a/../../b", "", "javascript:alert(1)", "/"):
        assert repo_url(bad, p) is None, bad
    assert repo_url("a.py", Project(github_repo="not a repo")) is None
    assert repo_url("a.py", Project(github_repo="https://github.com/o/r", primary_branch=None)) == (
        "https://github.com/o/r/blob/HEAD/a.py")


async def test_needs_auth(anon):
    assert (await anon.get("/api/reuse")).status_code == 401
    assert (await anon.post("/api/reuse", json={})).status_code == 401
