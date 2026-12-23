"""The UPS watch, the power event log and the UPS-safe shutdown flow (Morpheus, Stage 3).

The ups-watch job reads the UPS every 15 seconds (src/machine/ups.py, UPS_SOURCE) and logs what
changes in power_events: the signal found or lost, mains lost or back, a low battery, and every
part of the flow. When mains goes:

1. Austin tells Hunter at once, with the UPS's charge and runtime and the time APEX will shut down:
   the cancel window, UPS_CANCEL_MINUTES. /ups cancel (or the Machine page) stops it for this
   outage; mains coming back stops it too.
2. At the window's end, still on battery, APEX files a machine.ups_shutdown approval request. It
   is the master plan's one automatic shutdown (L4, Hunter, Dec 21): approved at once. While APEX
   is paused, or after a failure dropped the type, it waits for /approve like any other request.
3. Once approved, the flow runs its steps in order (power_rules.STEPS): pause APEX and the GPU
   queue, save each project's markdown documents (Scribe), stop the APEX containers
   (UPS_STOP_PROJECTS, never APEX's own Postgres), and ask the Windows agent to shut Windows down.
   A step that fails is logged and the next one still runs: the shutdown matters most.
4. When APEX runs again after the shutdown, it starts the containers it stopped and tells Hunter.
   APEX stays paused until /resume, so he can check the PC first.

A battery at UPS_CRITICAL_CHARGE_PCT or UPS_CRITICAL_RUNTIME_MIN (or one the UPS says is low)
starts the flow at once, cancelled or not: the PC is about to lose power either way, and a safe
shutdown beats a hard one. UPS_SHUTDOWN=false (the default until the drill has passed) logs and
tells, and never shuts down.

The Windows agent shuts down only while it sees the UPS on battery itself (its ups_shutdown
action), so neither a wrong reading here nor its key alone can turn the PC off on mains.

    .venv/bin/python -m src.machine.power status
    .venv/bin/python -m src.machine.power drill            # a simulated power loss, steps dry
    .venv/bin/python -m src.machine.power drill --real --confirm "shut down"   # real steps

drill --real runs the real steps, and the agent shuts Windows down only if the UPS really is on
battery: with the UPS on mains the drill ends at the agent's refusal, which proves the steps before
it and the agent's own check (APEX then starts the containers again and stays paused). The full
test is the UPS unplugged from the wall, with UPS_SHUTDOWN=true and a short UPS_CANCEL_MINUTES.
"""
import argparse
import asyncio
import json
import logging
import os
import sys
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from src import approval_rules as rules
from src.config import get_settings
from src.db.models import ApprovalRequest, PowerEvent, PowerState
from src.machine.power_rules import STEP_NAMES, STEPS, UPS_SOURCES
from src.machine.ups import UpsReading, UpsUnreadable

logger = logging.getLogger(__name__)

KIND = "machine.ups_shutdown"
LOCK_KEY = "ups-watch"
EXPIRES_MINUTES = 30
# No reading for this long counts as the signal lost (the job reads every 15 seconds; Morpheus's
# readings come once a minute and stay fresh for ups.FRESH_FOR)
LOST_AFTER = timedelta(minutes=2)
# Each step's limit. The whole flow stays well inside the job's timeout
SAVE_SECONDS = 120
DOCKER_SECONDS = 90
STOP_GRACE_SECONDS = 30  # what docker stop gives each container before it kills it
GPU_HOLD_MINUTES = 180
# The agent's shutdown waits 60 seconds by default (up to 600): APEX still running this long after
# Windows took it means the PC didn't go down
STILL_UP_AFTER = timedelta(minutes=12)
# A request filed but never noted (APEX stopped between the two): filed again after this
UNNOTED_AFTER = timedelta(minutes=2)
STOPPED_FILE = "stopped.json"
EVENTS_SHOWN = 50
DOCKER = "docker"
COMPOSE_PROJECT = "com.docker.compose.project"


def booted_at(stat_file: str = "/proc/stat") -> datetime | None:
    """When this machine (WSL's VM) last booted, from the kernel's btime. An APEX restart alone
    leaves it as it was. WSL can restart without Windows (wsl --shutdown), so a boot after the
    flow is only half the proof: see _rebooted_since."""
    try:
        with open(stat_file) as f:
            for line in f:
                if line.startswith("btime "):
                    return datetime.fromtimestamp(int(line.split()[1]), timezone.utc)
    except (OSError, ValueError, IndexError):
        pass
    return None


async def windows_booted_at() -> datetime | None:
    """When Windows itself last booted, from the Morpheus agent's /health (Windows' uptime, so
    neither WSL nor the agent restarting changes it). None: no answer, or an agent from before
    1.1.0 that doesn't say."""
    from src.machine import morpheus
    try:
        health = await morpheus.call("GET", "/health", timeout=httpx.Timeout(5.0))
        boot = datetime.fromisoformat(str(health["booted_at"]))
    except (morpheus.AgentError, morpheus.AgentRefused, KeyError, TypeError, ValueError):
        return None
    return boot if boot.tzinfo else None


async def _rebooted_since(moment: datetime | None) -> bool | None:
    """Whether Windows booted after the moment. True only when both WSL's kernel and Windows
    booted after it; False when either shows it didn't (nothing restarted, or WSL or the agent
    restarting alone); None when that can't be told yet (WSL's boot time unreadable, or the
    agent not answering), so nothing is decided until it can. A shutdown still pending is never
    taken for one that happened."""
    if moment is None:
        return False
    boot = booted_at()
    if boot is None:
        return None
    if boot <= moment:
        return False  # WSL didn't restart, so Windows didn't either
    windows = await windows_booted_at()
    if windows is None:
        return None
    return windows > moment


