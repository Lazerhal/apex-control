"""Ledger's income (src/ledger): the Stripe and Gumroad readers against test data, the hourly
sync that saves what they read, its settings, and `python -m src.ledger`.

No test reaches Stripe or Gumroad: every answer comes from httpx.MockTransport.
"""
import json
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError

from src.ledger import gumroad, stripe
from src.ledger.read import ReadError

STRIPE_KEY = "rk_test_" + "A1b2C3d4E5" * 3
GUMROAD_TOKEN = "gumroad-test-token-0123456789"
NOW = datetime(2026, 12, 23, 8, 0, tzinfo=timezone.utc)
SINCE = NOW - timedelta(days=35)


def txn(n, category="charge", amount=1000, fee=59, currency="usd", **extra):
    return {"id": f"txn_{n:04d}", "object": "balance_transaction", "amount": amount, "fee": fee,
            "net": amount - fee, "currency": currency, "reporting_category": category,
            "type": category, "created": int((NOW - timedelta(days=1)).timestamp()) + n,
            **extra}


def sale(sale_id, price=500, fee=50, product="prod-A==", **extra):
    return {"id": sale_id, "product_id": product, "price": price, "gumroad_fee": fee,
            "currency_symbol": "$", "created_at": "2026-12-20T10:00:00Z", "refunded": False,
            "partially_refunded": False, "chargedback": False, "email": "buyer@example.com",
            **extra}


