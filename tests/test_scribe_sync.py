"""Scribe's sync between the database and the files, with a real database and real files."""
import asyncio
import json
import time
from datetime import date, datetime, timedelta, timezone
from datetime import time as dt_time
from pathlib import Path

import pytest

from src.db.models import Project
from src.scribe import sync
from src.scribe import store
from src.scribe.store import too_big, zone
from tests.test_projects import with_a_removed_projects_key

MISSING = "*Missing*"


@pytest.fixture
def base(tmp_path, monkeypatch):
    from src.config import get_settings
    monkeypatch.setattr(get_settings(), "scribe_docs_dir", str(tmp_path / "docs"))
    return tmp_path / "docs"


class Docs:
    """One project: its files, its rows and its syncs."""

    def __init__(self, client, db, project, folder: Path):
        self.client, self.db, self.project, self.folder = client, db, project, folder
        self.url = f"/api/projects/{project['id']}"

    async def sync(self):
        res = await self.client.post(f"{self.url}/docs/sync")
        assert res.status_code == 200, res.text
        return res.json()

    def read(self, path):
        return (self.folder / path).read_text()

    def write(self, path, text):
        (self.folder / path).parent.mkdir(parents=True, exist_ok=True)
        (self.folder / path).write_text(text)

    def edit(self, path, old, new):
        text = self.read(path)
        assert old in text, text
        self.write(path, text.replace(old, new, 1))

    async def task(self, **values):
        res = await self.client.post(f"{self.url}/tasks", json={"title": "Task", **values})
        assert res.status_code == 201, res.text
        return res.json()

    async def rows(self, table, columns="*"):
        return [dict(row) for row in await self.db.fetch(
            f"select {columns} from {table} order by created_at")]


@pytest.fixture
async def docs(client, db, base):
    res = await client.post("/api/projects", json={
        "name": "APEX Control", "type": "infrastructure", "key": "APX",
        "stage": "active-development", "short_description": "Runs the projects",
        "github_repo": "https://github.com/Lazerhal/apex-control"})
    assert res.status_code == 201, res.text
    return Docs(client, db, res.json(), base / "APX")


# ── Writing ───────────────────────────────────────────────────────

async def test_the_first_sync_writes_the_files_and_the_score(docs, db):
    await docs.task(title="Fix the header", priority="high")
    result = await docs.sync()
    assert result["sync_status"] == "in_sync" and result["sync_details"] == []
    assert result["folder"] == str(docs.folder)
    assert "| T-001 | Fix the header |" in docs.read("docs/tasks.md")
    assert "Runs the projects" in docs.read("docs/project-overview.md")
    assert "Runs the projects" in docs.read("APEX.md")
    assert MISSING in docs.read("docs/handoff.md")
    assert 0 < result["score"] < 85
    missing = {m["section"]: m["fields"] for m in result["missing"]}
    assert "What was done" in missing["Handoff"] and "Task backlog" not in missing
    project = (await docs.client.get(docs.url)).json()
    assert project["completeness_score"] == result["score"]
    state = await db.fetchrow("select * from doc_sync_states")
    assert state["last_sync_check"] and state["last_markdown_write"] and state["last_db_write"]
    assert (docs.folder.parent.stat().st_mode & 0o777) == 0o700


async def test_a_second_sync_changes_nothing(docs, db):
    await docs.sync()
    before = await db.fetchrow("select * from doc_sync_states")
    updated = await db.fetchval("select updated_at from projects")
    times = {p: p.stat().st_mtime_ns for p in docs.folder.rglob("*.md")}
    await docs.sync()
    after = await db.fetchrow("select * from doc_sync_states")
    assert after["last_markdown_write"] == before["last_markdown_write"]
    assert after["last_db_write"] == before["last_db_write"]
    assert after["last_sync_check"] > before["last_sync_check"]
    assert await db.fetchval("select updated_at from projects") == updated
    assert {p: p.stat().st_mtime_ns for p in docs.folder.rglob("*.md")} == times


async def test_the_score_is_not_a_change_to_the_project(docs, db):
    updated = await db.fetchval("select updated_at from projects")
    assert (await docs.sync())["score"] > 0
    assert await db.fetchval("select updated_at from projects") == updated


async def test_a_change_in_apex_goes_to_the_file(docs):
    await docs.sync()
    await docs.client.patch(docs.url, json={"status_note": "Building Scribe"})
    await docs.sync()
    assert "Building Scribe" in docs.read("docs/project-overview.md")


async def test_a_file_that_is_gone_is_written_again(docs):
    await docs.sync()
    (docs.folder / "docs/tasks.md").unlink()
    assert (await docs.sync())["sync_status"] == "in_sync"
    assert (docs.folder / "docs/tasks.md").exists()


