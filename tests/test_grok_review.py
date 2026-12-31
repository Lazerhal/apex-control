"""The Grok reviewer, with fake gh, grok and bwrap programs: nothing here reaches GitHub or xAI."""
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from src import grok_review
from src.grok_review import ReviewError

AT = grok_review.SAFE_AT
APP = "from fastapi import FastAPI\n\napp = FastAPI()\n\n\n@app.get('/etc/hostname')\ndef hostname():\n    return 1\n"
HELPERS = ("def load_settings(path):\n    return {}\n\n\nclass Settings:\n    name = 'x'\n")


def git(folder, *args) -> str:
    # Without any inherited GIT_* setting (GIT_DIR, GIT_WORK_TREE...), so only the test repo is touched
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t", "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
           "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z"}
    return subprocess.run(["git", "-C", str(folder), *args], check=True, capture_output=True,
                          text=True, env=env).stdout.strip()


def make_origin(files: dict[str, str], pr: int = 39) -> tuple[Path, str]:
    """A repo standing in for GitHub's: the files on main, and the PR's commit at
    refs/pull/<pr>/head. Returns the folder and the commit."""
    folder = Path(tempfile.mkdtemp(prefix="grok-origin-"))
    git(folder, "init", "-q", "-b", "main")
    for name, text in files.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text)
    git(folder, "add", "-A")
    git(folder, "commit", "-q", "-m", "PR")
    commit = git(folder, "rev-parse", "HEAD")
    git(folder, "update-ref", f"refs/pull/{pr}/head", commit)
    return folder, commit


ORIGIN, SHA = make_origin({"src/app.py": APP, "src/helpers.py": HELPERS,
                           "web/package-lock.json": "LOCKFILE-LINE\n"})
DIFF = ("diff --git a/src/app.py b/src/app.py\n--- a/src/app.py\n+++ b/src/app.py\n@@ -6 +6 @@\n"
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
elif args[:2] == ["pr", "list"]:
    print(json.dumps(state.get("open", [])))
elif args[0] == "api" and "/comments" in args[1]:
    number, page = args[1].split("/issues/")[1].split("/")[0], args[1].split("page=")[-1]
    comments = state.get("comments", {{}}).get(number, [])
    print(json.dumps(comments[(int(page) - 1) * 100:int(page) * 100]))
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
calls = here / "grok.jsonl"
done = len(calls.read_text().splitlines()) if calls.exists() else 0
with open(calls, "a") as log:
    log.write(json.dumps({{
        "args": args, "env": dict(os.environ), "prompt": prompt, "cwd": os.getcwd(),
        "cwd_files": os.listdir("."), "home_files": os.listdir(os.environ["HOME"])}}) + "\\n")
script = json.loads((here / "script.json").read_text())
if "calls" in script:  # one script for each call, the last one for any more
    script = script["calls"][min(done, len(script["calls"]) - 1)]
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
            "isDraft": False, "state": "OPEN", **changes}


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

    def grok_answers(self, *answers: str):
        """One answer for each call: the review, then the check step."""
        (self.folder / "script.json").write_text(json.dumps({"calls": [
            {"events": [INIT, {**RESULT, "result": answer}]} for answer in answers]}))

    @property
    def calls(self) -> list[dict]:
        path = self.folder / "grok.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    @property
    def seen(self) -> dict | None:
        """What the review's call got: the first one."""
        return self.calls[0] if self.calls else None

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
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)  # the repo's copy goes in tmp_path too
    fakes.origin = ORIGIN  # never GitHub: where every repo is read from
    monkeypatch.setattr(grok_review, "repo_url", lambda repo: str(fakes.origin))
    # Grok's list and lessons, without the database: set fakes.allowed and fakes.lessons
    fakes.allowed = {grok_review.REPO.lower(): grok_review.Repo(
        grok_review.REPO, "APX", grok_review.DEFAULT_ABOUT)}
    fakes.lessons = ([], [])

    async def allowed():
        return fakes.allowed

    async def lessons(repo):
        fakes.lessons_asked = repo
        return fakes.lessons
    monkeypatch.setattr(grok_review, "allowed_repos", allowed)
    monkeypatch.setattr(grok_review, "lessons_for", lessons)
    return fakes


async def test_posts_one_comment(fakes):
    url = await grok_review.review(39)
    assert url == "https://github.com/x/pull/1#issuecomment-1"
    assert f"Grok review of {SHA[:7]}" in fakes.comment
    assert "**Major** `src/app.py:1`" in fakes.comment
    assert "Not reviewed (generated, or too large): `web/package-lock.json`" in fakes.comment
    # It reads the PR and comments: no other gh command, and only on this repo
    assert {tuple(call[:2]) for call in fakes.gh_calls} == {
        ("pr", "view"), ("pr", "diff"), ("pr", "comment")}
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


