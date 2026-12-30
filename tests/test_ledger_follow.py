"""A change on the Costs page carries through: the docs' lines for the vendor (src/ledger/follow.py),
each project's monthly costs and revenue (src/ledger/totals.py), and what happens when two of
Ledger's writers, or Ledger and an edit, meet (src/ledger/lock.py)."""
import asyncio
import uuid

import asyncpg
import pytest

APX_VENDOR = dict(name="Claude", category="ai", plan="Pro", billing="fixed-monthly", amount_usd=20)


@pytest.fixture(autouse=True)
def no_cost_targets(monkeypatch):
    from src.config import get_settings
    monkeypatch.setattr(get_settings(), "anthropic_cost_targets", "")


async def new_project(client, key, **fields):
    res = await client.post("/api/projects", json={"name": f"Project {key}", "type": "saas",
                                                   "key": key, **fields})
    assert res.status_code == 201, res.text
    return res.json()


async def add_vendor(client, *keys, **body):
    res = await client.post("/api/ledger/vendors", json={
        **APX_VENDOR, **body, "projects": [k if isinstance(k, dict) else {"project": k}
                                           for k in keys]})
    assert res.status_code == 201, res.text
    return res.json()


async def patch(client, vendor, **body):
    res = await client.patch(f"/api/ledger/vendors/{vendor['id']}", json=body)
    assert res.status_code == 200, res.text
    return res.json()


async def add_service(db, project, name, cost, tier=None):
    await db.execute(
        "insert into services (id, project_id, name, purpose, tier, monthly_cost_usd, "
        "criticality, status) values (gen_random_uuid(), $1, $2, 'p', $3, $4, 'important', "
        "'active')", uuid.UUID(project["id"]), name, tier, cost)


async def add_item(db, project, name, type_, amount):
    await db.execute("insert into cost_items (id, project_id, name, type, amount_usd, active) "
                     "values (gen_random_uuid(), $1, $2, $3, $4, true)",
                     uuid.UUID(project["id"]), name, type_, amount)


async def shown(client, key):
    """What the Projects page and the dashboard show for the project."""
    (p,) = [p for p in (await client.get("/api/projects")).json() if p["key"] == key]
    return p["monthly_cost_usd"], p["monthly_revenue_usd"]


async def service(db, name):
    row = await db.fetchrow("select monthly_cost_usd, tier from services where name = $1", name)
    return float(row["monthly_cost_usd"]), row["tier"]


# ── A vendor's change on every page at once ───────────────────────

async def test_a_new_plan_carries_through_to_every_figure(client, db):
    """Hunter's own case: Claude from Pro at $20 to Max at $100, on the Costs page."""
    apx = await new_project(client, "APX")
    await add_service(db, apx, "Claude Pro", 20, tier="Pro")
    claude = await add_vendor(client, "APX")
    assert await shown(client, "APX") == (20, 0)

    await patch(client, claude, plan="Max", amount_usd=100)
    assert await shown(client, "APX") == (100, 0)
    assert await service(db, "Claude Pro") == (100, "Max")
    summary = (await client.get("/api/dashboard/summary")).json()
    assert summary["financials"]["monthly_cost_usd"] == 100
    costs = (await client.get("/api/costs")).json()
    assert costs["projects"][0]["monthly_cost_usd"] == 100
    assert costs["services"][0]["monthly_cost_usd"] == 100
    (p,) = (await client.get("/api/ledger")).json()["projects"]
    assert p["total_monthly_usd"] == 100
    assert not any(g["field"] == "docs" for g in p["gaps"])
    docs = await db.fetchval("select metadata->'docs'->'costs'->>'annual_total_estimate_usd' "
                             "from projects where key = 'APX'")
    assert float(docs) == 1200


async def test_only_lines_that_had_ledgers_figure_follow(client, db):
    apx = await new_project(client, "APX")
    await add_service(db, apx, "Claude Pro", 35, tier="Team")  # someone's own figure
    await add_item(db, apx, "Claude extra seat", "fixed-annual", 240)  # $20 a month, as Ledger
    await add_item(db, apx, "Claude credits", "per-use", 5)  # no monthly figure
    await add_service(db, apx, "Claudette", 20)  # another vendor's name
    claude = await add_vendor(client, "APX")
    await patch(client, claude, amount_usd=100, plan="Max")
    assert await service(db, "Claude Pro") == (35, "Team")
    assert (await service(db, "Claudette"))[0] == 20
    items = {r["name"]: (r["type"], float(r["amount_usd"])) for r in await db.fetch(
        "select name, type, amount_usd from cost_items")}
    assert items == {"Claude extra seat": ("fixed-annual", 1200), "Claude credits": ("per-use", 5)}


