"""Grok's list of repos and its lessons: storage, the grok-learn job, /api/grok and Austin's /grok.
The learning step uses the fake grok of test_grok_review: nothing reaches GitHub or xAI."""
import json
import re
from contextlib import asynccontextmanager

import httpx
import pytest

from src import grok_lessons as gl
from src import grok_repos
from src import grok_review as gr
from src.grok_rules import LessonRefProblem, lesson_ids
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
    # An operator changes the meaning
    first = (await gl.add_lesson(session, VLF, "Check that deleted_at != None before deleting.", "hunter", "me"))[0].id
    second, added = await gl.add_lesson(session, VLF, "Check that deleted_at == None before deleting.", "hunter", "me")
    assert added and first != second.id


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


async def test_decide_many(session):
    texts = [f"Look for problem number {n} in the loops." for n in range(4)]
    a, b, c, d = [(await gl.add_lesson(session, VLF, text, "fix", "t"))[0].id for text in texts]
    await gl.decide(session, c, "approved", "earlier")
    await gl.decide(session, d, "rejected", "earlier")
    first = (await session.get(gl.GrokLesson, c)).decided_at
    results = await gl.decide_many(session, [b, a, c, d, 999_999, a], "approved", "me")
    assert [(one.lesson_id, one.result, one.was) for one in results] == [
        (b, "approved", "proposed"), (a, "approved", "proposed"), (c, "already", "approved"),
        (d, "approved", "rejected"), (999_999, "missing", None)]
    assert all(one.row.status == "approved" for one in results if one.row is not None)
    kept = await session.get(gl.GrokLesson, c)
    assert (kept.decided_by, kept.decided_at) == ("earlier", first)  # left as it was
    assert sorted(await gl.approved_lessons(session, VLF)) == texts
    results = await gl.decide_many(session, [a, d], "rejected", "me")
    assert [one.result for one in results] == ["rejected", "rejected"]
    assert len(await gl.approved_lessons(session, VLF)) == 2
    with pytest.raises(gl.LessonProblem):
        await gl.decide_many(session, [a], "proposed", "me")
    with pytest.raises(gl.LessonProblem):
        await gl.decide_many(session, [], "approved", "me")
    with pytest.raises(gl.LessonProblem):
        await gl.decide_many(session, list(range(1, 102)), "approved", "me")


@pytest.mark.parametrize("words, ids", [
    (["L2", "L3", "L5"], [2, 3, 5]),
    (["L2,L3,", "l-4"], [2, 3, 4]),
    (["2", "3"], [2, 3]),
    (["L-12"], [12]),
    (["L2-L5"], [2, 3, 4, 5]),
    (["L5-2"], [2, 3, 4, 5]),
    (["L-2-L-4"], [2, 3, 4]),
    (["L2..L4"], [2, 3, 4]),
    (["L5", "to", "L7", "L6", "L1"], [5, 6, 7, 1]),
    (["L5", "-", "L6"], [5, 6]),
    (["L1-L100"], list(range(1, 101))),
    (["L2147483647"], [2_147_483_647]),
])
def test_lesson_numbers(words, ids):
    assert lesson_ids(words) == ids


@pytest.mark.parametrize("words, why", [
    ([], "Name a lesson"),
    (["L2", "x"], "'x' is not a lesson number"),
    (["L2", "to"], "'to' is not a lesson number"),
    (["L2-L5-L7"], "not a lesson number"),
    (["L12345678901"], "not a lesson number"),
    (["L2147483648"], "There is no lesson L2147483648"),
    (["L1-L101"], "At most 100 lessons at once: L1 to L101 is 101"),
    (["L1-L60", "L61-L120"], "At most 100 lessons at once"),
    (["L0"], "no lesson L0"),
])
def test_lesson_numbers_that_cannot_be_read(words, why):
    with pytest.raises(LessonRefProblem, match=re.escape(why)):
        lesson_ids(words)


