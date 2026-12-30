"""Ledger by hand, in ~/repos/apex-control:

    .venv/bin/python -m src.ledger check   # reads the last 7 days of each account, saves nothing
    .venv/bin/python -m src.ledger sync    # what the hourly job does, now
    .venv/bin/python -m src.ledger seed    # adds the vendors APEX knows to the register
    .venv/bin/python -m src.ledger tokens  # reads Claude Code's session logs now, as the job does
    .venv/bin/python -m src.ledger totals [--dry-run]  # Ledger's monthly figures into the docs
    .venv/bin/python -m src.ledger fixes [--apply]     # the Dec 29 dashboard check's data fixes
    .venv/bin/python -m src.ledger watchdog  # model spend against each project's budget; saves nothing

check and sync only read from Stripe and Gumroad, and neither prints a key. seed only adds to
the register (src/ledger/seed.py) and calls nothing outside APEX. tokens reads only the token
counts in Claude Code's logs on this PC (src/ledger/claude_tokens.py) and prints only counts.
totals (src/ledger/totals.py) and fixes (src/ledger/dashboard_fixes.py) change only APEX's own
database: totals --dry-run and fixes without --apply save nothing.
"""
import asyncio
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone

from src.ledger.read import ReadError
from src.ledger.sync import accounts, new_client, note, sync_all

CHECK_DAYS = 7
USAGE = ("Usage: python -m src.ledger check | sync | seed | tokens | totals [--dry-run] | "
         "fixes [--apply] | watchdog")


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


async def seed_register() -> int:
    from src.ledger.seed import seed  # only here: check and sync never load the register
    result = await seed()
    for name in result.vendors_added:
        print(f"Added {name}")
    for use in result.uses_added:
        print(f"  used by: {use}")
    if result.vendors_kept:
        print(f"Already in the register, left as they are: {', '.join(result.vendors_kept)}")
    if result.missing_projects:
        print("No live project with key " + ", ".join(result.missing_projects)
              + ": their uses were skipped (add them on the Costs page)")
    print(f"{len(result.vendors_added)} vendors and {len(result.uses_added)} uses added. "
          "The Costs page lists what is still unknown.")
    return 0


async def tokens() -> int:
    from src.ledger.claude_tokens import scan  # only here: the others never read the logs
    from src.config import get_settings
    if get_settings().claude_usage_logs.strip().lower() == "off":
        print("CLAUDE_USAGE_LOGS is off: the session logs are not read")
        return 0
    result = await scan()
    if not result.folders:
        print("No Claude Code log folder: none of the usual ones exists. Set CLAUDE_USAGE_LOGS "
              "to the folder (e.g. /home/<user>/.claude/projects)")
        return 1
    print("Read from: " + ", ".join(result.folders))
    print(f"{result.files} log files, {result.files_read} with something new, "
          f"{result.answers} answers read")
    for error in result.errors:
        print(f"Problem: {error}")
    return 1 if result.errors else 0


async def totals(dry_run: bool = False) -> int:
    from src.ledger.totals import write_totals
    result = await write_totals(dry_run=dry_run)
    for change in result.changed:
        parts = ", ".join(f"{name.replace('_usd', '').replace('_', ' ')} "
                          f"{'none' if was is None else f'${was:,.2f}'} → ${now:,.2f}"
                          for name, (was, now) in change.fields.items())
        print(f"{change.key}: {parts}")
    if result.unknown:
        print("Left as they are, a cost still unknown or none recorded (see the Costs page): "
              + ", ".join(result.unknown))
    verb = "would change" if dry_run else "changed"
    print(f"{len(result.changed)} projects' docs {verb}, {result.same} already right."
          + (" Nothing was saved." if dry_run else ""))
    return 0


async def fixes(apply: bool = False) -> int:
    from src.ledger.dashboard_fixes import run
    result = await run(apply=apply)
    for line in result.changes:
        print(("Changed: " if apply else "Would change: ") + line)
    for line in result.skipped:
        print("Already done: " + line)
    for line in result.problems:
        print("Left alone, not as expected: " + line)
    for line in result.notes:
        print("Still to do: " + line)
    if apply:
        print(f"{len(result.changes)} changes saved. Next: python -m src.ledger totals")
    else:
        print(f"{len(result.changes)} changes listed; nothing was saved. Run it again with "
              "--apply to make them.")
    return 1 if result.problems else 0


async def watchdog() -> int:
    """What the credit watchdog sees now. Prints only: the hourly job makes the findings and the
    messages."""
    from src.config import get_settings
    from src.db.session import AsyncSessionLocal
    from src.ledger import watchdog as credit
    async with AsyncSessionLocal() as db:
        watches = await credit.load(db, datetime.now(timezone.utc))
    for watch in watches:
        if not watch.lines and not watch.incomplete:
            continue
        budget = (f"{credit.percent(watch)}% of its {credit.dollars(watch.budget_usd)} budget"
                  if watch.budget_usd > 0 else "not watched")
        print(f"{watch.label}: {credit.dollars(watch.paid_usd)} paid, {budget}"
              + (", not all read yet" if watch.incomplete else "")
              + f"; {credit.dollars(watch.plan_usd)} at list price on a plan")
        for line in watch.lines:
            usd = "no known price" if line.usd is None else credit.dollars(line.usd)
            print(f"  {line.model} ({credit.SOURCE_WORDS[line.source]}): {usd}")
            for route in line.routes:
                print(f"    {route.model}: {route.saves_pct:.0f}% less"
                      + (f" ({route.note})" if route.note else ""))
    if unused := credit.unused_budgets(watches, get_settings()):
        print("CREDIT_WATCHDOG_BUDGETS names no live project: " + ", ".join(unused))
    print("Nothing was saved or sent.")
    return 0


COMMANDS = {"check": check, "sync": sync, "seed": seed_register, "tokens": tokens,
            "totals": totals, "fixes": fixes, "watchdog": watchdog}
# Commands that take one flag, and the flag
FLAGS = {"totals": ("--dry-run", "dry_run"), "fixes": ("--apply", "apply")}


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in COMMANDS or len(argv) > 2:
        print(USAGE)
        return 2
    kwargs = {}
    if len(argv) == 2:
        flag = FLAGS.get(argv[0])
        if flag is None or argv[1] != flag[0]:
            print(USAGE)
            return 2
        kwargs[flag[1]] = True
    return asyncio.run(COMMANDS[argv[0]](**kwargs))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
