"""The cross-project suggestions (src/reuse/suggest.py, match.py, wording.py): what one project has that
would help another, the findings made of it, and what becomes of them."""
import json
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from src import llm
from src.config import get_settings
from src.reuse import suggest
from src.reuse.check import Found, Memory, check_all
from src.reuse.match import Candidate, Closeness, Facts, Need, Size, Solved, _fixes, telling
from src.reuse.patterns import PATTERNS, asks_for
from src.reuse.suggest import MAX_EACH, MAX_OPEN, WITHDRAWN
from src.reuse.wording import ITS_WORDS, Writer
from src.scheduler.jobs import JOBS
from src.semantic.embedder import Embedder
from src.semantic.index import update_index
from tests.test_reuse_check import CHECKOUT, LOGIN, Repo
from tests.test_semantic import FakeModel

NOW = datetime(2026, 12, 31, 12, 40, tzinfo=timezone.utc)
SLUGS = {p.slug: p for p in PATTERNS}


# ── Making projects ───────────────────────────────────────────────

async def project(client, db, key, has=(), stage="active-development", looked=True, **extra):
    """A project, with the patterns the hourly check found in it."""
    res = await client.post("/api/projects", json={"name": f"{key.title()} app", "type": "saas", "key": key})
    assert res.status_code == 201, res.text
    if looked:
        memory = Memory(commit="a" * 40, day="2026-12-30", checked=NOW.date(), rules="x",
                        found={slug: Found([f"src/{slug}.py"]) for slug in has})
        await db.execute("update projects set metadata = metadata || $1 where key = $2",
                         json.dumps({"reuse": memory.stored()}), key)
    for name, value in {"stage": stage, **extra}.items():
        await db.execute(f"update projects set {name} = $1 where key = $2", value, key)
    return uuid.UUID(res.json()["id"])


async def entry(db, name, source, path, slug=None, **extra):
    values = {"id": SLUGS[slug].id if slug else uuid.uuid4(), "name": name, "type": "code",
              "description": f"What {name} does", "source_project_id": source, "repo_path": path,
              "tags": [], "used_by_projects": [], **extra}
    return await db.fetchval(
        f"insert into reusable_assets ({', '.join(values)}) values "
        f"({', '.join(f'${n}' for n in range(1, len(values) + 1))}) returning id", *values.values())


async def task(db, project_id, title, priority="high", type="feature", status="open", **extra):
    values = {"id": uuid.uuid4(), "project_id": project_id, "title": title, "priority": priority,
              "type": type, "status": status, **extra}
    return await db.fetchval(
        f"insert into tasks ({', '.join(values)}) values "
        f"({', '.join(f'${n}' for n in range(1, len(values) + 1))}) returning id", *values.values())


async def issue(db, project_id, text, severity="high", type="bug", **extra):
    values = {"id": uuid.uuid4(), "project_id": project_id, "description": text, "severity": severity,
              "type": type, "fix_status": "open", **extra}
    return await db.fetchval(
        f"insert into known_issues ({', '.join(values)}) values "
        f"({', '.join(f'${n}' for n in range(1, len(values) + 1))}) returning id", *values.values())


@pytest.fixture
async def two(client, db):
    """APX has sign-in; GGD hasn't, and wants it."""
    apx = await project(client, db, "APX", has=["auth", "logging"])
    ggd = await project(client, db, "GGD", has=["components"])
    await entry(db, "Sign-in and sessions", apx, "src/auth.py", "auth")
    await task(db, ggd, "Add a login page", apex_task_id="T-012")
    return apx, ggd


async def titles(save=False, **options):
    result = await suggest.suggest(save, now=NOW, **options)
    return [c.text(result.facts).title for c in result.choice.chosen]


async def shown(client):
    return (await client.get("/api/reuse")).json()["suggestions"]


# ── Which candidates there are ────────────────────────────────────

async def test_a_pattern_a_project_lacks_and_asks_for(client, db, two):
    assert await titles() == ["GGD could use APX's Sign-in and sessions"]
    assert await shown(client) == []  # only looked
    result = await suggest.suggest(save=True, now=NOW)
    assert result.counts["made"] == 1
    (made,) = await shown(client)
    assert made["project"]["key"] == "GGD" and made["severity"] == "medium" and made["status"] == "new"
    assert made["type"] == "reuse-suggestion" and made["estimated_effort"] is None
    assert '1 open item is about it, such as "Add a login page". APX has it already.' in made["rationale"]
    signals = made["supporting_signals"]
    assert signals[0] == "Where it lives: APX, src/auth.py"
    assert "GGD's main branch: none found, as of 2026-12-30" in signals
    assert "GGD, T-012, open, high: Add a login page" in signals
    assert signals[-1] == f"Source: oracle reuse entry {SLUGS['auth'].id}"
    assert "used by" in made["suggested_action"]
    event = await db.fetchrow("select * from events where kind = 'finding.created'")
    assert event["module"] == "oracle" and event["source"] == "reuse-suggestions"
    # The same facts: the same one, untouched
    again = await suggest.suggest(save=True, now=NOW)
    assert again.counts["unchanged"] == 1 and len(await shown(client)) == 1


