"""Saves what the readers find: income_records, and how each read went in income_sources.

Runs every hour (the ledger-income job) and by hand (`python -m src.ledger sync`). With no key
set it does nothing. The first read of an account goes back BACKFILL_DAYS. A long read cut
short (page limit or the run's time budget) notes how far back it got, and the next run reads
the new records and then goes on from there, until the year is read whole. Later reads go back
LOOKBACK_DAYS
for its source: Stripe dates a refund or dispute itself, so a few days catch everything, while
Gumroad marks a refund on the sale, so its reads go back past the Costs page's longest window
(90 days).

A record is saved under its source's own id, so reading it again changes nothing but what
changed at the source. After each read every stored record of the account gets its project
again, from the keys and the product list as they are now: a project made later, or a product
added to LEDGER_GUMROAD_PRODUCTS, takes its records with it, however old.
"""
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import and_, delete, select, true, update
from sqlalchemy.dialects.postgresql import insert

from src import events
from src.config import get_settings
from src.db.models import IncomeRecord, IncomeSource, Project
from src.ledger import gumroad, stripe
from src.ledger.read import Read, ReadError

logger = logging.getLogger(__name__)

BACKFILL_DAYS = 365
LOOKBACK_DAYS = {"stripe": 7, "gumroad": 95}
CHUNK = 500  # rows a statement
# Well inside the ledger-income job's 900 seconds: one more page per account after it (20
# seconds at most each) and the saves still fit
RUN_BUDGET_SECONDS = 480
# The year-back read goes on only with this much of the budget left
LONG_READ_MIN_SECONDS = 120
MAX_NOTE = 300


@dataclass(frozen=True)
class Account:
    source: str
    account: str
    name: str  # how Hunter sees it: "Stripe (DCL)", "Gumroad"
    # read(client, since, until=None, deadline=None)
    read: Callable[..., Awaitable[Read]]
    # Gumroad: each product's project key. None: every record is the account's own project
    products: dict[str, str] | None = None


@dataclass
class Outcome:
    account: Account
    read: int = 0       # records read
    skipped: int = 0
    error: str | None = None  # what went wrong, or what was left out; None: all well
    ok: bool = True


def accounts(settings=None) -> list[Account]:
    """Every account a key is set for. The keys stay inside the read functions."""
    settings = settings or get_settings()
    found = []
    for project, key in settings.ledger_stripe_accounts.items():
        found.append(Account("stripe", project, f"Stripe ({project})",
                             lambda client, since, project=project, key=key, **kw:
                             stripe.read(client, project, key, since, **kw)))
    if settings.ledger_gumroad_token:
        token, products = settings.ledger_gumroad_token, settings.ledger_gumroad_product_map
        found.append(Account("gumroad", gumroad.ACCOUNT, "Gumroad",
                             lambda client, since, **kw:
                             gumroad.read(client, token, products, since, **kw),
                             products=products))
    return found


def note(read: Read, year_back: bool = True) -> str | None:
    """What a read that went well left out, in words for the page. year_back: read is a run's
    reads together (truncated then means the year-back read); False for one plain read."""
    parts = []
    if read.truncated and not year_back:
        parts.append("it stopped at its time or page limit before the end of its window")
    elif read.truncated:
        parts.append("the year back is not all read yet: the next read goes on from where "
                     "this one stopped")
    elif read.year_back_waits:
        parts.append("the year back is not all read yet: the next run goes on with it")
    if read.later_error:
        again = "" if "tries again" in read.later_error else ": the next run tries again"
        parts.append(f"reading on into the year back failed ({read.later_error}){again}")
    if read.recent_cut_short:
        parts.append("it stopped at its time or page limit before the oldest of its recent "
                     "records")
    if read.skipped:
        parts.append(f"{read.skipped} {'row was' if read.skipped == 1 else 'rows were'} "
                     "not readable and not saved")
    return ("Read, but " + " and ".join(parts))[:MAX_NOTE] if parts else None


def new_client() -> httpx.AsyncClient:
    """The client the keys are sent with. trust_env=False: a proxy or .netrc in the
    environment never sees a key; the calls go straight to Stripe and Gumroad."""
    return httpx.AsyncClient(trust_env=False)


