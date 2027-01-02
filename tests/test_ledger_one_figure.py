"""One cost figure everywhere (the Dec 29 dashboard check): Ledger's docs-name matching, the
Anthropic cost report reader (src/service_ingest/anthropic_cost.py) and its spend in Ledger and on
the Costs page, the job that writes Ledger's figures into the docs (src/ledger/totals.py), and the
check's data fixes (src/ledger/dashboard_fixes.py)."""
import json
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest

from src.ledger import register
from src.service_ingest import anthropic_cost, run
from src.service_ingest.base import IngestError

ADMIN_KEY = "sk-ant-admin01-" + "c" * 40
KEY_ID = "apikey_01Rj2N8SVvo6BePZj99NhmiT"
WORKSPACE = "wrkspc_01JwQvzr7rXLA5AGx3HKfFUJ"


# ── Which vendor a docs name belongs to ───────────────────────────

@pytest.mark.parametrize("vendor, docs, expected", [
    ("Claude", "Claude Pro", True),
    ("claude", "CLAUDE", True),
    ("Plausible", "Plausible (self-hosted CE)", True),
    ("PostHog", "PostHog Cloud", True),
    ("Gumroad", "Gumroad fees", True),
    ("Claude", "Claudette", False),
    ("Claude Pro", "Claude", False),
    ("", "Claude", False),
    ("Claude", None, False),
])
def test_covers(vendor, docs, expected):
    assert register.covers(vendor, docs) is expected


def test_owner_takes_the_longest_name():
    names = ["Google", "Google Analytics", "Railway"]
    assert register.owner("Google Analytics 4", names) == "Google Analytics"
    assert register.owner("Google Drive", names) == "Google"
    assert register.owner("Render", names) is None


def _project(key):
    return SimpleNamespace(id=uuid.uuid4(), name=key, key=key, apex_id=f"X-{key}",
                           status_note="ok", stage="live")


def _vendor(name, project, billing="fixed-monthly", amount_usd=None, status="active",
            dep_status="in-use"):
    v = SimpleNamespace(id=uuid.uuid4(), name=name, billing=billing, amount_usd=amount_usd,
                        status=status, renews_on=None, category="ai")
    v.dependencies = [SimpleNamespace(project_id=project.id, status=dep_status, share_pct=None,
                                      purpose=None, criticality="important")]
    return v


def _build(projects, vendors, items=None, services=None, model_paid=None):
    return register.build(projects=projects, vendors=vendors, items_by_project=items or {},
                          services_by_project=services or {}, model_paid=model_paid or {},
                          income_net={}, today=date(2026, 12, 29))


def test_claude_pro_in_the_docs_is_the_claude_vendor_counted_once():
    """The check's APEX: $20 for Claude in the register and $20 for Claude Pro in its docs
    made $40."""
    apx = _project("APX")
    service = SimpleNamespace(name="Claude Pro", monthly_cost_usd=Decimal("20.00"))
    reg = _build([apx], [_vendor("Claude", apx, amount_usd=20)], services={apx.id: [service]})
    (pl,) = reg.projects
    assert pl.total_usd == 20 and pl.docs_usd == 0 and pl.docs_named == 1
    (line,) = pl.dependencies
    assert line.docs_monthly_usd == 20 and not line.docs_differ


def test_a_planned_vendor_leaves_the_docs_figure_counted():
    dcl = _project("DCL")
    reg = _build([dcl], [_vendor("Plausible", dcl, billing="free", status="planned",
                                 dep_status="planned")],
                 items={dcl.id: [("Plausible (self-hosted CE)", 3.0, "recurring")]})
    (pl,) = reg.projects
    assert pl.docs_usd == 3 and pl.total_usd == 3
    assert any("Ledger has it as planned" in g.text for g in pl.gaps)


# ── Anthropic's cost report ───────────────────────────────────────

NOW = datetime(2026, 12, 29, 18, 0, tzinfo=timezone.utc)


def cost_row(day, model, cents, requests=10, currency="USD"):
    return {"starting_at": f"{day}T00:00:00Z", "ending_at": f"{day}T00:00:00Z",
            "group": {"model": model, "workspace_id": None},
            "cost": {"amount": cents, "list_amount": cents, "currency": currency,
                     "requests": requests}}


def mock(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# Stored history complete up to yesterday: a read goes back the usual 30 days
RECENT = date(2026, 12, 28)


@pytest.mark.parametrize("read_to, expected", [
    (RECENT, date(2026, 11, 29)),           # 30 days back, so revised days are read again
    (date(2026, 10, 2), date(2026, 10, 2)),  # an outage: from where the history stops
    (date(2025, 6, 1), date(2026, 1, 1)),    # never before Anthropic's first day
    (None, date(2026, 1, 1)),                # nothing stored: as far back as it goes
])
def test_a_read_starts_where_the_stored_history_ends(read_to, expected):
    assert anthropic_cost.first_day(NOW, read_to) == expected


def test_nothing_stored_goes_back_a_year_at_most():
    later = datetime(2028, 3, 1, 12, tzinfo=timezone.utc)
    assert anthropic_cost.first_day(later, None) == date(2027, 3, 2)


async def test_read_sends_the_admin_key_to_the_cost_report_and_pages():
    seen = []

    def handler(request):
        seen.append(request)
        if "page" not in request.url.params:
            return httpx.Response(200, json={
                "data": [cost_row("2026-12-27", "claude-opus-5-6", "123.450000", 3),
                         cost_row("2026-12-27", "claude-opus-5-6", "100.000000", 2)],
                "has_more": True, "next_page": "page_2",
                "data_refreshed_at": "2026-12-29T16:02:11Z"})
        return httpx.Response(200, json={
            "data": [cost_row("2026-12-20", "claude-haiku-5-5", "10.000000", 5)],
            "has_more": False, "next_page": None,
            "data_refreshed_at": "2026-12-29T16:05:40Z"})

    async with mock(handler) as client:
        read = await anthropic_cost.read(client, ADMIN_KEY, KEY_ID, NOW, RECENT)
    first, second = seen
    assert first.url.host == "api.anthropic.com"
    assert first.url.path == "/v1/organizations/analytics/cost"
    assert first.headers["x-api-key"] == ADMIN_KEY
    assert first.headers["anthropic-beta"] == "analytics-usage-cost-2026-08-24"
    params = first.url.params
    assert params.get_list("api_key_ids[]") == [KEY_ID]
    assert params.get_list("group_by[]") == ["model"]
    assert params["time_bucket_width"] == "1d"
    assert params["starting_at"] == "2026-11-29T00:00:00Z"
    assert params["ending_at"] == "2026-12-29T00:00:00Z"
    assert second.url.params["page"] == "page_2"
    # Rows of one day and model add up; cents become dollars
    assert read.spend == [
        anthropic_cost.DaySpend(date(2026, 12, 20), "claude-haiku-5-5", Decimal("0.1"), 5),
        anthropic_cost.DaySpend(date(2026, 12, 27), "claude-opus-5-6", Decimal("2.2345"), 5)]
    span = [(date(2026, 11, 29), date(2026, 12, 29))]
    assert read.spend_replaces == span and read.spend_covers == span
    assert read.status == "last 30 days"
    facts = {f.label: f.value for f in read.facts}
    assert facts["Last 30 days"] == "$2.33 from 10 requests"
    assert facts["Last 7 days"] == "$2.23"
    assert facts["Models"] == "claude-opus-5-6 ($2.23), claude-haiku-5-5 ($0.10)"
    assert facts["Complete up to"] == "2026-12-29 16:02 UTC"
    assert read.health == "good" and ADMIN_KEY not in json.dumps([vars(f) for f in read.facts])


async def test_a_workspace_is_read_with_its_own_filter():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"data": [], "has_more": False,
                                         "data_refreshed_at": "2026-12-29T16:00:00Z"})
    async with mock(handler) as client:
        read = await anthropic_cost.read(client, ADMIN_KEY, WORKSPACE, NOW, RECENT)
    assert seen[0].url.params.get_list("workspace_ids[]") == [WORKSPACE]
    assert "api_key_ids[]" not in seen[0].url.params
    # Data has landed and none of it is this workspace's: no spend, which is $0
    assert read.spend == [] and read.facts[0].value == "$0.00 from 0 requests"


