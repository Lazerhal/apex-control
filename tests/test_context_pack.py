"""Scribe's context packs (src/scribe/context_pack.py). The tests at the end run the real Repomix, and
are skipped where infra/repomix is not installed (CI)."""
import json
import os
import re
import stat
import subprocess
from types import SimpleNamespace

import pytest

from src.scribe import context_pack as cp
from src.scribe.sync import OWNER_FILE

GITHUB_KEY = "ghp_" + "a1B2c3D4e" * 4  # 36 characters, as GitHub's have
PRIVATE = "-----BEGIN RSA " + "PRIVATE KEY-----\nMIIB\n"
APEX_ORIGIN = "https://github.com/Lazerhal/apex-control"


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
            file.write_bytes(text) if isinstance(text, bytes) else file.write_text(text)

    def commit(self, files):
        self.write(files)
        git(self.folder, "add", "-A", "-f")
        git(self.folder, "commit", "-q", "-m", "Work")

    def push(self):
        """As if origin had what is committed now."""
        git(self.folder, "update-ref", "refs/remotes/origin/main", "HEAD")


FILES = {
    "README.md": "# The app\n\nWhat it is.\n",
    "CLAUDE.md": "Use tabs.\n",
    "package.json": '{"name": "app"}\n',
    "src/app.py": '"""Runs the app.\n\nMore."""\nimport os\n\n\ndef start(port):\n    return os.getpid()\n',
    "src/[id]/page.tsx": "// One page\nexport function Page() {\n  const inside = 1;\n  return inside;\n}\n",
    "tests/test_app.py": "def test_it():\n    assert True\n",
    "src/db/migrations/0001.py": "def upgrade():\n    pass\n",
    "package-lock.json": "{}\n",
    "data.csv": "a,b\n",
}


@pytest.fixture
def repo(tmp_path):
    made = Repo(tmp_path / "repo")
    made.commit(FILES)
    return made


@pytest.fixture
def settings(tmp_path, monkeypatch):
    from src.config import get_settings
    monkeypatch.setattr(get_settings(), "scribe_docs_dir", str(tmp_path / "docs"))
    monkeypatch.setattr(get_settings(), "scribe_packs_dir", str(tmp_path / "packs"))
    return get_settings()


@pytest.fixture
def repomix(monkeypatch):
    """A stand-in: an outline is the file's lines that start with def, class or export. `drops`: what
    its secret check objects to."""
    fake = SimpleNamespace(given=[], drops=set())

    async def run(texts):
        fake.given.append(dict(texts))
        return {path: "\n".join(line for line in text.splitlines()
                                if line.startswith(("def ", "class ", "export ")))
                if cp._is_code(path) else text
                for path, text in texts.items() if path not in fake.drops}
    monkeypatch.setattr(cp, "run_repomix", run)
    return fake


def project(repo, **more):
    return SimpleNamespace(**{"key": "VLF", "apex_id": "APEX-PROD-202606-001", "name": "VoltForge",
                              "local_path": str(repo.folder), "primary_branch": "main", **more})


def tree_of(pack):
    return pack.text.split("<tree>\n")[1].split("\n</tree>")[0]


# ── What goes in ──────────────────────────────────────────────────

@pytest.mark.parametrize("path, level", [
    ("CLAUDE.md", cp.WHOLE), ("src/dashboard/AGENTS.md", cp.WHOLE), ("README.md", cp.WHOLE),
    ("infra/x/README.md", cp.LISTED), ("requirements.txt", cp.WHOLE),
    ("src/dashboard/package.json", cp.WHOLE), ("a/b/c/package.json", cp.LISTED),
    ("package-lock.json", cp.LISTED), ("poetry.lock", cp.LISTED), ("src/app.py", cp.OUTLINE),
    ("src/Page.TSX", cp.OUTLINE), ("tests/test_app.py", cp.LISTED), ("src/app.test.mjs", cp.LISTED),
    ("src/latest.py", cp.OUTLINE), ("src/contest.py", cp.OUTLINE), ("src/app_test.go", cp.LISTED),
    ("src/db/migrations/0001.py", cp.LISTED), ("vendor/x.js", cp.LISTED),
    ("lib/jquery.min.js", cp.LISTED), ("types/x.d.ts", cp.LISTED), ("data.csv", cp.LISTED),
    ("deploy.sh", cp.LISTED), ("node_modules/x/CLAUDE.md", cp.LISTED), ("tests/AGENTS.md", cp.LISTED),
])
def test_how_much_of_a_file_goes_in(path, level):
    assert cp.rule_for(path)[1] == level


