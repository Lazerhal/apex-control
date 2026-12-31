"""The Costs page: what each project costs, its vendors, what models cost it, and what came in.
Read only.

It reads what APEX already holds: the costs section of each project's docs (cost_items and
the project's own monthly figures), its services, model_runs and the projects' own API spend
(api_spend_days, from the providers' cost reports), and the income Ledger reads from
Stripe and Gumroad (income_records, src/ledger). Vendors shared between projects, and each
project's dependencies and status, are Ledger's register: GET /api/ledger (routers/ledger.py).
"""
import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, Query
from sqlalchemy import case, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.schemas import (
    CostItemRow, CostProjectRef, CostProjectRow, CostServiceRow, CostTotals, CostsResponse,
    IncomeFigures, IncomeSourceRow, ModelSpendRow)
from src.db.models import CostItem, IncomeRecord, IncomeSource, ModelRun, Project, Service
from src.db.session import get_db
from src.ledger import spend as api_spend
from src.ledger.sync import accounts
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


@dataclass
class Income:
    """Income added up in cents (US dollars only) until it becomes IncomeFigures."""
    sales: int = 0
    refunds: int = 0
    fees: int = 0
    net: int = 0
    count: int = 0
    other: int = 0
    partly: int = 0

    def add(self, row) -> None:
        if not row.usd:
            self.other += row.n
            return
        amount, fee, net = int(row.amount), int(row.fee), int(row.net)
        if row.kind == "sale":
            self.sales += amount
            self.count += row.n
            self.partly += row.partly
        else:
            self.refunds += amount
        self.fees += fee
        self.net += net

    def __iadd__(self, other: "Income") -> "Income":
        for name in self.__dataclass_fields__:
            setattr(self, name, getattr(self, name) + getattr(other, name))
        return self

    def figures(self) -> IncomeFigures:
        return IncomeFigures(sales_usd=self.sales / 100, refunds_usd=self.refunds / 100,
                             fees_usd=self.fees / 100, net_usd=self.net / 100, sales=self.count,
                             other_currency=self.other, partly_refunded=self.partly)


def income_sources(stored: list[IncomeSource]) -> list[IncomeSourceRow]:
    """Every account a key is set for, and any that read income before its key was taken out."""
    states = {(s.source, s.account): s for s in stored}
    rows, names = [], {}
    for account in accounts():
        names[(account.source, account.account)] = account.name
    for key in list(names) + sorted(set(states) - set(names)):
        state = states.get(key)
        source, account = key
        rows.append(IncomeSourceRow(
            source=source, account=account, configured=key in names,
            name=names.get(key) or ("Gumroad" if source == "gumroad" else f"Stripe ({account})"),
            last_run_at=state.last_run_at if state else None,
            last_ok_at=state.last_ok_at if state else None,
            error=state.last_error if state else None,
            last_read=state.last_read if state else None))
    return rows


def ref(project: Project) -> CostProjectRef:
    return CostProjectRef(id=project.id, apex_id=project.apex_id, key=project.key,
                          name=project.name, deleted=project.deleted_at is not None)


@router.get("", response_model=CostsResponse)
async def get_costs(days: int = Query(30, ge=1, le=365), db: AsyncSession = Depends(get_db)):
    """Every live project's costs, cost items and services, and model spend over the last
    `days` days, with model runs that belong to no project listed as shared."""
    now = datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    # Every query below reads one snapshot: a project made or deleted meanwhile is either in
    # all of the answer (its summary, items, services and spend) or in none of it
    await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))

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

    usd = (IncomeRecord.currency == "usd").label("usd")
    income_rows = (await db.execute(
        select(IncomeRecord.project_id, IncomeRecord.kind, usd, func.count().label("n"),
               func.count().filter(IncomeRecord.partly_refunded).label("partly"),
               func.coalesce(func.sum(IncomeRecord.amount_minor), 0).label("amount"),
               func.coalesce(func.sum(IncomeRecord.fee_minor), 0).label("fee"),
               func.coalesce(func.sum(IncomeRecord.net_minor), 0).label("net"))
        .where(IncomeRecord.occurred_at >= since)
        .group_by(IncomeRecord.project_id, IncomeRecord.kind, usd))).all()
    stored_sources = list(await db.scalars(
        select(IncomeSource).order_by(IncomeSource.source, IncomeSource.account)))
    # Income of a project deleted since, or of no project, is shared
    income = defaultdict(Income)
    for row in income_rows:
        income[row.project_id if row.project_id in live else None].add(row)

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
    # The projects' own API keys, from the providers' cost reports (src/ledger/spend.py): paid,
    # with requests as runs. A report never names a failed or unpriced request. A project whose
    # reports aren't all read yet is marked, by the same rule as Ledger's "unknown"
    kept = await api_spend.named_ids(db)
    read = await api_spend.reads(db)
    incomplete = set(await api_spend.behind(db, now, kept=kept, read=read)) & set(live)
    spans = api_spend.windows(kept, read, now, days)
    for row in (await db.execute(api_spend.by_model(spans))).all():
        project = live.get(row.project_id)
        if project is None:
            continue
        cost = money(row.cost) or 0.0
        models.append(ModelSpendRow(
            project=ref(project), provider=row.source, model=row.model or "other", on_plan=False,
            runs=int(row.requests or 0), failed=0, unpriced=0, cost_usd=round(cost, 6)))
        paid[project.id] += cost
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
        income=income[p.id].figures(),
        cost_efficiency_flag=p.cost_efficiency_flag or "healthy",
        items_monthly_usd=round(item_monthly[p.id], 4), per_use_items=per_use[p.id],
        model_paid_usd=round(paid[p.id], 6), model_paid_incomplete=p.id in incomplete,
        model_plan_usd=round(plan[p.id], 6))
        for p in projects]

    all_income = Income()
    for part in list(income.values()):
        all_income += part
    totals = CostTotals(
        projects_monthly_usd=round(sum(r.monthly_cost_usd for r in rows), 2),
        items_monthly_usd=round(sum(item_monthly.values()), 4),
        revenue_monthly_usd=round(sum(r.monthly_revenue_usd for r in rows), 2),
        model_paid_usd=round(sum(paid.values()), 6), model_paid_incomplete=bool(incomplete),
        model_plan_usd=round(sum(plan.values()), 6),
        shared_model_paid_usd=round(paid[None], 6),
        income=all_income.figures(),
        shared_income=income[None].figures())

    return CostsResponse(
        days=days, since=since, totals=totals, projects=rows, items=item_rows,
        services=[CostServiceRow(
            id=s.id, project=ref(live[s.project_id]), name=s.name, tier=s.tier,
            monthly_cost_usd=money(s.monthly_cost_usd), criticality=s.criticality)
            for s in services],
        models=models, income_sources=income_sources(stored_sources))
