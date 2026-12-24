"""The Scout page's API: GET /api/scout/reports and GET /api/scout/reports/{id}."""
import json
import uuid

import pytest


async def store(db, question="Q?", answer="An answer [1].", project_id=None, sensitive=False,
                sources=None, age_minutes=0, provider="nvidia"):
    report_id = uuid.uuid4()
    await db.execute(
        """insert into scout_reports (id, created_at, question, project_id, sensitive,
               provider_used, model, answer, sources, requested_by, latency_ms)
           values ($1, now() - make_interval(mins => $2), $3, $4, $5, $6, 'm', $7, $8::jsonb,
                   'tester', 1200)""",
        report_id, age_minutes, question, project_id, sensitive, provider, answer,
        json.dumps(sources if sources is not None else [{"title": "A", "url": "https://a.example/1"}]))
    return str(report_id)


async def new_project(client, name, key):
    res = await client.post("/api/projects", json={"name": name, "type": "saas", "key": key})
    assert res.status_code == 201, res.text
    return res.json()


async def test_empty_list(client):
    res = await client.get("/api/scout/reports")
    assert res.status_code == 200 and res.json() == []


async def test_newest_first_with_preview_and_project(client, db):
    ggd = await new_project(client, "games", "GGD")
    await store(db, question="old", age_minutes=60)
    await store(db, question="new", answer="word " * 200, project_id=uuid.UUID(ggd["id"]))
    body = (await client.get("/api/scout/reports")).json()
    assert [r["question"] for r in body] == ["new", "old"]
    first = body[0]
    assert first["project"] == {"id": ggd["id"], "apex_id": ggd["apex_id"], "key": "GGD",
                                "name": "games"}
    assert len(first["answer_preview"]) <= 280 and first["answer_preview"].endswith("…")
    assert "answer" not in first and "sources" not in first
    assert first["source_count"] == 1 and first["latency_ms"] == 1200
    assert body[1]["project"] is None


async def test_filter_by_project_and_limit(client, db):
    apx = await new_project(client, "apex", "APX")
    await store(db, question="mine", project_id=uuid.UUID(apx["id"]))
    await store(db, question="other")
    assert [r["question"] for r in (await client.get("/api/scout/reports?project=apx")).json()] == ["mine"]
    assert len((await client.get("/api/scout/reports?limit=1")).json()) == 1
    assert (await client.get("/api/scout/reports?limit=0")).status_code == 422
    assert (await client.get("/api/scout/reports?project=not-a-key")).status_code == 422


async def test_a_deleted_projects_reports_stay_without_it(client, db):
    apx = await new_project(client, "apex", "APX")
    await store(db, project_id=uuid.UUID(apx["id"]))
    assert (await client.delete(f"/api/projects/{apx['id']}")).status_code == 200
    body = (await client.get("/api/scout/reports")).json()
    assert len(body) == 1 and body[0]["project"] is None
    assert (await client.get("/api/scout/reports?project=APX")).json() == []


async def test_one_report_whole(client, db):
    report_id = await store(db, answer="Full [1] and [2].", sensitive=True, provider="local",
                            sources=[{"title": "One", "url": "https://one.example/"},
                                     {"title": "", "url": "javascript:alert(1)"},
                                     "not a source"])
    res = await client.get(f"/api/scout/reports/{report_id}")
    assert res.status_code == 200
    body = res.json()
    assert body["answer"] == "Full [1] and [2]." and body["sensitive"] is True
    # A source the page cannot link to keeps its number, as text with no link
    assert body["sources"] == [{"title": "One", "url": "https://one.example/"},
                               {"title": "javascript:alert(1)", "url": ""},
                               {"title": "", "url": ""}]
    assert body["source_count"] == len(body["sources"])


async def test_a_private_reports_text_stays_out_of_the_list(client, db):
    report_id = await store(db, question="secret plan", answer="secret answer", sensitive=True)
    listed = (await client.get("/api/scout/reports")).json()[0]
    assert listed["sensitive"] is True
    assert listed["question"] is None and listed["answer_preview"] is None
    assert "secret" not in (await client.get("/api/scout/reports")).text
    whole = (await client.get(f"/api/scout/reports/{report_id}")).json()
    assert (whole["question"], whole["answer"]) == ("secret plan", "secret answer")
    assert whole["answer_preview"] == "secret answer"


async def test_unknown_report_is_404(client):
    assert (await client.get(f"/api/scout/reports/{uuid.uuid4()}")).status_code == 404
    assert (await client.get("/api/scout/reports/not-an-id")).status_code == 422


# A fixed id: test ids must be the same in every process, or CI shards cannot match them
@pytest.mark.parametrize("path", ["/api/scout/reports",
                                  "/api/scout/reports/00000000-0000-4000-8000-000000000001"])
async def test_needs_auth(anon, path):
    assert (await anon.get(path)).status_code == 401
