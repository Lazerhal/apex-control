"""Ledger's register: every project's costs, dependencies and status (src/ledger/register.py,
GET /api/ledger and its writes, and `python -m src.ledger seed`)."""
import uuid
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from src.ledger import register
from src.ledger.register import build, split, vendor_monthly


# ── The arithmetic, on plain objects ──────────────────────────────

@pytest.mark.parametrize("billing, amount, status, expected", [
    ("fixed-monthly", 20, "active", 20.0),
    ("fixed-annual", 120, "active", 10.0),
    ("per-use", 3.5, "active", 3.5),
    ("free", None, "active", 0.0),
    ("one-time", 50, "active", 0.0),
    ("fixed-monthly", 20, "cancelling", 20.0),  # billed to the end of what was paid
    ("fixed-monthly", None, "active", None),  # no amount: not known
    (None, 20, "active", None),  # no billing: not known
    ("fixed-monthly", 20, "trial", 0.0),
    ("fixed-monthly", None, "planned", 0.0),
    ("fixed-monthly", 20, "paused", 0.0),
    (None, None, "cancelled", 0.0),
    ("fixed-monthly", float("nan"), "active", None),
])
def test_vendor_monthly(billing, amount, status, expected):
    assert vendor_monthly(billing, amount, status) == expected


def test_split_shares():
    a, b, c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    assert split([]).shared_pct == 100
    even = split([(a, None), (b, None)])
    assert even.shares == {a: 50, b: 50} and even.shared_pct == 0
    mixed = split([(a, 60), (b, None), (c, None)])
    assert mixed.shares == {a: 60, b: 20, c: 20} and mixed.shared_pct == 0
    # Every share named and under 100: the rest is shared
    partly = split([(a, 30), (b, 20)])
    assert partly.shares == {a: 30, b: 20} and partly.shared_pct == 50
    over = split([(a, 90), (b, 60), (c, None)])
    assert over.named_pct == 150 and over.shared_pct == 0
    assert over.shares == {a: 60, b: 40, c: 0}


def project(name, key, status_note="On track", stage="live"):
    return SimpleNamespace(id=uuid.uuid4(), name=name, key=key, apex_id=f"X-{key}",
                           status_note=status_note, stage=stage)


def vendor(name, *, billing="fixed-monthly", amount_usd=None, status="active", renews_on=None,
           uses=()):
    v = SimpleNamespace(id=uuid.uuid4(), name=name, billing=billing, amount_usd=amount_usd,
                        status=status, renews_on=renews_on, category="hosting")
    v.dependencies = [SimpleNamespace(project_id=p.id, status=dep_status, share_pct=share,
                                      purpose=None, criticality="important")
                      for p, dep_status, share in uses]
    return v


TODAY = date(2026, 12, 24)


def run(projects, vendors, items=None, services=None, model_paid=None, income=None, days=30):
    return build(projects=projects, vendors=vendors, items_by_project=items or {},
                 services_by_project=services or {}, model_paid=model_paid or {},
                 income_net=income or {}, today=TODAY, days=days)


def fields(gaps):
    return sorted((g.field, g.text) for g in gaps)


def test_a_project_with_nothing_recorded_says_so():
    apx = project("APEX", "APX", status_note=None)
    reg = run([apx], [])
    (pl,) = reg.projects
    assert pl.money == "nothing" and pl.total_usd == 0 and pl.dependencies == []
    assert [g.field for g in pl.gaps] == ["dependencies", "status_note"]
    assert [g.field for g in reg.gaps] == ["dependencies", "status_note"]


