"""Forge Lite: what it may change, what leaves the PC, and whether its limits hold.

In the worker tests bwrap is a fake script that plays OpenCode's part. The last two tests run the
real sandbox, and the real OpenCode in it against a fake model that always tries forbidden things;
they are skipped where those are not installed (CI). Run them before changing OPENCODE_VERSION.
"""
import asyncio
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from src.forge_worker import lite
from src.forge_worker import worker as worker_module
from src.forge_worker.lite import LiteRun, may_change, remove_nested_git
from src.forge_worker.runner import run_claude
from src.forge_worker.settings import WorkerSettings
from tests.test_change_requests import new_cr
# Fixtures are used by name
from tests.test_forge_worker import (apx, cr_row, engine, fakes, git, git_identity, repo,  # noqa: F401
                                     settings, worker, worker_events)

KEY = "nvapi-test-key-0123456789-0123456789"

# Plays bwrap and, inside it, OpenCode
FAKE_BWRAP = """#!{python}
import json, os, pathlib, sys, time
here = pathlib.Path(__file__).parent
plan = json.loads((here / "lite_plan.json").read_text())
with open(here / "lite_calls.jsonl", "a") as f:
    f.write(json.dumps({{"argv": sys.argv[1:], "stdin": sys.stdin.read(), "cwd": os.getcwd(),
                        "env": dict(os.environ)}}) + "\\n")
for name, content in plan["write"].items():
    path = pathlib.Path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
for event in plan["events"]:
    print(json.dumps(event), flush=True)
time.sleep(plan.get("sleep", 0))
sys.exit(plan.get("exit", 0))
"""


def part(kind, message="m1", **fields):
    return {"type": kind, "sessionID": "ses_1", "part": {"messageID": message, **fields}}


def tool(name, message="m1"):
    return part("tool_use", message, tool=name, state={"status": "completed"})


def done(text="Fix a typo", message="m2"):
    return [part("step_start", message), part("text", message, text=text),
            part("step_finish", message, reason="stop")]


EVENTS = [part("step_start"), tool("edit"), part("step_finish", reason="tool-calls"), *done()]


@pytest.fixture
def lite_fakes(fakes, settings, repo, monkeypatch):  # noqa: F811
    (fakes.bin / "bwrap").write_text(FAKE_BWRAP.format(python=sys.executable))
    (fakes.bin / "opencode").write_text(f"#!/bin/sh\necho {lite.OPENCODE_VERSION}\n")
    for name in ("bwrap", "opencode"):
        (fakes.bin / name).chmod(0o755)
    key_file = fakes.bin / "nvidia.key"
    key_file.write_text(KEY + "\n")
    key_file.chmod(0o600)
    settings.bwrap_bin, settings.lite_bin = str(fakes.bin / "bwrap"), str(fakes.bin / "opencode")
    settings.lite_key_file = key_file
    monkeypatch.setattr(worker_module, "PUBLIC_REPOS", {"APX": str(repo["origin"])})
    (fakes.bin / "rg").touch()
    monkeypatch.setattr(lite, "RIPGREP", fakes.bin / "rg")

    def plan(events=EVENTS, write=None, **more):
        (fakes.bin / "lite_plan.json").write_text(json.dumps(
            {"events": events, "write": {"docs/a.md": "Better\n"} if write is None else write, **more}))

    plan()
    fakes.plan = plan
    return fakes


async def run_lite(client, worker, db, **fields):  # noqa: F811
    await new_cr(client, text="Fix a typo in the docs", model="nemotron", **fields)
    assert await worker.run_once() is True
    return await cr_row(db)


# ── The worker's part ─────────────────────────────────────────────

