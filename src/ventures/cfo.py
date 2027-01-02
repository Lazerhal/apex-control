"""The CFO role: money in and out, from Ledger. The figures are the Costs page's own."""
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import IncomeRecord, IncomeSource
from src.ventures.base import Line, Role

DAYS = 30
RENEWALS_WITHIN = 14  # days
MOST = 3              # renewals named
PAGE = "/dashboard/costs"


def usd(value: float) -> str:
    return f"{'-' if value < 0 else ''}${abs(value):,.2f}"


async def view(db: AsyncSession) -> list[Line]:
    from src.ledger.load import load_register
    from src.ledger.sync import accounts as income_accounts
    from src.ledger.totals import whole_accounts
    now = datetime.now(timezone.utc)
    # Before the income itself: a sync that commits in between must not make an older sum look whole
    whole = await whole_accounts(db, now)
    register = await load_register(db, now, DAYS)
    cost = sum(p.total_usd for p in register.projects) + register.shared_usd
    unknown = register.unknown_total
    lines = [Line(text=f"Costs: {usd(cost)} a month"
                       + (f", with {unknown} not known yet" if unknown else "") + ".", page=PAGE)]
    read = {tuple(row) for row in await db.execute(
        select(IncomeSource.source, IncomeSource.account).where(IncomeSource.last_ok_at.is_not(None)))}
    if read:
        income = sum(p.income_net_usd for p in register.projects)
        # Those a key is set for and those in the sum; with none of either, those there were
        recent = {tuple(row) for row in await db.execute(
            select(IncomeRecord.source, IncomeRecord.account).distinct()
            .where(IncomeRecord.occurred_at >= now - timedelta(days=DAYS)))}
        behind = ({(a.source, a.account) for a in income_accounts()} | recent or read) - whole
        lines.append(Line(text=f"Income of the projects: {usd(income)} net in the last {DAYS} days"
                               + (", as far as it was read: some of it may be missing" if behind else "") + ".",
                          page=PAGE))
    else:
        lines.append(Line(text="Income isn't known: no income source was read yet.", page=PAGE))
    soon = sorted((r for r in register.renewals if r.days <= RENEWALS_WITHIN), key=lambda r: r.days)
    for r in soon[:MOST]:
        amount = f", {usd(float(r.vendor.amount_usd))}" if r.vendor.amount_usd is not None else ""
        when = "was due" if r.days < 0 else "renews"
        lines.append(Line(text=f"{r.vendor.name} {when} on {r.renews_on:%b} {r.renews_on.day}{amount}.",
                          tone="attention", page=PAGE))
    if len(soon) > MOST:
        lines.append(Line(text=f"{len(soon) - MOST} more renew within {RENEWALS_WITHIN} days.", page=PAGE))
    return lines


CFO = Role(
    id="cfo", name="CFO", title="Money", who="Ledger",
    about="What the projects cost and earn, and what renews soon.",
    approvals=("ledger", "money"), view=view)