class StepFailed(Exception):
    """One step of the flow did not work. The message is for the log and for Hunter."""


@dataclass
class ShutdownAnswer:
    """How the last step went. counts: whether it says anything about machine.ups_shutdown's
    record (a refusal does; an agent that can't be reached, or power back, doesn't)."""
    ok: bool
    detail: str
    counts: bool = True


def now() -> datetime:
    return datetime.now(timezone.utc)


def clock(moment: datetime) -> str:
    local = moment.astimezone(ZoneInfo(get_settings().apex_timezone))
    return f"{local:%I:%M %p}".lstrip("0")


def _minutes(since: datetime, until: datetime) -> str:
    minutes = max(0, round((until - since).total_seconds() / 60))
    return "under a minute" if minutes == 0 else f"{minutes} minute" + ("s" if minutes != 1 else "")


# ── The log and the state ─────────────────────────────────────────

def log_event(db: AsyncSession, kind: str, source: str, detail: str | None = None,
              reading: UpsReading | None = None, drill: bool = False) -> None:
    """Adds one entry to the power event log; the caller commits."""
    db.add(PowerEvent(kind=kind, source=source, detail=detail[:1000] if detail else None,
                      on_battery=reading.on_battery if reading else None,
                      charge_pct=reading.charge_pct if reading else None,
                      runtime_min=reading.runtime_min if reading else None, drill=drill))


async def state(db: AsyncSession, lock: bool = False) -> PowerState:
    """The one state row, made on first use, read afresh: /ups cancel changes it from the API."""
    await db.execute(insert(PowerState).values(id=1).on_conflict_do_nothing(index_elements=["id"]))
    query = select(PowerState).where(PowerState.id == 1).execution_options(populate_existing=True)
    return (await db.execute(query.with_for_update() if lock else query)).scalar_one()


def _end_outage(st: PowerState) -> None:
    st.outage_started_at = st.due_at = st.cancelled_by = st.cancelled_at = None
    st.low_told = False
    st.request_id = st.stage = st.stage_at = None


async def recent_events(db: AsyncSession, limit: int = EVENTS_SHOWN) -> list[PowerEvent]:
    return list(await db.scalars(select(PowerEvent).order_by(PowerEvent.at.desc(),
                                                             PowerEvent.id.desc()).limit(limit)))


# ── The steps of the flow ─────────────────────────────────────────

def stopped_file() -> Path:
    return Path(os.path.expanduser(get_settings().ups_state_dir)) / STOPPED_FILE


def read_stopped() -> list[str]:
    """The containers the flow stopped and hasn't started again, from its note."""
    try:
        names = json.loads(stopped_file().read_text(encoding="utf-8")).get("containers")
    except (OSError, ValueError, AttributeError):
        return []
    return [n for n in names if isinstance(n, str)] if isinstance(names, list) else []


def _write_stopped(names: list[str]) -> None:
    path = stopped_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(".tmp")
    part.write_text(json.dumps({"containers": names, "at": now().isoformat()}), encoding="utf-8")
    os.replace(part, path)


async def _release_gpu(db: AsyncSession) -> None:
    """Ends the flow's GPU hold, once nothing else of the round is left unsaved. Commits."""
    from sqlalchemy import delete

    from src import gpu_broker
    from src.db.models import GpuPresence
    await db.execute(delete(GpuPresence).where(GpuPresence.source == "ups"))
    await db.commit()
    gpu_broker.get_broker().forget_hold()  # after the commit: the next job reads it afresh


async def _docker(*args: str):
    from src.forge_worker.runner import run_command
    return await run_command([DOCKER, *args], cwd="/", timeout=DOCKER_SECONDS)


