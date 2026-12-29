"""Anthropic: what a project's own API key (or workspace) cost, day by day, from Anthropic's Usage
and Cost Analytics API.

Only GET /v1/organizations/analytics/cost, with an Admin API key (sk-ant-admin...) in the
x-api-key header. That key can read the organization's usage and cost; this module sends GETs to
that one address only and never changes anything. Each read covers the last DAYS full UTC days
(today's data lands later, within 4 to 24 hours) and replaces those days in api_spend_days, so a
day Anthropic revises is corrected on the next read. Ledger adds the days to the project's paid
model spend (src/ledger/load.py).

A target is the project's key ID (apikey_...) or a workspace ID (wrkspc_...), as the Claude
Console shows them: never the key itself.
"""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation

import httpx

from src.service_ingest.base import Fact, IngestError, ServiceRead, iso, request_json, text

URL = "https://api.anthropic.com/v1/organizations/analytics/cost"
NAME = "Anthropic"
COST_PAGE = "https://platform.claude.com/spending/cost"
API_VERSION = "2026-10-21"
BETA = "analytics-usage-cost-2026-08-24"
USER_AGENT = "APEX-Ledger/1.0"
# Full UTC days read each time (the API allows at most 31 in one request)
DAYS = 30
PAGE_ROWS = 1000
MAX_PAGES = 10


@dataclass(frozen=True)
class DaySpend:
    day: date
    model: str  # "" when the row names none
    amount_usd: Decimal
    requests: int | None


def window(now: datetime) -> tuple[datetime, datetime]:
    """[start, end): the last DAYS full UTC days before today."""
    end = datetime.combine(now.astimezone(timezone.utc).date(), time(0), timezone.utc)
    return end - timedelta(days=DAYS), end


def filter_param(target: str) -> str:
    return "workspace_ids[]" if target.startswith("wrkspc_") else "api_key_ids[]"


def _usd(cents) -> Decimal:
    """An amount as the API gives it, a decimal string in cents, as dollars."""
    if not isinstance(cents, str):
        raise ValueError("amount is not a string")
    try:
        value = Decimal(cents)
    except InvalidOperation:
        raise ValueError("amount is not a number") from None
    if not value.is_finite() or value < 0:
        raise ValueError("amount is not a cost")
    return value / 100


def _day(value, start: date, end: date) -> date:
    moment = iso(value)
    if moment is None:
        raise ValueError("a row has no start")
    day = datetime.fromisoformat(moment).date()
    if not start <= day < end:
        raise ValueError("a row is outside the range asked for")
    return day


def parse(rows: list, start: date, end: date) -> list[DaySpend]:
    """The rows of every page, one DaySpend per day and model (rows of one day and model are
    added up). ValueError for a row in another shape, or a currency other than USD."""
    found: dict[tuple[date, str], list] = {}
    for row in rows:
        cost = row["cost"]
        if cost.get("currency", "USD") != "USD":
            raise ValueError("a cost is not in USD")
        group = row.get("group") or {}
        model = text(group.get("model"), 100) or ""
        key = (_day(row["starting_at"], start, end), model)
        amount, requests = _usd(cost["amount"]), cost.get("requests")
        total = found.setdefault(key, [Decimal(0), None])
        total[0] += amount
        if type(requests) is int and requests >= 0:
            total[1] = (total[1] or 0) + requests
    return [DaySpend(day=day, model=model, amount_usd=amount, requests=requests)
            for (day, model), (amount, requests) in sorted(found.items())]


def _money(value: Decimal) -> str:
    return f"${value:,.2f}"


def summarize(spend: list[DaySpend], refreshed: str | None, end: date) -> ServiceRead:
    last_30 = sum((s.amount_usd for s in spend), Decimal(0))
    week_from = end - timedelta(days=7)
    last_7 = sum((s.amount_usd for s in spend if s.day >= week_from), Decimal(0))
    requests = sum(s.requests or 0 for s in spend)
    facts = [Fact(label=f"Last {DAYS} days", value=f"{_money(last_30)} from {requests:,} "
                  f"request{'s' if requests != 1 else ''}"),
             Fact(label="Last 7 days", value=_money(last_7))]
    by_model: dict[str, Decimal] = {}
    for s in spend:
        by_model[s.model] = by_model.get(s.model, Decimal(0)) + s.amount_usd
    top = sorted(((amount, model) for model, amount in by_model.items() if amount > 0),
                 reverse=True)[:3]
    if top:
        facts.append(Fact(label="Models", value=", ".join(
            f"{model or 'other'} ({_money(amount)})" for amount, model in top)))
    if refreshed:
        facts.append(Fact(label="Complete up to", value=refreshed[:16].replace("T", " ") + " UTC",
                          at=refreshed))
    return ServiceRead(status=f"last {DAYS} days", health="good", name="Anthropic API",
                       url=COST_PAGE, facts=facts)


async def read(client: httpx.AsyncClient, admin_key: str, target: str,
               now: datetime) -> ServiceRead:
    start, end = window(now)
    headers = {"x-api-key": admin_key, "anthropic-version": API_VERSION,
               "anthropic-beta": BETA, "User-Agent": USER_AGENT}
    base = [("starting_at", start.isoformat().replace("+00:00", "Z")),
            ("ending_at", end.isoformat().replace("+00:00", "Z")),
            ("time_bucket_width", "1d"), ("group_by[]", "model"),
            (filter_param(target), target), ("order_by", "time"), ("order", "asc"),
            ("limit", str(PAGE_ROWS))]
    rows, page, refreshed = [], None, None
    for _ in range(MAX_PAGES):
        params = base + ([("page", page)] if page else [])
        answer = await request_json(client, NAME, "GET", URL, headers, params=params)
        if not isinstance(answer, dict) or not isinstance(answer.get("data"), list):
            raise IngestError(f"{NAME}'s answer was not readable")
        rows.extend(answer["data"])
        refreshed = iso(answer.get("data_refreshed_at")) or refreshed
        page = answer.get("next_page") if answer.get("has_more") else None
        if not isinstance(page, str) or not page:
            break
    else:
        raise IngestError(f"{NAME}'s cost report ran past {MAX_PAGES} pages")
    if not rows and refreshed is None:
        # Nothing has landed for the range yet: no figure, and the days stored stay as they are
        return ServiceRead(status="no data yet", health="unknown", name="Anthropic API",
                           url=COST_PAGE, note="Anthropic has no cost data for these days yet.")
    spend = parse(rows, start.date(), end.date())
    result = summarize(spend, refreshed, end.date())
    result.spend = spend
    result.spend_from, result.spend_to = start.date(), end.date()
    return result
