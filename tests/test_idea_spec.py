"""An idea's build spec after the first draft (src/idea_spec.py): its sections, Hunter's own changes,
another draft, his approval, and the earlier versions, in the API and in Telegram."""
import asyncio
import json
import uuid

import pytest
from sqlalchemy import select

from src import idea_build, idea_spec
from src.db.models import Idea
from tests.conftest import INTERNAL_KEY
from tests.test_approvals import told  # noqa: F401 (fixture)
from tests.test_austin_build_weekly import SPEC, FakeModel, idea, ref, sessions  # noqa: F401 (fixtures)
from tests.test_austin_projects import apx, bot, send  # noqa: F401 (fixtures)

SMALLER = SPEC.replace("- Quotes", "- Quotes only")


def path(idea, step=""):
    return f"/api/ideas/{idea['id']}/spec{step}"


async def ok(client, key):
    assert (await client.post(f"/api/approvals/{key}/approve")).status_code == 200


@pytest.fixture
async def spec(client, idea, told):
    """The idea with a first spec, drafted by the model."""
    filed = (await client.post(f"/api/ideas/{idea['id']}/build")).json()
    await ok(client, filed["key"])
    await idea_build.draft_specs(sessions(), FakeModel())
    view = (await client.get(path(idea))).json()
    assert (view["state"], view["now"]["number"], view["now"]["by"]) == ("ready", 1, "model")
    return view


async def approved_spec(idea):
    """What the scaffold step gets."""
    async with sessions()() as db:
        row = (await db.execute(select(Idea).where(Idea.id == uuid.UUID(idea["id"])))).scalar_one()
        found = idea_spec.approved(row)
        return found and (found.number, found.text)


# ── The sections ──────────────────────────────────────────────────

def test_a_section_counts_when_something_stands_under_it():
    assert idea_spec.missing(SPEC) == []
    assert idea_spec.missing("") == list(idea_spec.SECTIONS)
    text = SPEC.replace("It is hard.", "TBD").replace("- One page", "- ...")
    assert idea_spec.missing(text) == ["Problem", "Technical approach"]
    # "None" says that there is nothing; a heading that isn't there is missing too
    assert idea_spec.missing(SPEC.replace("## Open questions\n- None yet\n", "")) == ["Open questions"]


@pytest.mark.parametrize("body", ["", "- TBD\n- TBD", "1. TBD", "_TBD_", "### Data", "### Data\n- to be decided",
                                  "**N/A**", "...\n\n---", "1. 2. 3.", "1.\n2.\n3.", "- \n-", "- 1. TBD"])
def test_placeholders_alone_say_nothing(body):
    assert idea_spec.missing(SPEC.replace("- One page", body)) == ["Technical approach"]


@pytest.mark.parametrize("body", ["None", "- TBD\n- Postgres", "### Data\nOne table", "3 pages", "Pas décidé", "1. 2 pages", "- 3"])
def test_anything_else_does(body):
    assert idea_spec.missing(SPEC.replace("- One page", body)) == []


@pytest.mark.parametrize("heading", ["## problem", "### Problem:", "## **Problem**", "# 1. Problem",
                                     "  ## Problem  ", "##\tProblem", "## Problem ##"])
def test_a_heading_may_be_written_in_other_ways(heading):
    assert idea_spec.missing(SPEC.replace("## Problem", heading)) == []


def test_other_headings_belong_to_the_section_they_stand_in():
    text = SPEC.replace("- One page", "### Data\n- a table\n#hashtag")
    assert idea_spec.sections(text)["Technical approach"] == "### Data\n- a table\n#hashtag"


@pytest.mark.parametrize("block", ["```sh\n# Problem\nmake it\n```", "~~~~\n## Open questions\n~~~\n~~~~",
                                   "    # Problem\n    make it", "```\n## Problem\n``` \n",
                                   "- ```sh\n  # Problem\n  ```", "1. ~~~\n   ## Problem\n   ~~~"])