async def test_old_and_cancelled_tasks_are_left_out(docs, db):
    for title in ("Open", "Done", "Long ago", "Cancelled"):
        task = await docs.task(title=title)
        if title != "Open":
            await docs.client.patch(f"{docs.url}/tasks/{task['id']}",
                                    json={"status": "cancelled" if title == "Cancelled" else "done"})
    await db.execute("update tasks set completed_at = now() - interval '40 days' where title = 'Long ago'")
    await docs.sync()
    text = docs.read("docs/tasks.md")
    assert "Open" in text and "Done" in text
    assert "Long ago" not in text and "Cancelled" not in text


async def test_a_secret_is_not_written_out(docs):
    await docs.client.patch(docs.url, json={"status_note": "AWS_SECRET_ACCESS_KEY=abcdef0123456789xyz"})
    result = await docs.sync()
    assert result["sync_status"] == "db_ahead"
    assert any("project-overview.md: not written" in d for d in result["sync_details"])
    assert not (docs.folder / "docs/project-overview.md").exists()
    assert not (docs.folder / "APEX.md").exists()
    assert (docs.folder / "docs/tasks.md").exists()
    assert "abcdef0123456789xyz" not in json.dumps(result)


async def test_the_folder_gets_the_key_once_there_is_one(client, db, project, base):
    without = Docs(client, db, project, base / project["apex_id"])
    await without.sync()
    without.edit("docs/project-overview.md", MISSING, "Edited before it had a key")
    await client.patch(without.url, json={"key": "DEMO"})
    assert (await client.get(f"{without.url}/docs")).json()["sync_status"] == "db_ahead"
    await without.sync()
    assert not without.folder.exists()
    assert "Edited before it had a key" in (base / "DEMO/docs/project-overview.md").read_text()


# ── Reading changes in ────────────────────────────────────────────

async def test_a_changed_field_is_read_in(docs, db):
    await docs.sync()
    docs.edit("docs/project-overview.md", f"### Goal\n\n{MISSING}", "### Goal\n\nRun itself")
    result = await docs.sync()
    assert result["sync_status"] == "in_sync"
    assert (await docs.client.get(docs.url)).json()["goal"] == "Run itself"
    event = await db.fetchrow("select * from events where kind = 'docs.read_in'")
    assert event["module"] == "scribe"
    assert json.loads(event["payload"])["files"] == ["docs/project-overview.md"]
    assert "Run itself" not in event["payload"]


async def test_fields_without_a_column_are_kept_too(docs, db):
    before = (await docs.sync())["score"]
    docs.edit("docs/tech-stack.md", f"### Language versions\n\n{MISSING}",
              "### Language versions\n\n- python: 3.10\n- node: 24")
    docs.edit("docs/tech-stack.md", f"### Hosting\n\n{MISSING}", "### Hosting\n\nNone")
    result = await docs.sync()
    assert result["sync_status"] == "in_sync" and result["score"] > before
    kept = json.loads(await db.fetchval("select metadata from projects"))["docs"]["tech-stack"]
    assert kept == {"language_versions": {"python": "3.10", "node": "24"}, "hosting": []}
    docs.edit("docs/tech-stack.md", "### Hosting\n\nNone", f"### Hosting\n\n{MISSING}")
    await docs.sync()
    kept = json.loads(await db.fetchval("select metadata from projects"))["docs"]["tech-stack"]
    assert "hosting" not in kept
    assert "3.10" in docs.read("docs/tech-stack.md")


async def test_none_is_kept_for_a_table_without_rows(docs, db):
    await docs.sync()
    docs.edit("docs/known-issues.md", MISSING, "None")
    result = await docs.sync()
    assert "Known issues" not in {m["section"] for m in result["missing"]}
    assert "None" in docs.read("docs/known-issues.md")
    docs.edit("docs/known-issues.md", "None", "|Description|Severity|Type|Fix status|\n|-|-|-|-|\n"
              "|It leaks|high|bug|open|\n|It is slow|low|performance|open|")
    result = await docs.sync()
    assert result["sync_status"] == "in_sync", result
    assert [(i["description"], i["severity"]) for i in await docs.rows("known_issues")] == [
        ("It leaks", "high"), ("It is slow", "low")]


