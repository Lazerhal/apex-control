"""APEX Core's side of Morpheus, the Windows agent (windows/morpheus_agent): the only part of
APEX that calls it, and only through the approval levels.

The agent does a fixed list of things (ACTIONS) with the values its own settings file allows;
anything else it refuses and logs. Here every action is an approval request first:

    machine.control          one action asked for by hand (the API)                  L2
    machine.mode             a machine mode asked for by hand (/mode, the Machine page) L2
    machine.scheduled_mode   a scheduled change Hunter set up (scheduling: later)    L4

A mode (src/machine/modes.py) is one request for a few of the agent's actions, done in order.
machine.control and machine.mode are not in the master plan's table, so they have the table's
default, L2: they wait for /approve or Approve on the dashboard. An L4 request is carried out at
once; an approved L2
one by the next round of the morpheus-actions job, within a minute. A request is carried out
once, within CARRY_OUT_WITHIN of its approval, and its outcome counts like any other: a failure
drops the type back a level. When the agent can't be reached the request waits for the next
round, and fails once CARRY_OUT_WITHIN has passed.
"""
import logging
from datetime import timedelta
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src import approval_rules as rules
from src.config import get_settings
from src.db.models import ApprovalRequest
from src.machine.modes import MODES, Mode

logger = logging.getLogger(__name__)

KIND = "machine.control"
MODE_KIND = "machine.mode"
SCHEDULED_KIND = "machine.scheduled_mode"
KINDS = (KIND, MODE_KIND, SCHEDULED_KIND)
# The agent's own list (windows/morpheus_agent/actions.py ALLOWED). What values each takes is in
# the agent's settings file: GET /health on the agent lists them
ACTIONS = {
    "power_plan": "Switch the Windows power plan",
    "display_timeout": "Set when the display turns off",
    "fan_config": "Switch the Fan Control config",
    "rgb_profile": "Load an OpenRGB profile",
    "ups_status": "Read the UPS's state",
}
EXPIRES_MINUTES = 30
CARRY_OUT_WITHIN = timedelta(minutes=30)
# Longer than the agent's slowest action (two powercfg runs of up to 20 seconds, after waiting
# up to 5 seconds for another action to end). A call that still times out waits for the next
# round: every action sets a state, so doing it twice does no harm
TIMEOUT = httpx.Timeout(60, connect=5)
# The agent's answers that mean "try again later", not "refused"
RETRY_STATUSES = frozenset({429, 503})


class AgentError(Exception):
    """The agent could not be reached, or did not answer in time."""


class AgentRefused(Exception):
    """The agent answered with a refusal or a failure: the request failed."""


def configured() -> bool:
    return bool(get_settings().apex_morpheus_key)


async def call(method: str, path: str, body: dict | None = None,
               transport: httpx.AsyncBaseTransport | None = None) -> dict:
    """One call to the agent, with the key. Raises AgentError or AgentRefused."""
    settings = get_settings()
    if not settings.apex_morpheus_key:
        raise AgentError("APEX_MORPHEUS_KEY is not set, so APEX does not call Morpheus")
    try:
        async with httpx.AsyncClient(base_url=settings.morpheus_url, timeout=TIMEOUT,
                                     transport=transport, follow_redirects=False) as client:
            res = await client.request(method, path, json=body,
                                       headers={"X-Morpheus-Key": settings.apex_morpheus_key})
    except httpx.HTTPError as e:
        raise AgentError(f"Morpheus did not answer at {settings.morpheus_url} "
                         f"({type(e).__name__})") from None
    try:
        data = res.json()
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    why = str(data.get("refused") or data.get("failed") or f"status {res.status_code}")[:300]
    if res.status_code in RETRY_STATUSES:
        # Busy with another action, or not ready: not this action's failure, so try again
        raise AgentError(f"Morpheus is busy: {why}")
    if res.status_code >= 400:
        raise AgentRefused(f"Morpheus: {why}")
    return data


async def status(transport: httpx.AsyncBaseTransport | None = None) -> dict[str, Any]:
    """Whether the agent answers, and what it may do with which values."""
    if not configured():
        return {"configured": False, "reachable": False, "version": None, "choices": None,
                "error": "APEX_MORPHEUS_KEY is not set"}
    try:
        data = await call("GET", "/health", transport=transport)
    except (AgentError, AgentRefused) as e:
        return {"configured": True, "reachable": False, "version": None, "choices": None,
                "error": str(e)}
    return {"configured": True, "reachable": True, "version": data.get("version"),
            "choices": data.get("choices"), "error": None}


