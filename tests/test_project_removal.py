"""Taking a project out of APEX and bringing it back (src/project_removal.py): in the API, by the job and in
Telegram."""
import asyncio
import json
import uuid

import httpx
import pytest

from src import approval_rules, approvals, project_removal, scaffold
from src.scheduler.jobs import JOBS
from tests.conftest import INTERNAL_KEY
from tests.test_approvals import told  # noqa: F401 (fixture)
from tests.test_austin_build_weekly import idea  # noqa: F401 (fixture)
from tests.test_austin_projects import bot, send  # noqa: F401 (fixture)
from tests.test_page_answers import NoModel, made_up
from tests.test_projects import NOWHERE
from tests.test_scaffold import confirm, set_spec

CRS = "/api/change-requests"


async def new(client, key="QTR", name="Quote tracker", **fields):
    res = await client.post("/api/projects", json={"name": name, "type": "saas", "key": key, **fields})
    assert res.status_code == 201, res.text
    return res.json()


@pytest.fixture
async def shop(client):
    return await new(client, local_path="~/repos/quote-tracker", github_repo="https://github.com/Lazerhal/quotes")


async def ask(client, project, status=201):
    res = await client.post(f"/api/projects/{project['id']}/removal")
    assert res.status_code == status, res.text
    return res.json() if status == 201 else res.json()["detail"]


async def run():
    from src.db.session import AsyncSessionLocal
    await project_removal.run_job(AsyncSessionLocal)


async def remove(client, project):
    filed = await ask(client, project)
    await confirm(client, filed["key"])
    await run()
    assert (await client.get(f"/api/projects/{project['id']}")).status_code == 404
    return filed["key"]


async def restore(client, project, status=200):
    res = await client.post(f"/api/projects/{project['id']}/restore")
    assert res.status_code == status, res.text
    return res.json() if status == 200 else res.json()["detail"]


async def removed(client):
    return (await client.get("/api/projects/removed")).json()


# ── Out, and back ─────────────────────────────────────────────────

async def test_out_after_an_ok_and_a_code_and_back(client, shop, db, told):  # noqa: F811
    path = f"/api/projects/{shop['id']}/removal"
    before = (await client.get(path)).json()
    assert before["why_not"] is before["request"] is None
    filed = await ask(client, shop)
    assert filed["level"] == "L3" and filed["description"] == before["description"]
    for part in ("Nothing is deleted", "~/repos/quote-tracker stays as it is",
                 "https://github.com/Lazerhal/quotes stays as it is", "APEX cancels nothing",
                 "/project QTR restore"):
        assert part in filed["description"]
    await run()  # not approved yet
    assert (await client.post(f"/api/approvals/{filed['key']}/approve")).json()["status"] == "awaiting_confirm"
    await run()  # nor confirmed
    assert await removed(client) == []
    assert (await client.get(path)).json()["request"] == {"key": filed["key"], "approved": False}
    await db.execute("update approval_requests set status = 'pending'")
    await confirm(client, filed["key"])
    assert (await client.get(path)).json()["request"] == {"key": filed["key"], "approved": True}
    await run()
    await run()  # once only
    (out,) = await removed(client)
    assert (out["key"], out["name"], out["in_the_way"]) == ("QTR", "Quote tracker", None)
    assert (await client.get(path)).status_code == 404
    req = (await client.get(f"/api/approvals/{filed['key']}")).json()
    assert req["outcome"] == "ok" and req["project_key"] == "QTR"
    assert len(told) == 1 and "Quote tracker (QTR) is out of APEX" in told[0] and "/project QTR restore" in told[0]

    back = await restore(client, shop)
    assert back == {"id": shop["id"], "key": "QTR", "name": "Quote tracker", "stage": "planning", "ideas_left": []}
    assert await removed(client) == []
    assert (await client.get(f"/api/projects/{shop['id']}")).json() == shop  # updated_at too
    assert json.loads(await db.fetchval("select metadata from projects")) == {}
    kinds = [row["kind"] for row in await db.fetch("select kind from events where kind like 'project.%' order by seq")]
    assert kinds == ["project.created", "project.deleted", "project.restored"]
    assert "already" in await restore(client, shop, 409)
    await remove(client, shop)  # and out again


