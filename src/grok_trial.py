"""How Forge's Grok lane is doing (src/forge_worker/grok.py): what the trial counts, from what APEX
already stores. For GET /api/change-requests/grok-trial and /forge grok in Telegram.

A job counts as finished once its PR is merged or closed, or it failed. It needed rescuing if it
failed, if its PR was closed unmerged, or if it was merged only after someone else's commits or a
second build. Left out of that share, as they say nothing about Grok: a request that failed before
Grok started (the lane was off, no allowance left), a run that a restart of the worker cut off, and
a merge gh could not say who wrote. A hidden request still counts, or hiding a failure would change
the result. More than about 3 in 10 rescued ends the trial (the master plan); that decision is
Hunter's.
"""
from collections import Counter
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import ChangeRequest, Event, ModelRun

MODEL = "grok"
RESCUED_LIMIT = 0.3
TRIAL_JOBS = (5, 10)


async def _payloads(session: AsyncSession, kind: str) -> list[dict]:
    rows = await session.scalars(select(Event.payload).where(Event.kind == kind).order_by(Event.seq))
    return [payload for payload in rows if isinstance(payload, dict)]


async def _readings(session: AsyncSession) -> list[dict]:
    """What Grok said was used before and after each job, without the jobs during which a review or
    anything else used Grok too: they share the allowance, and its figure does not say who used what.
    Looked up here and not as the worker reads it, as a review is only logged once it ends."""
    rows = (await session.execute(select(Event.payload, Event.created_at).where(
        Event.kind == "forge.grok_allowance").order_by(Event.seq))).all()
    others = (await session.execute(select(ModelRun.created_at, ModelRun.duration_ms).where(
        ModelRun.provider == "xai", ModelRun.task_type != "forge.grok"))).all() if rows else []
    return [payload for payload, read in rows if not any(
        ended >= datetime.fromisoformat(payload["since"])
        and ended - timedelta(milliseconds=took or 0) <= read for ended, took in others)]


def _allowance_used(readings: list[dict]) -> tuple[float | None, int]:
    """Percent of the plan's allowance the jobs used, about, and for how many jobs that is known. None
    if for none."""
    known = [(one["allowance_before"], one["allowance_after"]) for one in readings
             if isinstance(one.get("allowance_before"), (int, float))
             and isinstance(one.get("allowance_after"), (int, float))]
    # Less afterwards: a new period began in the meantime
    used = sum(after - before if after >= before else after for before, after in known)
    return (round(used, 2) if known else None), len(known)


async def summary(session: AsyncSession) -> dict:
    requests = (await session.execute(select(ChangeRequest.id, ChangeRequest.status, ChangeRequest.pr_url)
                                      .where(ChangeRequest.model == MODEL))).all()
    others = {payload.get("change_request_id"): payload.get("others_commits")
              for payload in await _payloads(session, "forge.pr_merged")}
    started = {run.get("change_request_id") for run in await _payloads(session, "forge.grok_started")}
    runs = await _payloads(session, "forge.grok_finished")
    ended = Counter(run.get("change_request_id") for run in runs)
    # Built more than once: Hunter queued it again after it failed, so it did not work by itself
    merged = [1 if ended[str(one.id)] > 1 else others.get(str(one.id))
              for one in requests if one.status == "merged"]
    helped = sum(1 for help_needed in merged if help_needed)
    unknown = sum(1 for help_needed in merged if help_needed is None)
    failures = [str(one.id) for one in requests if one.status == "failed"]
    failed = sum(1 for ref in failures if ended[ref])
    cut_off = sum(1 for ref in failures if ref in started and not ended[ref])
    # Cancelled before it had a PR: Hunter's own change of mind, not a job that went wrong
    closed = sum(1 for one in requests if one.status in ("cancelled", "rejected") and one.pr_url)
    finished = len(merged) + failed + closed
    tokens = (await session.execute(select(
        func.count(), func.coalesce(func.sum(ModelRun.input_tokens), 0),
        func.coalesce(func.sum(ModelRun.output_tokens), 0))
        .where(ModelRun.task_type == "forge.grok"))).one()
    used, used_by = _allowance_used(await _readings(session))
    rescued, judged = helped + failed + closed, finished - unknown
    return {
        "jobs": len(requests), "finished": finished,
        "waiting": sum(1 for one in requests if one.status in ("queued", "planning", "building")),
        "in_review": sum(1 for one in requests if one.status in ("review", "approved")),
        "merged": len(merged), "merged_with_help": helped,
        "merged_unknown": unknown, "failed": failed, "cut_off": cut_off,
        "not_started": len(failures) - failed - cut_off,
        "closed": closed, "rescued": rescued, "judged": judged,
        "over_limit": judged >= TRIAL_JOBS[0] and rescued / judged > RESCUED_LIMIT,
        "runs": tokens[0], "input_tokens": int(tokens[1]), "output_tokens": int(tokens[2]),
        "allowance_used": used, "allowance_jobs": used_by,
    }
