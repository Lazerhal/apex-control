"""Handoffs that APEX writes itself, with a real database and a real git repo."""
import json
import os
import subprocess
from datetime import datetime, timedelta, timezone

import pytest

from src.scribe import handoff as auto
from src.scribe.store import zone

DOCS = {
    "tech-stack": {"hosting": ["This PC"], "language_versions": {"python": "3.12"},
                   "notable_dependencies": []},
    "local-run": {"prerequisites": [], "run_steps": ["run it"], "environment_file": ".env"},
    "environment-variables": {"variables": []}, "services-integrations": {"services": []},
    "what-works": {"working_features": ["It starts"]}, "known-issues": {"issues": []},
    "task-backlog": {"tasks": []}, "decision-log": {"decisions": []},
}


@pytest.fixture(autouse=True)
def base(tmp_path, monkeypatch):
    from src.config import get_settings
    monkeypatch.setattr(get_settings(), "scribe_docs_dir", str(tmp_path / "docs"))
    return tmp_path / "docs"


class Repo:
    def __init__(self, path):
        self.path = path
        path.mkdir()
        self.git("init", "-q", "-b", "main")

    def git(self, *arguments, when=None):
        when = (when or datetime.now(timezone.utc)).isoformat()
        subprocess.run(["git", "-C", str(self.path), "-c", "user.name=t", "-c", "user.email=t@t",
                        "-c", "commit.gpgsign=false", *arguments], check=True, capture_output=True,
                       env={"PATH": os.environ["PATH"], "HOME": str(self.path),
                            "GIT_COMMITTER_DATE": when, "GIT_AUTHOR_DATE": when})

    def commit(self, message, when=None):
        self.git("commit", "-q", "--allow-empty", "-m", message, when=when)

    def merge(self, number, title):
        self.git("checkout", "-q", "-b", f"b{number}")
        self.commit("a step on the branch")
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--no-ff", f"b{number}", "-m",
                 f"Merge pull request #{number} from Lazerhal/b{number}\n\n{title}")


@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path / "repo")


@pytest.fixture
async def project(client, db, repo):
    res = await client.post("/api/projects", json={
        "name": "APEX Control", "type": "infrastructure", "key": "APX", "stage": "active-development",
        "short_description": "Runs projects", "github_repo": "https://github.com/a/b",
        "local_path": str(repo.path)})
    assert res.status_code == 201, res.text
    await db.execute("update projects set metadata = $1", json.dumps({"docs": DOCS}))
    return res.json()


@pytest.fixture
def make(client, project):
    async def make(status=201):
        res = await client.post(f"/api/projects/{project['id']}/handoffs/auto")
        assert res.status_code == status, res.text
        return res.json()
    return make


async def add_task(client, project, title, **changes):
    url = f"/api/projects/{project['id']}/tasks"
    task = (await client.post(url, json={"title": title})).json()
    if changes:
        res = await client.patch(f"{url}/{task['id']}", json=changes)
        assert res.status_code == 200, res.text


async def test_a_handoff_from_everything_that_happened(client, db, project, repo, make, base):
    repo.commit("Long ago", when=datetime.now(timezone.utc) - timedelta(days=20))
    repo.merge(50, "Austin passes messages on")
    repo.commit("Fix a typo")
    await add_task(client, project, "Finished", status="done")
    await add_task(client, project, "Later", priority="low")
    await add_task(client, project, "Now", priority="high", description="Start in\nbot.py")
    await add_task(client, project, "Stuck", priority="critical", blocked_by=["a key"])
    await client.post(f"/api/projects/{project['id']}/notes", json={"content": "Remember\nthis"})
    made = await make()
    assert made["session_tool"] == "APEX (automatic)"
    done = made["what_was_done"].splitlines()
    assert "- PR #50 merged: Austin passes messages on" in done
    assert "- Commit: Fix a typo" in done
    assert "- Task T-001 done: Finished" in done and "- Note: Remember this" in done
    assert "a step on the branch" not in made["what_was_done"]
    assert "Long ago" not in made["what_was_done"]
    assert made["what_remains"].splitlines() == [
        "- T-004 (critical): Stuck", "- T-003 (high): Now", "- T-002 (low): Later"]
    assert made["what_is_blocked"] == "- T-004 (critical): Stuck, waiting for a key"
    assert made["next_model_should"] == "Start with T-003 (high): Now.\nStart in bot.py"
    assert "PR #50 merged" in (base / "APX/docs/handoff.md").read_text()
    assert await db.fetchval("select sync_status from doc_sync_states") == "in_sync"
    event = await db.fetchrow("select * from events where kind = 'handoff.created'")
    assert event["module"] == "scribe" and "typo" not in event["payload"]


