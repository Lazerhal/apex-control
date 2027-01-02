"""Oracle's daily findings: the rules (src/daily_rules.py), what they read and save, the day's list
(src/daily_findings.py), GET /api/findings/daily, /recommend today and the morning brief."""
import json
import uuid
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from src import daily_findings, llm
from src.config import get_settings
from src.daily_findings import MAX_NEW, figure, load, newest, run, run_job
from src.daily_rules import (
    RULES, Code, Evidence, Facts, Host, Money, Renewal, Search, Trouble, Visits, Waiting, before, look,
    points, settled,
)
from src.db.models import (
    Event, IncomeRecord, IncomeSource, JobsRegistry, LedgerDependency, LedgerVendor, Note, Project,
    Recommendation, RepoActivity, ReusableAsset, ServiceRead, Task,
)
from src.db.session import AsyncSessionLocal
from src.friction import friction_log
from tests.test_austin_projects import apx, bot, send  # noqa: F401 (fixtures)

NOW = datetime.now(timezone.utc)
AT = NOW - timedelta(minutes=20)


# ── The rules ─────────────────────────────────────────────────────

CODE = Code(at=AT, branch="main", ci="success", sha="a" * 40, message="Add the plan page", commit_at=AT,
            commits_7d=4, open_prs=2, url="https://github.com/o/r/commit/aaa")
SITE = Search(at=AT, site="sc-domain:x.com", days="Dec 20 to Dec 26", clicks=40, clicks_change=5,
              views=1000, views_change=2, rate=4.0, position=8.0, top_query="cut list")


def facts(**more) -> Facts:
    return Facts(**{"key": "GGD", "name": "GearGame Daily", "stage": "live", "type": "saas", **more})


def found(**more) -> dict:
    return {c.rule: c for c in look(facts(**more))}


def test_a_healthy_project_gets_nothing():
    assert found(code=CODE, hosts=[Host("Render", "web", "live", "good", AT)], visits=[Visits(AT, 90, 3)],
                 search=[SITE], money=Money(5, False, "")) == {}


def test_a_hosted_part_that_is_down():
    hosts = [Host("Render", "web", "suspended", "bad", AT, "https://dashboard.render.com/web/srv-1"),
             Host("Supabase", "db", "INACTIVE", "bad", AT), Host("Render", "api", "live", "good", AT)]
    one, db = look(facts(hosts=hosts, code=CODE))  # one each: an answer about one is no answer about the other
    assert (one.family, db.family) == ("daily down web ", "daily down db ")
    assert "look at its status and logs" in db.step and "last deploy" in one.step
    assert (one.rule, one.severity, one.type) == ("down", "critical", "bug-fix")
    assert one.title == "web is down on Render"
    assert one.why == ("Render says suspended for web, and 1 other hosted part is down too. The project is "
                       "live, so its visitors may see it.")
    assert [e.source for e in one.evidence] == ["Render", "GitHub"]
    assert "https://dashboard.render.com/web/srv-1" in one.evidence[0].text and one.evidence[0].at == AT
    assert "Add the plan page" in one.evidence[1].text
    assert found(hosts=hosts, stage="active-development")["down"].severity == "medium"
    assert found(hosts=hosts, stage="paused") == {}  # nobody expects it to run


def test_failing_checks():
    one = found(code=replace(CODE, ci="failure"))["ci"]
    assert (one.severity, one.title) == ("high", "Checks fail on main")
    assert "at aaaaaaa" in one.evidence[0].text and "2 pull requests open" in one.evidence[2].text
    assert found(code=replace(CODE, ci="failure", said_elsewhere=True)) == {}
    assert found(code=replace(CODE, ci="pending")) == {}


def test_a_ga4_tag_that_is_gone_only_shows_beside_search_console():
    nobody = [Visits(AT, 0)]
    one = found(visits=nobody, search=[SITE])["tag"]
    assert one.severity == "high" and "Google's search sent 40 clicks" in one.why
    assert {e.source for e in one.evidence} == {"GA4", "Search Console"}
    assert found(visits=nobody) == {}
    assert found(visits=nobody, search=[replace(SITE, clicks=9)]) == {}
    assert found(visits=[*nobody, Visits(AT, 3)], search=[SITE]) == {}
    # Another property couldn't be read: the visitors may be counted there
    assert found(visits=nobody, search=[SITE], unread=frozenset({"GA4"})) == {}


@pytest.mark.parametrize("now, change, was", [(60, -40, 100), (120, 20, 100), (0, -100, None), (5, None, None)])
def test_the_week_before(now, change, was):
    assert before(now, change) == was


def test_visitors_and_clicks_that_fell_are_one_finding():
    fell = replace(SITE, clicks=20, clicks_change=-60, views=500, views_change=-50)
    one = found(visits=[Visits(AT, 60, -40, "Organic Search (30)")], search=[fell], code=CODE)["traffic"]
    assert one.title == "Visitors down 40%, to 60 in 7 days" and one.severity == "high"
    assert one.why.startswith("GA4 and Search Console both say so. Google shows the site less")
    assert "Pages under Indexing" in one.step
    assert [e.source for e in one.evidence] == ["GA4", "Search Console", "GA4", "GitHub"]
    # Shown as often as before: then it is the title, not the index
    one = found(search=[replace(fell, views_change=-2)])["traffic"]
    assert one.title == "Clicks from Google down 60%, to 20 in 7 days" and "about as often" in one.why
    one = found(visits=[Visits(AT, 60, -40)], search=[SITE])["traffic"]
    assert one.severity == "medium" and "Google's search didn't send fewer" in one.why
    assert "Google" not in found(visits=[Visits(AT, 60, -40)])["traffic"].why


def test_with_a_property_or_site_unread_no_total_is_told():
    lost, fell = [Visits(AT, 60, -40)], replace(SITE, clicks=20, clicks_change=-60)
    ga4, google = frozenset({"GA4"}), frozenset({"Search Console"})
    assert found(visits=lost, unread=ga4) == {} and found(search=[fell], unread=google) == {}
    assert found(visits=lost, search=[fell], unread=google)["traffic"].title.startswith("Visitors down 40%")
    assert found(visits=lost, search=[fell], unread=ga4)["traffic"].title.startswith("Clicks from Google down 60%")
    nothing = Money(12.5, False, "")
    assert found(visits=[Visits(AT, 150, 0)], money=nothing, unread=ga4) == {}


