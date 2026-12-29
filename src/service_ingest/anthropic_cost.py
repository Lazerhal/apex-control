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
# Full UTC days read each time, in one request (the API allows at most 31 in one)
DAYS = 30
# A target's first read goes this far back, in DAYS-day requests, so Ledger's longest window
# (365 days) has the spend from the start. The API has nothing before FIRST_DAY
BACKFILL_DAYS = 365
FIRST_DAY = date(2026, 1, 1)
PAGE_ROWS = 1000
MAX_PAGES = 10


@dataclass(frozen=True)
class DaySpend:
    day: date
    model: str  # "" when the row names none
    amount_usd: Decimal
    requests: int | None


def window(now: datetime, days: int = DAYS) -> tuple[datetime, datetime]:
    """[start, end): the last `days` full UTC days before today, from FIRST_DAY at the earliest."""
    end = datetime.combine(now.astimezone(timezone.utc).date(), time(0), timezone.utc)
    first = datetime.combine(FIRST_DAY, time(0), timezone.utc)
    return max(end - timedelta(days=days), min(first, end)), end


def chunks(start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    """[start, end) in pieces of DAYS days at most, oldest first: one request each."""
    found = []
    while start < end:
        found.append((start, min(start + timedelta(days=DAYS), end)))
        start = found[-1][1]
    return found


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
    """The page's facts for the DAYS days before end (a first read holds more days than that).
    end: the day after the last complete day."""
    spend = [s for s in spend if s.day >= end - timedelta(days=DAYS)]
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


def _stamp(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


async def _report(client: httpx.AsyncClient, headers: dict, target: str, start: datetime,
                  end: datetime) -> tuple[list, str | None]:
    """Every row of one request's range, page by page, and its data_refreshed_at."""
    base = [("starting_at", _stamp(start)), ("ending_at", _stamp(end)),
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
        if answer.get("has_more") is not True:
            return rows, refreshed
        page = answer.get("next_page")
        if not isinstance(page, str) or not page:
            # More rows and no way to them: half a report would replace whole days
            raise IngestError(f"{NAME} said there was more but gave no next page")
    raise IngestError(f"{NAME}'s cost report ran past {MAX_PAGES} pages")


def complete_until(refreshed: str | None, end: date) -> date:
    """The day after the last complete day: data_refreshed_at marks where complete data ends, so
    its own day is partial. Never after end."""
    if refreshed is None:
        return end
    return min(end, datetime.fromisoformat(refreshed).astimezone(timezone.utc).date())


async def read(client: httpx.AsyncClient, admin_key: str, target: str, now: datetime,
               days: int = DAYS) -> ServiceRead:
    """The last `days` full UTC days (a target's first read: BACKFILL_DAYS), in requests of
    DAYS days. Only complete days are kept: the read replaces exactly those."""
    start, end = window(now, days)
    headers = {"x-api-key": admin_key, "anthropic-version": API_VERSION,
               "anthropic-beta": BETA, "User-Agent": USER_AGENT}
    spend, refreshed, any_rows = [], None, False
    for piece_start, piece_end in chunks(start, end):
        found, piece_refreshed = await _report(client, headers, target, piece_start, piece_end)
        # Each piece's rows must be inside that piece: no day is counted twice
        spend.extend(parse(found, piece_start.date(), piece_end.date()))
        any_rows = any_rows or bool(found)
        # The newest piece's is the one that counts; every piece reads the same data
        refreshed = piece_refreshed or refreshed
    if not any_rows and refreshed is None:
        # Nothing has landed for the range yet: no figure, and the days stored stay as they are
        return ServiceRead(status="no data yet", health="unknown", name="Anthropic API",
                           url=COST_PAGE, note="Anthropic has no cost data for these days yet.")
    until = complete_until(refreshed, end.date())
    spend = [s for s in spend if s.day < until]
    result = summarize(spend, refreshed, until)
    if until < end.date():
        result.note = (f"Anthropic's data is complete up to {until.isoformat()}: later days are "
                       "read again once they are.")
    result.spend = spend
    result.spend_from, result.spend_to = start.date(), max(until, start.date())
    return result
