"""Saves what the readers find: income_records, and how each read went in income_sources.

Runs every hour (the ledger-income job) and by hand (`python -m src.ledger sync`). With no key
set it does nothing. The first read of an account goes back BACKFILL_DAYS; later reads go back
LOOKBACK_DAYS, which is long enough for a Gumroad refund marked on a sale within the Costs
page's month and for every Stripe refund (Stripe dates a refund itself).

A record is saved under its source's own id, so reading it again changes nothing but what
changed at the source. Each record's project is looked up by key when it is saved: a key no
live project has makes the record shared until one does and the record is read again.
"""
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import and_, delete, select, true
from sqlalchemy.dialects.postgresql import insert

from src import events
from src.config import get_settings
from src.db.models import IncomeRecord, IncomeSource, Project
from src.ledger import gumroad, stripe
from src.ledger.read import Read, ReadError

logger = logging.getLogger(__name__)

BACKFILL_DAYS = 365
LOOKBACK_DAYS = 35
CHUNK = 500  # rows a statement
MAX_NOTE = 300


@dataclass(frozen=True)
class Account:
    source: str
    account: str
    name: str  # how Hunter sees it: "Stripe (DCL)", "Gumroad"
    read: Callable[[httpx.AsyncClient, datetime], Awaitable[Read]]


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
                             lambda client, since, project=project, key=key:
                             stripe.read(client, project, key, since)))
    if settings.ledger_gumroad_token:
        token, products = settings.ledger_gumroad_token, settings.ledger_gumroad_product_map
        found.append(Account("gumroad", gumroad.ACCOUNT, "Gumroad",
                             lambda client, since: gumroad.read(client, token, products, since)))
    return found


def note(read: Read) -> str | None:
    """What a read that went well left out, in words for the page."""
    parts = []
    if read.truncated:
        parts.append("stopped at its page limit, so the oldest records were not read")
    if read.skipped:
        parts.append(f"{read.skipped} {'row was' if read.skipped == 1 else 'rows were'} "
                     "not readable and not saved")
    return ("Read, but " + " and ".join(parts))[:MAX_NOTE] if parts else None


def _sessions(session_factory):
    if session_factory is not None:
        return session_factory
    from src.db.session import AsyncSessionLocal
    return AsyncSessionLocal


async def _state(session, account: Account) -> IncomeSource | None:
    return await session.get(IncomeSource, (account.source, account.account))


async def _save_state(session, account: Account, now: datetime, *, ok: bool,
                      error: str | None, read: int | None = None) -> str | None:
    """Notes how a read went; returns the error noted before it."""
    state = await _state(session, account)
    if state is None:
        state = IncomeSource(source=account.source, account=account.account)
        session.add(state)
    before = state.last_error
    state.last_run_at, state.last_error = now, error
    if ok:
        state.last_ok_at, state.last_read = now, read
        state.backfilled_at = state.backfilled_at or now
    return before


async def _save_records(session, account: Account, read: Read) -> None:
    keys = {r.project_key for r in read.records if r.project_key}
    projects = dict((await session.execute(
        select(Project.key, Project.id).where(Project.key.in_(keys),
                                              Project.deleted_at.is_(None))
    )).all()) if keys else {}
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


async def sync_account(account: Account, client: httpx.AsyncClient, session_factory=None,
                       now: datetime | None = None) -> Outcome:
    now = now or datetime.now(timezone.utc)
    sessions = _sessions(session_factory)
    async with sessions() as session:
        state = await _state(session, account)
        days = LOOKBACK_DAYS if state is not None and state.backfilled_at else BACKFILL_DAYS
    outcome = Outcome(account)
    try:
        read = await account.read(client, now - timedelta(days=days))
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
            before = await _save_state(session, account, now, ok=outcome.ok,
                                       error=outcome.error, read=outcome.read)
    if not outcome.ok and outcome.error != before:
        await events.emit("ledger.income.failed", source="ledger", module="ledger",
                          target=account.name, status="error", payload={
                              "source": account.source, "account": account.account,
                              "error": outcome.error}, session_factory=session_factory)
    elif outcome.ok and before and not outcome.error:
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
    client = client or httpx.AsyncClient()
    try:
        return [await sync_account(a, client, session_factory, now) for a in found]
    finally:
        if own:
            await client.aclose()