class Steps:
    """What each step does. dry: say what it would do, and change nothing (the drill)."""

    def __init__(self, dry: bool = False):
        self.dry = dry

    async def pause(self, db: AsyncSession) -> str:
        if self.dry:
            return "would pause APEX (/pause) and hold all GPU work"
        from src import approvals, gpu_broker
        from src.db.models import GpuPresence
        await approvals.set_paused(db, True, "ups", "UPS power loss: safe shutdown")
        values = {"level": gpu_broker.GAMING, "reason": "UPS power loss: safe shutdown",
                  "until": gpu_broker.hold_until(GPU_HOLD_MINUTES), "set_by": "ups",
                  "set_at": now()}
        await db.execute(insert(GpuPresence).values(source="ups", **values)
                         .on_conflict_do_update(index_elements=["source"], set_=values))
        await db.commit()
        gpu_broker.get_broker().forget_hold()
        return "APEX paused, all GPU work held"

    async def save(self, db: AsyncSession) -> str:
        if self.dry:
            return "would save each project's markdown documents (Scribe)"
        from src.scribe.sync import sync_all
        try:
            await asyncio.wait_for(sync_all(), SAVE_SECONDS)
        except TimeoutError:
            raise StepFailed(f"Scribe did not finish within {SAVE_SECONDS} seconds") from None
        except Exception as e:
            raise StepFailed(f"Scribe: {str(e)[:200] or type(e).__name__}") from None
        return "each project's documents saved"

    async def running_containers(self) -> list[str]:
        projects = get_settings().ups_stop_project_list
        if not projects:
            return []
        # One listing of every compose container with its project, picked here: Docker ANDs
        # label filters, so one filter per project would match nothing. The stop step stays at
        # two docker calls whatever the list, inside the job's time
        wanted = set(projects)
        result = await _docker("ps", "--filter", f"label={COMPOSE_PROJECT}",
                               "--format", f'{{{{.Label "{COMPOSE_PROJECT}"}}}}\t{{{{.Names}}}}')
        if not result.ok:
            raise StepFailed(f"docker ps: {result.message()[:200]}")
        names = []
        for line in result.out.splitlines():
            project, _, name = line.partition("\t")
            if project.strip() in wanted and name.strip():
                names.append(name.strip())
        return list(dict.fromkeys(names))

    async def stop(self, db: AsyncSession) -> str:
        projects = ", ".join(get_settings().ups_stop_project_list) or "none set"
        if self.dry:
            return f"would stop the containers of {projects}"
        names = await self.running_containers()
        if not names:
            return f"no containers of {projects} were running"
        # Noted first, so they come back after the restart even if APEX stops halfway through:
        # their restart policy (unless-stopped) keeps a stopped container down otherwise
        try:
            _write_stopped(list(dict.fromkeys(read_stopped() + names)))
        except OSError as e:
            raise StepFailed(f"couldn't note the containers before stopping them "
                             f"({type(e).__name__}), so none was stopped") from None
        result = await _docker("stop", "-t", str(STOP_GRACE_SECONDS), *names)
        if not result.ok:
            raise StepFailed(f"docker stop: {result.message()[:200]}")
        return f"stopped {len(names)} containers: {', '.join(names)}"

    async def shutdown(self, db: AsyncSession, key: str) -> ShutdownAnswer:
        if self.dry:
            return ShutdownAnswer(True, "would ask the Windows agent to shut Windows down")
        from src.machine import morpheus
        if not morpheus.configured():
            return ShutdownAnswer(False, "the Windows agent isn't set up (APEX_MORPHEUS_KEY), so "
                                         "APEX can't shut Windows down", counts=False)
        try:
            answer = await morpheus.call("POST", "/actions", {"action": "ups_shutdown",
                                                              "value": None, "request": key})
        except morpheus.AgentUnsure as e:
            return ShutdownAnswer(False, f"the agent may or may not have started it: {e}",
                                  counts=False)
        except morpheus.AgentRefused as e:
            # The agent refuses while it sees mains itself: power came back at the last moment
            power_back = "not on the UPS's battery" in str(e)
            return ShutdownAnswer(False, str(e), counts=not power_back)
        except morpheus.AgentError as e:
            return ShutdownAnswer(False, str(e), counts=False)
        if answer.get("done") is not True:
            return ShutdownAnswer(False, "the agent's answer didn't say it was done", counts=False)
        seconds = answer.get("seconds")
        return ShutdownAnswer(True, "Windows shuts down"
                              + (f" in {seconds} seconds" if isinstance(seconds, int) else ""))

    async def start_stopped(self) -> list[str]:
        """Starts the containers the flow stopped. Raises StepFailed; the note stays then."""
        names = read_stopped()
        if not names or self.dry:
            return []
        result = await _docker("start", *names)
        if not result.ok:
            raise StepFailed(f"docker start: {result.message()[:200]}")
        stopped_file().unlink(missing_ok=True)
        return names


# ── One round of the watch ────────────────────────────────────────

@dataclass
class Round:
    """What a round needs: replaced in the tests and by the drill. cancel_minutes and shutdown:
    the drill's own, else the settings'."""
    read: Callable[[AsyncSession], Awaitable[UpsReading]]
    steps: Steps = field(default_factory=Steps)
    tell: Callable[[str], Awaitable[None]] | None = None
    drill: bool = False
    clock: Callable[[], datetime] = now
    cancel_minutes: int | None = None
    shutdown: bool | None = None

    @property
    def source(self) -> str:
        return "drill" if self.drill else get_settings().ups_source

    def shutdown_on(self) -> bool:
        return get_settings().ups_shutdown if self.shutdown is None else self.shutdown

    def window(self) -> timedelta:
        return timedelta(minutes=self.cancel_minutes or get_settings().ups_cancel_minutes)

    async def say(self, message: str) -> None:
        from src import approvals
        await (self.tell or approvals.tell_owner)(f"Drill: {message}" if self.drill else message)


_last_warning: str | None = None


def _warn_once(problem: str | None) -> None:
    """Logs why the UPS can't be read, once per reason: every 15 seconds would fill the log."""
    global _last_warning
    if problem != _last_warning:
        _last_warning = problem
        logger.warning("UPS not read: %s", problem)


def is_critical(reading: UpsReading) -> bool:
    settings = get_settings()
    return bool(reading.low_battery
                or (settings.ups_critical_charge_pct and reading.charge_pct is not None
                    and reading.charge_pct <= settings.ups_critical_charge_pct)
                or (settings.ups_critical_runtime_min and reading.runtime_min is not None
                    and reading.runtime_min <= settings.ups_critical_runtime_min))


@asynccontextmanager
async def claimed(db: AsyncSession):
    """Only one round at a time, across processes (the API's job and a drill): an advisory lock
    on a connection of its own, outside any transaction, given up when it closes."""
    key = {"key": LOCK_KEY}
    async with db.bind.execution_options(isolation_level="AUTOCOMMIT").connect() as conn:
        got = bool(await conn.scalar(text("SELECT pg_try_advisory_lock(hashtext(:key))"), key))
        try:
            yield got
        finally:
            if got:
                await conn.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), key)


async def watch_round(db: AsyncSession, run: Round) -> str:
    """Reads the UPS once and does what that calls for. Returns a word for the log."""
    try:
        reading, problem = await run.read(db), None
    except UpsUnreadable as e:
        await db.rollback()
        reading, problem = None, str(e)
    except Exception as e:  # a reader's bug must not stop the round, nor the flow under way
        logger.exception("The UPS could not be read")
        await db.rollback()
        reading, problem = None, f"the read failed ({type(e).__name__})"
    return await decide(db, run, reading, problem)