def test_a_heading_in_an_example_is_no_section(block):
    text = SPEC.replace("- One page", f"{block}\n- One page")
    found = idea_spec.sections(text)
    assert found["Technical approach"].endswith("- One page") and found["Problem"] == "It is hard."
    # Nor does one stand in for the section itself
    assert idea_spec.missing(text.replace("## Problem\nIt is hard.\n", "")) == ["Problem"]


@pytest.mark.parametrize("line", ["```make test```", "- ```make test```", "```sh", "- ```sh\n  make", "~~~"])
def test_what_is_no_code_block_swallows_nothing(line):
    """A command on one line, or a block that is never closed."""
    assert idea_spec.missing(SPEC.replace("- Quotes", f"- Quotes\n{line}")) == []
    assert idea_spec.missing(SPEC.replace("- Quotes", f"- Quotes\n{line}\n").replace(
        "1. Ask the shop", "1. Ask\n- ```sh\n  make\n  ```")) == []


INNER = SPEC.replace("- One page", "```sh\nmake\n```\n- One page")


@pytest.mark.parametrize("answer, kept", [
    (f"Here is the spec:\n\n```markdown\n{SPEC}\n```\n\nTell me what to change.", SPEC),
    (f"```\n{INNER}\n```", INNER), (f"Sure!\n~~~md\n{INNER}\n~~~", INNER),
    # Blocks within a spec are part of it, whatever stands between them
    (f"<<<\n{SPEC}\n>>>", SPEC),
    (INNER.replace("It is hard.", "```\na\n```").replace("1. Ask the shop", "```\nb\n```"), None),
    ("```\nnot a spec\n```", None), (f"```\nan example\n```\n{SPEC}", None), (SPEC, None)])
def test_a_spec_in_a_code_block_comes_out_of_it(answer, kept):
    assert idea_spec.unwrapped(answer) == (kept or answer)


async def test_a_draft_in_a_code_fence_is_kept_without_it(client, idea, db, told):
    key = (await client.post(f"/api/ideas/{idea['id']}/build")).json()["key"]
    await ok(client, key)
    await idea_build.draft_specs(sessions(), FakeModel(answer=f"```markdown\n{SPEC}\n```"))
    assert await db.fetchval("select structured_description from ideas") == SPEC
    assert idea_spec.unwrapped("```\na\n```\nb\n") == "```\na\n```\nb\n"


async def test_a_draft_with_an_empty_section_is_tried_again_then_kept_and_named(
        client, idea, db, told):
    key = (await client.post(f"/api/ideas/{idea['id']}/build")).json()["key"]
    await ok(client, key)
    model = FakeModel(answer=SPEC.replace("- One page", ""))
    for _ in range(idea_build.COMPLETE_TRIES - 1):
        await idea_build.draft_specs(sessions(), model)
        assert await db.fetchval("select status from ideas") == "new"
    await idea_build.draft_specs(sessions(), model)
    assert len(model.calls) == idea_build.COMPLETE_TRIES
    assert any("Nothing under Technical approach" in m for m in told)
    view = (await client.get(path(idea))).json()
    assert (view["state"], view["missing"]) == ("ready", ["Technical approach"])
    # It isn't ready to build from
    res = await client.post(path(idea, "/approve"), json={"version": 1})
    assert res.status_code == 409 and "nothing under Technical approach" in res.json()["detail"]
    assert await approved_spec(idea) is None


async def test_a_timeout_is_no_incomplete_draft(client, idea, db, told, monkeypatch):
    key = (await client.post(f"/api/ideas/{idea['id']}/build")).json()["key"]
    await ok(client, key)
    lacking = SPEC.replace("- One page", "")
    for _ in range(idea_build.COMPLETE_TRIES):
        await idea_build.draft_specs(sessions(), FakeModel(fail="local timed out"))
    await idea_build.draft_specs(sessions(), FakeModel(answer=lacking))
    assert await db.fetchval("select status from ideas") == "new"
    # On the very last try what there is is kept, rather than nothing
    monkeypatch.setattr(idea_build, "MAX_TRIES", idea_build.COMPLETE_TRIES + 2)
    await idea_build.draft_specs(sessions(), FakeModel(answer=lacking))
    view = (await client.get(path(idea))).json()
    assert (view["state"], view["missing"]) == ("ready", ["Technical approach"])


