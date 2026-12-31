"""The overnight batch, with gh, the reviews, the model and Telegram faked."""
import json
import os
import subprocess

import pytest

from src import llm, night_batch
from src.config import get_settings
from src.grok_review import ReviewError
from src.scheduler.jobs import JOBS

EMPTY = """---
apex_id: APEX-CONT-202607-BAE9
schema_version: '1.0'
---

# Hunt Fish

## What works

### Working features

*Missing*
"""
FILLED = EMPTY.replace("*Missing*", "- Daily posts are written and published")
OVERVIEW = """---
apex_id: APEX-CONT-202607-BAE9
schema_version: '1.0'
---

# Hunt Fish

## Project identity

| Field | Value |
| --- | --- |
| Apex ID | APEX-CONT-202607-BAE9 |
| Name | Hunt Fish |
| Type | content-engine |
| Stage | live |
"""


@pytest.fixture
def folders(tmp_path, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "scribe_docs_dir", str(tmp_path / "docs"))
    monkeypatch.setattr(settings, "night_drafts_dir", str(tmp_path / "drafts"))
    live = tmp_path / "docs/GGD/docs"
    live.mkdir(parents=True)
    (live / "what-works.md").write_text(EMPTY)
    (live / "costs.md").write_text(EMPTY)  # not one that is drafted
    (live / "project-overview.md").write_text(OVERVIEW)
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "README.md").write_text("Hunt Fish Daily posts a fishing report every day.")
    (repo / "src/app.js").write_text("const key = process.env.OPENAI_API_KEY;")
    (repo / ".env").write_text("OPENAI_API_KEY=do-not-read")
    (repo / "node_modules/x").mkdir(parents=True)
    (repo / "node_modules/x/index.js").write_text("process.env.NOT_OURS")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit",
                    "-q", "--allow-empty", "-m", "First post"], check=True)
    return tmp_path, live, repo


class FakeModel:
    def __init__(self, *answers, error=None):
        self.answers, self.error, self.asked = list(answers), error, []

    async def complete(self, system, user, *, task_type, sensitive):
        assert sensitive, "private repos may only go to the local model"
        self.asked.append(user)
        if self.error:
            raise self.error
        return self.answers.pop(0)


async def test_a_missing_document_is_drafted_beside_scribes_folder(folders):
    tmp, live, repo = folders
    report, model = night_batch.Report(), FakeModel("```markdown\n" + FILLED + "```")
    await night_batch.draft_documents(report, model, [("GGD", str(repo))])
    draft = tmp / "drafts/GGD/docs/what-works.md"
    assert draft.read_text() == FILLED and oct(draft.stat().st_mode)[-3:] == "600"
    assert (live / "what-works.md").read_text() == EMPTY  # never the live file
    assert report.drafted == {"GGD": ["docs/what-works.md"]} and len(model.asked) == 1
    asked = model.asked[0]
    assert "OPENAI_API_KEY" in asked and "fishing report" in asked and "First post" in asked
    assert "do-not-read" not in asked and "NOT_OURS" not in asked
    assert "| Name | Purpose" not in asked and '"### Working features" is lines starting with "- "' in asked


async def test_a_draft_is_made_once_until_the_file_changes(folders):
    tmp, live, repo = folders
    await night_batch.draft_documents(night_batch.Report(), FakeModel(FILLED), [("GGD", str(repo))])
    model = FakeModel()
    await night_batch.draft_documents(night_batch.Report(), model, [("GGD", str(repo))])
    assert not model.asked
    # Only a new version of the live file is drafted again, whatever the files' times say
    os.utime(tmp / "drafts/GGD/docs/what-works.md", (1, 1))
    await night_batch.draft_documents(night_batch.Report(), model, [("GGD", str(repo))])
    assert not model.asked
    live_file = live / "what-works.md"
    live_file.write_text(live_file.read_text() + "\n")
    model = FakeModel(FILLED)
    await night_batch.draft_documents(night_batch.Report(), model, [("GGD", str(repo))])
    assert len(model.asked) == 1


