"""What the service readers share: the read they hand back, the error they raise, and their
HTTP calls.

A key is sent only in a request header, to the service's own address. Redirects are never
followed (one would carry the key elsewhere) and no proxy or .netrc from the environment is used.
An error says what went wrong in APEX's own words, never quoting the answer or the key, so it can
be stored and shown on the page.
"""
import logging
import re
from dataclasses import dataclass, field

import httpx

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 20
MAX_ERROR = 300
MAX_TEXT = 200

# How a service looks, for the page's colour: good (running as it should), warn (deploying, a
# failed deploy with an older one still live, a paused part), bad (down, suspended, crashed) and
# unknown (read, but nothing says either way)
HEALTH = ("good", "warn", "bad", "unknown")


@dataclass
class Fact:
    label: str
    value: str
    url: str | None = None  # an https link the page may open (a commit, a deploy)
    at: str | None = None   # an ISO time the page shows as "3 h ago"


@dataclass
class ServiceRead:
    """One target as it was read."""
    status: str            # the service's own word for its state: SUCCESS, live, ACTIVE_HEALTHY
    health: str            # one of HEALTH
    name: str | None = None  # the service's name, when the source gives one
    url: str | None = None   # its page in the service's dashboard
    facts: list[Fact] = field(default_factory=list)
    note: str | None = None  # something the read left out, in APEX's words
    # A cost report's days (anthropic_cost.DaySpend), for api_spend_days. None: the read has no
    # spend to store
    spend: list | None = None
    # [from, to) date ranges, oldest first: the days of each range are replaced by the read's
    # (a range the report could not vouch for is not in it, so its stored days stay)
    spend_replaces: list = field(default_factory=list)
    # [from, to) ranges the read shows complete, oldest first (the replaced ones and any that
    # are empty before a later complete one): how far api_spend_reads may move
    spend_covers: list = field(default_factory=list)
    spend_start: object = None  # the read's first day (a date)


class IngestError(Exception):
    """Why a target could not be read, in words safe to store and show."""


def text(value, limit: int = MAX_TEXT) -> str | None:
    """The first line of a value from a service, its spaces evened out, cut to fit. None for
    anything that is not text."""
    if not isinstance(value, str) or not value.strip():
        return None
    line = re.sub(r"[\x00-\x1f\x7f]", " ", value.strip().split("\n", 1)[0])
    line = line.encode("utf-8", "replace").decode("utf-8")
    line = " ".join(line.split())
    return line if len(line) <= limit else line[:limit - 1].rstrip() + "…"


def new_client() -> httpx.AsyncClient:
    """trust_env=False: a proxy or .netrc in the environment never sees a key."""
    return httpx.AsyncClient(trust_env=False, follow_redirects=False)


def _answer(name: str, res: httpx.Response):
    if res.status_code in (401, 403):
        raise IngestError(f"{name} refused the key ({res.status_code})")
    if res.status_code == 404:
        raise IngestError(f"{name} has no such item, or the key can't see it (404)")
    if res.status_code == 429:
        raise IngestError(f"{name} asked APEX to slow down (429): the next run tries again")
    if not 200 <= res.status_code < 300:
        raise IngestError(f"{name} answered {res.status_code}")
    try:
        return res.json()
    except ValueError:
        raise IngestError(f"{name}'s answer was not readable") from None


async def request_json(client: httpx.AsyncClient, name: str, method: str, url: str,
                       headers: dict, params: dict | list | None = None,
                       json: dict | None = None):
    """One request, its answer as JSON. Raises IngestError in words that never quote the answer
    or the key."""
    try:
        res = await client.request(method, url, params=params, json=json, timeout=TIMEOUT_SECONDS,
                                   headers={"Accept": "application/json", **headers})
    except httpx.TimeoutException:
        raise IngestError(f"{name} did not answer in {TIMEOUT_SECONDS} seconds") from None
    except httpx.HTTPError as e:
        logger.warning("Could not reach %s: %s", name, type(e).__name__)
        raise IngestError(f"Could not reach {name}") from None
    return _answer(name, res)


def change(now: float, before: float | None) -> str:
    """How a 7-day figure moved on the 7 days before, as " (+20% on the 7 days before)", or ""
    when there is nothing to compare with."""
    if not before:
        return ""
    pct = round((now - before) / before * 100)
    return f" ({'+' if pct >= 0 else ''}{pct}% on the 7 days before)"


def week_before(label: str, now: float, before: float | None) -> list[Fact]:
    """What a 7-day figure that fell to nothing, or so near it that change() says -100%, was on the 7
    days before: -100% doesn't tell a small figure from a big one."""
    if not before or round((now - before) / before * 100) > -100:
        return []
    return [Fact(label=f"{label} the 7 days before", value=f"{int(before):,}")]


def iso(value) -> str | None:
    """An ISO time from a service, as ISO again (UTC), or None for anything else."""
    from datetime import datetime, timezone
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    return moment.astimezone(timezone.utc).isoformat()


def short_sha(value) -> str | None:
    return value[:7] if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{7,40}", value) else None


def worst(*healths: str) -> str:
    """The worst of some healths: bad, then warn, then good; unknown only if nothing else."""
    for health in ("bad", "warn", "good"):
        if health in healths:
            return health
    return "unknown"
