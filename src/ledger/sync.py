"""Saves what the readers find: income_records, and how each read went in income_sources.

Runs every hour (the ledger-income job) and by hand (`python -m src.ledger sync`). With no key
set it does nothing. The first read of an account goes back BACKFILL_DAYS. A long read cut
short (page limit or the run's time budget) notes how far back it got and the page it stopped
at, and the next run reads the new records and then goes on from that page, until the year is
read whole. Later reads go back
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
from dataclasses import dataclass, replace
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
        what = ("going on from where the last recent read stopped" if read.later_recent
                else "reading on into the year back")
        parts.append(f"{what} failed ({read.later_error}){again}")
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


async def _locked_state(session, account: Account) -> IncomeSource:
    """The account's state row, made if there is none and locked until the transaction ends.
    A manual sync and the hourly job may save the same account at once: the second waits for
    the first, and neither fails on a row the other just made."""
    await session.execute(insert(IncomeSource).values(
        source=account.source, account=account.account).on_conflict_do_nothing())
    return await session.get(IncomeSource, (account.source, account.account),
                             with_for_update=True, populate_existing=True)


@dataclass(frozen=True)
class Window:
    since: datetime
    until: datetime | None = None
    year_back: bool = False
    cursor: str | None = None  # go on from this page of the same window
    # A recent read going on from the page where an earlier one was cut short
    resumes_recent: bool = False
    # Read whole, this window and the ones before it cover the recent read's whole window. A
    # stored page whose window starts later does not: the next run then reads it all again
    covers_recent: bool = True

    @property
    def going_on(self) -> bool:
        """A year-back read that goes on from where an earlier one stopped."""
        return self.year_back and (self.until is not None or self.cursor is not None)


def _when(value) -> datetime | None:
    try:
        at = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return at if at is not None and at.tzinfo is not None else None


def _recent_resume(state: IncomeSource | None) -> tuple[Window, datetime] | None:
    """Where a recent read cut short stopped, and when that read started, if readable."""
    saved = state.recent_resume if state is not None else None
    if not isinstance(saved, dict) or not isinstance(saved.get("cursor"), str):
        return None
    since, started = _when(saved.get("since")), _when(saved.get("started"))
    if since is None or started is None:
        return None
    return Window(since, cursor=saved["cursor"], resumes_recent=True), started


def _resume(state: IncomeSource | None) -> Window | None:
    """The stored place a year-back read stopped at, if it is readable."""
    saved = state.backfill_resume if state is not None else None
    if not isinstance(saved, dict) or not isinstance(saved.get("cursor"), str):
        return None
    try:
        since = datetime.fromisoformat(saved["since"])
        until = datetime.fromisoformat(saved["until"]) if saved.get("until") else None
    except (KeyError, TypeError, ValueError):
        return None
    if since.tzinfo is None or (until is not None and until.tzinfo is None):
        return None
    return Window(since, until, True, saved["cursor"])


def failed(state: IncomeSource | None) -> str | None:
    """The error of a last read that failed, None if it went well (a note on a read that went
    well is no failure)."""
    if state is None or not state.last_error or state.last_run_at == state.last_ok_at:
        return None
    return state.last_error


async def _save_state(session, account: Account, now: datetime, *, ok: bool,
                      error: str | None, read: int | None = None,
                      plan: "Plan | None" = None,
                      newest_whole: bool = False) -> IncomeSource:
    """Notes how a read went; returns the state as it was before, detached from the session.
    plan.long_read: the year-back read, if this run made one, and plan.long_window what it
    read (also when it failed). Whole, it finishes the backfill; cut short, it notes how far
    back it got and the page it stopped at, and the next run goes on from there. A recent
    read cut short leaves its page in plan.recent_resume the same way."""
    plan = plan or Plan()
    long_read, long_window = plan.long_read, plan.long_window
    state = await _locked_state(session, account)
    before = IncomeSource(last_run_at=state.last_run_at, last_ok_at=state.last_ok_at,
                          last_error=state.last_error)
    state.last_run_at, state.last_error = now, error
    if ok:
        state.last_ok_at, state.last_read = now, read
        state.recent_resume = plan.recent_resume
        if newest_whole:
            state.read_through = now
        if long_read is not None and not long_read.truncated:
            state.backfilled_at, state.backfill_until = state.backfilled_at or now, None
            state.backfill_resume = None
        elif long_read is not None:
            if long_read.reached is not None:
                # Only ever further back: a read that got less far keeps the older point
                state.backfill_until = min(filter(None, (state.backfill_until,
                                                         long_read.reached)))
            # The next page of the same window; without one, the next run starts on the day
            # of backfill_until
            state.backfill_resume = {
                "since": long_window.since.isoformat(),
                "until": long_window.until.isoformat() if long_window.until else None,
                "cursor": long_read.cursor} if long_read.cursor and long_window else None
        elif long_window is not None and long_window.cursor:
            # Going on from the stored page failed: next time from backfill_until's day
            state.backfill_resume = None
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


def _windows(account: Account, state: IncomeSource | None, now: datetime) -> list[Window]:
    """What to read this time. The recent read goes back its source's lookback, or further, to
    a day before the last read that got everything to the newest record: a PC off for a week,
    or a recent read cut short, leaves no gap."""
    year_ago = now - timedelta(days=BACKFILL_DAYS)
    since = now - timedelta(days=LOOKBACK_DAYS[account.source])
    if state is not None and state.read_through is not None:
        since = max(year_ago, min(since, state.read_through - timedelta(days=1)))
    if (cut_short := _recent_resume(state)) is not None:
        # The last recent read was cut short: the records since it started, then on from
        # the page it stopped at, so its window is read whole however full it is
        resume, started = cut_short
        resume = replace(resume, covers_recent=resume.since <= since)
        recent = [Window(max(year_ago, started - timedelta(days=1))), resume]
    else:
        recent = [Window(since)]
    if state is not None and state.backfilled_at:
        return recent
    if (resume := _resume(state)) is not None:
        # Still reading back: the new records, then on from the page the last long read
        # stopped at
        return [*recent, resume]
    if state is not None and state.backfill_until:
        # The same, from the day the last long read got to
        return [*recent, Window(year_ago, state.backfill_until, True)]
    return [Window(year_ago, year_back=True)]


@dataclass
class Plan:
    """What a run's reads leave for the next run, besides the records."""
    long_read: Read | None = None
    long_window: Window | None = None  # also when its read failed; None when none was tried
    recent_resume: dict | None = None  # where a recent read cut short stopped


