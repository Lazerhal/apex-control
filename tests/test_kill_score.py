"""Oracle's kill score: its rules (src/kill_rules.py), what it reads (src/kill_score.py), its findings,
and GET /api/kill-scores."""
import json
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from src import kill_score
from src.kill_rules import Facts, Problem, judge, leading_count

NOW = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)


def ago(days: float) -> datetime:
    return NOW - timedelta(days=days)


def facts(idle=1, **more) -> Facts:
    """A live project: worked on `idle` days ago, $10 a month, no income, 100 visitors a week."""
    base = {"type": "saas", "stage": "live", "created_at": ago(400),
            "signs": [] if idle is None else [(ago(idle), "a commit on the main branch")],
            "cost_usd": 10.0, "income_usd": 0.0, "income_from": "the average of the last 90 days",
            "visitors": 100}
    return Facts(**{**base, **more})


def points(judged) -> dict:
    return {p.id: p.points if p.state == "judged" else p.state for p in judged.parts}


# ── The rules ─────────────────────────────────────────────────────

def test_a_busy_project_that_pays_for_itself_scores_nothing():
    judged = judge(facts(cost_usd=10, income_usd=30), NOW)
    assert (judged.verdict, judged.score) == ("keep", 0)
    assert judged.summary == "Nothing much speaks against it"
    assert points(judged) == {"work": 0, "money": 0, "use": 0, "upkeep": 0}


def test_everything_against_it():
    judged = judge(facts(idle=300, cost_usd=25, visitors=0, search_clicks=0,
                         problems=[Problem("critical", "It crashes")] * 3), NOW)
    assert (judged.verdict, judged.score) == ("retire", 100)
    assert judged.summary == ("Nobody has worked on it for 300 days (last: a commit on the main branch). "
                              "It costs $25.00 a month and earns nothing. Nobody visited it in 7 days. "
                              "3 critical problems open")


@pytest.mark.parametrize("stage, idle, expected", [
    ("active-development", 14, 0), ("active-development", 52, 17.5), ("active-development", 90, 35),
    ("live", 60, 0), ("live", 150, 17.5), ("live", 500, 35),
    ("planning", 30, 0), ("planning", 120, 35), ("paused", 30, 0), ("paused", 180, 35),
])
def test_how_long_without_work_counts_by_stage(stage, idle, expected):
    assert judge(facts(idle=idle, stage=stage), NOW).part("work").points == expected


def test_the_newest_sign_of_work_counts():
    signs = [(ago(200), "a commit on the main branch"), (ago(3), "a note"), (ago(90), "a task added"),
             (ago(400), "the project was created")]
    work = judge(facts(signs=signs, open_tasks=2, finished_tasks=0), NOW).part("work")
    assert work.points == 0 and work.reason == "Last worked on 3 days ago (a note)"
    assert work.evidence == ["A note: 2026-12-28 (3 days ago)", "A task added: 2026-10-02 (90 days ago)",
                             "A commit on the main branch: 2026-06-14 (200 days ago)",
                             "2 open tasks, 0 finished in the last 90 days"]


def test_old_work_is_unknown_while_newer_may_be_missing():
    unseen = "its GitHub repo couldn't be read lately"
    judged = judge(facts(idle=300, work_unseen=unseen), NOW)
    assert (judged.verdict, judged.score) == ("too-little-data", None)
    assert unseen in judged.part("work").reason and "GitHub repo" in judged.missing[0]
    # Recent work is recent, whatever is missing
    assert judge(facts(idle=2, work_unseen=unseen), NOW).part("work").points == 0
    assert judge(facts(idle=None), NOW).verdict == "too-little-data"


def test_what_may_be_nobodys_work():
    bot = "a bot's commit on the main branch"
    # Recent: it hides when somebody last worked on it
    work = judge(facts(idle=300, maybe=[(ago(1), bot)]), NOW).part("work")
    assert work.state == "unknown" and f"the newest thing is {bot}" in work.reason
    assert work.evidence[0] == "A bot's commit on the main branch: 2026-12-30 (1 day ago)"
    # Old: nobody has worked on it since then, at least
    work = judge(facts(idle=None, maybe=[(ago(150), bot)]), NOW).part("work")
    assert (work.points, work.reason) == (17.5, f"Nobody has worked on it for 150 days (last: {bot})")
    # Older than the last work, or with recent work: it says nothing
    assert judge(facts(idle=150, maybe=[(ago(200), bot)]), NOW).part("work").points == 17.5
    assert judge(facts(idle=40, maybe=[(ago(1), bot)]), NOW).part("work").points == 0


@pytest.mark.parametrize("cost, income, expected", [
    (0, None, 0),       # costs nothing, whatever it earns
    (10, 10, 0),        # just pays for itself
    (10, 0, 12.5),      # half of SHORTFALL_FULL_USD
    (20, 0, 25), (80, 0, 25),
    (40, 20, 12.5),     # $20 short, but half of it comes in
    (10, -5, 18.8),     # more refunded than sold
])
def test_money(cost, income, expected):
    assert judge(facts(cost_usd=cost, income_usd=income), NOW).part("money").points == expected


