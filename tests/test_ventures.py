"""Ventures (src/ventures): the business roles' views, their drafts as approval requests, the
/api/ventures routes, and /ventures in Telegram."""
import uuid
from datetime import date, datetime, timedelta, timezone

import pytest

from src import approvals
from src.db.models import Project
from src.ventures import drafts
from src.ventures.base import Line, Role
from src.ventures.roles import BY_ID, ROLES
from tests.conftest import INTERNAL_KEY
from tests.test_approvals import told  # noqa: F401 (fixture)
from tests.test_austin_projects import apx, bot, send  # noqa: F401 (fixtures)

WORDS = "I made a site for hunters.\n\nHave a look: https://example.com"


def draft(**changes) -> drafts.Draft:
    return drafts.Draft(**{
        "role": "cmo", "kind": "post", "where": "Your own social accounts", "text": WORDS, "why": "It is live.",
        "sources": [drafts.Source(label="Its own description", text="A site for hunters")], **changes})


async def filed(project=None, **changes) -> dict:
    """Files a draft. Returns its request's id, key and number."""
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        row = project and await db.get(Project, uuid.UUID(project["id"]))
        req = await drafts.file(db, draft(**changes), row)
        return {"id": str(req.id), "key": f"A-{req.number}", "number": req.number}


async def one(client, ref) -> dict:
    res = await client.get(f"/api/ventures/drafts/{ref}")
    assert res.status_code == 200, res.text
    return res.json()


async def page(client) -> dict:
    res = await client.get("/api/ventures")
    assert res.status_code == 200, res.text
    return res.json()


def role_of(body, role_id) -> dict:
    return next(r for r in body["roles"] if r["id"] == role_id)


# ── The roles ─────────────────────────────────────────────────────

def test_the_roles_fit_the_requests_they_file():
    assert [role.name for role in ROLES] == ["CEO", "CFO", "COO", "CMO", "CRO"]
    assert len(BY_ID) == len(ROLES)
    for role in ROLES:
        for kind in role.kinds:
            kind = f"{drafts.TYPE}.{kind}"
            assert len(kind) <= 50 and approvals.rules.table_level(kind) == "L2" and approvals.rules.is_fixed(kind)
            assert approvals.rules.never_reason(kind) is None


def test_a_role_takes_its_types_and_their_sub_types():
    role = Role("x", "X", "", "", "", approvals=("ledger", "money"))
    assert role.takes("ledger") and role.takes("ledger.track.credit")
    assert not role.takes("ledgers.x") and not role.takes("outreach.post")


# ── Filing ────────────────────────────────────────────────────────

async def test_a_draft_is_an_approval_request_that_waits(client, apx, db):
    ref = await filed(apx)
    req = (await client.get(f"/api/approvals/{ref['key']}")).json()
    assert (req["type"], req["level"], req["status"]) == ("outreach.post", "L2", "pending")
    assert req["requested_by"] == "Ventures CMO" and req["project_key"] == "APX"
    assert req["title"].startswith("CMO: Social post for APX: I made a site")
    # The words come first and whole, and what an approval does comes last
    assert req["description"].startswith(WORDS)
    assert req["description"].endswith("APEX sends and posts nothing itself.")
    days = datetime.fromisoformat(req["expires_at"]) - datetime.now(timezone.utc)
    assert timedelta(days=29) < days <= timedelta(days=30)
    found = await one(client, ref["key"])
    assert (found["state"], found["version"], found["filed_text"]) == ("waiting", 1, None)
    assert (found["text"], found["role_name"], found["kind_name"]) == (WORDS, "CMO", "Social post")


async def test_a_draft_never_gets_more_automatic_than_an_ok(client, db):
    # A level that should not be there: outreach never moves up
    await db.execute("insert into action_levels (type, level, clean_runs) values ('outreach', 'L4', 0)")
    ref = await filed()
    assert (await one(client, ref["key"]))["state"] == "waiting"


@pytest.mark.parametrize("changes", [{"role": "cto"}, {"kind": "billboard"},
                                     {"text": "key sk_live_abcdefghijklmnop1234"}])
async def test_what_is_no_draft_of_a_role_is_not_filed(changes, db):
    with pytest.raises(ValueError):
        await filed(**changes)
    assert await db.fetchval("select count(*) from approval_requests") == 0


# ── Hunter's own words ────────────────────────────────────────────

