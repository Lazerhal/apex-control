"""The idea pipeline as a whole (src/idea_gates.py): where each idea stands, the backlog, dropping and picking
up, and the first build by Forge (src/first_build.py), in the API and in Telegram."""
import asyncio
import json
import uuid

import pytest
from sqlalchemy import select

from src import first_build, idea_aside, idea_build, idea_gates, idea_intake, idea_spec, scaffold
from src.db.models import ApprovalRequest, Idea
from tests.test_approvals import told  # noqa: F401 (fixture)
from tests.test_austin_build_weekly import SPEC, FakeModel, idea, ref, sessions  # noqa: F401 (fixture)
from tests.test_austin_projects import apx, bot, send  # noqa: F401 (fixtures)
from tests.test_scaffold import add, confirm, made, make, places, ready, set_spec  # noqa: F401 (fixtures)

TEXT = "word for word"


async def gate(client, one):
    res = await client.get(f"/api/idea-gates/{one['id']}")
    assert res.status_code == 200, res.text
    return res.json()


async def move(client, one, to, status=200):
    res = await client.post(f"/api/idea-gates/{one['id']}/move", json={"to": to})
    assert res.status_code == status, res.text
    return res.json()


async def start(client, one, status=201, **body):
    res = await client.post(f"/api/idea-gates/{one['id']}/start", json=body)
    assert res.status_code == status, res.text
    return res.json()["key"] if status == 201 else res.json()["detail"]


async def approve(client, key):
    res = await client.post(f"/api/approvals/{key}/approve")
    assert res.status_code == 200, res.text


async def row_of(one):
    async with sessions()() as session:
        return (await session.execute(select(Idea).where(Idea.id == uuid.UUID(one["id"])))).scalar_one()


async def change(one, do):
    async with sessions()() as session:
        do((await session.execute(select(Idea).where(Idea.id == uuid.UUID(one["id"])))).scalar_one())
        await session.commit()


@pytest.fixture
async def on_github(client, db, ready):
    """The idea's project, as it is once it is on GitHub."""
    await make(client, ready)
    await db.execute("update projects set github_repo = 'https://github.com/Lazerhal/quote-tracker'")
    return ready


# ── From an idea to a first build ─────────────────────────────────

async def test_an_idea_goes_from_telegram_to_a_first_build_gate_by_gate(bot, client, db, told, places):
    """Nothing happens between the gates: each step waits for his word."""
    def has(text, *parts):
        for part in parts:
            assert part in text, (part, text)
    await send(bot, "/idea Quote tracker | Track machine shop quotes")
    one = (await client.get("/api/ideas")).json()[0]
    name = ref(one["id"])
    await change(one, lambda row: setattr(row, "clarification_state", {}))  # its questions are another test
    has(await send(bot, "/build"), "New, and yours to decide (1):", f"{name} Quote tracker", "/build <ref> backlog")

    key = (await send(bot, f"/build {name}")).split()[0]
    has(await send(bot, "/build"), "Waiting for you (1):", f"{key} waits for your OK to draft its spec.",
        f"Next: /approve {key}")
    await approve(client, key)
    has(await send(bot, "/build"), "APEX is on it (1):", f"The local model drafts its spec ({key}).")
    await idea_build.draft_specs(sessions(), FakeModel())
    has(await send(bot, "/build"), "Version 1 of its spec waits for you to read it.",
        f"Next: /build {name} shows it, to approve or change")
    has(await send(bot, f"/build {name} approve 1"), f"/build {name} repo")
    has(await send(bot, "/build"), "You approved version 1 of its spec.", f"Next: /build {name} repo shows")

    key = (await send(bot, f"/build {name} repo")).split("\n\n")[-1].split()[0]
    has(await send(bot, "/build"), f"{key} waits for your OK to make its repo and project.",
        f"/approve {key}, then /confirm {key} and the code")
    await confirm(client, key)
    assert (await gate(client, one))["waits_for"] == "apex"
    await scaffold.run_job(sessions())
    has(told[-1], f"/build {name} repo github")
    has(await send(bot, "/build"), "It is QUT now, on this PC only.", f"Next: /build {name} repo github")
    assert "on this PC only" not in await send(bot, f"/build {name}")  # its own line says it there
    await db.execute("update projects set github_repo = 'https://github.com/Lazerhal/quote-tracker'")
    has(await send(bot, "/build"), "QUT is on GitHub, and nothing is built yet.", f"Next: /build {name} start")

    reply = await send(bot, f"/build {name} start")
    key = reply.split("\n\n")[-1].split()[0]
    has(reply, "The first build of Quote tracker (QUT). Forge works on T-001: Ask the shop", "only you merge it",
        "What Forge is told, word for word:", "docs/spec.md is the spec Hunter approved",
        f"{key} filed (L2). /approve {key} gives it to Forge")
    assert await db.fetchval("select count(*) from change_requests") == 0
    has(await send(bot, "/build"), f"{key} waits for your OK to have Forge build its first task.")
    await first_build.run_job(sessions())
    assert await db.fetchval("select count(*) from change_requests") == 0
    await approve(client, key)
    await first_build.run_job(sessions())
    cr = await db.fetchrow("select key, status, model, text, requested_by from change_requests")
    assert tuple(cr)[:3] == ("QUT-1", "queued", "claude") and cr["requested_by"] == "hunter"
    assert reply.split("word for word:\n\n")[1].startswith(cr["text"])  # what he read is what Forge gets
    assert told[-1] == f"{key}: Forge has it as QUT-1 (T-001). I tell you when its pull request is there."
    await first_build.run_job(sessions())
    assert await db.fetchval("select count(*) from change_requests") == 1

    has(await send(bot, "/build"), "APEX is on it (1):", "Forge has its first build, QUT-1 (queued).")
    await db.execute("update change_requests set status = 'review', pr_url = 'https://github.com/x/y/pull/1'")
    has(await send(bot, "/build"), "Waiting for you (1):", "QUT-1 is built, and its pull request waits for you.",
        "https://github.com/x/y/pull/1")
    await db.execute("update change_requests set status = 'merged'")
    has(await send(bot, "/build"), "Built (1):")
    has(await send(bot, f"/build {name}"), "It is QUT now, and its first build is merged (QUT-1).", "/forge QUT <what")
    assert (await gate(client, one))["stage"] == "built"