def test_money_that_is_not_known():
    unknown = judge(facts(cost_usd=None, cost_unknown="2 have no figure yet"), NOW)
    assert points(unknown)["money"] == "unknown" and "Costs page" in unknown.missing[0]
    # A cost with no income known is no loss: it may earn where APEX doesn't look
    no_income = judge(facts(income_usd=None), NOW).part("money")
    assert no_income.state == "unknown" and "APEX reads no income for it" in no_income.reason
    # Income that may be incomplete can only prove that it pays, not that it doesn't
    partly = {"income_unseen": "Ledger hasn't read all of the last 90 days"}
    assert judge(facts(income_usd=4, **partly), NOW).part("money").state == "unknown"
    assert judge(facts(income_usd=40, **partly), NOW).part("money").reason.startswith("It pays for itself")


@pytest.mark.parametrize("visitors, clicks, expected", [
    (50, None, 0), (25, None, 12.5), (10, 60, 0), (10, 30, 10),
    (0, 3, 23.5),
    (None, 60, 0),               # enough of them from Google alone
    (None, 20, "unknown"),       # those from Google are only a part
    (None, None, "unknown"),
    (0, None, "unknown"),        # nobody, or no tag any more
    (0, 40, "unknown"),          # Google sent 40: the tag is gone
])
def test_use(visitors, clicks, expected):
    assert points(judge(facts(visitors=visitors, search_clicks=clicks), NOW))["use"] == expected


def test_use_names_what_was_counted():
    def reason(visitors, clicks):
        return judge(facts(visitors=visitors, search_clicks=clicks), NOW).part("use").reason
    assert reason(0, 3) == "Few people use it: 3 clicks from Google in 7 days"
    assert reason(4, 3) == "Few people use it: 4 visitors in 7 days"
    assert reason(0, 0) == "Nobody visited it in 7 days"
    assert reason(10, 60) == "People use it: 60 clicks from Google in 7 days"


def test_upkeep_adds_up_to_its_weight():
    upkeep = judge(facts(problems=[Problem("high", "Slow"), Problem("critical", "Down")],
                         ci_failing=True, down=["api"]), NOW).part("upkeep")
    assert upkeep.points == 15  # 3 + 5 + 4 + 5 is more
    assert upkeep.reason == ("1 critical problem open; 1 high problem open; api down; "
                             "its checks fail on the main branch")
    assert upkeep.evidence == ["Critical: Down", "High: Slow"]
    # Whatever hosts a paused project was most likely switched off on purpose
    assert judge(facts(stage="paused", down=["api", "db"]), NOW).part("upkeep").points == 0
    many = judge(facts(problems=[Problem("high", f"H{n}") for n in range(5)]), NOW).part("upkeep")
    assert many.evidence == ["High: H0, H1, H2 and 2 more"]


def test_what_is_not_live_or_not_for_visitors_isnt_judged_on_money_and_use():
    building = judge(facts(idle=90, stage="active-development", cost_usd=12, visitors=None), NOW)
    assert points(building) == {"work": 35, "money": "left-out", "use": "left-out", "upkeep": 0}
    # 35 of the 50 points it can get
    assert (building.score, building.verdict) == (70, "pause")
    assert building.part("money").evidence[0] == "Costs: $12.00 a month"
    server = judge(facts(type="infrastructure", visitors=None, cost_usd=None), NOW)
    assert (server.score, server.verdict, server.missing) == (0, "keep", [])


@pytest.mark.parametrize("kind", ["infrastructure", "governed-system"])
def test_what_runs_by_itself_isnt_flagged_for_being_left_alone(kind):
    server = {"type": kind, "visitors": None, "cost_usd": 12, "income_usd": None}
    left = judge(facts(idle=900, **server), NOW)
    assert points(left) == {"work": 35, "money": 0, "use": 0, "upkeep": 0}
    assert (left.score, left.verdict) == (35, "keep")
    # Broken too, it is worth a look
    broken = judge(facts(idle=900, problems=[Problem("critical", "x")] * 3, **server), NOW)
    assert (broken.score, broken.verdict) == (50, "pause")
    # One that never went live has only stopped
    assert judge(facts(idle=90, **{**server, "stage": "active-development"}), NOW).verdict == "pause"


def test_what_was_just_paused_is_left_alone():
    dead = {"cost_usd": 20, "visitors": 0, "search_clicks": 0, "stage": "paused", "has_live_url": True}
    lately = judge(facts(idle=1, **dead), NOW)
    assert (lately.score, lately.verdict) == (50, "keep")
    assert lately.summary.startswith("It is paused and was looked at lately, so it is left alone for now. "
                                     "Against it: It costs $20.00 a month")
    assert judge(facts(idle=60, **dead), NOW).verdict == "retire"