async def test_lines_follow_a_share_or_the_whole_bill(client, db):
    ggd, dcl = await new_project(client, "GGD"), await new_project(client, "DCL")
    await add_service(db, ggd, "Sentry", 26)  # its docs give the whole bill
    await add_item(db, dcl, "Sentry", "fixed-monthly", 13)  # and these the project's half
    sentry = await add_vendor(client, "GGD", "DCL", name="Sentry", plan=None, amount_usd=26)
    res = await client.put(f"/api/ledger/vendors/{sentry['id']}/projects/GGD",
                           json={"share_pct": 75})
    assert res.status_code == 200, res.text
    assert (await service(db, "Sentry"))[0] == 26
    assert float(await db.fetchval("select amount_usd from cost_items")) == 6.5
    assert (await shown(client, "GGD"))[0] == 19.5 and (await shown(client, "DCL"))[0] == 6.5
    # DCL off it: GGD keeps its 75%, and DCL's own docs line is what is left of its cost
    res = await client.delete(f"/api/ledger/vendors/{sentry['id']}/projects/DCL")
    assert res.status_code == 200
    assert float(await db.fetchval("select amount_usd from cost_items")) == 6.5
    assert (await shown(client, "DCL"))[0] == 6.5


async def test_free_and_back(client, db):
    ggd = await new_project(client, "GGD")
    await add_item(db, ggd, "PostHog", "free", 0)
    posthog = await add_vendor(client, "GGD", name="PostHog", plan=None, billing="free",
                               amount_usd=None)
    await patch(client, posthog, billing="fixed-monthly", amount_usd=9)
    row = await db.fetchrow("select type, amount_usd from cost_items")
    assert (row["type"], float(row["amount_usd"])) == ("fixed-monthly", 9)
    # The amount cleared: not known, so the docs keep their last figure
    await patch(client, posthog, amount_usd=None)
    assert float(await db.fetchval("select amount_usd from cost_items")) == 9
    assert (await shown(client, "GGD"))[0] == 9


async def test_a_name_taken_is_still_refused_with_docs_lines(client, db):
    apx = await new_project(client, "APX")
    await add_service(db, apx, "Claude Pro", 20)
    claude = await add_vendor(client, "APX")
    await add_vendor(client, name="Grok")
    res = await client.patch(f"/api/ledger/vendors/{claude['id']}",
                             json={"name": "grok", "amount_usd": 100})
    assert res.status_code == 409
    assert (await service(db, "Claude Pro"))[0] == 20


async def test_several_lines_that_agree_never_each_take_the_whole_figure(client, db):
    ggd, dcl = await new_project(client, "GGD"), await new_project(client, "DCL")
    await add_service(db, ggd, "PostHog analytics", 0, tier="Free")
    await add_service(db, ggd, "PostHog replay", 0, tier="Free")
    await add_service(db, dcl, "PostHog", 0, tier="Free")  # on its own, with its cost item
    await add_item(db, dcl, "PostHog", "free", 0)
    posthog = await add_vendor(client, "GGD", "DCL", name="PostHog", plan="Free", billing="free",
                               amount_usd=None)
    await patch(client, posthog, plan="Paid", billing="fixed-monthly", amount_usd=20)
    assert await service(db, "PostHog analytics") == (0, "Paid")
    assert await service(db, "PostHog replay") == (0, "Paid")
    assert await service(db, "PostHog") == (10, "Paid")
    assert float(await db.fetchval("select amount_usd from cost_items")) == 10
    # Ledger's own figure is right, and it lists the difference
    assert (await shown(client, "GGD"))[0] == 10
    ledger = (await client.get("/api/ledger")).json()
    differ = {p["project"]["key"]: p["dependencies"][0]["docs_differ"] for p in ledger["projects"]}
    assert differ == {"GGD": True, "DCL": False}


async def names(db, table):
    return {r["name"] for r in await db.fetch(f"select name from {table}")}