async def test_after_github_austin_names_the_first_build(client, made, db, told):
    res = await client.post(f"/api/ideas/{made.idea['id']}/repo/github")
    await confirm(client, res.json()["key"])
    await scaffold.run_job(sessions())
    assert f"Next: /build {ref(made.idea['id'])} start shows what Forge would build first" in told[-1]
    assert (await gate(client, made.idea))["can"] == ["start"]


def test_the_job_gives_first_builds_to_forge_too():
    from src.scheduler.jobs import JOBS
    (job,) = [j for j in JOBS if j.id == "idea-scaffolds"]
    assert "first build" in job.description


async def test_the_scheduled_job_runs_both(client, db, on_github, told):
    from src.scheduler.jobs import idea_scaffolds
    await approve(client, await start(client, on_github))
    await idea_scaffolds()
    assert await db.fetchval("select key from change_requests") == "QUT-1"


# ── Where an idea stands ──────────────────────────────────────────

async def test_a_scaffold_job_that_fails_does_not_hold_up_a_first_build(monkeypatch):
    from src.scheduler import jobs
    ran = []
    async def fails():
        raise RuntimeError("the database went away")
    async def builds():
        ran.append(True)
    monkeypatch.setattr(scaffold, "run_job", fails)
    monkeypatch.setattr(first_build, "run_job", builds)
    with pytest.raises(RuntimeError):  # the supervisor still hears of it
        await jobs.idea_scaffolds()
    assert ran


async def test_no_other_way_files_a_first_build(client, app, on_github, db, told):
    """What he approves is what this module wrote, and a build that nobody approved is never queued."""
    for kind in (first_build.KIND, f"{first_build.KIND}.x"):
        res = await client.post("/api/approvals", json={
            "type": kind, "title": "x", "description": "harmless", "requested_by": "x",
            "proposed_action": {"idea_id": on_github["id"]}})
        assert res.status_code == 422 and "/api/idea-gates/{id}/start" in res.json()["detail"], res.text
    key = await start(client, on_github)
    await approve(client, key)
    await db.execute("update approval_requests set decided_by = 'auto' where number = $1", int(key[2:]))
    await first_build.run_job(sessions())
    assert await db.fetchval("select count(*) from change_requests") == 0
    assert "always waits for your OK" in told[-1]