def _sessions(session_factory):
    if session_factory is not None:
        return session_factory
    from src.db.session import AsyncSessionLocal
    return AsyncSessionLocal


async def _state(session, account: Account) -> IncomeSource | None:
    return await session.get(IncomeSource, (account.source, account.account))


def failed(state: IncomeSource | None) -> str | None:
    """The error of a last read that failed, None if it went well (a note on a read that went
    well is no failure)."""
    if state is None or not state.last_error or state.last_run_at == state.last_ok_at:
        return None
    return state.last_error


async def _save_state(session, account: Account, now: datetime, *, ok: bool,
                      error: str | None, read: int | None = None,
                      long_read: Read | None = None) -> IncomeSource | None:
    """Notes how a read went; returns the state as it was before, detached from the session.
    long_read: the year-back read, if this run made one. Whole, it finishes the backfill; cut
    short, it notes how far back it got, and the next run goes on from there."""
    state = await _state(session, account)
    before = IncomeSource(last_run_at=state.last_run_at, last_ok_at=state.last_ok_at,
                          last_error=state.last_error) if state else None
    if state is None:
        state = IncomeSource(source=account.source, account=account.account)
        session.add(state)
    state.last_run_at, state.last_error = now, error
    if ok:
        state.last_ok_at, state.last_read = now, read
        if long_read is not None and not long_read.truncated:
            state.backfilled_at, state.backfill_until = state.backfilled_at or now, None
        elif long_read is not None and long_read.reached is not None:
            # Only ever further back: a read that got less far keeps the older point
            state.backfill_until = min(filter(None, (state.backfill_until, long_read.reached)))
    return before


async def _live_projects(session, keys) -> dict[str, object]:
    keys = {k for k in keys if k}
    if not keys:
        return {}
    return dict((await session.execute(select(Project.key, Project.id).where(
        Project.key.in_(keys), Project.deleted_at.is_(None)))).all())


async def _remap(session, account: Account) -> None:
    """Every stored record of the account gets its project from the keys as they are now."""
    mine = and_(IncomeRecord.source == account.source, IncomeRecord.account == account.account)
    if account.products is None:
        projects = await _live_projects(session, [account.account])
        await session.execute(update(IncomeRecord).where(mine).values(
            project_id=projects.get(account.account)))
        return
    projects = await _live_projects(session, account.products.values())
    by_project = {}
    for product, key in account.products.items():
        by_project.setdefault(projects.get(key), []).append(product)
    for project_id, products in by_project.items():
        await session.execute(update(IncomeRecord).where(
            mine, IncomeRecord.product.in_(products)).values(project_id=project_id))
    # A product not listed (or no product at all) is shared
    listed = list(account.products)
    await session.execute(update(IncomeRecord).where(
        mine, IncomeRecord.project_id.is_not(None),
        IncomeRecord.product.is_(None) | IncomeRecord.product.not_in(listed) if listed
        else true()).values(project_id=None))


async def _save_records(session, account: Account, read: Read) -> None:
    projects = await _live_projects(session, {r.project_key for r in read.records})
    rows = [dict(source=r.source, account=r.account, external_id=r.external_id,
                 parent_id=r.parent_id, kind=r.kind, project_id=projects.get(r.project_key),
                 product=r.product, occurred_at=r.occurred_at, currency=r.currency,
                 amount_minor=r.amount_minor, fee_minor=r.fee_minor, net_minor=r.net_minor,
                 partly_refunded=r.partly_refunded)
            for r in {r.external_id: r for r in read.records}.values()]
    for start in range(0, len(rows), CHUNK):
        stmt = insert(IncomeRecord).values(rows[start:start + CHUNK])
        await session.execute(stmt.on_conflict_do_update(
            constraint="uq_income_records_source_external",
            set_={name: stmt.excluded[name] for name in (
                "account", "parent_id", "kind", "project_id", "product", "occurred_at",
                "currency", "amount_minor", "fee_minor", "net_minor", "partly_refunded")}
            | {"synced_at": datetime.now(timezone.utc)}))
    # A Gumroad sale read again without its refund or chargeback mark loses that row
    seen = sorted(read.sales_seen)
    for start in range(0, len(seen), CHUNK):
        parents = seen[start:start + CHUNK]
        chunk = set(parents)
        keep = [r.external_id for r in read.records if r.parent_id in chunk]
        await session.execute(delete(IncomeRecord).where(and_(
            IncomeRecord.source == account.source, IncomeRecord.parent_id.in_(parents),
            IncomeRecord.external_id.not_in(keep) if keep else true())))


