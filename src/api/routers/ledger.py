"""Ledger's register: every project's costs, dependencies and status (src/ledger/register.py).

GET /api/ledger works out, for every live project, what it depends on (the register's vendors,
with its share of each), what that costs a month, what its docs add (cost items and services no
vendor covers), its paid model spend and net income over the window, a money status, and what
is still unknown. Vendors nobody has given a figure stay unknown and are listed to fill in.

Hunter keeps the register from the Costs page: vendors are added, changed and removed here, and
each project's use of one is set or removed by the project's key. This only records what a
vendor costs and who uses it: nothing here pays, changes or cancels anything at a vendor.

A change carries through to the projects' docs, which the other pages show. In the same
transaction, the docs' cost items and services that had Ledger's figure for the vendor take the
new one (src/ledger/follow.py). Right after it, each project's monthly figures are written again
(src/ledger/totals.py), as the hourly job does.

/api/ledger/purchases is what was bought once (src/ledger/purchases.py): a list of its own, in none
of those monthly figures.
"""
import uuid
from datetime import datetime, timedelta, timezone
from typing import NoReturn

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.ledger_schemas import (
    DependencyUpdate, LedgerDependencyItem, LedgerGapItem, LedgerProjectItem, LedgerProjectStatus,
    LedgerRenewalItem, LedgerResponse, LedgerTotals, LedgerVendorItem, LedgerVendorUse,
    PurchaseCreate, PurchaseItem, PurchasesResponse, PurchaseTotal, VendorCreate, VendorUpdate)
from src.api.schemas import MessageResponse, ProjectKeyRef, TaskBoardProject
from src.config import get_settings
from src.db.models import LedgerDependency, LedgerPurchase, LedgerVendor, Project
from src.db.session import get_db
from src.events import emit
from src.ledger import follow, purchases
from src.ledger.load import load_register
from src.ledger.lock import ledger_lock
from src.ledger.register import amount
from src.ledger.totals import after_edit

router = APIRouter(prefix="/api/ledger", tags=["ledger"])

VENDOR_FIELDS = ("name", "category", "plan", "billing", "amount_usd", "renews_on", "status",
                 "notes")


def _ref(p: Project) -> TaskBoardProject:
    return TaskBoardProject(id=p.id, apex_id=p.apex_id, key=p.key, name=p.name)


async def _project(db: AsyncSession, key: str) -> Project:
    found = await db.scalar(select(Project).where(Project.key == key.upper(),
                                                  Project.deleted_at.is_(None)))
    if found is None:
        raise HTTPException(status_code=422, detail=f"No live project with key {key.upper()}")
    return found


async def _vendor(db: AsyncSession, vendor_id: uuid.UUID, lock: bool = False) -> LedgerVendor:
    vendor = await db.get(LedgerVendor, vendor_id, with_for_update=lock)
    if vendor is None:
        raise HTTPException(status_code=404, detail="Vendor not found")
    return vendor


async def _name_taken(db: AsyncSession, name: str, other_than: uuid.UUID | None = None) -> bool:
    query = select(LedgerVendor.id).where(func.lower(LedgerVendor.name) == name.lower())
    if other_than is not None:
        query = query.where(LedgerVendor.id != other_than)
    return await db.scalar(query) is not None


async def _commit(db: AsyncSession) -> None:
    """Commit, with a vendor name taken by a write at the same moment answered as 409."""
    try:
        await db.commit()
    except IntegrityError as e:
        await _refuse(db, e)


async def _follow(db: AsyncSession, vendor: LedgerVendor, was: follow.Before) -> int:
    """The docs lines that agreed with Ledger take its new figure (follow.after). It writes the
    vendor's change first, so a name taken at the same moment is answered here, as in _commit."""
    try:
        return await follow.after(db, vendor, was)
    except IntegrityError as e:
        await _refuse(db, e)


async def _refuse(db: AsyncSession, e: IntegrityError) -> NoReturn:
    await db.rollback()
    if "uq_ledger_vendors_name" in str(e.orig):
        raise HTTPException(status_code=409, detail="A vendor with that name exists") from None
    if "uq_ledger_dependencies_vendor_project" in str(e.orig):
        raise HTTPException(status_code=409,
                            detail="That project's use of this vendor changed meanwhile: "
                                   "try again") from None
    raise e


def _gap(g, live: dict) -> LedgerGapItem:
    project = live.get(g.project_id) if g.project_id else None
    return LedgerGapItem(field=g.field, text=g.text, project=_ref(project) if project else None,
                         vendor_id=g.vendor_id)