def test_shared_vendor_splits_and_unknowns_are_listed():
    ggd, dcl = project("GearGame Daily", "GGD"), project("DIY Cutlist", "DCL")
    sentry = vendor("Sentry", amount_usd=26, uses=[(ggd, "in-use", None), (dcl, "in-use", None)])
    railway = vendor("Railway", uses=[(ggd, "in-use", None)])  # no amount yet
    resend = vendor("Resend", status="planned", uses=[(dcl, "planned", None)])
    render = vendor("Render", billing=None)  # nobody yet, nothing known
    reg = run([dcl, ggd], [sentry, railway, resend, render])
    by_key = {pl.project.key: pl for pl in reg.projects}
    assert by_key["GGD"].vendors_usd == 13 and by_key["GGD"].unknown == 1
    assert by_key["GGD"].money == "unknown"
    assert by_key["DCL"].vendors_usd == 13 and by_key["DCL"].unknown == 0
    assert by_key["DCL"].money == "no-income"
    # A planned use takes no share and costs nothing yet
    planned = [line for line in by_key["DCL"].dependencies if line.vendor is resend][0]
    assert planned.monthly_usd == 0 and planned.share_pct == 0
    assert reg.shared_usd == 0 and reg.shared_unknown == 1  # Render
    assert ("amount", "Railway: what does it cost?") in fields(reg.gaps)
    assert any(g.field == "billing" and g.vendor_id == render.id for g in reg.gaps)
    assert any(g.field == "projects" and g.vendor_id == render.id for g in reg.gaps)
    # A vendor's gap also shows under each project using it, and once in the whole list
    assert [g.field for g in by_key["GGD"].gaps] == ["amount"]
    assert sum(1 for g in reg.gaps if g.vendor_id == railway.id) == 1


def test_docs_costs_are_added_once_and_a_disagreement_is_listed():
    dcl = project("DIY Cutlist", "DCL")
    supabase = vendor("Supabase", amount_usd=25, uses=[(dcl, "in-use", None)])
    services = {dcl.id: [SimpleNamespace(name="supabase", monthly_cost_usd=30),
                         SimpleNamespace(name="Vercel", monthly_cost_usd=20),
                         SimpleNamespace(name="Domain", monthly_cost_usd=1)]}
    items = {dcl.id: [("Domain", 1.0, "recurring"), ("Fonts", None, "one-time")]}
    reg = run([dcl], [supabase], items=items, services=services, model_paid={dcl.id: 2.5},
              income={dcl.id: (100.0, True)})
    (pl,) = reg.projects
    # Supabase counts once (the register's figure); Vercel and the domain come from the docs
    assert pl.vendors_usd == 25 and pl.docs_usd == 21 and pl.docs_named == 1
    assert pl.total_usd == 48.5 and pl.net_usd == 51.5 and pl.money == "covered"
    (line,) = pl.dependencies
    assert line.docs_monthly_usd == 30 and line.docs_differ
    assert [g.field for g in pl.gaps] == ["docs"]


def test_a_planned_vendor_leaves_the_docs_cost_counted_and_listed():
    ggd = project("GearGame Daily", "GGD")
    plausible = vendor("Plausible", status="planned", uses=[(ggd, "planned", None)])
    services = {ggd.id: [SimpleNamespace(name="Plausible", monthly_cost_usd=20)]}
    reg = run([ggd], [plausible], services=services)
    (pl,) = reg.projects
    assert pl.docs_usd == 20 and pl.docs_named == 0 and pl.money == "no-income"
    assert [g.text for g in pl.gaps if g.field == "docs"] == [
        "Plausible: GearGame Daily's docs say $20.00 a month, but Ledger has it as planned: "
        "is it in use now?"]


