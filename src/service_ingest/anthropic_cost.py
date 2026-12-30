"""Anthropic: what a project's own API key (or workspace) cost, day by day, from Anthropic's Usage
and Cost Analytics API.

Only GET /v1/organizations/analytics/cost, with an Admin API key (sk-ant-admin...) in the
x-api-key header. That key can read the organization's usage and cost; this module sends GETs to
that one address only and never changes anything.

A read starts where the stored history ends (api_spend_reads.read_to), or DAYS full UTC days back
if that is earlier, so a day Anthropic revises is corrected and a gap left by an outage is
filled. With nothing stored yet it goes back BACKFILL_DAYS. It asks in pieces of DAYS days (the
API allows at most 31 in one request). Only the days a piece's data_refreshed_at vouches for are
kept (today's data lands later, within 4 to 24 hours), and only those replace what api_spend_days
holds. Ledger adds the days to the project's paid model spend (src/ledger/load.py).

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
# Full UTC days read again each time, and the most one request asks for (the API allows 31)
DAYS = 30
# With no complete day stored, a read goes this far back, so Ledger's longest window (365 days)
# has the spend from the start. The API has nothing before FIRST_DAY
BACKFILL_DAYS = 365
FIRST_DAY = date(2026, 1, 1)
PAGE_ROWS = 1000
MAX_PAGES = 10
# Data lands within 24 hours and is read every 6, so complete days normally reach today or
# yesterday. Stopping further back than this needs a look (the feed warns; Ledger's totals wait)
LAG_DAYS = 2


@dataclass(frozen=True)
class DaySpend:
    day: date
    model: str  # "" when the row names none
    amount_usd: Decimal
    requests: int | None


def first_day(now: datetime, read_to: date | None) -> date:
    """The first day a read asks for. read_to: the day after the last complete day stored (None:
    nothing stored). The read starts there, or DAYS days back if that is earlier, and never
    before BACKFILL_DAYS back or FIRST_DAY: with nothing stored, it starts that far back."""
    today = now.astimezone(timezone.utc).date()
    earliest = min(max(FIRST_DAY, today - timedelta(days=BACKFILL_DAYS)), today)
    if read_to is None:
        return earliest
    return max(earliest, min(read_to, today - timedelta(days=DAYS)))


def chunks(start: date, end: date) -> list[tuple[date, date]]:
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


def summarize(spend: list[DaySpend], refreshed: str | None, start: date, until: date,
              end: date) -> ServiceRead:
    """The page's facts for the last DAYS complete days the read holds (a long read holds more).
    start: the read's first day; until: the day after its last complete day; end: today."""
    since = max(start, until - timedelta(days=DAYS))
    days = (until - since).days
    spend = [s for s in spend if since <= s.day < until]
    total = sum((s.amount_usd for s in spend), Decimal(0))
    week_from = until - timedelta(days=7)
    last_7 = sum((s.amount_usd for s in spend if s.day >= week_from), Decimal(0))
    requests = sum(s.requests or 0 for s in spend)
    last = until - timedelta(days=1)
    # Named by what they hold: when Anthropic's data stops before today, they end earlier
    span = (f"last {days} day{'s' if days != 1 else ''}" if until >= end
            else f"{days} day{'s' if days != 1 else ''} to {last:%b} {last.day}")
    facts = [Fact(label=span[0].upper() + span[1:],
                  value=f"{_money(total)} from {requests:,} request{'s' if requests != 1 else ''}")]
    if days >= 7:  # with fewer days held, the fact above says all there is
        facts.append(Fact(label="Last 7 days" if until >= end
                          else f"7 days to {last:%b} {last.day}", value=_money(last_7)))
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
    # No name: the page then titles the feed with its target, which tells two keys apart
    return ServiceRead(status=span, health="good", url=COST_PAGE, facts=facts)


def _stamp(day: date) -> str:
    return datetime.combine(day, time(0), timezone.utc).isoformat().replace("+00:00", "Z")


async def _report(client: httpx.AsyncClient, headers: dict, target: str, start: date,
                  end: date) -> tuple[list, str | None]:
    """Every row of one request's range, page by page, and its data_refreshed_at."""
    base = [("starting_at", _stamp(start)), ("ending_at", _stamp(end)),
            ("time_bucket_width", "1d"), ("group_by[]", "model"),
            (filter_param(target), target), ("order_by", "time"), ("order", "asc"),
            ("limit", str(PAGE_ROWS))]
    rows, page, refreshed = [], None, None
    for _ in range(MAX_PAGES):
        params = base + ([("page", page)] if page else [])
        answer = await request_json(client, NAME, "GET", URL, headers, params=params)
        # has_more has to say yes or no: an answer without it may be half a report, which would
        # replace whole days
        if not isinstance(answer, dict) or not isinstance(answer.get("data"), list) \
                or not isinstance(answer.get("has_more"), bool):
            raise IngestError(f"{NAME}'s answer was not readable")
        rows.extend(answer["data"])
        page_refreshed = iso(answer.get("data_refreshed_at"))
        if page_refreshed is None and (answer["data"] or answer["has_more"] or page):
            # Each page vouches for its own rows: another page's date says nothing about these.
            # Only a whole answer of one empty page may come without one (nothing to vouch for)
            raise IngestError(f"{NAME} sent costs without saying how complete they are")
        # The earliest any page gives: if the date moved on while paging, an earlier page's
        # partial day must not be taken for complete
        if page_refreshed and (refreshed is None or datetime.fromisoformat(page_refreshed)
                               < datetime.fromisoformat(refreshed)):
            refreshed = page_refreshed
        if not answer["has_more"]:
            return rows, refreshed
        page = answer.get("next_page")
        if not isinstance(page, str) or not page:
            # More rows and no way to them: half a report would replace whole days
            raise IngestError(f"{NAME} said there was more but gave no next page")
    raise IngestError(f"{NAME}'s cost report ran past {MAX_PAGES} pages")


