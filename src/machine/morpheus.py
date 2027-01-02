"""APEX Core's side of Morpheus, the Windows agent (windows/morpheus_agent): the only part of
APEX that calls it, and only through the approval levels.

The agent does a fixed list of things (ACTIONS) with the values its own settings file allows;
anything else it refuses and logs. Here every action is an approval request first:

    machine.control          one action asked for by hand (the API)                  L2
    machine.mode             a machine mode asked for by hand (/mode, the Machine page) L2
    machine.scheduled_mode   a scheduled change Hunter set up (scheduling: later)    L4
    machine.shutdown         shut the PC down (/shutdown, the Machine page)          L3
    machine.reboot           restart the PC (/reboot, the Machine page)              L3

Shutdown and restart are each their own type, never a machine.control action, and are never
promoted to a more automatic level (approval_rules.FIXED): Hunter approves, then confirms a code.
After a failure drops one to L1, only Hunter's /promote brings it back, to L3. They run only
within POWER_WITHIN of the confirm, not the 30 minutes other requests get, so the PC never goes
down long after he asked. The agent does them only once its own settings turn them on.

A mode (src/machine/modes.py) is one request for a few of the agent's actions, done in order.
machine.control and machine.mode are not in the master plan's table, so they have the table's
default, L2: they wait for /approve or Approve on the dashboard. An L4 request is carried out at
once; an approved L2
one by the next round of the morpheus-actions job, within a minute. A request is carried out
once, within CARRY_OUT_WITHIN of its approval, and its outcome counts like any other: a failure
drops the type back a level. When the agent can't be reached the request waits for the next
round, and fails once CARRY_OUT_WITHIN has passed.
"""
import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any
from urllib.parse import urlsplit

import httpx
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from src import approval_rules as rules, outside_check
from src.config import agent_host_is_local, get_settings
from src.db.models import ApprovalRequest
from src.events import emit
from src.machine.modes import EXTRA_ACTIONS, MODES, Mode, is_set_up

logger = logging.getLogger(__name__)

KIND = "machine.control"
MODE_KIND = "machine.mode"
SCHEDULED_KIND = "machine.scheduled_mode"
SHUTDOWN_KIND = "machine.shutdown"
REBOOT_KIND = "machine.reboot"
# Each type's one action on the agent
POWER = {SHUTDOWN_KIND: "shutdown", REBOOT_KIND: "reboot"}
POWER_ACTIONS = {"shutdown": "Shut the PC down", "reboot": "Restart the PC"}
KINDS = (KIND, MODE_KIND, SCHEDULED_KIND, SHUTDOWN_KIND, REBOOT_KIND)
# The agent's own list (windows/morpheus_agent/actions.py ALLOWED). What values each takes is in
# the agent's settings file: GET /health on the agent lists them
ACTIONS = {
    "power_plan": "Switch the Windows power plan",
    "display_timeout": "Set when the display turns off",
    "fan_config": "Switch the Fan Control config",
    "rgb_profile": "Load an OpenRGB profile",
    "ups_status": "Read the UPS's state",
}
# How a mode's request names a fan or light step it left out
EXTRA_WORDS = {"fan_config": "the Fan Control config", "rgb_profile": "the OpenRGB profile"}
# The agent's actions only one part of APEX asks for, never through machine.control: the last
# step of the UPS-safe shutdown (src/machine/power.py, machine.ups_shutdown)
FLOW_ACTIONS = {
    "ups_shutdown": "Shut Windows down while the PC runs on the UPS's battery",
}
EXPIRES_MINUTES = 30
CARRY_OUT_WITHIN = timedelta(minutes=30)
# A shutdown or restart waits less for Hunter, and runs only soon after his confirm
POWER_EXPIRES_MINUTES = 10
POWER_WITHIN = timedelta(minutes=5)
# Longer than the agent's slowest action (two powercfg runs of up to 20 seconds, after waiting
# up to 5 seconds for another action to end). A call that still times out waits for the next
# round: every action sets a state, so doing it twice does no harm
TIMEOUT = httpx.Timeout(60, connect=5)
# A shutdown's answer that never comes is given up sooner: the check outside the PC must still hear
# of it within the agent's shortest notice, 60 seconds. The agent needs 25 at most (5 for another
# action to end, 20 for shutdown.exe)
SHUTDOWN_TIMEOUT = httpx.Timeout(40, connect=5)
# /health answers at once: a status check never ties up the API waiting on a stalled host
HEALTH_TIMEOUT = httpx.Timeout(5, connect=3)
# No connection to the agent, so the call never reached it
NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.UnsupportedProtocol)
# The agent's answers that mean "try again later", not "refused"
RETRY_STATUSES = frozenset({429, 503})
# The agent ran it, or refused this action or value: the only answers that count for or
# against machine.control's level (422 its settings refused it, 502 it failed)
REFUSED_STATUSES = frozenset({422, 502})
# The agent may have started it and can't say how it went: not run again, not counted
UNSURE_STATUSES = frozenset({409, 500})


