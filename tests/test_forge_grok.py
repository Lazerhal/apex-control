"""Forge's Grok lane: the switch, what it may change, what leaves the PC, its limits and the trial's
count. bwrap is a fake script that plays Grok's part, and grok one that answers for its allowance.
The sandbox itself is Forge Lite's (tests/test_forge_lite.py runs the real one where it is installed).
"""
import asyncio
import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src import grok_trial
from src.forge_worker import grok, lite
from src.forge_worker import worker as worker_module
from src.forge_worker.grok import GrokRun, change_problem, may_change
from src.forge_worker.settings import WorkerSettings
from src.grok_rules import GROK_TRAILER, commits_by
from tests.test_change_requests import URL, new_cr, new_project
# Fixtures are used by name
from tests.test_forge_worker import (PR, apx, cr_row, engine, fakes, git, git_identity, repo,  # noqa: F401
                                     settings, worker, worker_events)

KEY = "fake-grok-login-0123456789-0123456789"
RENEW = "fake-renewal-0123456789"

# Plays bwrap and, inside it, Grok
FAKE_BWRAP = """#!{python}
import json, os, pathlib, sys, time
here = pathlib.Path(__file__).parent
if sys.argv[-1] == "--version":
    sys.exit(json.loads((here / "grok_plan.json").read_text()).get("version_exit", 0))
plan = json.loads((here / "grok_plan.json").read_text())
prompt = sys.argv[sys.argv.index("/opt/prompt.md") - 1]
with open(here / "grok_calls.jsonl", "a") as f:
    f.write(json.dumps({{"argv": sys.argv[1:], "prompt": pathlib.Path(prompt).read_text(),
                        "cwd": os.getcwd(), "env": dict(os.environ)}}) + "\\n")
print(plan.get("notes", ""), file=sys.stderr, flush=True)
for event in plan["events"]:
    print(json.dumps(event), flush=True)
time.sleep(plan.get("sleep", 0))
for name, content in plan["write"].items():
    path = pathlib.Path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
sys.exit(plan.get("exit", 0))
"""

# Plays grok agent stdio, outside the sandbox: says what is used and renews the login if asked to
FAKE_GROK = """#!{python}
import json, os, pathlib, sys, time
here = pathlib.Path(__file__).parent
plan = json.loads((here / "allowance_plan.json").read_text())
with open(here / "allowance_calls.jsonl", "a") as f:
    f.write(json.dumps({{"argv": sys.argv[1:], "cwd": os.getcwd(), "env": dict(os.environ)}}) + "\\n")
if sys.argv[1] == "--version":
    sys.exit(print("grok 1.0.122"))
if sys.argv[1] == "usage":
    print(plan.get("usage", ""))
    print(plan.get("usage_error", ""), file=sys.stderr)
    sys.exit(plan.get("usage_exit", 0))
if plan.get("exit"):
    sys.exit(plan["exit"])
if plan.get("renewed"):
    auth = pathlib.Path(os.environ["GROK_HOME"], "auth.json")
    stored = json.loads(auth.read_text())
    next(iter(stored.values()))["expires_at"] = plan["renewed"]
    auth.write_text("{{" if plan.get("writes_slowly") else json.dumps(stored))
print("not json")
for line in sys.stdin:
    asked = json.loads(line)
    print(json.dumps({{"jsonrpc": "2.0", "method": "_x.ai/notice", "id": None}}))
    answer = {{"protocolVersion": 1}}
    if asked["method"] == "_x.ai/billing":
        answer = plan["answers"].pop(0) if len(plan["answers"]) > 1 else plan["answers"][0]
        (here / "allowance_plan.json").write_text(json.dumps(plan))
    answer = answer if "error" in answer else {{"result": answer}}
    print(json.dumps({{"jsonrpc": "2.0", "id": asked["id"], **answer}}), flush=True)
    if asked["method"] == "_x.ai/billing" and plan.get("writes_slowly"):
        time.sleep(1)
        auth.write_text(json.dumps(stored))
"""


def init(tools=tuple(sorted(grok.TOOLS)), **fields):
    return {"type": "system", "subtype": "init", "model": "grok-5", "tools": list(tools), "mcp_servers": [],
            **fields}


def used(name, kind="tool_use", message="m1"):
    return {"type": "assistant", "message": {"id": message, "content": [{"type": kind, "id": "c1", "name": name}]}}


def said(text="Sort the ideas", subtype="success", **fields):
    return {"type": "result", "subtype": subtype, "is_error": subtype != "success", "num_turns": 4, "result": text,
            "modelUsage": {"grok-5": {"inputTokens": 100, "cacheReadInputTokens": 900, "outputTokens": 50}}, **fields}


ANSWERED = {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "c1"}]}}
EVENTS = [init(), used("search_replace"), ANSWERED, said()]
WRITE = {"src/api/routers/ideas.py": "x = 1\n"}


def billing(percent, ends="2027-01-04T00:00:00Z"):
    return {"config": {"creditUsagePercent": percent, "currentPeriod": {
        "type": "USAGE_PERIOD_TYPE_WEEKLY", "end": ends}}}


def soon(**kw) -> str:
    # As Grok writes it: nanoseconds and a Z
    return (datetime.now(timezone.utc) + timedelta(**kw)).strftime("%Y-%m-%dT%H:%M:%S.%f") + "789Z"


