"""The Nexus map (src/nexus.py, GET /api/nexus): which module an event goes from and to, each module's
state in words, and how much the page may draw."""
import ast
import importlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from src import forge_rules, gpu_broker, nexus
from src.events import emit
from src.gpu_broker import Hold
from src.nexus import Facts, Pace, Trip, pace, states, travel
from src.scheduler.jobs import HEARTBEAT, JOBS
from tests.conftest import INTERNAL_KEY, USERNAME

NOW = datetime(2027, 1, 1, 12, tzinfo=timezone.utc)
BOT = {"X-Bot-Auth": INTERNAL_KEY}


@pytest.fixture(autouse=True)
def nothing_kept(monkeypatch):
    monkeypatch.setattr(nexus, "_sent_before", None)


# ── From an event to a trip ───────────────────────────────────────

@pytest.mark.parametrize("event, trip", [
    # The scheduler starts a job for a module
    ({"kind": "job.completed", "source": "scheduler", "module": "oracle", "target": "site-look"}, ("core", "oracle")),
    ({"kind": "job.failed", "source": "scheduler", "module": "core", "target": "ups-watch"}, ("core", "morpheus")),
    ({"kind": "job.completed", "source": "scheduler", "module": "core", "target": "idea-specs"}, ("core", "ideas")),
    ({"kind": "job.completed", "source": "scheduler", "module": "core", "target": HEARTBEAT}, (None, "core")),
    # A missed run never started
    ({"kind": "job.missed", "source": "scheduler", "module": "oracle", "target": "site-look"}, (None, "oracle")),
    # Who asked, from the actor
    ({"kind": "change_request.created", "source": "api", "module": "forge", "actor": "tester"}, ("nexus", "forge")),
    ({"kind": "change_request.created", "source": "api", "module": "forge", "actor": "apex-telegram-bot"},
     ("austin", "forge")),
    ({"kind": "approval.approved", "source": "api", "module": "core", "actor": "dashboard:tester"}, ("nexus", "core")),
    ({"kind": "approval.approved", "source": "api", "module": "core", "actor": "telegram"}, ("austin", "core")),
    ({"kind": "approval.requested", "source": "api", "module": "core", "actor": "sentinel"}, ("sentinel", "core")),
    ({"kind": "approval.requested", "source": "api", "module": "core", "actor": "Ventures CEO"}, ("ventures", "core")),
    # A question Austin passes on to Hermes
    ({"kind": "hermes.chat.completed", "source": "api", "module": "austin", "target": "hermes", "actor": "apex-telegram-bot"},
     ("austin", "hermes")),
    ({"kind": "hermes.transcribe.completed", "source": "api", "module": "austin", "target": "hermes",
      "actor": "apex-telegram-bot"}, ("austin", "hermes")),
    # Another model reads the pictures, whatever the event's target says
    ({"kind": "austin.picture.completed", "source": "api", "module": "austin", "target": "hermes",
      "actor": "apex-telegram-bot"}, (None, "austin")),
    # A game: the Windows side holds the GPU work
    ({"kind": "gpu.hold.set", "source": "api", "module": "core", "actor": "morpheus"}, ("morpheus", "core")),
    ({"kind": "approval.requested", "source": "api", "module": "core", "actor": "idea-scores"}, ("ideas", "core")),
    # What became of a fan step, for Sentinel's fan curve check
    ({"kind": "machine.fan_step", "source": "morpheus", "module": "sentinel", "target": "machine.fan_config"},
     ("morpheus", "sentinel")),
    # An approval request by "hunter" says who, not from where: Austin and the dashboard both write it
    ({"kind": "approval.requested", "source": "api", "module": "core", "actor": "tester"}, (None, "core")),
    ({"kind": "approval.outcome_failed", "source": "api", "module": "core", "actor": "morpheus (not counted)"},
     ("morpheus", "core")),
    ({"kind": "approval.outcome_ok", "source": "api", "module": "core", "actor": "idea-specs"}, ("ideas", "core")),
    # Findings go to Oracle, whoever made them
    ({"kind": "finding.created", "source": "findings-ingest", "module": "sentinel"}, ("sentinel", "oracle")),
    ({"kind": "finding.created", "source": "credit-watchdog", "module": "ledger"}, ("ledger", "oracle")),
    ({"kind": "finding.created", "source": "daily-findings", "module": "oracle"}, (None, "oracle")),
    # Ideas have no module of their own in the table
    ({"kind": "idea.spec_approved", "source": "api", "module": "core", "actor": "tester"}, ("nexus", "ideas")),
    ({"kind": "idea.scored", "source": "api", "module": "oracle"}, ("oracle", "ideas")),
    # A module's own work
    ({"kind": "forge.pr_opened", "source": "forge_worker", "module": "forge", "actor": "forge-worker"}, (None, "forge")),
    # Left at the default module: still its own work, never a link to Core
    ({"kind": "grok.lessons_proposed", "source": "grok-learn", "module": "core"}, (None, "forge")),
    ({"kind": "ventures.promotion", "source": "ventures", "module": "core"}, (None, "ventures")),
    ({"kind": "backlog.something", "source": "gpu_backlog", "module": "core"}, (None, "ledger")),
    # Nobody is named: no sender is made up
    ({"kind": "task.created", "source": "api", "module": "core"}, (None, "core")),
    ({"kind": "scout.research.completed", "source": "api", "module": "scout", "actor": "someone else"},
     (None, "scout")),
    ({"kind": "decision.created", "source": "cli", "module": "scribe"}, (None, "scribe")),
    ({"kind": "connector.call", "source": "connector", "module": "core"}, (None, "core")),
    ({"kind": "a.b", "source": "x", "module": "not on the map"}, (None, "core")),
])
def test_an_event_becomes_a_trip(event, trip):
    assert travel(**event, dashboard_user="tester") == Trip(receiver=trip[1], sender=trip[0])