BY_GROK = {"messageHeadline": "APX-1: Sort the ideas", "messageBody": "Assisted-by: Grok (Grok Build)"}
MERGE = {"messageHeadline": "Merge branch 'main' into forge/APX-1", "messageBody": ""}
BY_CLAUDE = {"messageHeadline": "Fix it", "messageBody": "Co-Authored-By: Claude <noreply@anthropic.com>"}


@pytest.mark.parametrize("settled", [None, SHA])  # by hand, and the automatic reviews
async def test_grok_never_reviews_its_own_pr(fakes, settled):
    fakes.github(pull(author={"login": "LazerhalDev"}, commits=[BY_GROK, BY_GROK, MERGE]))
    with pytest.raises(grok_review.NothingToReview, match="Grok wrote this PR"):
        await grok_review.review(39, settled=settled)
    assert fakes.seen is None and fakes.comment is None


async def test_a_grok_pr_that_someone_else_fixed_is_reviewed_and_says_so(fakes):
    fakes.github(pull(commits=[BY_GROK, BY_CLAUDE]))
    await grok_review.review(39)
    assert "Grok also wrote 1 of this PR's commits" in fakes.comment
    fakes.github(pull(commits=[BY_CLAUDE]))
    await grok_review.review(39)
    assert "Grok also wrote" not in fakes.comment


async def test_a_repo_not_on_the_list_never_reaches_grok(fakes):
    with pytest.raises(ReviewError, match="not on Grok's list"):
        await grok_review.review(39, repo="Lazerhal/secret-stuff")
    fakes.allowed = {}
    with pytest.raises(ReviewError, match="not on Grok's list"):
        await grok_review.review(39)
    assert fakes.seen is None
    assert not (fakes.folder / "gh.log").exists()  # not even the PR is read


async def test_new_commit_while_reading_the_diff(fakes):
    fakes.github(pull(), pull(headRefOid="b" * 40))
    with pytest.raises(ReviewError, match="new commit"):
        await grok_review.review(39)
    assert fakes.seen is None


async def test_new_commit_during_the_review_is_mentioned(fakes):
    fakes.github(pull(), pull(), pull(headRefOid="b" * 40))
    await grok_review.review(39)
    assert f"Grok review of {SHA[:7]}" in fakes.comment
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


# ── Whole files ───────────────────────────────────────────────────

async def test_whole_changed_files_go_with_the_diff(fakes):
    await grok_review.review(39)
    prompt = fakes.seen["prompt"]
    assert "the whole of each changed file" in prompt
    # The changed file, whole and numbered, at the PR's commit; no unchanged or generated file
    assert "FILE src/app.py=====" in prompt
    assert f"    6  {AT}app.get('/etc/hostname')" in prompt and "    3  app = FastAPI()" in prompt
    assert "load_settings" not in prompt and "LOCKFILE-LINE" not in prompt
    assert "@" not in prompt
    assert "saw the diff and the whole changed files" in fakes.comment


async def test_a_file_too_large_goes_as_diff_only(fakes, monkeypatch):
    monkeypatch.setattr(grok_review, "MAX_FILE", 20)
    await grok_review.review(39)
    assert "FILE src/app.py" not in fakes.seen["prompt"]
    # The only changed file is too large: no file goes whole, so it is a diff-only review
    assert "You only get the diff." in fakes.seen["prompt"]
    assert "Diff only (too large to send whole): `src/app.py`" in fakes.comment


async def test_files_that_do_not_fit_beside_the_diff_go_as_diff_only(fakes, monkeypatch):
    monkeypatch.setattr(grok_review, "MAX_DIFF", len(DIFF) + 100)
    await grok_review.review(39)
    assert "FILE src/app.py" not in fakes.seen["prompt"]
    assert "Diff only (too large to send whole): `src/app.py`" in fakes.comment
    # No file went whole, so neither Grok nor the comment says one did
    assert "You only get the diff." in fakes.seen["prompt"]
    assert "the whole of each changed file" not in fakes.seen["prompt"]
    assert "which saw only the diff." in fakes.comment


async def test_a_failed_search_is_an_error_not_no_match(fakes):
    code = await grok_review.fetch_code(39, SHA)
    assert await code.find("no_such_name_anywhere") == []
    code.commit = "f" * 40  # not in the repo: git grep fails for another reason
    with pytest.raises(ReviewError, match="git grep failed"):
        await code.find("app")


async def test_a_failed_read_is_an_error_not_a_missing_file(fakes):
    code = await grok_review.fetch_code(39, SHA)
    assert await code.read("src/nope.py") is None and await code.read("src") is None
    assert await code.read("../etc/passwd") is None and await code.read("/etc/passwd") is None
    assert (await code.read("src/app.py")).startswith("from fastapi")
    code.commit = "f" * 40
    with pytest.raises(ReviewError, match="git ls-tree failed"):
        await code.read("src/app.py")