def test_only_the_parts_asked_for_go_in_full():
    only = ("src/ledger", "tests/test_ledger.py")
    assert cp.rule_for("src/ledger/sync.py", only)[1] == cp.WHOLE
    assert cp.rule_for("tests/test_ledger.py", only)[1] == cp.WHOLE
    assert cp.rule_for("src/ledger_schemas.py", only)[1] == cp.LISTED  # not under src/ledger/
    assert cp.rule_for("README.md", only)[1] == cp.LISTED
    assert cp.rule_for("CLAUDE.md", only)[1] == cp.WHOLE
    assert cp.rule_for("src/ledger/package-lock.json", only)[1] == cp.LISTED


@pytest.mark.parametrize("text, said", [
    ('"""Runs it.\n\nMore."""\n', "Runs it."), ('"""One line."""\nx = 1\n', "One line."),
    ("#!/usr/bin/env python3\n'''Runs it.'''\n", "Runs it."), ("// A page\nimport x\n", "A page"),
    ("/**\n * A page.\n */\n", "A page."), ("/* A page */\n", "A page"), ("import os\n", ""),
    ("", ""), ('"""' + "x" * 500, "x" * 139 + "…"),
])
def test_the_first_words_of_a_file(text, said):
    assert cp.first_words(text) == said


async def test_a_pack_of_a_project(repo, settings, repomix):
    pack = await cp.build(project(repo))
    assert {path: level for path, (level, _) in pack.files.items()} == {
        "CLAUDE.md": "whole", "README.md": "whole", "package.json": "whole",
        "src/app.py": "outline", "src/[id]/page.tsx": "outline"}
    assert '<file path="src/app.py" show="outline">\ndef start(port):\n</file>' in pack.text
    assert "return os.getpid()" not in pack.text
    tree = tree_of(pack)
    # Every file is in the tree, also those that are only there
    assert "  app.py: Runs the app." in tree and "  page.tsx: One page" in tree
    assert "tests/\n  test_app.py" in tree and "  data.csv" in tree and "package-lock.json" in tree
    assert pack.id in pack.text and pack.commit.sha[:12] in pack.text
    # Repomix gets nothing but what goes in
    assert set(repomix.given[0]) == set(pack.files)
    assert pack.squeezed == pack.left_out == pack.hidden == []


async def test_only_what_is_committed_on_the_main_branch(repo, settings, repomix):
    repo.push()
    repo.commit({"src/later.py": "def later():\n    pass\n"})
    repo.write({"src/app.py": "def changed():\n    pass\n", "src/new.py": "def new():\n    pass\n",
                ".env": "KEY=1\n"})
    pack = await cp.build(project(repo))  # as GitHub has it, not the checkout's own later commit
    assert "def start(port):" in pack.text
    for absent in ("later.py", "changed", "new.py", ".env"):
        assert absent not in pack.text
    git(repo.folder, "update-ref", "-d", "refs/remotes/origin/main")
    pack = await cp.build(project(repo))  # never pushed: the branch itself
    assert "def later():" in pack.text and "changed" not in pack.text


