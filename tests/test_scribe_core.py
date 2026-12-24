"""Scribe's documents as data and as markdown files, and the checks on them."""
import base64
import copy
import random
import time
from datetime import date, timedelta
from decimal import Decimal

import pytest

from src.db.models import ProjectStage, ProjectType
from src.scribe.markdown import ROOT_FILE, parse, write
from src.scribe.schema import FILES, STAGE_RANK, WEIGHTS, load, title_of
from src.scribe.validate import LIVE_READY, SECRET, validate
from src.scribe.validate import SECRETS as secret_pattern

TODAY = date(2026, 12, 20)
TYPES = [t.value for t in ProjectType]


def sample(spec, number=1):
    """A good value for a field."""
    if spec.name == "apex_id":
        return "APEX-SAAS-202606-001"
    if spec.pattern:  # T-\d{3,}
        return f"{spec.pattern.split('-')[0]}-{number:03d}"
    if spec.item == "row":
        return [{c.name: sample(c, n) for c in spec.columns} for n in (1, 2)]
    return {"string": f"Some text {number}", "enum": spec.values[0] if spec.values else None,
            "date": "2026-12-19", "url": "https://example.com/a?b=c", "number": number * 1.5,
            "bool": True, "dict": {"python": "3.12", "node": "20"},
            "list": ["https://example.com/1", "https://example.com/2"] if spec.item == "url"
            else ["one", "two"]}[spec.type]


def full(project_type="saas", stage="live"):
    """Documents with every field filled in."""
    data = {s.name: {f.name: sample(f) for f in s.fields.values()}
            for s in load().values() if s.applies(project_type) and s.name != "doc-sync-status"}
    data["project-identity"].update(type=project_type, stage=stage)
    if project_type == "saas":
        data["saas-extension"]["free_tier_enforcement"] = "server-side"
    return data


# ── The schema ────────────────────────────────────────────────────

def test_the_whole_schema_is_read():
    sections = load()
    assert len(sections) == 23  # 19, and one for each of four project types
    assert {name for names in FILES.values() for name in names} == set(sections) - {
        "doc-sync-status"}
    assert set(WEIGHTS) <= set(sections)
    assert set(STAGE_RANK) == {s.value for s in ProjectStage}
    assert set(sections["project-identity"].fields["type"].values) == set(TYPES)
    for section in sections.values():
        for spec in section.fields.values():
            for one in (spec, *spec.columns):
                assert one.type in {"string", "enum", "date", "url", "number", "bool", "dict", "list"}
                assert (one.type == "enum") == bool(one.values)
            assert spec.item in {None, "string", "url", "row"}
            assert (spec.item == "row") == bool(spec.columns)


def test_what_a_stage_needs():
    def needed(stage, project_type="infrastructure"):
        return {s.name for s in load().values() if s.needed(project_type, stage)}
    assert needed("idea") == {"project-identity", "project-summary", "task-backlog"}
    assert needed("planning") - needed("idea") == {
        "repo-access", "tech-stack", "services-integrations", "decision-log"}
    assert needed("active-development") - needed("planning") == {
        "local-run", "environment-variables", "what-works", "known-issues", "handoff"}
    assert needed("live") - needed("active-development") == {
        "deploy-method", "costs", "metrics-kpis", "risk-log"}
    assert needed("paused") == needed("retired") == needed("active-development")
    assert needed("live", "saas") - needed("live") == {"saas-extension"}
    assert "live_url" in load()["project-summary"].wanted("saas", "live")
    assert "live_url" not in load()["project-summary"].wanted("saas", "active-development")


def test_titles_are_unique_within_a_section():
    for section in load().values():
        for specs in (section.fields.values(), *(f.columns for f in section.fields.values())):
            titles = [spec.title.casefold() for spec in specs]
            assert len(titles) == len(set(titles))
    assert title_of("live_url") == "Live URL" and title_of("monthly_cost_usd") == "Monthly cost USD"


# ── There and back ────────────────────────────────────────────────

@pytest.mark.parametrize("project_type", TYPES)
def test_everything_comes_back(project_type):
    data = full(project_type)
    files = write(data, project_type, "live")
    parsed = parse(files)
    assert parsed.problems == [] and parsed.data == data
    assert parsed.apex_id == "APEX-SAAS-202606-001"
    assert write(parsed.data, project_type, "live") == files