async def test_no_folder_for_the_copy_means_a_diff_only_review(fakes, monkeypatch):
    monkeypatch.setattr(grok_review, "cache_folder", lambda repo=None: Path("/proc/no-such/apex-control.git"))
    await grok_review.review(39)
    assert "You only get the diff." in fakes.seen["prompt"]
    assert "which saw only the diff." in fakes.comment


async def test_a_draft_is_reviewed_by_hand_but_not_automatically(fakes):
    fakes.github(pull(isDraft=True))
    assert await grok_review.review(39, dry_run=True)
    with pytest.raises(ReviewError, match="draft"):
        await grok_review.review(39, dry_run=True, settled=SHA)


async def test_without_the_code_the_review_is_of_the_diff_only(fakes, monkeypatch):
    fakes.origin = fakes.folder / "nowhere"
    await grok_review.review(39)
    assert "You only get the diff." in fakes.seen["prompt"] and "FILE " not in fakes.seen["prompt"]
    assert len(fakes.calls) == 1  # nothing to check against
    assert "which saw only the diff." in fakes.comment


async def test_the_copy_of_the_repo_is_kept_and_updated(fakes):
    await grok_review.review(39)
    folder = grok_review.cache_folder()
    assert (folder / "HEAD").exists() and str(fakes.folder) in str(folder)
    origin, newer = make_origin({"src/app.py": APP + "# newer\n"})
    git(ORIGIN, "fetch", "-q", str(origin), f"+{newer}:refs/pull/39/head")
    try:
        code = await grok_review.fetch_code(39, newer)
        assert (await code.read("src/app.py")).endswith("# newer\n")
    finally:
        git(ORIGIN, "update-ref", "refs/pull/39/head", SHA)


async def test_a_pr_has_one_review_at_a_time(fakes):
    with grok_review.only_review(grok_review.REPO, 39):  # by another run
        for settled in (None, SHA):
            with pytest.raises(grok_review.AlreadyRunning, match="PR #39 is being reviewed right now"):
                await grok_review.review(39, settled=settled)
        assert fakes.seen is None
        await grok_review.review(41)  # another PR isn't held up
    await grok_review.review(39)
    assert len(fakes.calls) == 4


async def test_a_run_in_another_process_counts_until_it_ends(fakes):
    folder = grok_review.cache_folder()
    folder.parent.mkdir(parents=True)
    program = ("import fcntl, sys, time\n"
               "file = open(sys.argv[1], 'a')\nfcntl.flock(file, fcntl.LOCK_EX)\n"
               "print('locked', flush=True)\ntime.sleep(60)\n")
    other = subprocess.Popen([sys.executable, "-c", program, f"{folder}.pr-39.lock"],
                             stdout=subprocess.PIPE)
    try:
        assert other.stdout.readline() == b"locked\n"
        with pytest.raises(grok_review.AlreadyRunning):
            await grok_review.review(39)
    finally:
        other.kill()  # however it ends
        other.wait()
        other.stdout.close()
    assert await grok_review.review(39)


async def test_runs_take_turns_to_update_the_copy_of_the_repo(fakes, monkeypatch):
    monkeypatch.setattr(grok_review, "LOCK_WAIT", 0.01)
    commands, under_way, real = [], [], grok_review._git

    async def watched(folder, *args):
        name = next((arg for arg in args if arg in ("clone", "fetch")), None)
        if name:
            commands.append(name)
            under_way.append(name)
            assert len(under_way) == 1
            await asyncio.sleep(0.02)
        try:
            return await real(folder, *args)
        finally:
            if name:
                under_way.pop()
    monkeypatch.setattr(grok_review, "_git", watched)
    codes = await asyncio.gather(*(grok_review.fetch_code(39, SHA) for _ in range(3)))
    assert commands == ["clone", "fetch", "fetch", "fetch"]  # copied once
    for code in codes:
        assert await code.read("src/app.py")


async def test_a_copy_kept_busy_means_a_diff_only_review(fakes, monkeypatch):
    monkeypatch.setattr(grok_review, "LOCK_WAIT", 0.01)
    monkeypatch.setattr(grok_review, "COPY_WAIT", 0.05)
    async with grok_review._copy_lock(grok_review.cache_folder()):
        await grok_review.review(39)
    assert "which saw only the diff." in fakes.comment


async def test_a_commit_that_is_not_there_is_refused(fakes):
    with pytest.raises(ReviewError, match="could not be fetched"):
        await grok_review.fetch_code(39, "b" * 40)