def test_per_use_docs_costs_are_unknown_not_free():
    dcl = project("DIY Cutlist", "DCL")
    items = {dcl.id: [("OpenAI", None, "per-use"), ("Logo", None, "one-time"),
                      ("Odd", None, "other"), ("GitHub", None, "free"),
                      ("Hosting", None, "recurring")]}
    reg = run([dcl], [], items=items)
    (pl,) = reg.projects
    assert pl.unknown == 3 and pl.money == "unknown" and reg.unknown_total == 3
    assert [g.text for g in pl.gaps] == [
        "OpenAI: DIY Cutlist's docs list it per use, with no monthly figure: add it as a vendor "
        "with what a month costs",
        "Odd: DIY Cutlist's docs list it with a type Ledger can't read: add it as a vendor with "
        "what a month costs",
        "Hosting: DIY Cutlist's docs list it with no amount: add it as a vendor with what a "
        "month costs"]
    items[dcl.id] = items[dcl.id][:3]
    # A vendor of the same name covers it
    openai = vendor("openai", billing="per-use", amount_usd=4, uses=[(dcl, "in-use", None)])
    odd = vendor("Odd", amount_usd=1, uses=[(dcl, "in-use", None)])
    (pl,) = run([dcl], [openai, odd], items=items).projects
    assert pl.unknown == 0 and pl.docs_named == 2 and pl.total_usd == 5


def test_net_is_a_month_whatever_the_window():
    vlf = project("VoltForge", "VLF")
    host = vendor("Host", amount_usd=30, uses=[(vlf, "in-use", None)])
    reg = run([vlf], [host], model_paid={vlf.id: 9.0}, income={vlf.id: (45.0, True)}, days=90)
    (pl,) = reg.projects
    # $45 in 90 days is $15 a month; $9 of models is $3 a month
    assert pl.income_net_usd == 45 and pl.model_paid_usd == 9
    assert pl.total_usd == 33 and pl.net_usd == -18 and pl.money == "short"


def test_an_unknown_vendor_counts_once_in_the_total():
    a, b = project("A", "AAA"), project("B", "BBB")
    v = vendor("Big", uses=[(a, "in-use", 30), (b, "in-use", 30)])  # 40% shared too
    reg = run([a, b], [v])
    assert [pl.unknown for pl in reg.projects] == [1, 1] and reg.shared_unknown == 1
    assert reg.unknown_vendors == 1 and reg.unknown_total == 1


def test_docs_giving_the_whole_bill_or_the_share_agree():
    ggd, dcl = project("GearGame Daily", "GGD"), project("DIY Cutlist", "DCL")
    sentry = vendor("Sentry", amount_usd=26, uses=[(ggd, "in-use", None), (dcl, "in-use", None)])
    services = {ggd.id: [SimpleNamespace(name="Sentry", monthly_cost_usd=26)],  # whole bill
                dcl.id: [SimpleNamespace(name="Sentry", monthly_cost_usd=13)]}  # its share
    reg = run([ggd, dcl], [sentry], services=services)
    assert not any(g.field == "docs" for g in reg.gaps)
    services[ggd.id][0].monthly_cost_usd = 40
    reg = run([ggd, dcl], [sentry], services=services)
    (gap,) = [g for g in reg.gaps if g.field == "docs"]
    assert gap.text == ("Sentry: GearGame Daily's docs say $40.00 a month, Ledger has $13.00 for "
                        "GearGame Daily ($26.00 in all): which is right?")


def test_docs_with_no_figure_are_unknown_not_zero():
    dcl = project("DIY Cutlist", "DCL")
    # A per-use item gives no figure, so the service of the same name is the docs' figure
    items = {dcl.id: [("Supabase", None, "per-use")]}
    services = {dcl.id: [SimpleNamespace(name="Supabase", monthly_cost_usd=25),
                         SimpleNamespace(name="Mailer", monthly_cost_usd=None)]}
    supabase = vendor("Supabase", amount_usd=25, uses=[(dcl, "in-use", None)])
    reg = run([dcl], [supabase], items=items, services=services)
    (pl,) = reg.projects
    assert pl.dependencies[0].docs_monthly_usd == 25 and not pl.dependencies[0].docs_differ
    assert pl.unknown == 1 and pl.money == "unknown"
    assert [g.text for g in pl.gaps] == [
        "Mailer: DIY Cutlist's docs give it no monthly cost: add it as a vendor with what it "
        "costs"]


