"""Austin's /recommend, /weekly and /build, the weekly numbers (GET /api/weekly), and the idea
specs /build asks for (src/idea_build.py)."""
import uuid

import pytest

from src import idea_build
from tests.test_approvals import told  # noqa: F401 (fixture)
from tests.test_austin_projects import apx, bot, send  # noqa: F401 (fixtures)


async def add_finding(db, project, title="Add a sitemap", severity="medium", status="new",
                      action=None, age_hours=1):
    finding_id = uuid.uuid4()
    await db.execute(
        """insert into recommendations
               (id, project_id, type, severity, title, rationale, status, generated_at,
                suggested_action)
           values ($1, $2, 'seo', $3, $4, 'why', $5, now() - make_interval(hours => $6), $7)""",
        finding_id, uuid.UUID(project["id"]), severity, title, status, age_hours, action)
    return finding_id


def ref(item_id) -> str:
    return str(item_id).replace("-", "")[:6]


# ── /recommend ────────────────────────────────────────────────────

async def test_recommend_lists_open_findings_most_severe_first(bot, apx, client, db):
    assert (await send(bot, "/recommend")).startswith("Open findings: none.\nFindings come from Sentry")
    ggd = (await client.post("/api/projects", json={"name": "Gear Game", "type": "saas",
                                                    "key": "GGD"})).json()
    # The high one is older: newest first would list the low one first
    high = await add_finding(db, ggd, "Fix the broken checkout", severity="high",
                             action="Roll back the last deploy", age_hours=5)
    low = await add_finding(db, apx, "Tidy the footer", severity="low")
    await add_finding(db, apx, "Old one", status="done")
    reply = await send(bot, "/recommend")
    assert reply.startswith("Open findings (2):\n")
    assert f"{ref(high)} [high, new] GGD: Fix the broken checkout\nDo: Roll back" in reply
    assert f"{ref(low)} [low, new] APX: Tidy the footer" in reply
    assert reply.index(ref(high)) < reply.index(ref(low)) and "Old one" not in reply
    reply = await send(bot, "/recommend apx")
    assert reply.startswith("Open findings for APEX Control (1):") and "GGD" not in reply
    assert "No project with the key ZZZ" in await send(bot, "/recommend ZZZ")


async def test_recommend_marks_a_finding_by_its_ref(bot, apx, db):
    finding = await add_finding(db, apx)
    assert await send(bot, f"/recommend {ref(finding).upper()} in_progress") == (
        f"{ref(finding)} marked in-progress: Add a sitemap")
    assert await db.fetchval("select status from recommendations") == "in-progress"
    # A closed one can still be found, and opened again
    await send(bot, f"/recommend {ref(finding)} done")
    assert await send(bot, f"/recommend {ref(finding)[:4]} new") == (
        f"{ref(finding)} marked new: Add a sitemap")
    assert "Usage:" in await send(bot, f"/recommend {ref(finding)} maybe")
    assert "not a finding ref" in await send(bot, "/recommend xyz done")
    assert "No finding" in await send(bot, "/recommend ffffff done")
    # A full id is marked directly
    assert await send(bot, f"/recommend {finding} reviewed") == (
        f"{ref(finding)} marked reviewed: Add a sitemap")
    assert "404" in await send(bot, f"/recommend {uuid.uuid4()} done")
    await send(bot, f"/recommend {ref(finding)} new")
    assert "Edited messages" in await send(bot, f"/recommend {ref(finding)} done", edited=True)
    assert await db.fetchval("select status from recommendations") == "new"


# ── /weekly ───────────────────────────────────────────────────────

