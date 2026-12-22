"""model_runs: one row for each time a model worked for APEX, without what went in or came out.

src/llm.py logs its calls here. Claude Code, Forge Lite and Grok use their own logins and don't go
through LiteLLM, so the Forge worker and src/grok_review.py log each of those runs themselves.
"""
import asyncio
import logging
from decimal import Decimal

from pydantic import ValidationError
from sqlalchemy import select

from src.db.models import ModelRun, Project

logger = logging.getLogger(__name__)

# Upper bound on how long a slow database can delay an answer
LOG_TIMEOUT_SECONDS = 5
# routing_class of a run on a subscription or a login of its own. Its cost_usd is what the run
# would have cost at the API's list price: nothing was paid for it
ON_A_PLAN = "plan"


def count(value) -> int | None:
    """A number of tokens as a program reported it, or None if it can't be one."""
    return value if type(value) is int and 0 <= value < 2**31 else None


def reported_usage(result: dict | None) -> dict:
    """Tokens and cost from the final event of Claude Code or Grok, which have the same shape.
    Input counts cached tokens too. None for what it does not say."""
    result = result if isinstance(result, dict) else {}
    by_model = result.get("modelUsage")  # with the subagents, unlike "usage"
    totals = {}
    for field, names in (
            ("input_tokens", ("inputTokens", "cacheReadInputTokens", "cacheCreationInputTokens")),
            ("output_tokens", ("outputTokens",))):
        found = [count(usage.get(name)) for usage in
                 (by_model.values() if isinstance(by_model, dict) else ()) if isinstance(usage, dict)
                 for name in names]
        totals[field] = count(sum(n for n in found if n is not None)) if any(
            n is not None for n in found) else None
    cost = result.get("total_cost_usd")
    fits = isinstance(cost, (int, float)) and not isinstance(cost, bool) and 0 <= cost < 10_000
    return {**totals, "cost_usd": Decimal(str(cost)) if fits else None}


async def _store(run: ModelRun, session_factory, project_key: str | None) -> None:
    async with session_factory() as session:
        if project_key:
            run.project_id = (await session.execute(
                select(Project.id).where(Project.key == project_key, Project.deleted_at.is_(None))
                .limit(1))).scalar_one_or_none()
        session.add(run)
        await session.commit()


async def log_run(run: ModelRun, session_factory=None, project_key: str | None = None) -> bool:
    """Stores the run. Never raises: an answer is not lost because its log is. Returns whether it
    was stored. session_factory defaults to the app's sessions; project_key is for who has no
    project_id."""
    name = run.model
    try:
        if session_factory is None:
            from src.db.session import AsyncSessionLocal as session_factory
        await asyncio.wait_for(_store(run, session_factory, project_key), LOG_TIMEOUT_SECONDS)
    except Exception as e:
        # Without details if it is about the settings: they would show the settings themselves
        logger.error("Failed to log a call to %s (%s)", name, type(e).__name__,
                     exc_info=not isinstance(e, ValidationError))
        return False
    return True
