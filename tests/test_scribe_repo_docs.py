"""Bringing the documents kept in a project's repo into APEX (src/scribe/repo_docs.py)."""
import json
import shutil
from datetime import datetime, timedelta

import pytest

from src.scribe import repo_docs
from src.scribe.markdown import write
from src.scribe.store import zone

MISSING = "*Missing*"


@pytest.fixture
def base(tmp_path, monkeypatch):
    from src.config import get_settings
    monkeypatch.setattr(get_settings(), "scribe_docs_dir", str(tmp_path / "docs"))
    return tmp_path / "docs"


class Repo:
    """A project in APEX, and a repo that keeps a copy of its documents."""

    def __init__(self, client, db, project, folder, repo):
        self.client, self.db, self.project, self.folder, self.repo = client, db, project, folder, repo
        self.url = f"/api/projects/{project['id']}"

    async def sync(self):
        res = await self.client.post(f"{self.url}/docs/sync")
        assert res.status_code == 200, res.text
        return res.json()

    async def copy(self):
        """The repo gets APEX's files as they are now."""
        await self.sync()
        shutil.rmtree(self.repo, ignore_errors=True)
        shutil.copytree(self.folder, self.repo)

    def read(self, path):
        return (self.repo / path).read_text()

    def edit(self, path, old, new):
        text = self.read(path)
        assert old in text, text
        (self.repo / path).write_text(text.replace(old, new, 1))

    def files(self):
        files, problems = repo_docs.read_repo(self.repo)
        assert problems == []
        return files

    async def project_now(self):
        return (await self.client.get(self.url)).json()

    async def rows(self, table):
        return [dict(row) for row in await self.db.fetch(f"select * from {table} order by created_at")]


@pytest.fixture
async def repo(client, db, base, tmp_path):
    res = await client.post("/api/projects", json={
        "name": "VoltForge", "type": "product-tool", "key": "VLF", "stage": "active-development",
        "short_description": "Electrical calculators", "github_repo": "https://github.com/Lazerhal/voltforge"})
    assert res.status_code == 201, res.text
    return Repo(client, db, res.json(), base / "VLF", tmp_path / "voltforge")


def task_row(header, title, task_id=""):
    """A row for docs/tasks.md, whose header line is given: id, title, description, priority, type."""
    columns = header.count("|") - 1
    return f"| {task_id} | {title} |  | low | bug |" + "  |" * (columns - 5)


# ── The files on their own ────────────────────────────────────────

def test_files_written_by_scribe_check_out(tmp_path):
    data = {"project-identity": {"apex_id": "APEX-PROD-202606-001", "name": "VoltForge",
                                 "type": "product-tool", "stage": "planning"},
            "project-summary": {"short_description": "Calculators", "goal": "Sell it",
                                "status_note": "Drafting"}}
    for path, text in write(data, "product-tool", "planning").items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
    files, problems = repo_docs.read_repo(tmp_path)
    assert problems == [] and "APEX.md" not in files and "docs/project-overview.md" in files
    checked = repo_docs.check_files(files, datetime.now(zone()).date())
    assert checked.apex_id == "APEX-PROD-202606-001"
    assert (checked.project_type, checked.stage) == ("product-tool", "planning")
    assert checked.problems == [] and 0 < checked.score < 100
    assert "repo-access" in checked.missing
    assert repo_docs.run_check(tmp_path) == 0


def test_a_repo_without_docs_is_said_so(tmp_path):
    files, problems = repo_docs.read_repo(tmp_path)
    assert files == {} and problems == [f"{tmp_path} has no docs folder"]
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "notes.md").write_text("# Notes\n")
    assert repo_docs.read_repo(tmp_path)[1][0].startswith("docs/ has none of the files")
    assert repo_docs.run_check(tmp_path) == 1