async def test_no_data_yet_stores_no_spend():
    def handler(request):
        return httpx.Response(200, json={"data": [], "has_more": False,
                                         "data_refreshed_at": None})
    async with mock(handler) as client:
        read = await anthropic_cost.read(client, ADMIN_KEY, KEY_ID, NOW)
    assert read.spend is None and read.health == "unknown" and read.note
    assert read.spend_replaces == [] and read.spend_covers == []


async def test_no_complete_data_once_history_is_stored_fails_the_read():
    """With history stored, nothing complete is a read gone wrong: the last good facts stay."""
    def handler(request):
        return httpx.Response(200, json={"data": [], "has_more": False,
                                         "data_refreshed_at": None})
    async with mock(handler) as client:
        with pytest.raises(IngestError, match="days it had before"):
            await anthropic_cost.read(client, ADMIN_KEY, KEY_ID, NOW, RECENT)


async def test_costs_with_no_completeness_date_are_refused():
    """Nothing would say which of these days are complete, so none is stored."""
    def handler(request):
        return httpx.Response(200, json={"data": [cost_row("2026-12-27", "m", "100")],
                                         "has_more": False, "data_refreshed_at": None})
    async with mock(handler) as client:
        with pytest.raises(IngestError, match="how complete"):
            await anthropic_cost.read(client, ADMIN_KEY, KEY_ID, NOW, RECENT)


async def test_data_complete_only_before_the_read_starts_vouches_for_nothing():
    def handler(request):
        return httpx.Response(200, json={"data": [], "has_more": False,
                                         "data_refreshed_at": "2026-11-20T10:00:00Z"})
    # Read from 30 days back (Nov 29): data complete to Nov 20 vouches for none of it, and with
    # history stored that fails the read so the last good facts stay
    async with mock(handler) as client:
        with pytest.raises(IngestError, match="days it had before"):
            await anthropic_cost.read(client, ADMIN_KEY, KEY_ID, NOW, RECENT)


@pytest.mark.parametrize("row, error", [
    (cost_row("2026-12-27", "m", "1.0", currency="EUR"), "not in USD"),
    (cost_row("2026-12-27", "m", "-5"), "not a cost"),
    (cost_row("2026-12-27", "m", 5), "not a string"),
    (cost_row("2026-10-01", "m", "1.0"), "outside the range"),
])
async def test_rows_in_another_shape_fail_the_read(row, error):
    def handler(request):
        return httpx.Response(200, json={"data": [row], "has_more": False,
                                         "data_refreshed_at": "2026-12-29T16:00:00Z"})
    async with mock(handler) as client:
        with pytest.raises(ValueError, match=error):
            await anthropic_cost.read(client, ADMIN_KEY, KEY_ID, NOW, RECENT)


async def test_a_refused_key_is_said_without_the_key():
    def handler(request):
        return httpx.Response(401, json={"error": {"message": f"bad key {ADMIN_KEY}"}})
    async with mock(handler) as client:
        with pytest.raises(IngestError) as e:
            await anthropic_cost.read(client, ADMIN_KEY, KEY_ID, NOW, RECENT)
    assert "refused the key" in str(e.value) and ADMIN_KEY not in str(e.value)


def _settings(**values):
    """Settings with only these ingest values: no .env, and every other target cleared."""
    from src.config import Settings
    cleared = dict(railway_services="", railway_tokens="", render_services="",
                   render_api_key="", supabase_projects="", supabase_access_token="",
                   search_console_sites="", ga4_properties="", anthropic_cost_targets="",
                   anthropic_admin_key="")
    return Settings(_env_file=None, **{**cleared, **values})


def test_settings_take_anthropic_targets():
    other = "apikey_01Xq9M3LrTt7VbnKw55PdhaZ"
    s = _settings(anthropic_cost_targets=f"DCL={KEY_ID},DCL={other}",
                  anthropic_admin_key=ADMIN_KEY)
    found = run.targets(s)
    assert [(t.project_key, t.source, t.target) for t in found] == [
        ("DCL", "anthropic", KEY_ID), ("DCL", "anthropic", other)]
    # Each read starts where the stored history ends
    assert all(t.read_since is not None for t in found)
    s = _settings(anthropic_cost_targets=f"DCL={WORKSPACE}", anthropic_admin_key=ADMIN_KEY)
    assert [t.target for t in run.targets(s)] == [WORKSPACE]
    # No admin key: nothing is read
    assert run.targets(_settings(anthropic_cost_targets=f"DCL={KEY_ID}")) == []


@pytest.mark.parametrize("values, said", [
    ({"anthropic_admin_key": "sk-ant-api03-" + "d" * 40}, "Admin API key"),
    ({"anthropic_cost_targets": "DCL=sk-ant-api03-" + "d" * 40}, "never the key itself"),
    ({"anthropic_cost_targets": "dcl=" + KEY_ID}, "KEY=value pairs"),
    # A key inside a listed workspace would count twice
    ({"anthropic_cost_targets": f"DCL={KEY_ID},GGD={WORKSPACE}"}, "not both"),
])
def test_bad_anthropic_settings_are_refused(values, said):
    from pydantic import ValidationError
    from src.config import Settings
    with pytest.raises(ValidationError) as e:
        Settings(**values)
    assert said in str(e.value) and "d" * 40 not in str(e.value)


# ── Spend into Ledger and the Costs page ──────────────────────────

@pytest.fixture
def anthropic_settings(monkeypatch):
    from src.config import get_settings
    current = get_settings()
    names = ("railway_services", "railway_tokens", "render_services", "render_api_key",
             "supabase_projects", "supabase_access_token", "search_console_sites",
             "ga4_properties", "anthropic_cost_targets", "anthropic_admin_key")

    def set_values(**values):
        for name in names:
            monkeypatch.setattr(current, name, values.get(name, ""))
        return current
    return set_values


async def new_project(client, name, key, **fields):
    res = await client.post("/api/projects", json={"name": name, "type": "saas", "key": key,
                                                   **fields})
    assert res.status_code == 201, res.text
    return res.json()


def report(rows, refreshed=None):
    """Answers each request with the rows inside its range, as the API does. Data is complete
    up to now unless refreshed says otherwise."""
    refreshed = refreshed or datetime.now(timezone.utc).isoformat()

    def handler(request):
        start = request.url.params["starting_at"][:10]
        end = request.url.params["ending_at"][:10]
        inside = [r for r in rows if start <= r["starting_at"][:10] < end]
        return httpx.Response(200, json={"data": inside, "has_more": False,
                                         "data_refreshed_at": refreshed})
    return handler


async def ingest(handler, now):
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as db, mock(handler) as client:
        return await run.ingest(db, now=now, client=client)