def test_costs_more_than_it_earns():
    vlf = project("VoltForge", "VLF")
    gumroad = vendor("Gumroad", billing="per-use", amount_usd=0, uses=[(vlf, "in-use", None)])
    host = vendor("Host", amount_usd=10, uses=[(vlf, "in-use", None)])
    reg = run([vlf], [gumroad, host], income={vlf.id: (4.0, True)})
    assert reg.projects[0].money == "short" and reg.projects[0].net_usd == -6


def test_renewals_and_dates_to_fill():
    apx = project("APEX", "APX")
    domain = vendor("lazerhal.dev domain", billing="fixed-annual", amount_usd=12,
                    renews_on=TODAY + timedelta(days=10), uses=[(apx, "in-use", None)])
    old = vendor("Old plan", billing="fixed-annual", amount_usd=60,
                 renews_on=TODAY - timedelta(days=3), uses=[(apx, "in-use", None)])
    undated = vendor("Undated", billing="fixed-annual", amount_usd=24,
                     uses=[(apx, "in-use", None)])
    trial = vendor("Trial", status="trial", amount_usd=9, uses=[(apx, "in-use", None)])
    later = vendor("Later", amount_usd=5, renews_on=TODAY + timedelta(days=90),
                   uses=[(apx, "in-use", None)])
    reg = run([apx], [domain, old, undated, trial, later])
    assert [(r.vendor.name, r.days) for r in reg.renewals] == [("Old plan", -3),
                                                                ("lazerhal.dev domain", 10)]
    texts = [g.text for g in reg.gaps if g.field == "renews_on"]
    assert "Undated: when is the next renewal?" in texts
    assert "Trial: when is the trial end?" in texts
    assert any(t.startswith("Old plan: its renewal date (2026-12-21) has passed") for t in texts)
    assert reg.projects[0].vendors_usd == round(1 + 5 + 2 + 5, 4)  # the trial costs 0 for now


def test_shares_over_100_are_listed():
    a, b = project("A", "AAA"), project("B", "BBB")
    v = vendor("Big", amount_usd=100, uses=[(a, "in-use", 80), (b, "in-use", 40)])
    reg = run([a, b], [v])
    assert any(g.field == "shares" and "120%" in g.text for g in reg.gaps)
    assert sum(pl.vendors_usd for pl in reg.projects) == pytest.approx(100)


def test_money_statuses_are_the_schemas():
    from src.api.ledger_schemas import LedgerProjectStatus
    annotation = LedgerProjectStatus.model_fields["money"].annotation
    assert set(annotation.__args__) == set(register.MONEY_STATUSES)


# ── The API ───────────────────────────────────────────────────────

async def new_project(client, name, key, **fields):
    res = await client.post("/api/projects", json={"name": name, "type": "saas", "key": key,
                                                   **fields})
    assert res.status_code == 201, res.text
    return res.json()


async def add_vendor(client, **body):
    res = await client.post("/api/ledger/vendors", json={"name": "Railway", **body})
    assert res.status_code == 201, res.text
    return res.json()


async def ledger(client, query=""):
    res = await client.get("/api/ledger" + query)
    assert res.status_code == 200, res.text
    return res.json()


async def test_empty(client):
    body = await ledger(client)
    assert body["projects"] == body["vendors"] == body["renewals"] == body["gaps"] == []
    assert body["days"] == 30 and body["totals"]["gaps"] == 0


async def test_every_live_project_is_listed_with_its_status(client):
    await new_project(client, "apex", "APX", stage="live", status_note="Stage 4 under way")
    gone = await new_project(client, "old", "OLD")
    assert (await client.delete(f"/api/projects/{gone['id']}")).status_code in (200, 204)
    body = await ledger(client)
    (p,) = body["projects"]
    assert p["project"]["key"] == "APX"
    assert p["status"]["stage"] == "live" and p["status"]["status_note"] == "Stage 4 under way"
    assert p["status"]["money"] == "nothing"
    assert [g["field"] for g in p["gaps"]] == ["dependencies"]