@pytest.mark.parametrize("change", [
    "update tasks set status = 'done'",
    "update tasks set status = 'cancelled'",
    "update tasks set type = 'documentation'",
    "update tasks set title = 'Write the about page'",
    "update tasks set priority = 'low'",                          # too little to bring up
    "update projects set stage = 'parked' where key = 'GGD'",
    "update projects set stage = 'retired' where key = 'GGD'",
    "update projects set key = null where key = 'GGD'",
    "update projects set metadata = '{}' where key = 'GGD'",      # never looked at: nothing is known
    "update projects set deleted_at = now() where key = 'APX'",
    "update reusable_assets set used_by_projects = array(select id from projects where key = 'GGD')",
    "update reusable_assets set quality_score = 2",
    "update reusable_assets set source_project_id = (select id from projects where key = 'GGD')",
    "update reusable_assets set source_project_id = null, repo_path = null; "
    "update projects set metadata = metadata || '{\"reuse\": null}' where key = 'APX'",
    "delete from reusable_assets",
])
async def test_no_reason_no_suggestion(db, two, change):
    await db.execute(change)
    assert await titles() == []


async def test_the_best_version_stands_in_for_an_entry_without_one(client, db, two):
    apx, ggd = two
    # What the entry points to is gone, and two other projects have one: the live one goes first
    await project(client, db, "AAA", has=["auth"])
    dcl = await project(client, db, "DCL", has=["auth"], stage="live")
    memory = Memory(commit="a" * 40, day="2026-12-30", missing={str(SLUGS["auth"].id): "src/auth.py"})
    await db.execute("update projects set metadata = $1 where id = $2", json.dumps({"reuse": memory.stored()}), apx)
    assert await titles() == ["GGD could use DCL's Sign-in and sessions"]
    # One with an open problem about it is the last to go to
    await issue(db, dcl, "Login fails after an hour")
    assert "GGD could use AAA's Sign-in and sessions" in await titles()
    assert ggd


async def test_a_clean_version_goes_before_the_entrys_own_with_problems(client, db, two):
    apx, ggd = two
    await issue(db, apx, "Login fails after an hour")
    assert await titles() == ["GGD could use APX's Sign-in and sessions"]  # no other has one
    await project(client, db, "DCL", has=["auth"])
    assert sorted(await titles()) == [  # and the entry's own project hears of it too
        "DCL's Sign-in and sessions may be better than APX's", "GGD could use DCL's Sign-in and sessions"]
    # But its own entry isn't something it lacks, when the check finds none there
    memory = Memory(commit="a" * 40, day="2026-12-30", found={})
    await db.execute("update projects set metadata = $1 where id = $2", json.dumps({"reuse": memory.stored()}), apx)
    assert await titles() == ["GGD could use DCL's Sign-in and sessions"]
    # Also for one with problems in its own
    await db.execute("delete from tasks")
    memory = Memory(commit="a" * 40, day="2026-12-30", found={"auth": Found(["app/login.ts"])})
    await db.execute("update projects set metadata = $1 where id = $2", json.dumps({"reuse": memory.stored()}), ggd)
    await issue(db, ggd, "Login loops on Safari")
    assert "DCL's Sign-in and sessions may be better than GGD's" in await titles()


async def test_a_project_with_open_problems_in_its_own(client, db):
    apx = await project(client, db, "APX", has=["billing"])
    dcl = await project(client, db, "DCL", has=["billing"], stage="live")
    await entry(db, "Billing and subscriptions", None, None, "billing")
    await task(db, dcl, "Add a yearly subscription", priority="critical")  # work, and nothing wrong
    assert await titles() == []
    await issue(db, dcl, "Stripe webhook counted twice\nseen on Dec 3", apex_issue_id="KI-4")
    result = await suggest.suggest(now=NOW)
    (candidate,) = result.choice.chosen
    said = candidate.text(result.facts)
    assert candidate.kind == "worse" and candidate.source_id == apx
    assert said.title == "APX's Billing and subscriptions may be better than DCL's"
    assert "1 open problem about it" in said.why and "yearly" not in said.why
    assert "DCL's own: src/billing.py" in said.evidence
    assert "DCL, KI-4, open, high: Stripe webhook counted twice" in said.evidence
    # Not when the other one's isn't known to be better
    await issue(db, apx, "Checkout page is slow", severity="low")
    assert await titles() == []


async def test_what_a_project_does_calls_for_something(client, db):
    apx = await project(client, db, "APX", has=["logging", "analytics"])
    await project(client, db, "SHP", has=["auth", "billing"], stage="live", live_url="https://shop.example")
    await project(client, db, "NEW", has=["auth"], stage="planning")
    await entry(db, "Logging that keeps secrets out", apx, "src/log_safety.py", "logging")
    await entry(db, "Analytics and error tracking", apx, "src/analytics", "analytics")
    result = await suggest.suggest(now=NOW)
    found = {c.text(result.facts).title: c for c in result.choice.chosen}
    assert set(found) == {"SHP could use APX's Logging that keeps secrets out",
                          "SHP could use APX's Analytics and error tracking"}
    assert all(c.severity == "low" and c.kind == "implied" for c in found.values())
    why = found["SHP could use APX's Logging that keeps secrets out"].text(result.facts).why
    assert why.startswith("SHP signs people in and takes payments, so its log could hold keys")