def describe(action: str, value: Any) -> str:
    return f"{ACTIONS[action]}: {value}" if value is not None else ACTIONS[action]


async def request(db: AsyncSession, action: str, value: Any, *, requested_by: str,
                  why: str = "", scheduled: bool = False, automatic: bool = True,
                  transport: httpx.AsyncBaseTransport | None = None) -> ApprovalRequest:
    """Files the request at its type's level and, if that makes it approved at once (L4),
    carries it out. Raises ValueError for an action that is not on the list."""
    from src import approvals
    if action not in ACTIONS:
        raise ValueError(f"not a Morpheus action: {action}")
    kind = SCHEDULED_KIND if scheduled else KIND
    text = describe(action, value)
    req = await approvals.create(
        db, kind=kind, title=f"Morpheus: {text}"[:200],
        description=(f"{text}. {why.strip()} " if why.strip() else f"{text}. ")
        + "APEX asks the Windows agent, which only does what its own settings allow.",
        requested_by=requested_by, proposed_action={"action": action, "value": value},
        expires_in_minutes=EXPIRES_MINUTES, automatic=automatic)
    if req.status == "approved":
        await carry_out(db, req.id, transport=transport)
        await db.refresh(req)
    return req


async def request_mode(db: AsyncSession, mode: Mode, *, requested_by: str, why: str = "",
                       scheduled: bool = False, automatic: bool = True,
                       transport: httpx.AsyncBaseTransport | None = None) -> ApprovalRequest:
    """Files one request for a machine mode, at its type's level, and carries it out at once
    if that makes it approved (L4). Its steps are listed in the request, so Hunter sees what he
    approves; they run in order when it is carried out."""
    from src import approvals
    steps = mode.steps()
    text = f"{mode.label} mode: " + ", then ".join(describe(s["action"], s["value"]) for s in steps)
    req = await approvals.create(
        db, kind=SCHEDULED_KIND if scheduled else MODE_KIND,
        title=f"Morpheus: switch to {mode.label} mode"[:200],
        description=(f"{text}. {why.strip()} " if why.strip() else f"{text}. ")
        + "APEX asks the Windows agent, which only does what its own settings allow.",
        requested_by=requested_by, proposed_action={"mode": mode.name, "steps": steps},
        expires_in_minutes=EXPIRES_MINUTES, automatic=automatic)
    if req.status == "approved":
        await carry_out(db, req.id, transport=transport)
        await db.refresh(req)
    return req


def _steps(proposed: dict) -> list[dict] | None:
    """What a request asks the agent for, in order, or None when it is not one of ours. A
    mode's steps must be exactly the mode's own: one filed through the generic route with other
    steps does not run."""
    if "mode" in proposed:
        mode = MODES.get(proposed["mode"]) if isinstance(proposed["mode"], str) else None
        if mode is None or proposed.get("steps") != mode.steps():
            return None
        return mode.steps()
    action = proposed.get("action")
    if not isinstance(action, str) or action not in ACTIONS:
        return None
    return [{"action": action, "value": proposed.get("value")}]


async def last_mode(db: AsyncSession) -> dict[str, Any]:
    """The mode last switched to with success, and a mode request still waiting, if any. A
    single action asked for since (machine.control) can have changed part of it."""
    mode_requests = select(ApprovalRequest).where(ApprovalRequest.type.in_(KINDS),
                                                  ApprovalRequest.proposed_action.has_key("mode"))
    done = (await db.scalars(mode_requests.where(ApprovalRequest.outcome == "ok")
                             .order_by(ApprovalRequest.outcome_at.desc()).limit(1))).first()
    waiting = (await db.scalars(mode_requests.where(
        (ApprovalRequest.status.in_(rules.OPEN))
        | ((ApprovalRequest.status == "approved") & ApprovalRequest.outcome.is_(None)))
        .order_by(ApprovalRequest.created_at.desc()).limit(1))).first()

    def brief(req, at):
        if req is None:
            return None
        name = req.proposed_action.get("mode")
        return {"mode": name, "label": MODES[name].label if name in MODES else str(name),
                "key": rules.key(req.number), "status": req.status, "at": at(req)}
    return {"current": brief(done, lambda r: r.outcome_at),
            "waiting": brief(waiting, lambda r: r.created_at)}


