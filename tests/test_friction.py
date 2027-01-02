"""Oracle's friction log (src/friction.py): what goes in it, how repeats are counted, marks, the API
and Austin's /friction."""
import asyncio
import json
import uuid
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from src import friction
from src.api import friction_schemas
from src.config import get_settings
from src.telegram_bot.plain import ASK, RUN, Understood, check_command, understand
from tests.test_austin_projects import apx, bot, send  # noqa: F401 (fixtures)


@pytest.fixture
async def ggd(client):
    res = await client.post("/api/projects", json={"name": "GearGame Daily", "type": "saas",
                                                   "key": "GGD"})
    assert res.status_code == 201, res.text
    return res.json()


async def log(client, **params):
    res = await client.get("/api/friction", params=params)
    assert res.status_code == 200, res.text
    return res.json()["items"]


async def say(client, text, project="APX", **more):
    about = {} if "again" in more else {"project": project}
    res = await client.post("/api/friction", json={**about, "text": text, **more})
    assert res.status_code == 201, res.text
    return res.json()


async def mark(client, ref, status):
    res = await client.patch(f"/api/friction/{ref}", json={"status": status})
    assert res.status_code == 200, res.text
    return res.json()


async def fail(db, kind="job.failed", target="service-ingest", times=1, days_ago=0.0, project=None,
               status="error", **payload):
    """times errors, a minute apart, the last one days_ago. Less far apart just after midnight: the log
    counts days, and the errors of one call are all of one day."""
    now = datetime.now(ZoneInfo(get_settings().apex_timezone))
    today = (now - now.replace(hour=0, minute=0, second=0, microsecond=0)).total_seconds()
    apart = min(60, today / (times + 1))
    for n in range(times):
        await db.execute(
            """insert into events (id, kind, source, module, target, project_id, status, payload,
                                   created_at)
               values ($1, $2, 'scheduler', 'core', $3, $4, $5, $6,
                       now() - make_interval(secs => $7))""",
            uuid.uuid4(), kind, target, uuid.UUID(project["id"]) if project else None, status,
            json.dumps(payload), days_ago * 86400 + (times - n) * apart)


async def finding(db, project, title, type="bug-fix", status="new", signals=(), severity="medium"):
    finding_id = uuid.uuid4()
    await db.execute(
        """insert into recommendations (id, project_id, type, severity, title, rationale, status,
                                        supporting_signals)
           values ($1, $2, $3, $4, $5, 'Sentry counted 40 events.', $6, $7)""",
        finding_id, uuid.UUID(project["id"]), type, severity, title, status, list(signals))
    return finding_id


# ── What Hunter says ──────────────────────────────────────────────

async def test_empty(client):
    assert (await client.get("/api/friction")).json() == {"days": 30, "items": [], "more": 0}


async def test_a_report_is_a_tagged_note_and_an_item(client, apx, db):
    made = await say(client, "  Deploys take too long\n(again) ")
    assert made["counted"] is False
    item = made["item"]
    assert item | {"ref": "", "first_at": "", "last_at": "", "said": []} == {
        "ref": "", "source": "report", "kind": "annoyance", "severity": "medium",
        "title": "Deploys take too long (again)", "detail": None,
        "project": {"id": apx["id"], "apex_id": apx["apex_id"], "key": "APX",
                    "name": "APEX Control"},
        "times": 1, "days": 1, "first_at": "", "last_at": "", "status": "open",
        "came_back": False, "said": [], "close_in": None}
    assert await log(client) == [item]
    note = await db.fetchrow("select * from notes")
    assert str(note["id"]) == made["note_id"] and note["source"] == "dashboard"
    assert note["tags"] == ["friction", "friction:annoyance"]
    assert note["content"] == "Deploys take too long\n(again)"
    event = await db.fetchrow("select * from events where kind = 'friction.reported'")
    assert event["module"] == "oracle" and event["target"] == item["ref"]
    assert "Deploys" not in event["payload"]


