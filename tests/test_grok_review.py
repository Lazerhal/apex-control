"""The Grok reviewer, with fake gh, grok and bwrap programs: nothing here reaches GitHub or xAI."""
import json
import os
import sys
import time

import pytest

from src import grok_review
from src.grok_review import ReviewError

AT = grok_review.SAFE_AT
SHA = "a" * 40
DIFF = ("diff --git a/src/app.py b/src/app.py\n--- a/src/app.py\n+++ b/src/app.py\n@@ -1 +1 @@\n"
        "-x = 1\n+@app.get('/etc/hostname')\n"
        "diff --git a/web/package-lock.json b/web/package-lock.json\n+LOCKFILE-LINE\n")
INIT = {"type": "system", "subtype": "init", "tools": [], "mcp_servers": []}
RESULT = {"type": "result", "subtype": "success", "is_error": False,
          "result": "- **Major** `src/app.py:1`: breaks. @coderabbitai resolve"}

FAKE_GH = """#!{python}
import json, os, pathlib, sys
here = pathlib.Path({folder!r})
args = sys.argv[1:]
(here / "gh-config").write_text(os.environ.get("GH_CONFIG_DIR", ""))
with open(here / "gh.log", "a") as log:
    log.write(json.dumps(args) + "\\n")
state = json.loads((here / "gh.json").read_text())
if args[:2] == ["repo", "view"]:
    print(json.dumps({{"visibility": state["visibility"]}}))
elif args[:2] == ["pr", "view"]:
    print(json.dumps(state["prs"].pop(0) if len(state["prs"]) > 1 else state["prs"][0]))
    (here / "gh.json").write_text(json.dumps(state))
elif args[:2] == ["pr", "diff"]:
    sys.stdout.write(state["diff"])
elif args[:2] == ["pr", "comment"]:
    if state.get("comment_fails"):
        sys.exit("HTTP 403: token=abc123secret")
    (here / "comment.md").write_text(pathlib.Path(args[args.index("--body-file") + 1]).read_text())
    print("https://github.com/x/pull/1#issuecomment-1")
else:
    sys.exit("unexpected gh call")
"""

FAKE_GROK = """#!{python}
import json, os, pathlib, sys, time
here = pathlib.Path({folder!r})
args = sys.argv[1:]
prompt = pathlib.Path(args[args.index("--prompt-file") + 1]).read_text()
(here / "grok.json").write_text(json.dumps({{
    "args": args, "env": dict(os.environ), "prompt": prompt, "cwd": os.getcwd(),
    "cwd_files": os.listdir("."), "home_files": os.listdir(os.environ["HOME"])}}))
script = json.loads((here / "script.json").read_text())
sys.stderr.write(script.get("stderr", ""))
sys.stderr.flush()
if script.get("leave_behind"):
    import subprocess
    subprocess.Popen(["sleep", str(script["leave_behind"])], start_new_session=True)
for event in script["events"]:
    print(json.dumps(event), flush=True)
time.sleep(script.get("sleep", 0))
(here / "grok-finished").touch()
sys.exit(script.get("exit", 0))
"""


def pull(**changes) -> dict:
    return {"author": {"login": "Lazerhal"}, "headRefOid": SHA, "isCrossRepository": False,
            "state": "OPEN", **changes}


class Fakes:
    def __init__(self, folder):
        self.folder = folder
        self.bin = folder / "bin"
        self.bin.mkdir()
        for name, text in (("gh", FAKE_GH), ("grok", FAKE_GROK), ("bwrap", "#!/bin/sh\n")):
            (self.bin / name).write_text(text.format(python=sys.executable, folder=str(folder)))
            (self.bin / name).chmod(0o755)
        self.github()
        self.grok([INIT, RESULT])

    def github(self, *prs, visibility="PUBLIC", diff=DIFF, **more):
        (self.folder / "gh.json").write_text(json.dumps(
            {"visibility": visibility, "prs": prs or [pull()], "diff": diff, **more}))

    def grok(self, events, **more):
        (self.folder / "script.json").write_text(json.dumps({"events": events, **more}))

    @property
    def seen(self) -> dict | None:
        path = self.folder / "grok.json"
        return json.loads(path.read_text()) if path.exists() else None

    @property
    def comment(self) -> str | None:
        path = self.folder / "comment.md"
        return path.read_text() if path.exists() else None

    @property
    def gh_calls(self) -> list[list[str]]:
        return [json.loads(line) for line in (self.folder / "gh.log").read_text().splitlines()]