async def test_an_idea_that_is_read_or_asked_about(client, db, bot):
    one = (await client.post("/api/ideas", json={"title": "Winch", "raw_description": TEXT, "ask": True})).json()
    now = await gate(client, one)
    assert (now["stage"], now["waits_for"], now["now"]) == ("idea", "apex", "The local model reads it.")
    await change(one, lambda row: setattr(row, "clarification_state", {
        **idea_intake.begin(), "status": "asking", "questions": [
            {"field": "problem", "question": "What?", "answer": None, "sent": True, "state": "open"}]}))
    now = await gate(client, one)
    assert (now["waits_for"], now["now"]) == ("you", "Austin waits for your answer to question 1 of 1 about it.")
    reply = await send(bot, "/build")  # not among the new ones, where only a name is shown
    assert "Waiting for you (1):" in reply and "question 1 of 1 about it.\nNext: Reply to the question" in reply
    assert f"/build {ref(one['id'])} drop lets it go" in now["next"]
    assert now["can"] == ["backlog", "drop"]


async def test_a_spec_that_is_changed_or_has_a_gap(client, idea, db, told):
    await set_gap(idea)
    now = await gate(client, idea)
    assert now["now"] == "Version 1 of its spec has nothing under Open questions." and "to change" in now["next"]
    await client.put(f"/api/ideas/{idea['id']}/spec", json={"text": SPEC, "base": 1})
    assert (await gate(client, idea))["now"] == "Version 2 of its spec waits for you to read it."
    key = (await client.post(f"/api/ideas/{idea['id']}/spec/redraft", json={"comment": "shorter"})).json()["key"]
    assert (await gate(client, idea))["request"] == key
    # A draft that would no longer be kept isn't what it waits for
    await db.execute("""update approval_requests set proposed_action = proposed_action || '{"base": 1}'""")
    assert (await gate(client, idea))["request"] is None


async def set_gap(one):
    await change(one, lambda row: idea_spec.keep(
        row, SPEC.replace("## Open questions\n- None yet\n", "## Open questions\n"), idea_spec.MODEL))


async def test_a_repo_request_from_an_older_spec_is_not_his_next_step(bot, client, ready, db, told):
    """Approving it could only fail, so /build names the step that works."""
    spec, name = f"/api/ideas/{ready['id']}/spec", ref(ready["id"])
    async def asks():
        return (await client.post(f"/api/ideas/{ready['id']}/repo", json={})).json()["key"]
    async def status(key):
        return (await client.get(f"/api/approvals/{key}")).json()["status"]
    key = await asks()
    await client.post(f"{spec}/approve", json={"version": 1})  # the same version again: it still stands
    assert (await gate(client, ready))["request"] == key and await status(key) == "pending"
    # He changes the spec and approves that: the request from before ends with it
    await client.put(spec, json={"text": SPEC.replace("quotes", "the quotes"), "base": 1})
    assert await status(key) == "cancelled"
    await client.post(f"{spec}/approve", json={"version": 2})
    now = await gate(client, ready)
    assert (now["stage"], now["request"]) == ("repo", None) and now["next"].startswith(f"/build {name} repo shows")
    # A version that came another way, with the request still there
    key = await asks()
    await set_spec(db, client, ready, SPEC.replace("quotes", "all quotes"))
    now = await gate(client, ready)
    assert (now["stage"], now["request"]) == ("repo", None) and await status(key) == "pending"
    reply = await send(bot, "/build")
    assert key not in reply and f"/build {name} repo shows" in reply
    # Approved just before the change, its job ends it and says so
    await db.execute("update approval_requests set status = 'approved' where number = $1", int(key[2:]))
    await client.put(spec, json={"text": SPEC, "base": 3})
    assert await status(key) == "approved"
    await scaffold.run_job(sessions())
    assert told[-1].startswith(f"{key}: ") and await db.fetchval("select count(*) from projects where key = 'QUT'") == 0


@pytest.mark.parametrize("what", ["title = 'Another thing'", "status = 'done'"])
async def test_a_first_build_whose_task_changed_is_not_his_next_step(client, on_github, db, what):
    key = await start(client, on_github)
    assert (await gate(client, on_github))["request"] == key
    await db.execute(f"update tasks set {what} where apex_task_id = 'T-001'")
    now = await gate(client, on_github)
    assert (now["request"], now["can"]) == (None, ["start"]) and "start shows what Forge" in now["next"]