# ── What the model reads ──────────────────────────────────────────

async def test_the_draft_uses_the_answers_and_the_score_but_no_guesses(client, idea, db, told):
    state = {"status": "done", "fields": {
        "audience": {"value": "Small job shops", "source": "said"},
        "reach": {"value": "me", "source": "said"},  # also part of a word of the idea
        "problem": {"value": "machine shop quotes", "source": "said", "quoted": "idea"},
        "earning": {"value": "Ten dollars a month", "source": "guess"}}}
    await db.execute("update ideas set clarification_state = $1, score_explanation = $2",
                     json.dumps(state), "64 of 100: build now. Not known: reach.")
    key = (await client.post(f"/api/ideas/{idea['id']}/build")).json()["key"]
    await ok(client, key)
    model = FakeModel()
    await idea_build.draft_specs(sessions(), model)
    (text, task, sensitive), = model.calls
    assert "How people find it: me" in text
    assert (task, sensitive) == ("idea.spec", True)
    assert text.count("Small job shops") == 1 and "Who it's for: Small job shops" in text
    assert "64 of 100: build now" in text and "Ten dollars" not in text
    assert "Problem:" not in text  # the idea says it already
    # What was asked and answered is left as it was
    kept = json.loads(await db.fetchval("select clarification_state from ideas"))
    assert {name: kept[name] for name in state} == state


def test_a_long_answer_leaves_room_for_the_others():
    row = Idea(title="t", raw_description="d", clarification_state={"fields": {
        "problem": {"value": "x" * 9_000, "source": "said"},
        "reach": {"value": "forums", "source": "said"}, "odd": "no field"}})
    said = idea_spec.answers(row)
    assert said.endswith("How people find it: forums") and len(said) < idea_spec.ANSWER_CHARS + 100
    assert idea_spec.answers(Idea(title="t", raw_description="d", clarification_state=[1])) == ""


# ── Approving ─────────────────────────────────────────────────────

async def test_hunter_approves_the_version_he_read(client, idea, spec, db):
    assert await approved_spec(idea) is None
    res = await client.post(path(idea, "/approve"), json={"version": 2})
    assert res.status_code == 409 and "that is version 1" in res.json()["detail"]
    for _ in range(2):  # sent twice: once approved
        res = await client.post(path(idea, "/approve"), json={"version": 1})
        assert (res.status_code, res.json()["state"]) == (200, "approved")
        assert res.json()["approved_at"] and res.json()["idea_status"] == "spec_approved"
    assert await approved_spec(idea) == (1, SPEC)
    events = await db.fetch("select payload from events where kind = 'idea.spec_approved'")
    assert [json.loads(e["payload"]) for e in events] == [{"idea_id": idea["id"], "version": 1}]
    # /build has nothing more to draft
    res = await client.post(f"/api/ideas/{idea['id']}/build")
    assert res.status_code == 409 and "spec is ready" in res.json()["detail"]


async def test_only_hunter_changes_or_approves_a_spec(client, idea, spec, anon):
    shared = {"X-Bot-Auth": INTERNAL_KEY}
    for method, step, body in (("PUT", "", {"text": SMALLER, "base": 1}),
                               ("POST", "/approve", {"version": 1}),
                               ("POST", "/redraft", {"comment": "smaller"})):
        assert (await anon.request(method, path(idea, step), json=body)).status_code == 401
        res = await anon.request(method, path(idea, step), json=body, headers=shared)
        assert res.status_code == 403 and "Only Hunter" in res.json()["detail"], step
    # Reading it is for anyone signed in
    assert (await anon.get(path(idea), headers=shared)).json()["now"]["text"] == SPEC


# ── His own changes ───────────────────────────────────────────────