def test_no_dashboard_user_matches_nobody():
    assert travel("task.created", "api", "core", actor="", dashboard_user="").sender is None


def emitted_sources():
    """(file, source) of every event that src writes. The source is None where only running the code tells."""
    for path in sorted(Path("src").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "id", getattr(node.func, "attr", ""))
            given = [k.value for k in node.keywords if k.arg == "source"]
            if name == "emit":
                given = node.args[1:2] or given or [ast.Constant(None)]
            elif name != "Event" or not given:
                continue
            try:  # a word, or a name the file has for one
                module = importlib.import_module(".".join(path.with_suffix("").parts))
                source = eval(ast.unparse(given[0]), dict(vars(module)))
            except (NameError, AttributeError):
                source = None
            yield path.as_posix(), source


def test_every_part_that_writes_events_is_known():
    """A new source of events has to be put on the map: in SOURCES, or in OUTSIDE if it is no module."""
    found = set(emitted_sources())
    assert {"scheduler", "forge_worker", "scribe", "api"} <= {source for _, source in found}
    assert [x for x in found if x[1] and x[1] not in nexus.SOURCES and x[1] not in nexus.OUTSIDE] == []
    # Where the source is given by the caller. Another file here needs a look: can the map know its sources?
    assert {path for path, source in found if source is None} == {
        "src/events.py", "src/api/routers/events.py", "src/findings_ingest/store.py"}


def test_every_module_named_is_on_the_map():
    assert set(forge_rules.MODULES) <= nexus.IDS
    named = [*nexus.SOURCES.values(), *nexus.ACTORS.values(), *nexus.JOB_MODULES.values(),
             *(to for _, to in nexus.ABOUT), *(nexus.job_module(job.id, job.module) for job in JOBS)]
    assert set(named) <= nexus.IDS
    assert {job.id for job in JOBS} >= set(nexus.JOB_MODULES)


# ── States ────────────────────────────────────────────────────────

def ran(result="ok", minutes=1, error=None):
    return SimpleNamespace(last_result=result, last_error=error, last_run=minutes and NOW - timedelta(minutes=minutes))


def facts(**given):
    given.setdefault("jobs", {HEARTBEAT: ran()})
    return Facts(now=NOW, **given)


def test_quiet_and_busy_modules():
    found = states(facts(), {"scout": 3, "austin": 1})
    assert found["hermes"] == ("quiet", "Nothing logged in the last 24 hours")
    assert found["scout"] == ("fine", "3 events in the last 24 hours")
    assert found["austin"] == ("fine", "1 event in the last 24 hours")
    assert found["nexus"] == ("fine", "Running: you are looking at it")
    assert set(found) == nexus.IDS


