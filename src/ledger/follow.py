"""The docs' lines for a vendor, kept in step with the register.

A project's docs (cost items and services, src/scribe) often name a vendor the register has too:
APEX's docs list "Claude Pro" as a service, and Ledger has the Claude vendor. Ledger counts it once,
from the register, but the Costs page, the project's page and the docs folder also show the docs'
line. So when Hunter changes a vendor on the Costs page, its lines follow, if they had Ledger's
figure before (the project's share, or the vendor's whole bill): a line with another figure is
someone's own, and stays as it is and listed as a difference ("which is right?"). For those the
Costs page offers "Use Ledger's figure", which is take() here. A new name carries through to every
line of the vendor, whatever its figure: a line is the vendor's by its name, so one left with the
old name would count a second time, as a cost of the docs' own.

Only APEX's own database changes. The caller holds Ledger's lock (src/ledger/lock.py) and commits.
"""
import uuid
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.routers.costs import item_kind, monthly as item_monthly
from src.db.models import CostItem, LedgerDependency, LedgerVendor, Project, Service
from src.ledger.register import (DIFFER_USD, amount, owner, same_name, split, vendor_monthly)


class CantTake(Exception):
    """Why a project's docs can't take Ledger's figure, in words for the Costs page."""


@dataclass
class Figures:
    whole: float | None  # what the vendor costs a month; None: not known
    shares: dict[uuid.UUID, float | None]  # each live project using it now: its part


@dataclass
class Line:
    row: object  # CostItem or Service
    project_id: uuid.UUID
    whole: bool  # it gave the vendor's whole bill, not the project's share
    alone: bool = True  # no other of the project's cost items (or services) agreed too


@dataclass
class Before:
    """A vendor's docs lines that agreed with Ledger, all its lines, its name and its plan, before
    a change."""
    lines: list[Line]
    rows: list  # every CostItem and Service that is the vendor's by its name
    name: str
    plan: str | None


async def figures(db: AsyncSession, vendor: LedgerVendor) -> Figures:
    uses = (await db.execute(
        select(LedgerDependency.project_id, LedgerDependency.share_pct)
        .join(Project, LedgerDependency.project_id == Project.id)
        .where(LedgerDependency.vendor_id == vendor.id, LedgerDependency.status == "in-use",
               Project.deleted_at.is_(None)))).all()
    whole = vendor_monthly(vendor.billing, vendor.amount_usd, vendor.status)
    parts = split([(pid, amount(pct)) for pid, pct in uses])
    return Figures(whole, {pid: None if whole is None else round(whole * pct / 100, 4)
                           for pid, pct in parts.shares.items()})


async def _rows(db: AsyncSession, vendor: LedgerVendor, project_ids) -> list:
    """The active cost items and services of these projects that belong to the vendor, by the
    same names Ledger goes by (register.owner). Their projects are locked first, as scribe-sync
    does (FOR NO KEY UPDATE), so a docs change being read in is never written over."""
    ids = sorted(project_ids, key=str)
    if not ids:
        return []
    await db.execute(select(Project.id).where(Project.id.in_(ids)).order_by(Project.id)
                     .with_for_update(key_share=True))
    names = list(await db.scalars(select(LedgerVendor.name)))
    items = await db.scalars(select(CostItem).where(
        CostItem.project_id.in_(ids), CostItem.active.is_not(False)).order_by(CostItem.id))
    services = await db.scalars(select(Service).where(
        Service.project_id.in_(ids), Service.status.is_(None) | (Service.status == "active"))
        .order_by(Service.id))
    return [row for row in (*items, *services) if same_name(owner(row.name, names), vendor.name)]


def _monthly(row) -> float | None:
    return item_monthly(row) if isinstance(row, CostItem) else amount(row.monthly_cost_usd)


def _same(a: float | None, b: float | None) -> bool:
    return a is not None and b is not None and abs(a - b) <= DIFFER_USD


def _set(row, value: float) -> None:
    """Gives a docs line this monthly figure, in the way the line is priced."""
    if isinstance(row, Service):
        row.monthly_cost_usd = Decimal(str(round(value, 2)))
        return
    kind = (row.type or "").strip().lower()
    if kind == "fixed-annual":
        row.amount_usd = Decimal(str(round(value * 12, 2)))
    elif kind == "fixed-monthly":
        row.amount_usd = Decimal(str(round(value, 4)))
    elif value > 0:  # it was free, and isn't any more
        row.type, row.amount_usd = "fixed-monthly", Decimal(str(round(value, 4)))