async def test_a_new_name_never_counts_the_vendor_twice(client, db):
    """Claude Pro at $20 becomes Claude Max at $100: the docs' lines go with it, also the one with
    a figure of its own, so the project is $100 and not $100 and the old lines."""
    apx = await new_project(client, "APX")
    await add_service(db, apx, "Claude Pro", 20, tier="Pro")
    await add_item(db, apx, "Claude Pro extra", "fixed-monthly", 35)
    await add_item(db, apx, "Hosting", "fixed-monthly", 7)
    claude = await add_vendor(client, "APX", name="Claude Pro")
    assert (await shown(client, "APX"))[0] == 27
    await patch(client, claude, name="Claude Max", plan="Max", amount_usd=100)
    assert await service(db, "Claude Max") == (100, "Max")
    assert await names(db, "cost_items") == {"Claude Max extra", "Hosting"}
    assert (await shown(client, "APX"))[0] == 107


async def test_a_new_name_leaves_out_the_old_plan(client, db):
    apx = await new_project(client, "APX")
    await add_service(db, apx, "Claude Pro", 20, tier="Pro")
    await add_service(db, apx, "claude (API)", 5)
    claude = await add_vendor(client, "APX")
    await patch(client, claude, name="Anthropic", plan="Max")
    assert await names(db, "services") == {"Anthropic", "Anthropic (API)"}
    # A name that still covers its lines changes none of them
    await patch(client, claude, name="ANTHROPIC")
    assert await names(db, "services") == {"Anthropic", "Anthropic (API)"}


async def test_a_new_name_that_is_taken_or_too_long(client, db):
    """Every line still goes with the vendor: the old plan is kept where the name without it is
    another line's, and a long name is cut."""
    apx = await new_project(client, "APX")
    await add_service(db, apx, "Claude Pro", 20)
    await add_service(db, apx, "Anthropic", 5)  # there already, and the vendor's from now on
    await add_item(db, apx, "Claude " + "x" * 93, "fixed-monthly", 1)
    claude = await add_vendor(client, "APX")
    assert (await shown(client, "APX"))[0] == 25
    await patch(client, claude, name="Anthropic")
    assert await names(db, "services") == {"Anthropic", "Anthropic Pro"}
    assert await names(db, "cost_items") == {"Anthropic " + "x" * 90}
    assert (await shown(client, "APX"))[0] == 20


# ── "Use Ledger's figure in the docs" ─────────────────────────────

async def test_docs_take_ledgers_figure_when_asked(client, db):
    apx = await new_project(client, "APX")
    claude = await add_vendor(client, "APX", plan="Max", amount_usd=100)
    await add_service(db, apx, "Claude Pro", 20, tier="Pro")  # left behind by an earlier edit
    (p,) = (await client.get("/api/ledger")).json()["projects"]
    assert p["dependencies"][0]["docs_differ"] is True
    path = f"/api/ledger/vendors/{claude['id']}/projects/APX/docs"
    res = await client.post(path)
    assert res.status_code == 200, res.text
    assert await service(db, "Claude Pro") == (100, "Max")
    (p,) = (await client.get("/api/ledger")).json()["projects"]
    assert p["dependencies"][0]["docs_differ"] is False
    event = await db.fetchrow("select * from events where kind = 'ledger.docs.followed'")
    assert event["project_id"] == uuid.UUID(apx["id"])


async def test_docs_cant_take_a_figure_that_isnt_clear(client, db):
    apx, ggd = await new_project(client, "APX"), await new_project(client, "GGD")
    claude = await add_vendor(client, "APX")
    path = f"/api/ledger/vendors/{claude['id']}/projects"
    res = await client.post(f"{path}/APX/docs")
    assert res.status_code == 409 and "no line" in res.json()["detail"]
    await add_service(db, apx, "Claude Pro", 5)
    await add_service(db, apx, "Claude API", 6)
    res = await client.post(f"{path}/APX/docs")
    assert res.status_code == 409 and "2 services for Claude" in res.json()["detail"]
    assert (await service(db, "Claude Pro"))[0] == 5
    # A project that doesn't use it, one that isn't there, and a vendor with no price
    await add_service(db, ggd, "Claude Pro", 5)
    assert (await client.post(f"{path}/GGD/docs")).status_code == 409
    assert (await client.post(f"{path}/ZZZ/docs")).status_code == 422
    await patch(client, claude, amount_usd=None)
    res = await client.post(f"{path}/APX/docs")
    assert res.status_code == 409 and "no monthly figure" in res.json()["detail"]
    assert (await client.post(f"/api/ledger/vendors/{uuid.uuid4()}/projects/APX/docs")
            ).status_code == 404