async def test_said_again_in_similar_words_counts_for_the_same_item(client, apx, db):
    first = await say(client, "Deploys take too long", kind="pain")
    again = await say(client, "the deploy is taking long again", kind="bug")
    assert again["counted"] is True and again["item"]["ref"] == first["item"]["ref"]
    assert again["item"]["times"] == 2 and again["item"]["kind"] == "pain"  # the first one's
    # Each of the last times is compared, not only the first
    third = await say(client, "a deploy taking long is annoying")
    assert third["item"]["times"] == 3 and third["item"]["severity"] == "high"
    assert third["item"]["title"] == "Deploys take too long"
    assert [s["text"] for s in third["item"]["said"]] == [
        "a deploy taking long is annoying", "the deploy is taking long again",
        "Deploys take too long"]
    other = await say(client, "The deploy page shows the wrong commit")
    assert other["counted"] is False
    assert [i["times"] for i in await log(client)] == [3, 1]


async def test_another_project_s_report_is_another_item(client, apx, ggd):
    await say(client, "Deploys take too long")
    assert (await say(client, "Deploys take too long", project="ggd"))["counted"] is False
    assert [i["project"]["key"] for i in await log(client, project="GGD")] == ["GGD"]
    assert len(await log(client)) == 2


async def test_again_overrules_the_words(client, apx, db):
    first = (await say(client, "Deploys take too long\n" + "really " * 60))["item"]
    counted = await say(client, "waited ten minutes for a one line fix", again=first["ref"][:6])
    assert counted["item"]["ref"] == first["ref"] and counted["item"]["times"] == 2
    # Without a text: the first words again, in full, not as the list cuts them
    counted = await say(client, None, again=first["ref"])
    assert counted["item"]["times"] == 3
    said = [r["content"] for r in await db.fetch("select content from notes order by created_at")]
    assert said[2] == said[0] and len(said[0]) > friction.TITLE_CHARS
    res = await client.post("/api/friction", json={"text": "x", "again": "abcdef"})
    assert res.status_code == 404 and "No report of yours" in res.json()["detail"]


async def test_the_whole_text_is_compared_not_what_the_list_shows(client, apx):
    long = " ".join(f"word{n}" for n in range(120))
    secret = "the key ghp_" + "a1B2" * 8 + " keeps expiring"
    for text in (long, secret):
        ref = (await say(client, text))["item"]["ref"]
        again = await say(client, text)
        assert again["counted"] is True and again["item"]["ref"] == ref


async def test_a_wrong_guess_is_split_off_again(client, apx, db):
    pdf = (await say(client, "can't export the cut list to PDF"))["item"]
    await mark(client, pdf["ref"], "fixed")
    csv = await say(client, "can't export the cut list to CSV", kind="bug")
    assert csv["counted"] is True and csv["item"]["came_back"] is True
    res = await client.post(f"/api/friction/{pdf['ref'][:6]}/split")
    assert res.status_code == 200, res.text
    made = res.json()
    assert (made["title"], made["kind"], made["times"], made["status"], made["came_back"]) == (
        "can't export the cut list to CSV", "bug", 1, "open", False)
    # As it was before: fixed, said once
    assert [(i["ref"], i["status"], i["times"]) for i in await log(client, include_closed=True)
            if i["ref"] != made["ref"]] == [(pdf["ref"], "fixed", 1)]
    assert await db.fetchval("select count(*) from notes") == 2
    for ref in (pdf["ref"], made["ref"]):  # nothing left to split off
        assert (await client.post(f"/api/friction/{ref}/split")).status_code == 409
    assert (await client.post("/api/friction/abcdef/split")).status_code == 404
    # The next one in those words counts for the closest
    assert (await say(client, "can't export the cut list to CSV"))["item"]["ref"] == made["ref"]


async def test_a_split_takes_the_report_it_was_offered_for(client, apx):
    pdf = (await say(client, "can't export the cut list to PDF"))["item"]["ref"]
    wrong = await say(client, "can't export the cut list to CSV")
    right = await say(client, "can't export the cut list to PDF")
    assert right["counted"] is True and right["item"]["ref"] == pdf
    path = f"/api/friction/{pdf}/split"
    made = await client.post(path, params={"note": wrong["note_id"]})
    assert made.status_code == 200, made.text
    assert made.json()["title"] == "can't export the cut list to CSV"
    left = next(i for i in await log(client) if i["ref"] == pdf)
    assert left["times"] == 2 and {s["text"] for s in left["said"]} == {
        "can't export the cut list to PDF"}
    # Pressed twice: the right one stays
    assert (await client.post(path, params={"note": wrong["note_id"]})).status_code == 409
    assert (await client.post(path, params={"note": "nope"})).status_code == 422
    # Its first letters do, as Austin gives them
    assert (await client.post(path, params={"note": right["note_id"][:6]})).status_code == 200