async def _read(account: Account, client, windows: list[Window], deadline,
                now: datetime) -> tuple[Read, Plan]:
    """Every window read, as one Read, and what is left for the next run."""
    merged, plan = Read(records=[]), Plan()
    seen = set()
    budget = None if deadline is None else deadline - time.monotonic()
    recent_whole = True
    for window in windows:
        # The year-back read goes on only with time to get past where it stopped: with less
        # left it waits for the next run rather than read a page or two from the same place
        if window.going_on and deadline is not None and deadline - time.monotonic() \
                < min(LONG_READ_MIN_SECONDS, budget / 2):
            merged.year_back_waits = True
            continue
        if window.resumes_recent and plan.recent_resume is not None:
            continue  # the new records were cut short too: their place covers this one's
        if window.year_back:
            plan.long_window = window
        try:
            part = await account.read(client, window.since, until=window.until,
                                      deadline=deadline, cursor=window.cursor)
        except ReadError as e:
            if not (window.going_on or window.resumes_recent):
                raise
            # The new records just read are still saved; the rest is tried next time (a
            # recent read from its start, as its stored page failed)
            merged.later_error, merged.later_recent = str(e), window.resumes_recent
            recent_whole = recent_whole and not window.resumes_recent
            continue
        # Windows can overlap: a sale read again stands as this read found it, so a refund
        # row from the earlier read never stays beside a dispute row from this one
        if part.sales_seen:
            merged.records = [r for r in merged.records if r.parent_id not in part.sales_seen]
        merged.records.extend(part.records)
        merged.skipped += part.skipped
        seen |= part.sales_seen
        if window.year_back:
            plan.long_read = part
            merged.truncated = part.truncated
            # The first year-back read starts at the newest record: whatever it did not get is
            # the backfill's to read, not the recent read's
            if window.until is None and window.cursor is None:
                merged.newest_whole = True
            continue
        merged.recent_cut_short = merged.recent_cut_short or part.truncated
        if part.truncated:
            recent_whole = False
            # The next run reads the records since this run started, then goes on from this
            # page, with the window that page belongs to (a source's page key is only good
            # for the query that gave it)
            plan.recent_resume = {"since": window.since.isoformat(), "cursor": part.cursor,
                                  "started": now.isoformat()} if part.cursor else None
        # A stored page whose window starts after the recent read's start leaves the older
        # part unread: read_through stays, so the next run reads the whole window again
        recent_whole = recent_whole and window.covers_recent
    if any(not w.year_back for w in windows):
        merged.newest_whole = recent_whole and plan.recent_resume is None \
            and not merged.recent_cut_short
    merged.sales_seen = frozenset(seen)
    return merged, plan


async def sync_account(account: Account, client: httpx.AsyncClient, session_factory=None,
                       now: datetime | None = None, deadline: float | None = None) -> Outcome:
    now = now or datetime.now(timezone.utc)
    sessions = _sessions(session_factory)
    async with sessions() as session:
        windows = _windows(account, await _state(session, account), now)
    outcome, plan = Outcome(account), None
    try:
        read, plan = await _read(account, client, windows, deadline, now)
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
                plan=plan,
                newest_whole=outcome.ok and read.newest_whole))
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
    # The run's reads stop paging once it has used RUN_BUDGET_SECONDS, so the job saves what
    # it read before its own time limit; a long read goes on next time. Each account gets an
    # even share of what is left, so a busy first key never leaves the others a page each
    end = time.monotonic() + RUN_BUDGET_SECONDS
    outcomes = []
    try:
        for n, account in enumerate(found):
            share = max(0.0, end - time.monotonic()) / (len(found) - n)
            outcomes.append(await sync_account(account, client, session_factory, now,
                                               time.monotonic() + share))
        return outcomes
    finally:
        if own:
            await client.aclose()


class IncomeReadFailed(Exception):
    """Raised by the job after every account was read and saved, when a read failed. The text
    names the accounts only; each one's error is on the Costs page."""


def raise_if_failed(outcomes: list[Outcome]) -> None:
    """A read that went well with a note is no failure."""
    names = [o.account.name for o in outcomes if not o.ok]
    if names:
        raise IncomeReadFailed(f"Reading {', '.join(names)} failed; see the Costs page")