def test_jobs_speak_for_their_module():
    jobs = {HEARTBEAT: ran(), "scribe-sync": ran(), "doc-freshness": ran(), "site-look": ran("running"),
            "ledger-income": ran("failed"), "machine-readings": ran("missed"), "machine-history": ran("interrupted"),
            "github-ingest": ran("failed"), "forge-look": ran(), "a-job-that-is-gone": ran("failed")}
    found = states(facts(jobs=jobs), {})
    assert found["scribe"] == ("fine", "The last run of its 2 jobs went well")
    assert found["forge"] == ("fine", "The last run of its job went well")
    assert found["oracle"] == ("working", "Running: Look at the live pages")
    assert found["ledger"] == ("trouble", "The job “Income” failed")
    assert found["sentinel"] == ("trouble", "3 of its jobs went wrong: Machine readings, Machine history and 1 more")


def test_a_failure_stands_until_the_next_run_has_ended():
    again = {HEARTBEAT: ran(), "ups-watch": ran("running", error="TimeoutError"), "site-look": ran("running")}
    found = states(facts(jobs=again, windows_at=NOW), {})
    assert found["morpheus"] == ("trouble", "The job “UPS watch” failed, and runs again now")
    assert found["oracle"][0] == "working"
    for kind, said in (("missed", "missed its last run"), ("interrupted", "was cut off")):
        found = states(facts(jobs={HEARTBEAT: ran(), "scribe-sync": ran("running", error=kind)}), {})
        assert found["scribe"] == ("trouble", f"The job “Project documents” {said}, and runs again now")


def test_two_kinds_of_trouble_are_both_said():
    found = states(facts(alerts=1, jobs={HEARTBEAT: ran(), "github-ingest": ran("failed")}), {})
    assert found["sentinel"] == ("trouble", "1 machine alert open. The job “GitHub ingestor” failed")


def test_core_says_when_the_scheduler_stands_still():
    assert states(facts(), {})["core"] == ("fine", "The last run of its job went well")
    assert states(facts(jobs={}), {})["core"] == ("trouble", "The scheduler has not run yet")
    assert states(facts(jobs={HEARTBEAT: ran("running", minutes=None)}), {})["core"][0] == "trouble"
    late = states(facts(jobs={HEARTBEAT: ran(minutes=40)}), {})["core"]
    assert late[0] == "trouble" and late[1].startswith("The scheduler has run no jobs for 40 minutes")
    assert states(facts(paused=True), {})["core"][0] == "paused"


def ago(minutes):
    return NOW - timedelta(minutes=minutes)


def test_forge_says_what_it_builds():
    def forge(**given):
        return states(facts(**given), {})["forge"]
    assert forge(building={"APX-3": ago(5)}, queued=[ago(200), ago(1)]) == ("working", "Building APX-3, 2 requests waiting")
    assert forge(queued=[ago(1)]) == ("working", "1 request waiting")
    assert forge(queued=[ago(200)], paused=True) == ("paused", "Paused with /pause, 1 request waiting")
    # Stuck, by the supervisor's limits
    assert forge(building={"APX-3": ago(95)}) == ("trouble", "APX-3 has been building for 95 minutes")
    assert forge(queued=[ago(300), ago(1)]) == ("trouble", "2 requests waiting for 5 hours, and nothing is being built")


def test_a_skipped_run_is_not_called_a_good_one():
    jobs = {HEARTBEAT: ran(), "site-look": ran("skipped"), "daily-findings": ran(), "ledger-income": ran("skipped")}
    found = states(facts(jobs=jobs), {})
    assert found["oracle"] == ("fine", "The last run of 1 of its 2 jobs went well, the others had nothing to do")
    jobs["site-look"] = ran(None)  # a new job that hasn't had its turn
    assert states(facts(jobs=jobs), {})["oracle"] == (
        "fine", "The last run of 1 of its 2 jobs went well, the others haven't run yet")
    assert found["ledger"] == ("quiet", "Nothing logged in the last 24 hours")


