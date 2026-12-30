"""The doc freshness monitor, with a real database and a real git repo."""
import json
import os
import subprocess
from datetime import datetime, timedelta, timezone

import pytest

from src.scribe import doc_memory, freshness
from src.scribe.freshness import ENVIRONMENT, SERVICES, TECH, WORKS, Code

NOW = datetime.now(timezone.utc).replace(microsecond=0)
DOCS = {
    "tech-stack": {"backend": "Python + FastAPI, Flask for the old pages", "hosting": ["Railway"],
                   "language_versions": {"python": "3.12"}, "notable_dependencies": ["React Router"]},
    "local-run": {"prerequisites": [], "run_steps": ["run it"], "environment_file": ".env"},
    "what-works": {"working_features": ["It starts"]}, "known-issues": {"issues": []},
}


def ago(days: float) -> datetime:
    return NOW - timedelta(days=days)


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
        when = (when or NOW).isoformat()
        done = subprocess.run(
            ["git", "-C", str(self.path), "-c", "user.name=t", "-c", "user.email=t@t",
             "-c", "commit.gpgsign=false", *arguments], check=True, capture_output=True, text=True,
            env={"PATH": os.environ["PATH"], "HOME": str(self.path),
                 "GIT_COMMITTER_DATE": when, "GIT_AUTHOR_DATE": when})
        return done.stdout.strip()

    def commit(self, when, files=None, gone=()):
        """files: {path: text}. The commit's hash."""
        for path, text in (files or {}).items():
            file = self.path / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(text)
            self.git("add", "-f", path)
        for path in gone:
            self.git("rm", "-q", path)
        self.git("commit", "-q", "--allow-empty", "-m", "a change", when=when)
        return self.git("rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.commit(ago(60), {
        "app.py": 'import os\nKEY = os.environ["OLD_KEY"]\nA = os.getenv("SHARED")\n',
        "requirements.txt": "fastapi==0.1\nflask>=2  # old\n"})
    return repo


class Docs:
    """The project, its documents and the monitor."""

    def __init__(self, client, db, project, repo):
        self.client, self.db, self.repo = client, db, repo
        self.id, self.url = project["id"], f"/api/projects/{project['id']}"

    async def variables(self, *names):
        await self.db.execute("delete from env_var_requirements where project_id = $1", self.id)
        for name in names:
            await self.db.execute(
                "insert into env_var_requirements (id, project_id, var_name, purpose, required, sensitive) "
                "values (gen_random_uuid(), $1, $2, 'x', true, true)", self.id, name)

    async def services(self, *names):
        for name in names:
            await self.db.execute("insert into services (id, project_id, name, purpose, criticality) "
                                  "values (gen_random_uuid(), $1, $2, 'x', 'important')", self.id, name)

    async def say(self, section, **fields):
        kept = json.loads(await self.db.fetchval("select metadata from projects"))
        kept["docs"][section] = {**kept["docs"].get(section, {}), **fields}
        await self.db.execute("update projects set metadata = $1", json.dumps(kept))

    async def memory(self):
        return json.loads(await self.db.fetchval("select metadata from projects"))[doc_memory.KEY]

    async def changed(self, when, watched=None):
        """As if every document was last changed then, and is watched since (or since `watched`)."""
        await self.sync()
        kept = json.loads(await self.db.fetchval("select metadata from projects"))
        for doc in kept[doc_memory.KEY]["docs"].values():
            doc["at"], doc["from"] = when.isoformat(), (watched or when).isoformat()
        await self.db.execute("update projects set metadata = $1", json.dumps(kept))

    async def sync(self):
        res = await self.client.post(f"{self.url}/docs/sync")
        assert res.status_code == 200, res.text
        return res.json()

    async def look(self, save=False, now=None):
        """{path: why} as the check finds it."""
        result = await freshness.check(self.id, save, now)
        return {path: found.why for path, found in result.checked.behind.items()}

    async def finding(self):
        rows = await self.db.fetch("select * from recommendations order by created_at")
        assert len(rows) <= 1, [r["title"] for r in rows]
        return rows[0] if rows else None

    async def warned(self):
        return await self.db.fetchval("select freshness_warning from doc_sync_states")


@pytest.fixture
async def docs(client, db, repo):
    res = await client.post("/api/projects", json={
        "name": "Demo", "type": "saas", "key": "DEM", "stage": "active-development",
        "short_description": "A demo", "github_repo": "https://github.com/a/b",
        "local_path": str(repo.path)})
    assert res.status_code == 201, res.text
    await db.execute("update projects set metadata = $1", json.dumps({"docs": DOCS}))
    docs = Docs(client, db, res.json(), repo)
    await docs.variables("OLD_KEY", "SHARED")
    await docs.services("Supabase")
    return docs


# ── When a document last changed ──────────────────────────────────