def test_the_command_line_decides_several(monkeypatch, capsys):
    asked = {}

    async def decide_many(session, ids, status, by):
        asked.update(ids=ids, status=status, by=by)
        row = gl.GrokLesson(id=2, repo=None, text="Check two", kind="check", source="fix", status=status)
        return [gl.Decided(2, status, row, "proposed"), gl.Decided(3, "missing")]

    @asynccontextmanager
    async def session():
        yield None
    monkeypatch.setattr(gl, "decide_many", decide_many)
    monkeypatch.setattr(gr, "one_session", session)
    assert gl.main(["no", "L2", "L3"]) == 0
    assert asked == {"ids": [2, 3], "status": "rejected", "by": "cli"}
    out = capsys.readouterr()
    assert "L2 [rejected, fix] every repo: Check two" in out.out
    assert "There is no lesson L3." in out.err
    assert gl.main(["ok", "L1-L500"]) == 1
    assert "At most 100" in capsys.readouterr().err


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
    assert marks == {(5, "fix"): 1, (6, "coderabbit"): 2}  # #5 has no CodeRabbit review yet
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


async def test_a_fix_with_a_key_middle_is_not_sent(learning, db):
    middle = "QUJD" * 12
    learning.github(diff="diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1 @@\n"
                         "-while True:\n+for _ in range(3):\n"
                         "diff --git a/old/k.txt b/old/k.txt\ndeleted file mode 100644\n--- a/old/k.txt\n"
                         f"+++ /dev/null\n@@ -1 +0,0 @@\n-{middle}\n")
    learning.merged = [merged(5)]
    learning.grok_answers("NONE")
    await gl.learn()
    prompt = learning.calls[0]["prompt"]
    assert middle not in prompt and "old/k.txt" not in prompt and "range(3)" in prompt


async def test_merged_prs_are_picked_by_merge_date(monkeypatch):
    calls = []

    async def gh(*args):
        calls.append(args)
        return json.dumps([{**merged(5), "author": {"login": "Lazerhal"}, "isCrossRepository": False,
                            "mergedAt": gl._now().isoformat()},
                           {**merged(6), "author": {"login": "someone"}, "isCrossRepository": False,
                            "mergedAt": gl._now().isoformat()}])
    monkeypatch.setattr(gr, "gh", gh)
    assert [pr["number"] for pr in await gl._merged_prs(VLF)] == [5]
    since = (gl._now() - gl.timedelta(days=gl.LEARN_DAYS)).date().isoformat()
    assert calls[0][calls[0].index("--search") + 1] == f"merged:>={since}"


async def test_turned_down_and_waiting_lessons_are_shown_too(learning, session):
    no, _ = await gl.add_lesson(session, VLF, "Check that every loop logs its progress.", "fix", "grok-learn")
    no_id = no.id  # before the next commit expires it
    await gl.add_lesson(session, None, "Check that every file is closed.", "fix", "grok-learn")
    await gl.decide(session, no_id, "rejected", "me")
    learning.merged = [merged(5)]
    learning.grok_answers("NONE")
    await gl.learn()
    prompt = learning.calls[0]["prompt"]
    assert "- Check that every loop logs its progress." in prompt
    assert "- Check that every file is closed." in prompt and "turned down" in prompt


async def test_a_repo_that_could_not_be_read_is_reported_after_saving(learning, monkeypatch, db):
    learning.merged = [merged(5)]
    learning.grok_answers("LESSON: Check that every retry loop has a limit.")
    real = gl._merged_prs

    async def merged_prs(repo):
        if repo == "Lazerhal/apex-control":
            raise gr.ReviewError("gh failed")
        return await real(repo)
    monkeypatch.setattr(gl, "_merged_prs", merged_prs)
    await db.execute("insert into grok_repos (repo, project_key, about, added_by) values "
                     "('Lazerhal/apex-control', 'APX', 'x', 't') on conflict (repo) do update set enabled = true")
    with pytest.raises(gr.ReviewError, match="1 lessons proposed; then: Lazerhal/apex-control: gh failed"):
        await gl.learn()
    assert [row["text"] for row in await db.fetch("select text from grok_lessons where source = 'fix'")] == [
        "Check that every retry loop has a limit."]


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
    # Nothing marked: the fix is read again next time, and #5 has no reviews to compare yet
    assert await db.fetch("select kind from grok_learn_marks") == []
    learning.grok([INIT, {**RESULT, "result": "LESSON: Check the loop bound."}])
    assert len(await gl.learn()) == 1


async def test_coderabbit_needs_both_reviews(learning, db):
    learning.merged = [merged(7, "Add a page")]
    learning.reviews = {7: ("", ["A bug."])}
    assert await gl.learn() == [] and learning.calls == []
    # Not marked: looked at again next time, when both reviews may be there
    assert await db.fetch("select * from grok_learn_marks") == []
    learning.reviews = {7: ("### Grok review of a\n- x", ["A bug."])}
    learning.grok_answers("NONE")
    assert await gl.learn() == [] and len(learning.calls) == 1
    assert [(r["pr_number"], r["lessons"]) for r in await db.fetch("select * from grok_learn_marks")] == [(7, 0)]


