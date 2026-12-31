"""The credit watchdog's report: what each project spends on each model, against its budget, and
the cheaper models to try (src/ledger/watchdog.py). Read only: the hourly job makes the findings
and the messages, and nothing here changes a model, a key or a budget."""
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.credit_watchdog_schemas import (
    CheaperRoute, CreditWatchdogResponse, WatchedModel, WatchedProject)
from src.api.routers.costs import ref
from src.config import get_settings
from src.db.session import get_db
from src.ledger import prices, watchdog
from src.ledger.register import MONTH_DAYS

router = APIRouter(prefix="/api/costs/watchdog", tags=["costs"])


def project_row(watch: watchdog.Watch) -> WatchedProject:
    return WatchedProject(
        project=ref(watch.project) if watch.project else None,
        paid_usd=watch.paid_usd, budget_usd=watch.budget_usd,
        percent=watchdog.percent(watch) if watch.budget_usd > 0 else None, level=watch.level,
        incomplete=watch.incomplete, plan_usd=watch.plan_usd,
        plan_budget_usd=watch.plan_budget_usd, over_plan_budget=watch.over_plan_budget,
        suggestion=watchdog.suggestion(watchdog.paid_lines(watch)),
        models=[WatchedModel(
            model=line.model, provider=line.provider, source=line.source, usd=line.usd,
            runs=line.runs, unpriced=line.unpriced, tokens=line.tokens,
            routes=[CheaperRoute(**vars(route)) for route in line.routes])
            for line in watch.lines])


@router.get("", response_model=CreditWatchdogResponse)
async def get_credit_watchdog(db: AsyncSession = Depends(get_db)):
    """Every project with model use in the last 30 days, the fullest budget first."""
    settings = get_settings()
    now = datetime.now(timezone.utc)
    await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
    watches = [w for w in await watchdog.load(db, now, settings) if w.lines or w.incomplete]
    watches.sort(key=lambda w: (-(w.paid_usd / w.budget_usd) if w.budget_usd else 0.0,
                                -w.paid_usd, -w.plan_usd, w.project is None, w.label))
    return CreditWatchdogResponse(
        days=MONTH_DAYS, since=now - timedelta(days=MONTH_DAYS), on=settings.credit_watchdog,
        levels=[pct for pct, _ in watchdog.LEVELS], tell_from=watchdog.TELL_FROM,
        prices_read=prices.PRICES_READ, prices_url=prices.PRICES_URL,
        projects=[project_row(w) for w in watches])