async def test_a_sync_notes_when_a_document_changed(docs, db):
    await docs.sync()
    first = await docs.memory()
    assert set(first["docs"]) == {TECH, ENVIRONMENT, SERVICES, WORKS}
    updated = await db.fetchval("select updated_at from projects")
    await docs.sync()
    assert await docs.memory() == first
    await docs.say("what-works", working_features=["It starts", "It stops"])
    await docs.sync()
    second = await docs.memory()
    assert second["docs"][WORKS]["at"] > first["docs"][WORKS]["at"]
    assert second["docs"][TECH] == first["docs"][TECH]
    assert await db.fetchval("select updated_at from projects") == updated


async def test_what_apex_fills_in_is_no_change(docs, db):
    await docs.sync()
    before = await docs.memory()
    await db.execute("update services set monthly_cost_usd = 25")
    await docs.sync()
    assert await docs.memory() == before


async def test_an_empty_document_is_not_watched_until_it_is_filled_in(docs):
    await docs.say("what-works", working_features=None)
    await docs.sync()
    assert WORKS not in (await docs.memory())["docs"]
    await docs.say("what-works", working_features=["It starts"])
    await docs.sync()
    assert WORKS in (await docs.memory())["docs"]


async def test_the_first_time_goes_by_the_events(docs, db):
    for days, kind, payload in ((9, "docs.imported", {"changes": 3}),
                                (4, "docs.read_in", {"files": [ENVIRONMENT, "docs/tasks.md"]}),
                                (6, "docs.read_in", {"files": [ENVIRONMENT]})):
        await db.execute("insert into events (id, created_at, kind, source, module, project_id, payload, seq)"
                         " values (gen_random_uuid(), $1, $2, 'scribe', 'scribe', $3, $4, $5)",
                         ago(days), kind, docs.id, json.dumps(payload), 1_000_000 - days)
    await docs.sync()
    kept = (await docs.memory())["docs"]
    assert datetime.fromisoformat(kept[ENVIRONMENT]["at"]) == ago(4)
    assert datetime.fromisoformat(kept[TECH]["at"]) == ago(9)


# ── What it finds ─────────────────────────────────────────────────

async def test_nothing_is_behind_when_the_code_did_not_change(docs):
    await docs.changed(ago(30))
    assert await docs.look() == {}


async def test_environment_variables(docs, repo):
    await docs.changed(ago(30))
    repo.commit(ago(10), {
        "app.py": 'import os\nos.environ.get("NEW_KEY")\nos.getenv("SHARED")\nos.environ["CI"]\n',
        "web/main.ts": "const a = import.meta.env.VITE_URL;\nprocess.env.NODE_ENV",
        "web/server.js": 'const { ONE: x, TWO = "THREE" } = process.env;\nprocess.env["FOUR"]; process.env?.FIVE',
        ".env.example": "# LISTED_KEY=not-this-value\nexport OTHER=1\nnot a name=2\n",
        "tests/test_app.py": 'import os\nos.environ["ONLY_IN_A_TEST"]\n'})
    found = await docs.look()
    assert found == {ENVIRONMENT: [
        "the code reads FIVE, FOUR, LISTED_KEY, NEW_KEY, ONE, OTHER, TWO, VITE_URL, not listed here",
        "the code no longer reads OLD_KEY, still listed here"]}


async def test_a_name_read_in_another_way_is_not_gone(docs, repo):
    """A settings class, for one: no pattern knows its fields, but the name is still in the code."""
    await docs.changed(ago(30))
    repo.commit(ago(10), {"app.py": "class Settings(BaseSettings):\n    old_key: str\n    shared: str\n",
                          "README.md": "Set OLD_KEY\n"})
    assert await docs.look() == {}
    repo.commit(ago(9), {"app.py": "class Settings(BaseSettings):\n    shared: str\n"})
    assert await docs.look() == {ENVIRONMENT: ["the code no longer reads OLD_KEY, still listed here"]}


async def test_editing_a_document_does_not_hide_what_it_still_has_wrong(docs, repo):
    """However often it is changed, and also when that is before the first check sees the code."""
    await docs.changed(ago(30))
    repo.commit(ago(10), {"app.py": 'import os\nos.getenv("SHARED"), os.getenv("NEW_KEY")\n',
                          "requirements.txt": "fastapi\n"})
    await docs.variables("OLD_KEY", "SHARED", "UNRELATED")
    await docs.say("tech-stack", backend="Python, FastAPI and Flask, edited")
    await docs.changed(ago(5), watched=ago(30))
    assert await docs.look() == {
        TECH: ["no longer a dependency, still named here: flask"],
        ENVIRONMENT: ["the code reads NEW_KEY, not listed here",
                      "the code no longer reads OLD_KEY, still listed here"]}


async def test_values_never_come_along(docs, repo):
    await docs.changed(ago(30))
    repo.commit(ago(10), {".env.example": "NEW_KEY=a-value-1234567890\n", ".env": "REAL=very-secret\n"})
    result = await freshness.check(docs.id)
    said = json.dumps([result.lines, result.draft.signals, result.draft.rationale, result.memory])
    assert "NEW_KEY" in said and "a-value" not in said and "REAL" not in said and "secret" not in said