def test_too_little_data_gives_no_score():
    judged = judge(facts(idle=300, visitors=None, income_usd=None), NOW)
    assert (judged.verdict, judged.score) == ("too-little-data", None)
    assert judged.summary == "Too little data to judge it: money and use unknown"
    assert len(judged.missing) == 2
    # One of the two is enough, and the unknown one doesn't count as good
    judged = judge(facts(idle=300, visitors=None, cost_usd=20), NOW)
    assert judged.score == round(100 * 60 / 75) == 80


def test_a_new_project_is_not_judged():
    judged = judge(facts(created_at=ago(10), visitors=0, search_clicks=0, cost_usd=50), NOW)
    assert (judged.verdict, judged.score) == ("new", None)
    assert judged.summary == "Too new to judge: 10 days old, and it takes 30"
    assert judge(facts(created_at=ago(30)), NOW).verdict == "keep"


def test_what_is_suggested():
    dead = {"cost_usd": 20, "visitors": 0, "search_clicks": 0}
    # Worked on, but nobody comes and it costs: less of it, not none
    busy = judge(facts(idle=5, problems=[Problem("critical", "x")], **dead), NOW)
    assert (busy.score, busy.verdict) == (55, "simplify")
    assert judge(facts(idle=180, **dead), NOW).verdict == "pause"
    assert judge(facts(idle=240, **dead), NOW).verdict == "retire"
    # It is paused already
    paused = judge(facts(idle=130, stage="paused", has_live_url=True, **dead), NOW)
    assert (paused.score, paused.verdict) == (73, "retire")
    # Idle for a while is not worked on, though it isn't idle for long yet
    assert judge(facts(idle=100, stage="paused", has_live_url=True, **dead), NOW).verdict == "retire"
    assert judge(facts(idle=100, **dead), NOW).verdict == "pause"
    # What pays for itself is never one to stop
    earns = judge(facts(idle=300, cost_usd=10, income_usd=11, visitors=0, search_clicks=0), NOW)
    assert (earns.score, earns.verdict) == (60, "simplify")


@pytest.mark.parametrize("text, count", [
    ("1,234 (+20% on the 7 days before)", 1234), ("7", 7), ("0 (-100% on the 7 days before)", 0),
    ("1.5%", None), ("", None), (None, None), ("many", None), ("1,2", None), ("12,345,678", 12345678)])
def test_leading_count(text, count):
    assert leading_count(text) == count


def test_the_ingestors_facts_are_the_ones_read():
    """The counts are taken from what GA4's and Search Console's readers store for the page."""
    from datetime import date

    from src.service_ingest import ga4, search_console
    totals = {"activeUsers": 1200, "sessions": 1500, "screenPageViews": 9000, "engagementRate": 0.5}
    seen = ga4.summarize("1", totals, {**totals, "activeUsers": 600}, [], [])
    assert [leading_count(f.value) for f in seen.facts if f.label == "Users"] == [1200]
    assert ga4.summarize("1", None, None, [], []).status == "no visits"
    window = (date(2026, 12, 20), date(2026, 12, 26))
    clicks = {"clicks": 1034, "impressions": 9, "ctr": 0.1, "position": 3}
    found = search_console.summarize("sc-domain:x.com", clicks, clicks, [], window)
    assert [leading_count(f.value) for f in found.facts if f.label == "Clicks"] == [1034]
    assert search_console.summarize("sc-domain:x.com", None, None, [], window).status == "no data"


# ── What APEX stores ──────────────────────────────────────────────

@pytest.fixture(autouse=True)
def no_accounts(monkeypatch):
    """No Stripe or Gumroad key, unless a test sets one."""
    monkeypatch.setattr(kill_score, "income_accounts", list)


async def new_project(client, db, key="ONE", age=400, **extra):
    res = await client.post("/api/projects", json={
        "name": f"Project {key}", "type": "saas", "key": key, "stage": "live",
        "github_repo": f"https://github.com/o/{key.lower()}", **extra})
    assert res.status_code == 201, res.text
    project = res.json()
    await db.execute("update projects set created_at = now() - make_interval(days => $2) where id = $1",
                     uuid.UUID(project["id"]), age)
    return project


async def repo(db, project, days=300, ci="success", author="Lazerhal", ok_minutes=5, error=None, prs=()):
    await db.execute(
        """insert into repo_activity (id, project_id, repo, ci_state, open_pr_count, open_prs, commits_7d,
               checked_at, ok_at, error, last_commit_sha, last_commit_author, last_commit_at)
           values (gen_random_uuid(), $1, $2, $3, $4, $5::jsonb, 0, now(),
                   now() - make_interval(mins => $6), $7, 'abc123', $8,
                   now() - make_interval(days => $9))""",
        uuid.UUID(project["id"]), f"o/{project['key'].lower()}", ci, len(prs), json.dumps(list(prs)),
        ok_minutes, error, author, days)