async def test_what_hunter_put_in_the_registry_himself(client, db):
    apx = await project(client, db, "APX")
    ggd = await project(client, db, "GGD", looked=False)
    await entry(db, "Offsite backup script", apx, "scripts/backup.sh", tags=["backup", "restore"],
                quality_score=5)
    await task(db, ggd, "Backup")            # one tag is not enough to go by
    assert await titles() == []
    await task(db, ggd, "Test the restore of a backup")
    assert await titles() == ["GGD could use APX's Offsite backup script"]
    await db.execute("delete from tasks")
    await task(db, ggd, "We need an offsite backup script here", priority="medium")
    assert await titles() == ["GGD could use APX's Offsite backup script"]


async def test_an_entry_with_a_web_address(client, db):
    apx = await project(client, db, "APX")
    ggd = await project(client, db, "GGD")
    await entry(db, "Offsite backup script", apx, "https://gist.example/1", tags=["backup", "restore"])
    await task(db, ggd, "Test the restore of a backup")
    result = await suggest.suggest(now=NOW)
    said = result.choice.chosen[0].text(result.facts)
    assert said.evidence[0] == "Where it lives: APX, https://gist.example/1"
    assert said.action.startswith("Open https://gist.example/1 and take what fits.")
    await db.execute("update reusable_assets set source_project_id = null")
    assert await titles() == []


async def test_a_problem_another_project_solved(client, db):
    apx = await project(client, db, "APX")
    dcl = await project(client, db, "DCL")
    await issue(db, dcl, "Checkout button does nothing on iOS Safari")
    await task(db, apx, "Fix the checkout button on iOS Safari", status="done", apex_task_id="T-3",
               completed_at=NOW - timedelta(days=9))
    await task(db, dcl, "Checkout button is broken on iOS Safari", status="done",  # its own is no news
               completed_at=NOW - timedelta(days=1))
    await task(db, apx, "Checkout button colours", status="done", completed_at=NOW - timedelta(days=1))
    result = await suggest.suggest(now=NOW)
    (candidate,) = result.choice.chosen
    said = candidate.text(result.facts)
    assert said.title == 'APX finished something like DCL\'s "Checkout button does nothing on iOS Safari"'
    assert said.evidence[0] == "Where it lives: APX, T-3" and "done on 2026-12-22" in said.why
    # A merged change says where the code is, so it goes first
    await db.execute(
        "insert into events (id, kind, source, module, project_id, status, payload) values "
        "(gen_random_uuid(), 'change.summarized', 'scribe', 'scribe', $1, 'ok', $2)", apx, json.dumps({
            "commit": "abcdef1234567", "number": 41, "title": "Checkout button works on iOS Safari",
            "merged_at": "2026-12-20T10:00:00Z", "files": 2, "files_read": 2, "added": 40, "deleted": 3,
            "headline": "x", "points": [], "model": None}))
    result = await suggest.suggest(now=NOW)
    said = result.choice.chosen[0].text(result.facts)
    assert said.evidence[0] == "Where it lives: APX, #41, commit abcdef1"
    assert said.evidence[-1] == "Work: a few hours at a guess, about 40 lines in 2 files"
    # Old work isn't looked at
    await db.execute("delete from events")
    await db.execute("update tasks set completed_at = $1", NOW - timedelta(days=400))
    assert await titles() == []


async def test_only_findings_about_the_project_itself_count(client, db, two):
    _, ggd = two
    await db.execute("delete from tasks")
    for type_, ref in (("reuse-suggestion", "oracle reuse x"), ("doc-fix", "scribe docs 1"),
                       ("bug-fix", "ledger x"), ("bug-fix", "sentry shop/1")):
        assert await titles() == []
        await db.execute(
            "insert into recommendations (id, project_id, type, severity, title, rationale, status, "
            "supporting_signals) values (gen_random_uuid(), $1, $2, 'high', 'Login crashes', 'x', 'new', $3)",
            ggd, type_, [f"Source: {ref}"])
    assert "GGD could use APX's Sign-in and sessions" in await titles()
    # One that has gone quiet isn't open any more, though Hunter hasn't closed it
    await db.execute("update recommendations set supporting_signals = "
                     "array_prepend('Quiet at the last read (2026-12-30 10:00 UTC)', supporting_signals)")
    assert await titles() == []


# ── Work ──────────────────────────────────────────────────────────