async def test_a_name_that_was_never_listed_is_not_new(docs, repo):
    """Only what changed since the document did: the rest was there to see when it was written."""
    await docs.variables("SHARED")
    await docs.changed(ago(30))
    repo.commit(ago(10), {"other.py": "x = 1\n"})
    assert await docs.look() == {}


async def test_a_name_listed_with_others_in_one_row(docs, repo):
    await docs.variables("OLD_KEY", "SHARED", "SMTP_HOST, SMTP_PORT")
    await docs.changed(ago(30))
    repo.commit(ago(10), {"mail.py": 'import os\nos.environ["SMTP_HOST"], os.environ["SMTP_PORT"]\n'})
    assert await docs.look() == {}


async def test_tech_stack(docs, repo):
    repo.commit(ago(40), {
        "server/package.json": json.dumps({"dependencies": {"express": "4", "pg": "8"},
                                           "engines": {"node": ">=20"},
                                           "scripts": {"serve": "node .", "old:job": "a"}}),
        "render.yaml": "a: 1\n", "infra/deep/Dockerfile": "FROM a\n"})
    await docs.say("local-run", run_steps=["cd server", "npm run serve", "npm start"])
    await docs.changed(ago(30))
    repo.commit(ago(10), {
        "requirements.txt": "fastapi==0.2\nstructlog\n-r other.txt\n", "requirements-dev.txt": "pytest\n",
        "server/package.json": json.dumps({
            "dependencies": {"express": "5", "@types/pg": "1", "react-router": "7", "@scope/thing": "1"},
            "devDependencies": {"vite": "1"}, "engines": {"node": ">=24"},
            "scripts": {"start": "node server.js"}}),
        "render.yaml": "a: 2\n", "Dockerfile": "FROM b\n", "infra/deep/Dockerfile": "FROM c\n"})
    found = await docs.look()
    # Not pg, which the document doesn't name; nor React Router, which it does
    assert found == {TECH: [
        "new dependencies: @scope/thing, structlog",
        "no longer a dependency, still named here: flask",
        "Node, server/package.json now asks for >=24, before >=20",
        "this script is gone, and the steps here run it: serve",
        "changed files on how it runs or is hosted: Dockerfile, render.yaml"]}
    # Said in the document by now, the version too
    await docs.say("tech-stack", backend="FastAPI, structlog", frontend="Thing\nby @scope",
                   language_versions={"node": "24"})
    await docs.say("local-run", run_steps=["npm start"])
    await docs.changed(ago(5), watched=ago(30))
    assert await docs.look() == {}


async def test_a_document_written_before_its_pr_was_merged(docs, repo):
    await docs.changed(ago(11), watched=ago(30))
    repo.commit(ago(10), {"Dockerfile": "FROM a\n"})
    assert await docs.look() == {}
    await docs.changed(ago(11))  # also when it is the first time
    assert await docs.look() == {}
    repo.commit(ago(8), {"Dockerfile": "FROM b\n"})
    assert await docs.look() == {TECH: ["changed files on how it runs or is hosted: Dockerfile"]}


async def test_one_package_of_a_family_that_stays(docs, repo):
    def package(*names):
        return {"package.json": json.dumps({"dependencies": {name: "1" for name in names}})}
    repo.commit(ago(40), package("@radix-ui/react-dialog", "@radix-ui/react-menu", "@sentry/react"))
    await docs.say("tech-stack", frontend="React with Radix UI, Sentry")
    await docs.changed(ago(30))
    repo.commit(ago(10), package("@radix-ui/react-menu", "@sentry/nextjs"))
    assert await docs.look() == {}
    repo.commit(ago(9), package("@radix-ui/react-menu"))
    assert await docs.look() == {TECH: ["no longer a dependency, still named here: @sentry/react"]}


async def test_a_dependency_that_only_moved_is_not_gone(docs, repo):
    repo.commit(ago(40), {"web/package.json": json.dumps({"dependencies": {"vite": "1", "pg": "1"}})})
    await docs.say("tech-stack", frontend="Vite, pg", notable_dependencies=["FastAPI", "Flask", "Rich"])
    await docs.changed(ago(30))
    repo.commit(ago(10), {
        "web/package.json": json.dumps({"devDependencies": {"vite": "1"}, "peerDependencies": {"pg": "1"}}),
        "pyproject.toml": '[project.optional-dependencies]\nweb = ["fastapi"]\n'
                          '[tool.poetry.group.old.dependencies]\nflask = "2"\n'}, gone=["requirements.txt"])
    assert await docs.look() == {}


async def test_which_requirements_the_code_runs_with(docs, repo):
    await docs.changed(ago(30))
    repo.commit(ago(10), {"requirements-voice.txt": "av\n", "api/requirements.prod.txt": "gunicorn\n",
                          "requirements_dev.txt": "ruff\n", "requirements-py3-tests.txt": "nox\n"})
    assert await docs.look() == {TECH: ["new dependencies: av, gunicorn"]}


