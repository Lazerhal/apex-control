"""What Stripe's and Gumroad's readers have in common: the record they hand to sync.py, the error
they raise, and the one GET they make.

Every call is a GET. No reader ever sends a POST or any other request that could change
anything at Stripe or Gumroad: no charges, refunds or payouts.
"""
import logging
from dataclasses import dataclass
from datetime import datetime

import httpx

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 20
# Any amount past this, in a currency's smallest unit, is not a real sale: the row is skipped
MAX_MINOR = 10**12


@dataclass(frozen=True)
class Record:
    source: str
    account: str
    external_id: str
    kind: str
    occurred_at: datetime
    currency: str
    amount_minor: int
    fee_minor: int
    net_minor: int
    project_key: str | None = None  # None: shared
    product: str | None = None
    parent_id: str | None = None
    partly_refunded: bool = False


@dataclass
class Read:
    """What one read of one account found."""
    records: list[Record]
    skipped: int = 0     # rows that were not readable, so not saved
    truncated: bool = False  # stopped at the page limit or the deadline: older rows not read
    reached: datetime | None = None  # the oldest time the read got to, any row counted or not
    # Truncated: the source's cursor for the next page, so the same window can go on from there
    cursor: str | None = None
    # sync.py, for a run's reads together: a recent read (not the year back) stopped early
    recent_cut_short: bool = False
    # sync.py: reading on into the year back failed, in Ledger's own words (the recent read
    # before it went well and is saved)
    later_error: str | None = None
    # sync.py: later_error came from going on with a recent read cut short, not the year back
    later_recent: bool = False
    # sync.py: the year-back read was left for the next run (too little time left)
    year_back_waits: bool = False
    # sync.py: a read this run got everything from its window's start to the newest record
    newest_whole: bool = False
    # Gumroad sales whose refund and dispute rows this read decided (made or not)
    sales_seen: frozenset[str] = frozenset()


class ReadError(Exception):
    """A read that did not work. The text is Ledger's own words, never the source's answer, so
    it can be stored and shown: it never holds a key."""


def plain_int(value) -> int | None:
    """value if it is a whole number in range (never a bool, a float or text), else None."""
    if isinstance(value, bool) or not isinstance(value, int) or abs(value) > MAX_MINOR:
        return None
    return value


async def get_json(client: httpx.AsyncClient, name: str, url: str, token: str,
                   params: dict) -> dict:
    """GET url with the token as a bearer token, and its answer as a JSON object. Raises
    ReadError, in words that never quote the answer or the token."""
    try:
        res = await client.get(url, params=params, timeout=TIMEOUT_SECONDS,
                               headers={"Authorization": f"Bearer {token}",
                                        "Accept": "application/json"})
    except httpx.TimeoutException:
        raise ReadError(f"{name} did not answer in {TIMEOUT_SECONDS} seconds") from None
    except httpx.HTTPError as e:
        logger.warning("Could not reach %s: %s", name, type(e).__name__)
        raise ReadError(f"Could not reach {name}") from None
    if res.status_code in (401, 403):
        raise ReadError(f"{name} refused the key ({res.status_code})")
    if res.status_code == 429:
        raise ReadError(f"{name} asked APEX to slow down (429): the next hourly read tries again")
    # A redirect is never followed (it would carry the key elsewhere): it is an answer too
    if not 200 <= res.status_code < 300:
        raise ReadError(f"{name} answered {res.status_code}")
    try:
        body = res.json()
    except ValueError:
        raise ReadError(f"{name}'s answer was not readable") from None
    if not isinstance(body, dict):
        raise ReadError(f"{name}'s answer was not readable")
    return body