async def test_rows_are_added_changed_and_finished(docs):
    await docs.task(title="First")
    await docs.task(title="Second", description="Keep | this")
    await docs.sync()
    text = docs.read("docs/tasks.md").rstrip("\n").replace("First", "First one")
    columns = text.splitlines()[-1].count("|") - text.splitlines()[-1].count("\\|") - 1
    text += "\n|  | Third |  | low | bug |" + "  |" * (columns - 5) + "\n"
    docs.write("docs/tasks.md", text)
    result = await docs.sync()
    assert result["sync_status"] == "in_sync", result
    tasks = {t["apex_task_id"]: t for t in await docs.rows("tasks")}
    assert [tasks[i]["title"] for i in ("T-001", "T-002", "T-003")] == ["First one", "Second", "Third"]
    assert tasks["T-002"]["description"] == "Keep | this"
    assert tasks["T-003"]["status"] == "open"
    today = datetime.now(zone()).date()
    assert tasks["T-003"]["created_at"].astimezone(zone()).date() == today
    # Finished in the file
    line = next(line for line in docs.read("docs/tasks.md").splitlines() if "T-003" in line)
    docs.edit("docs/tasks.md", line, _with_last_cell(line, str(today)))
    await docs.sync()
    task = next(t for t in await docs.rows("tasks") if t["apex_task_id"] == "T-003")
    assert task["status"] == "done" and task["completed_at"]


def _with_last_cell(line, text):
    return line.rstrip().removesuffix("|").rstrip().removesuffix("|") + f"| {text} |"


async def test_a_new_row_gets_a_number_that_no_hidden_row_has(docs):
    for title in ("a", "b"):
        task = await docs.task(title=title)
        await docs.client.patch(f"{docs.url}/tasks/{task['id']}", json={"status": "cancelled"})
    await docs.sync()
    docs.edit("docs/tasks.md", MISSING, "|Title|Priority|Type|\n|-|-|-|\n|c|low|bug|\n|d|low|bug|")
    await docs.sync()
    assert [t["apex_task_id"] for t in await docs.rows("tasks")][2:] == ["T-003", "T-004"]


async def test_a_row_added_today_comes_after_the_ones_made_earlier_today(docs, db, monkeypatch):
    # In the afternoon, whatever the time of the run: noon would put the new row first
    day = datetime.now(zone()).date()
    earlier, later = (datetime.combine(day, dt_time(hour), zone()) for hour in (13, 14))
    await docs.task(title="a")
    await db.execute("update tasks set created_at = $1 where title = 'a'", earlier)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return later.astimezone(tz)
    monkeypatch.setattr(store, "datetime", Clock)
    await docs.sync()
    row = next(line for line in docs.read("docs/tasks.md").splitlines() if "| a |" in line)
    docs.edit("docs/tasks.md", row, row + "\n|  | b |  | low | bug |  |  |  |  |  |")
    assert (await docs.sync())["sync_status"] == "in_sync"
    tasks = await docs.rows("tasks", "title, created_at")
    assert [(t["title"], t["created_at"]) for t in tasks] == [("a", earlier), ("b", later)]


async def test_a_renamed_row_is_the_same_row(docs, db):
    await docs.sync()
    docs.edit("docs/integrations.md", MISSING,
              "|Name|Purpose|Tier|Monthly cost USD|Criticality|\n|-|-|-|-|-|\n"
              "|Supabase|Database|Free|0|critical|\n|Render|Hosting|Free|7.505|important|")
    result = await docs.sync()
    assert result["sync_status"] == "in_sync", result
    first = {s["name"]: s["id"] for s in await docs.rows("services")}
    docs.edit("docs/integrations.md", "Supabase", "Neon")
    assert (await docs.sync())["sync_status"] == "in_sync"
    rows = {s["name"]: s["id"] for s in await docs.rows("services")}
    assert rows == {"Neon": first["Supabase"], "Render": first["Render"]}
    # Amounts are in the file as the database rounded them
    before = docs.read("docs/integrations.md")
    await docs.sync()
    assert docs.read("docs/integrations.md") == before


async def test_environment_variables_by_name_only(docs):
    await docs.sync()
    table = "|Name|Purpose|Required|Stored in|\n|-|-|-|-|\n|API_KEY|Calls|yes|{}|"
    docs.edit("docs/environment-variables.md", MISSING,
              table.format("sk-" + "abcdefgh12345678abcd"))
    result = await docs.sync()
    assert result["sync_status"] == "markdown_ahead"
    assert "key, token or password" in result["sync_details"][0]
    assert "abcdefgh12345678abcd" not in json.dumps(result)
    assert await docs.rows("env_var_requirements") == []
    docs.edit("docs/environment-variables.md", "sk-abcdefgh12345678abcd", ".env")
    assert (await docs.sync())["sync_status"] == "in_sync"
    (row,) = await docs.rows("env_var_requirements")
    assert (row["var_name"], row["required"], row["sensitive"]) == ("API_KEY", True, True)


