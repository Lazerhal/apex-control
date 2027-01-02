"""From an approved spec to a repo and a project (src/scaffold.py, src/scaffold_files.py), in the API and
in Telegram. Repos are made in temporary folders, and GitHub is a fake gh and a bare repo beside them."""
import asyncio
import json
import os
import subprocess
import threading
import uuid
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import select

from src import approvals, idea_spec, scaffold
from src import scaffold_files as starter
from src.config import get_settings
from src.db.models import Idea, Project
from src.scribe.schema import FILES
from tests.conftest import INTERNAL_KEY
from tests.test_approvals import told  # noqa: F401 (fixture)
from tests.test_austin_build_weekly import idea, ref, sessions  # noqa: F401 (fixture)
from tests.test_austin_projects import apx, bot, send  # noqa: F401 (fixtures)

SPEC = """## Problem
Quotes for the shop get **lost** in email. Nobody knows which ones are still open.
## Who it is for
The three partners.
## Core features for a first version
- **List** of quotes
  - newest first
- Reminders after `3` days.
## Out of scope for now
None.
## Technical approach
- One page and SQLite
## Open questions
- Who enters them?
## First three steps
1. Write down the fields of a quote
2. Build the list page,
   with one table
3. Try it for a week"""

FAKE_GH = """#!/usr/bin/env python3
import json, os, sys
here = os.path.dirname(os.path.abspath(__file__))
args = sys.argv[1:]
with open(os.path.join(here, "calls"), "a") as f:
    f.write(json.dumps(args) + "\\n")
with open(os.path.join(here, "answers.json")) as f:
    answers = json.load(f)
what = next(a for a in args if a in answers)
code, answer = answers[what]
print(answer if code == 0 else "", end="")
print("" if code == 0 else answer, end="", file=sys.stderr)
sys.exit(code)
"""