def test_what_google_sent_is_only_said_as_it_is():
    why = found(visits=[Visits(AT, 680, -32)], search=[replace(SITE, clicks=497, clicks_change=-29)])["traffic"].why
    assert "sent fewer too, though not by as much (-29%)" in why
    # A big fall, but of a few clicks: no "not by as much"
    few = replace(SITE, clicks=5, clicks_change=-60)
    for unknown in ({"search": [few]}, {"search": [replace(SITE, clicks_change=None)]}, {"search": [SITE], "unread": frozenset({"Search Console"})}):
        assert found(visits=[Visits(AT, 60, -40)], **unknown)["traffic"].why == (
            "Fewer people came than the week before.")


def test_a_fall_to_nothing_is_a_fall():
    nobody = Visits(AT, 0, -100, was=120)
    one = found(visits=[nobody])["traffic"]
    assert one.title == "Visitors down 100%, to 0 in 7 days" and one.severity == "high"
    assert one.why.startswith("GA4 counted nobody, after 120 visitors the week before.") and "GA4 tag" in one.step
    assert found(visits=[replace(nobody, was=49)]) == {}
    # So near nothing that it is -100% as well, and no recovery where the week before isn't known
    assert "to 1 in" in found(visits=[Visits(AT, 1, -100, was=1000)])["traffic"].title
    assert "daily traffic " not in settled(facts(visits=[Visits(AT, 1, -100)]))
    # Google still sends people: it is the tag, and that is said once
    assert set(found(visits=[nobody], search=[SITE])) == {"tag"}
    gone = replace(SITE, clicks=0, clicks_change=-100, views=0, views_change=-100, was=40)
    one = found(search=[gone], nobody_on_google=True)["traffic"]
    assert one.title == "Clicks from Google down 100%, to 0 in 7 days" and "Pages under Indexing" in one.step
    assert one.evidence[0].text.endswith("Google showed it to nobody, after 40 clicks the 7 days before")


def test_small_numbers_and_what_plausible_says_already_are_no_fall():
    assert found(visits=[Visits(AT, 20, -40)]) == {}  # 33 the week before
    assert found(visits=[Visits(AT, 60, -29)]) == {}
    assert found(search=[replace(SITE, clicks=10, clicks_change=-40)]) == {}
    told = frozenset({("plausible", "visitors")})
    assert found(visits=[Visits(AT, 60, -40)], said=told) == {}
    fell = replace(SITE, clicks=20, clicks_change=-60)  # part of the same fall, not another one
    assert found(search=[fell], said=told) == {} and "traffic" in found(search=[fell])
    assert found(visits=[Visits(AT, 60, -40)], type="infrastructure") == {}


def test_seen_in_google_but_not_clicked():
    one = found(search=[replace(SITE, clicks=6, rate=0.6)])["search"]
    assert one.title == "Shown 1,000 times on Google, clicked 6 times" and one.severity == "medium"
    assert 'for "cut list"' in one.step
    near = found(search=[replace(SITE, position=13.2, rate=0.4)])["search"]
    assert near.severity == "low" and "Almost on Google's first page" in near.title
    assert found(search=[replace(SITE, position=35.0, rate=0.1)]) == {}
    two = look(facts(search=[replace(SITE, rate=0.6), replace(SITE, site="b.example", rate=0.6)]))
    long = "https://example.com/products/documentation/"
    alike = look(facts(search=[replace(SITE, site=long + n, rate=0.6, id=n) for n in ("android/", "ios/")]))
    assert len({c.family for c in alike}) == 2
    assert len({c.family for c in two}) == 2  # an answer about one site is no answer about the other
    # A fall from 10 clicks to 6 is no finding of its own, so it hides nothing
    assert "search" in found(search=[replace(SITE, clicks=6, clicks_change=-40, rate=0.6)])
    assert "search" not in found(search=[replace(SITE, clicks=15, clicks_change=-40, rate=1.5)])
    assert found(search=[replace(SITE, views=299, rate=0.1)]) == {}


def test_visitors_and_no_income():
    one = found(visits=[Visits(AT, 150, 0)], money=Money(12.5, False, "Stripe had no sale in 30 days"))["earns"]
    assert (one.severity, one.type) == ("medium", "monetisation")
    assert [e.text for e in one.evidence][1:] == ["Stripe had no sale in 30 days", "$12.50 a month"]
    assert found(visits=[Visits(AT, 150, 0)], money=Money(None, False, ""))["earns"].severity == "low"
    assert found(visits=[Visits(AT, 150, 0)], money=Money(12.5, True, "")) == {}
    assert found(visits=[Visits(AT, 150, 0)]) == {}  # income not read: not known, so not said
    assert found(visits=[Visits(AT, 99, 0)], money=Money(12.5, False, "")) == {}


def test_an_urgent_task_waits_only_while_other_work_goes_on():
    late = [Waiting("1a2b3c4d", "Fix the login", "critical", "bug", 9),
            Waiting("2a2b3c4d", "Back up", "high", "infrastructure", 30),
            Waiting("3a2b3c4d", "Later", "high", "feature", 20)]
    one, two = look(facts(tasks=late, code=CODE))  # one each, as for the hosted parts
    assert (two.subject, two.severity) == ("2a2b3c4d", "low")
    assert one.title == "A critical task has been open for 9 days: Fix the login"
    assert (one.severity, one.type, one.subject) == ("medium", "bug-fix", "1a2b3c4d")
    assert found(tasks=late, code=replace(CODE, commits_7d=0)) == {}
    assert found(tasks=late) == {} and found(tasks=late[2:], code=CODE) == {}


def test_friction_that_keeps_coming_back():
    job = Trouble("abc123def456", "event", "bug", "medium", "The income job keeps failing", "Last time: X", 9, 4, AT)
    said = Trouble("bbb123def456", "report", "pain", "high", "Deploys take too long", None, 3, 1, AT)
    once = Trouble("ccc123def456", "alert", "annoyance", "low", "Hot GPU", None, 3, 1, AT)
    issue = Trouble("ddd123def456", "issue", "bug", "critical", "Loses data")
    got = [c for c in look(facts(friction=[job, said, once, issue]))]
    assert [(c.subject, c.severity, c.type) for c in got] == [
        ("ddd123def456", "critical", "bug-fix"), ("bbb123def456", "high", "ux-improvement"),
        ("abc123def456", "medium", "bug-fix")]
    assert got[2].why.startswith("It happened 9 times on 4 days, the last on ")
    assert got[1].why.startswith("You said so 3 times on 1 day") and "known issue" in got[0].why
    assert got[2].family == "daily friction abc123def456 "