@router.get("", response_model=LedgerResponse)
async def get_ledger(days: int = Query(30, ge=1, le=365), db: AsyncSession = Depends(get_db)):
    """Every live project's costs, dependencies and status, every vendor in the register, the
    renewals coming up in the next 30 days, and what is still unknown. Model spend and income
    are for the last `days` days; vendor and docs figures are a month, and so are each
    project's total and net (the window's model spend and income scaled to 30 days)."""
    now = datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    # One snapshot for every query below, as GET /api/costs
    await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
    register = await load_register(db, now, days)
    live = {pl.project.id: pl.project for pl in register.projects}

    project_items = []
    for pl in register.projects:
        p = pl.project
        project_items.append(LedgerProjectItem(
            project=_ref(p),
            status=LedgerProjectStatus(stage=p.stage, status_note=p.status_note,
                                       updated_at=p.updated_at, money=pl.money,
                                       cost_efficiency_flag=p.cost_efficiency_flag or "healthy"),
            vendors_monthly_usd=pl.vendors_usd, docs_monthly_usd=pl.docs_usd,
            docs_covered=pl.docs_named, model_paid_usd=pl.model_paid_usd,
            total_monthly_usd=pl.total_usd, income_net_usd=pl.income_net_usd,
            has_income=pl.has_income, net_usd=pl.net_usd, unknown=pl.unknown,
            dependencies=[LedgerDependencyItem(
                project=_ref(p), vendor_id=line.vendor.id, vendor=line.vendor.name,
                category=line.vendor.category, vendor_status=line.vendor.status,
                purpose=line.dependency.purpose, criticality=line.dependency.criticality,
                status=line.dependency.status,
                share_pct_set=amount(line.dependency.share_pct), share_pct=line.share_pct,
                monthly_usd=line.monthly_usd, docs_monthly_usd=line.docs_monthly_usd,
                docs_differ=line.docs_differ) for line in pl.dependencies],
            gaps=[_gap(g, live) for g in pl.gaps]))

    vendor_items = [LedgerVendorItem(
        id=row.vendor.id, name=row.vendor.name, category=row.vendor.category,
        plan=row.vendor.plan, billing=row.vendor.billing, amount_usd=amount(row.vendor.amount_usd),
        monthly_usd=row.monthly_usd, renews_on=row.vendor.renews_on, status=row.vendor.status,
        notes=row.vendor.notes, source=row.vendor.source,
        shared_pct=round(row.split.shared_pct, 2),
        projects=[LedgerVendorUse(project=_ref(p), status=d.status,
                                  share_pct=round(row.split.shares.get(p.id, 0.0), 2))
                  for d, p in sorted(row.uses, key=lambda u: (u[1].key or u[1].apex_id))],
        created_at=row.vendor.created_at, updated_at=row.vendor.updated_at)
        for row in register.vendors]

    projects_total = sum(pl.total_usd for pl in register.projects)
    totals = LedgerTotals(
        vendors_monthly_usd=round(sum(r.monthly_usd or 0.0 for r in register.vendors), 2),
        shared_monthly_usd=round(register.shared_usd, 2),
        shared_unknown=register.shared_unknown,
        projects_monthly_usd=round(projects_total, 2),
        model_paid_usd=round(sum(pl.model_paid_usd for pl in register.projects), 6),
        income_net_usd=round(sum(pl.income_net_usd for pl in register.projects), 2),
        unknown=register.unknown_total,
        gaps=len(register.gaps))

    return LedgerResponse(
        days=days, since=since, today=now.date(), totals=totals, projects=project_items,
        vendors=vendor_items,
        renewals=[LedgerRenewalItem(vendor_id=r.vendor.id, vendor=r.vendor.name,
                                    renews_on=r.renews_on, days=r.days,
                                    amount_usd=amount(r.vendor.amount_usd),
                                    billing=r.vendor.billing) for r in register.renewals],
        gaps=[_gap(g, live) for g in register.gaps])


async def _vendor_item(db: AsyncSession, vendor_id: uuid.UUID) -> LedgerVendorItem:
    """One vendor as GET /api/ledger lists it, after a write: the transaction is ended first
    (rolling back reads only), so the read takes a fresh snapshot. Every object the session
    holds is stale after it, so callers pass ids, never objects."""
    await db.rollback()
    body = await get_ledger(days=30, db=db)
    for item in body.vendors:
        if item.id == vendor_id:
            return item
    raise HTTPException(status_code=404, detail="Vendor not found")