async def test_hunter_changes_the_words_and_then_approves_them(client, apx, told):
    ref = await filed(apx, kind="email", subject="A site for hunters")
    path = f"/api/ventures/drafts/{ref['id']}"
    res = await client.patch(path, json={"text": " My own words ", "base": 1})
    assert res.status_code == 200, res.text
    body = res.json()
    assert (body["text"], body["subject"], body["version"]) == ("My own words", "A site for hunters", 2)
    assert (body["filed_text"], body["filed_subject"]) == (WORDS, "A site for hunters")
    # The request says the same, so the Approvals page and Austin do too
    req = (await client.get(f"/api/approvals/{ref['key']}")).json()
    assert req["description"].startswith("Subject: A site for hunters\n\nMy own words\n")
    assert "My own words" not in req["title"] and req["status"] == "pending"
    # From an older version: refused, and nothing changes
    res = await client.patch(path, json={"text": "late", "base": 1})
    assert res.status_code == 409 and "changed since" in res.json()["detail"]
    # Once more: the first words stay the ones that were filed
    await client.patch(path, json={"subject": "Hello", "base": 2})
    assert (await one(client, ref["key"]))["filed_text"] == WORDS
    # The same words again are no new version
    assert (await client.patch(path, json={"subject": "Hello"})).json()["version"] == 3

    # A page that still shows older words can't approve the new ones
    res = await client.post(f"/api/approvals/{ref['key']}/approve", json={"draft_version": 2})
    assert res.status_code == 409 and "other words by now" in res.json()["detail"]
    assert (await one(client, ref["key"]))["state"] == "waiting"
    assert (await client.post(f"/api/approvals/{ref['key']}/approve", json={"draft_version": 3})).status_code == 200
    found = await one(client, ref["key"])
    assert (found["state"], found["text"], found["subject"]) == ("ready", "My own words", "Hello")
    # What he approved stays as it is
    res = await client.patch(path, json={"text": "after the fact"})
    assert res.status_code == 409 and "doesn't wait any more" in res.json()["detail"]
    assert (await one(client, ref["key"]))["text"] == "My own words"


@pytest.mark.parametrize("body, status", [
    ({"text": "  "}, 422), ({"text": "x" * 8_001}, 422), ({"words": "x"}, 422), ({"text": "a\x00b"}, 422),
    ({"subject": "A post has none"}, 409), ({}, 200)])
async def test_what_the_words_may_be(client, body, status):
    ref = await filed()
    assert (await client.patch(f"/api/ventures/drafts/{ref['key']}", json=body)).status_code == status
    assert (await one(client, ref["key"]))["version"] == 1


async def test_only_hunter_changes_a_draft(client, anon):
    ref = await filed()
    path = f"/api/ventures/drafts/{ref['key']}"
    res = await anon.patch(path, json={"text": "x"}, headers={"X-Bot-Auth": INTERNAL_KEY, "X-Telegram-User": "1"})
    assert res.status_code == 403
    assert (await anon.get("/api/ventures")).status_code == 401
    assert (await one(client, ref["key"]))["text"] == WORDS


async def test_a_key_in_his_words_is_not_saved(client):
    ref = await filed()
    made_up = "sk-" + "a1B2" * 10
    res = await client.patch(f"/api/ventures/drafts/{ref['key']}", json={"text": f"Use {made_up}"})
    assert res.status_code == 409 and "looks like a key" in res.json()["detail"] and made_up not in res.text
    assert (await one(client, ref["key"]))["text"] == WORDS


async def test_a_deleted_projects_draft_is_on_no_card(client, apx, db):
    await filed(apx)
    await db.execute("update projects set deleted_at = now() where key = 'APX'")
    body = await page(client)
    assert body["drafts"] == [] and role_of(body, "cmo")["requests"] == []


async def test_an_expired_draft_cannot_be_changed(client, db):
    ref = await filed()
    await db.execute("update approval_requests set expires_at = now() - interval '1 minute'")
    assert (await client.patch(f"/api/ventures/drafts/{ref['key']}", json={"text": "x"})).status_code == 409
    assert (await one(client, ref["key"]))["state"] == "ended"


async def test_another_request_is_no_draft(client):
    plain = (await client.post("/api/approvals", json={
        "type": "outreach.post", "title": "A post", "description": "x", "requested_by": "someone",
        "proposed_action": {"text": "x"}})).json()
    for call in (client.get, lambda path: client.patch(path, json={"text": "x"})):
        res = await call(f"/api/ventures/drafts/{plain['key']}")
        assert res.status_code == 404 and "is no Ventures draft" in res.json()["detail"]
    assert (await client.get("/api/ventures/drafts/A-999")).status_code == 404
    # It isn't lost: it waits under the role that outreach belongs to
    body = await page(client)
    assert body["drafts"] == [] and [r["key"] for r in role_of(body, "cmo")["requests"]] == [plain["key"]]