async def test_a_draft_of_an_older_version_is_removed_when_the_new_one_fails(folders):
    tmp, live, repo = folders
    await night_batch.draft_documents(night_batch.Report(), FakeModel(FILLED), [("GGD", str(repo))])
    draft = tmp / "drafts/GGD/docs/what-works.md"
    assert draft.exists()
    live_file = live / "what-works.md"
    live_file.write_text(live_file.read_text() + "\n")
    bad = EMPTY.replace("*Missing*", "| Feature |\n| --- |\n| posts |")
    report = night_batch.Report()
    await night_batch.draft_documents(report, FakeModel(bad, bad), [("GGD", str(repo))])
    assert report.failed and not draft.exists()


async def test_a_draft_of_an_older_version_is_removed_even_when_the_model_fails(folders):
    tmp, live, repo = folders
    await night_batch.draft_documents(night_batch.Report(), FakeModel(FILLED), [("GGD", str(repo))])
    draft = tmp / "drafts/GGD/docs/what-works.md"
    live_file = live / "what-works.md"
    live_file.write_text(live_file.read_text() + "\n")
    model = FakeModel(error=night_batch.llm.ProviderError("down"))
    await night_batch.draft_documents(night_batch.Report(), model, [("GGD", str(repo))])
    assert not draft.exists()
    # The failed try is not taken for a finished one: tried again the next night
    model = FakeModel(FILLED)
    await night_batch.draft_documents(night_batch.Report(), model, [("GGD", str(repo))])
    assert len(model.asked) == 1 and draft.exists()


async def test_a_project_draft_folder_linked_into_scribes_folder_is_refused(folders):
    tmp, live, repo = folders
    (tmp / "drafts").mkdir()
    (tmp / "drafts/GGD").symlink_to(tmp / "docs/GGD")
    report, model = night_batch.Report(), FakeModel(EMPTY)  # unchanged: would remove the "draft"
    await night_batch.draft_documents(report, model, [("GGD", str(repo))])
    assert not model.asked and (live / "what-works.md").read_text() == EMPTY
    assert report.failed == ["GGD what-works: its draft folder leads into Scribe's folder"]


async def test_drafts_inside_scribes_folder_are_refused(folders, monkeypatch):
    tmp, live, repo = folders
    monkeypatch.setattr(get_settings(), "night_drafts_dir", str(tmp / "docs"))
    report, model = night_batch.Report(), FakeModel(FILLED)
    await night_batch.draft_documents(report, model, [("GGD", str(repo))])
    assert not model.asked and (live / "what-works.md").read_text() == EMPTY
    assert report.failed == ["drafts: NIGHT_DRAFTS_DIR must be outside SCRIBE_DOCS_DIR"]
    monkeypatch.setattr(get_settings(), "night_drafts_dir", str(tmp / "docs/GGD/drafts"))
    await night_batch.draft_documents(report, model, [("GGD", str(repo))])
    assert not model.asked and len(report.failed) == 2


async def test_a_draft_scribe_cannot_read_is_tried_again_then_dropped(folders):
    tmp, _, repo = folders
    bad = EMPTY.replace("*Missing*", "| Feature |\n| --- |\n| posts |")
    report, model = night_batch.Report(), FakeModel(bad, bad)
    await night_batch.draft_documents(report, model, [("GGD", str(repo))])
    assert len(model.asked) == 2 and "fix them" in model.asked[1]
    assert not (tmp / "drafts/GGD/docs/what-works.md").exists() and not report.drafted
    assert len(report.failed) == 1 and report.failed[0].startswith("GGD what-works: draft rejected (")


def test_only_missing_values_may_change():
    assert night_batch.changed({"a": None, "b": "x", "rows": [{"c": None}]},
                               {"a": "new", "b": "x", "rows": [{"c": "new"}, {"c": "added"}]}, "S") == []
    assert night_batch.changed({"b": "x"}, {"b": "y"}, "S") == [
        "S, b: a value that was there was changed or removed"]
    assert night_batch.changed({"rows": ["a", "b"]}, {"rows": ["a"]}, "S") == [
        "S, rows: a value that was there was changed or removed"]
    assert night_batch.changed({"rows": [{"c": "x"}]}, {"rows": [{"c": None}]}, "S") == [
        "S, rows 1, c: a value that was there was changed or removed"]


@pytest.mark.parametrize("answer,problem", [
    (FILLED.replace("APEX-CONT-202607-BAE9", "APEX-CONT-202607-AAAA"), "apex_id must stay"),
])
async def test_a_draft_for_another_project_is_rejected(folders, answer, problem):
    tmp, live, repo = folders
    report = night_batch.Report()
    model = FakeModel(answer, answer)
    await night_batch.draft_documents(report, model, [("GGD", str(repo))])
    assert not report.drafted and problem in report.failed[0], report.failed
    assert problem in model.asked[1]