@router.post("/vendors", response_model=LedgerVendorItem, status_code=201)
async def create_vendor(data: VendorCreate, db: AsyncSession = Depends(get_db)):
    """A vendor, with the projects that use it (by key)."""
    await ledger_lock(db)
    if await _name_taken(db, data.name):
        raise HTTPException(status_code=409, detail="A vendor with that name exists")
    projects = [await _project(db, d.project) for d in data.projects]
    vendor = LedgerVendor(**{f: getattr(data, f) for f in VENDOR_FIELDS}, source="hunter")
    vendor.dependencies = [
        LedgerDependency(project_id=p.id, purpose=d.purpose, criticality=d.criticality,
                         status=d.status, share_pct=d.share_pct)
        for p, d in zip(projects, data.projects)]
    db.add(vendor)
    await _commit(db)
    vendor_id, keys = vendor.id, [p.key for p in projects]
    await emit("ledger.vendor.created", "api", module="ledger",
               payload={"vendor_id": str(vendor_id), "projects": keys})
    await after_edit()
    return await _vendor_item(db, vendor_id)


@router.patch("/vendors/{vendor_id}", response_model=LedgerVendorItem)
async def update_vendor(vendor_id: uuid.UUID, data: VendorUpdate,
                        db: AsyncSession = Depends(get_db)):
    """Changes only the fields sent. A vendor seeded by `python -m src.ledger seed` becomes
    Hunter's once he changes it, so a later seed leaves it alone (it does anyway)."""
    await ledger_lock(db)
    vendor = await _vendor(db, vendor_id, lock=True)
    sent = data.model_fields_set & set(VENDOR_FIELDS)
    if "name" in sent and await _name_taken(db, data.name, other_than=vendor.id):
        raise HTTPException(status_code=409, detail="A vendor with that name exists")
    was = await follow.before(db, vendor)
    for f in sent:
        setattr(vendor, f, getattr(data, f))
    if sent:
        vendor.source = "hunter"
    followed = await _follow(db, vendor, was)
    await _commit(db)
    await emit("ledger.vendor.updated", "api", module="ledger",
               payload={"vendor_id": str(vendor_id), "fields": sorted(sent),
                        "docs_lines": followed})
    await after_edit()
    return await _vendor_item(db, vendor_id)