async def test_the_first_words_still_count_after_many_others(client, apx):
    ref = (await say(client, "Deploys take too long"))["item"]["ref"]
    for text in ("waited ten minutes", "one line fix, an hour", "still building", "went for lunch",
                 "nothing live yet", "gave up"):
        await say(client, text, again=ref)
    assert (await say(client, "Deploys take too long"))["item"]["ref"] == ref


@pytest.mark.parametrize("fixed,counts", [("PDF", "CSV"), ("CSV", "PDF"), (None, "CSV")])
async def test_of_two_as_close_the_open_one_counts(client, apx, fixed, counts):
    refs = {"PDF": (await say(client, "can't export the cut list to PDF"))["item"]["ref"]}
    await say(client, "can't export the cut list to CSV")
    refs["CSV"] = (await client.post(f"/api/friction/{refs['PDF']}/split")).json()["ref"]
    if fixed:
        await mark(client, refs[fixed], "fixed")
    # Both open: the one said last
    assert (await say(client, "can't export the cut list"))["item"]["ref"] == refs[counts]


async def test_two_reports_at_once_make_one_item(client, apx):
    await asyncio.gather(*(say(client, "Deploys take too long") for _ in range(5)))
    (item,) = await log(client)
    assert item["times"] == 5


@pytest.mark.parametrize("body,status", [
    ({"project": "ZZZ", "text": "x"}, 404), ({"project": "APX", "text": "  "}, 422),
    ({"project": "APX", "text": "x" * 1001}, 422), ({"project": "APX", "text": "a\u0000"}, 422),
    ({"project": "APX", "text": "x", "kind": "rage"}, 422),
    ({"text": "x", "again": "nope"}, 422), ({"text": "x"}, 422), ({"project": "APX"}, 422),
    ({"project": "APX", "text": "x", "again": "abcdef"}, 422),
])
async def test_a_bad_report_is_refused(client, apx, db, body, status):
    assert (await client.post("/api/friction", json=body)).status_code == status
    assert await db.fetchval("select count(*) from notes") == 0


async def test_an_ordinary_note_is_no_friction(client, apx):
    path = f"/api/projects/{apx['id']}/notes"
    await client.post(path, json={"content": "call the supplier", "tags": ["shop"]})
    assert await log(client) == []
    # Tagged by hand: an annoyance like any other; a link to a note that isn't there is dropped
    await client.post(path, json={"content": "slow", "tags": ["friction"]})
    await client.post(path, json={"content": "blank page",
                                  "tags": ["friction", f"friction-again:{uuid.uuid4()}"]})
    assert {(i["title"], i["kind"], i["times"]) for i in await log(client)} == {
        ("slow", "annoyance", 1), ("blank page", "annoyance", 1)}


async def test_what_looks_like_a_secret_is_not_shown(client, apx):
    item = (await say(client, "the key ghp_" + "a1B2" * 8 + " keeps expiring"))["item"]
    assert "ghp_" not in json.dumps(item) and "left out" in item["title"]


@pytest.mark.parametrize("a,b,same", [
    ("Deploys take too long", "the deploy takes long", True),
    ("Grok reviews are slow", "grok's review is so slow", True),
    ("voice memos fail", "Voice memos fail!", True),
    ("slow", "Slow.", True),
    ("slow", "slow deploys", False),
    ("the deploy page is blank", "deploys take too long", False),
    ("the login page is slow", "the login page is ugly", False),
    ("the login page is slow", "login page still slow on my phone", True),
    ("the the", "it is", False), ("!!!", "!!!", True), ("!!!", "???", False),
    ("stage 3 tab is broken", "stage 4 tab is broken", False),
    ("stage 3 tab is broken", "the stage 3 tab broken again", True),
    ("stage 3 tab is broken", "stage tab is broken", True),
    ("the X axis drifts after the warmup", "the Y axis drifts after the warmup", False),
    ("Fable v5 answers too slow", "Fable v6 answers too slow", False),
    ("the A axis drifts after the warmup", "the B axis drifts after the warmup", False),
    ("the A axis drifts", "The A axis drifts.", True),
    ("A deploy takes too long", "deploy takes too long", True),
    ("the page doesn't load", "the page doesn’t load", True),
    ("the shop's page won't load", "the shop page won't load", True),
])
def test_likeness(a, b, same):
    assert (friction.likeness(a, b) >= friction.SAME) is same
    assert friction.likeness(a, b) == friction.likeness(b, a)


