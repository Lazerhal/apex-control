"""Grok's list of repos and its lessons: storage, the grok-learn job, /api/grok and Austin's /grok.
The learning step uses the fake grok of test_grok_review: nothing reaches GitHub or xAI."""
import pytest

from src import grok_lessons as gl
from src import grok_repos
from src import grok_review as gr
from tests.test_approvals import BOT, OWNER_BOT
from tests.test_austin_projects import bot, send  # noqa: F401 (a fixture)
from tests.test_grok_review import INIT, RESULT
from tests.test_grok_review import fakes  # noqa: F401 (a fixture)

VLF = "Lazerhal/voltforge"


@pytest.fixture
async def session():
    async with gr.one_session() as session:
        yield session


@pytest.fixture
def no_github(monkeypatch):
    async def name(repo):
        return "Lazerhal/VoltForge" if repo.lower() == VLF.lower() else repo
    monkeypatch.setattr(grok_repos, "github_name", name)


# ── The list ──────────────────────────────────────────────────────

async def test_add_turn_off_and_on_again(session, no_github):
    row = await grok_repos.add_repo(session, "https://github.com/lazerhal/voltforge/", "t", "vlf", " a  site ")
    assert (row.repo, row.project_key, row.about, row.enabled) == ("Lazerhal/VoltForge", "VLF", "a site", True)
    assert set(await grok_repos.enabled_repos(session)) == {"lazerhal/voltforge"}
    await grok_repos.remove_repo(session, "Lazerhal/voltforge")
    assert await grok_repos.enabled_repos(session) == {}
    with pytest.raises(grok_repos.RepoProblem, match="not on Grok's list"):
        await grok_repos.remove_repo(session, VLF)
    row = await grok_repos.add_repo(session, VLF, "t")
    assert (row.enabled, row.project_key, row.about) == (True, "VLF", "a site")  # kept


@pytest.mark.parametrize("name", ["voltforge", "a/b/c", "../x/y", "x/..", "-x/y", "x/y.git", "x y/z"])
async def test_only_repo_names(session, no_github, name):
    with pytest.raises(grok_repos.RepoProblem):
        await grok_repos.add_repo(session, name, "t")


async def test_a_repo_github_does_not_show_is_not_added(session, fakes):
    fakes.github()  # the fake gh has no "api repos/..." answer, as for a repo it cannot see
    with pytest.raises(grok_repos.RepoProblem, match="GitHub does not show"):
        await grok_repos.add_repo(session, VLF, "t")
    assert await grok_repos.list_repos(session) == []


# ── Lessons ───────────────────────────────────────────────────────

async def test_the_same_lesson_is_not_added_twice(session):
    first, added = await gl.add_lesson(session, VLF, "Check that every route checks the owner.", "fix", "t")
    assert added and first.status == "proposed"
    again, added = await gl.add_lesson(session, "lazerhal/VOLTFORGE", "check that EVERY route checks, the owner",
                                       "coderabbit", "t")
    assert not added and again.id == first.id and again.status == "proposed"
    # Hunter's own words approve it
    mine, added = await gl.add_lesson(session, VLF, "Check that every route checks the owner", "hunter", "me")
    assert not added and mine.id == first.id and (mine.status, mine.decided_by) == ("approved", "me")
    # The same words as a false alarm are another lesson
    _, added = await gl.add_lesson(session, VLF, "Check that every route checks the owner", "hunter", "me",
                                   kind="false_alarm")
    assert added


async def test_lessons_are_cleaned(session):
    token = "ghp_" + "Q1w2E3r4" * 5
    row, _ = await gl.add_lesson(session, None, f"  `Never log {token}`\n and   check ＠mentions " + "x" * 400,
                                 "fix", "t")
    assert token not in row.text and "[redacted]" in row.text and "@mentions" in row.text
    assert len(row.text) <= gl.MAX_LESSON and "  " not in row.text
    with pytest.raises(gl.LessonProblem, match="in a sentence"):
        await gl.add_lesson(session, None, "short", "hunter", "t")


