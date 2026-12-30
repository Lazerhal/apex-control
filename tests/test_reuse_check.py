"""Seeding and checking the reuse registry (src/reuse): the known patterns, where each project has one,
and whether what the entries point to is still there."""
import json
import os
import shutil
import subprocess
import uuid
from datetime import date
from pathlib import Path

import pytest

from src.api.schemas import ReuseAssetCreate
from src.reuse import check
from src.reuse.patterns import BY_ID, ENOUGH, PATTERNS, points, words_of
from src.scheduler.jobs import JOBS

ROOT = Path(__file__).resolve().parent.parent
TODAY = date(2026, 12, 30)
BY_SLUG = {p.slug: p for p in PATTERNS}
AUTH = str(BY_SLUG["auth"].id)

LOGIN = "import jwt from 'jsonwebtoken';\nexport const token = u => jwt.sign(u, key);\n"
CHECKOUT = ("const s = await stripe.checkout.sessions.create({ price: PRICE_ID });\n"
            "stripe.webhooks.constructEvent(body, sig, secret);\n")


def git(folder, *args):
    subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.com",
                    "-c", "commit.gpgsign=false", "-C", str(folder), *args],
                   check=True, capture_output=True,
                   # Without GIT_DIR and the like, which would name another repo
                   env={name: value for name, value in os.environ.items() if not name.startswith("GIT_")})


class Repo:
    def __init__(self, folder):
        self.folder = folder
        folder.mkdir()
        git(folder, "init", "-q", "-b", "main")

    def write(self, files):
        for path, text in files.items():
            file = self.folder / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(text)

    def commit(self, files, gone=()):
        self.write(files)
        for path in gone:
            (self.folder / path).unlink()
        git(self.folder, "add", "-A", "-f")
        git(self.folder, "commit", "-q", "-m", "Work")


@pytest.fixture
def repo(tmp_path):
    made = Repo(tmp_path / "shop")
    made.commit({
        "server/auth.js": LOGIN,
        "server/pay.js": CHECKOUT,
        "server/index.js": "// see the login page; jwt.sign is elsewhere\n",
        "web/components/Card.tsx": "export const Card = () => null;\n",
        "web/components/ui/Tile.tsx": "export const Tile = () => null;\n",
        "web/stories/Card.stories.tsx": "x\n",
        "web/stories/components/Card.stories.tsx": "x\n",
        "scripts/deploy.test.js": "x\n",
        "tests/auth.test.js": LOGIN,
        "node_modules/auth/login.js": LOGIN,
        "docs/auth.md": "jwt.sign bcrypt\n",
        "render.yaml": "services: []\n",
        "secrets/auth.js": LOGIN,
    })
    made.write({"server/login.js": LOGIN, ".env": "KEY=1\n"})  # not committed
    return made


async def new_project(client, db, key, folder=None, **extra):
    res = await client.post("/api/projects", json={"name": key.lower(), "type": "saas", "key": key, **extra})
    assert res.status_code == 201, res.text
    if folder:
        await db.execute("update projects set local_path = $1 where key = $2", str(folder), key)
    return res.json()["id"]


async def page(client):
    body = (await client.get("/api/reuse")).json()
    return {a["id"]: a for a in body["assets"]}, body["checks"]


async def kept(db, key="SHP"):
    return json.loads(await db.fetchval("select metadata->'reuse' from projects where key = $1", key))


def places(entry):
    return {f["project"]["key"]: [p["path"] for p in f["places"]] for f in entry["found_in"]}


# ── The patterns ──────────────────────────────────────────────────

def test_the_patterns_are_entries_the_page_can_edit():
    assert len(BY_ID) == len(PATTERNS) == len(BY_SLUG)
    for p in PATTERNS:
        entry = ReuseAssetCreate(name=p.name, type=p.type, description=p.description, tags=list(p.tags),
                                 repo_path=p.source[1] if p.source else None)
        assert entry.tags == list(p.tags), p.slug
        assert p.names or p.signs or p.files, p.slug