# The event that says what became of a request's fan step (src/machine/fan_check.py reads it)
FAN_STEP = "machine.fan_step"


class AgentError(Exception):
    """The agent could not be reached, or did not answer in time."""


class AgentSilent(AgentError):
    """The call may have reached the agent, but its answer didn't come: it may have been done."""


class AgentRefused(Exception):
    """The agent answered with a refusal or a failure: the request failed."""


class AgentUnsure(AgentRefused):
    """The agent had started this approval and restarted before it could tell how it went
    (its 409): it won't run it again, and nobody knows whether it happened."""


class AgentNotAdded(AgentUnsure):
    """A shutdown or restart the agent didn't add, because Windows already had one on its way
    (its 409 with not_added): known not done, not counted, and not sent again."""


def configured() -> bool:
    return bool(get_settings().apex_morpheus_key)


async def call(method: str, path: str, body: dict | None = None,
               transport: httpx.AsyncBaseTransport | None = None,
               timeout: httpx.Timeout = TIMEOUT) -> dict:
    """One call to the agent, with the key. Raises AgentError or AgentRefused."""
    settings = get_settings()
    if not settings.apex_morpheus_key:
        raise AgentError("APEX_MORPHEUS_KEY is not set, so APEX does not call Morpheus")
    if not agent_host_is_local(urlsplit(settings.morpheus_url).hostname):
        # The settings only check that the host can be this PC; WSL's gateway can move, so
        # whether it is this PC now is checked here: the key never goes elsewhere
        raise AgentError(f"MORPHEUS_URL ({settings.morpheus_url}) is no longer this PC's "
                         "loopback or the Windows host on WSL's network, so APEX didn't call it")
    try:
        async with httpx.AsyncClient(base_url=settings.morpheus_url, timeout=timeout,
                                     transport=transport, follow_redirects=False,
                                     # Straight to the agent: an HTTP(S)_PROXY in APEX's
                                     # environment would otherwise get the key
                                     trust_env=False) as client:
            res = await client.request(method, path, json=body,
                                       headers={"X-Morpheus-Key": settings.apex_morpheus_key})
    except httpx.HTTPError as e:
        raise (AgentError if isinstance(e, NOT_SENT) else AgentSilent)(
            f"Morpheus did not answer at {settings.morpheus_url} ({type(e).__name__})") from None
    try:
        data = res.json()
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    why = str(data.get("refused") or data.get("failed") or f"status {res.status_code}")[:300]
    status_code = res.status_code
    if 200 <= status_code < 300:
        return data
    if status_code < 400:
        # Redirects aren't followed (the key would go along): not the agent's answer
        raise AgentError(f"Morpheus didn't take the call (status {status_code})")
    if status_code in RETRY_STATUSES:
        # Busy with another action, or not ready: not this action's failure, so try again
        raise AgentError(f"Morpheus is busy: {why}")
    if status_code in UNSURE_STATUSES:
        if status_code == 409 and data.get("not_added") is True:
            raise AgentNotAdded(why)
        raise AgentUnsure(f"Morpheus: {why}")
    if status_code in REFUSED_STATUSES:
        raise AgentRefused(f"Morpheus: {why}")
    # 401 (key), 403 (address), 404, 400…: the call itself wasn't taken, which says nothing
    # about the action, so it isn't counted: it waits, and is given up after CARRY_OUT_WITHIN
    raise AgentError(f"Morpheus didn't take the call (status {status_code}): {why}")


