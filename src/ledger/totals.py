"""Writes Ledger's monthly figures into each project's docs, so every page shows one figure.

The Projects page, the dashboard, the Costs page's projects table, the reports and Telegram all
show a project's "monthly total estimate" from its docs (the costs section; projects.
monthly_cost_usd). Ledger's register (src/ledger/register.py) works out the same thing from the
vendors, the docs' own cost items and the paid model spend. The two drifted apart, so this job
takes Ledger's figure as the one to show: every hour, for each live project whose register has
nothing unknown and something recorded, and whose API keys' cost history (ANTHROPIC_COST_TARGETS)
is complete up to recent days, it sets the costs section's monthly fixed, variable and total figures and the
annual estimate to Ledger's, when they differ. A project with an unknown cost keeps its docs as
they are (its Costs page lists what is missing), and so does the cost efficiency flag.

    .venv/bin/python -m src.ledger totals --dry-run   # what it would change, saving nothing
    .venv/bin/python -m src.ledger totals             # what the hourly job does, now

Only the docs in APEX's database change, and through Scribe's store, so the docs folder gets
them at the next scribe-sync. Nothing outside APEX is called.
"""
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone

from src.db.session import AsyncSessionLocal
from src.events import emit
from src.ledger import spend
from src.ledger.load import load_register
from src.ledger.register import MONTH_DAYS, ProjectLedger
from src.scribe.store import Store

logger = logging.getLogger(__name__)

SECTION = "costs"
# Differences below a cent are rounding, not a change
CENT = 0.005


@dataclass
class Change:
    key: str  # the project's key, or its apex_id
    fields: dict[str, tuple] = field(default_factory=dict)  # field: (was, now)


@dataclass
class Result:
    changed: list[Change] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)  # left alone: a cost unknown, or none recorded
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


def _recorded(pl: ProjectLedger) -> bool:
    """Whether the register has anything in use for the project: an in-use vendor, a docs cost
    or paid model spend. Only planned vendors, or nothing at all, is no figure."""
    return (any(line.dependency.status == "in-use" for line in pl.dependencies)
            or bool(pl.docs_usd) or bool(pl.docs_named) or bool(pl.model_paid_usd))


def _number(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


async def write_totals(session_factory=AsyncSessionLocal, now: datetime | None = None,
                       dry_run: bool = False) -> Result:
    now = now or datetime.now(timezone.utc)
    result = Result()
    async with session_factory() as db:
        # Projects whose API spend history isn't complete (missing days would count as $0), or
        # isn't read at all. Before the register: an ingest committing in between then only
        # makes this check stricter than the register, never looser
        short = await spend.behind(db, now)
        register = await load_register(db, now, MONTH_DAYS)
        for pl in register.projects:
            project = pl.project
            name = project.key or project.apex_id
            # A cost unknown, spend history not complete, or nothing in use recorded (no in-use
            # vendor, docs cost or paid model spend) is no figure: the docs stay as they are
            if pl.unknown or project.id in short or not _recorded(pl):
                result.unknown.append(name)
                continue
            # Its row afresh and locked, so a docs edit made since the register was read isn't
            # written over
            await db.refresh(project, with_for_update=True)
            store = await Store(db, project).load()
            if SECTION not in store.data:
                continue
            change = Change(key=name)
            for field_name, value in figures(pl).items():
                was = _number(store.data[SECTION].get(field_name))
                if was is None or abs(was - value) >= CENT:
                    change.fields[field_name] = (was, value)
                    if not dry_run:
                        await store.set_field(SECTION, field_name, value)
            if change.fields:
                result.changed.append(change)
            else:
                result.same += 1
        if dry_run:
            await db.rollback()
        else:
            await db.commit()
    if result.changed and not dry_run:
        await emit("ledger.totals.written", "ledger", module="ledger",
                   payload={"projects": [c.key for c in result.changed]})
    return result


async def run_job() -> None:
    result = await write_totals()
    if result.changed:
        logger.info("Ledger totals: wrote %s", ", ".join(c.key for c in result.changed))
