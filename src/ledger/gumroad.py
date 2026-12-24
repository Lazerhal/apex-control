"""Reads Gumroad's sales: GET /v2/sales only, with an access token that has the view_sales scope.

A sale gives Ledger one sale row (price, Gumroad's fee, and what is left). Gumroad marks a
refund or a chargeback on the sale itself, with no date of its own, so Ledger adds a refund or
dispute row for the full price, dated like the sale, and takes it away again if the mark goes.
A sale marked both gets the dispute row only, so its price is taken back once.
A partial refund says no amount: the sale is flagged and its amount kept.

Each product's project comes from LEDGER_GUMROAD_PRODUCTS; a product not listed is shared.
"""
import re
import time
from datetime import datetime, timedelta, timezone

import httpx

from src.ledger.read import Read, ReadError, Record, get_json, plain_int
from src.ledger.rules import GUMROAD_SYMBOLS

URL = "https://api.gumroad.com/v2/sales"
ACCOUNT = "gumroad"
# A page holds a few sales; 1,000 pages a read at most. A long read goes on from where it
# stopped next time
MAX_PAGES = 1000
# Gumroad's ids are base64, URL-safe (- _) or standard (+ /), with = padding
SALE_ID = re.compile(r"[A-Za-z0-9_\-=+/]{1,90}")
PRODUCT_ID = re.compile(r"[A-Za-z0-9_\-=+/]{1,100}")
PAGE_KEY = re.compile(r"[A-Za-z0-9_\-=.:]{1,200}")
CURRENCY = re.compile(r"[a-z]{3}")


def currency_of(sale: dict) -> str | None:
    currency = sale.get("currency")
    if isinstance(currency, str) and CURRENCY.fullmatch(currency.strip().lower()):
        return currency.strip().lower()
    symbol = sale.get("currency_symbol")
    return GUMROAD_SYMBOLS.get(symbol.strip()) if isinstance(symbol, str) else None


def occurred(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return at if at.tzinfo else None  # a time with no zone could be any time that day


def records(sale, products: dict[str, str]) -> list[Record]:
    """The rows one sale makes. Raises ValueError for a sale it cannot read."""
    if not isinstance(sale, dict):
        raise ValueError("not an object")
    sale_id, product = sale.get("id"), sale.get("product_id")
    price = plain_int(sale.get("price"))
    raw_fee = sale.get("gumroad_fee")
    fee = 0 if raw_fee is None else plain_int(raw_fee)
    at, currency = occurred(sale.get("created_at")), currency_of(sale)
    if not isinstance(sale_id, str) or not SALE_ID.fullmatch(sale_id) \
            or (product is not None and not (isinstance(product, str)
                                             and PRODUCT_ID.fullmatch(product))) \
            or price is None or price < 0 or fee is None or fee < 0 or at is None \
            or currency is None:
        raise ValueError("missing fields")
    common = dict(source="gumroad", account=ACCOUNT, occurred_at=at, currency=currency,
                  project_key=products.get(product) if product else None, product=product)
    rows = [Record(external_id=sale_id, kind="sale", amount_minor=price, fee_minor=fee,
                   net_minor=price - fee, partly_refunded=sale.get("partially_refunded") is True,
                   **common)]
    # A chargeback takes the price back once: a sale marked refunded too is not taken twice
    if sale.get("refunded") is True and sale.get("chargedback") is not True:
        rows.append(Record(external_id=f"{sale_id}:refund", parent_id=sale_id, kind="refund",
                           amount_minor=-price, fee_minor=0, net_minor=-price, **common))
    if sale.get("chargedback") is True:
        rows.append(Record(external_id=f"{sale_id}:dispute", parent_id=sale_id, kind="dispute",
                           amount_minor=-price, fee_minor=0, net_minor=-price, **common))
    return rows


async def read(client: httpx.AsyncClient, token: str, products: dict[str, str],
               since: datetime, until: datetime | None = None,
               deadline: float | None = None, cursor: str | None = None) -> Read:
    """Every sale created since (from the day before, as Gumroad takes a date) and, with
    until, up to that day; with cursor, from that page of the same window on. Stops at
    MAX_PAGES or the deadline (time.monotonic()), and then says how far back it got and the key
    of the next page."""
    after = (since.astimezone(timezone.utc) - timedelta(days=1)).date().isoformat()
    first = {"after": after}
    if until is not None:
        # Gumroad takes a day: the day after until, so that day is read whole (read twice
        # changes nothing)
        first["before"] = (until.astimezone(timezone.utc) + timedelta(days=1)).date().isoformat()
    params = first
    if isinstance(cursor, str) and PAGE_KEY.fullmatch(cursor):
        params = {**first, "page_key": cursor}
    found = Read(records=[])
    seen = set()
    for page in range(MAX_PAGES):
        if page and deadline is not None and time.monotonic() > deadline:
            found.truncated = True
            break
        body = await get_json(client, "Gumroad", URL, token, params)
        sales = body.get("sales")
        if body.get("success") is not True or not isinstance(sales, list):
            raise ReadError("Gumroad's answer was not readable")
        # How far back the read got: the last sale of a page read whole, where the next page
        # starts, never the oldest time on it (one sale out of order must not move it past
        # sales not read yet)
        last_at = occurred(sales[-1].get("created_at")) \
            if sales and isinstance(sales[-1], dict) else None
        if last_at is not None:
            found.reached = last_at if found.reached is None else min(found.reached, last_at)
        for sale in sales:
            try:
                rows = records(sale, products)
            except ValueError:
                found.skipped += 1
            else:
                found.records.extend(rows)
                seen.add(rows[0].external_id)
        # Only the key is followed, never an address from the answer
        page_key = body.get("next_page_key")
        if not page_key or not sales:
            break
        if not isinstance(page_key, str) or not PAGE_KEY.fullmatch(page_key) \
                or page_key == params.get("page_key"):
            raise ReadError("Gumroad's answer was not readable")
        params = {**first, "page_key": page_key}
    else:
        found.truncated = True
    if found.truncated:
        found.cursor = params.get("page_key")
    found.sales_seen = frozenset(seen)
    return found