async def test_a_type_with_its_own_table(client, db, base):
    made = (await client.post("/api/projects", json={"name": "Cuts", "type": "saas", "key": "DCL"})).json()
    docs = Docs(client, db, made, base / "DCL")
    await docs.sync()
    docs.edit("docs/saas-extension.md", f"### Churn risks\n\n{MISSING}", "### Churn risks\n\n- Price")
    assert (await docs.sync())["sync_status"] == "in_sync"
    row = await db.fetchrow("select * from project_ext_saas")
    assert row["churn_risks"] == ["Price"]
    # Not the columns' defaults
    assert [row[c] for c in ("free_tier_enforcement", "growth_levers", "pricing_model", "mrr_usd")] == [
        None] * 4
    docs.edit("docs/saas-extension.md", f"| Free tier enforcement | {MISSING} |",
              "| Free tier enforcement | server-side |")
    await docs.sync()
    assert await db.fetchval("select free_tier_enforcement from project_ext_saas") == "server-side"
    assert f"### Growth levers\n\n{MISSING}" in docs.read("docs/saas-extension.md")


async def test_files_written_before_the_first_sync_are_read_in(docs):
    docs.write("docs/repo-access.md", "## Repo access\n\n|Field|Value|\n|-|-|\n"
               "|Github repo|https://github.com/Lazerhal/other|\n")
    docs.write("docs/what-works.md", "## What works\n\n### Working features\n\n- Logging in\n")
    result = await docs.sync()
    assert "- Logging in" in docs.read("docs/what-works.md")
    assert result["sync_status"] == "conflict"  # APEX has another repo
    (detail,) = result["sync_details"]
    assert detail.startswith("docs/repo-access.md: Repo access, Github repo")


# ── Handoffs ──────────────────────────────────────────────────────

def handoff(day, done="Built it", tool="Claude Code"):
    return (f"## Handoff\n\n| Field | Value |\n| --- | --- |\n| Last session date | {day} |\n\n"
            f"### Last session tool\n\n{tool}\n\n### What was done\n\n{done}\n\n"
            "### What remains\n\nThe rest\n\n### What is blocked\n\nNothing\n\n"
            "### Next model should\n\nGo on\n")


async def test_a_handoff_in_the_file_is_a_new_handoff(docs):
    await docs.sync()
    today = datetime.now(zone()).date()
    docs.write("docs/handoff.md", handoff(today))
    assert (await docs.sync())["sync_status"] == "in_sync"
    docs.edit("docs/handoff.md", "Built it", "Built all of it")
    await docs.sync()
    (row,) = await docs.rows("handoffs")  # the same session: corrected
    assert row["what_was_done"] == "Built all of it" and row["session_date"] == today


async def test_an_earlier_handoff_is_not_lost_when_the_date_was_forgotten(docs, db):
    await docs.sync()
    today = datetime.now(zone()).date()
    docs.write("docs/handoff.md", handoff(today - timedelta(days=3)))
    await docs.sync()
    docs.edit("docs/handoff.md", "Built it", "Another session")
    await docs.sync()
    rows = await docs.rows("handoffs")
    assert [(r["what_was_done"], r["session_date"]) for r in rows] == [
        ("Built it", today - timedelta(days=3)), ("Another session", today)]


async def test_a_handoff_must_answer_all_four_questions(docs):
    await docs.sync()
    docs.write("docs/handoff.md", handoff(date.today()).replace("The rest", MISSING))
    result = await docs.sync()
    assert result["sync_status"] == "markdown_ahead"
    assert any("What remains: is missing" in d for d in result["sync_details"])
    assert await docs.rows("handoffs") == []


async def test_an_old_handoff_is_marked(docs, db):
    await docs.sync()
    docs.write("docs/handoff.md", handoff(date.today() - timedelta(days=9)))
    await docs.sync()
    assert await db.fetchval("select freshness_warning from doc_sync_states")


# ── What is not read in ───────────────────────────────────────────

async def test_a_change_on_both_sides_is_a_conflict(docs, db):
    await docs.client.patch(docs.url, json={"goal": "One", "status_note": "One"})
    await docs.sync()
    docs.edit("docs/project-overview.md", "### Goal\n\nOne", "### Goal\n\nFrom the file")
    await docs.client.patch(docs.url, json={"goal": "From APEX"})
    result = await docs.sync()
    assert result["sync_status"] == "conflict"
    assert result["sync_details"] == [
        "docs/project-overview.md: Project summary, Goal: was changed both in APEX and in the file"]
    assert "From the file" in docs.read("docs/project-overview.md")
    assert (await docs.client.get(docs.url)).json()["goal"] == "From APEX"
    await docs.sync()
    assert await db.fetchval("select count(*) from events where kind = 'docs.not_in_sync'") == 1
    # Settled by making them the same
    docs.edit("docs/project-overview.md", "From the file", "From APEX")
    assert (await docs.sync())["sync_status"] == "in_sync"