async def decide(db: AsyncSession, run: Round, reading: UpsReading | None,
                 problem: str | None = None) -> str:
    """What one reading (or none, with the problem) calls for."""
    moment, source = run.clock(), run.source
    st = await state(db, lock=True)
    messages: list[str] = []
    withdraw = None  # the flow's request, to withdraw once the round is saved
    release = False  # the flow's GPU hold, to end once the round is saved
    outcome = "watching"

    if st.stage == "running":
        # No round ends with the flow running: APEX stopped while it ran
        await db.commit()
        await _cut_off(db, run)
        return "cut off"

    if (st.stage == "done" and st.stage_at is not None
            and moment - st.stage_at >= STILL_UP_AFTER):
        done_at = st.stage_at
        await db.commit()  # the agent may be asked: no row lock held meanwhile
        if await _rebooted_since(done_at) is False:
            # Windows took the shutdown, but the PC hasn't booted since (WSL restarting alone
            # doesn't count) and is still up well past the delay (shutdown /a, or a shutdown
            # that never finished): not done after all
            await _still_up(db, run, done_at)
        st = await state(db, lock=True)
    was_on_battery = st.on_battery

    if reading is None:
        if st.signal and (st.read_at is None or moment - st.read_at >= LOST_AFTER):
            st.signal = False
            log_event(db, "signal_lost", source, problem, drill=run.drill)
            messages.append(f"APEX can't read the UPS any more ({problem}), so a power loss "
                            "would go unnoticed until it can."
                            + (" The shutdown countdown goes on." if st.due_at and st.stage is None
                               and not st.cancelled_at else ""))
        elif not st.signal:
            _warn_once(problem)
        outcome = "no signal"
    else:
        if not st.signal:
            log_event(db, "signal_found", source, f"reading the UPS through {source}", reading,
                      drill=run.drill)
            if st.read_at is not None:
                messages.append(f"APEX reads the UPS again: {reading.summary()}.")
        st.signal, st.source, st.drill = True, source, run.drill
        st.on_battery, st.charge_pct = reading.on_battery, reading.charge_pct
        st.runtime_min, st.low_battery = reading.runtime_min, reading.low_battery
        st.read_at = reading.read_at or moment

        if reading.on_battery and st.outage_started_at is None:
            st.outage_started_at = moment
            log_event(db, "on_battery", source, None, reading, drill=run.drill)
            if run.shutdown_on():
                st.due_at = moment + run.window()
                log_event(db, "shutdown_scheduled", source,
                          f"safe shutdown at {clock(st.due_at)} unless power comes back", reading,
                          drill=run.drill)
                messages.append(f"Power lost: the UPS is {reading.summary()}. APEX shuts the PC "
                                f"down safely at {clock(st.due_at)} unless power comes back "
                                "first. /ups cancel to stop it.")
            else:
                messages.append(f"Power lost: the UPS is {reading.summary()}. Automatic shutdown "
                                "is off (UPS_SHUTDOWN=false), so APEX only logs it.")
            outcome = "power lost"
        elif (reading.on_battery is False and st.outage_started_at is not None
                and st.stage == "done"):
            # Windows took the shutdown and may still carry it out (the agent doesn't call it
            # off): the outage, the hold and the stopped containers stay until the PC is back,
            # or until it is plainly still up (_still_up, after STILL_UP_AFTER)
            if was_on_battery:
                log_event(db, "on_mains", source,
                          f"after {_minutes(st.outage_started_at, moment)}", reading,
                          drill=run.drill)
                messages.append(f"Power back, but Windows was asked to shut down at "
                                f"{clock(st.stage_at)} and may still do it. If it hasn't by "
                                f"{clock(st.stage_at + STILL_UP_AFTER)}, APEX starts the "
                                "containers again.")
        elif reading.on_battery is False and st.outage_started_at is not None:
            lasted = _minutes(st.outage_started_at, moment)
            log_event(db, "on_mains", source, f"after {lasted}", reading, drill=run.drill)
            # After a flow that failed, its own message said what happened
            release = st.stage == "failed"
            if st.stage != "failed":
                countdown = (st.due_at is not None and st.stage != "cancelled"
                             and not st.cancelled_at)
                if st.stage == "filed":
                    withdraw = st.request_id
                if countdown:
                    log_event(db, "shutdown_cancelled", source, "power came back", reading,
                              drill=run.drill)
                messages.append(f"Power back after {lasted}."
                                + (" The shutdown is off." if countdown else ""))
            else:
                messages.append(f"Power back after {lasted}. APEX stays paused: /resume once "
                                "you've checked the PC.")
            _end_outage(st)
            outcome = "power back"

        if (reading.on_battery and st.outage_started_at is not None and not st.low_told
                and is_critical(reading)):
            st.low_told = True
            log_event(db, "battery_low", source, None, reading, drill=run.drill)
            # A flow that was turned down, or failed without Windows shutting down, is tried
            # again: the PC is about to lose power either way
            if run.shutdown_on() and st.stage in (None, "cancelled", "failed"):
                overridden = st.cancelled_at is not None or st.stage == "cancelled"
                st.stage = st.request_id = st.stage_at = None
                st.due_at = moment
                messages.append(f"Battery low: the UPS is {reading.summary()}. APEX shuts down "
                                "safely now" + (", though it was cancelled: the PC would lose "
                                                "power anyway." if overridden else "."))
            else:
                messages.append(f"Battery low: the UPS is {reading.summary()}.")

    if (run.shutdown_on() and st.stage is None and st.outage_started_at is not None
            and st.due_at is not None and moment >= st.due_at
            and (st.cancelled_at is None or st.low_told)
            and (reading is None or reading.on_battery is not False)):
        await db.commit()  # the round so far, before the request is filed
        if note := await _file(db, run, reading):
            messages.append(note)
        outcome = "filed"
    else:
        await db.commit()
    if withdraw is not None:
        await _withdraw(db, withdraw, "power came back")
    if release:
        await _release_gpu(db)
    for message in messages:
        await run.say(message)
    if (await state(db)).stage == "filed":
        await db.commit()
        outcome = await _follow_request(db, run) or outcome
    else:
        await db.commit()
    return outcome