def test_a_wrong_value_and_a_secret_are_problems(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "project-overview.md").write_text(
        "---\napex_id: APEX-PROD-202606-001\n---\n\n## Project identity\n\n| Field | Value |\n"
        "| --- | --- |\n| Type | product-tool |\n| Stage | someday |\n")
    files, _ = repo_docs.read_repo(tmp_path)
    assert "doesn't give a stage" in repo_docs.check_files(files, datetime.now(zone()).date()).problems[0]
    # A secret is still found when the stage isn't known
    (tmp_path / "docs" / "project-overview.md").write_text(
        (tmp_path / "docs" / "project-overview.md").read_text()
        + "\n## Project summary\n\n### Status note\n\nkey: sk-ant-abcdefghijklmnopqrstuvwx1234\n")
    files, _ = repo_docs.read_repo(tmp_path)
    problems = repo_docs.check_files(files, datetime.now(zone()).date()).problems
    assert len(problems) == 2 and "status_note" in problems[1]
    (tmp_path / "docs" / "project-overview.md").write_text(
        "---\napex_id: APEX-PROD-202606-001\n---\n\n## Project identity\n\n| Field | Value |\n"
        "| --- | --- |\n| Type | product-tool |\n| Stage | planning |\n\n## Project summary\n\n"
        "### Status note\n\nkey: sk-ant-abcdefghijklmnopqrstuvwx1234\n")
    files, _ = repo_docs.read_repo(tmp_path)
    problems = repo_docs.check_files(files, datetime.now(zone()).date()).problems
    assert any("Status note" in p or "status_note" in p for p in problems)
    assert not any("sk-ant" in p for p in problems)


def test_usage():
    assert repo_docs.main([]) == 2
    assert repo_docs.main(["import", "VLF"]) == 2
    assert repo_docs.main(["check", "here", "--replace"]) == 2


# ── Importing ─────────────────────────────────────────────────────

async def test_an_import_adds_what_apex_does_not_have(repo, db):
    await repo.copy()
    repo.edit("docs/project-overview.md", f"### Goal\n\n{MISSING}", "### Goal\n\nTen sales a month")
    repo.edit("docs/project-overview.md", "Electrical calculators", "Calculators for electricians")
    repo.edit("docs/what-works.md", f"### Working features\n\n{MISSING}",
              "### Working features\n\n- Voltage drop\n- Box fill")
    plan, apex_id = await repo_docs.diff("vlf", repo.files())
    assert apex_id == repo.project["apex_id"] and plan.problems == []
    assert plan.added == ["Project summary, Goal", "What works, Working features"]
    assert plan.kept == ["Project summary, Short description"]
    assert (await repo.project_now())["goal"] is None  # diff saved nothing

    result = await repo_docs.import_files("VLF", repo.files())
    assert result.refused is None and result.sync_status == "in_sync", result
    project = await repo.project_now()
    assert project["goal"] == "Ten sales a month"
    assert project["short_description"] == "Electrical calculators"
    assert "- Box fill" in (repo.folder / "docs/what-works.md").read_text()
    event = await db.fetchrow("select * from events where kind = 'docs.imported'")
    payload = event["payload"] if isinstance(event["payload"], dict) else json.loads(event["payload"])
    assert event["module"] == "scribe" and payload == {"apex_id": repo.project["apex_id"], "changes": 2}
    # Again: nothing more to take in
    again = await repo_docs.import_files("VLF", repo.files())
    assert again.plan.added == [] and again.refused is None


async def test_replace_takes_the_file_s_values(repo):
    await repo.copy()
    repo.edit("docs/project-overview.md", "Electrical calculators", "Calculators for electricians")
    result = await repo_docs.import_files("VLF", repo.files(), replace=True)
    assert result.refused is None
    assert (await repo.project_now())["short_description"] == "Calculators for electricians"


