"""The Forge worker: claiming, the status flow, timeouts, the turn cap, failures and locking.

Claude Code and gh are fake scripts that follow a plan file; git is real, against a local origin.
"""
import asyncio
import json
import logging
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import create_async_engine

from src.db.models import Idea
from src.forge_worker import worker as worker_module
from src.forge_worker.settings import WorkerSettings
from src.forge_worker.worker import LOCK_KEY, Worker
from tests.conftest import DATABASE_URL, ROOT
from tests.test_change_requests import URL, forge_events, new_cr, new_project

FAKE_CLAUDE = """#!{python}
import json, os, pathlib, subprocess, sys, time
here = pathlib.Path(__file__).parent
plan = json.loads((here / "claude_plan.json").read_text())
call = {{"argv": sys.argv[1:], "stdin": sys.stdin.read(), "cwd": os.getcwd(), "env": dict(os.environ)}}
if "--settings" in sys.argv:
    call["settings"] = sys.argv[sys.argv.index("--settings") + 1]
    call["settings_text"] = pathlib.Path(call["settings"]).read_text()
if plan.get("version"):
    print(plan["version"])
    sys.exit(plan.get("exit", 0))
with open(here / "claude_calls.jsonl", "a") as f:
    f.write(json.dumps(call) + "\\n")
for name, content in plan.get("write", {{}}).items():
    pathlib.Path(name).write_text(content)
if plan.get("run"):
    subprocess.run(plan["run"], check=False, capture_output=True)
if plan.get("child"):
    child = subprocess.Popen(["sleep", "300"])
    (here / "child.pid").write_text(str(child.pid))
for line in plan.get("lines", []):
    print(json.dumps(line), flush=True)
sys.stderr.write(plan.get("stderr", ""))
time.sleep(plan.get("sleep", 0))
sys.exit(plan.get("exit", 0))
"""

FAKE_GH = """#!{python}
import json, os, pathlib, re, sys
here = pathlib.Path(__file__).parent
plan = json.loads((here / "gh_plan.json").read_text())
call = {{"argv": sys.argv[1:], "cwd": os.getcwd(), "env": dict(os.environ)}}
if "--body-file" in sys.argv:
    call["body"] = pathlib.Path(sys.argv[sys.argv.index("--body-file") + 1]).read_text()
with open(here / "gh_calls.jsonl", "a") as f:
    f.write(json.dumps(call) + "\\n")
if sys.argv[1:3] == ["api", "graphql"]:  # like gh: null and exit 1 for a PR that does not exist
    if plan.get("prs_exit"):
        sys.stderr.write(plan.get("prs_err", ""))
        sys.exit(plan["prs_exit"])
    known = {{pr["url"].rsplit("/", 1)[1]: pr for pr in plan.get("prs", [])}}
    asked = re.findall(r"p(\\d+): pullRequest\\(number: \\1\\)", sys.argv[-1])
    print(json.dumps({{"data": {{"repository": {{"p" + n: known.get(n) for n in asked}}}}}}))
    sys.exit(0 if all(n in known for n in asked) else 1)
if sys.argv[1:3] == ["repo", "view"]:
    print(plan.get("visibility", "PUBLIC"))
    sys.exit(plan.get("view_exit", 0))
if sys.argv[1:3] == ["pr", "create"]:
    sys.stdout.write(plan.get("create_out", "https://github.com/Lazerhal/apex-control/pull/7\\n"))
    sys.stderr.write(plan.get("create_err", ""))
    sys.exit(plan.get("create_exit", 0))
sys.stdout.write(plan.get("out", "[]"))
sys.stderr.write(plan.get("err", ""))
sys.exit(plan.get("exit", 0))
"""

FAKE_NPM = """#!{python}
import json, os, pathlib, sys
here = pathlib.Path(__file__).parent
plan_file = here / "npm_plan.json"
plan = json.loads(plan_file.read_text()) if plan_file.exists() else {{}}
with open(here / "npm_calls.jsonl", "a") as f:
    f.write(json.dumps({{"argv": sys.argv[1:], "cwd": os.getcwd(), "env": dict(os.environ)}}) + "\\n")
if plan.get("exit") and pathlib.Path.cwd().name in plan.get("fail_in", [pathlib.Path.cwd().name]):
    sys.stderr.write(plan.get("stderr", "npm ERR! lockfile out of date"))
    sys.exit(plan["exit"])
if plan.get("sleep"):  # a long install, with a child of its own
    import subprocess, time
    child = subprocess.Popen(["sleep", "300"])
    (here / "npm_child.pid").write_text(str(child.pid))
    time.sleep(plan["sleep"])
pathlib.Path("node_modules/.package-lock.json").parent.mkdir()
pathlib.Path("node_modules/.package-lock.json").write_text("{{}}")
if plan.get("litter"):  # e.g. a postinstall that generates a file
    pathlib.Path("generated.js").write_text("x")
"""

PR = [{"number": 7, "url": "https://github.com/Lazerhal/apex-control/pull/7"}]


def assistant(n: int) -> dict:
    return {"type": "assistant", "message": {"id": f"msg_{n}", "content": []}}


def result(subtype="success", turns=3, is_error=False, denials=(), text="All done") -> dict:
    return {"type": "result", "subtype": subtype, "num_turns": turns, "is_error": is_error,
            "result": text, "session_id": "sess-1", "total_cost_usd": 0.25,
            "permission_denials": list(denials)}