def test_hermes_waits_while_gaming():
    hold = Hold("gaming", "morpheus", NOW)
    assert states(facts(hold=hold, hermes_busy=True), {})["hermes"] == ("paused", "Waits: Hunter is gaming")
    assert states(facts(hold=Hold("in_use", "manual", NOW), hermes_busy=True), {})["hermes"][0] == "working"


def test_the_machine_s_side():
    found = states(facts(windows_at=NOW - timedelta(minutes=1), alerts=1), {})
    assert found["morpheus"] == ("fine", "Sending its readings from Windows")
    assert found["sentinel"] == ("trouble", "1 machine alert open")
    assert states(facts(windows_at=NOW - timedelta(minutes=9)), {})["morpheus"][0] == "trouble"
    assert states(facts(), {})["morpheus"] == ("quiet", "No readings from Windows in the last 7 days")
    # A failed job counts before its readings do
    bad = states(facts(windows_at=NOW, jobs={HEARTBEAT: ran(), "ups-watch": ran("failed")}), {})
    assert bad["morpheus"] == ("trouble", "The job “UPS watch” failed")


# ── How much may be drawn ─────────────────────────────────────────

@pytest.mark.parametrize("given, expected", [
    ({}, Pace("full")),
    ({"mode": "high_performance", "gpu_pct": 40}, Pace("full")),
    ({"hold": Hold("gaming", "manual", NOW)}, Pace("off", "Hunter is gaming")),
    ({"hold": Hold("gaming", "ups", NOW)}, Pace("off", "the PC is shutting down after a power loss")),
    ({"hold": Hold("in_use", "manual", NOW)}, Pace("still", "the PC is in use")),
    ({"gpu_jobs": 1}, Pace("still", "the graphics card is working on something else")),
    ({"mode": "covert_sleep"}, Pace("still", "the PC is in Covert mode")),
    ({"mode": "quiet_build"}, Pace("still", "the PC is in Quiet Build mode")),
    ({"gpu_pct": 70}, Pace("still", "the graphics card is busy")),
])
def test_the_map_gives_way(given, expected):
    assert pace(**{"hold": None, "gpu_jobs": 0, "mode": None, "gpu_pct": None, **given}) == expected


# ── The API ───────────────────────────────────────────────────────

async def test_only_for_those_signed_in(anon):
    assert (await anon.get("/api/nexus")).status_code == 401


async def test_an_empty_map_shows_no_traffic(client):
    found = (await client.get("/api/nexus")).json()
    assert [m["id"] for m in found["modules"]] == [m.id for m in nexus.MODULES]
    assert all(m["words"] for m in found["modules"])
    assert (found["links"], found["recent"], found["seq"]) == ([], [], 0)
    assert found["pace"] == {"level": "full", "why": ""}


async def test_links_are_counted_from_events(client, db):
    for status in ("ok", "ok", "error"):
        await emit("job.completed" if status == "ok" else "job.failed", "scheduler", module="oracle",
                   target="site-look", status=status)
    await emit("change_request.created", "api", module="forge", actor=USERNAME)
    await emit("note.created", "api", payload={"text": "private words"})
    await emit("job.completed", "scheduler", module="ledger", target="ledger-totals")
    await db.execute("update events set created_at = now() - interval '25 hours' where module = 'ledger'")
    # The clock stepped back: the failure is still the newest of its link
    await db.execute("update events set created_at = now() - interval '1 minute' where kind = 'job.failed'")
    res = await client.get("/api/nexus")
    found = res.json()
    links = {(link["sender"], link["receiver"]): link for link in found["links"]}
    assert set(links) == {("core", "oracle"), ("nexus", "forge")}  # the ledger's is over a day old
    oracle = links["core", "oracle"]
    assert (oracle["count"], oracle["errors"], oracle["last_what"]) == (3, 1, "job failed")
    events = {m["id"]: m["events"] for m in found["modules"]}
    assert (events["core"], events["oracle"], events["forge"], events["ledger"]) == (4, 3, 1, 0)
    assert [t["what"] for t in found["recent"]] == [
        "note created", "change request created", "job failed", "job completed", "job completed"]
    assert found["recent"][0] | {"at": None} == {
        "seq": found["seq"], "at": None, "sender": None, "receiver": "core", "project": None, "what": "note created",
        "ok": True}
    assert found["recent"][2]["ok"] is False
    assert "private words" not in res.text


