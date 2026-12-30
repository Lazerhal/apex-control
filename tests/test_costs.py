"""The Costs page's data: GET /api/costs, with Ledger's income, and Austin's /costs."""
import uuid
from types import SimpleNamespace

import httpx
import pytest


async def new_project(client, name, key, **fields):
    res = await client.post("/api/projects", json={"name": name, "type": "saas", "key": key, **fields})
    assert res.status_code == 201, res.text
    return res.json()


async def add_item(db, project, name, type_, amount, active=True, billing_date=None):
    await db.execute(
        "insert into cost_items (id, project_id, name, type, amount_usd, active, billing_date) "
        "values (gen_random_uuid(), $1, $2, $3, $4, $5, $6)",
        uuid.UUID(project["id"]), name, type_, amount, active, billing_date)


async def add_service(db, project, name, cost, status="active", tier=None):
    await db.execute(
        "insert into services (id, project_id, name, purpose, tier, monthly_cost_usd, criticality, "
        "status) values (gen_random_uuid(), $1, $2, 'p', $3, $4, 'important', $5)",
        uuid.UUID(project["id"]) if project else None, name, tier, cost, status)


async def add_run(db, project, cost, *, model="nemotron", provider="openrouter", routing="1.5",
                  status="ok", age="1 hour"):
    await db.execute(
        "insert into model_runs (id, project_id, task_type, model, provider, routing_class, "
        f"cost_usd, status, created_at) values (gen_random_uuid(), $1, 't', $2, $3, $4, $5, $6, "
        f"now() - interval '{age}')",
        uuid.UUID(project["id"]) if project else None, model, provider, routing, cost, status)


NO_INCOME = {"sales_usd": 0, "refunds_usd": 0, "fees_usd": 0, "net_usd": 0, "sales": 0,
             "other_currency": 0, "partly_refunded": 0}


async def add_income(db, project, external_id, kind, amount, fee=0, *, source="stripe",
                     account="APX", currency="usd", age="1 day", partly=False):
    await db.execute(
        "insert into income_records (source, account, external_id, kind, project_id, "
        "occurred_at, currency, amount_minor, fee_minor, net_minor, partly_refunded) "
        f"values ($1, $2, $3, $4, $5, now() - interval '{age}', $6, $7, $8, $9, $10)",
        source, account, external_id, kind, uuid.UUID(project["id"]) if project else None,
        currency, amount, fee, amount - fee, partly)


async def costs(client, query=""):
    res = await client.get("/api/costs" + query)
    assert res.status_code == 200, res.text
    return res.json()


async def test_empty(client):
    body = await costs(client)
    assert body["days"] == 30
    assert body["projects"] == body["items"] == body["services"] == body["models"] == []
    assert body["income_sources"] == []
    assert body["totals"] == {
        "projects_monthly_usd": 0, "items_monthly_usd": 0, "revenue_monthly_usd": 0,
        "model_paid_usd": 0, "model_paid_incomplete": False, "model_plan_usd": 0,
        "shared_model_paid_usd": 0, "income": NO_INCOME, "shared_income": NO_INCOME}


async def test_cost_items_by_kind_with_a_monthly_figure(client, db):
    apx = await new_project(client, "apex", "APX", monthly_cost_usd=40, monthly_revenue_usd=5)
    await add_item(db, apx, "hosting", "fixed-monthly", 20)
    await add_item(db, apx, "domain", "fixed-annual", 12, billing_date="March")
    await add_item(db, apx, "api calls", "per-use", 3)
    await add_item(db, apx, "github", "free", 0)
    await add_item(db, apx, "logo", "one-time", 50)
    await add_item(db, apx, "odd", "barter", 7)
    await add_item(db, apx, "old", "fixed-monthly", 99, active=False)
    await add_item(db, apx, "unset", "fixed-monthly", 1, active=None)  # no value counts as active
    body = await costs(client)
    by_name = {i["name"]: i for i in body["items"]}
    assert "old" not in by_name
    assert {n: (i["kind"], i["monthly_usd"]) for n, i in by_name.items()} == {
        "hosting": ("recurring", 20), "domain": ("recurring", 1), "api calls": ("per-use", None),
        "github": ("free", 0), "logo": ("one-time", None), "odd": ("other", None),
        "unset": ("recurring", 1)}
    assert by_name["domain"]["billing_date"] == "March"
    assert by_name["hosting"]["project"]["key"] == "APX"
    [row] = body["projects"]
    assert row["monthly_cost_usd"] == 40 and row["monthly_revenue_usd"] == 5
    assert row["items_monthly_usd"] == 22 and row["per_use_items"] == 1
    assert body["totals"]["items_monthly_usd"] == 22
    assert body["totals"]["projects_monthly_usd"] == 40
    assert body["totals"]["revenue_monthly_usd"] == 5
    # Biggest first
    assert [i["name"] for i in body["items"]][:2] == ["logo", "hosting"]