async def status(transport: httpx.AsyncBaseTransport | None = None) -> dict[str, Any]:
    """Whether the agent answers, and what it may do with which values."""
    if not configured():
        return {"configured": False, "reachable": False, "version": None, "choices": None,
                "error": "APEX_MORPHEUS_KEY is not set"}
    try:
        data = await call("GET", "/health", transport=transport, timeout=HEALTH_TIMEOUT)
        if data.get("ok") is not True:
            # Something answers there, but not as Morpheus does
            raise AgentError(f"what answers at {get_settings().morpheus_url} isn't Morpheus")
    except (AgentError, AgentRefused) as e:
        return {"configured": True, "reachable": False, "version": None, "choices": None,
                "error": str(e)}
    return {"configured": True, "reachable": True, "version": data.get("version"),
            "choices": data.get("choices"), "error": None}


def value_problem(choices: Any, action: str, value: Any) -> str | None:
    """Why the agent would refuse this value, by the choices its /health lists; None when it
    would take it, or when it lists nothing for the action (an older agent: it still checks)."""
    allowed = choices.get(action) if isinstance(choices, dict) else None
    if isinstance(choices, dict) and action in choices and allowed is None:
        # Listed with no choices (ups_status): it takes no value at all
        if value is not None:
            return f"{action} takes no value"
    elif isinstance(allowed, list):
        if value not in allowed:
            return f"{action} must be one of: {', '.join(map(str, allowed)) or 'none set'}"
    elif isinstance(allowed, dict) and action == "display_timeout":
        low, high = allowed.get("min", 0), allowed.get("max")
        # bool is an int to Python, but true/false are no minutes (the agent refuses them too)
        if not isinstance(value, int) or isinstance(value, bool) or value < low \
                or (isinstance(high, int) and value > high):
            return f"display_timeout must be {low} to {high} minutes"
    return None


def describe(action: str, value: Any) -> str:
    what = ACTIONS.get(action) or POWER_ACTIONS[action]
    return f"{what}: {value}" if value is not None else what


def power_problem(choices: Any, action: str) -> str | None:
    """Why the agent would refuse a shutdown or restart: it lists the action in its /health
    choices only once its settings turn it on. None when it would take it."""
    if isinstance(choices, dict) and action in choices:
        return None
    return (f"the Windows agent doesn't allow {action} yet: set allow_{action} to true in its "
            "morpheus.json and restart the ApexMorpheus service")


async def request(db: AsyncSession, action: str, value: Any, *, requested_by: str,
                  why: str = "", scheduled: bool = False, automatic: bool = True,
                  transport: httpx.AsyncBaseTransport | None = None) -> ApprovalRequest:
    """Files the request at its type's level and, if that makes it approved at once (L4),
    carries it out. Raises ValueError for an action that is not on the list."""
    from src import approvals
    if action not in ACTIONS:
        raise ValueError(f"not a Morpheus action: {action}")
    # A value the agent's settings don't allow would be refused, fail the request and drop
    # machine.control to L1, which stops every later one: refused here instead, before filing.
    # A scheduled change is filed even while the agent is down, and waits for it
    state = await status(transport=transport)
    if state["reachable"]:
        if problem := value_problem(state["choices"], action, value):
            raise approvals.Refused(422, problem)
    elif not scheduled:
        raise approvals.Refused(503, "Morpheus isn't answering, so APEX can't check that value "
                                     f"against its settings: {state['error']}")
    kind = SCHEDULED_KIND if scheduled else KIND
    text = describe(action, value)
    req = await approvals.create(
        db, kind=kind, title=f"Morpheus: {text}"[:200],
        description=(f"{text}. {why.strip()} " if why.strip() else f"{text}. ")
        + "APEX asks the Windows agent, which only does what its own settings allow.",
        requested_by=requested_by, proposed_action={"action": action, "value": value},
        expires_in_minutes=EXPIRES_MINUTES, automatic=automatic)
    if req.status == "approved":
        # Behind any approved request still waiting, never ahead of it (a mode halfway)
        await carry_out_approved(db, transport=transport)
        await db.refresh(req)
    return req


