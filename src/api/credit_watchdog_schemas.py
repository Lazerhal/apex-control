"""The answer of GET /api/costs/watchdog (src/api/routers/credit_watchdog.py): what each project
spends on each model, against its budget, and the cheaper models to try. Kept apart from
schemas.py."""
from datetime import date, datetime
from typing import Literal, Optional

from pydantic import BaseModel

from src.api.schemas import CostProjectRef


class CheaperRoute(BaseModel):
    """A cheaper model for the same work. The savings are for all of it, so the most there is."""
    model: str
    saves_usd: float  # a month; for work on a plan, at list price
    saves_pct: float
    note: Optional[str] = None


class WatchedModel(BaseModel):
    model: str
    provider: str
    # api-key: the project's own key, from the provider's cost report. apex: APEX's own paid
    # calls. plan: Claude Code or Grok on a plan, where usd is the list price and nothing was paid
    source: Literal["api-key", "apex", "plan"]
    usd: Optional[float]  # None: a model with no known price
    runs: int      # calls, or requests in the cost report; 0 for Claude Code's session logs
    unpriced: int  # of them, how many reported no cost
    tokens: Optional[int]  # Claude Code's session logs only
    routes: list[CheaperRoute]


class WatchedProject(BaseModel):
    project: Optional[CostProjectRef]  # None: calls of no live project
    paid_usd: float     # as the Costs page's paid model spend
    budget_usd: float   # a month; 0: not watched
    percent: Optional[int]  # of the budget; None: not watched
    level: Optional[int]    # the highest threshold reached
    incomplete: bool    # its API cost report isn't all read yet: paid_usd can be more
    plan_usd: float     # work on a plan at list price: nothing extra was paid
    plan_budget_usd: float
    over_plan_budget: bool
    suggestion: Optional[str]  # what to try for the paid spend, in words
    models: list[WatchedModel]


class CreditWatchdogResponse(BaseModel):
    days: int  # what a month is here
    since: datetime
    on: bool   # CREDIT_WATCHDOG: whether findings and messages are made
    levels: list[int]  # percent of a budget, highest first
    tell_from: int     # the percent Austin's message starts at
    prices_read: date  # when Anthropic's price list was read into src/ledger/prices.py
    prices_url: str
    projects: list[WatchedProject]  # those with any model use, the fullest budget first