async def test_changes_to_different_fields_and_rows_go_together(docs):
    first, second = await docs.task(title="First"), await docs.task(title="Second")
    await docs.sync()
    docs.edit("docs/tasks.md", "First", "First, from the file")
    await docs.client.patch(f"{docs.url}/tasks/{second['id']}", json={"title": "Second, from APEX"})
    await docs.client.patch(f"{docs.url}/tasks/{first['id']}", json={"priority": "low"})
    await docs.task(title="Third")
    docs.edit("docs/project-overview.md", f"### Goal\n\n{MISSING}", "### Goal\n\nFrom the file")
    await docs.client.patch(docs.url, json={"status_note": "From APEX"})
    assert (await docs.sync())["sync_status"] == "in_sync"
    assert [(t["title"], t["priority"]) for t in await docs.rows("tasks")] == [
        ("First, from the file", "low"), ("Second, from APEX", "medium"), ("Third", "medium")]
    text = docs.read("docs/project-overview.md")
    assert "From the file" in text and "From APEX" in text


async def test_a_row_changed_on_both_sides_is_a_conflict(docs):
    task = await docs.task(title="First")
    await docs.sync()
    docs.edit("docs/tasks.md", "First", "From the file")
    await docs.client.patch(f"{docs.url}/tasks/{task['id']}", json={"title": "From APEX"})
    assert (await docs.sync())["sync_status"] == "conflict"
    assert [t["title"] for t in await docs.rows("tasks")] == ["From APEX"]


async def test_a_row_that_was_taken_out_is_not_deleted(docs):
    for title in ("First", "Second"):
        await docs.task(title=title)
    await docs.sync()
    line = next(line for line in docs.read("docs/tasks.md").splitlines() if "Second" in line)
    docs.edit("docs/tasks.md", line + "\n", "")
    result = await docs.sync()
    assert result["sync_status"] == "markdown_ahead"
    assert "1 row(s) were taken out" in result["sync_details"][0]
    assert len(await docs.rows("tasks")) == 2


@pytest.mark.parametrize("path,old,new,why", [
    ("docs/project-overview.md", "| APEX Control |", "| Other |", "can't be changed in this file"),
    ("docs/repo-access.md", "| private |", "| secret |", "must be one of public, private"),
    ("docs/repo-access.md", "### Primary branch\n\nmain", "### Primary branch\n\n" + "x" * 51, "too long"),
    ("docs/repo-access.md", "## Repo access", "## Repository", "not one of its sections"),
    ("docs/repo-access.md", "apex_id: APEX", "apex_id: APEX-OTHER", "belongs to another project"),
    ("docs/repo-access.md", "## Repo", "\x00## Repo", "not a text file"),
    ("docs/tasks.md", "T-001", "T-001x", "must look like T-001"),
    ("docs/tasks.md", "medium", "urgent", "a new or changed row, Priority must be one of"),
])
async def test_what_is_wrong_is_left_alone(docs, db, path, old, new, why):
    await docs.task(title="First")
    await docs.sync()
    docs.edit(path, old, new)
    text = docs.read(path)
    before = [await docs.rows("projects", "name, repo_visibility, primary_branch, created_at"),
              await docs.rows("tasks")]
    result = await docs.sync()
    assert result["sync_status"] == "markdown_ahead"
    assert any(why in detail for detail in result["sync_details"]), result["sync_details"]
    assert docs.read(path) == text
    assert before == [await docs.rows("projects", "name, repo_visibility, primary_branch, created_at"),
                      await docs.rows("tasks")]


async def test_one_bad_file_does_not_hold_up_the_others(docs):
    await docs.sync()
    docs.edit("docs/repo-access.md", "| private |", "| secret |")
    docs.edit("docs/project-overview.md", f"### Goal\n\n{MISSING}", "### Goal\n\nRun itself")
    await docs.task(title="New")
    assert (await docs.sync())["sync_status"] == "markdown_ahead"
    assert (await docs.client.get(docs.url)).json()["goal"] == "Run itself"
    assert "New" in docs.read("docs/tasks.md")


async def test_a_file_changed_during_the_sync_is_left(docs, monkeypatch):
    await docs.sync()
    await docs.task(title="New")
    real = sync.read_files

    def read_files(folder):
        found = real(folder)
        docs.write("docs/tasks.md", "Someone is typing")
        return found
    monkeypatch.setattr(sync, "read_files", read_files)
    result = await docs.sync()
    assert docs.read("docs/tasks.md") == "Someone is typing"
    assert result["sync_status"] == "db_ahead"