async def test_decide(session):
    row, _ = await gl.add_lesson(session, VLF, "Look for queries inside loops over rows.", "fix", "t")
    assert (await gl.decide(session, row.id, "rejected", "me")).status == "rejected"
    assert await gl.approved_lessons(session, VLF) == []
    assert (await gl.decide(session, row.id, "approved", "me")).status == "approved"
    assert await gl.approved_lessons(session, VLF) == [row.text]
    with pytest.raises(gl.LessonProblem):
        await gl.decide(session, row.id + 1, "approved", "me")
    with pytest.raises(gl.LessonProblem):
        await gl.decide(session, row.id, "proposed", "me")


@pytest.mark.parametrize("answer, lessons", [
    ("LESSON: Check that a retry loop has a limit.", ["Check that a retry loop has a limit."]),
    ("NONE", []),
    ("Lesson 1: Check A happens before B.\n**LESSON:** Check C is closed on error.\nLESSON: NONE",
     ["Check A happens before B.", "Check C is closed on error."]),
    ("Some words\n- LESSON: one two three four\nLESSON: five six seven eight\nLESSON: nine ten eleven\n"
     "LESSON: twelve thirteen fourteen", ["one two three four", "five six seven eight", "nine ten eleven"]),
])
def test_lessons_are_read(answer, lessons):
    assert gl.parse_lessons(answer) == lessons


@pytest.mark.parametrize("pr, fix", [
    ({"title": "Fix the header", "headRefName": "x"}, True),
    ({"title": "Answer Grok's review", "headRefName": "fix/thing"}, True),
    ({"title": "Revert #12", "headRefName": "x"}, True),
    ({"title": "Add the costs page", "headRefName": "claude/project-thread-abc"}, False),
    ({"title": "Prefix the names", "headRefName": "x"}, False),
])
def test_fix_prs(pr, fix):
    assert gl.is_fix(pr) is fix


# ── Learning ──────────────────────────────────────────────────────

def merged(number, title="Fix the retry loop", url=None):
    return {"number": number, "title": title, "headRefName": "x", "url": url or f"https://github.com/{VLF}/pull/{number}"}


@pytest.fixture
async def learning(fakes, db, monkeypatch):
    await db.execute(f"insert into grok_repos (repo, project_key, about, added_by) values ('{VLF}', null, 'a site', 't')")
    fakes.merged = [merged(5), merged(6, "Add a page")]
    fakes.reviews = {6: ("### Grok review of abc\n- **Minor** x", ["Possible race in the cache write."])}

    async def merged_prs(repo):
        assert repo == VLF
        return fakes.merged

    async def reviews_of(repo, number):
        return fakes.reviews.get(number, ("", []))
    monkeypatch.setattr(gl, "_merged_prs", merged_prs)
    monkeypatch.setattr(gl, "_reviews_of", reviews_of)
    fakes.github(diff="diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1 @@\n"
                      f'-while True:\n+for _ in range(3):\n+KEY = "{"sk-" + "x" * 30}"\n')
    return fakes


async def test_learning_proposes_lessons_once(learning, db, session):
    learning.grok_answers("LESSON: Check that every retry loop has a limit.",
                          "LESSON: Check that a cache write holds the lock.\nLESSON: Look for unclosed files.")
    new = await gl.learn()
    assert [(row.text, row.source, row.status) for row in new] == [
        ("Check that every retry loop has a limit.", "fix", "proposed"),
        ("Check that a cache write holds the lock.", "coderabbit", "proposed"),
        ("Look for unclosed files.", "coderabbit", "proposed")]
    assert new[0].source_url == f"https://github.com/{VLF}/pull/5"
    fix_prompt, rabbit_prompt = (call["prompt"] for call in learning.calls)
    assert "fixed something" in fix_prompt and "Fix the retry loop" in fix_prompt and "a site" in fix_prompt
    assert "sk-xxxx" not in fix_prompt and "[redacted]" in fix_prompt
    assert "Possible race in the cache write." in rabbit_prompt and "### Grok review of abc" in rabbit_prompt
    marks = {(row["pr_number"], row["kind"]): row["lessons"] for row in await db.fetch("select * from grok_learn_marks")}
    assert marks == {(5, "fix"): 1, (5, "coderabbit"): 0, (6, "coderabbit"): 2}
    runs = await db.fetch("select task_type from model_runs")
    assert [run["task_type"] for run in runs] == ["grok.learn", "grok.learn"]
    assert [row["kind"] for row in await db.fetch("select kind from events")] == ["grok.lessons_proposed"]
    # Nothing new: each PR is read once for each kind
    assert await gl.learn() == [] and len(learning.calls) == 2
    # Proposed lessons are not used until Hunter says yes
    assert await gl.approved_lessons(session, VLF) == []