async def _file(db: AsyncSession, run: Round, reading: UpsReading | None) -> str | None:
    """Files the machine.ups_shutdown request (a dry drill files none). Returns a line for
    Hunter when the request waits for him."""
    from src import approvals
    # Checked again under the lock, and the stage set before the request exists: a /ups cancel
    # since the round's commit wins, and one after this sees "filed" and stops the flow
    st = await state(db, lock=True)
    if (st.stage is not None or st.outage_started_at is None
            or (st.cancelled_at is not None and not st.low_told)):
        await db.rollback()
        return None
    started = st.outage_started_at
    st.stage, st.stage_at, st.request_id = "filed", run.clock(), None
    if run.drill and run.steps.dry:
        log_event(db, "shutdown_filed", run.source, "drill: no approval request filed", reading,
                  drill=True)
        await db.commit()
        return None
    await db.commit()
    projects = ", ".join(get_settings().ups_stop_project_list) or "none"
    req = await approvals.create(
        db, kind=KIND, title="Safe shutdown after a power loss",
        description=(f"Mains power went at {clock(started)} and is still out"
                     + (f": the UPS is {reading.summary()}" if reading else "") + ". APEX pauses, "
                     "saves each project's markdown documents, stops the containers of "
                     f"{projects} and asks the Windows agent to shut Windows down."),
        requested_by="ups", proposed_action={"steps": list(STEPS), "drill": run.drill},
        expires_in_minutes=EXPIRES_MINUTES,
        undo="Start the PC again: APEX starts the containers it stopped and stays paused until "
             "/resume.")
    name = rules.key(req.number)
    st = await state(db, lock=True)
    if st.stage != "filed":
        # Cancelled while it was being filed: it never runs
        await db.commit()
        await _drop(db, req, "cancelled before it ran")
        return None
    st.request_id = req.id
    log_event(db, "shutdown_filed", run.source, f"{name} at {req.level}: {req.status}", reading,
              drill=run.drill)
    await db.commit()
    if req.status == "pending" and req.level != "L1":
        return (f"{name} waits for your OK ({req.level}"
                + (", since APEX is paused" if await approvals.is_paused(db) else "")
                + f"): /approve {name} to shut down safely now.")
    return None


async def _drop(db: AsyncSession, req: ApprovalRequest, why: str) -> None:
    """A request the flow won't act on: withdrawn while it waits, or, approved already (L4),
    given an outcome that doesn't count, so it never runs and nothing waits on it."""
    from src import approvals
    locked = (await db.execute(select(ApprovalRequest).where(ApprovalRequest.id == req.id)
                               .with_for_update())).scalar_one_or_none()
    if locked is None or locked.outcome is not None:
        await db.rollback()
        return
    if locked.status in rules.OPEN:
        locked.response_note = why
        await approvals.cancel(db, locked, "ups")
    elif locked.status == "approved" and locked.level != "L1":
        locked.response_note = why
        await approvals.record_outcome(db, locked, "failed", "ups", counts=False)
    else:
        await db.rollback()


async def _withdraw(db: AsyncSession, request_id, why: str) -> None:
    """Withdraws the flow's request while it still waits for Hunter."""
    from src import approvals
    req = (await db.execute(select(ApprovalRequest).where(ApprovalRequest.id == request_id)
                            .with_for_update())).scalar_one_or_none()
    if req is None or req.status not in rules.OPEN:
        await db.rollback()
        return
    req.response_note = why
    await approvals.cancel(db, req, "ups")


async def _follow_request(db: AsyncSession, run: Round) -> str | None:
    """The request filed: runs the flow once it is approved, stops when it was turned down."""
    st = await state(db)
    request_id = st.request_id
    await db.commit()
    if run.drill and run.steps.dry:
        await run_flow(db, run, None)
        return "ran"
    if request_id is None:
        # Filed, but APEX stopped before the request was noted (rounds take turns, so no other
        # round is filing it now): filed again once a little time has passed
        st = await state(db, lock=True)
        if (st.stage == "filed" and st.request_id is None and st.stage_at is not None
                and run.clock() - st.stage_at >= UNNOTED_AFTER):
            st.stage = st.stage_at = None
            log_event(db, "shutdown_cancelled", run.source,
                      "the request wasn't noted before APEX stopped: filed again",
                      drill=run.drill)
        await db.commit()
        return "waiting"
    req = (await db.execute(select(ApprovalRequest).where(ApprovalRequest.id == request_id))
           ).scalar_one_or_none()
    await db.commit()
    if req is not None and req.status in rules.OPEN and req.level != "L1":
        return "waiting"
    if req is None or req.status != "approved" or req.level == "L1":
        name = rules.key(req.number) if req else "The request"
        why = (f"{name} is only a suggestion (L1): machine.ups_shutdown dropped after a failure, "
               "so APEX won't shut down. Shut the PC down yourself if the power stays out."
               if req is not None and req.level == "L1"
               else f"{name} was {req.status if req else 'removed'}, so APEX won't shut down for "
                    "this outage unless the battery gets low.")
        st = await state(db, lock=True)
        if st.stage != "filed":
            await db.rollback()
            return None
        st.stage, st.stage_at = "cancelled", run.clock()
        log_event(db, "shutdown_cancelled", run.source, why, drill=run.drill)
        await db.commit()
        await run.say(why)
        return "turned down"
    await run_flow(db, run, req)
    return "ran"