async def test_model_spend_per_project_paid_and_on_a_plan(client, db):
    apx = await new_project(client, "apex", "APX")
    ggd = await new_project(client, "games", "GGD")
    await add_run(db, apx, 0.25)
    await add_run(db, apx, 0.5)
    await add_run(db, apx, None, status="failed")
    await add_run(db, apx, 2, model="claude", provider="anthropic", routing="plan")
    await add_run(db, ggd, 1)
    await add_run(db, None, 0.1)                     # no project: shared
    await add_run(db, apx, 100, age="40 days")       # outside the window
    body = await costs(client)
    rows = {(m["project"]["key"] if m["project"] else None, m["model"]): m for m in body["models"]}
    nemo = rows[("APX", "nemotron")]
    assert (nemo["runs"], nemo["failed"], nemo["unpriced"], nemo["cost_usd"]) == (3, 1, 1, 0.75)
    assert nemo["on_plan"] is False
    assert rows[("APX", "claude")]["on_plan"] is True
    assert rows[(None, "nemotron")]["cost_usd"] == 0.1
    by_key = {p["project"]["key"]: p for p in body["projects"]}
    assert by_key["APX"]["model_paid_usd"] == 0.75 and by_key["APX"]["model_plan_usd"] == 2
    assert by_key["GGD"]["model_paid_usd"] == 1
    totals = body["totals"]
    assert totals["model_paid_usd"] == 1.85 and totals["model_plan_usd"] == 2
    assert totals["shared_model_paid_usd"] == 0.1
    # A longer window takes in the older run
    assert (await costs(client, "?days=60"))["totals"]["model_paid_usd"] == 101.85


async def test_deleted_projects_leave_costs_but_their_model_spend_stays(client, db):
    gone = await new_project(client, "gone", "GON", monthly_cost_usd=9)
    await add_item(db, gone, "hosting", "fixed-monthly", 9)
    await add_service(db, gone, "render", 7)
    await add_run(db, gone, 0.4)
    await client.delete(f"/api/projects/{gone['id']}")
    body = await costs(client)
    assert body["projects"] == body["items"] == body["services"] == []
    [run] = body["models"]
    assert run["project"]["deleted"] is True and run["project"]["key"] == "GON"
    assert body["totals"]["model_paid_usd"] == 0.4
    assert body["totals"]["shared_model_paid_usd"] == 0


async def test_active_services_are_the_vendors(client, db):
    apx = await new_project(client, "apex", "APX")
    await add_service(db, apx, "railway", 5, tier="hobby")
    await add_service(db, apx, "sentry", 0)
    await add_service(db, apx, "heroku", 7, status="retired")
    await add_service(db, apx, "plain", None, status=None)
    body = await costs(client)
    assert [(s["name"], s["monthly_cost_usd"]) for s in body["services"]] == [
        ("railway", 5), ("sentry", 0), ("plain", None)]
    assert body["services"][0]["tier"] == "hobby"


async def test_window_must_be_sensible(client):
    for days in ("0", "366", "x"):
        assert (await client.get(f"/api/costs?days={days}")).status_code == 422


async def test_needs_a_login(anon):
    assert (await anon.get("/api/costs")).status_code == 401


# ── Income (Ledger, src/ledger) ───────────────────────────────────

async def test_income_by_project_in_the_window(client, db):
    apx = await new_project(client, "apex", "APX", monthly_revenue_usd=50)
    ggd = await new_project(client, "games", "GGD")
    await add_income(db, apx, "txn_1", "sale", 2000, 88)
    await add_income(db, apx, "txn_2", "sale", 1000, 59)
    await add_income(db, apx, "txn_3", "refund", -500)
    await add_income(db, apx, "txn_4", "dispute", -1000, 1500)
    await add_income(db, apx, "txn_old", "sale", 99999, age="40 days")   # outside the window
    await add_income(db, apx, "txn_eur", "sale", 700, currency="eur")    # not added in
    await add_income(db, ggd, "s1", "sale", 500, 50, source="gumroad", account="gumroad",
                     partly=True)
    await add_income(db, None, "s2", "sale", 300, 30, source="gumroad", account="gumroad")
    body = await costs(client)
    by_key = {p["project"]["key"]: p for p in body["projects"]}
    assert by_key["APX"]["monthly_revenue_usd"] == 50  # the docs' estimate stays as written
    # The dispute cost $10 and a $15 fee: net is what the sources give
    assert by_key["APX"]["income"] == {
        "sales_usd": 30, "refunds_usd": -15, "fees_usd": 16.47, "net_usd": -1.47,
        "sales": 2, "other_currency": 1, "partly_refunded": 0}
    assert by_key["GGD"]["income"]["net_usd"] == 4.5
    assert by_key["GGD"]["income"]["partly_refunded"] == 1
    totals = body["totals"]
    assert totals["shared_income"] == NO_INCOME | {"sales_usd": 3, "fees_usd": 0.3,
                                                   "net_usd": 2.7, "sales": 1}
    assert totals["income"]["sales"] == 4 and totals["income"]["sales_usd"] == 38
    assert totals["income"]["net_usd"] == 5.73  # -1.47 + 4.50 + 2.70
    # A longer window takes in the older sale
    longer = await costs(client, "?days=60")
    assert {p["project"]["key"]: p for p in longer["projects"]}["APX"]["income"]["sales"] == 3