# ── What repeats by itself ────────────────────────────────────────

async def test_an_error_that_repeats_is_an_item(client, apx, db):
    await fail(db, days_ago=2, error="OSError")
    assert await log(client) == []
    await fail(db, times=2, error="TimeoutError")
    (item,) = await log(client)
    assert (item["title"], item["kind"], item["times"], item["days"], item["severity"]) == (
        "The Service ingestors job keeps failing", "bug", 3, 2, "low")
    assert item["detail"] == "Last time: TimeoutError"
    assert item["project"]["key"] == "APX"  # APEX's own job
    await fail(db, days_ago=5)
    assert (await log(client))[0]["severity"] == "medium"
    assert await log(client, days=1) == []  # only 2 of them in the last day
    assert [i["times"] for i in await log(client, days=3)] == [3]


async def test_errors_are_kept_apart_by_kind_target_and_project(client, apx, ggd, db):
    await fail(db, "change_request.status_changed", None, 3, project=ggd, key="GGD-4")
    await fail(db, "change_request.status_changed", None, 2, project=apx)
    await fail(db, "scout.research.failed", None, 3, error="No answer")
    await fail(db, "nexus.sync.failed", "map", 3)
    await fail(db, "job.interrupted", "gone-job", 3, job="Old job")
    found = {i["title"]: i for i in await log(client)}
    assert set(found) == {"Forge requests keep failing", "Scout questions keep failing",
                          "nexus.sync.failed keeps going wrong (map)",
                          "The Old job job keeps being cut off by an API restart"}
    assert found["Forge requests keep failing"]["project"]["key"] == "GGD"
    assert found["Forge requests keep failing"]["detail"] == "Last time: GGD-4"
    assert found["The Old job job keeps being cut off by an API restart"]["kind"] == "annoyance"


async def test_what_is_told_elsewhere_or_went_well_is_left_out(client, apx, db):
    for kind in ("auth.login_failure", "forge.job_failed", "forge.claude_finished", "test.demo",
                 "machine.alert_started", "ledger.income.failed"):
        await fail(db, kind, times=4)
    await fail(db, "job.completed", times=4, status="ok")
    assert await log(client) == []


async def test_a_type_of_request_he_keeps_turning_down(client, apx, db):
    async def request(status, outcome=None, type="scribe.scope_change", note=None, by="scribe"):
        await db.execute(
            """insert into approval_requests (id, type, title, description, proposed_action,
                   requested_by, status, responded_at, response_note, outcome, outcome_at)
               values ($1, $2, 'Reword the goal', 'd', '{}', $6, $3, now(), $4, $5,
                       case when $5::varchar is null then null else now() end)""",
            uuid.uuid4(), type, status, note, outcome, by)
    await request("rejected")
    # What he asked for himself and then turned down is not APEX asking
    for by in ("hunter", "keyboard", "apex-telegram-bot"):
        await request("rejected", by=by)
    await request("approved", "ok")
    await request("approved")
    assert await log(client) == []
    await request("approved", "corrected", note="keep my words")
    for _ in range(3):
        await request("rejected", type="test.demo")
    (item,) = await log(client)
    assert (item["source"], item["kind"], item["times"]) == ("approval", "annoyance", 2)
    assert item["title"] == ("APEX keeps asking for scribe.scope_change, and you turn it down or "
                             "correct it")
    assert "Reword the goal (you said: keep my words)" in item["detail"]
    # The last one is the last he answered: a newer request may have been answered before it
    await db.execute("""update approval_requests set response_note = 'an old one, corrected late',
                            outcome = 'corrected', outcome_at = now() + interval '1 minute'
                        where number = (select min(number) from approval_requests)""")
    (item,) = await log(client)
    assert "an old one, corrected late" in item["detail"]