def test_a_renewal_nobody_needs_and_a_registry_entry_that_is_gone():
    due = Renewal("Cloudways Host", 14, "monthly", date(2027, 1, 9), 9, "Old Shop (retired)", "1f2e3d4c")
    got = found(stage="paused", renewals=[due], gone=["Login: server/auth.js"])
    assert got["renewal"].title == "Cloudways Host renews on Jan 9 for $14.00: still needed?"
    assert got["renewal"].family == "daily renewal 1f2e3d4c "
    assert got["registry"].title == "1 reuse registry entry points at code that is gone"


def test_what_is_worse_and_what_more_sources_say_comes_first():
    assert points("critical", False) > points("high", True, 3) > points("medium", True, 3) > points("low", True, 9)
    assert points("high", True, 2) == 75 and points("low", False, 9) == 20
    order = [c.rule for c in look(facts(code=replace(CODE, ci="failure"), gone=["x"],
                                        hosts=[Host("Render", "web", "crashed", "bad", AT)]))]
    assert order == ["down", "ci", "registry"]


def test_a_rule_that_lacked_a_source_settles_nothing():
    assert settled(facts()) == [f"daily {name} " for name in RULES]
    left = settled(facts(unread=frozenset({"GA4"})))
    assert "daily ci " in left and not {"daily tag ", "daily traffic ", "daily earns "} & set(left)


@pytest.mark.parametrize("ci, over", [("success", True), ("none", True), ("pending", False), ("partial", False),
                                      ("unknown", False), (None, False)])
def test_checks_that_still_run_settle_nothing(ci, over):
    assert ("daily ci " in settled(facts(code=replace(CODE, ci=ci)))) is over


def test_a_host_that_is_being_deployed_settles_nothing():
    host = Host("Render", "web", "build_failed", "warn", AT)  # an older deploy still serves
    assert "daily down " in settled(facts(hosts=[host, Host("Render", "job", "no deploys", "unknown", AT)]))
    over = settled(facts(hosts=[replace(host, deploying=True), replace(host, name="api")]))
    assert "daily down " not in over and "daily down web " not in over and "daily down api " in over


def test_a_fall_to_nothing_is_no_recovery():
    for gone in ({"visits": [Visits(AT, 0)]}, {"search": [replace(SITE, clicks=0, clicks_change=-100)]},
                 {"nobody_on_google": True}):
        assert found(**gone) == {} and "daily traffic " not in settled(facts(**gone))
    assert "daily traffic " in settled(facts(visits=[Visits(AT, 90, 2)], nobody_on_google=True))
    # Another property that lost its last visitors is no recovery either, but one that never had any is
    # no reason to wait
    assert "daily traffic " not in settled(facts(visits=[Visits(AT, 90, 2), Visits(AT, 0, -100, was=5)]))
    assert "daily traffic " in settled(facts(visits=[Visits(AT, 90, 2), Visits(AT, 0)]))
    assert "daily traffic " in settled(facts(search=[SITE], nobody_on_google=True))


# ── Reading and saving ────────────────────────────────────────────

class Model:
    """The local model, with the answers it gives in turn. None: it doesn't answer."""
    model = "qwen3:14b"

    def __init__(self, *answers):
        self.answers, self.asked = list(answers), []

    async def complete(self, system, question, *, task_type, sensitive):
        assert sensitive and task_type == "oracle.daily_findings"
        self.asked.append(question)
        answer = self.answers.pop(0) if self.answers else None
        if answer is None:
            raise llm.ProviderError("LiteLLM could not be reached (ConnectError)")
        return answer


async def put(*rows):
    async with AsyncSessionLocal() as session:
        session.add_all(rows)
        await session.commit()


async def look_now(model=None, now=None, **more):
    return await run(model or Model(), None, now or NOW, **more)


async def shown():
    async with AsyncSessionLocal() as session:
        return await newest(session)


async def findings(db):
    return await db.fetch("select r.*, p.key from recommendations r join projects p on p.id = r.project_id "
                          "order by r.created_at, r.title")


@pytest.fixture
async def ggd(client):
    res = await client.post("/api/projects", json={"name": "GearGame Daily", "type": "saas", "key": "GGD",
                                                   "stage": "live", "github_repo": "https://github.com/o/ggd"})
    assert res.status_code == 201, res.text
    return uuid.UUID(res.json()["id"])


def repo(pid, ci="success", at=AT, **more):
    return RepoActivity(**{
        "project_id": pid, "repo": "o/ggd", "default_branch": "main", "ci_state": ci, "checked_at": at,
        "ok_at": at, "last_commit_sha": "b" * 40, "last_commit_message": "Change the header",
        "last_commit_at": at, "last_commit_author": "Hunter", "commits_7d": 3, "open_pr_count": 0,
        "open_prs": [], **more})


def service(pid, source, status, health="good", at=AT, name=None, error=None, **values):
    return ServiceRead(project_id=pid, source=source, target=f"{source}-1", name=name, status=status,
                       health=health, checked_at=NOW, ok_at=at, error=error,
                       facts=[{"label": label.replace("_", " "), "value": value} for label, value in values.items()])


def ga4(pid, users="200 (+3% on the 7 days before)", **more):
    return service(pid, "ga4", "last 7 days", Users=users, **more)


@pytest.mark.parametrize("value, was", [
    ("1,240 (-12% on the 7 days before)", (1240, -12)), ("0", (0, None)), ("7 (+100% on the 7 days before)", (7, 100))])
def test_a_figure_as_the_ingestors_write_it(value, was):
    assert figure(value) == was
    from src.service_ingest.base import change
    assert figure(f"{60:,}" + change(60, 100)) == (60, -40)  # as they write it now


async def test_nothing_stored_is_a_list_that_says_so(ggd, db):
    daily, counts = await look_now()
    assert (daily.picks, daily.still_open, counts["made"]) == ([], 0, 0)
    why = {s.source: (s.why, s.projects, s.set_up) for s in daily.skipped}
    assert why["GitHub"] == ("not read yet", ["GGD"], True)
    assert why["GA4"] == ("not set up", ["GGD"], False)
    assert {"Costs", "Tasks", "Friction log"} <= {s.source for s in daily.read}
    assert (await shown()).message.endswith("Nothing new to look at.\n\nNot looked at:\n- GitHub for GGD: not read yet")


