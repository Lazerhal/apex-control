"""The Nexus map: every APEX module and project, how it is doing, and the traffic between them.

The traffic is read from the events table and nothing else. Each event says what happened, which
part of the code wrote it, which module it belongs to and, for some, who acted. travel() turns that
into "this module to that one", or into a module's own work. An event that doesn't say who acted
is never given a sender: the map shows a link only where an event names both ends. An event that
names a project also goes from the module it belongs to on to that project.

What a module shows about itself (states()) comes from what APEX already keeps: its scheduled jobs,
the Forge queue, the machine's readings and alerts, the GPU broker and /pause. A project shows its own
requests and what waits for Hunter's OK.

Drawing the map takes a little of the graphics card, and it is the least important thing on it. So
pace() says how much the page may draw, by the GPU broker's holds and the machine's mode:

- full: it may move;
- still: it is drawn again only when something changed, as batch work waits too;
- off: no 3D at all. A game runs, or the PC is shutting down.
"""
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src import approval_rules, gpu_broker
from src.approvals import NOT_COUNTED, is_paused
from src.config import get_settings
from src.db.models import (ApprovalRequest, ChangeRequest, Event, GpuPresence, JobsRegistry, MachineAlert, MachineReading,
                           Project)
from src.machine import morpheus
from src.machine.store import RAW_DAYS
from src.scheduler.jobs import HEARTBEAT, JOBS
from src.supervisor import BUILDING_MAX_MINUTES, HEARTBEAT_MAX_MINUTES, QUEUED_MAX_MINUTES

HOURS = 24          # how far back the map counts
LATELY = timedelta(minutes=15)       # a link's dots: one for each event this recent
RECENT = 30         # the newest events sent along: what the page lets travel when they are new
FRESH = timedelta(minutes=5)         # a machine reading this recent: its source is sending
LOOK_BACK_EVERY = timedelta(minutes=10)  # how often a week of them is searched when it isn't
PROJECTS = 12       # as many as the page has colors (PROJECT_COLORS in src/dashboard/lib/nexus.ts)
WAITING = 20        # requests named one by one: the count says them all
GPU_BUSY_PCT = 70   # of the card in use by anything, by its newest reading


@dataclass(frozen=True)
class Module:
    id: str
    name: str
    about: str


# The modules of the master plan, in the order the list shows them
MODULES = (
    Module("core", "Core", "The platform: the API, the database, the scheduler, approvals"),
    Module("austin", "Austin", "Telegram"),
    Module("nexus", "Nexus", "This dashboard"),
    Module("ideas", "Ideas", "From an idea to a spec and a build"),
    Module("forge", "Forge", "Builds code"),
    Module("scout", "Scout", "Researches the web"),
    Module("scribe", "Scribe", "Keeps the documents"),
    Module("oracle", "Oracle", "Findings, reviews and suggestions"),
    Module("ledger", "Ledger", "Money and usage"),
    Module("sentinel", "Sentinel", "Watches the sites, the services and the machine"),
    Module("morpheus", "Morpheus", "The Windows side: modes, fans, lights, power"),
    Module("hermes", "Hermes", "The assistant that runs on this PC"),
    Module("ventures", "Ventures", "The business roles"),
)
IDS = frozenset(m.id for m in MODULES)

# ── From an event to a link ───────────────────────────────────────

