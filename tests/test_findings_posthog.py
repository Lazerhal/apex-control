"""The findings ingestor's PostHog reader (src/findings_ingest/posthog.py): DIY Cut List's app
funnel over two weeks, turned into findings. PostHog is faked with httpx.MockTransport."""
import asyncio
import json
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import select

from src.config import Settings
from src.db.models import Recommendation
from src.findings_ingest import posthog, run
from src.findings_ingest.sources import REF_PREFIX, SourceError

NOW = datetime(2026, 12, 24, 18, 0, tzinfo=timezone.utc)  # noon in Chicago, a Thursday
TODAY = date(2026, 12, 24)
CHICAGO = ZoneInfo("America/Chicago")
POSTHOG_KEY = "phx_" + "k" * 43
POSTHOG = {"posthog_key": POSTHOG_KEY, "posthog_projects": "DCL=123456"}


def settings(**values) -> Settings:
    base = {"sentry_token": "", "sentry_projects": "", "plausible_url": "", "plausible_key": "",
            "plausible_sites": "", "posthog_key": "", "posthog_projects": "",
            "apex_timezone": "America/Chicago"}
    return Settings(**{**base, **values})


def week(pageviews=0, plans=0, prompts=0, clicks=0, checkouts=0) -> dict[str, int]:
    return {posthog.PAGEVIEW: pageviews, posthog.PLANS: plans, posthog.PROMPTS: prompts,
            posthog.CLICKS: clicks, posthog.CHECKOUTS: checkouts}


def rows(now: dict, before: dict) -> list[list]:
    """PostHog's results for two weeks: one row per week and event that happened."""
    return [[label, event, n] for label, m in (("now", now), ("before", before))
            for event, n in m.items() if n]