def test_the_ids_never_change():
    # The entries in the database hang on them, and a deleted one would come back under another id
    assert AUTH == str(uuid.uuid5(uuid.UUID("5f0c2f0e-6a3b-4d0c-9a53-8f6f0b1f7c21"), "auth"))


def test_what_the_patterns_point_to_is_here():
    for p in PATTERNS:
        if p.source:
            assert p.source[0] == "APX" and (ROOT / p.source[1]).exists(), p.slug


def test_the_words_of_a_path():
    assert words_of("src/AuthContext.tsx") == " src auth context "
    assert words_of("server/sign-in/index.js") == " server sign in index "
    assert words_of("lib/stripeAPI2.ts") == " lib stripe api2 "


@pytest.mark.parametrize("slug, path, text, is_one", [
    ("auth", "src/AuthContext.tsx", "", True), ("auth", "app/sign-in/page.tsx", "", True),
    ("auth", "src/author.py", "", False), ("auth", "src/x.py", "jwt.encode(x)", False),
    ("auth", "src/x.py", "jwt.encode(x)\npwd = bcrypt.hash(p)", True),
    ("billing", "api/billing.ts", "", True), ("billing", "api/hooks.ts", CHECKOUT, True),
    ("billing", "web/PayPalButton.tsx", "", True), ("billing", "web/checkOut.js", "", True),
    ("auth", "web/LogIn.tsx", "", True), ("analytics", "src/PostHogProvider.tsx", "", True),
    ("analytics", "lib/posthog.ts", "", True),("analytics", "app/layout.tsx", "<a>posthog</a>", False),
    ("telegram", "bot.py", "from telegram.ext import CommandHandler", True),
    ("telegram", "contact.js", "t.me", False),
    ("markdown", "lib/front-matter.js", "", True), ("markdown", "a.ts", "import matter from 'gray-matter'", False),
    ("prompts", "ai.js", "messages: [{ role: 'system', content: x }], max_tokens: 500", True),
    ("prompts", "form.js", "window.prompt('Name')", False),
    ("affiliate", "links.ts", "url + '?tag=' + affiliateTag", True),
    ("affiliate", "store.ts", "rel=\"noopener\"", False),
    ("logging", "src/logger.ts", "", True), ("logging", "src/catalog.ts", "", False),
    ("logging", "src/blog/post.ts", "", False), ("logging", "a.py", "logging.getLogger(__name__)", False),
])
def test_what_counts_as_a_place(slug, path, text, is_one):
    assert (points(BY_SLUG[slug], path, text) >= ENOUGH) is is_one


@pytest.mark.parametrize("path, is_one", [
    ("Dockerfile", True), ("api/dev.dockerfile", True), ("docker-compose.prod.yml", True),
    ("compose.yaml", True), ("infra/x.service", True), (".github/workflows/deploy.yml", True),
    ("docker/Dockerfile.prod", True), ("deploy.py", True), ("scripts/deploy-site.mjs", True),
    ("deploy_all.sh", True), ("src/api/deployments.py", False), ("src/api/deploy_status.py", False),
    ("web/deployed-items.js", False), ("docs/Dockerfile.notes.md", False),
    ("render.yaml", True), ("src/composer.yml", False), ("docs/deploying.md", False),
    ("src/services/order.service.ts", False),
])
def test_deploy_files(path, is_one):
    assert bool(BY_SLUG["deploy"].files.search(path.lower())) is is_one


@pytest.mark.parametrize("path, is_one", [
    ("prompts/review.md", True), ("lib/Prompt/a/b.txt", True), ("ai/system-prompt.md", True),
    ("ai/summary.prompt", True), ("src/prompts/index.ts", False), ("docs/promptness.md", False),
    ("README.md", False),
])
def test_prompts_kept_as_text(path, is_one):
    assert bool(BY_SLUG["prompts"].files.search(path.lower())) is is_one