async def test_how_much_work_comes_from_the_checkouts(client, db, two, tmp_path):
    apx, ggd = two
    home, other = Repo(tmp_path / "home"), Repo(tmp_path / "other")
    home.commit({"src/auth/jwt.py": "x = 1  # sign in\n" * 400, "tests/test_auth.py": "y = 2\n" * 9000,
                 "src/auth/shot.png": "x" * 90_000, "src/auth/package-lock.json": "{}" * 90_000})
    other.commit({"app/index.ts": "export const a = 1;\n" * 50, "app/tool.py": "a = 1\n"})
    for key, repo in (("APX", home), ("GGD", other)):
        await db.execute("update projects set local_path = $1 where key = $2", str(repo.folder), key)
    await db.execute("update reusable_assets set repo_path = 'src/auth'")
    result = await suggest.suggest(now=NOW)
    (candidate,) = result.choice.chosen
    # 6,800 bytes, so about 170 lines: a few hours, but in the other project's language
    assert candidate.effort == "medium"
    said = candidate.text(result.facts)
    assert said.evidence[-1] == (
        "Work: about a day at a guess, about 170 lines of Python in 1 file; GGD is mostly JavaScript or "
        "TypeScript, so it is to be written again")
    assert "as an example to go by" in said.action
    # A path that isn't on the main branch, or a repo that can't be read, only leaves it unknown
    await db.execute("update reusable_assets set repo_path = 'src/gone.py'")
    assert (await suggest.suggest(now=NOW)).choice.chosen[0].effort is None
    await db.execute("update projects set primary_branch = 'trunk'")
    assert (await suggest.suggest(now=NOW)).choice.chosen[0].effort is None


@pytest.mark.parametrize("lines, other, effort", [
    (1, False, "small"), (300, False, "small"), (301, False, "medium"), (1500, False, "medium"),
    (1501, False, "large"), (300, True, "medium"), (1501, True, "large")])
def test_effort(lines, other, effort):
    candidate = Candidate("lacks", "x", uuid.uuid4(), uuid.uuid4(), 1, size=Size(1, lines, "Python"),
                          target_language="GO" if other else "Python")
    assert candidate.effort == effort
    assert replace(candidate, size=None).effort is None


async def test_with_a_real_check_before_it(client, db, tmp_path):
    """The registry as the hourly job fills it, and then the suggestions."""
    apx, shop = Repo(tmp_path / "apx"), Repo(tmp_path / "shop")
    apx.commit({"src/auth.py": LOGIN, "src/log_safety.py": "import logging\nlogging.Filter\nredact\n"})
    shop.commit({"server/pay.js": CHECKOUT})
    for key, repo in (("APX", apx), ("SHP", shop)):
        await project(client, db, key, looked=False, local_path=str(repo.folder))
    await task(db, await db.fetchval("select id from projects where key = 'SHP'"), "Let people sign in")
    await check_all(save=True)
    assert await titles() == ["SHP could use APX's Sign-in and sessions",
                              "SHP could use APX's Logging that keeps secrets out"]


# ── What becomes of a suggestion ──────────────────────────────────

async def mark(client, finding, status):
    res = await client.patch(f"/api/findings/{finding['id']}", json={"status": status})
    assert res.status_code == 200, res.text


@pytest.mark.parametrize("status", ["rejected", "done"])
async def test_an_answer_is_for_good(client, db, two, status):
    _, ggd = two
    await titles(save=True)
    await mark(client, (await shown(client))[0], status)
    # Also when there is more reason for it, or another project has it too
    await task(db, ggd, "Login with Google", priority="critical")
    await project(client, db, "DCL", has=["auth"], stage="live")
    result = await suggest.suggest(save=True, now=NOW)
    assert result.choice.chosen == [] and len(result.choice.answered) == 1
    assert await shown(client) == []
    assert await db.fetchval("select count(*) from recommendations") == 1
    # Unless Hunter opens it again himself
    row = await db.fetchrow("select id from recommendations")
    await mark(client, {"id": str(row["id"])}, "new")
    assert await titles(save=True) == ["GGD could use APX's Sign-in and sessions"]


async def test_one_that_is_no_longer_so_is_withdrawn_and_can_come_back(client, db, two):
    await titles(save=True)
    await db.execute("update tasks set status = 'done'")
    await titles(save=True)
    assert await shown(client) == []
    row = await db.fetchrow("select * from recommendations")
    assert row["status"] == "done" and row["supporting_signals"][0].startswith(WITHDRAWN)
    await titles(save=True)  # once is enough
    assert await db.fetchval("select supporting_signals from recommendations") == row["supporting_signals"]
    await db.execute("update tasks set status = 'open'")
    await titles(save=True)
    (back,) = await shown(client)
    assert back["id"] == str(row["id"]) and back["status"] == "new" and back["reviewed_at"] is None
    assert not any(s.startswith(WITHDRAWN) for s in back["supporting_signals"])


async def test_done_by_hunter_after_he_opened_a_withdrawn_one_is_for_good(client, db, two):
    await titles(save=True)
    await db.execute("update tasks set status = 'done'")
    await titles(save=True)
    (row,) = (await client.get("/api/findings?include_closed=true")).json()
    for status in ("new", "accepted", "done"):
        await mark(client, row, status)
    await db.execute("update tasks set status = 'open'")
    result = await suggest.suggest(save=True, now=NOW)
    assert result.choice.chosen == [] and len(result.choice.answered) == 1
    assert await shown(client) == []


async def test_one_hunter_took_on_stays_his(client, db, two):
    await titles(save=True)
    (made,) = await shown(client)
    await mark(client, made, "accepted")
    await titles(save=True)
    assert (await shown(client))[0]["status"] == "accepted"
    await db.execute("update tasks set status = 'done'")
    for _ in range(2):
        await titles(save=True)
        (kept,) = await shown(client)
        assert kept["status"] == "accepted" and kept["severity"] == "low"
        assert len(kept["supporting_signals"]) == len(made["supporting_signals"]) + 1