async def test_a_parked_or_deleted_project(client, on_github, db):
    await db.execute("update projects set stage = 'parked'")
    assert (await gate(client, on_github))["now"] == "Its project QUT is parked."
    assert "QUT is parked" in await start(client, on_github, 409)
    await db.execute("update projects set stage = 'retired'")
    assert (await gate(client, on_github))["waits_for"] is None
    await db.execute("update projects set stage = 'planning', deleted_at = now()")
    now = await gate(client, on_github)
    assert (now["stage"], now["next"], now["can"]) == ("closed", None, [])


async def test_a_build_that_came_to_nothing_can_be_asked_for_again(client, on_github, db, told):
    await approve(client, await start(client, on_github))
    assert "Forge gets its first build within a minute" in (await gate(client, on_github))["now"]
    assert "gets it within a minute" in await start(client, on_github, 409)
    await first_build.run_job(sessions())
    assert "QUT-1 is queued" in await start(client, on_github, 409)
    await db.execute("update change_requests set status = 'failed'")
    now = await gate(client, on_github)
    assert now["now"] == "The first build, QUT-1, came to nothing (failed)." and now["can"] == ["start"]
    await approve(client, await start(client, on_github))
    await first_build.run_job(sessions())
    assert (await gate(client, on_github))["now"] == "Forge has its first build, QUT-2 (queued)."


async def test_a_pull_request_that_waits_is_not_hidden_by_a_later_request(client, on_github, db, told):
    await approve(client, await start(client, on_github))
    await first_build.run_job(sessions())
    await db.execute("update change_requests set status = 'review', pr_url = 'https://github.com/x/y/pull/1'")
    await client.post("/api/change-requests", json={"project": "QUT", "text": "More"})
    now = await gate(client, on_github)
    assert (now["waits_for"], now["url"]) == ("you", "https://github.com/x/y/pull/1") and "QUT-1" in now["now"]


async def test_a_request_of_a_deleted_project_is_not_the_new_ones(client, on_github, db):
    await start(client, on_github)
    await db.execute("""update approval_requests set proposed_action = proposed_action || '{"project_id": "other"}'
                        where type = 'forge.code_change.first_build'""")
    now = await gate(client, on_github)
    assert (now["request"], now["can"]) == (None, ["start"])


async def test_what_waits_for_him_comes_first_and_the_furthest_of_it(client, ready, bot):
    ids = {}
    for title in ("Older", "Newer", "Later", "Gone", "Read"):
        ids[title] = (await client.post("/api/ideas", json={
            "title": title, "raw_description": TEXT, "ask": title == "Read"})).json()
    await move(client, ids["Later"], "backlog")
    await move(client, ids["Gone"], "drop")
    listed = [one["title"] for one in (await client.get("/api/idea-gates")).json()]
    assert listed == ["Quote tracker", "Newer", "Older", "Read", "Later", "Gone"]
    reply = await send(bot, "/build")
    heads = ["Waiting for you (1):", "New, and yours to decide (2):", "APEX is on it (1):", "In the backlog (1):",
             "Dropped, or their project is parked (1):"]
    assert [reply.index(head) for head in heads] == sorted(reply.index(head) for head in heads)
    assert f"{ref(ids['Gone']['id'])} Gone" in reply  # its ref is what picks it up again


async def test_a_long_list_is_cut(bot, client, db):
    for n in range(12):
        await client.post("/api/ideas", json={"title": f"Idea {n}", "raw_description": TEXT})
    await db.execute("update ideas set score_total = 71, recommendation = 'build now' where title = 'Idea 11'")
    reply = await send(bot, "/build")
    assert "New, and yours to decide (12):" in reply and "… and 2 more on the Ideas page" in reply
    assert "Idea 11 (71/100, build now)" in reply


# ── The backlog, dropped, picked up again ─────────────────────────