AWKWARD = ["a | b", "a \\| b", "back\\slash", "two\nlines", "# not a heading", "## Goal", "### Tasks",
           "\\# escaped", "\\\\## twice", "  ### Goal", "text\n---", "```\n# code\n```", "```", "- a",
           "1. one", "* star", "> quote", "a: b", "*emphasis*", "<b>html</b>", "&amp;", "`a|b`", "é 😀 👨‍👩‍👧",
           "[link](https://x.example)", "#hashtag", "x\n\ny", "    indented", "|", "||", "| a | b |",
           "a\n  b", "None", "Use <br> here", "<br/>", "&lt;br>", "&amp;lt;br />", "&#10;", "&amp;#58;",
           "a\\\nb", "stage 0: design: done", "````\n```\n## Costs", "None of these", "yes", "12", "2026-01-01", "~~~", "===", "a\n===", "<!-- x"]


def test_awkward_text_comes_back():
    rng = random.Random(1)
    for _ in range(300):
        text = ["\n".join(rng.sample(AWKWARD, rng.randint(1, 3))).strip() for _ in range(8)]
        if text[0] == "None" or text[7] == "None":
            continue
        data = {
            "project-summary": {"short_description": text[0], "goal": text[1], "status_note": text[2]},
            "what-works": {"working_features": text[3:5]},
            "tech-stack": {"language_versions": {text[0]: text[1], "node": text[2]}, "frontend": text[7]},
            "known-issues": {"issues": [{"description": text[5], "severity": "low", "type": "bug",
                                         "workaround": text[6], "fix_status": "open"}]},
            "task-backlog": {"tasks": [{"title": text[1], "blocked_by": [text[2], "T-001"]},
                                       {"title": text[2], "blocked_by": [text[3]]},
                                       {"title": text[3], "blocked_by": []}]}}
        parsed = parse(write(data, "saas", "active-development"))
        for section, values in data.items():
            for name, value in values.items():
                assert parsed.data[section][name] == value, (section, name)
        assert parsed.problems == []


def test_missing_and_none_are_different():
    data = full()
    data["known-issues"]["issues"] = []
    data["task-backlog"]["tasks"] = None
    data["tech-stack"]["language_versions"] = {}
    data["project-summary"]["goal"] = "  "
    data["handoff"] = {}
    files = write(data, "saas", "live")
    assert "### Issues\n\nNone" in files["docs/known-issues.md"]
    assert "### Tasks\n\n*Missing*" in files["docs/tasks.md"]
    parsed = parse(files).data
    assert parsed["known-issues"]["issues"] == [] and parsed["task-backlog"]["tasks"] is None
    assert parsed["tech-stack"]["language_versions"] == {}
    assert parsed["project-summary"]["goal"] is None
    assert parsed["handoff"]["what_was_done"] is None


def test_only_what_is_asked_for_or_known_gets_a_file():
    files = write({"project-identity": {"name": "Idea"}}, "idea", "idea")
    assert set(files) == {ROOT_FILE, "docs/project-overview.md", "docs/tasks.md"}
    files = write({"costs": {"monthly_fixed_usd": 5}}, "idea", "idea")
    assert "Monthly fixed USD | 5" in files["docs/costs.md"] and "Missing" not in files["docs/costs.md"]


def test_the_root_file_sums_up_and_is_not_read_back():
    files = write(full(), "saas", "live")
    root = files[ROOT_FILE]
    assert root.startswith("# Some text 1\n") and "**Stage:** live" in root
    assert "**Last session:** 2026-12-19 via Some text 1" in root
    assert "Live URL: https://example.com/a?b=c" in root
    assert parse({ROOT_FILE: root}).data == {}
    assert "none yet" in write({}, "idea", "idea")[ROOT_FILE]


# ── Files a person has changed ────────────────────────────────────

def test_edits_by_hand_are_read():
    files = write(full(), "saas", "live")
    files["docs/tasks.md"] = """---
apex_id: APEX-SAAS-202606-001
---
Some words of my own.

##   TASK BACKLOG ##

Notes that are nobody's field.

###  tasks
|title|ID|Priority|
|:--|:-:|--|
|First \\| thing|T-009| HIGH |
"""
    files["docs/costs.md"] = ("## Costs\r\n\r\n|Field|Value|\r\n|-|-|\r\n|Monthly fixed usd|$1,200.50|"
                              "\r\n\r\n### Cost efficiency flag\r\n\r\nwatch\r\n")
    files["docs/what-works.md"] = "## What works\n### Working features\n* one\n  more\n\n+ two\n"
    parsed = parse(files)
    assert parsed.problems == []
    assert parsed.data["task-backlog"] == {
        "tasks": [{"title": "First | thing", "id": "T-009", "priority": "high"}]}
    assert parsed.data["costs"] == {"monthly_fixed_usd": 1200.5, "cost_efficiency_flag": "watch"}
    assert parsed.data["what-works"] == {"working_features": ["one\nmore", "two"]}