async def test_his_own_text_is_the_next_version_and_takes_the_approval_back(client, idea, spec):
    await client.post(path(idea, "/approve"), json={"version": 1})
    # The same text is no change
    same = (await client.put(path(idea), json={"text": SPEC + "\n", "base": 1})).json()
    assert (same["now"]["number"], same["state"]) == (1, "approved")
    view = (await client.put(path(idea), json={"text": SMALLER, "base": 1})).json()
    assert (view["now"]["number"], view["now"]["by"], view["state"]) == (2, "hunter", "ready")
    assert [v["number"] for v in view["earlier"]] == [1] and "text" not in view["earlier"][0]
    assert await approved_spec(idea) is None
    # Written from a version that isn't the newest any more: not kept
    res = await client.put(path(idea), json={"text": "## Problem\nold", "base": 1})
    assert res.status_code == 409 and "that is version 2" in res.json()["detail"]
    old = (await client.get(path(idea, "/versions/1"))).json()
    assert (old["text"], old["by"]) == (SPEC, "model")
    assert (await client.get(path(idea, "/versions/2"))).json()["text"] == SMALLER
    res = await client.get(path(idea, "/versions/9"))
    assert res.status_code == 404 and "Kept: 1, 2" in res.json()["detail"]
    for body in ({"text": " ", "base": 2}, {"text": "x" * 20_001, "base": 2}, {"text": "a\u0000b", "base": 2},
                 {"text": "x"}, {"text": "x", "base": 2, "by": "model"}):
        assert (await client.put(path(idea), json=body)).status_code == 422


async def test_only_so_many_earlier_versions_are_kept(client, idea, spec):
    for n in range(1, idea_spec.EARLIER_KEPT + 3):
        res = await client.put(path(idea), json={"text": f"{SPEC} {n}", "base": n})
        assert res.status_code == 200
    kept = [v["number"] for v in res.json()["earlier"]]
    assert kept == list(range(idea_spec.EARLIER_KEPT + 2, 2, -1))


async def test_an_idea_without_a_spec_or_one_that_moved_on_takes_no_change(client, idea, db, told):
    empty = (await client.get(path(idea))).json()
    assert (empty["state"], empty["now"], empty["closed"]) == ("none", None, False)
    for res in (await client.put(path(idea), json={"text": SPEC, "base": 1}),
                await client.post(path(idea, "/approve"), json={"version": 1}),
                await client.post(path(idea, "/redraft"), json={})):
        assert res.status_code == 409 and "no spec yet" in res.json()["detail"]
    await db.execute("update ideas set status = 'archived', structured_description = $1", SPEC)
    view = (await client.get(path(idea))).json()
    assert (view["closed"], view["now"]["number"]) == (True, 1)
    for res in (await client.put(path(idea), json={"text": SMALLER, "base": 1}),
                await client.post(path(idea, "/approve"), json={"version": 1}),
                await client.post(path(idea, "/redraft"), json={"comment": "x"})):
        assert res.status_code == 409 and "archived" in res.json()["detail"]
    await db.execute("update ideas set deleted_at = now()")
    assert (await client.get(path(idea))).status_code == 404


async def test_a_text_on_an_idea_with_another_status_is_no_spec(client, idea, db, told):
    """Every step refuses it, so nothing offers one but a first draft; that keeps the text."""
    await db.execute("update ideas set structured_description = 'By hand'")
    view = (await client.get(path(idea))).json()
    assert (view["state"], view["now"], view["missing"], view["closed"]) == ("none", None, [], False)
    res = await client.get(path(idea, "/versions/1"))
    assert res.status_code == 404 and "no spec yet" in res.json()["detail"]
    await ok(client, (await client.post(f"/api/ideas/{idea['id']}/build")).json()["key"])
    await idea_build.draft_specs(sessions(), FakeModel())
    assert (await client.get(path(idea))).json()["now"]["number"] == 2
    assert (await client.get(path(idea, "/versions/1"))).json()["text"] == "By hand"


