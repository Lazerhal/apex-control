"""Writes Ledger's monthly figures into each project's docs, so every page shows one figure.

The Projects page, the dashboard, the Costs page's projects table, the reports and Telegram all
show a project's "monthly total estimate" and revenue from its docs (the costs section and
metrics-kpis; projects.monthly_cost_usd and monthly_revenue_usd). Ledger's register
(src/ledger/register.py) works out the same things from the vendors, the docs' own cost items,
the paid model spend and the income it reads. The two drifted apart, so this takes Ledger's
figures as the ones to show: every hour, and right after a change to the register on the Costs
page, for each live project:

- Costs: when its register has nothing unknown and something recorded, and its API keys' cost
  history (ANTHROPIC_COST_TARGETS) is complete up to recent days, the costs section's monthly
  fixed, variable and total figures and the annual estimate become Ledger's, when they differ. A
  project with an unknown cost keeps its docs as they are (its Costs page lists what is missing),
  and so does the cost efficiency flag. A project Ledger once wrote and that has nothing recorded
  any more (its last vendor removed) goes to $0 once, rather than keep Ledger's old figure.
- Revenue: when Ledger has read income of it (Stripe, Gumroad), and that reading is up to date,
  the docs' monthly revenue becomes the net income of the last 30 days. Other projects keep the
  estimate written in their docs.

    .venv/bin/python -m src.ledger totals --dry-run   # what it would change, saving nothing
    .venv/bin/python -m src.ledger totals             # what the hourly job does, now

Only the docs in APEX's database change, and through Scribe's store, so the docs folder gets
them at the next scribe-sync. Nothing outside APEX is called.
"""
import asyncio
import logging
import math
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select

from src.db.models import IncomeRecord, IncomeSource, Project
from src.db.session import AsyncSessionLocal
from src.events import emit
from src.ledger.load import load_register
from src.ledger.lock import ledger_lock
from src.ledger.register import MONTH_DAYS, ProjectLedger
from src.ledger.sync import accounts as income_accounts
from src.scribe.store import Store

logger = logging.getLogger(__name__)

SECTION = "costs"
REVENUE_SECTION, REVENUE_FIELD = "metrics-kpis", "revenue_monthly_usd"
# Differences below a cent are rounding, not a change
CENT = 0.005
# Income is read every hour. A source not read whole for longer than this may be missing sales, so
# the revenue in the docs stays as it is
INCOME_FRESH = timedelta(days=1)
# In projects.metadata: whether the costs in its docs are Ledger's own
MARK = "ledger_totals"
# How long a save on the Costs page waits for this: the hourly job does what is left
AFTER_EDIT_SECONDS = 15


@dataclass
class Change:
    key: str  # the project's key, or its apex_id
    fields: dict[str, tuple] = field(default_factory=dict)  # field: (was, now)


@dataclass
class Result:
    changed: list[Change] = field(default_factory=list)
    # Costs left alone: one unknown, or none recorded (its revenue may still have changed)
    unknown: list[str] = field(default_factory=list)
    same: int = 0


def figures(pl: ProjectLedger) -> dict[str, float]:
    """The costs section's figures from one project's register: per-use vendors and paid model
    spend are variable, the rest (fixed vendors and the docs' own costs) fixed."""
    variable = sum(line.monthly_usd or 0.0 for line in pl.dependencies
                   if line.dependency.status == "in-use" and line.vendor.billing == "per-use")
    variable += pl.total_usd - pl.vendors_usd - pl.docs_usd  # model spend, a month
    total = round(pl.total_usd, 2)
    # Never more than the total: rounding apart could make the fixed part -0.01
    variable = min(round(max(variable, 0.0), 2), max(total, 0.0))
    return {"monthly_fixed_usd": round(total - variable, 2), "monthly_variable_usd": variable,
            "monthly_total_estimate_usd": total, "annual_total_estimate_usd": round(total * 12, 2)}