@pytest.fixture
async def shop(client):
    res = await client.post("/api/projects", json={"name": "Example Shop", "key": "EXS", "type": "saas"})
    assert res.status_code == 201, res.text
    return res.json()


async def test_an_event_about_a_project_goes_on_to_it(client, db, shop):
    node = "project:EXS"
    await db.execute("delete from events")  # the project's own beginning
    await emit("change_request.created", "api", module="forge", actor=USERNAME, project_id=UUID(shop["id"]))
    await emit("forge.job_failed", "forge_worker", module="forge", status="error", project_id=UUID(shop["id"]))
    await emit("change_request.created", "api", module="forge", actor=USERNAME)
    await db.execute("update events set created_at = now() - interval '20 minutes' where kind = 'forge.job_failed'")
    found = (await client.get("/api/nexus")).json()
    links = {(link["sender"], link["receiver"]): link for link in found["links"]}
    assert set(links) == {("nexus", "forge"), ("forge", node)}
    # A dot for each event of the last 15 minutes, in its project's color
    assert links["nexus", "forge"]["lately"] == {node: 1, "": 1}
    assert (links["forge", node]["count"], links["forge", node]["errors"], links["forge", node]["lately"]) == (
        2, 1, {node: 1})
    assert [t["project"] for t in found["recent"]] == [None, node, node]
    shown, = found["projects"]
    assert (shown["id"], shown["events"], shown["state"]) == (node, 2, "fine")
    numbers = found["numbers"]
    assert (numbers["hour"], numbers["day"], numbers["errors"]) == (3, 3, 1)


async def test_projects_keep_their_color_and_the_stalest_are_left_out(client, db):
    for n in range(nexus.PROJECTS + 2):
        await db.execute(
            "insert into projects (id, apex_id, key, name, type, stage, owner, created_at, updated_at, deleted_at) "
            "values (gen_random_uuid(), $1, $2, $2, 'saas', 'live', 'x', now() + make_interval(mins => $3), "
            "now() - make_interval(mins => $3), $4)",
            f"apx-{n}", f"P{chr(65 + n)}", n, datetime.now(timezone.utc) if n == 0 else None)
    found = (await client.get("/api/nexus")).json()
    assert [(p["key"], p["color"]) for p in found["projects"]] == [
        # The first one made is deleted: its color is free again for the thirteenth
        (f"P{chr(65 + n)}", n % nexus.PROJECTS) for n in range(1, nexus.PROJECTS + 1)]
    assert found["projects_left_out"] == 1
    # The second one changes no longer: the fourteenth takes its place, and the next free color
    await db.execute("update projects set updated_at = now() - interval '1 day' where key = 'PB'")
    found = (await client.get("/api/nexus")).json()
    assert [(p["key"], p["color"]) for p in found["projects"]][-2:] == [("PM", 0), ("PN", 1)]
    await db.execute("update projects set updated_at = now() - interval '1 day' where key in ('PC', 'PB')")
    await db.execute("update projects set deleted_at = null, updated_at = now() where key = 'PA'")
    found = (await client.get("/api/nexus")).json()
    colors = {p["key"]: p["color"] for p in found["projects"]}
    assert (colors["PA"], colors["PM"], colors["PN"]) == (0, 1, 2)  # PM's own is PA's now
    # One that waits for an OK is never left out for one that only changed later
    assert "PB" not in colors
    res = await client.post("/api/approvals", json={"type": "newsletter.send", "title": "x", "description": "x",
                                                    "project": "PB", "requested_by": "sentinel"})
    assert res.status_code == 201, res.text
    await db.execute("update projects set updated_at = now() - interval '1 day' where key = 'PB'")
    found = (await client.get("/api/nexus")).json()
    assert [w["node"] for w in found["waiting"]] == ["project:PB"]
    assert (len(found["projects"]), found["projects_left_out"]) == (nexus.PROJECTS, 2)
    assert next(p for p in found["projects"] if p["key"] == "PB")["state"] == "waiting"


