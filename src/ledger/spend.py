"""Paid model spend the projects' own API keys ran up, from the providers' cost reports
(api_spend_days, written by src/service_ingest/anthropic_cost.py).

model_runs holds the calls APEX makes itself. A project's own backend (DCL's, for one) calls the
API with its own key, and only the provider's cost report sees that: these rows. Ledger and the
Costs page add both up as the project's paid model spend.
"""
from datetime import datetime

from sqlalchemy import func, select

from src.db.models import ApiSpendDay


def by_model(since: datetime):
    """(project_id, source, model, cost, requests) for every day from since's day on: each UTC
    day is either in the window or not, as the report gives whole days."""
    return (select(ApiSpendDay.project_id, ApiSpendDay.source, ApiSpendDay.model,
                   func.coalesce(func.sum(ApiSpendDay.amount_usd), 0).label("cost"),
                   func.coalesce(func.sum(ApiSpendDay.requests), 0).label("requests"))
            .where(ApiSpendDay.day >= since.date())
            .group_by(ApiSpendDay.project_id, ApiSpendDay.source, ApiSpendDay.model))


def by_project(since: datetime):
    """(project_id, cost) for every project with spend from since's day on."""
    return (select(ApiSpendDay.project_id,
                   func.coalesce(func.sum(ApiSpendDay.amount_usd), 0).label("cost"))
            .where(ApiSpendDay.day >= since.date())
            .group_by(ApiSpendDay.project_id))