async def everything(client, app):
    """What every list and page of the API says, without an id to ask for."""
    found = {}
    routes = [r for outer in app.routes for r in getattr(getattr(outer, "original_router", None), "routes", [outer])]
    for route in routes:
        path = getattr(route, "path", "")
        if "GET" not in getattr(route, "methods", ()) or "{" in path or path.endswith("/stream"):
            continue
        # Each with the widest view it has
        params = {"include_parked": "true", "include_closed": "true", "include_hidden": "true"}
        if path == "/api/machine/history":
            continue
        res = await client.get(path, params=params)
        if res.status_code == 200:
            found[path] = res.text
    return found


async def test_it_is_on_no_page_and_comes_back_as_it_was(client, app, db):
    ids = await made_up(client, db)
    for number in (1, 2):
        await client.post(f"{CRS}/EXS-{number}/cancel")
    shop = {"id": ids["project"]}
    before = await everything(client, app)
    named = {path for path, said in before.items() if "EXS" in said or shop["id"] in said}
    assert len(named) > 15, named  # the made-up project is all over the place
    await remove(client, shop)
    out = await everything(client, app)
    assert out.keys() == before.keys()  # a page that fails hides nothing
    still = {path for path, said in out.items() if "EXS" in said or "Example Shop" in said or shop["id"] in said}
    # What happened stays what happened, with what it cost; and here it can be brought back
    assert still == {"/api/events", "/api/approvals", "/api/projects/removed", "/api/ledger/purchases"}
    assert "EXB" in out["/api/projects"]

    await restore(client, shop)
    again = await everything(client, app)
    assert again.keys() == before.keys()
    for path in named - still:
        assert "EXS" in again[path] or shop["id"] in again[path], path
    for path in ("/api/projects", "/api/tasks", "/api/findings", "/api/ideas", "/api/decisions", "/api/prompts",
                 "/api/dashboard/summary", CRS):
        assert json.loads(again[path]) == json.loads(before[path]), path  # the order of its stages may differ


async def test_what_waited_for_his_ok_ends_with_it(client, shop, told):  # noqa: F811
    other = await new(client, "GGD", "Gear")
    for key in ("QTR", "GGD"):
        await client.post("/api/approvals", json={"type": "newsletter.send", "title": "Send it", "description": "x",
                                                  "requested_by": "test", "project": key})
    filed = await ask(client, shop)
    first = (await client.get("/api/approvals", params={"status": "open"})).json()[0]["key"]
    assert f"Cancelled for good: what still waits for your OK about it by then. Now that is {first}." in \
        filed["description"]
    await confirm(client, filed["key"])
    await run()
    assert f"Cancelled with it: {first}." in told[-1]
    open_ = (await client.get("/api/approvals", params={"status": "open"})).json()
    assert [req["project_key"] for req in open_] == ["GGD"]
    (gone,) = (await client.get("/api/approvals", params={"status": "cancelled"})).json()
    assert gone["response_note"] == "Its project was removed from APEX" and gone["decided_by"] == filed["key"]
    await restore(client, shop)
    assert (await client.get(f"/api/approvals/{gone['key']}")).json()["status"] == "cancelled"
    assert (await client.get(f"/api/projects/{other['id']}")).status_code == 200


async def test_what_forge_has_in_hand_comes_first(client, shop, db, told):  # noqa: F811
    filed = await ask(client, shop)
    res = await client.post(CRS, json={"project": "QTR", "text": "Make it blue"})
    assert res.status_code == 201
    await confirm(client, filed["key"])
    await run()
    assert await removed(client) == []
    assert "nothing was removed" in told[0] and "Forge has QTR-1 in hand (queued)" in told[0]
    levels = {row["type"]: row for row in (await client.get("/api/approvals/levels")).json()}
    assert levels["oracle.park_project"]["level"] == "L3"  # it never got to act: no failure of its own
    for status, how in (("queued", "/forge cancel QTR-1"), ("planning", "on the Forge page"),
                        ("building", "/forge cancel QTR-1")):
        await db.execute("update change_requests set status = $1", status)
        assert how in await ask(client, shop, 409)
        assert how in (await client.get(f"/api/projects/{shop['id']}/removal")).json()["why_not"]
        assert (await client.delete(f"/api/projects/{shop['id']}")).status_code == 409
    # A pull request on GitHub is his to merge or close, whether the project is here or not
    await db.execute("update change_requests set status = 'review'")
    assert "the pull request of QTR-1 stays open" in (await ask(client, shop))["description"]