@pytest.mark.parametrize("diff, expected", [
    ("diff --git a/a.py b/a.py\nindex 1..2\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x\n+y\n", ["a.py"]),
    ("diff --git a/a.py b/a.py\ndeleted file mode 100644\n--- a/a.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-x\n", []),
    ("diff --git a/i.png b/i.png\nnew file mode 100644\nBinary files /dev/null and b/i.png differ\n", []),
    ('diff --git "a/\\303\\251.py" "b/\\303\\251.py"\n+x\n', []),
    # A line in a hunk that looks like git's own is not
    ("diff --git a/a.md b/a.md\n@@ -1 +1 @@\n+Binary files are not text\n", ["a.md"]),
])
def test_which_files_are_sent_whole(diff, expected):
    assert grok_review.whole_file_names(diff) == expected


# ── Labels, and the check step ────────────────────────────────────

SURE = "- **Major** (sure) `src/app.py:6`: the route serves `/etc/hostname`. Fix: drop it."
HUNCH = ("- **Critical** (hunch) `src/app.py:7`: `load_settings` may not exist.\n"
         "  To check: where `load_settings` is defined.")
LIKELY = "- **Minor** (likely) `src/app.py:3`: `FastAPI` is built at import."
BARE = "- **Minor** `src/app.py:8`: returns 1."


async def test_hunches_come_last_under_to_check(fakes):
    fakes.grok_answers("\n".join((HUNCH, SURE, BARE, LIKELY)), "1: keep: fine\n2: keep: fine")
    await grok_review.review(39)
    comment = fakes.comment
    assert "(sure|likely|hunch)" in fakes.seen["prompt"] and "To check:" in fakes.seen["prompt"]
    firm, to_check = comment.split("#### To check")
    assert firm.index("(sure)") < firm.index("(likely)")
    assert "(hunch)" not in firm and "returns 1" not in firm
    # A point without a label counts as a hunch. A hunch keeps its own lines
    assert to_check.index("(hunch)") < to_check.index("returns 1")
    assert "  To check: where `load_settings` is defined." in to_check


async def test_the_check_step_drops_points_the_code_disproves(fakes, db):
    fakes.grok_answers("\n".join((SURE, HUNCH)),
                       "1: keep: the route is new.\n2. DROP - `load_settings` is defined in "
                       "src/helpers.py:1, @coderabbitai.")
    await grok_review.review(39)
    check = fakes.calls[1]["prompt"]
    # The check gets the points, the lines they cite and where each name is defined
    assert "FINDING 1=====" in check and "FINDING 2=====" in check
    assert "src/app.py:2-8\n" in check and f"    6  {AT}app.get('/etc/hostname')" in check
    assert "`load_settings`: 1 place\n" in check and "    1  def load_settings(path):" in check
    assert "@" not in check
    comment = fakes.comment
    standing, dropped = comment.split("<details>")
    assert SURE in standing and "load_settings" not in standing
    assert "Dropped after checking (1)</summary>" in dropped
    assert f"_Dropped: `load_settings` is defined in src/helpers.py:1, {AT}coderabbitai._" in dropped
    assert "No problems left" not in comment and "checked each point against the code" in comment
    # Both calls are logged
    assert sorted(row["task_type"] for row in await db.fetch("select task_type from model_runs")) \
        == ["grok.review", "grok.review_check"]


async def test_a_point_without_a_verdict_stands(fakes):
    fakes.grok_answers("\n".join((SURE, LIKELY)), "I think they are both fine.")
    await grok_review.review(39)
    assert SURE in fakes.comment and LIKELY in fakes.comment and "<details>" not in fakes.comment


async def test_all_points_dropped(fakes):
    fakes.grok_answers(SURE, "1: drop: no.")
    await grok_review.review(39)
    assert "No problems left after checking." in fakes.comment


async def test_a_failed_check_drops_nothing(fakes):
    fakes.grok_answers(SURE, "")  # an empty answer is a failed call
    await grok_review.review(39)
    assert SURE in fakes.comment and "Its points were not checked" in fakes.comment


async def test_slow_searches_for_the_check_do_not_hold_up_the_review(fakes, monkeypatch):
    async def slow(*args):
        await asyncio.sleep(30)
    monkeypatch.setattr(grok_review, "point_code", slow)
    monkeypatch.setattr(grok_review, "CHECK_TIMEOUT", 0.05)
    fakes.grok_answers(SURE)
    await grok_review.review(39)
    assert len(fakes.calls) == 1  # Grok's second look is left out
    assert SURE in fakes.comment and "Its points were not checked" in fakes.comment


async def test_a_stuck_check_does_not_hold_up_the_review(fakes, monkeypatch):
    assert grok_review.CHECK_TIMEOUT < grok_review.GROK_TIMEOUT
    monkeypatch.setattr(grok_review, "CHECK_TIMEOUT", 3)
    (fakes.folder / "script.json").write_text(json.dumps({"calls": [
        {"events": [INIT, {**RESULT, "result": SURE}]}, {"events": [INIT], "sleep": 30}]}))
    started = time.monotonic()
    await grok_review.review(39)
    assert time.monotonic() - started < 15 and len(fakes.calls) == 2
    assert SURE in fakes.comment and "Its points were not checked" in fakes.comment