async def test_new_rows_are_added_and_rows_left_out_stay(repo, client):
    for title in ("First", "Second"):
        res = await client.post(f"{repo.url}/tasks", json={"title": title})
        assert res.status_code == 201, res.text
    await repo.copy()
    lines = repo.read("docs/tasks.md").rstrip("\n").splitlines()
    kept = [line for line in lines if "Second" not in line]
    header = next(line for line in lines if line.startswith("| ID |"))
    (repo.repo / "docs/tasks.md").write_text(
        "\n".join(kept + [task_row(header, "Third"), task_row(header, "Fourth", "T-009")]) + "\n")
    plan, _ = await repo_docs.diff("VLF", repo.files())
    assert plan.problems == [], plan.problems
    assert plan.added == ["Task backlog, new row 1", "Task backlog, new row T-009"]
    result = await repo_docs.import_files("VLF", repo.files())
    assert result.refused is None, result
    tasks = {t["apex_task_id"]: t["title"] for t in await repo.rows("tasks")}
    assert sorted(tasks.values()) == ["First", "Fourth", "Second", "Third"]
    assert tasks["T-001"] == "First" and tasks["T-002"] == "Second" and tasks["T-009"] == "Fourth"


async def test_a_changed_row_is_kept_unless_replaced(repo, client):
    await client.post(f"{repo.url}/tasks", json={"title": "First"})
    await repo.copy()
    repo.edit("docs/tasks.md", "| First |", "| First one |")
    plan, _ = await repo_docs.diff("VLF", repo.files())
    assert plan.kept == ["Task backlog, T-001"] and plan.added == []
    await repo_docs.import_files("VLF", repo.files(), replace=True)
    assert [t["title"] for t in await repo.rows("tasks")] == ["First one"]


async def test_the_identity_is_never_changed(repo):
    await repo.copy()
    repo.edit("docs/project-overview.md", "| Stage | active-development |", "| Stage | live |")
    plan, _ = await repo_docs.diff("VLF", repo.files())
    assert plan.identity == ["Project identity, Stage"] and plan.added == []
    await repo_docs.import_files("VLF", repo.files())
    assert (await repo.project_now())["stage"] == "active-development"


async def test_another_project_s_files_are_refused(repo):
    await repo.copy()
    for path in repo.repo.rglob("*.md"):
        path.write_text(path.read_text().replace(repo.project["apex_id"], "APEX-PROD-202606-001"))
    repo.edit("docs/project-overview.md", f"### Goal\n\n{MISSING}", "### Goal\n\nSell it")
    result = await repo_docs.import_files("VLF", repo.files())
    assert result.refused == "the files can't be imported"
    assert result.plan.problems == [
        f"the files are for APEX-PROD-202606-001, and this project is {repo.project['apex_id']}"]
    assert (await repo.project_now())["goal"] is None


async def test_a_wrong_value_stops_the_whole_import(repo):
    await repo.copy()
    repo.edit("docs/project-overview.md", f"### Goal\n\n{MISSING}", "### Goal\n\nSell it")
    repo.edit("docs/known-issues.md", f"### Issues\n\n{MISSING}",
              "### Issues\n\n|Description|Severity|Type|Fix status|\n|-|-|-|-|\n|Slow|huge|bug|open|")
    result = await repo_docs.import_files("VLF", repo.files())
    assert result.refused == "the files can't be imported" and result.plan.problems
    assert (await repo.project_now())["goal"] is None


async def test_a_folder_out_of_sync_is_sorted_out_first(repo):
    await repo.copy()
    (repo.folder / "docs/project-overview.md").write_text(
        (repo.folder / "docs/project-overview.md").read_text().replace(
            "| Stage | active-development |", "| Stage | live |"))
    repo.edit("docs/project-overview.md", f"### Goal\n\n{MISSING}", "### Goal\n\nSell it")
    result = await repo_docs.import_files("VLF", repo.files())
    assert result.refused == "Scribe's folder isn't in sync: sort that out first"
    assert result.details and (await repo.project_now())["goal"] is None