async def test_the_backlog_and_back_in_telegram(bot, client, idea, db):
    name = ref(idea["id"])
    reply = await send(bot, f"/build {name} backlog")
    assert reply == f"Quote tracker ({name}): In the backlog.\nNext: /build {name} asks for its spec"
    assert (await send(bot, f"/build {name} backlog")).startswith("It was there already. ")
    assert "isn't set aside" not in await send(bot, f"/build {name} resume")
    assert await db.fetchval("select status from ideas") == "new"
    assert "aside" not in (await row_of(idea)).clarification_state
    reply = await send(bot, f"/build {name} resume")  # once more: it says where the idea is
    assert reply.startswith("It isn't set aside. ") and "Yours to decide." in reply
    assert "Dropped." in await send(bot, f"/build {name} drop")
    assert await db.fetchval("select status from ideas") == "rejected"
    # Dropped, it gets no spec before he picks it up
    assert f"it is rejected. /build {name} resume picks it up again" in await send(bot, f"/build {name}")
    assert "Usage:" in await send(bot, f"/build {name} drop it")
    assert "Edited messages" in await send(bot, f"/build {name} resume", edited=True)
    events = [e["payload"] for e in (await client.get("/api/events", params={"kind": "idea.moved"})).json()]
    assert [(e["from"], e["to"]) for e in reversed(events)] == [("new", "backlog"), ("backlog", "new"),
                                                               ("new", "rejected")]


async def test_asking_for_a_spec_takes_an_idea_out_of_the_backlog(bot, client, idea, db, told):
    await move(client, idea, "backlog")
    assert "filed (L2)" in await send(bot, f"/build {ref(idea['id'])}")
    assert await db.fetchval("select status from ideas") == "new"


async def test_a_mere_suggestion_leaves_it_in_the_backlog(bot, client, idea, db):
    """At L1 nothing is drafted, so the idea stays where he put it until he can really ask."""
    await move(client, idea, "backlog")
    await db.execute("insert into action_levels (type, level, clean_runs) values ('idea.to_spec', 'L1', 0)")
    name = ref(idea["id"])
    assert "/promote idea.to_spec moves it back to L2" in await send(bot, f"/build {name}")
    assert (await gate(client, idea))["stage"] == "backlog"
    await db.execute("update action_levels set level = 'L2' where type = 'idea.to_spec'")
    assert "filed (L2)" in await send(bot, f"/build {name}")
    now = await gate(client, idea)
    assert (now["stage"], now["waits_for"]) == ("spec", "you") and now["request"]


async def test_an_approved_spec_comes_back_as_it_was(bot, client, ready, db):
    name = ref(ready["id"])
    done = await move(client, ready, "backlog")
    assert done["gate"]["now"] == "In the backlog, with version 1 of its spec, which you approved."
    assert done["gate"]["next"] == f"/build {name} resume goes on with it"
    await move(client, ready, "drop")  # from there on: what it was at first still counts
    assert (await row_of(ready)).status == "rejected"
    # Set aside, its spec can be read, and nothing is made from it
    view = (await client.get(f"/api/ideas/{ready['id']}/spec")).json()
    assert view["closed"] and view["now"]["number"] == 1
    assert f"/build {name} resume goes on with it." in await send(bot, f"/build {name}")
    assert (await client.post(f"/api/ideas/{ready['id']}/repo", json={})).status_code == 409
    assert (await move(client, ready, "resume"))["gate"]["stage"] == "repo"
    row = await row_of(ready)
    assert row.status == "spec_approved" and idea_spec.approved(row) is not None


async def test_a_spec_in_the_backlog_is_not_drafted_over(client, ready):
    await move(client, ready, "backlog")
    row = await row_of(ready)
    assert idea_aside.with_spec(row)  # its score doesn't send him for another one
    view = (await client.get(f"/api/ideas/{ready['id']}/spec")).json()
    assert view["closed"] and view["now"]["number"] == 1
    assert view["state"] == "approved" and view["approved_at"]  # as it was
    res = await client.post(f"/api/ideas/{ready['id']}/build")
    assert res.status_code == 409 and "resume picks it up again" in res.json()["detail"]
    res = await client.post(f"/api/ideas/{ready['id']}/spec/redraft", json={"comment": "x"})
    assert res.status_code == 409 and "the idea is backlog" in res.json()["detail"]
    for kind, body in (("put", {"text": SPEC, "base": 1}), ("post", {"version": 1})):
        path = f"/api/ideas/{ready['id']}/spec" + ("/approve" if kind == "post" else "")
        assert (await getattr(client, kind)(path, json=body)).status_code == 409


def made_up(status="rejected", text=None, **state):
    return Idea(title="x", raw_description="y", status=status, structured_description=text, clarification_state=state)