async def test_spend_is_stored_counted_in_ledger_and_shown_on_costs(client, db,
                                                                    anthropic_settings):
    dcl = await new_project(client, "DIY Cut List", "DCL")
    anthropic_settings(anthropic_cost_targets=f"DCL={KEY_ID}", anthropic_admin_key=ADMIN_KEY)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    day1, day2 = (now - timedelta(days=2)).date(), (now - timedelta(days=1)).date()
    counts = await ingest(report([cost_row(day1, "claude-opus-5-6", "250.000000", 4),
                                  cost_row(day2, "claude-opus-5-6", "100.000000", 1)]), now)
    assert counts["ok"] == 1
    rows = await db.fetch("select day, model, amount_usd, requests from api_spend_days "
                          "order by day")
    assert [(r["day"], float(r["amount_usd"]), r["requests"]) for r in rows] == \
        [(day1, 2.5, 4), (day2, 1.0, 1)]

    body = (await client.get("/api/ledger")).json()
    (p,) = body["projects"]
    assert p["model_paid_usd"] == pytest.approx(3.5)
    costs = (await client.get("/api/costs")).json()
    (model,) = costs["models"]
    assert (model["provider"], model["model"], model["runs"], model["on_plan"]) == \
        ("anthropic", "claude-opus-5-6", 5, False)
    assert model["cost_usd"] == pytest.approx(3.5)
    assert costs["projects"][0]["model_paid_usd"] == pytest.approx(3.5)
    feeds = (await client.get("/api/integrations")).json()["projects"][0]["feeds"]
    assert [(f["source"], f["source_name"]) for f in feeds] == [("anthropic", "Anthropic API")]
    assert ADMIN_KEY not in json.dumps(feeds)

    # A later read replaces the days it covers: a day Anthropic revised is corrected
    later = now + timedelta(hours=7)
    await ingest(report([cost_row(day1, "claude-opus-5-6", "300.000000", 4)]), later)
    rows = await db.fetch("select day, amount_usd from api_spend_days order by day")
    assert [(r["day"], float(r["amount_usd"])) for r in rows] == [(day1, 3.0)]

    # The setting taken out: its days stop counting
    anthropic_settings()
    await ingest(report([]), later + timedelta(hours=7))
    assert await db.fetchval("select count(*) from api_spend_days") == 0
    assert uuid.UUID(dcl["id"])  # the project itself stays


async def test_reads_go_on_from_where_the_history_stops(client, db, anthropic_settings):
    await new_project(client, "DIY Cut List", "DCL")
    anthropic_settings(anthropic_cost_targets=f"DCL={KEY_ID}", anthropic_admin_key=ADMIN_KEY)
    now = datetime(2026, 12, 29, 1, 0, tzinfo=timezone.utc)  # every read below on one day
    today = now.date()

    # Nothing complete yet: no history is marked, so the next read goes all the way back again
    def empty(request):
        return httpx.Response(200, json={"data": [], "has_more": False,
                                         "data_refreshed_at": None})
    await ingest(empty, now)
    assert await db.fetchval("select count(*) from api_spend_reads") == 0

    seen = []

    def handler(request):
        seen.append(request.url.params["starting_at"][:10])
        return report([], refreshed="2026-12-29T23:00:00Z")(request)
    await ingest(handler, now + timedelta(hours=7))
    assert seen[0] == "2026-01-01"
    row = await db.fetchrow("select read_from, read_to from api_spend_reads")
    assert (row["read_from"], row["read_to"]) == (date(2026, 1, 1), today)

    # An outage: the history stopped 60 days ago, so the next read starts there, not 30 back
    gap = today - timedelta(days=60)
    await db.execute("update api_spend_reads set read_to = $1", gap)
    seen.clear()
    await ingest(handler, now + timedelta(hours=14))
    assert seen[0] == gap.isoformat()
    assert await db.fetchval("select read_to from api_spend_reads") == today
    # And from then on, 30 days back
    seen.clear()
    await ingest(handler, now + timedelta(hours=21))
    assert seen[0] == (today - timedelta(days=30)).isoformat()


async def test_a_failed_read_keeps_the_days_stored(client, db, anthropic_settings):
    await new_project(client, "DIY Cut List", "DCL")
    anthropic_settings(anthropic_cost_targets=f"DCL={KEY_ID}", anthropic_admin_key=ADMIN_KEY)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    await ingest(report([cost_row((now - timedelta(days=1)).date(), "m", "100.0")]), now)
    await ingest(lambda request: httpx.Response(500), now + timedelta(hours=7))
    assert await db.fetchval("select count(*) from api_spend_days") == 1
    # Nor are they lost while the project is out of APEX: it may come back
    await db.execute("update projects set deleted_at = now()")
    await ingest(lambda request: httpx.Response(500), now + timedelta(hours=14))
    assert await db.fetchval("select count(*) from api_spend_days") == 1


# ── Ledger's figures into the docs ────────────────────────────────

async def add_vendor(client, **body):
    res = await client.post("/api/ledger/vendors", json=body)
    assert res.status_code == 201, res.text
    return res.json()


def test_figures_split_fixed_and_variable():
    from src.ledger.totals import figures
    vendors = [SimpleNamespace(monthly_usd=5.0, vendor=SimpleNamespace(billing="fixed-monthly"),
                               dependency=SimpleNamespace(status="in-use")),
               SimpleNamespace(monthly_usd=2.0, vendor=SimpleNamespace(billing="per-use"),
                               dependency=SimpleNamespace(status="in-use"))]
    pl = SimpleNamespace(dependencies=vendors, vendors_usd=7.0, docs_usd=1.0, total_usd=11.0)
    assert figures(pl) == {"monthly_fixed_usd": 6.0, "monthly_variable_usd": 5.0,
                           "monthly_total_estimate_usd": 11.0, "annual_total_estimate_usd": 132.0}


async def test_totals_write_ledgers_figure_into_the_docs(client, db):
    from src.ledger.totals import write_totals
    ggd = await new_project(client, "GearGame Daily", "GGD", monthly_cost_usd=6.25)
    unknown = await new_project(client, "Other", "OTH", monthly_cost_usd=3)
    await add_vendor(client, name="Railway", billing="fixed-monthly", amount_usd=5,
                     projects=[{"project": "GGD"}])
    await add_vendor(client, name="geargamedaily.com domain", category="domain",
                     billing="fixed-annual", amount_usd=12, projects=[{"project": "GGD"}])
    await add_vendor(client, name="Render", projects=[{"project": "OTH"}])  # no amount yet
    # Each save wrote the figures already (tests/test_ledger_follow.py): back to the docs' old ones
    await db.execute("update projects set monthly_cost_usd = 6.25, metadata = '{}' "
                     "where key = 'GGD'")

    dry = await write_totals(dry_run=True)
    assert [c.key for c in dry.changed] == ["GGD"] and dry.unknown == ["OTH"]
    assert dry.changed[0].fields["monthly_total_estimate_usd"] == (6.25, 6.0)
    assert float(await db.fetchval("select monthly_cost_usd from projects where key = 'GGD'")) \
        == 6.25

    done = await write_totals()
    assert [c.key for c in done.changed] == ["GGD"]
    res = (await client.get(f"/api/projects/{ggd['id']}")).json()
    assert res["monthly_cost_usd"] == 6.0
    docs = (await db.fetchval("select metadata from projects where key = 'GGD'"))
    costs = json.loads(docs)["docs"]["costs"]
    assert costs["monthly_fixed_usd"] == 6.0 and costs["monthly_variable_usd"] == 0
    assert costs["annual_total_estimate_usd"] == 72.0
    # Every page's figure now agrees: the projects list, the summary and Ledger
    assert (await client.get("/api/costs")).json()["projects"][0]["monthly_cost_usd"] == 6.0
    ledger = {p["project"]["key"]: p for p in (await client.get("/api/ledger")).json()["projects"]}
    assert ledger["GGD"]["total_monthly_usd"] == 6.0
    # A project with a cost unknown is left as it was
    assert (await client.get(f"/api/projects/{unknown['id']}")).json()["monthly_cost_usd"] == 3
    # Run again: nothing more to change
    again = await write_totals()
    assert again.changed == [] and again.same == 1


# ── The check's data fixes ────────────────────────────────────────