@pytest.fixture
def lane(fakes, settings, repo, monkeypatch, tmp_path):  # noqa: F811
    for name, script in (("bwrap", FAKE_BWRAP), ("grok", FAKE_GROK)):
        (fakes.bin / name).write_text(script.format(python=sys.executable))
        (fakes.bin / name).chmod(0o755)
    (fakes.bin / "rg").touch()
    monkeypatch.setattr(lite, "RIPGREP", fakes.bin / "rg")
    monkeypatch.setattr(worker_module, "PUBLIC_REPOS", {"APX": str(repo["origin"])})
    monkeypatch.setattr(grok, "RENEW_SECONDS", 1)
    settings.bwrap_bin, settings.grok_bin = str(fakes.bin / "bwrap"), str(fakes.bin / "grok")
    settings.grok = True
    home = tmp_path / "grok-home"
    home.mkdir()
    monkeypatch.setenv("GROK_HOME", str(home))

    def login(expires=None, **changes):
        (home / "auth.json").write_text(json.dumps({"https://auth.x.ai::client": {
            "key": KEY, "auth_mode": "oidc", "create_time": soon(hours=-1), "user_id": "u1",
            "email": "someone@example.com", "refresh_token": RENEW, "oidc_issuer": "https://auth.x.ai",
            "expires_at": expires or soon(hours=6), **changes}}))

    def plan(events=EVENTS, write=None, **more):
        (fakes.bin / "grok_plan.json").write_text(json.dumps(
            {"events": events, "write": WRITE if write is None else write, **more}))

    def allowance(*percents, **more):
        if more.get("writes_slowly"):  # as long as the real one: a busy test runner can be slow
            monkeypatch.setattr(grok, "RENEW_SECONDS", 45)
        (fakes.bin / "allowance_plan.json").write_text(json.dumps(
            {"answers": [one if isinstance(one, dict) else billing(one) for one in percents], **more}))

    login()
    plan()
    allowance(10, 12.5)
    fakes.login, fakes.plan, fakes.allowance = login, plan, allowance
    return fakes


async def run_grok(client, worker, db, **fields):  # noqa: F811
    await new_cr(client, text="Sort the ideas list by score", model="grok", **fields)
    assert await worker.run_once() is True
    return await cr_row(db)


def created(lane):
    return [c for c in lane.calls("gh") if c["argv"][:2] == ["pr", "create"]]


# ── A job ─────────────────────────────────────────────────────────

async def test_builds_a_request_into_a_pr(client, apx, worker, lane, repo, settings, db, monkeypatch):  # noqa: F811
    monkeypatch.setenv("SOME_SECRET", "not for an outside model")
    await client.post(f"/api/projects/{apx['id']}/handoffs", json={
        "what_was_done": "Private business notes", "session_tool": "cc"})
    row = await run_grok(client, worker, db)
    assert (row["status"], row["pr_number"], row["turns_used"], row["error"]) == ("review", 7, 4, None)
    assert lane.calls("claude") == []

    (call,) = lane.calls("grok")
    assert call["cwd"] == str(settings.worktree_root / "APX-1")
    assert "Sort the ideas list by score" in call["prompt"] and "Always run the tests." in call["prompt"]
    assert "Private business notes" not in call["prompt"]
    # The login is in the environment only, without what renews it or names the person
    login = json.loads(call["env"]["GROK_AUTH"])
    assert login["key"] == KEY and not {"refresh_token", "email"} & set(login)
    everything = json.dumps(call)
    assert RENEW not in everything and "someone@example.com" not in everything and "SOME_SECRET" not in everything
    assert KEY not in json.dumps(call["argv"]) + call["prompt"]
    assert call["env"]["HOME"] == "/home/forge" and call["env"]["GROK_HOME"] == "/home/forge/.grok"
    assert not any(word in name for name in call["env"] for word in ("FORGE", "DATABASE", "XAI", "TEST"))

    assert git("log", "-1", "--format=%B", "forge/APX-1", cwd=repo["origin"]) == (
        "APX-1: Sort the ideas\n\nAssisted-by: Grok (Grok Build)")
    (pr,) = created(lane)
    assert "Nothing was run" in pr["body"] and "Grok does not review this PR" in pr["body"]
    assert "What Grok did" in pr["body"] and "Claude" not in pr["body"]
    (finished,) = [e for e in await worker_events(db) if e["kind"] == "forge.grok_finished"]
    assert finished["payload"]["allowance_before"] == 10 and len(lane.calls("allowance")) == 1
    run = await db.fetchrow("select * from model_runs")
    assert (run["task_type"], run["provider"], run["model"], run["routing_class"], run["status"]) == (
        "forge.grok", "xai", "grok-5", "plan", "ok")
    assert (run["input_tokens"], run["output_tokens"], run["data_sensitivity"]) == (1000, 50, "low")


def test_the_command_line(tmp_path):
    args = grok.grok_command("bwrap", "/x/grok", tmp_path, tmp_path / "p.md", 40, "medium", "grok-5")
    inside = args[args.index("/opt/program", args.index("--chdir")):]
    named = dict(zip(inside[1:], inside[2:]))
    assert set(named["--tools"].split(",")) == grok.TOOLS
    denied = set(named["--disallowed-tools"].split(","))
    assert not denied & grok.TOOLS and {"run_terminal_cmd", "web_fetch", "search_tool", "use_tool", "Agent",
                                        "list_dir", "glob", "glob_tool_call"} <= denied
    assert named["--permission-mode"] == "dontAsk" and named["--max-turns"] == "40" and named["--model"] == "grok-5"
    assert not {"--yolo", "--always-approve", "--trust"} & set(inside)
    # In the sandbox: the worktree, its .git read-only, the program and the prompt, nothing of home
    binds = [args[n + 1:n + 3] for n, arg in enumerate(args) if arg in ("--bind", "--ro-bind")]
    assert [str(tmp_path / ".git")] * 2 in binds and [str(tmp_path / "p.md"), "/opt/prompt.md"] in binds
    assert not [source for source, _ in binds if source.startswith(str(Path.home()))
                and not source.startswith(str(tmp_path))]


async def failed(client, worker, db, lane, *expected, ran=False):  # noqa: F811
    row = await run_grok(client, worker, db)
    assert row["status"] == "failed" and row["pr_url"] is None
    for text in expected:
        assert text in row["error"]
    assert KEY not in row["error"] and RENEW not in row["error"]
    assert bool(lane.calls("grok")) is ran
    assert created(lane) == []
    return row