async def waits(db):
    """Until something in the database waits for a lock that db holds."""
    for _ in range(200):
        if await db.fetchval("select count(*) from pg_stat_activity where wait_event_type = 'Lock' "
                             "and datname = current_database()"):
            return
        await asyncio.sleep(0.02)
    raise AssertionError("nothing waited")


async def test_an_ok_at_the_same_moment_is_seen(client, shop, db):
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as s:
        name = approval_rules.key((await approvals.create(
            s, kind=scaffold.GITHUB_KIND, max_level="L3", title="Put QTR on GitHub", description="As a private repo",
            requested_by="test", proposed_action={"project_id": shop["id"]})).number)
    async with db.transaction():
        await db.execute("update approval_requests set status = 'approved'")
        out = asyncio.create_task(client.delete(f"/api/projects/{shop['id']}"))
        await waits(db)
    res = await out
    assert res.status_code == 409 and f"{name} is approved and being carried out" in res.json()["detail"]
    assert (await client.get(f"/api/projects/{shop['id']}")).status_code == 200


async def test_a_retry_at_the_same_moment_waits_for_the_removal(client, shop, db):
    cr = (await client.post(CRS, json={"project": "QTR", "text": "Make it blue"})).json()
    await db.execute("update change_requests set status = 'failed'")
    async with db.transaction():
        await db.execute("select id from projects for update")  # as a removal holds it
        retry = asyncio.create_task(client.patch(f"{CRS}/{cr['key']}", json={"status": "queued"}))
        await waits(db)
        await db.execute("update projects set deleted_at = now()")
    assert (await retry).status_code == 404
    assert await db.fetchval("select status from change_requests") == "failed"
    await restore(client, shop)
    assert (await client.patch(f"{CRS}/{cr['key']}", json={"status": "queued"})).json()["status"] == "queued"


async def test_not_apex_itself(client, db, told):  # noqa: F811
    apex = await new(client, "APX", "APEX Control")
    assert "This is APEX itself" in await ask(client, apex, 409)
    other = await new(client, None, "Other")
    filed = await ask(client, other)
    await db.execute("update projects set key = null where key = 'APX'")
    await db.execute("update projects set key = 'APX' where id = $1", uuid.UUID(other["id"]))
    await confirm(client, filed["key"])
    await run()
    assert await removed(client) == [] and "This is APEX itself" in told[0]


async def test_grok_goes_on_with_the_repo_and_says_so(client, shop, db):
    await db.execute("insert into grok_repos (repo, added_by) values ('lazerhal/Quotes', 'test')")
    assert "/grok remove lazerhal/Quotes stops that" in (await ask(client, shop))["description"]


async def test_one_request_at_a_time(client, shop):
    both = await asyncio.gather(*(client.post(f"/api/projects/{shop['id']}/removal") for _ in range(2)))
    assert sorted(res.status_code for res in both) == [201, 409]
    (key,) = [res.json()["key"] for res in both if res.status_code == 201]
    assert f"/approve {key}" in await ask(client, shop, 409)
    await confirm(client, key)
    assert "starts within a minute" in await ask(client, shop, 409)


async def test_paused_it_waits_and_a_removed_one_is_no_failure(client, shop, told):  # noqa: F811
    filed = await ask(client, shop)
    await confirm(client, filed["key"])
    await client.post("/api/control/pause")
    await run()
    assert await removed(client) == []
    await client.post("/api/control/resume")
    assert (await client.delete(f"/api/projects/{shop['id']}")).status_code == 200
    await run()
    assert "removed already" in told[0]
    assert (await client.get(f"/api/approvals/{filed['key']}")).json()["outcome"] == "failed"


async def test_an_error_changes_nothing_and_drops_the_level(client, shop, told, monkeypatch):  # noqa: F811
    filed = await ask(client, shop)
    await confirm(client, filed["key"])

    async def broken(*args):
        raise RuntimeError("no")
    monkeypatch.setattr(project_removal.scaffold, "release_idea", broken)
    await run()
    assert await removed(client) == [] and any("it failed (RuntimeError)" in text for text in told)
    assert "/promote oracle.park_project" in await ask(client, shop, 409)
    await client.post("/api/approvals/levels/oracle.park_project/promote")
    await ask(client, shop)