def complete_until(refreshed: str, end: date) -> date:
    """The day after the last complete day: data_refreshed_at marks where complete data ends, so
    its own day is partial. Never after end."""
    return min(end, datetime.fromisoformat(refreshed).astimezone(timezone.utc).date())


async def read(client: httpx.AsyncClient, admin_key: str, target: str, now: datetime,
               read_to: date | None = None) -> ServiceRead:
    """From first_day(now, read_to) to today, in requests of DAYS days.

    Each piece is judged by its own data_refreshed_at:
    - rows with no data_refreshed_at: IngestError, since nothing says the days are complete;
    - no rows and no data_refreshed_at: its stored days stay as they are. It counts as complete
      (spend_covers) only when another piece's data_refreshed_at, which is the whole
      organization's, is past its end;
    - otherwise its days up to data_refreshed_at's day replace the stored ones (spend_replaces).
    With nothing complete at all, the read has no spend and the next read starts as far back;
    when history is already stored (read_to), that is an IngestError instead, so the last good
    facts stay. The page's facts cover only the first unbroken run of complete days."""
    start, end = first_day(now, read_to), now.astimezone(timezone.utc).date()
    headers = {"x-api-key": admin_key, "anthropic-version": API_VERSION,
               "anthropic-beta": BETA, "User-Agent": USER_AGENT}
    pieces = []
    for piece_start, piece_end in chunks(start, end):
        found, refreshed = await _report(client, headers, target, piece_start, piece_end)
        if found and refreshed is None:
            raise IngestError(f"{NAME} sent costs without saying how complete they are")
        # Each piece's rows must be inside that piece: no day is counted twice
        pieces.append((piece_start, piece_end, parse(found, piece_start, piece_end), refreshed))
    vouched = [(complete_until(r, end), r) for *_, r in pieces if r is not None]
    until, newest = max(vouched, default=(None, None))
    spend, replaces, covers = [], [], []
    for piece_start, piece_end, rows, refreshed in pieces:
        if refreshed is None:
            if until is not None and piece_end <= until:
                covers.append((piece_start, piece_end))
            continue
        piece_until = min(piece_end, complete_until(refreshed, end))
        if piece_until <= piece_start:
            continue
        spend.extend(s for s in rows if s.day < piece_until)
        replaces.append((piece_start, piece_until))
        covers.append((piece_start, piece_until))
    if not covers:
        if read_to is not None:
            # History is stored, so this is a read gone wrong: the last good facts stay up
            raise IngestError(f"{NAME} has no complete cost data for days it had before")
        # Nothing complete yet for a target never read: no figure, nothing stored
        return ServiceRead(status="no data yet", health="unknown", url=COST_PAGE,
                           note="Anthropic has no complete cost data for these days yet.")
    # The page shows only the first unbroken run of complete days: a gap after it isn't $0
    run_from, until = covers[0]
    for day_from, day_to in covers[1:]:
        if day_from > until:
            break
        until = max(until, day_to)
    gap = any(day_from > until for day_from, _ in covers)
    # The page's figures cover only the days this read replaced, ending at the newest of them: a
    # piece it vouched for without replacing keeps stored days it doesn't hold, so counting it
    # would show $0 where Ledger has spend
    replaced = [r for r in replaces if r[1] <= until]
    shown_from, shown_to = replaced[-1] if replaced else (until, until)
    for day_from, day_to in reversed(replaced[:-1]):
        if day_to != shown_from:
            break
        shown_from = day_from
    result = summarize(spend, newest, shown_from, shown_to, end)
    if shown_to < until or shown_from > max(start, until - timedelta(days=DAYS)):
        result.health = "warn"  # the figures hold fewer days than they should
    notes = []
    if until < end:
        notes.append(f"Anthropic's data is complete up to {until.isoformat()}: later days are "
                     "read again once they are.")
    if until < end - timedelta(days=LAG_DAYS):
        result.health = "warn"  # the figures stop days ago
    if gap:
        result.health = "warn"
        notes.append(f"Anthropic didn't vouch for some days after {until.isoformat()}, so the "
                     "figures stop there; those days are read again next time.")
    if covers[0][0] > start:
        # The stored history can't move on past days nobody vouched for: the next read starts at
        # the same day again
        result.health = "warn"
        notes.append(f"Anthropic didn't vouch for the days from {start.isoformat()} to "
                     f"{(covers[0][0] - timedelta(days=1)).isoformat()}: they are read again "
                     "next time, and Ledger waits for them.")
    result.note = " ".join(notes) or None
    result.spend, result.spend_replaces, result.spend_covers = spend, replaces, covers
    result.spend_start = start
    return result