@router.delete("/vendors/{vendor_id}", response_model=MessageResponse)
async def delete_vendor(vendor_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """Takes a vendor out of the register, with every project's use of it. Mark it cancelled
    instead to keep the record. Docs lines for it stay, and count as the docs' own costs."""
    await ledger_lock(db)
    vendor = await _vendor(db, vendor_id, lock=True)
    await db.delete(vendor)
    await _commit(db)
    await emit("ledger.vendor.deleted", "api", module="ledger",
               payload={"vendor_id": str(vendor_id)})
    await after_edit()
    return {"message": "Vendor removed from the register"}


@router.put("/vendors/{vendor_id}/projects/{key}", response_model=LedgerVendorItem)
async def set_dependency(vendor_id: uuid.UUID, key: str, data: DependencyUpdate,
                         db: AsyncSession = Depends(get_db)):
    """Says how a project uses a vendor: made, or replaced whole. Every project's share can move
    with it, so docs lines that had a share follow."""
    await ledger_lock(db)
    vendor = await _vendor(db, vendor_id, lock=True)
    project = await _project(db, key)
    was = await follow.before(db, vendor)
    dependency = await db.scalar(select(LedgerDependency).where(
        LedgerDependency.vendor_id == vendor.id, LedgerDependency.project_id == project.id))
    if dependency is None:
        dependency = LedgerDependency(vendor_id=vendor.id, project_id=project.id)
        db.add(dependency)
    dependency.purpose = data.purpose
    dependency.criticality = data.criticality
    dependency.status = data.status
    dependency.share_pct = data.share_pct
    await _follow(db, vendor, was)
    await _commit(db)
    await emit("ledger.dependency.set", "api", module="ledger", project_id=project.id,
               payload={"vendor_id": str(vendor_id), "status": data.status})
    await after_edit()
    return await _vendor_item(db, vendor_id)


@router.delete("/vendors/{vendor_id}/projects/{key}", response_model=LedgerVendorItem)
async def remove_dependency(vendor_id: uuid.UUID, key: str, db: AsyncSession = Depends(get_db)):
    """The project no longer uses the vendor. The vendor stays in the register."""
    await ledger_lock(db)
    vendor = await _vendor(db, vendor_id, lock=True)
    project = await _project(db, key)
    dependency = await db.scalar(select(LedgerDependency).where(
        LedgerDependency.vendor_id == vendor.id, LedgerDependency.project_id == project.id))
    if dependency is None:
        raise HTTPException(status_code=404, detail=f"{project.key} does not use this vendor")
    was = await follow.before(db, vendor)
    await db.delete(dependency)
    await _follow(db, vendor, was)
    await _commit(db)
    await emit("ledger.dependency.removed", "api", module="ledger", project_id=project.id,
               payload={"vendor_id": str(vendor_id)})
    await after_edit()
    return await _vendor_item(db, vendor_id)


@router.post("/vendors/{vendor_id}/projects/{key}/docs", response_model=LedgerVendorItem)
async def docs_take_ledgers_figure(vendor_id: uuid.UUID, key: str,
                                   db: AsyncSession = Depends(get_db)):
    """Settles "the docs say X, Ledger has Y" for Ledger: the project's docs lines for the vendor
    take its figure. 409 says why they can't (no figure, no line, or more than one)."""
    await ledger_lock(db)
    vendor = await _vendor(db, vendor_id, lock=True)
    project = await _project(db, key)
    try:
        changed = await follow.take(db, vendor, project)
    except follow.CantTake as e:
        raise HTTPException(status_code=409, detail=str(e)) from None
    project_id = project.id
    await _commit(db)
    await emit("ledger.docs.followed", "api", module="ledger", project_id=project_id,
               payload={"vendor_id": str(vendor_id), "docs_lines": changed})
    await after_edit()
    return await _vendor_item(db, vendor_id)


# ── Things bought once ────────────────────────────────────────────

def _purchase(row: LedgerPurchase, project: Project | None) -> PurchaseItem:
    return PurchaseItem(id=row.id, project=_ref(project) if project else None,
                        bought_on=row.bought_on, shop=row.shop, amount_usd=amount(row.amount_usd),
                        tax_usd=amount(row.tax_usd), note=row.note, source=row.source,
                        created_at=row.created_at)


@router.get("/purchases", response_model=PurchasesResponse)
async def list_purchases(days: int = Query(90, ge=1, le=36_600),
                         project: ProjectKeyRef | None = None, shared: bool = False,
                         most: int = Query(purchases.LISTED, ge=1, le=purchases.MOST_LISTED),
                         db: AsyncSession = Depends(get_db)):
    """What was bought once in the last `days` days, the newest `most` first: for one project, only
    what belongs to none (shared), or everything. The totals count them all."""
    # One snapshot, as above: the list and its totals agree
    await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
    project_id = (await _project(db, project)).id if project else None
    found = await purchases.recent(db, days, project_id, shared, most)
    return PurchasesResponse(
        days=days, since=found.since, timezone=get_settings().apex_timezone,
        total_usd=found.total_usd, count=found.count,
        projects=[PurchaseTotal(project=_ref(p) if p else None, total_usd=total, count=count)
                  for p, total, count in found.totals],
        items=[_purchase(row, p) for row, p in found.rows])


@router.post("/purchases", response_model=PurchaseItem, status_code=201)
async def book_purchase(data: PurchaseCreate, db: AsyncSession = Depends(get_db)):
    """Books one. 409 when one with the same shop, day and amount is there, unless `again`: a
    receipt sent twice must not count twice."""
    if data.bought_on > purchases.today():
        raise HTTPException(status_code=422, detail="That day has not come yet")
    await ledger_lock(db)  # so that two of the same at once can't both find none
    project = await _project(db, data.project) if data.project else None
    if not data.again and (there := await purchases.same(db, data.bought_on, data.shop,
                                                         data.amount_usd)) is not None:
        booked_for = await db.get(Project, there.project_id) if there.project_id else None
        raise HTTPException(status_code=409, detail=(
            f"${there.amount_usd:,.2f} at {there.shop} on {there.bought_on} is booked already, "
            + (f"for {booked_for.key or booked_for.name}" if booked_for else "as shared")))
    row = LedgerPurchase(project_id=project.id if project else None, bought_on=data.bought_on,
                         shop=data.shop, amount_usd=data.amount_usd, tax_usd=data.tax_usd,
                         note=data.note, source=data.source)
    db.add(row)
    await db.commit()
    await db.refresh(row)
    if project:
        await db.refresh(project)
    item = _purchase(row, project)
    # Not the shop or the amount: events are shown and kept in more places than the books
    await emit("ledger.purchase.booked", "api", module="ledger",
               project_id=project.id if project else None, payload={"purchase_id": str(item.id)})
    return item


@router.delete("/purchases/{purchase_id}", response_model=MessageResponse)
async def remove_purchase(purchase_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """Takes one out, for one booked by mistake."""
    await ledger_lock(db)
    row = await db.get(LedgerPurchase, purchase_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Purchase not found")
    project_id = row.project_id
    await db.delete(row)
    await db.commit()
    await emit("ledger.purchase.removed", "api", module="ledger", project_id=project_id,
               payload={"purchase_id": str(purchase_id)})
    return {"message": "Purchase removed"}