async def test_a_newer_handoff_is_taken_and_an_older_one_kept(repo):
    await repo.copy()
    today = datetime.now(zone()).date()

    def handoff(day, done):
        return (f"## Handoff\n\n| Field | Value |\n| --- | --- |\n| Last session date | {day} |\n\n"
                f"### Last session tool\n\nClaude Code\n\n### What was done\n\n{done}\n\n"
                "### What remains\n\nThe rest\n\n### What is blocked\n\nNothing\n\n"
                "### Next model should\n\nGo on\n")
    head = repo.read("docs/handoff.md").split("## Handoff")[0]
    (repo.repo / "docs/handoff.md").write_text(head + handoff(today - timedelta(days=1), "Wrote docs"))
    result = await repo_docs.import_files("VLF", repo.files())
    assert result.refused is None
    (row,) = await repo.rows("handoffs")
    assert row["what_was_done"] == "Wrote docs"
    (repo.repo / "docs/handoff.md").write_text(head + handoff(today - timedelta(days=2), "Older"))
    plan, _ = await repo_docs.diff("VLF", repo.files())
    assert plan.kept == ["Handoff (APEX's is as new or newer)"]
    # Newer than the one APEX has now
    (repo.repo / "docs/handoff.md").write_text(head + handoff(today, "Wrote more docs"))
    result = await repo_docs.import_files("VLF", repo.files())
    assert result.refused is None and result.plan.added == [f"Handoff of {today}"]
    assert [r["what_was_done"] for r in await repo.rows("handoffs")] == ["Wrote docs", "Wrote more docs"]


async def test_no_such_project(repo):
    await repo.copy()
    plan, _ = await repo_docs.diff("XYZ", repo.files())
    assert plan is None
    assert (await repo_docs.import_files("XYZ", repo.files())).refused == "there is no project XYZ"


async def test_missing_in_the_file_clears_nothing(repo, client):
    await client.patch(repo.url, json={"goal": "Sell it"})
    await client.post(f"{repo.url}/tasks", json={"title": "First"})
    await repo.copy()
    repo.edit("docs/project-overview.md", "### Goal\n\nSell it", f"### Goal\n\n{MISSING}")
    text = repo.read("docs/tasks.md")
    (repo.repo / "docs/tasks.md").write_text(text.split("## Task backlog")[0]
                                              + f"## Task backlog\n\n### Tasks\n\n{MISSING}\n")
    plan, _ = await repo_docs.diff("VLF", repo.files(), replace=True)
    assert plan.problems == [] and plan.added == [] and plan.kept == []
    await repo_docs.import_files("VLF", repo.files(), replace=True)
    assert (await repo.project_now())["goal"] == "Sell it"
    assert [t["title"] for t in await repo.rows("tasks")] == ["First"]


async def test_a_secret_in_a_value_apex_keeps_stops_the_import(repo):
    await repo.copy()
    repo.edit("docs/project-overview.md", f"### Goal\n\n{MISSING}", "### Goal\n\nSell it")
    repo.edit("docs/project-overview.md", "Electrical calculators",
              "Calculators, key: sk-ant-abcdefghijklmnopqrstuvwx1234")
    result = await repo_docs.import_files("VLF", repo.files())
    assert result.refused == "the files can't be imported"
    assert any("short_description" in p for p in result.plan.problems)
    assert not any("sk-ant" in p for p in result.plan.problems)
    assert (await repo.project_now())["goal"] is None


async def test_files_without_an_id_are_taken_as_the_named_project(repo):
    await repo.copy()
    for path in repo.repo.rglob("*.md"):
        path.write_text(path.read_text().replace(f"apex_id: {repo.project['apex_id']}", "apex_id: null")
                        .replace(f"| Apex ID | {repo.project['apex_id']} |", f"| Apex ID | {MISSING} |"))
    repo.edit("docs/project-overview.md", f"### Goal\n\n{MISSING}", "### Goal\n\nSell it")
    plan, _ = await repo_docs.diff("VLF", repo.files())
    assert plan.problems == [] and plan.identity == [] and plan.added == ["Project summary, Goal"]
    result = await repo_docs.import_files("VLF", repo.files())
    assert result.refused is None
    assert (await repo.project_now())["goal"] == "Sell it"