async def test_a_failed_commit_loses_and_doubles_nothing(docs, monkeypatch):
    from sqlalchemy.ext.asyncio import AsyncSession
    await docs.sync()
    docs.edit("docs/tasks.md", MISSING, "|Title|Priority|Type|\n|-|-|-|\n|c|low|bug|")
    real = AsyncSession.commit

    async def commit(self):
        raise OSError("no")
    monkeypatch.setattr(AsyncSession, "commit", commit)
    assert (await docs.client.post(f"{docs.url}/docs/sync")).status_code == 500
    monkeypatch.setattr(AsyncSession, "commit", real)
    assert await docs.rows("tasks") == []
    assert (await docs.sync())["sync_status"] == "in_sync"
    assert [t["title"] for t in await docs.rows("tasks")] == ["c"]


NEW_TASKS = "|ID|Title|Priority|Type|\n|-|-|-|-|\n"


async def test_a_file_that_can_not_be_written_again_is_not_read_in(docs):
    await docs.sync()
    await docs.task(title="Old", description="token=abcdef0123456789xyz")
    docs.edit("docs/tasks.md", MISSING, NEW_TASKS + "||c|low|bug|")
    for _ in range(2):
        result = await docs.sync()
        assert any("not read in" in d for d in result["sync_details"])
        assert len(await docs.rows("tasks")) == 1


async def test_a_file_saved_again_during_the_sync_is_read_in_once(docs, monkeypatch):
    await docs.sync()
    docs.edit("docs/tasks.md", MISSING, NEW_TASKS + "||c|low|bug|")
    real, saves = sync.write_file, []

    def write_file(file, *args):
        if file.name == "tasks.md" and not saves:
            saves.append(docs.edit("docs/tasks.md", "|c|", "|c, and more|"))
        return real(file, *args)
    monkeypatch.setattr(sync, "write_file", write_file)
    assert (await docs.sync())["sync_status"] == "in_sync"
    assert saves and [t["title"] for t in await docs.rows("tasks")] == ["c, and more"]


async def test_a_newer_handoff_in_apex_is_not_overwritten(docs):
    await docs.sync()
    docs.write("docs/handoff.md", handoff(datetime.now(zone()).date()))
    await docs.sync()
    await docs.client.post(f"{docs.url}/handoffs", json={
        "session_tool": "Claude Code", "what_was_done": "Something else", "what_remains": "x",
        "next_model_should": "Go on"})
    docs.edit("docs/handoff.md", "Go on", "Stop")
    assert (await docs.sync())["sync_status"] == "conflict"
    assert [h["what_was_done"] for h in await docs.rows("handoffs")] == ["Built it", "Something else"]


async def test_the_files_of_a_deleted_project_with_the_same_key_are_put_aside(docs, client, db, base):
    await docs.sync()
    docs.edit("docs/tasks.md", MISSING, "None")
    await client.delete(docs.url)
    made = await with_a_removed_projects_key(client, db, "APX", name="Another", type="idea")
    other = Docs(client, db, made, base / "APX")
    assert (await other.sync())["sync_status"] == "in_sync"
    assert "Another" in other.read("docs/project-overview.md")
    assert "None" in (base / f"APX.{docs.project['apex_id']}/docs/tasks.md").read_text()


async def test_a_folder_stays_its_project_s_without_the_overview(docs, client, db, base):
    for number in (1, 2):  # the second time, the name to put it aside under is taken
        await docs.sync()
        docs.write("docs/handoff.md", handoff(datetime.now(zone()).date()))
        (docs.folder / "docs/project-overview.md").unlink()
        await client.delete(docs.url)
        made = await with_a_removed_projects_key(client, db, "APX", name="Another", type="idea")
        other = Docs(client, db, made, base / "APX")
        assert (await other.sync())["sync_status"] == "in_sync"
        assert await docs.rows("handoffs") == []
        await client.delete(other.url)
        await db.execute("update projects set deleted_at = null where id = $1", docs.project["id"])
        (base / "APX").rename(base / f"other{number}")
        (base / "APX").mkdir()
        (base / "APX/.apex-id").write_text(docs.project["apex_id"])
    assert len([p for p in base.iterdir() if p.name.startswith("APX.")]) == 2


async def test_a_file_too_large_to_read_again_is_not_written(docs, db):
    await docs.sync()
    before = docs.read("docs/project-overview.md")
    await db.execute("update projects set goal = repeat('long ', 250000)")
    result = await docs.sync()
    assert result["sync_status"] == "db_ahead" and "too large" in result["sync_details"][0]
    assert docs.read("docs/project-overview.md") == before
    await db.execute("update projects set goal = 'Short'")
    assert (await docs.sync())["sync_status"] == "in_sync"
    assert "Short" in docs.read("docs/project-overview.md")