async def test_a_file_that_changes_while_it_is_drafted_is_not_drafted(folders):
    tmp, live, repo = folders

    class Editing(FakeModel):
        async def complete(self, *args, **kwargs):
            (live / "what-works.md").write_text(EMPTY + "\n")  # a person edits it meanwhile
            return await super().complete(*args, **kwargs)
    report, model = night_batch.Report(), Editing(FILLED, FILLED)
    await night_batch.draft_documents(report, model, [("GGD", str(repo))])
    assert not report.drafted and not (tmp / "drafts/GGD/docs/what-works.md").exists()
    await night_batch.draft_documents(report, model, [("GGD", str(repo))])
    assert len(model.asked) == 2  # the new version is tried the next time


def test_short_environment_variable_names_are_found(tmp_path):
    (tmp_path / "a.py").write_text('os.getenv("TZ")\nprocess.env.CI\nos.environ["DATABASE_URL"]')
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    assert "used in the code: CI, DATABASE_URL, TZ" in night_batch.facts(tmp_path)


async def test_a_draft_with_a_value_scribe_refuses_is_not_kept(folders):
    tmp, live, repo = folders
    empty = EMPTY.replace("## What works\n\n### Working features",
                          "## Services integrations\n\n### Services")
    (live / "what-works.md").unlink()
    (live / "integrations.md").write_text(empty)
    row = ("| Name | Purpose | Tier | Monthly cost USD | Dashboard URL | Criticality | Notes |\n"
           "| --- | --- | --- | --- | --- | --- | --- |\n| Gemini | Posts | Free | 0 |  | {} |  |")
    model = FakeModel(empty.replace("*Missing*", row.format("High")),
                      empty.replace("*Missing*", row.format("critical")))
    report = night_batch.Report()
    await night_batch.draft_documents(report, model, [("GGD", str(repo))])
    assert "Criticality is one of: critical, important, optional" in model.asked[0].replace("  Its column ", "")
    assert "Criticality must be one of" in model.asked[1]
    assert "| critical |" in (tmp / "drafts/GGD/docs/integrations.md").read_text()


async def test_projects_without_a_repo_or_documents_are_skipped(folders):
    tmp, _, repo = folders
    model = FakeModel()
    await night_batch.draft_documents(night_batch.Report(), model, [
        ("GGD", None), ("GGD", str(tmp / "nowhere")), ("DCL", str(repo)), (None, str(repo))])
    assert not model.asked


async def test_a_model_error_is_reported_and_the_rest_goes_on(folders):
    tmp, live, repo = folders
    (live / "tech-stack.md").write_text(EMPTY)

    class OneError(FakeModel):
        async def complete(self, system, user, **kwargs):
            self.asked.append(user)
            if len(self.asked) == 1:
                raise llm.ProviderError("too long")
            return FILLED
    report = night_batch.Report()
    await night_batch.draft_documents(report, OneError(), [("GGD", str(repo))])
    assert report.failed == ["GGD tech-stack: too long"]
    assert report.drafted == {"GGD": ["docs/what-works.md"]}


async def test_drafts_stop_after_three_model_errors_in_a_row(folders):
    _, live, repo = folders
    for name in ("tech-stack.md", "integrations.md", "repo-access.md"):
        (live / name).write_text(EMPTY)
    report = night_batch.Report()
    model = FakeModel(error=llm.ProviderError("LiteLLM is down"))
    await night_batch.draft_documents(report, model, [("GGD", str(repo)), ("GGD", str(repo))])
    assert len(model.asked) == 3 and report.failed[-1] == "drafts stopped after 3 model errors in a row"


async def test_a_project_without_type_and_stage_is_reported(folders):
    _, live, repo = folders
    (live / "project-overview.md").write_text(EMPTY)
    report, model = night_batch.Report(), FakeModel()
    await night_batch.draft_documents(report, model, [("GGD", str(repo))])
    assert not model.asked and report.failed == ["GGD: its project overview gives no type and stage"]