async def test_at_most_a_few_wait_for_an_answer(client, db):
    apx = await project(client, db, "APX", has=["auth", "billing", "telegram"])
    for slug in ("auth", "billing", "telegram"):
        await entry(db, SLUGS[slug].name, apx, f"src/{slug}.py", slug)
    for n, key in enumerate(("AAA", "BBB", "CCC", "DDD")):
        made = await project(client, db, key)
        await task(db, made, "Add a login page", priority="critical")
        await task(db, made, "Add a paywall", priority="high")
        await task(db, made, "Add a Telegram bot", priority="medium")
    result = await suggest.suggest(save=True, now=NOW)
    found = await shown(client)
    assert len(found) == MAX_OPEN and len(result.choice.waiting) == 12 - MAX_OPEN
    each = [f["project"]["key"] for f in found]
    assert max(each.count(key) for key in each) <= MAX_EACH
    # The strongest first: everyone's login page
    assert sum("Sign-in" in f["title"] for f in found) == 4
    # What there is stays, also when something stronger comes: nothing moves under Hunter's eyes
    await db.execute("update tasks set priority = 'critical'")
    await titles(save=True)
    assert {f["id"] for f in await shown(client)} == {f["id"] for f in found}
    # An answer makes room for the next
    await mark(client, found[0], "rejected")
    await mark(client, found[1], "accepted")
    await titles(save=True)
    now = await shown(client)
    assert len(now) == MAX_OPEN + 1  # the accepted one doesn't wait any more
    assert found[0]["id"] not in {f["id"] for f in now}


async def test_one_need_gets_one_suggestion(client, db, two):
    apx, ggd = two
    await db.execute("update tasks set type = 'bug', title = 'Login form loses the password on Safari'")
    await task(db, apx, "Login form lost the password on Safari", status="done", completed_at=NOW)
    result = await suggest.suggest(now=NOW)
    assert len(result.choice.chosen) == 1 and result.choice.waiting == []


async def test_an_answer_given_while_it_ran_wins(client, db, two, monkeypatch):
    await titles(save=True)
    (made,) = await shown(client)
    await db.execute("update tasks set title = 'Add a login page for editors'")

    class Slow:
        async def sentence(self, candidate, facts):
            await mark(client, made, "rejected")
            return None
    await suggest.suggest(save=True, writer=Slow(), now=NOW)
    row = await db.fetchrow("select * from recommendations")
    assert row["status"] == "rejected" and "editors" not in row["rationale"]


async def test_what_is_saved_is_what_is_open_after_the_model_wrote(client, db, two):
    _, ggd = two
    await task(db, ggd, "Password reset mails", priority="medium")

    class Slow:
        async def sentence(self, candidate, facts):
            await db.execute("update tasks set status = 'done' where title = 'Add a login page'")
            await task(db, ggd, "Ask for 2FA")
            return "Words. " + ITS_WORDS
    await suggest.suggest(save=True, writer=Slow(), now=NOW)
    (made,) = await shown(client)
    text = made["rationale"] + " ".join(made["supporting_signals"])
    assert "Password reset mails" in text and "Add a login page" not in text
    assert ITS_WORDS not in text  # they were about what was open then


@pytest.mark.parametrize("change", [
    "update tasks set status = 'done'",
    "update reusable_assets set used_by_projects = array(select project_id from tasks)",
    "update projects set stage = 'parked' where key = 'GGD'",
    "update projects set deleted_at = now() where key = 'APX'",
])
async def test_what_changed_while_it_ran_gets_no_suggestion(client, db, two, change):
    class Slow:
        async def sentence(self, candidate, facts):
            await db.execute(change)
            return None
    await suggest.suggest(save=True, writer=Slow(), now=NOW)
    assert await shown(client) == []


async def test_what_another_run_made_meanwhile_counts_and_stays(client, db, two, monkeypatch):
    apx, _ = two
    monkeypatch.setattr(suggest, "MAX_OPEN", 1)
    dcl = await project(client, db, "DCL")

    class Slow:
        async def sentence(self, candidate, facts):
            # The other run finds something for DCL, while GGD's is still being worded
            await db.execute("update tasks set project_id = $1", dcl)
            await suggest.suggest(save=True, now=NOW)
            await task(db, facts.needs[0].project_id, "Add a login page")
            return None
    result = await suggest.suggest(save=True, writer=Slow(), now=NOW)
    (made,) = await shown(client)
    assert made["project"]["key"] == "DCL" and result.choice.over == [] and len(result.choice.waiting) == 1


async def test_one_whose_reason_came_back_while_it_ran_stays(client, db, two):
    await titles(save=True)
    dcl = await project(client, db, "DCL")
    await db.execute("update tasks set status = 'done'")
    await task(db, dcl, "Sign in with Google")

    class Slow:
        async def sentence(self, candidate, facts):
            await db.execute("update tasks set status = 'open'")
            return None
    await suggest.suggest(save=True, writer=Slow(), now=NOW)
    assert {f["project"]["key"] for f in await shown(client)} == {"GGD", "DCL"}