@pytest.mark.parametrize("by_rename", [True, False])
def test_a_file_saved_at_the_last_moment_is_not_written_over(tmp_path, monkeypatch, by_rename):
    file, real = tmp_path / "a.md", sync.os.rename
    file.write_text("old")

    def rename(source, target):
        if source == file:  # an editor saves right before it, or right after it
            if by_rename:
                real(source, target)
            file.write_text("saved")
            if by_rename:
                return
        real(source, target)
    monkeypatch.setattr(sync.os, "rename", rename)
    assert sync.write_file(file, "new", "old") is False
    assert file.read_text() == "saved" and [p.name for p in tmp_path.iterdir()] == ["a.md"]
    monkeypatch.undo()
    assert sync.write_file(file, "new", "saved") and file.read_text() == "new"
    assert sync.write_file(tmp_path / "b.md", "new", None) and len(list(tmp_path.iterdir())) == 2


async def test_a_cancelled_write_is_waited_for():
    done = []

    def slow():
        time.sleep(0.5)
        done.append(True)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(sync.to_the_end(slow), 0.1)
    assert done


def test_the_largest_amount_a_column_holds():
    column = Project.__table__.columns["monthly_cost_usd"]
    assert not too_big(column, 99999999.99) and not too_big(column, -99999999)
    assert too_big(column, 99999999.995) and too_big(column, 100000000)
    assert too_big(column, 10 ** 300) and too_big(column, -1e300)


async def test_a_file_that_would_become_too_large_is_not_read_in(docs):
    await docs.sync()
    docs.edit("docs/tasks.md", MISSING,
              "|Title|Description|Priority|Type|\n|-|-|-|-|\n|c|" + "x" * 999_700 + "|low|bug|")
    for _ in range(2):
        result = await docs.sync()
        assert result["sync_status"] == "markdown_ahead" and "too large" in result["sync_details"][0]
        assert await docs.rows("tasks") == []


async def test_a_conflict_stays_one_after_a_new_handoff(docs, db):
    await docs.sync()
    for before, after in (("in_sync", "db_ahead"), ("conflict", "conflict")):
        await db.execute("update doc_sync_states set sync_status = $1", before)
        res = await docs.client.post(f"{docs.url}/handoffs", json={
            "session_tool": "x", "what_was_done": "x", "what_remains": "x", "next_model_should": "x"})
        assert res.status_code == 201
        assert (await docs.client.get(f"{docs.url}/docs")).json()["sync_status"] == after


async def test_a_folder_in_the_place_of_the_new_key_s_is_put_aside(client, db, project, base):
    docs = Docs(client, db, project, base / project["apex_id"])
    await docs.sync()
    docs.edit("docs/project-overview.md", MISSING, "Edited before it had a key")
    (base / "DEMO").mkdir()
    (base / "DEMO/mine.txt").write_text("x")
    await client.patch(docs.url, json={"key": "DEMO"})
    await docs.sync()
    assert "Edited before it had a key" in (base / "DEMO/docs/project-overview.md").read_text()
    assert (base / "DEMO.unknown/mine.txt").exists()


async def test_a_new_name_for_a_row_that_apex_took_out_is_a_conflict(docs, db):
    await docs.sync()
    docs.write("docs/costs.md", docs.read("docs/costs.md")
               + "\n### Cost items\n\n|Name|Type|Amount USD|\n|-|-|-|\n|Render|fixed-monthly|7|\n")
    assert (await docs.sync())["sync_status"] == "in_sync"
    await db.execute("update cost_items set active = false")
    docs.edit("docs/costs.md", "Render", "Railway")
    assert (await docs.sync())["sync_status"] == "conflict"
    assert [c["name"] for c in await docs.rows("cost_items")] == ["Render"]


async def test_an_id_of_a_hidden_row_is_not_used_again(docs):
    task = await docs.task(title="Gone")
    await docs.client.patch(f"{docs.url}/tasks/{task['id']}", json={"status": "cancelled"})
    await docs.sync()
    docs.edit("docs/tasks.md", MISSING, NEW_TASKS + "|T-001|c|low|bug|")
    result = await docs.sync()
    assert any("ID that is already used" in d for d in result["sync_details"])
    assert len(await docs.rows("tasks")) == 1


async def issues(docs, *rows):
    await docs.sync()
    docs.edit("docs/known-issues.md", MISSING,
              "|Description|Severity|Type|Fix status|\n|-|-|-|-|\n" + "\n".join(rows))
    assert (await docs.sync())["sync_status"] == "in_sync"


async def test_another_row_in_the_place_of_one_is_not_a_rename(docs):
    await issues(docs, "|It leaks|high|bug|open|")
    docs.edit("docs/known-issues.md", "| It leaks | high |", "| Login fails | low |")
    result = await docs.sync()
    assert any("taken out" in d for d in result["sync_details"])
    assert [i["description"] for i in await docs.rows("known_issues")] == ["It leaks"]