async def test_a_finding_with_its_evidence_its_age_and_one_step(ggd, db):
    await put(repo(ggd, ci="failure"))
    daily, counts = await look_now()
    assert counts["made"] == 1
    (row,) = await findings(db)
    assert (row["key"], row["type"], row["severity"], row["status"]) == ("GGD", "bug-fix", "high", "new")
    read = daily_findings.when(AT)
    today = daily.day.isoformat()
    assert row["supporting_signals"][0] == (
        f"GitHub (read {read}): checks fail on main at bbbbbbb, https://github.com/o/ggd/commit/{'b' * 40}")
    assert row["supporting_signals"][-1] == f"Source: daily ci {today}"
    (pick,) = daily.picks
    assert pick.finding_id == row["id"] and pick.new and pick.evidence[0].at == AT
    assert row["suggested_action"] == pick.step and pick.why == row["rationale"]
    event = await db.fetchrow("select * from events where kind = 'finding.created'")
    assert (event["module"], event["source"]) == ("oracle", "daily-findings")
    event = await db.fetchrow("select * from events where kind = 'findings.daily'")
    assert (event["module"], event["source"], json.loads(event["payload"])["day"]) == ("oracle", "oracle", today)


async def test_the_same_thing_is_one_finding_and_is_named_once(ggd, db):
    await put(repo(ggd, ci="failure"))
    await look_now()
    async with AsyncSessionLocal() as session:
        row = await session.scalar(select(RepoActivity))
        row.last_commit_sha = "c" * 40
        row.checked_at = row.ok_at = NOW + timedelta(days=1)
        await session.commit()
    daily, counts = await look_now(now=NOW + timedelta(days=1))
    assert (counts["made"], counts["updated"]) == (0, 1)
    assert "ccccccc" in (await findings(db))[0]["supporting_signals"][0]
    assert (daily.picks, daily.still_open) == ([], 1)  # named yesterday
    text = (await shown()).message
    assert "Nothing new to look at." in text and "1 more open finding: /recommend" in text


async def test_an_answer_about_one_part_hides_no_other(ggd, db):
    await put(service(ggd, "render", "suspended", "bad", name="web"))
    await look_now()
    await db.execute("update recommendations set status = 'rejected'")
    await put(service(ggd, "supabase", "ACTIVE_HEALTHY", "bad", name="db",
                      Services="db ok, auth unhealthy, rest coming_up"))
    daily, _ = await look_now()
    assert [p.title for p in daily.picks] == ["db is down on Supabase"]
    assert daily.picks[0].why.startswith("Supabase says auth unhealthy, rest coming_up for db, and 1 other")


async def test_an_outage_stays_on_the_list_while_a_fix_is_being_deployed(ggd, db):
    await put(service(ggd, "railway", "CRASHED", "bad", name="web"))
    await look_now()
    await db.execute("update service_reads set status = 'BUILDING', health = 'warn'")
    daily, counts = await _again(1)
    assert counts["quieted"] == 0 and [p.title for p in daily.picks] == ["web is down on Railway"]
    assert daily.picks[0].evidence[0].text == "a new deploy of web is under way (BUILDING), so it may be over soon"
    await db.execute("update service_reads set status = 'SUCCESS', health = 'good'")
    daily, counts = await _again(2)
    assert counts["quieted"] == 1 and daily.picks == []


async def test_a_week_with_nobody_after_one_with_many_is_told(ggd, db):
    await put(service(ggd, "ga4", "no visits", "warn", Users_the_7_days_before="1,240"),
              service(ggd, "search_console", "no data", "unknown", Clicks_the_7_days_before="80"))
    daily, _ = await look_now()
    assert daily.picks[0].title == "Visitors down 100%, to 0 in 7 days"
    assert {e.source for e in daily.picks[0].evidence} == {"GA4", "Search Console"}


async def test_an_answer_about_one_task_hides_no_other(ggd, db):
    old = NOW - timedelta(days=40)
    await put(repo(ggd, commits_7d=3), *(Task(project_id=ggd, title=t, status="open", priority="high", created_at=old)
                                         for t in ("Back up", "Clean up")))
    await look_now()
    await db.execute("update recommendations set status = 'rejected' where title like '%Back up'")
    daily, counts = await look_now()
    assert counts["made"] == 0 and [p.title for p in daily.picks] == [
        "A high task has been open for 40 days: Clean up"]


async def test_what_was_over_is_news_when_it_is_back(ggd, db):
    await put(repo(ggd, ci="failure"))
    await look_now()
    assert (await _again(1))[0].picks == []
    await db.execute("update repo_activity set ci_state = 'success'")
    await _again(2)
    await db.execute("update repo_activity set ci_state = 'failure'")
    assert [p.title for p in (await _again(3))[0].picks] == ["Checks fail on main"]


async def _again(days):
    """Another look some days later, on fresh reads."""
    later = NOW + timedelta(days=days)
    async with AsyncSessionLocal() as session:
        for row in [*await session.scalars(select(RepoActivity)), *await session.scalars(select(ServiceRead))]:
            row.checked_at = row.ok_at = later
        await session.commit()
    return await look_now(now=later)


async def test_named_again_after_a_week_or_when_it_got_worse(ggd, db):
    await put(repo(ggd, ci="failure"))
    await look_now()
    # The lists are kept with the time they were written, which here is always now
    await db.execute("update events set created_at = now() - interval '8 days' where kind = 'findings.daily'")
    assert len((await _again(0.01))[0].picks) == 1
    await db.execute("delete from events where kind = 'findings.daily'")
    await db.execute("update projects set stage = 'active-development'")
    assert (await _again(0.02))[0].picks[0].severity == "medium"
    await db.execute("update projects set stage = 'live'")
    (worse,) = (await _again(1))[0].picks
    assert worse.severity == "high" and not worse.new
    assert (await _again(2))[0].picks == []


async def test_something_critical_is_named_every_day(ggd):
    await put(service(ggd, "render", "suspended", "bad", name="web"))
    for day in (0, 1, 2):
        daily, _ = await _again(day)
        assert [p.title for p in daily.picks] == ["web is down on Render"]


async def test_what_could_not_be_looked_at_again_is_not_named_as_if_it_were_so(ggd, db):
    await put(service(ggd, "render", "suspended", "bad", name="web"))
    await _again(0)
    await db.execute("update service_reads set error = 'no answer'")
    daily, counts = await look_now()
    assert (daily.picks, daily.still_open, counts["quieted"]) == ([], 1, 0)
    assert "Render" in [s.source for s in daily.skipped]


async def test_a_job_that_did_not_look_lately_has_its_finding_named_once(ggd, db):
    await put(JobsRegistry(apscheduler_id="findings-ingest", name="F", last_run=AT, last_result="failed"),
              Recommendation(project_id=ggd, type="bug-fix", severity="critical", title="Crash", status="new",
                             rationale="x", supporting_signals=["400 events", "Source: sentry o/ggd/1"]))
    assert [p.title for p in (await _again(0))[0].picks] == ["Crash"]
    assert (await look_now(now=NOW + timedelta(days=1)))[0].picks == []