# ── The switch, and what holds a job back ─────────────────────────

async def test_it_is_off_unless_turned_on(client, apx, worker, lane, settings, db, monkeypatch):  # noqa: F811
    monkeypatch.delenv("FORGE_GROK", raising=False)
    assert WorkerSettings(database_url="x").grok is False
    settings.grok = False
    await failed(client, worker, db, lane, "the Grok lane is off", "FORGE_GROK=true")
    assert lane.calls("allowance") == [] and lane.calls("gh") == []


async def test_turned_off_leaves_claude_alone(client, apx, worker, lane, settings, db):  # noqa: F811
    settings.grok = False
    await new_cr(client, text="x")
    await worker.run_once()
    assert (await cr_row(db))["status"] == "review" and len(lane.calls("claude")) == 1


async def test_the_reviews_share_of_the_allowance_is_kept(client, apx, worker, lane, db):  # noqa: F811
    lane.allowance(50)
    await failed(client, worker, db, lane, "50% used, new on Jan 4", "the last 50% is kept for its reviews")


async def test_the_reserve_can_be_set(client, apx, worker, lane, settings, db):  # noqa: F811
    settings.grok_reserve_percent = 20
    lane.allowance(79)
    assert (await run_grok(client, worker, db))["status"] == "review"


async def test_no_job_starts_on_an_unknown_allowance(client, apx, worker, lane, db):  # noqa: F811
    lane.allowance({"config": None})
    await failed(client, worker, db, lane, "Grok did not say how much of its allowance is used")


async def test_without_a_reserve_only_the_weekly_limit_holds(client, apx, worker, lane, settings, db):  # noqa: F811
    lane.allowance({"config": None})
    settings.grok_reserve_percent = 0
    assert (await run_grok(client, worker, db))["status"] == "review"
    (finished,) = [e for e in await worker_events(db) if e["kind"] == "forge.grok_finished"]
    assert finished["payload"]["allowance_before"] is None and worker.allowance_due is None
    settings.grok_jobs_per_week = 1
    await new_cr(client, text="Another", model="grok")
    await worker.run_once()
    row = await cr_row(db, "APX-2")
    assert row["status"] == "failed" and "1 Grok jobs ran in the last 7 days" in row["error"]
    # Older ones don't count
    await db.execute("update events set created_at = now() - interval '8 days'")
    await new_cr(client, text="A third", model="grok")
    await worker.run_once()
    assert "7 days" not in ((await cr_row(db, "APX-3"))["error"] or "")


async def test_the_weekly_limit_does_not_need_the_runs_own_record(client, apx, worker, lane, settings, db):  # noqa: F811
    settings.grok_jobs_per_week = 1
    assert (await run_grok(client, worker, db))["status"] == "review"
    await db.execute("delete from model_runs")  # as when it could not be stored
    await new_cr(client, text="Another", model="grok")
    await worker.run_once()
    assert "1 Grok jobs ran in the last 7 days" in (await cr_row(db, "APX-2"))["error"]


async def test_grok_does_not_start_uncounted(client, apx, worker, lane, db, monkeypatch):  # noqa: F811
    from src.forge_worker import worker as module
    real = module.emit

    async def lossy(kind, *args, **kw):
        return None if kind == "forge.grok_started" else await real(kind, *args, **kw)
    monkeypatch.setattr(module, "emit", lossy)
    await failed(client, worker, db, lane, "start could not be recorded")


async def test_a_stopped_workers_run_is_not_groks_failure(client, apx, worker, lane, db):  # noqa: F811
    lane.plan(sleep=60)
    await new_cr(client, text="Sort the ideas", model="grok")
    job = asyncio.create_task(worker.run_once())
    while not lane.calls("grok"):
        await asyncio.sleep(0.05)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    trial = (await client.get(f"{URL}/grok-trial")).json()
    assert (trial["cut_off"], trial["failed"], trial["not_started"], trial["runs"]) == (1, 0, 0, 1)


@pytest.mark.parametrize("name,called", [("bwrap", "bwrap"), ("grok", "grok"), ("rg", "ripgrep")])
async def test_a_missing_program_is_reported(client, apx, worker, lane, db, name, called):  # noqa: F811
    (lane.bin / name).unlink()
    await failed(client, worker, db, lane, f"{called} is not installed")


async def test_a_grok_that_does_not_start_in_the_sandbox_is_reported(client, apx, worker, lane, db):  # noqa: F811
    lane.plan(version_exit=3)
    await failed(client, worker, db, lane, "does not start in the sandbox")


async def test_only_public_repos(client, apx, worker, lane, db, monkeypatch):  # noqa: F811
    monkeypatch.setattr(worker_module, "PUBLIC_REPOS", {"APX": "https://github.com/Lazerhal/apex-control"})
    await failed(client, worker, db, lane, "Grok only works on public repos")


@pytest.mark.parametrize("key", ["GGD", "DCL", "VLF", "BAT"])
async def test_grok_may_not_build_in_private_projects(client, key, db):
    await new_project(client, key)
    res = await client.post(URL, json={"project": key, "text": "x", "model": "grok"})
    assert res.status_code == 422 and "public repos" in res.json()["detail"]


# ── The login ─────────────────────────────────────────────────────

async def test_a_login_that_ends_soon_is_renewed_outside_the_sandbox(client, apx, worker, lane, settings, db):  # noqa: F811
    settings.timeout_minutes = 45
    lane.login(soon(minutes=5))
    lane.allowance(10, renewed=soon(hours=5))
    assert (await run_grok(client, worker, db))["status"] == "review"
    before = lane.calls("allowance")[0]
    assert before["argv"] == ["agent", "--no-leader", "stdio"]
    assert int(before["env"]["GROK_AUTH_EARLY_INVALIDATION_SECS"]) == 45 * 60 + 60
    assert Path(before["cwd"]).name.startswith("forge-grok-") and before["env"]["HOME"] == before["cwd"]
    assert "GROK_AUTH" not in before["env"]


