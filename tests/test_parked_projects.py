"""The parked stage: a parked project and its tasks and findings stay out of the Tasks, Findings and
Reports pages, the counts, /weekly and the morning brief. Nothing is deleted, the Projects page still
lists it, and it all comes back when the project moves to another stage."""
from datetime import datetime, timezone

import pytest

from src import night_batch
from src.scribe.schema import load
from tests.test_approvals import file
from tests.test_austin_build_weekly import add_finding, ref
from tests.test_austin_projects import apx, bot, send  # noqa: F401 (fixtures)
from tests.test_change_requests import new_cr
from tests.test_morning_brief import NOW
from tests.test_reports import repo


async def set_stage(client, project, stage):
    res = await client.patch(f"/api/projects/{project['id']}", json={"stage": stage})
    assert res.status_code == 200, res.text


@pytest.fixture
async def bat(client, db):
    """BATCH, with a critical task, a finished one, a high finding, a failed request, a failing CI
    and an open PR."""
    res = await client.post("/api/projects", json={
        "name": "BATCH", "type": "governed-system", "key": "BAT", "monthly_cost_usd": 7,
        "github_repo": "https://github.com/o/batch"})
    assert res.status_code == 201, res.text
    project = res.json()
    tasks = f"/api/projects/{project['id']}/tasks"
    await client.post(tasks, json={"title": "bat task", "priority": "critical"})
    done = (await client.post(tasks, json={"title": "bat done"})).json()
    await client.patch(f"{tasks}/{done['id']}", json={"status": "done"})
    project["finding"] = await add_finding(db, project, "bat finding", "high")
    await new_cr(client, "BAT")
    await db.execute("update change_requests set status = 'failed', finished_at = now()")
    await repo(db, project, ci="failure", name="o/batch", prs=[
        {"number": 3, "title": "bat pr", "draft": False, "updated_at": "2026-01-01T00:00:00Z"}])
    return project


async def listed(client, path):
    res = await client.get(path)
    assert res.status_code == 200, res.text
    return sorted(item["title"] for item in res.json())


async def test_the_tasks_and_findings_lists(client, apx, bat, db):  # noqa: F811
    await client.post(f"/api/projects/{apx['id']}/tasks", json={"title": "apx task"})
    await add_finding(db, apx, "apx finding")
    await set_stage(client, bat, "parked")
    for path, own, other in (("/api/tasks", "bat task", "apx task"),
                             ("/api/findings", "bat finding", "apx finding")):
        assert await listed(client, path) == [other]
        assert await listed(client, path + "?include_parked=true") == [other, own]
        assert await listed(client, path + "?project=BAT") == [own]  # named: shown
    await set_stage(client, bat, "planning")
    assert await listed(client, "/api/tasks") == ["apx task", "bat task"]
    assert await listed(client, "/api/findings") == ["apx finding", "bat finding"]


async def test_the_summary_counts(client, bat):
    async def summary():
        return (await client.get("/api/dashboard/summary")).json()
    before = await summary()
    assert (before["tasks"], before["recommendations"]) == ({"open": 1, "critical": 1}, {"new": 1})
    await set_stage(client, bat, "parked")
    parked = await summary()
    assert (parked["tasks"], parked["recommendations"]) == ({"open": 0, "critical": 0}, {"new": 0})
    # Still a project, named as parked, and its cost is still money spent
    assert parked["projects"] == {"total": 1, "by_stage": {"parked": 1}}
    assert parked["financials"] == before["financials"]
    await set_stage(client, bat, "active-development")
    assert (await summary())["tasks"] == before["tasks"]


async def test_the_projects_list_still_has_it(client, bat):
    await set_stage(client, bat, "parked")
    [project] = (await client.get("/api/projects")).json()
    assert (project["key"], project["stage"]) == ("BAT", "parked")