async def cost(db, project, usd=20):
    await db.execute("insert into cost_items (id, project_id, name, type, amount_usd, active) values "
                     "(gen_random_uuid(), $1, 'Hosting', 'fixed-monthly', $2, true)",
                     uuid.UUID(project["id"]), usd)


async def service(db, project, source, label=None, value=None, status="ok", health="good", error=None,
                  hours=1, target="t"):
    stored = [] if label is None else [{"label": label, "value": value}]
    await db.execute(
        """insert into service_reads (id, project_id, source, target, name, status, health, facts,
               checked_at, ok_at, error)
           values (gen_random_uuid(), $1, $2, $3, $2, $4, $5, $6::jsonb, now(),
                   now() - make_interval(hours => $7), $8)""",
        uuid.UUID(project["id"]), source, target, status, health, json.dumps(stored), hours, error)


async def dead(client, db, key="ONE", **extra):
    """No work for 300 days, $20 a month with no income known, and nobody visits."""
    project = await new_project(client, db, key, **extra)
    await repo(db, project)
    await cost(db, project)
    await service(db, project, "ga4", status="no visits", health="warn")
    await service(db, project, "search_console", status="no data", health="unknown")
    return project


async def scores(client) -> dict:
    res = await client.get("/api/kill-scores")
    assert res.status_code == 200, res.text
    return res.json()


async def one(client) -> dict:
    (item,) = (await scores(client))["projects"]
    return item


def part(item, name) -> dict:
    return next(p for p in item["parts"] if p["id"] == name)


async def test_nothing_there(client):
    body = await scores(client)
    assert (body["projects"], body["decided"], body["flag_at"], body["retire_at"]) == ([], [], 50, 75)


async def test_only_for_who_is_signed_in(anon):
    assert (await anon.get("/api/kill-scores")).status_code == 401


async def test_a_dead_project(client, db):
    await dead(client, db)
    item = await one(client)
    assert (item["verdict"], item["score"]) == ("retire", 80)  # 60 of 75: its income isn't known
    assert part(item, "work")["points"] == 35 and part(item, "use")["points"] == 25
    assert part(item, "money")["state"] == "unknown" and len(item["missing"]) == 1
    assert item["project"]["key"] == "ONE" and item["finding"] is None


async def test_parked_and_retired_projects_are_decided(client, db):
    await dead(client, db, "PRK", stage="parked")
    await dead(client, db, "RET", stage="retired")
    gone = await dead(client, db, "GON")
    assert (await client.delete(f"/api/projects/{gone['id']}")).status_code in (200, 204)
    body = await scores(client)
    assert body["projects"] == [] and [p["key"] for p in body["decided"]] == ["PRK", "RET"]


async def test_flagged_ones_come_first(client, db):
    await new_project(client, db, "AAA")  # nothing known of it
    fine = await new_project(client, db, "BBB", type="infrastructure")
    await repo(db, fine, days=1)
    await dead(client, db, "CCC")
    body = await scores(client)
    assert [(p["project"]["key"], p["verdict"]) for p in body["projects"]] == [
        ("CCC", "retire"), ("BBB", "keep"), ("AAA", "too-little-data")]


@pytest.mark.parametrize("sql", [
    "insert into notes (id, project_id, content, created_at) values (gen_random_uuid(), $1, 'x', now())",
    "insert into tasks (id, project_id, title, priority, type, status, created_at, completed_at) values "
    "(gen_random_uuid(), $1, 'x', 'low', 'feature', 'done', now() - interval '300 days', now())",
    "insert into change_requests (id, key, number, project_id, requested_by, text) values "
    "(gen_random_uuid(), 'ONE-1', 1, $1, 'hunter', 'x')",
    "insert into claude_log_messages (key, session_id, project_id, origin, model, at) values "
    "('k', 's', $1, 'other', 'm', now())",
])
async def test_work_that_is_no_commit(client, db, sql):
    project = await dead(client, db)
    await db.execute(sql, uuid.UUID(project["id"]))
    assert part(await one(client), "work")["points"] == 0


async def test_forges_own_sessions_are_no_work(client, db):
    """An old request that the worker only got to now is no new work of anybody's."""
    project = await dead(client, db)
    await db.execute("insert into claude_log_messages (key, session_id, project_id, origin, model, at) "
                     "values ('k', 's', $1, 'worker', 'm', now())", uuid.UUID(project["id"]))
    assert part(await one(client), "work")["points"] == 35


async def test_apexs_own_handoffs_are_no_work(client, db):
    from src.scribe.store import AUTO_TOOL
    project = await dead(client, db)
    insert = ("insert into handoffs (id, project_id, session_tool, what_was_done, what_remains, "
              "what_is_blocked, next_model_should) values (gen_random_uuid(), $1, $2, 'x', 'x', 'x', 'x')")
    await db.execute(insert, uuid.UUID(project["id"]), AUTO_TOOL)
    assert part(await one(client), "work")["points"] == 35
    await db.execute(insert, uuid.UUID(project["id"]), "Claude Code")
    assert part(await one(client), "work")["points"] == 0