async def _as_the_check_found_it(client, db):
    from src.ledger.dashboard_fixes import APEX_STATUS_WAS
    projects = {}
    for name, key in (("APEX", "APX"), ("GearGame Daily", "GGD"), ("DIY Cut List", "DCL"),
                      ("VoltForge", "VLF")):
        projects[key] = await new_project(client, name, key, status_note=APEX_STATUS_WAS)
    await add_vendor(client, name="Plausible", category="analytics", billing="free",
                     status="planned", projects=[{"project": "GGD", "status": "planned"},
                                                 {"project": "DCL", "status": "planned"}])
    await add_vendor(client, name="PostHog", category="analytics", billing="free",
                     status="planned", projects=[{"project": "DCL", "status": "planned"}])
    await add_vendor(client, name="lazerhal.dev domain", category="domain",
                     billing="fixed-annual", amount_usd=30, projects=[{"project": "APX"}])
    await add_vendor(client, name="Railway", category="hosting", billing="fixed-monthly",
                     amount_usd=5, projects=[{"project": "GGD"}])
    ids = {k: uuid.UUID(p["id"]) for k, p in projects.items()}
    await db.execute("insert into services (id, project_id, name, purpose, monthly_cost_usd, "
                     "status, criticality) values "
                     "(gen_random_uuid(), $1, 'Railway', 'Hosting', 0, 'active', 'critical'), "
                     "(gen_random_uuid(), $2, 'Etsy', 'Second channel', 0, 'active', 'optional')",
                     ids["GGD"], ids["VLF"])
    await db.execute("insert into cost_items (id, project_id, name, type, amount_usd, notes, "
                     "active) values (gen_random_uuid(), $1, 'Anthropic API', 'per-use', 5, "
                     "'Estimate', true)", ids["DCL"])
    for key, title in (("GGD", "Add Sentry error tracking"),
                       ("DCL", "Add Sentry error tracking — backend and frontend"),
                       ("DCL", "Add PostHog product analytics"),
                       ("DCL", "Add shareable plan links")):
        res = await client.post(f"/api/projects/{ids[key]}/tasks", json={"title": title})
        assert res.status_code == 201, res.text
    return ids


async def test_the_fixes_list_first_then_apply_once(client, db, anthropic_settings):
    from src.ledger.dashboard_fixes import APEX_STATUS, run as fixes
    from src.ledger.totals import write_totals
    other = "apikey_01Xq9M3LrTt7VbnKw55PdhaZ"
    anthropic_settings(anthropic_cost_targets=f"DCL={KEY_ID},DCL={other}",
                       anthropic_admin_key=ADMIN_KEY)
    ids = await _as_the_check_found_it(client, db)

    listed = await fixes(apply=False)
    # 9 in Ledger, the status note, 4 cost items, 2 services and 3 tasks
    assert listed.problems == [] and len(listed.changes) == 19
    assert await db.fetchval("select status from ledger_vendors where name = 'Plausible'") \
        == "planned"
    assert await db.fetchval("select count(*) from ledger_vendors") == 4

    # Anthropic's report hasn't been read for DCL: its amount stays unknown, and it says so
    assert len(listed.notes) == 1 and "ANTHROPIC_COST_TARGETS" in listed.notes[0]

    applied = await fixes(apply=True)
    assert applied.changes == listed.changes and applied.problems == []
    vendors = {r["name"]: r for r in await db.fetch("select * from ledger_vendors")}
    assert vendors["Plausible"]["status"] == vendors["PostHog"]["status"] == "active"
    assert await db.fetchval("select count(*) from ledger_dependencies where status = 'planned'") \
        == 0
    assert vendors["lazerhal.dev domain"]["amount_usd"] == Decimal("13.18")
    assert vendors["Anthropic API"]["billing"] == "per-use"
    assert vendors["Anthropic API"]["amount_usd"] is None
    assert vendors["diycutlist.com domain"]["amount_usd"] == Decimal("11.48")
    assert await db.fetchval("select status_note from projects where key = 'APX'") == APEX_STATUS
    assert await db.fetchval("select status from services where name = 'Etsy'") == "planned"
    assert float(await db.fetchval("select monthly_cost_usd from services where name = "
                                   "'Railway'")) == 5
    items = {r["name"]: r for r in await db.fetch(
        "select name, type, amount_usd, project_id from cost_items")}
    assert items["Anthropic API"]["amount_usd"] == 0
    assert items["Railway"]["project_id"] == ids["GGD"]
    assert items["geargamedaily.com domain"]["type"] == "fixed-annual"
    done = {r["title"]: r for r in await db.fetch("select title, status, completed_at from tasks")}
    assert done["Add PostHog product analytics"]["status"] == "done"
    assert done["Add PostHog product analytics"]["completed_at"] is not None
    assert done["Add shareable plan links"]["status"] == "open"

    # Again: every change is already made
    again = await fixes(apply=True)
    assert again.changes == [] and again.problems == [] and len(again.skipped) == 19
    assert len(again.notes) == 1

    # Until the report is read, DCL's cost is unknown and its docs are left alone
    totals = await write_totals()
    assert "DCL" in totals.unknown

    # A good read with no data yet stores no complete days: that isn't enough
    await db.execute("insert into service_reads (id, project_id, source, target, facts, "
                     "checked_at, ok_at) values (gen_random_uuid(), $1, 'anthropic', $2, "
                     "'[]'::jsonb, now(), now())", ids["DCL"], KEY_ID)
    assert (await fixes(apply=True)).changes == []
    # Nor is complete history for one of DCL's two targets
    stored = ("insert into api_spend_reads (project_id, source, target, read_from, read_to, "
              "read_at) values ($1, 'anthropic', $2, '2026-01-01', current_date, now())")
    await db.execute(stored, ids["DCL"], KEY_ID)
    assert (await fixes(apply=True)).changes == []
    # Nor history that stopped weeks ago
    await db.execute(stored.replace("current_date", "current_date - 20"), ids["DCL"], other)
    assert (await fixes(apply=True)).changes == []
    await db.execute("delete from api_spend_reads where target = $1", other)
    # Once every target has complete days stored, a run sets the amount to 0
    await db.execute(stored, ids["DCL"], other)
    after_read = await fixes(apply=True)
    assert after_read.changes == ["Ledger: Anthropic API unknown → $0 (the cost report has been "
                                  "read)"] and after_read.notes == []
    # Once $0, it stays done even while the history falls behind
    await db.execute("update api_spend_reads set read_to = current_date - 20")
    behind_now = await fixes(apply=False)
    assert behind_now.problems == [] and behind_now.changes == []
    await db.execute("update api_spend_reads set read_to = current_date")

    # The four projects' one figure, after the totals job
    await write_totals()
    ledger = {p["project"]["key"]: p for p in (await client.get("/api/ledger")).json()["projects"]}
    assert ledger["GGD"]["total_monthly_usd"] == pytest.approx(5 + 11.48 / 12, abs=0.001)
    assert ledger["GGD"]["docs_monthly_usd"] == 0  # its cost items are the vendors'
    assert ledger["DCL"]["total_monthly_usd"] == pytest.approx(11.48 / 12, abs=0.001)
    assert ledger["DCL"]["unknown"] == 0
    assert ledger["APX"]["total_monthly_usd"] == pytest.approx(13.18 / 12, abs=0.001)
    projects = {p["key"]: p for p in (await client.get("/api/projects")).json()}
    for key in ("GGD", "DCL", "APX"):
        assert projects[key]["monthly_cost_usd"] == round(ledger[key]["total_monthly_usd"], 2)


async def test_what_isnt_as_the_check_found_it_is_left_alone(client, db):
    from src.ledger.dashboard_fixes import run as fixes
    await new_project(client, "APEX", "APX")
    result = await fixes(apply=True)
    assert "Ledger has no vendor Plausible" in result.problems
    assert any("No live project GGD" in p for p in result.problems)
    assert any("0 tasks titled" in p for p in result.problems)
    assert await db.fetchval("select count(*) from ledger_vendors") == 0


