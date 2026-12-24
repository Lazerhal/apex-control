"""The Reports page's API: GET /api/reports, the last day or week and each project's health."""
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from src.api.routers.reports import project_health


async def new_project(client, name, key, **extra):
    res = await client.post("/api/projects", json={"name": name, "type": "saas", "key": key, **extra})
    assert res.status_code == 201, res.text
    return res.json()


async def task(db, project, title, status="open", priority="medium", done_hours=None,
               blocked_by=None):
    await db.execute(
        """insert into tasks (id, project_id, title, priority, type, status, completed_at, blocked_by)
           values ($1, $2, $3, $4, 'feature', $5,
                   case when $6::int is null then null else now() - make_interval(hours => $6::int) end,
                   $7)""",
        uuid.uuid4(), uuid.UUID(project["id"]), title, priority, status, done_hours, blocked_by)


async def change(db, project, number, status, hours=1, error=None):
    await db.execute(
        """insert into change_requests (id, key, number, project_id, requested_by, text, status,
               pr_url, error, finished_at)
           values ($1, $2, $3, $4, 'tester', 'make it  better', $5, $6, $7,
                   now() - make_interval(hours => $8))""",
        uuid.uuid4(), f"{project['key']}-{number}", number, uuid.UUID(project["id"]), status,
        f"https://github.com/o/r/pull/{number}" if status == "merged" else None, error, hours)


async def repo(db, project, ci="success", prs=(), commits=3, error=None, ok_minutes=5,
               last_commit_days=0, name="o/r", open_count=None):
    await db.execute(
        """insert into repo_activity (id, project_id, repo, ci_state, open_pr_count, open_prs,
               commits_7d, checked_at, ok_at, error, last_commit_sha, last_commit_at)
           values (gen_random_uuid(), $1, $9, $2, $3, $4::jsonb, $5, now(),
                   now() - make_interval(mins => $6), $7, 'abc123',
                   now() - make_interval(days => $8))""",
        uuid.UUID(project["id"]), ci, len(prs) if open_count is None else open_count,
        json.dumps(list(prs)), commits, ok_minutes, error, last_commit_days, name)


async def report(client, period="day"):
    res = await client.get(f"/api/reports?period={period}")
    assert res.status_code == 200, res.text
    return res.json()


async def test_an_empty_apex(client):
    body = await report(client)
    assert body["period"] == "day" and body["projects"] == []
    assert body["shipped"] == {"tasks_done": [], "tasks_done_count": 0, "forge_merged": [],
                               "forge_merged_count": 0, "commits_7d": None,
                               "commits_7d_capped": False}
    assert body["money"]["model_calls"] == 0 and body["money"]["income"] == []
    since = datetime.fromisoformat(body["since"])
    until = datetime.fromisoformat(body["until"])
    assert until - since == timedelta(days=1)
    week = await report(client, "week")
    assert week["shipped"]["commits_7d"] == 0
    assert datetime.fromisoformat(week["until"]) - datetime.fromisoformat(week["since"]) == timedelta(days=7)


async def test_bad_period(client):
    assert (await client.get("/api/reports?period=year")).status_code == 422


async def test_shipped_and_stuck(client, db):
    apx = await new_project(client, "apex", "APX", github_repo="https://github.com/o/r")
    await task(db, apx, "done today", status="done", done_hours=2)
    await task(db, apx, "done last week", status="done", done_hours=24 * 5)
    await task(db, apx, "blocked one", status="blocked", priority="high")
    await task(db, apx, "waits on another", blocked_by=["APX-T1"])
    await task(db, apx, "do next", priority="critical")
    await task(db, apx, "no status", status=None, priority="high")
    await task(db, apx, "later", priority="low")
    await change(db, apx, 1, "merged")
    await change(db, apx, 2, "failed", error="tests failed")
    await change(db, apx, 3, "merged", hours=24 * 3)
    await change(db, apx, 4, "failed", hours=24 * 10, error="old failure")
    old = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat()
    await repo(db, apx, ci="failure", prs=[
        {"number": 7, "title": "old pr", "draft": False, "updated_at": old},
        {"number": 8, "title": "old draft", "draft": True, "updated_at": old},
        {"number": 9, "title": "fresh", "draft": False,
         "updated_at": datetime.now(timezone.utc).isoformat()}])

    day = await report(client)
    assert [t["title"] for t in day["shipped"]["tasks_done"]] == ["done today"]
    assert day["shipped"]["tasks_done_count"] == 1
    assert [c["key"] for c in day["shipped"]["forge_merged"]] == ["APX-1"]
    assert day["shipped"]["forge_merged"][0]["text"] == "make it better"
    stuck = day["stuck"]
    assert [t["title"] for t in stuck["blocked_tasks"]] == ["blocked one", "waits on another"]
    # Stuck is how things stand now: a request that failed long ago and stays failed counts
    assert [(c["key"], c["error"]) for c in stuck["forge_failed"]] == [
        ("APX-2", "tests failed"), ("APX-4", "old failure")]
    assert (stuck["forge_failed_count"], stuck["blocked_count"], stuck["stale_pr_count"]) == (2, 2, 1)
    assert stuck["stale_prs_partial"] is False
    assert [p["number"] for p in stuck["stale_prs"]] == [7]
    assert stuck["stale_prs"][0]["url"] == "https://github.com/o/r/pull/7"
    assert [p["key"] for p in stuck["ci_failing"]] == ["APX"]
    # Most urgent unblocked open tasks; a task with no status counts as open
    assert [t["title"] for t in day["next_up"]] == ["do next", "no status"]

    week = await report(client, "week")
    assert week["shipped"]["tasks_done_count"] == 2
    assert [c["key"] for c in week["shipped"]["forge_merged"]] == ["APX-1", "APX-3"]
    assert week["shipped"]["forge_merged_count"] == 2
    assert week["shipped"]["commits_7d"] == 3