async def test_no_secret_gets_in(repo, settings, repomix):
    repo.commit({".env.production": "A=1\n", "certs/server.pem": "x\n",
                 "src/keys.py": f'def key():\n    pass\n\n\ndef other(token="{GITHUB_KEY}"):\n    pass\n',
                 "src/signing.py": PRIVATE, "src/odd.py": "def odd():\n    pass\n"})
    repomix.drops = {"src/odd.py"}
    pack = await cp.build(project(repo))
    given = json.dumps(repomix.given)
    for text in (pack.text, given):
        assert GITHUB_KEY not in text and "MIIB" not in text and "A=1" not in text
    assert "src/signing.py" not in repomix.given[0]
    assert pack.left_out == [".env.production", "certs/server.pem", "src/odd.py", "src/signing.py"]
    assert pack.hidden == ["src/keys.py"] and "[redacted]" in pack.files["src/keys.py"][1]
    assert "def odd" not in pack.text
    assert "Left out, as they may hold secrets: .env.production" in pack.text


async def test_odd_files_are_only_named(repo, settings, repomix, tmp_path):
    (tmp_path / "outside.py").write_text("def outside():\n    pass\n")
    (repo.folder / "src" / "link.py").symlink_to(tmp_path / "outside.py")
    repo.commit({"src/binary.py": b"\x00\x01def x", "src/latin.py": "é".encode("latin-1"),
                 "src/empty.py": "", "src/huge.py": "x = 1\n" * 100_000,
                 "src/line\nbreak.py": "def broken():\n    pass\n"})
    pack = await cp.build(project(repo))
    assert set(repomix.given[0]) == {"CLAUDE.md", "README.md", "package.json", "src/app.py",
                                     "src/[id]/page.tsx"}
    tree = tree_of(pack)
    for name in ("link.py", "binary.py", "latin.py", "empty.py", "huge.py"):
        assert f"  {name}" in tree
    assert "break.py" not in pack.text  # a name that could pass for something else


async def test_scribes_documents_go_first_for_claude(repo, settings, repomix, tmp_path):
    repo.commit({"docs/handoff.md": "the repo's own copy\n"})
    folder = tmp_path / "docs" / "VLF"
    (folder / "docs").mkdir(parents=True)
    (folder / OWNER_FILE).write_text("APEX-PROD-202606-001\n")
    (folder / "docs" / "handoff.md").write_text(f"Next: ship it. {GITHUB_KEY}\n")
    (folder / "docs" / "tasks.md").write_text("T-001\n")
    (folder / "docs" / "costs.md").write_text("twenty dollars\n")
    pack = await cp.build(project(repo))
    assert list(pack.docs) == ["docs/handoff.md", "docs/tasks.md"]
    assert "Next: ship it." in pack.text and GITHUB_KEY not in pack.text
    assert "twenty dollars" not in pack.text and "the repo's own copy" not in pack.text
    assert pack.hidden == ["docs/handoff.md"]
    # A part has none, and neither has a folder that is another project's
    assert (await cp.build(project(repo), only=("src",))).docs == {}
    assert (await cp.build(project(repo, apex_id="APEX-PROD-202606-002"))).docs == {}


async def test_a_part_in_full(repo, settings, repomix):
    pack = await cp.build(project(repo), only=("./src/", "tests/test_app.py"))
    assert {path: level for path, (level, _) in pack.files.items()} == {
        "CLAUDE.md": "whole", "src/app.py": "whole", "src/[id]/page.tsx": "whole",
        "src/db/migrations/0001.py": "whole", "tests/test_app.py": "whole"}
    assert "return os.getpid()" in pack.text and "the files under src, tests/test_app.py" in pack.text
    for wrong in ("sr", "../repo", "", "/etc"):
        with pytest.raises(cp.PackRefused, match="no file or folder"):
            await cp.build(project(repo), only=(wrong,))


async def test_a_git_that_fails_or_answers_half_is_said_so(repo, settings, repomix, monkeypatch):
    real = cp._git

    def broken(command, answer):
        async def run(folder, *arguments, stdin=None):
            found = await real(folder, *arguments, stdin=stdin)
            return answer(found) if arguments[0] == command else found
        return run
    for command, answer in (("log", lambda found: None), ("cat-file", lambda found: None),
                            ("cat-file", lambda found: found[:-5]), ("cat-file", lambda found: b""),
                            ("cat-file", lambda found: b"abc missing\n")):
        monkeypatch.setattr(cp, "_git", broken(command, answer))
        with pytest.raises(cp.GitFailed):
            await cp.build(project(repo))