async def test_weekly_counts_the_last_days(bot, apx, client, db):
    empty = await send(bot, "/weekly")
    assert empty.startswith("Last 7 days (") and "Nothing changed in any project." in empty
    path = f"/api/projects/{apx['id']}/tasks"
    for title in ("Fix the header", "Write tests", "Ship it"):
        await client.post(path, json={"title": title})
    tasks = {t["title"]: t["id"] for t in await db.fetch("select id, title from tasks")}
    await client.patch(f"{path}/{tasks['Ship it']}", json={"status": "done"})
    await client.post(f"/api/projects/{apx['id']}/notes", json={"content": "a note"})
    await client.post("/api/ideas", json={"title": "An idea", "raw_description": "Do it"})
    await add_finding(db, apx)
    await add_finding(db, apx, "Too old", age_hours=24 * 10)
    # A project with nothing in the week is left out
    await client.post("/api/projects", json={"name": "Quiet", "type": "saas", "key": "QQ"})
    week = (await client.get("/api/weekly")).json()
    (row,) = week["projects"]
    assert (row["key"], row["tasks_done"], row["tasks_added"], row["notes"],
            row["findings_new"]) == ("APX", 1, 3, 1, 1)
    assert row["tasks_done_titles"] == [{"apex_task_id": "T-003", "title": "Ship it"}]
    assert week["ideas_logged"] == 1 and week["days"] == 7
    reply = await send(bot, "/weekly")
    assert ("APEX Control (APX): 1 task done, 3 tasks added, 1 note, 1 new finding\n"
            "✓ T-003 Ship it") in reply
    assert "Ideas logged: 1\nApprovals: 0 approved by you, 0 automatic" in reply
    assert "Model calls: 0 (0 failed), $0.00" in reply
    assert (await client.get("/api/weekly", params={"days": 32})).status_code == 422
    for wrong in ("/weekly 0", "/weekly 32", "/weekly two", "/weekly 7 more", "/weekly ²"):
        assert (await send(bot, wrong)).startswith("Usage:"), wrong


async def test_weekly_counts_findings_only_in_the_window(client, apx, db):
    await add_finding(db, apx, "Three days old", age_hours=72)
    assert (await client.get("/api/weekly", params={"days": 2})).json()["projects"] == []
    (row,) = (await client.get("/api/weekly", params={"days": 4})).json()["projects"]
    assert row["findings_new"] == 1


# ── /build ────────────────────────────────────────────────────────

SPEC = ("## Problem\nIt is hard.\n## Who it is for\nThe shop.\n## Core features for a first "
        "version\n- Quotes\n## Out of scope for now\nNone.\n## Technical approach\n- One page\n"
        "## Open questions\n- None yet\n## First three steps\n1. Ask the shop")


class FakeModel:
    def __init__(self, answer=SPEC, fail=None):
        self.answer, self.fail, self.calls = answer, fail, []

    async def complete(self, system, user, *, task_type, sensitive, **kwargs):
        self.calls.append((user, task_type, sensitive))
        if self.fail is not None:
            from src.llm import ProviderError
            raise ProviderError(self.fail)
        return self.answer


@pytest.fixture
async def idea(client):
    res = await client.post("/api/ideas", json={"title": "Quote tracker",
                                                "raw_description": "Track machine shop quotes"})
    assert res.status_code == 201, res.text
    return res.json()


def sessions():
    from src.db.session import AsyncSessionLocal
    return AsyncSessionLocal


async def test_build_lists_ideas_and_files_a_spec_request(bot, idea, client, db, told):
    assert (await send(bot, "/build")).startswith(
        f"New, and yours to decide (1):\n{ref(idea['id'])} Quote tracker\n/build <ref> asks for a spec")
    reply = await send(bot, f"/build {ref(idea['id'])}")
    assert reply.startswith("A-") and " filed (L2): draft a build spec for Quote tracker" in reply
    key = reply.split()[0]
    req = await db.fetchrow("select type, level, status, proposed_action from approval_requests")
    assert (req["type"], req["level"], req["status"]) == ("idea.to_spec", "L2", "pending")
    assert f'"idea_id": "{idea["id"]}"' in req["proposed_action"]
    # Asked again while it waits: no second request
    assert f"waits for your OK: /approve {key}" in await send(bot, f"/build {ref(idea['id'])}")
    assert await db.fetchval("select count(*) from approval_requests") == 1
    assert "Edited messages" in await send(bot, f"/build {ref(idea['id'])}", edited=True)
    assert "No idea" in await send(bot, "/build abcdef")


async def test_an_approved_spec_is_drafted_kept_and_shown(bot, idea, client, db, told):
    key = (await send(bot, f"/build {ref(idea['id'])}")).split()[0]
    model = FakeModel()
    # Not approved yet: nothing is drafted
    await idea_build.draft_specs(sessions(), model)
    assert model.calls == []
    assert (await client.post(f"/api/approvals/{key}/approve")).status_code == 200
    await idea_build.draft_specs(sessions(), model)
    (call,) = model.calls
    assert call[1:] == ("idea.spec", True) and "Track machine shop quotes" in call[0]
    row = await db.fetchrow("select status, structured_description from ideas")
    assert tuple(row) == ("spec_ready", SPEC)
    assert await db.fetchval("select outcome from approval_requests") == "ok"
    assert any(m.startswith(f"Spec ready for the idea {ref(idea['id'])}") for m in told)
    assert (await client.get("/api/weekly")).json()["approvals"]["approved"] == 1
    reply = await send(bot, f"/build {ref(idea['id'])}")
    assert reply.startswith("Build spec for Quote tracker") and "It is hard." in reply
    assert f"/build {ref(idea['id'])} approve 1" in reply
    # Done once: another round asks nothing
    await idea_build.draft_specs(sessions(), model)
    assert len(model.calls) == 1
    res = await client.post(f"/api/ideas/{idea['id']}/build")
    assert res.status_code == 409 and "spec is ready" in res.json()["detail"]