async def test_an_alert_that_keeps_starting(client, apx, db):
    for hours in range(3):
        await db.execute(
            """insert into machine_alerts (id, rule, sensor, severity, threshold, value, peak,
                                           started_at, ended_at, ended_why)
               values ($1, 'gpu_temp', 'gpu0.temp_c', 'warning', 85, 80, 91,
                       now() - make_interval(hours => $2), now(), 'clear')""",
            uuid.uuid4(), hours + 1)
    (item,) = await log(client)
    assert item["title"] == "GPU 0 temperature: the same alert keeps starting"
    assert item["times"] == 3 and item["project"]["key"] == "APX"


async def test_without_an_apex_project_its_errors_still_show(client, db):
    await fail(db, times=3)
    (item,) = await log(client)
    assert item["project"] is None
    assert (await mark(client, item["ref"], "ignored"))["status"] == "ignored"


# ── Findings and known issues ─────────────────────────────────────

async def test_open_findings_about_bugs_and_visitors_who_stop(client, apx, ggd, db):
    await finding(db, ggd, "Sentry: TypeError", severity="high",
                  signals=["Source: sentry hal/ggd/12"])
    await finding(db, ggd, "plans down", "ux-improvement",
                  signals=["Source: posthog 77 plans 2026-12-29"])
    await finding(db, ggd, "no plans at all", signals=["Source: posthog 77 plans 2026-12-29"])
    await finding(db, ggd, "bounce up", "ux-improvement",
                  signals=["Source: plausible ggd.com bounce 2026-12-29"])
    await finding(db, ggd, "Slow page", "performance")
    await finding(db, ggd, "visitors up", "traffic-opportunity",
                  signals=["Source: plausible ggd.com visitors-up 2026-12-29"])
    await finding(db, ggd, "cheaper plan", "cost-reduction")
    await finding(db, ggd, "fixed", status="done")
    await finding(db, ggd, "no", status="rejected")
    items = await log(client)
    assert {(i["title"], i["kind"]) for i in items} == {
        ("Sentry: TypeError", "bug"), ("plans down", "adoption"), ("bounce up", "adoption"),
        ("no plans at all", "bug"), ("Slow page", "pain")}
    assert await log(client, include_findings=False) == []
    assert items[0]["title"] == "Sentry: TypeError"  # the most severe first
    assert items[0]["times"] is None and items[0]["close_in"] == "findings"
    assert [i["title"] for i in await log(client, kind="pain")] == ["Slow page"]


async def test_open_known_issues(client, ggd, db):
    for n, (type_, status) in enumerate((("bug", "open"), ("ux", "in-progress"), ("debt", None),
                                         ("bug", "resolved"), ("ux", "wont-fix"))):
        await db.execute(
            """insert into known_issues (id, project_id, description, severity, type, fix_status,
                                         workaround) values ($1, $2, $3, 'medium', $4, $5, $6)""",
            uuid.uuid4(), uuid.UUID(ggd["id"]), f"issue {n}", type_, status,
            "press refresh" if n == 0 else None)
    items = {i["title"]: i for i in await log(client)}
    assert {t: i["kind"] for t, i in items.items()} == {
        "issue 0": "bug", "issue 1": "pain", "issue 2": "bug"}
    assert items["issue 0"]["detail"] == "Workaround: press refresh"
    assert items["issue 0"]["close_in"] == "docs"


async def test_a_finding_or_an_issue_is_closed_where_it_lives(client, ggd, db):
    finding_id = await finding(db, ggd, "Sentry: TypeError")
    await db.execute("insert into known_issues (id, project_id, description, severity, type) "
                     "values ($1, $2, 'issue', 'low', 'bug')", uuid.uuid4(), uuid.UUID(ggd["id"]))
    told = {}
    for item in await log(client):
        res = await client.patch(f"/api/friction/{item['ref']}", json={"status": "fixed"})
        assert res.status_code == 409
        told[item["source"]] = res.json()["detail"]
    assert f"/recommend {finding_id.hex[:6]} done" in told["finding"]
    assert "docs/known-issues.md" in told["issue"]
    assert len(await log(client)) == 2


# ── Marks ─────────────────────────────────────────────────────────