async def test_nothing_new_gives_no_handoff(db, repo, make):
    repo.commit("First")
    await make()
    assert (await make(409))["detail"] == "Nothing happened since the last handoff"
    assert await db.fetchval("select count(*) from handoffs") == 1


async def test_a_session_handoff_is_quoted_and_not_replaced(client, db, project, repo, make):
    repo.commit("Before")
    url = f"/api/projects/{project['id']}/handoffs"
    await client.post(url, json={"session_tool": "Claude Code", "what_was_done": "Before",
                                 "what_remains": "The hard part", "next_model_should": "Read the plan"})
    await make(409)  # the commit was before it
    await db.execute("update handoffs set created_at = created_at - interval '1 day', "
                     "session_date = session_date - 1")
    await make()
    await add_task(client, project, "Next")
    await client.post(f"/api/projects/{project['id']}/notes", json={"content": "More"})
    made = await make()
    day = datetime.now(zone()).date() - timedelta(days=1)
    quote = f"From the handoff of {day} (Claude Code):\n"
    assert made["what_remains"] == f"- T-001 (medium): Next\n\n{quote}The hard part"
    assert made["next_model_should"] == f"Start with T-001 (medium): Next.\n\n{quote}Read the plan"
    assert made["what_is_blocked"] == "Nothing that APEX knows of"
    await db.execute("update handoffs set created_at = created_at - interval '31 days'")
    await client.post(f"/api/projects/{project['id']}/notes", json={"content": "Even more"})
    assert "hard part" not in (await make())["what_remains"]


async def test_a_handoff_written_in_the_file_comes_first(db, repo, make, base, project, client):
    repo.commit("Work")
    await client.post(f"/api/projects/{project['id']}/docs/sync")
    file = base / "APX/docs/handoff.md"
    text = file.read_text()
    for title, answer in (("Last session tool", "Claude Code"), ("What was done", "Work"),
                          ("What remains", "Little"), ("What is blocked", "Nothing"),
                          ("Next model should", "Go on")):
        text = text.replace(f"### {title}\n\n*Missing*", f"### {title}\n\n{answer}")
    file.write_text(text)
    await make(409)
    assert [h["session_tool"] for h in await db.fetch("select * from handoffs")] == ["Claude Code"]


async def test_no_handoff_while_a_needed_section_is_empty(db, repo, make):
    repo.commit("Work")
    kept = {k: v for k, v in DOCS.items() if k not in ("local-run", "decision-log")}
    await db.execute("update projects set metadata = $1", json.dumps({"docs": kept}))
    assert (await make(409))["detail"] == "These documents are still empty: Local run, Decision log"
    assert await db.fetchval("select count(*) from handoffs") == 0
    assert "Local run" in await db.fetchval("select payload::text from events where kind = 'handoff.refused'")


