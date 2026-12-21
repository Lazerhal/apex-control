"""The Costs page's data: GET /api/costs."""
import uuid


async def new_project(client, name, key, **fields):
    res = await client.post("/api/projects", json={"name": name, "type": "saas", "key": key, **fields})
    assert res.status_code == 201, res.text
    return res.json()


async def add_item(db, project, name, type_, amount, active=True, billing_date=None):
    await db.execute(
        "insert into cost_items (id, project_id, name, type, amount_usd, active, billing_date) "
        "values (gen_random_uuid(), $1, $2, $3, $4, $5, $6)",
        uuid.UUID(project["id"]), name, type_, amount, active, billing_date)


async def add_service(db, project, name, cost, status="active", tier=None):
    await db.execute(
        "insert into services (id, project_id, name, purpose, tier, monthly_cost_usd, criticality, "
        "status) values (gen_random_uuid(), $1, $2, 'p', $3, $4, 'important', $5)",
        uuid.UUID(project["id"]) if project else None, name, tier, cost, status)


async def add_run(db, project, cost, *, model="nemotron", provider="openrouter", routing="1.5",
                  status="ok", age="1 hour"):
    await db.execute(
        "insert into model_runs (id, project_id, task_type, model, provider, routing_class, "
        f"cost_usd, status, created_at) values (gen_random_uuid(), $1, 't', $2, $3, $4, $5, $6, "
        f"now() - interval '{age}')",
        uuid.UUID(project["id"]) if project else None, model, provider, routing, cost, status)


async def costs(client, query=""):
    res = await client.get("/api/costs" + query)
    assert res.status_code == 200, res.text
    return res.json()


async def test_empty(client):
    body = await costs(client)
    assert body["days"] == 30
    assert body["projects"] == body["items"] == body["services"] == body["models"] == []
    assert body["totals"] == {
        "projects_monthly_usd": 0, "items_monthly_usd": 0, "revenue_monthly_usd": 0,
        "model_paid_usd": 0, "model_plan_usd": 0, "shared_model_paid_usd": 0}


async def test_cost_items_by_kind_with_a_monthly_figure(client, db):
    apx = await new_project(client, "apex", "APX", monthly_cost_usd=40, monthly_revenue_usd=5)
    await add_item(db, apx, "hosting", "fixed-monthly", 20)
    await add_item(db, apx, "domain", "fixed-annual", 12, billing_date="March")
    await add_item(db, apx, "api calls", "per-use", 3)
    await add_item(db, apx, "github", "free", 0)
    await add_item(db, apx, "logo", "one-time", 50)
    await add_item(db, apx, "odd", "barter", 7)
    await add_item(db, apx, "old", "fixed-monthly", 99, active=False)
    await add_item(db, apx, "unset", "fixed-monthly", 1, active=None)  # no value counts as active
    body = await costs(client)
    by_name = {i["name"]: i for i in body["items"]}
    assert "old" not in by_name
    assert {n: (i["kind"], i["monthly_usd"]) for n, i in by_name.items()} == {
        "hosting": ("recurring", 20), "domain": ("recurring", 1), "api calls": ("per-use", None),
        "github": ("free", 0), "logo": ("one-time", None), "odd": ("other", None),
        "unset": ("recurring", 1)}
    assert by_name["domain"]["billing_date"] == "March"
    assert by_name["hosting"]["project"]["key"] == "APX"
    [row] = body["projects"]
    assert row["monthly_cost_usd"] == 40 and row["monthly_revenue_usd"] == 5
    assert row["items_monthly_usd"] == 22 and row["per_use_items"] == 1
    assert body["totals"]["items_monthly_usd"] == 22
    assert body["totals"]["projects_monthly_usd"] == 40
    assert body["totals"]["revenue_monthly_usd"] == 5
    # Biggest first
    assert [i["name"] for i in body["items"]][:2] == ["logo", "hosting"]


async def test_model_spend_per_project_paid_and_on_a_plan(client, db):
    apx = await new_project(client, "apex", "APX")
    ggd = await new_project(client, "games", "GGD")
    await add_run(db, apx, 0.25)
    await add_run(db, apx, 0.5)
    await add_run(db, apx, None, status="failed")
    await add_run(db, apx, 2, model="claude", provider="anthropic", routing="plan")
    await add_run(db, ggd, 1)
    await add_run(db, None, 0.1)                     # no project: shared
    await add_run(db, apx, 100, age="40 days")       # outside the window
    body = await costs(client)
    rows = {(m["project"]["key"] if m["project"] else None, m["model"]): m for m in body["models"]}
    nemo = rows[("APX", "nemotron")]
    assert (nemo["runs"], nemo["failed"], nemo["unpriced"], nemo["cost_usd"]) == (3, 1, 1, 0.75)
    assert nemo["on_plan"] is False
    assert rows[("APX", "claude")]["on_plan"] is True
    assert rows[(None, "nemotron")]["cost_usd"] == 0.1
    by_key = {p["project"]["key"]: p for p in body["projects"]}
    assert by_key["APX"]["model_paid_usd"] == 0.75 and by_key["APX"]["model_plan_usd"] == 2
    assert by_key["GGD"]["model_paid_usd"] == 1
    totals = body["totals"]
    assert totals["model_paid_usd"] == 1.85 and totals["model_plan_usd"] == 2
    assert totals["shared_model_paid_usd"] == 0.1
    # A longer window takes in the older run
    assert (await costs(client, "?days=60"))["totals"]["model_paid_usd"] == 101.85


async def test_deleted_projects_leave_costs_but_their_model_spend_stays(client, db):
    gone = await new_project(client, "gone", "GON", monthly_cost_usd=9)
    await add_item(db, gone, "hosting", "fixed-monthly", 9)
    await add_service(db, gone, "render", 7)
    await add_run(db, gone, 0.4)
    await client.delete(f"/api/projects/{gone['id']}")
    body = await costs(client)
    assert body["projects"] == body["items"] == body["services"] == []
    [run] = body["models"]
    assert run["project"]["deleted"] is True and run["project"]["key"] == "GON"
    assert body["totals"]["model_paid_usd"] == 0.4
    assert body["totals"]["shared_model_paid_usd"] == 0


async def test_active_services_are_the_vendors(client, db):
    apx = await new_project(client, "apex", "APX")
    await add_service(db, apx, "railway", 5, tier="hobby")
    await add_service(db, apx, "sentry", 0)
    await add_service(db, apx, "heroku", 7, status="retired")
    await add_service(db, apx, "plain", None, status=None)
    body = await costs(client)
    assert [(s["name"], s["monthly_cost_usd"]) for s in body["services"]] == [
        ("railway", 5), ("sentry", 0), ("plain", None)]
    assert body["services"][0]["tier"] == "hobby"


async def test_window_must_be_sensible(client):
    for days in ("0", "366", "x"):
        assert (await client.get(f"/api/costs?days={days}")).status_code == 422


async def test_needs_a_login(anon):
    assert (await anon.get("/api/costs")).status_code == 401