async def test_a_renamed_package_can_be_written_down(docs, repo):
    old = {"dependencies": {"tailwindcss": "3"}}
    repo.commit(ago(40), {"requirements.txt": "psycopg2\n", "package.json": json.dumps(old)})
    await docs.say("tech-stack", backend="psycopg2", frontend="tailwindcss")
    await docs.changed(ago(30))
    repo.commit(ago(10), {"requirements.txt": "psycopg2-binary\ngit+https://x.org/a.git\nhttps://x.org/b.whl\n",
                          "package.json": json.dumps({"dependencies": {"@tailwindcss/vite": "4"}})})
    assert await docs.look() == {TECH: [
        "new dependencies: psycopg2-binary",  # the document names the other one's family
        "no longer a dependency, still named here: psycopg2, tailwindcss"]}
    await docs.say("tech-stack", backend="psycopg2-binary", frontend="@tailwindcss/vite")
    await docs.changed(ago(5), watched=ago(30))
    assert await docs.look() == {}


async def test_a_broken_manifest_settles_nothing(docs, repo):
    await docs.changed(ago(30))
    repo.commit(ago(10), {"pyproject.toml": "not = [toml", "requirements.txt": "fastapi\n"})
    assert await docs.look(save=True, now=ago(5)) == {}
    repo.commit(ago(4), {"pyproject.toml": "[project]\n"})
    assert await docs.look(save=True) == {TECH: ["no longer a dependency, still named here: flask"]}


async def test_a_broken_manifest_does_not_settle_the_finding(docs, repo):
    await docs.changed(ago(30))
    repo.commit(ago(10), {"requirements.txt": "fastapi\n"})
    await freshness.run_job()
    before = await docs.finding()
    assert before["severity"] == "medium" and "flask" in before["rationale"]
    repo.commit(ago(5), {"web/package.json": "{broken"})
    await freshness.run_job()
    after = await docs.finding()
    assert after["severity"] == "medium" and after["rationale"] == before["rationale"]
    assert await docs.warned()
    repo.commit(ago(4), {"web/package.json": "{}", "requirements.txt": "fastapi\nflask\n"})
    await freshness.run_job()
    assert (await docs.finding())["severity"] == "low" and not await docs.warned()


async def test_nothing_is_gone_while_a_manifest_is_broken(docs, repo):
    await docs.say("local-run", run_steps=["npm run seed"])
    await docs.services("Stripe")
    package = '{"dependencies": {"stripe": "1"}, "scripts": {"seed": "node seed.js"}}'
    repo.commit(ago(40), {"web/package.json": package})
    await docs.changed(ago(30))
    repo.commit(ago(10), {"web/package.json": "{broken"})
    assert await docs.look(save=True) == {}
    repo.commit(ago(9), {"web/package.json": "{}"})
    assert await docs.look() == {
        TECH: ["this script is gone, and the steps here run it: seed"],
        SERVICES: ["Stripe went out of the code, still named here"]}


async def test_a_finding_from_code_that_cannot_all_be_read(docs, repo):
    """The only project there is, so nothing is covered. What is behind is still said."""
    await docs.changed(ago(30))
    repo.commit(ago(10), {"web/package.json": "{broken", "requirements.txt": "fastapi\nflask\nstripe\n"})
    await freshness.run_job()
    assert "new dependencies: stripe" in (await docs.finding())["rationale"]


async def test_a_committed_env_file_is_not_code(docs, repo):
    await docs.variables("OLD_KEY", "SHARED")
    await docs.changed(ago(30))
    repo.commit(ago(10), {"app.py": 'import os\nA = os.getenv("SHARED")\n',
                          ".env": "OLD_KEY=x\n", "web/.env.production": "OLD_KEY=x\n"})
    assert await docs.look() == {ENVIRONMENT: ["the code no longer reads OLD_KEY, still listed here"]}


async def test_a_commit_without_a_date_is_not_up_to_date(docs, repo, monkeypatch):
    await docs.changed(ago(30))
    git = freshness._git

    async def no_log(folder, *arguments):
        return None if arguments[0] == "log" else await git(folder, *arguments)
    monkeypatch.setattr(freshness, "_git", no_log)
    with pytest.raises(freshness.GitFailed):
        await freshness.check(docs.id, False)


async def test_the_memory_has_one_writer_at_a_time():
    from sqlalchemy import select
    from sqlalchemy.dialects import postgresql
    from src.db.models import Project
    lock = select(Project.id).with_for_update(key_share=True)
    assert str(lock.compile(dialect=postgresql.dialect())).endswith("FOR NO KEY UPDATE")


async def test_what_was_there_all_along_is_not_new(docs, repo):
    """The code that the document was in line with had a manifest that couldn't be read."""
    repo.commit(ago(40), {"web/package.json": '{"dependencies": {"stripe": "1",}}'})
    await docs.changed(ago(30))
    repo.commit(ago(10), {"web/package.json": '{"dependencies": {"stripe": "1"}}'})
    assert await docs.look(save=True) == {}
    repo.commit(ago(9), {"web/package.json": '{"dependencies": {"stripe": "1", "next": "1"}}'})
    assert await docs.look() == {TECH: ["new dependencies: next"]}