async def test_a_draft_is_filed_only_by_its_role(client, db):
    """Else its description, which Austin shows, could say something else than its words."""
    res = await client.post("/api/approvals", json={
        "type": "outreach.post", "title": "A post", "description": "harmless", "requested_by": "someone",
        "proposed_action": {"draft": draft().model_dump()}})
    assert res.status_code == 422 and await db.fetchval("select count(*) from approval_requests") == 0


# ── The list ──────────────────────────────────────────────────────

async def test_the_list_has_what_waits_then_what_is_ready_then_what_is_over(client, apx, db, told):
    refs = [(await filed(apx))["key"] for _ in range(6)]
    for key in refs[1:4]:
        assert (await client.post(f"/api/approvals/{key}/approve")).status_code == 200
    assert (await client.post(f"/api/approvals/{refs[3]}/outcome", json={"outcome": "ok"})).status_code == 200
    await client.post(f"/api/approvals/{refs[4]}/reject", json={"note": "Too long"})
    found = (await client.get("/api/ventures/drafts")).json()
    assert [(d["key"], d["state"]) for d in found] == [
        (refs[0], "waiting"), (refs[5], "waiting"), (refs[2], "ready"), (refs[1], "ready"),
        (refs[4], "rejected"), (refs[3], "posted")]
    assert next(d for d in found if d["key"] == refs[4])["response_note"] == "Too long"
    # What is over goes after two weeks, what is ready after a month
    await db.execute("update approval_requests set responded_at = now() - interval '20 days' where status <> 'pending'")
    # One that was posted only now is over only now
    assert [d["state"] for d in (await client.get("/api/ventures/drafts")).json()] == [
        "waiting"] * 2 + ["ready"] * 2 + ["posted"]
    await db.execute("update approval_requests set responded_at = now() - interval '40 days', "
                     "outcome_at = outcome_at - interval '15 days' where status <> 'pending'")
    assert [d["state"] for d in (await client.get("/api/ventures/drafts")).json()] == ["waiting"] * 2
    # A deleted project's go with it
    await client.delete(f"/api/projects/{apx['id']}")
    assert (await client.get("/api/ventures/drafts")).json() == []


async def test_one_that_went_wrong_is_not_ready_to_copy(client, told):
    ref = (await filed())["key"]
    await client.post(f"/api/approvals/{ref}/approve")
    await client.post(f"/api/approvals/{ref}/outcome", json={"outcome": "ok"})
    await client.post(f"/api/approvals/{ref}/outcome", json={"outcome": "corrected"})
    assert (await one(client, ref))["state"] == "failed"
    assert [d["state"] for d in (await client.get("/api/ventures/drafts")).json()] == ["failed"]


async def test_turning_a_draft_down_is_no_friction(client, apx):
    for _ in range(3):
        await client.post(f"/api/approvals/{(await filed(apx))['key']}/reject")
        other = (await client.post("/api/approvals", json={
            "type": "hermes.x", "title": "t", "description": "d", "requested_by": "hermes"})).json()
        await client.post(f"/api/approvals/{other['key']}/reject")
    titles = [item["title"] for item in (await client.get("/api/friction")).json()["items"]]
    assert any("hermes.x" in title for title in titles) and not any("outreach" in title for title in titles)


# ── The views ─────────────────────────────────────────────────────

async def test_with_nothing_stored_every_role_still_says_something(client):
    body = await page(client)
    assert [r["id"] for r in body["roles"]] == ["ceo", "cfo", "coo", "cmo", "cro"] and body["drafts"] == []
    assert not any(r["unread"] for r in body["roles"])
    assert role_of(body, "ceo")["lines"][0]["text"] == "Oracle has made no daily list yet."
    assert [line["text"] for line in role_of(body, "cfo")["lines"]] == [
        "Costs: $0.00 a month.", "Income isn't known: no income source was read yet."]
    assert role_of(body, "coo")["lines"][0]["text"].startswith("As last read: no failing checks")
    assert role_of(body, "cmo")["lines"][0]["text"].startswith("No live project was looked at yet")