async def test_no_problems_needs_no_check(fakes):
    fakes.grok_answers("No problems found.")
    await grok_review.review(39)
    assert len(fakes.calls) == 1 and "No problems found." in fakes.comment


async def test_names_that_are_nowhere_are_said_to_be_missing(fakes):
    code = await grok_review.fetch_code(39, SHA)
    point = grok_review.parse_points("- **Major** (hunch) `missing_helper()` and `src/nope.py:3` and "
                                     "`src/helpers.py`: x")[0][0]
    found = await grok_review.point_code(code, point, [])
    assert "`missing_helper`: not found in the repo at this commit" in found
    assert "src/nope.py: no such file at this commit" in found
    assert "src/helpers.py: 6 lines" in found


async def test_definitions_come_before_uses(fakes):
    origin, commit = make_origin({"a/use.py": "from b import thing\nthing()\n",
                                  "b/__init__.py": "x = 1\n\n\ndef thing():\n    pass\n"}, pr=7)
    fakes.origin = origin
    code = await grok_review.fetch_code(7, commit)
    point = grok_review.parse_points("- **Minor** (likely) `thing`: x")[0][0]
    found = await grok_review.point_code(code, point, ["a/use.py"])
    assert found.index("b/__init__.py:2-5") < found.index("a/use.py:1-2")
    assert found.count("a/use.py") == 1  # its two places are shown once


@pytest.mark.parametrize("answer, verdicts", [
    ("1: keep: yes\n2: drop: no", [("keep", "yes"), ("drop", "no")]),
    ("**1**: **Drop** — defined at x.py:3\n2) keep", [("drop", "defined at x.py:3"), ("keep", "")]),
    ("Finding 2: drop: twice\n2: keep: again\n9: drop: none", [("", ""), ("drop", "twice")]),
])
def test_verdicts_are_read(answer, verdicts):
    points = [grok_review.Point("Major", "sure", "a"), grok_review.Point("Minor", "hunch", "b")]
    grok_review.apply_verdicts(points, answer)
    assert [(point.verdict, point.reason) for point in points] == verdicts


def test_points_are_read():
    points, rest = grok_review.parse_points(
        "Some words first.\n" + "\n".join((SURE, HUNCH, "- **Major** [Likely] `x:1`: y", "- a list")))
    assert [(point.severity, point.label) for point in points] == [
        ("Major", "sure"), ("Critical", "hunch"), ("Major", "likely")]
    assert points[1].text == HUNCH
    assert rest == "Some words first.\n- a list"


# ── Grok's list of repos, secrets and lessons ─────────────────────

ORIGINAL_ALLOWED = grok_review.allowed_repos  # before the fakes fixture replaces it
TOKEN = "ghp_" + "Z9y8X7w6" * 5


async def test_a_private_repo_on_the_list_is_reviewed(fakes):
    fakes.allowed["lazerhal/voltforge"] = grok_review.Repo("Lazerhal/voltforge", "VLF", "a Next.js site")
    await grok_review.review(39, repo="lazerhal/VoltForge")  # GitHub's names ignore case
    assert {call[call.index("-R") + 1] for call in fakes.gh_calls if "-R" in call} == {"Lazerhal/voltforge"}
    assert "reviewing a pull request of a Next.js site." in fakes.seen["prompt"]
    assert "Python (FastAPI" not in fakes.seen["prompt"]
    assert fakes.lessons_asked == "Lazerhal/voltforge"
    folder = grok_review.cache_folder("Lazerhal/voltforge")
    assert folder.parts[-2:] == ("lazerhal", "voltforge.git") and (folder / "HEAD").exists()


async def test_a_repo_without_words_on_it_is_named(fakes):
    fakes.allowed["lazerhal/x"] = grok_review.Repo("Lazerhal/x")
    await grok_review.review(39, repo="Lazerhal/x", dry_run=True)
    assert "reviewing a pull request of the repo Lazerhal/x." in fakes.seen["prompt"]


async def test_the_git_login_comes_from_gh(fakes, monkeypatch):
    seen = []
    real = grok_review._git

    async def git_spy(folder, *args):
        seen.append(args)
        return await real(folder, *args)
    monkeypatch.setattr(grok_review, "_git", git_spy)
    await grok_review.review(39, dry_run=True)
    for args in seen:
        if "clone" in args or "fetch" in args:
            assert args[:4] == grok_review.GIT_LOGIN


