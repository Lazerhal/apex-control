"""Ledger by hand, in ~/repos/apex-control:

    .venv/bin/python -m src.ledger check   # reads the last 7 days of each account, saves nothing
    .venv/bin/python -m src.ledger sync    # what the hourly job does, now

Both only read from Stripe and Gumroad. Neither prints a key.
"""
import asyncio
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone

from src.ledger.read import ReadError
from src.ledger.sync import accounts, new_client, note, sync_all

CHECK_DAYS = 7
USAGE = "Usage: python -m src.ledger check | sync"


async def check() -> int:
    found = accounts()
    if not found:
        print("No income key is set: add LEDGER_STRIPE_KEYS or LEDGER_GUMROAD_TOKEN to .env")
        return 1
    since = datetime.now(timezone.utc) - timedelta(days=CHECK_DAYS)
    failed = 0
    # As the hourly read: no proxy from the environment gets the keys (see new_client())
    async with new_client() as client:
        for account in found:
            try:
                read = await account.read(client, since)
            except ReadError as e:
                failed += 1
                print(f"{account.name}: {e}")
                continue
            kinds = Counter(r.kind for r in read.records)
            shared = sum(1 for r in read.records if not r.project_key)
            summary = ", ".join(f"{n} {k}" for k, n in sorted(kinds.items())) or "nothing"
            print(f"{account.name}: ok, last {CHECK_DAYS} days: {summary}"
                  + (f" ({shared} shared)" if shared else "")
                  + (f". {note(read, year_back=False)}" if note(read, year_back=False) else ""))
    return 1 if failed else 0


async def sync() -> int:
    outcomes = await sync_all()
    if not outcomes:
        print("No income key is set: add LEDGER_STRIPE_KEYS or LEDGER_GUMROAD_TOKEN to .env")
        return 1
    for o in outcomes:
        print(f"{o.account.name}: " + (f"{o.read} records read" if o.ok else "failed")
              + (f". {o.error}" if o.error else ""))
    return 0 if all(o.ok for o in outcomes) else 1


def main(argv: list[str]) -> int:
    if argv not in (["check"], ["sync"]):
        print(USAGE)
        return 2
    return asyncio.run(check() if argv == ["check"] else sync())


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