@pytest.mark.parametrize("path, text, problem", [
    ("docs/tasks.md", "---\na: [\n---\n## Task backlog\n", "not valid YAML"),
    ("docs/tasks.md", "---\na: 2026-99-99\n---\n## Task backlog\n", "not valid YAML"),
    ("docs/tasks.md", "nothing here", "none of its sections"),
    ("docs/tasks.md", "## Task backlog\n### Tasks\nsecret words", "Tasks: no table found"),
    ("docs/tasks.md", "## Task backlog\n### Tasks\n|secret|\n|-|\n|x|", "a column is not one of"),
    ("docs/tasks.md", "## Task backlog\n### Tasks\nNone\n### Tasks\nNone", "Tasks is there twice"),
    ("docs/tasks.md", "## Task backlog\n## Task backlog", "Task backlog is there twice"),
    ("docs/what-works.md", "## What works\n### Working features\nsecret", "no list found"),
    ("docs/tech-stack.md", "## Tech stack\n### Language versions\n- secret", "name: value"),
    ("docs/costs.md", "## Costs\n|a|b|\n|-|-|\n|secret|1|", "not a known field"),
    ("docs/tasks.md", "## Task backlog\n### Tasks\nNone\n### Secret\nx", "not one of its fields"),
    ("docs/tasks.md", "## Task backlog\n### Tasks\nNone\n## Secret\nx", "not one of its sections"),
])
def test_what_cannot_be_read_is_said_without_repeating_it(path, text, problem):
    parsed = parse({path: text})
    assert len(parsed.problems) == 1 and problem in parsed.problems[0]
    assert "secret" not in parsed.problems[0]


@pytest.mark.parametrize("head", ["null", "- x", "text", "", "apex_id: 5"])
def test_a_file_without_usable_front_matter_is_read_all_the_same(head):
    parsed = parse({"docs/costs.md": f"---\n{head}\n---\n## Costs\n### Cost efficiency flag\nwatch\n"})
    assert parsed.data["costs"] == {"cost_efficiency_flag": "watch"} and parsed.apex_id is None


def test_text_adds_no_headings_to_the_root_file():
    data = {"handoff": {"what_is_blocked": "x\n## Immediate next steps\nno"}}
    assert write(data, "idea", "idea")[ROOT_FILE].count("\n## Immediate next steps") == 1


def test_what_is_in_no_file_is_not_in_the_data():
    files = write(full(), "saas", "live")
    del files["docs/costs.md"]
    files["docs/handoff.md"] = "## Handoff\n\n### What remains\n\nMore\n"
    parsed = parse(files)
    assert "costs" not in parsed.data and parsed.data["handoff"] == {"what_remains": "More"}


def test_a_misspelled_heading_does_not_end_up_in_the_field_before_it():
    parsed = parse({"docs/project-overview.md":
                    "## Project summary\n### Short description\nShort\n### Goals\nMoney\n"})
    assert parsed.data["project-summary"] == {"short_description": "Short"}
    assert len(parsed.problems) == 1


def test_headings_in_a_code_block_are_text():
    code = "Like this:\n\n~~~~ md\n## Costs\n### Anything\n~~~\n```\n~~~~"
    text = "## Project summary\n### Short description\n{}\n### Goal\nMoney\n## Project identity\n"
    parsed = parse({"docs/project-overview.md": text.format(code)})
    assert parsed.problems == []
    assert parsed.data["project-summary"] == {"short_description": code, "goal": "Money"}
    # A block that nobody closed does not take the rest of the file along
    for code, problems in (("```\nx", 0), ("```\n### Anything", 1)):
        parsed = parse({"docs/project-overview.md": text.format(code)})
        assert parsed.data["project-summary"]["goal"] == "Money"
        assert "project-identity" in parsed.data and len(parsed.problems) == problems