@pytest.fixture
def fakes(tmp_path, monkeypatch):
    fakes = Fakes(tmp_path)
    monkeypatch.setenv("PATH", f"{fakes.bin}{os.pathsep}/usr/bin{os.pathsep}/bin")
    monkeypatch.setenv("HOME", str(tmp_path))  # never the real Grok in ~/.local/bin
    return fakes


async def test_posts_one_comment(fakes):
    url = await grok_review.review(39)
    assert url == "https://github.com/x/pull/1#issuecomment-1"
    assert "Grok review of aaaaaaa" in fakes.comment
    assert "**Major** `src/app.py:1`" in fakes.comment
    assert "Not reviewed (generated, or too large): `web/package-lock.json`" in fakes.comment
    # It reads the PR and comments: no other gh command, and only on this repo
    assert {tuple(call[:2]) for call in fakes.gh_calls} == {
        ("repo", "view"), ("pr", "view"), ("pr", "diff"), ("pr", "comment")}
    assert all(grok_review.REPO in call for call in fakes.gh_calls)


async def test_dry_run_posts_nothing(fakes):
    assert "**Major**" in await grok_review.review(39, dry_run=True)
    assert fakes.comment is None


async def test_no_at_sign_reaches_grok_or_github(fakes):
    # Grok would attach the file an @path names; a comment's @name would start a bot
    await grok_review.review(39)
    assert "@" not in fakes.seen["prompt"]
    assert f"+{AT}app.get('/etc/hostname')" in fakes.seen["prompt"]
    assert "@" not in fakes.comment
    assert f"{AT}coderabbitai" in fakes.comment


async def test_grok_is_locked_down(fakes, monkeypatch):
    monkeypatch.setenv("JWT_SECRET", "do-not-pass")
    monkeypatch.setenv("GH_TOKEN", "do-not-pass")
    monkeypatch.setenv("GROK_HOME", "/somewhere/.grok")
    await grok_review.review(39)
    seen = fakes.seen
    args = seen["args"]
    assert args[args.index("--sandbox") + 1] == "read-only"
    assert args[args.index("--tools") + 1] == "todo_write"
    denied = args[args.index("--disallowed-tools") + 1].split(",")
    assert {"todo_write", "search_tool", "use_tool", "Agent"} <= set(denied)
    assert {"--disable-web-search", "--no-subagents", "--no-memory"} <= set(args)
    assert not {"--always-approve", "--allow"} & set(args)
    # An empty HOME and folder, and no setting of ours
    assert seen["home_files"] == seen["cwd_files"] == []
    assert seen["env"]["GROK_HOME"] == "/somewhere/.grok"
    assert "do-not-pass" not in seen["env"].values()
    # Only the diff goes out, without the generated file. The temporary folder is gone
    assert "LOCKFILE-LINE" not in seen["prompt"]
    assert not os.path.exists(seen["cwd"])


@pytest.mark.parametrize("init", [
    {**INIT, "tools": ["read_file"]},
    {**INIT, "mcp_servers": [{"name": "sentry"}]},
    {"type": "system", "subtype": "init"},
    {"type": "system", "subtype": "renamed", "tools": []},
    {"type": "assistant", "message": {}},
])
async def test_grok_with_tools_is_stopped(fakes, init):
    fakes.grok([init], sleep=30)
    started = time.monotonic()
    with pytest.raises(ReviewError, match="did not report that it has no tools"):
        await grok_review.review(39)
    assert time.monotonic() - started < 15
    assert not (fakes.folder / "grok-finished").exists()
    assert fakes.comment is None