@pytest.mark.parametrize("given, path", [
    ("src/x.py", "src/x.py"), (" ./src\\x/ ", "src/x"), ("a//b", "a/b"), ("https://x.y/z", None),
    ("../x", None), ("a/../b", None), ("", None), (None, None), ("/", None), ("C:\\x", None),
])
def test_a_path_inside_the_repo(given, path):
    assert check.inside(given) == path


# ── Seeding ───────────────────────────────────────────────────────

async def test_seeds_each_pattern_once(client, db):
    await new_project(client, db, "APX", github_repo="https://github.com/Lazerhal/apex-control")
    assert len((await check.check_all(save=True, today=TODAY)).seeded) == len(PATTERNS)
    entries, _ = await page(client)
    assert entries.keys() == {str(i) for i in BY_ID}
    auth = entries[AUTH]
    assert auth["name"] == "Sign-in and sessions" and auth["source_project"]["key"] == "APX"
    assert auth["repo_url"] == "https://github.com/Lazerhal/apex-control/blob/main/src/auth.py"
    assert auth["tags"] == ["auth", "login", "security"] and auth["used_by"] == []
    billing = entries[str(BY_SLUG["billing"].id)]
    assert billing["source_project"] is None and billing["repo_path"] is None
    assert (await check.check_all(save=True, today=TODAY)).seeded == []
    assert await db.fetchval("select count(*) from events where kind = 'reuse.registry.seeded'") == 1


async def test_what_hunter_does_with_an_entry_stays(client, db):
    await check.check_all(save=True, today=TODAY)
    assert (await client.patch(f"/api/reuse/{AUTH}", json={"name": "My login"})).status_code == 200
    gone = str(BY_SLUG["affiliate"].id)
    assert (await client.delete(f"/api/reuse/{gone}")).status_code == 200
    assert (await check.check_all(save=True, today=TODAY)).seeded == []
    entries, _ = await page(client)
    assert entries[AUTH]["name"] == "My login" and gone not in entries


async def test_without_apex_itself_the_entries_have_no_path(client, db):
    await check.check_all(save=True, today=TODAY)
    entries, _ = await page(client)
    assert all(e["source_project"] is None and e["repo_path"] is None for e in entries.values())


async def test_looking_saves_nothing(client, db, repo, capsys):
    await new_project(client, db, "SHP", repo.folder)
    assert await check._main("shp", save=False) == 0
    said = capsys.readouterr().out
    assert "Sign-in and sessions: server/auth.js" in said and "Interface components: web/components" in said
    assert await page(client) == ({}, [])
    assert await db.fetchval("select metadata->'reuse' from projects") is None
    assert await check._main("NOPE", save=False) == 1


# ── Finding the patterns ──────────────────────────────────────────

async def test_finds_where_a_project_has_each(client, db, repo):
    await new_project(client, db, "SHP", repo.folder, github_repo="https://github.com/o/shop")
    await check.check_all(save=True, today=TODAY)
    entries, checks = await page(client)
    # Only committed code of its own: no test, no package, no document, no uncommitted file, and
    # nothing from a folder that may hold secrets
    assert places(entries[AUTH]) == {"SHP": ["server/auth.js"]}
    assert entries[AUTH]["found_in"][0]["places"][0]["url"] == (
        "https://github.com/o/shop/blob/main/server/auth.js")
    assert places(entries[str(BY_SLUG["billing"].id)]) == {"SHP": ["server/pay.js"]}
    assert places(entries[str(BY_SLUG["components"].id)]) == {"SHP": ["web/components", "web/components/ui"]}
    assert places(entries[str(BY_SLUG["deploy"].id)]) == {"SHP": ["render.yaml"]}
    assert places(entries[str(BY_SLUG["telegram"].id)]) == {}
    assert [(c["project"]["key"], c["checked"], c["refused"]) for c in checks] == [("SHP", "2026-12-30", None)]


