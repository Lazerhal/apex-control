"""The Costs page: what each project costs, its vendors, and what models cost it. Read only.

It reads what APEX already holds: the costs section of each project's docs (cost_items and
the project's own monthly figures), its services, and model_runs. Shared costs that belong to
no project, income from Stripe and Gumroad, and real bills arrive with Ledger later.
"""
import math
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, Query
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.schemas import (
    CostItemRow, CostProjectRef, CostProjectRow, CostServiceRow, CostTotals, CostsResponse,
    ModelSpendRow)
from src.db.models import CostItem, ModelRun, Project, Service
from src.db.session import get_db
from src.model_log import ON_A_PLAN

router = APIRouter(prefix="/api/costs", tags=["costs"])

# Cost item types (the costs section in src/scribe/APEX_MARKDOWN_SCHEMA.md), by what the page
# groups them as, with how many of one make a month. None: no monthly figure.
ITEM_KINDS = {
    "fixed-monthly": ("recurring", Decimal(1)),
    "fixed-annual": ("recurring", Decimal(1) / Decimal(12)),
    "per-use": ("per-use", None),
    "free": ("free", Decimal(0)),
    "one-time": ("one-time", None),
}


def money(value) -> float | None:
    """An amount as the page takes it: None for one the database holds as NaN or none at all."""
    if value is None:
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def item_kind(item_type: str | None) -> tuple[str, Decimal | None]:
    return ITEM_KINDS.get((item_type or "").strip().lower(), ("other", None))


def monthly(item: CostItem) -> float | None:
    kind, per_month = item_kind(item.type)
    amount = money(item.amount_usd)
    if per_month is None or amount is None:
        return None
    return round(float(Decimal(str(amount)) * per_month), 4)


def ref(project: Project) -> CostProjectRef:
    return CostProjectRef(id=project.id, apex_id=project.apex_id, key=project.key,
                          name=project.name, deleted=project.deleted_at is not None)


@router.get("", response_model=CostsResponse)
async def get_costs(days: int = Query(30, ge=1, le=365), db: AsyncSession = Depends(get_db)):
    """Every live project's costs, cost items and services, and model spend over the last
    `days` days, with model runs that belong to no project listed as shared."""
    since = datetime.now(timezone.utc) - timedelta(days=days)

    projects = list(await db.scalars(
        select(Project).where(Project.deleted_at.is_(None)).order_by(Project.name, Project.id)))
    live = {p.id: p for p in projects}

    items = list(await db.scalars(
        select(CostItem).join(Project, CostItem.project_id == Project.id)
        .where(Project.deleted_at.is_(None), CostItem.active.is_not(False))
        .order_by(CostItem.amount_usd.desc().nulls_last(), CostItem.name, CostItem.id)))
    services = list(await db.scalars(
        select(Service).join(Project, Service.project_id == Project.id)
        .where(Project.deleted_at.is_(None),
               Service.status.is_(None) | (Service.status == "active"))
        .order_by(Service.monthly_cost_usd.desc().nulls_last(), Service.name, Service.id)))

    # A project made after the first query above can already have items or services here
    missing = {i.project_id for i in items} | {s.project_id for s in services}
    if missing := missing - set(live):
        live.update({p.id: p for p in await db.scalars(select(Project).where(Project.id.in_(missing)))})

    on_plan = (ModelRun.routing_class == ON_A_PLAN).label("on_plan")
    spend = (await db.execute(
        select(ModelRun.project_id, ModelRun.provider, ModelRun.model, on_plan,
               func.count().label("runs"),
               func.count().filter(ModelRun.status == "failed").label("failed"),
               func.count().filter(ModelRun.cost_usd.is_(None)).label("unpriced"),
               func.coalesce(func.sum(
                   case((ModelRun.cost_usd == Decimal("NaN"), None), else_=ModelRun.cost_usd)),
                   0).label("cost"))
        .where(ModelRun.created_at >= since)
        .group_by(ModelRun.project_id, ModelRun.provider, ModelRun.model, on_plan))).all()

    # A run may belong to a project deleted since; it still cost what it cost
    run_projects = {p.id: p for p in await db.scalars(select(Project).where(
        Project.id.in_({row.project_id for row in spend if row.project_id} - set(live))))}
    run_projects.update(live)

    models = []
    paid, plan = defaultdict(float), defaultdict(float)
    for row in spend:
        cost = money(row.cost) or 0.0
        project = run_projects.get(row.project_id) if row.project_id else None
        models.append(ModelSpendRow(
            project=ref(project) if project else None, provider=row.provider, model=row.model,
            on_plan=bool(row.on_plan), runs=row.runs, failed=row.failed, unpriced=row.unpriced,
            cost_usd=round(cost, 6)))
        (plan if row.on_plan else paid)[project.id if project else None] += cost
    models.sort(key=lambda m: (-m.cost_usd, -m.runs, m.provider, m.model,
                               m.project.name if m.project else ""))

    item_rows, item_monthly, per_use = [], defaultdict(float), defaultdict(int)
    for item in items:
        kind, _ = item_kind(item.type)
        month = monthly(item)
        if month is not None:
            item_monthly[item.project_id] += month
        if kind == "per-use":
            per_use[item.project_id] += 1
        item_rows.append(CostItemRow(
            id=item.id, project=ref(live[item.project_id]), name=item.name, type=item.type,
            kind=kind, amount_usd=money(item.amount_usd), monthly_usd=month,
            billing_date=item.billing_date, notes=item.notes))

    rows = [CostProjectRow(
        project=ref(p), stage=p.stage, monthly_cost_usd=money(p.monthly_cost_usd) or 0.0,
        monthly_revenue_usd=money(p.monthly_revenue_usd) or 0.0,
        cost_efficiency_flag=p.cost_efficiency_flag or "healthy",
        items_monthly_usd=round(item_monthly[p.id], 4), per_use_items=per_use[p.id],
        model_paid_usd=round(paid[p.id], 6), model_plan_usd=round(plan[p.id], 6))
        for p in projects]

    totals = CostTotals(
        projects_monthly_usd=round(sum(r.monthly_cost_usd for r in rows), 2),
        items_monthly_usd=round(sum(item_monthly.values()), 4),
        revenue_monthly_usd=round(sum(r.monthly_revenue_usd for r in rows), 2),
        model_paid_usd=round(sum(paid.values()), 6),
        model_plan_usd=round(sum(plan.values()), 6),
        shared_model_paid_usd=round(paid[None], 6))

    return CostsResponse(
        days=days, since=since, totals=totals, projects=rows, items=item_rows,
        services=[CostServiceRow(
            id=s.id, project=ref(live[s.project_id]), name=s.name, tier=s.tier,
            monthly_cost_usd=money(s.monthly_cost_usd), criticality=s.criticality)
            for s in services],
        models=models)