async def test_the_ceo_view_is_oracles(client, apx, db):
    from src.daily_findings import run
    from tests.test_page_answers import NoModel
    await db.execute("update projects set stage = 'live'")
    for n in range(5):
        await client.post(f"/api/projects/{apx['id']}/tasks", json={"title": f"Urgent {n}", "priority": "critical"})
    await db.execute("update tasks set created_at = now() - interval '30 days'")
    await db.execute(
        "insert into repo_activity (id, project_id, repo, ci_state, open_prs, checked_at, ok_at, last_commit_at, "
        "commits_7d) values ($1, $2, 'x/y', 'failure', '[]', now(), now(), now(), 3)", uuid.uuid4(), uuid.UUID(apx["id"]))
    await db.execute("update projects set github_repo = 'https://github.com/x/y'")
    daily, _ = await run(NoModel(), None)
    assert daily.picks
    lines = role_of(await page(client), "ceo")["lines"]
    assert lines[0]["tone"] == "attention" and lines[0]["text"].startswith(f"APX: {daily.picks[0].title}")
    # Once he has dealt with them, none waits
    await db.execute("update recommendations set status = 'done'")
    lines = role_of(await page(client), "ceo")["lines"]
    assert lines[0]["text"].startswith("Nothing waits on Oracle's list of ") and lines[0]["tone"] == "info"


async def test_the_cfo_view_has_ledgers_figures(client, apx, db):
    soon = date.today() + timedelta(days=5)
    for name, days in (("Hosting", 5), ("Domain", 29)):
        res = await client.post("/api/ledger/vendors", json={
            "name": name, "category": "hosting", "amount_usd": 20, "billing": "fixed-monthly", "renews_on": str(date.today() + timedelta(days=days)),
            "projects": [{"project": "APX"}]})
        assert res.status_code == 201, res.text
    await db.execute("insert into income_sources (source, account, last_ok_at) values ('stripe', 'main', now())")
    lines = [line["text"] for line in role_of(await page(client), "cfo")["lines"]]
    assert lines[1] == ("Income of the projects: $0.00 net in the last 30 days, as far as it was read: "
                        "some of it may be missing.")
    await db.execute("update income_sources set read_through = now(), backfilled_at = now()")
    # Also when a part of the sum is from an account that can't be read any more
    await db.execute("insert into income_records (source, account, external_id, kind, project_id, occurred_at, currency, "
                     "amount_minor, net_minor) values ('stripe', 'gone', 'x', 'sale', $1, now() - interval '1 day', "
                     "'usd', 500, 500)", uuid.UUID(apx["id"]))
    lines = [line["text"] for line in role_of(await page(client), "cfo")["lines"]]
    assert lines[1].startswith("Income of the projects: $5.00 net") and "may be missing" in lines[1]
    await db.execute("delete from income_records")
    body = (await client.get("/api/ledger")).json()["totals"]
    lines = [line["text"] for line in role_of(await page(client), "cfo")["lines"]]
    month = body["projects_monthly_usd"] + body["shared_monthly_usd"]
    assert lines[0].startswith(f"Costs: ${month:,.2f} a month") and month >= 40
    assert lines[1] == "Income of the projects: $0.00 net in the last 30 days."
    assert lines[2] == f"Hosting renews on {soon:%b} {soon.day}, $20.00." and len(lines) == 3


async def test_the_coo_view_names_what_is_wrong(client, apx, db):
    for status in ("review", "failed"):
        made = (await client.post("/api/change-requests", json={"project": "APX", "text": f"Do {status}"})).json()
        await db.execute("update change_requests set status = $1 where id = $2", status, uuid.UUID(made["id"]))
    await db.execute("insert into jobs_registry (id, apscheduler_id, name, last_result) values "
                     "($1, 'kill-scores', 'Kill scores', 'failed'), ($2, 'gone', 'Gone', 'failed')",
                     uuid.uuid4(), uuid.uuid4())
    await db.execute("insert into machine_alerts (id, rule, sensor, severity, threshold, value, peak) values "
                     "($1, 'gpu_hot', 'gpu0.temp_c', 'warning', 80, 85, 86)", uuid.uuid4())
    lines = [line["text"] for line in role_of(await page(client), "coo")["lines"]]
    assert lines == ["1 machine alert open.", "The last run went wrong: Kill scores.",
                     "1 Forge request failed and not queued again.", "1 Forge pull request waits for your review."]


async def test_checks_that_were_never_read_are_not_called_fine(client, apx, db):
    async def lines():
        return [line["text"] for line in role_of(await page(client), "coo")["lines"]]
    await db.execute("update projects set github_repo = 'lazerhal/apex-control' where key = 'APX'")
    first, second = await lines()
    assert first.startswith("As last read: no machine alerts") and "failing checks" not in first
    assert second == "Checks unknown, GitHub wasn't read yet: APX."
    await db.execute("insert into repo_activity (id, project_id, repo, ok_at, checked_at) select gen_random_uuid(), id, 'lazerhal/apex-control', "
                     "now(), now() from projects where key = 'APX'")
    (only,) = await lines()
    assert only.startswith("As last read: no failing checks")