async def test_a_secret_is_left_out(db, client, project, repo, make):
    repo.commit("Use ghp_" + "a1B2" * 9)
    repo.commit("Fine")
    # Cut off where it would no longer look like one
    await client.post(f"/api/projects/{project['id']}/notes", json={
        "content": "x" * 165 + " postgres://app:Passw0rd99@db"})
    await db.execute("insert into decisions (id, project_id, title, context, decision_made, rationale, "
                     "made_by) values (gen_random_uuid(), $1, 'The token', 'c', 'abcdef0123456789', "
                     "'r', 'me')", project["id"])
    await client.post(f"/api/projects/{project['id']}/handoffs", json={
        "session_tool": "x", "what_was_done": "a", "what_remains": "y" * 1480 + " sk-" + "a1B2" * 9,
        "next_model_should": "c"})
    await db.execute("update handoffs set created_at = created_at - interval '1 hour'")
    made = await make()
    assert "- Commit: Fine" in made["what_was_done"]
    assert made["what_was_done"].count(auto.LEFT_OUT) == 3
    assert auto.LEFT_OUT in made["what_remains"]
    assert not [s for s in ("a1B2", "Passw0rd", "abcdef01") if s in json.dumps(made)]


async def change_request(client, db, status, number_text):
    made = (await client.post("/api/change-requests", json={"project": "APX", "text": number_text})).json()
    await db.execute("update change_requests set status = $1, pr_url = 'https://x/pull/7' where key = $2",
                     status, made["key"])


async def test_change_requests(client, db, project, make):
    for status in ("merged", "review", "failed", "queued", "cancelled"):
        await change_request(client, db, status, f"The {status} one")
    made = await make()
    assert made["what_was_done"].splitlines() == [
        "- APX-1 merged: The merged one (https://x/pull/7)",
        "- APX-2 built, its PR is open: The review one (https://x/pull/7)"]
    assert made["what_remains"].splitlines() == ["- APX-2 is review: The review one",
                                                 "- APX-4 is queued: The queued one"]
    assert made["what_is_blocked"] == "- APX-3 failed: The failed one"
    assert made["next_model_should"] == "See whether APX-2 can be merged: https://x/pull/7."


async def test_decisions_and_issues(db, project, make):
    for description, severity, status, resolved in (
            ("Leaks", "critical", "open", None), ("Slow", "low", "open", None),
            ("Fixed", "critical", "resolved", datetime.now(timezone.utc))):
        await db.execute("insert into known_issues (id, project_id, description, severity, type, "
                         "fix_status, resolved_at) values (gen_random_uuid(), $1, $2, $3, 'bug', $4, $5)",
                         project["id"], description, severity, status, resolved)
    await db.execute("insert into decisions (id, project_id, title, context, decision_made, rationale, "
                     "made_by) values (gen_random_uuid(), $1, 'Where', 'c', 'On this PC', 'r', 'me')",
                     project["id"])
    made = await make()
    assert made["what_was_done"].splitlines() == ["- Issue solved: Fixed", "- Decided: Where: On this PC"]
    assert made["what_is_blocked"] == "- Critical issue: Leaks"
    assert made["what_remains"] == "There are no open tasks in APEX."
    assert "Ask the owner" in made["next_model_should"]


async def test_a_long_list_is_cut(client, project, repo, make):
    for n in range(30):
        repo.commit(f"Commit {n} " + "x" * 300)
    await add_task(client, project, "Not pushed out", status="done")
    lines = (await make())["what_was_done"].splitlines()
    assert lines[25:] == ["- and 5 more", "- Task T-001 done: Not pushed out"]
    assert all(len(line) <= 202 for line in lines)


async def test_every_commit_is_counted(repo, make):
    for n in range(205):
        repo.commit(f"Commit {n}")
    assert (await make())["what_was_done"].endswith("- and 180 more")


async def test_a_task_finished_again_is_named_again(client, db, project, make):
    await add_task(client, project, "One", status="done")
    await make()
    url = f"/api/projects/{project['id']}/tasks/{await db.fetchval('select id from tasks')}"
    await client.patch(url, json={"title": "One, renamed"})
    await make(409)
    for status in ("open", "done"):
        assert (await client.patch(url, json={"status": status})).status_code == 200
    assert (await make())["what_was_done"] == "- Task T-001 done: One, renamed"