def test_lists_in_a_cell_can_be_typed_by_hand():
    text = "## Task backlog\n### Tasks\n|ID|Blocked by|\n|-|-|\n|T-001|T-002<br/> T-003<br><br />|\n|T-002||\n"
    assert parse({"docs/tasks.md": text}).data["task-backlog"]["tasks"] == [
        {"id": "T-001", "blocked_by": ["T-002", "T-003"]}, {"id": "T-002"}]


def test_numbers_and_dicts_come_back():
    for number in (0.1 + 0.2, 1e-05, 0, -3, 1e20, 12345678.9, 1e-31, 1e30, 5e-324, 1.7976931348623157e308, Decimal("5.00"), Decimal("1E+2")):
        data = {"costs": {"monthly_fixed_usd": number, "cost_items": [
            {"name": "a", "type": "free", "amount_usd": number}]}}
        assert validate(data, "idea", "idea", TODAY).problems == []
        assert parse(write(data, "idea", "idea")).data["costs"] == {
            "monthly_fixed_usd": float(number),
            "cost_items": [{"name": "a", "type": "free", "amount_usd": float(number)}]}
    data = {"tech-stack": {"language_versions": {"python": "3.10", "node": "", "url": "http://a:1"}}}
    parsed = parse(write(data, "idea", "idea"))
    assert parsed.data["tech-stack"]["language_versions"] == data["tech-stack"]["language_versions"]
    assert parsed.problems == []


def test_files_of_two_projects_are_noticed():
    files = write(full(), "saas", "live")
    files["docs/tasks.md"] = files["docs/tasks.md"].replace("202606-001", "202606-002")
    parsed = parse(files)
    assert parsed.apex_id is None and parsed.problems == ["the files belong to different projects"]


def test_random_files_never_break_the_reader():
    rng = random.Random(2)
    pieces = ["## Task backlog", "### Tasks", "| ID | Title |", "|---|---|", "| a |", "\n", "---", "```",
              "- x", "|", "## Costs", "### Goal", "None", "*Missing*", "# x", "<br>", "\\", "\x00", "a: b"]
    for _ in range(500):
        text = "\n".join(rng.choices(pieces, k=rng.randint(0, 12)))
        data = parse({path: text for path in FILES}).data
        validate(data, "saas", "live", TODAY)
        write(data, "saas", "live")


# ── The checks ────────────────────────────────────────────────────

@pytest.mark.parametrize("project_type", TYPES)
@pytest.mark.parametrize("stage", STAGE_RANK)
def test_full_documents_score_100(project_type, stage):
    report = validate(full(project_type, stage), project_type, stage, TODAY)
    assert (report.score, report.problems, report.missing) == (100, [], {})
    assert report.accepted and not report.has_secret and report.handoff_blockers == []


def test_empty_documents_score_0():
    report = validate({}, "saas", "live", TODAY)
    assert report.score == 0 and not report.accepted and report.problems == []
    assert "handoff" in report.empty_sections and "handoff" not in report.handoff_blockers
    assert "costs" in report.handoff_blockers


def test_the_score_is_weighted_and_names_what_is_missing():
    data = full("infrastructure", "active-development")
    wanted = {s.name: s.wanted("infrastructure", "active-development") for s in load().values()}
    total = sum(WEIGHTS.get(name, 1) * len(fields) for name, fields in wanted.items())
    for section, field in (("handoff", "what_remains"), ("project-summary", "goal"),
                           ("known-issues", "issues")):
        one = copy.deepcopy(data)
        one[section][field] = None
        report = validate(one, "infrastructure", "active-development", TODAY)
        assert report.score == int(100 * (total - WEIGHTS.get(section, 1)) / total)
        assert report.missing == {section: [field]}
    data["tech-stack"]["frontend"] = None  # optional
    data["known-issues"]["issues"] = []    # there are none
    assert validate(data, "infrastructure", "active-development", TODAY).score == 100


def test_a_live_project_must_be_all_but_complete():
    data = full()
    for field in ("goal", "status_note", "short_description"):
        data["project-summary"][field] = None
    data["saas-extension"] = {}
    assert validate(data, "saas", "live", TODAY).score < LIVE_READY
    assert not validate(data, "saas", "live", TODAY).accepted
    assert validate(data, "saas", "active-development", TODAY).accepted
    data = full()
    data["risk-log"]["risks"] = None  # a whole section, but only one field
    report = validate(data, "saas", "live", TODAY)
    assert report.score >= LIVE_READY and not report.accepted