async def test_docs_take_needs_a_login(anon):
    assert (await anon.post(f"/api/ledger/vendors/{uuid.uuid4()}/projects/APX/docs")
            ).status_code == 401


# ── Totals of a project that lost its last vendor ─────────────────

async def test_ledgers_own_old_figure_goes_to_zero_once(client, db):
    from src.ledger.totals import write_totals
    await new_project(client, "APX", monthly_cost_usd=7)
    claude = await add_vendor(client, "APX")
    assert (await shown(client, "APX"))[0] == 20
    assert (await client.delete(f"/api/ledger/vendors/{claude['id']}")).status_code == 200
    assert (await shown(client, "APX"))[0] == 0
    # From here on it is the docs' own again: a figure typed in stays
    await db.execute("update projects set monthly_cost_usd = 7 where key = 'APX'")
    result = await write_totals()
    assert result.unknown == ["APX"] and (await shown(client, "APX"))[0] == 7


async def test_model_spend_that_ages_out_lowers_the_total(client, db):
    from src.ledger.totals import write_totals
    apx = await new_project(client, "APX")
    await db.execute(
        "insert into model_runs (id, project_id, task_type, model, provider, routing_class, "
        "cost_usd, status, created_at) values (gen_random_uuid(), $1, 't', 'm', 'p', '1.5', 3, "
        "'ok', now())", uuid.UUID(apx["id"]))
    await write_totals()
    assert (await shown(client, "APX"))[0] == 3
    await db.execute("update model_runs set created_at = now() - interval '40 days'")
    await write_totals()
    assert (await shown(client, "APX"))[0] == 0


# ── Revenue from what Ledger reads ────────────────────────────────

async def add_income(db, project, external_id, net, *, age="1 day", currency="usd",
                     source="stripe", account="DCL"):
    await db.execute(
        "insert into income_records (source, account, external_id, kind, project_id, "
        "occurred_at, currency, amount_minor, fee_minor, net_minor) values "
        f"($1, $2, $3, 'sale', $4, now() - interval '{age}', $5, $6, 0, $6)",
        source, account, external_id, uuid.UUID(project["id"]), currency, net)


async def income_read(db, *, through="10 minutes", backfilled=True, source="stripe",
                      account="DCL"):
    await db.execute(
        "insert into income_sources (source, account, last_run_at, last_ok_at, read_through, "
        f"backfilled_at) values ($1, $2, now(), now(), now() - interval '{through}', "
        "case when $3::boolean then now() end) on conflict (source, account) do update set "
        "read_through = excluded.read_through, backfilled_at = excluded.backfilled_at",
        source, account, backfilled)


async def test_revenue_is_the_net_income_ledger_reads(client, db):
    """DCL's one sale: $5.53 net showed on the Costs page, and $0 everywhere else. Its costs being
    unknown doesn't matter to its revenue."""
    from src.ledger.totals import write_totals
    dcl = await new_project(client, "DCL")
    await new_project(client, "GGD", monthly_revenue_usd=12)  # an estimate, nothing read
    await add_vendor(client, "DCL", name="Render", billing=None, amount_usd=None)
    await add_income(db, dcl, "txn_1", 553)
    await add_income(db, dcl, "txn_old", 900, age="40 days")
    await add_income(db, dcl, "txn_eur", 700, currency="eur")
    await income_read(db)
    result = await write_totals()
    assert [c.fields for c in result.changed] == [{"revenue_monthly_usd": (0, 5.53)}]
    assert "DCL" in result.unknown
    assert await shown(client, "DCL") == (0, 5.53) and (await shown(client, "GGD"))[1] == 12
    summary = (await client.get("/api/dashboard/summary")).json()["financials"]
    assert summary["monthly_revenue_usd"] == 17.53
    # A month later with no new sale: $0, not the last figure for ever
    await db.execute("update income_records set occurred_at = now() - interval '35 days'")
    await write_totals()
    assert (await shown(client, "DCL"))[1] == 0