# ── The budget ────────────────────────────────────────────────────

async def test_the_files_changed_most_go_first_and_the_budget_holds(repo, settings, repomix):
    body = "".join(f"def function_{n}(argument):\n    return {n}\n" for n in range(60))
    repo.commit({f"src/m{n:02}.py": body for n in range(60)} | {"src/tiny.py": "def tiny():\n    pass\n"})
    for n in range(3):
        repo.commit({"src/m59.py": body + f"# {n}\n"})
    pack = await cp.build(project(repo), tokens=10_000)
    assert pack.tokens <= 10_000
    assert pack.files["src/m59.py"][0] == "outline" and "src/m58.py" not in pack.files
    assert "src/m58.py" in pack.squeezed and "  m58.py" in tree_of(pack)
    assert "src/tiny.py" in pack.files  # a smaller one that still fits
    assert (await cp.build(project(repo), tokens=200_000)).squeezed == []


async def test_a_part_that_does_not_fit_becomes_an_outline(repo, settings, repomix):
    big = "def big():\n" + "    x = 1\n" * 10_000
    repo.commit({"src/big.py": big})
    pack = await cp.build(project(repo), only=("src/big.py",), tokens=10_000)
    assert pack.files["src/big.py"] == ("outline", "def big():")
    assert pack.squeezed == ["src/big.py"]


async def test_a_long_readme_is_cut_and_says_so(repo, settings, repomix):
    repo.commit({"README.md": "A line of it.\n" * 20_000})
    pack = await cp.build(project(repo), tokens=10_000)
    assert re.search(r"A line of it\.\n\[cut here: [\d,]+ more characters are in the repo\]", pack.text)
    assert pack.tokens <= 10_000


def test_a_large_tree_is_shortened():
    paths = [f"assets/{n}.png" for n in range(5000)] + ["src/app.py"]
    tree = cp.tree_text(paths, 100_000)
    assert "  (4940 more files)" in tree and "  app.py" in tree
    assert "assets/\n  (5000 files)" in cp.tree_text(paths, 100)
    assert len(cp.tree_text([f"d{n}/x.py" for n in range(5000)], 1000)) < 1100


# ── For Grok ──────────────────────────────────────────────────────

@pytest.fixture
def github(monkeypatch):
    from src import grok_review
    seen = SimpleNamespace(visibility="PUBLIC", branch="identical", calls=[])

    async def gh(*args):
        seen.calls.append(args)
        answer = seen.branch if args[0] == "api" else seen.visibility
        if answer is None:
            raise grok_review.ReviewError("no answer")
        return f"{answer}\n" if args[0] == "api" else json.dumps({"visibility": answer})
    monkeypatch.setattr(grok_review, "gh", gh)
    return seen