@pytest.mark.parametrize("section, field, value, problem", [
    ("project-identity", "apex_id", "APEX-1", "right form"),
    ("project-identity", "stage", "secretly live", "must be one of idea"),
    ("project-identity", "name", "x" * 61, "longer than 60"),
    ("project-identity", "created_date", "yesterday", "must be a date"),
    ("project-summary", "live_url", "javascript:alert(1)", "web address"),
    ("project-summary", "goal", ["x"], "must be text"),
    ("costs", "monthly_fixed_usd", "a lot", "must be a number"),
    ("costs", "monthly_fixed_usd", float("nan"), "must be a number"),
    ("costs", "monthly_fixed_usd", True, "must be a number"),
    ("tech-stack", "language_versions", "3.12", "names and values"),
    ("what-works", "working_features", "all of it", "must be a list"),
    ("what-works", "working_features", ["a", 5], "entry 2 must be text"),
    ("metrics-kpis", "analytics_links", ["https://a.example", "javascript:alert(1)"],
     "entry 2 must be a web address"),
    ("task-backlog", "tasks", [{"id": "T-001"}], "row 1, Title is missing"),
    ("task-backlog", "tasks", ["x"], "row 1, ID is missing"),
    ("task-backlog", "tasks", [{"id": "not-an-id"}], "row 1, ID doesn't have the right form"),
    ("decision-log", "decisions", [{"id": "T-001"}], "row 1, ID doesn't have the right form"),
    ("task-backlog", "tasks", [{"blocked_by": ["T-002", 7]}], "row 1, Blocked by entry 2 must be text"),
    ("costs", "monthly_fixed_usd", 10 ** 400, "must be a number"),
    ("environment-variables", "variables", [{"name": "A", "purpose": "b", "required": "maybe",
                                             "stored_in": "x", "sensitive": True}],
     "row 1, Required must be yes or no"),
])
def test_wrong_values_are_found(section, field, value, problem):
    data = full()
    data[section][field] = value
    report = validate(data, "saas", "live", TODAY)
    assert any(p.section == section and p.field == field and problem in p.message
               for p in report.problems)
    assert not report.accepted and "secretly" not in " ".join(map(str, report.problems))


def test_a_row_may_leave_out_what_has_a_default():
    data = full()
    data["environment-variables"]["variables"] = [
        {"name": "A", "purpose": "b", "required": True, "stored_in": "x"}]
    assert validate(data, "saas", "live", TODAY).problems == []


def test_a_security_task_is_fine():
    data = full()
    data["task-backlog"]["tasks"][0]["type"] = "security"
    assert validate(data, "saas", "live", TODAY).problems == []


# Put together here, so that no scanner takes this file for a leak
LETTERS = "aB3dE5gH7jK9mN1pQ2rS4tU6vW8xY0zA"
SECRETS = [
    "sk-" + LETTERS, "sk-ant-" + LETTERS, "sk_live_" + LETTERS, "ghp_" + LETTERS,
    "github_pat_" + LETTERS, "nvapi-" + LETTERS, "xoxb-" + LETTERS, "AIza" + LETTERS + "abc",
    "AKIA" + "ABCDEFGH12345678", "re_" + LETTERS[:9] + "_" + LETTERS, "whsec_" + LETTERS,
    "eyJ" + LETTERS + "." + LETTERS + "." + LETTERS, "1234567890:" + LETTERS + "abc",
    # A Cloudflare tunnel token: base64 of {"a":...,"t":...,"s":...}, no dots
    base64.b64encode(('{"a":"' + LETTERS + '","t":"' + LETTERS + '","s":"' + LETTERS + '"}').encode()).decode(),
    "-----BEGIN RSA " + "PRIVATE KEY-----", "postgres://user:" + "hunter22@db.example/x",
    "AWS_SECRET_ACCESS_KEY=" + LETTERS, "JWT_SECRET_KEY: " + LETTERS, "ENCRYPTION_KEY=" + LETTERS,
    "the password: " + LETTERS, '{"api_key": "' + LETTERS + '"}', "xai-" + LETTERS,
    "Bearer " + LETTERS,"ANTHROPIC_API_KEY=" + LETTERS, 'DB_PASSWORD = "' + LETTERS + '"']