async def test_rows_that_are_alike_are_renamed_by_place(docs):
    await issues(docs, "|One|high|bug|open|", "|Two|high|bug|open|")
    ids = {i["description"]: i["id"] for i in await docs.rows("known_issues")}
    docs.edit("docs/known-issues.md", "| One |", "| First |")
    docs.edit("docs/known-issues.md", "| Two |", "| Second |")
    assert (await docs.sync())["sync_status"] == "in_sync"
    assert {i["description"]: i["id"] for i in await docs.rows("known_issues")} == {
        "First": ids["One"], "Second": ids["Two"]}


async def test_a_rename_to_a_name_apex_has_by_now_is_a_conflict(docs, db):
    await issues(docs, "|One|high|bug|open|")
    await db.execute("insert into known_issues (id, project_id, description, severity, type, "
                     "fix_status) values (gen_random_uuid(), $1, 'Two', 'low', 'bug', 'open')",
                     docs.project["id"])
    docs.edit("docs/known-issues.md", "| One |", "| Two |")
    assert (await docs.sync())["sync_status"] == "conflict"


async def test_a_secret_in_the_name_keeps_every_file_back(client, db, base):
    made = (await client.post("/api/projects", json={
        "name": "ghp_" + "a1B2" * 9, "type": "idea", "key": "SEC"})).json()
    docs = Docs(client, db, made, base / "SEC")
    assert (await docs.sync())["sync_status"] == "db_ahead"
    assert not list((base / "SEC").rglob("*.md")) if (base / "SEC").exists() else True
    assert "a1B2" not in (await db.fetchval("select written_files::text from doc_sync_states"))


# ── The job and the API ───────────────────────────────────────────

async def test_the_job_syncs_every_live_project(client, db, base):
    ids = []
    for key in ("AAA", "BBB", "CCC"):
        res = await client.post("/api/projects", json={"name": key, "type": "idea", "key": key})
        ids.append(res.json()["id"])
    await client.delete(f"/api/projects/{ids[1]}")
    await sync.sync_all()
    assert (base / "AAA/APEX.md").exists() and (base / "CCC/APEX.md").exists()
    assert not (base / "BBB").exists()


async def test_one_project_that_fails_does_not_stop_the_others(client, base, monkeypatch):
    for key in ("AAA", "BBB"):
        await client.post("/api/projects", json={"name": key, "type": "idea", "key": key})
    real = sync.write_file

    def write_file(file, *args):
        if "AAA" in file.parts:
            raise OSError("disk full")
        return real(file, *args)
    monkeypatch.setattr(sync, "write_file", write_file)
    with pytest.raises(RuntimeError, match="1 of 2"):
        await sync.sync_all()
    assert (base / "BBB/APEX.md").exists()


def test_the_job_is_registered():
    from src.scheduler.jobs import JOBS
    (job,) = [job for job in JOBS if job.id == "scribe-sync"]
    assert job.module == "scribe"


async def test_looking_changes_nothing(docs, db, base):
    await db.execute("insert into risks (id, project_id, title, description, likelihood, impact, "
                     "mitigation, status) values (gen_random_uuid(), $1, 't', 'd', 'low', 'low', 'm', "
                     "'open')", docs.project["id"])
    res = await docs.client.get(f"{docs.url}/docs")
    assert res.status_code == 200 and res.json()["last_sync_check"] is None
    assert res.json()["sync_status"] == "db_ahead"
    assert res.json()["score"] > 0 and not res.json()["problems"]
    assert not base.exists()
    assert await db.fetchval("select apex_risk_id from risks") is None
    await docs.sync()
    assert await db.fetchval("select apex_risk_id from risks") == "R-001"


async def test_unknown_projects_and_no_login(client, anon, docs):
    nowhere = "/api/projects/00000000-0000-0000-0000-000000000000/docs"
    assert (await client.get(nowhere)).status_code == 404
    assert (await client.post(f"{nowhere}/sync")).status_code == 404
    assert (await anon.get(f"{docs.url}/docs")).status_code in (401, 403)
    assert (await anon.post(f"{docs.url}/docs/sync")).status_code in (401, 403)


async def test_a_large_project_syncs_quickly(docs, db):
    await db.executemany(
        "insert into tasks (id, project_id, apex_task_id, title, description, priority, type, status) "
        "values (gen_random_uuid(), $1, $2, $3, $4, 'low', 'bug', 'open')",
        [(docs.project["id"], f"T-{n:03d}", f"Task {n}", "Words " * 50) for n in range(1, 301)])
    await docs.sync()
    docs.edit("docs/tasks.md", "Task 150 ", "Task 150b ")
    started = time.monotonic()
    assert (await docs.sync())["sync_status"] == "in_sync"
    assert time.monotonic() - started < 5