async def test_grok_gets_public_code_only(repo, settings, repomix, github, tmp_path, monkeypatch):
    folder = tmp_path / "docs" / "APX"
    (folder / "docs").mkdir(parents=True)
    (folder / OWNER_FILE).write_text("APEX-PROD-202606-001\n")
    (folder / "docs" / "handoff.md").write_text("private plans\n")
    apex = project(repo, key="APX")
    with pytest.raises(cp.PackRefused, match="VLF is not one of the public repos"):
        await cp.build(project(repo), cp.GROK)
    with pytest.raises(cp.PackRefused, match="could not say what the checkout's origin is"):
        await cp.build(apex, cp.GROK)  # it has none
    git(repo.folder, "remote", "add", "origin", "https://example.com/Lazerhal/apex-control")
    for wrong in ("https://example.com/Lazerhal/apex-control", f"{APEX_ORIGIN}-private",
                  "https://github.com.example.com/Lazerhal/apex-control"):
        git(repo.folder, "remote", "set-url", "origin", wrong)
        with pytest.raises(cp.NotPublic, match="origin is not"):
            await cp.build(apex, cp.GROK)
    for right in ("git@github.com:lazerhal/apex-control.git", f"{APEX_ORIGIN}.git"):
        git(repo.folder, "remote", "set-url", "origin", right)
        await cp.check_public("APX", repo.folder)
    with pytest.raises(cp.PackRefused, match="no branch main from GitHub"):
        await cp.build(apex, cp.GROK)  # nothing pushed
    repo.commit({"CLAUDE.md": "See @src/app.py\n"})
    repo.push()
    repo.commit({"src/unpushed.py": "def unpushed():\n    pass\n"})
    pack = await cp.build(apex, cp.GROK)
    assert "private plans" not in pack.text and "unpushed" not in pack.text
    assert "See \uff20src/app.py" in pack.text and "@" not in pack.text
    made = (await cp.write_pack(apex, cp.GROK)).file
    given = len(repomix.given)
    # Only a clear no takes the earlier pack away
    for visibility, said, stays in ((None, "could not say", True), ("PRIVATE", "does not say", False)):
        github.visibility = visibility
        with pytest.raises(cp.PackRefused, match=said):
            await cp.write_pack(apex, cp.GROK)
        assert made.exists() is stays
    assert len(repomix.given) == given  # refused before anything was read
    # Taken off the list of public repos: Claude's next pack takes Grok's away
    github.visibility = "PUBLIC"
    assert (await cp.write_pack(apex, cp.GROK)).file.exists()
    monkeypatch.setattr(cp, "PUBLIC_REPOS", {})
    await cp.write_pack(apex)
    assert not made.exists()


async def test_grok_gets_only_a_commit_of_the_public_repo(repo, settings, repomix, github):
    git(repo.folder, "remote", "add", "origin", APEX_ORIGIN)
    repo.push()  # as fetched, but from where is not known: the origin may have been another then
    apex, sha = project(repo, key="APX"), (await cp.head(repo.folder, "main")).sha
    for answer, said in ((None, "could not say whether .* has the commit"), ("diverged", "is not on"),
                         ("behind", "is not on"), ("", "is not on")):
        github.branch = answer
        with pytest.raises(cp.PackRefused, match=said):
            await cp.build(apex, cp.GROK)
    assert not repomix.given  # refused before anything was read
    for answer in ("ahead", "identical"):
        github.branch = answer
        assert (await cp.build(apex, cp.GROK)).commit.sha == sha
    assert github.calls[-1] == ("api", f"repos/Lazerhal/apex-control/compare/{sha}...main",
                                "--jq", ".status")


async def test_the_job_takes_away_groks_packs_of_a_repo_off_the_list(client, repo, settings, monkeypatch,
                                                                     tmp_path):
    # With no project, no checkout and no Repomix
    for key in ("APX", "OLD", "NOT-OURS"):
        for name in ("for-grok.xml", "for-grok-part.xml", "for-claude.xml"):
            file = tmp_path / "packs" / key / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text("a pack")
        if key != "NOT-OURS":
            (file.parent / OWNER_FILE).write_text("APEX-PROD-202606-001\n")
    monkeypatch.setattr(cp, "REPOMIX", tmp_path / "none")
    assert await cp.pack_all() is False
    left = {key: len(list((tmp_path / "packs" / key).glob("for-*.xml"))) for key in ("APX", "OLD", "NOT-OURS")}
    assert left == {"APX": 3, "OLD": 1, "NOT-OURS": 3}


# ── Files, the job and the command ────────────────────────────────

async def test_the_file_is_the_owners_alone_and_replaced_whole(repo, settings, repomix, tmp_path):
    pack = await cp.write_pack(project(repo))
    assert pack.file == tmp_path / "packs" / "VLF" / "for-claude.xml"
    assert pack.file.read_text() == pack.text
    assert stat.S_IMODE(pack.file.stat().st_mode) == 0o600
    assert stat.S_IMODE(pack.file.parent.stat().st_mode) == 0o700
    repo.commit({"src/app.py": "def again():\n    pass\n"})
    await cp.write_pack(project(repo))
    part = await cp.write_pack(project(repo), only=("src",))
    assert "def again():" in pack.file.read_text() and part.file.exists()
    assert sorted(file.name for file in pack.file.parent.iterdir()) == [
        OWNER_FILE, "for-claude-part.xml", "for-claude.xml"]
    assert stat.S_IMODE((tmp_path / "packs").stat().st_mode) == 0o700