async def test_one_learning_run_at_a_time(learning):
    from sqlalchemy import text
    async with gr.one_session() as other:
        assert await other.scalar(text(f"select pg_try_advisory_lock({gl.LEARN_LOCK})"))
        assert await gl.learn() == [] and learning.calls == []
        await other.execute(text(f"select pg_advisory_unlock({gl.LEARN_LOCK})"))
    learning.grok_answers("NONE")
    await gl.learn()
    assert learning.calls


async def test_the_lock_is_held_while_grok_works(learning, monkeypatch):
    """After the budget check, during the call to Grok, a second run still finds the lock taken."""
    from sqlalchemy import text
    seen = []
    real = gl._ask

    async def ask(prompt, project_key):
        async with gr.one_session() as other:
            seen.append(await other.scalar(text(f"select pg_try_advisory_lock({gl.LEARN_LOCK})")))
        assert await gl.learn() == []  # the second run does nothing
        return await real(prompt, project_key)
    monkeypatch.setattr(gl, "_ask", ask)
    learning.merged = [merged(5)]
    learning.grok_answers("NONE")
    await gl.learn()
    assert seen == [False]
    async with gr.one_session() as other:  # free again once the run ended
        assert await other.scalar(text(f"select pg_try_advisory_lock({gl.LEARN_LOCK})"))
        await other.execute(text(f"select pg_advisory_unlock({gl.LEARN_LOCK})"))


async def test_a_call_that_was_not_logged_still_counts(learning, monkeypatch):
    from src.config import get_settings
    settings = get_settings()
    monkeypatch.setattr(gl, "get_settings", lambda: settings.model_copy(update={"grok_lessons_per_day": 1}))
    monkeypatch.setattr("src.model_log.log_run", _not_logged)
    monkeypatch.setattr(gl, "_unlogged", {})
    learning.merged = [merged(5), merged(8)]
    learning.grok_answers("NONE")
    await gl.learn()
    await gl.learn()
    assert len(learning.calls) == 1


async def _not_logged(*args, **kwargs):
    return False