async def test_a_size_is_of_what_was_measured(client, db, two, monkeypatch):
    apx, _ = two
    await project(client, db, "DCL", has=["auth"])

    async def measured(found, facts):
        sizes = {"APX": Size(1, 100, "Python"), "DCL": None}
        return [replace(c, size=sizes[facts.projects[c.source_id].key]) for c in found]
    monkeypatch.setattr(suggest, "measured", measured)

    class Slow:
        async def sentence(self, candidate, facts):
            if facts.projects[candidate.source_id].key == "APX":
                await issue(db, apx, "Login fails after an hour")
            return None
    await suggest.suggest(save=True, writer=Slow(), now=NOW)
    (made,) = await shown(client)
    assert made["title"] == "GGD could use DCL's Sign-in and sessions"
    assert made["estimated_effort"] is None and not any("100 lines" in s for s in made["supporting_signals"])


async def test_the_models_words_go_with_the_items_they_were_about(client, db, two):
    """Also when the plain facts read the same: one item closed, and another one came."""
    _, ggd = two
    second = await task(db, ggd, "Password reset mails", priority="medium")

    class Says:
        asked = 0

        async def sentence(self, candidate, facts):
            self.asked += 1
            return f"Look{'!' * self.asked} {ITS_WORDS}"
    writer = Says()
    for change, look in ((None, 1), (None, 1), ("update tasks set status = 'done' where id = $1", 2)):
        if change:
            await db.execute(change, second)
            await task(db, ggd, "Ask for 2FA", priority="medium")
        await suggest.suggest(save=True, writer=writer, now=NOW)
        (made,) = await shown(client)
        assert made["rationale"].startswith(f"Look{'!' * look} ")
        assert '2 open items are about it, such as "Add a login page"' in made["rationale"]


# ── Semantic search ───────────────────────────────────────────────

@pytest.fixture
def embedder():
    return Embedder(llm.EmbeddingModel("embed", "sk-key", httpx.MockTransport(FakeModel()),
                                   gpu_stop_on_hold=True))


async def test_what_is_close_in_meaning_counts_too(client, db, two, embedder, monkeypatch):
    # The stand-in for the model counts words, so the title has the entry's words, and none of the
    # pattern's own
    await db.execute("update tasks set title = 'Members sessions'")
    await db.execute("update reusable_assets set name = 'Members sessions', description = 'Members', "
                     "type = 'members'")
    assert await titles() == []
    await update_index(embedder)
    result = await suggest.suggest(save=True, now=NOW)
    assert result.facts.closeness.searched
    (made,) = await shown(client)
    assert made["severity"] == "low"  # never more on meaning alone
    assert any("(close in meaning, 0." in s for s in made["supporting_signals"])
    # Search is off for a while: this one can't be judged, so it stays
    monkeypatch.setattr(get_settings(), "semantic_search", False)
    result = await suggest.suggest(save=True, now=NOW)
    assert not result.facts.closeness.searched
    assert [f["supporting_signals"] for f in await shown(client)] == [made["supporting_signals"]]
    # But only for as long as its reason: a task that is done, or a project that has it now, ends it
    for undone, change in (
            ("update tasks set status = 'open'", "update tasks set status = 'done'"),
            ("update reusable_assets set used_by_projects = '{}'",
             "update reusable_assets set used_by_projects = array(select project_id from tasks)")):
        await db.execute(change)
        await titles(save=True)
        assert await shown(client) == []
        await db.execute(undone)
        await db.execute("update recommendations set status = 'new'")
        await titles(save=True)
        assert len(await shown(client)) == 1
    monkeypatch.setattr(get_settings(), "semantic_search", True)
    # Changed since it was indexed: nothing can be said of the new text, so the old answer holds while
    # the title is the same
    await db.execute("update tasks set description = 'Opening hours'")
    await titles(save=True)
    assert len(await shown(client)) == 1
    await db.execute("update tasks set title = 'Opening hours'")
    await titles(save=True)
    assert await shown(client) == []
    await update_index(embedder)
    await db.execute("update tasks set title = 'Members sessions', description = null")
    assert await titles() == []  # not by the new words either, before they are indexed
    await update_index(embedder)
    assert len(await titles(save=True)) == 1
    # Closed since it was indexed: what the index still has doesn't count
    await db.execute("update tasks set status = 'done'")
    await titles(save=True)
    assert await shown(client) == []


async def test_close_to_two_entries_is_close_to_none(client, db, two, embedder):
    apx, _ = two
    await db.execute("update tasks set title = 'Members sessions'")
    await db.execute("update reusable_assets set name = 'Members sessions', description = 'Members'")
    await entry(db, "Members", apx, "src/other.py", description="sessions of Members")
    await update_index(embedder)
    assert await titles() == []


async def test_almost_as_close_to_another_entry_counts_against_it(client, db, two, monkeypatch):
    """Also when that other one is just not close enough itself."""
    apx, ggd = two
    other = await entry(db, "Billing", apx, "src/billing.py", "billing")
    await db.execute("update tasks set title = 'Members area'")
    need = await db.fetchval("select id from tasks")
    for second, count in ((0.549, 0), (0.525, 1)):
        async def closeness(db, assets, needs, finished, second=second):
            return Closeness(to_asset={(SLUGS["auth"].id, "task", need): 0.56, (other, "task", need): second})
        monkeypatch.setattr(suggest, "_closeness", closeness)
        assert len(await titles()) == count
    assert ggd