def test_a_broken_apex_md_stops_nothing(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "project-overview.md").write_text(
        "---\napex_id: APEX-PROD-202606-001\n---\n\n## Project identity\n\n| Field | Value |\n"
        "| --- | --- |\n| Type | product-tool |\n| Stage | planning |\n")
    (tmp_path / "APEX.md").write_bytes(b"\xff\xfe not text")
    files, problems = repo_docs.read_repo(tmp_path)
    assert problems == [] and list(files) == ["docs/project-overview.md"]


def test_check_takes_new_rows_as_an_import_does(tmp_path):
    data = {"project-identity": {"apex_id": "APEX-PROD-202606-001", "name": "VoltForge",
                                 "type": "product-tool", "stage": "planning"},
            "task-backlog": {"tasks": [{"title": "Write it", "priority": "low", "type": "bug"}]}}
    for path, text in write(data, "product-tool", "planning").items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
    files, _ = repo_docs.read_repo(tmp_path)
    assert repo_docs.check_files(files, datetime.now(zone()).date()).problems == []


def test_an_id_of_another_shape_is_not_printed(tmp_path, capsys):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "project-overview.md").write_text(
        "---\napex_id: sk-ant-abcdefghijklmnopqrstuvwx1234\n---\n\n## Project identity\n\n"
        "| Field | Value |\n| --- | --- |\n| Type | sk-ant-zyxwvutsrqponmlkjihg9876 |\n| Stage | planning |\n")
    repo_docs.run_check(tmp_path)
    out = capsys.readouterr().out
    assert "sk-ant" not in out and out.startswith("an ID APEX can't read: ?, planning")


async def test_a_missing_cell_clears_nothing_with_replace(repo, client):
    await client.post(f"{repo.url}/tasks", json={"title": "First", "description": "Keep this"})
    await repo.copy()
    repo.edit("docs/tasks.md", "| Keep this |", "|  |")
    repo.edit("docs/tasks.md", "| First |", "| First one |")
    result = await repo_docs.import_files("VLF", repo.files(), replace=True)
    assert result.refused is None
    (task,) = await repo.rows("tasks")
    assert (task["title"], task["description"]) == ("First one", "Keep this")


async def test_a_row_without_an_id_is_imported_once(repo):
    await repo.copy()
    header = ("| ID | Title | Description | Priority | Type | Estimated effort | Assigned to | "
              "Blocked by | Added date | Completed date |")
    text = repo.read("docs/tasks.md").split("## Task backlog")[0]
    (repo.repo / "docs/tasks.md").write_text(
        text + "## Task backlog\n\n### Tasks\n\n" + header + "\n"
        + "|" + " --- |" * (header.count("|") - 1) + "\n" + task_row(header, "Third") + "\n")
    assert (await repo_docs.import_files("VLF", repo.files())).refused is None
    again = await repo_docs.import_files("VLF", repo.files())
    assert again.refused is None and again.plan.added == []
    assert again.plan.kept == ["Task backlog, T-001 (APEX has it already)"]
    assert [t["title"] for t in await repo.rows("tasks")] == ["Third"]


async def test_a_known_issue_is_named_by_its_place_not_its_words(repo, client):
    await repo.copy()
    repo.edit("docs/known-issues.md", f"### Issues\n\n{MISSING}",
              "### Issues\n\n|Description|Severity|Type|Fix status|\n|-|-|-|-|\n|The private leak|high|bug|open|")
    plan, _ = await repo_docs.diff("VLF", repo.files())
    assert plan.added == ["Known issues, new row 1"]
    await repo_docs.import_files("VLF", repo.files())
    repo.edit("docs/known-issues.md", "|high|", "|low|")
    plan, _ = await repo_docs.diff("VLF", repo.files())
    assert plan.kept == ["Known issues, row 1"] and "private" not in str(plan)