async def test_the_plainest_places_first_and_the_rest_counted(client, db, tmp_path):
    repo = Repo(tmp_path / "many")
    repo.commit({f"src/deep/{n}/login.js": "x\n" for n in "abcd"} | {
        "z/auth.js": LOGIN + "bcrypt.hash(p)\n", "auth.js": "x\n"})
    await new_project(client, db, "SHP", repo.folder)
    await check.check_all(save=True, today=TODAY)
    found = (await kept(db))["found"]["auth"]
    # The others have only their name to go by
    assert found == {"places": ["z/auth.js", "auth.js", "src/deep/a/login.js"], "more": 3}


async def test_the_patterns_themselves_are_no_place(client, db, tmp_path):
    repo = Repo(tmp_path / "apex")
    repo.commit({"src/reuse/patterns.py": (ROOT / "src/reuse/patterns.py").read_text()})
    await new_project(client, db, "SHP", repo.folder)
    await check.check_all(save=True, today=TODAY)
    assert (await kept(db))["found"] == {}


async def test_the_same_code_is_not_read_again(client, db, repo, monkeypatch):
    await new_project(client, db, "SHP", repo.folder)
    await check.check_all(save=True, today=TODAY)
    read, real = [], check.look_for

    async def look_for(folder, blobs):
        read.append(folder)
        return await real(folder, blobs)
    monkeypatch.setattr(check, "look_for", look_for)
    before = await kept(db)
    await check.check_all(save=True, today=TODAY)
    assert read == [] and await kept(db) == before
    monkeypatch.setattr(check, "RULES", "other")  # the patterns changed
    await check.check_all(save=True, today=TODAY)
    repo.commit({"server/session.js": LOGIN + "bcrypt.hash(p)\n"}, gone=["server/auth.js", "server/login.js"])
    await check.check_all(save=True, today=TODAY)
    assert len(read) == 2
    assert (await kept(db))["found"]["auth"]["places"] == ["server/session.js"]


async def test_the_branch_as_github_has_it(client, db, repo):
    git(repo.folder, "update-ref", "refs/remotes/origin/main", "HEAD")
    repo.commit({"server/session.js": LOGIN + "bcrypt.hash(p)\n"})  # not pushed
    await new_project(client, db, "SHP", repo.folder)
    await check.check_all(save=True, today=TODAY)
    assert (await kept(db))["found"]["auth"]["places"] == ["server/auth.js"]


async def test_a_parked_project_counts_and_a_deleted_one_does_not(client, db, repo):
    await new_project(client, db, "SHP", repo.folder)
    await db.execute("update projects set stage = 'parked'")
    await check.check_all(save=True, today=TODAY)
    assert places((await page(client))[0][AUTH]) == {"SHP": ["server/auth.js"]}
    await db.execute("update projects set deleted_at = now()")
    entries, checks = await page(client)
    assert entries[AUTH]["found_in"] == [] and checks == []
    assert (await check.check_all(save=True, today=TODAY)).looks == []


# ── Checking the entries ──────────────────────────────────────────

async def add(client, **body):
    res = await client.post("/api/reuse", json={"name": "x", "type": "code", "description": "d",
                                                "source_project": "SHP", **body})
    assert res.status_code == 201, res.text
    return res.json()["id"]