async def test_a_spec_from_before_versions_is_version_1(client, idea, db):
    await db.execute("update ideas set status = 'spec_ready', structured_description = $1, "
                     "clarification_state = '{\"spec\": {\"now\": 7, \"earlier\": [3]}}'", SPEC)
    view = (await client.get(path(idea))).json()
    assert (view["now"]["number"], view["now"]["at"], view["earlier"]) == (1, None, [])
    assert (await client.post(path(idea, "/approve"), json={"version": 1})).json()["state"] == "approved"


# ── Another draft ─────────────────────────────────────────────────

async def test_another_draft_changes_what_he_asks_and_waits_for_him(client, idea, spec, db, told):
    await client.post(path(idea, "/approve"), json={"version": 1})
    filed = await client.post(path(idea, "/redraft"), json={"comment": " Only quotes, no invoices "})
    assert (filed.status_code, filed.json()["level"], filed.json()["status"]) == (201, "L2", "pending")
    view = (await client.get(path(idea))).json()
    # Asking for something else takes the approval back at once, and says so
    assert (filed.json()["reopened"], filed.json()["base"]) == (True, 1)
    assert view["state"] == "ready" and await approved_spec(idea) is None
    assert view["request"] == {"key": filed.json()["key"], "level": "L2", "approved": False,
                               "comment": "Only quotes, no invoices"}
    model = FakeModel(answer=SMALLER)
    await idea_build.draft_specs(sessions(), model)
    assert model.calls == []  # not before his OK
    await ok(client, filed.json()["key"])
    await idea_build.draft_specs(sessions(), model)
    (text, *_), = model.calls
    assert "600 words" not in idea_spec.REDRAFT and "600 words" in idea_spec.SYSTEM
    assert SPEC in text and "Only quotes, no invoices" in text and "Track machine shop quotes" in text
    view = (await client.get(path(idea))).json()
    assert (view["now"]["number"], view["now"]["text"], view["state"]) == (2, SMALLER, "ready")
    assert view["now"]["comment"] == "Only quotes, no invoices" and view["request"] is None
    assert (await client.get(path(idea, "/versions/1"))).json()["text"] == SPEC
    assert any(m.startswith(f"Spec ready for the idea {ref(idea['id'])}, version 2") for m in told)


async def test_without_a_comment_the_draft_starts_over(client, idea, spec):
    filed = (await client.post(path(idea, "/redraft"), json={})).json()
    await ok(client, filed["key"])
    model = FakeModel(answer=SMALLER)
    await idea_build.draft_specs(sessions(), model)
    assert SPEC not in model.calls[0][0]
    assert (await client.get(path(idea))).json()["now"]["number"] == 2


async def test_a_new_comment_replaces_one_that_still_waits(client, idea, spec, db):
    first = (await client.post(path(idea, "/redraft"), json={"comment": "one"})).json()
    second = (await client.post(path(idea, "/redraft"), json={"comment": "two"})).json()
    rows = await db.fetch("select number, status from approval_requests order by number")
    assert [r["status"] for r in rows] == ["approved", "cancelled", "pending"]
    assert first["key"] != second["key"]
    await ok(client, second["key"])
    res = await client.post(path(idea, "/redraft"), json={"comment": "three"})
    assert res.status_code == 409 and "waits for the local model" in res.json()["detail"]


@pytest.mark.parametrize("step", ["change", "approve", "archive"])
@pytest.mark.parametrize("when", ["before", "during"])
async def test_a_draft_never_replaces_what_he_did_meanwhile(client, idea, spec, db, told, step, when):
    filed = (await client.post(path(idea, "/redraft"), json={"comment": "smaller"})).json()
    await ok(client, filed["key"])

    async def act():
        if step == "change":
            await client.put(path(idea), json={"text": SPEC + "\nmine", "base": 1})
        elif step == "approve":
            await client.post(path(idea, "/approve"), json={"version": 1})
        else:
            await db.execute("update ideas set status = 'archived'")

    class Meanwhile(FakeModel):
        async def complete(self, *args, **kwargs):
            await act()
            return await super().complete(*args, **kwargs)
    if when == "before":
        await act()
    model = Meanwhile(answer=SMALLER) if when == "during" else FakeModel(answer=SMALLER)
    await idea_build.draft_specs(sessions(), model)
    assert len(model.calls) == (when == "during")
    assert SMALLER != await db.fetchval("select structured_description from ideas")
    row = await db.fetchrow("select outcome, outcome_by from approval_requests order by number desc")
    # Not counted against the type: nothing went wrong
    assert row["outcome"] == "failed" and row["outcome_by"].endswith("(not counted)")
    # His own step needs no word from Austin
    assert any("the idea is archived now" in m for m in told) == (step == "archive")
    if step != "archive":
        assert (await client.get(path(idea))).json()["request"] is None
        # Nothing holds up the next one
        assert (await client.post(path(idea, "/redraft"), json={"comment": "x"})).status_code == 201