async def test_a_handoff_of_the_same_day_is_kept_even_with_replace(repo):
    await repo.copy()
    day = datetime.now(zone()).date() - timedelta(days=1)

    def handoff(done):
        return (f"## Handoff\n\n| Field | Value |\n| --- | --- |\n| Last session date | {day} |\n\n"
                f"### Last session tool\n\nClaude Code\n\n### What was done\n\n{done}\n\n"
                "### What remains\n\nThe rest\n\n### What is blocked\n\nNothing\n\n"
                "### Next model should\n\nGo on\n")
    head = repo.read("docs/handoff.md").split("## Handoff")[0]
    (repo.repo / "docs/handoff.md").write_text(head + handoff("Wrote docs"))
    await repo_docs.import_files("VLF", repo.files())
    (repo.repo / "docs/handoff.md").write_text(head + handoff("Wrote other docs"))
    result = await repo_docs.import_files("VLF", repo.files(), replace=True)
    assert result.plan.kept == ["Handoff (APEX's is as new or newer)"]
    assert [(r["what_was_done"], r["session_date"]) for r in await repo.rows("handoffs")] == [
        ("Wrote docs", day)]


async def test_a_folder_changed_after_the_first_sync_stops_the_import(repo, monkeypatch):
    await repo.copy()
    repo.edit("docs/project-overview.md", f"### Goal\n\n{MISSING}", "### Goal\n\nSell it")
    first = repo_docs.sync_project

    async def sync_then_edit(project_id):
        result = await first(project_id)
        path = repo.folder / "docs/what-works.md"
        path.write_text(path.read_text().replace(MISSING, "- Something", 1))
        return result
    monkeypatch.setattr(repo_docs, "sync_project", sync_then_edit)
    result = await repo_docs.import_files("VLF", repo.files())
    assert result.refused == "a file in Scribe's folder changed during the import"
    assert (await repo.project_now())["goal"] is None


async def test_two_new_known_issues_are_told_apart(repo):
    await repo.copy()
    repo.edit("docs/known-issues.md", f"### Issues\n\n{MISSING}",
              "### Issues\n\n|Description|Severity|Type|Fix status|\n|-|-|-|-|\n"
              "|One|high|bug|open|\n|Two|low|bug|open|")
    plan, _ = await repo_docs.diff("VLF", repo.files())
    assert plan.added == ["Known issues, new row 1", "Known issues, new row 2"]


async def test_an_unreadable_file_in_the_folder_stops_the_import(repo, monkeypatch):
    await repo.copy()
    repo.edit("docs/project-overview.md", f"### Goal\n\n{MISSING}", "### Goal\n\nSell it")
    first = repo_docs.sync_project

    async def sync_then_break(project_id):
        result = await first(project_id)
        (repo.folder / "docs/what-works.md").write_bytes(b"\xff\xfe not text")
        return result
    monkeypatch.setattr(repo_docs, "sync_project", sync_then_break)
    result = await repo_docs.import_files("VLF", repo.files())
    assert result.refused == "a file in Scribe's folder changed during the import"
    assert (await repo.project_now())["goal"] is None


async def test_an_unreadable_apex_md_in_the_folder_stops_the_import(repo, monkeypatch):
    await repo.copy()
    repo.edit("docs/project-overview.md", f"### Goal\n\n{MISSING}", "### Goal\n\nSell it")
    first = repo_docs.sync_project

    async def sync_then_break(project_id):
        result = await first(project_id)
        (repo.folder / "APEX.md").write_bytes(b"\xff\xfe not text")
        return result
    monkeypatch.setattr(repo_docs, "sync_project", sync_then_break)
    result = await repo_docs.import_files("VLF", repo.files())
    assert result.refused == "a file in Scribe's folder changed during the import"
    assert (await repo.project_now())["goal"] is None


async def test_files_without_an_id_check_out_with_a_warning(repo, capsys):
    await repo.copy()
    for path in repo.repo.rglob("*.md"):
        path.write_text(path.read_text().replace(f"apex_id: {repo.project['apex_id']}", "apex_id: null")
                        .replace(f"| Apex ID | {repo.project['apex_id']} |", f"| Apex ID | {MISSING} |"))
    checked = repo_docs.check_files(repo.files(), datetime.now(zone()).date())
    assert checked.problems == [] and any("apex_id" in w for w in checked.warnings)
    assert repo_docs.run_check(repo.repo) == 0
    assert capsys.readouterr().out.startswith("no apex_id: product-tool")