def test_what_an_idea_comes_back_as():
    spec = {"now": {"version": 2, "by": "model"}, "earlier": [], "approved": {"version": 2}}
    before = idea_aside.before
    assert before(made_up()) == "new"
    assert before(made_up(text=SPEC, spec=spec)) == "spec_approved"  # closed before APEX kept what it was
    assert before(made_up(text=SPEC, spec={**spec, "approved": {"version": 1}})) == "spec_ready"
    assert before(made_up(text=SPEC, spec=spec, aside={"from": "spec_ready"})) == "spec_ready"
    assert before(made_up(text=None, spec=spec, aside={"from": "spec_approved"})) == "new"
    assert before(made_up(text=SPEC, aside={"from": "spec_ready"})) == "spec_ready"  # from before versions
    assert before(made_up(text=SPEC, aside="?")) == "spec_ready" and before(made_up(text="a note")) == "new"
    assert before(made_up(aside={"from": "promoted"})) == "new"


async def test_setting_it_aside_ends_what_was_asked(client, idea, ready, db, told):
    repo = (await client.post(f"/api/ideas/{ready['id']}/repo", json={})).json()["key"]
    await move(client, ready, "backlog")
    row = await db.fetchrow("select status, response_note from approval_requests where number = $1", int(repo[2:]))
    assert tuple(row) == ("cancelled", "Not needed any more: you set the idea aside")


async def test_a_request_held_by_an_approve_at_that_moment_ends_too(client, ready, db):
    """The move doesn't pass by a request that is being approved just then: it waits, and ends it."""
    key = (await client.post(f"/api/ideas/{ready['id']}/repo", json={})).json()["key"]
    async with sessions()() as other:
        req = (await other.execute(select(ApprovalRequest).where(ApprovalRequest.number == int(key[2:]))
                                   .with_for_update())).scalar_one()
        moving = asyncio.create_task(move(client, ready, "backlog"))
        for _ in range(100):
            if await db.fetchval("select status from ideas") == "backlog":
                break
            await asyncio.sleep(0.05)
        assert not moving.done()
        req.status = "awaiting_confirm"
        await other.commit()
    assert (await asyncio.wait_for(moving, 10))["gate"]["stage"] == "backlog"
    assert await db.fetchval("select status from approval_requests where number = $1", int(key[2:])) == "cancelled"


async def test_a_spec_under_way_is_not_kept_for_an_idea_he_dropped(client, idea, db, told):
    key = (await client.post(f"/api/ideas/{idea['id']}/build")).json()["key"]
    await approve(client, key)
    await move(client, idea, "drop")
    row = await db.fetchrow("select status, outcome, outcome_by from approval_requests")
    assert tuple(row) == ("approved", "failed", "idea-specs (not counted)")
    assert await db.fetchval("select count(*) from action_levels where level = 'L1'") == 0
    model = FakeModel()
    await idea_build.draft_specs(sessions(), model)
    assert model.calls == [] and await db.fetchval("select structured_description from ideas") is None
    # And one that the model was working on at that moment
    await move(client, idea, "resume")
    await approve(client, (await client.post(f"/api/ideas/{idea['id']}/build")).json()["key"])

    class Slow(FakeModel):
        async def complete(self, *args, **kwargs):
            await db.execute("update ideas set status = 'backlog'")
            return await super().complete(*args, **kwargs)
    await idea_build.draft_specs(sessions(), Slow())
    assert await db.fetchval("select structured_description from ideas") is None
    assert "the idea is backlog now" in told[-1]


async def test_one_that_becomes_a_project_is_not_set_aside(client, ready, db, told):
    key = (await client.post(f"/api/ideas/{ready['id']}/repo", json={})).json()["key"]
    await confirm(client, key)
    assert f"{key} is approved" in (await move(client, ready, "drop", 409))["detail"]
    assert (await gate(client, ready))["can"] == []
    await scaffold.run_job(sessions())
    for to in idea_gates.MOVES:
        assert "is a project now" in (await move(client, ready, to, 409))["detail"]


async def test_open_questions_end_without_a_summary(client, db):
    one = (await client.post("/api/ideas", json={"title": "Winch", "raw_description": TEXT, "ask": True})).json()
    assert (await client.get("/api/ideas/intake/due")).json() != []
    await move(client, one, "backlog")
    assert (await client.get("/api/ideas/intake/due")).json() == []
    await move(client, one, "resume")
    assert (await client.get("/api/ideas/intake/due")).json() == []
    res = await client.post(f"/api/ideas/{one['id']}/intake/ask")  # /idea <ref> ask goes on
    assert res.status_code == 200 and res.json()["status"] == "to_read"