async def test_over_is_marked_quiet_but_not_while_its_source_is_unread(ggd, db):
    await put(repo(ggd, ci="failure"))
    await look_now()
    await db.execute("update repo_activity set ok_at = now() - interval '5 hours'")
    daily, counts = await look_now()
    assert counts["quieted"] == 0
    (skip,) = [s for s in daily.skipped if s.source == "GitHub"]
    assert skip.why.startswith("last read ") and skip.projects == ["GGD"]
    await db.execute("update repo_activity set ok_at = now(), ci_state = 'success'")
    daily, counts = await look_now()
    assert counts["quieted"] == 1 and (daily.picks, daily.still_open) == ([], 0)
    row = (await findings(db))[0]
    assert row["severity"] == "low" and row["status"] == "new"
    assert row["rationale"].startswith("Oracle's last daily look didn't find this any more. Before: ")
    # And back when it is so again
    await db.execute("update repo_activity set ok_at = now(), ci_state = 'failure'")
    _, counts = await look_now()
    assert counts["updated"] == 1 and (await findings(db))[0]["severity"] == "high"


@pytest.mark.parametrize("status, silent, back", [("rejected", 6, 8), ("done", 0.5, 2)])
async def test_an_answer_stands_for_a_while(ggd, db, status, silent, back):
    await put(repo(ggd, ci="failure"))
    await look_now()
    await db.execute("update recommendations set status = $1, reviewed_at = now()", status)
    _, counts = await _again(silent)
    assert counts["made"] == 0
    daily, counts = await _again(back)
    assert counts["made"] == 1 and len(await findings(db)) == 2 and daily.picks[0].new


async def test_a_few_new_ones_a_day_and_the_rest_another_day(client, db):
    ids = []
    for key in ("AAA", "BBB", "CCC", "DDD", "EEE"):
        res = await client.post("/api/projects", json={"name": key, "type": "saas", "key": key, "stage": "live",
                                                       "github_repo": f"https://github.com/o/{key.lower()}"})
        ids.append(uuid.UUID(res.json()["id"]))
        await put(repo(ids[-1], ci="failure", repo=f"o/{key.lower()}"))
    await put(service(ids[-1], "render", "crashed", "bad", name="web"))
    daily, counts = await look_now()
    assert counts["made"] == MAX_NEW + 1  # what is critical always comes
    assert daily.held == 2 and daily.picks[0].severity == "critical"
    _, counts = await look_now()  # by hand on the same day: the day has had its new ones
    assert counts["made"] == 0
    daily, counts = await _again(1)
    assert counts["made"] == 2 and daily.held == 0
    assert {r["key"] for r in await findings(db)} == {"AAA", "BBB", "CCC", "DDD", "EEE"}


async def test_the_list_ranks_what_others_found_too(ggd, db):
    await put(repo(ggd, ci="failure"), JobsRegistry(
        apscheduler_id="findings-ingest", name="Findings", last_run=AT, last_result="ok"), Recommendation(
        project_id=ggd, type="bug-fix", severity="critical", title="Crash in checkout", status="new",
        rationale="Sentry counted 400 events.", suggested_action="Fix it",
        supporting_signals=["400 events in 24 hours", "Source: sentry o/ggd/1"]), Recommendation(
        project_id=ggd, type="bug-fix", severity="medium", title="On it", rationale="x", status="in-progress"))
    daily, _ = await look_now()
    assert [p.title for p in daily.picks] == ["Crash in checkout", "Checks fail on main"]
    first = daily.picks[0]
    assert (first.evidence[0].source, first.evidence[0].text) == ("Sentry", "400 events in 24 hours")
    assert first.evidence[0].at == AT and not first.new
    assert "Sentry, Plausible and PostHog" in [s.source for s in daily.read]


async def test_the_findings_of_oracles_other_jobs_are_told_apart(ggd, client, db):
    res = await client.post("/api/projects", json={"name": "DIY Cutlist", "type": "saas", "key": "DCL", "stage": "live"})
    other = uuid.UUID(res.json()["id"])
    await put(JobsRegistry(apscheduler_id="kill-scores", name="Kill scores", last_run=AT, last_result="ok"),
              *(Recommendation(project_id=ggd, type=kind, severity="medium", title=kind, status="new", rationale="x",
                               supporting_signals=["what it goes by", f"Source: oracle {ref}"])
                for kind, ref in (("kill-score", "kill-score 2026-12-31"), ("reuse-suggestion", "reuse login"))),
              *(Recommendation(project_id=other, type="bug-fix", severity="high", title=what, status="new", rationale="x",
                               supporting_signals=["what it goes by", f"Source: oracle {what} <https://example.com/>"])
                for what in ("answer", "look")))
    daily, _ = await look_now()
    assert {p.title: (p.evidence[0].source, p.evidence[0].at) for p in daily.picks} == {
        "kill-score": ("Kill score", AT), "reuse-suggestion": ("Reuse suggestions", None),
        "answer": ("Live pages", None), "look": ("Live pages", None)}


async def test_the_other_checks_say_how_they_went(ggd, db):
    await put(JobsRegistry(apscheduler_id="findings-ingest", name="F", last_run=AT, last_result="failed"),
              JobsRegistry(apscheduler_id="credit-watchdog", name="C", last_run=NOW - timedelta(hours=9),
                           last_result="ok"),
              JobsRegistry(apscheduler_id="doc-freshness", name="D", last_result="skipped"))
    daily, _ = await look_now()
    why = {s.source: (s.why, s.set_up) for s in daily.skipped}
    assert why["Sentry, Plausible and PostHog"] == ("its last run failed", True)
    assert why["Credit watchdog"][0].startswith("last looked ")
    assert why["Document freshness"] == ("not set up", False)


async def test_parked_and_retired_projects_are_left_alone(ggd, db):
    await put(repo(ggd, ci="failure"))
    await look_now()
    await db.execute("update projects set stage = 'parked'")
    daily, counts = await look_now()
    assert (daily.picks, daily.still_open, counts["quieted"]) == ([], 0, 0)
    assert (await shown()).picks == []
    await db.execute("update projects set stage = 'retired'")
    _, counts = await look_now()
    assert counts["quieted"] == 1