async def approved_build(bot, client, idea) -> str:
    key = (await send(bot, f"/build {ref(idea['id'])}")).split()[0]
    assert (await client.post(f"/api/approvals/{key}/approve")).status_code == 200
    return key


async def test_a_spec_the_model_cannot_draft_is_tried_again_then_ends_uncounted(
        bot, idea, client, db, told):
    await approved_build(bot, client, idea)
    model = FakeModel(fail="local timed out")
    await idea_build.draft_specs(sessions(), model)
    assert await db.fetchval("select outcome from approval_requests") is None
    assert await db.fetchval("select proposed_action->>'tries' from approval_requests") == "1"
    again = await client.post(f"/api/ideas/{idea['id']}/build")
    assert "waits for the local model" in again.json()["detail"]
    for _ in range(idea_build.MAX_TRIES - 1):
        await idea_build.draft_specs(sessions(), model)
    assert len(model.calls) == idea_build.MAX_TRIES
    row = await db.fetchrow("select outcome, outcome_by from approval_requests")
    assert row["outcome"] == "failed" and row["outcome_by"].startswith("idea-specs")
    # Not counted: idea.to_spec keeps its level and record
    levels = {t["type"]: t for t in (await client.get("/api/approvals/levels")).json()}
    assert (levels["idea.to_spec"]["level"], levels["idea.to_spec"]["clean_runs"]) == ("L2", 0)
    assert any("no spec drafted" in m and "12 tries" in m for m in told)
    assert await db.fetchval("select status from ideas") == "new"
    # Over: no more tries
    await idea_build.draft_specs(sessions(), model)
    assert len(model.calls) == idea_build.MAX_TRIES


async def test_an_idea_the_model_fails_on_does_not_hold_up_the_next(bot, client, db, told):
    ideas = []
    for title in ("First idea", "Second idea"):
        ideas.append((await client.post("/api/ideas", json={
            "title": title, "raw_description": title})).json())
        await approved_build(bot, client, ideas[-1])

    class FailsOnFirst(FakeModel):
        async def complete(self, system, user, **kwargs):
            if "First idea" in user:
                from src.llm import ProviderError
                raise ProviderError("refused")
            return await super().complete(system, user, **kwargs)
    await idea_build.draft_specs(sessions(), FailsOnFirst())
    rows = dict(await db.fetch("select title, status from ideas"))
    assert rows == {"First idea": "new", "Second idea": "spec_ready"}


async def test_a_held_gpu_stops_the_round_without_counting_a_try(bot, idea, client, db, told):
    await approved_build(bot, client, idea)
    second = (await client.post("/api/ideas", json={"title": "Second", "raw_description": "x"})).json()
    await approved_build(bot, client, second)

    class Held(FakeModel):
        async def complete(self, *args, **kwargs):
            from src.llm import GpuHeldError
            self.calls.append(args)
            raise GpuHeldError("gaming")
    model = Held()
    for _ in range(idea_build.MAX_TRIES + 1):
        await idea_build.draft_specs(sessions(), model)
    # One call a round: the second idea waits behind the hold
    assert len(model.calls) == idea_build.MAX_TRIES + 1
    rows = await db.fetch("select outcome, proposed_action->>'tries' as tries "
                          "from approval_requests")
    assert [(r["outcome"], r["tries"]) for r in rows] == [(None, None)] * 2


async def test_an_idea_moved_on_while_the_spec_is_drafted_is_left_as_it_is(bot, idea, client,
                                                                           db, told):
    await approved_build(bot, client, idea)

    class MovesIt(FakeModel):
        async def complete(self, *args, **kwargs):
            await db.execute("update ideas set status = 'archived'")
            return await super().complete(*args, **kwargs)
    await idea_build.draft_specs(sessions(), MovesIt())
    row = await db.fetchrow("select status, structured_description from ideas")
    assert tuple(row) == ("archived", None)
    assert await db.fetchval("select outcome from approval_requests") == "failed"
    assert any("the idea is archived now" in m for m in told)