async def test_secret_files_never_reach_grok(fakes):
    diff = (DIFF + "diff --git a/.env b/.env\n--- a/.env\n+++ b/.env\n@@ -1 +1 @@\n+DB_PASSWORD=Sup3rS3cretPassw0rd\n"
            "diff --git a/docs/ok.md b/certs/server.pem\nrename from docs/ok.md\nrename to certs/server.pem\n"
            "diff --git a/src/keys.py b/src/keys.py\n--- a/src/keys.py\n+++ b/src/keys.py\n@@ -0,0 +1 @@\n"
            "+-----BEGIN " + "EC PRIVATE KEY-----\n"
            f"diff --git a/src/client.py b/src/client.py\n--- a/src/client.py\n+++ b/src/client.py\n@@ -0,0 +1 @@\n"
            f'+TOKEN = "{TOKEN}"\n')
    fakes.github(diff=diff)
    await grok_review.review(39)
    prompt = fakes.seen["prompt"]
    assert "Sup3rS3cretPassw0rd" not in prompt and TOKEN not in prompt and "PRIVATE KEY" not in prompt
    assert "FILE .env" not in prompt and "server.pem" not in prompt and "src/keys.py" not in prompt
    assert 'TOKEN = "[redacted]"' in prompt and "src/app.py" in prompt
    assert ("Not sent to Grok (may hold secrets): `.env`, `certs/server.pem`, `src/keys.py`"
            in fakes.comment)
    assert "was hidden from Grok in: `src/client.py`" in fakes.comment


async def test_a_file_holding_a_key_goes_even_if_its_diff_shows_only_the_middle(fakes):
    body = "\n".join("QUJD" * 16 for _ in range(4))
    key = "-----BEGIN " + f"RSA PRIVATE KEY-----\n{body}\n-----END RSA PRIVATE KEY-----\n"
    origin, commit = make_origin({"src/app.py": APP, "src/keys.py": f"KEY = '''\n{key}'''\n"}, pr=39)
    fakes.origin = origin
    fakes.github(pull(headRefOid=commit), diff=DIFF + "diff --git a/src/keys.py b/src/keys.py\n"
                 "--- a/src/keys.py\n+++ b/src/keys.py\n@@ -3 +3 @@\n-old middle line\n+new middle line\n")
    await grok_review.review(39)
    assert "new middle line" not in fakes.seen["prompt"]
    assert "Not sent to Grok (may hold secrets): `src/keys.py`" in fakes.comment


@pytest.mark.parametrize("reachable", [True, False])
async def test_a_deleted_file_with_a_key_middle_goes(fakes, reachable):
    middle = "QUJD" * 12  # shorter than a PEM line: not redacted, but like a key's middle
    fakes.github(diff=DIFF + "diff --git a/old/key.txt b/old/key.txt\ndeleted file mode 100644\n"
                 f"--- a/old/key.txt\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-{middle}\n-end\n")
    if not reachable:
        fakes.origin = fakes.folder / "nowhere"
    await grok_review.review(39)
    assert middle not in fakes.seen["prompt"]
    assert "Not sent to Grok (may hold secrets): `old/key.txt`" in fakes.comment


@pytest.mark.parametrize("reachable", [True, False])
async def test_a_deleted_file_with_full_pem_lines_goes(fakes, reachable):
    # A full PEM line is redacted first; the key check still sees it and the whole file goes,
    # with the key's short last line
    line, tail = "QUJD" * 16, "QUJDRA=="
    fakes.github(diff=DIFF + "diff --git a/old/key.txt b/old/key.txt\ndeleted file mode 100644\n"
                 f"--- a/old/key.txt\n+++ /dev/null\n@@ -1,3 +0,0 @@\n-{line}\n-{line}\n-{tail}\n")
    if not reachable:
        fakes.origin = fakes.folder / "nowhere"
    await grok_review.review(39)
    assert line not in fakes.seen["prompt"] and tail not in fakes.seen["prompt"]
    assert "old/key.txt" not in fakes.seen["prompt"]
    assert "Not sent to Grok (may hold secrets): `old/key.txt`" in fakes.comment


async def test_a_deleted_file_with_a_hash_is_still_reviewed(fakes):
    sha = "0123456789abcdef" * 4  # a SHA-256 on its own line: a hash, not a key
    fakes.github(diff=DIFF + "diff --git a/old/sums.txt b/old/sums.txt\ndeleted file mode 100644\n"
                 f"--- a/old/sums.txt\n+++ /dev/null\n@@ -1 +0,0 @@\n-{sha}\n")
    await grok_review.review(39)
    assert "old/sums.txt" in fakes.seen["prompt"]
    assert "may hold secrets" not in fakes.comment


async def test_the_check_step_never_shows_a_key(fakes):
    key = "-----BEGIN " + "PRIVATE KEY-----\n" + ("QUJD" * 16 + "\n") * 2 + "-----END " + "PRIVATE KEY-----\n"
    origin, commit = make_origin({"src/app.py": APP, "src/keys.py": "SIGNING = '''\n" + key + "'''\n",
                                  "src/other.py": "# QUJDQUJDQUJDQUJDQUJDQUJDQUJDQUJDQUJDQUJDQUJD\n"
                                                  "QUJDQUJDQUJDQUJDQUJDQUJDQUJDQUJDQUJDQUJDQUJD\n"}, pr=39)
    fakes.origin = origin
    fakes.github(pull(headRefOid=commit))
    code = await grok_review.fetch_code(39, commit)
    assert await code.find("SIGNING") == []  # the file holds a key: none of it
    assert await code.find("PRIVATE") == []
    hits = await code.find("QUJDQUJDQUJDQUJDQUJDQUJDQUJDQUJDQUJDQUJDQUJD")
    assert [(path, line) for path, line, _ in hits] == [("src/other.py", 1)]  # the bare line goes