async def test_a_fixed_report_comes_back_when_it_is_said_again(client, apx):
    ref = (await say(client, "Deploys take too long"))["item"]["ref"]
    await say(client, "Deploys take too long")
    marked = await mark(client, ref[:6], "fixed")
    assert (marked["status"], marked["times"]) == ("fixed", 2)
    assert await log(client) == []
    assert [i["status"] for i in await log(client, include_closed=True)] == ["fixed"]
    back = await say(client, "deploys take long")
    assert back["counted"] is True
    assert (back["item"]["times"], back["item"]["came_back"]) == (1, True)
    assert [i["ref"] for i in await log(client)] == [ref]


async def test_an_ignored_report_stays_away_until_it_is_said_again(client, apx):
    ref = (await say(client, "Deploys take too long"))["item"]["ref"]
    await mark(client, ref, "ignored")
    assert await log(client) == []
    item = (await say(client, "Deploys take too long"))["item"]
    assert (item["status"], item["times"], item["came_back"]) == ("open", 2, False)


async def test_a_fixed_repeat_comes_back_only_once_it_repeats_again(client, apx, db):
    await fail(db, times=4)
    (item,) = await log(client)
    marked = await mark(client, item["ref"], "fixed")
    assert (marked["status"], marked["times"]) == ("fixed", 4)
    assert await log(client) == []
    # Errors after the mark: the mark is put an hour back
    await db.execute("update events set created_at = now() - interval '1 hour' "
                     "where kind = 'friction.marked'")
    await db.execute("update events set created_at = created_at - interval '2 hours' "
                     "where kind = 'job.failed'")
    await fail(db, times=2)
    assert await log(client) == []
    (closed,) = await log(client, include_closed=True)
    assert (closed["status"], closed["times"]) == ("fixed", 6)
    await fail(db)
    (item,) = await log(client)
    assert (item["times"], item["came_back"], item["status"]) == (3, True, "open")
    # Another job's failures are not touched by the mark
    await fail(db, target="github-ingest", times=3, days_ago=1)
    assert len(await log(client)) == 2


async def test_an_ignored_repeat_stays_away_and_can_be_opened(client, apx, db):
    await fail(db, times=3)
    ref = (await log(client))[0]["ref"]
    await mark(client, ref, "ignored")
    await fail(db, times=5)
    assert await log(client) == []
    assert (await mark(client, ref, "open"))["status"] == "open"
    assert [i["times"] for i in await log(client)] == [8]
    event = await db.fetchrow("select * from events where kind = 'friction.marked' "
                              "order by seq desc limit 1")
    assert event["actor"] == "tester" and event["module"] == "oracle"
    assert json.loads(event["payload"])["from"] == "ignored"


async def test_marking_what_is_not_there(client, apx):
    assert (await client.patch("/api/friction/abcdef", json={"status": "fixed"})).status_code == 404
    for ref in ("abcde", "ABCDEF", "x" * 6, "a" * 13):
        res = await client.patch(f"/api/friction/{ref}", json={"status": "fixed"})
        assert res.status_code == 422
    ref = (await say(client, "slow"))["item"]["ref"]
    assert (await client.patch(f"/api/friction/{ref}", json={"status": "gone"})).status_code == 422


@pytest.mark.parametrize("before", ["open", "ignored"])
async def test_an_event_in_another_shape_is_no_mark(client, apx, before):
    ref = (await say(client, "slow"))["item"]["ref"]
    await mark(client, ref, before)
    for payload in ({}, {"status": "fixed"}, {"status": "fixed", "source": "report", "key": "x"},
                    {"status": "fixed", "source": "report", "key": [1]},
                    {"status": "fixed", "source": "report", "key": ["another"]}):
        res = await client.post("/api/events", json={
            "kind": friction.MARKED, "source": "bot", "target": ref, "payload": payload})
        assert res.status_code == 201, res.text
    assert [i["status"] for i in await log(client, include_closed=True)] == [before]


# ── Which projects ────────────────────────────────────────────────

async def test_a_deleted_project_s_friction_is_gone(client, apx, ggd, db):
    await say(client, "Deploys take too long", project="GGD")
    await fail(db, "change_request.status_changed", None, 3, project=ggd)
    await finding(db, ggd, "Sentry: TypeError")
    await client.delete(f"/api/projects/{ggd['id']}")
    assert await log(client, include_closed=True, include_parked=True) == []