async def test_no_spec_is_drafted_while_apex_is_paused(bot, idea, client, told):
    await approved_build(bot, client, idea)
    assert (await client.post("/api/control/pause")).status_code == 200
    model = FakeModel()
    await idea_build.draft_specs(sessions(), model)
    assert model.calls == []


async def test_a_deleted_idea_ends_its_request(bot, idea, client, db, told):
    await approved_build(bot, client, idea)
    await db.execute("update ideas set deleted_at = now()")
    await idea_build.draft_specs(sessions(), FakeModel())
    assert await db.fetchval("select outcome from approval_requests") == "failed"
    assert (await client.post(f"/api/ideas/{idea['id']}/build")).status_code == 404


def test_the_new_commands_are_in_the_bot_and_botfather_s_list():
    from src.telegram_bot import bot as module
    readme = open("README.md", encoding="utf-8").read()
    for name in ("recommend", "weekly", "build"):
        assert name in module.COMMANDS
        assert f"\n{name} - " in readme


def test_the_idea_specs_job_is_scheduled():
    from src.scheduler.jobs import JOBS
    (job,) = [j for j in JOBS if j.id == "idea-specs"]
    assert job.run.__name__ == "idea_specs"


async def test_an_l1_spec_request_does_not_block_the_idea(bot, idea, client, db, told):
    """After a failure drops idea.to_spec to L1, APEX never drafts: /build says so, and the
    approved L1 request doesn't count as one under way."""
    await db.execute("insert into action_levels (type, level, clean_runs) values "
                     "('idea.to_spec', 'L1', 0)")
    reply = await send(bot, f"/build {ref(idea['id'])}")
    assert "is at L1 (suggest only)" in reply and "/promote idea.to_spec" in reply
    assert reply.endswith(f"\n/build {ref(idea['id'])}")  # to copy as it stands
    key = reply.split()[0]
    assert (await client.post(f"/api/approvals/{key}/approve")).status_code == 200
    model = FakeModel()
    await idea_build.draft_specs(sessions(), model)
    assert model.calls == []
    # A pending L1 one doesn't hold up the next either: it is replaced
    res = await client.post(f"/api/ideas/{idea['id']}/build")
    assert res.status_code == 201 and res.json()["level"] == "L1"
    res = await client.post(f"/api/ideas/{idea['id']}/build")
    assert res.status_code == 201
    statuses = [r["status"] for r in await db.fetch(
        "select status from approval_requests order by number")]
    assert statuses == ["approved", "cancelled", "pending"]


async def test_only_hunter_s_own_spec_request_is_approved_at_once(bot, idea, client, db, anon):
    from tests.conftest import INTERNAL_KEY
    await db.execute("insert into action_levels (type, level, clean_runs) values "
                     "('idea.to_spec', 'L4', 0)")
    res = await anon.post(f"/api/ideas/{idea['id']}/build", headers={"X-Bot-Auth": INTERNAL_KEY})
    assert (res.status_code, res.json()["status"]) == (201, "pending")
    await db.execute("update approval_requests set status = 'cancelled'")
    res = await client.post(f"/api/ideas/{idea['id']}/build")
    assert (res.status_code, res.json()["status"]) == (201, "approved")



async def test_build_names_the_confirm_step_at_l3(bot, idea, db):
    await db.execute("insert into action_levels (type, level, clean_runs) values "
                     "('idea.to_spec', 'L3', 0)")
    reply = await send(bot, f"/build {ref(idea['id'])}")
    assert " filed (L3)" in reply and "then /confirm A-" in reply


@pytest.mark.parametrize("answer, fail", [("\x00 \n", None), ("", None), (None, ""),
                                          ("I can't help with that.", None),
                                          ("## Problem\nOnly one section.", None)])
async def test_a_blank_answer_is_a_failed_try(bot, idea, client, db, told, answer, fail):
    await approved_build(bot, client, idea)
    await idea_build.draft_specs(sessions(), FakeModel(answer=answer, fail=fail))
    row = await db.fetchrow("select status, structured_description from ideas")
    assert tuple(row) == ("new", None)
    assert await db.fetchval("select proposed_action->>'tries' from approval_requests") == "1"


async def test_a_nul_in_the_spec_is_dropped(bot, idea, client, db, told):
    await approved_build(bot, client, idea)
    with_nul = "\x00" + SPEC.replace("\n", "\x00\n", 1)
    await idea_build.draft_specs(sessions(), FakeModel(answer=with_nul))
    assert await db.fetchval("select structured_description from ideas") == SPEC