async def test_the_reviews_of_a_pr(monkeypatch):
    pages = {
        "issues/3/comments": [{"user": {"login": "Lazerhal"}, "body": "### Grok review of a\nold"},
                              {"user": {"login": "someone"}, "body": "### Grok review of b\nfake"},
                              {"user": {"login": "LazerhalDev"}, "body": "### Grok review of c\nnew"}],
        "pulls/3/comments": [{"user": {"login": "coderabbitai[bot]"}, "body": "Race here.", "path": "src/a.py"},
                             {"user": {"login": "coderabbitai[bot]"}, "body": "Quotes the value", "path": ".env"},
                             {"user": {"login": "coderabbitai[bot]"}, "path": "src/k.py",
                              "body": "-----BEGIN " + "RSA PRIVATE KEY-----"},
                             {"user": {"login": "Lazerhal"}, "body": "Fixed."}],
        "pulls/3/reviews": [{"user": {"login": "coderabbitai[bot]"}, "body": "Outside the diff: a leak."},
                            {"user": {"login": "Lazerhal"}, "body": ""}],
    }

    async def comments(repo, path):
        return pages[path]
    monkeypatch.setattr(gl, "_comments", comments)
    assert await gl._reviews_of(VLF, 3) == ("### Grok review of c\nnew",
                                            ["Race here.", "Outside the diff: a leak."])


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

    async with gr.one_session() as session:
        other = (await gl.add_lesson(session, VLF, "Look for files left open on error.", "fix",
                                     "grok-learn"))[0].id
    body = {"ids": [other, proposed.id, 999_999], "status": "approved"}
    assert (await anon.post("/api/grok/lessons/decide", headers=BOT, json=body)).status_code == 403
    res = await anon.post("/api/grok/lessons/decide", headers=OWNER_BOT, json=body)
    assert res.status_code == 200
    assert [(one["ref"], one["result"], one["was"]) for one in res.json()] == [
        (f"L{other}", "approved", "proposed"), (f"L{proposed.id}", "already", "approved"),
        ("L999999", "missing", None)]
    assert res.json()[0]["lesson"]["decided_by"] == "telegram" and res.json()[2]["lesson"] is None
    for bad in ({"ids": [], "status": "approved"}, {"ids": [1], "status": "proposed"},
                {"ids": [0], "status": "approved"}, {"ids": [2**31], "status": "approved"},
                {"ids": list(range(1, 102)), "status": "approved"}):
        assert (await anon.post("/api/grok/lessons/decide", headers=OWNER_BOT, json=bad)).status_code == 422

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
    assert await send(bot, "/grok ok L999999") == "No such lesson: L999999."
    reply = await send(bot, f"/grok ok L-{proposed.id}")
    assert reply == f"L{proposed.id} approved: Grok checks for it from the next review on.\nLook for unclosed files."
    assert "Lessons waiting for your OK: none." == await send(bot, "/grok lessons")

    async with gr.one_session() as session:
        a, b, c = [(await gl.add_lesson(session, VLF, f"Look for leak number {n} in handlers.", "fix",
                                        "grok-learn"))[0].id for n in range(3)]
    assert "Edited messages" in await send(bot, f"/grok ok L{a} L{b}", edited=True)
    reply = await send(bot, f"/grok ok L{a}, L{b} L{proposed.id} L999999")
    assert reply == (f"2 lessons approved: Grok checks for them from the next review on.\n"
                     f"L{a}: Look for leak number 0 in handlers.\nL{b}: Look for leak number 1 in handlers.\n"
                     f"Already approved, left as they were: L{proposed.id}.\nNo such lesson: L999999.")
    reply = await send(bot, f"/grok no L{min(a, c)}-L{max(a, c)}")
    assert reply.startswith("3 lessons rejected: they are not used.")
    assert f"L{a} (was approved): " in reply and f"L{c}: Look for leak number 2" in reply
    reply = await send(bot, "/grok ok L2 nope")
    assert reply.startswith("'nope' is not a lesson number") and "/grok ok L2-L9" in reply
    assert "At most 100 lessons" in await send(bot, "/grok ok L1-L1000")
    assert await send(bot, "/grok ok L2147483647") == "No such lesson: L2147483647."
    assert "Edited messages" in await send(bot, "/grok remove Lazerhal/voltforge", edited=True)
    assert await send(bot, "/grok remove Lazerhal/voltforge") == (
        "Grok no longer reviews Lazerhal/VoltForge. Its lessons are kept.")
    assert await send(bot, "/grok what") == bot.GROK_USAGE


async def test_a_lost_decision_says_sending_again_is_safe(bot, monkeypatch):  # noqa: F811
    class Down:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def request(self, *args, **kwargs):
            raise OSError("timed out")
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: Down())
    reply = await send(bot, "/grok ok L2 L3")
    assert reply == "Could not reach the APEX API." + bot.DECIDE_AGAIN and "/approvals" not in reply


def test_a_big_decision_lists_numbers_only(bot):  # noqa: F811
    results = [{"ref": f"L{n}", "result": "approved", "was": "rejected" if n == 3 else "proposed",
                "lesson": {"text": f"Check number {n} " + "x" * 300}} for n in range(1, 50)]
    text = bot.decided_text(results, "approved")
    assert text.startswith("49 lessons approved") and "L1, L2, L3 (was rejected), L4" in text
    assert "Check number" not in text and len(text) < 1_000
    few = bot.decided_text(results[:2], "approved")
    assert "L1: Check number 1" in few and "L2: Check number 2" in few


def test_austin_says_why_reviews_are_off(bot):  # noqa: F811
    state = {"repos": [], "reviews_today": 0, "reviews_per_day": 0, "auto_review": True, "learn": True,
             "lessons_per_day": 0, "lessons_approved": 0, "lessons_proposed": 0}
    text = bot.grok_state_text(state)
    assert "automatic reviews off (GROK_REVIEWS_PER_DAY=0)" in text
    assert "Learning off (GROK_LESSONS_PER_DAY=0)" in text


def test_austin_lists_every_lesson(bot):  # noqa: F811
    lessons = [{"ref": f"L{n}", "repo": None, "source": "hunter", "status": "approved", "kind": "check",
                "text": f"Check number {n}"} for n in range(30)]
    text = "\n".join(bot.lesson_lines(lessons, "Lessons"))
    assert "Check number 0" in text and "Check number 29" in text
