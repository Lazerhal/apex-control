"""Sentinel's findings ingestor (src/findings_ingest): Sentry issues and Plausible traffic turned
into findings. Sentry and Plausible are faked with httpx.MockTransport."""
import json
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import select

from src.config import Settings
from src.db.models import Recommendation
from src.findings_ingest import plausible, run, sentry
from src.findings_ingest.sources import REF_PREFIX, SourceError
from src.findings_ingest.store import save

NOW = datetime(2026, 12, 24, 18, 0, tzinfo=timezone.utc)  # noon in Chicago, a Thursday
SENTRY_TOKEN = "sntryu_" + "a" * 40
PLAUSIBLE_KEY = "p" * 40


def settings(**values) -> Settings:
    base = {"sentry_token": "", "sentry_projects": "", "plausible_url": "", "plausible_key": "",
            "plausible_sites": "", "posthog_key": "", "posthog_projects": "",
            "apex_timezone": "America/Chicago"}
    return Settings(**{**base, **values})


def issue(issue_id="4001", title="TypeError: x is undefined", level="error", events=12,
          users=3, substatus="ongoing", first_seen="2026-12-01T10:00:00Z",
          last_seen="2026-12-24T17:55:00Z", **more):
    return {"id": issue_id, "shortId": f"GGD-{issue_id[-2:]}", "title": title,
            "culprit": "app/page.tsx in render", "level": level, "status": "unresolved",
            "substatus": substatus, "count": str(events), "userCount": users,
            "firstSeen": first_seen, "lastSeen": last_seen, "isUnhandled": False,
            "stats": {"24h": [[1766534400, events - 2], [1766538000, 2]]},
            "lifetime": {"count": str(events * 10)},
            "permalink": "https://elsewhere.example/never-used", **more}