async def test_any_draft_error_counts_a_try_and_long_ideas_are_cut(bot, client, db, told):
    idea = (await client.post("/api/ideas", json={"title": "Long", "raw_description": "y" * 20_000})).json()
    await approved_build(bot, client, idea)

    class Breaks(FakeModel):
        async def complete(self, system, user, **kwargs):
            self.calls.append(user)
            raise RuntimeError("unexpected")
    model = Breaks()
    await idea_build.draft_specs(sessions(), model)
    assert await db.fetchval("select proposed_action->>'tries' from approval_requests") == "1"
    assert len(model.calls[0]) < idea_build.RAW_CHARS + 100


def test_storable_text_has_no_nul_or_lone_surrogate():
    assert idea_build.storable(" a\x00b\ud800c ") == "abc"


async def test_a_pause_while_the_model_works_keeps_nothing(bot, idea, client, db, told):
    await approved_build(bot, client, idea)

    class PausesIt(FakeModel):
        async def complete(self, *args, **kwargs):
            await db.execute("insert into control_state (id, paused) values (1, true) "
                             "on conflict (id) do update set paused = true")
            return await super().complete(*args, **kwargs)
    await idea_build.draft_specs(sessions(), PausesIt())
    row = await db.fetchrow("select status, structured_description from ideas")
    assert tuple(row) == ("new", None)
    assert await db.fetchval("select outcome from approval_requests") is None


async def test_the_idea_list_leaves_the_spec_out(client, idea, db):
    await db.execute("update ideas set structured_description = 'long spec'")
    (listed,) = (await client.get("/api/ideas")).json()
    assert "structured_description" not in listed
    one = (await client.get(f"/api/ideas/{idea['id']}")).json()
    assert one["structured_description"] == "long spec"


async def test_a_busy_gpu_counts_no_try_but_ends_after_a_day(bot, idea, client, db, told,
                                                             monkeypatch):
    monkeypatch.setattr(idea_build, "MAX_BUSY_ROUNDS", 3)
    await approved_build(bot, client, idea)

    class Busy(FakeModel):
        async def complete(self, *args, **kwargs):
            from src.llm import GpuBusyError
            self.calls.append(args)
            raise GpuBusyError("no turn on the GPU: waited for the night batch")
    for _ in range(2):
        await idea_build.draft_specs(sessions(), Busy())
    row = await db.fetchrow("select outcome, proposed_action->>'tries' as tries, "
                            "proposed_action->>'busy' as busy from approval_requests")
    assert (row["outcome"], row["tries"], row["busy"]) == (None, None, "2")
    await idea_build.draft_specs(sessions(), Busy())
    assert await db.fetchval("select outcome from approval_requests") == "failed"
    assert any("the GPU had no turn" in m for m in told)


def test_a_spec_needs_most_of_its_sections():
    assert idea_build.looks_like_spec(SPEC)
    assert not idea_build.looks_like_spec("## Problem\nNo.\n## Open questions\n- ?")
    # Headings only count on a line of their own, whole
    assert not idea_build.looks_like_spec(
        "I won't write ## Problem, ## Who it is for, ## Open questions or ## Technical approach.")
    assert not idea_build.looks_like_spec(
        "## Problematic\n## Who it is for us\n## Open questions\n## Technical approach")


async def test_a_spec_request_is_filed_only_through_build(client):
    res = await client.post("/api/approvals", json={
        "type": "idea.to_spec", "title": "t", "description": "d", "requested_by": "x",
        "proposed_action": {"idea_id": str(uuid.uuid4())}})
    assert res.status_code == 422 and "/build" in res.json()["detail"]


async def test_weekly_counts_requests_past_their_expiry_as_expired(client, db):
    from tests.test_approvals import file
    req = await file(client, "test.demo", expires_in_minutes=5)
    await db.execute("update approval_requests set expires_at = now() - interval '1 minute' "
                     "where number = $1", req["number"])
    assert (await client.get("/api/weekly")).json()["approvals"]["expired"] == 1


async def test_a_bad_try_counter_ends_that_request_only(bot, idea, client, db, told):
    await approved_build(bot, client, idea)
    await db.execute("""update approval_requests
                        set proposed_action = proposed_action || '{"tries": "x"}'""")
    await idea_build.draft_specs(sessions(), FakeModel(fail="local timed out"))
    assert await db.fetchval("select outcome from approval_requests") == "failed"