async def test_more_manifests_than_are_read(docs, repo, monkeypatch):
    monkeypatch.setattr(freshness, "MANIFESTS_READ", 1)
    await docs.changed(ago(30))
    repo.commit(ago(10), {"a/package.json": "{}"})  # takes the place of requirements.txt
    assert await docs.look(save=True) == {}
    assert (await docs.memory())["docs"][TECH].get("known") is None


@pytest.mark.parametrize("setting", ["grep.lineNumber", "grep.column", "color.ui", "color.grep"])
async def test_the_users_git_settings_change_nothing(docs, repo, setting):
    await docs.changed(ago(30))
    repo.git("config", setting, "always" if "color" in setting else "true")
    repo.commit(ago(10), {"app.py": "class S(BaseSettings):\n    old_key: str\n    shared: str\n",
                          "a.js": "const { ONE, TWO } = process.env"})
    assert await docs.look() == {ENVIRONMENT: ["the code reads ONE, TWO, not listed here"]}


async def test_pyproject_and_broken_manifests(docs, repo):
    repo.commit(ago(40), {"pyproject.toml": '[project]\nname="a"\nrequires-python = ">=3.11"\n'})
    await docs.changed(ago(30))
    repo.commit(ago(10), {
        "pyproject.toml": '[project]\nname="a"\nrequires-python = ">=3.13"\ndependencies = ["Rich_Text[x]>1"]\n',
        "package.json": "{not json", "api/package.json": '["a list"]',
        "web/package.json": '{"dependencies": {"bad name\\n": "1"}, "engines": "20"}',
        "api/pyproject.toml": "not = [toml"})
    assert await docs.look() == {TECH: ["new dependencies: rich-text",
                                        "Python, pyproject.toml now asks for >=3.13, before >=3.11"]}


async def test_services(docs, repo):
    repo.commit(ago(40), {"db.py": 'import os\nos.environ["SUPABASE_URL"]\n'})
    await docs.variables("OLD_KEY", "SHARED", "SUPABASE_URL", "STRIPE_KEY", "SENTRY_DSN")
    await docs.services("Error tracking (Sentry)")
    await docs.changed(ago(30))
    repo.commit(ago(10), {"pay.py": 'import os\nos.environ["STRIPE_KEY"], os.environ["SENTRY_DSN"]\n'},
                gone=["db.py"])
    found = await docs.look()
    assert found[SERVICES] == ["Stripe came into the code, not named here",
                               "Supabase went out of the code, still named here"]


async def test_what_works_after_many_changes_and_a_while(docs, repo):
    await docs.changed(ago(30))
    for n in range(9):
        repo.commit(ago(12 - n))
    assert await docs.look() == {}
    repo.commit(ago(2))
    assert await docs.look() == {WORKS: [
        f"10 changes were merged or committed since, the newest on {ago(2):%Y-%m-%d}"]}
    await docs.changed(ago(13))  # many, but the document is not that old
    assert await docs.look() == {}


async def test_a_merge_counts_once_and_when_it_was_merged(docs, repo):
    """The branch's commits are older than the document's change, and the merge is newer."""
    repo.git("checkout", "-q", "-b", "work")
    repo.commit(ago(35), {"new.py": 'import os\nos.environ["FROM_A_BRANCH"]\n'})
    repo.git("checkout", "-q", "main")
    repo.git("merge", "-q", "--no-ff", "work", "-m", "Merge pull request #1", when=ago(10))
    await docs.changed(ago(30))
    assert list(await docs.look()) == [ENVIRONMENT]


async def test_there_is_a_day_to_write_the_documents(docs, repo):
    await docs.changed(ago(30))
    repo.commit(ago(0.5), {"new.py": 'import os\nos.environ["NEW_KEY"]\n'})
    assert await docs.look() == {}
    assert list(await docs.look(now=NOW + timedelta(days=1))) == [ENVIRONMENT]


async def test_a_document_changed_after_the_code_is_fine(docs, repo):
    repo.commit(ago(10), {"new.py": 'import os\nos.environ["NEW_KEY"]\n'})
    await docs.changed(ago(9))
    assert await docs.look() == {}
    await docs.changed(NOW)  # newer than the code of a day ago
    assert await docs.look() == {}


async def test_the_repos_own_document_is_pointed_to(docs, repo):
    await docs.changed(ago(30))
    repo.commit(ago(10), {"new.py": 'import os\nos.environ["NEW_KEY"]\n', ENVIRONMENT: "# new\n"})
    result = await freshness.check(docs.id)
    assert result.checked.in_repo == [ENVIRONMENT]
    assert f"src.scribe.repo_docs diff DEM {repo.path}" in result.draft.suggested_action