async def test_one_projects_trouble_does_not_stop_the_others(folders, monkeypatch):
    tmp, live, repo = folders
    dcl = tmp / "docs/DCL/docs"
    dcl.mkdir(parents=True)
    (dcl / "what-works.md").write_text(EMPTY)
    (dcl / "project-overview.md").write_text(OVERVIEW)
    calls = []

    def facts(path):
        calls.append(path)
        if len(calls) == 1:
            raise subprocess.TimeoutExpired("git", 30)
        return "facts"
    monkeypatch.setattr(night_batch, "facts", facts)
    report = night_batch.Report()
    await night_batch.draft_documents(report, FakeModel(FILLED), [("GGD", str(repo)), ("DCL", str(repo))])
    assert report.failed == ["GGD drafts: TimeoutExpired"] and report.drafted == {"DCL": ["docs/what-works.md"]}


@pytest.fixture
def github(monkeypatch):
    pr = {"author": {"login": "Lazerhal"}, "isCrossRepository": False, "state": "OPEN"}
    state = {"prs": [{**pr, "number": 1, "headRefOid": "aaaaaaa111"},
                     {**pr, "number": 2, "headRefOid": "bbbbbbb222"},
                     {**pr, "number": 3, "headRefOid": "ccccccc333", "author": {"login": "someone"}}],
             "comments": {1: [{"body": "### Local review of aaaaaaa\n\nNo problems found."}],
                          2: [{"body": "### Local review of 0000000"}]},
             "reviewed": [], "fail": set()}

    async def gh(*args):
        if args[:2] == ("pr", "list"):
            return json.dumps(state["prs"])
        if args[:2] == ("pr", "view"):
            return json.dumps({"comments": state["comments"].get(int(args[2]), [])})
        raise AssertionError(args)

    async def review(number):
        if number in state["fail"]:
            raise ReviewError("The local model gave no review: down")
        state["reviewed"].append(number)

    monkeypatch.setattr(night_batch, "gh", gh)
    monkeypatch.setattr(night_batch.local_review, "review", review)
    return state


async def test_open_prs_without_a_review_of_their_latest_commit_are_reviewed(github):
    report = night_batch.Report()
    await night_batch.review_open_prs(report)
    assert github["reviewed"] == [2] and report.reviewed == [2]


async def test_one_pr_whose_comments_cannot_be_read_does_not_stop_the_others(github, monkeypatch):
    github["prs"].insert(0, {**github["prs"][1], "number": 9, "headRefOid": "9999999000"})
    original = night_batch.gh

    async def gh(*args):
        if args[:3] == ("pr", "view", "9"):
            return "not json"
        return await original(*args)
    monkeypatch.setattr(night_batch, "gh", gh)
    report = night_batch.Report()
    await night_batch.review_open_prs(report)
    assert report.reviewed == [2] and report.failed == ["review of #9: JSONDecodeError"]


async def test_a_failed_review_is_reported(github):
    github["fail"].add(2)
    report = night_batch.Report()
    await night_batch.review_open_prs(report)
    assert report.failed == ["review of #2: The local model gave no review: down"]


async def test_turned_off_it_does_nothing(monkeypatch):
    monkeypatch.setattr(get_settings(), "night_batch_enabled", False)

    async def never(*args, **kwargs):
        raise AssertionError("ran while turned off")
    monkeypatch.setattr(night_batch, "review_open_prs", never)
    monkeypatch.setattr(night_batch, "draft_documents", never)
    await night_batch.run_night_batch()


async def test_paused_it_does_nothing(monkeypatch, client):
    monkeypatch.setattr(get_settings(), "night_batch_enabled", True)
    assert (await client.post("/api/control/pause")).status_code == 200

    async def never(*args, **kwargs):
        raise AssertionError("ran while paused")
    monkeypatch.setattr(night_batch, "review_open_prs", never)
    monkeypatch.setattr(night_batch, "draft_documents", never)
    await night_batch.run_night_batch()


async def test_the_owner_is_told_and_a_failure_fails_the_job(monkeypatch, github):
    settings = get_settings()
    monkeypatch.setattr(settings, "night_batch_enabled", True)
    monkeypatch.setattr(settings, "telegram_bot_token", "token")
    monkeypatch.setattr(settings, "telegram_owner_chat_id", "42")
    github["fail"].add(2)
    sent = []

    async def send(token, chat, text):
        sent.append((chat, text))
        return True

    async def draft(report, model, projects):
        assert model.name == "local" and model.max_tokens == night_batch.ANSWER_TOKENS
        report.drafted["GGD"] = ["docs/what-works.md"]

    async def no_projects():
        return []
    monkeypatch.setattr(night_batch, "send", send)
    monkeypatch.setattr(night_batch, "draft_documents", draft)
    monkeypatch.setattr(night_batch, "projects", no_projects)
    with pytest.raises(RuntimeError, match="1 parts"):
        await night_batch.run_night_batch()
    [(chat, text)] = sent
    assert chat == "42" and "GGD drafts: what-works" in text and "Not done:\n- review of #2" in text