async def test_edits_made_since_the_check_are_never_undone(client, db):
    from src.ledger.dashboard_fixes import APEX_STATUS, run as fixes
    ids = await _as_the_check_found_it(client, db)
    # Hunter changes things after the check
    await db.execute("update projects set status_note = 'Stage 4 nearly done' where key = 'APX'")
    await db.execute("update ledger_vendors set amount_usd = 15 where name = 'lazerhal.dev domain'")
    await db.execute("update ledger_vendors set status = 'cancelled' where name = 'PostHog'")
    await db.execute("update cost_items set amount_usd = 7 where name = 'Anthropic API'")
    await db.execute("update services set monthly_cost_usd = 6 where name = 'Railway'")
    await db.execute("update tasks set status = 'cancelled' where title = "
                     "'Add PostHog product analytics'")
    await add_vendor(client, name="diycutlist.com domain", category="domain",
                     billing="fixed-annual", amount_usd=20, projects=[{"project": "DCL"}])
    result = await fixes(apply=True)
    assert len(result.problems) == 7, result.problems
    assert await db.fetchval("select status_note from projects where key = 'APX'") != APEX_STATUS
    assert float(await db.fetchval(
        "select amount_usd from ledger_vendors where name = 'lazerhal.dev domain'")) == 15
    assert await db.fetchval("select count(*) from ledger_dependencies d join ledger_vendors v "
                             "on v.id = d.vendor_id where v.name = 'PostHog' and "
                             "d.status = 'planned'") == 1
    assert float(await db.fetchval(
        "select amount_usd from cost_items where name = 'Anthropic API'")) == 7
    assert float(await db.fetchval(
        "select monthly_cost_usd from services where name = 'Railway'")) == 6
    assert float(await db.fetchval(
        "select amount_usd from ledger_vendors where name = 'diycutlist.com domain'")) == 20
    assert uuid.UUID(str(ids["DCL"]))


async def test_a_cost_item_removed_since_the_check_isnt_put_back(client, db):
    from src.ledger.dashboard_fixes import run as fixes
    await _as_the_check_found_it(client, db)
    await db.execute("delete from cost_items where name = 'Anthropic API'")
    result = await fixes(apply=True)
    assert result.problems == ["DCL docs: Anthropic API has been removed since the check: "
                               "left out"]
    assert await db.fetchval("select count(*) from cost_items where name = 'Anthropic API'") == 0


async def test_what_a_run_added_and_was_taken_out_since_isnt_added_again(client, db):
    from src.ledger.dashboard_fixes import run as fixes
    await _as_the_check_found_it(client, db)
    first = await fixes(apply=True)
    assert "vendor:geargamedaily.com domain" in first.done
    assert "item:GGD:Railway" in first.done
    # Hunter takes two of the additions out; the follow-up run leaves them out
    await db.execute("delete from ledger_vendors where name = 'geargamedaily.com domain'")
    await db.execute("delete from cost_items where name = 'Railway'")
    again = await fixes(apply=True)
    assert again.changes == []
    assert sorted(again.problems) == [
        "GGD docs: Railway was there at an earlier run and removed since: left out",
        "Ledger: geargamedaily.com domain was there at an earlier run and removed since: "
        "left out"]
    assert await db.fetchval("select count(*) from ledger_vendors where name = "
                             "'geargamedaily.com domain'") == 0
    # The record is kept with the changes, in the same transaction, and only when it's new
    assert await db.fetchval("select count(*) from events where kind = "
                             "'ledger.dashboard_fixes.applied'") == 1


async def test_a_fix_changed_back_since_an_earlier_run_isnt_redone(client, db):
    from src.ledger.dashboard_fixes import run as fixes
    await _as_the_check_found_it(client, db)
    await fixes(apply=True)
    # Hunter reopens a task and sets Plausible back to planned
    await db.execute("update tasks set status = 'open', completed_at = null where title = "
                     "'Add PostHog product analytics'")
    await db.execute("update ledger_vendors set status = 'planned' where name = 'Plausible'")
    again = await fixes(apply=True)
    assert again.changes == []
    assert sorted(again.problems) == [
        "DCL: \"Add PostHog product analytics\": done by an earlier run and changed back "
        "since: left as it is",
        "Ledger: Plausible: done by an earlier run and changed back since: left as it is"]
    assert await db.fetchval("select status from tasks where title = "
                             "'Add PostHog product analytics'") == "open"


async def test_a_cleared_anthropic_amount_isnt_set_again(client, db, anthropic_settings):
    from src.ledger.dashboard_fixes import run as fixes
    anthropic_settings(anthropic_cost_targets=f"DCL={KEY_ID}", anthropic_admin_key=ADMIN_KEY)
    ids = await _as_the_check_found_it(client, db)
    await fixes(apply=True)  # adds it unknown: no history yet
    await db.execute("insert into api_spend_reads (project_id, source, target, read_from, "
                     "read_to, read_at) values ($1, 'anthropic', $2, '2026-01-01', current_date, "
                     "now())", ids["DCL"], KEY_ID)
    assert (await fixes(apply=True)).changes == [
        "Ledger: Anthropic API unknown → $0 (the cost report has been read)"]
    # Hunter clears the amount again: a later run leaves it unknown
    await db.execute("update ledger_vendors set amount_usd = null where name = 'Anthropic API'")
    again = await fixes(apply=True)
    assert again.changes == [] and any("Anthropic API's amount" in p for p in again.problems)
    assert await db.fetchval("select amount_usd from ledger_vendors where name = "
                             "'Anthropic API'") is None
    # The same while the cost history is behind: changed back, not "waiting for the report"
    await db.execute("update api_spend_reads set read_to = current_date - 20")
    waiting = await fixes(apply=True)
    assert waiting.changes == [] and waiting.notes == []
    assert any("Anthropic API's amount" in p for p in waiting.problems)
    assert not any("Anthropic API" in s for s in waiting.skipped if s.startswith("Ledger"))


async def test_a_cancelled_anthropic_vendor_doesnt_hold_totals(client, db, anthropic_settings):
    from src.ledger.totals import write_totals
    await new_project(client, "DIY Cut List", "DCL", monthly_cost_usd=6)
    await add_vendor(client, name="diycutlist.com domain", category="domain",
                     billing="fixed-annual", amount_usd=12, projects=[{"project": "DCL"}])
    await add_vendor(client, name="Anthropic API", billing="per-use", amount_usd=0,
                     status="cancelled", projects=[{"project": "DCL"}])
    anthropic_settings()
    assert "DCL" not in (await write_totals()).unknown


async def test_a_page_of_costs_with_no_date_fails_the_read_even_if_another_has_one():
    def handler(request):
        if "page" not in request.url.params:
            return httpx.Response(200, json={
                "data": [cost_row("2026-12-27", "m", "100.0")], "has_more": True,
                "next_page": "p2", "data_refreshed_at": None})
        return httpx.Response(200, json={"data": [], "has_more": False,
                                         "data_refreshed_at": "2026-12-29T16:00:00Z"})
    async with mock(handler) as client:
        with pytest.raises(IngestError, match="how complete"):
            await anthropic_cost.read(client, ADMIN_KEY, KEY_ID, NOW, RECENT)


async def test_the_page_shows_only_days_the_read_replaced():
    """Pieces Oct 28 to Nov 27 (dated, replaced), Nov 27 to Dec 27 (empty, no date: vouched for
    by the others but not replaced, so its stored days stay) and Dec 27 to 29 (dated). The
    figures can't say $0 for days whose stored spend the read didn't hold."""
    def handler(request):
        start = request.url.params["starting_at"]
        if start.startswith("2026-11-27"):
            return httpx.Response(200, json={"data": [], "has_more": False,
                                             "data_refreshed_at": None})
        return httpx.Response(200, json={"data": [], "has_more": False,
                                         "data_refreshed_at": "2026-12-29T16:00:00Z"})
    async with mock(handler) as client:
        read = await anthropic_cost.read(client, ADMIN_KEY, KEY_ID, NOW, date(2026, 10, 28))
    assert read.spend_covers[-1] == (date(2026, 12, 27), date(2026, 12, 29))
    assert (date(2026, 11, 27), date(2026, 12, 27)) not in read.spend_replaces
    assert read.status == "last 2 days" and read.health == "warn"
    # Two days aren't a week's spend: no fact says so
    assert [f.label for f in read.facts if "7 days" in f.label] == []