async def carry_out(db: AsyncSession, request_id, transport=None) -> str | None:
    """Carries out one approved request that has no outcome yet, holding its row so no other
    round does it too. Returns its outcome, or None when it was not carried out now."""
    from src import approvals
    req = (await db.execute(
        select(ApprovalRequest).where(ApprovalRequest.id == request_id,
                                      ApprovalRequest.type.in_(KINDS),
                                      ApprovalRequest.status == "approved",
                                      ApprovalRequest.outcome.is_(None))
        .with_for_update(skip_locked=True))).scalar_one_or_none()
    if req is None or req.level == "L1":
        await db.rollback()
        return None
    # Filed through /api/approvals, a request's action can be anything: only one of ours runs
    proposed = req.proposed_action if isinstance(req.proposed_action, dict) else {}
    steps = _steps(proposed)
    late = req.responded_at is not None and approvals.now() - req.responded_at > CARRY_OUT_WITHIN
    if steps is None or late:
        logger.warning("%s not carried out: %s", rules.key(req.number),
                       "too late" if late else "not a Morpheus action")
        await approvals.record_outcome(db, req, "failed", "morpheus")
        return "failed"
    try:
        # A mode's steps in order. Each sets a state, so when the agent is busy halfway the
        # next round does them all again; a refusal stops the rest, and the steps before it stay
        for step in steps:
            await call("POST", "/actions", {"action": step["action"], "value": step["value"],
                                            "request": rules.key(req.number)}, transport=transport)
        outcome = "ok"
    except AgentError as e:
        # Not the action's failure: it waits for the next round, until it is too late
        logger.warning("%s waits: %s", rules.key(req.number), e)
        await db.rollback()
        return None
    except AgentRefused as e:
        logger.warning("%s failed: %s", rules.key(req.number), e)
        outcome = "failed"
    await approvals.record_outcome(db, req, outcome, "morpheus")
    return outcome


async def _cli(args) -> int:
    from src.db.session import AsyncSessionLocal, engine
    try:
        if args.command == "status":
            state = await status()
            print(f"Configured: {state['configured']}. Reachable: {state['reachable']}."
                  + (f" Version {state['version']}." if state["version"] else "")
                  + (f" Problem: {state['error']}" if state["error"] else ""))
            if state["choices"]:
                print("It may do:", state["choices"])
            return 0 if state["reachable"] else 1
        value = int(args.value) if args.action == "display_timeout" else args.value
        async with AsyncSessionLocal() as db:
            req = await request(db, args.action, value, requested_by="keyboard",
                                why="Asked for at the keyboard (python -m src.machine.morpheus).")
        print(f"{rules.key(req.number)} filed at {req.level}: {req.status}. Approve it with "
              f"/approve {rules.key(req.number)}; it runs within a minute.")
        return 0
    finally:
        await engine.dispose()


def main() -> None:
    """At the keyboard in WSL (reads the API's settings, prints no key):

        python -m src.machine.morpheus status
        python -m src.machine.morpheus ask power_plan balanced
        python -m src.machine.morpheus ask display_timeout 15
    """
    import argparse
    import asyncio
    import sys
    parser = argparse.ArgumentParser(prog="python -m src.machine.morpheus")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status")
    ask = sub.add_parser("ask")
    ask.add_argument("action", choices=sorted(ACTIONS))
    ask.add_argument("value", nargs="?")
    args = parser.parse_args()
    if args.command == "ask" and (args.value is None) != (args.action == "ups_status"):
        parser.error("ups_status takes no value; the others need one")
    if args.command == "ask" and args.action == "display_timeout" and not str(args.value).isdigit():
        parser.error("display_timeout takes whole minutes")
    sys.exit(asyncio.run(_cli(args)))


async def carry_out_approved(db: AsyncSession, transport=None) -> dict[str, int]:
    """Every approved Morpheus request without an outcome: what the morpheus-actions job runs."""
    ids = (await db.scalars(
        select(ApprovalRequest.id).where(ApprovalRequest.type.in_(KINDS),
                                         ApprovalRequest.status == "approved",
                                         ApprovalRequest.outcome.is_(None),
                                         ApprovalRequest.level != "L1")
        .order_by(ApprovalRequest.responded_at))).all()
    await db.commit()
    counts = {"ok": 0, "failed": 0, "waiting": 0}
    for request_id in ids:
        outcome = await carry_out(db, request_id, transport=transport)
        counts[outcome or "waiting"] += 1
    return counts


if __name__ == "__main__":
    main()