@pytest.mark.parametrize("secret", SECRETS)
def test_secrets_are_found_wherever_they_are(secret):
    for section, field, value in (
            ("project-summary", "status_note", f"The key is {secret} for now"),
            ("local-run", "run_steps", ["start", secret]),
            ("tech-stack", "language_versions", {"python": secret}),
            ("environment-variables", "variables", [{"name": "A", "purpose": secret}])):
        data = full()
        data[section][field] = value
        report = validate(data, "saas", "live", TODAY)
        assert report.has_secret and not report.accepted
        found = [p for p in report.problems if p.message == SECRET]
        assert [(p.severity, p.section, p.field) for p in found] == [("critical", section, field)]
        assert LETTERS[:8] not in " ".join(map(str, report.problems))


@pytest.mark.parametrize("text", [
    "ANTHROPIC_API_KEY", "Set ANTHROPIC_API_KEY=<your key>", "DATABASE_URL=postgres://user:pass@host/db".replace(
        "pass", "<password>"), "HERMES_API_KEY=$(openssl rand -hex 32)", "export TOKEN=$OTHER_TOKEN",
    "a bearer token in the Authorization header", "http://127.0.0.1:8001/health", "git@github.com:a/b.git",
    "task-backlog-and-decision-log", "postgresql://$USER:$PASSWORD@localhost/x", "token=required",
    "https://example.com/a:b@c", "sha256:" + "a1" * 32, "Rotate the password = yearly job"])
def test_ordinary_text_is_not_a_secret(text):
    data = full()
    data["project-summary"]["status_note"] = text
    assert validate(data, "saas", "live", TODAY).problems == []


@pytest.mark.parametrize("text", [
    "token" * 20000 + "!", "token=" * 20000, "eyJaaaaaaaa-" * 8000 + "." + "a" * 50000, "sk-" * 30000,
    "bearer " * 10000, "postgres://a:" * 8000])
def test_a_long_text_is_searched_quickly(text):
    start = time.perf_counter()
    secret_pattern.search(text)
    assert time.perf_counter() - start < 5


def test_a_list_that_is_none_does_not_stop_the_checks():
    data = full()
    data["saas-extension"]["free_tier_enforcement"] = "client-side"
    data["known-issues"]["issues"] = 42
    assert "must be a list" in [p.message for p in validate(data, "saas", "live", TODAY).problems]
    data = full("governed-system")
    data["governed-system-extension"].update(current_stage="stage-3-small-live", risk_limits=42)
    problems = validate(data, "governed-system", "live", TODAY).problems
    assert "must be a list" in [p.message for p in problems]


def test_an_old_handoff_is_a_warning():
    data = full()
    for days, stage, warned in ((7, "live", False), (8, "live", True), (8, "active-development", True),
                                (99, "paused", False)):
        data["handoff"]["last_session_date"] = (TODAY - timedelta(days=days)).isoformat()
        report = validate(data, "saas", stage, TODAY)
        assert [p.severity for p in report.problems] == (["warning"] if warned else [])
        assert report.accepted


def test_a_free_tier_enforced_by_the_client_needs_a_logged_issue():
    data = full()
    data["saas-extension"]["free_tier_enforcement"] = "client-side"
    data["known-issues"]["issues"][0].update(type="bug")
    report = validate(data, "saas", "live", TODAY)
    assert [p.severity for p in report.problems] == ["critical"] and not report.has_secret
    assert validate(data, "saas", "active-development", TODAY).problems == []
    data["known-issues"]["issues"][0].update(type="security", severity="critical", fix_status="open")
    assert validate(data, "saas", "live", TODAY).problems == []
    data["known-issues"]["issues"][0]["fix_status"] = "resolved"
    assert validate(data, "saas", "live", TODAY).problems != []


def test_limits_must_be_in_code_before_real_money():
    data = full("governed-system")
    extension = data["governed-system-extension"]
    for stage, limits, fine in (
            ("stage-2-paper", [{"name": "a", "value": "b", "enforced_in_code": False}], True),
            ("stage-3-small-live", [{"name": "a", "value": "b", "enforced_in_code": True}], True),
            ("stage-3-small-live", [{"name": "a", "value": "b", "enforced_in_code": False}], False),
            ("stage-4-expansion", [], False)):
        extension.update(current_stage=stage, risk_limits=limits)
        problems = validate(data, "governed-system", "live", TODAY).problems
        assert (problems == []) is fine, (stage, limits)