@pytest.mark.parametrize("read", [
    None,  # never read whole
    {"through": "3 days"},  # reads failing since
    {"backfilled": False},  # still reading back through the last month
])
async def test_income_not_read_whole_leaves_the_revenue(client, db, read):
    from src.ledger.totals import write_totals
    dcl = await new_project(client, "DCL", monthly_revenue_usd=8)
    await add_income(db, dcl, "txn_1", 553)
    if read is not None:
        await income_read(db, **read)
    assert (await write_totals()).changed == []
    assert (await shown(client, "DCL"))[1] == 8


async def test_every_account_of_a_project_has_to_be_read(client, db):
    from src.ledger.totals import write_totals
    vlf = await new_project(client, "VLF", monthly_revenue_usd=8)
    await add_income(db, vlf, "txn_1", 500, account="VLF")
    await add_income(db, vlf, "sale_1", 300, source="gumroad", account="gumroad")
    await income_read(db, account="VLF")
    await write_totals()
    assert (await shown(client, "VLF"))[1] == 8
    await income_read(db, source="gumroad", account="gumroad")
    await write_totals()
    assert (await shown(client, "VLF"))[1] == 8.0  # 5.00 + 3.00


async def test_an_account_set_but_never_read_holds_the_revenue(client, db, monkeypatch):
    """VLF sells on Gumroad too, and Gumroad's first read hasn't worked yet: Stripe's income alone
    isn't its revenue."""
    from src.config import get_settings
    from src.ledger.totals import write_totals
    vlf = await new_project(client, "VLF", monthly_revenue_usd=8)
    dcl = await new_project(client, "DCL", monthly_revenue_usd=8)
    await add_income(db, vlf, "txn_1", 500, account="VLF")
    await add_income(db, dcl, "txn_2", 600)
    await income_read(db, account="VLF")
    await income_read(db)
    monkeypatch.setattr(get_settings(), "ledger_gumroad_token", "set")
    monkeypatch.setattr(get_settings(), "ledger_gumroad_products", "abc=VLF,def=GONE")
    await write_totals()
    assert (await shown(client, "VLF"))[1] == 8 and (await shown(client, "DCL"))[1] == 6
    # Read whole with no sale there: nothing is missing
    await income_read(db, source="gumroad", account="gumroad")
    await write_totals()
    assert (await shown(client, "VLF"))[1] == 5


async def test_an_income_read_saved_meanwhile_waits_for_the_next_run(client, db, monkeypatch):
    """The income sync commits between the job's own reads: the old figure must not be written as
    if it held what the sync just read."""
    from src.ledger import totals
    dcl = await new_project(client, "DCL", monthly_revenue_usd=8)
    await add_income(db, dcl, "txn_1", 500)
    await income_read(db, through="3 days")
    load = totals.load_register

    async def load_then_sync(*args):
        register = await load(*args)
        await add_income(db, dcl, "txn_2", 300)
        await income_read(db)
        return register

    monkeypatch.setattr(totals, "load_register", load_then_sync)
    assert (await totals.write_totals()).changed == []
    monkeypatch.setattr(totals, "load_register", load)
    await db.execute("update projects set monthly_revenue_usd = 1")
    await totals.write_totals()
    assert (await shown(client, "DCL"))[1] == 8


async def test_an_account_no_longer_read_stops_holding_the_revenue(client, db, monkeypatch):
    """Gumroad's token taken out: its last sales count until they are a month old, and then the
    Stripe key alone gives the revenue."""
    from src.config import get_settings
    from src.ledger.totals import write_totals
    vlf = await new_project(client, "VLF", monthly_revenue_usd=8)
    await add_income(db, vlf, "txn_1", 500, account="VLF")
    await add_income(db, vlf, "sale_1", 300, source="gumroad", account="gumroad")
    await income_read(db, account="VLF")
    await income_read(db, source="gumroad", account="gumroad", through="20 days")
    await write_totals()
    assert (await shown(client, "VLF"))[1] == 8
    await db.execute("update income_records set occurred_at = now() - interval '31 days' "
                     "where source = 'gumroad'")
    # With the token still set, its reads are only failing: sales may be missing
    monkeypatch.setattr(get_settings(), "ledger_gumroad_token", "set")
    await write_totals()
    assert (await shown(client, "VLF"))[1] == 8
    monkeypatch.setattr(get_settings(), "ledger_gumroad_token", "")
    await write_totals()
    assert (await shown(client, "VLF"))[1] == 5
    # Stripe's key out as well: nothing is read any more, so the figure there stays
    await db.execute("update income_records set occurred_at = now() - interval '31 days'")
    await income_read(db, account="VLF", through="20 days")
    assert (await write_totals()).changed == []