async def test_add_change_and_split_a_vendor(client, db):
    await new_project(client, "games", "GGD", status_note="ok")
    await new_project(client, "cutlist", "DCL", status_note="ok")
    item = await add_vendor(client, name=" Sentry ", category="monitoring",
                            billing="fixed-monthly", amount_usd=26,
                            projects=[{"project": "ggd", "purpose": "Errors"},
                                      {"project": "DCL", "criticality": "critical"}])
    assert item["name"] == "Sentry" and item["monthly_usd"] == 26 and item["source"] == "hunter"
    assert [(u["project"]["key"], u["share_pct"]) for u in item["projects"]] == [
        ("DCL", 50), ("GGD", 50)]
    body = await ledger(client)
    assert {p["project"]["key"]: p["vendors_monthly_usd"] for p in body["projects"]} == {
        "DCL": 13, "GGD": 13}
    dep = body["projects"][0]["dependencies"][0]
    assert dep["vendor"] == "Sentry" and dep["criticality"] == "critical"
    assert dep["share_pct_set"] is None and dep["share_pct"] == 50

    changed = await client.patch(f"/api/ledger/vendors/{item['id']}",
                                 json={"billing": "fixed-annual", "amount_usd": 120,
                                       "renews_on": "2027-01-05"})
    assert changed.status_code == 200, changed.text
    assert changed.json()["monthly_usd"] == 10
    res = await client.put(f"/api/ledger/vendors/{item['id']}/projects/GGD",
                           json={"share_pct": 70, "purpose": "Errors"})
    assert res.status_code == 200, res.text
    assert {u["project"]["key"]: u["share_pct"] for u in res.json()["projects"]} == {
        "GGD": 70, "DCL": 30}
    event = await db.fetchrow("select * from events where kind = 'ledger.dependency.set'")
    assert event["module"] == "ledger"

    res = await client.delete(f"/api/ledger/vendors/{item['id']}/projects/DCL")
    assert res.status_code == 200 and [u["project"]["key"] for u in res.json()["projects"]] == [
        "GGD"]
    # 70% named, nobody else: the rest is shared
    assert res.json()["shared_pct"] == 30
    assert (await client.delete(f"/api/ledger/vendors/{item['id']}/projects/DCL")).status_code == 404

    assert (await client.delete(f"/api/ledger/vendors/{item['id']}")).status_code == 200
    assert (await ledger(client))["vendors"] == []
    assert await db.fetchval("select count(*) from ledger_dependencies") == 0


async def test_unknown_values_stay_unknown_and_are_listed(client):
    await new_project(client, "games", "GGD", status_note="ok")
    item = await add_vendor(client, projects=[{"project": "GGD"}])
    assert item["billing"] is None and item["amount_usd"] is None and item["monthly_usd"] is None
    body = await ledger(client)
    (p,) = body["projects"]
    assert p["status"]["money"] == "unknown" and p["unknown"] == 1
    assert [g["field"] for g in p["gaps"]] == ["billing"]
    assert body["totals"]["unknown"] == 1 and body["totals"]["gaps"] == 1


async def test_names_are_unique_whatever_the_case(client):
    item = await add_vendor(client)
    res = await client.post("/api/ledger/vendors", json={"name": "railway"})
    assert res.status_code == 409
    other = await add_vendor(client, name="Render")
    res = await client.patch(f"/api/ledger/vendors/{other['id']}", json={"name": "RAILWAY"})
    assert res.status_code == 409
    # Its own name in another case is fine
    res = await client.patch(f"/api/ledger/vendors/{item['id']}", json={"name": "RailWay"})
    assert res.status_code == 200 and res.json()["name"] == "RailWay"