async def test_checks_what_the_entries_point_to(client, db, repo):
    await new_project(client, db, "SHP", repo.folder)
    file = await add(client, repo_path="./server/auth.js")
    folder = await add(client, repo_path="web/components/")
    later = await add(client, repo_path="server/pay.js", last_validated="2027-01-15")
    link = await add(client, repo_path="https://example.com/x")
    gone = await add(client, repo_path="server/old.js", last_validated="2026-11-01")
    uncommitted = await add(client, repo_path="server/login.js")
    changed = await db.fetchval("select max(updated_at) from reusable_assets")
    await check.check_all(save=True, today=TODAY)
    entries, _ = await page(client)
    assert {n: (entries[i]["last_validated"], entries[i]["path_missing"]) for n, i in {
        "file": file, "folder": folder, "later": later, "link": link, "gone": gone,
        "uncommitted": uncommitted}.items()} == {
        "file": ("2026-12-30", False), "folder": ("2026-12-30", False), "later": ("2027-01-15", False),
        "link": (None, False), "gone": ("2026-11-01", True), "uncommitted": (None, True)}
    # A check is not a change to the entry
    mine = [uuid.UUID(i) for i in (file, folder, later, link, gone, uncommitted)]
    assert await db.fetchval("select max(updated_at) from reusable_assets where id = any($1)", mine) == changed

    # Another path is not known to be missing until the next check
    await client.patch(f"/api/reuse/{gone}", json={"repo_path": "server/pay.js"})
    assert (await page(client))[0][gone]["path_missing"] is False
    await check.check_all(save=True, today=TODAY)
    entry = (await page(client))[0][gone]
    assert entry["path_missing"] is False and entry["last_validated"] == "2026-12-30"
    repo.commit({}, gone=["server/pay.js"])
    await check.check_all(save=True, today=TODAY)
    assert (await page(client))[0][gone]["path_missing"] is True


async def test_pointing_an_entry_elsewhere_clears_when_it_was_checked(client, db, repo):
    await new_project(client, db, "SHP", repo.folder)
    await new_project(client, db, "TOY")
    entry = await add(client, repo_path="server/auth.js")
    await check.check_all(save=True, today=TODAY)

    async def change(**fields):
        res = await client.patch(f"/api/reuse/{entry}", json=fields)
        assert res.status_code == 200, res.text
        return res.json()["last_validated"]
    assert await change(name="Login", repo_path="server/auth.js", source_project="SHP") == "2026-12-30"
    assert await change(repo_path="server/auht.js") is None
    assert await change(repo_path="server/pay.js", last_validated="2026-12-29") == "2026-12-29"
    assert await change(source_project="TOY") is None


# ── When something is not as it should be ─────────────────────────

async def test_a_project_that_cannot_be_looked_at_keeps_what_was_found(client, db, repo):
    await new_project(client, db, "SHP", repo.folder)
    await new_project(client, db, "TOY")
    await check.check_all(save=True, today=TODAY)
    await db.execute("update projects set primary_branch = 'trunk' where key = 'SHP'")
    await check.run_job()
    entries, checks = await page(client)
    assert places(entries[AUTH]) == {"SHP": ["server/auth.js"]}
    assert [(c["project"]["key"], c["checked"], c["refused"]) for c in checks] == [
        ("SHP", "2026-12-30", "its checkout has no branch trunk"),
        ("TOY", None, "it has no checkout on this PC")]
    # And is looked at again as soon as it can be
    await db.execute("update projects set primary_branch = 'main' where key = 'SHP'")
    await check.check_all(save=True, today=TODAY)
    assert (await page(client))[1][0]["refused"] is None


async def test_one_that_fails_does_not_stop_the_others(client, db, repo, tmp_path):
    broken = Repo(tmp_path / "broken")
    broken.commit({"auth.js": LOGIN})
    shutil.rmtree(broken.folder / ".git" / "objects")
    (broken.folder / ".git" / "objects").mkdir()
    await new_project(client, db, "TOY", broken.folder)
    await new_project(client, db, "SHP", repo.folder)
    await check.check_all(save=True, today=TODAY)
    assert (await kept(db))["found"]["auth"]["places"] == ["server/auth.js"]
    assert [(c["project"]["key"], bool(c["refused"])) for c in (await page(client))[1]] == [
        ("SHP", False), ("TOY", True)]