async def test_a_reader_that_breaks_costs_only_its_own_source(ggd, db, monkeypatch):
    await put(repo(ggd, ci="failure"), ga4(ggd))
    await look_now()

    async def broken(session, loaded):
        raise RuntimeError("secret detail")
    readers = [(name, broken if name == "GitHub" else reader) for name, reader in daily_findings.READERS]
    daily, counts = await look_now(readers=readers)
    (skip,) = [s for s in daily.skipped if s.source == "GitHub"]
    assert skip.why == "it could not be read (RuntimeError)" and counts["quieted"] == 0
    assert "GA4" in [s.source for s in daily.read]


async def test_analytics_are_read_and_a_strange_value_is_not_guessed(ggd, db):
    await put(service(ggd, "ga4", "no visits", "warn"), service(
        ggd, "search_console", "Dec 20 to Dec 26", name="sc-domain:x.com",
        Clicks="34 (+2% on the 7 days before)", Impressions="1,200", Click_rate="2.8%",
        Average_position="9.1", Top_queries="cut list, plywood"))
    daily, _ = await look_now()
    assert daily.picks[0].title == "GA4 counts nobody, but Google sends visitors"
    await db.execute("""update service_reads set status = 'last 7 days', facts = '[{"label": "Users", "value": "lots"}]'
                        where source = 'ga4'""")
    daily, counts = await look_now()
    assert ("GA4", "what was read is not in the shape expected") in [(s.source, s.why) for s in daily.skipped]
    assert counts["quieted"] == 0


async def test_income_that_was_not_read_is_not_no_income(ggd, db, monkeypatch):
    await put(ga4(ggd))
    daily, _ = await look_now()  # no key set, and none in its documents
    assert daily.picks[0].title == "200 visitors in 7 days, and no income in 30"
    await db.execute("delete from recommendations")
    monkeypatch.setattr(get_settings(), "ledger_stripe_keys", "GGD=rk_live_0000000000000000")
    daily, _ = await look_now()
    assert daily.picks == []
    assert ("Income", ["GGD"]) in [(s.source, s.projects) for s in daily.skipped]
    # A failed read may have missed the first sale, however fresh the one before it is
    await put(IncomeSource(source="stripe", account="GGD", read_through=NOW, backfilled_at=NOW,
                           last_run_at=NOW, last_ok_at=NOW - timedelta(hours=1), last_error="Stripe said no"))
    daily, _ = await look_now()
    assert daily.picks == [] and ("Income", ["GGD"]) in [(s.source, s.projects) for s in daily.skipped]
    await db.execute("update income_sources set last_ok_at = last_run_at, last_error = null")
    daily, _ = await look_now()
    assert "Stripe had no sale in 30 days" in [e.text for e in daily.picks[0].evidence]
    await db.execute("delete from recommendations")
    await put(IncomeRecord(source="stripe", account="GGD", external_id="t1", kind="sale", project_id=ggd,
                           occurred_at=NOW - timedelta(days=2), currency="eur", amount_minor=500, net_minor=450))
    assert (await look_now())[0].picks == []


async def test_a_renewal_that_only_a_retired_project_uses(client, ggd, apx, db):
    res = await client.post("/api/projects", json={"name": "Old Shop", "type": "saas", "key": "OLD",
                                                   "stage": "retired"})
    old = uuid.UUID(res.json()["id"])
    soon = (NOW + timedelta(days=9)).date()
    unused = LedgerVendor(name="Old Host", billing="fixed-monthly", amount_usd=14, renews_on=soon)
    used = LedgerVendor(name="Live Host", billing="fixed-monthly", amount_usd=20, renews_on=soon)
    unused.dependencies = [LedgerDependency(project_id=old)]
    used.dependencies = [LedgerDependency(project_id=old), LedgerDependency(project_id=ggd)]
    await put(unused, used)
    await look_now()
    (row,) = await findings(db)
    assert row["key"] == "APX" and row["title"].startswith("Old Host renews on ")
    assert any("used by Old Shop (retired)" in s for s in row["supporting_signals"])
    # Another vendor with nearly the same name is another finding
    alike = LedgerVendor(name="Old-Host", billing="fixed-monthly", amount_usd=12, renews_on=soon)
    alike.dependencies = [LedgerDependency(project_id=old)]
    await put(alike)
    await look_now()
    assert [r["title"][:8] for r in await findings(db)] == ["Old Host", "Old-Host"]
    await db.execute("delete from ledger_dependencies where vendor_id = $1", alike.id)
    await db.execute("delete from recommendations where title like 'Old-Host%'")
    # Not when a project that is worked on is about to use it
    await put(LedgerDependency(vendor_id=unused.id, project_id=ggd, status="planned"))
    assert (await look_now())[1]["quieted"] == 1


async def test_friction_becomes_a_finding_but_not_friction_again(client, ggd, db):
    for days in (0, 1, 2):
        await put(Note(project_id=ggd, content="Deploys take too long", tags=["friction", "friction:pain"],
                       source="dashboard", created_at=NOW - timedelta(days=days, minutes=1)))
    await db.execute("update notes set tags = array['friction','friction:pain','friction-again:' || "
                     "(select id::text from notes order by created_at limit 1)] "
                     "where created_at > (select min(created_at) from notes)")
    daily, _ = await look_now()
    assert [p.title for p in daily.picks] == ["Deploys take too long"]
    async with AsyncSessionLocal() as session:
        items = await friction_log(session)
        assert [i.source for i in items] == ["report"]
    # What is broken still counts as friction, as other bugs do
    await put(repo(ggd, ci="failure"))
    await look_now()
    async with AsyncSessionLocal() as session:
        assert "Checks fail on main" in [i.title for i in await friction_log(session)]


async def test_a_registry_entry_whose_code_is_gone(ggd, db):
    asset = ReusableAsset(id=uuid.uuid4(), name="Login", type="code", description="x", source_project_id=ggd,
                          repo_path="server/auth.js")
    await put(asset)
    kept = {"commit": "a", "checked": NOW.date().isoformat(), "missing": {str(asset.id): "server/auth.js"}}
    await db.execute("update projects set metadata = $1", json.dumps({"reuse": kept}))
    daily, _ = await look_now()
    assert [e.text for e in daily.picks[0].evidence] == ["Login: server/auth.js"]
    await db.execute("update reusable_assets set repo_path = 'server/login.js'")  # pointed elsewhere since
    assert (await look_now())[1]["quieted"] == 1


async def test_keys_and_tokens_stay_out(ggd, db):
    await put(repo(ggd, ci="failure", last_commit_message="use ghp_" + "a1B2" * 9))
    daily, _ = await look_now()
    assert "a1B2a1B2" not in daily.model_dump_json()
    assert "a1B2a1B2" not in " ".join((await findings(db))[0]["supporting_signals"])