# Event.source, the part of the code that wrote it, where it names a module
SOURCES = {
    "scheduler": "core", "bot": "austin", "oracle": "oracle", "site-look": "oracle", "daily-findings": "oracle",
    "kill-score": "oracle", "reuse-suggestions": "oracle", "ledger": "ledger", "gpu_backlog": "ledger",
    "credit-watchdog": "ledger", "scribe": "scribe", "sentinel": "sentinel", "findings-ingest": "sentinel",
    "forge_worker": "forge", "forge-look": "forge", "grok-learn": "forge", "scout": "scout", "scout-scans": "scout",
    "ventures": "ventures", "morpheus": "morpheus",
}
# The other sources: how a request came in, or someone outside APEX. None is a module, so an event from
# one has a sender only if its actor names one
OUTSIDE = frozenset({"api", "cli", "connector"})
# Event.actor, who asked, where it names a module. The dashboard's own login is added to these in
# _asked_by()
ACTORS = {
    "telegram": "austin", "apex-telegram-bot": "austin", "austin": "austin", "forge-worker": "forge",
    "sentinel": "sentinel", "ledger": "ledger", "morpheus": "morpheus", "ups": "morpheus",
    "idea-specs": "ideas", "idea-scores": "ideas",
}
# What an event is about, by how its kind starts, where Event.module alone doesn't say it. Ideas and
# Ventures have no module of their own in the table, and a finding goes to Oracle whoever made it
ABOUT = (
    ("idea.", "ideas"), ("ventures.", "ventures"), ("grok.", "forge"), ("finding.created", "oracle"),
    ("finding.reopened", "oracle"),
)
# The kinds that are Core's. Any other event with module "core" only left the module out: it is the
# column's default
CORE = ("approval.", "control.", "gpu.", "auth.", "job.", "task.", "note.", "project.", "handoff.", "connector.")
# Scheduled jobs whose module in src/scheduler/jobs.py is a wider one than the map's
JOB_MODULES = {"morpheus-actions": "morpheus", "ups-watch": "morpheus", "grok-review": "forge",
               "grok-learn": "forge"}


@dataclass(frozen=True)
class Trip:
    """Where an event happened (receiver), and the module it came from, if it says so."""
    receiver: str
    sender: str | None = None


def job_module(job_id: str, module: str) -> str:
    """The module on the map a scheduled job works for."""
    for start in ("idea", "ventures"):
        if job_id.startswith(start):
            return "ideas" if start == "idea" else "ventures"
    return JOB_MODULES.get(job_id, module)


def _asked_by(kind: str, actor: str | None, dashboard_user: str) -> str | None:
    actor = (actor or "").removesuffix(NOT_COUNTED)
    if not actor:
        return None
    if actor.startswith("dashboard:"):
        return "nexus"
    # The login's bare name is the dashboard's, but not on an approval request: there "hunter" stands for
    # him whether he asked here or through Austin
    if dashboard_user and actor == dashboard_user[:50] and not kind.startswith("approval."):
        return "nexus"
    if actor.startswith("Ventures "):  # "Ventures CEO": its drafts' approval requests
        return "ventures"
    return ACTORS.get(actor)


def travel(kind: str, source: str, module: str, target: str | None = None, actor: str | None = None,
           dashboard_user: str = "") -> Trip:
    """The trip an event stands for."""
    wrote = SOURCES.get(source)
    if kind.startswith("job."):
        receiver = job_module(target or "", module)
        # A missed run never started, so nothing went from the scheduler to the module
        sender = None if kind == "job.missed" else wrote
    else:
        about = next((to for start, to in ABOUT if kind.startswith(start)), None)
        sender = wrote or _asked_by(kind, actor, dashboard_user)
        # A question or a memo Austin passes on. A picture and a plain request name Hermes as their target
        # too, but another model answers those: they stay Austin's own work
        if target == "hermes" and kind.startswith("hermes."):
            receiver = "hermes"
        elif about:
            receiver = about
            # idea.scored with module oracle: Oracle did it, and it is about an idea
            if sender is None and module != "core":
                sender = module
        elif module == "core" and sender and not kind.startswith(CORE):
            receiver = sender
        else:
            receiver = module
    if receiver not in IDS:  # a module added to the table and not yet to the map
        receiver = "core"
    return Trip(receiver, sender if sender != receiver else None)


def words(kind: str) -> str:
    """An event's kind as it reads in a sentence: job.completed -> job completed."""
    return kind.replace(".", " ").replace("_", " ")


# ── What the map shows ────────────────────────────────────────────

@dataclass
class Link:
    sender: str
    receiver: str  # a module's id, or a project's (project_node)
    count: int = 0
    errors: int = 0
    last_at: datetime | None = None
    last_what: str = ""
    lately: dict[str, int] = field(default_factory=dict)  # project's id, or "" -> events within LATELY
    running: bool = False  # the sender has the receiver at work now
    seq: int = 0  # of the event in last_what