async def test_a_first_piece_nobody_vouched_for_asks_for_a_look():
    """The stored history can't move past it, so the feed isn't good however recent the rest is."""
    def handler(request):
        start = request.url.params["starting_at"]
        refreshed = ("2025-12-30T00:00:00Z" if start.startswith("2026-10-28")
                     else "2026-12-29T16:00:00Z")
        return httpx.Response(200, json={"data": [], "has_more": False,
                                         "data_refreshed_at": refreshed})
    async with mock(handler) as client:
        read = await anthropic_cost.read(client, ADMIN_KEY, KEY_ID, NOW, date(2026, 10, 28))
    assert read.spend_covers[0][0] == date(2026, 11, 27)
    assert read.health == "warn" and "from 2026-10-28 to 2026-11-26" in read.note
    assert run.complete_through(date(2026, 1, 1), date(2026, 10, 28), read.spend_covers,
                                read.spend_start) == (date(2026, 1, 1), date(2026, 10, 28))


@pytest.mark.parametrize("has_more", [None, "false", 0, "missing"])
async def test_an_answer_that_doesnt_say_if_there_is_more_fails_the_read(has_more):
    def handler(request):
        answer = {"data": [cost_row("2026-12-27", "m", "100.0")], "has_more": has_more,
                  "data_refreshed_at": "2026-12-29T16:00:00Z"}
        if has_more == "missing":
            del answer["has_more"]
        return httpx.Response(200, json=answer)
    async with mock(handler) as client:
        with pytest.raises(IngestError, match="not readable"):
            await anthropic_cost.read(client, ADMIN_KEY, KEY_ID, NOW, RECENT)


async def test_every_page_of_a_longer_report_needs_a_date():
    """An empty last page with no date may be a report cut short: nothing is replaced."""
    def handler(request):
        if "page" not in request.url.params:
            return httpx.Response(200, json={
                "data": [cost_row("2026-12-27", "m", "100.0")], "has_more": True,
                "next_page": "p2", "data_refreshed_at": "2026-12-29T16:00:00Z"})
        return httpx.Response(200, json={"data": [], "has_more": False,
                                         "data_refreshed_at": None})
    async with mock(handler) as client:
        with pytest.raises(IngestError, match="how complete"):
            await anthropic_cost.read(client, ADMIN_KEY, KEY_ID, NOW, RECENT)


async def test_the_earliest_completeness_date_across_pages_counts():
    def handler(request):
        if "page" not in request.url.params:
            return httpx.Response(200, json={
                "data": [cost_row("2026-12-27", "m", "100.0")], "has_more": True,
                "next_page": "p2", "data_refreshed_at": "2026-12-27T08:00:00Z"})
        return httpx.Response(200, json={"data": [cost_row("2026-12-20", "m", "1.0")],
                                         "has_more": False,
                                         "data_refreshed_at": "2026-12-29T16:00:00Z"})
    async with mock(handler) as client:
        read = await anthropic_cost.read(client, ADMIN_KEY, KEY_ID, NOW, RECENT)
    # Dec 27 was partial when the first page was read: it isn't kept as complete
    assert [s.day for s in read.spend] == [date(2026, 12, 20)]
    assert read.spend_replaces == [(date(2026, 11, 29), date(2026, 12, 27))]


async def test_a_vendor_already_there_at_the_first_run_isnt_added_back(client, db):
    from src.ledger.dashboard_fixes import run as fixes
    await _as_the_check_found_it(client, db)
    await add_vendor(client, name="geargamedaily.com domain", category="domain",
                     billing="fixed-annual", amount_usd=11.48, projects=[{"project": "GGD"}])
    first = await fixes(apply=True)
    assert "Ledger: geargamedaily.com domain is there" in first.skipped
    await db.execute("delete from ledger_vendors where name = 'geargamedaily.com domain'")
    again = await fixes(apply=True)
    assert again.changes == [] and any("geargamedaily.com domain was there" in p
                                       for p in again.problems)


async def test_totals_wait_for_complete_spend_history(client, db, anthropic_settings):
    from src.ledger.totals import write_totals
    dcl = await new_project(client, "DIY Cut List", "DCL", monthly_cost_usd=6)
    anthropic_settings(anthropic_cost_targets=f"DCL={KEY_ID}", anthropic_admin_key=ADMIN_KEY)
    await add_vendor(client, name="diycutlist.com domain", category="domain",
                     billing="fixed-annual", amount_usd=12, projects=[{"project": "DCL"}])
    # Its key has no complete history yet: missing days would count as $0
    assert "DCL" in (await write_totals()).unknown
    pid = uuid.UUID(dcl["id"])
    stored = ("insert into api_spend_reads (project_id, source, target, read_from, read_to, "
              "read_at) values ($1, 'anthropic', $2, '2026-01-01', $3, now()) on conflict "
              "(project_id, source, target) do update set read_to = excluded.read_to")
    today = datetime.now(timezone.utc).date()
    await db.execute(stored, pid, KEY_ID, today - timedelta(days=10))  # reads failing since
    assert "DCL" in (await write_totals()).unknown
    await db.execute(stored, pid, KEY_ID, today)
    assert [c.key for c in (await write_totals()).changed] == ["DCL"]


async def test_totals_wait_when_the_reported_vendor_has_no_key_named(client, db,
                                                                     anthropic_settings):
    """The Anthropic API vendor's spend comes from the cost report, so with no key named for
    the project its $0 says nothing: the total waits."""
    from src.ledger.totals import write_totals
    await new_project(client, "DIY Cut List", "DCL", monthly_cost_usd=6)
    await add_vendor(client, name="Anthropic API", billing="per-use", amount_usd=0,
                     projects=[{"project": "DCL"}])
    anthropic_settings()
    assert "DCL" in (await write_totals()).unknown


async def test_totals_leave_a_project_with_only_planned_vendors_alone(client, db):
    from src.ledger.totals import write_totals
    await new_project(client, "VoltForge", "VLF", monthly_cost_usd=9)
    await add_vendor(client, name="Etsy", billing="fixed-monthly", amount_usd=0,
                     status="planned", projects=[{"project": "VLF", "status": "planned"}])
    result = await write_totals()
    assert result.unknown == ["VLF"] and result.changed == []


def test_the_fixed_part_is_never_below_zero():
    from src.ledger.totals import figures
    vendors = [SimpleNamespace(monthly_usd=0.006, vendor=SimpleNamespace(billing="per-use"),
                               dependency=SimpleNamespace(status="in-use"))]
    pl = SimpleNamespace(dependencies=vendors, vendors_usd=0.006, docs_usd=0.0, total_usd=0.004)
    assert figures(pl)["monthly_fixed_usd"] >= 0


async def test_totals_write_a_project_whose_only_cost_is_model_spend(client, db,
                                                                     anthropic_settings):
    from src.ledger.totals import write_totals
    dcl = await new_project(client, "DIY Cut List", "DCL", monthly_cost_usd=6)
    pid, today = uuid.UUID(dcl["id"]), datetime.now(timezone.utc).date()
    anthropic_settings(anthropic_cost_targets=f"DCL={KEY_ID}", anthropic_admin_key=ADMIN_KEY)
    await db.execute("insert into api_spend_days (id, project_id, source, target, day, model, "
                     "amount_usd, requests, read_at) values (gen_random_uuid(), $1, 'anthropic', "
                     "$2, $3, 'm', 3, 1, now())", pid, KEY_ID, today - timedelta(days=1))
    await db.execute("insert into api_spend_reads (project_id, source, target, read_from, "
                     "read_to, read_at) values ($1, 'anthropic', $2, '2026-01-01', $3, now())",
                     pid, KEY_ID, today)
    result = await write_totals()
    assert [c.key for c in result.changed] == ["DCL"] and result.unknown == []