async def run_flow(db: AsyncSession, run: Round, req: ApprovalRequest | None) -> bool:
    """The safe-shutdown flow, step by step. Returns whether Windows was asked to shut down."""
    source = run.source
    st = await state(db, lock=True)
    if st.stage != "filed":
        await db.rollback()  # cancelled meanwhile
        return False
    if not run.shutdown_on():
        # Filed before UPS_SHUTDOWN was turned off (and APEX restarted): never run now
        st.stage, st.stage_at = "cancelled", run.clock()
        log_event(db, "shutdown_cancelled", source, "UPS_SHUTDOWN is false", drill=run.drill)
        await db.commit()
        if req is not None:
            await _drop(db, req, "UPS_SHUTDOWN is false")
        await run.say("A safe shutdown filed earlier didn't run: automatic shutdown is off now "
                      "(UPS_SHUTDOWN=false).")
        return False
    st.stage, st.stage_at = "running", run.clock()
    name = rules.key(req.number) if req is not None else "the drill"
    log_event(db, "shutdown_started", source, name, drill=run.drill)
    await db.commit()
    await run.say(f"Power still out: APEX shuts down safely now ({name}). It pauses, saves the "
                  "documents, stops the containers, then Windows shuts down.")
    failed: list[str] = []
    answer = ShutdownAnswer(False, "not reached")
    for step in STEPS:
        try:
            if step == "shutdown":
                answer = await run.steps.shutdown(db, name)
                if not answer.ok:
                    raise StepFailed(answer.detail)
                detail = answer.detail
            else:
                detail = await getattr(run.steps, step)(db)
        except StepFailed as e:
            await db.rollback()
            failed.append(f"{STEP_NAMES[step]}: {e}")
            log_event(db, "step_failed", source, f"{step}: {e}", drill=run.drill)
        except Exception as e:
            logger.exception("UPS shutdown step %s went wrong", step)
            await db.rollback()
            failed.append(f"{STEP_NAMES[step]}: {type(e).__name__}")
            log_event(db, "step_failed", source, f"{step}: {type(e).__name__}", drill=run.drill)
        else:
            log_event(db, "step_ok", source, f"{step}: {detail}", drill=run.drill)
        await db.commit()

    st = await state(db, lock=True)
    st.stage, st.stage_at = ("done" if answer.ok else "failed"), run.clock()
    log_event(db, "shutdown_done" if answer.ok else "shutdown_failed", source, answer.detail,
              drill=run.drill)
    await db.commit()
    if req is not None:
        await _record(db, req, answer)
    if answer.ok:
        others = f" Not done: {'; '.join(failed)}." if failed else ""
        await run.say(f"{answer.detail[:1].upper()}{answer.detail[1:]}.{others}"
                      + ("" if run.steps.dry else " When the PC is back, APEX starts the "
                                                  "containers again and stays paused until "
                                                  "/resume."))
        return True
    restarted = await _restart_after_failure(db, run)
    await run.say(f"The safe shutdown didn't finish: {'; '.join(failed)}. Windows was not shut "
                  "down" + (f", so APEX started the containers again ({restarted})" if restarted
                            else "") + ". APEX is paused: /resume once the power is sorted, or "
                  "shut the PC down yourself.")
    return False


async def _record(db: AsyncSession, req: ApprovalRequest, answer: ShutdownAnswer) -> None:
    from src import approvals
    locked = (await db.execute(select(ApprovalRequest).where(ApprovalRequest.id == req.id)
                               .with_for_update())).scalar_one_or_none()
    if locked is None or locked.outcome is not None or locked.status != "approved":
        await db.rollback()
        return
    await approvals.record_outcome(db, locked, "ok" if answer.ok else "failed", "ups",
                                   counts=answer.counts)


async def _restart_after_failure(db: AsyncSession, run: Round) -> str:
    """Windows won't shut down: the GPU hold ends and the stopped containers start again. APEX
    stays paused for Hunter to /resume."""
    if not run.steps.dry:
        await _release_gpu(db)
    try:
        names = await run.steps.start_stopped()
    except StepFailed as e:
        log_event(db, "step_failed", run.source, f"start containers: {e}", drill=run.drill)
        await db.commit()
        return ""
    if names:
        log_event(db, "containers_started", run.source, ", ".join(names), drill=run.drill)
        await db.commit()
    return ", ".join(names)


async def _cut_off(db: AsyncSession, run: Round) -> None:
    """The flow was running when APEX stopped (or the job hit its time limit), and APEX doesn't
    know whether Windows was asked to shut down."""
    from src import approvals
    st = await state(db, lock=True)
    st.stage, st.stage_at = "failed", run.clock()
    log_event(db, "shutdown_failed", run.source, "APEX stopped while the flow ran",
              drill=run.drill)
    request_id = st.request_id
    await db.commit()
    if request_id is not None:
        req = (await db.execute(select(ApprovalRequest).where(ApprovalRequest.id == request_id)
                                .with_for_update())).scalar_one_or_none()
        if req is not None and req.status == "approved" and req.outcome is None:
            await approvals.record_outcome(db, req, "failed", "ups", counts=False)
        else:
            await db.rollback()
    restarted = await _restart_after_failure(db, run)
    await run.say("The safe shutdown was cut off: APEX stopped while it ran, so it may not have "
                  "finished" + (f". The containers it stopped are running again ({restarted})"
                                if restarted else "") + ". APEX may be paused: /ups and /approvals "
                  "say where things stand.")


