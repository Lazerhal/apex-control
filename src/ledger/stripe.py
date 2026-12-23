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
from src.ledger.rules import STRIPE_CATEGORIES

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
    kind = STRIPE_CATEGORIES.get(txn.get("reporting_category"))
    txn_id = txn.get("id")
    if not isinstance(txn_id, str) or not TXN_ID.fullmatch(txn_id):
        raise ValueError("no id")
    if kind is None:
        return None
    amount, fee, net = (plain_int(txn.get(k)) for k in ("amount", "fee", "net"))
    created = plain_int(txn.get("created"))
    currency = txn.get("currency")
    if None in (amount, fee, net, created) or created <= 0 \
            or not isinstance(currency, str) or not CURRENCY.fullmatch(currency):
        raise ValueError("missing fields")
    return Record(source="stripe", account=account, external_id=txn_id, kind=kind,
                  occurred_at=datetime.fromtimestamp(created, timezone.utc), currency=currency,
                  amount_minor=amount, fee_minor=fee, net_minor=net, project_key=account)


async def read(client: httpx.AsyncClient, account: str, key: str, since: datetime,
               until: datetime | None = None, deadline: float | None = None) -> Read:
    """Every counted transaction of the account created at or after since (and, with until,
    at or before it), newest first. Stops at MAX_PAGES or the deadline (time.monotonic()), and
    then says how far back it got."""
    name = f"Stripe ({account})"
    params = {"limit": PAGE_SIZE, "created[gte]": int(since.timestamp())}
    if until is not None:
        params["created[lte]"] = int(until.timestamp())
    found = Read(records=[])
    for page in range(MAX_PAGES):
        if page and deadline is not None and time.monotonic() > deadline:
            break
        body = await get_json(client, name, URL, key, params)
        data = body.get("data")
        if not isinstance(data, list):
            raise ReadError(f"{name}'s answer was not readable")
        for txn in data:
            created = plain_int(txn.get("created")) if isinstance(txn, dict) else None
            if created and created > 0:
                at = datetime.fromtimestamp(created, timezone.utc)
                found.reached = at if found.reached is None else min(found.reached, at)
            try:
                rec = record(account, txn)
            except ValueError:
                found.skipped += 1
            else:
                if rec is not None:
                    found.records.append(rec)
        if body.get("has_more") is not True or not data:
            return found
        # The next page starts after the last transaction of this one
        last = data[-1]
        last_id = last.get("id") if isinstance(last, dict) else None
        if not isinstance(last_id, str) or not TXN_ID.fullmatch(last_id):
            raise ReadError(f"{name}'s answer was not readable")
        params = {**params, "starting_after": last_id}
    found.truncated = True
    return found