async def test_a_secret_in_a_pr_link_is_left_out(client, db, project, make):
    await change_request(client, db, "review", "One")
    await db.execute("update change_requests set pr_url = 'https://me:' || 'hunter22@x.example/7'")
    made = await make()
    assert made["next_model_should"] == f"See whether APX-1 can be merged: {auto.LEFT_OUT}."
    assert "hunter22" not in str(made)


@pytest.mark.parametrize("path", [None, "/nowhere/at/all", "/tmp"])
async def test_no_repo_is_fine(client, db, project, make, path):
    await db.execute("update projects set local_path = $1", path)
    await client.post(f"/api/projects/{project['id']}/notes", json={"content": "Only this"})
    assert (await make())["what_was_done"] == "- Note: Only this"


async def test_git_only_reads(repo):
    repo.commit("One")
    (repo.path / "file").write_text("x")
    before = {p: p.stat().st_mtime_ns for p in repo.path.rglob("*")}
    since = datetime.now(timezone.utc) - timedelta(days=1)
    lines, (head,), newer = await auto.commits(str(repo.path), "main", since)
    assert lines == ["Commit: One"] and len(head) == 40 and newer
    assert await auto.commits(str(repo.path), "--output=/tmp/x", since) == ([], [], False)
    # Commits that are gone, or no commits at all: by time
    for covered in (["0" * 40], ["--output=/tmp/x"]):
        assert (await auto.commits(str(repo.path), "main", since, covered))[0] == lines
    assert {p: p.stat().st_mtime_ns for p in repo.path.rglob("*")} == before