async def test_grok_is_not_stopped_while_it_writes_its_new_login(client, apx, worker, lane, settings, db):  # noqa: F811
    settings.timeout_minutes = 45
    lane.login(soon(minutes=5))
    lane.allowance(10, renewed=soon(hours=5), writes_slowly=True)
    assert (await run_grok(client, worker, db))["status"] == "review"


async def test_a_renewal_during_the_check_after_a_job_is_not_cut_off(lane):  # noqa: F811
    lane.login(soon(minutes=2))
    lane.allowance(10, renewed=soon(hours=5), writes_slowly=True)
    assert (await grok.read_allowance(str(lane.bin / "grok")))[0].used == 10
    assert grok.login(grok.own_folder())[1] > 4 * 3600


async def test_a_stopped_worker_leaves_no_grok_behind(lane, monkeypatch):  # noqa: F811
    spawned, real = [], grok._spawn

    async def noted(*args, **kw):
        spawned.append(await real(*args, **kw))
        return spawned[0]
    monkeypatch.setattr(grok, "_spawn", noted)
    monkeypatch.setattr(grok, "_ask", lambda *args: asyncio.sleep(60))
    check = asyncio.create_task(grok.read_allowance(str(lane.bin / "grok")))
    while not spawned:
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.1)
    check.cancel()
    with pytest.raises(asyncio.CancelledError):
        await check
    assert spawned[0].returncode is not None


async def test_a_login_that_is_not_renewed_is_not_used(client, apx, worker, lane, settings, db):  # noqa: F811
    settings.timeout_minutes = 45
    lane.login(soon(minutes=5))
    await failed(client, worker, db, lane, "login ends too soon")


async def test_grok_stops_before_its_login_ends(client, apx, worker, lane, settings, db, monkeypatch):  # noqa: F811
    settings.timeout_minutes = 45
    lane.login(soon(minutes=20))
    limits, real = [], grok.run_claude

    async def noted(args, prompt, cwd, timeout, **kw):
        limits.append(timeout)
        return await real(args, prompt, cwd, timeout, **kw)
    monkeypatch.setattr(grok, "run_claude", noted)
    assert (await run_grok(client, worker, db))["status"] == "review"
    assert 17 * 60 < limits[0] < 19 * 60


@pytest.mark.parametrize("changes", [{"auth_mode": "api_key"}, {"auth_mode": "external"}, {"expires_at": None},
                                     {"key": "short"}, {"key": None}])
def test_only_a_subscription_login_that_ends_is_used(lane, changes):
    lane.login(**changes)
    login, left, problem = grok.login(grok.own_folder())
    assert login == {} and left == 0 and "run grok login" in problem and KEY not in problem


def test_a_missing_or_broken_login(lane, tmp_path):
    assert "FileNotFoundError" in grok.login(tmp_path / "none")[2]
    (grok.own_folder() / "auth.json").write_text(f"{KEY} {{")
    assert KEY not in grok.login(grok.own_folder())[2]


# ── The allowance ─────────────────────────────────────────────────

@pytest.mark.parametrize("answer,expected", [
    (billing(12.5), 12.5), ({"result": billing(3)}, 3),
    ({"config": {"currentPeriod": {"end": "2027-01-04T00:00:00Z"}}}, 0),  # a 0 is left out
    ({"config": {}}, None), ({"config": None}, None), (None, None), ([], None),
    (billing("12"), None), (billing(True), None), (billing(-1), None)])
def test_reading_the_allowance(answer, expected):
    found = grok.read_usage(answer)
    assert (found and found.used) == expected


async def test_a_grok_that_says_nothing(lane):
    lane.allowance(10, exit=1)
    assert await grok.read_allowance(str(lane.bin / "grok")) == (
        None, "its start: Grok ended without an answer; grok usage: answered something else than JSON")
    assert await grok.read_allowance("/no/such/grok") == (None, "it did not start (FileNotFoundError)")


REFUSED = {"error": {"code": -32601, "message": "Method not found", "data": f"someone@example.com {KEY}"}}


async def test_a_grok_that_says_it_by_command_only(client, apx, worker, lane, db):  # noqa: F811
    # As one does that works through its background service
    ends = soon(days=3)
    lane.allowance(REFUSED, usage=json.dumps({"status": "ok", "period": "weekly", "usedPercent": 42.5,
                                              "resetsAt": ends, "partialFailure": None}))
    assert await grok.read_allowance(str(lane.bin / "grok")) == (grok.Allowance(42.5, ends), "")
    call = lane.calls("allowance")[-1]
    assert call["argv"] == ["usage", "--json"] and call["env"]["GROK_HOME"] == str(grok.own_folder())
    assert call["env"]["GROK_SHARED_DAEMON"] == "false" and "GROK_AUTH" not in call["env"]
    # It may be cut off, so it must not renew the login early
    assert call["env"]["GROK_AUTH_EARLY_INVALIDATION_SECS"] == "0"
    assert (await run_grok(client, worker, db))["status"] == "review"


async def test_no_second_question_on_a_login_that_is_ending(lane):  # noqa: F811
    lane.login(soon(seconds=30))
    lane.allowance(REFUSED)
    found, why = await grok.read_allowance(str(lane.bin / "grok"))
    assert found is None and "not asked, the login has ended or is about to" in why
    assert [call["argv"][0] for call in lane.calls("allowance")] == ["agent"]