async def test_two_projects_with_one_repo_say_it_once(client, ggd, db):
    res = await client.post("/api/projects", json={"name": "Twin", "type": "saas", "key": "TWN", "stage": "live",
                                                   "github_repo": "https://github.com/o/ggd"})
    await put(repo(ggd, ci="failure"), repo(uuid.UUID(res.json()["id"]), ci="failure"))
    await look_now()
    assert [r["key"] for r in await findings(db)] == ["GGD"]
    # Not by the first one when no rule looks at that
    await db.execute("delete from recommendations")
    await db.execute("update projects set stage = 'paused' where key = 'GGD'")
    await look_now()
    assert [r["key"] for r in await findings(db)] == ["TWN"]


async def test_a_site_google_shows_nobody_was_read_all_the_same(ggd):
    await put(service(ggd, "search_console", "no data", "unknown"))
    daily, _ = await look_now()
    assert "Search Console" in [s.source for s in daily.read]
    assert "Search Console" not in [s.source for s in daily.skipped]


@pytest.mark.parametrize("status, days, comes", [("new", 0, False), ("rejected", 1, False), ("rejected", 91, True)])
async def test_a_fall_plausible_told_is_not_told_again(ggd, status, days, comes):
    await put(ga4(ggd, "60 (-40% on the 7 days before)"), Recommendation(
        project_id=ggd, type="traffic-opportunity", severity="high", title="Visitors down 40%", rationale="x",
        status=status, reviewed_at=NOW - timedelta(days=days),
        supporting_signals=["Source: plausible geargamedaily.com visitors 2026-W52"]))
    _, counts = await look_now()
    assert counts["made"] == comes


async def test_a_fall_is_not_told_while_it_is_not_known_who_told_it(ggd):
    await put(ga4(ggd, "60 (-40% on the 7 days before)"))

    async def broken(session, loaded):
        raise RuntimeError
    readers = [(name, broken if name == "Other findings" else reader) for name, reader in daily_findings.READERS]
    assert (await look_now(readers=readers))[1]["made"] == 0
    assert (await look_now())[1]["made"] == 1


async def test_a_day_is_hunter_s_day(ggd, db):
    await put(repo(ggd, ci="failure", last_commit_at=datetime(2026, 12, 31, 2, 0, tzinfo=timezone.utc)))
    await look_now()
    assert "is bbbbbbb, Dec 30: Change the header" in " ".join((await findings(db))[0]["supporting_signals"])


# ── Searching by meaning ──────────────────────────────────────────

class Embedder:
    model = "qwen3-embedding:0.6b"

    def __init__(self, error=None):
        self.error, self.texts_asked = error, []

    async def texts(self, texts):
        self.texts_asked += texts
        if self.error:
            raise self.error
        return [[1.0]] * len(texts)


@pytest.fixture
def pgvector(monkeypatch):
    """A search that always finds these, whatever the test's Postgres has."""
    from src.semantic import index, search
    hits = []

    async def there(db, create=False):
        return None

    async def closest(db, vector, model, **filters):
        assert filters["kinds"] == ["task", "issue"] and filters["min_score"] == daily_findings.LIKENESS
        return hits
    monkeypatch.setattr(index, "require_pgvector", there)
    monkeypatch.setattr(search, "closest", closest)
    return hits


async def test_an_open_task_about_the_same_is_named(ggd, db, pgvector):
    done, waiting = (Task(id=uuid.uuid4(), project_id=ggd, title=t, status=s)
                     for t, s in (("Old fix", "done"), ("Repair CI", "open")))
    await put(done, waiting, repo(ggd, ci="failure"))
    pgvector += [SimpleNamespace(kind="task", item_id=done.id, title="Old fix", score=0.9),
                 SimpleNamespace(kind="task", item_id=waiting.id, title="Repair CI", score=0.8123)]
    embedder = Embedder()
    daily, _ = await run(Model(), embedder)
    assert daily.picks[0].evidence[1].text == 'maybe the same as the open task "Repair CI" (likeness 0.81)'
    assert daily.picks[0].points == points("high", True)  # a hint doesn't move it up
    assert embedder.texts_asked[0].startswith("Checks fail on main")


async def test_without_the_search_the_findings_come_all_the_same(ggd, db, pgvector):
    await put(repo(ggd, ci="failure"))
    daily, _ = await run(Model(), Embedder(llm.GpuHeldError("the GPU is held (/gpu)")))
    assert len(daily.picks) == 1
    assert ("Semantic search", "the GPU is held (/gpu)") in [(s.source, s.why) for s in daily.skipped]


# ── The model's words ─────────────────────────────────────────────

async def test_the_model_may_say_why_when_what_it_says_holds(ggd):
    await put(repo(ggd, ci="failure"))
    model = Model("1. The checks fail on main, so GGD can't be trusted after bbbbbbb.")
    daily, _ = await look_now(model)
    assert daily.model == "qwen3:14b" and daily.note is None
    assert daily.picks[0].said == "The checks fail on main, so GGD can't be trusted after bbbbbbb."
    assert daily.picks[0].why.startswith("The newest commit on main")  # the rule's own words stay
    assert "Change the header" in model.asked[0]
    assert "Why: The checks fail on main, so" in (await shown()).message


@pytest.mark.parametrize("answer", [
    "1. 47 people were hurt by this.", "1. Look at https://evil.example now", "1. Kubernetes broke the checks.",
    "1. Two commits are open.", "1. The checks of Kubernetes fail.",
    "1. The project now has zero visitors.", "1. The failed checks stem from an old change.",
    "1. The checks fail after an outage.", "1. Acme checks fail.", "1. The checks fail. Acme is down.", "It is all fine.", "1. " + "checks fail " * 30, "2. The checks fail."])
async def test_a_sentence_that_does_not_hold_is_left_out(ggd, answer):
    await put(repo(ggd, ci="failure"))
    model = Model(answer, answer)
    daily, _ = await look_now(model)
    assert daily.picks[0].said is None and daily.note == "nothing the local model wrote passed the checks"
    assert daily.model is None and "had these problems" in model.asked[1]


async def test_without_the_model_the_rules_own_words_stand(ggd):
    await put(repo(ggd, ci="failure"))
    daily, _ = await look_now(Model())
    assert daily.note.startswith("the local model gave no answer: LiteLLM could not be reached")
    assert "Why: The newest commit on main" in (await shown()).message


async def test_the_model_is_not_asked_about_nothing(ggd):
    model = Model("1. x")
    daily, _ = await look_now(model)
    assert model.asked == [] and daily.note == "there was nothing to say"


# ── The job, the API, Austin and by hand ──────────────────────────