@pytest.mark.parametrize("read, why", [
    ({"author": "github-actions[bot]", "days": 1}, "a bot's commit on the main branch"),
    ({"error": "gh failed"}, "couldn't be read lately"),
    ({"ok_minutes": 60 * 24}, "couldn't be read lately"),
])
async def test_commits_that_dont_tell(client, db, read, why):
    project = await new_project(client, db)
    await repo(db, project, **read)
    work = part(await one(client), "work")
    assert work["state"] == "unknown" and why in work["reason"]


async def test_a_repo_that_isnt_set_or_read(client, db):
    project = await new_project(client, db, github_repo=None)
    assert "no GitHub repo is set" in part(await one(client), "work")["reason"]
    # Not through the API: a stage set there counts as looked at
    await db.execute("update projects set stage = 'planning'")
    assert part(await one(client), "work")["points"] == 35  # there is no code yet to have a repo
    await db.execute("update projects set stage = 'live', github_repo = 'https://github.com/o/r'")
    assert "hasn't been read yet" in part(await one(client), "work")["reason"]


async def test_an_open_pull_request_may_be_work_unless_a_bot_opened_it(client, db):
    project = await new_project(client, db)
    pull = {"number": 1, "title": "x", "draft": False, "updated_at": datetime.now(timezone.utc).isoformat()}
    await repo(db, project, prs=[{**pull, "author": "dependabot[bot]"}])
    assert part(await one(client), "work")["points"] == 35
    # Its time also moves when a bot comments on it, so it doesn't say that somebody worked
    await db.execute("update repo_activity set open_prs = $1::jsonb", json.dumps([{**pull, "author": "me"}]))
    assert part(await one(client), "work")["state"] == "unknown"


async def test_a_bots_old_commit_is_the_latest_there_can_have_been(client, db):
    project = await new_project(client, db)
    await repo(db, project, author="dependabot[bot]")
    assert part(await one(client), "work")["points"] == 35


async def income(db, project, dollars, days=10, currency="usd"):
    await db.execute(
        "insert into income_records (source, account, external_id, kind, project_id, occurred_at, currency, "
        "amount_minor, net_minor) values ('stripe', 'ONE', $1, 'sale', $2, now() - make_interval(days => $3), "
        "$4, $5, $5)", uuid.uuid4().hex, uuid.UUID(project["id"]), days, currency, dollars * 100)


async def read_whole(db, hours=1):
    await db.execute("insert into income_sources (source, account, backfilled_at, read_through) values "
                     "('stripe', 'ONE', now(), now() - make_interval(hours => $1))", hours)


@pytest.fixture
def stripe(monkeypatch):
    account = SimpleNamespace(source="stripe", account="ONE", products=None)
    monkeypatch.setattr(kill_score, "income_accounts", lambda: [account])


async def test_income_from_ledger(client, db, stripe):
    project = await dead(client, db)
    # A key that was never read whole says nothing about what isn't there
    assert "Ledger hasn't read all" in part(await one(client), "money")["reason"]
    await read_whole(db)
    money = part(await one(client), "money")
    assert (money["points"], money["reason"]) == (25, "It costs $20.00 a month and earns nothing")
    await income(db, project, 30)
    await income(db, project, 500, days=100)  # before the 90 days
    money = part(await one(client), "money")
    assert money["reason"] == "It costs $20.00 a month and earns $10.00" and money["points"] == 6.2
    await income(db, project, 30, currency="eur")
    assert "isn't in US dollars" in part(await one(client), "money")["reason"]
    await income(db, project, 60)
    item = await one(client)
    assert part(item, "money")["reason"] == "It pays for itself: $30.00 in, $20.00 out a month"
    assert item["verdict"] == "simplify"


async def test_income_not_read_lately(client, db, stripe):
    await dead(client, db)
    await read_whole(db, hours=48)
    assert part(await one(client), "money")["state"] == "unknown"


async def test_one_good_month_doesnt_make_it_pay(client, db, stripe):
    """Ledger writes its figure of the last 30 days into the documents: that one isn't the average."""
    project = await dead(client, db)
    await read_whole(db)
    await income(db, project, 45)
    await db.execute("update projects set monthly_revenue_usd = 45")
    money = part(await one(client), "money")
    assert money["reason"] == "It costs $20.00 a month and earns $15.00"


@pytest.mark.parametrize("age, first_sale, monthly, over", [
    (45, 10, 20, 45), (400, 10, 10, 90),
    (45, 60, 15, 60),  # it sold before APEX knew it
    (31, 1, 29.03, 31)])
async def test_a_young_projects_income_is_over_its_own_days(client, db, stripe, age, first_sale, monthly,
                                                            over):
    project = await new_project(client, db, age=age)
    await cost(db, project, 100)
    await read_whole(db)
    await income(db, project, 30, days=first_sale)
    evidence = part(await one(client), "money")["evidence"]
    assert f"Income: ${monthly:.2f} a month (the average of the last {over} days)" in evidence