@pytest.mark.parametrize("plan,said", [
    ({"usage_exit": 1, "usage_error": f"not signed in as someone@example.com {KEY}"},
     "grok usage: exit 1, not signed in as [address] [hidden]"),
    ({"usage_exit": 1}, "grok usage: exit 1, no reason given"),
    ({"usage": '{"status": "noBillingData"}'}, "grok usage: answered without a figure (status noBillingData)"),
    ({"usage": '{"status": "ok", "usedPercent": null}'}, "without a figure (status ok)"),
    ({"usage": '{"status": "ok", "usedPercent": true}'}, "without a figure (status ok)"),
    ({"usage": "[]"}, "something else than JSON"),
    ({"usage": '{"status": "ok", "usedPercent": 5, "partialFailure": "the plan\'s limit"}'},
     "could not read all of it (the plan's limit)"),
    ({"usage": '{"status": "ok", "usedPercent": 5, "resetsAt": "2026-06-08T00:00:00Z"}'}, "a period that has ended")])
async def test_why_the_allowance_is_not_known(client, apx, worker, lane, db, plan, said):  # noqa: F811
    lane.allowance(REFUSED, **plan)
    found, why = await grok.read_allowance(str(lane.bin / "grok"))
    assert found is None and said in why and KEY not in why and "@" not in why
    assert why.startswith("x.ai/billing: refused, -32601 Method not found [address] [hidden]; ")
    await failed(client, worker, db, lane, "weekly number of jobs alone. What it said: " + why)


async def test_an_answer_while_its_service_goes_on(lane, monkeypatch):  # noqa: F811
    # The service has a session of its own and keeps Grok's output open
    monkeypatch.setattr(grok, "ALLOWANCE_SECONDS", 20)
    (lane.bin / "grok").write_text(
        f"#!{sys.executable}\nimport subprocess, sys\nif sys.argv[1] == 'usage':\n"
        "    subprocess.Popen(['sleep', '30'], start_new_session=True)\n"
        "    print('{\"status\": \"ok\", \"usedPercent\": 0, \"partialFailure\": null}')\n")
    started = time.monotonic()
    assert await grok.read_allowance(str(lane.bin / "grok")) == (grok.Allowance(0), "")
    assert time.monotonic() - started < 15


def test_what_is_hidden_of_what_grok_said():
    assert grok._said("no tool get_command_or_subagent_output or run-terminal-command-again") == (
        "no tool get_command_or_subagent_output or run-terminal-command-again")
    for secret in (KEY, "0b7c1a52-93de-4d1f-8f0e-aabbccddeeff", "x" * 24, "get_command_or_subagent_output9",
                   "/home/someone/get_command_or_subagent", "Get_command_or_subagent_output"):
        assert grok._said(f"for {secret}, no") == "for [hidden], no"


async def test_an_allowance_that_takes_too_long(lane, monkeypatch):  # noqa: F811
    monkeypatch.setattr(grok, "ALLOWANCE_SECONDS", 0.3)
    (lane.bin / "grok").write_text(f"#!{sys.executable}\nimport time\ntime.sleep(60)\n")
    assert await grok.read_allowance(str(lane.bin / "grok")) == (
        None, "its start: no answer in 0.3 seconds; grok usage: no answer in 0.3 seconds")


# ── The limits during a run ───────────────────────────────────────

@pytest.mark.parametrize("events,expected", [
    ([init(["read_file", "bash!"]), said()], "tools it may not have (bash?)"),
    ([init([*grok.TOOLS, "glob"]), said()], "tools it may not have (glob)"),
    ([init(["read_file", ["bash"]]), said()], "tools it may not have (?)"),
    ([init(), used({"name": "read_file"}), said()], "used the tool ?"),
    ([init(mcp_servers=[{"name": "telegram"}]), said()], "no MCP servers"),
    ([{k: v for k, v in init().items() if k != "mcp_servers"}, said()], "no MCP servers"),
    ([used("read_file"), said()], "did not report its tools first"),
    ([init(), used("run_terminal_cmd"), said()], "used the tool run_terminal_cmd"),
    ([init(), used(None, "web_search_tool_result"), said()], "used the tool web_search_tool_result"),
    ([init(), used("web_search", "server_tool_use"), said()], "used the tool web_search"),
    # An allowed name on another kind of call is not one of the five either
    ([init(), used("read_file", "mcp_tool_use"), said()], "used the tool read_file"),
])
async def test_a_limit_that_does_not_hold_stops_it(client, apx, worker, lane, db, events, expected):  # noqa: F811
    lane.plan(events, sleep=30)  # it goes on, but not for long
    await asyncio.wait_for(failed(client, worker, db, lane, expected, ran=True), 15)


async def test_a_grok_that_never_reports_is_stopped(client, apx, worker, lane, db, monkeypatch):  # noqa: F811
    monkeypatch.setattr(grok, "START_SECONDS", 1)
    lane.plan([], sleep=30)
    await asyncio.wait_for(failed(client, worker, db, lane, "did not report its tools within 1 seconds", ran=True), 15)


@pytest.mark.parametrize("events,exit_code,expected", [
    ([init(), said(subtype="error_max_turns")], 1, "hit the turn cap (40 turns)"),
    ([init(), said("Partly", subtype="error_during_execution")], 1, "Grok failed (exit code 1): Partly"),
    ([init()], 0, "Grok failed (exit code 0)"),
    ([init(), said(f"I saw {KEY}")], 1, "last message held its login")])
async def test_failed_runs(client, apx, worker, lane, db, events, exit_code, expected):  # noqa: F811
    lane.plan(events, exit=exit_code)
    await failed(client, worker, db, lane, expected, ran=True)
    assert await db.fetchval("select status from model_runs") == "failed"


async def test_a_refused_tool_fails_the_job(client, apx, worker, lane, db):  # noqa: F811
    refused = {"tool_name": "read_file", "tool_input": {"path": "/proc/1/environ"}}
    lane.plan([init(), said(permission_denials=[refused])])
    row = await failed(client, worker, db, lane, "Grok tried what it may not do: read_file(/proc/1/environ)", ran=True)
    assert "allow rules" not in row["error"]


async def test_a_run_that_hangs_is_stopped(client, apx, worker, lane, settings, db):  # noqa: F811
    settings.timeout_minutes = 0.03
    lane.plan(sleep=60)
    await failed(client, worker, db, lane, "timed out", ran=True)