async def test_git_that_hangs_is_stopped(repo, monkeypatch, tmp_path):
    (tmp_path / "git").write_text("#!/bin/sh\nexec sleep 60\n")
    (tmp_path / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setattr(auto, "GIT_TIMEOUT_SECONDS", 0.3)
    with pytest.raises(auto.GitFailed):
        await auto.commits(str(repo.path), "main", datetime.now(timezone.utc))


async def test_when_git_fails_the_commits_wait_for_the_next_handoff(client, project, repo, make,
                                                                    monkeypatch):
    repo.commit("Not to be lost")
    await client.post(f"/api/projects/{project['id']}/notes", json={"content": "x"})
    real = auto._git

    async def broken(folder, *arguments):
        if arguments[0] == "log":
            raise auto.GitFailed("no answer in time")
        return await real(folder, *arguments)
    monkeypatch.setattr(auto, "_git", broken)
    assert "no answer in time" in (await make(409))["detail"]
    monkeypatch.setattr(auto, "_git", real)
    assert "Not to be lost" in (await make())["what_was_done"]


async def test_a_merge_pulled_after_a_session_handoff_is_not_missed(client, db, project, repo, make):
    # Apart in time: the clock of a virtual machine may step back a little between two of them
    apart = "update handoffs set created_at = created_at - interval '1 minute'"
    repo.commit("First")
    await make()
    await db.execute(apart)
    await client.post(f"/api/projects/{project['id']}/handoffs", json={
        "session_tool": "Claude Code", "what_was_done": "a", "what_remains": "b",
        "next_model_should": "c"})
    repo.commit("Pulled later", when=datetime.now(timezone.utc) - timedelta(hours=2))
    await make(409)  # no reason for a new one by itself
    await db.execute(apart)
    await client.post(f"/api/projects/{project['id']}/notes", json={"content": "x"})
    assert "- Commit: Pulled later" in (await make())["what_was_done"]


async def test_a_session_that_leaves_apex_as_the_tool_is_quoted_too(db, client, project, repo, make, base):
    repo.commit("Work")
    await make()
    file = base / "APX/docs/handoff.md"
    file.write_text(file.read_text().replace("There are no open tasks in APEX.", "The hard part"))
    await client.post(f"/api/projects/{project['id']}/docs/sync")
    assert [h["session_tool"] for h in await db.fetch("select * from handoffs order by created_at")] == [
        "APEX (automatic)", "Not given"]
    await client.post(f"/api/projects/{project['id']}/notes", json={"content": "x"})
    made = await make()
    assert "(Not given):\nThe hard part" in made["what_remains"]


async def test_a_handoff_in_the_file_with_a_mistake_is_waited_for(db, client, project, repo, make, base):
    repo.commit("Work")
    await make()
    file = base / "APX/docs/handoff.md"
    text = file.read_text()
    file.write_text(text.replace("There are no open tasks in APEX.", "*Missing*"))
    await client.post(f"/api/projects/{project['id']}/notes", json={"content": "x"})
    detail = (await make(409))["detail"]
    assert "What remains: is missing" in detail
    file.write_text(text.replace("There are no open tasks in APEX.", "Filled in"))
    await make(409)  # read in now, and nothing happened after it
    assert "Filled in" in [h["what_remains"] for h in await db.fetch("select * from handoffs")]


async def test_a_task_finished_in_a_file_is_not_missed(db, client, project, make):
    await add_task(client, project, "One", status="done")
    await make()
    await add_task(client, project, "Two", status="done")
    # As the sync stores it: the day, at noon
    await db.execute("update tasks set completed_at = now() - interval '6 hours'")
    assert (await make())["what_was_done"] == "- Task T-002 done: Two"


async def test_a_change_request_is_named_once_per_step(db, client, project, make):
    await change_request(client, db, "review", "One")
    await make()
    await db.execute("update change_requests set status = 'approved', updated_at = now()")
    await make(409)
    await db.execute("update change_requests set status = 'merged', updated_at = now()")
    assert "APX-1 merged" in (await make())["what_was_done"]


async def test_a_handoff_is_not_a_change_to_the_project(db, project, repo, make):
    repo.commit("Work")
    before = await db.fetchval("select updated_at from projects")
    await make()
    assert await db.fetchval("select updated_at from projects") == before


async def test_a_handoff_that_can_not_be_put_in_its_file_yet_is_made(db, project, repo, make, monkeypatch):
    repo.commit("Work")
    real, calls = auto.sync_project, []

    async def sync(project_id):
        calls.append(project_id)
        if len(calls) == 2:
            raise OSError("disk full")
        return await real(project_id)
    monkeypatch.setattr(auto, "sync_project", sync)
    await make()
    assert len(calls) == 2 and await db.fetchval("select count(*) from handoffs") == 1


async def test_a_merge_that_came_into_the_checkout_late_is_not_missed(client, db, project, repo, make):
    repo.commit("First")
    await make()
    repo.commit("Merged before that handoff, pulled after it",
                when=datetime.now(timezone.utc) - timedelta(hours=9))
    assert (await make())["what_was_done"] == "- Commit: Merged before that handoff, pulled after it"
    await make(409)


async def test_the_job_covers_projects_in_work_only(client, db, project, repo, monkeypatch):
    repo.commit("Work")
    other = (await client.post("/api/projects", json={"name": "Idea", "type": "idea", "key": "IDE",
                                                      "stage": "idea"})).json()
    await client.post(f"/api/projects/{other['id']}/notes", json={"content": "x"})
    await auto.write_handoffs()
    assert [str(h["project_id"]) for h in await db.fetch("select * from handoffs")] == [project["id"]]

    async def broken(project_id):
        raise OSError("no")
    monkeypatch.setattr(auto, "sync_project", broken)
    with pytest.raises(RuntimeError, match="1 of 1"):
        await auto.write_handoffs()


async def test_unknown_project_and_no_login(client, anon, project):
    nowhere = "/api/projects/00000000-0000-0000-0000-000000000000/handoffs/auto"
    assert (await client.post(nowhere)).status_code == 404
    assert (await anon.post(f"/api/projects/{project['id']}/handoffs/auto")).status_code in (401, 403)


def test_the_job_is_registered():
    from src.scheduler.jobs import JOBS
    assert "auto-handoff" in [job.id for job in JOBS]