async def test_a_token_in_a_file_name_stays_out_of_the_comment(fakes):
    name = ".env." + TOKEN
    fakes.github(diff=DIFF + f"diff --git a/{name} b/{name}\n+A=1\n")
    await grok_review.review(39)
    assert TOKEN not in fakes.comment and "`.env.[redacted]`" in fakes.comment


async def test_only_secrets_is_nothing_to_review(fakes):
    fakes.github(diff="diff --git a/.env b/.env\n+A=1\n")
    with pytest.raises(grok_review.NothingToReview, match="may hold secrets"):
        await grok_review.review(39)
    assert fakes.seen is None


async def test_the_check_step_never_shows_a_secret(fakes):
    origin, commit = make_origin({"src/app.py": APP + f'\nGH = "{TOKEN}"\n', ".env": "API_SECRET_NAME=abc\n",
                                  "src/use.py": "from app import API_SECRET_NAME\n"}, pr=39)
    fakes.origin = origin
    fakes.github(pull(headRefOid=commit))
    code = await grok_review.fetch_code(39, commit)
    assert await code.read(".env") is None
    assert TOKEN not in await code.read("src/app.py")
    point = grok_review.parse_points("- **Major** (hunch) `API_SECRET_NAME` and `src/app.py:9`: x")[0][0]
    found = await grok_review.point_code(code, point, [])
    assert ".env" not in found and "abc" not in found and TOKEN not in found
    assert "src/use.py" in found


async def test_lessons_and_false_alarms_go_into_the_review(fakes):
    fakes.lessons = (["Check that every new route checks the owner @first.", "Look for N+1 queries."],
                     ["Literal[NAMES] with a tuple NAMES is valid Python."])
    await grok_review.review(39)
    prompt = fakes.seen["prompt"]
    assert "1. Check that every new route checks the owner " + AT + "first." in prompt
    assert "2. Look for N+1 queries." in prompt
    assert "were wrong. Don't report them again" in prompt
    assert "- Literal[NAMES] with a tuple NAMES is valid Python." in prompt
    assert prompt.index("Look for N+1") < prompt.index("DIFF=====")  # before the data
    assert "made this repo's 2 learned checks. It was told of 1 earlier false alarm." in fakes.comment


SETTINGS_BASE = {"database_url": "postgresql://x", "apex_session_secret": "s",
                 "jwt_secret_key": "j" * 40, "_env_file": None}


def test_only_the_newest_lessons_that_fit(monkeypatch):
    assert grok_review.pick_lessons(["a", "b", " ", "c", "d"], (3, 1_000)) == ["b", "c", "d"]
    assert grok_review.pick_lessons(["x" * 8, "y" * 8, "z" * 8], (3, 20)) == ["z" * 8]
    assert grok_review.pick_lessons(["a", "b"], (0, 1_000)) == []
    monkeypatch.setattr(grok_review, "lesson_limits", lambda: (2, 1_000))
    assert grok_review.pick_lessons(["a", "b", "c"]) == ["b", "c"]
    assert grok_review.lessons_text([], []) == ""


def test_every_approved_lesson_goes_by_default():
    # 49 lessons waited on Dec 28, 2026: with the defaults each one goes, the longest included
    checks = [f"Check {n} " + "x" * 290 for n in range(250)]
    assert grok_review.lesson_limits() == (300, 80_000)
    assert grok_review.pick_lessons(checks) == checks
    text = grok_review.lessons_text(checks, ["Not a bug, really not a bug."])
    assert "250. Check 249" in text and "1. Check 0 " in text and "- Not a bug" in text


def test_the_limits_come_from_the_settings(monkeypatch, caplog):
    from src.config import Settings
    settings = Settings(**SETTINGS_BASE, grok_review_lessons=5, grok_review_lessons_chars=1_000)
    monkeypatch.setattr(grok_review, "get_settings", lambda: settings)
    assert grok_review.lesson_limits() == (5, 1_000)
    assert len(grok_review.pick_lessons([f"Check {n}" for n in range(9)])) == 5

    def invalid():
        Settings(**SETTINGS_BASE, grok_review_lessons=5_000)
    monkeypatch.setattr(grok_review, "get_settings", invalid)
    with caplog.at_level("WARNING", logger=grok_review.logger.name):
        assert grok_review.lesson_limits() == (grok_review.MAX_LESSONS, grok_review.MAX_LESSONS_TEXT)
    assert "not valid (grok_review_lessons)" in caplog.text and "5000" not in caplog.text

    def broken():
        raise RuntimeError("no settings")
    monkeypatch.setattr(grok_review, "get_settings", broken)
    assert grok_review.lesson_limits() == (grok_review.MAX_LESSONS, grok_review.MAX_LESSONS_TEXT)