async def test_a_parked_project_s_friction_waits(client, apx, ggd, db):
    await say(client, "Deploys take too long", project="GGD")
    await db.execute("update projects set stage = 'parked' where key = 'GGD'")
    assert await log(client) == []
    assert len(await log(client, include_parked=True)) == 1
    assert len(await log(client, project="ggd")) == 1


async def test_a_project_without_a_key_is_found_past_the_limit(client, apx):
    res = await client.post("/api/projects", json={"name": "No key yet", "type": "saas"})
    loose = res.json()
    await say(client, "Deploys take too long")
    await say(client, "Deploys take too long")
    await client.post(f"/api/projects/{loose['id']}/notes",
                      json={"content": "slow", "tags": ["friction"]})
    for name in (loose["apex_id"], loose["apex_id"].lower()):
        (item,) = await log(client, project=name, limit=1)
        assert item["title"] == "slow"
    assert await log(client, project="APEX-SAAS-202601-ZZZZ") == []


async def test_the_limit_and_the_window(client, apx):
    for text in ("slow deploys", "blank page", "wrong colour"):
        await say(client, text)
    answer = (await client.get("/api/friction", params={"limit": 2})).json()
    assert len(answer["items"]) == 2 and answer["more"] == 1
    for bad in ({"days": 0}, {"days": 91}, {"limit": 0}, {"kind": "rage"}, {"project": "x1"}):
        assert (await client.get("/api/friction", params=bad)).status_code == 422


async def test_needs_a_login(anon):
    assert (await anon.get("/api/friction")).status_code == 401
    assert (await anon.post("/api/friction", json={})).status_code == 401
    assert (await anon.patch("/api/friction/abcdef", json={})).status_code == 401


# ── Austin ────────────────────────────────────────────────────────

async def last_note(db):
    return (await db.fetchval("select id from notes order by created_at desc limit 1")).hex[:6]


async def test_austin_splits_off_the_one_he_named(bot, apx, client, db):
    assert friction_schemas.MAX_SAID == bot.FRICTION_MAX_CHARS
    await send(bot, "/friction APX can't export the cut list to PDF")
    offer = (await send(bot, "/friction APX can't export the cut list to CSV")).splitlines()[1]
    await send(bot, "/friction APX can't export the cut list to PDF")
    undo = offer.removeprefix("Something else? ")
    assert (await send(bot, undo)).startswith(
        "An item of its own now: can't export the cut list to CSV (")
    assert "not any more" in await send(bot, undo)


async def test_austin_takes_a_kind_and_a_length_with_again_too(bot, apx, client, db):
    await send(bot, "/friction APX Deploys take too long")
    ref = (await log(client))[0]["ref"][:6]
    for start in ("/friction APX", f"/friction {ref} again"):
        assert await send(bot, f"{start} {'x' * 1001}") == (
            "That is 1001 characters: 1000 at most. Nothing was logged.")
    await send(bot, f"/friction {ref} again bug: the page is blank")
    await send(bot, f"/friction {ref} split")
    assert ("bug", "the page is blank") in {(i["kind"], i["title"]) for i in await log(client)}


async def test_austin_logs_lists_and_marks(bot, apx, client, db):
    assert (await send(bot, "/friction")).startswith("Friction: nothing.")
    reply = await send(bot, "/friction apx Deploys take too long")
    (item,) = await log(client)
    ref = item["ref"][:6]
    assert reply == f"Logged for APX: Deploys take too long ({ref}, annoyance)"
    assert await db.fetchval("select source from notes") == "telegram"
    reply = await send(bot, "/friction APX the deploy takes long")
    assert reply == (f"Counted for {ref}, 2 times now: Deploys take too long\n"
                     f"Something else? /friction {ref} split {await last_note(db)}")
    now =datetime.now(timezone.utc).astimezone(bot.local_zone())
    listed = await send(bot, "/friction")
    assert listed == (
        "Friction (1), repeats of the last 30 days:\n\n"
        f"{ref} [annoyance, medium] APX: Deploys take too long\n"
        f"You said it 2 times, last {now.strftime('%b')} {now.day}\n\n"
        "Mark one: /friction <ref> fixed (or ignored, open)")
    assert (await send(bot, "/friction APX")).startswith("Friction in APEX Control (1)")
    assert await send(bot, f"/friction {ref.upper()} fixed") == (
        f"{ref} marked fixed: Deploys take too long. It comes back if you say it again")
    assert (await send(bot, f"/friction {ref} ignored")).endswith("It comes back if you say it again")
    await send(bot, f"/friction {ref} fixed")
    assert (await send(bot, "/friction APX")).startswith("Friction in APEX Control: nothing.")
    assert await send(bot, f"/friction {ref} again waited ten minutes") == (
        f"Counted for {ref}, 1 time now: Deploys take too long")
    assert "Back after it was marked fixed" in await send(bot, "/friction")
    await send(bot, f"/friction {ref} again")
    assert (await log(client))[0]["times"] == 2
    split = await send(bot, f"/friction {ref} split")
    assert split.startswith("An item of its own now: Deploys take too long (") and ref not in split