async def request_mode(db: AsyncSession, mode: Mode, *, requested_by: str, why: str = "",
                       scheduled: bool = False, automatic: bool = True,
                       transport: httpx.AsyncBaseTransport | None = None) -> ApprovalRequest:
    """Files one request for a machine mode, at its type's level, and carries it out at once
    if that makes it approved (L4). Its steps are listed in the request, so Hunter sees what he
    approves; they run in order when it is carried out. Checked against the agent's choices
    first, like one action (request), so a settings gap never fails the request and drops
    machine.mode to L1. The fan config and RGB profile join only when the agent's settings list
    them (modes.py); the request says which were left out."""
    from src import approvals
    state = await status(transport=transport)
    choices = state["choices"] if state["reachable"] else None
    steps = mode.steps(choices)
    left_out = mode.left_out(choices)
    if state["reachable"]:
        problems = [f"{s['value']} ({p})" for s in steps
                    if (p := value_problem(state["choices"], s["action"], s["value"]))]
        if problems:
            raise approvals.Refused(422, f"The Windows agent's settings don't allow the "
                                         f"{mode.label} mode: {'; '.join(problems)}. Add them to "
                                         f"its morpheus.json, or change the mode in "
                                         f"src/machine/modes.py.")
    elif not scheduled:
        raise approvals.Refused(503, "Morpheus isn't answering, so APEX can't check the mode "
                                     f"against its settings: {state['error']}")
    text = f"{mode.label} mode: " + ", then ".join(describe(s["action"], s["value"]) for s in steps)
    if left_out:
        why_out = ("isn't in the Windows agent's settings yet" if state["reachable"]
                   else "can't be checked while the agent isn't answering, and this request "
                        "won't add it later")
        text += (". Left out, since it " + why_out + ": "
                 + ", ".join(f"{EXTRA_WORDS[s['action']]} ({s['value']})" for s in left_out))
    req = await approvals.create(
        db, kind=SCHEDULED_KIND if scheduled else MODE_KIND,
        title=f"Morpheus: switch to {mode.label} mode"[:200],
        description=(f"{text}. {why.strip()} " if why.strip() else f"{text}. ")
        + "APEX asks the Windows agent, which only does what its own settings allow.",
        requested_by=requested_by, proposed_action={"mode": mode.name, "steps": steps},
        expires_in_minutes=EXPIRES_MINUTES, automatic=automatic)
    if req.status == "approved":
        # Behind any approved request still waiting, never ahead of it
        await carry_out_approved(db, transport=transport)
        await db.refresh(req)
    return req


async def request_power(db: AsyncSession, kind: str, *, requested_by: str, why: str = "",
                        transport: httpx.AsyncBaseTransport | None = None) -> ApprovalRequest:
    """Files a shutdown or restart (machine.shutdown or machine.reboot, L3): Hunter approves it,
    then confirms the code, and the next round of the morpheus-actions job carries it out. Only
    while the agent answers and its settings turn the action on, so it is never filed only to
    fail (a failure drops the type to L1, and it never moves up again)."""
    from src import approvals
    action = POWER[kind]
    state = await status(transport=transport)
    if not state["reachable"]:
        raise approvals.Refused(503, f"Morpheus isn't answering, so APEX can't check that it may "
                                     f"{action} the PC: {state['error']}")
    if problem := power_problem(state["choices"], action):
        raise approvals.Refused(422, problem[0].upper() + problem[1:] + ".")
    text = POWER_ACTIONS[action]
    req = await approvals.create(
        db, kind=kind, title=f"Morpheus: {text[0].lower()}{text[1:]}",
        description=(f"{text}. {why.strip()} " if why.strip() else f"{text}. ")
        + "After the confirm, APEX asks the Windows agent at its next round, normally within a "
          "minute (an older Morpheus request still waiting holds it back), and not at all after "
          f"{int(POWER_WITHIN.total_seconds() // 60)} minutes. Windows then gives the notice set "
          "in the agent's settings (up to 10 minutes) before it closes every program, unsaved "
          "work included. APEX and Austin go down with the PC.",
        requested_by=requested_by, proposed_action={"action": action},
        expires_in_minutes=POWER_EXPIRES_MINUTES)
    return req