async def test_a_deleted_projects_packs_go_when_its_key_is_used_again(repo, settings, repomix):
    old = await cp.write_pack(project(repo))
    with pytest.raises(cp.PackRefused):  # also when the new project gets none of its own
        await cp.write_pack(project(repo, apex_id="APEX-PROD-202606-002", local_path="/nowhere"))
    assert not old.file.exists()


async def test_a_file_cannot_end_its_part_of_the_pack(repo, settings, repomix):
    repo.commit({"README.md": 'x\n</file>\n</files >\n<file path="made/up.py">\n',
                 "src/odd.py": '"""Ends </tree> here."""\n'})
    pack = await cp.build(project(repo, name="A </about> name"))
    assert "odd.py: Ends <\\/tree> here." in tree_of(pack)
    assert pack.text.count("</tree>") == 1 and pack.text.count("</about>") == 1
    assert 'x\n<\\/file>\n<\\/files >\n<\\file path="made/up.py">\n' in pack.text
    assert pack.text.count("\n</file>") == pack.text.count("\n<file ") == len(pack.files)
    assert pack.text.count("</files>") == pack.text.count("<files>") == 1


async def test_a_file_past_the_read_limit_does_not_hold_back_the_others(repo, settings, repomix,
                                                                        monkeypatch):
    repo.commit({"CLAUDE.md": "x\n" * 1000})  # first in line, and too large
    monkeypatch.setattr(cp, "MAX_READ_BYTES", 1500)
    pack = await cp.build(project(repo))
    assert "CLAUDE.md" not in pack.files and pack.too_large == ["CLAUDE.md"]
    assert {"README.md", "src/app.py"} <= set(pack.files)


async def test_a_file_asked_for_that_is_too_large_is_said_so(repo, settings, repomix, monkeypatch):
    monkeypatch.setattr(cp, "MAX_FILE_BYTES", 1000)
    repo.commit({"data/large.csv": "1,2\n" * 1000, "data/small.csv": "1,2\n"})
    pack = await cp.build(project(repo), only=("data",))
    assert set(pack.files) == {"CLAUDE.md", "data/small.csv"}
    assert "Left out, as they are too large: data/large.csv." in pack.text
    assert "Too large to go in: data/large.csv" in cp.described(pack)
    assert not (await cp.build(project(repo))).too_large  # data is only named anyway


async def test_a_key_in_a_files_name_is_not_shown(repo, settings, repomix):
    key = "ghp_" + "a1B2" * 9
    repo.commit({f"src/{key}.py": "def kept():\n    pass\n", f"src/{key}.pem": "x\n"})
    pack = await cp.build(project(repo), only=("src",))
    assert f"src/{key}.py" in pack.files and "def kept():" in pack.text
    assert key not in pack.text and key not in cp.described(pack)
    assert f'path="src/{cp.REDACTED}.py"' in pack.text and f"{cp.REDACTED}.py" in tree_of(pack)
    assert f"in: src/{cp.REDACTED}.p" in pack.text


async def test_long_names_do_not_break_the_budget(repo, settings, repomix):
    folder = "/".join(["a&b" * 40] * 6)
    repo.commit({f"{folder}/{n}.py": f'KEY = "ghp_{"a1B2" * 9}"\n' + "x = 1\n" * 20 for n in range(60)})
    pack = await cp.build(project(repo), tokens=8000)
    assert pack.squeezed and pack.files
    assert pack.tokens <= 8000


def test_a_list_of_files_has_a_bounded_length():
    assert cp._named(["a", "b"]) == "a, b"
    assert cp._named([str(n) for n in range(40)]).endswith("29 and 10 more")
    assert cp._named(["x" * 900, "y" * 900, "z"]) == "x" * 900 + " and 2 more"
    assert len(cp._named(["x" * 4000])) == cp.NAMES_LENGTH + 1