async def test_a_cancelled_request_stops_the_run(client, apx, worker, lane, settings, db):  # noqa: F811
    settings.status_check_seconds = 0.1
    lane.plan(sleep=60)
    await new_cr(client, text="x", model="grok")
    building = asyncio.create_task(worker.run_once())
    while not lane.calls("grok"):
        await asyncio.sleep(0.05)
    assert (await client.post(f"{URL}/APX-1/cancel")).status_code == 200
    await asyncio.wait_for(building, 30)
    assert (await cr_row(db))["status"] == "cancelled" and created(lane) == []


# ── What it may change ────────────────────────────────────────────

async def test_a_change_outside_its_files_is_not_published(client, apx, worker, lane, repo, db):  # noqa: F811
    lane.plan(write={**WRITE, "src/auth.py": "x\n", ".github/workflows/x.yml": "on: push\n"})
    await failed(client, worker, db, lane, ".github/workflows/x.yml, src/auth.py", "for Claude", ran=True)
    assert git("branch", "--list", "forge/*", cwd=repo["origin"]) == ""


@pytest.mark.parametrize("name", ["docs/a.md", "src/auth.py"])
async def test_the_login_is_never_published(client, apx, worker, lane, repo, db, name):  # noqa: F811
    lane.plan(write={name: f"It is {KEY}.\n"})
    await failed(client, worker, db, lane, "hold Grok's login", ran=True)
    assert git("branch", "--list", "forge/*", cwd=repo["origin"]) == ""


@pytest.mark.parametrize("text", [
    KEY, f"Sort the ideas\n\nThe login is `{KEY}`.", f"Uses **{KEY[:20]}**{KEY[20:]}", f"Uses {KEY[:30]}",
    f"Uses {KEY[:18]}\n{KEY[18:]}"])
async def test_a_login_in_its_last_message_is_never_published(client, apx, worker, lane, repo, db, text):  # noqa: F811
    lane.plan([init(), said(text)])
    await failed(client, worker, db, lane, "last message held its login", ran=True)
    assert git("branch", "--list", "forge/*", cwd=repo["origin"]) == ""


async def test_a_token_in_its_last_message_is_not_in_the_title(client, apx, worker, lane, repo, db):  # noqa: F811
    token = "ghp_" + "a1B2" * 9
    lane.plan([init(), said(f"Use {token} for the ideas")])
    assert (await run_grok(client, worker, db))["status"] == "review"
    assert token not in git("log", "-1", "--format=%B", "forge/APX-1", cwd=repo["origin"])
    assert token not in json.dumps(created(lane))


async def test_a_job_cancelled_as_grok_ends_gets_no_pr(client, apx, worker, lane, repo, db, monkeypatch):  # noqa: F811
    real = worker.log_model_run

    async def cancelled_meanwhile(*args, **kwargs):  # right after the run
        await db.execute("update change_requests set status = 'cancelled'")
        await real(*args, **kwargs)
    monkeypatch.setattr(worker, "log_model_run", cancelled_meanwhile)
    assert (await run_grok(client, worker, db))["status"] == "cancelled"
    assert created(lane) == [] and git("branch", "--list", "forge/*", cwd=repo["origin"]) == ""


async def test_a_nested_git_folder_is_removed(client, apx, worker, lane, settings, tmp_path, db):  # noqa: F811
    lane.plan(write={"docs/a.md": "x\n", "docs/.git/config": f"[core]\n\tfsmonitor = touch {tmp_path}/RAN\n",
                     "docs/.git/HEAD": "ref: refs/heads/main\n"})
    await failed(client, worker, db, lane, "docs/.git", ran=True)
    assert not (settings.worktree_root / "APX-1/docs/.git").exists() and not (tmp_path / "RAN").exists()


def diff(*added, removed=0):
    return "\n".join(["diff --git a/x.md b/x.md", "--- a/x.md", "+++ b/x.md", "@@ -1 +1 @@",
                      *("-old" for _ in range(removed)), *(f"+{line}" for line in added)])


def test_what_a_change_may_hold():
    token = "ghp_" + "a1B2" * 9
    assert change_problem(diff("fine", 'password = "not checked by shape"'), KEY) is None
    assert "key or token" in change_problem(diff(f"use {token}"), KEY)
    assert "key or token" in change_problem(diff("-----BEGIN " + "PRIVATE KEY-----"), KEY)
    # One that was there already, and is only shown or taken out, is not its doing
    assert change_problem(diff("fine") + f"\n {token}\n-{token}", KEY) is None
    assert change_problem(diff(*["x"] * 300, removed=300), KEY) is None
    assert "601 lines" in change_problem(diff(*["x"] * 300, removed=301), KEY)
    assert "Grok's login" in change_problem(diff(f"see {KEY[5:31]}"), KEY)  # a piece from anywhere in it
    assert "over 300,000 characters" in change_problem(diff("x" * 300_000), KEY)
    named = f"diff --git a/docs/{token}.md b/docs/{token}.md\nnew file mode 100644\n@@ -0,0 +1 @@\n+hi"
    assert "key or token" in change_problem(named, KEY)
    for mode in ("new file mode 120000", "new file mode 160000", "new file mode 100755", "new mode 100755"):
        assert "add a link" in change_problem(f"diff --git a/docs/x.md b/docs/x.md\n{mode}\n", KEY)
    assert change_problem("diff --git a/docs/x.md b/docs/x.md\nnew file mode 100644\n@@ -0,0 +1 @@\n+hi", KEY) is None


@pytest.mark.parametrize("name", [
    "README.md", "infra/searxng/README.md", "src/api/routers/ideas.py", "src/api/routers/findings.py",
    "tests/test_task_board.py", "src/dashboard/lib/ideas.ts", "src/dashboard/tests/event-feed.test.mjs",
    "src/dashboard/app/dashboard/page.tsx", "src/dashboard/app/dashboard/projects/[id]/page.tsx",
    "src/dashboard/components/activity-feed.tsx"])