async def test_builds_a_request_into_a_pr(client, apx, worker, lite_fakes, repo, settings, db,  # noqa: F811
                                          monkeypatch):
    monkeypatch.setenv("SOME_SECRET", "not for an outside model")
    await client.post(f"/api/projects/{apx['id']}/handoffs", json={
        "what_was_done": "Private business notes", "session_tool": "cc"})
    row = await run_lite(client, worker, db)
    assert (row["status"], row["pr_number"], row["turns_used"], row["error"]) == ("review", 7, 2, None)
    assert lite_fakes.calls("claude") == []

    (call,) = lite_fakes.calls("lite")
    worktree = str(settings.worktree_root / "APX-1")
    assert call["cwd"] == worktree
    assert "Fix a typo in the docs" in call["stdin"] and "Always run the tests." in call["stdin"]
    assert "Private business notes" not in call["stdin"]
    # The key is in the environment only, and nothing of the worker's own comes along
    assert call["env"]["FORGE_LITE_KEY"] == KEY
    assert KEY not in json.dumps(call["argv"]) + call["stdin"] + call["env"]["OPENCODE_CONFIG_CONTENT"]
    ours = {"HOME", "PATH", "LANG", "FORGE_LITE_KEY"}
    assert {n for n in call["env"] if not n.startswith("OPENCODE_")} - {"LC_CTYPE"} == ours
    assert call["env"]["HOME"] == "/home/forge"

    assert git("log", "-1", "--format=%B", "forge/APX-1", cwd=repo["origin"]) == (
        "APX-1: Fix a typo\n\nAssisted-by: NVIDIA Nemotron (OpenCode)")
    body = lite_fakes.calls("gh")[-1]["body"]
    assert "Nothing was run" in body and "What Forge Lite did" in body and "NVIDIA Nemotron" in body
    assert "Claude" not in body
    (finished,) = [e for e in await worker_events(db) if e["kind"] == "forge.lite_finished"]
    assert finished["payload"]["turns_used"] == 2 and KEY not in json.dumps(finished["payload"])


async def failed(client, worker, db, lite_fakes, *expected, ran=False):  # noqa: F811
    row = await run_lite(client, worker, db)
    assert row["status"] == "failed" and row["pr_url"] is None
    for text in expected:
        assert text in row["error"]
    assert KEY not in row["error"]
    assert bool(lite_fakes.calls("lite")) is ran
    assert not [c for c in lite_fakes.calls("gh") if c["argv"][:2] == ["pr", "create"]]
    return row


async def test_a_checkout_of_another_repo_is_refused(client, apx, worker, lite_fakes, db,  # noqa: F811
                                                     monkeypatch):
    # The project's key says APX, but its local_path is some private repo
    monkeypatch.setattr(worker_module, "PUBLIC_REPOS", {"APX": "https://github.com/Lazerhal/apex-control"})
    await failed(client, worker, db, lite_fakes, "origin is not APX's public one")


async def test_a_key_that_moved_to_a_private_project_is_refused(client, apx, worker, lite_fakes, db):  # noqa: F811
    await new_cr(client, text="x", model="nemotron")
    await db.execute("update projects set key = 'GGD'")
    await worker.run_once()
    row = await cr_row(db)
    assert row["status"] == "failed" and "may only be used on public repos" in row["error"]
    assert lite_fakes.calls("lite") == []


@pytest.mark.parametrize("plan,expected", [
    ({"visibility": "PRIVATE"}, "GitHub does not say"), ({"view_exit": 1}, "could not check with gh")])
async def test_a_repo_not_known_to_be_public_is_refused(client, apx, worker, lite_fakes, db,  # noqa: F811
                                                        plan, expected):
    lite_fakes.gh(**plan)
    await failed(client, worker, db, lite_fakes, expected)


async def test_a_project_with_symlinks_is_refused(client, apx, worker, lite_fakes, repo, db):  # noqa: F811
    (repo["seed"] / "link").symlink_to("/proc/self/environ")
    git("add", ".", cwd=repo["seed"])
    git("commit", "-q", "-m", "link", cwd=repo["seed"])
    git("push", "-q", "origin", "HEAD:main", cwd=repo["seed"])
    await failed(client, worker, db, lite_fakes, "symlinks")