async def back_after_shutdown(db: AsyncSession, run: Round) -> str | None:
    """APEX runs again after a flow that asked Windows to shut down: the outage is closed (a new
    one starts a new countdown) and the containers the flow stopped are started again. Then any
    containers still noted as stopped between outages (a flow that failed to start them)."""
    global _start_failure_told
    from src import approvals
    # Asked before the row is locked: the agent may take a few seconds to answer
    seen = await state(db)
    seen_at = seen.stage_at
    rebooted = await _rebooted_since(seen_at) if seen.stage == "done" else False
    await db.commit()
    st = await state(db, lock=True)
    came_back = st.stage == "done" and st.stage_at == seen_at and rebooted is True
    when = st.stage_at
    if came_back:
        # The next reading starts afresh: still on battery is a new outage, with a new window
        _end_outage(st)
        st.on_battery, st.drill = None, False
    # During an outage only a flow that failed gives its containers back (one still to run, or
    # one Windows may still carry out, keeps them stopped)
    held = st.outage_started_at is not None and st.stage != "failed"
    await db.commit()
    if came_back:
        await _release_gpu(db)
    if held or not (came_back or read_stopped()):
        return None
    paused = await approvals.is_paused(db)
    await db.commit()
    try:
        names = await run.steps.start_stopped()
    except StepFailed as e:
        # Tried again every round, told once
        if _start_failure_told != str(e) or came_back:
            _start_failure_told = str(e)
            log_event(db, "step_failed", "apex", f"start containers: {e}")
            await db.commit()
            await run.say(("APEX is back after the UPS shutdown, but couldn't" if came_back
                           else "APEX couldn't") + f" start the containers it stopped: {e}. "
                          "Start them by hand (docker start), then /resume.")
        return "failed"
    _start_failure_told = None
    if names:
        log_event(db, "containers_started", "apex", ", ".join(names))
        await db.commit()
    if came_back:
        await run.say(f"APEX is back after the UPS shutdown at {clock(when)}."
                      + (f" Started again: {', '.join(names)}." if names else "")
                      + (" APEX stays paused: /resume once you've checked the PC." if paused
                         else ""))
    elif names:
        await run.say(f"The containers the UPS shutdown stopped are running again: "
                      f"{', '.join(names)}.")
    else:
        return None
    return "back"


_start_failure_told: str | None = None


async def _still_up(db: AsyncSession, run: Round, done_at: datetime | None = None) -> None:
    """Windows took the shutdown, but APEX is still running long after: the flow failed. The
    containers start again, the GPU hold ends, and a low battery can try once more. done_at: the
    flow this was checked for (a newer one is left alone)."""
    st = await state(db, lock=True)
    if st.stage != "done" or (done_at is not None and st.stage_at != done_at):
        await db.rollback()
        return
    from src import approvals
    when, request_id = st.stage_at, st.request_id
    st.stage, st.stage_at = "failed", run.clock()
    log_event(db, "shutdown_failed", run.source,
              f"Windows took the shutdown at {clock(when)} but APEX is still running",
              drill=run.drill)
    await db.commit()
    if request_id is not None:
        # Recorded as ok when Windows took it: corrected now, which counts against the level
        req = (await db.execute(select(ApprovalRequest).where(ApprovalRequest.id == request_id)
                                .with_for_update())).scalar_one_or_none()
        if req is not None and req.outcome == "ok":
            await approvals.record_outcome(db, req, "corrected", "ups")
        else:
            await db.rollback()
    restarted = await _restart_after_failure(db, run)
    await run.say(f"Windows was asked to shut down at {clock(when)}, but the PC is still running"
                  + (f", so APEX started the containers again ({restarted})" if restarted else "")
                  + ". APEX is paused: /resume once the power is sorted, or shut the PC down "
                    "yourself.")


# ── Hunter's cancel ───────────────────────────────────────────────

class CannotCancel(Exception):
    pass


async def cancel(db: AsyncSession, actor: str) -> PowerState:
    """Stops the shutdown for this outage. A battery that turns low still starts it."""
    st = await state(db, lock=True)
    problem = (
        "There is no power outage going on: nothing to cancel." if st.outage_started_at is None
        else "The safe shutdown is already under way: it can't be stopped from APEX now."
        if st.stage in ("running", "done")
        else "The shutdown is already off for this outage."
        if st.cancelled_at is not None or st.stage in ("cancelled", "failed")
        else "Automatic shutdown is off (UPS_SHUTDOWN=false): nothing to cancel."
        if not st.due_at else None)
    if problem:
        await db.rollback()
        raise CannotCancel(problem)
    st.cancelled_by, st.cancelled_at = actor[:100], now()
    # Filed (or being filed): the flow sees the stage and doesn't run; its request is dropped
    request_id = st.request_id if st.stage == "filed" else None
    if st.stage == "filed":
        st.stage, st.stage_at = "cancelled", now()
    log_event(db, "shutdown_cancelled", st.source if st.source in (*UPS_SOURCES, "drill")
              else "apex", f"by {actor[:50]}", drill=st.drill)
    await db.commit()
    if request_id is not None:
        req = await db.get(ApprovalRequest, request_id)
        if req is not None:
            await _drop(db, req, f"cancelled by {actor[:50]}")
    return await state(db)


# ── The job ───────────────────────────────────────────────────────