async def test_what_the_owner_has_to_set_right_is_sent_by_itself(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "night_batch_enabled", True)
    monkeypatch.setattr(settings, "telegram_bot_token", "token")
    sent = []

    async def send(token, chat, text):
        sent.append(text)
        return True

    async def work(report, settings):
        report.notes.append("GGD: its checkout has no branch main")
    monkeypatch.setattr(night_batch, "send", send)
    monkeypatch.setattr(night_batch, "work", work)
    await night_batch.run_night_batch()  # and the job doesn't fail
    assert sent == ["🌙 Overnight batch\nTo set right:\n- GGD: its checkout has no branch main"]


async def test_a_long_report_is_sent_whole_in_parts(monkeypatch, github):
    settings = get_settings()
    monkeypatch.setattr(settings, "night_batch_enabled", True)
    monkeypatch.setattr(settings, "telegram_bot_token", "token")
    sent = []

    async def send(token, chat, text):
        sent.append(text)
        return len(sent) != 2  # the second part is refused

    async def draft(report, model, projects):
        report.failed.extend(f"GGD file {n}: " + "x" * 300 for n in range(40))

    async def no_projects():
        return []
    monkeypatch.setattr(night_batch, "send", send)
    monkeypatch.setattr(night_batch, "draft_documents", draft)
    monkeypatch.setattr(night_batch, "projects", no_projects)
    with pytest.raises(RuntimeError):
        await night_batch.run_night_batch()
    assert len(sent) >= 3 and all(len(part) <= night_batch.MESSAGE_LIMIT for part in sent)
    assert "GGD file 39:" in sent[-1] and "\n".join(sent).count("GGD file") == 40


def test_a_line_longer_than_a_message_is_cut_into_messages():
    assert night_batch.parts("a\n" + "b" * 9, limit=4) == ["a", "bbbb", "bbbb", "b"]


async def test_the_owner_is_told_even_when_the_drafts_crash(monkeypatch, github):
    settings = get_settings()
    monkeypatch.setattr(settings, "night_batch_enabled", True)
    monkeypatch.setattr(settings, "telegram_bot_token", "token")
    sent = []

    async def send(token, chat, text):
        sent.append(text)
        return True

    async def crash():
        raise OSError("database is down")
    monkeypatch.setattr(night_batch, "send", send)
    monkeypatch.setattr(night_batch, "projects", crash)
    with pytest.raises(RuntimeError, match="1 parts"):
        await night_batch.run_night_batch()
    assert sent and "Local reviews: #2" in sent[0] and "drafts: OSError" in sent[0]


async def test_a_report_that_does_not_reach_telegram_fails_the_job(monkeypatch, github):
    settings = get_settings()
    monkeypatch.setattr(settings, "night_batch_enabled", True)
    monkeypatch.setattr(settings, "telegram_bot_token", "token")

    async def refused(token, chat, text):
        return False

    async def none():
        return []
    monkeypatch.setattr(night_batch, "send", refused)
    monkeypatch.setattr(night_batch, "projects", none)
    with pytest.raises(RuntimeError, match="did not reach Telegram"):
        await night_batch.run_night_batch()


async def test_every_open_pr_is_listed(github, monkeypatch):
    asked = []
    original = night_batch.gh

    async def gh(*args):
        asked.append(args)
        return await original(*args)
    monkeypatch.setattr(night_batch, "gh", gh)
    await night_batch.review_open_prs(night_batch.Report())
    assert ("--limit", "200") == asked[0][asked[0].index("--limit"):asked[0].index("--limit") + 2]


def test_the_job_is_scheduled_at_night():
    (job,) = [job for job in JOBS if job.id == "night-batch"]
    assert "hour='1'" in str(job.trigger(get_settings_tz())) and job.timeout_seconds == 3 * 3600


def get_settings_tz():
    from zoneinfo import ZoneInfo
    return ZoneInfo("America/Chicago")