async def test_the_reports_page(client, bat, db):
    async def report():
        res = await client.get("/api/reports?period=week")
        assert res.status_code == 200, res.text
        return res.json()

    def seen(body):
        shipped, stuck = body["shipped"], body["stuck"]
        return (shipped["tasks_done_count"], shipped["commits_7d"], stuck["forge_failed_count"],
                stuck["stale_pr_count"], len(stuck["ci_failing"]), len(body["next_up"]),
                body["intake"]["findings"], len(body["projects"]))
    # One Scout report about BATCH, one about no project
    await db.executemany(
        "insert into scout_reports (id, question, project_id, provider_used, model, answer, "
        "requested_by) values (gen_random_uuid(), 'Q?', $1::uuid, 'local', 'm', 'A', 'tester')",
        [(bat["id"],), (None,)])
    before = await report()
    assert seen(before) == (1, 3, 1, 1, 1, 1, 1, 1) and before["parked"] == []
    assert before["intake"]["scout_reports"] == 2
    await set_stage(client, bat, "parked")
    parked = await report()
    assert seen(parked) == (0, 0, 0, 0, 0, 0, 0, 0)
    assert not parked["stuck"]["stale_prs_partial"] and not parked["shipped"]["commits_7d_capped"]
    assert [p["key"] for p in parked["parked"]] == ["BAT"]
    assert parked["money"]["monthly_cost_usd"] == before["money"]["monthly_cost_usd"] == 7
    # Its own events are left out of the activity; the ones about no project stay
    total = await db.fetchval("select count(*) from events")
    own = await db.fetchval("select count(*) from events where project_id = $1::uuid", bat["id"])
    assert own > 0 and parked["activity"]["events"] == total - own
    assert parked["intake"]["scout_reports"] == 1
    await set_stage(client, bat, "live")
    back = await report()
    assert seen(back) == seen(before)
    assert back["activity"]["events"] == await db.fetchval("select count(*) from events")


async def test_weekly(client, bat):
    assert [p["key"] for p in (await client.get("/api/weekly")).json()["projects"]] == ["BAT"]
    await set_stage(client, bat, "parked")
    assert (await client.get("/api/weekly")).json()["projects"] == []


async def test_the_morning_brief(bot, client, bat):  # noqa: F811
    async def brief():
        return "\n".join([*await bot.brief_attention_lines(NOW), *await bot.brief_forge_lines(NOW),
                          *await bot.brief_pr_lines(NOW), *await bot.brief_apex_lines()])
    before = await brief()
    for line in ("BAT: CI failing", "BAT-1 failed", "#3 bat pr", "Tasks: 1 open, 1 critical", "BAT 0"):
        assert line in before
    await set_stage(client, bat, "parked")
    parked = await brief()
    assert "BAT" not in parked and "bat" not in parked and "Tasks: 0 open, 0 critical" in parked
    await set_stage(client, bat, "planning")
    assert await brief() == before


async def test_the_morning_brief_still_tells_of_its_approvals(bot, client, bat):  # noqa: F811
    await set_stage(client, bat, "parked")
    await file(client, project="BAT")
    done = await file(client, "scribe.doc_fix", title="Fixed the docs", undo="git revert", project="BAT")
    now = datetime.now(timezone.utc)
    assert "1 approval request is waiting for you: /approvals" in await bot.brief_attention_lines(now)
    assert (await bot.brief_automatic_lines(now))[1] == (
        f"{done['key']} Fixed the docs (no result reported yet) — undo: git revert")


async def test_the_pages_that_list_every_project_or_request_keep_it(client, bat):
    await set_stage(client, bat, "parked")
    assert len((await client.get("/api/change-requests")).json()) == 1
    assert (await client.get("/api/change-requests?include_parked=false")).json() == []
    assert len((await client.get("/api/integrations")).json()["projects"]) == 1
    assert (await client.get("/api/integrations?include_parked=false")).json()["projects"] == []


async def test_recommend_shows_and_marks_a_parked_projects_finding_when_named(bot, client, bat):  # noqa: F811
    await set_stage(client, bat, "parked")
    assert "bat finding" not in await send(bot, "/recommend")
    assert "bat finding" in await send(bot, "/recommend BAT")
    assert "marked done" in await send(bot, f"/recommend {ref(bat['finding'])} done")


async def test_the_overnight_batch_drafts_nothing_for_it(client, bat):
    assert [key for key, _ in await night_batch.projects()] == ["BAT"]
    await set_stage(client, bat, "parked")
    assert await night_batch.projects() == []


def test_scribe_knows_the_stage_and_asks_no_more_than_in_planning():
    sections = load()
    assert "parked" in sections["project-identity"].fields["stage"].values
    for section in sections.values():
        assert section.wanted("saas", "parked") == section.wanted("saas", "planning")