async def test_a_redraft_that_waits_for_his_ok_ends_with_his_own_change(client, idea, spec, db):
    for n, act in enumerate((lambda: client.put(path(idea), json={"text": SMALLER, "base": 1}),
                             lambda: client.post(path(idea, "/approve"), json={"version": 2}))):
        await client.post(path(idea, "/redraft"), json={"comment": "x"})
        res = await act()
        assert (res.status_code, res.json()["request"]) == (200, None)
        assert await db.fetchval("select count(*) from approval_requests "
                                 "where status = 'cancelled'") == n + 1
    # Text that is the same is no change, so a request goes on
    await client.post(path(idea, "/redraft"), json={"comment": "x"})
    res = await client.put(path(idea), json={"text": SMALLER, "base": 2})
    assert res.json()["request"]["comment"] == "x"


async def test_a_request_held_during_his_change_is_left_out_and_ends_with_the_next(client, idea, spec, db):
    """E.g. by the sweep of confirmations past their window: his change doesn't wait for it."""
    filed = (await client.post(path(idea, "/redraft"), json={"comment": "x"})).json()
    async with db.transaction():
        await db.execute("select 1 from approval_requests where status = 'pending' for update")
        view = (await client.put(path(idea), json={"text": SMALLER, "base": 1})).json()
        assert (view["now"]["number"], view["request"]) == (2, None)
    status = "select status from approval_requests where number = $1"
    number = int(filed["key"].split("-")[1])
    assert await db.fetchval(status, number) == "pending"
    assert (await client.get(path(idea))).json()["request"] is None
    again = await client.post(path(idea, "/redraft"), json={"comment": "y"})
    assert again.status_code == 201 and await db.fetchval(status, number) == "cancelled"
    assert (await client.get(path(idea))).json()["request"]["comment"] == "y"


@pytest.mark.parametrize("base, state", [(1, "you approved version 1 meanwhile"),
                                         (3, "version 1 of its spec came in meanwhile")])
async def test_the_job_checks_the_version_itself_too(client, idea, spec, db, told, base, state):
    """Should a request be left over all the same, its draft isn't kept."""
    filed = (await client.post(path(idea, "/redraft"), json={"comment": "x"})).json()
    await ok(client, filed["key"])
    await db.execute("update approval_requests set proposed_action = proposed_action || "
                     "jsonb_build_object('base', $1::int) where outcome is null", base)
    await db.execute("update ideas set status = 'spec_approved'")
    model = FakeModel(answer=SMALLER)
    await idea_build.draft_specs(sessions(), model)
    assert model.calls == [] and any(state in m for m in told)


async def test_two_redrafts_and_an_approval_at_once_leave_one_request(client, idea, spec, db):
    first = (await client.post(path(idea, "/redraft"), json={"comment": "one"})).json()
    answers = await asyncio.gather(
        client.post(path(idea, "/redraft"), json={"comment": "two"}),
        client.post(f"/api/approvals/{first['key']}/approve"),
        client.post(path(idea, "/redraft"), json={"comment": "three"}))
    assert {res.status_code for res in answers} <= {200, 201, 409}
    assert await db.fetchval("select count(*) from approval_requests where outcome is null and "
                             "status in ('pending', 'awaiting_confirm', 'approved')") == 1