def _windows(account: Account, state: IncomeSource | None, now: datetime):
    """What to read this time, as (since, until, the year-back read or not)."""
    lookback = now - timedelta(days=LOOKBACK_DAYS[account.source])
    if state is not None and state.backfilled_at:
        return [(lookback, None, False)]
    if state is not None and state.backfill_until:
        # Still reading back: the new records, then on from where the last long read stopped
        return [(lookback, None, False), (now - timedelta(days=BACKFILL_DAYS),
                                          state.backfill_until, True)]
    return [(now - timedelta(days=BACKFILL_DAYS), None, True)]


async def _read(account: Account, client, windows, deadline) -> tuple[Read, Read | None]:
    """Every window read, as one Read, and the year-back one on its own."""
    merged, long_read = Read(records=[]), None
    seen = set()
    for since, until, is_long in windows:
        going_on = is_long and until is not None
        # The year-back read goes on only with time to get past where it stopped: with less
        # left it waits for the next run rather than read a page or two from the same place
        if going_on and deadline is not None \
                and deadline - time.monotonic() < LONG_READ_MIN_SECONDS:
            merged.year_back_waits = True
            continue
        try:
            part = await account.read(client, since, until=until, deadline=deadline)
        except ReadError as e:
            if not going_on:
                raise
            # The new records just read are still saved; the year back is tried next time
            merged.later_error = str(e)
            continue
        merged.records.extend(part.records)
        merged.skipped += part.skipped
        seen |= part.sales_seen
        if is_long:
            long_read = part
            merged.truncated = part.truncated
        else:
            merged.recent_cut_short = part.truncated
    merged.sales_seen = frozenset(seen)
    return merged, long_read


async def sync_account(account: Account, client: httpx.AsyncClient, session_factory=None,
                       now: datetime | None = None, deadline: float | None = None) -> Outcome:
    now = now or datetime.now(timezone.utc)
    sessions = _sessions(session_factory)
    async with sessions() as session:
        windows = _windows(account, await _state(session, account), now)
    outcome, long_read = Outcome(account), None
    try:
        read, long_read = await _read(account, client, windows, deadline)
    except ReadError as e:
        outcome.ok, outcome.error = False, str(e)[:MAX_NOTE]
    except Exception as e:  # a bug in a reader must not stop the other accounts
        logger.exception("Reading %s failed", account.name)
        outcome.ok, outcome.error = False, f"Reading {account.name} failed ({type(e).__name__})"
    else:
        outcome.read, outcome.skipped, outcome.error = len(read.records), read.skipped, note(read)

    async with sessions() as session:
        async with session.begin():
            if outcome.ok:
                await _save_records(session, account, read)
                await _remap(session, account)
            before = failed(await _save_state(
                session, account, now, ok=outcome.ok, error=outcome.error, read=outcome.read,
                long_read=long_read))
    # Told once a failure starts or changes, and once it ends
    if not outcome.ok and outcome.error != before:
        await events.emit("ledger.income.failed", source="ledger", module="ledger",
                          target=account.name, status="error", payload={
                              "source": account.source, "account": account.account,
                              "error": outcome.error}, session_factory=session_factory)
    elif outcome.ok and before:
        await events.emit("ledger.income.recovered", source="ledger", module="ledger",
                          target=account.name, payload={
                              "source": account.source, "account": account.account,
                              "read": outcome.read}, session_factory=session_factory)
    return outcome


async def sync_all(session_factory=None, client: httpx.AsyncClient | None = None,
                   now: datetime | None = None) -> list[Outcome]:
    """Reads every account a key is set for, one after another, and saves what it found."""
    found = accounts()
    if not found:
        return []
    own = client is None
    client = client or new_client()
    # Every account's reads stop paging once the run has used RUN_BUDGET_SECONDS, so the job
    # saves what it read before its own time limit; a long read goes on next time
    deadline = time.monotonic() + RUN_BUDGET_SECONDS
    try:
        return [await sync_account(a, client, session_factory, now, deadline) for a in found]
    finally:
        if own:
            await client.aclose()