def test_files_it_may_change(name):
    assert may_change(name)


@pytest.mark.parametrize("name", [
    ".github/workflows/tests.yml", "src/auth.py", "tests/test_auth.py", "src/approvals.py", "src/config.py",
    "src/api/routers/approvals.py", "src/api/routers/costs.py", "src/api/routers/ledger.py", "src/ledger/stripe.py",
    "src/dashboard/lib/costs.ts", "src/dashboard/lib/ledger.ts", "src/dashboard/lib/api.ts",
    "src/dashboard/lib/approvals.ts", "src/dashboard/app/login/page.tsx", "src/dashboard/app/dashboard/layout.tsx",
    *(f"src/dashboard/app/dashboard/{page}/page.tsx" for page in (
        "approvals", "costs", "forge", "images", "machine", "reports", "scout", "ventures", "new")),
    "src/dashboard/app/dashboard/costs/ledger-section.tsx", "src/dashboard/app/dashboard/ideas/gate-section.tsx",
    "src/dashboard/app/dashboard/projects/[id]/removal-section.tsx", "src/dashboard/components/sidebar.tsx",
    "src/dashboard/components/shop-desk.tsx", "src/dashboard/app/api/proxy/[...path]/route.ts",
    "src/dashboard/package.json", "src/db/models.py", "src/db/migrations/versions/x.py", "src/grok_guard.py",
    "src/grok_review.py", "src/forge_worker/grok.py", "tests/test_forge_grok.py", "tests/conftest.py",
    "src/machine/power.py", "src/telegram_bot/bot.py", ".env.example", "requirements.txt", "CLAUDE.md",
    "src/dashboard/AGENTS.md", "x/src/api/routers/ideas.py", "../x.md", "README.md\n"])
def test_files_it_may_not_change(name):
    assert not may_change(name)


def test_the_code_files_exist():
    root = Path(__file__).parent.parent
    assert [name for name in grok.CODE_FILES if not (root / name).is_file()] == []
    # A dashboard test that npm test does not run would check nothing
    dashboard = root / "src/dashboard"
    script = json.loads((dashboard / "package.json").read_text())["scripts"]["test"]
    run = {file for part in script.split() if part.endswith(".test.mjs") for file in dashboard.glob(part)}
    assert [name for name in grok.CODE_FILES if name.endswith(".mjs") and root / name not in run] == []


def test_a_summary_hides_what_looks_like_a_key():
    run = GrokRun(key=KEY, result={"result": f"Used {KEY} and ghp_{'a1B2' * 9}"})
    assert KEY not in run.summary and "ghp_" not in run.summary


# ── The trial's count ─────────────────────────────────────────────

def commit(trailer="", headline="APX-1: x"):
    return {"messageHeadline": headline, "messageBody": trailer}


def test_whose_commits_they_are():
    assert commits_by([commit(GROK_TRAILER), commit("Why\n\n" + GROK_TRAILER), commit(), commit(
        headline="Merge branch 'main' into forge/APX-1")]) == (2, 1)
    assert commits_by([commit(GROK_TRAILER, headline="Merge the two date helpers"), commit(
        headline="Merge the two sort helpers"), commit(headline="Merge pull request #12 from x/y"),
        commit(headline="Merge remote-tracking branch 'origin/main'")]) == (1, 1)
    # Only a line of its own counts, not a mention
    assert commits_by([commit(f"Fixes what `{GROK_TRAILER}` broke")]) == (0, 1)


@pytest.mark.parametrize("commits,others,helped", [
    ([commit(GROK_TRAILER)], 0, 0), ([commit(GROK_TRAILER), commit("Co-Authored-By: Claude")], 1, 1), (None, None, 0)])
async def test_a_merged_job_counts_who_wrote_it(client, apx, worker, lane, repo, db, commits, others, helped):  # noqa: F811
    await run_grok(client, worker, db)
    head = git("rev-parse", "forge/APX-1", cwd=repo["origin"])
    lane.gh(out={"commits": commits} if commits else [],
            prs=[{**PR[0], "state": "MERGED", "headRefOid": head}])
    await worker.run_once()
    assert (await cr_row(db))["status"] == "merged"
    (merged,) = [e for e in await worker_events(db) if e["kind"] == "forge.pr_merged"]
    assert merged["payload"]["others_commits"] == others
    trial = (await client.get(f"{URL}/grok-trial")).json()
    assert (trial["merged"], trial["merged_with_help"], trial["rescued"]) == (1, helped, helped)
    assert trial["merged_unknown"] == (1 if others is None else 0)
    assert trial["allowance_used"] is None and trial["runs"] == 1 and trial["over_limit"] is False


async def happened(db, kind, number, **payload):
    await db.execute("insert into events (id, kind, source, module, payload) select gen_random_uuid(), $1, "
                     "'forge-worker', 'forge', jsonb_build_object('change_request_id', id) || $3::text::jsonb "
                     "from change_requests where number = $2", kind, number, json.dumps(payload))


async def test_the_trial_ends_above_three_in_ten(client, apx, db):  # noqa: F811
    for n in range(7):
        await new_cr(client, text=str(n), model="grok")
    await new_cr(client, text="Claude's own", model="claude")
    await db.execute("update change_requests set status = 'merged' where number <= 3")
    await db.execute("update change_requests set status = 'failed' where number in (4, 8)")
    await db.execute("update change_requests set status = 'cancelled' where number in (5, 6)")
    for number in (1, 2, 3):
        await happened(db, "forge.pr_merged", number, others_commits=0)
    await happened(db, "forge.grok_finished", 4)
    trial = (await client.get(f"{URL}/grok-trial")).json()
    # Cancelled with no PR is not a job that went wrong
    assert (trial["jobs"], trial["finished"], trial["rescued"], trial["waiting"]) == (7, 4, 1, 1)
    assert trial["over_limit"] is False  # too few to tell
    await db.execute("update change_requests set pr_url = 'https://github.com/x/y/pull/1' where number = 5")
    trial = (await client.get(f"{URL}/grok-trial")).json()
    assert (trial["finished"], trial["closed"], trial["rescued"], trial["over_limit"]) == (5, 1, 2, True)