@pytest.fixture
def offline(monkeypatch):
    monkeypatch.setattr(daily_findings, "helpers", lambda settings: (Model(), None))


async def test_the_job(ggd, db, offline, monkeypatch):
    from src.scheduler import jobs
    (spec,) = [j for j in jobs.JOBS if j.id == "daily-findings"]
    assert spec.module == "oracle"
    await put(repo(ggd, ci="failure"))
    assert await spec.run() is None
    assert await db.fetchval("select count(*) from events where kind = 'findings.daily'") == 1
    monkeypatch.setattr(get_settings(), "daily_findings", False)
    assert await run_job() == jobs.SKIPPED


async def test_a_list_that_cannot_be_kept_fails_the_job(ggd, offline, events_unavailable):
    async with events_unavailable():
        with pytest.raises(Exception):
            await run_job()


async def test_the_api_gives_the_list_with_each_status_now(client, anon, ggd, db):
    assert (await anon.get("/api/findings/daily")).status_code == 401
    res = await client.get("/api/findings/daily")
    assert (res.status_code, res.json()) == (200, None)
    await put(repo(ggd, ci="failure"), Event(kind="findings.daily", source="oracle", payload={"day": "soon"}))
    await look_now()
    body = (await client.get("/api/findings/daily")).json()
    assert body["picks"][0]["status"] == "new" and body["written_at"]
    await client.patch(f"/api/findings/{body['picks'][0]['finding_id']}", json={"status": "done"})
    body = (await client.get("/api/findings/daily")).json()
    assert body["picks"][0]["status"] == "done" and "You have dealt with all of them." in body["message"]


async def test_the_rest_is_counted_as_it_is_now(client, ggd, db):
    await put(repo(ggd, ci="failure"), *(Recommendation(
        project_id=ggd, type="bug-fix", severity="low", title=f"Old {n}", rationale="x", status="new") for n in (1, 2, 3)))
    daily, _ = await look_now()
    assert (len(daily.picks), daily.still_open) == (2, 2)
    others = [r["id"] for r in await findings(db) if r["id"] not in {p.finding_id for p in daily.picks}]
    await client.patch(f"/api/findings/{others[0]}", json={"status": "done"})
    body = (await client.get("/api/findings/daily")).json()
    assert body["still_open"] == 1 and "1 more open finding: /recommend" in body["message"]


async def test_austin_shows_the_list(bot, apx, ggd, monkeypatch):  # noqa: F811
    assert "hasn't made a daily list yet" in await send(bot, "/recommend today")
    await put(repo(ggd, ci="failure"))
    await look_now()
    reply = await send(bot, "/recommend Today")
    ref = (await shown()).picks[0].finding_id.hex[:6]
    assert f"1. {ref} [high] GGD: Checks fail on main" in reply
    assert f"- GitHub, read {daily_findings.when(AT)}: checks fail on main" in reply and "Do: Open the failed" in reply
    assert "marked accepted" in await send(bot, f"/recommend {ref} accepted")
    monkeypatch.setattr(get_settings(), "daily_findings", False)
    assert (await send(bot, "/recommend today")).startswith("The daily look is off")


async def test_the_brief_has_today_s_list_only(bot, ggd, db, monkeypatch):  # noqa: F811
    today = datetime.now(daily_findings.zone())
    assert await bot.brief_findings_lines(today) == []
    await put(repo(ggd, ci="failure"))
    await look_now(now=datetime.now(timezone.utc))
    lines = await bot.brief_findings_lines(today)
    assert lines[0] == "Oracle's findings today (1):" and lines[1].endswith("[high] GGD: Checks fail on main")
    assert lines[2].startswith("Do: Open the failed check") and lines[-1] == "With the evidence: /recommend today."
    (early,) = await bot.brief_findings_lines(today + timedelta(days=1))
    assert early.startswith("Oracle's findings: today's aren't there yet, the last are of ")
    monkeypatch.setattr(get_settings(), "daily_findings", False)
    assert await bot.brief_findings_lines(today) == []
    monkeypatch.setattr(get_settings(), "daily_findings", True)
    await db.execute("update recommendations set status = 'done'")
    await db.execute("update repo_activity set ok_at = null")
    await look_now(now=datetime.now(timezone.utc))
    assert await bot.brief_findings_lines(today) == [
        "Oracle's findings: nothing new today (none open). 1 source could not be read."]


async def test_by_hand(ggd, db, capsys, offline):
    await put(repo(ggd, ci="failure"))
    assert await daily_findings._main(SimpleNamespace(show=False, save=False, key="ggd")) == 0
    out = capsys.readouterr().out
    assert "New: [high, 70 points] GGD: Checks fail on main" in out and out.endswith("Nothing was saved.\n")
    assert await findings(db) == [] and await db.fetchval("select count(*) from events where kind = 'findings.daily'") == 0
    assert await daily_findings._main(SimpleNamespace(show=False, save=False, key="ZZZ")) == 1
    assert await daily_findings._main(SimpleNamespace(show=False, save=True, key=None)) == 0
    out = capsys.readouterr().out
    assert "1 made" in out and "In the rules' own words: the local model gave no answer" in out
    assert await daily_findings._main(SimpleNamespace(show=True, save=False, key=None)) == 0
    assert "Checks fail on main" in capsys.readouterr().out


async def test_a_project_without_a_key_is_named(client, db):
    res = await client.post("/api/projects", json={"name": "No key", "type": "saas"})
    loaded = await load()
    assert list(loaded.skipped.values())[0] == [res.json()["apex_id"]]
    await look_now()
    assert "Projects without a key" in [s.source for s in (await shown()).skipped]
    await client.delete(f"/api/projects/{res.json()['id']}")
    assert "Projects without a key" not in [s.source for s in (await shown()).skipped]


def test_evidence_without_a_time_is_apex_s_own():
    assert Evidence("Tasks", "x").at is None


async def test_the_database_holds_no_other_project_s_answers(ggd, client, db):
    """A rejected finding of one project says nothing about another's."""
    res = await client.post("/api/projects", json={"name": "Other", "type": "saas", "key": "OTH", "stage": "live",
                                                   "github_repo": "https://github.com/o/oth"})
    await put(repo(ggd, ci="failure"))
    await look_now()
    await db.execute("update recommendations set status = 'rejected', reviewed_at = now()")
    await put(repo(uuid.UUID(res.json()["id"]), ci="failure", repo="o/oth"))
    await look_now()
    assert [r["key"] for r in await findings(db)] == ["GGD", "OTH"]
    async with AsyncSessionLocal() as session:
        assert len(list(await session.scalars(select(Project)))) == 2