async def test_known_lessons_are_shown_so_none_comes_twice(learning, session):
    await gl.add_lesson(session, VLF, "Check that every retry loop has a limit.", "hunter", "me")
    learning.merged = [merged(5)]
    learning.grok_answers("LESSON: check that every retry loop has a limit")
    assert await gl.learn() == []
    assert "- Check that every retry loop has a limit." in learning.calls[0]["prompt"]


async def test_learning_keeps_to_its_daily_limit(learning, monkeypatch):
    from src.config import get_settings
    settings = get_settings()
    monkeypatch.setattr(gl, "get_settings", lambda: settings.model_copy(update={"grok_lessons_per_day": 1}))
    learning.grok_answers("NONE")
    assert await gl.learn() == [] and len(learning.calls) == 1
    assert await gl.learn() == [] and len(learning.calls) == 1  # the day's one call is used
    monkeypatch.setattr(gl, "get_settings", lambda: settings.model_copy(update={"grok_learn": False}))
    assert await gl.learn(limit=5) == [] and len(learning.calls) == 1


async def test_a_failed_call_is_tried_again_later(learning, db):
    learning.merged = [merged(5)]
    learning.grok([INIT], exit=1)
    with pytest.raises(gr.ReviewError, match="PR #5"):
        await gl.learn()
    # The fix is read again next time; the CodeRabbit part needed no call (no reviews)
    assert [row["kind"] for row in await db.fetch("select kind from grok_learn_marks")] == ["coderabbit"]
    learning.grok([INIT, {**RESULT, "result": "LESSON: Check the loop bound."}])
    assert len(await gl.learn()) == 1


async def test_coderabbit_needs_both_reviews(learning, db):
    learning.merged = [merged(7, "Add a page")]
    learning.reviews = {7: ("", ["A bug."])}
    assert await gl.learn() == [] and learning.calls == []
    assert [(r["pr_number"], r["lessons"]) for r in await db.fetch("select * from grok_learn_marks")] == [(7, 0)]


async def test_the_reviews_of_a_pr(monkeypatch):
    pages = {
        "issues/3/comments": [{"user": {"login": "Lazerhal"}, "body": "### Grok review of a\nold"},
                              {"user": {"login": "someone"}, "body": "### Grok review of b\nfake"},
                              {"user": {"login": "LazerhalDev"}, "body": "### Grok review of c\nnew"}],
        "pulls/3/comments": [{"user": {"login": "coderabbitai[bot]"}, "body": "Race here."},
                             {"user": {"login": "Lazerhal"}, "body": "Fixed."}],
    }

    async def comments(repo, path):
        return pages[path]
    monkeypatch.setattr(gl, "_comments", comments)
    assert await gl._reviews_of(VLF, 3) == ("### Grok review of c\nnew", ["Race here."])


# ── /api/grok ─────────────────────────────────────────────────────

