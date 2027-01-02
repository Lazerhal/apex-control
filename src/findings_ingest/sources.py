"""What the Sentry and Plausible readers share: the finding they hand to store.py, the error
they raise, and the one call they make.

Nothing here changes anything at Sentry or Plausible. Sentry is only sent GETs. Plausible's
Stats API takes its query as a POST to /api/v2/query, which only reads.
"""
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime

import httpx

from src.forge_worker.runner import cut_text

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 20
# How a finding's source is written as its last supporting signal: "Source: sentry ...". The
# runs after the first find their finding by it (store.py)
REF_PREFIX = "Source: "


@dataclass
class Draft:
    """One finding a reader wants there to be. store.py makes it, or updates the one it made
    before for the same ref."""
    # sentry, plausible or posthog, or scribe (src/scribe/freshness.py), oracle (src/site_look.py) or
    # scout (src/scout/scan_rules.py)
    source: str
    project_key: str     # the APEX project key it belongs to (GGD)
    ref: str             # stable for the same issue or the same site, kind and week
    type: str
    severity: str
    title: str
    rationale: str
    signals: list[str]
    suggested_action: str
    expected_benefit: str | None = None
    # Plausible: an open finding whose ref starts with this is the same finding from an
    # earlier week (or of another severity), and is updated rather than made again
    family: str | None = None
    # Sentry and Oracle: a finding Hunter marked done comes back as new if this is after he did
    seen_again_at: datetime | None = None
    regressed: bool = False
    estimated_effort: str | None = None  # small, medium or large; None: not known

    def all_signals(self) -> list[str]:
        return [*self.signals, REF_PREFIX + self.ref]


@dataclass
class SourceRead:
    """What one reader found: its drafts, and in its own words what could not be read."""
    drafts: list[Draft] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    read: int = 0  # Sentry projects or Plausible sites read
    # (project key, ref start) of each Sentry project or Plausible site read whole: an open
    # finding there with no draft this run has stopped (store.py marks it quiet)
    covered: list[tuple[str, str]] = field(default_factory=list)
    # The project key of each project or site read, whole or not: one with no live project is
    # reported even when it gave no finding (store.py)
    keys: list[str] = field(default_factory=list)


class SourceError(Exception):
    """A read that did not work. The text is APEX's own words, never the source's answer, so it
    can be logged and shown: it never holds a token."""


def clean(text, limit: int) -> str:
    """A line of text from a source (an issue's title, a page), on one line, without control
    characters, cut to fit. Anything that is not text becomes empty."""
    if not isinstance(text, str):
        return ""
    line = re.sub(r"[\x00-\x1f\x7f]", " ", text)
    line = line.encode("utf-8", "replace").decode("utf-8")  # a lone surrogate becomes "?"
    return cut_text(" ".join(line.split()), limit)


def count(value) -> int | None:
    """A whole count from an answer: Sentry sends some as text ("150"). None for anything else."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    # isascii: isdigit() also takes digits like "²" that int() refuses
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 15:
        return int(value)
    return None


def number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


async def call_json(client: httpx.AsyncClient, name: str, method: str, url: str, token: str,
                    params: dict | None = None, body: dict | None = None,
                    statuses: dict[int, str] | None = None,
                    timeout: float = TIMEOUT_SECONDS):
    """One call with the token as a bearer token, and its answer as JSON. Raises SourceError, in
    words that never quote the answer or the token. statuses gives the words for answers the
    caller knows (Sentry's 404 means the project is wrong). timeout is in seconds."""
    try:
        res = await client.request(method, url, params=params, json=body,
                                   timeout=timeout,
                                   headers={"Authorization": f"Bearer {token}",
                                            "Accept": "application/json"})
    except httpx.TimeoutException:
        raise SourceError(f"{name} did not answer in {timeout:g} seconds") from None
    except httpx.HTTPError as e:
        logger.warning("Could not reach %s: %s", name, type(e).__name__)
        raise SourceError(f"Could not reach {name}") from None
    known = (statuses or {}).get(res.status_code)
    if known:
        raise SourceError(f"{name}: {known} ({res.status_code})")
    if res.status_code in (401, 403):
        raise SourceError(f"{name} refused the token ({res.status_code})")
    if res.status_code == 429:
        raise SourceError(f"{name} asked APEX to slow down (429): the next hourly read tries again")
    # A redirect is never followed (it would carry the token elsewhere): it is an answer too
    if not 200 <= res.status_code < 300:
        raise SourceError(f"{name} answered {res.status_code}")
    try:
        return res.json()
    except ValueError:
        raise SourceError(f"{name}'s answer was not readable") from None