async def test_austin_kinds(bot, apx, client):
    await send(bot, "/friction APX bug: the page is blank")
    await send(bot, "/friction APX User: sign-up is confusing")
    await send(bot, "/friction APX adoption: nobody finds the export")
    await send(bot, "/friction APX note: this colon stays")
    assert sorted((i["kind"], i["title"]) for i in await log(client)) == [
        ("adoption", "nobody finds the export"), ("annoyance", "note: this colon stays"),
        ("bug", "the page is blank"), ("pain", "sign-up is confusing")]


async def test_austin_says_what_is_wrong(bot, apx, client, db):
    await fail(db, times=3)
    ref = (await log(client))[0]["ref"][:6]
    assert "counted by itself" in await send(bot, f"/friction {ref} again")
    assert "Usage:" in await send(bot, f"/friction {ref}")
    for wrong in ("fixed now", "split it", "maybe"):
        assert "Usage:" in await send(bot, f"/friction {ref} {wrong}")
    assert "counted by itself" in await send(bot, f"/friction {ref} split")
    assert "Usage:" in await send(bot, "/friction toolongkey x")
    assert "No project with the key ZZZ" in await send(bot, "/friction ZZZ slow")
    assert "No friction item ffffff" in await send(bot, "/friction ffffff fixed")
    assert "No report of yours has the ref ffffff" in await send(bot, "/friction ffffff again")
    assert "Edited messages" in await send(bot, "/friction APX slow", edited=True)
    assert "Edited messages" in await send(bot, f"/friction {ref} fixed", edited=True)
    assert await db.fetchval("select count(*) from notes") == 0
    issue = await finding(db, apx, "Sentry: TypeError")
    listed = await send(bot, "/friction")
    assert "3 times, last" in listed and "An open finding: /recommend marks it" in listed
    found = next(i for i in await log(client) if i["source"] == "finding")
    assert f"/recommend {issue.hex[:6]} done" in await send(
        bot, f"/friction {found['ref'][:6]} fixed")
    assert (await send(bot, f"/friction {ref} fixed")).endswith("It comes back if it keeps happening")
    assert (await send(bot, f"/friction {ref} ignored")).endswith("It stays away")


def test_plain_words_for_friction():
    keys, commands = frozenset({"APX", "GGD"}), frozenset({"friction"})
    for said in ("friction", "show me the friction log", "what keeps getting in my way?"):
        assert understand(said, keys, commands) == Understood(RUN, "/friction")
    for said in ("log friction for APX: deploys take too long",
                 "Friction with APX, deploys take too long."):
        assert understand(said, keys, commands) == Understood(
            ASK, "/friction APX deploys take too long")
    for said in ("friction on the lathe is bad", "Friction on PTFE liners is the lowest"):
        assert understand(said, keys, commands) is None
    # Asked to log it, a word in capitals was meant as a key
    assert "no project with the key GGX" in understand(
        "log friction for GGX: too slow", keys, commands).reply
    assert check_command("/friction apx", keys, commands) == Understood(RUN, "/friction APX")
    assert check_command("/friction apx slow", keys, commands) == Understood(
        ASK, "/friction APX slow")
    assert check_command("/friction abcdef fixed", keys, commands) is None


def test_the_command_is_in_the_bot_and_botfather_s_list():
    from src.telegram_bot import bot as module
    assert "friction" in module.COMMANDS
    assert "\nfriction - " in open("README.md", encoding="utf-8").read()