async def test_spend_of_a_target_no_longer_named_stops_counting_at_once(client, db,
                                                                        anthropic_settings):
    """Before the next ingest run deletes its rows, or with the ingest switched off."""
    dcl = await new_project(client, "DIY Cut List", "DCL")
    anthropic_settings(anthropic_cost_targets=f"DCL={KEY_ID}", anthropic_admin_key=ADMIN_KEY)
    await db.execute("insert into api_spend_days (id, project_id, source, target, day, model, "
                     "amount_usd, requests, read_at) values (gen_random_uuid(), $1, 'anthropic', "
                     "$2, $3, 'm', 3, 1, now())", uuid.UUID(dcl["id"]), KEY_ID,
                     datetime.now(timezone.utc).date() - timedelta(days=1))
    assert (await client.get("/api/costs")).json()["projects"][0]["model_paid_usd"] == 3
    anthropic_settings()
    assert (await client.get("/api/costs")).json()["projects"][0]["model_paid_usd"] == 0
    assert (await client.get("/api/ledger")).json()["projects"][0]["model_paid_usd"] == 0


async def test_the_register_shows_spend_not_complete_as_unknown(client, db, anthropic_settings):
    """GET /api/ledger and the totals job go by one rule: a named key whose history isn't
    complete leaves the project's spend unknown, with a gap that says why."""
    await new_project(client, "DIY Cut List", "DCL")
    anthropic_settings(anthropic_cost_targets=f"DCL={KEY_ID}", anthropic_admin_key=ADMIN_KEY)
    (p,) = (await client.get("/api/ledger")).json()["projects"]
    assert p["unknown"] == 1
    body = (await client.get("/api/ledger")).json()
    assert any(g["field"] == "model_spend" for g in body["gaps"])
    assert body["totals"]["unknown"] == 1  # the register's own count has it too, once
    # The Costs page marks what it shows as paid to models by the same rule
    costs = (await client.get("/api/costs")).json()
    assert costs["projects"][0]["model_paid_incomplete"] is True
    assert costs["totals"]["model_paid_incomplete"] is True


@pytest.mark.parametrize("read_to, expected", [
    (date(2026, 12, 29), (date(2026, 11, 29), date(2026, 12, 29))),  # up to today: 30 whole days
    (date(2026, 12, 27), (date(2026, 11, 27), date(2026, 12, 27))),  # two days late: still 30
    (date(2026, 12, 26), (date(2026, 11, 29), None)),  # behind: what there is, marked unknown
    (None, (date(2026, 11, 29), None)),
])
def test_spend_is_counted_over_whole_days_the_report_holds(read_to, expected):
    from src.ledger import spend
    target = (uuid.uuid4(), "anthropic", KEY_ID)
    read = {} if read_to is None else {target: read_to}
    assert spend.windows({target}, read, NOW, 30) == {target: expected}


async def test_a_late_report_doesnt_lower_the_months_spend(client, db, anthropic_settings):
    """$1 a day, read up to two days ago: a month is $30, not $28 for the 28 days read."""
    dcl = await new_project(client, "DIY Cut List", "DCL")
    anthropic_settings(anthropic_cost_targets=f"DCL={KEY_ID}", anthropic_admin_key=ADMIN_KEY)
    pid, today = uuid.UUID(dcl["id"]), datetime.now(timezone.utc).date()
    await db.execute("insert into api_spend_reads (project_id, source, target, read_from, "
                     "read_to, read_at) values ($1, 'anthropic', $2, '2026-01-01', $3, now())",
                     pid, KEY_ID, today - timedelta(days=2))
    await db.executemany(
        "insert into api_spend_days (id, project_id, source, target, day, model, amount_usd, "
        "requests, read_at) values (gen_random_uuid(), $1, 'anthropic', $2, $3, 'm', 1, 1, now())",
        [(pid, KEY_ID, today - timedelta(days=n)) for n in range(3, 60)])
    (p,) = (await client.get("/api/ledger")).json()["projects"]
    assert p["unknown"] == 0 and p["model_paid_usd"] == 30 and p["total_monthly_usd"] == 30
    costs = (await client.get("/api/costs")).json()
    assert costs["projects"][0]["model_paid_usd"] == 30
    assert costs["projects"][0]["model_paid_incomplete"] is False
    week = (await client.get("/api/ledger?days=7")).json()["projects"][0]
    assert week["model_paid_usd"] == 7 and week["total_monthly_usd"] == 30


def test_a_zero_cost_item_counts_as_recorded():
    dcl = _project("DCL")
    reg = _build([dcl], [], items={dcl.id: [("Domain", 0.0, "recurring")]})
    (pl,) = reg.projects
    assert pl.recorded and pl.total_usd == 0


def test_a_stored_nan_figure_is_written_over():
    from src.ledger.totals import _number
    assert _number("NaN") is None and _number(float("inf")) is None and _number("6.5") == 6.5


async def test_a_cancelling_anthropic_vendor_with_no_key_named_holds_totals(client, db,
                                                                            anthropic_settings):
    from src.ledger.totals import write_totals
    await new_project(client, "DIY Cut List", "DCL", monthly_cost_usd=6)
    await add_vendor(client, name="Anthropic API", billing="per-use", amount_usd=0,
                     status="cancelling", projects=[{"project": "DCL"}])
    anthropic_settings()
    assert "DCL" in (await write_totals()).unknown


async def test_a_status_note_close_to_the_checks_is_left_alone(client, db):
    from src.ledger.dashboard_fixes import APEX_STATUS_WAS, run as fixes
    await _as_the_check_found_it(client, db)
    edited = APEX_STATUS_WAS.replace("Open:", "Done: the first handoff. Open:")
    await db.execute("update projects set status_note = $1 where key = 'APX'", edited)
    result = await fixes(apply=True)
    assert any("status note has changed" in p for p in result.problems)
    assert await db.fetchval("select status_note from projects where key = 'APX'") == edited


async def test_totals_leave_a_project_with_nothing_recorded_alone(client, db):
    from src.ledger.totals import write_totals
    bare = await new_project(client, "BATCH", "BAT", monthly_cost_usd=4)
    result = await write_totals()
    assert result.unknown == ["BAT"] and result.changed == []
    assert (await client.get(f"/api/projects/{bare['id']}")).json()["monthly_cost_usd"] == 4


def test_owner_goes_by_every_register_vendor():
    """A docs item that is another register vendor's isn't covered by a shorter name this
    project uses: "Google Analytics 4" stays a docs cost when only "Google" is linked here."""
    ggd = _project("GGD")
    google = _vendor("Google", ggd, amount_usd=1)
    analytics = _vendor("Google Analytics", ggd, billing="free")
    analytics.dependencies = []  # in the register, not linked to GGD
    reg = _build([ggd], [google, analytics],
                 items={ggd.id: [("Google Analytics 4", 2.0, "recurring")]})
    (pl,) = reg.projects
    assert pl.docs_usd == 2 and pl.total_usd == 3


async def test_a_first_read_goes_back_further_in_pieces():
    seen = []

    def handler(request):
        seen.append(request.url.params)
        return httpx.Response(200, json={"data": [], "has_more": False,
                                         "data_refreshed_at": "2026-12-29T16:00:00Z"})
    async with mock(handler) as client:
        read = await anthropic_cost.read(client, ADMIN_KEY, KEY_ID, NOW)
    # Nothing stored: from the API's first day, Jan 1, in 30-day pieces
    assert seen[0]["starting_at"] == "2026-01-01T00:00:00Z"
    assert seen[-1]["ending_at"] == "2026-12-29T00:00:00Z"
    assert len(seen) == 13  # 362 days
    assert all(p["ending_at"] == n["starting_at"] for p, n in zip(seen, seen[1:]))
    assert read.spend_covers[0][0] == date(2026, 1, 1)
    assert read.spend_start == date(2026, 1, 1)
    assert run.complete_through(None, None, read.spend_covers, read.spend_start) == (
        date(2026, 1, 1), date(2026, 12, 29))
    # The page still shows 30 days
    assert read.status == "last 30 days"