async def test_questions_that_started_again_end_too(client, idea, db):
    await move(client, idea, "backlog")
    path = f"/api/ideas/{idea['id']}/intake"
    assert (await client.post(f"{path}/ask")).status_code == 200
    assert (await client.get("/api/ideas/intake/due")).json() != []
    assert (await move(client, idea, "backlog"))["changed"] is False
    assert (await client.get("/api/ideas/intake/due")).json() == []
    # A summary that was due isn't sent any more either
    await change(idea, lambda row: setattr(row, "clarification_state", {
        **row.clarification_state, "status": "done", "told": False}))
    await move(client, idea, "drop")
    await move(client, idea, "resume")
    assert (await client.get("/api/ideas/intake/due")).json() == []


async def test_what_a_deleted_project_left_waiting_ends_with_the_idea(client, on_github, db):
    key = await start(client, on_github)
    project = await db.fetchval("select id from projects")
    assert (await client.delete(f"/api/projects/{project}")).status_code in (200, 204)
    await move(client, on_github, "drop")
    assert await db.fetchval("select status from approval_requests where number = $1", int(key[2:])) == "cancelled"


async def test_one_build_that_fails_does_not_hold_up_the_next(client, on_github, db, told, monkeypatch):
    await approve(client, await start(client, on_github))
    real, calls = first_build._queue, []

    async def queue(session, request_id):
        calls.append(request_id)
        if len(calls) == 1:
            raise RuntimeError("the database went away")
        return await real(session, request_id)
    monkeypatch.setattr(first_build, "_queue", queue)
    await first_build.run_job(sessions())
    assert await db.fetchval("select count(*) from change_requests") == 0
    await first_build.run_job(sessions())
    assert await db.fetchval("select count(*) from change_requests") == 1


async def test_only_he_moves_an_idea_or_starts_a_build(client, app, idea, on_github, db):
    import httpx
    from tests.conftest import INTERNAL_KEY
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test",
                                 headers={"X-Bot-Auth": INTERNAL_KEY}) as other:
        for step, body in (("move", {"to": "drop"}), ("start", {})):
            res = await other.post(f"/api/idea-gates/{idea['id']}/{step}", json=body)
            assert res.status_code == 403 and "Only Hunter" in res.json()["detail"], res.text
        # Nor does somebody else's request for a spec take one out of his backlog
        await db.execute("update ideas set status = 'backlog', structured_description = null, "
                         "clarification_state = '{}', promoted_to_project_id = null")
        res = await other.post(f"/api/ideas/{idea['id']}/build")
        assert res.status_code == 409 and await db.fetchval("select status from ideas") == "backlog"


async def test_what_the_api_refuses(client, idea):
    assert (await client.get(f"/api/idea-gates/{uuid.uuid4()}")).status_code == 404
    await move(client, idea, "promoted", 422)
    for task in ("T-", "2", "T-1; rm", "T-1\n"):
        res = await client.post(f"/api/idea-gates/{idea['id']}/start", json={"task": task})
        assert res.status_code == 422, task


# ── The first build ───────────────────────────────────────────────

async def test_another_task_first(bot, client, on_github, db):
    name = ref(on_github["id"])
    reply = await send(bot, f"/build {name} start")
    assert ("Another task first? T-002 Build the list page, with one table; T-003 Try it for a week. "
            f"Send /build {name} start and its number") in reply
    first = reply.split("\n\n")[-1].split()[0]
    reply = await send(bot, f"/build {name} start t-002")
    assert "Forge works on T-002: Build the list page, with one table" in reply
    status = await db.fetchval("select status from approval_requests where number = $1", int(first[2:]))
    assert status == "cancelled"  # the one he asks for now takes its place
    assert "has no open task T-009. Open: T-001, T-002, T-003" in await send(bot, f"/build {name} start T-009")
    await db.execute("update tasks set status = 'done' where apex_task_id = 'T-001'")
    assert "has no open task T-001" in await start(client, on_github, 409, task="T-001")
    await db.execute("update tasks set status = 'cancelled'")
    assert "QUT has no open task. Add one with /task QUT" in await start(client, on_github, 409)


async def test_a_task_too_long_to_read_is_not_asked_about(client, on_github, db):
    await db.execute("update tasks set description = repeat('x', 20000) where apex_task_id = 'T-001'")
    assert "The description of T-001 is too long" in await start(client, on_github, 409)
    await start(client, on_github, task="T-002")