def _number(value) -> float | None:
    """A stored figure as a number. None for anything that isn't a finite one (NaN included),
    so it is written over."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


async def whole_accounts(db, now: datetime) -> set[tuple[str, str]]:
    """The income accounts (source, account) read whole for the last MONTH_DAYS days and up to
    INCOME_FRESH ago."""
    month_ago = now - timedelta(days=MONTH_DAYS)
    return {(s.source, s.account) for s in await db.scalars(select(IncomeSource))
            if s.read_through is not None and s.read_through >= now - INCOME_FRESH
            and (s.backfilled_at is not None
                 or (s.backfill_until is not None and s.backfill_until <= month_ago))}


async def _income_known(db, now: datetime) -> set[uuid.UUID]:
    """The projects whose income Ledger reads: a US dollar record at any time, and every account
    of theirs read whole for the last MONTH_DAYS days and up to INCOME_FRESH ago: those a key is
    set for (one never read yet may hold sales nobody has seen) and those their records came from.
    An account whose key was taken out no longer counts once its records are older than that: it
    can't be read again, and would keep the project's old revenue there for good."""
    month_ago = now - timedelta(days=MONTH_DAYS)
    ids = dict((await db.execute(select(Project.key, Project.id).where(
        Project.deleted_at.is_(None), Project.key.is_not(None)))).all())
    read_now = set()
    seen: dict = {}  # project id: every account it had income from
    needed: dict = {}  # project id: those that have to be read whole
    for a in income_accounts():
        read_now.add((a.source, a.account))
        for key in [a.account] if a.products is None else a.products.values():
            needed.setdefault(ids.get(key), set()).add((a.source, a.account))
    for pid, source, account, last in (await db.execute(
            select(IncomeRecord.project_id, IncomeRecord.source, IncomeRecord.account,
                   func.max(IncomeRecord.occurred_at))
            .where(IncomeRecord.project_id.is_not(None), IncomeRecord.currency == "usd")
            .group_by(IncomeRecord.project_id, IncomeRecord.source, IncomeRecord.account))).all():
        seen.setdefault(pid, set()).add((source, account))
        if (source, account) in read_now or last >= month_ago:
            needed.setdefault(pid, set()).add((source, account))
    if not seen:
        return set()
    whole = await whole_accounts(db, now)
    # With none of its accounts read any more Ledger knows nothing of its income now
    return {pid for pid, accounts in seen.items()
            if accounts & whole and needed.get(pid, set()) <= whole}


async def write_totals(session_factory=AsyncSessionLocal, now: datetime | None = None,
                       dry_run: bool = False) -> Result:
    now = now or datetime.now(timezone.utc)
    result = Result()
    async with session_factory() as db:
        if not dry_run:
            # Every live project's row locked before anything is read, as scribe-sync and the API
            # do to change one: the figures are worked out from what is there once no edit is
            # under way, and a project deleted meanwhile isn't in them. key_share=True alone is
            # FOR NO KEY UPDATE, which waits for any UPDATE; FOR KEY SHARE would need read=True
            await ledger_lock(db)
            await db.execute(select(Project.id).where(Project.deleted_at.is_(None))
                             .order_by(Project.id).with_for_update(key_share=True))
        # Before the income itself: the income sync commits a read's records together with how far
        # it got, so what counts as read whole here is in the figures read after it
        income_known = await _income_known(db, now)
        register = await load_register(db, now, MONTH_DAYS)
        for pl in register.projects:
            project = pl.project
            name = project.key or project.apex_id
            ours = (project.metadata_ or {}).get(MARK) is True
            values: dict[tuple[str, str], float] = {}
            # A cost unknown (API spend history not complete counts as one) is no figure: the
            # docs stay. So is nothing in use recorded (only planned vendors, or nothing at all),
            # unless the figure there is Ledger's own from before
            costs = not pl.unknown and (pl.recorded or ours)
            if costs:
                values = {(SECTION, f): value for f, value in figures(pl).items()}
            else:
                result.unknown.append(name)
            if project.id in income_known:
                values[(REVENUE_SECTION, REVENUE_FIELD)] = pl.income_net_usd
            if not values:
                continue
            store = await Store(db, project).load()
            change = Change(key=name)
            for (section, field_name), value in values.items():
                if section not in store.data:
                    continue
                was = _number(store.data[section].get(field_name))
                if was is None or abs(was - value) >= CENT:
                    change.fields[field_name] = (was, value)
                    if not dry_run:
                        await store.set_field(section, field_name, value)
            if costs and not dry_run and ours != pl.recorded:
                # With nothing recorded the $0 is written once: a figure typed in later is theirs
                kept = {k: v for k, v in (project.metadata_ or {}).items() if k != MARK}
                project.metadata_ = {**kept, MARK: True} if pl.recorded else kept
            if change.fields:
                result.changed.append(change)
            elif costs:
                result.same += 1
        if dry_run:
            await db.rollback()
        else:
            await db.commit()
    if result.changed and not dry_run:
        await emit("ledger.totals.written", "ledger", module="ledger",
                   payload={"projects": [c.key for c in result.changed]})
    return result


async def after_edit() -> None:
    """After a change to the register is saved: its figures into the docs now, so the other pages
    show them at once. The change is saved already, so a failure here is only logged, and the
    hourly job writes them."""
    try:
        await asyncio.wait_for(write_totals(), timeout=AFTER_EDIT_SECONDS)
    except Exception:
        logger.exception("Ledger totals: not written after an edit; the hourly job will")


async def run_job() -> None:
    result = await write_totals()
    if result.changed:
        logger.info("Ledger totals: wrote %s", ", ".join(c.key for c in result.changed))