async def test_what_waits_for_an_ok_stands_at_its_project_or_who_asked(client, db, shop):
    node = "project:EXS"
    for body in ({"project": "EXS", "requested_by": "sentinel"}, {"requested_by": "sentinel"},
                 {"requested_by": "someone"}):
        res = await client.post("/api/approvals", json={
            "type": "newsletter.send", "title": "Private title", "description": "x", **body})
        assert res.status_code == 201, res.text
    # A suggestion waits to be read, not for an OK
    res = await client.post("/api/approvals", json={
        "type": "oracle.finding", "title": "Private title", "description": "x", "project": "EXS",
        "requested_by": "oracle"})
    assert (res.status_code, res.json()["level"]) == (201, "L1"), res.text
    await db.execute("update approval_requests set expires_at = now() - interval '1 minute' where requested_by = 'someone'")
    res = await client.get("/api/nexus")
    found = res.json()
    assert [w["node"] for w in found["waiting"]] == [node, "sentinel"]
    assert found["numbers"]["waiting"] == 2 and "Private title" not in res.text
    assert next(m for m in found["modules"] if m["id"] == "sentinel")["waiting"] == 1
    assert (found["projects"][0]["state"], found["projects"][0]["words"]) == ("waiting", "1 waits for your OK")


def test_a_project_in_words():
    project = nexus.OnMap("project:EXS", "EXS", "Example Shop", 0)
    assert nexus.project_state(project, 0) == ("quiet", "Nothing logged in the last 24 hours")
    assert nexus.project_state(project, 1) == ("fine", "1 event in the last 24 hours")
    project.queued = 2
    assert nexus.project_state(project, 0) == ("fine", "2 requests in the queue")
    project.building = ["EXS-1"]
    assert nexus.project_state(project, 1) == ("working", "Building EXS-1, 2 requests in the queue")
    project.waiting = 3
    assert nexus.project_state(project, 1) == (
        "waiting", "Building EXS-1, 3 wait for your OK, 2 requests in the queue")


async def test_only_the_newest_events_are_sent_along(client):
    for _ in range(nexus.RECENT + 3):
        await emit("note.created", "api")
    found = (await client.get("/api/nexus")).json()
    assert len(found["recent"]) == nexus.RECENT
    assert found["recent"][0]["seq"] == found["seq"] > found["recent"][-1]["seq"]
    assert next(m for m in found["modules"] if m["id"] == "core")["events"] == nexus.RECENT + 3


async def test_a_real_game_turns_the_3d_off(client, db):
    res = await client.put("/api/gpu/holds/manual", json={"level": "gaming", "reason": "private raid"})
    assert res.status_code == 200
    res = await client.get("/api/nexus")
    assert res.json()["pace"] == {"level": "off", "why": "Hunter is gaming"}
    assert "private raid" not in res.text
    await db.execute("update gpu_presence set until = now() - interval '1 second'")
    assert (await client.get("/api/nexus")).json()["pace"]["level"] == "full"


async def test_a_job_under_way_runs_from_core_to_its_module(client, db):
    for job in ("site-look", HEARTBEAT):  # Core's own goes nowhere
        await db.execute("insert into jobs_registry (id, apscheduler_id, name, last_result) "
                         "values (gen_random_uuid(), $1, 'x', 'running')", job)
    found = (await client.get("/api/nexus")).json()
    link, = found["links"]
    assert (link["sender"], link["receiver"], link["running"], link["count"], link["last_at"]) == (
        "core", "oracle", True, 0, None)
    assert found["numbers"]["jobs"] == 2


async def test_a_running_model_makes_the_map_stand_still(client):
    async with gpu_broker.get_broker().job("gpt-oss:20b", gpu_broker.INTERACTIVE, "hermes.chat"):
        found = (await client.get("/api/nexus")).json()
    assert found["pace"]["level"] == "still"
    assert next(m for m in found["modules"] if m["id"] == "hermes")["words"] == "Answering a question"