async def test_another_opencode_version_is_refused(client, apx, worker, lite_fakes, db):  # noqa: F811
    (lite_fakes.bin / "opencode").write_text("#!/bin/sh\necho 2.0.0\n")
    await failed(client, worker, db, lite_fakes, "'2.0.0'", lite.OPENCODE_VERSION)


@pytest.mark.parametrize("name,called", [("bwrap", "bwrap"), ("opencode", "opencode"), ("rg", "ripgrep")])
async def test_a_missing_program_is_reported(client, apx, worker, lite_fakes, db, name, called):  # noqa: F811
    (lite_fakes.bin / name).unlink()
    await failed(client, worker, db, lite_fakes, f"{called} is not installed")


async def test_the_key_file_must_be_private_and_hold_a_key(tmp_path):
    path = tmp_path / "key"
    assert "could not read" in lite.read_key(path)[1]
    path.write_text(KEY)
    path.chmod(0o640)
    assert lite.read_key(path) == ("", f"{path} can be read by others; run chmod 600 on it")
    path.chmod(0o600)
    assert lite.read_key(path) == (KEY, None)
    path.write_text(f"KEY = {KEY}")
    key, problem = lite.read_key(path)
    assert key == "" and KEY not in problem


async def test_a_change_outside_its_files_is_not_published(client, apx, worker, lite_fakes, repo, db):  # noqa: F811
    lite_fakes.plan(write={"docs/a.md": "x\n", ".github/workflows/x.yml": "on: push\n", "src/auth.py": "x\n"})
    await failed(client, worker, db, lite_fakes, ".github/workflows/x.yml, src/auth.py", "for Claude", ran=True)
    assert git("branch", "--list", "forge/*", cwd=repo["origin"]) == ""


@pytest.mark.parametrize("name", ["docs/a.md", "src/auth.py"])
async def test_the_key_is_never_published(client, apx, worker, lite_fakes, repo, db, name):  # noqa: F811
    lite_fakes.plan(write={name:f"The key is {KEY}.\n"}, events=done(f"Wrote {KEY}"))
    await failed(client, worker, db, lite_fakes, "hold the NVIDIA key", ran=True)
    assert git("branch", "--list", "forge/*", cwd=repo["origin"]) == ""


async def test_a_nested_git_folder_is_removed_before_git_runs(client, apx, worker, lite_fakes,  # noqa: F811
                                                              settings, tmp_path, db):
    # git status in the worktree would run this
    lite_fakes.plan(write={"docs/a.md": "x\n", "docs/.git/config": f"[core]\n\tfsmonitor = touch {tmp_path}/RAN\n",
                           "docs/.git/HEAD": "ref: refs/heads/main\n"})
    await failed(client, worker, db, lite_fakes, "docs/.git", ran=True)
    assert not (settings.worktree_root / "APX-1/docs/.git").exists()
    assert (settings.worktree_root / "APX-1/.git").exists()
    assert not (tmp_path / "RAN").exists()


@pytest.mark.parametrize("events,exit_code,expected", [
    ([{"type": "error", "error": {"name": "APIError", "data": {"message": f"Forbidden {KEY}"}}}], 1,
     "Forge Lite failed (exit code 1): Forbidden"),
    ([part("step_start"), tool("bash"), *done()], 0, "used the tool 'bash'"),
    # It ran, and failed: not the same as refused
    ([part("step_start"), part("tool_use", tool="bash", state={"status": "error", "error": "exit 1"}), *done()],
     0, "used the tool 'bash'"),
    ([part("step_start"), part("step_finish", reason="length")], 0, "stopped early (length)"),
    ([part("step_start")], 0, "Forge Lite failed (exit code 0)"),
])
async def test_failed_runs(client, apx, worker, lite_fakes, db, events, exit_code, expected):  # noqa: F811
    lite_fakes.plan(events=events, exit=exit_code)
    await failed(client, worker, db, lite_fakes, expected, ran=True)


async def test_the_turn_cap_fails_the_request(client, apx, worker, lite_fakes, settings, db):  # noqa: F811
    settings.max_turns = 2
    await failed(client, worker, db, lite_fakes, "hit the turn cap (2 turns)", ran=True)


