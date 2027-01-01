"""Things bought once: a tool, a domain, a part. One row each (ledger_purchases), for a project or
for none (shared).

Hunter books them: with /bought in Telegram, from a receipt Austin read in a photo (only after he
named the project and typed yes), or on the Costs page. This only records. Nothing here pays,
refunds or orders anything, and a purchase is in no monthly figure: the register's vendors
(src/ledger/register.py) are what recurs.
"""
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import get_settings
from src.db.models import LedgerPurchase, Project
from src.ledger.register import amount

LISTED = 200       # rows a list shows unless more are asked for; the totals count them all
MOST_LISTED = 5000


def today() -> date:
    """The day it is for Hunter."""
    return datetime.now(ZoneInfo(get_settings().apex_timezone)).date()


@dataclass
class Purchases:
    since: date
    rows: list[tuple[LedgerPurchase, Project | None]]  # the newest first
    totals: list[tuple[Project | None, float, int]]    # what each project bought; None: shared
    total_usd: float
    count: int


async def recent(db: AsyncSession, days: int, project_id: uuid.UUID | None = None,
                 shared: bool = False, most: int = LISTED) -> Purchases:
    """What was bought in the last `days` days, today included: for one project, only what belongs
    to none (shared), or everything. The rows are the newest `most`."""
    since = today() - timedelta(days=days - 1)
    wanted = [LedgerPurchase.bought_on >= since]
    if project_id is not None:
        wanted.append(LedgerPurchase.project_id == project_id)
    elif shared:
        wanted.append(LedgerPurchase.project_id.is_(None))
    rows = (await db.execute(
        select(LedgerPurchase, Project).outerjoin(Project, Project.id == LedgerPurchase.project_id)
        .where(*wanted).order_by(LedgerPurchase.bought_on.desc(), LedgerPurchase.created_at.desc(),
                                 LedgerPurchase.id).limit(most))).all()
    sums = (await db.execute(
        select(LedgerPurchase.project_id, func.sum(LedgerPurchase.amount_usd), func.count())
        .where(*wanted).group_by(LedgerPurchase.project_id))).all()
    projects = {p.id: p for p in await db.scalars(
        select(Project).where(Project.id.in_([pid for pid, _, _ in sums if pid])))}
    totals = sorted(((projects.get(pid), amount(total), count) for pid, total, count in sums),
                    key=lambda row: -row[1])
    return Purchases(since=since, rows=[tuple(row) for row in rows], totals=totals,
                     total_usd=round(sum(total for _, total, _ in totals), 2),
                     count=sum(count for _, _, count in totals))


async def same(db: AsyncSession, bought_on: date, shop: str, amount_usd) -> LedgerPurchase | None:
    """One that looks like the same purchase: the same shop, day and amount, whatever the project,
    since a receipt sent twice may be booked for another one the second time. Shops are compared by
    their letters and digits: Austin writes "X, Inc." from a receipt without its comma. The
    signs are named (ASCII's, curly quotes, long dashes): which letters past ASCII [:alnum:] holds
    depends on the database's locale."""
    def letters(name):
        return func.regexp_replace(func.lower(name), r"[\s!-/:-@[-`{-~\u2010-\u2027]+", "", "g")
    return await db.scalar(select(LedgerPurchase).where(
        LedgerPurchase.bought_on == bought_on, LedgerPurchase.amount_usd == amount_usd,
        letters(LedgerPurchase.shop) == letters(shop)).limit(1))