async def test_commits_count_each_repo_once_and_only_the_current_repo(client, db):
    apx = await new_project(client, "apex", "APX", github_repo="https://github.com/o/r")
    two = await new_project(client, "same repo", "TWO", github_repo="https://github.com/o/r")
    moved = await new_project(client, "moved", "MOV", github_repo="https://github.com/o/new")
    await repo(db, apx, commits=3)
    await repo(db, two, commits=3)
    await repo(db, moved, commits=50, name="o/old")  # read before the project's repo changed
    week = await report(client, "week")
    # o/new has no read yet, so 3 is only a lower bound, and its PRs are not known either
    assert (week["shipped"]["commits_7d"], week["shipped"]["commits_7d_capped"]) == (3, True)
    assert week["stuck"]["stale_prs_partial"] is True


async def test_every_repo_read_is_a_whole_count(client, db):
    apx = await new_project(client, "apex", "APX", github_repo="https://github.com/o/r")
    await new_project(client, "no repo", "NOR")
    await repo(db, apx, commits=3)
    week = await report(client, "week")
    assert (week["shipped"]["commits_7d"], week["shipped"]["commits_7d_capped"]) == (3, False)
    assert week["stuck"]["stale_prs_partial"] is False


async def test_a_failed_first_read_never_hides_a_good_read_of_the_same_repo(client, db):
    apx = await new_project(client, "apex", "APX", github_repo="https://github.com/o/r")
    two = await new_project(client, "same repo", "TWO", github_repo="https://github.com/o/r")
    await repo(db, apx, commits=3)
    await repo(db, two, commits=None, error="boom", ok_minutes=None)  # never read yet
    week = await report(client, "week")
    assert week["shipped"]["commits_7d"] == 3


async def test_a_full_page_of_commits_is_a_lower_bound(client, db):
    apx = await new_project(client, "apex", "APX", github_repo="https://github.com/o/r")
    await repo(db, apx, commits=100)
    week = await report(client, "week")
    assert (week["shipped"]["commits_7d"], week["shipped"]["commits_7d_capped"]) == (100, True)


async def test_stale_prs_say_when_github_was_read_only_in_part(client, db):
    apx = await new_project(client, "apex", "APX", github_repo="https://github.com/o/r")
    fresh = datetime.now(timezone.utc).isoformat()
    await repo(db, apx, prs=[{"number": 1, "title": "t", "draft": False, "updated_at": fresh}],
               open_count=150)
    stuck = (await report(client))["stuck"]
    assert (stuck["stale_pr_count"], stuck["stale_prs_partial"]) == (0, True)