async def test_always_an_ok_and_a_code(client, shop, db):
    """Also when oracle.park_project is moved up one day."""
    await client.get("/api/approvals/levels")
    await db.execute("insert into action_levels (type, level, clean_runs) values ('oracle.park_project', 'L4', 0)")
    assert (await ask(client, shop))["level"] == "L3"
    assert approval_rules.table_level(project_removal.KIND) == "L3"


async def test_only_hunter(client, app, shop):
    assert (await client.post("/api/approvals", json={
        "type": project_removal.KIND, "title": "x", "description": "x", "requested_by": "x"})).status_code == 422
    await client.post(f"/api/projects/{shop['id']}/tasks", json={"title": "t"})
    for headers in ({"X-Bot-Auth": INTERNAL_KEY}, {"X-Bot-Auth": INTERNAL_KEY, "X-Telegram-User": "1"}):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test",
                                     headers=headers) as other:
            assert (await other.post(f"/api/projects/{shop['id']}/removal")).status_code == 403
            assert (await other.delete(f"/api/projects/{shop['id']}")).status_code == 403
            assert (await other.post(f"/api/projects/{shop['id']}/restore")).status_code == 403
            assert (await other.get("/api/projects/removed")).status_code == 200


async def test_unknown_projects(client):
    for path in ("removal", "restore"):
        assert (await client.post(f"/api/projects/{NOWHERE}/{path}")).status_code == 404
    assert (await client.get(f"/api/projects/{NOWHERE}/removal")).status_code == 404


def test_the_job():
    (job,) = [j for j in JOBS if j.id == "project-removals"]
    assert job.quiet and "/project KEY remove" in job.description


# ── What could be in the way of its return ────────────────────────

async def test_not_over_another_projects_key_or_folder(client, shop, db):
    await remove(client, shop)
    other = await new(client, "NEW", "New one")
    await db.execute("update projects set key = 'QTR' where key = 'NEW'")  # as a repo from a spec may choose it
    assert (await removed(client))[0]["in_the_way"] == "QTR is New one's key now"
    assert "Quote tracker (QTR) can't come back: QTR is New one's key now" in await restore(client, shop, 409)
    await db.execute("update projects set key = 'NEW', local_path = $2 where id = $1", uuid.UUID(other["id"]),
                     "~/repos/x/../quote-tracker/")
    assert "is New one's folder in APEX now" in await restore(client, shop, 409)
    await db.execute("update projects set local_path = '~/repos/new' where key = 'NEW'")
    assert (await restore(client, shop))["key"] == "QTR"


async def test_its_key_is_not_given_away_while_it_leaves(client, shop, db):
    async with db.transaction():
        await db.execute("update projects set deleted_at = now()")
        other = asyncio.create_task(client.post("/api/projects", json={"name": "New one", "type": "saas", "key": "QTR"}))
        await waits(db)
    res = await other
    assert res.status_code == 409 and "QTR belongs to Quote tracker" in res.json()["detail"]


async def test_two_with_one_folder_do_not_both_come_back(client, shop, db):
    other = await new(client, "NEW", "New one")
    await remove(client, shop)
    await remove(client, other)
    await db.execute("update projects set local_path = '~/repos/quote-tracker'")
    async with db.transaction():
        await db.execute("select id from projects for update")
        both = [asyncio.create_task(client.post(f"/api/projects/{one['id']}/restore")) for one in (shop, other)]
        await waits(db)
        await asyncio.sleep(0.2)  # the other one too
    answers = await asyncio.gather(*both)
    assert sorted(res.status_code for res in answers) == [200, 409]
    assert len(await removed(client)) == 1


async def test_an_approved_removal_from_before_does_not_run_again(client, shop, told):  # noqa: F811
    await client.post("/api/control/pause", json={})
    filed = await ask(client, shop)
    await confirm(client, filed["key"])
    await run()
    assert (await client.delete(f"/api/projects/{shop['id']}")).status_code == 200  # at once, and not by the job
    await restore(client, shop)
    assert told[-1].startswith(f"{filed['key']} is over") and "you brought it back" in told[-1]
    await client.post("/api/control/resume", json={})
    await run()
    assert (await client.get(f"/api/projects/{shop['id']}")).status_code == 200 and await removed(client) == []
    assert (await client.get(f"/api/approvals/{filed['key']}")).json()["outcome"] == "failed"
    levels = {row["type"]: row for row in (await client.get("/api/approvals/levels")).json()}
    assert levels["oracle.park_project"]["level"] == "L3"
    await remove(client, shop)  # a new one is done as ever