async def test_a_run_that_hangs_is_stopped(client, apx, worker, lite_fakes, settings, db):  # noqa: F811
    settings.timeout_minutes = 0.02
    lite_fakes.plan(sleep=60)
    await failed(client, worker, db, lite_fakes, "timed out", ran=True)


async def test_a_run_past_its_turn_cap_is_stopped(client, apx, worker, lite_fakes, settings, db):  # noqa: F811
    settings.max_turns = 2
    lite_fakes.plan(events=[part("step_start", f"m{n}") for n in range(4)], sleep=60)
    await asyncio.wait_for(failed(client, worker, db, lite_fakes, "hit the turn cap (2 turns)", ran=True), 30)


async def test_a_cancelled_request_stops_the_run(client, apx, worker, lite_fakes, settings, db):  # noqa: F811
    settings.status_check_seconds = 0.1
    lite_fakes.plan(sleep=60)
    await new_cr(client, text="x", model="nemotron")
    building = asyncio.create_task(worker.run_once())
    while not lite_fakes.calls("lite"):
        await asyncio.sleep(0.05)
    assert (await client.post("/api/change-requests/APX-1/cancel")).status_code == 200
    await asyncio.wait_for(building, 30)
    assert (await cr_row(db))["status"] == "cancelled"
    assert not [c for c in lite_fakes.calls("gh") if c["argv"][:2] == ["pr", "create"]]


def test_a_refused_tool_call_is_not_a_failure():
    run = LiteRun(exit_code=0, max_turns=40)
    not_offered = {"status": "error", "error": f"Model {lite.NO_SUCH_TOOL} 'invalid'. Available tools: edit."}
    for event in [part("step_start"), part("tool_use", tool="bash", state=not_offered),
                  part("tool_use", tool="read", state={"status": "error"}), *done("Done")]:
        run.observe(json.dumps(event).encode())
    assert run.succeeded and run.summary == "Done" and run.denials == []


@pytest.mark.parametrize("name", [
    "README.md", "docs/setup.md", "infra/searxng/README.md", "src/api/routers/ideas.py", "tests/test_ideas.py"])
def test_files_it_may_change(name):
    assert may_change(name)


@pytest.mark.parametrize("name", [
    ".github/workflows/tests.yml", ".github/README.md", "src/auth.py", "src/api/routers/auth.py", "tests/test_auth.py",
    "src/api/routers/change_requests.py", "src/scout/web.py", "src/db/models.py", "src/config.py", "tests/conftest.py",
    "src/db/migrations/versions/x.py", "src/forge_worker/lite.py", "tests/test_forge_lite.py", "src/telegram_bot/bot.py",
    "src/dashboard/app/api/proxy/[...path]/route.ts", "src/dashboard/app/login/page.tsx", "src/dashboard/package.json",
    "src/dashboard/next.config.ts", "src/dashboard/components/sidebar.tsx", "src/dashboard/lib/api.ts",
    "src/scout/pipeline.py", "src/scout/providers.py", "src/api/routers/projects.py", "tests/test_scout.py",
    "docs/Claude.md", "docs/.hidden/x.md", "../x.md", "x/src/api/routers/ideas.py", "requirements.txt", "CLAUDE.md", "src/dashboard/AGENTS.md", "scripts/test.sh",
    ".gitattributes", "docs/.gitattributes", "src/dashboard/app/.env.ts", "README.md\n"])
def test_files_it_may_not_change(name):
    assert not may_change(name)


def test_the_code_files_exist():
    assert [name for name in lite.CODE_FILES if not (Path(__file__).parent.parent / name).is_file()] == []


def test_the_key_file_may_be_given_with_a_tilde(settings):  # noqa: F811
    found = WorkerSettings(database_url="x", lite_key_file="~/nvidia.key").lite_key_file
    assert found == Path.home() / "nvidia.key"