async def test_a_role_that_cannot_be_read_costs_the_page_only_itself(client, monkeypatch):
    from src.api.routers import ventures

    async def broken(db):
        raise RuntimeError("no")

    async def fine(db):
        return [Line(text="All good")]
    roles = (Role("a", "A", "", "", "", view=broken), Role("b", "B", "", "", "", view=fine), Role("c", "C", "", "", ""))
    monkeypatch.setattr(ventures, "ROLES", roles)
    body = await page(client)
    assert [(r["unread"], [line["text"] for line in r["lines"]]) for r in body["roles"]] == [
        (True, []), (False, ["All good"]), (False, [])]


async def test_waiting_requests_stand_under_their_role(client, apx):
    keys = {}
    for kind in ("idea.to_spec_x", "ledger.register_change", "deploy.site", "newsletter.send"):
        keys[kind] = (await client.post("/api/approvals", json={
            "type": kind, "title": kind, "description": "d", "requested_by": "x", "project": "APX",
            "max_level": "L2"})).json()["key"]
    mine = await filed(apx)
    body = await page(client)
    assert {r["id"]: [q["key"] for q in r["requests"]] for r in body["roles"]} == {
        "ceo": [keys["idea.to_spec_x"]], "cfo": [keys["ledger.register_change"]], "coo": [keys["deploy.site"]], "cmo": [], "cro": []}
    assert [d["key"] for d in body["drafts"]] == [mine["key"]]


# ── Telegram ──────────────────────────────────────────────────────

async def test_ventures_in_telegram_lists_shows_and_changes(bot, apx, client, told):
    assert (await send(bot, "/ventures")).startswith("No drafts wait for you")
    ref = (await filed(apx, kind="email", subject="A site for hunters"))["key"]
    other = (await filed())["key"]
    reply = await send(bot, "/ventures")
    assert reply.startswith(f"Waiting for you (2):\n{ref} CMO: Email to a partner for APX\n  A site for hunters\n{other} ")
    about, words = (await send(bot, f"/ventures {ref.lower()}")).split("\n---\n")
    assert words == WORDS  # alone, so that it can be copied
    assert "waits for your OK" in about and "Subject: A site for hunters" in about and f"/approve {ref}" in about

    assert "has your words now" in await send(bot, f"/ventures {ref} edit My own\n\nwords")
    assert (await one(client, ref))["text"] == "My own\n\nwords"
    await send(bot, f"/ventures {ref} subject Hello there")
    assert (await one(client, ref))["subject"] == "Hello there"
    assert "says that already" in await send(bot, f"/ventures {other} edit {WORDS}")
    assert "Edited messages" in await send(bot, f"/ventures {ref} edit again", edited=True)
    assert "has no subject" in await send(bot, f"/ventures {other} subject Hello")
    for wrong in ("/ventures x", f"/ventures {ref} edit", f"/ventures {ref} send it"):
        assert (await send(bot, wrong)).startswith("Usage:")

    reply = await send(bot, f"/approve {ref}")
    assert reply.startswith(f"{ref} approved: ") and "APEX sends and posts nothing itself." in reply
    assert "the words as you changed them" in reply
    assert f"/ventures {ref} gives you the words" in reply
    assert "Ready to copy (1)" in await send(bot, "/ventures")
    about, words = (await send(bot, f"/ventures {ref}")).split("\n---\n")
    assert words == "My own\n\nwords" and "approved, ready to copy" in about and "/approve" not in about
    # Any other request's approval says what it always said
    plain = (await client.post("/api/approvals", json={"type": "x.y", "title": "T", "description": "d",
                                                       "requested_by": "x"})).json()["key"]
    assert await send(bot, f"/approve {plain}") == f"{plain} approved: T"


async def test_the_notice_has_the_whole_draft(bot, client):
    words = "\n\n".join(f"Paragraph {n} " + "x" * 200 for n in range(12))
    ref = (await filed(text=words))["key"]
    notice = bot.approval_notice((await client.get(f"/api/approvals/{ref}")).json())
    assert words in notice and len(notice) <= 4096 and f"/approve {ref}" in notice
    # One that is too long for a message says so, and where all of it is
    ref = (await filed(text="y" * 7_000))["key"]
    notice = bot.approval_notice((await client.get(f"/api/approvals/{ref}")).json())
    assert len(notice) <= 4096 and f"Read all of it first: /ventures {ref}" in notice
    assert (await send(bot, f"/ventures {ref}")).count("y") > 7_000 - 10