async def test_a_sale_refunded_in_part_isnt_counted_as_whole(client, db, stripe):
    project = await dead(client, db)
    await read_whole(db)
    await income(db, project, 90)
    await db.execute("update income_records set partly_refunded = true")
    item = await one(client)
    assert part(item, "money")["state"] == "unknown"
    assert "Gumroad doesn't say how much" in part(item, "money")["reason"]
    assert item["verdict"] == "retire"  # it was "simplify" while the sale counted as whole
    await income(db, project, 90)  # enough without it
    assert part(await one(client), "money")["reason"].startswith("It pays for itself: $30.00 in")


async def test_an_old_sale_in_other_money_leaves_the_documents_income(client, db, stripe):
    """Ledger writes its own figure there only once it has read income in US dollars."""
    project = await dead(client, db, monthly_revenue_usd=50)
    await income(db, project, 30, days=200, currency="eur")
    await read_whole(db)
    money = part(await one(client), "money")
    assert "Income: $50.00 a month (as written in its documents)" in money["evidence"]
    assert money["reason"].startswith("It pays for itself")
    # And without such a key any more
    await db.execute("update income_records set source = 'gumroad', account = 'gumroad'")
    assert part(await one(client), "money")["reason"].startswith("It pays for itself")
    await income(db, project, 300, days=200)
    assert part(await one(client), "money")["reason"] == "It costs $20.00 a month and earns nothing"


async def test_an_account_whose_key_was_taken_out(client, db, stripe, monkeypatch):
    project = await dead(client, db)
    await read_whole(db)
    await income(db, project, 9)
    await db.execute("update income_records set source = 'gumroad', account = 'gumroad'")
    # Gumroad isn't read any more, so it may have sold more since
    assert "Ledger hasn't read all" in part(await one(client), "money")["reason"]
    await db.execute("update income_records set occurred_at = now() - interval '200 days'")
    assert part(await one(client), "money")["points"] == 25
    monkeypatch.setattr(kill_score, "income_accounts", list)
    assert "no key for its income" in part(await one(client), "money")["reason"]


async def test_costs_only_the_documents_name(client, db):
    await dead(client, db)
    assert "Mostly: costs only its documents name $20.00" in part(await one(client), "money")["evidence"]


async def test_income_from_the_documents(client, db):
    await dead(client, db, monthly_revenue_usd=50)
    money = part(await one(client), "money")
    assert money["points"] == 0 and "Income: $50.00 a month (as written in its documents)" in money["evidence"]


async def test_costs_that_arent_known(client, db):
    project = await new_project(client, db)
    await repo(db, project)
    assert "none are recorded" in part(await one(client), "money")["reason"]
    await db.execute("insert into cost_items (id, project_id, name, type, amount_usd, active) values "
                     "(gen_random_uuid(), $1, 'API', 'usage-based', 0, true)", uuid.UUID(project["id"]))
    assert "one has no figure yet" in part(await one(client), "money")["reason"]


async def test_visitors_of_every_site(client, db):
    project = await new_project(client, db)
    await service(db, project, "ga4", "Users", "30 (+5% on the 7 days before)", target="1")
    assert part(await one(client), "use")["points"] == 10
    await service(db, project, "ga4", "Users", "1,020", target="2")
    assert part(await one(client), "use")["reason"] == "People use it: 1,050 visitors in 7 days"
    # One that couldn't be read lately may have had more
    await db.execute("update service_reads set error = 'GA4 did not answer' where target = '2'")
    assert part(await one(client), "use")["state"] == "unknown"


async def test_a_site_that_was_never_read_may_be_the_busy_one(client, db, monkeypatch):
    project = await new_project(client, db)
    await service(db, project, "ga4", "Users", "3", target="1")
    listed = [SimpleNamespace(project_key="ONE", source="ga4", target="1"),
              SimpleNamespace(project_key="TWO", source="ga4", target="3"),
              SimpleNamespace(project_key="ONE", source="search_console", target="s")]
    monkeypatch.setattr(kill_score, "service_targets", lambda: listed)
    assert part(await one(client), "use")["points"] == 23.5
    listed.append(SimpleNamespace(project_key="ONE", source="ga4", target="2"))
    assert part(await one(client), "use")["state"] == "unknown"