def git(folder, *args):
    # Without GIT_DIR and the like, which a git hook that runs these tests would pass on
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    done = subprocess.run(["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          capture_output=True, text=True, env={**env, "HOME": "/nonexistent"})
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def add(folder, files, message="more"):
    for path, text in files.items():
        file = Path(folder) / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
    git(folder, "add", "-A")
    git(folder, "commit", "-qm", message)


@pytest.fixture
def places(tmp_path, monkeypatch):
    """The folder for repos, and a checkout of the templates like the real one."""
    home = tmp_path / "home"
    (home / "repos").mkdir(parents=True)
    # A personal git setup that must make no difference
    (home / "ignore").write_text("CLAUDE.md\ndocs\n")
    (home / "hooks").mkdir()
    (home / "hooks" / "pre-commit").write_text("#!/bin/sh\nexit 1\n")
    (home / "hooks" / "pre-commit").chmod(0o755)
    (home / ".gitconfig").write_text(f"[core]\n\texcludesFile = {home}/ignore\n\thooksPath = {home}/hooks\n"
                                     "[commit]\n\tgpgSign = true\n[init]\n\tdefaultBranch = other\n"
                                     "[push]\n\tfollowTags = true\n"
                                     f"[filter \"up\"]\n\tclean = tr a-z A-Z\n")
    (home / ".config" / "git").mkdir(parents=True)
    (home / ".config" / "git" / "attributes").write_text("*.md filter=up\n")
    templates = home / "repos" / "apex-project-templates"
    templates.mkdir()
    git(templates, "init", "-q", "-b", "main")
    add_plain = {f"templates/{kind}/{path}": text for kind in starter.TYPES for path, text in {
        "APEX.md": "# [Project Name]\n**APEX ID:** APEX-SAAS-YYYYMM-NNN",
        "docs/project-overview.md": "Free tier enforced client-side"}.items()}
    add(templates, {"README.md": "templates", **add_plain,
                    "templates/saas/docs/launch.md": "# [Project Name] in [repo], [stage]\nAPEX-SAAS-YYYYMM-NNN, [price]",
                    "templates/saas/app/list.py": "x = [repo]\n", "templates/saas/run.sh": "#!/bin/sh\n"})
    (templates / "templates/saas/run.sh").chmod(0o755)
    git(templates, "commit", "-qam", "run")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(get_settings(), "scaffold_dir", "~/repos")
    monkeypatch.setattr(get_settings(), "scaffold_templates_dir", "~/repos/apex-project-templates")
    return home / "repos"


@pytest.fixture
async def ready(client, idea, db, told, places):
    """The idea with an approved spec."""
    await set_spec(db, client, idea)
    return idea


async def set_spec(db, client, idea, text=SPEC):
    async with sessions()() as session:
        row = (await session.execute(select(Idea).where(Idea.id == uuid.UUID(idea["id"])))).scalar_one()
        idea_spec.keep(row, text, idea_spec.HUNTER)
        idea_spec.approve(row, idea_spec.current(row).number, "telegram")
        await session.commit()


def path(idea, step=""):
    return f"/api/ideas/{idea['id']}/repo{step}"


async def ask(client, idea, step="", **options):
    res = await client.post(path(idea, step), json=options)
    assert res.status_code == 201, res.text
    return res.json()["key"]


async def refused(client, idea, status, step="", **options):
    res = await client.post(path(idea, step), json=options)
    assert res.status_code == status, res.text
    return res.json()["detail"]


async def confirm(client, key):
    code = (await client.post(f"/api/approvals/{key}/approve")).json()["confirm_code"]
    res = await client.post(f"/api/approvals/{key}/confirm", json={"code": code})
    assert res.status_code == 200 and res.json()["status"] == "approved", res.text


async def make(client, idea, **options):
    key = await ask(client, idea, **options)
    await confirm(client, key)
    await scaffold.run_job(sessions())
    return key


def left(places):
    return sorted(p.name for p in places.iterdir() if p.name != "apex-project-templates")


async def outcome(db, key):
    row = await db.fetchrow("select outcome, outcome_by from approval_requests where number = $1", int(key[2:]))
    return row["outcome"], (row["outcome_by"] or "").endswith("(not counted)")


# ── Name, folder, key and type ────────────────────────────────────

@pytest.mark.parametrize("name, folder", [
    ("Quote tracker", "quote-tracker"), ("  Dad's Farm & Winch!! ", "dads-farm-winch"), ("Café 3D", "cafe-3d"),
    ("../../etc/passwd", "etc-passwd"), ("-rf .git", "rf-git"), ("日本", None), ("x" * 70, "x" * 40),
    ("one two three four five six seven eight nine", "one-two-three-four-five-six-seven-eight")])
def test_a_folder_from_a_name(name, folder):
    assert starter.default_folder(name) == folder


def test_a_key_from_a_name():
    key = starter.default_key
    assert key("The Quote Tracker App", set()) == "QTA"
    assert key("Quote tracker", set()) == "QUT"
    assert key("Quote tracker", {"QUT", "QTR"}) == "QUO"
    assert key("Winch", set()) == "WIN" and key("日本", set()) is None
    assert key("Great Radio Old Kites", set()) == "GRR"
    taken = {f"Q{a}{b}" for a in "ABCDEFGHIJKLMNOPQRSTUVWXYZ" for b in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"}
    assert key("Quote tracker", taken) not in taken


def test_the_type_is_guessed_from_what_the_spec_wants():
    every = set(starter.TYPES)
    assert starter.guess_type(SPEC, every) == "product-tool"
    paid = SPEC.replace("- One page and SQLite", "- Sign up, a subscription through Stripe")
    assert starter.guess_type(paid, every) == "saas"
    assert starter.guess_type(paid, {"content-engine", "product-tool"}) == "product-tool"
    # What it leaves out doesn't count
    assert starter.guess_type(SPEC.replace("None.", "Sign up, billing and a subscription"), every) == "product-tool"
    assert starter.guess_type(SPEC.replace("- Who", "- A blog with affiliate posts?\n- Who"), every) == "content-engine"


# ── What the spec says ────────────────────────────────────────────

def test_points_of_a_section():
    assert starter.points("Intro:\n- one\n  goes on\n  - nested\n    more of it\n- [ ] **two** `x`\n\nAfter") == [
        "one goes on", "two x"]
    assert starter.points("A line\nthat goes on.\n\nAnother.") == ["A line that goes on.", "Another."]
    assert starter.points("Slow.\n\n- lost\n- late", prose=True) == ["Slow.", "lost", "late"]
    assert starter.points("### Step 1\nWrite\nit down\n### Step 2\nBuild") == ["Write it down", "Build"]
    assert starter.points("- None.\n- TBD\n-  \n---") == []
    assert starter.points("### Data\n* [a link](https://x.y) and *this*") == ["a link and this"]


def test_code_blocks_in_a_section():
    steps = "1. Install it\n   ```sh\n   # the server\n   - npm i\n   ```\n   and start it\n2. Try it"
    assert starter.points(steps) == ["Install it and start it", "Try it"]
    assert starter.points("- TBD\n```\n1. Delete the database\n```") == []
    assert starter.points("```\n1. Draw it\n2. Build it\n```") == ["Draw it", "Build it"]
    assert starter.points("Look:\n~~~~\n```\n# x\n~~~~\nThen decide.") == ["Look:", "Then decide."]
    assert starter.points("```\n1. one\n2. two\n```") == ["one", "two"]  # a model's habit: all of it in a block
    assert starter.points("- one\n```\n- two") == ["one", "two"]  # never closed


def test_the_projects_facts_come_from_the_spec():
    assert starter.summary(SPEC) == ("Quotes for the shop get lost in email. Nobody knows which ones are still open.")
    assert starter.goal(SPEC) == "A first version that works, with: List of quotes; Reminders after 3 days"
    assert [step.title for step in starter.steps(SPEC)] == [
        "Write down the fields of a quote", "Build the list page, with one table", "Try it for a week"]
    long = SPEC.replace("Quotes for the shop", "Quotes " + "word " * 60)
    assert len(starter.summary(long)) <= starter.DESCRIPTION_CHARS and starter.summary(long).endswith("…")
    (first, *_) = starter.steps(SPEC.replace("Write down", "Write " * 60))
    assert len(first.title) <= starter.TITLE_CHARS and first.description.startswith("Write Write")
    assert starter.summary("") is None and starter.goal("") is None and starter.steps("") == []


def project(**changes):
    values = {"name": "Quote tracker", "key": "QUT", "type": "saas", "folder": "quote-tracker",
              "local_path": "~/repos/quote-tracker", "spec": idea_spec.Version(2, "hunter", None, None, SPEC),
              "approved_on": date(2026, 12, 31), "idea_ref": "abc123",
              "template": starter.Template("saas", "1234567")}
    return starter.Project(**{**values, **changes})


def files(**changes):
    return {path: content.decode() for path, content in starter.starter_files(
        project(**changes), "APEX-SAAS-202612-0A1B", date(2026, 12, 31)).items()}


def test_the_files_hold_the_spec_and_nothing_made_up():
    made = files()
    assert SPEC.strip() in made["docs/spec.md"] and "Version 2, approved by Hunter on 2026-12-31" in made["docs/spec.md"]
    assert "**APEX ID:** APEX-SAAS-202612-0A1B" in made["APEX.md"]
    assert "| T-002 | Build the list page, with one table |" in made["docs/tasks.md"]
    assert "*Missing*" in made["docs/tech-stack.md"]
    assert ".env" in made[".gitignore"].splitlines() and "QUT" in made["CLAUDE.md"]
    assert set(made) - {"README.md", "CLAUDE.md", ".gitignore", "APEX.md", "docs/spec.md"} <= set(FILES)


def test_the_templates_own_files():
    made = files(template=starter.Template("saas", "1", {
        "README.md": b"# [Project Name] ([repo], [stage])\nAPEX-SAAS-YYYYMM-NNN [what it costs]",
        "docs/project-overview.md": b"old form", "APEX.md": b"old form", "docs/spec.md": b"mine",
        "app/x.py": b"y[repo]", }))
    assert made["README.md"] == ("# Quote tracker (quote-tracker, planning)\nAPEX-SAAS-202612-0A1B [what it costs]")
    assert made["app/x.py"] == "y[repo]"
    assert "old form" not in made["docs/project-overview.md"] + made["APEX.md"] and SPEC in made["docs/spec.md"]


def files_raw(template):
    return starter.starter_files(project(template=starter.Template("saas", "1", template)), "APEX-SAAS-202612-0A1B",
                                 date(2026, 12, 31))


@pytest.mark.parametrize("template, why", [
    ({"../out.md": b"x"}, "isn't safe"), ({"a/.git/config": b"x"}, "isn't safe"), ({"/etc/x": b"x"}, "isn't safe"),
    ({".GIT/hooks/x": b"x"}, "isn't safe"), ({"a\nb": b"x"}, "isn't safe"), ({"docs": b"x"}, "both as a file"),
    ({".env": b"A=1"}, ".env holds"), ({"c.txt": b"ghp_" + b"a1" * 18}, "c.txt holds"),
    ({"deploy/prod.key": b"x"}, "prod.key holds"), ({"s.py": b"DB_PASSWORD = 'correct-horse'"}, "s.py holds"),
    ({"s.py": b"api_key: 'hunter2x9'"}, "s.py holds"), ({"s": b"x://postgres:h7Fd9sKq2@localhost/a"}, "s holds"),
    ({"utf16.txt": "DB_PASSWORD = 'correct-horse'".encode("utf-16")}, "utf16.txt holds"),
    ({"s": b"x://shop:shop@db.example.net/a"}, "s holds"), ({"s": b"x://shop:shop@localhost.shop.net/a"}, "s holds"),
    ({"s.py": b"db_password = 'correct horse battery staple'"}, "s.py holds"),
    ({"s.py": b"password = 'purple monkey'"}, "s.py holds"), ({"s.py": b"password = 'MyPassword2024'"}, "s.py holds"),
    ({"c.yml": b"password: hunter-secret-42"}, "c.yml holds"), ({"c": b"DB_PASSWORD=blue-horse-42"}, "c holds"),
    ({"k.txt": b"MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7VJTUt9Us8cKj\n" * 3}, "k.txt holds"),
    ({"c.yml": b"db:\n  password: MyPassword!23  # shop\n"}, "c.yml holds"), ({"c": b"DB_PASS=Blue#horse"}, "c holds"),
    ({"c": b"DB_PASSWORD=Hunter2024"}, "c holds"), ({"c": b'{\n "db_pass": "Hunter2024",\n}'}, "c holds"),
    ({"s.py": b"PASS = 'Blue#horse'"}, "s.py holds"), ({"c.yml": b"password: xK9vQ2mL  # shop"}, "c.yml holds"),
    ({"s": b"x://shop:password@db.example.net/a"}, "s holds"),
    ({"s.py": b"db_password: 'password!'"}, "s.py holds"), ({"s.py": b"password = 'MyPassword!23'"}, "s.py holds"),
    ({"s.py": b"password = 'SuperSecretPassword'"}, "s.py holds"), ({"s.json": b'{"db_password": "MyStrongPassword"}'}, "s.json holds"), ({"README.md": b"password = 'MyPassword2024'"}, "README.md holds"), ({"s": b"API_TOKEN=MTk4NjIyNDgz.Cl2FMQ.ZnCjm1XVW7"}, "s holds")])
def test_files_that_may_not_be_there(template, why):
    with pytest.raises(starter.NotSafe, match=why):
        files_raw(template)
    harmless = b"access_token = oauth2_client.fetch_token()\ntoken = settings.oauth2_token\n<li data-key=\"section-1-heading\">"
    harmless += b"\nurl: postgres://postgres:postgres@localhost:5432/app\nPOSTGRES_PASSWORD: 'postgres'\n"
    harmless += b"passwordHint = 'eight or more letters'\npassword: 'At least 8 characters'\n"
    harmless += b"DATABASE_URL=postgresql://user:password@localhost:5432/db\n" + b"0a" * 32 + b"\n" + b"1b" * 32 + b"\n"
    harmless += b"2c" * 32 + b"\npassword = get_secret2('x')\npassword: config.db2.password\n"
    harmless += b"password: ${DB_PASSWORD}\npassword = a or b!\ncompass: north!east\nbypass = x != yyyyyyyy\n"
    harmless += b"pass: 'Step 2 is done!'\nbypass = 'Hunter2024'\ndb_pass = '$DB_Pass1'\n"
    harmless += b"Password: Argon2id\npassword: varchar255\nPassword: OAuth2 Login\n"
    harmless += b"password: 'newPassword'\npassword = 'password'\npassword_key = 'my_password'\n"
    harmless += b"password: 'Current value'\npassword_label = 'new-password'\nPASSWORD_URL = '/new/password?a=b'\n"
    harmless += b'DB_PASSWORD: "${DB_PASSWORD:?set it in infra/.env}"\n'
    harmless += b"password = 'Enter it here'\nHEADER_TOKEN = 'X-Api-Token'\npassword_url = '/reset-password'\n"
    assert files_raw({".env.example": b"API_KEY=\n", "app.py": harmless, "logo.png": b"\x89PNG\x00\xff"})["logo.png"] == b"\x89PNG\x00\xff"


# ── Asking ────────────────────────────────────────────────────────

async def test_the_request_says_what_will_be_made_and_makes_nothing(client, ready, places, db):
    view = (await client.get(path(ready))).json()
    assert (view["state"], view["request"], view["project"]) == ("ready", None, None)
    shown = (await client.post(path(ready, "/preview"), json={})).json()
    assert (shown["name"], shown["key"], shown["type"], shown["folder"], shown["guessed_type"]) == (
        "Quote tracker", "QUT", "product-tool", "quote-tracker", True)
    assert {t["type"] for t in shown["types"]} == set(starter.TYPES)
    key = await ask(client, ready)
    req = (await client.get(f"/api/approvals/{key}")).json()
    assert (req["type"], req["level"], req["status"]) == ("idea.scaffold", "L3", "pending")
    assert req["description"] == shown["description"]
    for line in ("Name: Quote tracker", "Project key: QUT (it can't be changed later)",
                 "Type: product-tool, a tool or digital product (a guess from the spec)",
                 "Folder: ~/repos/quote-tracker (new, branch main, one commit)", "GitHub: nothing goes there",
                 "In APEX: in planning, with 3 tasks from the spec's first steps"):
        assert line in req["description"].split("\n")
        assert req["description"].index(line) < 600  # what a Telegram notice shows
    assert f"{len(shown['files'])} files: {', '.join(f['path'] for f in shown['files'])}" in req["description"]
    await scaffold.run_job(sessions())  # not approved yet
    assert left(places) == [] and await db.fetchval("select count(*) from projects") == 0
    assert (await client.get(path(ready))).json()["request"]["key"] == key


async def test_asking_again_replaces_the_request(client, ready, db):
    first = await ask(client, ready)
    second = await ask(client, ready, key="tool", name="Shop quotes", type="saas", folder="quotes")
    assert await db.fetchval("select status from approval_requests where number = $1", int(first[2:])) == "cancelled"
    text = (await client.get(f"/api/approvals/{second}")).json()["description"]
    assert "Name: Shop quotes\nProject key: TOOL" in text and "Type: saas, an app people subscribe to\n" in text
    assert "docs/launch.md" in text and "app/list.py" in text and "~/repos/quotes (" in text
    await confirm(client, second)
    assert "is approved and starts within a minute" in await refused(client, ready, 409)


@pytest.mark.parametrize("options, status, why", [
    ({"key": "apx"}, 409, "APX is taken"), ({"key": "A1"}, 422, "two to five letters"),
    ({"key": "today"}, 422, "a word in Austin's commands"), ({"type": "infrastructure"}, 422, "no template for that type"),
    ({"folder": "../x"}, 422, "lower-case letters"), ({"folder": ".git"}, 422, "lower-case letters"),
    ({"folder": "a--b"}, 422, "lower-case letters"), ({"folder": "x" * 41}, 422, "lower-case letters"),
    ({"folder": "apex-project-templates"}, 409, "already something at ~/repos/apex-project-templates"),
    ({"folder": "link"}, 409, "already something"), ({"folder": "moved"}, 409, "another project's folder"),
    ({"name": "x" * 61}, 422, "at most 60"), ({"name": "a\nb"}, 422, "one line"), ({"odd": "1"}, 422, None)])
async def test_what_can_not_be_asked_for(client, ready, apx, places, db, options, status, why):
    (places / "link").symlink_to("/nonexistent")
    await db.execute("update projects set local_path = '~/repos/moved'")
    detail = await refused(client, ready, status, **options)
    assert why is None or why in detail
    assert await db.fetchval("select count(*) from approval_requests") == 0


async def test_a_deleted_projects_key_is_not_suggested_but_can_be_chosen(client, ready):
    old = (await client.post("/api/projects", json={"name": "Old", "type": "saas", "key": "QUT"})).json()
    await client.delete(f"/api/projects/{old['id']}")
    assert (await client.post(path(ready, "/preview"), json={})).json()["key"] == "QTR"
    chosen = (await client.post(path(ready, "/preview"), json={"key": "QUT"})).json()
    assert chosen["key"] == "QUT" and "It was the key of Old, which you removed" in chosen["description"]


async def test_only_an_approved_spec_and_only_hunter(client, idea, places, db, app, monkeypatch):
    assert "no approved spec yet" in await refused(client, idea, 409)
    await set_spec(db, client, idea)
    for headers in ({"X-Bot-Auth": INTERNAL_KEY}, {"X-Bot-Auth": INTERNAL_KEY, "X-Telegram-User": "1"}):
        import httpx
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test",
                                     headers=headers) as other:
            for step in ("", "/preview", "/github"):
                assert (await other.post(path(idea, step), json={})).status_code == 403
            assert (await other.get(path(idea))).status_code == 200
    # Nor through the general door, where its text could say anything
    for kind in ("idea.scaffold", "idea.scaffold.github"):
        res = await client.post("/api/approvals", json={"type": kind, "title": "t", "description": "d",
                                                        "requested_by": "x", "proposed_action": {}})
        assert res.status_code == 422 and "/repo" in res.json()["detail"]
    monkeypatch.setattr(get_settings(), "scaffold_templates_dir", "~/repos/none")
    assert "git clone https://github.com/Lazerhal/apex-project-templates ~/repos/none" in await refused(client, idea, 409)


async def test_a_spec_with_a_key_in_it(client, ready, db):
    await set_spec(db, client, ready, SPEC.replace("One page", "Use sk-ant-" + "a1b2" * 10))
    detail = await refused(client, ready, 409)
    assert "the spec or the idea's name holds something that looks like a key" in detail and "a1b2" not in detail


# ── Making it ─────────────────────────────────────────────────────

async def test_the_repo_and_the_project(client, ready, places, db, told):
    preview = (await client.post(path(ready, "/preview"), json={"type": "saas"})).json()
    key = await make(client, ready, type="saas")
    folder = places / "quote-tracker"
    assert left(places) == ["quote-tracker"]
    assert git(folder, "ls-files").split("\n") == sorted(f["path"] for f in preview["files"])
    assert git(folder, "status", "--porcelain", "--ignored") == "" and git(folder, "branch", "--show-current") == "main"
    assert git(folder, "log", "--format=%an <%ae> %s") == (
        "APEX <apex@localhost> Start Quote tracker from its approved spec")
    assert git(folder, "remote") == ""
    row = await db.fetchrow("select * from projects")
    assert (row["key"], row["name"], row["type"], row["stage"], row["local_path"], row["github_repo"]) == (
        "QUT", "Quote tracker", "saas", "planning", "~/repos/quote-tracker", None)
    launch = (folder / "docs/launch.md").read_text()
    assert launch == f"# Quote tracker in quote-tracker, planning\n{row['apex_id']}, [price]"
    assert (folder / "app/list.py").read_text() == "x = [repo]\n"
    assert git(folder, "ls-files", "-s", "run.sh", "README.md").count("100755") == 1
    assert await db.fetch("select apex_task_id, title from tasks order by 1") == [
        ("T-001", "Write down the fields of a quote"), ("T-002", "Build the list page, with one table"),
        ("T-003", "Try it for a week")]
    assert tuple(await db.fetchrow("select status, promoted_to_project_id from ideas")) == ("promoted", row["id"])
    assert await outcome(db, key) == ("ok", False)
    assert any(m.startswith(f"{key}: Quote tracker is a project now (QUT)") for m in told)
    view = (await client.get(path(ready))).json()
    assert (view["state"], view["project"]["key"], view["request"]) == ("made", "QUT", None)
    assert "is a project already" in await refused(client, ready, 409)
    # A second round has nothing to do
    await scaffold.run_job(sessions())
    assert await db.fetchval("select count(*) from projects") == 1


async def test_scribe_writes_the_same_documents(client, ready, places, db):
    """What is in the repo is what APEX has: a sync writes the very same files, and an import of the repo
    finds nothing new."""
    from src.scribe import repo_docs, sync
    await make(client, ready, type="saas")
    project_id = await db.fetchval("select id from projects")
    synced = await sync.sync_project(project_id)
    assert synced.status == "in_sync"
    async with sessions()() as session:
        row = await session.get(Project, project_id)
        folder = sync.folder_of(row)
    for name in synced.written:
        assert (places / "quote-tracker" / name).read_text() == (folder / name).read_text(), name
    documents, problems = repo_docs.read_repo(places / "quote-tracker")
    plan, _ = await repo_docs.diff("QUT", documents)
    assert not problems and not plan.problems and plan.empty and not plan.kept and not plan.identity
    assert set(documents) | {"APEX.md"} == set(synced.written)


async def test_a_deleted_projects_idea_can_become_one_again(client, ready, places, db):
    await make(client, ready)
    await client.delete(f"/api/projects/{await db.fetchval('select id from projects')}")
    assert (await client.get(path(ready))).json()["state"] == "ready"
    assert "already something at ~/repos/quote-tracker" in await refused(client, ready, 409, folder="quote-tracker")
    await make(client, ready, name="Better")
    assert left(places) == ["better", "quote-tracker"]
    assert await db.fetchval("select name from projects where deleted_at is null") == "Better"


async def test_a_template_with_a_link(client, ready, places):
    templates = places / "apex-project-templates"
    (templates / "templates/saas/link").symlink_to("/etc/passwd")
    add(templates, {})
    assert "has a link, link" in await refused(client, ready, 409, type="saas")
    await ask(client, ready)  # the other types are as they were


async def test_while_apex_is_paused_nothing_is_made(client, ready, places, db, monkeypatch):
    key = await ask(client, ready)
    await confirm(client, key)
    await client.post("/api/control/pause", json={})
    await scaffold.run_job(sessions())
    assert left(places) == [] and await outcome(db, key) == (None, False)
    # Paused while the folder was being made
    await client.post("/api/control/resume")
    real = scaffold._make_folder

    async def slow(*args):
        await real(*args)
        assert (await client.post("/api/control/pause", json={})).status_code == 200
    monkeypatch.setattr(scaffold, "_make_folder", slow)
    await scaffold.run_job(sessions())
    assert left(places) == [] and await outcome(db, key) == (None, False)
    monkeypatch.setattr(scaffold, "_make_folder", real)
    await client.post("/api/control/resume")
    await scaffold.run_job(sessions())
    assert left(places) == ["quote-tracker"]


async def test_what_changed_since_he_read_it_stops_it(client, ready, places, db, told):
    async def stopped(why, **options):
        key = await ask(client, ready, **options)
        await confirm(client, key)
        await change()
        before = left(places)
        await scaffold.run_job(sessions())
        assert await outcome(db, key) == ("failed", True) and why in told[-1], told[-1]
        assert left(places) == before and await db.fetchval("select count(*) from projects where key = 'QUT'") == taken

    taken = 0

    async def change():
        add(places / "apex-project-templates", {"templates/product-tool/NEW.md": "x"})
    await stopped("something changed since you read the request")

    async def change():
        (places / "quote-tracker").mkdir()
        (places / "quote-tracker" / "mine.txt").write_text("mine")
    await stopped("already something at ~/repos/quote-tracker")
    assert (places / "quote-tracker" / "mine.txt").read_text() == "mine"

    async def change():
        await set_spec(db, client, ready, SPEC + " or two")
    await stopped("something changed", folder="other")

    async def change():
        await client.post(f"/api/ideas/{ready['id']}/spec/redraft", json={})
    await stopped("no approved spec yet", folder="other")
    await set_spec(db, client, ready)

    async def change():
        await client.post("/api/projects", json={"name": "Other", "type": "saas", "key": "QUT"})
    taken = 1
    await stopped("The project key QUT is taken", folder="other")
    assert await db.fetchval("select level from action_levels where type = 'idea.scaffold'") == "L3"


async def test_an_update_of_apex_that_changes_a_files_text_stops_it(client, ready, places, db, told, monkeypatch):
    """The request names the files; what is in them is held to what he could read then, too."""
    key = await ask(client, ready)
    await confirm(client, key)
    real = starter.starter_files
    with monkeypatch.context() as updated:
        updated.setattr(starter, "starter_files", lambda *args: {**real(*args), "CLAUDE.md": b"Other rules"})
        await scaffold.run_job(sessions())
    assert await outcome(db, key) == ("failed", True) and "something changed since" in told[-1]
    assert left(places) == []


async def test_a_suggested_folder_is_a_free_one(client, ready, places, db):
    """The page has no field for another one before it has shown something."""
    (places / "quote-tracker").mkdir()
    await db.execute("update projects set local_path = null")
    assert (await client.post(path(ready, "/preview"), json={})).json()["folder"] == "quote-tracker-2"
    (places / "quote-tracker-2").mkdir()
    assert (await client.post(path(ready, "/preview"), json={})).json()["folder"] == "quote-tracker-3"
    assert "already something" in await refused(client, ready, 409, folder="quote-tracker")
    await db.execute("update ideas set title = '見積もり'")
    shown = (await client.post(path(ready, "/preview"), json={})).json()
    assert (shown["name"], shown["folder"], shown["key"]) == ("見積もり", f"project-{ref(ready['id'])}", "NEP")
    await make(client, ready)
    assert (places / f"project-{ref(ready['id'])}" / "docs/spec.md").exists()


async def test_a_suggestion_does_not_replace_a_request_that_can_be_done(client, ready, places, db):
    first = await ask(client, ready)
    await db.execute("insert into action_levels (type, level, clean_runs) values ('idea.scaffold', 'L1', 0) "
                     "on conflict (type) do update set level = 'L1'")
    second, third = await ask(client, ready), await ask(client, ready)
    status = {f"A-{row['number']}": row["status"] for row in await db.fetch("select number, status from approval_requests")}
    assert status == {first: "pending", second: "cancelled", third: "pending"}
    await confirm(client, first)
    await scaffold.run_job(sessions())
    assert left(places) == ["quote-tracker"]


async def test_asking_for_what_was_shown(client, ready, places, db):
    shown = (await client.post(path(ready, "/preview"), json={})).json()
    add(places / "apex-project-templates", {"templates/product-tool/NEW.md": "x"})
    assert "changed since you looked" in await refused(client, ready, 409, seen=shown["contents"])
    assert await db.fetchval("select count(*) from approval_requests") == 0
    shown = (await client.post(path(ready, "/preview"), json={})).json()
    await ask(client, ready, seen=shown["contents"])


async def test_the_files_are_looked_through_in_a_thread(client, ready, places, monkeypatch):
    """A large template would hold up the whole API and every job."""
    real, where = starter.starter_files, []
    monkeypatch.setattr(starter, "starter_files", lambda *args: where.append(threading.get_ident()) or real(*args))
    await client.post(path(ready, "/preview"), json={})
    await make(client, ready)
    assert where and threading.get_ident() not in where


async def test_the_day_between_the_request_and_the_job_does_not_stop_it(client, ready, places, db):
    key = await ask(client, ready)
    contents = json.loads(await db.fetchval("select proposed_action from approval_requests"))["contents"]
    async with sessions()() as session:
        idea = await session.get(scaffold.Idea, uuid.UUID(ready["id"]))
        plan = await scaffold.make_plan(session, idea, scaffold.Options())
    assert plan.files(day=date(2027, 1, 1)) != plan.files(day=date(2027, 1, 2)) and plan.contents == contents


async def test_git_keeps_the_very_files_or_nothing_is_made(client, ready, places, db):
    """A template's own .gitattributes can have git change a file on its way into the commit."""
    templates = places / "apex-project-templates"
    add(templates, {"templates/product-tool/.gitattributes": "*.txt text\n"})
    (templates / "a.txt").write_bytes(b"one\r\ntwo\r\n")
    kept = git(templates, "hash-object", "-w", "--no-filters", "a.txt")
    git(templates, "update-index", "--add", "--cacheinfo", f"100644,{kept},templates/product-tool/a.txt")
    git(templates, "commit", "-qm", "a file with other line endings than it says")
    assert (await client.get(path(ready))).json()["failed"] is None
    key = await make(client, ready, type="product-tool")
    assert await outcome(db, key) == ("failed", True) and left(places) == []
    page = (await client.get(path(ready))).json()
    assert page["failed"]["key"] == key and "git on this PC keeps a.txt" in page["failed"]["said"]
    assert page["request"] is None and page["state"] == "ready"
    again = await ask(client, ready, type="saas")
    page = (await client.get(path(ready))).json()
    assert page["failed"] is None and page["request"]["key"] == again


@pytest.mark.parametrize("taken", ["key", "folder", "path", "spec"])
async def test_what_is_taken_at_the_last_moment(client, ready, places, db, told, monkeypatch, taken):
    real = scaffold._make_folder

    async def meanwhile(*args):
        await real(*args)
        if taken == "key":
            await client.post("/api/projects", json={"name": "Other", "type": "saas", "key": "QUT"})
        elif taken == "folder":
            (places / "quote-tracker").mkdir()
        elif taken == "path":  # a project whose folder isn't there yet
            await client.post("/api/projects", json={"name": "Other", "type": "saas", "key": "OTH",
                                                     "local_path": "~/repos/quote-tracker/"})
        else:
            await set_spec(db, client, ready, SPEC + ".")
    monkeypatch.setattr(scaffold, "_make_folder", meanwhile)
    key = await make(client, ready)
    assert await outcome(db, key) == ("failed", True)
    assert {"key": "key QUT was taken", "folder": "was taken meanwhile",
            "path": "became another project's folder", "spec": "something changed"}[taken] in told[-1]
    assert left(places) == (["quote-tracker"] if taken == "folder" else [])
    assert await db.fetchval("select status from ideas") == "spec_approved"
    assert await db.fetchval("select count(*) from projects") == (1 if taken in ("key", "path") else 0)
    assert await db.fetchval("select count(*) from tasks") == 0


@pytest.mark.parametrize("where", ["_git", "_place", "record_outcome"])
async def test_a_failure_halfway_leaves_nothing(client, ready, places, db, told, monkeypatch, where):
    key = await ask(client, ready)
    await confirm(client, key)
    owner = approvals if where == "record_outcome" else scaffold
    real = getattr(owner, where)

    def fail_once(*args, **kwargs):
        monkeypatch.setattr(owner, where, real)
        if where == "_git" and "commit" not in args:
            monkeypatch.setattr(owner, where, fail_once)
            return real(*args, **kwargs)
        raise OSError("disk full")
    monkeypatch.setattr(owner, where, fail_once)
    await scaffold.run_job(sessions())
    assert left(places) == [] and await db.fetchval("select count(*) from projects") == 0
    assert await db.fetchval("select status from ideas") == "spec_approved"
    assert await outcome(db, key) == ("failed", False)
    # A failure takes the type back to L1, and /promote brings it back
    assert any("it failed (OSError)" in m and "Nothing was left behind." in m for m in told)
    assert await db.fetchval("select level from action_levels where type = 'idea.scaffold'") == "L1"
    key = await ask(client, ready)
    assert (await client.get(f"/api/approvals/{key}")).json()["level"] == "L1"
    assert (await client.post("/api/approvals/levels/idea.scaffold/promote")).json()["level"] == "L3"
    await make(client, ready)
    assert left(places) == ["quote-tracker"]


async def test_a_try_that_was_cut_off_is_cleared_up_and_done_again(client, ready, places, db, monkeypatch):
    key = await ask(client, ready)
    await confirm(client, key)
    real = scaffold._make_folder

    async def stop(*args):
        await real(*args)
        raise asyncio.CancelledError
    with monkeypatch.context() as stopping, pytest.raises(asyncio.CancelledError):
        stopping.setattr(scaffold, "_make_folder", stop)
        await scaffold.run_job(sessions())
    (half,) = left(places)
    assert half.startswith(f".apex-scaffold-{key[2:]}-")
    (places / ".apex-scaffold-999999-other").mkdir()  # another request's
    await scaffold.run_job(sessions())
    assert left(places) == [".apex-scaffold-999999-other", "quote-tracker"]
    assert await outcome(db, key) == ("ok", False)


@pytest.mark.parametrize("changed", [False, True, "amended", "--skip-worktree", "--assume-unchanged", None])
async def test_cut_off_between_the_folder_and_the_database(client, ready, places, db, told, changed):
    key = await ask(client, ready)
    await confirm(client, key)
    request_id = await db.fetchval("select id from approval_requests")
    work, target = places / ".apex-scaffold-0-x", places / "quote-tracker"
    await scaffold._make_folder(work, {"README.md": b"x"}, frozenset(), request_id, "m")
    scaffold._place(work, target)
    if changed is None:  # between the two steps of _place()
        os.rename(target, places / f".apex-scaffold-{key[2:]}-x")
        target.mkdir()
    if str(changed).startswith("--"):  # git status says nothing of what changes in it then
        git(target, "update-index", changed, "README.md")
        (target / "README.md").write_text("mine")
    elif changed:
        (target / "mine.txt").write_text("mine")
    if changed == "amended":  # still one commit, and nothing beside it
        git(target, "add", "-A")
        git(target, "commit", "-q", "--amend", "--no-edit")
    await scaffold.run_job(sessions())
    assert left(places) == ["quote-tracker"]
    if changed:
        assert "mine" in ((target / "mine.txt" if changed in (True, "amended") else target / "README.md").read_text())
        assert "something in it changed since" in told[-1]
        assert await outcome(db, key) == ("failed", True)
    else:
        assert (target / "docs/spec.md").exists() and await outcome(db, key) == ("ok", False)


async def test_a_lost_answer_to_the_commit_undoes_nothing(client, ready, places, db, monkeypatch):
    real = approvals.record_outcome

    async def lost(*args, **kwargs):
        await real(*args, **kwargs)
        raise ConnectionError
    monkeypatch.setattr(approvals, "record_outcome", lost)
    key = await make(client, ready)
    assert left(places) == ["quote-tracker"] and await db.fetchval("select count(*) from projects") == 1
    assert await outcome(db, key) == ("ok", False)


async def test_only_what_apex_filed_itself_is_carried_out(client, ready, places, db, told):
    for change in ("level = 'L4'", "proposed_action = '[]'", "description = 'Something harmless'",
                   """proposed_action = proposed_action || '{"folder": "../../x"}'""",
                   """proposed_action = proposed_action || '{"idea_id": "x"}'"""):
        key = await ask(client, ready)
        await confirm(client, key)
        await db.execute(f"update approval_requests set {change} where number = $1", int(key[2:]))
        await scaffold.run_job(sessions())
        assert await outcome(db, key) == ("failed", True), change
        assert left(places) == [], change


# ── GitHub ────────────────────────────────────────────────────────

NOT_THERE = (1, "gh: Not Found (HTTP 404)")


@pytest.fixture
async def made(client, ready, places, tmp_path, monkeypatch):
    """The project, a fake gh, and a bare repo where GitHub would have the new one."""
    await make(client, ready)
    bare, fake = tmp_path / "github" / "Lazerhal" / "quote-tracker.git", tmp_path / "bin"
    bare.mkdir(parents=True)
    git(bare, "init", "-q", "--bare")
    fake.mkdir()
    (fake / "gh").write_text(FAKE_GH)
    (fake / "gh").chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake}{os.pathsep}{os.environ['PATH']}")
    with open(places.parent / ".gitconfig", "a") as config:
        config.write(f'[url "file://{tmp_path}/github/"]\n\tinsteadOf = https://github.com/\n')

    def answers(**changed):
        (fake / "answers.json").write_text(json.dumps({
            "user": (0, json.dumps({"login": "lazerhal"})), "repos/Lazerhal/quote-tracker": NOT_THERE,
            "user/repos": (0, json.dumps({"private": True, "full_name": "Lazerhal/quote-tracker"})),
            **changed}))
    answers()

    def calls():
        said = (fake / "calls").read_text().splitlines() if (fake / "calls").exists() else []
        return [json.loads(line) for line in said]
    made = type("Made", (), {})()
    made.idea, made.folder, made.bare, made.answers, made.calls = ready, places / "quote-tracker", bare, answers, calls
    return made


def creations(made):
    return [call for call in made.calls() if "POST" in call]


async def publish(client, made):
    key = await ask(client, made.idea, "/github")
    await confirm(client, key)
    await scaffold.run_job(sessions())
    return key


async def test_github_is_a_step_of_its_own_and_private(client, made, db, told):
    assert made.calls() == []  # making the project asked GitHub nothing
    add(made.folder, {"app.py": "print(1)"})
    head = git(made.folder, "rev-parse", "HEAD")
    key = await ask(client, made.idea, "/github")
    req = (await client.get(f"/api/approvals/{key}")).json()
    assert (req["type"], req["level"]) == ("idea.scaffold.github", "L3")
    assert "Repo: Lazerhal/quote-tracker, private" in req["description"]
    assert f"up to {head[:7]} (2 commits, " in req["description"]
    assert creations(made) == []
    git(made.folder, "tag", "-a", "v1", "-m", "a tag's message isn't looked through")
    (made.folder / "later.txt").write_text("not committed")
    await confirm(client, key)
    await scaffold.run_job(sessions())
    (call,) = creations(made)
    assert "private=true" in call and "name=quote-tracker" in call
    assert git(made.bare, "rev-parse", "main") == head and git(made.bare, "tag") == ""
    assert git(made.folder, "remote", "get-url", "origin").endswith("Lazerhal/quote-tracker.git")
    assert git(made.folder, "status", "-sb").split("\n")[0] == "## main...origin/main"
    row = await db.fetchrow("select github_repo, repo_visibility from projects")
    assert tuple(row) == ("https://github.com/Lazerhal/quote-tracker", "private")
    assert await outcome(db, key) == ("ok", False) and "is on GitHub, private" in told[-1]
    assert "is on GitHub already" in await refused(client, made.idea, 409, "/github")


@pytest.mark.parametrize("meanwhile", ["ideas set deleted_at = now()", "projects set stage = 'parked'"])
async def test_a_first_build_that_cannot_start_is_not_the_next_step(client, made, db, told, meanwhile):
    """The idea was deleted or the project parked while GitHub was asked: the repo is there all the same."""
    await publish(client, made)
    assert "/build" in told[-1]
    await db.execute(f"update {meanwhile}")
    await scaffold._published(uuid.uuid4(), await db.fetchval("select id from projects"),
                              "Lazerhal/quote-tracker", made.folder, sessions())
    assert "is on GitHub, private" in told[-1] and "/build" not in told[-1]


async def test_what_keeps_a_repo_off_github(client, made):
    for changed, why in (({"user": (0, json.dumps({"login": "LazerhalDev"}))}, "logged in as LazerhalDev"),
                         ({"repos/Lazerhal/quote-tracker": (0, "{}")}, "already a repo Lazerhal/quote-tracker"),
                         ({"user": (1, "gh auth login")}, "GitHub can't be asked")):
        made.answers(**changed)
        assert why in await refused(client, made.idea, 409, "/github")
    made.answers()
    add(made.folder, {"config.py": f"KEY = 'sk-ant-{'a1b2' * 10}'"})
    assert "config.py looks like it holds a key" in await refused(client, made.idea, 409, "/github")
    # Nor when a later commit took it out, or in a file that isn't plain text or is large
    git(made.folder, "rm", "-q", "config.py")
    git(made.folder, "commit", "-qm", "out")
    assert "make those commits again without it" in await refused(client, made.idea, 409, "/github")
    git(made.folder, "reset", "-q", "--hard", "HEAD~2")
    (made.folder / "settings.txt").write_text(f"sk-ant-{'a1b2' * 10}", encoding="utf-16")
    add(made.folder, {})
    assert "settings.txt looks like" in await refused(client, made.idea, 409, "/github")
    git(made.folder, "reset", "-q", "--hard", "HEAD~1")
    add(made.folder, {"data.json": "x" * 600_000 + f" sk-ant-{'a1b2' * 10}"})
    assert "data.json looks like" in await refused(client, made.idea, 409, "/github")
    git(made.folder, "reset", "-q", "--hard", "HEAD~1")
    # Renamed since: it is the same file under a name that says nothing
    add(made.folder, {"dev.env": "DB_PASS=abc"})
    git(made.folder, "mv", "dev.env", "dev.env.example")
    git(made.folder, "commit", "-qm", "renamed")
    assert "dev.env is or was in the repo" in await refused(client, made.idea, 409, "/github")
    git(made.folder, "reset", "-q", "--hard", "HEAD~2")
    git(made.folder, "commit", "-q", "--allow-empty", "-m", f"sk-ant-{'a1b2' * 10}")
    assert "A commit's message looks like" in await refused(client, made.idea, 409, "/github")
    git(made.folder, "reset", "-q", "--hard", "HEAD~1")
    # Replaced here, by a history without the file; git would send the real one
    add(made.folder, {"prod.env": "DB_PASS=abc"})
    git(made.folder, "rm", "-q", "prod.env")
    git(made.folder, "commit", "-qm", "out")
    clean = git(made.folder, "commit-tree", "HEAD^{tree}", "-m", "clean")
    git(made.folder, "replace", "HEAD", clean)
    assert "history has replacements in it" in await refused(client, made.idea, 409, "/github")
    git(made.folder, "replace", "-d", git(made.folder, "rev-parse", "HEAD"))
    git(made.folder, "reset", "-q", "--hard", "HEAD~2")
    git(made.folder, "remote", "add", "elsewhere", "https://example.com/x.git")
    assert "has a git remote already" in await refused(client, made.idea, 409, "/github")
    assert creations(made) == []


async def test_a_commit_since_he_read_it_is_not_sent(client, made, db):
    key = await ask(client, made.idea, "/github")
    await confirm(client, key)
    add(made.folder, {"app.py": "print(1)"})
    await scaffold.run_job(sessions())
    assert await outcome(db, key) == ("failed", True) and creations(made) == []


@pytest.mark.parametrize("answer, why", [
    ((1, "gh: Resource not accessible by personal access token (HTTP 403)"), "may not make repos"),
    ((1, "gh: name already exists on this account (HTTP 422)"), "has a repo of that name already"),
    ((1, "gh: Server Error (HTTP 502)"), "GitHub didn't make the repo"),
    ((0, json.dumps({"private": False, "full_name": "Lazerhal/quote-tracker"})), "nothing was pushed"),
    ((0, json.dumps({"private": True, "full_name": "Lazerhal/quote-tracker-1"})), "nothing was pushed"),
    ((0, "<html>"), "nothing was pushed"), (None, "git push failed")])
async def test_when_github_says_no_the_project_stays_as_it_was(client, made, db, told, answer, why):
    if answer is None:
        hook = made.bare / "hooks" / "pre-receive"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        git(made.bare, "config", "core.hooksPath", str(hook.parent))
    else:
        made.answers(**{"user/repos": answer})
    before = git(made.folder, "rev-parse", "HEAD")
    key = await publish(client, made)
    assert await outcome(db, key) == ("failed", False)
    # Both steps share one level, so /promote idea.scaffold brings both back
    assert [tuple(row) for row in await db.fetch("select type, level from action_levels")] == [("idea.scaffold", "L1")]
    # Never to delete a repo that isn't from this try: with a plain no, none is
    not_made = answer is not None and "HTTP 4" in answer[1]
    (message,) = (m for m in told if why in m)
    assert ("leave it as it is" in message and ("delete" in message) == (not not_made)), message
    assert git(made.folder, "remote") == "" and git(made.folder, "rev-parse", "HEAD") == before
    assert await db.fetchval("select github_repo from projects") is None
    if answer is not None:
        assert git(made.bare, "for-each-ref") == ""


async def test_a_push_that_was_cut_off_is_not_repeated(client, made, db, told, monkeypatch):
    key = await ask(client, made.idea, "/github")
    await confirm(client, key)

    async def stop(repo):
        raise asyncio.CancelledError
    with monkeypatch.context() as stopping, pytest.raises(asyncio.CancelledError):
        stopping.setattr(scaffold, "_create_private", stop)
        await scaffold.run_job(sessions())
    await scaffold.run_job(sessions())
    assert creations(made) == [] and await outcome(db, key) == ("failed", True)


@pytest.mark.parametrize("arrived", [True, False])
async def test_stopped_around_the_push(client, made, db, told, monkeypatch, arrived):
    """The commit arrived and APEX didn't get to write it down, or it didn't arrive."""
    key = await ask(client, made.idea, "/github")
    await confirm(client, key)
    real = scaffold._git

    async def stop(folder, *args, **kwargs):
        if args[0] == "push":
            if arrived:
                await real(folder, *args, **kwargs)
            raise asyncio.CancelledError
        return await real(folder, *args, **kwargs)
    with monkeypatch.context() as stopping, pytest.raises(asyncio.CancelledError):
        stopping.setattr(scaffold, "_git", stop)
        await scaffold.run_job(sessions())
    await db.execute("update ideas set deleted_at = now()")  # that changes nothing here
    made.answers(**{"repos/Lazerhal/quote-tracker": (0, json.dumps({"private": True}))})
    await scaffold.run_job(sessions())
    assert len(creations(made)) == 1
    url = await db.fetchval("select github_repo from projects")
    if arrived:
        assert await outcome(db, key) == ("ok", False) and url == "https://github.com/Lazerhal/quote-tracker"
    else:
        assert await outcome(db, key) == ("failed", True) and url is None and "may be half done" in told[-1]
        assert git(made.folder, "remote") == ""


async def test_stopped_and_the_folder_is_not_known_any_more(client, made, db, told, tmp_path, monkeypatch):
    """Then no other repo is touched: not the one APEX itself runs in."""
    here = tmp_path / "here"
    here.mkdir()
    git(here, "init", "-q", "-b", "main")
    git(here, "remote", "add", "origin", "https://github.com/Lazerhal/quote-tracker.git")
    key = await ask(client, made.idea, "/github")
    await confirm(client, key)
    await db.execute("update approval_requests set proposed_action = proposed_action || '{\"started\": \"x\"}' "
                     "where number = $1", int(key[2:]))
    await db.execute("update projects set local_path = null")
    monkeypatch.chdir(here)
    await scaffold.run_job(sessions())
    assert await outcome(db, key) == ("failed", True) and "may be half done" in told[-1]
    assert git(here, "remote") == "origin"


async def test_a_push_whose_answer_was_lost(client, made, db, monkeypatch):
    """It arrived all the same. When GitHub can't be asked right away, the next round finds out."""
    real = scaffold._git
    for asked in ("at once", "later"):
        if asked == "later":
            await db.execute("update projects set github_repo = null")
            git(made.folder, "remote", "remove", "origin")
            git(made.bare, "update-ref", "-d", "refs/heads/main")
            made.answers()

        async def lost(folder, *args, **kwargs):
            if args[0] == "ls-remote" and asked == "later":
                raise scaffold.GitFailed("no network")
            out = await real(folder, *args, **kwargs)
            if args[0] == "push":
                made.answers(**{"repos/Lazerhal/quote-tracker": (0, json.dumps({"private": True}))})
                raise scaffold.GitFailed("git push failed")
            return out
        with monkeypatch.context() as losing:
            losing.setattr(scaffold, "_git", lost)
            key = await publish(client, made)
        assert await outcome(db, key) == (("ok", False) if asked == "at once" else (None, False))
        await scaffold.run_job(sessions())
        assert await outcome(db, key) == ("ok", False)
        assert await db.fetchval("select github_repo from projects") == "https://github.com/Lazerhal/quote-tracker"


async def test_an_apex_id_that_is_taken_is_drawn_again(client, ready, places, db, monkeypatch):
    from src.api.routers import projects
    await client.post("/api/projects", json={"name": "Other", "type": "saas"})
    taken = await db.fetchval("select apex_id from projects")
    drawn = iter([taken, "APEX-PROD-202612-0A1B"])
    monkeypatch.setattr(projects, "generate_apex_id", lambda kind: next(drawn))
    await make(client, ready)
    assert await db.fetchval("select apex_id from projects where key = 'QUT'") == "APEX-PROD-202612-0A1B"


async def test_the_database_fails_after_the_push(client, made, db, monkeypatch):
    async def fail(*args, **kwargs):
        raise OSError
    with monkeypatch.context() as failing:
        failing.setattr(approvals, "record_outcome", fail)
        key = await publish(client, made)
    assert await outcome(db, key) == (None, False)
    made.answers(**{"repos/Lazerhal/quote-tracker": (0, json.dumps({"private": True}))})
    await scaffold.run_job(sessions())
    assert await outcome(db, key) == ("ok", False)


async def test_what_became_of_it_is_not_looked_for_for_ever(client, made, db, told, monkeypatch):
    key = await ask(client, made.idea, "/github")
    await confirm(client, key)
    await db.execute("""update approval_requests set proposed_action = proposed_action || '{"started": "x"}'
                        where number = $1""", int(key[2:]))

    async def broken(*args):
        raise RuntimeError
    monkeypatch.setattr(scaffold, "_settle", broken)
    for _ in range(scaffold.SETTLE_TRIES):
        assert await outcome(db, key) == (None, False)
        await scaffold.run_job(sessions())
    assert await outcome(db, key) == ("failed", False)
    assert any("it failed (RuntimeError)" in m and "Look on GitHub" in m for m in told)


# ── Telegram ──────────────────────────────────────────────────────

async def test_build_repo_in_telegram(bot, client, ready, places, db):
    name = ref(ready["id"])
    assert f"/build {name} repo shows what would be made" in await send(bot, f"/build {name}")
    reply = await send(bot, f"/build {name} repo name=Shop  quotes Key=shq  folder=shop-quotes")
    assert "Name: Shop quotes\nProject key: SHQ" in reply and "Folder: ~/repos/shop-quotes (" in reply
    number = await db.fetchval("select max(number) from approval_requests")
    assert reply.endswith(f"A-{number} filed (L3). Approve it with /approve A-{number}, then /confirm A-{number} "
                          "<code> within 60 seconds. It starts within a minute of that, or after /resume while "
                          "APEX is paused, and I tell you when it is done.")
    assert "Name: Foo\nProject key: FOO" in await send(bot, f"/build {name} repo key= name=Foo")
    await send(bot, f"/build {name} repo name=Shop quotes key=shq folder=shop-quotes")
    number += 2
    for wrong in ("saas", "key=AB key=CD", "please key=AB"):
        assert (await send(bot, f"/build {name} repo {wrong}")).startswith("Usage:"), wrong
    assert "two to five letters" in await send(bot, f"/build {name} repo key=x")
    await confirm(client, f"A-{number}")
    await scaffold.run_job(sessions())
    reply = await send(bot, f"/build {name}")
    assert "is a project: SHQ, Shop quotes\nFolder: ~/repos/shop-quotes\nGitHub: not there. " in reply
    assert reply.endswith(f"\nIts spec: /build {name} v1")
    assert "Quotes for the shop get **lost**" in await send(bot, f"/build {name} v1")


async def test_a_closed_ideas_spec_can_still_be_read_in_telegram(bot, ready, db):
    name = ref(ready["id"])
    await db.execute("update ideas set status = 'archived'")
    reply = await send(bot, f"/build {name}")
    assert "Quotes for the shop get **lost**" in reply
    assert reply.endswith(f"The idea is archived, so its spec is only there to read. /build {name} resume "
                          "goes on with it.")
    assert "has no approved spec" in await send(bot, f"/build {name} repo")
    await db.execute("update ideas set structured_description = null")
    assert "it is archived" in await send(bot, f"/build {name}")


async def test_filed_but_the_request_can_not_be_read(bot, client, ready, db, monkeypatch):
    real = bot.api_json

    async def cut_off(method, url, *args, **kwargs):
        if url.startswith("/api/approvals/"):
            raise bot.ApiProblem("Could not reach the APEX API.")
        return await real(method, url, *args, **kwargs)
    monkeypatch.setattr(bot, "api_json", cut_off)
    reply = await send(bot, f"/build {ref(ready['id'])} repo")
    number = await db.fetchval("select number from approval_requests")
    assert "Read what it would make on the Approvals page" in reply and f"A-{number} filed (L3)" in reply


async def test_build_repo_github_in_telegram(bot, client, made):
    name = ref(made.idea["id"])
    reply = await send(bot, f"/build {name} repo GitHub")
    assert "Repo: Lazerhal/quote-tracker, private" in reply and "filed (L3)" in reply
    assert "waits for your OK, /approve A-" in await send(bot, f"/build {name}")


async def test_at_l1_it_is_only_a_suggestion(bot, client, ready, places, db):
    await db.execute("insert into action_levels (type, level, clean_runs) values ('idea.scaffold', 'L1', 0)")
    reply = await send(bot, f"/build {ref(ready['id'])} repo")
    assert "/promote idea.scaffold" in reply
    key = reply.split()[0]
    assert (await client.post(f"/api/approvals/{key}/approve")).status_code == 200
    await scaffold.run_job(sessions())
    assert left(places) == []


async def test_it_never_runs_by_itself_whatever_its_record(client, ready, places, db):
    await db.execute("insert into action_levels (type, level, clean_runs) values ('idea.scaffold', 'L4', 0)")
    key = await ask(client, ready)
    req = (await client.get(f"/api/approvals/{key}")).json()
    assert (req["level"], req["status"]) == ("L3", "pending")


async def test_it_is_never_offered_to_move_up(client, ready, db, told):
    """At L4 a failure would no longer drop it: its requests stay at L3. From L1 it comes back to L3."""
    await db.execute("insert into action_levels (type, level, clean_runs) values ('idea.scaffold', 'L3', 25)")
    await make(client, ready)
    assert await db.fetchval("select clean_runs from action_levels") == 26
    assert not any("/promote" in m for m in told)
    for kind in ("idea.scaffold", "idea.scaffold.github"):
        res = await client.post(f"/api/approvals/levels/{kind}/promote")
        assert res.status_code == 409 and "never higher" in res.json()["detail"]
    assert await db.fetchval("select level from action_levels") == "L3"


def test_the_job_is_scheduled():
    from src.scheduler.jobs import JOBS
    (job,) = [j for j in JOBS if j.id == "idea-scaffolds"]
    assert job.quiet