async def test_the_main_branch_as_github_has_it_and_not_the_working_folder(docs, repo, tmp_path):
    await docs.changed(ago(30))
    copy = tmp_path / "copy"
    repo.git("clone", "-q", str(repo.path), str(copy))
    await docs.db.execute("update projects set local_path = $1", str(copy))
    (copy / "app.py").write_text('import os\nos.environ["NOT_COMMITTED"]\n')
    repo.commit(ago(5), {"new.py": 'import os\nos.environ["NEW_KEY"]\n'})
    assert await docs.look() == {}  # nothing is fetched
    repo.git("-C", str(copy), "fetch", "-q")
    assert await docs.look() == {ENVIRONMENT: ["the code reads NEW_KEY, not listed here"]}


# ── Without a checkout, or behind GitHub ──────────────────────────

async def activity(db, project_id, sha, when, repo="A/b"):
    await db.execute("insert into repo_activity (id, project_id, repo, last_commit_sha, last_commit_at, "
                     "checked_at) values (gen_random_uuid(), $1, $2, $3, $4, now())",
                     project_id, repo, sha, when)


async def test_without_a_checkout_githubs_time_counts(docs, db):
    await db.execute("update projects set local_path = null")
    await docs.changed(ago(30))
    result = await freshness.check(docs.id, save=True)
    assert "not checked" in result.lines[0] and "seen" not in await docs.memory()
    await activity(db, docs.id, "a" * 40, ago(17))
    assert await docs.look() == {}
    await db.execute("update repo_activity set last_commit_at = $1", ago(3))
    found = await docs.look()
    assert list(found) == [WORKS] and f"of {ago(3):%Y-%m-%d}" in found[WORKS][0]
    await db.execute("update repo_activity set repo = 'another/one'")  # read before the repo changed
    assert await docs.look() == {}


async def test_a_checkout_behind_github_says_so(docs, db, repo):
    await docs.changed(ago(30))
    head = repo.commit(ago(5), {"new.py": 'import os\nos.environ["NEW_KEY"]\n'})
    await activity(db, docs.id, head, ago(5))
    assert not (await freshness.check(docs.id)).checked.lagging
    await db.execute("update repo_activity set last_commit_sha = $1", "b" * 40)
    result = await freshness.check(docs.id)
    assert result.checked.lagging and any("behind GitHub" in s for s in result.draft.signals)


# ── Where it shows ────────────────────────────────────────────────

@pytest.fixture
async def stale(docs, repo):
    await docs.changed(ago(30))
    repo.commit(ago(10), {"new.py": 'import os\nos.environ["NEW_KEY"], os.environ["SECOND"]\n'})
    await freshness.run_job()
    return docs


async def test_a_finding_a_warning_and_an_event(stale, client, db):
    row = await stale.finding()
    assert (row["type"], row["severity"], row["status"]) == ("doc-fix", "medium", "new")
    assert row["title"] == "Docs are behind the code: environment variables"
    assert "NEW_KEY, SECOND" in row["rationale"]
    assert row["supporting_signals"][-1] == "Source: scribe docs 0"
    assert await stale.warned()
    shown = (await client.get(f"{stale.url}/docs")).json()["problems"]
    assert [p for p in shown if "behind the code" in p["text"]] == [{"severity": "warning", "text":
        f"{ENVIRONMENT}: behind the code: the code reads NEW_KEY, SECOND, not listed here"}]
    health = (await client.get("/api/reports")).json()["projects"][0]
    assert health["doc_freshness_warning"] and "its docs are out of date" in health["reasons"]
    events = await db.fetch("select kind, module, payload from events where kind in "
                            "('docs.stale', 'finding.created')")
    assert {(e["kind"], e["module"]) for e in events} == {("docs.stale", "scribe"),
                                                         ("finding.created", "scribe")}
    assert [json.loads(e["payload"])["files"] for e in events if e["kind"] == "docs.stale"] == [[ENVIRONMENT]]


async def test_a_second_check_says_it_only_once(stale, db):
    before = await stale.finding()
    await freshness.run_job()
    assert dict(await stale.finding()) == dict(before)
    assert await db.fetchval("select count(*) from events where kind = 'docs.stale'") == 1


async def test_changing_the_document_settles_it(stale):
    await stale.variables("OLD_KEY", "SHARED", "NEW_KEY", "SECOND")
    await stale.sync()
    assert not await stale.warned()  # at once, without another check
    await freshness.run_job()
    row = await stale.finding()
    assert row["severity"] == "low" and row["rationale"].startswith("Not behind the code any more")
    assert row["status"] == "new"  # Hunter's to close


async def test_what_is_still_not_listed_stays(stale, repo):
    await stale.variables("OLD_KEY", "SHARED", "NEW_KEY")
    await stale.sync()
    assert await stale.look(save=True) == {ENVIRONMENT: ["the code reads SECOND, not listed here"]}
    assert await stale.warned()
    # And goes when the code stops reading it
    repo.commit(ago(9), {"new.py": 'import os\nos.environ["NEW_KEY"]\n'})
    assert await stale.look() == {}