async def test_a_partial_day_is_not_stored():
    def handler(request):
        return httpx.Response(200, json={
            "data": [cost_row("2026-12-26", "m", "100.0"), cost_row("2026-12-27", "m", "100.0"),
                     cost_row("2026-12-28", "m", "50.0")],
            "has_more": False, "data_refreshed_at": "2026-12-28T09:00:00Z"})
    async with mock(handler) as client:
        read = await anthropic_cost.read(client, ADMIN_KEY, KEY_ID, NOW, RECENT)
    # Data is complete up to Dec 28, 09:00: Dec 28 is partial, so the read covers up to Dec 27
    assert [s.day for s in read.spend] == [date(2026, 12, 26), date(2026, 12, 27)]
    assert read.spend_replaces == [(date(2026, 11, 29), date(2026, 12, 28))]
    assert "complete up to" in read.note
    # Named by the days it holds, which end before today
    assert read.status == "29 days to Dec 27"
    assert {f.label for f in read.facts} >= {"29 days to Dec 27", "7 days to Dec 27"}


async def test_an_empty_older_piece_with_no_date_keeps_its_stored_days():
    """In a long read, a piece with no rows and no data_refreshed_at says nothing about its
    days: they aren't replaced with $0. Another piece's complete data still shows the history
    is complete through it."""
    def handler(request):
        start = request.url.params["starting_at"]
        if start < "2026-11-27":
            return httpx.Response(200, json={"data": [], "has_more": False,
                                             "data_refreshed_at": None})
        rows = [cost_row("2026-12-20", "m", "100.0")] if start.startswith("2026-11-27") else []
        return httpx.Response(200, json={"data": rows, "has_more": False,
                                         "data_refreshed_at": "2026-12-29T16:00:00Z"})
    async with mock(handler) as client:
        read = await anthropic_cost.read(client, ADMIN_KEY, KEY_ID, NOW)
    # Pieces of Nov 27 to Dec 27 and Dec 27 to 29
    assert read.spend_replaces == [(date(2026, 11, 27), date(2026, 12, 27)),
                                   (date(2026, 12, 27), date(2026, 12, 29))]
    assert read.spend_covers[0] == (date(2026, 1, 1), date(2026, 1, 31))
    assert run.complete_through(None, None, read.spend_covers,
                                read.spend_start)[1] == date(2026, 12, 29)
    assert [s.day for s in read.spend] == [date(2026, 12, 20)]


async def test_a_piece_with_no_date_past_the_data_is_not_counted_complete():
    def handler(request):
        if request.url.params["starting_at"] >= "2026-11-27":
            return httpx.Response(200, json={"data": [], "has_more": False,
                                             "data_refreshed_at": None})
        return httpx.Response(200, json={"data": [], "has_more": False,
                                         "data_refreshed_at": "2026-12-10T16:00:00Z"})
    async with mock(handler) as client:
        read = await anthropic_cost.read(client, ADMIN_KEY, KEY_ID, NOW)
    # The data is complete to Dec 10, so the piece from Nov 27 to Dec 27 isn't vouched for:
    # its days aren't replaced or counted, and the next read starts there again
    assert max(to for _, to in read.spend_covers) == date(2026, 11, 27)
    assert max(to for _, to in read.spend_replaces) == date(2026, 11, 27)
    assert read.status == "30 days to Nov 26"
    # The figures stop a month ago: the feed asks for a look
    assert read.health == "warn"


@pytest.mark.parametrize("known, covers, expected", [
    ((None, None), [(date(2026, 1, 1), date(2026, 1, 31))], (date(2026, 1, 1), date(2026, 1, 31))),
    # A read from 30 days back moves the end on
    ((date(2026, 1, 1), date(2026, 12, 20)), [(date(2026, 11, 20), date(2026, 12, 28))],
     (date(2026, 1, 1), date(2026, 12, 28))),
    # A gap stops it: the next read starts at the gap
    ((date(2026, 1, 1), date(2026, 10, 1)),
     [(date(2026, 10, 1), date(2026, 10, 31)), (date(2026, 11, 30), date(2026, 12, 28))],
     (date(2026, 1, 1), date(2026, 10, 31))),
    # A first read whose first piece wasn't complete marks nothing: the next starts back there
    ((None, None), [(date(2026, 1, 31), date(2026, 12, 28))], (None, None)),
])
def test_the_stored_history_grows_only_without_gaps(known, covers, expected):
    start = covers[0][0] if known[1] else date(2026, 1, 1)
    assert run.complete_through(*known, covers, start) == expected


def test_history_older_than_a_read_goes_back_starts_again():
    """Stored history ending before the read's first day (older than a year) can't grow from
    there: it starts again at the read's first day."""
    start = date(2027, 3, 2)
    covers = [(start, date(2027, 4, 1)), (date(2027, 4, 1), date(2028, 2, 28))]
    assert run.complete_through(date(2026, 1, 1), date(2026, 6, 1), covers, start) == (
        start, date(2028, 2, 28))


async def test_a_gap_between_complete_pieces_is_not_shown_as_zero():
    """Pieces Oct 28 to Nov 27, Nov 27 to Dec 27 and Dec 27 to 29. The middle one comes back
    complete only to before its start, so it vouches for nothing: the page's figures stop at
    the gap and the feed asks for a look, and the stored history doesn't move past it."""
    def handler(request):
        start = request.url.params["starting_at"]
        refreshed = ("2026-11-20T00:00:00Z" if start.startswith("2026-11-27")
                     else "2026-12-29T16:00:00Z")
        return httpx.Response(200, json={"data": [], "has_more": False,
                                         "data_refreshed_at": refreshed})
    async with mock(handler) as client:
        read = await anthropic_cost.read(client, ADMIN_KEY, KEY_ID, NOW, date(2026, 10, 28))
    assert read.spend_covers == [(date(2026, 10, 28), date(2026, 11, 27)),
                                 (date(2026, 12, 27), date(2026, 12, 29))]
    assert read.health == "warn" and "read again next time" in read.note
    assert read.status == "30 days to Nov 26"
    assert run.complete_through(date(2026, 1, 1), date(2026, 10, 28), read.spend_covers,
                                read.spend_start) == (date(2026, 1, 1), date(2026, 11, 27))


async def test_more_rows_with_no_next_page_fail_the_read():
    def handler(request):
        return httpx.Response(200, json={"data": [cost_row("2026-12-27", "m", "1.0")],
                                         "has_more": True, "next_page": None,
                                         "data_refreshed_at": "2026-12-29T16:00:00Z"})
    async with mock(handler) as client:
        with pytest.raises(IngestError, match="no next page"):
            await anthropic_cost.read(client, ADMIN_KEY, KEY_ID, NOW)


async def test_history_stays_while_the_target_is_named(client, db, anthropic_settings):
    await new_project(client, "DIY Cut List", "DCL")
    anthropic_settings(anthropic_cost_targets=f"DCL={KEY_ID}", anthropic_admin_key=ADMIN_KEY)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    seen = []

    def handler(request):
        seen.append(request.url.params["starting_at"])
        return report([cost_row((now - timedelta(days=1)).date(), "m", "100.0")])(request)
    await ingest(handler, now)
    assert len(seen) > 1  # the first read went back further, in pieces
    # The admin key taken out (or being changed): no reads, but the days stay
    anthropic_settings(anthropic_cost_targets=f"DCL={KEY_ID}")
    await ingest(report([]), now + timedelta(hours=7))
    assert await db.fetchval("select count(*) from api_spend_days") == 1


def test_cli_takes_the_flags(monkeypatch):
    from src.ledger import __main__ as cli
    called = []

    async def fake(**kwargs):
        called.append(kwargs)
        return 0
    monkeypatch.setitem(cli.COMMANDS, "fixes", fake)
    monkeypatch.setitem(cli.COMMANDS, "totals", fake)
    assert cli.main(["fixes"]) == 0 and cli.main(["fixes", "--apply"]) == 0
    assert cli.main(["totals", "--dry-run"]) == 0
    assert called == [{}, {"apply": True}, {"dry_run": True}]
    assert cli.main(["fixes", "--dry-run"]) == 2
    assert cli.main(["seed", "--apply"]) == 2
