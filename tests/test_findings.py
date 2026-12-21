"""The Findings page's API: GET /api/findings and PATCH /api/findings/{id}.

Nothing writes findings yet (Oracle comes later), so the tests store them directly.
"""
import uuid

import pytest


async def new_project(client, name, key):
    res = await client.post("/api/projects", json={"name": name, "type": "saas", "key": key})
    assert res.status_code == 201, res.text
    return res.json()


async def new_finding(db, project, title="f", severity="medium", type="bug-fix",
                      status="new", age_hours=0, **extra):
    finding_id = uuid.uuid4()
    await db.execute(
        """insert into recommendations
               (id, project_id, type, severity, title, rationale, status, generated_at,
                supporting_signals, suggested_action)
           values ($1, $2, $3, $4, $5, $6, $7, now() - make_interval(hours => $8), $9, $10)""",
        finding_id, uuid.UUID(project["id"]), type, severity, title,
        extra.get("rationale", "why"), status, age_hours,
        extra.get("supporting_signals"), extra.get("suggested_action"))
    return str(finding_id)


async def titles(client, query=""):
    res = await client.get("/api/findings" + query)
    assert res.status_code == 200, res.text
    return [f["title"] for f in res.json()]


async def test_empty_until_oracle_writes_some(client, project):
    assert (await client.get("/api/findings")).json() == []


async def test_lists_every_project_with_its_project(client, db):
    apx = await new_project(client, "apex", "APX")
    ggd = await new_project(client, "games", "GGD")
    await new_finding(db, apx, title="a", supporting_signals=["p95 up 40%"],
                      suggested_action="add an index")
    await new_finding(db, ggd, title="g")
    res = await client.get("/api/findings")
    assert res.status_code == 200
    by_title = {f["title"]: f for f in res.json()}
    assert set(by_title) == {"a", "g"}
    assert by_title["a"]["project"] == {"id": apx["id"], "apex_id": apx["apex_id"],
                                        "key": "APX", "name": "apex"}
    assert by_title["a"]["supporting_signals"] == ["p95 up 40%"]
    assert by_title["a"]["suggested_action"] == "add an index"
    assert by_title["g"]["project"]["key"] == "GGD"


async def test_most_severe_first_then_newest(client, project, db):
    await new_finding(db, project, title="low", severity="low")
    await new_finding(db, project, title="old high", severity="high", age_hours=24)
    await new_finding(db, project, title="odd", severity="someday")
    await new_finding(db, project, title="new high", severity="high")
    await new_finding(db, project, title="critical", severity="critical")
    await new_finding(db, project, title="medium")
    assert await titles(client) == ["critical", "new high", "old high", "medium", "low", "odd"]


async def test_closed_findings_are_left_out_unless_asked(client, project, db):
    for status in ("new", "reviewed", "accepted", "in-progress", "rejected", "done"):
        await new_finding(db, project, title=status, status=status)
    await db.execute("update recommendations set status = null where title = 'new'")
    assert sorted(await titles(client)) == ["accepted", "in-progress", "new", "reviewed"]
    assert len(await titles(client, "?include_closed=true")) == 6
    # Naming a status shows exactly that status, closed or not
    assert await titles(client, "?status=done") == ["done"]
    assert await titles(client, "?status=accepted") == ["accepted"]


async def test_filters_by_severity_type_and_project_key(client, db):
    apx = await new_project(client, "apex", "APX")
    ggd = await new_project(client, "games", "GGD")
    await new_finding(db, apx, title="apx high bug", severity="high")
    await new_finding(db, apx, title="apx high cost", severity="high", type="cost-reduction")
    await new_finding(db, apx, title="apx low", severity="low")
    await new_finding(db, ggd, title="ggd high", severity="high")
    assert sorted(await titles(client, "?severity=high&project=APX")) == [
        "apx high bug", "apx high cost"]
    assert await titles(client, "?type=cost-reduction") == ["apx high cost"]
    # Lower case keys are accepted
    assert len(await titles(client, "?project=apx")) == 3
    assert await titles(client, "?project=ZZZ") == []


async def test_deleted_projects_findings_are_hidden(client, db):
    apx = await new_project(client, "apex", "APX")
    finding = await new_finding(db, apx, title="gone")
    await client.delete(f"/api/projects/{apx['id']}")
    assert await titles(client, "?include_closed=true") == []
    res = await client.patch(f"/api/findings/{finding}", json={"status": "done"})
    assert res.status_code == 404


async def test_limit(client, project, db):
    for n in range(3):
        await new_finding(db, project, title=f"f{n}")
    assert len(await titles(client, "?limit=2")) == 2
    assert (await client.get("/api/findings?limit=0")).status_code == 422
    assert (await client.get("/api/findings?limit=501")).status_code == 422


@pytest.mark.parametrize("query", ["?project=TOOLONGKEY", "?project=A1", "?status=%00",
                                   "?type=%00"])
async def test_bad_filters_are_rejected(client, query):
    assert (await client.get("/api/findings" + query)).status_code == 422


async def test_marking_a_finding(client, project, db):
    finding = await new_finding(db, project, title="x")
    res = await client.patch(f"/api/findings/{finding}", json={"status": "accepted"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "accepted" and body["reviewed_at"] is not None
    assert body["project"]["id"] == project["id"]
    row = await db.fetchrow("select status, reviewed_at from recommendations where id = $1",
                            uuid.UUID(finding))
    assert row["status"] == "accepted" and row["reviewed_at"] is not None
    event = await db.fetchrow("select module, payload from events where kind = 'finding.updated'")
    assert event["module"] == "oracle"
    # New again means nobody has looked at it
    res = await client.patch(f"/api/findings/{finding}", json={"status": "new"})
    assert res.json()["status"] == "new" and res.json()["reviewed_at"] is None
    # Marked done, it leaves the default list
    await client.patch(f"/api/findings/{finding}", json={"status": "done"})
    assert await titles(client) == []


@pytest.mark.parametrize("body", [{"status": "maybe"}, {"status": None}, {},
                                  {"status": "done", "title": "changed"}])
async def test_only_a_known_status_can_be_set(client, project, db, body):
    finding = await new_finding(db, project)
    res = await client.patch(f"/api/findings/{finding}", json=body)
    assert res.status_code == 422
    assert await db.fetchval("select status from recommendations") == "new"


async def test_unknown_finding_is_404(client):
    res = await client.patch(f"/api/findings/{uuid.uuid4()}", json={"status": "done"})
    assert res.status_code == 404
    assert (await client.patch("/api/findings/not-a-uuid", json={"status": "done"})).status_code == 422


async def test_needs_a_login(anon):
    assert (await anon.get("/api/findings")).status_code == 401
    assert (await anon.patch(f"/api/findings/{uuid.uuid4()}", json={"status": "done"})).status_code == 401