def _steps(kind: str, proposed: dict) -> list[dict] | None:
    """What a request asks the agent for, in order, or None when it is not one of ours. A
    mode's steps must be the mode's own (its base steps, then any of its fan and light steps, as
    modes.Mode.allows says): one filed through the generic route with other steps does not run.
    A shutdown or restart runs only as its own type, asking for exactly its own action: never as
    a machine.control action, and never the other one."""
    if kind in POWER:
        return [{"action": POWER[kind], "value": None}] if proposed == {"action": POWER[kind]} \
            else None
    if "mode" in proposed:
        mode = MODES.get(proposed["mode"]) if isinstance(proposed["mode"], str) else None
        steps = proposed.get("steps")
        if mode is None or not mode.allows(steps):
            return None
        return [dict(s) for s in steps]
    action = proposed.get("action")
    if not isinstance(action, str) or action not in ACTIONS:
        return None
    return [{"action": action, "value": proposed.get("value")}]


async def last_mode(db: AsyncSession) -> dict[str, Any]:
    """The mode last switched to with success, and a mode request still waiting, if any. A
    single action asked for since (machine.control) can have changed part of it."""
    mode_requests = _mode_requests()
    done = (await db.scalars(mode_requests.where(ApprovalRequest.outcome == "ok")
                             .order_by(ApprovalRequest.outcome_at.desc()).limit(1))).first()
    # An L1 request is only a suggestion: APEX never carries it out, so it waits for nothing
    waiting = (await db.scalars(mode_requests.where(
        ApprovalRequest.level != "L1",
        (ApprovalRequest.status.in_(rules.OPEN))
        | ((ApprovalRequest.status == "approved") & ApprovalRequest.outcome.is_(None)))
        # The one the actions job runs next (oldest approval first), else the newest pending
        .order_by(ApprovalRequest.responded_at.asc().nulls_last(),
                  ApprovalRequest.created_at.desc()).limit(1))).first()

    return {"current": _brief(done, lambda r: r.outcome_at),
            "waiting": _brief(waiting, lambda r: r.created_at)}


def _mode_requests():
    """Requests for one of the four modes by name: a request filed through the generic route can
    hold anything under "mode" (a list, a number), and is never one of these."""
    return select(ApprovalRequest).where(
        ApprovalRequest.type.in_(KINDS),
        func.jsonb_typeof(ApprovalRequest.proposed_action["mode"]) == "string",
        ApprovalRequest.proposed_action["mode"].astext.in_(tuple(MODES)))


def _brief(req, at):
    if req is None:
        return None
    name = req.proposed_action.get("mode")
    return {"mode": name, "label": MODES[name].label if name in MODES else str(name),
            "key": rules.key(req.number), "status": req.status, "at": at(req)}


async def first_switch_away(db: AsyncSession, mode: str, since) -> dict[str, Any] | None:
    """The first switch done with success after since to a mode other than mode (as last_mode's
    current), or None. The Covert stop test (src/covert_drill.py) times its stop from it."""
    first = (await db.scalars(_mode_requests().where(
        ApprovalRequest.outcome == "ok", ApprovalRequest.outcome_at > since,
        ApprovalRequest.proposed_action["mode"].astext != mode)
        .order_by(ApprovalRequest.outcome_at.asc()).limit(1))).first()
    return _brief(first, lambda r: r.outcome_at)


@asynccontextmanager
async def _claimed(db: AsyncSession, request_id):
    """Whether this round may carry the request out: an advisory lock on a connection of its own,
    outside any transaction, so no row stays locked and no connection sits in a transaction
    while the agent works. A lost connection gives the lock up by itself."""
    key = {"key": f"morpheus:{request_id}"}
    # AsyncEngine.execution_options is a plain method that returns an engine copy (unlike
    # AsyncConnection's, a coroutine): every connection from it autocommits
    async with db.bind.execution_options(isolation_level="AUTOCOMMIT").connect() as conn:
        got = bool(await conn.scalar(text("SELECT pg_try_advisory_lock(hashtext(:key))"), key))
        try:
            yield got
        finally:
            if got:
                await conn.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), key)