async def test_an_ask_at_l1_takes_nothing_back(client, idea, spec, db):
    await client.post(path(idea, "/approve"), json={"version": 1})
    await db.execute("insert into action_levels (type, level, clean_runs) values ('idea.to_spec', 'L1', 0) "
                     "on conflict (type) do update set level = 'L1'")
    res = await client.post(path(idea, "/redraft"), json={"comment": "smaller"})
    assert (res.status_code, res.json()["level"], res.json()["reopened"]) == (201, "L1", False)
    assert await approved_spec(idea) == (1, SPEC)
    # It ends with his own change like any other
    await client.put(path(idea), json={"text": SMALLER, "base": 1})
    assert await db.fetchval("select status from approval_requests order by number desc limit 1") == "cancelled"


async def test_at_l1_a_request_that_can_still_be_drafted_stays(client, idea, spec, db):
    first = (await client.post(path(idea, "/redraft"), json={"comment": "one"})).json()
    await db.execute("insert into action_levels (type, level, clean_runs) values ('idea.to_spec', 'L1', 0) "
                     "on conflict (type) do update set level = 'L1'")
    res = await client.post(path(idea, "/redraft"), json={"comment": "two"})
    assert res.status_code == 409 and f"/approve {first['key']}" in res.json()["detail"]
    await ok(client, first["key"])
    await idea_build.draft_specs(sessions(), FakeModel(answer=SMALLER))
    assert (await client.get(path(idea))).json()["now"]["text"] == SMALLER


async def test_a_comment_on_an_older_version_is_refused(client, idea, spec):
    await client.put(path(idea), json={"text": SMALLER, "base": 1})
    res = await client.post(path(idea, "/redraft"), json={"comment": "drop the second", "base": 1})
    assert res.status_code == 409 and "that is version 2" in res.json()["detail"]
    assert (await client.post(path(idea, "/redraft"), json={"comment": "x", "base": 2})).status_code == 201


async def test_a_draft_that_changes_nothing_is_a_failed_try(client, idea, spec, db, monkeypatch, told):
    monkeypatch.setattr(idea_build, "MAX_TRIES", 2)
    filed = (await client.post(path(idea, "/redraft"), json={"comment": "smaller"})).json()
    await ok(client, filed["key"])
    for _ in range(2):
        await idea_build.draft_specs(sessions(), FakeModel())
    assert (await client.get(path(idea))).json()["now"]["number"] == 1
    assert any("changed nothing" in m and f"/build {ref(idea['id'])} redo <what to change> asks" in m
               for m in told)


async def test_a_spec_too_long_to_write_again_is_refused(client, idea, spec):
    long = SPEC + "\n" + "x" * idea_spec.MAX_REDRAFT_CHARS
    assert (await client.put(path(idea), json={"text": long, "base": 1})).status_code == 200
    await client.post(path(idea, "/approve"), json={"version": 2})
    res = await client.post(path(idea, "/redraft"), json={"comment": "smaller"})
    assert res.status_code == 409 and "too long" in res.json()["detail"]
    assert (await approved_spec(idea))[0] == 2  # a refused ask takes nothing back
    for body in ({"comment": " "}, {"comment": "x" * 2_001}):
        assert (await client.post(path(idea, "/redraft"), json=body)).status_code == 422
    # From the start it can
    assert (await client.post(path(idea, "/redraft"), json={})).status_code == 201


# ── Telegram ──────────────────────────────────────────────────────