@dataclass
class Traffic:
    links: dict[tuple[str, str], Link] = field(default_factory=dict)
    events: dict[str, int] = field(default_factory=dict)          # per module or project, both ends of a link
    last_at: dict[str, datetime] = field(default_factory=dict)
    recent: list[dict] = field(default_factory=list)              # newest first
    seq: int = 0
    day: int = 0      # events, and how many of them went wrong
    errors: int = 0
    hour: int = 0     # events of the last hour

    def link(self, sender: str, receiver: str) -> Link:
        return self.links.setdefault((sender, receiver), Link(sender, receiver))


def legs(trip: Trip, project: str | None) -> list[tuple[str, str]]:
    """The links an event goes along: to the module it belongs to, and from there to its project."""
    return ([(trip.sender, trip.receiver)] if trip.sender else []) + ([(trip.receiver, project)] if project else [])


async def traffic(db: AsyncSession, now: datetime, projects: dict[Any, str]) -> Traffic:
    """The links of the last HOURS hours, and the newest events as trips. projects: those on the map,
    their database id -> their id here."""
    user = get_settings().apex_dashboard_username or ""
    since = now - timedelta(hours=HOURS)
    out = Traffic()
    latest = select(Event.seq, Event.created_at, Event.kind, Event.source, Event.module, Event.target,
                    Event.actor, Event.status, Event.project_id).where(Event.created_at >= since)
    newest = (await db.execute(latest.order_by(Event.seq.desc()).limit(RECENT))).all()
    for row in newest:
        trip = travel(row.kind, row.source, row.module, row.target, row.actor, user)
        out.recent.append({"seq": row.seq, "at": row.created_at, "sender": trip.sender, "receiver": trip.receiver,
                           "project": projects.get(row.project_id), "what": words(row.kind),
                           "ok": row.status != "error"})
    out.seq = newest[0].seq if newest else 0
    columns = (Event.kind, Event.source, Event.module, Event.target, Event.actor, Event.project_id)
    groups = await db.execute(
        select(*columns, func.count().label("count"),
               func.count().filter(Event.status == "error").label("errors"),
               func.count().filter(Event.created_at >= now - LATELY).label("lately"),
               func.count().filter(Event.created_at >= now - timedelta(hours=1)).label("hour"),
               func.max(Event.created_at).label("last_at"), func.max(Event.seq).label("seq"))
        .where(Event.created_at >= since).group_by(*columns))
    for row in groups:
        trip = travel(row.kind, row.source, row.module, row.target, row.actor, user)
        project = projects.get(row.project_id)
        out.day, out.errors, out.hour = out.day + row.count, out.errors + row.errors, out.hour + row.hour
        for end in {trip.sender, trip.receiver, project} - {None}:
            out.events[end] = out.events.get(end, 0) + row.count
            out.last_at[end] = max(row.last_at, out.last_at.get(end, row.last_at))
        for ends in legs(trip, project):
            link = out.link(*ends)
            link.count += row.count
            link.errors += row.errors
            if row.lately:
                link.lately[project or ""] = link.lately.get(project or "", 0) + row.lately
            link.last_at = max(row.last_at, link.last_at or row.last_at)
            if row.seq > link.seq:  # the clock can step back, the numbers don't
                link.seq, link.last_what = row.seq, words(row.kind)
    return out