def _set_plan(row, plan: str | None) -> None:
    """A service's tier is the vendor's plan. One longer than the column stays out."""
    if isinstance(row, Service) and plan and len(plan) <= Service.tier.type.length:
        row.tier = plan


async def before(db: AsyncSession, vendor: LedgerVendor) -> Before:
    """To call before the vendor or its uses change."""
    now = await figures(db, vendor)
    lines, rows = [], await _rows(db, vendor, now.shares)
    for row in rows:
        month = _monthly(row)
        if _same(month, now.shares[row.project_id]):
            lines.append(Line(row, row.project_id, whole=False))
        elif _same(month, now.whole):
            lines.append(Line(row, row.project_id, whole=True))
    kinds = Counter((line.project_id, type(line.row)) for line in lines)
    for line in lines:
        line.alone = kinds[line.project_id, type(line.row)] == 1
    return Before(lines, rows, vendor.name, vendor.plan)


async def _rename(db: AsyncSession, vendor: LedgerVendor, was: Before) -> set[uuid.UUID]:
    """The vendor's lines its new name doesn't cover take that name, with what followed the old
    one ("Gumroad fees"), cut to fit; the old plan ("Claude Pro") goes, unless that name is there
    already. Only a line whose every new name is another line's or another vendor's stays as it
    is. Returns the ids of those changed."""
    names = list(await db.scalars(select(LedgerVendor.name)))
    changed = set()
    for row in was.rows:
        if same_name(owner(row.name, names), vendor.name):
            continue
        model, rest = type(row), row.name.strip()[len(was.name.strip()):]
        taken = list(await db.scalars(select(model.name).where(
            model.project_id == row.project_id, model.id != row.id)))
        for name in ([vendor.name] if same_name(rest, was.plan) else []) + [vendor.name + rest]:
            name = name[:model.name.type.length].strip()
            if (same_name(owner(name, names), vendor.name)
                    and not any(same_name(name, other) for other in taken)):
                row.name = name
                changed.add(row.id)
                await db.flush()  # so that the next line sees this name as taken
                break
    return changed


async def after(db: AsyncSession, vendor: LedgerVendor, was: Before) -> int:
    """To call after the change, before the commit: the lines that agreed take the new figure,
    and a tier that was the old plan takes the new one. A project that stopped using the vendor
    keeps its lines, and so does every line when the cost isn't known any more. Where several
    services (or cost items) of a project agreed, two free ones say, none takes the figure: each
    would have all of it, and Ledger can't tell their parts, so it lists the difference. A new
    name goes to every line (_rename). Returns how many lines changed."""
    await db.flush()
    changed = await _rename(db, vendor, was) if vendor.name != was.name else set()
    now = await figures(db, vendor)
    for line in was.lines:
        value = now.whole if line.whole else now.shares.get(line.project_id)
        if line.project_id not in now.shares or value is None:
            continue
        shown = _monthly(line.row), getattr(line.row, "tier", None)
        if line.alone and not _same(shown[0], value):
            _set(line.row, value)
        if same_name(shown[1], was.plan) and not same_name(vendor.plan, was.plan):
            _set_plan(line.row, vendor.plan)
        if shown != (_monthly(line.row), getattr(line.row, "tier", None)):
            changed.add(line.row.id)
    return len(changed)


async def take(db: AsyncSession, vendor: LedgerVendor, project: Project) -> int:
    """The project's docs lines for the vendor take Ledger's figure for the project, whatever they
    said, and its services the vendor's plan as their tier. CantTake when Ledger doesn't know the
    figure, or when it isn't clear which line should have it. Returns how many lines changed."""
    share = (await figures(db, vendor)).shares.get(project.id)
    name = project.key or project.name
    if share is None:
        raise CantTake(f"Ledger has no monthly figure of {vendor.name} for {name}")
    rows = [r for r in await _rows(db, vendor, [project.id])
            if isinstance(r, Service) or item_kind(r.type)[1] is not None]
    if not rows:
        raise CantTake(f"{name}'s docs have no line with a monthly cost for {vendor.name}")
    changed = 0
    for kind, word in ((CostItem, "cost items"), (Service, "services")):
        mine = [r for r in rows if isinstance(r, kind)]
        if len(mine) > 1:
            raise CantTake(f"{name}'s docs have {len(mine)} {word} for {vendor.name}: change them "
                           "there, so each keeps its own part")
        for row in mine:
            shown = _monthly(row), getattr(row, "tier", None)
            if not _same(shown[0], share):
                _set(row, share)
            _set_plan(row, vendor.plan)
            changed += shown != (_monthly(row), getattr(row, "tier", None))
    return changed
