"""Reads one Stripe account's income: its balance transactions, newest first.

Only GET /v1/balance_transactions, with a restricted key that can read balance transactions and
nothing else (LEDGER_STRIPE_KEYS). The kinds counted are in rules.STRIPE_CATEGORIES; payouts,
transfers and the like are skipped. Amounts are what reached the balance: fee and net are
Stripe's own.
"""
import re
import time
from datetime import datetime, timezone

import httpx

from src.ledger.read import Read, ReadError, Record, get_json, plain_int
from src.ledger.rules import STRIPE_CATEGORIES, STRIPE_TYPES, STRIPE_UNCLEAR_TYPES

URL = "https://api.stripe.com/v1/balance_transactions"
PAGE_SIZE = 100
# 20,000 transactions a read at most; a long read goes on from where it stopped next time
MAX_PAGES = 200
TXN_ID = re.compile(r"txn_[A-Za-z0-9]{1,100}")
CURRENCY = re.compile(r"[a-z]{3}")


def record(account: str, txn) -> Record | None:
    """The record for one balance transaction, None if it is not income Ledger counts. Raises
    ValueError for one it cannot read."""
    if not isinstance(txn, dict):
        raise ValueError("not an object")
    txn_id = txn.get("id")
    if not isinstance(txn_id, str) or not TXN_ID.fullmatch(txn_id):
        raise ValueError("no id")
    kind = kind_of(txn)
    if kind is None:
        return None
    amount, fee, net = (plain_int(txn.get(k)) for k in ("amount", "fee", "net"))
    created = plain_int(txn.get("created"))
    currency = txn.get("currency")
    at = created_at(created)
    if None in (amount, fee, net, at) \
            or not isinstance(currency, str) or not CURRENCY.fullmatch(currency):
        raise ValueError("missing fields")
    return Record(source="stripe", account=account, external_id=txn_id, kind=kind,
                  occurred_at=at, currency=currency,
                  amount_minor=amount, fee_minor=fee, net_minor=net, project_key=account)


def kind_of(txn: dict) -> str | None:
    """The kind of income a transaction is, None if it is none. By its reporting_category, or,
    on an account whose API version sends none, by its type. Raises ValueError when neither
    can tell a sale from a payout."""
    category = txn.get("reporting_category")
    if isinstance(category, str) and category:
        return STRIPE_CATEGORIES.get(category)
    kind_type = txn.get("type")
    if not isinstance(kind_type, str) or not kind_type or kind_type in STRIPE_UNCLEAR_TYPES:
        # The row is counted as not readable, so the page says so, never quietly left out
        raise ValueError("no reporting category")
    return STRIPE_TYPES.get(kind_type)


def created_at(created) -> datetime | None:
    """A transaction's created time, None if it is no time a datetime can hold."""
    created = plain_int(created)
    if not created or created <= 0:
        return None
    try:
        return datetime.fromtimestamp(created, timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


async def read(client: httpx.AsyncClient, account: str, key: str, since: datetime,
               until: datetime | None = None, deadline: float | None = None,
               cursor: str | None = None) -> Read:
    """Every counted transaction of the account created at or after since (and, with until,
    at or before it), newest first; with cursor, from the transaction after that one. Stops at
    MAX_PAGES or the deadline (time.monotonic()), and then says how far back it got and where
    the next page starts."""
    name = f"Stripe ({account})"
    params = {"limit": PAGE_SIZE, "created[gte]": int(since.timestamp())}
    if until is not None:
        params["created[lte]"] = int(until.timestamp())
    if isinstance(cursor, str) and TXN_ID.fullmatch(cursor):
        params["starting_after"] = cursor
    found = Read(records=[])
    for page in range(MAX_PAGES):
        if page and deadline is not None and time.monotonic() > deadline:
            break
        body = await get_json(client, name, URL, key, params)
        data = body.get("data")
        if not isinstance(data, list):
            raise ReadError(f"{name}'s answer was not readable")
        for txn in data:
            try:
                rec = record(account, txn)
            except ValueError:
                found.skipped += 1
            else:
                if rec is not None:
                    found.records.append(rec)
        # How far back the read got: the last row of a page read whole, where the next page
        # starts, never the oldest time on it (one row out of order must not move it past
        # rows not read yet)
        last_at = created_at(data[-1].get("created")) if data and isinstance(data[-1], dict) \
            else None
        if last_at is not None:
            found.reached = last_at if found.reached is None else min(found.reached, last_at)
        if body.get("has_more") is not True or not data:
            return found
        # The next page starts after the last transaction of this one
        last = data[-1]
        last_id = last.get("id") if isinstance(last, dict) else None
        if not isinstance(last_id, str) or not TXN_ID.fullmatch(last_id):
            raise ReadError(f"{name}'s answer was not readable")
        params = {**params, "starting_after": last_id}
    found.truncated = True
    found.cursor = params.get("starting_after")
    return found