@pytest.mark.parametrize("status", ["done", "rejected"])
async def test_closing_the_finding_says_the_documents_are_right(stale, client, db, repo, status):
    row = await stale.finding()
    res = await client.patch(f"/api/findings/{row['id']}", json={"status": status})
    assert res.status_code == 200, res.text
    await freshness.run_job()
    assert not await stale.warned()
    assert (await stale.finding())["status"] == status
    memory = await stale.memory()
    doc = memory["docs"][ENVIRONMENT]
    assert memory["round"] == 1 and doc["commit"] == repo.git("rev-parse", "HEAD")
    assert datetime.fromisoformat(doc["from"]) == ago(10)
    assert datetime.fromisoformat(doc["at"]) == ago(30)  # it did not change
    await freshness.run_job()
    assert (await stale.memory())["round"] == 1
    # Newer code makes a new finding, also when it came just before the finding was closed
    repo.commit(ago(8), {"third.py": 'import os\nos.environ["THIRD"]\n'})
    await freshness.run_job()
    rows = await db.fetch("select status, rationale from recommendations order by created_at")
    assert [r["status"] for r in rows] == [status, "new"]
    assert "THIRD" in rows[1]["rationale"] and "SECOND" not in rows[1]["rationale"]


async def close(stale):
    row = await stale.finding()
    res = await stale.client.patch(f"/api/findings/{row['id']}", json={"status": "done"})
    assert res.status_code == 200, res.text


async def newest(db):
    return await db.fetchrow("select status, rationale from recommendations order by created_at desc")


async def test_closing_covers_only_what_the_finding_said(stale, db, repo, monkeypatch):
    """Closed while a check is reading newer code: whoever closed it didn't see that."""
    repo.commit(ago(8), {"third.py": 'import os\nos.environ["THIRD"]\n'})
    look = freshness.look

    async def slow(*arguments):
        await close(stale)
        return await look(*arguments)
    monkeypatch.setattr(freshness, "look", slow)
    await freshness.run_job()
    monkeypatch.setattr(freshness, "look", look)
    assert "THIRD" not in (await stale.finding())["rationale"]
    await freshness.run_job()
    row = await newest(db)
    assert row["status"] == "new" and "THIRD" in row["rationale"] and "SECOND" not in row["rationale"]


async def test_closing_after_a_finding_could_not_be_saved(stale, db, repo, monkeypatch):
    from src.findings_ingest import store
    repo.commit(ago(8), {"third.py": 'import os\nos.environ["THIRD"]\n'})
    save = store.save

    async def broken(*arguments, **more):
        raise RuntimeError("no database")
    monkeypatch.setattr(store, "save", broken)
    with pytest.raises(RuntimeError, match="no database"):
        await freshness.run_job()
    monkeypatch.setattr(store, "save", save)
    await close(stale)
    await freshness.run_job()
    assert "THIRD" in (await newest(db))["rationale"]


async def test_closing_without_a_checkout(docs, db):
    await db.execute("update projects set local_path = null")
    await docs.changed(ago(30))
    await activity(db, docs.id, "a" * 40, ago(3))
    await freshness.run_job()
    await close(docs)
    await freshness.run_job()
    assert not await docs.warned() and (await docs.finding())["status"] == "done"


async def test_what_came_and_went_since(docs, repo):
    """What a check found in line is where the next one starts."""
    await docs.changed(ago(30))
    first = {"app.py": 'import os\nos.getenv("SHARED"), os.getenv("REDIS_URL")\n'}
    repo.commit(ago(20), first)
    await docs.variables("SHARED", "REDIS_URL")
    await docs.services("Redis")
    await docs.changed(ago(19), watched=ago(30))
    assert await docs.look(save=True, now=ago(15)) == {}
    repo.commit(ago(10), {"app.py": 'import os\nos.getenv("SHARED"), os.getenv("OLD_KEY")\n'})
    assert await docs.look(save=True) == {
        ENVIRONMENT: ["the code reads OLD_KEY, not listed here",
                      "the code no longer reads REDIS_URL, still listed here"],
        SERVICES: ["Redis went out of the code, still named here"]}


async def test_an_emptied_document_is_not_forgotten(stale):
    await stale.variables()
    await stale.sync()
    assert await stale.look() == {} and not await stale.warned()
    await stale.variables("OLD_KEY", "SHARED", "NEW_KEY")
    await stale.sync()
    assert await stale.look() == {ENVIRONMENT: ["the code reads SECOND, not listed here"]}


@pytest.mark.parametrize("kept", [
    [], "text", {"docs": []}, {"docs": {ENVIRONMENT: {}}, "stale": {ENVIRONMENT: 1}, "round": "x"},
    {"docs": {ENVIRONMENT: {"digest": "a", "at": "2026-01-01T00:00:00", "from": "2026-01-01"}}},
])
async def test_a_memory_that_makes_no_sense_starts_again(docs, db, kept):
    await db.execute("update projects set metadata = $1", json.dumps({"docs": DOCS, doc_memory.KEY: kept}))
    await docs.sync()
    await freshness.run_job()
    assert set((await docs.memory())["docs"]) == {TECH, ENVIRONMENT, SERVICES, WORKS}