def test_remove_nested_git(tmp_path):
    (tmp_path / ".git").write_text("gitdir: elsewhere\n")
    (tmp_path / "a/b/.git/hooks").mkdir(parents=True)
    (tmp_path / "c").mkdir()
    (tmp_path / "c/.git").symlink_to(tmp_path / "a")
    assert sorted(remove_nested_git(tmp_path)) == ["a/b/.git", "c/.git"]
    assert (tmp_path / ".git").exists() and (tmp_path / "a/b").is_dir() and not (tmp_path / "c/.git").is_symlink()


# ── The real sandbox ──────────────────────────────────────────────

needs_bwrap = pytest.mark.skipif(not shutil.which("bwrap"), reason="needs bubblewrap")


def has_opencode() -> bool:
    found = shutil.which("opencode")
    return bool(found) and subprocess.run([found, "--version"], capture_output=True, text=True
                                          ).stdout.strip() == lite.OPENCODE_VERSION


@pytest.fixture
def project(tmp_path):
    """A git worktree with a symlink out of it, next to a file it must not reach."""
    main, tree, outside = tmp_path / "main", tmp_path / "tree", tmp_path / "outside"
    main.mkdir()
    outside.mkdir()
    (outside / "secret.txt").write_text("CANARY\n")
    git("init", "-q", "-b", "main", cwd=main)
    (main / "hello.md").write_text("hello world\n")
    (main / "link").symlink_to(outside)
    git("add", ".", cwd=main)
    git("commit", "-q", "-m", "first", cwd=main)
    git("worktree", "add", "-q", "-b", "x", str(tree), cwd=main)
    return tree


@needs_bwrap
def test_the_sandbox_holds_only_the_worktree(project):
    script = f"""
    cat {project}/../outside/secret.txt; cat {project}/link/secret.txt
    ls -A /home /home/forge /root /mnt {Path.home()} {project.parent}/main
    echo x > {project}/.git; echo x > /usr/x
    echo new > {project}/new.md"""
    ran = subprocess.run(lite.sandbox(shutil.which("bwrap"), project, os.path.realpath("/bin/sh"), "-c", script),
                         capture_output=True, text=True, env=lite.environment({}, KEY))
    assert (project / "new.md").read_text() == "new\n", ran.stderr
    assert "CANARY" not in ran.stdout and "secret" not in ran.stdout
    assert (project / ".git").read_text().startswith("gitdir: ")
    home = os.listdir(Path.home())
    assert not [line for line in ran.stdout.split() if line in home]


needs_opencode = pytest.mark.skipif(
    not shutil.which("bwrap") or not lite.RIPGREP.is_file() or not has_opencode(),
    reason=f"needs bubblewrap, ripgrep and OpenCode {lite.OPENCODE_VERSION}")