class World:
    """Answers PostHog's query calls, and remembers them."""

    def __init__(self, weeks=None, status=None):
        self.weeks = weeks or {}  # project id -> (this week, last week)
        self.status = status or {}
        self.calls = []

    def answer(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        project_id = request.url.path.split("/")[3]
        status = self.status.get(project_id, 200)
        if status != 200:
            return httpx.Response(status, json={"detail": "secret detail " + POSTHOG_KEY})
        now, before = self.weeks[project_id]
        return httpx.Response(200, json={"results": rows(now, before),
                                         "columns": ["span", "event", "n"]})

    def client(self):
        return httpx.AsyncClient(transport=httpx.MockTransport(self.answer))


# ── The query ─────────────────────────────────────────────────────

def test_weeks_are_whole_local_days_in_utc():
    this_week, last_week = posthog.weeks(TODAY)
    assert this_week == (date(2026, 12, 17), date(2026, 12, 23))
    # Midnight in Chicago is 06:00 UTC in December
    assert posthog.bounds(this_week, CHICAGO) == (
        datetime(2026, 12, 17, 6, tzinfo=timezone.utc), datetime(2026, 12, 24, 6, tzinfo=timezone.utc))
    assert posthog.bounds(last_week, CHICAGO)[0] == datetime(2026, 12, 10, 6, tzinfo=timezone.utc)


def test_the_query_holds_only_apex_values():
    this_week, last_week = posthog.weeks(TODAY)
    query = posthog.hogql(posthog.bounds(this_week, CHICAGO), posthog.bounds(last_week, CHICAGO))
    assert "toDateTime('2026-12-17 06:00:00', 'UTC')" in query  # this week starts here
    assert "toDateTime('2026-12-10 06:00:00', 'UTC')" in query  # the two weeks start here
    assert "toDateTime('2026-12-24 06:00:00', 'UTC')" in query  # and end here
    assert "event IN ('$pageview', 'plan_generated', 'upgrade_prompt_shown', 'upgrade_clicked', " \
           "'checkout_started')" in query
    assert query.startswith("SELECT ") and ";" not in query


def test_tallies_read_both_weeks_and_missing_events_as_zero():
    now, before = posthog.tallies({"results": [["now", "$pageview", 120], ["before", "plan_generated", "7"]]})
    assert now == week(pageviews=120)
    assert before == week(plans=7)
    assert posthog.tallies({"results": []}) == (week(), week())


@pytest.mark.parametrize("answer", [
    None, [], {"results": None}, {"results": [["now", "$pageview"]]},
    {"results": [["later", "$pageview", 1]]}, {"results": [["now", "other_event", 1]]},
    {"results": [["now", "$pageview", -1]]}, {"results": [["now", "$pageview", 1.5]]},
    {"results": [["now", "$pageview", None]]}, {"results": [["now", "$pageview", True]]},
    {"results": ["now $pageview 1"]},
    # A query PostHog has not finished: its empty results are not counts of 0
    {"results": [], "query_status": {"complete": False}},
    {"results": [], "query_status": {}}, {"results": [], "query_status": "running"},
    # A failed or cut-short answer, and a pair counted twice
    {"results": [], "error": "query failed"}, {"results": [], "hasMore": True},
    {"results": [["now", "$pageview", 1], ["now", "$pageview", 2]]},
    {"results": [[["now"], "$pageview", 1]]}, {"results": [["now", {"e": 1}, 1]]},
])
def test_tallies_refuse_another_shape(answer):
    with pytest.raises(SourceError):
        posthog.tallies(answer)


# ── Judging two weeks ─────────────────────────────────────────────

@pytest.mark.parametrize("now, before, expected", [
    # Under 50 page views the week before: nothing at all
    (week(0, 0), week(49, 20), []),
    # Page views all but gone: only the critical finding
    (week(5, 0, 0), week(200, 40, 20), [("pageviews", "critical", "bug-fix")]),
    # Page views held up, plans all but gone
    (week(190, 1), week(200, 40), [("plans", "high", "bug-fix")]),
    (week(190, 20), week(200, 40), [("plans", "high", "ux-improvement")]),
    (week(190, 28), week(200, 40), [("plans", "medium", "ux-improvement")]),
    (week(190, 32), week(200, 40), []),
    # Plans fell with the traffic: that is Plausible's finding, not this one
    (week(100, 20), week(200, 40), []),
    # Too few plans the week before to say anything about plans
    (week(190, 0), week(200, 9), []),
    (week(200, 60), week(200, 40), [("plans-up", "low", "traffic-opportunity")]),
    # Checkout share: 50% of 20 prompts to 20% of 20
    (week(200, 40, 20, 8, 4), week(200, 40, 20, 12, 10), [("checkout", "medium", "monetisation")]),
    (week(200, 40, 20, 8, 8), week(200, 40, 20, 12, 10), []),
    # Too few prompts in either week
    (week(200, 40, 9, 0, 0), week(200, 40, 20, 12, 10), []),
    (week(200, 40, 20, 0, 0), week(200, 40, 9, 9, 9), []),
])
def test_judge(now, before, expected):
    drafts = posthog.judge("DCL", "123456", TODAY, now, before)
    assert [(d.ref.split(" ")[2], d.severity, d.type) for d in drafts] == expected
    for d in drafts:
        assert d.source == "posthog" and d.project_key == "DCL"
        assert d.ref == f"posthog 123456 {d.ref.split(' ')[2]} 2026-W52"
        assert d.family == f"posthog 123456 {d.ref.split(' ')[2]} "
        assert d.signals[0].startswith("This week (Dec 17 to Dec 23): ")
        assert d.signals[1].startswith("The week before (Dec 10 to Dec 16): ")


@pytest.mark.parametrize("now, before, expected", [
    (week(190, 20, 20, 8, 4), week(200, 40, 20, 12, 10),
     ["pageviews", "plans-up", "plans", "checkout"]),
    # Plans almost gone last week (under MIN_PLANS): plans aren't judged, so a plans finding
    # still open is not marked quiet as back in range
    (week(200, 1), week(200, 2), ["pageviews"]),
    # Too few prompts in either week: the checkout finding stays as it is
    (week(200, 40, 20, 0, 0), week(200, 40, 9, 9, 9), ["pageviews", "plans-up", "plans"]),
    # Plans fell with the traffic: plans down is Plausible's to say
    (week(100, 20), week(200, 40), ["pageviews", "plans-up"]),
    (week(3, 0), week(200, 40), []),
    (week(200, 40), week(3, 0), ["pageviews"]),
    (week(10), week(10), []),
    # Above the collapse line but under MIN_PAGEVIEWS: the outage finding stays open
    (week(11), week(200), []), (week(49), week(200), []), (week(50), week(200), ["pageviews"]),
])
def test_only_the_kinds_judged_are_covered(now, before, expected):
    assert posthog.compared(now, before) == expected


def test_an_exact_15_point_checkout_drop_is_a_finding():
    # 7 of 10 (70%) to 11 of 20 (55%): exactly 15 points, which a float makes 14.999...
    drafts = posthog.judge("DCL", "123456", TODAY, week(200, 0, 20, 0, 11), week(200, 0, 10, 0, 7))
    assert [d.ref.split(" ")[2] for d in drafts] == ["checkout"]
    assert drafts[0].rationale.startswith("55% of the upgrade prompts")


def test_a_wrong_answer_names_its_project():
    answer = {"results": [["now", "$pageview", "²"]]}
    with pytest.raises(posthog.SourceError, match="count of"):
        posthog.tallies(answer)


async def test_a_bad_answer_from_one_project_still_reads_the_next():
    class Bad(World):
        def answer(self, request):
            if request.url.path.split("/")[3] == "1":
                self.calls.append(request)
                return httpx.Response(200, json={"results": [["before", "$pageview", "²"]]})
            return super().answer(request)
    world = Bad({"2": (week(190, 20), week(200, 40))})
    async with world.client() as client:
        found = await posthog.read(client, settings(posthog_key=POSTHOG_KEY,
                                                    posthog_projects="DCL=1,GGD=2"), NOW)
    assert len(world.calls) == 2 and found.keys == ["GGD"]
    assert found.errors == ["PostHog (project 1): PostHog's count of $pageview was not a whole "
                            "number"]


def test_a_project_list_with_no_pairs_is_not_set_up():
    assert not settings(posthog_key=POSTHOG_KEY, posthog_projects=",").posthog_ready


def test_more_checkouts_than_prompts_never_reads_over_100_percent():
    assert posthog.checkout_rate(week(200, 40, 10, 10, 30)) == 100


# ── Reading ───────────────────────────────────────────────────────

async def test_read_sends_one_read_only_query_with_the_key():
    world = World({"123456": (week(190, 20), week(200, 40))})
    async with world.client() as client:
        found = await posthog.read(client, settings(**POSTHOG), NOW)
    assert found.errors == [] and found.read == 1
    assert found.covered == [("DCL", f"posthog 123456 {kind} ")
                             for kind in ("pageviews", "plans-up", "plans")]
    assert [d.ref for d in found.drafts] == ["posthog 123456 plans 2026-W52"]
    [call] = world.calls
    assert call.method == "POST"
    assert str(call.url) == "https://us.posthog.com/api/projects/123456/query/"
    assert call.headers["authorization"] == f"Bearer {POSTHOG_KEY}"
    body = json.loads(call.content)
    assert body["query"]["kind"] == "HogQLQuery"
    assert body["query"]["query"].startswith("SELECT ")
    # Run before answering, never a status to poll, and given longer than the shared 20 seconds
    assert body["refresh"] == "blocking"
    assert posthog.QUERY_TIMEOUT_SECONDS == 60


def test_a_finished_query_status_is_read():
    answer = {"results": [["now", "$pageview", 5]], "query_status": {"complete": True}}
    assert posthog.tallies(answer)[0][posthog.PAGEVIEW] == 5


async def test_a_slow_query_names_its_wait():
    def slow(request):
        assert request.extensions["timeout"]["read"] == 60
        raise httpx.ReadTimeout("slow")
    async with httpx.AsyncClient(transport=httpx.MockTransport(slow)) as client:
        found = await posthog.read(client, settings(**POSTHOG), NOW)
    assert found.errors == ["PostHog (project 123456) did not answer in 60 seconds"]


async def test_a_project_without_a_baseline_is_read_but_not_covered():
    world = World({"123456": (week(10), week(10))})
    async with world.client() as client:
        found = await posthog.read(client, settings(**POSTHOG), NOW)
    assert found.read == 1 and found.drafts == [] and found.covered == []
    assert found.keys == ["DCL"]


async def test_a_collapse_is_not_a_full_read():
    # Page views all but gone: only the critical finding, and the project is not covered, so
    # its other open findings aren't marked quiet as back in range
    world = World({"123456": (week(3, 0), week(200, 40))})
    async with world.client() as client:
        found = await posthog.read(client, settings(**POSTHOG), NOW)
    assert [d.ref for d in found.drafts] == ["posthog 123456 pageviews 2026-W52"]
    assert found.covered == [] and found.keys == ["DCL"]


async def test_the_week_after_a_collapse_covers_only_the_page_view_finding():
    # The week before was the outage, so there is no baseline; page views are back, so the
    # "almost no page views" finding is over, while plans and checkouts can't be judged yet
    world = World({"123456": (week(200, 40), week(3, 0))})
    async with world.client() as client:
        found = await posthog.read(client, settings(**POSTHOG), NOW)
    assert found.drafts == [] and found.covered == [("DCL", "posthog 123456 pageviews ")]


async def test_slow_projects_stop_before_the_job_runs_out(monkeypatch):
    world = World({"1": (week(190, 20), week(200, 40)), "2": (week(190, 20), week(200, 40))})
    clock = iter([0, 0, posthog.READ_BUDGET_SECONDS])
    monkeypatch.setattr(posthog, "monotonic", lambda: next(clock))
    async with world.client() as client:
        found = await posthog.read(client, settings(posthog_key=POSTHOG_KEY,
                                                    posthog_projects="DCL=1,GGD=2"), NOW)
    assert found.read == 1 and found.keys == ["DCL"] and len(world.calls) == 1
    assert found.errors == ["PostHog (project 2) was not read: this hour's read had used up "
                            "its 300 seconds"]


async def test_the_budget_counts_from_the_start_of_the_hours_read(monkeypatch):
    # Sentry and Plausible took 250 seconds: no PostHog query fits in what is left
    world = World({"123456": (week(190, 20), week(200, 40))})
    monkeypatch.setattr(posthog, "monotonic", lambda: 250)
    async with world.client() as client:
        found = await posthog.read(client, settings(**POSTHOG), NOW, started=0)
    assert found.read == 0 and world.calls == [] and "used up its 300 seconds" in found.errors[0]


async def test_a_call_that_drags_on_is_cut_at_the_whole_calls_limit(monkeypatch):
    # httpx's timeout is for each phase; a reply that trickles in must still stop in time
    async def trickle(request):
        await asyncio.sleep(5)
        return httpx.Response(200, json={"results": []})
    monkeypatch.setattr(posthog, "QUERY_TIMEOUT_SECONDS", 0.05)
    async with httpx.AsyncClient(transport=httpx.MockTransport(trickle)) as client:
        found = await posthog.read(client, settings(**POSTHOG), NOW)
    assert found.errors == ["PostHog (project 123456) did not answer in 0.05 seconds"]


async def test_absent_or_failing():
    world = World({"123456": (week(), week())})
    async with world.client() as client:
        # No key: nothing is read and nothing fails
        found = await posthog.read(client, settings(posthog_projects="DCL=123456"), NOW)
        assert found.read == 0 and found.errors == [] and world.calls == []
        for status, words in ((401, "refused the token (401)"), (404, "no such project"),
                              (400, "did not take the query"), (429, "slow down")):
            world.status["123456"] = status
            found = await posthog.read(client, settings(**POSTHOG), NOW)
            assert found.read == 0 and len(found.errors) == 1
            assert words in found.errors[0]
            assert POSTHOG_KEY not in found.errors[0] and "secret" not in found.errors[0]


async def test_unreachable():
    def refuse(request):
        raise httpx.ConnectError("no route")
    async with httpx.AsyncClient(transport=httpx.MockTransport(refuse)) as client:
        found = await posthog.read(client, settings(**POSTHOG), NOW)
    assert found.errors == ["Could not reach PostHog (project 123456)"]


async def test_eu_projects_use_the_eu_address():
    world = World({"123456": (week(), week())})
    async with world.client() as client:
        await posthog.read(client, settings(posthog_url="https://eu.posthog.com/", **POSTHOG), NOW)
    assert world.calls[0].url.host == "eu.posthog.com"


# ── Saving ────────────────────────────────────────────────────────

@pytest.fixture
async def session():
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as s:
        yield s


async def findings(session):
    session.expire_all()
    return (await session.execute(select(Recommendation).order_by(Recommendation.created_at))
            ).scalars().all()


async def test_posthog_findings_are_saved_once_and_marked_quiet_when_they_stop(client, session):
    res = await client.post("/api/projects", json={"name": "DIY Cut List", "type": "saas",
                                                   "key": "DCL"})
    assert res.status_code == 201, res.text
    world = World({"123456": (week(190, 20), week(200, 40))})
    async with world.client() as c:
        counts = await run.ingest(session, settings(**POSTHOG), client=c, now=NOW)
        assert counts["made"] == 1 and counts["errors"] == []
        assert counts["read"]["posthog"] == 1
        counts = await run.ingest(session, settings(**POSTHOG), client=c,
                                  now=NOW + timedelta(hours=1))
        assert counts["made"] == 0 and counts["unchanged"] == 1
        [row] = await findings(session)
        assert row.type == "ux-improvement" and row.severity == "high" and row.status == "new"
        assert row.supporting_signals[-1] == REF_PREFIX + "posthog 123456 plans 2026-W52"
        # Plans back in the usual range: the open finding is marked quiet, once
        world.weeks["123456"] = (week(200, 39), week(200, 40))
        counts = await run.ingest(session, settings(**POSTHOG), client=c,
                                  now=NOW + timedelta(hours=2))
        assert counts["quieted"] == 1
    [row] = await findings(session)
    assert row.severity == "low"
    assert row.rationale.startswith("Back within the usual range at the last read.")


async def test_an_outage_keeps_the_other_findings_open(client, session):
    res = await client.post("/api/projects", json={"name": "DIY Cut List", "type": "saas",
                                                   "key": "DCL"})
    assert res.status_code == 201, res.text
    world = World({"123456": (week(190, 20), week(200, 40))})
    async with world.client() as c:
        await run.ingest(session, settings(**POSTHOG), client=c, now=NOW)
        # The site goes down: plans fall with it, and their finding is not called recovered
        world.weeks["123456"] = (week(3, 0), week(200, 40))
        counts = await run.ingest(session, settings(**POSTHOG), client=c,
                                  now=NOW + timedelta(hours=1))
    assert counts["made"] == 1 and counts["quieted"] == 0
    rows = {r.supporting_signals[-1].split(" ")[3]: r for r in await findings(session)}
    assert rows["plans"].severity == "high"
    assert rows["pageviews"].severity == "critical"


@pytest.mark.parametrize("weeks", [(week(5), week(200)), (week(10), week(10))])
async def test_a_posthog_key_with_no_live_project_fails_the_job(session, weeks):
    # With a finding, and with none (no baseline): either way the key is reported
    world = World({"123456": weeks})
    async with world.client() as c:
        counts = await run.ingest(session, settings(**POSTHOG), client=c, now=NOW)
    assert counts["made"] == 0
    assert counts["errors"] == ["no live project with the key DCL "
                                "(SENTRY_PROJECTS, PLAUSIBLE_SITES or POSTHOG_PROJECTS)"]


def test_the_job_runs_with_only_posthog_set_up():
    assert run.is_set_up(settings(**POSTHOG))
    assert not run.is_set_up(settings(posthog_projects="DCL=123456"))
    assert not run.is_set_up(settings(findings_ingest=False, **POSTHOG))


# ── Settings ──────────────────────────────────────────────────────

def test_settings_list_posthog_projects():
    s = settings(posthog_key=POSTHOG_KEY, posthog_projects=" DCL=123456 , GGD=7")
    assert s.posthog_project_list == [("DCL", "123456"), ("GGD", "7")]
    assert s.posthog_ready and s.posthog_url == "https://us.posthog.com"
    assert not settings().posthog_ready
    assert not settings(posthog_key=POSTHOG_KEY).posthog_ready


@pytest.mark.parametrize("values", [
    {"posthog_projects": "DCL=abc"},
    {"posthog_projects": "DCL=0123"},
    {"posthog_projects": "DCL=123/../456"},
    {"posthog_projects": "dcl=123456"},
    {"posthog_projects": "DCL=123456,GGD=123456"},
    {"posthog_projects": "DCL=1,DCL=2"},
    {"posthog_projects": "DCL=1234567890123"},
    {"posthog_url": "ftp://us.posthog.com"},
    {"posthog_url": "https://us.posthog.com/?x=1"},
    {"posthog_url": "https://user:pw@us.posthog.com"},
    {"posthog_key": "two words"},
])
def test_settings_refuse_bad_posthog_values(values):
    with pytest.raises(ValidationError):
        settings(**values)


def test_posthog_keys_are_hidden_from_grok():
    from src.grok_guard import SECRET_SHAPES
    assert SECRET_SHAPES.search(f"POSTHOG_KEY={POSTHOG_KEY}")
    assert not SECRET_SHAPES.search("phx_short")