async def watch() -> None:
    """The ups-watch job: one round, unless a drill holds the watch."""
    from src.db.session import AsyncSessionLocal
    from src.machine import ups
    run = Round(read=ups.read)
    outcome = None
    if not ups.configured() and not read_stopped():
        return  # nothing watched, and no containers waiting from a flow
    async with AsyncSessionLocal() as db:
        async with claimed(db) as got:
            if not got:
                return  # a drill is running
            await back_after_shutdown(db, run)
            if ups.configured():
                outcome = await watch_round(db, run)
    if outcome not in (None, "watching", "no signal"):
        logger.info("UPS watch: %s", outcome)


# ── The drill: a simulated power loss ─────────────────────────────

class SimulatedUps:
    """A UPS that lost mains when the drill started and drains as it goes."""

    def __init__(self, charge: float = 90.0, runtime: float = 40.0, per_minute: float = 2.0,
                 clock: Callable[[], datetime] = now):
        self.clock = clock
        self.started = clock()
        self.charge, self.runtime, self.per_minute = charge, runtime, per_minute

    async def __call__(self, db: AsyncSession) -> UpsReading:
        minutes = (self.clock() - self.started).total_seconds() / 60
        return UpsReading(source="drill", on_battery=True,
                          charge_pct=round(max(0.0, self.charge - self.per_minute * minutes), 1),
                          runtime_min=round(max(0.0, self.runtime - self.per_minute * minutes), 1),
                          read_at=self.clock())


async def drill(real: bool = False, cancel_minutes: int | None = None, tick: float = 5,
                run: Round | None = None) -> str:
    """Runs a simulated power loss through the real watch, with Austin's real messages (each
    starting "Drill:"). Dry unless real: no request, nothing paused, stopped or shut down.
    real: the whole flow, and the PC shuts down. Returns how it ended."""
    from src.db.session import AsyncSessionLocal
    minutes = cancel_minutes or get_settings().ups_cancel_minutes
    run = run or Round(read=SimulatedUps(), steps=Steps(dry=not real))
    run.drill, run.shutdown, run.cancel_minutes = True, True, minutes
    async with AsyncSessionLocal() as db:
        async with claimed(db) as got:
            if not got:
                return "busy: the watch is in a round, try again in a moment"
            st = await state(db, lock=True)
            if st.outage_started_at is not None and not st.drill:
                await db.rollback()
                return "a real power outage is going on: no drill now"
            saved = (st.source, st.on_battery, st.charge_pct, st.runtime_min, st.low_battery,
                     st.read_at, st.signal)
            _end_outage(st)
            st.signal = True  # no "signal found" for the simulated UPS
            await db.commit()
            ended = "unfinished"
            try:
                await run.say("A simulated power loss starts now ("
                              + ("the real steps: APEX pauses and stops its containers, and the "
                                 "PC shuts down if the UPS really is on battery" if real
                                 else "dry: nothing is paused, stopped or shut down")
                              + f"; {minutes} minutes to cancel with /ups cancel).")
                while True:
                    await watch_round(db, run)
                    st = await state(db)
                    await db.commit()
                    if st.stage in ("done", "failed", "cancelled") or st.cancelled_at:
                        ended = ("cancelled" if st.cancelled_at or st.stage == "cancelled"
                                 else st.stage)
                        break
                    await asyncio.sleep(tick)
            finally:
                st = await state(db, lock=True)
                if not (real and st.stage == "done"):
                    # Back as it was: the next real round starts from the UPS's last reading
                    _end_outage(st)
                    (st.source, st.on_battery, st.charge_pct, st.runtime_min, st.low_battery,
                     st.read_at, st.signal) = saved
                    st.drill = False
                await db.commit()
    await run.say(f"Drill over: {ended}.")
    return ended


async def _cli(args) -> int:
    from src.db.session import AsyncSessionLocal, engine
    try:
        if args.command == "status":
            async with AsyncSessionLocal() as db:
                st = await state(db)
                events = await recent_events(db, 10)
                await db.commit()
            settings = get_settings()
            print(f"UPS_SOURCE={settings.ups_source}, UPS_SHUTDOWN={settings.ups_shutdown}, "
                  f"{settings.ups_cancel_minutes} minutes to cancel.")
            print(f"Signal: {'yes' if st.signal else 'no'}; on battery: {st.on_battery}; "
                  f"charge: {st.charge_pct}; runtime: {st.runtime_min}; stage: {st.stage}.")
            for event in events:
                print(f"{event.at:%Y-%m-%d %H:%M:%S} {event.kind}"
                      + (" (drill)" if event.drill else "")
                      + (f": {event.detail}" if event.detail else ""))
            return 0
        if args.real and args.confirm != "shut down":
            print('drill --real pauses APEX, stops its containers and can shut the PC down. '
                  'Add --confirm "shut down" to run it.')
            return 2
        print(await drill(real=args.real, cancel_minutes=args.cancel_minutes))
        return 0
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m src.machine.power")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="the UPS's last reading and the power event log")
    one = sub.add_parser("drill", help="a simulated power loss through the real watch")
    one.add_argument("--real", action="store_true",
                     help="the real steps: APEX pauses and stops containers, and the PC shuts "
                          "down if the UPS really is on battery")
    one.add_argument("--confirm", default="", help='with --real: "shut down"')
    one.add_argument("--cancel-minutes", type=int, default=None,
                     help="the drill's cancel window (default UPS_CANCEL_MINUTES)")
    args = parser.parse_args()
    if args.command == "drill" and args.cancel_minutes is not None \
            and not 1 <= args.cancel_minutes <= 60:
        parser.error("--cancel-minutes must be 1 to 60")
    sys.exit(asyncio.run(_cli(args)))


if __name__ == "__main__":
    main()