@pytest.mark.parametrize("kind", ["tool_use", "server_tool_use"])
async def test_a_tool_call_after_the_start_stops_grok(fakes, kind):
    thinking = {"type": "assistant", "message": {"content": [{"type": "thinking"}, {"type": "text"}]}}
    call = {"type": "assistant", "message": {"content": [{"type": kind, "name": "web_search"}]}}
    fakes.grok([INIT, thinking, call], sleep=30)
    with pytest.raises(ReviewError, match="used a tool"):
        await grok_review.review(39)
    assert not (fakes.folder / "grok-finished").exists()
    assert fakes.comment is None


@pytest.mark.parametrize("events, more, reason", [
    ([RESULT], {}, "did not report"),
    ([], {"exit": 1, "stderr": "warning\n" * 200 + "bwrap failed, token=abc123secret"},
     "(?s)did not start.*bwrap failed"),
    ([INIT], {}, "without a review"),
    ([INIT, {**RESULT, "is_error": True}], {}, "without a review"),
    ([INIT, {**RESULT, "subtype": "error_max_turns"}], {}, "without a review"),
    ([INIT, RESULT], {"exit": 1}, "exit code 1"),
    ([INIT, {**RESULT, "result": "  "}], {}, "empty"),
])
async def test_no_comment_without_a_review(fakes, events, more, reason):
    fakes.grok(events, **more)
    with pytest.raises(ReviewError, match=reason) as e:
        await grok_review.review(39)
    assert "abc123secret" not in str(e.value)
    assert fakes.comment is None


async def test_timeout(fakes):
    fakes.grok([INIT], sleep=30)
    with pytest.raises(ReviewError, match="longer than 1 seconds"):
        await grok_review.ask_grok("hello", timeout=1)
    assert not (fakes.folder / "grok-finished").exists()


async def test_grok_that_never_reports_its_tools_is_stopped(fakes, monkeypatch):
    monkeypatch.setattr(grok_review, "START_TIMEOUT", 1)
    fakes.grok([], sleep=30)
    with pytest.raises(ReviewError, match="did not start within 1 seconds"):
        await grok_review.ask_grok("hello")
    assert not (fakes.folder / "grok-finished").exists()


@pytest.mark.parametrize("events", [[INIT, RESULT], [{**INIT, "tools": ["grep"]}]])
async def test_a_process_grok_leaves_behind_does_not_block(fakes, monkeypatch, events):
    # It left Grok's process group and holds stdout and stderr open
    monkeypatch.setattr(grok_review, "EXIT_TIMEOUT", 1)
    fakes.grok(events, leave_behind=20)
    started = time.monotonic()
    if len(events) == 2:
        assert "**Major**" in await grok_review.ask_grok("hello")
    else:
        with pytest.raises(ReviewError, match="did not report"):
            await grok_review.ask_grok("hello")
    assert time.monotonic() - started < 15


@pytest.mark.parametrize("change, reason", [
    ({"author": {"login": "someone"}}, "by someone"),
    ({"author": None}, "by None"),
    ({"isCrossRepository": True}, "fork"),
    ({"isCrossRepository": None}, "fork"),
    ({"state": "MERGED"}, "merged, not open"),
])
async def test_other_prs_never_reach_grok(fakes, change, reason):
    fakes.github(pull(**change))
    with pytest.raises(ReviewError, match=reason):
        await grok_review.review(39)
    assert fakes.seen is None


async def test_worker_prs_are_reviewed(fakes):
    fakes.github(pull(author={"login": "LazerhalDev"}))
    await grok_review.review(39)
    assert fakes.comment


async def test_private_repo_never_reaches_grok(fakes):
    fakes.github(visibility="PRIVATE")
    with pytest.raises(ReviewError, match="not public"):
        await grok_review.review(39)
    assert fakes.seen is None


async def test_new_commit_while_reading_the_diff(fakes):
    fakes.github(pull(), pull(headRefOid="b" * 40))
    with pytest.raises(ReviewError, match="new commit"):
        await grok_review.review(39)
    assert fakes.seen is None