@pytest.mark.parametrize("body", [
    {}, {"name": ""}, {"name": "   "}, {"name": "x" * 101}, {"name": "x", "category": "rockets"},
    {"name": "x", "billing": "weekly"}, {"name": "x", "status": "maybe"},
    {"name": "x", "amount_usd": -1}, {"name": "x", "amount_usd": "NaN"},
    {"name": "x", "projects": [{"project": "GGD"}, {"project": "ggd"}]},
    {"name": "x", "projects": [{"project": "GGD", "share_pct": 101}]},
    {"name": "x", "projects": [{"project": "GGD", "status": "maybe"}]},
    {"name": "x", "surprise": 1},
])
async def test_bad_vendors_are_refused(client, body):
    await new_project(client, "games", "GGD")
    res = await client.post("/api/ledger/vendors", json=body)
    assert res.status_code == 422, res.text


async def test_unknown_project_keys_are_named(client):
    res = await client.post("/api/ledger/vendors", json={"name": "x", "projects": [
        {"project": "ZZZ"}]})
    assert res.status_code == 422 and res.json()["detail"] == "No live project with key ZZZ"
    item = await add_vendor(client)
    res = await client.put(f"/api/ledger/vendors/{item['id']}/projects/zzz", json={})
    assert res.status_code == 422 and res.json()["detail"] == "No live project with key ZZZ"


async def test_patch_clears_and_refuses_nulls(client):
    item = await add_vendor(client, billing="fixed-monthly", amount_usd=5, plan="Hobby")
    res = await client.patch(f"/api/ledger/vendors/{item['id']}",
                             json={"amount_usd": None, "plan": None})
    assert res.status_code == 200 and res.json()["amount_usd"] is None
    assert res.json()["plan"] is None and res.json()["billing"] == "fixed-monthly"
    for field in ("name", "category", "status"):
        res = await client.patch(f"/api/ledger/vendors/{item['id']}", json={field: None})
        assert res.status_code == 422, field
    missing = f"/api/ledger/vendors/{uuid.uuid4()}"
    assert (await client.patch(missing, json={"plan": "x"})).status_code == 404
    assert (await client.delete(missing)).status_code == 404


async def test_model_spend_and_income_count_against_costs(client, db):
    dcl = await new_project(client, "cutlist", "DCL", status_note="ok")
    await add_vendor(client, name="Supabase", billing="fixed-monthly", amount_usd=25,
                     projects=[{"project": "DCL"}])
    pid = uuid.UUID(dcl["id"])
    await db.execute(
        "insert into model_runs (id, project_id, task_type, model, provider, routing_class, "
        "cost_usd, status, created_at) values (gen_random_uuid(), $1, 't', 'm', 'p', '1.5', 2, "
        "'ok', now()), (gen_random_uuid(), $1, 't', 'm', 'p', 'plan', 50, 'ok', now())", pid)
    await db.execute(
        "insert into income_records (source, account, external_id, kind, project_id, "
        "occurred_at, currency, amount_minor, fee_minor, net_minor) values "
        "('stripe', 'DCL', 'a', 'sale', $1, now(), 'usd', 10000, 300, 9700), "
        "('stripe', 'DCL', 'b', 'sale', $1, now(), 'eur', 5000, 0, 5000), "
        "('stripe', 'DCL', 'c', 'sale', $1, now() - interval '40 days', 'usd', 999, 0, 999)", pid)
    (p,) = (await ledger(client))["projects"]
    # On-plan runs cost nothing extra; euros and income past the window don't count
    assert p["model_paid_usd"] == 2 and p["income_net_usd"] == 97 and p["has_income"]
    assert p["total_monthly_usd"] == 27 and p["net_usd"] == 70
    assert p["status"]["money"] == "covered"