def _minutes(time: timedelta) -> str:
    minutes = int(time.total_seconds() // 60)
    return f"{minutes} minutes" if minutes < 120 else f"{minutes // 60} hours"


def _count(number: int, one: str, many: str | None = None) -> str:
    return f"{number} {one if number == 1 else many or one + 's'}"


def _names(names: list[str]) -> str:
    """At most two names, and how many more."""
    more = len(names) - 2
    return " and ".join(names[:2]) if more <= 0 else f"{', '.join(names[:2])} and {more} more"


@dataclass
class Facts:
    """What states() goes by, all of it read from the database and the GPU broker."""
    now: datetime
    jobs: dict[str, Any] = field(default_factory=dict)     # id -> its row in jobs_registry
    paused: bool = False
    building: dict[str, datetime] = field(default_factory=dict)  # APX-12 -> since when
    queued: list[datetime] = field(default_factory=list)   # since when each waits, oldest first
    windows_at: datetime | None = None                     # the newest reading from the Windows side
    alerts: int = 0
    hold: gpu_broker.Hold | None = None
    hermes_busy: bool = False


# The states a module can have, and what each is called on the page (src/dashboard/lib/nexus.ts)
TROUBLE, PAUSED, WORKING, FINE, QUIET = "trouble", "paused", "working", "fine", "quiet"
_BAD = {"failed": "failed", "missed": "missed its last run", "interrupted": "was cut off"}


def _own_state(module: str, facts: Facts) -> tuple[str, str] | None:
    """The state only this module has, or None: then its jobs and events speak for it."""
    now = facts.now
    if module == "core":
        beat = facts.jobs.get(HEARTBEAT)
        if beat is None or not beat.last_run:
            return TROUBLE, "The scheduler has not run yet"
        late = now - beat.last_run
        if late >= timedelta(minutes=HEARTBEAT_MAX_MINUTES):
            # After the PC slept it may take the heartbeat another 10 minutes to come (src/supervisor.py)
            return TROUBLE, (f"The scheduler has run no jobs for {_minutes(late)}. Right after the PC woke up "
                             "that passes by itself")
        if facts.paused:
            return PAUSED, "Paused with /pause: no new builds and no overnight batch"
    elif module == "nexus":
        return FINE, "Running: you are looking at it"
    elif module == "forge":
        waiting = f"{_count(len(facts.queued), 'request')} waiting" if facts.queued else ""
        # Stuck by the supervisor's own limits
        for name, since in facts.building.items():
            if now - since >= timedelta(minutes=BUILDING_MAX_MINUTES):
                return TROUBLE, f"{name} has been building for {_minutes(now - since)}"
        if facts.queued and not facts.building and not facts.paused and (
                now - facts.queued[0] >= timedelta(minutes=QUEUED_MAX_MINUTES)):
            return TROUBLE, f"{waiting} for {_minutes(now - facts.queued[0])}, and nothing is being built"
        if facts.building:
            return WORKING, "Building " + _names(list(facts.building)) + (f", {waiting}" if waiting else "")
        if facts.paused:
            return PAUSED, "Paused with /pause" + (f", {waiting}" if waiting else "")
        if waiting:
            return WORKING, waiting
    elif module == "hermes":
        if facts.hold and facts.hold.level == gpu_broker.GAMING:
            return PAUSED, f"Waits: {facts.hold.describe()}"
        if facts.hermes_busy:
            return WORKING, "Answering a question"
    elif module == "morpheus":
        seen = facts.windows_at
        if seen is None:
            return QUIET, f"No readings from Windows in the last {RAW_DAYS} days"
        if now - seen > FRESH:
            return TROUBLE, "Its readings from Windows have stopped"
        return FINE, "Sending its readings from Windows"
    elif module == "sentinel" and facts.alerts:
        return TROUBLE, f"{_count(facts.alerts, 'machine alert')} open"
    return None


def _wrong(row) -> str | None:
    """What went wrong with a job's last run, or None. A run under way doesn't make the failure before it
    good again: last_error keeps that one until this run has ended."""
    if row.last_result == "running" and row.last_error:
        return f"{_BAD.get(row.last_error, 'failed')}, and runs again now"
    return _BAD.get(row.last_result)


def states(facts: Facts, events: dict[str, int]) -> dict[str, tuple[str, str]]:
    """Each module's state and the words for it. What went wrong comes first, whatever else goes on."""
    jobs: dict[str, list] = {}
    for spec in JOBS:
        row = facts.jobs.get(spec.id)
        if row is not None:
            jobs.setdefault(job_module(spec.id, spec.module), []).append((spec.name, row))
    out = {}
    for module in MODULES:
        mine = jobs.get(module.id, [])
        bad = [(name, wrong) for name, row in mine if (wrong := _wrong(row))]
        running = [name for name, row in mine if row.last_result == "running"]
        # A skipped run found nothing to do. It says nothing about the run before it
        well = sum(1 for _, row in mine if row.last_result == "ok")
        new = sum(1 for _, row in mine if row.last_result is None)
        own = _own_state(module.id, facts)
        count = events.get(module.id, 0)
        if bad:
            job = (f"The job “{bad[0][0]}” {bad[0][1]}" if len(bad) == 1 else
                   f"{len(bad)} of its jobs went wrong: {_names([name for name, _ in bad])}")
            state = TROUBLE, f"{own[1]}. {job}" if own and own[0] == TROUBLE else job
        elif own:
            state = own
        elif running:
            state = WORKING, f"Running: {_names(running)}"
        elif well:
            others = ("had nothing to do" if not new else "haven't run yet" if well + new == len(mine) else
                      "had nothing to do or haven't run yet")
            state = FINE, ("The last run of its job went well" if len(mine) == 1 else
                           f"The last run of its {well} jobs went well" if well == len(mine) else
                           f"The last run of {well} of its {len(mine)} jobs went well, the others {others}")
        elif count:
            state = FINE, f"{_count(count, 'event')} in the last {HOURS} hours"
        else:
            state = QUIET, f"Nothing logged in the last {HOURS} hours"
        out[module.id] = state
    return out


@dataclass(frozen=True)
class Pace:
    level: str  # full, still or off
    why: str = ""


def pace(hold: gpu_broker.Hold | None, gpu_jobs: int, mode: str | None, gpu_pct: float | None) -> Pace:
    """How much of the map may be drawn now. mode: the machine mode last switched to. gpu_pct: how
    busy the card is with anything, or None without a fresh reading."""
    if hold and (hold.level == gpu_broker.GAMING or hold.source == "ups"):
        return Pace("off", hold.describe())
    if hold:
        return Pace("still", hold.describe())
    if gpu_jobs:
        return Pace("still", "the graphics card is working on something else")
    if mode in ("quiet_build", "covert_sleep"):
        return Pace("still", f"the PC is in {'Quiet Build' if mode == 'quiet_build' else 'Covert'} mode")
    if gpu_pct is not None and gpu_pct >= GPU_BUSY_PCT:
        return Pace("still", "the graphics card is busy")
    return Pace("full")


# When the Windows side last sent, where that is a while ago, and until when that answer is good
_sent_before: tuple[datetime | None, datetime] | None = None


async def _windows_at(db: AsyncSession, now: datetime) -> datetime | None:
    """The newest reading from the Windows side. No index finds one that is days old or not there: that
    reads every reading of the week, so its answer is kept for LOOK_BACK_EVERY."""
    global _sent_before
    newest = (select(MachineReading.taken_at).where(MachineReading.source == "windows")
              .order_by(MachineReading.taken_at.desc()).limit(1))
    at = await db.scalar(newest.where(MachineReading.taken_at >= now - FRESH))
    if at is not None:
        _sent_before = None
        return at
    if _sent_before is None or now >= _sent_before[1]:
        at = await db.scalar(newest.where(MachineReading.taken_at >= now - timedelta(days=RAW_DAYS)))
        _sent_before = at, now + LOOK_BACK_EVERY
    return _sent_before[0]


# ── Projects, and what waits for Hunter ───────────────────────────

def project_node(key: str) -> str:
    """A project's id on the map. No module's id has a colon in it."""
    return f"project:{key}"


@dataclass
class OnMap:
    """A project on the map. color: which of the page's colors, no two the same."""
    id: str
    key: str
    name: str
    color: int
    building: list[str] = field(default_factory=list)  # APX-12
    queued: int = 0
    waiting: int = 0


def _waits(now: datetime) -> tuple:
    """An approval request that APEX needs an answer to before it goes on. Not an L1: that is a suggestion,
    and approving one only says that Hunter has seen it."""
    return (ApprovalRequest.status.in_(approval_rules.OPEN), ApprovalRequest.level != "L1",
            ApprovalRequest.expires_at.is_(None) | (ApprovalRequest.expires_at > now))


async def choose_projects(db: AsyncSession, now: datetime) -> tuple[dict[Any, OnMap], int]:
    """The projects shown, by their database id and in the order they were made, and how many are left
    out: those nothing changed in for the longest. One that is being built or waits for an OK goes first."""
    busy = set(await db.scalars(select(ApprovalRequest.project_id).where(*_waits(now))))
    busy |= set(await db.scalars(select(ChangeRequest.project_id).where(ChangeRequest.status == "building")))
    # Deleted ones too: they keep their place in the order
    rows = (await db.execute(select(Project.id, Project.key, Project.apex_id, Project.name, Project.updated_at,
                                    Project.deleted_at).order_by(Project.created_at, Project.apex_id))).all()
    live = sorted((row for row in rows if row.deleted_at is None),
                  key=lambda row: (row.id in busy, row.updated_at is not None, row.updated_at), reverse=True)
    keep = {row.id for row in live[:PROJECTS]}
    out: dict[Any, OnMap] = {}
    free = set(range(PROJECTS))
    for at, row in enumerate(rows):
        if row.id not in keep:
            continue
        # By its place in the order, so it keeps its color while others come and go. Where an older one
        # on the map has that color, the next free one
        color = next(c % PROJECTS for c in range(at, at + PROJECTS) if c % PROJECTS in free)
        free.remove(color)
        out[row.id] = OnMap(project_node(row.key or row.apex_id), row.key or row.apex_id, row.name, color)
    return out, len(live) - len(keep)


def project_state(project: OnMap, events: int) -> tuple[str, str]:
    """working, waiting, fine or quiet, and the words for it."""
    parts = []
    if project.building:
        parts.append("Building " + _names(project.building))
    if project.waiting:
        parts.append(f"{project.waiting} {'waits' if project.waiting == 1 else 'wait'} for your OK")
    if project.queued:
        parts.append(f"{_count(project.queued, 'request')} in the queue")
    state = ("waiting" if project.waiting else WORKING if project.building else
             FINE if events or project.queued else QUIET)
    return state, ", ".join(parts) or (f"{_count(events, 'event')} in the last {HOURS} hours" if events else
                                       f"Nothing logged in the last {HOURS} hours")


async def waiting(db: AsyncSession, now: datetime, projects: dict[Any, OnMap]) -> list[dict]:
    """The requests that wait for Hunter's OK, oldest first: their number and who or what they are about.
    Not their titles: this also hangs on a wall."""
    user = get_settings().apex_dashboard_username or ""
    rows = await db.execute(
        select(ApprovalRequest.number, ApprovalRequest.project_id, ApprovalRequest.requested_by,
               ApprovalRequest.created_at)
        .where(*_waits(now)).order_by(ApprovalRequest.created_at))
    out = []
    for row in rows:
        project = projects.get(row.project_id)
        if project:
            project.waiting += 1
        out.append({"key": approval_rules.key(row.number), "since": row.created_at,
                    "node": project.id if project else _asked_by("approval.requested", row.requested_by, user) or "core"})
    return out


# What the full screen shows of the machine, by its newest readings: name here -> sensor. The whole PC's:
# cpu.util_pct and mem.used_pct are only WSL's
SENSORS = {"gpu_pct": "gpu0.util_pct", "gpu_c": "gpu0.temp_c", "cpu_pct": "host.cpu.util_pct",
           "memory_pct": "host.mem.used_pct"}


async def machine_now(db: AsyncSession, now: datetime) -> dict[str, float | None]:
    """The newest value of each of SENSORS, or None without a fresh one."""
    rows = await db.execute(
        select(MachineReading.sensor, MachineReading.value)
        .where(MachineReading.sensor.in_(SENSORS.values()), MachineReading.taken_at >= now - FRESH)
        .order_by(MachineReading.sensor, MachineReading.taken_at.desc()).distinct(MachineReading.sensor))
    found = {row.sensor: row.value for row in rows}
    return {name: found.get(sensor) for name, sensor in SENSORS.items()}


async def build(db: AsyncSession) -> dict:
    """Everything the page shows, for GET /api/nexus."""
    now = datetime.now(timezone.utc)
    projects, left_out = await choose_projects(db, now)
    found = await traffic(db, now, {row_id: project.id for row_id, project in projects.items()})
    requests = await waiting(db, now, projects)
    facts = Facts(now=now, paused=await is_paused(db))
    facts.jobs = {row.apscheduler_id: row for row in await db.scalars(select(JobsRegistry))}
    # As the supervisor counts them: the worker leaves a deleted project's queued requests alone
    for key, status, since, project_id in await db.execute(
            select(ChangeRequest.key, ChangeRequest.status, ChangeRequest.updated_at, ChangeRequest.project_id)
            .join(Project, Project.id == ChangeRequest.project_id)
            .where((ChangeRequest.status == "building")
                   | ((ChangeRequest.status == "queued") & Project.deleted_at.is_(None)))
            .order_by(ChangeRequest.created_at)):
        project = projects.get(project_id)
        if status == "building":
            facts.building[key] = since
            if project:
                project.building.append(key)
                found.link("forge", project.id).running = True
        else:
            facts.queued.append(since)
            if project:
                project.queued += 1
    facts.queued.sort()
    facts.windows_at = await _windows_at(db, now)
    facts.alerts = await db.scalar(
        select(func.count()).select_from(MachineAlert).where(MachineAlert.ended_at.is_(None)))
    machine = await machine_now(db, now)
    rows = await db.scalars(select(GpuPresence).where(GpuPresence.until > now))
    facts.hold = gpu_broker.strongest([
        gpu_broker.Hold(level=r.level, source=r.source, until=r.until) for r in rows])
    queue = gpu_broker.get_broker().status()
    facts.hermes_busy = any(job["name"] == "hermes.chat" for job in queue["running"])
    mode = (await morpheus.last_mode(db))["current"]
    how = pace(facts.hold, len(queue["running"]), mode["mode"] if mode else None, machine["gpu_pct"])
    state = states(facts, found.events)
    ran: dict[str, datetime] = {}
    running = 0
    for spec in JOBS:
        row = facts.jobs.get(spec.id)
        if row is None:
            continue
        module = job_module(spec.id, spec.module)
        if row.last_run:
            ran[module] = max(row.last_run, ran.get(module, row.last_run))
        if row.last_result == "running":
            running += 1
            if module != "core":
                found.link("core", module).running = True
    asks = {m.id: sum(1 for r in requests if r["node"] == m.id) for m in MODULES}
    return {
        "hours": HOURS, "seq": found.seq, "pace": {"level": how.level, "why": how.why},
        "modules": [{
            "id": m.id, "name": m.name, "about": m.about, "state": state[m.id][0], "words": state[m.id][1],
            "events": found.events.get(m.id, 0), "waiting": asks[m.id],
            "last_at": max(filter(None, (found.last_at.get(m.id), ran.get(m.id))), default=None),
        } for m in MODULES],
        "projects": [{
            "id": p.id, "key": p.key, "name": p.name, "color": p.color,
            **dict(zip(("state", "words"), project_state(p, found.events.get(p.id, 0)))),
            "events": found.events.get(p.id, 0), "waiting": p.waiting, "last_at": found.last_at.get(p.id),
        } for p in projects.values()],
        "projects_left_out": left_out,
        "waiting": requests[:WAITING],
        "numbers": {"waiting": len(requests), "building": len(facts.building), "queued": len(facts.queued),
                    "jobs": running, "hour": found.hour, "day": found.day, "errors": found.errors, **machine},
        "links": [vars(link) for link in
                  sorted(found.links.values(), key=lambda link: (-link.count, link.sender, link.receiver))],
        "recent": found.recent,
    }