# ── Two writers at once ───────────────────────────────────────────

async def waits(task):
    """The task is still waiting for a lock after a moment."""
    await asyncio.sleep(0.4)
    assert not task.done()


async def test_totals_see_an_edit_under_way(client, db, database):
    """An edit holding the project (scribe-sync reading in a cost item, say) commits after the
    job started: the job waits for it and works from what it left."""
    from src.ledger.totals import write_totals
    apx = await new_project(client, "APX")
    await add_vendor(client, "APX")
    editor = await asyncpg.connect(database)
    try:
        async with editor.transaction():
            await editor.execute("select id from projects where key = 'APX' for no key update")
            job = asyncio.create_task(write_totals())
            await waits(job)
            await editor.execute(
                "insert into cost_items (id, project_id, name, type, amount_usd, active) values "
                "(gen_random_uuid(), $1, 'Hosting', 'fixed-monthly', 7, true)",
                uuid.UUID(apx["id"]))
        await job
    finally:
        await editor.close()
    assert (await shown(client, "APX"))[0] == 27


async def test_a_project_deleted_meanwhile_is_left_alone(client, db, database):
    from src.ledger.totals import write_totals
    await new_project(client, "APX")
    await add_vendor(client, "APX")
    await db.execute("update projects set monthly_cost_usd = 1")
    editor = await asyncpg.connect(database)
    try:
        async with editor.transaction():
            await editor.execute("update projects set deleted_at = now() where key = 'APX'")
            job = asyncio.create_task(write_totals())
            await waits(job)
        result = await job
    finally:
        await editor.close()
    assert result.changed == [] and result.unknown == []
    assert float(await db.fetchval("select monthly_cost_usd from projects")) == 1


async def test_the_fixes_never_write_over_an_edit_under_way(client, db, database):
    from src.ledger.dashboard_fixes import DOMAIN, run as fixes
    await new_project(client, "APX")
    await add_vendor(client, "APX", name=DOMAIN, plan=None, category="domain",
                     billing="fixed-annual", amount_usd=30)
    editor = await asyncpg.connect(database)
    try:
        async with editor.transaction():
            await editor.execute("update ledger_vendors set amount_usd = 15")
            run = asyncio.create_task(fixes(apply=True))
            await waits(run)
        result = await run
    finally:
        await editor.close()
    assert any(DOMAIN in p and "15" in p for p in result.problems)
    assert float(await db.fetchval("select amount_usd from ledger_vendors where name = $1",
                                   DOMAIN)) == 15


async def test_ledgers_writers_take_turns(client, db, database):
    """Two runs of the fixes at once, or a run and a save on the Costs page: the second starts
    once the first has committed, and finds its changes made."""
    from src.ledger.dashboard_fixes import DOMAIN, run as fixes
    await new_project(client, "APX")
    vendor = await add_vendor(client, "APX", name=DOMAIN, plan=None, category="domain",
                              billing="fixed-annual", amount_usd=30)
    holder = await asyncpg.connect(database)
    try:
        async with holder.transaction():
            await holder.execute("select pg_advisory_xact_lock(hashtext('apex.ledger'))")
            save = asyncio.create_task(patch(client, vendor, notes="x"))
            await waits(save)
        await save
    finally:
        await holder.close()
    first, second = await asyncio.gather(fixes(apply=True), fixes(apply=True))
    changed = [c for r in (first, second) for c in r.changes if DOMAIN in c]
    assert len(changed) == 1
    assert await db.fetchval("select count(*) from ledger_vendors where name = $1", DOMAIN) == 1


async def test_a_save_stands_when_the_totals_cant_be_written(client, db, monkeypatch):
    from src.ledger import totals

    async def broken():
        raise RuntimeError("no")
    await new_project(client, "APX")
    claude = await add_vendor(client, "APX")
    monkeypatch.setattr(totals, "write_totals", broken)
    assert (await patch(client, claude, amount_usd=100))["amount_usd"] == 100
    assert (await shown(client, "APX"))[0] == 20  # the hourly job's to do