async def test_renewals_come_up(client):
    from datetime import datetime, timezone
    today = datetime.now(timezone.utc).date()
    await add_vendor(client, name="lazerhal.dev domain", category="domain",
                     billing="fixed-annual", amount_usd=12,
                     renews_on=(today + timedelta(days=5)).isoformat())
    await add_vendor(client, name="Far", billing="fixed-monthly", amount_usd=1,
                     renews_on=(today + timedelta(days=200)).isoformat())
    body = await ledger(client)
    assert [(r["vendor"], r["days"]) for r in body["renewals"]] == [("lazerhal.dev domain", 5)]


async def test_bot_key_can_read_it(app):
    import httpx
    from tests.conftest import OWNER_BOT_KEY
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="https://test") as bot:
        res = await bot.get("/api/ledger", headers={"X-Bot-Auth": OWNER_BOT_KEY})
    assert res.status_code == 200


async def test_needs_a_login(anon):
    assert (await anon.get("/api/ledger")).status_code == 401
    assert (await anon.post("/api/ledger/vendors", json={"name": "x"})).status_code == 401


# ── The seed ──────────────────────────────────────────────────────

async def test_seed_adds_only_whats_missing(client, db):
    from src.ledger.seed import KNOWN, seed
    await new_project(client, "apex", "APX")
    await new_project(client, "games", "GGD")
    mine = await add_vendor(client, name="railway", billing="fixed-monthly", amount_usd=5)
    first = await seed()
    names = {k.name for k in KNOWN}
    assert set(first.vendors_added) == names - {"Railway"}
    assert first.vendors_kept == ["railway"]
    assert set(first.missing_projects) == {"DCL", "VLF"}
    # Hunter's own Railway is left as it was, without GGD added to it
    row = await db.fetchrow("select * from ledger_vendors where id = $1", uuid.UUID(mine["id"]))
    assert row["source"] == "hunter" and float(row["amount_usd"]) == 5
    assert await db.fetchval("select count(*) from ledger_dependencies where vendor_id = $1",
                             uuid.UUID(mine["id"])) == 0
    seeded = await db.fetchrow("select * from ledger_vendors where name = 'Sentry'")
    assert seeded["source"] == "seed" and seeded["amount_usd"] is None
    assert seeded["billing"] is None and seeded["notes"].startswith("Seeded from")
    uses = await db.fetchval("select count(*) from ledger_dependencies")
    assert uses == len(first.uses_added) and uses > 0

    again = await seed()
    assert again.vendors_added == [] and again.uses_added == []
    assert await db.fetchval("select count(*) from ledger_dependencies") == uses
    # Nothing made up: every amount seeded is 0 (fees already out of income) or none
    amounts = await db.fetch("select name, amount_usd from ledger_vendors where source = 'seed'")
    assert all(r["amount_usd"] in (None, 0) for r in amounts)


def test_seed_entries_are_valid():
    from src.ledger.rules import (BILLING, CRITICALITY, DEPENDENCY_STATUSES, VENDOR_CATEGORIES,
                                  VENDOR_STATUSES)
    from src.ledger.seed import KNOWN
    names = [k.name.lower() for k in KNOWN]
    assert len(names) == len(set(names))
    for k in KNOWN:
        assert k.category in VENDOR_CATEGORIES and k.status in VENDOR_STATUSES
        assert k.billing is None or k.billing in BILLING
        assert len(k.name) <= 100 and k.seen_in
        keys = [u.project for u in k.uses]
        assert len(keys) == len(set(keys))
        for u in k.uses:
            assert u.criticality in CRITICALITY and u.status in DEPENDENCY_STATUSES
            # A planned vendor is not in use anywhere yet
            assert k.status != "planned" or u.status == "planned"


def test_cli_knows_seed(monkeypatch):
    from src.ledger import __main__ as cli
    called = []

    async def fake():
        called.append(True)
        return 0
    monkeypatch.setitem(cli.COMMANDS, "seed", fake)
    assert cli.main(["seed"]) == 0 and called
    assert cli.main(["seed", "extra"]) == 2