async def test_states_come_from_what_apex_keeps(client, db, project):
    for name, key, status in (("one", "DEM-1", "building"), ("two", "DEM-2", "queued")):
        await db.execute("insert into change_requests (id, key, number, project_id, requested_by, text, status) "
                         "values (gen_random_uuid(), $1, $2, $3::uuid, 'tester', $4, $5)",
                         key, int(key[-1]), project["id"], name, status)
    await db.execute("insert into jobs_registry (id, apscheduler_id, name, last_run, last_result) values "
                     "(gen_random_uuid(), $1, 'Scheduler heartbeat', now(), 'ok'), "
                     "(gen_random_uuid(), 'scribe-sync', 'Project documents', now(), 'failed')", HEARTBEAT)
    for source, sensor, value, minutes in (("windows", "fan.cpu.rpm", 900, 1), ("nvidia", "gpu0.util_pct", 95, 2), ("linux", "cpu.util_pct", 3, 1),
                                           ("nvidia", "gpu0.util_pct", 10, 4)):
        await db.execute("insert into machine_readings (taken_at, source, sensor, value) values "
                         "(now() - make_interval(mins => $4), $1, $2, $3)", source, sensor, value, minutes)
    found = (await client.get("/api/nexus")).json()
    words = {m["id"]: (m["state"], m["words"]) for m in found["modules"]}
    assert words["forge"] == ("working", "Building DEM-1, 1 request waiting")
    assert words["scribe"] == ("trouble", "The job “Project documents” failed")
    assert words["core"][0] == "fine"
    demo, = found["projects"]  # made without a key: its APEX id stands in
    assert demo["id"] == f"project:{project['apex_id']}"
    assert {link["sender"]: link["running"] for link in found["links"] if link["receiver"] == demo["id"]} == {
        "core": False, "forge": True}  # making the project was Core's
    assert demo["words"] == "Building DEM-1, 1 request in the queue"
    numbers = found["numbers"]
    assert (numbers["building"], numbers["queued"], numbers["gpu_pct"]) == (1, 1, 95)
    assert numbers["cpu_pct"] is None  # WSL's own isn't the PC's
    assert words["morpheus"] == ("fine", "Sending its readings from Windows")
    assert found["pace"] == {"level": "still", "why": "the graphics card is busy"}  # by the newest reading
    assert next(m for m in found["modules"] if m["id"] == "scribe")["last_at"]  # its job's run, not an event


async def test_a_game_seen_by_the_windows_side_is_a_trip_from_morpheus(client):
    from tests.conftest import MORPHEUS_KEY
    res = await client.put("/api/gpu/holds/morpheus", json={"level": "gaming"},
                           headers={"X-Bot-Auth": MORPHEUS_KEY, "Authorization": ""})
    assert res.status_code == 200, res.text
    found = (await client.get("/api/nexus")).json()
    assert [(t["sender"], t["receiver"]) for t in found["recent"]] == [("morpheus", "core")]
    # Cleared on the dashboard: that came from there, though the hold was Morpheus's
    assert (await client.delete("/api/gpu/holds")).status_code == 200
    found = (await client.get("/api/nexus")).json()
    assert [(t["sender"], t["receiver"]) for t in found["recent"]][0] == ("nexus", "core")


async def test_a_week_of_readings_is_searched_once_in_a_while(client, db, monkeypatch):
    async def words():
        found = (await client.get("/api/nexus")).json()
        return next(m["words"] for m in found["modules"] if m["id"] == "morpheus")

    async def reading(age):
        await db.execute("insert into machine_readings (taken_at, source, sensor, value) values "
                         "(now() - $1::interval, 'windows', 'fan.cpu.rpm', 900)", age)
    assert await words() == "No readings from Windows in the last 7 days"
    await reading(timedelta(days=3))
    assert await words() == "No readings from Windows in the last 7 days"  # the answer kept
    monkeypatch.setattr(nexus, "_sent_before", (None, datetime.now(timezone.utc)))  # its time is up
    assert await words() == "Its readings from Windows have stopped"
    await reading(timedelta(minutes=1))
    assert await words() == "Sending its readings from Windows"  # a fresh one shows at once
    assert nexus._sent_before is None


async def test_windows_readings_that_stopped_days_ago_still_need_a_look(client, db):
    await db.execute("insert into machine_readings (taken_at, source, sensor, value) values "
                     "(now() - interval '3 days', 'windows', 'fan.cpu.rpm', 900)")
    found = (await client.get("/api/nexus")).json()
    morpheus = next(m for m in found["modules"] if m["id"] == "morpheus")
    assert (morpheus["state"], morpheus["words"]) == ("trouble", "Its readings from Windows have stopped")