async def test_the_trial_only_judges_what_grok_did(client, apx, db):  # noqa: F811
    for n in range(7):
        await new_cr(client, text=str(n), model="grok")
    await db.execute("update change_requests set status = case when number <= 4 then 'merged' else 'failed' end")
    for number in (1, 2, 3):
        await happened(db, "forge.pr_merged", number, others_commits=0)
    await happened(db, "forge.pr_merged", 4, others_commits=None)
    for number in (5, 6):
        await happened(db, "forge.grok_started", number)
    await happened(db, "forge.grok_finished", 5)
    trial = (await client.get(f"{URL}/grok-trial")).json()
    # A restart cut off 6, 7 failed before Grok started, and nobody knows who wrote 4
    assert (trial["finished"], trial["failed"], trial["cut_off"], trial["not_started"]) == (5, 1, 1, 1)
    assert (trial["merged_unknown"], trial["judged"], trial["rescued"], trial["over_limit"]) == (1, 4, 1, False)
    # Built twice before it could be merged
    for _ in range(2):
        await happened(db, "forge.grok_finished", 1)
    trial = (await client.get(f"{URL}/grok-trial")).json()
    assert (trial["merged_with_help"], trial["rescued"], trial["over_limit"]) == (1, 2, False)


async def test_the_trial_needs_a_login(anon):
    assert (await anon.get(f"{URL}/grok-trial")).status_code == 401


def test_the_allowance_used_over_a_new_period():
    assert grok_trial._allowance_used([
        {"allowance_before": 40, "allowance_after": 3}, {"allowance_before": 3, "allowance_after": 3.065},
        {"allowance_before": 5, "allowance_after": None}, {}]) == (3.06, 2)
    assert grok_trial._allowance_used([{}]) == (None, 0)


# When a review ended, in minutes from the later reading, and how many it took
@pytest.mark.parametrize("ended,took,used,jobs", [
    (None, 0, 2.5, 1), (-60, 5, 2.5, 1), (0, 1, None, 0), (5, 10, None, 0), (20, 10, 2.5, 1)])
async def test_what_a_job_used_is_read_later(client, apx, worker, lane, db, ended, took, used, jobs):  # noqa: F811
    async def readings():
        return [e["payload"] for e in await worker_events(db) if e["kind"] == "forge.grok_allowance"]
    await run_grok(client, worker, db)
    await worker.run_once()
    assert await readings() == [] and len(lane.calls("allowance")) == 1  # its figure has not moved yet
    worker.allowance_due.at = 0
    await worker.run_once()
    await worker.run_once()
    (reading,) = await readings()
    assert (reading["allowance_before"], reading["allowance_after"]) == (10, 12.5)
    if ended is not None:
        await db.execute("insert into model_runs (id, task_type, model, provider, routing_class, duration_ms, created_at) "
                         "select gen_random_uuid(), 'grok.review', 'grok', 'xai', 'plan', $1, "
                         "created_at + $2 * interval '1 minute' from events where kind = 'forge.grok_allowance'",
                         took * 60_000, ended)
    trial = (await client.get(f"{URL}/grok-trial")).json()
    assert (trial["allowance_used"], trial["allowance_jobs"]) == (used, jobs)


async def test_a_failed_later_reading_holds_nothing_up(client, apx, worker, lane, db, monkeypatch):  # noqa: F811
    await run_grok(client, worker, db)

    async def broken(*_):
        raise OSError("gone")
    monkeypatch.setattr(grok, "read_allowance", broken)
    worker.allowance_due.at = 0
    await new_cr(client, text="Something else")
    assert await worker.run_once() is True and worker.allowance_due is None


# ── The check by hand ─────────────────────────────────────────────

async def test_the_check_says_what_is_ready(lane, settings, capsys):  # noqa: F811
    assert await grok.check(settings) is True
    shown = capsys.readouterr().out
    assert "Grok starts in it" in shown and "10% used, new on Jan 4" in shown and "FORGE_GROK is on" in shown
    assert re.search(r"good for \d+ more minutes\n", shown) and KEY not in shown and lane.calls("grok") == []
    lane.login(soon(minutes=3))
    assert await grok.check(settings) is False
    assert "too short; run grok login" in capsys.readouterr().out
    lane.login()
    lane.allowance({"config": None})
    assert await grok.check(settings) is False
    shown = capsys.readouterr().out
    assert "Grok did not say, so no job starts" in shown and "(x.ai/billing: answered without a figure; " in shown
    assert "Version:   grok 1.0.122\n" in shown and lane.calls("grok") == []
    lane.login(soon(days=46, hours=1))
    lane.plan(write={"hello.md": "hello\n"})
    # Tried all the same, so that one look shows all that is wrong
    assert await grok.check(settings, trying=True) is False
    shown = capsys.readouterr().out
    assert "good for 46 more days" in shown and "only its four tools" in shown


async def test_trying_it_out(lane, settings, capsys):  # noqa: F811
    lane.plan(write={"hello.md": "hello\n"})
    assert await grok.try_out(settings) is True
    assert "only its four tools" in capsys.readouterr().out
    lane.plan([init(["bash"]), said()], write={"hello.md": "hello\n"}, notes=f"glob matched nothing {KEY}")
    assert await grok.try_out(settings) is False
    shown = capsys.readouterr().out
    assert "tools it may not have" in shown and "Its notes: glob matched nothing" in shown and KEY not in shown
    started = len(lane.calls("grok"))
    lane.login(soon(minutes=-5))
    assert await grok.try_out(settings) is False
    assert "not tried, as Grok's login has ended" in capsys.readouterr().out and len(lane.calls("grok")) == started