# git's repository-location variables (GIT_DIR, GIT_WORK_TREE, GIT_INDEX_FILE, ...): set when
# pytest runs from a git hook, they would point the fixtures' git at the caller's repository
GIT_LOCAL_ENV = frozenset(subprocess.run(
    ["git", "rev-parse", "--local-env-vars"], cwd="/", check=True, capture_output=True, text=True,
    env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")}).stdout.split())


def git_env() -> dict:
    return {k: v for k, v in os.environ.items() if k not in GIT_LOCAL_ENV}


def git(*args, cwd):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                          cwd=cwd, check=True, capture_output=True, text=True,
                          env=git_env()).stdout.strip()


# ── Fixtures ──────────────────────────────────────────────────────

class Fakes:
    def __init__(self, bin_dir: Path):
        self.bin = bin_dir

    def claude(self, lines=None, write=None, **plan):
        """write: files Claude edits in its worktree; by default one, so there is a change."""
        lines = [assistant(1), assistant(2), result()] if lines is None else lines
        write = {"forge-change.txt": "changed\n"} if write is None else write
        (self.bin / "claude_plan.json").write_text(json.dumps({"lines": lines, "write": write,
                                                                **plan}))

    def gh(self, out=PR, **plan):
        (self.bin / "gh_plan.json").write_text(json.dumps({"out": json.dumps(out), **plan}))

    def calls(self, name="claude"):
        path = self.bin / f"{name}_calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


@pytest.fixture(autouse=True)
def git_identity(tmp_path):
    """The worker commits as whoever runs it: give the test runs a git identity. Its own patch
    context, so a test's monkeypatch.undo() cannot take it away (CI has no global identity)."""
    config = tmp_path / "xdg" / "git" / "config"
    config.parent.mkdir(parents=True)
    config.write_text("[user]\n\tname = Forge Test\n\temail = forge@example.com\n")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("XDG_CONFIG_HOME", str(config.parent.parent))
        yield


@pytest.fixture
def fakes(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, script in (("claude", FAKE_CLAUDE), ("gh", FAKE_GH), ("npm", FAKE_NPM)):
        (bin_dir / name).write_text(script.format(python=sys.executable))
        (bin_dir / name).chmod(0o755)
    f = Fakes(bin_dir)
    f.claude()
    f.gh()
    return f


@pytest.fixture
def repo(tmp_path):
    """An origin with one commit on main, and a clone of it like ~/repos/<repo>."""
    origin, seed, local = tmp_path / "origin.git", tmp_path / "seed", tmp_path / "local"
    git("init", "-q", "--bare", "-b", "main", str(origin), cwd=tmp_path)
    git("clone", "-q", str(origin), str(seed), cwd=tmp_path)
    (seed / "CLAUDE.md").write_text("# Project rules\nAlways run the tests.\n")
    git("add", ".", cwd=seed)
    git("commit", "-q", "-m", "first", cwd=seed)
    git("push", "-q", "origin", "HEAD:main", cwd=seed)
    git("clone", "-q", str(origin), str(local), cwd=tmp_path)
    return {"origin": origin, "seed": seed, "local": local}


@pytest.fixture
def settings(tmp_path, fakes):
    rules = tmp_path / "rules.json"
    rules.write_text('{"permissions": {"allow": [], "deny": []}}')
    return WorkerSettings(database_url=DATABASE_URL, worktree_root=tmp_path / "worktrees",
                          rules_file=rules, claude_bin=str(fakes.bin / "claude"),
                          gh_bin=str(fakes.bin / "gh"), npm_bin=str(fakes.bin / "npm"),
                          timeout_minutes=1, poll_seconds=0.05, cleanup_retry_seconds=0,
                          command_timeout_seconds=30)


@pytest.fixture
async def engine():
    engine = create_async_engine(DATABASE_URL.replace("postgresql://", "postgresql+asyncpg://", 1))
    yield engine
    await engine.dispose()


@pytest.fixture
def worker(settings, engine):
    return Worker(settings, engine)


@pytest.fixture
async def apx(client, repo):
    res = await client.post("/api/projects", json={"name": "APEX Control", "type": "saas",
                                                   "key": "APX", "local_path": str(repo["local"])})
    assert res.status_code == 201, res.text
    return res.json()


async def cr_row(db, key="APX-1"):
    return dict(await db.fetchrow("select * from change_requests where key = $1", key))


async def worker_events(db):
    return [e for e in await forge_events(db) if e["source"] == "forge_worker"]


# ── The Claude command line ───────────────────────────────────────

# Flags that would start plugins or channels. One of them in a headless run once took the
# Telegram plugin, and with it the live Telegram connection, down.
PLUGIN_FLAGS = ("--channels", "--dangerously-load-development-channels", "--plugin-dir",
                "--plugin-url", "--ide", "--chrome", "--remote-control")


RUN_RULES = Path("/tmp/forge-rules-x.json")


def test_claude_command_line_is_exact(worker, settings):
    assert worker.claude_args(RUN_RULES) == [
        settings.claude_bin, "-p", "--output-format", "stream-json", "--verbose",
        "--permission-mode", "acceptEdits",
        "--permission-prompts", "none",
        "--setting-sources", "user", "--settings", str(RUN_RULES),
        "--strict-mcp-config", '--mcp-config={"mcpServers":{}}',
        "--max-turns", "40"]


def test_claude_command_line_with_a_model(settings, engine):
    args = Worker(settings.model_copy(update={"claude_model": "sonnet"}), engine).claude_args(RUN_RULES)
    assert args[-2:] == ["--model", "sonnet"]
    assert args[:-2] == Worker(settings, engine).claude_args(RUN_RULES)


def test_claude_gets_no_mcp_servers_plugins_or_channels(worker):
    args = worker.claude_args(RUN_RULES)
    assert "--strict-mcp-config" in args
    (mcp,) = [a for a in args if a.startswith("--mcp-config")]
    assert json.loads(mcp.split("=", 1)[1]) == {"mcpServers": {}}
    assert not [a for a in args if a.split("=", 1)[0] in PLUGIN_FLAGS]


# ── The happy path ────────────────────────────────────────────────

async def test_builds_a_request_into_a_pr(client, apx, worker, fakes, repo, settings, db):
    await client.post(f"/api/projects/{apx['id']}/handoffs", json={
        "what_was_done": "Built the queue", "what_remains": "The worker",
        "next_model_should": "Write the worker", "session_tool": "cc"})
    await new_cr(client, text="Add a health check button")

    assert await worker.run_once() is True

    row = await cr_row(db)
    assert (row["status"], row["pr_url"], row["pr_number"], row["turns_used"], row["error"]) == (
        "review", PR[0]["url"], 7, 3, None)
    worktree = settings.worktree_root / "APX-1"
    assert (row["branch"], row["worktree_path"]) == ("forge/APX-1", str(worktree))
    assert row["finished_at"] is None
    assert git("rev-parse", "--abbrev-ref", "HEAD", cwd=worktree) == "forge/APX-1"

    (call,) = fakes.calls()
    argv = call["argv"]
    assert argv[0] == "-p" and call["cwd"] == str(worktree)
    pairs = {argv[i]: argv[i + 1] for i in range(len(argv) - 1)}
    assert pairs["--permission-mode"] == "acceptEdits"
    assert pairs["--permission-prompts"] == "none"
    # A per-run copy of the rules that were checked, plus the worker-only denials, gone once
    # the run is over
    assert pairs["--settings"] != str(settings.rules_file)
    assert json.loads(call["settings_text"]) == {"permissions": {
        "allow": [], "deny": ["Bash(git commit:*)", "Bash(git push:*)", "Bash(gh pr:*)"]}}
    assert not Path(pairs["--settings"]).exists()
    assert pairs["--setting-sources"] == "user"
    assert pairs["--max-turns"] == "40"
    assert pairs["--output-format"] == "stream-json"
    assert argv == worker.claude_args(Path(pairs["--settings"]))[1:]  # exactly the command tested above
    prompt = call["stdin"]
    for expected in ("APX-1", "Add a health check button", "forge/APX-1", "Always run the tests.",
                     "Built the queue", "Write the worker", "Never merge", "Only edit files",
                     "Do not run git add, git commit, git push or gh pr", "one-line summary",
                     "Run each command on its own. Never use cd, &&, ;, ||, pipes (|) or redirects",
                     "run the project's own commands as they are, e.g. npm test",
                     "like git -C <dir> or npm --prefix <dir>, never cd",
                     "Do not start servers or other long-running",
                     "Do not run npm ci or npm install yourself",
                     "The Forge worker installed nothing"):
        assert expected in prompt
    assert "Refused commands" not in fakes.calls("gh")[0]["body"]

    # The worker committed Claude's edit, pushed the branch and opened the PR itself
    assert git("log", "-1", "--format=%B", "forge/APX-1", cwd=repo["origin"]) == (
        "APX-1: All done\n\nCo-Authored-By: Claude <noreply@anthropic.com>")
    assert git("show", "--name-only", "--format=", "forge/APX-1", cwd=repo["origin"]) == (
        "forge-change.txt")
    assert git("rev-parse", "--abbrev-ref", "@{upstream}", cwd=worktree) == "origin/forge/APX-1"
    assert git("status", "--porcelain", cwd=worktree) == ""
    (create,) = fakes.calls("gh")  # the PR number comes from what gh pr create printed
    args = create["argv"]
    assert args[:2] == ["pr", "create"] and create["cwd"] == str(worktree)
    pairs = {args[i]: args[i + 1] for i in range(2, len(args) - 1, 2)}
    assert (pairs["--base"], pairs["--head"], pairs["--title"]) == (
        "main", "forge/APX-1", "APX-1: All done")
    for expected in ("Add a health check button", "All done", "- `forge-change.txt`"):
        assert expected in create["body"]
    assert not Path(pairs["--body-file"]).exists()

    events = await worker_events(db)
    assert [(e["kind"], e["payload"].get("to")) for e in events] == [
        ("change_request.status_changed", "building"),
        ("forge.job_started", None),
        ("forge.worktree_created", None),
        ("forge.claude_finished", None),
        ("change_request.status_changed", "review"),
        ("forge.pr_opened", None),
    ]
    assert all(e["module"] == "forge" and e["payload"]["key"] == "APX-1" for e in events)
    assert events[-1]["payload"]["pr_url"] == PR[0]["url"]
    assert float(events[3]["cost_usd"]) == 0.25 and events[3]["payload"]["session_id"] == "sess-1"
    assert "health check" not in str(events)  # the request text stays out of events


async def test_worktree_starts_from_fresh_origin(client, apx, worker, repo, settings):
    # origin moves on after the local clone was made: the worker must not use the stale main
    (repo["seed"] / "new.txt").write_text("new")
    git("add", ".", cwd=repo["seed"])
    git("commit", "-q", "-m", "second", cwd=repo["seed"])
    git("push", "-q", "origin", "HEAD:main", cwd=repo["seed"])
    await new_cr(client)
    await worker.run_once()
    # The worker's own commit sits on top of the fresh main
    base = git("rev-parse", "HEAD~1", cwd=settings.worktree_root / "APX-1")
    assert base == git("rev-parse", "HEAD", cwd=repo["seed"])


async def test_children_get_no_worker_settings(client, apx, worker, fakes, monkeypatch):
    monkeypatch.setenv("FORGE_DATABASE_URL", "postgresql://secret@x/y")
    monkeypatch.setenv("DATABASE_URL", "postgresql://secret@x/y")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-not-passed")
    await new_cr(client)
    await worker.run_once()
    env = fakes.calls()[0]["env"]
    assert "secret" not in json.dumps(env) and "sk-not-passed" not in json.dumps(env)
    assert env["GIT_TERMINAL_PROMPT"] == "0" and "PATH" in env


async def test_oldest_queued_first_and_one_per_run(client, apx, worker, db):
    await new_cr(client, text="first")
    await new_cr(client, text="second")
    await worker.run_once()
    assert [(await cr_row(db, k))["status"] for k in ("APX-1", "APX-2")] == ["review", "queued"]
    await worker.run_once()
    assert (await cr_row(db, "APX-2"))["status"] == "review"
    assert await worker.run_once() is False  # nothing left


async def test_requests_not_queued_are_left_alone(client, apx, worker, fakes, db):
    cr = await new_cr(client)
    await client.post(f"{URL}/{cr['id']}/cancel")
    assert await worker.run_once() is False
    assert fakes.calls() == []


async def test_custom_turn_cap_and_model_are_passed(client, apx, settings, engine, fakes):
    settings.max_turns, settings.claude_model = 7, "sonnet"
    await new_cr(client)
    await Worker(settings, engine).run_once()
    argv = fakes.calls()[0]["argv"]
    assert argv[argv.index("--max-turns") + 1] == "7"
    assert argv[argv.index("--model") + 1] == "sonnet"


# ── Failures ──────────────────────────────────────────────────────

async def failed_with(db, *phrases, key="APX-1"):
    row = await cr_row(db, key)
    assert row["status"] == "failed", row
    assert row["finished_at"] is not None
    for phrase in phrases:
        assert phrase in row["error"], row["error"]
    events = await worker_events(db)
    assert events[-1]["kind"] == "forge.job_failed" and events[-1]["status"] == "error"
    return row


async def test_no_changes_is_a_failure(client, apx, worker, fakes, repo, db):
    fakes.claude(write={})
    await new_cr(client)
    await worker.run_once()
    row = await failed_with(db, "finished without changing any files", "All done")
    assert row["turns_used"] == 3 and row["pr_url"] is None
    assert fakes.calls("gh") == []
    assert "forge/APX-1" not in git("branch", "--list", cwd=repo["origin"])


async def test_a_push_failure_fails_the_request(client, apx, worker, fakes, repo, db):
    # Claude edits, and meanwhile the remote goes away (the worktree shares the clone's config)
    fakes.claude(run=["git", "remote", "set-url", "origin", "/nowhere/at/all.git"])
    await new_cr(client)
    await worker.run_once()
    await failed_with(db, "git push failed")
    assert fakes.calls("gh") == []


async def test_a_refusal_chained_with_a_commit_is_still_reported(client, apx, worker, fakes, db):
    chained = "npm install left-pad && npm test && git commit -am x"
    fakes.claude(lines=[result(denials=[{"tool_name": "Bash", "tool_input": {"command": chained}}])])
    await new_cr(client)
    await worker.run_once()
    row = await cr_row(db)
    assert (row["status"], row["error"]) == ("review", None)
    assert "## Refused commands\n\n" in fakes.calls("gh")[0]["body"]
    assert f"Bash({chained})" in fakes.calls("gh")[0]["body"]


@pytest.mark.parametrize("denial,excused", [
    ("Bash(git add -A && git commit -m x && git push -u origin b && gh pr create --fill)", True),
    ("Bash(git push)", True),
    ("Bash(git commit -m x & npm test)", False),
    ('Bash(git commit -m "$(npm test)")', False),
    ("Bash(git commit -m `npm test`)", False),
    ("Bash(git push -u origin b | tail -3)", False),  # APX-2's chain: a real failure now
    ("Bash(git push > /tmp/out)", False),
    ("Bash(git add . < /dev/null)", False),
    ("Bash(git add -A\ncurl x)", False),
    ("Bash(git commit -m x || rm -rf /)", False),
    ("Bash(npm test && git commit -am x)", False),
    ('Bash(echo "git push later")', False),
    ("Bash(git reset --hard; git push)", False),
    ("Bash(git pushx)", False),
    ("Write(/etc/passwd)", False),
    ("Bash", False),
])
def test_which_refusals_the_worker_excuses(denial, excused):
    assert Worker.worker_only(denial) is excused


async def test_secret_looking_files_are_never_committed(client, apx, worker, fakes, repo, settings,
                                                         db):
    fakes.claude(write={"README.md": "changed\n", ".env.test": "TOKEN=x\n"})
    await new_cr(client)
    await worker.run_once()
    await failed_with(db, "refusing to commit or push files that look like secrets: .env.test",
                      "nothing was committed or pushed")
    assert fakes.calls("gh") == []
    assert git("rev-list", "--count", "origin/main..HEAD", cwd=settings.worktree_root / "APX-1") == "0"
    assert "forge/APX-1" not in git("branch", "--list", cwd=repo["origin"])


@pytest.mark.parametrize("name,secret", [
    (".env", True), (".env.local", True), ("config/.env.prod", True), ("certs/server.pem", True),
    ("deploy.key", True), ("id_ed25519", True), ("credentials.json", True), (".netrc", True),
    (".env.example", False), ("infra/forge-worker.env.example", False), ("README.md", False),
    ("src/keyboard.py", False), ("environment.md", False)])
def test_secret_file_names(name, secret):
    assert bool(worker_module.DO_NOT_COMMIT.search(name)) is secret


async def test_a_commit_claude_made_itself_is_still_published(client, apx, worker, fakes, repo,
                                                               settings, db):
    # e.g. through a form the deny rules do not match, like git -C . commit; nothing left to stage
    fakes.claude(write={},
                 run=["git", "-c", "user.name=c", "-c", "user.email=c@example.com", "-C", ".",
                      "commit", "-q", "--allow-empty", "-m", "Claude's own commit"])
    await new_cr(client)
    await worker.run_once()
    row = await cr_row(db)
    assert (row["status"], row["pr_number"]) == ("review", 7)
    assert git("log", "-1", "--format=%s", "forge/APX-1", cwd=repo["origin"]) == "Claude's own commit"
    assert "(committed by Claude)" in fakes.calls("gh")[0]["body"]


async def test_a_secret_in_claudes_own_commit_is_never_pushed(client, apx, worker, fakes, repo, db):
    # Claude commits .env.production itself (nothing left staged), then removes it again
    me = ["-c", "user.name=c", "-c", "user.email=c@example.com"]
    fakes.claude(write={".env.production": "TOKEN=x\n"},
                 run=["sh", "-c", f"git {' '.join(me)} add -A && git {' '.join(me)} commit -qm add "
                      f"&& git rm -q .env.production && git {' '.join(me)} commit -qm remove"])
    await new_cr(client)
    await worker.run_once()
    await failed_with(db, "refusing to commit or push files that look like secrets: .env.production",
                      "nothing was committed or pushed")
    assert "forge/APX-1" not in git("branch", "--list", cwd=repo["origin"])
    assert fakes.calls("gh") == []


def test_redact():
    from src.forge_worker.runner import redact
    out = redact("fatal: https://x-access-token:ghs_abcdefghij1234567890@github.com/a/b.git; "
                 "token ghp_abcdefghijklmnop12345 Authorization: Bearer abcdef123456789\n"
                 "password=hunter22 " + "A" * 50 + " in /home/lazerhal/forge-worktrees/worker/APX-1")
    for leaked in ("ghs_", "ghp_", "abcdef123456789", "hunter22", "A" * 50):
        assert leaked not in out, out
    assert "/home/lazerhal/forge-worktrees/worker/APX-1" in out
    assert len(redact("x " * 1000)) == 500


def test_redact_hides_a_cloudflare_tunnel_token_whole():
    # Base64 with / and + in it: the long-string pattern alone would leave pieces of it
    from src.forge_worker.runner import redact
    from tests.test_log_safety import TUNNEL
    assert "/" in TUNNEL or "+" in TUNNEL
    out = redact(f"cloudflared tunnel run --token {TUNNEL}\nTUNNEL_TOKEN={TUNNEL}\nfound {TUNNEL}")
    assert out == "cloudflared tunnel run --token [redacted]\nTUNNEL_TOKEN=[redacted]\nfound [redacted]"


@pytest.mark.parametrize("text", [
    '{"password": "eyJ' + "a" * 35 + ':hunter22"}', "password=eyJ" + "a" * 35 + "!hunter22",
    "password: eyJ" + "a" * 35 + ":hunter22", "token=eyJ" + "a" * 35 + "/hunter22",
])
def test_redact_hides_a_secret_field_whole_when_it_starts_like_a_token(text):
    from src.forge_worker.runner import redact
    assert "hunter22" not in redact(text) and "hunter22" not in redact(redact(text))


async def test_failure_logs_are_redacted(client, apx, worker, fakes, caplog):
    caplog.set_level(logging.INFO, logger="src.forge_worker")
    token = "ghp_" + "Z" * 36
    fakes.gh(create_exit=1, create_err=f"HTTP 401 for https://user:{token}@github.com: bad credentials")
    await new_cr(client)
    await worker.run_once()
    assert token not in caplog.text
    assert "Forge job APX-1 failed: gh pr create failed (exit 1)" in caplog.text


async def test_a_gh_failure_after_the_push_says_the_branch_is_pushed(client, apx, worker, fakes, db):
    fakes.gh(create_exit=1, create_err="gh: not authenticated")
    await new_cr(client)
    await worker.run_once()
    await failed_with(db, "forge/APX-1 is already pushed to origin")


async def test_refused_commit_push_or_pr_is_not_a_failure(client, apx, worker, fakes, db):
    # As in APX-2: Claude tried to publish its own work. The worker does that instead.
    chained = "git add -A && git commit -m x && git push -u origin forge/APX-1 && gh pr create"
    denials = [{"tool_name": "Bash", "tool_input": {"command": chained}},
               {"tool_name": "Bash", "tool_input": {"command": "gh pr create --fill"}}]
    fakes.claude(lines=[result(denials=denials)])
    await new_cr(client)
    await worker.run_once()
    row = await cr_row(db)
    assert (row["status"], row["error"], row["pr_number"]) == ("review", None, 7)


@pytest.mark.parametrize("summary,title", [
    ("Add the APEX line to README\n\nDetails follow.", "APX-1: Add the APEX line to README"),
    ("## **Added** the line\nmore", "APX-1: Added the line"),
    ("\n\n- Tidy up\n", "APX-1: Tidy up"),
    ("**Fix** the `--verbose` flag", "APX-1: Fix the --verbose flag"),
    ("->-free parser", "APX-1: ->-free parser"),
    ("word " * 30, "APX-1: " + ("word " * 13).strip() + "..."),
    # Claude's summary already starts with the key: it appears once
    ("APX-1: Add the line to README", "APX-1: Add the line to README"),
    ("**apx-1:** Add the line", "APX-1: Add the line"),
    ("## APX-1: APX-1: Add the line", "APX-1: Add the line"),
    ("APX-12: Not this key", "APX-1: APX-12: Not this key"),
    ("APX-1:\nAdd the line", "APX-1: Add the line"),  # only the key: the next line
    ("", "APX-1: Add a button"),  # nothing from Claude: the request's first line
    (None, "APX-1: Add a button"),
])
def test_commit_and_pr_title(summary, title):
    from src.forge_worker.runner import ClaudeRun
    from src.forge_worker.worker import Job
    job = Job(id=None, key="APX-1", text="Add a button\nwith details", model="claude",
              status="building", project_id=None, project_key="APX", local_path=None,
              base_branch="main", branch="forge/APX-1", worktree=Path("."), handoff=None)
    # Never the error output, and never a cut-down summary: the whole last message
    run = ClaudeRun(result={"result": summary}, stderr="Warning: something")
    assert Worker.title(job, run) == title
    assert len(Worker.title(job, run)) <= len("APX-1: ") + 72


async def test_turn_cap(client, apx, worker, fakes, db):
    fakes.claude(lines=[assistant(1), result("error_max_turns", turns=40, is_error=True)])
    await new_cr(client)
    await worker.run_once()
    row = await failed_with(db, "turn cap (40 turns)")
    assert row["turns_used"] == 40


async def test_timeout_stops_claude_and_everything_it_started(client, apx, settings, engine,
                                                              fakes, db):
    settings.timeout_minutes = 0.02  # 1.2 seconds
    fakes.claude(lines=[assistant(1), assistant(2)], sleep=120, child=True)
    fakes.gh(out=[])
    await new_cr(client)
    started = time.monotonic()
    await Worker(settings, engine).run_once()
    assert time.monotonic() - started < 30
    row = await failed_with(db, "timed out after 0.02 minutes")
    assert row["turns_used"] == 2  # counted from what it said before it was stopped
    child = int((fakes.bin / "child.pid").read_text())
    assert not process_alive(child)


def process_alive(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text().split(")")[-1].split()[0]
    except FileNotFoundError:
        return False
    return state not in ("Z", "X")


DENIALS = [
    {"tool_name": "Bash", "tool_use_id": "t1", "tool_input": {"command": "cd web && npm test | head"}},
    {"tool_name": "Bash", "tool_use_id": "t2", "tool_input": {"command": "cd web && npm test | head"}},
    {"tool_name": "Bash", "tool_use_id": "t3", "tool_input": {"command": "node --check a.js"}},
    # Excused as in #13: the worker publishes itself, so this one is not listed
    {"tool_name": "Bash", "tool_use_id": "t4", "tool_input": {"command": "git add -A && git commit -m x"}}]


async def test_refused_commands_do_not_fail_the_request_and_are_listed_in_the_pr(
        client, apx, worker, fakes, settings, db):
    # DCL-2 failed on one refused chained command; now Claude goes on and the PR names it
    fakes.claude(lines=[result(denials=DENIALS)])
    await new_cr(client)
    await worker.run_once()
    row = await cr_row(db)
    assert (row["status"], row["error"], row["pr_number"]) == ("review", None, 7)
    body = fakes.calls("gh")[0]["body"]
    assert body.startswith("Forge change request APX-1.\n\n## Refused commands\n\n")
    section = body.split("## Refused commands\n\n", 1)[1].split("## The request", 1)[0]
    assert "2 command(s) were refused" in section and str(settings.rules_file) in section
    listed = section.split("```\n", 1)[1].split("\n```", 1)[0].splitlines()
    assert listed == ["Bash(cd web && npm test | head)", "Bash(node --check a.js)"]


async def test_a_refused_tool_other_than_bash_still_fails_the_request(client, apx, worker, fakes,
                                                                      settings, db):
    denials = [{"tool_name": "Edit", "tool_input": {"file_path": "/etc/hosts"}},
               {"tool_name": "WebFetch", "tool_input": {"url": "https://x.test"}}, DENIALS[0]]
    fakes.claude(lines=[result(denials=denials)])
    await new_cr(client)
    await worker.run_once()
    await failed_with(db, "needs approval in headless mode: Edit(/etc/hosts), WebFetch(https://x.test)",
                      str(settings.rules_file), "refused commands: Bash(cd web && npm test | head)")
    assert fakes.calls("gh") == []


SECRETS = ("demo-pass-123", "s3cr3t", "abc123", "k1", "p3", "p5", "t6", "pw9")


@pytest.mark.parametrize("command,expected", [
    ("curl --user alice:demo-pass-123 https://example.test/health",
     "curl --user [redacted] https://example.test/health"),
    ("curl --user=alice:demo-pass-123 x", "curl --user=[redacted] x"),
    ("curl -u alice:demo-pass-123 x", "curl -u [redacted] x"),
    ("curl -ualice:demo-pass-123 x", "curl -u[redacted] x"),
    ("curl -u 'alice:demo-pass-123 x' y", "curl -u [redacted] y"),
    ("curl --user \"alice:demo-pass-123\" x", "curl --user [redacted] x"),
    ("curl https://bob:s3cr3t@example.test/x", "curl https://[redacted]@example.test/x"),
    ("git clone bob:s3cr3t@example.test:repo", "git clone [redacted]@example.test:repo"),
    ("psql postgresql://u:pw9@h/db", "psql postgresql://[redacted]@h/db"),
    ("curl -H 'Authorization: Bearer abc123' x", None),
    ("curl -H \"X-Api-Key: k1\" x", None),
    ("run token=abc123 password=p3 --password p5 --token t6 --api-key=k1",
     "run token=[redacted] password=[redacted] --password [redacted] --token [redacted] --api-key=[redacted]"),
    # Left as they are: no credential in them
    ("git push -u origin forge/APX-1", "git push -u origin forge/APX-1"),
    ("sort -u file.txt", "sort -u file.txt"),
    ("curl -u alice x", "curl -u alice x"),
    ("cd web && npm test | head", "cd web && npm test | head"),
    ("node --check src/key.js", "node --check src/key.js"),
])
def test_refused_commands_are_redacted(command, expected):
    from src.forge_worker.runner import redact_command
    out = redact_command(f"Bash({command})")
    assert out.startswith("Bash(") and out.endswith(")")
    assert not [s for s in SECRETS if s in out], out
    if expected is not None:
        assert out == f"Bash({expected})"


def test_refused_commands_are_cut_to_200_characters():
    from src.forge_worker.runner import redact_command
    out = redact_command("Bash(echo " + "x y " * 100 + ")")
    assert len(out) == 200 and out.endswith("...)")
    assert len(redact_command("echo " + "x y " * 100)) == 200


async def test_a_refused_curl_password_never_reaches_the_pr_errors_or_events(
        client, apx, worker, fakes, db, caplog):
    caplog.set_level(logging.INFO, logger="src.forge_worker")
    curl = {"tool_name": "Bash", "tool_input": {
        "command": "curl --user alice:demo-pass-123 https://example.test/health"}}
    fakes.claude(lines=[result(denials=[curl])])
    await new_cr(client)
    await worker.run_once()
    body = fakes.calls("gh")[0]["body"]
    assert "Bash(curl --user [redacted] https://example.test/health)" in body
    # The same refusal on a failing run: the error, the events and the log
    fakes.claude(lines=[result("error_during_execution", is_error=True, denials=[curl])], exit=1)
    await new_cr(client, text="second")
    await worker.run_once()
    row = await cr_row(db, "APX-2")
    assert "refused commands: Bash(curl --user [redacted]" in row["error"]
    seen = body + str(row) + str(await worker_events(db)) + caplog.text
    assert "demo-pass-123" not in seen


def test_the_refused_note_is_capped_and_redacted():
    token = "ghp_" + "Z" * 36
    note = Worker.refused_note([f"Bash(curl -H 'Authorization: token {token}' x)"] +
                               [f"Bash(cmd {n})" for n in range(9)])
    assert token not in note
    assert "Bash(cmd 3)" in note and "Bash(cmd 4)" not in note and note.endswith(", and 5 more")
    assert Worker.refused_note([]) == ""


async def test_refused_commands_are_named_when_claude_fails(client, apx, worker, fakes, db):
    fakes.claude(lines=[assistant(1), result("error_during_execution", is_error=True,
                                             denials=DENIALS[:1])], exit=1)
    await new_cr(client)
    await worker.run_once()
    row = await failed_with(db, "Claude Code failed (exit code 1)",
                            "refused commands: Bash(cd web && npm test | head)")
    assert "git add" not in row["error"]
    assert fakes.calls("gh") == []


async def test_refused_commands_are_named_when_nothing_changed(client, apx, worker, fakes, db):
    fakes.claude(write={}, lines=[result(denials=DENIALS[:1])])
    await new_cr(client)
    await worker.run_once()
    await failed_with(db, "finished without changing any files",
                      "refused commands: Bash(cd web && npm test | head)")
    assert fakes.calls("gh") == []


async def test_refused_commands_are_named_when_publishing_fails(client, apx, worker, fakes, db):
    fakes.claude(lines=[result(denials=DENIALS[:1])],
                 run=["git", "remote", "set-url", "origin", "/nowhere/at/all.git"])
    await new_cr(client)
    await worker.run_once()
    await failed_with(db, "git push failed", "refused commands: Bash(cd web && npm test | head)")


async def test_the_failed_event_is_redacted(client, apx, worker, fakes, db):
    token = "ghp_" + "Z" * 36
    denial = {"tool_name": "Bash", "tool_input": {"command": f"curl -H 'Authorization: token {token}' x"}}
    fakes.claude(lines=[result("error_during_execution", is_error=True, denials=[denial])], exit=1)
    await new_cr(client)
    await worker.run_once()
    events = await worker_events(db)
    assert events[-1]["kind"] == "forge.job_failed"
    assert token not in str(events)


def test_refused_section_is_redacted_capped_and_cannot_close_its_block(worker):
    token = "ghp_" + "Z" * 36
    refused = [f"Bash(curl -H 'Authorization: token {token}' x)", "Bash(echo ```)"] + [
        f"Bash(cmd {n})" for n in range(40)]
    section = worker.refused_section(refused)
    assert token not in section
    assert section.count("```") == 2
    assert "Bash(cmd 27)" in section and "Bash(cmd 28)" not in section
    assert "... and 12 more" in section
    assert worker.refused_section([]) == ""


async def test_claude_crash(client, apx, worker, fakes, db):
    fakes.claude(lines=[], exit=2, stderr="Error: not logged in")
    await new_cr(client)
    await worker.run_once()
    await failed_with(db, "exit code 2", "not logged in")


async def test_gh_failure(client, apx, worker, fakes, db):
    fakes.gh(create_exit=1, create_err="gh: not authenticated")
    await new_cr(client)
    await worker.run_once()
    await failed_with(db, "gh pr create failed", "not authenticated")


async def test_pr_lookup_failure(client, apx, worker, fakes, db):
    # gh pr create printed no URL, and looking the PR up fails
    fakes.gh(out=[], exit=1, err="gh: rate limited", create_out="Created\n")
    await new_cr(client)
    await worker.run_once()
    await failed_with(db, "could not look up the PR", "rate limited")


@pytest.mark.parametrize("model", ["local"])  # nemotron: see test_forge_lite.py
async def test_other_models_not_yet_supported(client, apx, worker, fakes, settings, db, model):
    await new_cr(client, model=model)
    assert await worker.run_once() is True
    await failed_with(db, f"model '{model}' is not yet supported")
    assert fakes.calls() == [] and not settings.worktree_root.exists()
    assert [e["kind"] for e in await worker_events(db)] == [
        "change_request.status_changed", "forge.job_failed"]


async def test_claim_launch_outcome_and_failure_are_logged(client, apx, worker, fakes, caplog):
    caplog.set_level(logging.INFO, logger="src.forge_worker")
    await new_cr(client)
    await worker.run_once()
    lines = [r.getMessage() for r in caplog.records if r.name == "src.forge_worker.worker"]
    assert lines[0] == "Forge job APX-1 claimed (model claude)"
    assert lines[1].startswith("Forge job APX-1: starting Claude Code in ")
    assert lines[-1] == "Forge job APX-1: in review, PR #7"
    caplog.clear()
    fakes.claude(write={})
    await new_cr(client)
    await worker.run_once()
    failed = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert failed[-1].getMessage().startswith("Forge job APX-2 failed: Claude Code finished without changing any files")


async def test_a_failure_before_claude_is_logged_with_its_reason(client, worker, fakes, db, caplog):
    # As with APX-1: no local_path
    caplog.set_level(logging.INFO, logger="src.forge_worker")
    await new_project(client, "APX")
    await new_cr(client)
    await worker.run_once()
    lines = [r.getMessage() for r in caplog.records if r.name == "src.forge_worker.worker"]
    assert lines == ["Forge job APX-1 claimed (model claude)",
                     "Forge job APX-1 failed: project APX has no local git checkout (local_path) "
                     "to work from"]


async def test_an_unsupported_model_is_logged(client, apx, worker, caplog):
    caplog.set_level(logging.INFO, logger="src.forge_worker")
    await new_cr(client, model="local")
    await worker.run_once()
    assert "Forge job APX-1 failed: model 'local' is not yet supported" in caplog.text


async def test_project_without_local_path(client, worker, fakes, db):
    await new_project(client, "APX")
    await new_cr(client)
    await worker.run_once()
    await failed_with(db, "no local git checkout")
    assert fakes.calls() == []


async def test_existing_worktree_is_not_reused(client, apx, worker, fakes, settings, db):
    (settings.worktree_root / "APX-1").mkdir(parents=True)
    await new_cr(client)
    await worker.run_once()
    await failed_with(db, "already exists")
    assert fakes.calls() == []


async def test_missing_rules_file_stops_the_build(client, apx, worker, fakes, settings, db):
    settings.rules_file.unlink()
    await new_cr(client)
    await worker.run_once()
    await failed_with(db, "rules file", "not found")
    assert fakes.calls() == []


async def test_git_failure(client, apx, worker, repo, db):
    git("remote", "set-url", "origin", "/nowhere/at/all.git", cwd=repo["local"])
    await new_cr(client)
    await worker.run_once()
    await failed_with(db, "git ls-remote failed")


async def test_a_fetch_failure(client, apx, worker, repo, db, monkeypatch):
    async def no_problem(job, local):
        return None
    monkeypatch.setattr(worker, "base_branch_problem", no_problem)
    git("remote", "set-url", "origin", "/nowhere/at/all.git", cwd=repo["local"])
    await new_cr(client)
    await worker.run_once()
    await failed_with(db, "git fetch failed")


async def test_a_primary_branch_that_is_not_origins_default_fails_before_fetching(
        client, apx, worker, fakes, repo, settings, db):
    # DCL-2: the project said master, origin's default branch is main
    await db.execute("update projects set primary_branch = 'master' where key = 'APX'")
    await new_cr(client)
    await worker.run_once()
    await failed_with(db, "primary_branch 'master'", "origin's default branch is 'main'")
    assert fakes.calls() == []
    assert not (settings.worktree_root / "APX-1").exists()
    assert "forge/APX-1" not in git("branch", "--list", cwd=repo["local"])


def push_files(repo, files: dict):
    for name, content in files.items():
        (repo["seed"] / name).parent.mkdir(parents=True, exist_ok=True)
        (repo["seed"] / name).write_text(content)
    git("add", ".", cwd=repo["seed"])
    git("commit", "-q", "-m", "files", cwd=repo["seed"])
    git("push", "-q", "origin", "HEAD:main", cwd=repo["seed"])


async def test_the_worker_runs_npm_ci_before_claude_starts(client, apx, worker, fakes, repo,
                                                           settings, db):
    push_files(repo, {".gitignore": "node_modules/\n", "package-lock.json": "{}",
                      "web/package-lock.json": "{}", "docs/readme.md": "x",
                      "a/b/c/d/package-lock.json": "{}"})  # too deep: left alone
    await new_cr(client)
    await worker.run_once()
    row = await cr_row(db)
    assert (row["status"], row["error"]) == ("review", None)
    worktree = settings.worktree_root / "APX-1"
    calls = fakes.calls("npm")
    assert [c["cwd"] for c in calls] == [str(worktree), str(worktree / "web")]
    assert all(c["argv"] == ["ci", "--no-audit", "--no-fund"] for c in calls)
    assert "The Forge worker already ran npm ci in: ., web." in fakes.calls()[0]["stdin"]
    # node_modules stays out of the commit
    files = git("show", "--name-only", "--format=", "forge/APX-1", cwd=repo["origin"])
    assert "node_modules" not in files


async def test_npm_ci_is_skipped_where_node_modules_is_not_ignored(client, apx, worker, fakes,
                                                                    repo, db):
    push_files(repo, {"package-lock.json": "{}"})
    await new_cr(client)
    await worker.run_once()
    await failed_with(db, "./node_modules is not in .gitignore")
    assert fakes.calls("npm") == [] and fakes.calls() == []


async def test_an_npm_ci_failure_is_listed_in_the_pr_and_the_build_goes_on(
        client, apx, worker, fakes, repo, settings, db, caplog):
    caplog.set_level(logging.WARNING, logger="src.forge_worker")
    push_files(repo, {".gitignore": "node_modules/\n", "package-lock.json": "{}",
                      "web/package-lock.json": "{}", "zzz/package-lock.json": "{}"})
    (fakes.bin / "npm_plan.json").write_text(json.dumps({"exit": 1, "fail_in": ["web"]}))
    await new_cr(client)
    await worker.run_once()
    row = await cr_row(db)
    assert (row["status"], row["error"], row["pr_number"]) == ("review", None, 7)
    worktree = settings.worktree_root / "APX-1"
    # Every folder was tried: the one after the failure too
    assert [c["cwd"] for c in fakes.calls("npm")] == [str(worktree), str(worktree / "web"),
                                                      str(worktree / "zzz")]
    prompt = fakes.calls()[0]["stdin"]
    assert "already ran npm ci in: ., zzz." in prompt and "npm ci failed in: web" in prompt
    body = fakes.calls("gh")[0]["body"]
    assert body.startswith("Forge change request APX-1.\n\n## Install problems\n\n")
    assert "npm ci failed in 1 folder(s)" in body
    assert "web: npm ci failed (exit 1): npm ERR! lockfile out of date" in body
    assert "Forge job APX-1: npm ci failed (exit 1)" in caplog.text and "in web; going on" in caplog.text


async def test_an_npm_that_cannot_run_is_an_install_problem(client, apx, settings, engine, fakes,
                                                             repo, db):
    push_files(repo, {".gitignore": "node_modules/\n", "package-lock.json": "{}"})
    settings.npm_bin = str(fakes.bin / "no-such-npm")
    await new_cr(client)
    await Worker(settings, engine).run_once()
    assert (await cr_row(db))["status"] == "review"
    assert f".: could not run {settings.npm_bin}" in fakes.calls("gh")[0]["body"]


async def test_install_problems_are_redacted(client, apx, worker, fakes, repo, db):
    token = "ghp_" + "Q" * 36
    push_files(repo, {".gitignore": "node_modules/\n", "package-lock.json": "{}"})
    (fakes.bin / "npm_plan.json").write_text(json.dumps({
        "exit": 1, "stderr": f"npm ERR! 401 https://hunter:{token}@registry.example/ " + "x " * 400}))
    await new_cr(client)
    await worker.run_once()
    body = fakes.calls("gh")[0]["body"]
    assert token not in body
    line = body.split("```\n", 1)[1].split("\n```", 1)[0]
    assert line.startswith(".: npm ci failed (exit 1): npm ERR! 401 https://[redacted]@registry")
    assert len(line) <= len(".: ") + worker_module.MAX_INSTALL_PROBLEM


async def test_quoted_secret_fields_in_install_problems_are_redacted(client, apx, worker, fakes,
                                                                      repo, db, caplog):
    caplog.set_level(logging.INFO, logger="src.forge_worker")
    push_files(repo, {".gitignore": "node_modules/\n", "package-lock.json": "{}"})
    (fakes.bin / "npm_plan.json").write_text(json.dumps({
        "exit": 1, "stderr": 'npm ERR! {"token":"npm_s3cr3tvalue"}'}))
    await new_cr(client)
    await worker.run_once()
    body = fakes.calls("gh")[0]["body"]
    assert 'npm ERR! {"token":"[redacted]"}' in body
    seen = body + caplog.text + str(await worker_events(db)) + str(await cr_row(db))
    assert "npm_s3cr3tvalue" not in seen


@pytest.mark.parametrize("text,secret", [
    ('{"token":"t-1a"}', "t-1a"),
    ('{"token": "t-1b", "name": "ok"}', "t-1b"),
    ("{'password': 'p 2'}", "p 2"),
    ('{"apiKey":"k-3"}', "k-3"),
    ('{"API_KEY" : "k-4"}', "k-4"),
    ('{"client_secret":"s-5"}', "s-5"),
    ('{"Authorization":"Bearer b-6"}', "b-6"),
    ('{"credentials":"c-7"}', "c-7"),
    ('{"npmAuthToken":"a-8"}', "a-8"),
    ('{"token":"esc\\"aped-9"}', "aped-9"),
    ('{"token":12345678}', "12345678"),
    ("password: 'p-10 x'", "p-10"),
    ('apiKey: "k-11 y"', "k-11"),
    ("auth: a-12", "a-12"),
    ("Private-Key: pk-13", "pk-13"),
    ("CREDENTIAL=c-14", "c-14"),
])
def test_quoted_and_yaml_secret_fields_are_redacted(text, secret):
    from src.forge_worker.runner import redact
    out = redact(f"npm ERR! {text} done")
    assert secret not in out, out
    assert out.startswith("npm ERR! ") and out.endswith(" done")


def test_other_fields_are_kept():
    from src.forge_worker.runner import redact
    text = 'npm ERR! {"name":"left-pad","version":"1.3.0","code":"E404"}'
    assert redact(text) == text


@pytest.mark.parametrize("text", [
    "Author: Hunter",
    "monkey: banana",
    "Keyboard: us",
    "turkey=roast",
    '{"authority":"x.example"}',
    "Authored-by: someone",
    "tokenizer: bpe",
    "AUTHOR=Hunter",
    "keywords: a",
    "Co-authored-by: someone",
    "--author=Hunter",
])
def test_harmless_names_that_contain_a_secret_word_are_kept(text):
    from src.forge_worker.runner import redact
    assert redact(f"log: {text} end") == f"log: {text} end"


@pytest.mark.parametrize("text,secret", [
    ("api_key=v-1", "v-1"),
    ("x-api-key: v-2", "v-2"),
    ("access_token=v-3", "v-3"),
    ("APIToken: v-4", "v-4"),
    ("DB_PASSWORD=v-5", "v-5"),
    ("authtoken=v-6", "v-6"),
    ("githubtoken: v-7", "v-7"),
    ("myapikey=v-8", "v-8"),
    ("key: v-9", "v-9"),
    ("secretKey=v-10", "v-10"),
    ("password1: v-11", "v-11"),
    ("_authToken=v-12", "v-12"),
    ('{"refreshToken":"v-13"}', "v-13"),
    # All-lowercase or plural names, where the secret word has no clear start or end
    ("secretkey=v-14", "v-14"),
    ("privatekey: v-15", "v-15"),
    ("ACCESSKEY=v-16", "v-16"),
    ("api_keys=v-17", "v-17"),
    ("oauth=v-18", "v-18"),
    ("dbpwd=v-19", "v-19"),
    ("dbpassword2=v-20", "v-20"),
    ("proxyauthorization: v-21", "v-21"),
    # A harmless word next to a secret one
    ("author_token=v-22", "v-22"),
    ("keyboard_secret=v-23", "v-23"),
    ("monkey_key=v-24", "v-24"),
    ("commonkey=v-25", "v-25"),
    ("author_pass=v-26", "v-26"),
    ("authority-code: v-27", "v-27"),
    # Names that only start like a harmless word
    ("apiKeyWordpress=v-28", "v-28"),
    ("keyBoardApi=v-29", "v-29"),
    ("authOracle=v-30", "v-30"),
    ("--auth-token=v-31", "v-31"),
])
def test_secret_words_as_parts_of_a_name_are_redacted(text, secret):
    from src.forge_worker.runner import redact
    out = redact(f"log: {text} end")
    assert secret not in out, out


@pytest.mark.parametrize("text,expected", [
    ("password: my long phrase", "password: [redacted]"),
    ("DB_PASSWORD: one, two} three", "DB_PASSWORD: [redacted]"),
    ("passphrase: one two", "passphrase: [redacted]"),
    ("Authorization: Digest username=\"u\", response=\"r\"", "Authorization: [redacted]"),
    ("Proxy-Authorization: Custom one two", "Proxy-Authorization: [redacted]"),
    ("password: \"unclosed one two", "password: [redacted]"),
    ("password: 'a' and more", "password: [redacted] and more"),
    ("password: 'a'b c", "password: [redacted]"),
    ("password: ghp_" + "Q" * 36 + " and more", "password: [redacted]"),
    ("password: one two\r\nnext line", "password: [redacted]\r\nnext line"),
    ("passphrase=one", "passphrase=[redacted]"),
    # One word is enough after =, where other fields often follow
    ("password=one user=bob", "password=[redacted] user=bob"),
    # A field inside a URL's password or inside another field's value: the outer one is hidden whole
    ("https://me:one-password:two@example.test/repo", "https://[redacted]@example.test/repo"),
    ('{"token": "one two password: three", "a": 1}', '{"token": "[redacted]", "a": 1}'),
    ('api_key="one two password: three" next', "api_key=[redacted] next"),
    ("password: one token=\"two\" three", "password: [redacted]"),
    # A quoted name, and JSON values after which other fields follow
    ('"passphrase": one two', '"passphrase": "[redacted]"'),
    ("{'password': one two} end", "{'password': \"[redacted]\""),
    ('{"password": null, "a": 1}', '{"password": "[redacted]", "a": 1}'),
    ('{"password": "one two", "a": 1}', '{"password": "[redacted]", "a": 1}'),
    ('bad key: "password": "one two" next', 'bad key: [redacted]: "[redacted]" next'),
    # A carriage return alone does not end a value
    ('password="one\rtwo" next', "password=[redacted] next"),
    ('password: "one\rtwo" next', "password: [redacted] next"),
    ("password: one\rtwo\nnext", "password: [redacted]\nnext"),
])
def test_values_with_spaces_are_redacted_whole(text, expected):
    from src.forge_worker.runner import redact
    once = redact(f"log: {text}")
    assert once == f"log: {expected}"
    # Text can be redacted twice: that may hide more of the line, but never adds or breaks anything
    assert once.startswith(redact(once))


@pytest.mark.parametrize("command,expected", [
    ("run password: one two", "run password: [redacted]"),
    ("curl -H 'Authorization: Digest one two' https://x.test",
     "curl -H 'Authorization: [redacted]' https://x.test"),
])
def test_values_with_spaces_in_refused_commands_are_redacted_whole(command, expected):
    from src.forge_worker.runner import redact_command
    assert redact_command(f"Bash({command})") == f"Bash({expected})"


@pytest.mark.parametrize("text", ["key-" * 800, "password" * 400, "password:" * 400,
                                  "password: '" * 300, "token=\"" * 500, "\"token\": '" * 301,
                                  "\"password\": '" * 301, "password: \r" * 400,
                                  "token='" + "\\" * 3000])
def test_long_names_are_scrubbed_quickly(text):
    from src.forge_worker.runner import scrub
    start = time.perf_counter()
    scrub(text)  # key- took over 10 seconds when tried at every - in the name
    assert time.perf_counter() - start < 2


def test_output_is_scrubbed_before_it_is_cut():
    # The secret's name sits more than 1000 characters from the end: a cut first would keep
    # the value and lose the name that marks it
    from src.forge_worker.runner import ClaudeRun, CommandResult
    err = '{"token":"' + "v" * 30 + "-tail " + "w " * 600 + '"}'
    assert "-tail" not in CommandResult(1, "", err).message()
    assert "-tail" not in ClaudeRun(stderr=err).summary


async def test_a_long_summary_keeps_its_start_in_the_pr_body(client, apx, worker, fakes, repo):
    # A cut that kept the end made PR bodies start mid-word: "tart` now runs", "y` was refused"
    text = ("`npm start` now runs the server and `npm run dev` the client. " + "More detail. " * 120
            + "The very end.")
    fakes.claude(lines=[assistant(1), result(text=text)])
    await new_cr(client)
    await worker.run_once()
    body = fakes.calls("gh")[0]["body"]
    section = body.split("## What Claude Code did\n\n")[1].split("\n\n")[0]
    assert section.startswith("`npm start` now runs the server and `npm run dev` the client.")
    assert section.endswith("…") and "The very end." not in section and len(section) <= 1001


def test_summary_is_whole_when_short_and_cut_at_a_word_when_long():
    from src.forge_worker.runner import ClaudeRun
    assert ClaudeRun(result={"result": "  `start` now runs.\n"}).summary == "`start` now runs."
    exact = "w." * 500  # no long unbroken run: that would be redacted as an opaque token
    assert ClaudeRun(result={"result": exact}).summary == exact
    long = ("word " * 300).strip()
    summary = ClaudeRun(result={"result": long}).summary
    assert summary.startswith("word word") and summary.endswith("word…") and len(summary) <= 1001


def test_summary_without_a_space_is_still_cut_to_the_limit():
    from src.forge_worker.runner import ClaudeRun
    assert ClaudeRun(result={"result": "x." * 2500}).summary == "x." * 500 + "…"


def test_error_output_summary_keeps_its_end():
    from src.forge_worker.runner import ClaudeRun
    err = "start of the log " + "noise " * 400 + "the actual error"
    summary = ClaudeRun(stderr=err).summary
    assert summary.startswith("…") and summary.endswith("the actual error")
    assert not summary[1:].startswith("oise") and len(summary) <= 1001


def test_summary_is_still_scrubbed_before_it_is_cut():
    from src.forge_worker.runner import ClaudeRun
    text = "x " * 495 + 'then {"token":"s3cr3t-value-9"}'
    assert "s3cr3t" not in ClaudeRun(result={"result": text}).summary


def test_no_install_section_without_problems():
    assert Worker.install_section([]) == ""


async def test_files_npm_ci_leaves_behind_fail_the_request(client, apx, worker, fakes, repo, db):
    push_files(repo, {".gitignore": "node_modules/\n", "web/package-lock.json": "{}"})
    (fakes.bin / "npm_plan.json").write_text(json.dumps({"litter": True}))
    await new_cr(client)
    await worker.run_once()
    await failed_with(db, "npm ci left files git does not ignore (web/generated.js)")
    assert fakes.calls() == []


async def test_cancelling_stops_npm_ci(client, apx, settings, engine, fakes, repo, db):
    push_files(repo, {".gitignore": "node_modules/\n", "package-lock.json": "{}",
                      "web/package-lock.json": "{}"})
    (fakes.bin / "npm_plan.json").write_text(json.dumps({"sleep": 120}))
    settings.status_check_seconds = 0.1
    await new_cr(client)
    job = asyncio.create_task(Worker(settings, engine).run_once())
    for _ in range(400):
        if (fakes.bin / "npm_child.pid").exists():
            break
        await asyncio.sleep(0.025)
    started = time.monotonic()
    assert (await client.post(f"{URL}/APX-1/cancel")).status_code == 200
    await job
    assert time.monotonic() - started < 30
    assert (await cr_row(db))["status"] == "cancelled"
    assert len(fakes.calls("npm")) == 1  # web was never started
    assert fakes.calls() == []  # nor was Claude
    assert not process_alive(int((fakes.bin / "npm_child.pid").read_text()))
    events = await worker_events(db)
    assert events[-1]["kind"] == "forge.job_discarded"


async def test_npm_ci_is_not_started_for_a_request_cancelled_meanwhile(client, apx, worker, fakes,
                                                                       repo, monkeypatch, db):
    push_files(repo, {".gitignore": "node_modules/\n", "package-lock.json": "{}"})
    real_prepare = worker.prepare_worktree

    async def prepare_then_cancel(job):
        problem = await real_prepare(job)
        assert (await client.post(f"{URL}/APX-1/cancel")).status_code == 200
        return problem
    monkeypatch.setattr(worker, "prepare_worktree", prepare_then_cancel)
    await new_cr(client)
    await worker.run_once()
    assert (await cr_row(db))["status"] == "cancelled"
    assert fakes.calls("npm") == [] and fakes.calls() == []


def test_npms_own_folder_comes_first_on_its_path(monkeypatch):
    from src.forge_worker.runner import child_env
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    assert child_env("/opt/node/bin")["PATH"] == "/opt/node/bin:/usr/bin:/bin"
    assert child_env()["PATH"] == "/usr/bin:/bin"


def test_npm_folders_skip_node_modules_git_and_symlinks(tmp_path):
    for name in ("package-lock.json", "node_modules/x/package-lock.json", ".git/package-lock.json",
                 "done/package-lock.json", "done/node_modules/.keep", "outside/package-lock.json"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("{}")
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "package-lock.json").write_text("{}")
    (wt / "link").symlink_to(tmp_path / "outside")
    assert Worker.npm_folders(wt) == [wt]
    # tmp_path and done already have node_modules
    assert Worker.npm_folders(tmp_path) == [tmp_path / "outside", tmp_path / "wt"]


def test_origins_default_branch_is_read_from_ls_remote():
    out = "ref: refs/heads/feature/x\tHEAD\n0123abcd\tHEAD\n"
    assert worker_module.REMOTE_HEAD.search(out).group(1) == "feature/x"
    assert worker_module.REMOTE_HEAD.search("0123abcd\tHEAD\n") is None


async def test_unexpected_error_still_ends_the_job(client, apx, worker, db, monkeypatch):
    def broken(*args):
        raise RuntimeError("boom")
    monkeypatch.setattr(worker, "prompt", broken)
    await new_cr(client)
    await worker.run_once()
    await failed_with(db, "RuntimeError: boom")


async def test_a_database_error_leaves_what_was_saved_out_of_the_reason_and_the_log(
        client, apx, worker, db, monkeypatch, caplog):
    said = "My own words"  # not in the statement's line, which a traceback shows

    async def refused(*args, **kwargs):
        async with worker.engine.begin() as connection:
            await connection.execute(insert(Idea).values(id=uuid.uuid4(), raw_description=said))
    monkeypatch.setattr(worker, "log_model_run", refused)
    await new_cr(client)
    await worker.run_once()
    row = await failed_with(db, "NotNullViolationError", 'null value in column "title"')
    assert said not in row["error"]
    assert "NotNullViolationError" in caplog.text and said not in caplog.text


async def test_a_failed_request_queued_again_starts_from_scratch(client, apx, worker, fakes,
                                                                 repo, settings, db):
    fakes.claude(write={})
    await new_cr(client)
    await worker.run_once()
    worktree = settings.worktree_root / "APX-1"
    first_head = git("rev-parse", "HEAD", cwd=worktree)
    (repo["seed"] / "new.txt").write_text("new")  # origin moves on meanwhile
    git("add", ".", cwd=repo["seed"])
    git("commit", "-q", "-m", "second", cwd=repo["seed"])
    git("push", "-q", "origin", "HEAD:main", cwd=repo["seed"])
    res = await client.patch(f"{URL}/APX-1", json={"status": "queued"})
    assert res.status_code == 200 and res.json()["error"] is None
    fakes.claude()
    await worker.run_once()
    row = await cr_row(db)
    assert (row["status"], row["error"], row["pr_number"]) == ("review", None, 7)
    assert git("rev-parse", "--abbrev-ref", "HEAD", cwd=worktree) == "forge/APX-1"
    base = git("rev-parse", "HEAD~1", cwd=worktree)  # under the worker's own commit
    assert base != first_head and base == git("rev-parse", "HEAD", cwd=repo["seed"])


async def requeue(client):
    res = await client.patch(f"{URL}/APX-1", json={"status": "queued"})
    assert res.status_code == 200, res.text


async def test_a_retry_leaves_uncommitted_work_alone(client, apx, worker, fakes, settings, db):
    fakes.claude(write={})
    await new_cr(client)
    await worker.run_once()
    worktree = settings.worktree_root / "APX-1"
    (worktree / "half-done.txt").write_text("left over")
    await requeue(client)
    await worker.run_once()
    await failed_with(db, "has uncommitted changes", "left as it is")
    assert (worktree / "half-done.txt").read_text() == "left over"
    assert len(fakes.calls()) == 1


async def test_a_retry_keeps_commits_the_earlier_attempt_made(client, apx, worker, fakes,
                                                              settings, db):
    fakes.claude(write={})
    await new_cr(client)
    await worker.run_once()
    worktree = settings.worktree_root / "APX-1"
    (worktree / "half-done.txt").write_text("committed work")
    git("add", ".", cwd=worktree)
    git("commit", "-q", "-m", "half done", cwd=worktree)
    await requeue(client)
    await worker.run_once()
    await failed_with(db, "forge/APX-1 has 1 commit(s) not on origin/main", "left as it is")
    assert git("log", "-1", "--format=%s", cwd=worktree) == "half done"


async def test_a_retry_checks_a_branch_without_its_worktree_against_the_base(
        client, apx, worker, fakes, repo, settings, db):
    fakes.claude(write={})
    await new_cr(client)
    await worker.run_once()
    worktree = settings.worktree_root / "APX-1"
    (worktree / "pushed.txt").write_text("pushed, but no PR")
    git("add", ".", cwd=worktree)
    git("commit", "-q", "-m", "pushed work", cwd=worktree)
    # Pushed with -u: its upstream holds the tip, origin/main does not
    git("push", "-q", "-u", "origin", "forge/APX-1", cwd=worktree)
    git("worktree", "remove", str(worktree), cwd=repo["local"])
    await requeue(client)
    await worker.run_once()
    await failed_with(db, "forge/APX-1 has 1 commit(s) not on origin/main",
                      "branch was left as it is")
    assert git("log", "-1", "--format=%s", "forge/APX-1", cwd=repo["local"]) == "pushed work"
    assert len(fakes.calls()) == 1  # only the first attempt ran Claude


async def test_a_retry_cleans_up_a_branch_without_its_worktree_when_it_has_no_work(
        client, apx, worker, fakes, repo, settings, db):
    fakes.claude(write={})
    await new_cr(client)
    await worker.run_once()
    git("worktree", "remove", str(settings.worktree_root / "APX-1"), cwd=repo["local"])
    await requeue(client)
    fakes.claude()
    await worker.run_once()
    assert (await cr_row(db))["status"] == "review"


async def test_a_branch_the_worker_did_not_make_is_explained(client, apx, worker, fakes, repo, db):
    git("branch", "forge/APX-1", cwd=repo["local"])  # e.g. left by an older worker
    await new_cr(client)
    await worker.run_once()
    await failed_with(db, "branch forge/APX-1 already exists and the worker did not make it")
    assert fakes.calls() == []


async def test_a_retry_leaves_a_worktree_on_another_branch_alone(client, apx, worker, fakes,
                                                                 settings, db):
    fakes.claude(write={})
    await new_cr(client)
    await worker.run_once()
    worktree = settings.worktree_root / "APX-1"
    git("switch", "-q", "-c", "someone-elses", cwd=worktree)
    await requeue(client)
    await worker.run_once()
    await failed_with(db, "is on branch someone-elses, not forge/APX-1")
    assert git("rev-parse", "--abbrev-ref", "HEAD", cwd=worktree) == "someone-elses"


async def test_a_retry_never_removes_a_worktree_the_worker_did_not_make(client, apx, worker, fakes,
                                                                        repo, settings, db):
    # Someone else's worktree sits where the worker wanted to put APX-1's
    worktree = settings.worktree_root / "APX-1"
    git("worktree", "add", "-q", "-b", "forge/APX-1", str(worktree), cwd=repo["local"])
    (worktree / "theirs.txt").write_text("not the worker's")
    await new_cr(client)
    await worker.run_once()
    await failed_with(db, "already exists and the worker did not make it")
    await requeue(client)
    await worker.run_once()  # the planned path is recorded on the request, but is no proof
    await failed_with(db, "already exists and the worker did not make it")
    assert (worktree / "theirs.txt").read_text() == "not the worker's"
    assert fakes.calls() == []


async def test_retry_after_a_pr_was_opened_is_refused(client, apx, worker, fakes, db):
    fakes.claude(write={})
    await new_cr(client)
    await worker.run_once()  # fails
    await db.execute("update change_requests set pr_url = $1, pr_number = 7", PR[0]["url"])
    for _ in range(2):  # and every later retry is refused too
        await requeue(client)
        await worker.run_once()
        row = await failed_with(db, "an earlier attempt opened", PR[0]["url"])
        assert (row["pr_url"], row["pr_number"]) == (PR[0]["url"], 7)
    assert len(fakes.calls()) == 1


async def test_local_path_may_start_with_a_tilde(client, worker, repo, tmp_path, monkeypatch, db):
    monkeypatch.setenv("HOME", str(tmp_path))
    res = await client.post("/api/projects", json={"name": "x", "type": "saas", "key": "APX",
                                                   "local_path": "~/local"})
    assert res.status_code == 201
    await new_cr(client)
    await worker.run_once()
    assert (await cr_row(db))["status"] == "review"


@pytest.mark.parametrize("content", ["{not json", "[]", '{"permissions": {"allow": []}}',
                                     '{"permissions": "all"}'])
async def test_a_rules_file_claude_would_ignore_stops_the_build(client, apx, worker, fakes,
                                                                 settings, db, content):
    settings.rules_file.write_text(content)
    await new_cr(client)
    await worker.run_once()
    await failed_with(db, "rules file", "Claude will not run without")
    assert fakes.calls() == []


async def test_a_symlinked_claude_md_is_refused(client, apx, worker, fakes, repo, tmp_path, db):
    secret = tmp_path / "outside.txt"
    secret.write_text("outside the worktree")
    (repo["seed"] / "CLAUDE.md").unlink()
    (repo["seed"] / "CLAUDE.md").symlink_to(secret)
    git("add", ".", cwd=repo["seed"])
    git("commit", "-q", "-m", "link", cwd=repo["seed"])
    git("push", "-q", "origin", "HEAD:main", cwd=repo["seed"])
    await new_cr(client)
    await worker.run_once()
    await failed_with(db, "CLAUDE.md is a symlink")
    assert fakes.calls() == []


def test_only_the_start_of_a_long_claude_md_is_read(tmp_path, monkeypatch):
    monkeypatch.setattr(worker_module, "MAX_CLAUDE_MD_LENGTH", 100)
    (tmp_path / "CLAUDE.md").write_text("x" * 150)
    assert Worker.read_claude_md(tmp_path) == ("x" * 100, None)
    assert Worker.read_claude_md(tmp_path / "missing") == ("(this project has no CLAUDE.md)", None)
    (tmp_path / "sub" / "CLAUDE.md").mkdir(parents=True)
    assert Worker.read_claude_md(tmp_path / "sub")[1] == "the project's CLAUDE.md is not a regular file"


async def test_claude_runs_with_the_rules_that_were_checked(client, apx, worker, fakes, settings,
                                                            monkeypatch):
    settings.rules_file.write_text(json.dumps({
        "permissions": {"allow": ["Bash(npm test)"], "deny": ["Bash(git push:*)", "Read(.env)"]},
        "env": {"X": "1"}}))
    checked = json.loads(settings.rules_file.read_text())
    real_prepare = worker.prepare_worktree

    async def prepare_then_break_the_rules(job):
        problem = await real_prepare(job)
        settings.rules_file.write_text("{not json")  # changed after the check
        return problem
    monkeypatch.setattr(worker, "prepare_worktree", prepare_then_break_the_rules)
    await new_cr(client)
    await worker.run_once()
    (call,) = fakes.calls()
    # What was checked, plus the worker-only denials not already there
    assert json.loads(call["settings_text"]) == {
        "permissions": {"allow": ["Bash(npm test)"],
                        "deny": ["Bash(git push:*)", "Read(.env)", "Bash(git commit:*)",
                                 "Bash(gh pr:*)"]},
        "env": {"X": "1"}}
    # Beside the original: rule paths starting with one / are relative to the file's folder
    assert Path(call["settings"]).parent == settings.rules_file.parent
    assert not Path(call["settings"]).exists()


async def test_cancelled_before_claude_starts(client, apx, worker, fakes, monkeypatch, db):
    real_prepare = worker.prepare_worktree

    async def prepare_then_cancel(job):
        problem = await real_prepare(job)
        assert (await client.post(f"{URL}/APX-1/cancel")).status_code == 200
        return problem
    monkeypatch.setattr(worker, "prepare_worktree", prepare_then_cancel)
    await new_cr(client)
    await worker.run_once()
    assert fakes.calls() == []
    assert (await cr_row(db))["status"] == "cancelled"
    assert (await worker_events(db))[-1]["kind"] == "forge.job_discarded"


async def test_background_children_do_not_hold_the_build_open(client, apx, settings, engine,
                                                             fakes, db):
    # Claude starts a long-running server that keeps its output pipes open, then exits
    fakes.claude(child=True)
    await new_cr(client)
    started = time.monotonic()
    await Worker(settings, engine).run_once()
    assert time.monotonic() - started < 30
    assert (await cr_row(db))["status"] == "review"
    assert not process_alive(int((fakes.bin / "child.pid").read_text()))


async def test_api_cannot_start_a_build(client, apx, db):
    cr = await new_cr(client)
    res = await client.patch(f"{URL}/{cr['id']}", json={"status": "building"})
    assert res.status_code == 409 and "Forge worker" in res.json()["detail"]
    assert (await cr_row(db))["status"] == "queued"


async def test_api_cannot_send_a_reviewed_request_back_to_building(client, apx, worker, db):
    await new_cr(client)
    await worker.run_once()
    assert (await cr_row(db))["status"] == "review"
    res = await client.patch(f"{URL}/APX-1", json={"status": "building"})
    assert res.status_code == 409, res.text
    assert (await cr_row(db))["status"] == "review"


# ── Changes made while it builds ──────────────────────────────────

async def wait_for_claude(fakes):
    for _ in range(400):
        if fakes.calls():
            return
        await asyncio.sleep(0.025)
    raise TimeoutError("Claude was never started")


async def test_cancelled_while_building_stays_cancelled(client, apx, worker, fakes, db):
    fakes.claude(lines=[result()], sleep=1)
    await new_cr(client)
    job = asyncio.create_task(worker.run_once())
    await wait_for_claude(fakes)
    assert (await client.post(f"{URL}/APX-1/cancel")).status_code == 200
    await job
    row = await cr_row(db)
    assert (row["status"], row["pr_url"]) == ("cancelled", None)
    assert (await worker_events(db))[-1]["kind"] == "forge.job_discarded"


async def test_cancelling_stops_claude(client, apx, settings, engine, fakes, db):
    settings.status_check_seconds = 0.1
    fakes.claude(lines=[assistant(1)], sleep=120, child=True)
    await new_cr(client)
    job = asyncio.create_task(Worker(settings, engine).run_once())
    await wait_for_claude(fakes)
    started = time.monotonic()
    assert (await client.post(f"{URL}/APX-1/cancel")).status_code == 200
    await job
    assert time.monotonic() - started < 30
    assert (await cr_row(db))["status"] == "cancelled"
    finished = [e for e in await worker_events(db) if e["kind"] == "forge.claude_finished"]
    assert finished[0]["payload"]["stopped_because"] == "cancelled"
    for _ in range(100):
        if (fakes.bin / "child.pid").exists():
            break
        await asyncio.sleep(0.02)
    assert not process_alive(int((fakes.bin / "child.pid").read_text()))


async def test_builds_left_unfinished_are_failed_on_start(client, apx, worker, fakes, db):
    left = await new_cr(client, text="was building when the power went")
    await db.execute("update change_requests set status = 'building', branch = 'forge/APX-1' "
                     "where id = $1::uuid", left["id"])
    # Its branch edited by hand: still the worker's, since only the worker sets building
    edited = await new_cr(client, text="branch changed while building")
    await db.execute("update change_requests set status = 'building', branch = null "
                     "where id = $1::uuid", edited["id"])
    reviewed = await new_cr(client, text="already in review")
    await db.execute("update change_requests set status = 'review' where id = $1::uuid",
                     reviewed["id"])
    assert await worker.run_once() is False  # nothing queued
    for key in ("APX-1", "APX-2"):
        await failed_with(db, "stopped during the build or could not record its outcome", key=key)
    assert (await cr_row(db, "APX-3"))["status"] == "review"
    await db.execute("update change_requests set status = 'building' where key = 'APX-1'")
    await worker.run_once()
    assert (await cr_row(db))["status"] == "building"  # only once, at start


class DatabaseAway(Exception):
    pass


@pytest.mark.parametrize("cancelled_meanwhile", [False, True])
async def test_an_outcome_that_could_not_be_recorded_is_recovered_on_the_next_poll(
        client, apx, worker, fakes, db, monkeypatch, cancelled_meanwhile):
    async def database_away(*args, **kwargs):
        raise DatabaseAway("could not connect")
    monkeypatch.setattr(worker, "finish", database_away)
    await new_cr(client, text="first")
    with pytest.raises(DatabaseAway):  # finish() and its fallback both failed
        await worker.run_once()
    assert (await cr_row(db))["status"] == "building"
    assert worker.recovered is False
    monkeypatch.undo()
    if cancelled_meanwhile:
        assert (await client.post(f"{URL}/APX-1/cancel")).status_code == 200
    await new_cr(client, text="second")
    assert await worker.run_once() is True
    if cancelled_meanwhile:
        assert (await cr_row(db))["status"] == "cancelled"  # the API's change is kept
    else:
        row = await cr_row(db)
        assert row["status"] == "failed" and "could not record its outcome" in row["error"]
    assert (await cr_row(db, "APX-2"))["status"] == "review"  # recovered before this claim
    assert worker.recovered is True


async def test_stopping_the_worker_fails_the_job_and_frees_the_lock(client, apx, worker, fakes, db):
    fakes.claude(lines=[], sleep=120, child=True)
    await new_cr(client)
    job = asyncio.create_task(worker.run_once())
    await wait_for_claude(fakes)
    for _ in range(200):
        if (fakes.bin / "child.pid").exists():
            break
        await asyncio.sleep(0.025)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    await failed_with(db, "stopped during the build")
    assert not process_alive(int((fakes.bin / "child.pid").read_text()))
    assert await db.fetchval("select count(*) from pg_locks where locktype = 'advisory'") == 0


# ── One at a time ─────────────────────────────────────────────────

async def test_waits_while_another_worker_holds_the_lock(client, apx, worker, fakes, db):
    await new_cr(client)
    await db.execute("select pg_advisory_lock($1)", LOCK_KEY)
    try:
        assert await worker.run_once() is False
        assert (await cr_row(db))["status"] == "queued" and fakes.calls() == []
    finally:
        await db.execute("select pg_advisory_unlock($1)", LOCK_KEY)
    assert await worker.run_once() is True


async def test_two_workers_never_build_at_once(client, apx, settings, engine, fakes, db):
    fakes.claude(lines=[assistant(1), result()], sleep=1)
    await new_cr(client, text="one")
    await new_cr(client, text="two")
    first, second = Worker(settings, engine), Worker(settings, engine)
    outcomes = await asyncio.gather(first.run_once(), second.run_once())
    assert sorted(outcomes) == [False, True]
    assert len(fakes.calls()) == 1
    statuses = sorted([(await cr_row(db, k))["status"] for k in ("APX-1", "APX-2")])
    assert statuses == ["queued", "review"]


async def test_claim_skips_a_request_someone_else_has_locked(client, apx, worker, db):
    await new_cr(client, text="one")
    await new_cr(client, text="two")
    async with db.transaction():
        await db.execute("select 1 from change_requests where key = 'APX-1' for update")
        job = await worker.claim()
        assert job.key == "APX-2"
    assert (await cr_row(db, "APX-1"))["status"] == "queued"


async def test_claim_waits_while_apex_is_paused(client, apx, worker, db, caplog):
    await new_cr(client, text="one")
    assert (await client.post("/api/control/pause")).status_code == 200
    caplog.set_level("INFO")
    assert await worker.claim() is None
    assert await worker.claim() is None
    assert (await cr_row(db))["status"] == "queued"
    assert caplog.text.count("APEX is paused") == 1
    assert (await client.post("/api/control/resume")).status_code == 200
    job = await worker.claim()
    assert job.key == "APX-1" and "APEX resumed" in caplog.text


async def test_claim_makes_the_pause_row_to_hold_it(client, apx, worker, db):
    await db.execute("delete from control_state")
    await new_cr(client, text="one")
    assert (await worker.claim()).key == "APX-1"
    assert await db.fetchval("select paused from control_state where id = 1") is False


async def test_run_forever_keeps_going_after_a_poll_error(worker, monkeypatch):
    calls = []

    async def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("database away")
        if len(calls) == 3:
            raise asyncio.CancelledError
        return False
    monkeypatch.setattr(worker, "run_once", flaky)
    with pytest.raises(asyncio.CancelledError):
        await worker.run_forever()
    assert len(calls) == 3


# ── Settings ──────────────────────────────────────────────────────

def test_settings_come_only_from_forge_variables(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("FORGE_DATABASE_URL=postgresql://from-dotenv/x\n")
    monkeypatch.delenv("FORGE_DATABASE_URL", raising=False)
    with pytest.raises(ValidationError):
        WorkerSettings()  # a .env file is never read
    monkeypatch.setenv("FORGE_DATABASE_URL", "postgresql://u@h/d")
    monkeypatch.setenv("FORGE_MAX_TURNS", "12")
    s = WorkerSettings()
    assert (s.database_url, s.max_turns, s.timeout_minutes) == ("postgresql://u@h/d", 12, 45)


def test_defaults():
    s = WorkerSettings(database_url="postgresql://u@h/d")
    assert (s.max_turns, s.timeout_minutes) == (40, 45)
    assert s.rules_file == Path.home() / "repos" / ".claude" / "settings.json"
    assert s.worktree_root == (Path.home() / "forge-worktrees" / "worker").resolve()


def test_worktree_root_is_made_absolute(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert WorkerSettings(database_url="x", worktree_root="trees").worktree_root == tmp_path / "trees"
    assert (WorkerSettings(database_url="x", worktree_root="~/w").worktree_root
            == tmp_path / "home" / "w")


# ── The Claude Code version ───────────────────────────────────────

@pytest.mark.parametrize("version,ok", [
    ("2.1.259 (Claude Code)", True), ("2.1.337 (Claude Code)", True), ("3.0.0", True),
    ("2.1.258 (Claude Code)", False), ("2.0.999", False), ("1.9.300", False)])
async def test_claude_version_is_checked(worker, fakes, version, ok):
    fakes.claude(version=version)
    problem = await worker.claude_problem()
    assert (problem is None) == ok, problem
    if not ok:
        assert "too old" in problem and "2.1.259" in problem


async def test_a_missing_claude_is_a_problem(settings, engine, tmp_path):
    missing = Worker(settings.model_copy(update={"claude_bin": str(tmp_path / "nope")}), engine)
    assert "could not run" in await missing.claude_problem()


async def test_a_missing_git_identity_is_a_problem(worker, tmp_path, monkeypatch):
    assert await worker.git_identity_problem() is None  # the test identity from git_identity
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "empty-xdg"))
    monkeypatch.setenv("HOME", str(tmp_path / "empty-home"))
    (tmp_path / "empty-home").mkdir()
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    problem = await worker.git_identity_problem()
    assert problem and "git has no user." in problem


async def test_an_unreadable_claude_version_is_a_problem(worker, fakes):
    fakes.claude(version="no version here")
    assert "could not read a version" in await worker.claude_problem()
    fakes.claude(version="1", exit=1)
    assert "--version failed" in await worker.claude_problem()


async def test_the_worker_refuses_to_start_with_an_old_claude(settings, fakes, monkeypatch, caplog):
    from src.forge_worker import __main__ as main_module
    fakes.claude(version="2.1.100 (Claude Code)")
    monkeypatch.setattr(main_module, "WorkerSettings", lambda: settings)

    async def never(self):
        raise AssertionError("the worker must not start")
    monkeypatch.setattr(Worker, "run_forever", never)
    assert await main_module.main() == main_module.EXIT_BAD_SETUP
    assert "2.1.100 is too old" in caplog.text


# ── The worker's own GitHub login ─────────────────────────────────

FAKE_GIT = """#!{python}
import json, os, pathlib, sys
with open(pathlib.Path(__file__).parent / "git_calls.jsonl", "a") as f:
    f.write(json.dumps({{"argv": sys.argv[1:], "gh": os.environ.get("GH_CONFIG_DIR")}}) + "\\n")
os.execvp("git", ["git", *sys.argv[1:]])
"""


async def build_and_merge(client, settings, engine, fakes, repo, db):
    """Runs one request from queued to merged; returns the GH_CONFIG_DIR each command got."""
    (fakes.bin / "git").write_text(FAKE_GIT.format(python=sys.executable))
    (fakes.bin / "git").chmod(0o755)
    push_files(repo, {".gitignore": "node_modules/\n", "package-lock.json": "{}"})
    worker = Worker(settings.model_copy(update={"git_bin": str(fakes.bin / "git")}), engine)
    _, head = await built_into_review(client, worker, settings, db)
    fakes.gh(prs=prs("MERGED", head))
    await worker.run_once()
    assert (await cr_row(db))["status"] == "merged"
    seen = {name: {c["env"].get("GH_CONFIG_DIR") for c in fakes.calls(name)}
            for name in ("claude", "npm", "gh")}
    for call in fakes.calls("git"):
        argv = call["argv"]
        limited = argv[:4] == ["-c", "core.hooksPath=/dev/null", "-c", "core.sshCommand=false"]
        seen.setdefault(f"git {argv[4] if limited else argv[0]}", set()).add(call["gh"])
        assert limited == (call["gh"] == str(settings.gh_config_dir)), argv
    return seen


async def test_only_the_workers_github_calls_get_its_own_login(client, apx, settings, engine, fakes,
                                                               repo, db, tmp_path):
    login = tmp_path / "forge-gh"
    seen = await build_and_merge(client, settings.model_copy(update={"gh_config_dir": login}),
                                 engine, fakes, repo, db)
    online = {"gh", "git fetch", "git push", "git ls-remote", "git worktree"}
    assert online | {"claude", "npm", "git commit", "git branch", "git status"} <= set(seen)
    for command, folders in seen.items():
        assert folders == {str(login) if command in online else "/dev/null/no-gh-login"}, command


async def test_a_push_hook_never_runs_with_the_own_login(client, apx, settings, engine, fakes, repo,
                                                         db, tmp_path):
    hook = repo["local"] / ".git" / "hooks" / "pre-push"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\ntouch {tmp_path / 'hook-ran'}\n")
    hook.chmod(0o755)
    own = settings.model_copy(update={"gh_config_dir": tmp_path / "forge-gh"})
    await built_into_review(client, Worker(own, engine), settings, db)
    assert not (tmp_path / "hook-ran").exists()


@pytest.mark.parametrize("own_login", [True, False])
async def test_git_never_starts_ssh_with_the_own_login(settings, engine, repo, tmp_path, own_login):
    ssh = tmp_path / "ssh"
    ssh.write_text(f"#!/bin/sh\ntouch {tmp_path / 'ssh-ran'}\nexit 1\n")
    ssh.chmod(0o755)
    git("config", "core.sshCommand", str(ssh), cwd=repo["local"])
    if own_login:
        settings = settings.model_copy(update={"gh_config_dir": tmp_path / "forge-gh"})
    result = await Worker(settings, engine).run_git("ls-remote", "ssh://git@host.invalid/a.git",
                                                    cwd=str(repo["local"]))
    assert not result.ok
    assert (tmp_path / "ssh-ran").exists() is not own_login


async def test_an_lfs_file_in_a_merge_commit_is_found(client, apx, settings, engine, fakes, db,
                                                      tmp_path):
    me = "git -c user.name=c -c user.email=c@example.com"
    fakes.claude(write={"art.psd": f"oid sha256:{'a1' * 32}\n", "side.txt": "x"},
                 run=["sh", "-ec", f"git checkout -qb side; git add side.txt; {me} commit -qm side; "
                      f"git checkout -q forge/APX-1; {me} merge -q --no-ff --no-commit side; "
                      f"git add art.psd; {me} commit -qm merge"])
    await new_cr(client)
    await Worker(settings.model_copy(update={"gh_config_dir": tmp_path / "forge-gh"}), engine).run_once()
    await failed_with(db, "Git LFS files (art.psd)")


@pytest.mark.parametrize("url", ["git@github.com:Lazerhal/apex-control.git",
                                 "ssh://git@github.com/Lazerhal/apex-control.git"])
async def test_an_ssh_remote_is_refused_with_an_own_login(client, apx, settings, engine, repo, db,
                                                          tmp_path, url):
    git("remote", "set-url", "--push", "origin", url, cwd=repo["local"])
    own = settings.model_copy(update={"gh_config_dir": tmp_path / "forge-gh"})
    await new_cr(client)
    await Worker(own, engine).run_once()
    await failed_with(db, "origin is an SSH remote")


@pytest.mark.parametrize("setting", ["pushurl", "url"])
async def test_every_url_of_the_remote_is_checked_for_ssh(client, apx, settings, engine, repo, db,
                                                          tmp_path, setting):
    here = git("remote", "get-url", "origin", cwd=repo["local"])
    git("config", "--add", "remote.origin.pushurl", here, cwd=repo["local"])
    git("config", "--add", f"remote.origin.{setting}", "github-work:Lazerhal/x.git", cwd=repo["local"])
    own = settings.model_copy(update={"gh_config_dir": tmp_path / "forge-gh"})
    await new_cr(client)
    await Worker(own, engine).run_once()
    await failed_with(db, "origin is an SSH remote")


@pytest.mark.parametrize("url,ssh", [
    ("git@github.com:a/b.git", True), ("github-work:a/b.git", True), ("SSH://host/a", True),
    ("git+ssh://host/a", True), ("https://github.com/a/b.git", False),
    ("https://me:x@github.com/a/b.git", False), ("https://host:8443/a", False),
    ("file:///srv/a:b.git", False), ("/srv/a:b.git", False), ("./a:b.git", False),
    ("https://github.com/a/b.git\nwork:a/b.git", True)])
def test_ssh_remotes_are_recognized(url, ssh):
    assert bool(worker_module.SSH_REMOTE.search(url)) is ssh


@pytest.mark.parametrize("own_login", [True, False])
async def test_lfs_files_are_not_pushed_without_their_content(client, apx, settings, engine, fakes,
                                                              db, tmp_path, own_login):
    pointer = f"version https://git-lfs.github.com/spec/v1\noid sha256:{'a1' * 32}\nsize 12\n"
    fakes.claude(write={"art.psd": pointer, "notes.txt": "plain"})
    if own_login:
        settings = settings.model_copy(update={"gh_config_dir": tmp_path / "forge-gh"})
    await new_cr(client)
    await Worker(settings, engine).run_once()
    if own_login:
        await failed_with(db, "Git LFS files (art.psd)")
    else:
        assert (await cr_row(db))["status"] == "review"
    pushed = [c for c in fakes.calls("gh") if c["argv"][:2] == ["pr", "create"]]
    assert len(pushed) == (0 if own_login else 1)


async def test_without_an_own_login_gh_keeps_its_default(client, apx, settings, engine, fakes, repo,
                                                         db, monkeypatch):
    monkeypatch.setenv("GH_CONFIG_DIR", "/from/the/service")  # not passed on, as before
    seen = await build_and_merge(client, settings, engine, fakes, repo, db)
    assert set().union(*seen.values()) == {None}


async def test_an_own_login_must_have_a_token(settings, engine, fakes, tmp_path):
    fakes.gh(exit=1, err="no oauth token found")
    assert await Worker(settings, engine).github_login_problem() is None  # no own login: not asked
    assert fakes.calls("gh") == []
    worker = Worker(settings.model_copy(update={"gh_config_dir": tmp_path / "forge-gh"}), engine)
    assert "no gh login in" in await worker.github_login_problem()
    fakes.gh()
    assert await worker.github_login_problem() is None
    assert fakes.calls("gh")[-1]["env"]["GH_CONFIG_DIR"] == str(tmp_path / "forge-gh")


@pytest.mark.parametrize("value,expected", [
    ("", None), ("  ", None), ("~/forge-gh", (Path.home() / "forge-gh").resolve())])
def test_gh_config_dir_setting(monkeypatch, value, expected):
    monkeypatch.setenv("FORGE_GH_CONFIG_DIR", value)
    assert WorkerSettings(database_url=DATABASE_URL).gh_config_dir == expected


def test_worker_imports_without_the_apps_settings(tmp_path):
    # Only PATH: no DATABASE_URL, no JWT secret. Importing the app's session module would fail.
    code = ("import sys, src.forge_worker.worker, src.forge_worker.__main__; "
            "assert 'src.db.session' not in sys.modules and 'src.config' not in sys.modules")
    done = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, capture_output=True, text=True,
                          env={"PATH": os.environ["PATH"], "PYTHONPATH": str(ROOT)})
    assert done.returncode == 0, done.stderr
    assert worker_module.SOURCE == "forge_worker"


# ── PRs in review: merged or closed on GitHub ─────────────────────

async def built_into_review(client, worker, settings, db, key="APX-1"):
    """A request the worker built into review; returns its worktree and the PR's head commit."""
    await new_cr(client)
    await worker.run_once()
    assert (await cr_row(db, key))["status"] == "review"
    worktree = settings.worktree_root / key
    return worktree, git("rev-parse", "HEAD", cwd=worktree)


def owner_record(settings, key="APX-1"):
    return settings.worktree_root / ".owners" / f"{key}.json"


def pr_checks(fakes):
    return [c for c in fakes.calls("gh") if c["argv"][:2] == ["api", "graphql"]]


def prs(state, head, url=PR[0]["url"]):
    return [{"url": url, "state": state, "headRefOid": head}]


@pytest.mark.parametrize("state,status", [("MERGED", "merged"), ("CLOSED", "cancelled")])
async def test_a_finished_pr_ends_the_request_and_cleans_up(client, apx, worker, fakes, repo,
                                                            settings, db, state, status):
    worktree, head = await built_into_review(client, worker, settings, db)
    fakes.gh(prs=prs(state, head))
    assert await worker.run_once() is False  # nothing queued; the PR check still ran
    row = await cr_row(db)
    assert row["status"] == status and row["finished_at"] is not None
    assert row["pr_url"] == PR[0]["url"]
    if status == "cancelled":
        assert row["error"] == "its PR was closed without being merged"
    assert not worktree.exists() and not owner_record(settings).exists()
    assert git("branch", "--list", "forge/APX-1", cwd=repo["local"]) == ""
    assert "APX-1" not in git("worktree", "list", cwd=repo["local"])
    asked = pr_checks(fakes)[-1]
    assert asked["argv"][:-1] == ["api", "graphql", "--hostname", "github.com", "-f",
                                  "owner=Lazerhal", "-f", "name=apex-control", "-f"]
    assert "{ p7: pullRequest(number: 7) { state headRefOid } }" in asked["argv"][-1]
    assert asked["cwd"] == str(repo["local"])
    kinds = [(e["kind"], e["payload"].get("to")) for e in await worker_events(db)]
    assert kinds[-3:] == [("change_request.status_changed", status),
                          ("forge.pr_merged" if state == "MERGED" else "forge.pr_closed", None),
                          ("forge.worktree_removed", None)]


async def test_an_open_pr_is_left_alone(client, apx, worker, fakes, settings, db):
    worktree, head = await built_into_review(client, worker, settings, db)
    fakes.gh(prs=prs("OPEN", head))
    await worker.run_once()
    assert (await cr_row(db))["status"] == "review" and worktree.exists()


async def test_an_approved_request_whose_pr_merged_is_merged(client, apx, worker, fakes, settings,
                                                             db):
    worktree, head = await built_into_review(client, worker, settings, db)
    await db.execute("update change_requests set status = 'approved'")
    fakes.gh(prs=prs("MERGED", head))
    await worker.run_once()
    assert (await cr_row(db))["status"] == "merged" and not worktree.exists()


async def test_cleanup_leaves_uncommitted_work_alone(client, apx, worker, fakes, repo, settings,
                                                     db):
    worktree, head = await built_into_review(client, worker, settings, db)
    (worktree / "notes.txt").write_text("not on GitHub")
    fakes.gh(prs=prs("MERGED", head))
    await worker.run_once()
    assert (await cr_row(db))["status"] == "merged"  # GitHub decides the status
    assert (worktree / "notes.txt").exists() and owner_record(settings).exists()
    assert git("branch", "--list", "forge/APX-1", cwd=repo["local"]) != ""
    skipped = (await worker_events(db))[-1]
    assert skipped["kind"] == "forge.cleanup_skipped" and "uncommitted" in skipped["payload"]["reason"]


async def test_cleanup_leaves_a_branch_that_is_not_the_prs_head_alone(client, apx, worker, fakes,
                                                                     settings, db):
    worktree, head = await built_into_review(client, worker, settings, db)
    (worktree / "more.txt").write_text("a later local commit")
    git("add", ".", cwd=worktree)
    git("commit", "-q", "-m", "local only", cwd=worktree)
    fakes.gh(prs=prs("MERGED", head))
    await worker.run_once()
    assert (await cr_row(db))["status"] == "merged"
    assert worktree.exists()
    assert "not the PR's head" in (await worker_events(db))[-1]["payload"]["reason"]


async def test_cleanup_needs_the_workers_ownership_record(client, apx, worker, fakes, settings, db):
    worktree, head = await built_into_review(client, worker, settings, db)
    owner_record(settings).unlink()
    fakes.gh(prs=prs("CLOSED", head))
    await worker.run_once()
    assert (await cr_row(db))["status"] == "cancelled" and worktree.exists()
    assert "no record of making" in (await worker_events(db))[-1]["payload"]["reason"]


async def test_cleanup_when_the_worktree_is_already_gone(client, apx, worker, fakes, repo,
                                                         settings, db):
    worktree, head = await built_into_review(client, worker, settings, db)
    git("worktree", "remove", str(worktree), cwd=repo["local"])
    fakes.gh(prs=prs("MERGED", head))
    await worker.run_once()
    assert git("branch", "--list", "forge/APX-1", cwd=repo["local"]) == ""
    assert not owner_record(settings).exists()


async def test_a_pr_check_failure_does_not_stop_building(client, apx, worker, fakes, settings, db,
                                                         caplog):
    caplog.set_level(logging.INFO, logger="src.forge_worker")
    worktree, head = await built_into_review(client, worker, settings, db)
    token = "ghp_" + "Q" * 36
    fakes.gh(prs_exit=1, prs_err=f"HTTP 502 with token {token}")
    await new_cr(client, text="second")
    assert await worker.run_once() is True  # APX-2 still built
    assert (await cr_row(db))["status"] == "review" and worktree.exists()
    assert (await cr_row(db, "APX-2"))["status"] == "review"
    assert "could not check the PRs of APX (APX-1): gh api graphql failed (exit 1)" in caplog.text
    assert token not in caplog.text


async def test_a_request_changed_meanwhile_is_not_overwritten(client, apx, worker, fakes, settings,
                                                              db, monkeypatch):
    worktree, head = await built_into_review(client, worker, settings, db)
    fakes.gh(prs=prs("MERGED", head))
    real_prs = worker.tracked_prs

    async def cancelled_meanwhile(project, urls):
        await db.execute("update change_requests set status = 'cancelled'")
        return await real_prs(project, urls)
    monkeypatch.setattr(worker, "tracked_prs", cancelled_meanwhile)
    await worker.run_once()
    assert (await cr_row(db))["status"] == "cancelled" and worktree.exists()


async def test_a_failed_cleanup_is_retried_on_later_polls(client, apx, worker, fakes, repo,
                                                          settings, db):
    worktree, head = await built_into_review(client, worker, settings, db)
    (worktree / "notes.txt").write_text("in the way")
    fakes.gh(prs=prs("MERGED", head))
    await worker.run_once()
    await worker.run_once()  # still in the way: the same reason is not reported twice
    assert (await cr_row(db))["status"] == "merged" and worktree.exists()
    kinds = [e["kind"] for e in await worker_events(db)]
    assert kinds.count("forge.cleanup_skipped") == 1
    (worktree / "notes.txt").unlink()
    await worker.run_once()
    assert not worktree.exists() and not owner_record(settings).exists()
    assert git("branch", "--list", "forge/APX-1", cwd=repo["local"]) == ""
    assert (await worker_events(db))[-1]["kind"] == "forge.worktree_removed"
    calls = len(fakes.calls("gh"))
    await worker.run_once()  # done: no record left, so nothing more to ask GitHub
    assert len(fakes.calls("gh")) == calls


async def test_a_failed_cleanup_waits_before_it_is_tried_again(client, apx, worker, fakes, settings,
                                                               db):
    settings.cleanup_retry_seconds = 600
    worktree, head = await built_into_review(client, worker, settings, db)
    (worktree / "notes.txt").write_text("in the way")
    fakes.gh(prs=prs("MERGED", head))
    await worker.run_once()
    assert (await cr_row(db))["status"] == "merged" and worktree.exists()
    (worktree / "notes.txt").unlink()
    asked = len(pr_checks(fakes))
    await worker.run_once()
    assert worktree.exists() and len(pr_checks(fakes)) == asked  # GitHub is not asked either
    assert 0 < worker.cleanup_retry_at["APX-1"] - time.monotonic() <= 600
    worker.cleanup_retry_at["APX-1"] -= 600  # the wait is over
    await worker.run_once()
    assert not worktree.exists() and not owner_record(settings).exists()
    assert worker.cleanup_retry_at == {}


async def test_a_cleanup_that_raises_waits_too(client, apx, worker, fakes, settings, db, monkeypatch):
    settings.cleanup_retry_seconds = 600
    worktree, head = await built_into_review(client, worker, settings, db)
    fakes.gh(prs=prs("MERGED", head))

    async def broken(job, pr_head):
        raise PermissionError("no access to the record")
    monkeypatch.setattr(worker, "cleanup", broken)
    await worker.sync_reviews()  # does not raise
    assert (await cr_row(db))["status"] == "merged" and "APX-1" in worker.cleanup_retry_at
    skipped = [e for e in await worker_events(db) if e["kind"] == "forge.cleanup_skipped"]
    assert [e["payload"]["reason"] for e in skipped] == [
        "cleanup failed: PermissionError: no access to the record"]


async def test_a_waiting_cleanup_does_not_hold_up_other_requests(client, apx, worker, fakes, settings,
                                                                 db):
    settings.cleanup_retry_seconds = 600
    worktree, head = await built_into_review(client, worker, settings, db)
    (worktree / "notes.txt").write_text("in the way")
    fakes.gh(prs=prs("MERGED", head), create_out="https://github.com/Lazerhal/apex-control/pull/8")
    await new_cr(client, text="second")
    await worker.run_once()
    second = settings.worktree_root / "APX-2"
    fakes.gh(prs=prs("MERGED", git("rev-parse", "HEAD", cwd=second),
                     url="https://github.com/Lazerhal/apex-control/pull/8"))
    await worker.run_once()
    assert (await cr_row(db, "APX-2"))["status"] == "merged" and not second.exists()
    assert worktree.exists()


# ── Requests that ended with no PR ────────────────────────────────

async def cancelled_before_claude(client, worker, monkeypatch, settings, db, key="APX-1"):
    """A request cancelled after its worktree was made; returns the worktree."""
    real_prepare = worker.prepare_worktree

    async def prepare_then_cancel(job):
        problem = await real_prepare(job)
        assert (await client.post(f"{URL}/{key}/cancel")).status_code == 200
        return problem
    monkeypatch.setattr(worker, "prepare_worktree", prepare_then_cancel)
    await new_cr(client)
    await worker.run_once()
    monkeypatch.setattr(worker, "prepare_worktree", real_prepare)
    row = await cr_row(db, key)
    assert (row["status"], row["pr_url"]) == ("cancelled", None)
    worktree = settings.worktree_root / key
    assert worktree.exists() and owner_record(settings, key).exists()
    return worktree


def assert_cleaned_up(settings, repo, key="APX-1"):
    assert not (settings.worktree_root / key).exists()
    assert not owner_record(settings, key).exists()
    assert git("branch", "--list", f"forge/{key}", cwd=repo["local"]) == ""
    assert key not in git("worktree", "list", cwd=repo["local"])


async def test_a_cancelled_request_is_cleaned_up(client, apx, worker, fakes, repo, settings, db,
                                                 monkeypatch):
    await cancelled_before_claude(client, worker, monkeypatch, settings, db)
    gh_calls = len(fakes.calls("gh"))
    assert await worker.run_once() is False
    assert_cleaned_up(settings, repo)
    assert len(fakes.calls("gh")) == gh_calls  # no PR, so nothing to ask GitHub
    assert (await cr_row(db))["status"] == "cancelled"
    assert (await worker_events(db))[-1]["kind"] == "forge.worktree_removed"


async def test_a_cancelled_requests_uncommitted_changes_are_discarded(client, apx, worker, fakes,
                                                                      repo, settings, db,
                                                                      monkeypatch):
    worktree = await cancelled_before_claude(client, worker, monkeypatch, settings, db)
    assert json.loads(owner_record(settings).read_text())["discard_changes"] is True
    (worktree / "half-done.txt").write_text("Claude was stopped here")  # untracked
    (worktree / "CLAUDE.md").write_text("edited")  # tracked, modified
    (worktree / "staged.txt").write_text("staged")
    git("add", "staged.txt", cwd=worktree)
    await worker.run_once()
    assert_cleaned_up(settings, repo)


async def test_a_dirty_worktree_from_an_earlier_attempt_is_kept(client, apx, worker, fakes, repo,
                                                                settings, db, monkeypatch):
    # Not stopped by the cancel (e.g. kept from a failed attempt, then cancelled while queued):
    # its uncommitted changes may be someone's to look at
    worktree = await cancelled_before_claude(client, worker, monkeypatch, settings, db)
    record = json.loads(owner_record(settings).read_text())
    del record["discard_changes"]
    owner_record(settings).write_text(json.dumps(record))
    (worktree / "CLAUDE.md").write_text("left by the failed attempt")
    await worker.run_once()
    assert (worktree / "CLAUDE.md").read_text() == "left by the failed attempt"
    assert owner_record(settings).exists()
    skipped = (await worker_events(db))[-1]
    assert skipped["kind"] == "forge.cleanup_skipped" and "uncommitted" in skipped["payload"]["reason"]
    (worktree / "CLAUDE.md").unlink()
    git("checkout", "CLAUDE.md", cwd=worktree)
    await worker.run_once()  # clean now: it goes
    assert_cleaned_up(settings, repo)


async def test_a_cancelled_retry_keeps_the_earlier_attempts_dirty_worktree(
        client, apx, worker, fakes, repo, settings, db, monkeypatch):
    # The failed attempt's dirty worktree blocks the retry, which is cancelled meanwhile: the
    # retry never made that worktree, so its changes are not the retry's to discard
    fakes.claude(lines=[assistant(1), result("error_max_turns", turns=40, is_error=True)])
    await new_cr(client)
    await worker.run_once()
    assert (await cr_row(db))["status"] == "failed"
    worktree = settings.worktree_root / "APX-1"
    (worktree / "CLAUDE.md").write_text("left by the failed attempt")
    await db.execute("update change_requests set status = 'queued'")
    real_prepare = worker.prepare_worktree

    async def prepare_then_cancel(job):
        problem = await real_prepare(job)
        assert "uncommitted changes" in problem
        assert (await client.post(f"{URL}/APX-1/cancel")).status_code == 200
        return problem
    monkeypatch.setattr(worker, "prepare_worktree", prepare_then_cancel)
    await worker.run_once()
    assert (await cr_row(db))["status"] == "cancelled"
    assert "discard_changes" not in json.loads(owner_record(settings).read_text())
    await worker.run_once()
    assert (worktree / "CLAUDE.md").read_text() == "left by the failed attempt"
    assert (await worker_events(db))[-1]["kind"] == "forge.cleanup_skipped"


async def test_a_cancelled_requests_commits_are_kept(client, apx, worker, fakes, repo, settings,
                                                     db, monkeypatch):
    worktree = await cancelled_before_claude(client, worker, monkeypatch, settings, db)
    (worktree / "work.txt").write_text("committed, never pushed")
    git("add", ".", cwd=worktree)
    git("commit", "-q", "-m", "local only", cwd=worktree)
    await worker.run_once()
    await worker.run_once()  # the same reason is reported once
    assert worktree.exists() and owner_record(settings).exists()
    skipped = [e for e in await worker_events(db) if e["kind"] == "forge.cleanup_skipped"]
    assert len(skipped) == 1
    assert "1 commit(s) not on origin/main" in skipped[0]["payload"]["reason"]


async def test_a_cancelled_requests_branch_with_commits_is_kept(client, apx, worker, fakes, repo,
                                                                settings, db, monkeypatch):
    # The worktree is gone but its branch holds a commit: the branch stays
    worktree = await cancelled_before_claude(client, worker, monkeypatch, settings, db)
    (worktree / "work.txt").write_text("committed, never pushed")
    git("add", ".", cwd=worktree)
    git("commit", "-q", "-m", "local only", cwd=worktree)
    git("worktree", "remove", str(worktree), cwd=repo["local"])
    await worker.run_once()
    assert git("branch", "--list", "forge/APX-1", cwd=repo["local"]) != ""
    assert owner_record(settings).exists()
    assert (await worker_events(db))[-1]["kind"] == "forge.cleanup_skipped"


async def test_a_rejected_request_is_cleaned_up(client, apx, worker, fakes, repo, settings, db,
                                                monkeypatch):
    await cancelled_before_claude(client, worker, monkeypatch, settings, db)
    await db.execute("update change_requests set status = 'rejected'")
    await worker.run_once()
    assert_cleaned_up(settings, repo)


async def test_a_cancelled_request_without_the_ownership_record_is_left_alone(
        client, apx, worker, fakes, repo, settings, db, monkeypatch):
    worktree = await cancelled_before_claude(client, worker, monkeypatch, settings, db)
    owner_record(settings).unlink()
    await worker.run_once()
    assert worktree.exists()
    assert git("branch", "--list", "forge/APX-1", cwd=repo["local"]) != ""


async def test_a_failed_request_keeps_its_worktree(client, apx, worker, fakes, repo, settings,
                                                   db):
    # failed may be queued again: its worktree is for the retry to clean up. Failed before any
    # commit, so only the status keeps it.
    fakes.claude(lines=[assistant(1), result("error_max_turns", turns=40, is_error=True)])
    await new_cr(client)
    await worker.run_once()
    assert (await cr_row(db))["status"] == "failed"
    assert git("rev-list", "--count", "origin/main..forge/APX-1", cwd=repo["local"]) == "0"
    await worker.run_once()
    assert (settings.worktree_root / "APX-1").exists() and owner_record(settings).exists()
    assert "discard_changes" not in json.loads(owner_record(settings).read_text())
    kinds = [e["kind"] for e in await worker_events(db)]
    assert "forge.worktree_removed" not in kinds and "forge.cleanup_skipped" not in kinds


async def test_a_failed_pr_check_does_not_stop_the_no_pr_cleanup(client, apx, worker, fakes, repo,
                                                                 settings, db, monkeypatch):
    await cancelled_before_claude(client, worker, monkeypatch, settings, db)

    async def broken():
        raise RuntimeError("PR check went wrong")
    monkeypatch.setattr(worker, "sync_reviews", broken)
    await worker.run_once()
    assert_cleaned_up(settings, repo)


async def test_cleanup_deletes_only_the_branch_commit_it_checked(client, apx, worker, fakes, repo,
                                                                 settings, db, monkeypatch):
    worktree, head = await built_into_review(client, worker, settings, db)
    git("worktree", "remove", str(worktree), cwd=repo["local"])
    base = git("rev-parse", "origin/main", cwd=repo["local"])
    real_run = worker_module.run_command

    async def moved_meanwhile(argv, *args, **kwargs):
        if argv[1:3] == ["branch", "-D"]:  # the branch moves between the check and the delete
            git("update-ref", "refs/heads/forge/APX-1", base, cwd=repo["local"])
        return await real_run(argv, *args, **kwargs)
    monkeypatch.setattr(worker_module, "run_command", moved_meanwhile)
    fakes.gh(prs=prs("MERGED", head))
    await worker.run_once()
    assert git("rev-parse", "forge/APX-1", cwd=repo["local"]) == base  # the new tip is put back
    assert owner_record(settings).exists()
    skipped = (await worker_events(db))[-1]
    assert skipped["kind"] == "forge.cleanup_skipped"
    assert "while it was being deleted; put back and kept" in skipped["payload"]["reason"]


async def test_a_failed_branch_check_is_not_taken_as_no_branch(client, apx, worker, fakes, repo,
                                                               settings, db, monkeypatch):
    from src.forge_worker.runner import CommandResult
    worktree, head = await built_into_review(client, worker, settings, db)
    git("worktree", "remove", str(worktree), cwd=repo["local"])
    real_run = worker_module.run_command

    async def check_times_out(argv, *args, **kwargs):
        if argv[1:4] == ["rev-parse", "--verify", "--quiet"]:
            return CommandResult(-1, "", "git timed out after 30s")
        return await real_run(argv, *args, **kwargs)
    monkeypatch.setattr(worker_module, "run_command", check_times_out)
    fakes.gh(prs=prs("MERGED", head))
    await worker.run_once()
    assert git("rev-parse", "forge/APX-1", cwd=repo["local"]) == head
    assert owner_record(settings).exists()  # so a later poll tries again
    assert "could not check branch" in (await worker_events(db))[-1]["payload"]["reason"]


async def test_cleanup_keeps_a_branch_checked_out_elsewhere(client, apx, worker, fakes, repo,
                                                            settings, db, tmp_path):
    worktree, head = await built_into_review(client, worker, settings, db)
    git("worktree", "remove", str(worktree), cwd=repo["local"])
    other = tmp_path / "someone-elses-checkout"
    git("worktree", "add", str(other), "forge/APX-1", cwd=repo["local"])
    fakes.gh(prs=prs("MERGED", head))
    await worker.run_once()
    assert git("rev-parse", "forge/APX-1", cwd=repo["local"]) == head
    assert git("rev-parse", "--abbrev-ref", "HEAD", cwd=other) == "forge/APX-1"
    assert owner_record(settings).exists()
    skipped = (await worker_events(db))[-1]
    assert skipped["kind"] == "forge.cleanup_skipped"
    assert "used by worktree" in skipped["payload"]["reason"]


async def test_cleanup_keeps_a_branch_a_rebase_is_using(client, apx, worker, fakes, repo, settings,
                                                        db, tmp_path):
    worktree, head = await built_into_review(client, worker, settings, db)
    git("worktree", "remove", str(worktree), cwd=repo["local"])
    other = tmp_path / "rebasing"
    git("worktree", "add", str(other), "forge/APX-1", cwd=repo["local"])
    (other / "CLAUDE.md").write_text("conflicting change\n")
    git("commit", "-q", "-am", "conflict", cwd=other)
    git("checkout", "-q", "--detach", "origin/main", cwd=other)
    (other / "CLAUDE.md").write_text("other side\n")
    git("commit", "-q", "-am", "other side", cwd=other)
    upstream = git("rev-parse", "HEAD", cwd=other)
    # A paused rebase of forge/APX-1: the worktree is detached, but the branch is in use
    with pytest.raises(subprocess.CalledProcessError):
        git("rebase", upstream, "forge/APX-1", cwd=other)
    git("update-ref", "refs/heads/forge/APX-1", head, cwd=repo["local"])  # back at the PR head
    fakes.gh(prs=prs("MERGED", head))
    await worker.run_once()
    assert git("rev-parse", "forge/APX-1", cwd=repo["local"]) == head
    assert owner_record(settings).exists()
    skipped = (await worker_events(db))[-1]
    assert skipped["kind"] == "forge.cleanup_skipped"
    assert "git branch failed" in skipped["payload"]["reason"]  # git's own guard refused


async def test_cleanup_never_deletes_through_a_symbolic_ref(client, apx, worker, fakes, repo,
                                                            settings, db, monkeypatch):
    # Cancelled with no PR, its worktree gone, and forge/APX-1 now points at main: main stays
    worktree = await cancelled_before_claude(client, worker, monkeypatch, settings, db)
    git("worktree", "remove", "--force", str(worktree), cwd=repo["local"])
    git("branch", "-D", "forge/APX-1", cwd=repo["local"])
    main = git("rev-parse", "main", cwd=repo["local"])
    git("symbolic-ref", "refs/heads/forge/APX-1", "refs/heads/main", cwd=repo["local"])
    await worker.run_once()
    assert git("rev-parse", "refs/heads/main", cwd=repo["local"]) == main
    assert git("symbolic-ref", "refs/heads/forge/APX-1", cwd=repo["local"]) == "refs/heads/main"
    skipped = (await worker_events(db))[-1]
    assert skipped["kind"] == "forge.cleanup_skipped" and "symbolic ref" in skipped["payload"]["reason"]


async def test_a_retry_keeps_the_ownership_record_when_the_branch_delete_fails(
        client, apx, worker, fakes, repo, settings, db):
    fakes.claude(lines=[assistant(1), result("error_max_turns", turns=40, is_error=True)])
    await new_cr(client)
    await worker.run_once()
    assert (await cr_row(db))["status"] == "failed"
    worktree = settings.worktree_root / "APX-1"
    (worktree / "forge-change.txt").unlink()  # what Claude left; someone looked and cleared it
    assert git("status", "--porcelain", cwd=worktree) == ""
    lock = repo["local"] / ".git" / "refs" / "heads" / "forge" / "APX-1.lock"
    lock.write_text("")  # a locked ref: git cannot delete the branch
    await db.execute("update change_requests set status = 'queued'")
    await worker.run_once()
    row = await cr_row(db)
    assert row["status"] == "failed" and "the earlier attempt's branch was left" in row["error"]
    assert not worktree.exists() and owner_record(settings).exists()
    lock.unlink()
    fakes.claude(lines=[result()])
    await db.execute("update change_requests set status = 'queued'")
    await worker.run_once()  # the record let the retry clean up and build
    assert (await cr_row(db))["status"] == "review"


async def test_a_partly_written_rules_snapshot_is_removed(worker, settings, monkeypatch):
    def full_disk(*args, **kwargs):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(worker_module.json, "dump", full_disk)
    with pytest.raises(OSError):
        worker.write_run_rules({"permissions": {"allow": [], "deny": []}})
    assert list(settings.rules_file.parent.glob(".forge-rules-*")) == []


def test_the_git_helper_ignores_the_callers_repository(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "elsewhere.git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path))
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "index"))
    assert Path(git("rev-parse", "--show-toplevel", cwd=repo["local"])) == repo["local"]


async def test_a_pr_github_does_not_have_is_left_alone(client, apx, worker, fakes, settings, db):
    worktree, head = await built_into_review(client, worker, settings, db)
    fakes.gh(prs=prs("MERGED", head, url="https://github.com/Lazerhal/apex-control/pull/99"))
    await worker.run_once()
    assert (await cr_row(db))["status"] == "review" and worktree.exists()


async def test_one_missing_pr_does_not_hide_the_others(client, apx, worker, fakes, settings, db):
    _, head = await built_into_review(client, worker, settings, db)
    other = "https://github.com/Lazerhal/apex-control/pull/8"
    fakes.gh(create_out=other)
    await new_cr(client, text="second")
    await worker.run_once()
    assert (await cr_row(db, "APX-2"))["pr_url"] == other
    fakes.gh(prs=prs("MERGED", head))  # no 8
    await worker.run_once()
    assert (await cr_row(db))["status"] == "merged"
    assert (await cr_row(db, "APX-2"))["status"] == "review"


async def test_prs_are_asked_for_in_batches(worker, fakes, repo):
    from types import SimpleNamespace
    urls = [f"https://github.com/Lazerhal/apex-control/pull/{n}" for n in range(1, 121)]
    fakes.gh(prs=[pr for url in urls for pr in prs("OPEN", "abc", url=url)])
    project = SimpleNamespace(local_path=str(repo["local"]))
    base = "https://github.com/Lazerhal/apex-control/pull/"
    odd = ["not a url", 'https://github.com/a/b") { x }/pull/1',  # never put in a query
           base + "0", base + "99999999999"]
    urls.append(base + "007")  # the same PR as 7: asked for once, as 7
    prs_found, failed = await worker.tracked_prs(project, urls + odd)
    assert prs_found == {url: ("OPEN", "abc") for url in urls} and failed == {}
    assert len(pr_checks(fakes)) == 3  # 50, 50 and 20


async def test_one_failed_batch_does_not_hide_the_others(worker, repo, monkeypatch):
    from types import SimpleNamespace
    from src.forge_worker.runner import CommandResult
    urls = [f"https://github.com/Lazerhal/apex-control/pull/{n}" for n in range(1, 121)]

    async def second_fails(args, *_, **__):
        asked = [word[1:-1] for word in args[-1].split() if word[0] == "p" and word[1:-1].isdigit()]
        if "51" in asked:
            return CommandResult(1, "", "HTTP 502")
        return CommandResult(0, json.dumps({"data": {"repository": {
            f"p{n}": {"state": "OPEN", "headRefOid": "abc"} for n in asked}}}), "")
    monkeypatch.setattr(worker_module, "run_command", second_fails)
    found, failed = await worker.tracked_prs(SimpleNamespace(local_path=str(repo["local"])), urls)
    assert list(found) == urls[:50] + urls[100:] and list(failed) == urls[50:100]
    assert set(failed.values()) == {"gh api graphql failed (exit 1): HTTP 502"}


async def test_a_gh_that_cannot_start_is_reported(settings, engine, repo):
    from types import SimpleNamespace
    worker = Worker(settings.model_copy(update={"gh_bin": "/no/such/gh"}), engine)
    project = SimpleNamespace(local_path=str(repo["local"]))
    found, failed = await worker.tracked_prs(project, [PR[0]["url"]])
    assert found == {} and "could not run gh" in failed[PR[0]["url"]]


async def test_an_answer_gh_cannot_explain_is_reported(worker, repo, monkeypatch):
    from types import SimpleNamespace
    from src.forge_worker.runner import CommandResult

    async def garbled(*args, **kwargs):
        return CommandResult(0, '{"data": null}', "")
    monkeypatch.setattr(worker_module, "run_command", garbled)
    project = SimpleNamespace(local_path=str(repo["local"]))
    found, failed = await worker.tracked_prs(project, [PR[0]["url"]])
    assert found == {} and "could not read gh's answer" in failed[PR[0]["url"]]


async def test_the_failed_event_carries_its_reason(client, apx, worker, fakes, db):
    await new_cr(client)
    fakes.gh(create_exit=1, create_err="boom")
    await worker.run_once()
    changed = [e for e in await worker_events(db) if e["kind"] == "change_request.status_changed"]
    assert changed[-1]["payload"]["to"] == "failed"
    assert "boom" in changed[-1]["payload"]["error"]