async def test_its_idea_goes_back_and_comes_along(client, shop, idea, db):  # noqa: F811
    project, one = uuid.UUID(shop["id"]), uuid.UUID(idea["id"])
    await db.execute("update ideas set status = 'promoted', promoted_to_project_id = $1 where id = $2", project, one)
    assert "goes back to its approved spec" in (await client.get(f"/api/projects/{shop['id']}/removal")
                                                ).json()["description"]
    await remove(client, shop)
    row = await db.fetchrow("select status, promoted_to_project_id p from ideas")
    assert (row["status"], row["p"]) == ("spec_approved", None)
    await restore(client, shop)
    row = await db.fetchrow("select status, promoted_to_project_id p from ideas")
    assert (row["status"], row["p"]) == ("promoted", project)
    # He went on with it meanwhile: another spec, a repo asked for, or it was dropped. That stands
    for number in (1, 2):
        await remove(client, shop)
        await set_spec(db, client, idea)
        if number == 2:
            await db.execute("insert into approval_requests (id, type, level, title, description, requested_by, status, "
                             "proposed_action) values (gen_random_uuid(), 'idea.scaffold', 'L3', 'x', 'x', 'x', "
                             "'pending', $1)", json.dumps({"idea_id": idea["id"]}))
            await db.execute("""update projects set metadata = jsonb_set(metadata, '{removed,ideas}', $1)""",
                             json.dumps({idea["id"]: number}))  # as if this spec was there then
        assert (await restore(client, shop))["ideas_left"] == [idea["id"][:6]], number
        assert await db.fetchval("select status from ideas") == "spec_approved"
        await db.execute("update ideas set status = 'promoted', promoted_to_project_id = $1", project)
    await db.execute("delete from approval_requests where type = 'idea.scaffold'")
    await remove(client, shop)
    await db.execute("update ideas set status = 'rejected'")
    assert (await restore(client, shop))["ideas_left"] == [idea["id"][:6]]
    assert await db.fetchval("select status from ideas") == "rejected"


async def test_one_that_was_deleted_before_there_was_a_way_back(client, shop, db):
    await db.execute("update projects set deleted_at = now(), metadata = null")
    assert (await restore(client, shop))["name"] == "Quote tracker"


async def test_other_kept_things_stay(client, shop, db):
    await db.execute("""update projects set metadata = '{"prototype": {"own": 1}}'""")
    await remove(client, shop)
    await restore(client, shop)
    assert json.loads(await db.fetchval("select metadata from projects")) == {"prototype": {"own": 1}}


# ── Telegram ──────────────────────────────────────────────────────

async def test_in_telegram(client, bot, shop, told):  # noqa: F811
    assert await send(bot, "/project removed") == "No project was removed from APEX."
    assert "No removed project has the key QTR" in await send(bot, "/project qtr restore")
    asked = await send(bot, "/project qtr Remove")
    key = (await client.get("/api/approvals", params={"status": "open"})).json()[0]["key"]
    assert asked.startswith("Takes Quote tracker (QTR) out of APEX.")
    assert f"{key} filed (L3). Approve it with /approve {key}, then /confirm {key} <code>" in asked
    assert f"{key} asks for that already" in await send(bot, "/project QTR remove")
    await confirm(client, key)
    await run()
    assert "No project with the key QTR" in await send(bot, "/project QTR")
    assert "Quote tracker (QTR), removed " in await send(bot, "/project removed")
    assert await send(bot, "/project QTR restore", edited=True) == bot.NOT_DONE_AGAIN
    assert await send(bot, "/project QTR restore") == "Quote tracker (QTR) is back in APEX, in planning, as it was."
    assert await send(bot, "/project QTR remove", edited=True) == bot.NOT_DONE_AGAIN
    assert (await client.get("/api/approvals", params={"status": "open"})).json() == []
    assert (await send(bot, "/project QTR")).startswith("Quote tracker (QTR)\nStage: planning")
    for text in ("/project", "/project QTR remove now", "/project QTR delete"):
        assert (await send(bot, text)).startswith("Usage:")