async def test_income_of_a_deleted_project_is_shared(client, db):
    gone = await new_project(client, "gone", "GON")
    await add_income(db, gone, "txn_1", "sale", 1000)
    await client.delete(f"/api/projects/{gone['id']}")
    totals = (await costs(client))["totals"]
    assert totals["shared_income"]["net_usd"] == 10 and totals["income"]["net_usd"] == 10


async def test_income_sources_show_configured_keys_and_how_their_reads_went(client, db, monkeypatch):
    from src.config import get_settings
    key = "rk_test_" + "Q" * 30
    monkeypatch.setattr(get_settings(), "ledger_stripe_keys", f"DCL={key}")
    monkeypatch.setattr(get_settings(), "ledger_gumroad_token", "gumroad-test-token-0123456789")
    await db.execute(
        "insert into income_sources (source, account, last_run_at, last_ok_at, last_error, "
        "last_read) values ('stripe', 'DCL', now(), now() - interval '1 hour', 'Stripe (DCL) "
        "refused the key (401)', 4), ('stripe', 'OLD', now(), now(), null, 2)")
    res = await client.get("/api/costs")
    assert key not in res.text
    sources = {s["name"]: s for s in res.json()["income_sources"]}
    assert list(sources) == ["Stripe (DCL)", "Gumroad", "Stripe (OLD)"]
    assert sources["Stripe (DCL)"]["error"] == "Stripe (DCL) refused the key (401)"
    assert sources["Stripe (DCL)"]["configured"] and sources["Stripe (DCL)"]["last_read"] == 4
    assert sources["Gumroad"]["last_run_at"] is None and sources["Gumroad"]["configured"]
    assert not sources["Stripe (OLD)"]["configured"]


# ── Austin's /costs ───────────────────────────────────────────────

@pytest.fixture
def austin(monkeypatch, app):
    """The bot, with its API calls going to the real app, in process."""
    from src.telegram_bot import bot
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(**kw) if kw else real(
        transport=httpx.ASGITransport(app=app)))
    return bot


async def costs_reply(bot):
    [text] = await costs_replies(bot)
    return text


async def costs_replies(bot) -> list[str]:
    replies = []

    async def reply(text, **kwargs):
        replies.append(text)
    update = SimpleNamespace(effective_user=SimpleNamespace(id=1),
                             effective_chat=SimpleNamespace(id=1, type="private"),
                             effective_message=SimpleNamespace(reply_text=reply))
    await bot.cmd_costs(update, SimpleNamespace(args=[]))
    return replies


async def test_austin_costs_shows_costs_and_income(austin, client, db):
    apx = await new_project(client, "APEX Control", "APX", monthly_cost_usd=40)
    await add_item(db, apx, "hosting", "fixed-monthly", 55)
    await new_project(client, "Quiet", "QUI")
    await add_run(db, apx, 1.5)
    await add_income(db, apx, "txn_1", "sale", 12000, 380)
    await add_income(db, apx, "txn_2", "refund", -2000)
    await add_income(db, None, "s1", "sale", 1000, 100, source="gumroad", account="gumroad")
    text = await costs_reply(austin)
    assert text.startswith("Costs and income, last 30 days")
    assert ("  APX APEX Control: costs $55.00/mo, models $1.50, income $96.20 net, "
            "refunds and disputes -$20.00") in text
    assert "QUI" not in text  # nothing to show for it
    assert "Costs: $55.00/mo ($660.00/yr)" in text
    assert ("Income: $130.00 from 2 sales, refunds and disputes -$20.00, fees $4.80, "
            "$105.20 net") in text
    assert "of which shared (no project): $9.00" in text
    assert "Stripe and Gumroad are not read yet: no LEDGER_ key is set" in text