async def test_money_activity_and_intake(client, db):
    apx = await new_project(client, "apex", "APX", monthly_cost_usd=20)
    ggd = await new_project(client, "games", "GGD", monthly_revenue_usd=5)
    for project, cost, status, age, routing in [
            (apx, 0.5, "ok", "1 hour", "2"), (apx, 0.25, "failed", "2 hours", "2"),
            (ggd, 1.0, "ok", "3 hours", "2"), (None, 0.1, "ok", "1 hour", "2"),
            (apx, 9.0, "ok", "3 days", "2"), (apx, 4.0, "ok", "1 hour", "plan")]:
        await db.execute(
            "insert into model_runs (id, project_id, task_type, model, provider, routing_class, "
            "cost_usd, status, created_at) values (gen_random_uuid(), $1, 't', 'm', 'p', $4, "
            f"$2, $3, now() - interval '{age}')",
            uuid.UUID(project["id"]) if project else None, cost, status, routing)
    for n, (kind, amount, fee) in enumerate([("sale", 1000, 59), ("sale", 500, 30), ("refund", -500, 0)]):
        await db.execute(
            "insert into income_records (source, account, external_id, kind, project_id, occurred_at, "
            "currency, amount_minor, fee_minor, net_minor) values ('stripe', 'GGD', $1, $2, $3, "
            "now() - interval '1 hour', 'usd', $4, $5, $6)",
            f"tx{n}", kind, uuid.UUID(ggd["id"]), amount, fee, amount - fee)
    await client.post("/api/ideas", json={"title": "idea", "raw_description": "d", "source": "dashboard"})

    body = await report(client)
    money = body["money"]
    # The run on a plan counts as a call, but its list price is not money spent
    assert money["model_calls"] == 5 and money["model_failures"] == 1
    assert money["model_cost_usd"] == pytest.approx(1.85)
    assert money["model_plan_usd"] == pytest.approx(4.0)
    assert [(s["project"]["key"] if s["project"] else None, s["cost_usd"]) for s in money["spend_by_project"]] == [
        ("GGD", 1.0), ("APX", 0.75), (None, 0.1)]
    assert money["income"] == [{"currency": "usd", "gross_minor": 1000, "net_minor": 911,
                                "sales": 2, "refunds": 1}]
    assert (money["monthly_cost_usd"], money["monthly_revenue_usd"]) == (20, 5)
    assert body["intake"]["ideas"] == 1
    # The project and idea creations above are events too
    assert body["activity"]["events"] >= 3 and body["activity"]["by_module"]["core"] >= 2


async def test_deleted_projects_are_left_out(client, db):
    apx = await new_project(client, "apex", "APX")
    await task(db, apx, "done", status="done", done_hours=1)
    await task(db, apx, "urgent", priority="critical")
    assert (await client.delete(f"/api/projects/{apx['id']}")).status_code == 200
    body = await report(client)
    assert body["projects"] == [] and body["next_up"] == [] and body["shipped"]["tasks_done"] == []


async def test_project_health(client, db):
    ok = await new_project(client, "fine", "OKA", stage="planning")
    bad = await new_project(client, "broken", "BAD", stage="live", github_repo="https://github.com/o/r")
    meh = await new_project(client, "middling", "MEH")
    await repo(db, bad, ci="failure")
    await task(db, meh, "blocked", status="blocked")
    await db.execute(
        "insert into recommendations (id, project_id, type, severity, title, rationale, status) "
        "values (gen_random_uuid(), $1, 'bug-fix', 'high', 'h', 'why', 'new')", uuid.UUID(meh["id"]))
    body = await report(client)
    health = {h["project"]["key"]: h for h in body["projects"]}
    assert [h["project"]["key"] for h in body["projects"]] == ["BAD", "MEH", "OKA"]
    assert health["OKA"]["health"] == "good" and health["OKA"]["reasons"] == []
    assert health["BAD"]["health"] == "attention"
    assert health["BAD"]["reasons"][0] == "CI is failing on the default branch"
    assert health["BAD"]["ci"] == "failure" and health["BAD"]["github"] == "ok"
    assert health["MEH"]["health"] == "watch"
    assert set(health["MEH"]["reasons"]) == {"1 task blocked", "1 high finding open"}
    assert (health["MEH"]["blocked_tasks"], health["MEH"]["urgent_findings"]) == (1, 1)
    assert health["OKA"]["github"] is None and health["OKA"]["doc_sync"] == "in_sync"


def test_health_rules():
    now = datetime.now(timezone.utc)
    base = dict(stage="live", completeness=80, doc_sync="in_sync", freshness_warning=False,
                critical_tasks=0, blocked_tasks=0, critical_findings=0, high_findings=0,
                github="ok", ci="success", last_commit_at=now, cost_flag="healthy", now=now)
    assert project_health(**base) == ("good", [])
    assert project_health(**{**base, "critical_findings": 2}) == ("attention", ["2 critical findings open"])
    assert project_health(**{**base, "doc_sync": "conflict"})[0] == "attention"
    assert project_health(**{**base, "github": "error"})[0] == "attention"
    assert project_health(**{**base, "completeness": 40}) == ("watch", ["its spec is 40% complete"])
    assert project_health(**{**base, "completeness": 40, "stage": "idea"}) == ("good", [])
    assert project_health(**{**base, "last_commit_at": now - timedelta(days=45)}) == (
        "watch", ["no commit for 45 days"])
    assert project_health(**{**base, "cost_flag": "inefficient"}) == ("watch", ["costs flagged inefficient"])
    assert project_health(**{**base, "last_commit_at": None}) == (
        "watch", ["no commit seen on its default branch"])
    assert project_health(**{**base, "last_commit_at": None, "github": None}) == ("good", [])
    level, reasons = project_health(**{**base, "ci": "failure", "critical_tasks": 1})
    assert level == "attention" and reasons == ["CI is failing on the default branch",
                                                "1 critical task open"]


async def test_needs_auth(anon):
    assert (await anon.get("/api/reports")).status_code == 401