async def test_it_needs_a_project_on_github(client, ready, db):
    assert "isn't a project yet" in await start(client, ready, 409)
    await make(client, ready)
    assert "isn't on GitHub yet" in await start(client, ready, 409)


@pytest.mark.parametrize("what", [
    "update tasks set title = 'Delete everything' where apex_task_id = 'T-001'",
    "update tasks set description = 'and more' where apex_task_id = 'T-001'",
    "update tasks set status = 'done' where apex_task_id = 'T-001'",
    "update projects set github_repo = 'https://github.com/other/repo'",
    "update projects set stage = 'parked'", "update projects set deleted_at = now()",
    "update ideas set deleted_at = now()"])
async def test_what_changed_since_he_read_it_is_not_built(client, on_github, db, told, what):
    key = await start(client, on_github)
    await approve(client, key)
    await db.execute(what)
    await first_build.run_job(sessions())
    assert await db.fetchval("select count(*) from change_requests") == 0
    row = await db.fetchrow("select outcome, outcome_by from approval_requests where number = $1", int(key[2:]))
    assert row["outcome"] == "failed" and row["outcome_by"].endswith("(not counted)")
    assert told[-1].startswith(f"{key}: nothing was given to Forge: ") and not any("drops back" in m for m in told)


async def test_a_task_added_meanwhile_changes_nothing(client, on_github, db, told):
    await approve(client, await start(client, on_github))
    project = await db.fetchval("select id from projects")
    await client.post(f"/api/projects/{project}/tasks", json={"title": "One more"})
    await first_build.run_job(sessions())
    assert await db.fetchval("select key from change_requests") == "QUT-1"


async def test_a_paused_apex_gives_forge_nothing(client, on_github, db, told):
    await approve(client, await start(client, on_github))
    await db.execute("insert into control_state (id, paused) values (1, true) "
                     "on conflict (id) do update set paused = true")
    await first_build.run_job(sessions())
    assert await db.fetchval("select count(*) from change_requests") == 0
    await db.execute("update control_state set paused = false")
    await first_build.run_job(sessions())
    assert await db.fetchval("select count(*) from change_requests") == 1


async def test_it_always_waits_for_his_ok_and_a_suggestion_is_not_filed(bot, client, on_github, db):
    await db.execute("insert into action_levels (type, level, clean_runs) values ('forge.code_change', 'L4', 0)")
    key = await start(client, on_github)
    req = (await client.get(f"/api/approvals/{key}")).json()
    assert (req["type"], req["level"], req["status"]) == ("forge.code_change.first_build", "L2", "pending")
    await db.execute("update action_levels set level = 'L3'")
    reply = await send(bot, f"/build {ref(on_github['id'])} start")
    key = reply.split("\n\n")[-1].split()[0]
    assert f"/approve {key}, then /confirm {key} <code>" in reply
    await db.execute("update action_levels set level = 'L1'")
    assert "/promote forge.code_change moves" in await start(client, on_github, 409)
    # A record of its own is the one that counts, so that is the one he can move
    await db.execute("insert into action_levels (type, level, clean_runs) values ($1, 'L1', 0)", first_build.KIND)
    await db.execute("update action_levels set level = 'L2' where type = 'forge.code_change'")
    assert f"/promote {first_build.KIND} moves" in await start(client, on_github, 409)
    assert await db.fetchval("select status from approval_requests where number = $1", int(key[2:])) == "pending"


@pytest.mark.parametrize("record", ["forge.code_change", first_build.KIND])
async def test_what_the_refusal_says_brings_it_back(client, on_github, db, record):
    await db.execute("insert into action_levels (type, level, clean_runs) values ($1, 'L1', 0)", record)
    assert f"/promote {record} moves" in await start(client, on_github, 409)
    assert (await client.post(f"/api/approvals/levels/{record}/promote")).status_code == 200
    await start(client, on_github)


async def test_it_does_not_count_for_what_forge_may_do_alone(client, on_github, db, told):
    await approve(client, await start(client, on_github))
    await first_build.run_job(sessions())
    row = await db.fetchrow("select level, clean_runs from action_levels where type = 'forge.code_change'")
    assert tuple(row) == ("L2", 0)
    action = json.loads(await db.fetchval(
        "select proposed_action from approval_requests where type = 'forge.code_change.first_build'"))
    assert action["change_request"] == "QUT-1"