async def test_austin_costs_shows_a_project_whose_income_is_in_another_currency(austin, client, db):
    eur = await new_project(client, "Euro shop", "EUR")
    await add_income(db, eur, "txn_1", "sale", 1000, currency="eur")
    text = await costs_reply(austin)
    assert "  EUR Euro shop: costs $0.00/mo, 1 in another currency" in text
    assert "  1 in another currency, not added in" in text
    assert "shared (no project)" not in text


async def test_austin_costs_says_when_shared_income_is_in_another_currency(austin, db):
    await add_income(db, None, "s1", "sale", 1000, source="gumroad", account="gumroad",
                     currency="eur")
    text = await costs_reply(austin)
    assert "  1 shared (no project) in another currency" in text


async def test_austin_costs_shows_a_refund_whose_net_is_zero(austin, client, db):
    ref = await new_project(client, "Refunds", "REF")
    # A $5 refund that the fee cancels out: net 0, but it happened
    await add_income(db, ref, "txn_1", "refund", -500, -500)
    text = await costs_reply(austin)
    assert "  REF Refunds: costs $0.00/mo, income $0.00 net, refunds and disputes -$5.00" in text


async def test_austin_costs_signs_a_refund_taken_back(austin, client, db):
    # A failed refund puts money back: the figure is above zero and never reads as refunded
    ref = await new_project(client, "Reversal", "REV")
    await add_income(db, ref, "txn_1", "refund", 1000, 0)
    text = await costs_reply(austin)
    assert "refunds and disputes $10.00" in text
    assert "refunded" not in text


async def test_austin_costs_after_every_key_was_taken_out(austin, db):
    await db.execute(
        "insert into income_sources (source, account, last_run_at, last_ok_at, last_read) "
        "values ('stripe', 'DCL', '2026-12-20T10:00:00Z', '2026-12-20T10:00:00Z', 4)")
    text = await costs_reply(austin)
    assert "No LEDGER_ key is set now: what was read before still counts" in text
    assert "Stripe (DCL): key taken out, last read 2026-12-20" in text
    assert "not read yet" not in text


async def test_austin_costs_comes_in_pieces_when_long(austin, client, db, monkeypatch):
    from src.api.routers import projects
    from src.telegram_bot.bot import TELEGRAM_MAX_CHARS
    # A project's apex_id ends in 4 random hex digits, so 45 projects share one about 1.5% of
    # the time and the 500 fails this test; numbered ids keep it about the message's length
    numbers = iter(range(45))
    monkeypatch.setattr(projects, "generate_apex_id",
                        lambda kind: f"APEX-SAAS-202612-T{next(numbers):03d}")
    for n in range(45):
        project = await new_project(client, f"Income only project number {n:02d} " + "x" * 30,
                                    f"Q{chr(65 + n // 26)}{chr(65 + n % 26)}")
        await add_income(db, project, f"txn_{n}", "sale", 1000)
    pieces = await costs_replies(austin)
    assert len(pieces) > 1
    assert all(len(p) <= TELEGRAM_MAX_CHARS for p in pieces)
    assert sum("Income only project number" in line
               for p in pieces for line in p.splitlines()) == 45


async def test_austin_costs_says_how_each_source_read(austin, db, monkeypatch):
    from src.config import get_settings
    monkeypatch.setattr(get_settings(), "ledger_stripe_keys",
                        f"DCL={'rk_test_' + 'Q' * 30},GGD={'rk_test_' + 'R' * 30}")
    monkeypatch.setattr(get_settings(), "ledger_gumroad_token", "gumroad-test-token-0123456789")
    await db.execute(
        "insert into income_sources (source, account, last_run_at, last_ok_at, last_error, "
        "last_read) values ('stripe', 'DCL', now(), now() - interval '1 hour', 'Stripe (DCL) "
        "refused the key (401)', 4), ('stripe', 'GGD', now(), now(), null, 7)")
    text = await costs_reply(austin)
    assert "Stripe (DCL): last read failed: Stripe (DCL) refused the key (401)" in text
    assert "Stripe (GGD): read (7 records)" in text
    assert "Gumroad: not read yet" in text
    assert "rk_test_" not in text


async def test_austin_costs_when_the_api_is_down(monkeypatch):
    from src.telegram_bot import bot

    class Down:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def request(self, *args, **kwargs):
            raise httpx.ConnectError("down")
    monkeypatch.setattr(httpx, "AsyncClient", Down)
    assert await costs_reply(bot) == "Could not reach the APEX API."