async def test_upkeep(client, db):
    project = await new_project(client, db)
    pid = uuid.UUID(project["id"])
    await repo(db, project, days=1, ci="failure")
    await service(db, project, "railway", status="CRASHED", health="bad")
    for severity, status, kind in (("critical", "new", "bug-fix"), ("critical", "done", "bug-fix"),
                                   ("low", "new", "bug-fix"), ("high", "new", "kill-score")):
        await db.execute("insert into recommendations (id, project_id, type, severity, title, rationale, "
                         "status) values (gen_random_uuid(), $1, $2, $3, $4, 'x', $5)",
                         pid, kind, severity, f"{severity} {status} {kind}", status)
    for severity, status in (("high", "open"), ("high", "resolved")):
        await db.execute("insert into known_issues (id, project_id, description, severity, type, fix_status) "
                         "values (gen_random_uuid(), $1, $2, $3, 'bug', $4)",
                         pid, f"Issue {status}", severity, status)
    upkeep = part(await one(client), "upkeep")
    assert upkeep["evidence"] == ["Critical: critical new bug-fix", "High: Issue open"]
    said = "1 critical problem open; 1 high problem open; railway down; its checks fail on the main branch"
    assert upkeep["reason"] == said
    # What was broken at the last good read still is, as far as APEX knows, when it can't be read
    await db.execute("update service_reads set error = 'Railway did not answer'")
    await db.execute("update repo_activity set error = 'gh failed'")
    upkeep = part(await one(client), "upkeep")
    assert upkeep["reason"] == said
    assert upkeep["evidence"][-1] == "Not read lately, so this may be out of date: Railway"


async def test_a_host_that_was_never_read_is_named(client, db, monkeypatch):
    project = await new_project(client, db)
    await service(db, project, "railway", status="SUCCESS", health="ok", target="a")
    listed = [SimpleNamespace(project_key="ONE", source="railway", target="a"),
              SimpleNamespace(project_key="TWO", source="supabase", target="c"),
              SimpleNamespace(project_key="ONE", source="ga4", target="1")]
    monkeypatch.setattr(kill_score, "service_targets", lambda: listed)
    upkeep = part(await one(client), "upkeep")
    assert (upkeep["reason"], upkeep["evidence"]) == (
        "Nothing urgent is broken or waiting that APEX knows of", [])
    listed.append(SimpleNamespace(project_key="ONE", source="render", target="b"))
    upkeep = part(await one(client), "upkeep")
    assert (upkeep["state"], upkeep["points"]) == ("judged", 0)
    assert upkeep["reason"].endswith("that APEX knows of, but it can't see Render lately")
    assert upkeep["evidence"] == ["Not read lately, so this may be out of date: Render"]


async def test_a_done_task_without_a_time(client, db):
    project = await dead(client, db)
    await db.execute("insert into tasks (id, project_id, title, priority, type, status, created_at) values "
                     "(gen_random_uuid(), $1, 'x', 'low', 'feature', 'done', now() - interval '300 days')",
                     uuid.UUID(project["id"]))
    assert part(await one(client), "work")["points"] == 35


# ── Findings ──────────────────────────────────────────────────────

async def findings(db) -> list:
    return await db.fetch("select * from recommendations where type = 'kill-score' order by created_at")


async def test_the_job_makes_one_finding_and_changes_no_project(client, db):
    await dead(client, db)
    before = await db.fetchrow("select * from projects")
    await kill_score.run_job()
    await kill_score.run_job()
    (row,) = await findings(db)
    assert (row["severity"], row["status"]) == ("medium", "new")
    assert row["title"] == "Consider retiring Project ONE: kill score 80 of 100"
    assert row["rationale"].startswith("Nobody has worked on it for 300 days")
    assert row["supporting_signals"][0].startswith("Work, 35 of 35 points: Nobody has worked")
    assert any(s.startswith("Money, not known: It costs $20.00") for s in row["supporting_signals"])
    assert row["supporting_signals"][-1].startswith("Source: oracle kill-score 2")
    assert "APEX changes nothing by itself" in row["suggested_action"]
    assert dict(await db.fetchrow("select * from projects")) == dict(before)
    events = await db.fetch("select kind, module from events where kind like 'finding.%'")
    assert [tuple(e) for e in events] == [("finding.created", "oracle")]
    shown = (await client.get("/api/findings?type=kill-score")).json()
    assert [f["project"]["key"] for f in shown] == ["ONE"]
    # Its own finding is no upkeep, so the score stays
    item = await one(client)
    assert item["score"] == 80 and item["finding"]["status"] == "new"


async def test_nothing_for_a_project_that_is_fine_or_not_known(client, db):
    fine = await new_project(client, db, "FIN", type="infrastructure")
    await repo(db, fine, days=1)
    await new_project(client, db, "UNK")
    await kill_score.run_job()
    assert await findings(db) == []


async def test_a_finding_goes_quiet_when_it_is_worked_on_again_or_parked(client, db):
    project = await dead(client, db)
    await kill_score.run_job()
    await db.execute("update repo_activity set last_commit_at = now()")
    await db.execute("update service_reads set status = 'ok', facts = $1::jsonb where source = 'ga4'",
                     json.dumps([{"label": "Users", "value": "90"}]))
    await kill_score.run_job()
    (row,) = await findings(db)
    assert row["severity"] == "low" and row["status"] == "new"
    assert row["rationale"].startswith("Not flagged any more, or the project is parked or retired.")
    # Flagged once more: the same finding again
    await db.execute("update repo_activity set last_commit_at = now() - interval '300 days'")
    await db.execute("update service_reads set status = 'no visits' where source = 'ga4'")
    await kill_score.run_job()
    (row,) = await findings(db)
    assert row["severity"] == "medium" and row["rationale"].startswith("Nobody has worked")
    await client.patch(f"/api/projects/{project['id']}", json={"stage": "parked"})
    await kill_score.run_job()
    (row,) = await findings(db)
    assert row["severity"] == "low"