async def add(client, repo, key, **more):
    res = await client.post("/api/projects", json={
        "name": key, "type": "infrastructure", "key": key, "stage": "active-development",
        "local_path": str(repo.folder), **more})
    assert res.status_code == 201, res.text


async def test_the_job_packs_the_projects_in_work(client, repo, settings, repomix, monkeypatch, tmp_path,
                                                  caplog):
    from src.scheduler import jobs
    await add(client, repo, "VLF")
    await add(client, repo, "IDE", stage="idea")
    await add(client, repo, "FAR", local_path="/nowhere")
    monkeypatch.setattr(cp, "installed", lambda: "1")
    assert await jobs.context_packs() is None
    assert sorted(path.name for path in (tmp_path / "packs").iterdir()) == ["VLF"]
    # One that fails doesn't stop the others, and the job says so
    await add(client, repo, "BAD", primary_branch="gone")
    await add(client, repo, "NEW")
    with pytest.raises(RuntimeError, match="not written: BAD for Claude$"):
        await jobs.context_packs()
    assert (tmp_path / "packs" / "NEW" / "for-claude.xml").exists()
    assert "no branch gone" in caplog.text


async def test_the_job_is_skipped_until_repomix_is_installed(client, repo, settings, monkeypatch, tmp_path):
    from src.scheduler import jobs
    await add(client, repo, "VLF")
    monkeypatch.setattr(cp, "REPOMIX", tmp_path / "none")
    assert await jobs.context_packs() == jobs.SKIPPED
    assert not (tmp_path / "packs").exists()


def test_the_job_is_registered():
    from src.scheduler.jobs import JOBS
    assert "context-packs" in [job.id for job in JOBS]


async def test_the_command(client, repo, settings, repomix, capsys):
    await add(client, repo, "VLF")

    async def run(*argv):  # in this event loop, which the database connections belong to
        return await cp._main(cp.arguments(list(argv)))
    assert await run("vlf") == 0
    said = capsys.readouterr().out
    assert "for Claude: about" in said and "3 files in full, 2 as an outline" in said
    assert await run("NOPE") == 1
    assert "there is no project NOPE" in capsys.readouterr().err
    assert await run("VLF", "--for", "grok") == 1
    assert "public repos" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        cp.arguments(["VLF", "--tokens", "5"])


# ── Repomix itself ────────────────────────────────────────────────

def test_another_version_of_repomix_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(cp, "REPOMIX", tmp_path)
    with pytest.raises(cp.NotInstalled, match="npm ci --ignore-scripts"):
        cp.installed()
    (tmp_path / "package.json").write_text('{"dependencies": {"repomix": "1.19.0"}}')
    inside = tmp_path / "node_modules" / "repomix"
    inside.mkdir(parents=True)
    (inside / "package.json").write_text('{"version": "1.20.0"}')
    with pytest.raises(cp.PackRefused, match="is 1.20.0, and APEX is set up for 1.19.0"):
        cp.installed()
    (inside / "package.json").write_text('{"version": "1.19.0"}')
    assert cp.installed() == "1.19.0"


def test_the_lock_file_has_the_pinned_version():
    lock = json.loads((cp.REPOMIX / "package-lock.json").read_text())
    pinned = json.loads((cp.REPOMIX / "package.json").read_text())["dependencies"]["repomix"]
    assert lock["packages"]["node_modules/repomix"]["version"] == pinned
    for name, package in lock["packages"].items():
        if name:  # all from npm itself, with a hash, and nothing that runs at install
            assert package["resolved"].startswith("https://registry.npmjs.org/"), name
            assert package["integrity"].startswith("sha512-") and "hasInstallScript" not in package, name


def program(file, says):
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(f"#!/bin/sh\n{says}\n")
    file.chmod(0o755)
    return str(file)