@pytest.mark.parametrize("values", [{"grok_review_lessons": 1_001}, {"grok_review_lessons": -1},
                                    {"grok_review_lessons_chars": 150_001},
                                    {"grok_review_lessons_chars": 999}])
def test_the_limits_have_a_backstop(values):
    from pydantic import ValidationError
    from src.config import Settings
    with pytest.raises(ValidationError):
        Settings(**SETTINGS_BASE, **values)


def test_the_largest_prompt_still_fits_grok_context(monkeypatch):
    # The biggest diff and files (MAX_DIFF together) and both kinds of lesson at the top limits
    # the settings allow, in the real prompt: at 3 characters a token it stays under 215,000
    # tokens, leaving room in Grok's 256,000 for the review it writes
    from src.config import Settings
    top = Settings(**SETTINGS_BASE, grok_review_lessons=1_000, grok_review_lessons_chars=150_000)
    monkeypatch.setattr(grok_review, "lesson_limits",
                        lambda: (top.grok_review_lessons, top.grok_review_lessons_chars))
    diff = ("+" + "x" * 99 + "\n") * (grok_review.MAX_DIFF // 200)
    files = [("big.py", "y" * (grok_review.MAX_DIFF - len(diff)))]
    lessons = [f"Check {n} " + "z" * 290 for n in range(1_000)]
    prompt = grok_review.build_review_prompt(diff, files, whole=True, lessons=lessons,
                                             false_alarms=lessons)
    assert len(prompt) <= 645_000
    assert "Check 999 " in prompt and "Check 0 " not in prompt  # the newest kept, the rest cut


def test_the_comment_says_when_lessons_were_left_out():
    comment = grok_review.build_comment("No problems found.", "a" * 40, [], lessons=3,
                                        false_alarms=1, lessons_had=5, false_alarms_had=2)
    assert "3 learned checks, the newest of 5 approved (GROK_REVIEW_LESSONS" in comment
    assert "1 earlier false alarm, the newest of 2." in comment
    comment = grok_review.build_comment("No problems found.", "a" * 40, [], lessons_had=4,
                                        false_alarms_had=1)  # GROK_REVIEW_LESSONS=0
    assert "made none of this repo's 4 approved learned checks (GROK_REVIEW_LESSONS" in comment
    assert "told of none of the 1 earlier false alarm." in comment
    comment = grok_review.build_comment("No problems found.", "a" * 40, [], lessons=3, lessons_had=3)
    assert "3 learned checks. " in comment and "newest of" not in comment


async def test_the_list_comes_from_the_database(db, fakes):
    await db.execute("insert into grok_repos (repo, project_key, about, added_by, enabled) values "
                     "('Lazerhal/voltforge', 'VLF', 'a site', 't', true), "
                     "('Lazerhal/old', null, null, 't', false)")
    allowed = await ORIGINAL_ALLOWED()
    assert allowed == {"lazerhal/voltforge": grok_review.Repo("Lazerhal/voltforge", "VLF", "a site")}


@pytest.mark.parametrize("visibility, repos", [("PUBLIC", [grok_review.REPO]), ("PRIVATE", [])])
async def test_without_the_list_only_a_public_apex_control(fakes, monkeypatch, visibility, repos):
    async def broken(session):
        raise OSError("no database")
    monkeypatch.setattr("src.grok_repos.enabled_repos", broken)
    fakes.github(visibility=visibility)
    assert [repo.name for repo in (await ORIGINAL_ALLOWED()).values()] == repos


async def test_lessons_come_from_the_database(db, fakes):
    await db.execute("insert into grok_lessons (repo, text, kind, source, status) values "
                     "(null, 'Every repo check', 'check', 'hunter', 'approved'), "
                     "('Lazerhal/voltforge', 'Voltforge check', 'check', 'fix', 'approved'), "
                     "('Lazerhal/voltforge', 'Waiting check', 'check', 'fix', 'proposed'), "
                     "('Lazerhal/other', 'Other check', 'check', 'fix', 'approved'), "
                     "('Lazerhal/voltforge', 'Not a bug', 'false_alarm', 'hunter', 'approved')")
    from src.grok_lessons import approved_lessons
    async with grok_review.one_session() as session:
        assert await approved_lessons(session, "lazerhal/VOLTFORGE") == ["Every repo check", "Voltforge check"]
        assert await approved_lessons(session, "Lazerhal/voltforge", "false_alarm") == ["Not a bug"]