async def test_the_spec_in_telegram_from_reading_to_approving(bot, client, idea, spec, db):
    r = ref(idea["id"])
    reply = await send(bot, f"/build {r}")
    assert reply.startswith(f"Build spec for Quote tracker ({r}), version 1\n") and SPEC in reply
    assert f"/build {r} approve 1" in reply and f"/build {r} redo <what>" in reply
    reply = await send(bot, f"/build {r} redo Only quotes.\nNo invoices.")
    assert " filed (L2): the spec for Quote tracker again, version 1 with this changed: Only quotes." in reply
    key = reply.split()[0]
    asked = await db.fetchval("select proposed_action->>'comment' from approval_requests "
                              "order by number desc limit 1")
    assert asked == "Only quotes.\nNo invoices."
    assert f"it waits for your OK, /approve {key}" in await send(bot, f"/build {r}")
    await ok(client, key)
    assert "waits for the local model" in await send(bot, f"/build {r}")
    await idea_build.draft_specs(sessions(), FakeModel(answer=SMALLER))
    reply = await send(bot, f"/build {r}")
    assert "version 2\nYou asked for: Only quotes. No invoices." in reply
    assert f"Earlier: /build {r} v1" in reply
    old = await send(bot, f"/build {r} V1")
    assert old.startswith("Version 1 of the spec for Quote tracker") and SPEC in old
    assert await send(bot, f"/build {r} v1", edited=True) == old  # reading is fine in an edit too
    # Without a number nothing is approved: a newer version may have come in
    reply = await send(bot, f"/build {r} approve")
    assert "The newest is 2" in reply and f"/build {r} approve 2" in reply
    assert "isn't the newest" in await send(bot, f"/build {r} approve 1")
    assert "Edited messages" in await send(bot, f"/build {r} approve 2", edited=True)
    assert await approved_spec(idea) is None
    reply = await send(bot, f"/build {r} approve V2")
    assert reply.startswith("Approved: version 2 of the spec for Quote tracker.") and " repo shows what would be made" in reply
    assert await approved_spec(idea) == (2, SMALLER)
    reply = await send(bot, f"/build {r}")
    assert "You approved this version." in reply and "approve 2" not in reply
    assert "That is 2,001 characters" in await send(bot, f"/build {r} redo {'x' * 2_001}")
    reply = await send(bot, f"/build {r} redo smaller")
    assert f"Version 2 isn't approved any more. To keep it after all: /build {r} approve 2" in reply
    assert "any more" not in await send(bot, f"/build {r} redo smaller still")
    from src.telegram_bot import bot as module
    assert module.SPEC_COMMENT_MAX == idea_spec.MAX_COMMENT_CHARS
    for wrong in ("maybe", "approve it now", "v1 please", "v"):
        assert (await send(bot, f"/build {r} {wrong}")).startswith("Usage:"), wrong


async def test_an_incomplete_spec_says_so_in_telegram(bot, client, idea, db):
    r = ref(idea["id"])
    assert "has no spec yet" in await send(bot, f"/build {r} approve 1")
    assert "has no spec yet" in await send(bot, f"/build {r} redo smaller")
    await db.execute("update ideas set status = 'spec_ready', structured_description = $1",
                     SPEC.replace("It is hard.", ""))
    reply = await send(bot, f"/build {r}")
    assert "Nothing under: Problem." in reply and f"/build {r} approve" not in reply


def test_a_spec_is_never_approved_by_plain_words():
    """What the local model reads in a message may ask for a draft, never approve one."""
    from src.telegram_bot.plain import check_command

    def check(command):
        return check_command(command, frozenset({"APX"}), frozenset({"build"}))
    assert check("/build 3fa2c1 redo smaller").command == "/build 3fa2c1 redo smaller"
    assert check("/build 3fa2c1 approve 1") is None and check("/build 3fa2c1 Approve") is None


# ── Beside idea intake ────────────────────────────────────────────

async def test_idea_intake_leaves_the_spec_as_it_is(client, idea, spec):
    """Both keep what they know in clarification_state. Runs once src/idea_intake.py is there."""
    pytest.importorskip("src.idea_intake")
    await client.put(path(idea), json={"text": SMALLER, "base": 1})
    for step, body in (("field", {"field": "earning", "value": "Ten dollars a month"}), ("ask", None)):
        res = await client.post(f"/api/ideas/{idea['id']}/intake/{step}", json=body)
        assert res.status_code == 200, res.text
        view = (await client.get(path(idea))).json()
        assert (view["now"]["number"], len(view["earlier"])) == (2, 1), step