async def test_node_new_enough(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    old = program(tmp_path / "bin" / "node", "echo v20.11.1")
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    with pytest.raises(cp.PackRefused, match="only v20.11.1 was found"):
        await cp.find_node()
    versions = tmp_path / ".nvm" / "versions" / "node"
    program(versions / "v9.1.0" / "bin" / "node", "echo v9.1.0")
    program(versions / "v22.3.0" / "bin" / "node", "echo v22.3.0")
    newest = program(versions / "v24.1.0" / "bin" / "node", "echo v24.1.0")
    assert await cp.find_node() == newest
    program(tmp_path / "bin" / "node", "echo v22.0.0")
    assert await cp.find_node() == old  # the one on PATH, once it is new enough
    from src.config import get_settings
    monkeypatch.setattr(get_settings(), "scribe_node_bin", str(tmp_path / "missing"))
    with pytest.raises(cp.PackRefused, match="was not found"):
        await cp.find_node()


async def test_a_repomix_that_fails_or_hangs(tmp_path, monkeypatch):
    monkeypatch.setattr(cp, "installed", lambda: "1")
    node = program(tmp_path / "node", f"echo 'bad {GITHUB_KEY}' >&2; exit 3")

    async def found():
        return node
    monkeypatch.setattr(cp, "find_node", found)
    with pytest.raises(cp.PackRefused, match="exit status 3") as failed:
        await cp.run_repomix({"a.py": "x"})
    assert GITHUB_KEY not in str(failed.value)
    program(tmp_path / "node", "exit 0")  # says it went well, and wrote nothing
    with pytest.raises(cp.PackRefused, match="no usable answer"):
        await cp.run_repomix({"a.py": "x"})
    program(tmp_path / "node", f"echo $$ > {tmp_path}/pid; sleep 60")
    monkeypatch.setattr(cp, "REPOMIX_TIMEOUT_SECONDS", 0.5)
    with pytest.raises(cp.PackRefused, match="too long"):
        await cp.run_repomix({"a.py": "x"})
    with pytest.raises(ProcessLookupError):
        os.kill(int((tmp_path / "pid").read_text()), 0)


async def test_repomix_gets_none_of_apexs_environment(tmp_path, monkeypatch):
    monkeypatch.setattr(cp, "installed", lambda: "1")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "secret-value")
    node = program(tmp_path / "node", f"env > {tmp_path}/env; exit 1")

    async def found():
        return node
    monkeypatch.setattr(cp, "find_node", found)
    with pytest.raises(cp.PackRefused):
        await cp.run_repomix({"a.py": "x"})
    seen = (tmp_path / "env").read_text()
    assert "secret-value" not in seen and os.environ["HOME"] not in re.findall(r"^HOME=(.*)$", seen, re.M)


def _real():
    try:
        cp.installed()
        return True
    except cp.PackRefused:
        return False


real = pytest.mark.skipif(not _real(), reason="Repomix is not installed (infra/repomix)")


@real
async def test_the_real_repomix_makes_the_outlines(repo, settings):
    # Settings of the repo's own, which would run code or hide files, are not used
    repo.commit({"repomix.config.js": f"require('fs').writeFileSync('{repo.folder}/ran', '');\n"
                                      "module.exports = {ignore: {customPatterns: ['**']}};\n",
                 ".repomixignore": "**\n", ".gitignore": "src/\n", ".ignore": "**\n"})
    pack = await cp.build(project(repo))
    assert not (repo.folder / "ran").exists()
    level, text = pack.files["src/app.py"]
    assert level == "outline" and "def start(port)" in text and "getpid" not in text
    level, text = pack.files["src/[id]/page.tsx"]
    assert level == "outline" and "function Page()" in text and "inside" not in text
    assert pack.files["README.md"] == ("whole", FILES["README.md"])
    assert pack.left_out == []


@real
async def test_the_real_repomix_leaves_out_what_looks_secret(repo, settings, monkeypatch):
    # With APEX's own check out of the way, to see that the second one is there
    monkeypatch.setattr(cp, "clean", lambda text: (text, False))
    repo.commit({"src/keys.py": f'def key():\n    return "{GITHUB_KEY}"\n'})
    pack = await cp.build(project(repo))
    assert pack.left_out == ["src/keys.py"] and GITHUB_KEY not in pack.text
