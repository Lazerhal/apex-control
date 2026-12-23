"""Sentinel's GitHub ingestor (src/github_ingest.py) and the Integrations page's API
(GET /api/integrations). GitHub is faked: gh_api answers from a dict of paths."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from src import github_ingest as gi
from src.forge_worker.runner import CommandResult

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
SHA = "a" * 40
PR_SHA = "b" * 40


@pytest.fixture
async def session():
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as s:
        yield s


async def new_project(client, name, key, repo=None):
    body = {"name": name, "type": "saas", "key": key}
    if repo is not None:
        body["github_repo"] = repo
    res = await client.post("/api/projects", json=body)
    assert res.status_code == 201, res.text
    return res.json()


def fake_github(repo="Lazerhal/apex-control", commits=None, pulls=None, runs=None,
                status=None, branch="main", visibility="public"):
    """The answers gh_api gives, by path start, for one repo."""
    commits = [{"sha": SHA, "author": {"login": "Lazerhal"},
                "commit": {"message": "Fix the thing\n\nLonger body",
                           "author": {"name": "Hunter"},
                           "committer": {"date": "2026-12-23T10:00:00Z"}}}] if commits is None else commits
    pulls = [{"number": 82, "title": "Integrations page", "user": {"login": "LazerhalDev"},
              "draft": False, "updated_at": "2026-12-23T11:00:00Z", "head": {"sha": PR_SHA}}] \
        if pulls is None else pulls
    runs = runs or {SHA: [{"status": "completed", "conclusion": "success"}],
                    PR_SHA: [{"status": "in_progress", "conclusion": None}]}
    status = status or {}
    calls = []

    async def gh_api(path):
        calls.append(path)
        path = path.lower()  # GitHub's owner/name ignore case
        base = f"repos/{repo}".lower()
        if path == base:
            return {"default_branch": branch, "visibility": visibility,
                    "pushed_at": "2026-12-23T10:05:00Z"}
        if path.startswith(f"{base}/commits?"):
            return commits if "since=" in path else commits[:1]
        if path.startswith(f"{base}/pulls?"):
            return pulls
        for sha in (SHA, PR_SHA):
            if path.startswith(f"{base}/commits/{sha}/check-runs"):
                return {"total_count": len(runs.get(sha, [])), "check_runs": runs.get(sha, [])}
            if path == f"{base}/commits/{sha}/status":
                return status.get(sha, {"state": "pending", "total_count": 0})
        raise gi.GitHubError("GitHub has no such repo, or the gh login can't see it.")
    gh_api.calls = calls
    return gh_api


# ── Pure helpers ──────────────────────────────────────────────────

@pytest.mark.parametrize("url, name", [
    ("https://github.com/Lazerhal/apex-control", "Lazerhal/apex-control"),
    ("https://github.com/Lazerhal/apex-control.git", "Lazerhal/apex-control"),
    ("https://github.com/Lazerhal/apex-control/", "Lazerhal/apex-control"),
    ("http://www.github.com/a-b/c.d_e", "a-b/c.d_e"),
    ("git@github.com:Lazerhal/voltforge.git", "Lazerhal/voltforge"),
    ("Lazerhal/voltforge", "Lazerhal/voltforge"),
    ("  https://github.com/Lazerhal/x  ", "Lazerhal/x"),
    # The host in any case; owner/name as written
    ("https://GitHub.com/Lazerhal/Apex-Control", "Lazerhal/Apex-Control"),
    ("HTTPS://WWW.GITHUB.COM/a/b", "a/b"),
    ("git@GitHub.com:Lazerhal/voltforge.git", "Lazerhal/voltforge"),
])
def test_repo_name(url, name):
    assert gi.repo_name(url) == name


@pytest.mark.parametrize("url", [
    None, "", "https://gitlab.com/a/b", "https://github.com/a", "https://github.com/a/b/c",
    "https://github.com/-a/b", "https://github.com/a--b/c", "https://github.com/a/..",
    "https://github.com/a/b?x=1", "https://evil.com/github.com/a/b", "a/b c",
])
def test_repo_name_refuses_other_addresses(url):
    assert gi.repo_name(url) is None


@pytest.mark.parametrize("runs, status, state", [
    ([], None, "none"),
    ([], {"state": "pending", "total_count": 0}, "none"),
    ([{"status": "completed", "conclusion": "success"},
      {"status": "completed", "conclusion": "skipped"}], None, "success"),
    ([{"status": "completed", "conclusion": "neutral"}], None, "success"),
    ([{"status": "completed", "conclusion": "success"}, {"status": "queued"}], None, "pending"),
    ([{"status": "queued"}, {"status": "completed", "conclusion": "failure"}], None, "failure"),
    ([{"status": "completed", "conclusion": "timed_out"}], None, "failure"),
    ([{"status": "completed", "conclusion": "cancelled"}], None, "failure"),
    ([], {"state": "success", "total_count": 2}, "success"),
    ([], {"state": "error", "total_count": 1}, "failure"),
    ([{"status": "completed", "conclusion": "success"}], {"state": "pending", "total_count": 1}, "pending"),
    ([{"status": "completed", "conclusion": "success"}], {"state": "failure", "total_count": 1}, "failure"),
])
def test_ci_state(runs, status, state):
    assert gi.ci_state(runs, status) == state


def test_one_line():
    assert gi.one_line("Fix it\n\nbody", 300) == "Fix it"
    assert gi.one_line("a\x00b\tc   d", 300) == "a b c d"
    assert gi.one_line(None, 10) is None and gi.one_line("", 10) is None
    assert gi.one_line(42, 10) is None
    assert gi.one_line("half \ud800 a pair", 300) == "half ? a pair"  # Postgres can't hold it
    long = gi.one_line("word " * 100, 50)
    assert len(long) <= 50 and long.endswith("…")


def test_all_failed():
    assert gi.all_failed({"ok": 0, "failed": 2})
    assert not gi.all_failed({"ok": 1, "failed": 2})
    assert not gi.all_failed({"ok": 0, "failed": 0})
    # Some never tried, but every one tried failed: gh is likely down (slow failures use the
    # run's time up)
    assert gi.all_failed({"ok": 0, "failed": 2, "left": 3})
    assert not gi.all_failed({"ok": 1, "failed": 0, "left": 3})


# ── gh ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("err, said", [
    ("gh: Not Found (HTTP 404)", "no such repo"),
    ("gh: Bad credentials (HTTP 401)", "gh auth login"),
    ("To get started with GitHub CLI, please run:  gh auth login", "gh auth login"),
    ("gh: Server Error (HTTP 502)", "HTTP 502"),
])
async def test_gh_errors_in_plain_words(monkeypatch, err, said):
    async def run(args, cwd, timeout, gh_config=None):
        assert args[:2] == ["gh", "api"] and args[-1] == "repos/a/b"
        return CommandResult(1, "", err)
    monkeypatch.setattr(gi, "run_command", run)
    with pytest.raises(gi.GitHubError, match=said):
        await gi.gh_api("repos/a/b")


async def test_gh_error_hides_tokens(monkeypatch):
    async def run(args, cwd, timeout, gh_config=None):
        return CommandResult(1, "", "failed with token=ghp_" + "x" * 36)
    monkeypatch.setattr(gi, "run_command", run)
    with pytest.raises(gi.GitHubError) as e:
        await gi.gh_api("repos/a/b")
    assert "ghp_" not in str(e.value)


async def test_gh_answer_as_json(monkeypatch):
    async def run(args, cwd, timeout, gh_config=None):
        return CommandResult(0, json.dumps({"default_branch": "main"}), "")
    monkeypatch.setattr(gi, "run_command", run)
    assert await gi.gh_api("repos/a/b") == {"default_branch": "main"}

    async def not_json(args, cwd, timeout, gh_config=None):
        return CommandResult(0, "<html>", "")
    monkeypatch.setattr(gi, "run_command", not_json)
    with pytest.raises(gi.GitHubError, match="not JSON"):
        await gi.gh_api("repos/a/b")


# ── Ingesting ─────────────────────────────────────────────────────

async def test_reads_commits_prs_and_ci(client, session, db, monkeypatch):
    apx = await new_project(client, "apex", "APX", "https://github.com/Lazerhal/apex-control")
    await new_project(client, "no repo", "NOR")
    fake = fake_github()
    monkeypatch.setattr(gi, "gh_api", fake)
    assert await gi.ingest(session, NOW) == {"ok": 1, "failed": 0}
    row = await db.fetchrow("select * from repo_activity")
    assert str(row["project_id"]) == apx["id"] and row["repo"] == "Lazerhal/apex-control"
    assert row["default_branch"] == "main" and row["visibility"] == "public"
    assert row["last_commit_sha"] == SHA and row["last_commit_message"] == "Fix the thing"
    assert row["last_commit_author"] == "Lazerhal"
    assert row["last_commit_at"] == datetime(2026, 12, 23, 10, tzinfo=timezone.utc)
    assert row["commits_7d"] == 1 and row["ci_state"] == "success"
    assert row["open_pr_count"] == 1 and row["checked_at"] == NOW and row["ok_at"] == NOW
    assert row["error"] is None
    assert json.loads(row["open_prs"]) == [{"number": 82, "title": "Integrations page",
                                            "author": "LazerhalDev", "draft": False,
                                            "updated_at": "2026-12-23T11:00:00+00:00",
                                            "ci": "pending", "sha": PR_SHA}]
    since = next(c for c in fake.calls if "since=" in c)
    assert "since=2026-12-16T12:00:00Z" in since and "sha=main" in since


async def test_quiet_week_still_shows_the_newest_commit(client, session, db, monkeypatch):
    await new_project(client, "apex", "APX", "Lazerhal/apex-control")
    fake = fake_github()
    old = fake

    async def no_recent(path):
        if "since=" in path:
            old.calls.append(path)
            return []
        return await old(path)
    monkeypatch.setattr(gi, "gh_api", no_recent)
    await gi.ingest(session, NOW)
    row = await db.fetchrow("select commits_7d, last_commit_sha from repo_activity")
    assert row["commits_7d"] == 0 and row["last_commit_sha"] == SHA


async def test_ci_only_for_the_newest_prs(client, session, db, monkeypatch):
    await new_project(client, "apex", "APX", "Lazerhal/apex-control")
    pulls = [{"number": n, "title": f"pr {n}", "user": {"login": "x"}, "draft": n % 2 == 0,
              "updated_at": None, "head": {"sha": PR_SHA}} for n in range(gi.PRS_WITH_CI + 3)]
    monkeypatch.setattr(gi, "gh_api", fake_github(pulls=pulls))
    await gi.ingest(session, NOW)
    prs = json.loads(await db.fetchval("select open_prs from repo_activity"))
    assert len(prs) == gi.PRS_WITH_CI + 3
    assert [p["ci"] for p in prs[gi.PRS_WITH_CI:]] == [None] * 3
    assert {p["ci"] for p in prs[:gi.PRS_WITH_CI]} == {"pending"}


async def test_an_empty_repo_is_a_good_read(client, session, db, monkeypatch):
    await new_project(client, "apex", "APX", "Lazerhal/apex-control")
    fake = fake_github(pulls=[])

    async def empty(path):
        if "/commits?" in path:
            raise gi.EmptyRepo("The repo has no commits yet.")
        return await fake(path)
    monkeypatch.setattr(gi, "gh_api", empty)
    assert await gi.ingest(session, NOW) == {"ok": 1, "failed": 0}
    row = await db.fetchrow("select * from repo_activity")
    assert row["error"] is None and row["ok_at"] == NOW
    assert row["commits_7d"] == 0 and row["last_commit_sha"] is None and row["ci_state"] == "none"


async def test_gh_409_empty_repo(monkeypatch):
    async def run(args, cwd, timeout, gh_config=None):
        return CommandResult(1, "", "gh: Git Repository is empty. (HTTP 409)")
    monkeypatch.setattr(gi, "run_command", run)
    with pytest.raises(gi.EmptyRepo):
        await gi.gh_api("repos/a/b/commits?sha=main")


async def test_another_409_is_not_an_empty_repo(monkeypatch):
    async def run(args, cwd, timeout, gh_config=None):
        return CommandResult(1, "", "gh: The queue is empty right now (HTTP 409)")
    monkeypatch.setattr(gi, "run_command", run)
    with pytest.raises(gi.GitHubError) as e:
        await gi.gh_api("repos/a/b/commits?sha=main")
    assert not isinstance(e.value, gi.EmptyRepo) and "HTTP 409" in str(e.value)


async def test_a_commit_whose_ci_cant_be_read_keeps_the_rest(client, session, db, monkeypatch):
    await new_project(client, "apex", "APX", "Lazerhal/apex-control")
    fake = fake_github()

    async def no_ci(path):
        if "/check-runs" in path or path.endswith("/status"):
            raise gi.NotFound("GitHub has no such repo, or the gh login can't see it.")
        return await fake(path)
    monkeypatch.setattr(gi, "gh_api", no_ci)
    assert await gi.ingest(session, NOW) == {"ok": 1, "failed": 0}
    row = await db.fetchrow("select * from repo_activity")
    assert row["error"] is None and row["ci_state"] == "unknown" and row["last_commit_sha"] == SHA
    prs = json.loads(row["open_prs"])
    assert [p["number"] for p in prs] == [82] and prs[0]["ci"] == "unknown"
    github = (await client.get("/api/integrations")).json()["projects"][0]["github"]
    assert github["ci"] == "unknown" and github["open_prs"][0]["ci"] == "unknown"


async def test_other_ci_errors_still_fail_the_read(client, session, db, monkeypatch):
    await new_project(client, "apex", "APX", "Lazerhal/apex-control")
    fake = fake_github()

    async def ci_down(path):
        if "/check-runs" in path:
            raise gi.GitHubError("gh api failed: HTTP 502")
        return await fake(path)
    monkeypatch.setattr(gi, "gh_api", ci_down)
    assert await gi.ingest(session, NOW) == {"ok": 0, "failed": 1}
    assert await db.fetchval("select error from repo_activity") == "gh api failed: HTTP 502"


async def test_gh_404_is_not_found(monkeypatch):
    async def run(args, cwd, timeout, gh_config=None):
        return CommandResult(1, "", "gh: Not Found (HTTP 404)")
    monkeypatch.setattr(gi, "run_command", run)
    with pytest.raises(gi.NotFound):
        await gi.gh_api("repos/a/b/commits/x/status")


async def test_ci_with_no_total_reads_on_and_is_not_success(monkeypatch):
    ok = {"status": "completed", "conclusion": "success"}
    asked = []

    async def gh_api(path):
        if "/check-runs" in path:
            asked.append(int(path.rsplit("page=", 1)[1]))
            return {"check_runs": [ok] * 100}  # no total_count, every page full
        return {"state": "pending", "total_count": 0}
    monkeypatch.setattr(gi, "gh_api", gh_api)
    assert await gi.commit_ci("a/b", SHA) == "partial"
    assert asked == list(range(1, gi.CHECK_RUNS_PAGES + 1))


async def test_ci_reads_every_page_of_check_runs(monkeypatch):
    ok = {"status": "completed", "conclusion": "success"}
    pages = {1: [ok] * 100, 2: [ok] * 30 + [{"status": "completed", "conclusion": "failure"}]}
    asked = []

    async def gh_api(path):
        if "/check-runs" in path:
            page = int(path.rsplit("page=", 1)[1])
            asked.append(page)
            return {"total_count": 131, "check_runs": pages[page]}
        return {"state": "pending", "total_count": 0}
    monkeypatch.setattr(gi, "gh_api", gh_api)
    assert await gi.commit_ci("a/b", SHA) == "failure" and asked == [1, 2]


async def test_ci_not_success_when_runs_are_left_unread(monkeypatch):
    ok = {"status": "completed", "conclusion": "success"}

    async def gh_api(path):
        if "/check-runs" in path:
            return {"total_count": 10_000, "check_runs": [ok] * 100}
        return {"state": "pending", "total_count": 0}
    monkeypatch.setattr(gi, "gh_api", gh_api)
    # Not "pending": nothing it read is running. "partial": the unread ones may fail
    assert await gi.commit_ci("a/b", SHA) == "partial"


async def test_ci_partial_when_runs_are_left_unread_and_some_still_run(monkeypatch):
    ok = {"status": "completed", "conclusion": "success"}
    running = {"status": "in_progress", "conclusion": None}

    async def gh_api(path):
        if "/check-runs" in path:
            return {"total_count": 10_000, "check_runs": [ok] * 99 + [running]}
        return {"state": "pending", "total_count": 0}
    monkeypatch.setattr(gi, "gh_api", gh_api)
    assert await gi.commit_ci("a/b", SHA) == "partial"


def _pulls(n):
    return [{"number": i, "title": "t", "user": {"login": "x"}, "draft": False,
             "updated_at": None, "head": {"sha": None}} for i in range(n)]


@pytest.mark.parametrize("on_page, search, count, capped, searched", [
    (99, None, 99, False, False),  # not a full page: that is the count
    (100, {"total_count": 100}, 100, False, True),
    (100, {"total_count": 1001}, 1001, False, True),
    (100, gi.GitHubError("gh api failed: HTTP 403"), 100, True, True),  # search refused
    (100, {"total_count": "odd"}, 100, True, True),
    # GitHub's search timed out: its total may be short
    (100, {"total_count": 150, "incomplete_results": True}, 100, True, True),
])
async def test_open_pr_count(client, session, db, monkeypatch, on_page, search, count, capped,
                             searched):
    apx = await new_project(client, "apex", "APX", "Lazerhal/apex-control")
    fake = fake_github(pulls=_pulls(on_page))
    asked = []

    async def gh_api(path):
        if path.startswith("search/issues?"):
            asked.append(path)
            if isinstance(search, Exception):
                raise search
            return search
        return await fake(path)
    monkeypatch.setattr(gi, "gh_api", gh_api)
    assert await gi.ingest(session, NOW) == {"ok": 1, "failed": 0}  # a failed count fails nothing
    row = await db.fetchrow("select open_pr_count, open_prs_capped, open_prs from repo_activity")
    assert (row["open_pr_count"], row["open_prs_capped"]) == (count, capped)
    assert len(json.loads(row["open_prs"])) == on_page
    assert bool(asked) is searched
    if searched:
        assert "repo%3ALazerhal/apex-control%20is%3Apr%20is%3Aopen" in asked[0]
    (item,) = (await client.get("/api/integrations")).json()["projects"]
    assert item["project"]["id"] == apx["id"]
    assert item["github"]["open_pr_count"] == count
    assert item["github"]["open_pr_count_capped"] is capped


async def test_pr_ci_stops_at_the_repo_time_limit(client, session, db, monkeypatch):
    await new_project(client, "apex", "APX", "Lazerhal/apex-control")
    pulls = [dict(p, head={"sha": PR_SHA}) for p in _pulls(5)]
    monkeypatch.setattr(gi, "gh_api", fake_github(pulls=pulls))
    # The run's deadline, the check before the repo, the repo's deadline, then one per PR
    clock = iter([0.0, 0.0, 0.0, 1.0, 2.0, gi.REPO_SECONDS + 1, gi.REPO_SECONDS + 2,
                  gi.REPO_SECONDS + 3])
    monkeypatch.setattr(gi, "_clock", lambda: next(clock))
    await gi.ingest(session, NOW)
    prs = json.loads(await db.fetchval("select open_prs from repo_activity"))
    assert [p["ci"] for p in prs] == ["pending", "pending", None, None, None]
    assert [p.get("ci_skipped", False) for p in prs] == [False, False, True, True, True]
    assert gi.ci_deferred(prs)
    # Next run, with time for two again: the three skipped go first (newest first), and the
    # list keeps GitHub's order. 0 and 1, skipped now, keep the CI read last time for the
    # same commit; 4 was never read
    clock = iter([0.0, 0.0, 0.0, 1.0, 2.0, gi.REPO_SECONDS + 1, gi.REPO_SECONDS + 2,
                  gi.REPO_SECONDS + 3])
    await gi.ingest(session, NOW + timedelta(minutes=30))
    prs = json.loads(await db.fetchval("select open_prs from repo_activity"))
    assert [p["number"] for p in prs] == [0, 1, 2, 3, 4]
    assert [p["ci"] for p in prs] == ["pending", "pending", "pending", "pending", None]
    assert [p.get("ci_skipped", 0) for p in prs] == [1, 1, 0, 0, 2]
    # A third run: 4, skipped twice in a row, goes first, so no PR waits for ever
    clock = iter([0.0, 0.0, 0.0, 1.0, 2.0, gi.REPO_SECONDS + 1, gi.REPO_SECONDS + 2,
                  gi.REPO_SECONDS + 3])
    await gi.ingest(session, NOW + timedelta(minutes=60))
    prs = json.loads(await db.fetchval("select open_prs from repo_activity"))
    assert [p.get("ci_skipped", 0) for p in prs] == [0, 2, 1, 1, 0]
    assert all(p["ci"] == "pending" for p in prs)


def test_ci_skipped_counts():
    assert gi.ci_skipped([{"number": 1, "ci_skipped": True}, {"number": 2, "ci_skipped": 3},
                          {"number": 3}, {"number": 4, "ci_skipped": "x"}, "odd"]) == {1: 1, 2: 3}
    assert gi.ci_skipped(None) == {}


async def test_last_ci_is_taken_by_repo_not_by_project(client, session, db, monkeypatch):
    # APX was read before; VLF is new on the same repo, and goes first (never read)
    apx = await new_project(client, "apex", "APX", "Lazerhal/apex-control")
    pulls = [dict(p, head={"sha": PR_SHA}) for p in _pulls(1)]
    monkeypatch.setattr(gi, "gh_api", fake_github(pulls=pulls))
    await gi.ingest(session, NOW)
    await db.execute("update repo_activity set open_prs = $1::jsonb",
                     json.dumps([{"number": 0, "sha": PR_SHA, "ci": "failure"}]))
    vlf = await new_project(client, "volt", "VLF", "lazerhal/APEX-control")
    times = iter([0.0, 0.0, 0.0] + [gi.REPO_SECONDS + 1] * 20)  # no time for PR CI
    monkeypatch.setattr(gi, "_clock", lambda: next(times))
    await gi.ingest(session, NOW + timedelta(minutes=30))
    for pid in (apx["id"], vlf["id"]):
        prs = json.loads(await db.fetchval(
            "select open_prs from repo_activity where project_id::text = $1", pid))
        assert prs[0]["ci"] == "failure" and prs[0]["ci_skipped"] == 1
    # APX moves to another repo with a PR of the same number and commit: nothing carried
    await client.patch(f"/api/projects/{apx['id']}", json={"github_repo": "Lazerhal/voltforge"})
    await client.patch(f"/api/projects/{vlf['id']}", json={"github_repo": None})
    vlf_fake = fake_github(repo="Lazerhal/voltforge", pulls=pulls)
    monkeypatch.setattr(gi, "gh_api", vlf_fake)
    times = iter([0.0, 0.0, 0.0] + [gi.REPO_SECONDS + 1] * 20)
    await gi.ingest(session, NOW + timedelta(minutes=60))
    prs = json.loads(await db.fetchval(
        "select open_prs from repo_activity where project_id::text = $1", apx["id"]))
    assert prs[0]["ci"] is None and prs[0]["ci_skipped"] == 1


async def test_skipped_pr_ci_is_carried_only_for_the_same_commit(monkeypatch):
    pulls = [dict(p, head={"sha": sha}) for p, sha in zip(_pulls(2), ["a" * 40, "c" * 40])]
    monkeypatch.setattr(gi, "gh_api", fake_github(pulls=pulls))
    times = iter([0.0] + [gi.REPO_SECONDS + 1] * 10)  # past the limit before any PR's CI
    monkeypatch.setattr(gi, "_clock", lambda: next(times))
    before = [{"number": 0, "sha": "a" * 40, "ci": "failure"},
              {"number": 1, "sha": "b" * 40, "ci": "failure"}]
    read = await gi.read_repo("Lazerhal/apex-control", NOW, None, before)
    # 0: same commit, its failure still shows; 1: a new commit, nothing known for it yet
    assert [(p["ci"], p["ci_skipped"]) for p in read.open_prs] == [("failure", True), (None, True)]
    assert [p.get("ci_carried", False) for p in read.open_prs] == [True, False]


async def test_carried_ci_comes_from_the_newest_good_read(client, session, db, monkeypatch):
    # APX read well (a failing PR); VLF, on the same repo, has only failed reads since, with a
    # newer checked_at and no PRs. The carried CI comes from APX's good read.
    apx = await new_project(client, "apex", "APX", "Lazerhal/apex-control")
    vlf = await new_project(client, "volt", "VLF", "Lazerhal/apex-control")
    pulls = [dict(p, head={"sha": PR_SHA}) for p in _pulls(1)]
    monkeypatch.setattr(gi, "gh_api", fake_github(pulls=pulls))
    await gi.ingest(session, NOW)
    await db.execute("update repo_activity set open_prs = $1::jsonb where project_id::text = $2",
                     json.dumps([{"number": 0, "sha": PR_SHA, "ci": "failure"}]), apx["id"])
    await db.execute("update repo_activity set open_prs = '[]'::jsonb, ok_at = null,"
                     " checked_at = $1, error = 'HTTP 502' where project_id::text = $2",
                     NOW + timedelta(minutes=10), vlf["id"])
    times = iter([0.0, 0.0, 0.0] + [gi.REPO_SECONDS + 1] * 20)  # no time for PR CI
    monkeypatch.setattr(gi, "_clock", lambda: next(times))
    await gi.ingest(session, NOW + timedelta(minutes=30))
    prs = json.loads(await db.fetchval(
        "select open_prs from repo_activity where project_id::text = $1", apx["id"]))
    assert prs[0]["ci"] == "failure" and prs[0]["ci_carried"] is True
    item = next(i for i in (await client.get("/api/integrations")).json()["projects"]
                if i["project"]["id"] == apx["id"])
    (pr,) = item["github"]["open_prs"]
    assert pr["ci"] == "failure" and pr["ci_carried"] is True


async def test_a_run_stops_at_its_time_limit_and_the_rest_goes_first_next(
        client, session, db, monkeypatch):
    apx = await new_project(client, "apex", "APX", "Lazerhal/apex-control")
    vlf = await new_project(client, "volt", "VLF", "Lazerhal/voltforge")
    apx_fake, vlf_fake = fake_github(), fake_github(repo="Lazerhal/voltforge")

    async def gh_api(path):
        return await (vlf_fake if "voltforge" in path else apx_fake)(path)
    monkeypatch.setattr(gi, "gh_api", gh_api)
    now = [0.0]
    monkeypatch.setattr(gi, "_clock", lambda: now[0])

    async def slow_read(repo, *args):
        result = await real_read(repo, *args)
        now[0] = gi.RUN_SECONDS + 1  # the first repo used up the run
        return result
    real_read = gi.read_repo
    monkeypatch.setattr(gi, "read_repo", slow_read)
    assert await gi.ingest(session, NOW) == {"ok": 1, "failed": 0, "left": 1}
    first ={r["project_id"] for r in await db.fetch("select project_id from repo_activity")}
    assert len(first) == 1
    # The next run starts with the one left out
    now[0] = 0.0
    order = []

    async def noting(repo, *args):
        order.append(repo)
        return await real_read(repo, *args)
    monkeypatch.setattr(gi, "read_repo", noting)
    assert await gi.ingest(session, NOW + timedelta(minutes=30)) == {"ok": 2, "failed": 0}
    left_out = ({apx["id"], vlf["id"]} - {str(p) for p in first}).pop()
    assert order[0] == ("Lazerhal/apex-control" if left_out == apx["id"] else "Lazerhal/voltforge")


async def test_past_the_run_limit_a_repo_already_read_is_still_stored(
        client, session, db, monkeypatch):
    # A and C share a repo; B (another repo) falls between them after the run's time is up
    a = await new_project(client, "alpha", "AAA", "Lazerhal/apex-control")
    b = await new_project(client, "beta", "BBB", "Lazerhal/voltforge")
    c = await new_project(client, "gamma", "CCC", "lazerhal/APEX-control")
    apx_fake, vlf_fake = fake_github(), fake_github(repo="Lazerhal/voltforge")

    async def gh_api(path):
        return await (vlf_fake if "voltforge" in path else apx_fake)(path)
    monkeypatch.setattr(gi, "gh_api", gh_api)
    now = [0.0]
    monkeypatch.setattr(gi, "_clock", lambda: now[0])
    real_read = gi.read_repo

    async def slow_read(repo, *args):
        result = await real_read(repo, *args)
        now[0] = gi.RUN_SECONDS + 1
        return result
    monkeypatch.setattr(gi, "read_repo", slow_read)
    order = [a["id"], b["id"], c["id"]]
    monkeypatch.setattr(gi, "sorted", lambda ids, key: sorted(ids, key=lambda p: order.index(str(p))),
                        raising=False)
    assert await gi.ingest(session, NOW) == {"ok": 2, "failed": 0, "left": 1}
    stored = {str(r["project_id"]) for r in await db.fetch("select project_id from repo_activity")}
    assert stored == {a["id"], c["id"]}


async def test_a_row_the_database_refuses_fails_only_that_project(client, session, db, monkeypatch):
    from sqlalchemy.exc import DataError
    apx = await new_project(client, "apex", "APX", "Lazerhal/apex-control")
    vlf = await new_project(client, "volt", "VLF", "Lazerhal/voltforge")
    apx_fake, vlf_fake = fake_github(), fake_github(repo="Lazerhal/voltforge")

    async def gh_api(path):
        return await (vlf_fake if "voltforge" in path else apx_fake)(path)
    monkeypatch.setattr(gi, "gh_api", gh_api)
    real_store = gi.store

    async def store(db_, project_id, repo, now, read, error):
        if str(project_id) == apx["id"]:
            raise DataError("insert", {}, Exception("value too long"))
        return await real_store(db_, project_id, repo, now, read, error)
    monkeypatch.setattr(gi, "store", store)
    assert await gi.ingest(session, NOW) == {"ok": 1, "failed": 1}
    stored = [str(r["project_id"]) for r in await db.fetch("select project_id from repo_activity")]
    assert stored == [vlf["id"]]


async def test_stored_text_fits_its_columns(client, session, db, monkeypatch):
    await new_project(client, "apex", "APX", "Lazerhal/apex-control")
    fake = fake_github(pulls=[dict(p, title="half \ud800", updated_at="2026-12-20T10:00:00Z")
                              for p in _pulls(1)])

    async def gh_api(path):
        answer = await fake(path)
        if path.lower() == "repos/lazerhal/apex-control":
            answer = dict(answer, visibility="v" * 40)
        return answer
    monkeypatch.setattr(gi, "gh_api", gh_api)
    assert await gi.ingest(session, NOW) == {"ok": 1, "failed": 0}
    row = await db.fetchrow("select visibility, open_prs from repo_activity")
    assert len(row["visibility"]) <= 20
    (pr,) = json.loads(row["open_prs"])
    assert pr["title"] == "half ?" and pr["updated_at"] == "2026-12-20T10:00:00+00:00"


def test_ci_deferred():
    assert gi.ci_deferred([{"ci": "success"}, {"ci": None, "ci_skipped": True}])
    assert not gi.ci_deferred([{"ci": "success"}])
    assert not gi.ci_deferred([{"ci": None}])  # past the 20, or no head commit: not a time limit
    assert not gi.ci_deferred(None)
    assert not gi.ci_deferred("odd")


async def test_a_repo_with_pr_ci_left_unread_goes_first_next_run(client, session, db, monkeypatch):
    apx = await new_project(client, "apex", "APX", "Lazerhal/apex-control")
    await new_project(client, "volt", "VLF", "Lazerhal/voltforge")
    apx_fake, vlf_fake = fake_github(), fake_github(repo="Lazerhal/voltforge")

    async def gh_api(path):
        return await (vlf_fake if "voltforge" in path else apx_fake)(path)
    monkeypatch.setattr(gi, "gh_api", gh_api)
    assert await gi.ingest(session, NOW) == {"ok": 2, "failed": 0}
    # APX was read last, but its PR CI was left unread by a time limit
    await db.execute("update repo_activity set checked_at = $1", NOW)
    await db.execute("update repo_activity set checked_at = $1, open_prs = $2::jsonb"
                     " where project_id::text = $3", NOW + timedelta(minutes=1),
                     json.dumps([{"number": 1, "ci": None, "ci_skipped": True}]), apx["id"])
    order = []
    real_read = gi.read_repo

    async def noting(repo, *args):
        order.append(repo)
        return await real_read(repo, *args)
    monkeypatch.setattr(gi, "read_repo", noting)
    assert await gi.ingest(session, NOW + timedelta(minutes=30)) == {"ok": 2, "failed": 0}
    assert order[0] == "Lazerhal/apex-control"
    # But not ahead of a repo left out for longer than one run
    await db.execute("update repo_activity set checked_at = $1, open_prs = $2::jsonb"
                     " where project_id::text = $3", NOW + timedelta(hours=2),
                     json.dumps([{"number": 1, "ci": None, "ci_skipped": True}]), apx["id"])
    await db.execute("update repo_activity set checked_at = $1 where project_id::text != $2",
                     NOW, apx["id"])
    order.clear()
    assert await gi.ingest(session, NOW + timedelta(hours=3)) == {"ok": 2, "failed": 0}
    assert order[0] == "Lazerhal/voltforge"


async def test_an_odd_search_answer_keeps_the_page_count(client, session, db, monkeypatch):
    await new_project(client, "apex", "APX", "Lazerhal/apex-control")
    fake = fake_github(pulls=_pulls(100))

    async def gh_api(path):
        if path.startswith("search/issues?"):
            return None  # JSON null
        return await fake(path)
    monkeypatch.setattr(gi, "gh_api", gh_api)
    assert await gi.ingest(session, NOW) == {"ok": 1, "failed": 0}
    row = await db.fetchrow("select open_pr_count, open_prs_capped from repo_activity")
    assert (row["open_pr_count"], row["open_prs_capped"]) == (100, True)


async def test_a_case_only_change_is_the_same_repo(client, session, db, monkeypatch):
    apx = await new_project(client, "apex", "APX", "Lazerhal/apex-control")
    monkeypatch.setattr(gi, "gh_api", fake_github())
    await gi.ingest(session, NOW)
    await client.patch(f"/api/projects/{apx['id']}", json={"github_repo": "lazerhal/Apex-Control"})
    github = (await client.get("/api/integrations")).json()["projects"][0]["github"]
    assert github["state"] != "waiting" and github["last_commit"]["sha"] == SHA

    async def down(path):
        raise gi.GitHubError("gh api failed: HTTP 502")
    monkeypatch.setattr(gi, "gh_api", down)
    await gi.ingest(session, NOW)
    row = await db.fetchrow("select repo, last_commit_sha, error from repo_activity")
    assert row["last_commit_sha"] == SHA and row["error"] == "gh api failed: HTTP 502"


async def test_manual_run_exits_1_when_nothing_was_read(client, monkeypatch):
    await new_project(client, "apex", "APX", "Lazerhal/apex-control")

    async def down(path):
        raise gi.GitHubError("gh api failed: HTTP 502")
    monkeypatch.setattr(gi, "gh_api", down)
    with pytest.raises(SystemExit) as e:
        await gi._main()
    assert e.value.code == 1


async def test_a_failed_read_keeps_the_last_good_data(client, session, db, monkeypatch):
    await new_project(client, "apex", "APX", "Lazerhal/apex-control")
    monkeypatch.setattr(gi, "gh_api", fake_github())
    await gi.ingest(session, NOW)

    async def down(path):
        raise gi.GitHubError("gh api failed: HTTP 502")
    monkeypatch.setattr(gi, "gh_api", down)
    later = NOW + timedelta(minutes=30)
    assert await gi.ingest(session, later) == {"ok": 0, "failed": 1}
    row = await db.fetchrow("select * from repo_activity")
    assert row["error"] == "gh api failed: HTTP 502" and row["checked_at"] == later
    assert row["ok_at"] == NOW and row["last_commit_sha"] == SHA and row["open_pr_count"] == 1


async def test_an_older_run_ending_last_does_not_write_over_a_newer_one(
        client, session, db, monkeypatch):
    await new_project(client, "apex", "APX", "Lazerhal/apex-control")
    monkeypatch.setattr(gi, "gh_api", fake_github())
    later = NOW + timedelta(minutes=30)
    await gi.ingest(session, later)  # the run that started later finishes first

    async def down(path):
        raise gi.GitHubError("gh api failed: HTTP 502")
    monkeypatch.setattr(gi, "gh_api", down)
    await gi.ingest(session, NOW)  # the one that started earlier ends last
    row = await db.fetchrow("select * from repo_activity")
    assert row["checked_at"] == later and row["error"] is None and row["last_commit_sha"] == SHA


async def test_an_unexpected_answer_is_logged_with_its_traceback(client, session, monkeypatch, caplog):
    await new_project(client, "apex", "APX", "Lazerhal/apex-control")

    async def odd(path):
        return {"default_branch": "main"} if path.lower() == "repos/lazerhal/apex-control" else 5
    monkeypatch.setattr(gi, "gh_api", odd)
    with caplog.at_level("WARNING", logger=gi.logger.name):
        assert await gi.ingest(session, NOW) == {"ok": 0, "failed": 1}
    hit = next(r for r in caplog.records if "unexpected answer" in r.getMessage())
    assert hit.exc_info is not None


async def test_a_changed_repo_drops_the_old_repos_data(client, session, db, monkeypatch):
    apx = await new_project(client, "apex", "APX", "Lazerhal/apex-control")
    monkeypatch.setattr(gi, "gh_api", fake_github())
    await gi.ingest(session, NOW)
    res = await client.patch(f"/api/projects/{apx['id']}", json={"github_repo": "Lazerhal/other"})
    assert res.status_code == 200, res.text

    async def missing(path):
        raise gi.GitHubError("GitHub has no such repo, or the gh login can't see it.")
    monkeypatch.setattr(gi, "gh_api", missing)
    await gi.ingest(session, NOW)
    row = await db.fetchrow("select * from repo_activity")
    assert row["repo"] == "Lazerhal/other" and row["error"].startswith("GitHub has no such repo")
    assert row["last_commit_sha"] is None and row["ok_at"] is None and row["open_pr_count"] is None


async def test_an_odd_answer_fails_one_repo_only(client, session, db, monkeypatch):
    await new_project(client, "apex", "APX", "Lazerhal/apex-control")
    await new_project(client, "volt", "VLF", "Lazerhal/voltforge")
    good = fake_github(repo="Lazerhal/voltforge")

    async def odd(path):
        if path == "repos/Lazerhal/apex-control":
            return ["not", "a", "repo"]
        return await good(path)
    monkeypatch.setattr(gi, "gh_api", odd)
    assert await gi.ingest(session, NOW) == {"ok": 1, "failed": 1}
    errors = dict(await db.fetch("select repo, error from repo_activity"))
    assert errors == {"Lazerhal/apex-control": "GitHub's answer was not in the shape expected.",
                      "Lazerhal/voltforge": None}


async def test_rows_go_when_the_repo_or_project_does(client, session, db, monkeypatch):
    apx = await new_project(client, "apex", "APX", "Lazerhal/apex-control")
    # The same repo, in other letter cases
    vlf = await new_project(client, "volt", "VLF", "lazerhal/Apex-Control")
    fake = fake_github()
    monkeypatch.setattr(gi, "gh_api", fake)
    assert await gi.ingest(session, NOW) == {"ok": 2, "failed": 0}
    assert sum(1 for c in fake.calls if c.lower() == "repos/lazerhal/apex-control") == 1  # read once
    assert await db.fetchval("select count(*) from repo_activity") == 2
    await client.patch(f"/api/projects/{vlf['id']}", json={"github_repo": None})
    await gi.ingest(session, NOW)
    assert await db.fetchval("select count(*) from repo_activity") == 1
    await client.delete(f"/api/projects/{apx['id']}")
    await gi.ingest(session, NOW)
    assert await db.fetchval("select count(*) from repo_activity") == 0


async def test_job_raises_only_when_every_repo_failed(client, monkeypatch):
    from src.config import get_settings
    await new_project(client, "apex", "APX", "Lazerhal/apex-control")

    async def down(path):
        raise gi.GitHubError("gh is not logged in for the user APEX runs as (gh auth login).")
    monkeypatch.setattr(gi, "gh_api", down)
    with pytest.raises(gi.GitHubError, match="None of the 1"):
        await gi.run_job()
    off = get_settings().model_copy(update={"github_ingest": False})
    monkeypatch.setattr(gi, "get_settings", lambda: off)
    await gi.run_job()  # off: reads nothing, so nothing fails


def test_the_job_is_listed():
    from src.scheduler.jobs import JOBS
    spec = next(s for s in JOBS if s.id == "github-ingest")
    assert spec.module == "sentinel" and spec.quiet
    assert spec.trigger(timezone.utc).interval == timedelta(minutes=gi.INTERVAL_MINUTES)


# ── GET /api/integrations ─────────────────────────────────────────

async def test_page_without_projects(client):
    res = await client.get("/api/integrations")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["projects"] == []
    assert body["github_ingest"] == {"enabled": True, "interval_minutes": 30, "last_checked_at": None}


async def test_needs_a_login(anon):
    assert (await anon.get("/api/integrations")).status_code == 401


async def test_page_states_services_and_github(client, session, db, monkeypatch):
    apx = await new_project(client, "apex", "APX", "https://github.com/Lazerhal/apex-control")
    await new_project(client, "games", "GGD")
    await new_project(client, "elsewhere", "DCL", "https://gitlab.com/a/b")
    await new_project(client, "volt", "VLF", "Lazerhal/voltforge")
    await db.execute(
        "insert into services (id, project_id, name, purpose, tier, status, criticality, dashboard_url) "
        "values (gen_random_uuid(), $1, 'Railway', 'hosting', 'hobby', 'active', 'critical', "
        "'https://railway.app/x'), (gen_random_uuid(), $1, 'cloudflare', 'dns', null, null, "
        "'important', 'javascript:alert(1)')", __import__("uuid").UUID(apx["id"]))
    monkeypatch.setattr(gi, "gh_api", fake_github())
    real_now = datetime.now(timezone.utc)
    await gi.ingest(session, real_now)  # voltforge fails: the fake knows only apex-control
    res = await client.get("/api/integrations")
    assert res.status_code == 200, res.text
    body = res.json()
    assert [p["project"]["key"] for p in body["projects"]] == ["APX", "DCL", "GGD", "VLF"]
    by_key = {p["project"]["key"]: p for p in body["projects"]}
    github = by_key["APX"]["github"]
    assert github["state"] == "ok" and github["repo"] == "Lazerhal/apex-control"
    assert github["url"] == "https://github.com/Lazerhal/apex-control"
    assert github["last_commit"]["url"] == f"https://github.com/Lazerhal/apex-control/commit/{SHA}"
    assert github["ci"] == "success" and github["commits_7d"] == 1 and not github["commits_7d_capped"]
    assert github["open_prs"][0]["url"] == "https://github.com/Lazerhal/apex-control/pull/82"
    assert github["open_prs"][0]["ci"] == "pending"
    assert [s["name"] for s in by_key["APX"]["services"]] == ["cloudflare", "Railway"]
    assert by_key["APX"]["services"][1]["dashboard_url"] == "https://railway.app/x"
    assert by_key["APX"]["services"][0]["dashboard_url"] is None  # not a web address
    assert by_key["GGD"]["github"] == {**by_key["GGD"]["github"], "state": "not_set", "repo": None}
    assert by_key["DCL"]["github"]["state"] == "unsupported"
    assert by_key["VLF"]["github"]["state"] == "error"
    assert by_key["VLF"]["github"]["error"].startswith("GitHub has no such repo")
    assert body["github_ingest"]["last_checked_at"] is not None


async def test_page_says_waiting_and_stale(client, session, db, monkeypatch):
    apx = await new_project(client, "apex", "APX", "Lazerhal/apex-control")
    github = lambda: client.get("/api/integrations")  # noqa: E731
    assert (await github()).json()["projects"][0]["github"]["state"] == "waiting"
    monkeypatch.setattr(gi, "gh_api", fake_github())
    await gi.ingest(session, datetime.now(timezone.utc) - gi.STALE_AFTER - timedelta(minutes=1))
    assert (await github()).json()["projects"][0]["github"]["state"] == "stale"
    # Read, then the project's repo changed: the old read says nothing about the new one
    await client.patch(f"/api/projects/{apx['id']}", json={"github_repo": "Lazerhal/voltforge"})
    assert (await github()).json()["projects"][0]["github"]["state"] == "waiting"


async def test_page_skips_stored_prs_in_another_shape(client, session, db, monkeypatch):
    await new_project(client, "apex", "APX", "Lazerhal/apex-control")
    monkeypatch.setattr(gi, "gh_api", fake_github())
    await gi.ingest(session, datetime.now(timezone.utc))
    await db.execute("""update repo_activity set commits_7d = 100, ci_state = 'weird',
                        open_prs = '[{"number": "1"}, 5, {"number": 7, "title": null,
                        "updated_at": "nonsense", "ci": "odd"}]'::jsonb""")
    github = (await client.get("/api/integrations")).json()["projects"][0]["github"]
    assert github["commits_7d_capped"] and github["ci"] is None
    assert github["open_prs"] == [{"number": 7, "title": "", "author": None, "draft": False,
                                   "updated_at": None, "ci": None, "ci_carried": False,
                                   "url": "https://github.com/Lazerhal/apex-control/pull/7"}]