async def test_closed_items_do_not_crowd_out_the_open_one(client, db, two, embedder):
    _, ggd = two
    await db.execute("update tasks set title = 'Members sessions list'")
    await db.execute("update reusable_assets set name = 'Members sessions', description = 'Members'")
    for _ in range(60):
        await task(db, ggd, "Members sessions", status="done", completed_at=NOW)
    await update_index(embedder)
    assert await titles() == ["GGD could use APX's Members sessions"]


async def test_a_problem_solved_in_other_words(client, db, embedder):
    apx, dcl = await project(client, db, "APX"), await project(client, db, "DCL")
    await issue(db, dcl, "Paper jams printer")
    await issue(db, apx, "Printer paper jams", fix_status="resolved", resolved_at=NOW)
    assert await titles() == ["APX finished something like DCL's \"Paper jams printer\""]  # three words
    await db.execute("update known_issues set description = 'Printer jams' where fix_status = 'open'")
    assert await titles() == []
    await update_index(embedder)
    assert await titles(save=True) == ["APX finished something like DCL's \"Printer jams\""]
    # The finished one changed since it was indexed: nothing can be said, so the suggestion stays. And
    # nothing else is suggested for the same problem
    await db.execute("update known_issues set workaround = 'Open the lid' where fix_status = 'resolved'")
    await entry(db, "Printer jams", apx, "src/printer.py")
    result = await suggest.suggest(save=True, now=NOW)
    assert len(result.choice.chosen) == 1 and result.choice.over == []
    assert [f["title"] for f in await shown(client)] == ["APX finished something like DCL's \"Printer jams\""]


async def test_the_closest_in_meaning_is_the_one(client, db):
    ids = [uuid.uuid4() for _ in range(5)]
    need = Need("issue", ids[0], ids[1], "Printer jams", "high", "KI-1", True)
    done = [Solved("task", i, ids[2], title, "T", NOW - timedelta(days=n))
            for n, (i, title) in enumerate(((ids[3], "Newer one"), (ids[4], "Closer one")))]
    facts = Facts({}, [], [need], done, {}, {}, Closeness(to_problem={
        ("issue", ids[0], "task", ids[3]): 0.76, ("issue", ids[0], "task", ids[4]): 0.9}))
    (found,) = _fixes(facts, {ids[1]: None})
    assert found.solved.title == "Closer one"


# ── The model's words ─────────────────────────────────────────────

class Model:
    def __init__(self, *answers):
        self.answers, self.questions = list(answers), []

    async def complete(self, system, user, *, task_type, sensitive, project_id=None):
        assert sensitive and task_type == "oracle.reuse_wording"
        self.questions.append(user)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


GOOD = "APX already signs people in, which is what GGD needs for its login page."


async def test_the_model_says_why_above_the_facts(client, db, two):
    model = Model(f"**{GOOD}**")
    result = await suggest.suggest(save=True, writer=Writer(model), now=NOW)
    assert result.worded == 1
    (made,) = await shown(client)
    first, plain = made["rationale"].split("\n\n")
    assert first == f"{GOOD} {ITS_WORDS}" and plain.startswith("GGD has none of it on its main branch")
    assert "Add a login page" in model.questions[0] and "What Sign-in and sessions does" in model.questions[0]
    # The same facts: it isn't asked again. Other ones: it is
    await suggest.suggest(save=True, writer=Writer(model), now=NOW)
    assert (await shown(client))[0]["rationale"] == made["rationale"]
    model.answers = [llm.ProviderError("no answer")]
    await db.execute("update tasks set title = 'Add a login screen'")
    await suggest.suggest(save=True, writer=Writer(model), now=NOW)
    assert "Add a login screen" in (text := (await shown(client))[0]["rationale"]) and ITS_WORDS not in text


async def test_the_models_words_go_when_what_they_name_has_moved(client, db, two):
    writer = Writer(Model(f"See src/auth.py in APX. {GOOD}", GOOD))
    for path, words in (("src/auth.py", "See src/auth.py"), ("src/auth.py", "See src/auth.py"),
                        ("src/sign_in.py", GOOD)):
        await db.execute("update reusable_assets set repo_path = $1", path)
        await suggest.suggest(save=True, writer=writer, now=NOW)
        (made,) = await shown(client)
        assert made["rationale"].startswith(words)


@pytest.mark.parametrize("answer", [
    "GGD can copy login_required() from APX.",          # a name that isn't in the facts
    "APX has it, and 14 pages of GGD need it.",
    "Three pages of GGD need it.",
    "Eleven pages of GGD need it.",
    "XYZ signs people in already, so GGD can too.",     # no project at all
    "See https://example.com for how APX does it.",
    "DCL could use it too, just like GGD.",             # another project
    "x" * 400,
])
async def test_what_is_not_in_the_facts_is_left_out(client, db, two, answer):
    await project(client, db, "DCL")
    result = await suggest.suggest(save=True, writer=Writer(Model(answer)), now=NOW)
    assert result.worded == 0
    assert (await shown(client))[0]["rationale"].startswith("GGD has none of it on its main branch")