async def test_closing_does_not_bring_back_what_a_document_already_covers(stale, client, repo):
    """The code a check saw is a day old: a document changed since may know newer code."""
    repo.commit(ago(0.2), {"Dockerfile": "FROM b\n"})
    await stale.say("tech-stack", backend="Python + FastAPI + Flask, in Docker")
    await stale.sync()
    await freshness.run_job()
    row = await stale.finding()
    await client.patch(f"/api/findings/{row['id']}", json={"status": "done"})
    await freshness.run_job()
    assert await stale.look(now=NOW + timedelta(days=2)) == {}


async def test_a_change_during_the_check_is_not_lost(stale, monkeypatch, repo):
    """A sync notes a changed document while the check is looking at the code."""
    look = freshness.look

    async def slow(*arguments):
        checked = await look(*arguments)
        await stale.variables("OLD_KEY", "SHARED", "NEW_KEY", "SECOND")
        await stale.sync()
        return checked
    monkeypatch.setattr(freshness, "look", slow)
    await freshness.check(stale.id, save=True)
    memory = await stale.memory()
    assert doc_memory.behind(memory, "live") == {}
    assert datetime.fromisoformat(memory["docs"][ENVIRONMENT]["at"]) > ago(1)


async def test_other_metadata_is_kept(stale):
    kept = json.loads(await stale.db.fetchval("select metadata from projects"))
    assert kept["docs"] == DOCS


@pytest.mark.parametrize("stage", ["paused", "parked", "planning"])
async def test_a_project_no_one_works_on_is_left_alone(stale, db, stage):
    await db.execute("update projects set stage = $1", stage)
    assert await freshness.check_all() == ([], [])
    await stale.sync()
    assert not await stale.warned()
    await freshness.run_job()
    row = await stale.finding()
    assert row["severity"] == "low" and "no longer worked on" in row["rationale"]


async def test_one_project_that_fails_does_not_stop_the_others(stale, client, db, tmp_path, caplog):
    broken = tmp_path / "broken"
    (broken / ".git").mkdir(parents=True)
    res = await client.post("/api/projects", json={
        "name": "Broken", "type": "saas", "key": "BRK", "stage": "live", "local_path": str(broken)})
    assert res.status_code == 201
    await db.execute("update recommendations set severity = 'low'")
    with pytest.raises(RuntimeError, match="1 of 2 projects"):
        await freshness.run_job()
    assert (await stale.finding())["severity"] == "medium"


async def test_by_hand(stale, capsys, db):
    await db.execute("delete from recommendations")
    assert await freshness._main("dem", save=False) == 0
    said = capsys.readouterr().out
    assert "DEM: 1 behind the code (main at" in said and "NEW_KEY, SECOND" in said
    assert await stale.finding() is None
    assert await freshness._main("dem", save=True) == 0
    assert await stale.finding() is not None
    assert await freshness._main("NONE", save=False) == 1


async def test_by_hand_every_name_is_listed(docs, repo):
    await docs.changed(ago(30))
    repo.commit(ago(10), {".env.example": "".join(f"NAME_{n}=\n" for n in range(9))})
    result = await freshness.check(docs.id)
    assert "NAME_7 and 1 more" in result.lines[1] and "NAME_8" not in result.draft.rationale
    assert result.lines[2] == "    All 9 to add: " + ", ".join(f"NAME_{n}" for n in range(9))
    assert "src.scribe.freshness DEM" in result.draft.suggested_action


# ── The parts ─────────────────────────────────────────────────────

@pytest.mark.parametrize("text, name, there", [
    ("uses react router 7", "react-router", True), ("uses react", "react-router", False),
    ("sentry for errors", "@sentry/node", True), ("fastapi", "api", False),
    ("psycopg2-binary", "psycopg2_binary", True), ("a node.js server", "@scope/server", False),
    ("first line\nflask", "Flask", True),
])
def test_mentions(text, name, there):
    assert freshness.mentions(text, name) is there


def test_only_what_a_document_says_counts_as_its_words():
    said = freshness._said({"tech-stack": {
        "backend": "Line one\nFlask", "language_versions": {"Python": 3.12}, "hosting": ["Here"]},
        "services-integrations": {"services": [{"name": "Stripe", "criticality": "critical"}]}})
    assert "\nflask" in said and "python 3.12" in said and "stripe" in said
    assert "backend" not in said and "criticality" not in said


def test_services_of_dependencies_and_variables():
    code = Code(env={"POSTHOG_KEY", "MY_STRIPED_SHIRT"}, dependencies={"@supabase/supabase-js", "boto3"})
    assert code.services == {"PostHog", "Supabase", "AWS"}


def test_long_lists_are_cut():
    assert freshness.named([f"N{n}" for n in range(10)]).endswith("N7 and 2 more")


def test_the_job_is_on_the_list():
    from src.scheduler.jobs import JOBS
    (job,) = [j for j in JOBS if j.id == "doc-freshness"]
    assert job.module == "scribe" and job.quiet