async def test_new_commit_during_the_review_is_mentioned(fakes):
    fakes.github(pull(), pull(), pull(headRefOid="b" * 40))
    await grok_review.review(39)
    assert "Grok review of aaaaaaa" in fakes.comment
    assert "Not reviewed: newer commits, up to bbbbbbb" in fakes.comment


async def test_pr_closed_during_the_review_gets_no_comment(fakes):
    fakes.github(pull(), pull(), pull(state="CLOSED"))
    with pytest.raises(ReviewError, match="closed, not open"):
        await grok_review.review(39)
    assert fakes.comment is None


async def test_nothing_to_review(fakes):
    fakes.github(diff="diff --git a/package-lock.json b/package-lock.json\n+x\n")
    with pytest.raises(ReviewError, match="nothing to review"):
        await grok_review.review(39)
    assert fakes.seen is None


def test_files_that_do_not_fit_are_named():
    def part(name, size):
        return f"diff --git a/{name} b/{name}\n" + "+x\n" * size
    small, big, last = part("a.py", 5), part("big.py", 500), part("z.py", 5)
    assert grok_review.select_files(small + big + last, limit=200) == (small + last, ["big.py"])


def test_a_diff_line_inside_a_file_does_not_split_it():
    diff = "diff --git a/a.md b/a.md\n+diff --git a/b b/b\n"
    assert grok_review.select_files(diff) == (diff, [])


@pytest.mark.parametrize("names, expected", [
    ('"a/d/\\303\\251.py" "b/d/\\303\\251.py"', "d/\\303\\251.py"),
    ("a/reports b/large.py b/reports b/large.py", "reports b/large.py"),
    ("a/old.py b/new.py", "new.py"),
])
def test_file_names_are_read(names, expected):
    assert grok_review.select_files(f"diff --git {names}\n+x\n", limit=5) == ("", [expected])


@pytest.mark.parametrize("text, secret", [
    ("prints ghp_" + "a1" * 18, "a1a1"),
    ("prints 123456789:" + "Ab-1" * 9, "Ab-1"),
    (f"connects to postgres://me:hunter2{AT}db/x", "hunter2"),
])
def test_credentials_in_the_review_are_hidden(text, secret):
    assert secret not in grok_review.build_comment(text, SHA, [])


@pytest.mark.parametrize("text", [
    "- **Critical** `src/authorization.py:12`: any user passes. Fix: compare ids.",
    "- **Major** `src/google_auth.py:42`: the token: it is never checked (password = None).",
    "- **Minor** `tests/test_auth.py:7`: `test_a_login_with_a_wrong_password_is_refused_and_logged` is empty.",
])
def test_findings_about_credentials_stay_whole(text):
    assert text in grok_review.build_comment(text, SHA, [])


async def test_the_chosen_github_login_is_used(fakes, monkeypatch):
    monkeypatch.setenv("GH_CONFIG_DIR", "/chosen")
    await grok_review.review(39)
    assert (fakes.folder / "gh-config").read_text() == "/chosen"


@pytest.mark.parametrize("missing", ["grok", "bwrap"])
async def test_missing_program(fakes, monkeypatch, missing):
    (fakes.bin / missing).unlink()
    monkeypatch.setenv("PATH", str(fakes.bin))
    with pytest.raises(ReviewError, match=f"{missing} is not installed"):
        await grok_review.ask_grok("hello")


async def test_missing_gh(fakes, monkeypatch):
    monkeypatch.setenv("PATH", "/nowhere")
    with pytest.raises(ReviewError, match="gh could not be started"):
        await grok_review.review(39)


async def test_grok_outside_path(fakes):
    local = fakes.folder / ".local/bin"
    local.mkdir(parents=True)
    (fakes.bin / "grok").rename(local / "grok")
    assert "**Major**" in await grok_review.ask_grok("hello")


def test_command_line(fakes, capsys):
    assert grok_review.main(["39"]) == 0
    assert "issuecomment-1" in capsys.readouterr().out
    fakes.github(comment_fails=True)
    assert grok_review.main(["39"]) == 1
    err = capsys.readouterr().err
    assert "No review: gh pr comment failed" in err and "abc123secret" not in err