async def test_a_project_git_cannot_read_fails_the_job_and_is_named_on_the_page(
        client, db, repo, monkeypatch):
    await new_project(client, db, "SHP", repo.folder)
    await check.check_all(save=True, today=TODAY)
    entry = await add(client, repo_path="server/auth.js")

    async def fails(folder, commit):
        raise check.GitFailed("no answer in time")
    monkeypatch.setattr(check, "tree", fails)
    with pytest.raises(RuntimeError, match="SHP: no answer in time"):
        await check.run_job()
    entries, checks = await page(client)
    assert [(c["checked"], c["refused"]) for c in checks] == [("2026-12-30", "git: no answer in time")]
    assert places(entries[AUTH]) == {"SHP": ["server/auth.js"]}
    # Nothing is known of an entry that couldn't be checked
    assert entries[entry]["last_validated"] is None and entries[entry]["path_missing"] is False


async def test_any_other_error_is_named_on_the_page_too(client, db, repo, monkeypatch):
    await new_project(client, db, "SHP", repo.folder)
    await check.check_all(save=True, today=TODAY)

    async def fails(folder, commit):
        raise PermissionError(13, "no")
    monkeypatch.setattr(check, "tree", fails)
    with pytest.raises(RuntimeError, match="SHP: PermissionError"):
        await check.run_job()
    entries, checks = await page(client)
    assert [c["refused"] for c in checks] == ["an error, PermissionError: APEX's log has the rest"]
    assert places(entries[AUTH]) == {"SHP": ["server/auth.js"]}


async def test_a_place_lost_by_hand_is_found_again_though_the_code_is_the_same(client, db, repo):
    await new_project(client, db, "SHP", repo.folder)
    await check.check_all(save=True, today=TODAY)
    before = await kept(db, "SHP")
    await db.execute("""update projects set metadata = jsonb_set(metadata, '{reuse,found,auth}', '"x"')""")
    assert places((await page(client))[0][AUTH]) == {}
    await check.check_all(save=True, today=TODAY)
    assert await kept(db, "SHP") == before


async def test_what_others_keep_with_the_project_stays(client, db, repo):
    await new_project(client, db, "SHP", repo.folder)
    await db.execute("""update projects set metadata = '{"docs": {"a": 1}}'""")
    changed = await db.fetchval("select updated_at from projects")
    await check.check_all(save=True, today=TODAY)
    assert json.loads(await db.fetchval("select metadata->'docs' from projects")) == {"a": 1}
    assert await db.fetchval("select updated_at from projects") == changed
    for nothing in ("null", "'null'::jsonb", "'[1]'::jsonb", "'\"x\"'::jsonb"):
        await db.execute(f"update projects set metadata = {nothing}")
        assert (await page(client))[1] == []
        await check.check_all(save=True, today=TODAY)
        assert (await kept(db))["commit"]


@pytest.mark.parametrize("value", [
    '"x"', "[1]", '{"found": 3, "missing": 4, "checked": 5, "refused": 6, "commit": 7}',
    '{"found": {"auth": {"places": "x"}, "billing": 1, "deploy": {"places": [1], "more": "z"}}, "checked": "soon"}',
], ids=["text", "list", "wrong", "wronger"])
async def test_a_value_changed_by_hand_does_not_stop_the_page(client, db, repo, value):
    await new_project(client, db, "SHP", repo.folder)
    await check.check_all(save=True, today=TODAY)
    await db.execute(f"update projects set metadata = '{json.dumps({'reuse': json.loads(value)})}'")
    entries, checks = await page(client)
    assert checks == [] and all(e["found_in"] == [] for e in entries.values())
    await check.check_all(save=True, today=TODAY)
    assert places((await page(client))[0][AUTH]) == {"SHP": ["server/auth.js"]}


def test_the_job_is_scheduled():
    job = next(job for job in JOBS if job.id == "reuse-check")
    assert job.module == "oracle" and job.quiet