async def test_a_model_that_is_down_is_asked_once(client, db):
    apx = await project(client, db, "APX", has=["auth"])
    await entry(db, "Sign-in", apx, "src/auth.py", "auth")
    for key in ("AAA", "BBB"):
        await task(db, await project(client, db, key), "Add a login page")
    model = Model(llm.ProviderError("no answer"))
    result = await suggest.suggest(save=True, writer=Writer(model), now=NOW)
    assert result.counts["made"] == 2 and len(model.questions) == 1


async def test_no_wording_after_its_time(client, db, two):
    writer = Writer(model := Model())
    assert writer.until is None  # reading the facts doesn't count
    writer.until = 1e-9
    result = await suggest.suggest(save=True, writer=writer, now=NOW)
    assert result.counts["made"] == 1 and model.questions == []


def test_only_the_model_on_this_pc_is_asked():
    writer = Writer.local()
    assert writer.model.spec.on_this_pc and writer.model.gpu_stop_on_hold


# ── The words, the job and the command ────────────────────────────

@pytest.mark.parametrize("slug, title, about", [
    ("auth", "Add a login page", True), ("auth", "SignIn button is broken", True),
    ("auth", "Author pages", False), ("auth", "Restart the Claude session", False),
    ("auth", "Enable 2FA for admins", True), ("auth", "Logging in fails on Safari", True),
    ("auth", "Add logging in the worker", False), ("logging", "Add logging in the worker", True),
    ("logging", "Logging in fails on Safari", False), ("logging", "Logging in", False),
    ("billing", "Checkout fails", True), ("billing", "Check the outline", False),
    ("billing", "Check out the new layout", False), ("billing", "CheckOut page is slow", True),
    ("billing", "GitHub checkout step fails in CI", False),
    ("billing", "Checkout directory is wrong", False), ("billing", "Checkout folders pile up", False),
    ("billing", "Refresh the local checkout", False), ("billing", "Checkout step fails", False),
    ("billing", "Stripe checkout breaks on phones", True), ("billing", "Newsletter subscriptions bounce", False),
    ("auth", "Add structured logging in production", False),
    ("logging", "Add structured logging in production", True),
    ("auth", "Users can't log in", True), ("auth", "LogIn button does nothing", True),
    ("auth", "Errors in the log in production", False), ("auth", "Newsletter sign-up form", False),
    ("auth", "Login fails after an hour", True), ("auth", "Sign up with Google", True),
    ("analytics", "Find a plausible cause", False), ("analytics", "Send goals to Plausible", True),
    ("prompts", "Add llms.txt", False), ("deploy", "Page is blank after deploy", False),
    ("deploy", "Page is blank after the deployment", False), ("deploy", "Fix the deploy script", True),
    ("deploy", "Deploy fails on Railway", True), ("deploy", "Transaction rollback fails", False),
    ("auth", "Grok login expires", False),
    ("prompts", "Prompt the user for a name", False), ("prompts", "Tune the system prompt", True),
    ("logging", "Keep keys out of the log", False), ("logging", "API keys in the logs", True),
    ("logging", "Change log page", False), ("components", "Component library", False),
])
def test_what_a_title_is_about(slug, title, about):
    assert asks_for(SLUGS[slug], title) is about


def test_every_pattern_can_be_asked_for():
    assert all(p.asks for p in PATTERNS)


def test_telling_words():
    assert telling("Fix the failing uploads on /photos") == telling("Uploading a photo fails") == {"upload", "photo"}
    assert telling("Invoices need templates") >= telling("Invoice template")
    assert telling("Caching images") == telling("Image cache")


async def test_the_job(client, db, two, monkeypatch):
    (job,) = [job for job in JOBS if job.id == "reuse-suggestions"]
    assert job.module == "oracle"
    monkeypatch.setattr(suggest.Writer, "local", classmethod(lambda cls: cls(Model(GOOD))))
    await job.run()
    assert len(await shown(client)) == 1


async def test_by_hand(client, db, two, capsys, monkeypatch):
    monkeypatch.setattr(suggest.Writer, "local", classmethod(lambda cls: cls(Model(GOOD))))
    assert await suggest._main("ggd", False) == 0
    out = capsys.readouterr().out
    assert "GGD could use APX's Sign-in and sessions" in out and "Where it lives: APX, src/auth.py" in out
    assert "Semantic search is not set up or off" in out and "Nothing was saved." in out
    assert await suggest._main("APX", False) == 0
    assert "Nothing to suggest." in capsys.readouterr().out
    with pytest.raises(SystemExit):  # it can't save for one project only
        suggest.main(["GGD", "--save"])
    assert await suggest._main("ZZZ", True) == 1
    assert await shown(client) == []  # nothing was saved for a key that isn't there
    assert await suggest._main(None, True) == 0
    assert "1 made, 0 updated, 0 over. 1 in the local model's words." in capsys.readouterr().out
    await mark(client, (await shown(client))[0], "rejected")
    assert await suggest._main(None, False) == 0
    assert "Answered before, so not suggested again:\n  - GGD could use" in capsys.readouterr().out