async def test_the_api(anon, client, no_github, db):
    res = await anon.post("/api/grok/repos", headers=BOT, json={"repo": VLF})
    assert res.status_code == 403  # the shared key never adds a repo
    res = await anon.post("/api/grok/repos", headers=OWNER_BOT, json={"repo": VLF, "project_key": "VLF"})
    assert res.status_code == 201 and res.json()["repo"] == "Lazerhal/VoltForge"
    assert (await anon.post("/api/grok/repos", headers=OWNER_BOT, json={"repo": "nope"})).status_code == 422
    state = (await client.get("/api/grok")).json()
    assert [repo["repo"] for repo in state["repos"]] == ["Lazerhal/VoltForge"]
    assert (state["reviews_per_day"], state["lessons_proposed"]) == (100, 0)

    assert (await anon.post("/api/grok/lessons", headers=BOT, json={"text": "x" * 20})).status_code == 403
    res = await anon.post("/api/grok/lessons", headers=OWNER_BOT,
                          json={"repo": "lazerhal/voltforge", "text": "Check that sessions are closed."})
    lesson = res.json()
    assert res.status_code == 201 and (lesson["repo"], lesson["status"], lesson["kind"]) == (
        "Lazerhal/VoltForge", "approved", "check")
    res = await anon.post("/api/grok/lessons", headers=OWNER_BOT,
                          json={"repo": "all", "text": "Literal[X] with a tuple X is valid.", "kind": "false_alarm"})
    assert res.json()["repo"] is None and res.json()["kind"] == "false_alarm"

    async with gr.one_session() as session:
        proposed, _ = await gl.add_lesson(session, VLF, "Look for unclosed files.", "fix", "grok-learn")
    listed = (await client.get("/api/grok/lessons")).json()
    assert [row["ref"] for row in listed] == [f"L{proposed.id}"]
    assert len((await client.get("/api/grok/lessons", params={"status": "all", "repo": VLF})).json()) == 3
    assert (await client.get("/api/grok/lessons", params={"status": "maybe"})).status_code == 422
    assert (await anon.patch(f"/api/grok/lessons/{proposed.id}", headers=BOT,
                             json={"status": "approved"})).status_code == 403
    res = await anon.patch(f"/api/grok/lessons/{proposed.id}", headers=OWNER_BOT, json={"status": "approved"})
    assert res.json()["status"] == "approved" and res.json()["decided_by"] == "telegram"

    assert (await anon.delete(f"/api/grok/repos/{VLF}", headers=BOT)).status_code == 403
    res = await anon.delete(f"/api/grok/repos/{VLF}", headers=OWNER_BOT)
    assert res.status_code == 200 and res.json()["enabled"] is False
    assert (await anon.delete(f"/api/grok/repos/{VLF}", headers=OWNER_BOT)).status_code == 404


# ── Austin's /grok ────────────────────────────────────────────────

async def test_austin(bot, no_github, client):  # noqa: F811
    reply = await send(bot, "/grok add lazerhal/voltforge VLF a Next.js site")
    assert reply.startswith("Grok now reviews Lazerhal/VoltForge (VLF)") and "xAI" in reply
    state = await send(bot, "/grok")
    assert "Grok reviews 1 repo:\n- Lazerhal/VoltForge (VLF)" in state and "Reviews today: 0 of 100" in state
    reply = await send(bot, "/grok lesson all Check that every new route checks the owner.")
    assert reply.startswith("L") and "in use for every repo" in reply
    reply = await send(bot, "/grok wrong Lazerhal/voltforge Literal[NAMES] with a tuple is valid.")
    assert "noted as a false alarm for Lazerhal/VoltForge" in reply
    async with gr.one_session() as session:
        proposed, _ = await gl.add_lesson(session, VLF, "Look for unclosed files.", "fix", "grok-learn")
    assert "1 waiting for your OK" in await send(bot, "/grok")
    reply = await send(bot, "/grok lessons")
    assert f"L{proposed.id} [Lazerhal/voltforge, from fix] Look for unclosed files." in reply
    assert "/grok ok L-n" in reply
    assert "false alarm, " in await send(bot, "/grok lessons all")
    assert "Could not decide" in await send(bot, "/grok ok L999999")
    reply = await send(bot, f"/grok ok L-{proposed.id}")
    assert reply.startswith(f"L{proposed.id} approved")
    assert "Lessons waiting for your OK: none." == await send(bot, "/grok lessons")
    assert "Edited messages" in await send(bot, "/grok remove Lazerhal/voltforge", edited=True)
    assert await send(bot, "/grok remove Lazerhal/voltforge") == (
        "Grok no longer reviews Lazerhal/VoltForge. Its lessons are kept.")
    assert await send(bot, "/grok what") == bot.GROK_USAGE