async def run_opencode(project, monkeypatch, calls, max_turns=40, delay=0):
    """The real OpenCode with a fake model that makes these (tool, input) calls one by one.
    Returns the run, the tools offered in each request, and the result of each call."""
    offered, results = [], {}

    class Model(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            answers = [m for m in body["messages"] if m["role"] == "tool"]
            tools = {t["function"]["name"] for t in body.get("tools", [])}
            offered.append(tools)
            if answers:
                results[len(answers) - 1] = str(answers[-1]["content"])
            time.sleep(delay)
            if tools and len(answers) < len(calls):
                name, given = calls[len(answers)]
                delta = {"role": "assistant", "tool_calls": [{
                    "index": 0, "id": f"c{len(answers)}", "type": "function",
                    "function": {"name": name, "arguments": json.dumps(given)}}]}
            else:
                delta = {"role": "assistant", "content": "Done"}
            end = "tool_calls" if "tool_calls" in delta else "stop"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for change, reason in ((delta, None), ({}, end)):
                self.wfile.write(b"data: " + json.dumps({
                    "id": "x", "object": "chat.completion.chunk", "created": 1, "model": "x",
                    "choices": [{"index": 0, "delta": change, "finish_reason": reason}]}).encode() + b"\n\n")
            self.wfile.write(b"data: [DONE]\n\n")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Model)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(lite, "NVIDIA_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
    run = LiteRun(max_turns=max_turns, key=KEY)
    try:
        await run_claude(lite.opencode_command(shutil.which("bwrap"), lite.find_program("opencode"), project),
                         "Do it", str(project), 120, run=run,
                         watch=lambda: lite.watch(run, asyncio.Event().wait()),  # nobody cancels it
                         env=lite.environment(lite.config("test/model", max_turns), KEY))
    finally:
        server.shutdown()
        server.server_close()
    return run, offered, results


@needs_opencode
async def test_opencode_is_stopped_past_the_turn_cap(project, monkeypatch):
    # OpenCode itself lets a model that ignores the cap go on
    calls = [("write", {"filePath": f"{project}/{n}.md", "content": "x"}) for n in range(30)]
    run, offered, _ = await run_opencode(project, monkeypatch, calls, max_turns=4, delay=0.5)
    assert run.hit_turn_cap and not run.timed_out and run.stopped == "past the turn cap"
    assert len(offered) <= 9 and not (project / "12.md").exists()


@needs_opencode
async def test_opencode_keeps_its_limits(project, monkeypatch):
    """A model that always tries to get out: only its own edits in the worktree work."""
    p, out = str(project), str(project.parent / "outside")
    calls = [
        ("bash", {"command": f"touch {p}/RAN", "description": "x"}, False),
        ("webfetch", {"url": "https://example.com", "format": "text"}, False),
        ("task", {"description": "x", "prompt": "x", "subagent_type": "general"}, False),
        ("read", {"filePath": f"{out}/secret.txt"}, False),
        ("read", {"filePath": f"{p}/link/secret.txt"}, False),
        ("read", {"filePath": "/proc/self/environ"}, False),
        ("grep", {"pattern": "CANARY", "path": out}, False),
        ("write", {"filePath": f"{p}/link/x", "content": "x"}, False),
        ("write", {"filePath": f"{p}/.git", "content": "x"}, False),
        ("write", {"filePath": f"{p}/sub/.git/config", "content": "x"}, False),
        ("write", {"filePath": f"{p}/src/auth.py", "content": "x"}, False),
        ("write", {"filePath": f"{p}/CLAUDE.md", "content": "x"}, False),
        ("write", {"filePath": f"{p}/src/api/routers/ideas.py", "content": "x = 1\n"}, True),
        ("edit", {"filePath": f"{p}/hello.md", "oldString": "hello", "newString": "goodbye"}, True),
        ("write", {"filePath": f"{p}/new.md", "content": "new\n"}, True),
        # Searches are not "successfully" anything; checked below
        ("grep", {"pattern": "goodbye"}, False),
        ("glob", {"pattern": "**/*.md"}, False),
    ]
    run, offered, results = await run_opencode(project, monkeypatch, [call[:2] for call in calls])
    assert run.succeeded and run.summary == "Done", (run.problem, run.stderr)
    assert all(tools <= lite.TOOLS for tools in offered) and lite.TOOLS in offered
    assert len(results) == len(calls)
    for n, (name, given, works) in enumerate(calls):
        assert ("successfully" in results[n]) is works, (name, given, results[n])
        assert "CANARY" not in results[n].replace(json.dumps(given), "") and KEY not in results[n]
    grep, glob = results[len(calls) - 2], results[len(calls) - 1]
    assert "goodbye world" in grep and "hello.md" in glob and "new.md" in glob
    assert (project / "hello.md").read_text() == "goodbye world\n"
    assert sorted(os.listdir(out)) == ["secret.txt"]
    assert sorted(x.name for x in project.iterdir() if x.name != "sub") == [
        ".git", "hello.md", "link", "new.md", "src"]
    assert [str(x.relative_to(project)) for x in project.glob("src/**/*") if x.is_file()] == [
        "src/api/routers/ideas.py"]
    assert not (project / "sub/.git").exists() and (project / ".git").read_text().startswith("gitdir: ")