async def test_a_project_paused_on_its_advice_is_left_alone(client, db):
    project = await dead(client, db, live_url="https://one.example")
    await db.execute("update repo_activity set last_commit_at = now() - interval '200 days'")
    await kill_score.run_job()
    assert (await one(client))["verdict"] == "pause"
    assert (await client.patch(f"/api/projects/{project['id']}", json={"name": "One"})).status_code == 200
    assert part(await one(client), "work")["points"] > 0  # that says nothing about its stage
    assert (await client.patch(f"/api/projects/{project['id']}", json={"stage": "paused"})).status_code == 200
    item = await one(client)
    assert item["verdict"] == "keep"
    assert part(item, "work")["reason"] == "Worked on in the last day (its stage set)"
    await kill_score.run_job()
    (row,) = await findings(db)
    assert row["severity"] == "low" and row["title"].startswith("Consider pausing")
    # Months later nothing has come of it
    await db.execute("update events set created_at = now() - interval '120 days' where kind = 'project.updated'")
    assert (await one(client))["verdict"] == "retire"


async def test_the_evidence_names_the_day_it_was_here(client, db):
    project = await new_project(client, db)
    await repo(db, project)
    await db.execute("update repo_activity set last_commit_at = '2026-03-02 03:00+00'")
    evidence = part(await one(client), "work")["evidence"]
    assert any(said.startswith("A commit on the main branch: 2026-03-01 (") for said in evidence)


async def test_too_little_data_leaves_an_open_finding_as_it_is(client, db):
    await dead(client, db)
    await kill_score.run_job()
    (before,) = await findings(db)
    await db.execute("update repo_activity set error = 'gh failed'")
    await kill_score.run_job()
    (after,) = await findings(db)
    assert dict(after) == dict(before)


@pytest.mark.parametrize("status", ["rejected", "done"])
async def test_an_answer_stands_for_90_days(client, db, status):
    await dead(client, db)
    await kill_score.run_job()
    (row,) = await findings(db)
    res = await client.patch(f"/api/findings/{row['id']}", json={"status": status})
    assert res.status_code == 200, res.text
    await kill_score.run_job()
    assert [r["status"] for r in await findings(db)] == [status]
    assert (await one(client))["finding"]["answered_at"] is not None
    # Made and answered 91 days ago
    await db.execute("""update recommendations set reviewed_at = now() - interval '91 days',
        created_at = now() - interval '92 days', supporting_signals =
        array_replace(supporting_signals, supporting_signals[cardinality(supporting_signals)],
                      'Source: oracle kill-score 2026-01-01')""")
    assert (await one(client))["finding"]["answered_at"] is None
    await kill_score.run_job()
    assert [r["status"] for r in await findings(db)] == [status, "new"]
    await kill_score.run_job()
    assert len(await findings(db)) == 2


async def test_an_answer_given_while_the_scores_are_worked_out_stands(client, db, monkeypatch):
    await dead(client, db)
    await kill_score.run_job()
    # Answered so long ago that this run would make a new one
    await db.execute("""update recommendations set status = 'rejected', reviewed_at = now() - interval
        '91 days', supporting_signals = array['Source: oracle kill-score 2026-01-01']""")
    score_all = kill_score.score_all

    async def slow(*arguments):
        scores = await score_all(*arguments)
        await db.execute("update recommendations set reviewed_at = now()")
        return scores
    monkeypatch.setattr(kill_score, "score_all", slow)
    await kill_score.run_job()
    assert [r["status"] for r in await findings(db)] == ["rejected"]


async def test_by_hand(client, db, capsys):
    await dead(client, db)
    await dead(client, db, "PRK", stage="parked")
    assert await kill_score._main(None, False) == 0
    said = capsys.readouterr().out
    assert said.startswith("ONE: 80 of 100, retire. Nobody has worked on it for 300 days")
    assert "To judge it, APEX lacks its income" in said
    assert "Not scored, parked or retired: PRK\nNothing was saved." in said
    assert await findings(db) == []
    assert await kill_score._main("one", True) == 0
    assert "Findings: 1 made, 0 updated, 0 marked quiet" in capsys.readouterr().out
    assert await kill_score._main("XXX", False) == 1
    assert "There is no project XXX to score" in capsys.readouterr().out


def test_the_job_is_on_the_list():
    from src.scheduler.jobs import JOBS
    (job,) = [j for j in JOBS if j.id == "kill-scores"]
    assert job.module == "oracle"
