"""Loads what Ledger's register is worked out from (src/ledger/register.py), for GET /api/ledger
and for the job that writes each project's monthly figures into its docs (src/ledger/totals.py),
so both see the same numbers.
"""
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.api.routers.costs import item_kind, monthly as item_monthly
from src.db.models import CostItem, IncomeRecord, LedgerVendor, ModelRun, Project, Service
from src.ledger import spend
from src.ledger.register import Register, amount, build
from src.model_log import ON_A_PLAN


async def load_register(db: AsyncSession, now: datetime, days: int) -> Register:
    """Every live project's register over the last `days` days. Reads only; the caller sets the
    transaction's isolation if it wants one snapshot."""
    since = now - timedelta(days=days)
    projects = list(await db.scalars(
        select(Project).where(Project.deleted_at.is_(None)).order_by(Project.name, Project.id)))
    vendors = list(await db.scalars(
        select(LedgerVendor).options(selectinload(LedgerVendor.dependencies))
        .order_by(func.lower(LedgerVendor.name), LedgerVendor.id)))
    items = await db.scalars(
        select(CostItem).join(Project, CostItem.project_id == Project.id)
        .where(Project.deleted_at.is_(None), CostItem.active.is_not(False))
        .order_by(CostItem.name, CostItem.id))
    items_by_project = defaultdict(list)
    for item in items:
        items_by_project[item.project_id].append(
            (item.name, item_monthly(item), item_kind(item.type)[0]))
    services = await db.scalars(
        select(Service).join(Project, Service.project_id == Project.id)
        .where(Project.deleted_at.is_(None),
               Service.status.is_(None) | (Service.status == "active"))
        .order_by(Service.name, Service.id))
    services_by_project = defaultdict(list)
    for service in services:
        services_by_project[service.project_id].append(service)

    paid_rows = (await db.execute(
        select(ModelRun.project_id, func.coalesce(func.sum(
            case((ModelRun.cost_usd == Decimal("NaN"), None), else_=ModelRun.cost_usd)), 0))
        .where(ModelRun.created_at >= since, ModelRun.project_id.is_not(None),
               ModelRun.routing_class.is_distinct_from(ON_A_PLAN))
        .group_by(ModelRun.project_id))).all()
    model_paid = defaultdict(float)
    for pid, cost in paid_rows:
        model_paid[pid] += amount(cost) or 0.0
    # What the projects' own keys cost, from the providers' cost reports: only the targets named
    # now, and a project whose report history isn't complete (or isn't read at all) is unknown,
    # since its missing days would count as $0. Checked before the spend is read, so an ingest
    # committing in between can only make this stricter
    kept = await spend.named_ids(db)
    read = await spend.reads(db)
    spend_behind = await spend.behind(db, now, kept=kept, read=read)
    spans = spend.windows(kept, read, now, days)
    for pid, cost in (await db.execute(spend.by_project(spans))).all():
        model_paid[pid] += amount(cost) or 0.0

    income_rows = (await db.execute(
        select(IncomeRecord.project_id, func.count(),
               func.coalesce(func.sum(IncomeRecord.net_minor), 0))
        .where(IncomeRecord.occurred_at >= since, IncomeRecord.currency == "usd",
               IncomeRecord.project_id.is_not(None))
        .group_by(IncomeRecord.project_id))).all()
    income_net = {pid: (int(net) / 100, n > 0) for pid, n, net in income_rows}

    return build(projects=projects, vendors=vendors, items_by_project=items_by_project,
                 services_by_project=services_by_project, model_paid=dict(model_paid),
                 income_net=income_net, today=now.date(), days=days,
                 spend_behind=spend_behind, spend_reported={pid for pid, _, _ in kept})