class World:
    """Answers Sentry's and Plausible's calls, and remembers them."""

    def __init__(self, sentry_issues=None, sentry_status=None, weeks=None, plausible_status=None,
                 sources=None):
        self.sentry_issues = sentry_issues or {}
        self.sentry_status = sentry_status or {}
        self.weeks = weeks or {}  # site -> (this week's metrics, last week's)
        self.plausible_status = plausible_status or {}
        self.sources = sources or {}
        self.calls = []

    def answer(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if request.url.host == "sentry.io":
            slug = request.url.path.split("/")[5]
            status = self.sentry_status.get(slug, 200)
            if status != 200:
                return httpx.Response(status, json={"detail": "secret detail " + SENTRY_TOKEN})
            return httpx.Response(200, json=self.sentry_issues.get(slug, []))
        body = json.loads(request.content)
        site = body["site_id"]
        status = self.plausible_status.get(site, 200)
        if status != 200:
            return httpx.Response(status, json={"error": "nope"})
        if body.get("dimensions"):
            return httpx.Response(200, json={"results": [
                {"dimensions": [name], "metrics": [n]} for name, n in self.sources.get(site, [])]})
        this_week, last_week = self.weeks[site]
        start = body["date_range"][0]
        values = this_week if start == "2026-12-17" else last_week
        return httpx.Response(200, json={"results": [] if values is None else
                                         [{"metrics": values, "dimensions": []}]})

    def client(self):
        return httpx.AsyncClient(transport=httpx.MockTransport(self.answer))


@pytest.fixture
async def session():
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as s:
        yield s


async def new_project(client, name, key):
    res = await client.post("/api/projects", json={"name": name, "type": "saas", "key": key})
    assert res.status_code == 201, res.text
    return res.json()


async def ingest(session, world, now=NOW, **values):
    async with world.client() as client:
        return await run.ingest(session, settings(**values), client=client, now=now)


SENTRY = {"sentry_token": SENTRY_TOKEN, "sentry_projects": "GGD=hal-builds/geargamedaily"}
SENTRY_BOTH = {"sentry_token": SENTRY_TOKEN,
               "sentry_projects": "GGD=hal-builds/geargamedaily,DCL=hal-builds/diycutlist-backend"}
PLAUSIBLE = {"plausible_url": "https://plausible.example.com", "plausible_key": PLAUSIBLE_KEY,
             "plausible_sites": "GGD=geargamedaily.com"}


async def findings(session):
    session.expire_all()
    return (await session.execute(select(Recommendation).order_by(Recommendation.created_at))
            ).scalars().all()


# ── Ranking ───────────────────────────────────────────────────────

@pytest.mark.parametrize("args, expected", [
    (("fatal", 1, 1, None, False, True), "critical"),
    (("error", 1000, 0, None, False, False), "critical"),
    (("error", 5, 100, None, True, False), "critical"),
    # Sentry's user count reaches past the 24 hours: it ranks only a new issue
    (("error", 5, 100, None, False, False), "medium"),
    (("error", 5, 20, None, True, False), "high"),
    (("error", 5, 1, "regressed", False, False), "high"),
    (("error", 5, 1, "escalating", False, False), "high"),
    (("error", 10, 1, None, True, False), "high"),
    (("error", 9, 1, None, True, False), "medium"),
    (("error", 100, 0, None, False, False), "high"),
    (("error", 5, 20, None, False, False), "medium"),
    (("error", 5, 2, "ongoing", False, False), "medium"),
    (("warning", 5, 2, None, False, True), "medium"),
    (("warning", 5, 2, None, False, False), "low"),
    (("info", 50, 2, None, False, False), "low"),
])
def test_sentry_rank(args, expected):
    assert sentry.rank(*args) == expected


def test_sentry_draft_reads_the_issue_and_builds_its_own_link():
    d = sentry.draft("GGD", "hal-builds", "geargamedaily", issue(), "https://sentry.io", NOW)
    assert d.ref == "sentry hal-builds/geargamedaily/4001" and d.type == "bug-fix" and d.severity == "medium"
    assert d.title == "Sentry: TypeError: x is undefined"
    assert "Sentry counted 12 events of this error" in d.rationale  # users are not all today's
    assert "Users affected: 3 (Sentry's count, not only today)" in d.signals
    assert "Events in the last 24 hours: 12 (120 in all)" in d.signals
    assert "https://hal-builds.sentry.io/issues/4001/" in d.signals
    assert not any("elsewhere.example" in s for s in d.signals)  # never the answer's link
    assert d.all_signals()[-1] == REF_PREFIX + "sentry hal-builds/geargamedaily/4001"
    new = sentry.draft("GGD", "hal-builds", "geargamedaily", issue(
        first_seen="2026-12-24T09:00:00Z"), "https://sentry.io", NOW)
    assert "12 events for 3 users" in new.rationale
    assert "Users affected: 3 (all in the last 24 hours)" in new.signals
    # Self-hosted Sentry gets its own address
    d = sentry.draft("GGD", "acme", "web", issue(), "https://sentry.acme.test", NOW)
    assert "https://sentry.acme.test/organizations/acme/issues/4001/" in d.signals


def test_sentry_draft_skips_quiet_issues_and_refuses_odd_ones():
    quiet = issue(events=0)
    quiet["stats"] = {"24h": [[1, 0], [2, 0]]}
    assert sentry.draft("GGD", "o", "p", quiet, "https://sentry.io", NOW) is None
    bad = issue()
    bad["stats"] = {"24h": [[1, 5], [2, "x"]]}
    # Without 24h stats there is no count for the window: the issue's own count is not one
    for odd in ({**issue(), "id": "../1"}, "not an issue", {**issue(), "stats": {}}, bad):
        with pytest.raises(sentry.Unreadable):
            sentry.draft("GGD", "o", "p", odd, "https://sentry.io", NOW)


def test_sentry_counts_sent_as_text_add_up():
    text = issue()
    text["stats"] = {"24h": [[1, "7"], [2, "5"]]}
    assert sentry.events_in_window(text) == 12


def test_sentry_draft_says_why_it_is_urgent():
    new = sentry.draft("GGD", "o", "p", issue(events=40, first_seen="2026-12-24T09:00:00Z",
                                              substatus="new"), "https://sentry.io", NOW)
    assert new.severity == "high" and "first happened in the last 24 hours" in new.rationale
    back = sentry.draft("GGD", "o", "p", issue(substatus="regressed"), "https://sentry.io", NOW)
    assert back.severity == "high" and back.regressed and "came back" in back.rationale
    # Control characters and long titles are cleaned before they are stored
    odd = sentry.draft("GGD", "o", "p", issue(title="Boom\n\x00" + "x" * 400),
                       "https://sentry.io", NOW)
    assert "\n" not in odd.title and "\x00" not in odd.title and len(odd.title) <= 200


async def test_sentry_read_asks_for_unresolved_issues_of_the_last_day():
    world = World({"geargamedaily": [issue()]})
    async with world.client() as client:
        found = await sentry.read(client, settings(**SENTRY_BOTH), NOW)
    assert found.read == 2 and not found.errors and len(found.drafts) == 1
    assert found.covered == [("GGD", "sentry hal-builds/geargamedaily/"),
                             ("DCL", "sentry hal-builds/diycutlist-backend/")]


async def test_sentry_odd_issue_is_skipped_not_the_project(monkeypatch):
    real = sentry.draft

    def draft(key, org, slug, issue, *rest):
        if issue["id"] == "4002":
            raise TypeError("an answer in another shape")
        return real(key, org, slug, issue, *rest)
    monkeypatch.setattr(sentry, "draft", draft)
    world = World({"geargamedaily": [issue("4001"), issue("4002")]})
    async with world.client() as client:
        found = await sentry.read(client, settings(**SENTRY), NOW)
    assert [d.ref for d in found.drafts] == ["sentry hal-builds/geargamedaily/4001"]
    assert not found.errors


async def test_sentry_project_with_an_unreadable_issue_is_not_read_whole():
    odd = issue("4002")
    odd["stats"] = {}
    world = World({"geargamedaily": [issue("4001"), odd]})
    async with world.client() as client:
        found = await sentry.read(client, settings(**SENTRY), NOW)
    assert [d.ref for d in found.drafts] == ["sentry hal-builds/geargamedaily/4001"]
    assert found.covered == [] and not found.errors


async def test_sentry_project_with_a_full_page_is_not_read_whole(monkeypatch):
    monkeypatch.setattr(sentry, "SENTRY_ISSUES", 2)
    world = World({"geargamedaily": [issue("4001"), issue("4002")]})
    async with world.client() as client:
        found = await sentry.read(client, settings(**SENTRY), NOW)
    assert ("GGD", "sentry hal-builds/geargamedaily/") not in found.covered
    first = world.calls[0]
    assert first.method == "GET"
    # The project by its slug in the path: the organization's endpoint wants its numeric id
    assert first.url.path == "/api/0/projects/hal-builds/geargamedaily/issues/"
    assert first.url.params["query"] == "is:unresolved lastSeen:-24h"
    assert first.url.params["statsPeriod"] == "24h"
    assert first.headers["authorization"] == f"Bearer {SENTRY_TOKEN}"


async def test_sentry_read_failure_is_one_project_and_never_quotes_the_answer():
    world = World({"diycutlist-backend": [issue("5001")]}, sentry_status={"geargamedaily": 404})
    async with world.client() as client:
        found = await sentry.read(client, settings(**SENTRY_BOTH), NOW)
    assert found.read == 1 and [d.project_key for d in found.drafts] == ["DCL"]
    [error] = found.errors
    assert "hal-builds/geargamedaily" in error and "404" in error
    assert SENTRY_TOKEN not in error and "secret detail" not in error


async def test_sentry_off_without_settings():
    world = World()
    async with world.client() as client:
        found = await sentry.read(client, settings(sentry_projects=SENTRY["sentry_projects"]), NOW)
    assert found.read == 0 and not world.calls


# ── Plausible ─────────────────────────────────────────────────────

def week(visitors, pageviews=None, bounce=50.0, duration=90):
    return [visitors, pageviews if pageviews is not None else visitors * 2, bounce, duration]


def metrics(values):
    return dict(zip(plausible.METRICS, map(float, values)))


TODAY = date(2026, 12, 24)


def test_plausible_weeks_are_whole_days_up_to_yesterday():
    assert plausible.weeks(TODAY) == ((date(2026, 12, 17), date(2026, 12, 23)),
                                      (date(2026, 12, 10), date(2026, 12, 16)))
    assert plausible.week_key(date(2026, 12, 23)) == "2026-W52"


@pytest.mark.parametrize("now, before, expected", [
    (week(2), week(200), [("critical", "bug-fix")]),
    (week(100), week(200), [("high", "traffic-opportunity")]),
    (week(140), week(200), [("medium", "traffic-opportunity")]),
    (week(160), week(200), []),
    (week(320), week(200), [("low", "traffic-opportunity")]),
    (week(200, bounce=70), week(200, bounce=50), [("medium", "ux-improvement")]),
    (week(0), week(49), []),  # too small to say anything
])
def test_plausible_judge(now, before, expected):
    drafts = plausible.judge("GGD", "geargamedaily.com", TODAY, metrics(now), metrics(before))
    assert [(d.severity, d.type) for d in drafts] == expected
    for d in drafts:
        assert d.ref.startswith(d.family) and d.ref.endswith("2026-W52")
        assert any(s.startswith("This week (Dec 17 to Dec 23)") for s in d.signals)


async def test_plausible_read_compares_the_two_weeks_and_adds_top_sources():
    world = World(weeks={"geargamedaily.com": (week(90), week(200))},
                  sources={"geargamedaily.com": [("Google", 50), ("Direct / None", 30)]})
    async with world.client() as client:
        found = await plausible.read(client, settings(**PLAUSIBLE), NOW)
    assert found.read == 1 and not found.errors
    [d] = found.drafts
    assert d.severity == "high" and "55% fewer" in d.rationale
    assert "Top sources this week: Google 50, Direct / None 30" in d.signals
    bodies = [json.loads(c.content) for c in world.calls]
    assert [b["date_range"] for b in bodies[:2]] == [["2026-12-17", "2026-12-23"],
                                                     ["2026-12-10", "2026-12-16"]]
    assert all(c.method == "POST" and c.url.path == "/api/v2/query" for c in world.calls)
    assert world.calls[0].headers["authorization"] == f"Bearer {PLAUSIBLE_KEY}"


async def test_plausible_site_with_no_visits_at_all_reads_as_zero():
    world = World(weeks={"geargamedaily.com": (None, week(300))})
    async with world.client() as client:
        found = await plausible.read(client, settings(**PLAUSIBLE), NOW)
    assert [d.severity for d in found.drafts] == ["critical"]


async def test_plausible_absent_or_failing():
    world = World()
    async with world.client() as client:
        # Not set up yet: nothing is called, nothing fails
        found = await plausible.read(client, settings(plausible_sites="GGD=geargamedaily.com"), NOW)
        assert found.read == 0 and not found.errors and not world.calls
        world.plausible_status["geargamedaily.com"] = 401
        found = await plausible.read(client, settings(**PLAUSIBLE), NOW)
    assert found.errors == ["Plausible (geargamedaily.com) refused the token (401)"]


@pytest.mark.parametrize("values", [["unavailable", 0, None, None], [None, 0, 0, 0],
                                    [-5, 0, 0, 0], [100, 200, "x", 0],
                                    # A null rate counts as 0 only with no visitors
                                    [100, 200, None, 60], [100, 200, 40, None]])
async def test_plausible_numbers_that_are_not_numbers_are_an_error(values):
    world = World(weeks={"geargamedaily.com": (values, week(200))})
    async with world.client() as client:
        found = await plausible.read(client, settings(**PLAUSIBLE), NOW)
    assert found.drafts == [] and found.covered == [] and len(found.errors) == 1


async def test_plausible_no_visits_reads_null_rates_as_zero():
    world = World(weeks={"geargamedaily.com": ([0, 0, None, None], week(200))})
    async with world.client() as client:
        found = await plausible.read(client, settings(**PLAUSIBLE), NOW)
    assert [d.severity for d in found.drafts] == ["critical"] and not found.errors


async def test_plausible_unreachable():
    def down(request):
        raise httpx.ConnectError("refused")
    async with httpx.AsyncClient(transport=httpx.MockTransport(down)) as client:
        found = await plausible.read(client, settings(**PLAUSIBLE), NOW)
    assert found.errors == ["Could not reach Plausible (geargamedaily.com)"]


# ── Saving ────────────────────────────────────────────────────────

async def test_findings_are_made_once_and_kept_up_to_date(client, session):
    ggd = await new_project(client, "GearGame Daily", "GGD")
    world = World({"geargamedaily": [issue(events=12)]},
                  weeks={"geargamedaily.com": (week(100), week(200))})
    counts = await ingest(session, world, **SENTRY, **PLAUSIBLE)
    assert counts["made"] == 2 and counts["errors"] == []
    world.sentry_issues["geargamedaily"] = [issue(events=150)]
    counts = await ingest(session, world, now=NOW + timedelta(hours=1), **SENTRY, **PLAUSIBLE)
    assert counts["made"] == 0 and counts["updated"] == 1 and counts["unchanged"] == 1
    rows = await findings(session)
    assert len(rows) == 2 and {str(r.project_id) for r in rows} == {ggd["id"]}
    error = next(r for r in rows if r.type == "bug-fix")
    assert error.severity == "high" and error.status == "new"
    assert "150 events" in error.rationale
    # The Findings page lists them, most severe first
    res = await client.get("/api/findings")
    assert res.status_code == 200
    assert [f["severity"] for f in res.json()] == ["high", "high"]
    assert all(f["project"]["key"] == "GGD" for f in res.json())


async def test_hunters_marks_are_kept(client, session):
    await new_project(client, "GearGame Daily", "GGD")
    world = World({"geargamedaily": [issue("4001"), issue("4002")]})
    await ingest(session, world, **SENTRY)
    first, second = sorted(await findings(session), key=lambda r: r.title + r.rationale)
    ids = {r.supporting_signals[-1]: r.id for r in (first, second)}
    rejected = ids[REF_PREFIX + "sentry hal-builds/geargamedaily/4001"]
    accepted = ids[REF_PREFIX + "sentry hal-builds/geargamedaily/4002"]
    assert (await client.patch(f"/api/findings/{rejected}", json={"status": "rejected"})).status_code == 200
    assert (await client.patch(f"/api/findings/{accepted}", json={"status": "accepted"})).status_code == 200
    world.sentry_issues["geargamedaily"] = [issue("4001", events=5000), issue("4002", events=5000)]
    counts = await ingest(session, world, **SENTRY)
    assert counts["left"] == 1 and counts["updated"] == 1
    rows = {r.id: r for r in await findings(session)}
    assert rows[rejected].status == "rejected" and rows[rejected].severity == "medium"
    assert rows[accepted].status == "accepted" and rows[accepted].severity == "critical"


async def test_done_error_comes_back_only_when_it_keeps_happening(client, session):
    await new_project(client, "GearGame Daily", "GGD")
    world = World({"geargamedaily": [issue()]})
    await ingest(session, world, **SENTRY)
    [row] = await findings(session)
    assert (await client.patch(f"/api/findings/{row.id}", json={"status": "done"})).status_code == 200
    [row] = await findings(session)
    done_at = row.reviewed_at
    # Events soon after it was marked done (a deploy still going out): left as done
    world.sentry_issues["geargamedaily"] = [issue(last_seen=(done_at + timedelta(hours=2)).isoformat())]
    counts = await ingest(session, world, **SENTRY)
    assert counts["left"] == 1 and counts["reopened"] == 0
    # Still happening a day later: new again
    world.sentry_issues["geargamedaily"] = [issue(last_seen=(done_at + timedelta(hours=25)).isoformat())]
    counts = await ingest(session, world, **SENTRY)
    assert counts["reopened"] == 1
    [row] = await findings(session)
    assert row.status == "new" and row.reviewed_at is None and "came back after" in row.rationale


async def test_regressed_error_comes_back_at_once(client, session):
    await new_project(client, "GearGame Daily", "GGD")
    world = World({"geargamedaily": [issue()]})
    await ingest(session, world, **SENTRY)
    [row] = await findings(session)
    await client.patch(f"/api/findings/{row.id}", json={"status": "done"})
    [row] = await findings(session)
    world.sentry_issues["geargamedaily"] = [issue(
        substatus="regressed", last_seen=(row.reviewed_at + timedelta(minutes=30)).isoformat())]
    assert (await ingest(session, world, **SENTRY))["reopened"] == 1


async def test_plausible_finding_of_an_earlier_week_is_updated_not_doubled(client, session):
    await new_project(client, "GearGame Daily", "GGD")
    await ingest(session, World(weeks={"geargamedaily.com": (week(140), week(200))}), **PLAUSIBLE)

    def next_week(request):  # a week later: this week starts Dec 24, and visitors fell further
        body = json.loads(request.content)
        values = week(90) if body["date_range"][0] == "2026-12-24" else week(200)
        return httpx.Response(200, json={"results": [{"metrics": values, "dimensions": []}]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(next_week)) as c:
        counts = await run.ingest(session, settings(**PLAUSIBLE), client=c,
                                  now=NOW + timedelta(days=7))
    assert counts["made"] == 0 and counts["updated"] == 1
    [row] = await findings(session)
    assert row.severity == "high" and row.supporting_signals[-1].endswith("2026-W53")


async def test_unknown_project_key_fails_the_run_but_saves_the_rest(client, session):
    await new_project(client, "GearGame Daily", "GGD")
    # DCL's Sentry project has no issues today: its missing project is still reported
    world = World({"geargamedaily": [issue("4001")]})
    counts = await ingest(session, world, **SENTRY_BOTH)
    assert counts["made"] == 1 and counts["unknown_projects"] == ["DCL"]
    assert counts["errors"] == ["no live project with the key DCL (SENTRY_PROJECTS, "
                                "PLAUSIBLE_SITES or POSTHOG_PROJECTS)"]


async def test_a_removed_projects_key_in_the_settings_is_no_mistake(client, session, db):
    await new_project(client, "GearGame Daily", "GGD")
    await new_project(client, "DIY Cutlist", "DCL")
    await db.execute("update projects set deleted_at = now() where key = 'DCL'")
    world = World({"geargamedaily": [issue("4001")]}, sentry_status={"diycutlist-backend": 403})
    counts = await ingest(session, world, **{
        **SENTRY_BOTH, **PLAUSIBLE, "plausible_sites": "DCL=diycutlist.com", "posthog_key": "phx_" + "a" * 43,
        "posthog_projects": "DCL=123"})
    assert counts["made"] == 1 and counts["unknown_projects"] == counts["errors"] == []
    assert counts["read"] == {"sentry": 1, "plausible": 0, "posthog": 0}
    assert len(world.calls) == 1  # nothing is asked about it


async def test_a_dry_run_asks_nothing_about_a_removed_project(client, db, monkeypatch, capsys):
    await new_project(client, "GearGame Daily", "GGD")
    await db.execute("update projects set deleted_at = now()")
    monkeypatch.setattr(run, "get_settings", lambda: settings(**SENTRY))
    await run._main(["--dry-run"])  # a read would fail: there is no Sentry here
    assert "Read 0 Sentry project(s)" in capsys.readouterr().out


async def test_save_with_nothing_to_save(session):
    assert (await save(session, []))["made"] == 0


async def test_new_finding_is_an_event(client, session):
    await new_project(client, "GearGame Daily", "GGD")
    await ingest(session, World({"geargamedaily": [issue()]}), **SENTRY)
    res = await client.get("/api/events", params={"kind": "finding.created"})
    assert res.status_code == 200, res.text
    assert any(e["payload"]["source"] == "sentry" and e["module"] == "sentinel"
               for e in res.json())


async def test_stopped_error_is_marked_quiet_and_wakes_up_again(client, session):
    await new_project(client, "GearGame Daily", "GGD")
    world = World({"geargamedaily": [issue("4001", events=150), issue("4002")]})
    await ingest(session, world, **SENTRY)
    # 4001 has stopped: the project was read whole and it is not there
    world.sentry_issues["geargamedaily"] = [issue("4002")]
    counts = await ingest(session, world, now=NOW + timedelta(hours=1), **SENTRY)
    assert counts["quieted"] == 1
    rows = {r.supporting_signals[-1]: r for r in await findings(session)}
    stopped = rows[REF_PREFIX + "sentry hal-builds/geargamedaily/4001"]
    assert stopped.severity == "low" and stopped.status == "new"
    assert stopped.rationale.startswith("No events in the last 24 hours at the last read")
    assert "Quiet at the last read (2026-12-24 19:00 UTC)" in stopped.supporting_signals
    # Marked once, not again each run
    counts = await ingest(session, world, now=NOW + timedelta(hours=2), **SENTRY)
    assert counts["quieted"] == 0
    # It starts again: the draft brings it all back
    world.sentry_issues["geargamedaily"] = [issue("4001", events=150), issue("4002")]
    await ingest(session, world, now=NOW + timedelta(hours=3), **SENTRY)
    rows = {r.supporting_signals[-1]: r for r in await findings(session)}
    back = rows[REF_PREFIX + "sentry hal-builds/geargamedaily/4001"]
    assert back.severity == "high" and not any(s.startswith("Quiet") for s in back.supporting_signals)


async def test_nothing_is_marked_quiet_when_the_read_failed_or_was_partial(client, session, monkeypatch):
    await new_project(client, "GearGame Daily", "GGD")
    world = World({"geargamedaily": [issue("4001"), issue("4002")]})
    await ingest(session, world, **SENTRY)
    world.sentry_status["geargamedaily"] = 500
    assert (await ingest(session, world, **SENTRY))["quieted"] == 0
    world.sentry_status.clear()
    monkeypatch.setattr(sentry, "SENTRY_ISSUES", 1)
    world.sentry_issues["geargamedaily"] = [issue("4002")]
    assert (await ingest(session, world, **SENTRY))["quieted"] == 0


async def test_recovered_traffic_is_marked_quiet(client, session):
    await new_project(client, "GearGame Daily", "GGD")
    world = World(weeks={"geargamedaily.com": (week(100), week(200))})
    await ingest(session, world, **PLAUSIBLE)
    world.weeks["geargamedaily.com"] = (week(190), week(200))
    counts = await ingest(session, world, now=NOW + timedelta(hours=1), **PLAUSIBLE)
    assert counts["quieted"] == 1
    [row] = await findings(session)
    assert row.severity == "low" and row.rationale.startswith("Back within the usual range")


async def test_outage_that_lasts_is_not_called_recovered(client, session):
    await new_project(client, "GearGame Daily", "GGD")
    world = World(weeks={"geargamedaily.com": (week(0), week(200))})
    await ingest(session, world, **PLAUSIBLE)
    # A week on, both weeks are empty: nothing to compare, so the finding is left as it is
    world.weeks["geargamedaily.com"] = (week(0), week(0))
    counts = await ingest(session, world, now=NOW + timedelta(hours=1), **PLAUSIBLE)
    assert counts["quieted"] == 0
    [row] = await findings(session)
    assert row.severity == "critical"


async def test_two_runs_at_once_make_one_finding(client):
    import asyncio
    from src.db.session import AsyncSessionLocal
    await new_project(client, "GearGame Daily", "GGD")

    async def one():
        async with AsyncSessionLocal() as s:
            return await ingest(s, World({"geargamedaily": [issue()]}), **SENTRY)
    first, second = await asyncio.gather(one(), one())
    assert sorted([first["made"], second["made"]]) == [0, 1]
    async with AsyncSessionLocal() as s:
        assert len(await findings(s)) == 1


async def test_a_mark_made_during_a_run_is_kept(client, session):
    """A status Hunter sets while the ingestor holds the rows waits for its commit, then wins."""
    import asyncio
    await new_project(client, "GearGame Daily", "GGD")
    world = World({"geargamedaily": [issue()]})
    await ingest(session, world, **SENTRY)
    [row] = await findings(session)
    await session.commit()
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as holder:
        # Hold the rows as save() does, then mark the finding from the API meanwhile
        await holder.execute(select(Recommendation).with_for_update())
        patch = asyncio.create_task(client.patch(f"/api/findings/{row.id}",
                                                 json={"status": "rejected"}))
        await asyncio.sleep(0.3)
        assert not patch.done()
        await holder.commit()
    assert (await patch).status_code == 200
    world.sentry_issues["geargamedaily"] = [issue(events=5000)]
    assert (await ingest(session, world, **SENTRY))["left"] == 1
    [row] = await findings(session)
    assert row.status == "rejected" and row.severity == "medium"


# ── The job ───────────────────────────────────────────────────────

async def test_job_does_nothing_until_set_up(monkeypatch):
    called = []
    monkeypatch.setattr(run, "ingest", lambda *a, **k: called.append(a))
    monkeypatch.setattr(run, "get_settings", lambda: settings())
    await run.run_job()
    monkeypatch.setattr(run, "get_settings", lambda: settings(**SENTRY, findings_ingest=False))
    await run.run_job()
    assert called == []


async def test_job_fails_naming_what_failed(monkeypatch):
    async def ingest(db, s):
        return {"made": 0, "reopened": 0, "errors": ["Sentry (hal-builds/x) answered 500"]}
    monkeypatch.setattr(run, "ingest", ingest)
    monkeypatch.setattr(run, "get_settings", lambda: settings(**SENTRY))
    with pytest.raises(SourceError, match="hal-builds/x"):
        await run.run_job()


def test_job_is_scheduled():
    from src.scheduler.jobs import JOBS
    [spec] = [s for s in JOBS if s.id == "findings-ingest"]
    assert spec.module == "sentinel" and spec.timeout_seconds <= 600


# ── Settings ──────────────────────────────────────────────────────

def test_settings_lists():
    s = settings(sentry_token=SENTRY_TOKEN, sentry_projects=(
        "DCL=hal-builds/diycutlist-backend, DCL=hal-builds/diycutlist-frontend"),
        plausible_url="https://plausible.example.com/", plausible_key=PLAUSIBLE_KEY,
        plausible_sites="GGD=geargamedaily.com,DCL=diycutlist.com")
    assert s.sentry_project_list == [("DCL", "hal-builds", "diycutlist-backend"),
                                     ("DCL", "hal-builds", "diycutlist-frontend")]
    assert s.plausible_site_list == [("GGD", "geargamedaily.com"), ("DCL", "diycutlist.com")]
    assert s.plausible_url == "https://plausible.example.com"
    assert settings(plausible_url="http://127.0.0.1:8000").plausible_url == "http://127.0.0.1:8000"
    assert s.sentry_ready and s.plausible_ready
    assert not settings().sentry_ready and not settings().plausible_ready


@pytest.mark.parametrize("values", [
    {"sentry_projects": "GGD=geargamedaily"},
    {"sentry_projects": "ggd=hal-builds/geargamedaily"},
    {"sentry_projects": "GGD=hal-builds/geargamedaily,DCL=hal-builds/geargamedaily"},
    {"plausible_sites": "GGD=https://geargamedaily.com"},
    {"plausible_sites": "GGD=a.com,DCL=A.com"},
    {"plausible_url": "ftp://plausible.example.com"},
    {"plausible_url": "https://user:pw@plausible.example.com"},
    {"sentry_url": "https://sentry.io/?x=1"},
    {"sentry_url": "https://sentry.example.com:bad"},
    {"plausible_url": "https://plausible.example.com:99999"},
    {"sentry_token": "two words here"},
])
def test_settings_refuse_bad_values(values):
    with pytest.raises(ValidationError):
        settings(**values)


def test_settings_errors_never_show_the_token():
    with pytest.raises(ValidationError) as e:
        settings(sentry_token="secret token value")
    assert "secret token value" not in str(e.value)


# ── The Findings page's check line ───────────────────────────────

async def test_check_says_how_the_last_run_went(client, session, monkeypatch):
    from src.api.routers import findings as router
    from src.db.models import JobsRegistry, SchedulerJob
    monkeypatch.setattr(router, "get_settings", lambda: settings(**SENTRY_BOTH, **PLAUSIBLE))
    res = await client.get("/api/findings/check")
    assert res.status_code == 200, res.text
    body = res.json()
    # Never ran: no row yet
    assert body["last_run"] is None and body["last_result"] is None and body["next_run"] is None
    assert body["enabled"] is True
    assert body["sentry"] == {"on": True, "count": 2}
    assert body["plausible"] == {"on": True, "count": 1}

    session.add(JobsRegistry(apscheduler_id="findings-ingest", name="Findings",
                             last_run=NOW, last_result="ok", last_error=None))
    session.add(SchedulerJob(id="findings-ingest", next_run_time=(NOW + timedelta(hours=1)).timestamp(),
                             job_state=b""))
    await session.commit()
    body = (await client.get("/api/findings/check")).json()
    assert body["last_result"] == "ok"
    assert datetime.fromisoformat(body["last_run"]) == NOW
    assert datetime.fromisoformat(body["next_run"]) == NOW + timedelta(hours=1)
    assert "last_error" not in body


async def test_check_while_running_says_how_the_run_before_ended(client, session, monkeypatch):
    from src.api.routers import findings as router
    from src.db.models import Event, JobsRegistry
    monkeypatch.setattr(router, "get_settings", lambda: settings(**SENTRY))
    session.add(JobsRegistry(apscheduler_id="findings-ingest", name="Findings",
                             last_run=NOW, last_result="running"))
    await session.commit()
    assert (await client.get("/api/findings/check")).json()["previous_result"] == "ok"
    # The scheduler's event for the run that ended at last_run, as it failed
    session.add(Event(kind="job.failed", source="scheduler", module="sentinel",
                      target="findings-ingest", status="error", created_at=NOW + timedelta(seconds=1)))
    await session.commit()
    assert (await client.get("/api/findings/check")).json()["previous_result"] == "failed"


@pytest.mark.parametrize("last_run, error, previous", [
    (NOW, "SourceError", "failed"), (NOW, "missed", "missed"), (NOW, "interrupted", "interrupted"),
    (None, "missed", "missed")])  # no run has done its work so far
async def test_check_while_running_needs_no_event_to_see_trouble(client, session, monkeypatch, last_run, error,
                                                                 previous):
    from src.api.routers import findings as router
    from src.db.models import JobsRegistry
    monkeypatch.setattr(router, "get_settings", lambda: settings(**SENTRY))
    # The run before did not end well, but its event could not be stored
    session.add(JobsRegistry(apscheduler_id="findings-ingest", name="Findings",
                             last_run=last_run, last_result="running", last_error=error))
    await session.commit()
    assert (await client.get("/api/findings/check")).json()["previous_result"] == previous


async def test_check_while_running_says_the_run_before_was_missed_or_cut_off(client, session,
                                                                             monkeypatch):
    from src.api.routers import findings as router
    from src.db.models import Event, JobsRegistry
    monkeypatch.setattr(router, "get_settings", lambda: settings(**SENTRY))
    # The run before failed (its error kind is kept), then the scheduler cut the next one off
    session.add(JobsRegistry(apscheduler_id="findings-ingest", name="Findings",
                             last_run=NOW, last_result="running", last_error="SourceError"))
    session.add(Event(kind="job.interrupted", source="scheduler", module="sentinel",
                      target="findings-ingest", status="error", created_at=NOW + timedelta(hours=1)))
    await session.commit()
    assert (await client.get("/api/findings/check")).json()["previous_result"] == "interrupted"
    session.add(Event(kind="job.missed", source="scheduler", module="sentinel",
                      target="findings-ingest", status="error", created_at=NOW + timedelta(hours=2)))
    await session.commit()
    assert (await client.get("/api/findings/check")).json()["previous_result"] == "missed"


async def test_check_while_running_sees_a_first_run_that_was_missed(client, session, monkeypatch):
    from src.api.routers import findings as router
    from src.db.models import Event, JobsRegistry
    monkeypatch.setattr(router, "get_settings", lambda: settings(**SENTRY))
    session.add(JobsRegistry(apscheduler_id="findings-ingest", name="Findings",
                             last_run=None, last_result="running"))
    await session.commit()
    assert (await client.get("/api/findings/check")).json()["previous_result"] is None
    session.add(Event(kind="job.missed", source="scheduler", module="sentinel",
                      target="findings-ingest", status="error", created_at=NOW))
    await session.commit()
    assert (await client.get("/api/findings/check")).json()["previous_result"] == "missed"


async def test_run_job_says_it_skipped_when_nothing_is_set_up(monkeypatch):
    from src.findings_ingest import run
    from src.scheduler.jobs import SKIPPED
    monkeypatch.setattr(run, "get_settings", lambda: settings())
    assert await run.run_job() == SKIPPED


async def test_check_while_running_ignores_an_older_failure(client, session, monkeypatch):
    from src.api.routers import findings as router
    from src.db.models import Event, JobsRegistry
    monkeypatch.setattr(router, "get_settings", lambda: settings(**SENTRY))
    session.add(Event(kind="job.failed", source="scheduler", module="sentinel",
                      target="findings-ingest", status="error", created_at=NOW - timedelta(hours=3)))
    session.add(JobsRegistry(apscheduler_id="findings-ingest", name="Findings",
                             last_run=NOW, last_result="running"))
    await session.commit()
    assert (await client.get("/api/findings/check")).json()["previous_result"] == "ok"


async def test_check_with_nothing_set_up(client, monkeypatch):
    from src.api.routers import findings as router
    monkeypatch.setattr(router, "get_settings", lambda: settings(findings_ingest=False))
    body = (await client.get("/api/findings/check")).json()
    assert body["enabled"] is False
    assert body["sentry"] == {"on": False, "count": 0} and body["plausible"] == {"on": False, "count": 0}
    assert body["posthog"] == {"on": False, "count": 0}