def _open(request_id):
    return (select(ApprovalRequest)
            .where(ApprovalRequest.id == request_id, ApprovalRequest.type.in_(KINDS),
                   ApprovalRequest.status == "approved", ApprovalRequest.outcome.is_(None)))


async def _record(db: AsyncSession, request_id, outcome: str, counts: bool = True,
                  note: str | None = None) -> str | None:
    """Stores the outcome, the row held only for that: unless Hunter or anyone else gave it one
    meanwhile. An outcome that doesn't count comes with a note for Hunter, and so does a UPS
    read (what it found)."""
    from src import approvals
    req = (await db.execute(_open(request_id).with_for_update())).scalar_one_or_none()
    if req is None:
        await db.rollback()
        return None
    await approvals.record_outcome(db, req, outcome, "morpheus", counts=counts)
    if note:
        await approvals.tell_owner(note if counts else f"{note} {req.type} keeps its level.")
    return outcome


async def carry_out(db: AsyncSession, request_id, transport=None) -> str | None:
    """Carries out one approved request that has no outcome yet, claimed so no other round does
    it too. Returns its outcome, or None when it was not carried out now."""
    async with _claimed(db, request_id) as got:
        if not got:
            return None
        return await _carry_out(db, request_id, transport)


async def _carry_out(db: AsyncSession, request_id, transport) -> str | None:
    from src import approvals
    req = (await db.execute(_open(request_id))).scalar_one_or_none()
    await db.commit()  # nothing held while the agent works
    if req is None or req.level == "L1":
        return None
    # Filed through /api/approvals, a request's action can be anything: only one of ours runs
    proposed = req.proposed_action if isinstance(req.proposed_action, dict) else {}
    steps = _steps(req.type, proposed)
    within = POWER_WITHIN if req.type in POWER else CARRY_OUT_WITHIN

    def late() -> bool:
        return req.responded_at is not None and approvals.now() - req.responded_at > within

    name = rules.key(req.number)

    async def give_up() -> str | None:
        # An earlier try may have reached the agent and only its answer been lost, so this
        # can't say the action didn't happen
        minutes = int(within.total_seconds() // 60)
        logger.warning("%s given up: no answer from Morpheus within %s minutes", name, minutes)
        if req.type in POWER:
            # Most often the agent was down the whole time and nothing was sent; APEX keeps no
            # record across rounds of whether a call went out, so it says how to tell
            return await _record(db, request_id, "failed", counts=False, note=(
                f"{name} ({req.title}) was dropped: APEX couldn't get it done within {minutes} "
                "minutes of the confirm, so it won't be tried again. If Morpheus was down the "
                "whole time, it was never sent. Only a call that went out and got no answer could "
                "have scheduled it: Morpheus's actions log says. File it again if you still want "
                "it."))
        return await _record(db, request_id, "failed", counts=False, note=(
            f"{name} ({req.title}): APEX couldn't confirm it within {minutes} minutes of the OK "
            "(Morpheus didn't answer, or didn't take the call: APEX's log says which), so it "
            "won't be tried again. It may or may not have happened: check the PC before filing "
            "it again."))
    # Only a try the agent answered counts for or against the type's level: a request never
    # tried, or one whose result nobody knows, records "failed" without dropping it, so one of
    # them can't stop every later action or mode
    if steps is None:
        logger.warning("%s not carried out: not a Morpheus action or mode", name)
        return await _record(db, request_id, "failed", counts=False,
                             note=f"{name} ({req.title}) was not carried out: it isn't a "
                                  "Morpheus action or one of the machine modes as they stand.")
    if late():
        return await give_up()
    # Filed through /api/approvals, it skipped request()'s check of the value: a value the agent
    # would refuse is never sent, and isn't counted (nothing was tried)
    state = await status(transport=transport)
    if not state["reachable"]:
        # Nothing confirmed as Morpheus answers there: the action isn't sent (with the key) to
        # whatever does. It waits, and is given up uncounted after CARRY_OUT_WITHIN
        logger.warning("%s waits: %s", name, state["error"])
        return None
    skipped = []
    if "mode" in proposed:
        # A mode's fans and lights run only while the agent lists them by name, as when it was
        # filed. One taken out of its settings since is left out, as filing would leave it out,
        # and the rest of the mode still runs (Hunter is told)
        skipped = [s for s in steps
                   if s["action"] in EXTRA_ACTIONS and not is_set_up(state["choices"], s)]
        steps = [s for s in steps if s not in skipped]
    problems = [p for s in steps if (p := power_problem(state["choices"], s["action"])
                                     if s["action"] in POWER_ACTIONS
                                     else value_problem(state["choices"], s["action"], s["value"]))]
    if problems:
        logger.warning("%s not carried out: %s", name, "; ".join(problems))
        return await _record(db, request_id, "failed", counts=False,
                             note=f"{name} ({req.title}) was not carried out: "
                                  f"{'; '.join(problems)}.")
    note = None
    done = []  # the steps the agent did in this round

    async def fans_say(step: dict, known: bool, **more) -> None:
        """What became of the fan step, and when, for the fan curve check: a request's outcome alone
        can't say how far it got. Done or left out, and not written down: the next round does it all
        again, as when the agent is busy (it answers a step it already did from its own record)."""
        if step["action"] != "fan_config":
            return
        saved = await emit(FAN_STEP, "morpheus", module="sentinel", target=name, payload={
            "request": str(request_id), "profile": step["value"], "done": known, **more})
        if saved is None and (known or more):
            raise AgentError("what became of the fan step couldn't be saved")
    try:
        # A mode's steps in order. Each sets a state, so when the agent is busy halfway the
        # next round does them all again (the agent answers a step it already did from its own
        # record); a refusal stops the rest, and the steps before it stay: Hunter is told which
        # (the agent can't say what was set before, so nothing is undone)
        for step in skipped:
            await fans_say(step, False, skipped=True)
        for step in steps:
            if step["action"] in POWER_ACTIONS and late():
                # The check above was before /health: a shutdown is never sent past its window.
                # Not sent in this round, so not "may or may not have happened"
                minutes = int(within.total_seconds() // 60)
                logger.warning("%s not sent: its %s minutes ran out", name, minutes)
                return await _record(db, request_id, "failed", counts=False, note=(
                    f"{name} ({req.title}) wasn't sent: the {minutes} minutes after the confirm "
                    "ran out just before APEX called Morpheus, so it won't be tried again. "
                    "(Only if an earlier call got no answer could it have run: Morpheus's actions "
                    "log says.) File it again if you still want it."))
            try:
                answer = await call("POST", "/actions", {"action": step["action"],
                                                         "value": step["value"], "request": name},
                                    transport=transport,
                                    timeout=SHUTDOWN_TIMEOUT if step["action"] == "shutdown" else TIMEOUT)
            except (AgentError, AgentUnsure):
                await fans_say(step, False)
                raise
            await fans_say(step, answer.get("done") is True)
            if answer.get("done") is not True:
                # A 2xx that doesn't say done isn't the agent's answer: nobody knows what happened
                raise AgentUnsure(f"the answer at {get_settings().morpheus_url} didn't say it "
                                  "was done")
            if step["action"] == "ups_status":
                note = f"{name}: {ups_summary(answer.get('ups'))}"
            if step["action"] in POWER_ACTIONS:
                note = f"{name}: " + power_summary(step["action"], answer.get("in_seconds"),
                                                   repeated=answer.get("repeated") is True)
            if step["action"] == "shutdown":
                # So the check outside the PC doesn't take it for a failure
                await outside_check.announce_shutdown(answer.get("in_seconds"))
            done.append(step)
        outcome = "ok"
        if skipped:
            note = (f"{name} ({req.title}) ran without "
                    + ", ".join(f"{EXTRA_WORDS[s['action']]} ({s['value']})" for s in skipped)
                    + ": no longer in the Windows agent's settings.")
    except AgentError as e:
        # Not the action's failure: it waits for the next round, until it is too late
        logger.warning("%s waits: %s", name, e)
        if req.type == SHUTDOWN_KIND and isinstance(e, AgentSilent):
            # It may be on its way, and the PC may be off before the next round asks again
            await outside_check.announce_shutdown()
        return None
    except AgentNotAdded as e:
        logger.warning("%s not added: %s", name, e)
        return await _record(db, request_id, "failed", counts=False, note=(
            f"{name} ({req.title}) wasn't done: {e}. It isn't counted against the type, and "
            "APEX won't send it again. File it again if you still want it once that one is done "
            "or cancelled."))
    except AgentUnsure as e:
        logger.warning("%s: %s", name, e)
        if req.type == SHUTDOWN_KIND:
            # It may be on its way. If the PC stays up, the next signal after the notice says so
            await outside_check.announce_shutdown()
        return await _record(db, request_id, "failed", counts=False, note=(
            f"{name} ({req.title}): Morpheus couldn't say that it was done ({e}), so it may or "
            "may not have happened, and it won't be tried again. Check the PC, and file it "
            "again if it didn't happen."))
    except AgentRefused as e:
        logger.warning("%s failed: %s", name, e)
        outcome = "failed"
        if done:
            # Part of a mode is set: say what, so the PC's state is no surprise
            note = (f"{name} ({req.title}) stopped halfway. Done: "
                    + ", ".join(describe(s["action"], s["value"]) for s in done)
                    + f". Not done: the rest, after {e}. Asking for the mode again does every "
                    "step again.")
        else:
            # Nothing was set: the agent's reason is all Hunter needs (the page has no other)
            note = f"{name} ({req.title}) failed. {str(e).rstrip('.')}."
        if skipped:
            note += (" Left out before it started, no longer in the Windows agent's settings: "
                     + ", ".join(f"{EXTRA_WORDS[s['action']]} ({s['value']})" for s in skipped)
                     + ".")
    return await _record(db, request_id, outcome, note=note)


def power_summary(action: str, seconds: Any, repeated: bool = False) -> str:
    """What Hunter is told once the agent has scheduled a shutdown or restart. repeated: the
    agent's answer from its record (APEX missed the first one), so part of the notice may have
    passed already, and no countdown is given. The notice starts when Windows schedules it, a
    few seconds before Hunter reads this, so the time is given from then, not from now."""
    counted = isinstance(seconds, int) and not isinstance(seconds, bool) and not repeated
    when = (f"{seconds} seconds after Windows scheduled it, just before this message" if counted
            else "once the notice that began when the agent scheduled it ends" if repeated
            else "after the notice in the agent's settings")
    if action == "reboot":
        return (f"the PC restarts {when}. APEX and Austin are back once WSL and their services "
                "start again. shutdown /a at the PC cancels it during the notice.")
    return (f"the PC shuts down {when}. APEX and Austin go down with it. shutdown /a at the PC "
            "cancels it during the notice.")


def ups_summary(ups: Any) -> str:
    """The UPS's state from the agent's answer to ups_status, in a line for Hunter."""
    if not isinstance(ups, dict):
        return "the agent sees no UPS (Windows reports no battery)"
    on_battery = ups.get("on_battery")
    parts = ["on battery" if on_battery else "on mains power" if on_battery is False
             else "power source unknown"]
    if isinstance(ups.get("charge_pct"), (int, float)):
        parts.append(f"{ups['charge_pct']:.0f}% charged")
    if isinstance(ups.get("runtime_min"), (int, float)):
        parts.append(f"about {ups['runtime_min']:.0f} minutes of runtime")
    return "UPS " + ", ".join(parts) + "."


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
    """Every approved Morpheus request without an outcome, oldest approval first: what the
    morpheus-actions job runs. One that has to wait (the agent busy or down, or another round
    on it) stops the round, so no later request overtakes it: a mode switched halfway is never
    mixed with one approved after it."""
    ids = (await db.scalars(
        select(ApprovalRequest.id).where(ApprovalRequest.type.in_(KINDS),
                                         ApprovalRequest.status == "approved",
                                         ApprovalRequest.outcome.is_(None),
                                         ApprovalRequest.level != "L1")
        .order_by(ApprovalRequest.responded_at))).all()
    await db.commit()
    counts = {"ok": 0, "failed": 0, "waiting": 0}
    for done, request_id in enumerate(ids):
        outcome = await carry_out(db, request_id, transport=transport)
        if outcome is None:
            counts["waiting"] += len(ids) - done
            break
        counts[outcome] += 1
    return counts


if __name__ == "__main__":
    main()