class Source:
    """A pretend Stripe or Gumroad: answers in turn, and remembers every request."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, httpx.Response):
            return answer
        return httpx.Response(200, json=answer)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self))


# ── Stripe ────────────────────────────────────────────────────────

async def test_stripe_reads_every_page_with_a_get_and_the_key_as_a_bearer():
    source = Source(
        {"object": "list", "has_more": True,
         "data": [txn(3), txn(2, "payout", amount=-5000), txn(1, "refund", amount=-400, fee=0)]},
        {"object": "list", "has_more": False, "data": [txn(0, "dispute", amount=-1000, fee=1500)]})
    async with source.client() as client:
        found = await stripe.read(client, "DCL", STRIPE_KEY, SINCE)
    assert [r.method for r in source.requests] == ["GET", "GET"]
    first, second = source.requests
    assert first.url.host == "api.stripe.com" and first.url.path == "/v1/balance_transactions"
    assert first.headers["authorization"] == f"Bearer {STRIPE_KEY}"
    assert first.url.params["created[gte]"] == str(int(SINCE.timestamp()))
    assert first.url.params["limit"] == "100" and "starting_after" not in first.url.params
    # The next page starts after the last transaction of the first, the skipped payout included
    assert second.url.params["starting_after"] == "txn_0001"
    by_id = {r.external_id: r for r in found.records}
    assert set(by_id) == {"txn_0003", "txn_0001", "txn_0000"}  # the payout is not income
    assert (by_id["txn_0003"].kind, by_id["txn_0003"].amount_minor, by_id["txn_0003"].fee_minor,
            by_id["txn_0003"].net_minor) == ("sale", 1000, 59, 941)
    assert by_id["txn_0001"].kind == "refund" and by_id["txn_0001"].amount_minor == -400
    assert by_id["txn_0000"].kind == "dispute" and by_id["txn_0000"].net_minor == -2500
    assert all(r.project_key == "DCL" and r.account == "DCL" for r in found.records)
    assert by_id["txn_0003"].occurred_at.tzinfo is not None
    assert found.skipped == 0 and not found.truncated


async def test_stripe_skips_rows_it_cannot_read_and_keeps_the_rest():
    bad = [txn(9, net="10.00"), txn(8, net=True), txn(7, currency="US"), {"id": "nope"},
           txn(6, amount=10**13), "text", txn(5, created=None),
           # A time past the year 9999: no datetime holds it, so the row is skipped
           txn(4, created=253402300800),
           # No category, and no type that tells a sale from a payout: counted as not readable
           txn(3, reporting_category=None, type="adjustment"),
           txn(2, reporting_category="", type=None)]
    source = Source({"has_more": False, "data": [*bad, txn(1)]})
    async with source.client() as client:
        found = await stripe.read(client, "DCL", STRIPE_KEY, SINCE)
    assert [r.external_id for r in found.records] == ["txn_0001"]
    assert found.skipped == len(bad)


async def test_stripe_stops_at_its_page_limit(monkeypatch):
    monkeypatch.setattr(stripe, "MAX_PAGES", 2)
    source = Source({"has_more": True, "data": [txn(2)]}, {"has_more": True, "data": [txn(1)]})
    async with source.client() as client:
        found = await stripe.read(client, "DCL", STRIPE_KEY, SINCE)
    assert found.truncated and len(found.records) == 2 and len(source.requests) == 2
    # Where the next page starts, so the same window can go on from there
    assert found.cursor == "txn_0001"


async def test_stripe_without_a_category_goes_by_type():
    # An older API version sends type and no reporting_category
    rows = [txn(4, reporting_category=None, type="charge"),
            txn(3, reporting_category=None, type="payment_refund", amount=-200, fee=0),
            txn(2, reporting_category=None, type="payout", amount=-5000)]
    source = Source({"has_more": False, "data": rows})
    async with source.client() as client:
        found = await stripe.read(client, "DCL", STRIPE_KEY, SINCE)
    assert {r.external_id: r.kind for r in found.records} == {
        "txn_0004": "sale", "txn_0003": "refund"}
    assert found.skipped == 0  # the payout is not income


async def test_stripe_reached_is_where_the_next_page_starts(monkeypatch):
    # One row dated far back on the first page does not move the resume point past rows that
    # were never read
    monkeypatch.setattr(stripe, "MAX_PAGES", 1)
    odd = txn(9, created=int((NOW - timedelta(days=300)).timestamp()))
    source = Source({"has_more": True, "data": [odd, txn(2)]})
    async with source.client() as client:
        found = await stripe.read(client, "DCL", STRIPE_KEY, SINCE)
    assert found.truncated
    assert found.reached == datetime.fromtimestamp(txn(2)["created"], timezone.utc)


async def test_stripe_goes_on_from_a_cursor():
    source = Source({"has_more": False, "data": [txn(1)]})
    async with source.client() as client:
        found = await stripe.read(client, "DCL", STRIPE_KEY, SINCE, cursor="txn_0002")
    assert source.requests[0].url.params["starting_after"] == "txn_0002"
    assert not found.truncated and found.cursor is None


async def test_stripe_page_whose_last_row_has_no_id_is_an_error():
    source = Source({"has_more": True, "data": [txn(2), {"amount": 1}]})
    async with source.client() as client:
        with pytest.raises(ReadError, match="not readable"):
            await stripe.read(client, "DCL", STRIPE_KEY, SINCE)


@pytest.mark.parametrize("answer,words", [
    (httpx.Response(401, json={"error": {"message": f"Invalid API Key provided: {STRIPE_KEY}"}}),
     "Stripe (DCL) refused the key (401)"),
    (httpx.Response(403, text="forbidden"), "refused the key (403)"),
    (httpx.Response(429, text="slow down"), "slow down (429)"),
    (httpx.Response(500, text=STRIPE_KEY), "Stripe (DCL) answered 500"),
    (httpx.Response(200, text="<html>"), "not readable"),
    (httpx.Response(200, json=[1, 2]), "not readable"),
    (httpx.Response(200, json={"data": "x"}), "not readable"),
    (httpx.ReadTimeout("slow"), "did not answer in 20 seconds"),
    (httpx.ConnectError(f"no route {STRIPE_KEY}"), "Could not reach Stripe (DCL)"),
])
async def test_stripe_errors_are_its_own_words_never_the_answer_or_the_key(answer, words):
    source = Source(answer)
    async with source.client() as client:
        with pytest.raises(ReadError) as e:
            await stripe.read(client, "DCL", STRIPE_KEY, SINCE)
    assert words in str(e.value) and STRIPE_KEY not in str(e.value)


async def test_redirects_are_not_followed():
    """A redirect would carry the key elsewhere: it is an error, never followed."""
    source = Source(httpx.Response(302, headers={"location": "https://elsewhere.example/"}))
    async with source.client() as client:
        with pytest.raises(ReadError, match="answered 302"):
            await stripe.read(client, "DCL", STRIPE_KEY, SINCE)
    assert len(source.requests) == 1


# ── Gumroad ───────────────────────────────────────────────────────

async def test_gumroad_reads_every_page_by_its_key_only():
    source = Source(
        {"success": True, "sales": [sale("s1"), sale("s2", product="other", refunded=True)],
         "next_page_key": "20261220-abc", "next_page_url": "https://evil.example/steal"},
        {"success": True, "sales": [sale("s3", chargedback=True, partially_refunded=True)]})
    async with source.client() as client:
        found = await gumroad.read(client, GUMROAD_TOKEN, {"prod-A==": "GGD"}, SINCE)
    assert [r.method for r in source.requests] == ["GET", "GET"]
    first, second = source.requests
    assert (first.url.host, first.url.path) == ("api.gumroad.com", "/v2/sales")
    assert second.url.host == "api.gumroad.com"  # next_page_url is never followed
    assert first.headers["authorization"] == f"Bearer {GUMROAD_TOKEN}"
    assert "access_token" not in first.url.params  # the token stays out of the address
    assert first.url.params["after"] == (SINCE - timedelta(days=1)).date().isoformat()
    assert second.url.params["page_key"] == "20261220-abc"
    rows = {r.external_id: r for r in found.records}
    assert set(rows) == {"s1", "s2", "s2:refund", "s3", "s3:dispute"}
    assert (rows["s1"].amount_minor, rows["s1"].fee_minor, rows["s1"].net_minor) == (500, 50, 450)
    assert rows["s1"].project_key == "GGD" and rows["s1"].product == "prod-A=="
    assert rows["s2"].project_key is None  # a product not listed is shared
    assert (rows["s2:refund"].kind, rows["s2:refund"].amount_minor,
            rows["s2:refund"].parent_id) == ("refund", -500, "s2")
    assert rows["s3:dispute"].kind == "dispute" and rows["s3"].partly_refunded
    assert all(r.currency == "usd" for r in found.records)
    assert found.sales_seen == {"s1", "s2", "s3"}
    # Nothing about the buyer is kept
    assert "buyer@example.com" not in repr(found)


async def test_gumroad_skips_sales_it_cannot_read():
    bad = [sale("a", price=-1), sale("b", created_at="2026-12-20"), sale("c", currency_symbol="CA$"),
           sale("d", price="5"), sale("e/../x"), {"id": "f"}]
    source = Source({"success": True, "sales": [*bad, sale("g", gumroad_fee=None, currency="EUR")]})
    async with source.client() as client:
        found = await gumroad.read(client, GUMROAD_TOKEN, {}, SINCE)
    [row] = found.records
    assert (row.external_id, row.currency, row.fee_minor) == ("g", "eur", 0)
    assert found.skipped == len(bad)


@pytest.mark.parametrize("body", [
    {"success": False, "message": "bad token"}, {"success": True},
    {"success": True, "sales": [sale("a")], "next_page_key": "bad key with spaces"},
])
async def test_gumroad_answers_it_cannot_read_are_errors(body):
    source = Source(body)
    async with source.client() as client:
        with pytest.raises(ReadError, match="Gumroad's answer was not readable"):
            await gumroad.read(client, GUMROAD_TOKEN, {}, SINCE)


async def test_gumroad_page_key_that_repeats_is_an_error():
    page = {"success": True, "sales": [sale("a")], "next_page_key": "k1"}
    source = Source(page, page)
    async with source.client() as client:
        with pytest.raises(ReadError):
            await gumroad.read(client, GUMROAD_TOKEN, {}, SINCE)


async def test_gumroad_refusal_never_shows_the_token():
    source = Source(httpx.Response(401, json={"message": f"token {GUMROAD_TOKEN} is bad"}))
    async with source.client() as client:
        with pytest.raises(ReadError) as e:
            await gumroad.read(client, GUMROAD_TOKEN, {}, SINCE)
    assert str(e.value) == "Gumroad refused the key (401)"


# ── Settings ──────────────────────────────────────────────────────

def settings(**values):
    from src.config import Settings
    return Settings(**values)


def test_settings_take_restricted_stripe_keys_by_project_and_gumroad_products():
    s = settings(ledger_stripe_keys=f" DCL={STRIPE_KEY} , GGD={STRIPE_KEY[:-1]}Z ,",
                 ledger_gumroad_token=GUMROAD_TOKEN,
                 ledger_gumroad_products="prod-A===GGD, 12345=VLF")
    assert s.ledger_stripe_accounts == {"DCL": STRIPE_KEY, "GGD": STRIPE_KEY[:-1] + "Z"}
    assert s.ledger_gumroad_product_map == {"prod-A==": "GGD", "12345": "VLF"}
    empty = settings()
    assert empty.ledger_stripe_accounts == {} and empty.ledger_gumroad_product_map == {}


@pytest.mark.parametrize("value,words", [
    ("sk_live_" + "x" * 30, "must be KEY=key pairs"),
    ("DCL=sk_live_" + "x" * 30, "DCL's key must be a Stripe restricted key"),
    ("DCL=pk_live_" + "x" * 30, "restricted key"),
    ("dcl=rk_live_" + "x" * 30, "must be KEY=key pairs"),
    (f"DCL={STRIPE_KEY},DCL={STRIPE_KEY[:-1]}Z", "has DCL twice"),
    (f"DCL={STRIPE_KEY},GGD={STRIPE_KEY}", "GGD has the same key as another project"),
    ("DCL=", "restricted key"),
])
def test_settings_refuse_secret_keys_and_never_echo_one(value, words):
    with pytest.raises(ValidationError) as e:
        settings(ledger_stripe_keys=value)
    assert words in str(e.value)
    assert "x" * 30 not in str(e.value) and STRIPE_KEY not in str(e.value)


@pytest.mark.parametrize("field,value", [
    ("ledger_gumroad_token", "short"), ("ledger_gumroad_token", "has spaces in it 0123456789"),
    ("ledger_gumroad_products", "prod-A"), ("ledger_gumroad_products", "a=GGD,a=DCL"),
    ("ledger_gumroad_products", "a b=GGD"), ("ledger_gumroad_products", "a=ggd"),
])
def test_settings_refuse_bad_gumroad_values(field, value):
    with pytest.raises(ValidationError):
        settings(**{field: value})


# ── Sync ──────────────────────────────────────────────────────────

@pytest.fixture
def keys(monkeypatch):
    """Sets the Ledger keys for one test."""
    from src.config import get_settings
    current = get_settings()

    def set_keys(stripe_keys="", token="", products=""):
        monkeypatch.setattr(current, "ledger_stripe_keys", stripe_keys)
        monkeypatch.setattr(current, "ledger_gumroad_token", token)
        monkeypatch.setattr(current, "ledger_gumroad_products", products)
    set_keys()
    return set_keys


async def new_project(client, name, key):
    res = await client.post("/api/projects", json={"name": name, "type": "saas", "key": key})
    assert res.status_code == 201, res.text
    return res.json()


async def run_sync(source, now=NOW):
    from src.ledger.sync import sync_all
    async with source.client() as client:
        return await sync_all(client=client, now=now)


async def test_sync_does_nothing_without_keys(keys):
    from src.ledger.sync import sync_all
    assert await sync_all() == []


async def test_sync_saves_records_by_project_and_reads_again_without_doubling(keys, client, db):
    dcl = await new_project(client, "DayCheck", "DCL")
    keys(stripe_keys=f"DCL={STRIPE_KEY},ZZZ={STRIPE_KEY}")
    source = Source({"has_more": False, "data": [txn(2), txn(1, "refund", amount=-400, fee=0)]},
                    {"has_more": False, "data": [txn(9)]})
    [d, z] = await run_sync(source)
    assert (d.ok, d.read, z.ok, z.read) == (True, 2, True, 1)
    # The first read of each key goes back a year
    assert source.requests[0].url.params["created[gte]"] == str(
        int((NOW - timedelta(days=365)).timestamp()))
    rows = {r["external_id"]: r for r in await db.fetch("select * from income_records")}
    assert rows["txn_0002"]["project_id"] == uuid.UUID(dcl["id"])
    assert rows["txn_0009"]["project_id"] is None  # no project has the key ZZZ: shared
    assert rows["txn_0001"]["amount_minor"] == -400 and rows["txn_0001"]["kind"] == "refund"
    states = {r["account"]: r for r in await db.fetch("select * from income_sources")}
    assert states["DCL"]["last_ok_at"] == NOW and states["DCL"]["backfilled_at"] == NOW
    assert states["DCL"]["last_read"] == 2 and states["DCL"]["last_error"] is None

    # Read again an hour later: only the last 7 days, and the same rows updated, not doubled
    later = NOW + timedelta(hours=1)
    source = Source({"has_more": False, "data": [txn(2, amount=1200)]},
                    {"has_more": False, "data": []})
    await run_sync(source, later)
    assert source.requests[0].url.params["created[gte]"] == str(
        int((later - timedelta(days=7)).timestamp()))
    assert await db.fetchval("select count(*) from income_records") == 3
    assert await db.fetchval(
        "select amount_minor from income_records where external_id = 'txn_0002'") == 1200
    assert (await db.fetchrow("select backfilled_at from income_sources where account = 'DCL'")
            )["backfilled_at"] == NOW


async def test_a_pc_off_for_weeks_reads_back_to_its_last_whole_read(keys, client, db,
                                                                   monkeypatch):
    keys(stripe_keys=f"DCL={STRIPE_KEY}")
    await run_sync(Source({"has_more": False, "data": []}))
    assert (await db.fetchrow("select read_through from income_sources"))["read_through"] == NOW
    # Thirty days later, past Stripe's 7-day lookback: the read goes back to a day before
    later = NOW + timedelta(days=30)
    source = Source({"has_more": True, "data": [txn(1)]})
    monkeypatch.setattr(stripe, "MAX_PAGES", 1)
    [outcome] = await run_sync(source, later)
    assert source.requests[0].url.params["created[gte]"] == str(
        int((NOW - timedelta(days=1)).timestamp()))
    # That read was cut short: it keeps its page, and read_through stays where it was
    assert outcome.ok and "before the oldest of its recent records" in outcome.error
    state = await db.fetchrow("select read_through, recent_resume from income_sources")
    assert state["read_through"] == NOW
    assert json.loads(state["recent_resume"]) == {
        "since": (NOW - timedelta(days=1)).isoformat(), "cursor": "txn_0001",
        "started": later.isoformat()}
    # The next run reads what came in since that read started, then goes on from its page,
    # not from the newest page again
    monkeypatch.setattr(stripe, "MAX_PAGES", 200)
    even_later = later + timedelta(hours=1)
    source = Source({"has_more": False, "data": [txn(5)]}, {"has_more": False, "data": [txn(0)]})
    await run_sync(source, even_later)
    new, rest = (r.url.params for r in source.requests)
    assert new["created[gte]"] == str(int((later - timedelta(days=1)).timestamp()))
    assert "starting_after" not in new
    assert rest["created[gte]"] == str(int((NOW - timedelta(days=1)).timestamp()))
    assert rest["starting_after"] == "txn_0001"
    state = await db.fetchrow("select read_through, recent_resume from income_sources")
    assert state["read_through"] == even_later and state["recent_resume"] is None


async def test_a_recent_page_that_fails_starts_the_window_again_next_time(keys, client, db):
    keys(stripe_keys=f"DCL={STRIPE_KEY}")
    await db.execute(
        "insert into income_sources (source, account, backfilled_at, read_through, "
        "recent_resume) values ('stripe', 'DCL', $1, $1, $2)", NOW - timedelta(days=20),
        json.dumps({"since": (NOW - timedelta(days=21)).isoformat(), "cursor": "txn_0009",
                    "started": (NOW - timedelta(hours=1)).isoformat()}))
    source = Source({"has_more": False, "data": [txn(1)]}, httpx.Response(400))
    [outcome] = await run_sync(source)
    assert outcome.ok and "going on from where the last recent read stopped failed" \
        in outcome.error
    state = await db.fetchrow("select read_through, recent_resume from income_sources")
    assert state["recent_resume"] is None and state["read_through"] == NOW - timedelta(days=20)
    # So the next run reads the whole window from its start again
    source = Source({"has_more": False, "data": []})
    await run_sync(source, NOW + timedelta(hours=1))
    assert source.requests[0].url.params["created[gte]"] == str(
        int((NOW - timedelta(days=21)).timestamp()))
    assert "starting_after" not in source.requests[0].url.params


async def test_a_stored_page_keeps_the_window_it_came_from(keys, client, db, monkeypatch):
    # A Gumroad page key is only good with the query that gave it: when the new records are
    # cut short too, their page is stored with their own window, and the older part is read
    # again in full later rather than skipped
    keys(token=GUMROAD_TOKEN)
    started = NOW - timedelta(hours=1)
    await db.execute(
        "insert into income_sources (source, account, backfilled_at, read_through, "
        "recent_resume) values ('gumroad', 'gumroad', $1, $1, $2)", NOW - timedelta(days=20),
        json.dumps({"since": (NOW - timedelta(days=96)).isoformat(), "cursor": "page-old",
                    "started": started.isoformat()}))
    monkeypatch.setattr(gumroad, "MAX_PAGES", 1)
    source = Source({"success": True, "sales": [sale("s1")], "next_page_key": "page-new"})
    await run_sync(source)
    assert len(source.requests) == 1  # the older page waits: the new one covers it
    saved = json.loads((await db.fetchrow("select recent_resume from income_sources"))
                       ["recent_resume"])
    assert saved == {"since": (started - timedelta(days=1)).isoformat(), "cursor": "page-new",
                     "started": NOW.isoformat()}
    # Read whole from that page next time: the window from read_through is still owed
    monkeypatch.setattr(gumroad, "MAX_PAGES", 1000)
    later = NOW + timedelta(hours=1)
    source = Source({"success": True, "sales": []}, {"success": True, "sales": []})
    await run_sync(source, later)
    assert source.requests[1].url.params["page_key"] == "page-new"
    assert source.requests[1].url.params["after"] == (
        started - timedelta(days=2)).date().isoformat()
    state = await db.fetchrow("select read_through, recent_resume from income_sources")
    assert state["recent_resume"] is None and state["read_through"] == NOW - timedelta(days=20)
    source = Source({"success": True, "sales": []})
    await run_sync(source, later + timedelta(hours=1))
    assert source.requests[0].url.params["after"] == (
        later + timedelta(hours=1) - timedelta(days=96)).date().isoformat()
    assert (await db.fetchrow("select read_through from income_sources"))["read_through"] \
        == later + timedelta(hours=1)


async def test_each_key_gets_its_share_of_the_run(keys, client, db, monkeypatch):
    from src.ledger import sync
    keys(stripe_keys=f"DCL={STRIPE_KEY},GGD={STRIPE_KEY}")
    deadlines = []
    real = sync.sync_account

    async def spy(account, client, session_factory, now, deadline):
        deadlines.append(deadline - sync.time.monotonic())
        return await real(account, client, session_factory, now, deadline)
    monkeypatch.setattr(sync, "sync_account", spy)
    await run_sync(Source({"has_more": False, "data": []}, {"has_more": False, "data": []}))
    # The first key gets half the run, and the second what is left
    assert deadlines[0] == pytest.approx(sync.RUN_BUDGET_SECONDS / 2, abs=5)
    assert deadlines[1] > sync.RUN_BUDGET_SECONDS / 2


async def test_gumroad_refund_row_goes_when_the_mark_goes(keys, client, db):
    ggd = await new_project(client, "Games", "GGD")
    keys(token=GUMROAD_TOKEN, products="prod-A===GGD")
    await run_sync(Source({"success": True, "sales": [sale("s1", refunded=True), sale("s2")]}))
    rows = {r["external_id"]: r for r in await db.fetch("select * from income_records")}
    assert set(rows) == {"s1", "s1:refund", "s2"}
    assert rows["s1:refund"]["project_id"] == uuid.UUID(ggd["id"])
    # Gumroad no longer marks s1 refunded (and s2 was not read this time: its rows stay)
    await run_sync(Source({"success": True, "sales": [sale("s1")]}), NOW + timedelta(hours=1))
    assert {r["external_id"] for r in await db.fetch("select external_id from income_records")} \
        == {"s1", "s2"}


async def test_gumroad_reads_back_past_the_longest_window(keys, client, db):
    keys(token=GUMROAD_TOKEN)
    await run_sync(Source({"success": True, "sales": []}))
    source = Source({"success": True, "sales": []})
    later = NOW + timedelta(hours=1)
    await run_sync(source, later)
    assert source.requests[0].url.params["after"] == (
        later - timedelta(days=95 + 1)).date().isoformat()


async def test_a_long_read_cut_short_goes_on_from_where_it_stopped(keys, client, db, monkeypatch):
    monkeypatch.setattr(stripe, "MAX_PAGES", 1)
    keys(stripe_keys=f"DCL={STRIPE_KEY}")
    oldest = txn(1, created=int((NOW - timedelta(days=100)).timestamp()))
    [outcome] = await run_sync(Source({"has_more": True, "data": [txn(2), oldest]}))
    assert outcome.ok and "goes on from where this one stopped" in outcome.error
    state = await db.fetchrow("select * from income_sources")
    assert state["backfilled_at"] is None and state["last_ok_at"] == NOW
    assert state["backfill_until"] == NOW - timedelta(days=100)

    assert json.loads(state["backfill_resume"]) == {
        "since": (NOW - timedelta(days=365)).isoformat(), "until": None, "cursor": "txn_0001"}

    # Next time: the new records first, then the same year-back window from the page after
    # the one the first read stopped at
    later = NOW + timedelta(hours=1)
    older = txn(0, created=int((NOW - timedelta(days=200)).timestamp()))
    source = Source({"has_more": False, "data": [txn(3)]}, {"has_more": False, "data": [older]})
    [outcome] = await run_sync(source, later)
    recent, rest = (r.url.params for r in source.requests)
    assert recent["created[gte]"] == str(int((later - timedelta(days=7)).timestamp()))
    assert "created[lte]" not in recent and "starting_after" not in recent
    assert rest["created[gte]"] == str(int((NOW - timedelta(days=365)).timestamp()))
    assert "created[lte]" not in rest and rest["starting_after"] == "txn_0001"
    assert outcome.ok and outcome.error is None and outcome.read == 2
    state = await db.fetchrow("select * from income_sources")
    assert state["backfilled_at"] == later and state["backfill_until"] is None
    assert state["backfill_resume"] is None
    assert await db.fetchval("select count(*) from income_records") == 4


async def test_a_gumroad_day_too_full_for_one_run_goes_on_from_its_page(keys, client, db,
                                                                       monkeypatch):
    # One day's sales fill a whole run: the next run takes the next page, not the day again
    monkeypatch.setattr(gumroad, "MAX_PAGES", 1)
    keys(token=GUMROAD_TOKEN)
    day = (NOW - timedelta(days=100)).isoformat()
    await run_sync(Source({"success": True, "sales": [sale("s1", created_at=day)],
                           "next_page_key": "page-2"}))
    state = await db.fetchrow("select * from income_sources")
    assert json.loads(state["backfill_resume"])["cursor"] == "page-2"
    source = Source({"success": True, "sales": []},
                    {"success": True, "sales": [sale("s2", created_at=day)],
                     "next_page_key": "page-3"})
    await run_sync(source, NOW + timedelta(hours=1))
    recent, rest = (r.url.params for r in source.requests)
    assert "page_key" not in recent
    assert rest["page_key"] == "page-2" and "before" not in rest
    assert rest["after"] == (NOW - timedelta(days=365 + 1)).date().isoformat()
    state = await db.fetchrow("select * from income_sources")
    assert json.loads(state["backfill_resume"])["cursor"] == "page-3"


async def test_a_sale_read_by_both_windows_stands_as_the_later_read_found_it(keys, client, db):
    # The year back goes on from 30 days ago, inside Gumroad's 95-day recent window: both reads
    # see s1. Marked refunded in the first and charged back by the second, its price is taken
    # back once
    keys(token=GUMROAD_TOKEN)
    await db.execute(
        "insert into income_sources (source, account, backfill_until) values "
        "('gumroad', 'gumroad', $1)", NOW - timedelta(days=30))
    await run_sync(Source({"success": True, "sales": [sale("s1", refunded=True)]},
                          {"success": True, "sales": [sale("s1", chargedback=True)]}))
    assert {r["external_id"] for r in await db.fetch("select external_id from income_records")} \
        == {"s1", "s1:dispute"}


async def test_two_syncs_at_once_both_save(keys, client, db):
    import asyncio
    keys(stripe_keys=f"DCL={STRIPE_KEY}")
    first, second = (Source({"has_more": False, "data": [txn(1)]}) for _ in range(2))
    outcomes = await asyncio.gather(run_sync(first), run_sync(second))
    assert all(o.ok for [o] in outcomes)
    assert await db.fetchval("select count(*) from income_sources") == 1
    assert await db.fetchval("select count(*) from income_records") == 1


async def test_the_job_fails_after_every_account_is_saved(keys, client, db, monkeypatch):
    from src.ledger import sync
    from src.scheduler.jobs import ledger_income
    keys(stripe_keys=f"DCL={STRIPE_KEY},GGD={STRIPE_KEY}")
    source = Source(httpx.Response(401), {"has_more": False, "data": [txn(1)]})
    monkeypatch.setattr(sync, "new_client", source.client)
    with pytest.raises(sync.IncomeReadFailed) as failed:
        await ledger_income()
    assert str(failed.value) == "Reading Stripe (DCL) failed; see the Costs page"
    assert STRIPE_KEY not in str(failed.value)
    # GGD, read after the failure, is saved
    assert await db.fetchval("select account from income_records") == "GGD"


async def test_the_job_does_not_fail_for_a_note(keys, client, db, monkeypatch):
    from src.ledger import sync
    from src.scheduler.jobs import ledger_income
    keys(stripe_keys=f"DCL={STRIPE_KEY}")
    source = Source({"has_more": False, "data": [txn(1), {"id": "bad"}]})
    monkeypatch.setattr(sync, "new_client", source.client)
    await ledger_income()


async def test_a_stored_page_that_fails_goes_on_from_the_day_next_time(keys, client, db):
    keys(stripe_keys=f"DCL={STRIPE_KEY}")
    await db.execute(
        "insert into income_sources (source, account, backfill_until, backfill_resume) values "
        "('stripe', 'DCL', $1, $2)", NOW - timedelta(days=100),
        json.dumps({"since": (NOW - timedelta(days=365)).isoformat(), "until": None,
                    "cursor": "txn_0001"}))
    source = Source({"has_more": False, "data": [txn(1)]}, httpx.Response(400))
    [outcome] = await run_sync(source)
    assert outcome.ok and "reading on into the year back failed" in outcome.error
    state = await db.fetchrow("select * from income_sources")
    assert state["backfill_resume"] is None
    assert state["backfill_until"] == NOW - timedelta(days=100)
    # So the next run reads up to that day, from its first page
    source = Source({"has_more": False, "data": []}, {"has_more": False, "data": []})
    await run_sync(source, NOW + timedelta(hours=1))
    rest = source.requests[1].url.params
    assert rest["created[lte]"] == str(int((NOW - timedelta(days=100)).timestamp()))
    assert "starting_after" not in rest


async def test_the_resume_point_only_moves_back(keys, client, db, monkeypatch):
    monkeypatch.setattr(stripe, "MAX_PAGES", 1)
    keys(stripe_keys=f"DCL={STRIPE_KEY}")
    at = lambda days: int((NOW - timedelta(days=days)).timestamp())  # noqa: E731
    await run_sync(Source({"has_more": True, "data": [txn(9, created=at(100))]}))
    # The next year-back read gets less far back (a page of newer rows): the point stays
    source = Source({"has_more": False, "data": []},
                    {"has_more": True, "data": [txn(8, created=at(50))]})
    await run_sync(source, NOW + timedelta(hours=1))
    assert (await db.fetchrow("select backfill_until from income_sources"))["backfill_until"] \
        == NOW - timedelta(days=100)


async def test_a_spent_run_leaves_the_year_back_for_next_time(keys, client, db, monkeypatch):
    from src.ledger import sync
    keys(stripe_keys=f"DCL={STRIPE_KEY}")
    await db.execute(
        "insert into income_sources (source, account, backfill_until) values "
        "('stripe', 'DCL', $1)", NOW - timedelta(days=100))
    monkeypatch.setattr(sync, "RUN_BUDGET_SECONDS", -1)
    source = Source({"has_more": False, "data": [txn(1)]})
    [outcome] = await run_sync(source)
    # Only the recent records were read; where the year-back read stopped is kept
    assert len(source.requests) == 1 and "created[lte]" not in source.requests[0].url.params
    # The page and /costs still say the year is not all read
    assert outcome.ok and outcome.error == (
        "Read, but the year back is not all read yet: the next run goes on with it")
    state = await db.fetchrow("select * from income_sources")
    assert state["backfill_until"] == NOW - timedelta(days=100) and state["backfilled_at"] is None


def test_keys_are_never_sent_through_a_proxy_from_the_environment():
    from src.ledger.sync import new_client
    assert new_client()._trust_env is False


async def test_check_says_a_short_read_stopped_early(keys, client, monkeypatch, capsys):
    from src.ledger import __main__ as cli
    monkeypatch.setattr(stripe, "MAX_PAGES", 1)
    keys(stripe_keys=f"DCL={STRIPE_KEY}")
    source = Source({"has_more": True, "data": [txn(1)]})
    real = httpx.AsyncClient
    monkeypatch.setattr(cli, "new_client", lambda: real(transport=httpx.MockTransport(source)))
    await cli.check()
    out = capsys.readouterr().out
    assert "it stopped at its time or page limit before the end of its window" in out
    assert "year back" not in out


async def test_a_year_back_read_that_fails_keeps_the_new_records(keys, client, db):
    keys(stripe_keys=f"DCL={STRIPE_KEY}")
    await db.execute(
        "insert into income_sources (source, account, backfill_until) values "
        "('stripe', 'DCL', $1)", NOW - timedelta(days=100))
    [outcome] = await run_sync(Source({"has_more": False, "data": [txn(1)]},
                                      httpx.Response(429)))
    assert outcome.ok and outcome.read == 1
    assert outcome.error == ("Read, but reading on into the year back failed (Stripe (DCL) asked "
                             "APEX to slow down (429): the next hourly read tries again)")
    assert await db.fetchval("select count(*) from income_records") == 1
    state = await db.fetchrow("select * from income_sources")
    assert state["backfill_until"] == NOW - timedelta(days=100) and state["last_ok_at"] == NOW
    assert await db.fetchval("select count(*) from events where kind like 'ledger.%'") == 0


async def test_the_year_back_read_waits_when_too_little_time_is_left(keys, client, db,
                                                                     monkeypatch):
    from src.ledger import sync
    keys(stripe_keys=f"DCL={STRIPE_KEY}")
    await db.execute(
        "insert into income_sources (source, account, backfill_until) values "
        "('stripe', 'DCL', $1)", NOW - timedelta(days=100))
    # The recent read takes the run to its last 80 of 480 seconds: under the 120 it needs
    ticks = iter([0, 0, 0, 0])
    monkeypatch.setattr(sync, "time", SimpleNamespace(monotonic=lambda: next(ticks, 400)))
    source = Source({"has_more": False, "data": [txn(1)]})
    await run_sync(source)
    assert len(source.requests) == 1  # the recent read only


async def test_a_recent_read_cut_short_says_so_not_the_year(keys, client, db, monkeypatch):
    keys(stripe_keys=f"DCL={STRIPE_KEY}")
    await db.execute("insert into income_sources (source, account, backfilled_at) values "
                     "('stripe', 'DCL', $1)", NOW - timedelta(days=1))
    monkeypatch.setattr(stripe, "MAX_PAGES", 1)
    [outcome] = await run_sync(Source({"has_more": True, "data": [txn(1)]}))
    assert outcome.error == ("Read, but it stopped at its time or page limit before the oldest "
                             "of its recent records")


async def test_reads_stop_paging_at_the_deadline():
    source = Source({"has_more": True, "data": [txn(2)]}, {"has_more": True, "data": [txn(1)]})
    async with source.client() as client:
        found = await stripe.read(client, "DCL", STRIPE_KEY, SINCE, deadline=0)
    # The first page is always read, then the deadline (long past) stops it
    assert found.truncated and len(source.requests) == 1
    gum = Source({"success": True, "sales": [sale("a")], "next_page_key": "k1"})
    async with gum.client() as client:
        found = await gumroad.read(client, GUMROAD_TOKEN, {}, SINCE, deadline=0)
    assert found.truncated and len(gum.requests) == 1
    assert found.reached == datetime(2026, 12, 20, 10, tzinfo=timezone.utc)


async def test_gumroad_reads_up_to_a_day_when_asked():
    source = Source({"success": True, "sales": []})
    async with source.client() as client:
        await gumroad.read(client, GUMROAD_TOKEN, {}, SINCE,
                           until=datetime(2026, 9, 1, 15, tzinfo=timezone.utc))
    assert source.requests[0].url.params["before"] == "2026-09-02"


async def test_records_follow_the_keys_and_products_as_they_are_now(keys, client, db):
    keys(stripe_keys=f"DCL={STRIPE_KEY}", token=GUMROAD_TOKEN, products="old===GGD")
    sales = {"success": True, "sales": [sale("s1", product="old=="), sale("s2", product="new")]}
    await run_sync(Source({"has_more": False, "data": [txn(1)]}, sales))
    # No project has DCL or GGD yet: all of it is shared
    assert await db.fetchval("select count(*) from income_records where project_id is null") == 3
    dcl = await new_project(client, "DayCheck", "DCL")
    ggd = await new_project(client, "Games", "GGD")
    # The products move: "new" now belongs to GGD and "old" to no one. Nothing old is read again
    keys(stripe_keys=f"DCL={STRIPE_KEY}", token=GUMROAD_TOKEN, products="new=GGD")
    await run_sync(Source({"has_more": False, "data": []}, {"success": True, "sales": []}),
                   NOW + timedelta(hours=1))
    rows = {r["external_id"]: r["project_id"] for r in await db.fetch(
        "select external_id, project_id from income_records")}
    assert rows == {"txn_0001": uuid.UUID(dcl["id"]), "s1": None, "s2": uuid.UUID(ggd["id"])}


async def test_gumroad_ids_in_standard_base64_are_taken():
    [row] = gumroad.records(sale("ab+c/d==", product="P+q/r=="), {"P+q/r==": "GGD"})
    assert (row.external_id, row.product, row.project_key) == ("ab+c/d==", "P+q/r==", "GGD")
    assert settings(ledger_gumroad_products="P+q/r===GGD").ledger_gumroad_product_map == {
        "P+q/r==": "GGD"}


async def test_a_sale_refunded_and_charged_back_is_taken_back_once():
    rows = gumroad.records(sale("s1", refunded=True, chargedback=True), {})
    assert [(r.external_id, r.net_minor) for r in rows] == [("s1", 450), ("s1:dispute", -500)]


async def test_recovered_is_told_after_a_failure_not_after_a_note(keys, client, db):
    keys(stripe_keys=f"DCL={STRIPE_KEY}")
    unreadable = {"id": "txn_bad", "reporting_category": "charge"}
    await run_sync(Source({"has_more": False, "data": [txn(1), unreadable]}))
    await run_sync(Source({"has_more": False, "data": []}), NOW + timedelta(hours=1))
    assert await db.fetchval("select count(*) from events where kind like 'ledger.%'") == 0
    await run_sync(Source(httpx.Response(500)), NOW + timedelta(hours=2))
    # A read that went well, but with a note, still ends the failure
    await run_sync(Source({"has_more": False, "data": [unreadable]}), NOW + timedelta(hours=3))
    kinds = [r["kind"] for r in await db.fetch(
        "select kind from events where kind like 'ledger.%' order by seq")]
    assert kinds == ["ledger.income.failed", "ledger.income.recovered"]


async def test_failed_read_keeps_what_was_read_and_tells_once(keys, client, db):
    keys(stripe_keys=f"DCL={STRIPE_KEY}")
    await run_sync(Source({"has_more": False, "data": [txn(1)]}))
    for hour in (1, 2):
        [outcome] = await run_sync(Source(httpx.Response(401, text="no")),
                                   NOW + timedelta(hours=hour))
        assert not outcome.ok and outcome.error == "Stripe (DCL) refused the key (401)"
    state = await db.fetchrow("select * from income_sources")
    assert state["last_ok_at"] == NOW and state["last_run_at"] == NOW + timedelta(hours=2)
    assert state["last_error"] == "Stripe (DCL) refused the key (401)"
    assert await db.fetchval("select count(*) from income_records") == 1
    failed = await db.fetch("select * from events where kind = 'ledger.income.failed'")
    assert len(failed) == 1  # the same error again is not news
    assert failed[0]["module"] == "ledger" and STRIPE_KEY not in json.dumps(failed[0]["payload"])
    await run_sync(Source({"has_more": False, "data": []}), NOW + timedelta(hours=3))
    assert await db.fetchval(
        "select count(*) from events where kind = 'ledger.income.recovered'") == 1
    assert (await db.fetchrow("select last_error from income_sources"))["last_error"] is None


async def test_a_reader_bug_does_not_stop_the_other_accounts(keys, client, db, monkeypatch):
    keys(stripe_keys=f"DCL={STRIPE_KEY}", token=GUMROAD_TOKEN)

    async def broken(*args, **kwargs):
        raise KeyError("boom")
    monkeypatch.setattr(stripe, "read", broken)
    outcomes = await run_sync(Source({"success": True, "sales": [sale("s1")]}))
    assert [(o.account.name, o.ok) for o in outcomes] == [("Stripe (DCL)", False), ("Gumroad", True)]
    assert outcomes[0].error == "Reading Stripe (DCL) failed (KeyError)"


async def test_a_read_that_left_rows_out_says_so(keys, client, db):
    keys(stripe_keys=f"DCL={STRIPE_KEY}")
    unreadable = {"id": "txn_bad", "reporting_category": "charge"}
    [outcome] = await run_sync(Source({"has_more": False, "data": [txn(1), unreadable]}))
    assert outcome.ok and outcome.error == "Read, but 1 row was not readable and not saved"


def test_the_hourly_job_is_listed():
    from src.scheduler.jobs import JOBS
    [job] = [j for j in JOBS if j.id == "ledger-income"]
    assert job.module == "ledger" and job.quiet


# ── By hand ───────────────────────────────────────────────────────

async def test_check_reads_a_week_and_saves_nothing(keys, client, db, monkeypatch, capsys):
    from src.ledger import __main__ as cli
    keys(stripe_keys=f"DCL={STRIPE_KEY}")
    source = Source({"has_more": False, "data": [txn(1), txn(2, "refund", amount=-5, fee=0)]})
    real = httpx.AsyncClient
    monkeypatch.setattr(cli, "new_client", lambda: real(transport=httpx.MockTransport(source)))
    assert await cli.check() == 0
    out = capsys.readouterr().out
    assert "Stripe (DCL): ok, last 7 days: 1 refund, 1 sale" in out and STRIPE_KEY not in out
    assert await db.fetchval("select count(*) from income_records") == 0


async def test_check_without_keys_says_what_to_set(keys, capsys):
    from src.ledger import __main__ as cli
    assert await cli.check() == 1
    assert "LEDGER_STRIPE_KEYS" in capsys.readouterr().out


def test_cli_usage(capsys):
    from src.ledger import __main__ as cli
    assert cli.main(["charge"]) == 2
    assert "check | sync" in capsys.readouterr().out
