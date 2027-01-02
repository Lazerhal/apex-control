"""The fan curve check: how hot each Fan Control profile lets the PC get, and what to change.

    .venv/bin/python -m src.machine.fan_check        # what it sees now; saves and sends nothing

Every 15 minutes (the fan-check job) it

1. reads the four profiles' curves through the Windows agent (GET /fans, read only);
2. puts the last 7 days' temperatures beside the profile that was on at each minute, and sorts them
   into idle and heavy load, from the PC's normal use. It never starts a load;
3. judges each profile by plain rules against TARGETS, and says in Fan Control's own words which
   curve to change, at what temperature, from what to what (src/machine/fan_curves.py);
4. tells Hunter once: one message per profile with something worth changing, one when a profile looks
   good, and a new look once its file shows other curves.

It only suggests. Nothing here, or in the agent, writes a config or changes a curve. What is wrong
right now (too hot, a stopped fan, a silent sensor) is src/machine/fan_watch.py, every minute.

The limits are the makers' own figures (PARTS), and quiet never comes before them: a fan is only
slowed when APEX sees the temperature it follows, at most 10 points at a time, never under 30%, and
never a pump.

Where it stands is one row of events (KIND), brought up to date in place: it needs no table, and a
row each time would add up to thousands a month.
"""
import argparse
import asyncio
import logging
import sys
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from src import approval_rules, approvals
from src.config import get_settings
from src.db.models import ApprovalRequest, Event, GpuPresence, MachineAlert, MachineReading
from src.machine import fan_curves, morpheus, store
from src.machine.fan_curves import CPU, GPU, HOTSPOT, Curve, Profile, words
from src.machine.modes import MODES

logger = logging.getLogger(__name__)

KIND = "machine.fans"
LOCK = "apex.fan_check"
TELL_TYPE = "sentinel.monitor.fans"  # telling Hunter: sentinel.monitor, L4, as the alerts
REQUESTED_BY = "sentinel"
REQUEST_EXPIRES_MINUTES = 24 * 60
WINDOW = timedelta(days=store.RAW_DAYS)
SEND_HOURS = (8, 22)  # his time; advice can wait for the morning, alerts never do


@dataclass(frozen=True)
class Part:
    name: str
    label: str
    readings: tuple[str, ...]  # its temperature first
    limit: int
    maker: str
    heavy_w: float  # from here its load counts as heavy
    heavy_pct: float  # the same by its use, where there is no power reading


# limit: the highest temperature the maker gives for the part in this PC.
# - AMD Ryzen 7 7800X3D, "Max. Operating Temperature (Tjmax) 89°C":
#   amd.com/en/products/processors/desktops/ryzen/7000-series/amd-ryzen-7-7800x3d.html
# - NVIDIA GeForce RTX 4070 Ti SUPER, "Maximum GPU Temperature (in C) 90", total graphics power
#   285 W, average gaming power 226 W:
#   nvidia.com/en-zz/geforce/graphics-cards/40-series/rtx-4070-4070ti/
PARTS = {
    "cpu": Part("cpu", "CPU", (CPU,), 89, "AMD", heavy_w=60, heavy_pct=50),
    "gpu": Part("gpu", "GPU", (GPU, HOTSPOT), 90, "NVIDIA", heavy_w=170, heavy_pct=80),
}


@dataclass(frozen=True)
class Target:
    """What a profile should manage under steady heavy load, per part. hot: above this, more air.
    cool: at or under this there is room for less noise (None: never slowed). idle: with the PC idle
    and cool, fans faster than this many percent can be slower."""
    hot: dict[str, int]
    cool: dict[str, int] | None
    idle: int | None
    needs: tuple[str, ...] = ("cpu", "gpu")  # the loads a "looks good" rests on


# Ours, not the makers': some degrees under their limits, and under where the alerts start
TARGETS = {
    "normal": Target({"cpu": 80, "gpu": 78}, {"cpu": 62, "gpu": 60}, 40),
    "quiet_build": Target({"cpu": 83, "gpu": 80}, {"cpu": 70, "gpu": 66}, 30),
    # Overnight work is the local models', on the GPU
    "covert_sleep": Target({"cpu": 83, "gpu": 80}, {"cpu": 70, "gpu": 66}, 30, needs=("gpu",)),
    "high_performance": Target({"cpu": 80, "gpu": 75}, None, None),
}
IDLE_COOL = 50        # °C at idle, and no more, for fans to be slowed there
NEARLY = 5            # °C under the maker's limit, where a curve must be at NEARLY_SPEED
NEARLY_SPEED = 90     # what is asked for there
NEARLY_ENOUGH = 80    # and what already counts as enough

# A temperature is settled once the load has been the same for SETTLE minutes: a water cooler takes
# that long. A run shorter than RUN minutes says nothing
RUN, SETTLE = 12, 8
ENOUGH_HEAVY, ENOUGH_IDLE = 10, 30  # settled minutes that a verdict rests on
HOT_STREAK, ENOUGH_HOT = 5, 10      # minutes in a row over the target, and in all
IDLE_PCT = 15
GAP = timedelta(minutes=3)
OFFER_AFTER = timedelta(days=3)     # a load that hasn't come up by then: he is offered the test
OFFER_USED = 180                    # once the profile was on for this many minutes
MAX_CHANGES = 3
KEEP_ADVICE = 30                    # entries of the list on the Machine page


class AgentTooOld(Exception):
    pass


# ── What was measured ─────────────────────────────────────────────

@dataclass(frozen=True)
class Minute:
    at: datetime
    profile: str | None
    temps: dict[str, float]
    power: dict[str, float | None]  # cpu, gpu
    use: dict[str, float | None]
    turn: int = 0  # which turn of a profile it is in: one more at each switch to another


@dataclass
class Heat:
    """One part's temperatures in one profile."""
    idle: list[float] = field(default_factory=list)
    heavy: list[float] = field(default_factory=list)
    hot: list[dict[str, float]] = field(default_factory=list)  # all its readings in those minutes

    def figures(self) -> dict:
        return {"idle_c": typical(self.idle) if len(self.idle) >= ENOUGH_IDLE else None,
                "idle_minutes": len(self.idle),
                "load_c": high(self.heavy) if len(self.heavy) >= ENOUGH_HEAVY else None,
                "load_minutes": len(self.heavy), "hot_minutes": len(self.hot)}


def high(values: list[float]) -> float | None:
    """What nine minutes of ten stayed at or under."""
    return sorted(values)[max(0, -(-len(values) * 9 // 10) - 1)] if values else None


def typical(values: list[float]) -> float | None:
    return sorted(values)[len(values) // 2] if values else None


COLUMNS = {CPU: "cpu_t", GPU: "gpu_t", HOTSPOT: "hot_t", "cpu.power_w": "cpu_w",
           "gpu0.power_w": "gpu_w", "host.cpu.util_pct": "cpu_u", "gpu0.util_pct": "gpu_u"}


async def read_minutes(db: AsyncSession, since: datetime, switches: list[dict]) -> list[Minute]:
    """One row a minute, oldest first, each with the profile that was on."""
    minute = func.date_trunc("minute", MachineReading.taken_at).label("minute")
    rows = await db.execute(
        select(minute, *(func.avg(MachineReading.value).filter(MachineReading.sensor == sensor)
                         .label(name) for sensor, name in COLUMNS.items()))
        .where(MachineReading.taken_at >= since, MachineReading.sensor.in_(tuple(COLUMNS)))
        .group_by(minute).order_by(minute))
    found, n, on, turn = [], 0, None, 0
    for row in rows:
        while n < len(switches) and switches[n]["at"] <= row.minute:
            turn += switches[n]["profile"] != on
            on, n = switches[n]["profile"], n + 1
        found.append(Minute(
            row.minute, on,
            {s: v for s, v in ((CPU, row.cpu_t), (GPU, row.gpu_t), (HOTSPOT, row.hot_t)) if v is not None},
            {"cpu": row.cpu_w, "gpu": row.gpu_w}, {"cpu": row.cpu_u, "gpu": row.gpu_u}, turn))
    return found


def stretches(minutes: list[Minute]) -> list[list[Minute]]:
    """The minutes in runs with one profile and no gap (the PC off, a switch, however short: the
    minutes may be one profile's only)."""
    runs: list[list[Minute]] = []
    for m in minutes:
        last = runs[-1][-1] if runs else None
        if last and (last.profile, last.turn) == (m.profile, m.turn) and m.at - last.at <= GAP:
            runs[-1].append(m)
        else:
            runs.append([m])
    return [run for run in runs if run[0].profile is not None]


def load_of(part: Part, recent: list[Minute]) -> str:
    """heavy, idle or light, over the last few minutes: one busy second is no load."""
    def mean(values):
        known = [v for v in values if v is not None]
        return sum(known) / len(known) if known else None
    power, use = mean(m.power[part.name] for m in recent), mean(m.use[part.name] for m in recent)
    if (power >= part.heavy_w) if power is not None else (use is not None and use >= part.heavy_pct):
        return "heavy"
    return "idle" if use is not None and use <= IDLE_PCT else "light"


def measure(minutes: list[Minute], target: Target) -> dict[str, Heat]:
    """What one profile's minutes show for each part."""
    heat = {name: Heat() for name in PARTS}
    for run in stretches(minutes):
        for name, part in PARTS.items():
            sensor, streak = part.readings[0], []
            same: list[Minute] = []
            kind = None

            def close():
                if len(same) >= RUN and kind in ("heavy", "idle"):
                    getattr(heat[name], kind).extend(
                        m.temps[sensor] for m in same[SETTLE:] if sensor in m.temps)
            for i, m in enumerate(run):
                now = load_of(part, run[max(0, i - 4):i + 1])
                if now != kind:
                    close()
                    same, kind = [], now
                same.append(m)
                # The first minutes of a run are still the heat of what was on before it, and one
                # with no reading says neither hot nor cool
                if i < SETTLE or sensor not in m.temps:
                    continue
                if m.temps[sensor] > target.hot[name]:
                    streak.append(m.temps)
                    if len(streak) == HOT_STREAK:
                        heat[name].hot.extend(streak)
                    elif len(streak) > HOT_STREAK:
                        heat[name].hot.append(m.temps)
                else:
                    streak = []
            close()
    return heat


# ── The verdict ───────────────────────────────────────────────────

@dataclass
class Verdict:
    """Each change carries its reasons (why) and the parts they are about, so that a change left out
    takes its reasons along."""
    state: str  # change, good or watching
    changes: list[dict] = field(default_factory=list)  # all of them, the first of each part first
    missing: list[str] = field(default_factory=list)  # loads not seen long enough yet

    @property
    def why(self) -> list[str]:
        return list(dict.fromkeys(text for c in self.changes for text in c["why"]))

    @property
    def hot(self) -> list[str]:
        """The parts that need more air, measured (cpu) or only in case they would (cpu, early)."""
        return sorted({part + (", early" if c.get("early") else "") for c in self.changes
                       if not c.get("lower") for part in c["parts"]})


def temp(value: float) -> str:
    return f"{value:.0f}°C"


def _cooler(part: Part, heat: Heat, profile: Profile | None, target: Target) -> tuple[str, list[dict]]:
    """A part that stays over its target: what to change, and why."""
    worst = high([t[part.readings[0]] for t in heat.hot])
    limit = target.hot[part.name]
    load = " under load" if len(heat.heavy) >= ENOUGH_HEAVY else ""
    why = (f"The {part.label} stayed at {temp(worst)}{load}. This profile should keep it at "
           f"{limit}°C or less ({part.maker}'s limit is {part.limit}°C).")
    over = worst - limit
    step = 5 if over <= 2 else 10 if over <= 5 else 15
    if profile is None:
        return why, [{"how": "none", "text":
                      f"Raise the fans that cool the {part.label} by about {step} points from "
                      f"{limit}°C up. APEX can't read this profile's curves, so it can't say from "
                      "what to what"}]
    changes, full = [], False
    for curve in profile.following(part.readings):
        reached = high([t[curve.reading] for t in heat.hot if curve.reading in t])
        if reached is None:
            continue
        if all(fan_curves.PUMP.search(f.name) for f in profile.on(curve.name)):
            continue  # a pump moves no air: its speed says nothing about the fans'
        speed, runs = curve.at(reached), profile.best(curve, reached)
        if runs is not None and runs >= fan_curves.FULL:
            full = True
            continue
        if not any(profile.reaches(f.curve, curve.name) for f in profile.on(curve.name)):
            # Through an average or another mix, more on this curve is less than that on the fan
            changes.append(fan_curves.more_offset(profile.on(curve.name), step))
            continue
        # The speed it had while too hot wasn't enough, so more than that, and already at the target.
        # A hot spot curve gets there as many degrees higher as the hot spot runs
        at = limit + (reached - worst)
        if change := fan_curves.raised(profile, curve, at, (speed if speed is not None else 0) + step):
            changes.append(change)
        else:  # its kind isn't known, or it is at full already and the fans' own Offset holds them back
            changes.append(fan_curves.more_offset(profile.on(curve.name), step))
    if changes:
        return why, changes
    if full:
        return why, [{"how": "full", "text":
                      f"The fans that follow the {part.label} were at full speed by then, so a curve "
                      "can't fix this. Look at dust in the filters and the radiator, the pump, and "
                      "how warm the room is"}]
    # Nothing follows a temperature of this part that APEX sees: a cooler's water, most likely. The
    # graphics card's own fans say nothing about the CPU, and the other way round
    unseen = [f for f in profile.fans if f.manual is None and f.on_gpu == (part.name == "gpu")
              and any(leaf.reading is None for leaf in profile.leaves(f.curve))]
    if unseen:
        return why, [fan_curves.more_offset([f], step) for f in unseen[:MAX_CHANGES]]
    return why, [{"how": "none", "text":
                  f"No fan in this profile follows the {part.label}'s temperature. Give one a curve "
                  f"that does, with {NEARLY_ENOUGH}% at {fan_curves.degrees(limit, profile.shows_f)}"}]


def _top(part: Part, profile: Profile) -> dict | None:
    """Close to the maker's limit the fans must be near full speed, whether or not it ever got there
    yet. For the GPU only where Fan Control drives the card's own fans: else the card does."""
    at = float(part.limit - NEARLY)
    if part.name == "gpu" and not any(f.on_gpu for f in profile.fans):
        return None
    curves = [c for c in profile.following(part.readings[:1]) if profile.best(c, at) is not None]
    if not curves:
        return None
    best = max(curves, key=lambda c: profile.best(c, at))
    if (runs := profile.best(best, at)) >= NEARLY_ENOUGH:
        return None
    fan = max((f for f in profile.on(best.name) if profile.reaches(f.curve, best.name)
               and not fan_curves.PUMP.search(f.name)),
              key=lambda f: f.offset)
    return fan_curves.raised(profile, best, at, NEARLY_SPEED - fan.offset) \
        or fan_curves.more_offset([fan], fan_curves.up(NEARLY_SPEED - runs))


def _quieter(heat: dict[str, Heat], profile: Profile, target: Target) -> list[dict]:
    """Where there is room for less noise: every part well under its target with enough seen."""
    if target.cool is None:
        return []
    loads = {name: high(heat[name].heavy) for name in target.needs}
    if any(len(heat[n].heavy) < ENOUGH_HEAVY or loads[n] > target.cool[n] for n in target.needs):
        return []
    changes, seen = [], set()
    for name in target.needs:
        for curve in profile.following((PARTS[name].readings[0],)):
            if curve.name in seen:
                continue
            seen.add(curve.name)
            if change := fan_curves.lowered(profile, curve, loads[name], fan_curves.FLOOR):
                changes.append(change | {"parts": [name], "why": [
                    f"The {PARTS[name].label} only reaches {temp(loads[name])} under load here, and up "
                    f"to {target.hot[name]}°C is fine, so it can be quieter."]})
    if changes or target.idle is None:
        return changes
    for name in PARTS:
        idle = typical(heat[name].idle)
        if len(heat[name].idle) < ENOUGH_IDLE or idle > IDLE_COOL:
            continue
        for curve in profile.following((PARTS[name].readings[0],)):
            speed = profile.best(curve, idle)
            if speed is not None and speed > target.idle + 5 and (
                    change := fan_curves.lowered(profile, curve, idle, target.idle)):
                changes.append(change | {"parts": [name], "why": [
                    f"With the PC idle the {PARTS[name].label} sits at {temp(idle)}, so these fans can "
                    "run slower there."]})
    return changes


def judge(heat: dict[str, Heat], profile: Profile | None, target: Target) -> Verdict:
    """One profile, by plain rules. Cooling first: while anything needs more air, nothing is made
    quieter."""
    each: list[list[dict]] = []  # per part
    for name, part in PARTS.items():
        if len(heat[name].hot) >= ENOUGH_HOT:
            why, changes = _cooler(part, heat[name], profile, target)
            each.append([c | {"parts": [name], "why": [why]} for c in changes])
        elif profile is not None and (change := _top(part, profile)):
            each.append([change | {"parts": [name], "early": True, "why": [
                f"Close to {part.maker}'s {part.limit}°C limit for the {part.label} the fans should be "
                f"near full speed, and at {part.limit - NEARLY}°C this curve isn't."]}])
    if not each and profile is not None:
        each = [_quieter(heat, profile, target)]
    merged: dict[tuple, dict] = {}
    # A part's first change before the other's second: a message holds only so many. And what was
    # measured before what would only be in case
    for change in sorted((c | {"n": n} for changes in each for n, c in enumerate(changes)),
                         key=lambda c: (c["n"], bool(c.get("early")))):
        del change["n"]
        if profile is not None and profile.shows_f:
            change["shows_f"] = True
        at = (change["how"], change.get("curve"), change.get("at"), change.get("text"),
              tuple(change.get("fans", ())) if change["how"] == "offset" else ())
        if (other := merged.get(at)) is not None:  # two reasons for one point: the stronger one
            stronger = change if change.get("to", 0) > other.get("to", 0) else other
            change = {**stronger, "parts": sorted({*other["parts"], *change["parts"]}),
                      "why": [*other["why"], *change["why"]],
                      "early": bool(other.get("early") and change.get("early"))}
        merged[at] = change
    found = Verdict("watching", list(merged.values()),
                    [name for name in target.needs if len(heat[name].heavy) < ENOUGH_HEAVY])
    if found.changes:
        found.state = "change"
    elif not found.missing and any(len(h.idle) >= ENOUGH_IDLE for h in heat.values()):
        found.state = "good"
    return found


# ── Which profile was on ──────────────────────────────────────────

def _time(value) -> datetime | None:
    try:
        moment = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return moment if moment is not None and moment.tzinfo is not None else None


def curves_since(kept: dict) -> datetime | None:
    """Since when a profile's readings are those of the curves it has now."""
    return _time(kept.get("since"))


async def read_switches(db: AsyncSession, state: dict) -> list[dict]:
    """Every switch of the Fan Control config APEX knows of, oldest first: those it made itself
    (a mode, or one config asked for by hand), and those the agent's files showed (noticed()). What
    became of a request's fan step, and when, is what was written down then (morpheus.FAN_STEP): the
    mode around it can still be under way, fail before it or after it, leave it out, or be corrected
    later. Where nobody knows, no profile is known from then on (None)."""
    rows = await db.execute(
        select(ApprovalRequest.id, ApprovalRequest.outcome_at, ApprovalRequest.proposed_action,
               ApprovalRequest.outcome)
        .where(ApprovalRequest.type.in_(morpheus.KINDS)))
    said: dict[str, list[Event]] = {}
    for event in await db.scalars(select(Event).where(Event.kind == morpheus.FAN_STEP).order_by(Event.seq)):
        said.setdefault(event.payload.get("request"), []).append(event)
    found = []
    for number, ended, asked, outcome in rows:
        asked = asked if isinstance(asked, dict) else {}
        steps = asked.get("steps") if "mode" in asked else [asked]
        tries = said.get(str(number), [])
        unsure = [e for e in tries if not e.payload.get("skipped")]
        # The first time it was done: a later round only hears it again from the agent's record
        if first := next((e for e in tries if e.payload.get("done") is True), None):
            at, done = first.created_at, True
        elif unsure and outcome is not None:
            at, done = unsure[-1].created_at, False
        elif not tries and outcome == "ok" and ended is not None:
            at, done = ended, True  # from before this was written down
        else:
            continue  # not sent yet, or never
        for step in steps if isinstance(steps, list) else []:
            if isinstance(step, dict) and step.get("action") == "fan_config" \
                    and isinstance(step.get("value"), str):
                found.append({"at": at, "profile": step["value"] if done else None,
                              "how": "unsure" if not done else "mode" if "mode" in asked else "hand"})
    for seen in state.get("noticed", []):
        if at := _time(seen.get("at")):
            found.append({"at": at, "profile": seen.get("profile"), "how": "files"})
    return sorted(found, key=lambda s: s["at"])


def noticed(answer: dict, switches: list[dict]) -> dict | None:
    """A switch APEX didn't make, as far as Fan Control's own files tell. It writes down which config
    it ran when it closes, and starts with that one: so after it closed, or after Windows started,
    that config is the one in use. A click in its window shows only after that."""
    closed = answer.get("last_closed")
    if not isinstance(closed, dict) or (closed_at := _time(closed.get("at"))) is None:
        return None
    started = max(closed_at, _time(answer.get("booted_at")) or closed_at)
    last = switches[-1] if switches else None
    if last and (started <= last["at"] or last["profile"] == closed.get("config")):
        return None
    return {"at": started.isoformat(), "profile": closed.get("config")}


# ── Where it stands ───────────────────────────────────────────────

async def _row(db: AsyncSession, lock: bool = False) -> Event | None:
    query = select(Event).where(Event.kind == KIND).order_by(Event.seq.desc()).limit(1)
    return await db.scalar((query.with_for_update() if lock else query)
                           .execution_options(populate_existing=True))


async def load_state(db: AsyncSession) -> dict:
    row = await _row(db)
    return dict(row.payload) if row is not None else {}


async def _keep(db: AsyncSession, state: dict) -> None:
    """Commits. The caller holds LOCK."""
    row = await _row(db, lock=True)
    if row is None:
        db.add(Event(kind=KIND, source=REQUESTED_BY, module="sentinel", payload=state))
    else:
        row.payload = state
    await db.commit()


async def _take_turns(db: AsyncSession) -> None:
    """One look at a time, until commit: the job, /fans and the page's buttons."""
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": LOCK})


def label_of(profile: str) -> str:
    mode = next((m for m in MODES.values() if m.fan_config == profile), None)
    return mode.label if mode else profile.replace("_", " ")


async def ask_agent(transport=None) -> dict:
    """What the agent's GET /fans says. Raises AgentError, or AgentTooOld for one without it."""
    try:
        return await morpheus.call("GET", "/fans", transport=transport, timeout=morpheus.HEALTH_TIMEOUT)
    except morpheus.AgentError as e:
        if "status 404" in str(e):
            raise AgentTooOld from None
        raise


def _open(state: dict, profile: str) -> dict | None:
    return next((a for a in reversed(state["advice"]) if a["profile"] == profile and a["state"] == "open"),
                None)


def _close(advice: dict, how: str, now: datetime) -> None:
    advice |= {"state": how, "closed_at": now.isoformat()}


def _last_made(state: dict, profile: str) -> dict | None:
    """The last change he made, until a message has said what it did."""
    return next((a for a in reversed(state["advice"]) if a["profile"] == profile
                 and a["state"] in ("made", "changed") and not a.get("after_told")), None)


def _after(advice: dict, heat: dict[str, Heat]) -> str | None:
    """What a change did, once there is as much to go by as before it."""
    said = []
    for name in advice["before"]:
        now, before = high(heat[name].heavy), advice["before"][name]
        if before is None:
            continue
        if len(heat[name].heavy) < ENOUGH_HEAVY:
            return None
        said.append(f"the {PARTS[name].label} is at {temp(now)} under load now, {temp(before)} before")
    return "; ".join(said) or None


def _sig(change: dict) -> list:
    """Which change it is, for one he turned down: the same one isn't sent again for the same curves,
    and another one is. The same point can be moved one day and added the next; a raise because it
    was too hot isn't the one only in case it would be; and the CPU's isn't the GPU's."""
    point = change["how"] in ("move", "add")
    return ["point" if point else change["how"], change.get("curve"),
            sorted(change["fans"]) if change["how"] == "offset" else None,
            bool(change.get("lower")), change["parts"], bool(change.get("early"))]


def change_message(name: str, verdict: dict, after: str | None) -> str:
    quieter = all(c.get("lower") for c in verdict["changes"])
    lines = [f"🌀 {label_of(name)}: " + ("the fans can be quieter." if quieter else "the fans need a change.")]
    if after:
        lines.append(f"After your last change, {after}.")
    lines += list(dict.fromkeys(verdict["why"]))
    lines.append(f"\nIn Fan Control, in {name}:")
    lines += [f"{n}. {words(c)}." for n, c in enumerate(verdict["changes"], 1)]
    lines.append("\nI see it once it's saved, and check again. Not doing it: /fans skip "
                 f"{_word(name)}. All four: /fans")
    return "\n".join(lines)


def _word(profile: str) -> str:
    return {"quiet_build": "quiet", "covert_sleep": "covert", "high_performance": "high"}.get(profile, profile)


def good_message(name: str, figures: dict, after: str | None) -> str:
    loads = [f"the {PARTS[p].label} stays at {temp(f['load_c'])}" for p, f in figures.items()
             if f["load_c"] is not None]
    return (f"✅ {label_of(name)}: the fan curves look good. Under load {' and '.join(loads)}."
            + (f" After your change, {after}." if after else ""))


def unsaved_message(name: str) -> str:
    return (f"🌀 {label_of(name)}: the config Fan Control saved as {name} doesn't show that change yet. "
            "Save it there, and I check it again.")


TEST = {"cpu": "a CPU benchmark such as Cinebench on repeat, or a long build",
        "gpu": "a game or a graphics benchmark"}


def offer_message(offers: dict[str, list[str]]) -> str:
    """The guided test: he starts it, or not."""
    lines = ["🧪 Some loads haven't come up yet, so I can't judge these fan curves:"]
    for name, missing in offers.items():
        lines.append(f"• {label_of(name)}: the {' and the '.join(PARTS[p].label for p in missing)} under "
                     "heavy load")
    first, missing = next(iter(offers.items()))
    lines.append(f"\nIf you want it done: /mode {_word(first)}, then run {TEST[missing[0]]} for 20 minutes, "
                 "then /fans. I start nothing myself, and I'll also see it if it just comes up.")
    return "\n".join(lines)


def _say(state: dict, kind: str, about: list[str], message: str, now: datetime) -> None:
    """Puts a message in line. An older one about the same profiles that hasn't gone out yet makes
    way: only what holds now is worth sending."""
    state["to_send"] = [m for m in state["to_send"] if not set(m["about"]) & set(about) or m["kind"] == "offer"]
    state["to_send"].append({"kind": kind, "about": about, "text": message, "at": now.isoformat()})


def _unsay(state: dict, profile: str) -> None:
    """Drops what still waits to be sent about a profile whose curves are others now, or that is
    gone. An offer of the test may be about more of them: those get it again when it is due."""
    for m in state["to_send"]:
        if m["kind"] == "offer" and profile in m["about"]:
            for name in m["about"]:
                if name in state["profiles"]:
                    state["profiles"][name]["offered"] = False
    state["to_send"] = [m for m in state["to_send"] if profile not in m["about"]]


def update(state: dict, answer: dict | None, minutes_of, now: datetime) -> dict:
    """One look: the state brought up to date, with the messages to send in to_send. answer: the
    agent's, None when it gave none. minutes_of(profile, since): its minutes since then."""
    state.setdefault("profiles", {})
    state.setdefault("advice", [])
    state.setdefault("to_send", [])
    configs = (answer or {}).get("configs") or {}
    if answer is not None:
        if answer.get("cpu_sensor"):  # not known while LibreHardwareMonitor is closed: the last one holds
            state["cpu_sensor"] = answer["cpu_sensor"]
        if answer.get("own_fans"):  # the same: the agent can't read its list of them for a while
            state["own_fans"] = answer["own_fans"]
        for gone in set(state["profiles"]) - set(configs):
            _unsay(state, gone)
            del state["profiles"][gone]
            if (advice := _open(state, gone)) is not None:
                _close(advice, "over", now)
    offers: dict[str, list[str]] = {}
    for name in [*configs] if answer is not None else [*state["profiles"]]:
        config = configs.get(name)
        kept = state["profiles"].setdefault(name, {"since": None, "told_good": False})
        readable = isinstance(config, dict) and "error" not in config
        if answer is not None:
            kept["error"] = None if readable else str((config or {}).get("error"))
        if readable:
            print_now, saved = fan_curves.fingerprint(config), _time(config.get("saved_at"))
            if kept.get("fingerprint") != print_now:
                first = kept.get("fingerprint") is None
                # Readings from before these curves say nothing about them
                since = min(saved or now, now)
                _unsay(state, name)
                looked = _time(state.get("at"))
                if not first and looked is not None:
                    since = max(since, looked)
                profile = fan_curves.parse(config | {"cpu_sensor": state.get("cpu_sensor")})
                if (advice := _open(state, name)) is not None and not first:
                    asked = [c for c in advice["changes"] if c["how"] not in ("full", "none")]
                    done = asked and all(fan_curves.kept(c, profile) for c in asked)
                    _close(advice, "made" if done else "changed", now)
                kept |= {"fingerprint": print_now, "since": since.isoformat(), "told_good": False,
                         "offered": False, "skipped": [], "said_made": [], "usual": {}}
            kept["config"] = {k: config.get(k) for k in ("controls", "curves", "fahrenheit", "shows_fahrenheit")}
        if kept.get("config"):
            kept["config"]["cpu_sensor"] = state.get("cpu_sensor")
        config = kept.get("config")
        profile = fan_curves.parse(config) if config else None
        target = TARGETS.get(name, TARGETS["normal"])
        since = _time(kept["since"]) or now - WINDOW
        minutes = minutes_of(name, max(since, now - WINDOW))
        heat = measure(minutes, target)
        verdict = judge(heat, profile, target)
        skipped = kept.get("skipped") or []
        if verdict.state == "change":
            # One he says he made, and that the saved curves don't show: not the same message again
            made = kept.get("said_made") or []
            left = [c for c in verdict.changes if _sig(c) not in skipped and _sig(c) not in made]
            if not left:
                verdict.state = "unsaved" if any(_sig(c) in made for c in verdict.changes) else "skipped"
            verdict.changes = left[:MAX_CHANGES]  # only now: one he turned down takes no other's place
        figures = {p: h.figures() for p, h in heat.items()}
        kept |= {"verdict": verdict.state, "missing": verdict.missing, "figures": figures,
                 "minutes": len(minutes)}
        advice, last = _open(state, name), _last_made(state, name)
        after = _after(last, heat) if last else None
        if after:
            last["after"] = after[0].upper() + after[1:]
        if verdict.state == "change":
            # One that is open stays as it was sent, unless another part got too hot since, or one
            # that was only in case did
            if advice is None or set(verdict.hot) - set(advice["hot"]):
                if advice is not None:
                    _close(advice, "replaced", now)
                new = {"id": str(uuid.uuid4()), "profile": name, "state": "open", "at": now.isoformat(),
                       "why": verdict.why, "changes": verdict.changes, "hot": verdict.hot,
                       "before": {p: high([t[PARTS[p].readings[0]] for t in heat[p].hot])
                                  if p in verdict.hot and heat[p].hot else figures[p]["load_c"]
                                  for p in PARTS}}
                state["advice"].append(new)
                _say(state, "change", [name], change_message(name, new, after), now)
                if after:
                    last["after_told"] = True
                kept["told_good"] = False
        elif verdict.state == "good" and not kept.get("told_good"):
            kept["told_good"] = True
            if advice is not None:  # it came right without a change: the room, or the load
                _close(advice, "over", now)
            _say(state, "good", [name], good_message(name, figures, after), now)
            if after:
                last["after_told"] = True
        elif verdict.state == "unsaved" and not kept.get("told_unsaved"):
            kept["told_unsaved"] = True
            _say(state, "unsaved", [name], unsaved_message(name), now)
        elif verdict.state == "watching" and verdict.missing and not kept.get("offered") \
                and now - since >= OFFER_AFTER and len(minutes) >= OFFER_USED:
            offers[name] = verdict.missing
    if offers:
        for name in offers:
            state["profiles"][name]["offered"] = True
        _say(state, "offer", list(offers), offer_message(offers), now)
    closed = [a for a in state["advice"] if a["state"] != "open"]
    for old in closed[:max(0, len(state["advice"]) - KEEP_ADVICE)]:
        state["advice"].remove(old)
    state["at"] = now.isoformat()
    return state


# ── The usual temperature, for the watch ──────────────────────────
# A fan whose speed APEX can't see (the Corsair Link ones) or a pump that stops shows as heat long
# before a limit: the same work, in the same profile, warmer than it was all week

BAND_W = {"cpu": 20, "gpu": 40}
STEADY = 10           # minutes of the same work before a temperature counts
USUAL_MINUTES = 60    # what "usual" rests on
RECENT = timedelta(hours=1)  # not part of it: it may be the fault itself


def band(part: str, recent: list[Minute]) -> str | None:
    """How hard the part has worked for the last STEADY minutes, in steps of BAND_W; None when that
    isn't known or changed along the way."""
    powers = [m.power[part] for m in recent[-STEADY:]]
    if len(powers) < STEADY or None in powers:
        return None
    mean = sum(powers) / len(powers)
    if any(abs(p - mean) > BAND_W[part] for p in powers):
        return None
    return f"{part}:{int(mean // BAND_W[part])}"


def usual(minutes: list[Minute]) -> dict[str, float]:
    """The middle temperature of each part at each amount of work, in one profile's minutes."""
    found: dict[str, list[float]] = {}
    for run in stretches(minutes):
        for i in range(STEADY, len(run)):
            for name, part in PARTS.items():
                value = run[i].temps.get(part.readings[0])
                if value is not None and (at := band(name, run[i - STEADY + 1:i + 1])):
                    found.setdefault(at, []).append(value)
    return {at: round(typical(v), 1) for at, v in found.items() if len(v) >= USUAL_MINUTES}


# ── A look ────────────────────────────────────────────────────────

async def look(db: AsyncSession, now: datetime | None = None, transport=None, save: bool = True) -> dict:
    """Reads, judges and keeps where it stands. Sends nothing. Commits."""
    now = now or store.now()
    problem, answer = None, None
    if not morpheus.configured():
        problem = "The Windows agent isn't set up, so APEX can't see the CPU's temperature or the curves."
    else:
        try:
            answer = await ask_agent(transport)
        except AgentTooOld:
            problem = ("The Windows agent is an older version that can't read the Fan Control curves. Copy "
                       "the windows folder again and restart ApexMorpheus.")
        except (morpheus.AgentError, morpheus.AgentRefused) as e:
            problem = f"The Windows agent isn't answering, so the curves are as APEX last read them: {e}"
    if save:
        await _take_turns(db)
    state = await load_state(db)
    waited = state.get("to_send", [])
    state["problem"] = problem
    if answer is not None and not answer.get("configs"):
        state["problem"] = "No Fan Control config is listed in the Windows agent's settings yet."
    switches = await read_switches(db, state)
    if answer is not None and (seen := noticed(answer, switches)):
        state["noticed"] = [*state.get("noticed", []), seen][-20:]
        switches = await read_switches(db, state)
    minutes = await read_minutes(db, now - WINDOW, switches)
    by_profile: dict[str, list[Minute]] = {}
    for m in minutes:
        if m.profile is not None:
            by_profile.setdefault(m.profile, []).append(m)
    state = update(state, answer, lambda name, since: [m for m in by_profile.get(name, []) if m.at >= since],
                   now)
    warm = set(await db.scalars(select(MachineAlert.sensor).where(
        MachineAlert.rule == "fans_warm", MachineAlert.ended_at.is_(None))))
    # While one is open, this week's readings aren't the usual ones
    if not warm:
        for name, kept in state["profiles"].items():
            since = max(_time(kept["since"]) or now - WINDOW, now - WINDOW)
            kept["usual"] = usual([m for m in by_profile.get(name, []) if since <= m.at < now - RECENT])
    if save:
        await _keep(db, state)
        await _withdraw(db, waited, state["to_send"])
    return state


async def _withdraw(db: AsyncSession, before: list[dict], after: list[dict]) -> None:
    """Cancels the requests of messages that are no longer to be sent, where Austin's notice hasn't
    gone out: nothing would stop it otherwise."""
    from src.machine.alerts import _request
    left = {m.get("request_id") for m in after}
    for number in {m["request_id"] for m in before if m.get("request_id")} - left:
        req = await _request(db, uuid.UUID(number), lock=True)
        if req is not None and req.status == "pending" and req.telegram_message_id is None:
            await approvals.cancel(db, req, REQUESTED_BY)
        else:
            await db.rollback()


def may_send(now: datetime) -> bool:
    hour = now.astimezone(ZoneInfo(get_settings().apex_timezone)).hour
    return SEND_HOURS[0] <= hour < SEND_HOURS[1]


async def _gaming(db: AsyncSession, now: datetime) -> bool:
    return bool(await db.scalar(select(func.count()).select_from(GpuPresence).where(
        GpuPresence.level == "gaming", GpuPresence.until > now)))


async def send_waiting(db: AsyncSession, now: datetime | None = None) -> int:
    """Sends what waits, in the day and not while he is gaming. Returns how many could not be sent;
    they go out at a later round. Each is filed as an approval request of its own first, and what
    becomes of that is read as for the alerts' messages (tell() in src/machine/alerts.py)."""
    from src.machine.alerts import _request, _send, can_send
    now = now or store.now()
    if not can_send() or not may_send(now) or await _gaming(db, now):
        return 0
    unsent = 0
    for item in (await load_state(db)).get("to_send", []):
        req = await _request(db, uuid.UUID(item["request_id"])) if item.get("request_id") else None
        if req is None or (req.status == "expired" and not req.telegram_message_id):
            # New, or it expired before it reached him: filed (again)
            req = await approvals.create(
                db, kind=TELL_TYPE, title=item["text"].split("\n")[0][:200], description=item["text"],
                requested_by=REQUESTED_BY, proposed_action={"notify_only": True, "about": item["about"]},
                expires_in_minutes=REQUEST_EXPIRES_MINUTES)
        number = req.id
        # He may have answered it on the page since the line was read: then it isn't sent
        waits = await _mark(db, item, str(number))
        if not waits:
            await _withdraw(db, [{"request_id": str(number)}], [])
        req, done = await _request(db, number), True
        if req.status == "approved" and req.level == "L4" and req.outcome is None:
            await db.commit()  # nothing stays held while Telegram answers
            done = not waits or await _send(item["text"])
            unsent += not done
            if done and (req := await _request(db, number, lock=True)) and req.outcome is None:
                await approvals.record_outcome(db, req, "ok", REQUESTED_BY, counts=waits)
        elif req.status in approval_rules.OPEN and not req.telegram_message_id:
            # Not L4 (APEX is paused, or the type was lowered): Austin's notice is the message, and it
            # hasn't gone out yet. If it never does, the request expires and is filed again
            done = False
        if done:
            await _mark(db, item, None)
    return unsent


async def _mark(db: AsyncSession, item: dict, request_id: str | None) -> bool:
    """Notes the request a message was filed as, or (None) that it is done with. Returns whether it
    was still in line. Commits."""
    await _take_turns(db)
    state = await load_state(db)
    line, there = [], False
    for m in state.get("to_send", []):
        if (m["at"], m["about"], m["kind"]) == (item["at"], item["about"], item["kind"]):
            there = True
            if request_id is None:
                continue
            m = m | {"request_id": request_id}
        line.append(m)
    await _keep(db, state | {"to_send": line})
    return there


class NothingOpen(ValueError):
    pass


class NewerOne(ValueError):
    """The answer was to a change that another has taken the place of."""


async def answer_advice(db: AsyncSession, profile: str, done: bool, now: datetime | None = None,
                        advice_id: str | None = None) -> dict:
    """Hunter says he made the open change (done), or won't. Made: only later readings count.
    Skipped: the same change isn't suggested again for these curves. advice_id: the one he saw, where
    that is known (the page). Commits."""
    now = now or store.now()
    await _take_turns(db)
    state = await load_state(db)
    advice = _open(state | {"advice": state.get("advice", [])}, profile)
    if advice is None:
        await db.rollback()
        raise NothingOpen(f"No open change for {label_of(profile)}")
    if advice_id is not None and advice_id != advice["id"]:
        await db.rollback()
        raise NewerOne(f"There is a newer change for {label_of(profile)} by now: look at that one first.")
    if advice_id is None and not advice.get("shown") \
            and any(m["kind"] == "change" and profile in m["about"] for m in state.get("to_send", [])) \
            and any(a["profile"] == profile and a["state"] == "replaced" and a["closed_at"] == advice["at"]
                    for a in state["advice"]):
        # It took another's place and its message hasn't gone out, so his answer may be to the old one
        advice["shown"] = True
        await _keep(db, state)
        raise NewerOne(f"There is a newer change for {label_of(profile)} by now:\n"
                       + "\n".join(f"{n}. {words(c)}." for n, c in enumerate(advice["changes"], 1))
                       + "\nSend that again if you mean this one.")
    kept = state["profiles"].get(profile)
    _close(advice, "made" if done else "skipped", now)
    if kept is not None:
        if done:
            kept |= {"since": now.isoformat(), "told_good": False, "offered": False, "verdict": "watching",
                     "told_unsaved": False,
                     # These rest on the curve alone, so only the file can show them made
                     "said_made": [_sig(c) for c in advice["changes"] if c.get("early")]}
        else:
            kept["skipped"] = [*(kept.get("skipped") or []), *(_sig(c) for c in advice["changes"])]
            kept["verdict"] = "skipped"
    waited = state.get("to_send", [])
    state["to_send"] = [m for m in waited if m["kind"] != "change" or profile not in m["about"]]
    await _keep(db, state)
    await _withdraw(db, waited, state["to_send"])
    return state


# ── For the page and /fans ────────────────────────────────────────

ADVICE_WORDS = {"open": "To do", "made": "Done", "changed": "You changed it differently", "skipped": "Skipped",
                "replaced": "Replaced by a newer one", "over": "No longer needed"}


def summary_of(kept: dict) -> str:
    """Where one profile stands, in a sentence."""
    if kept.get("error"):
        return f"Its curves can't be read: {kept['error']}"
    missing = " and the ".join(PARTS[p].label for p in kept.get("missing") or [])
    verdict = kept.get("verdict")
    if verdict == "change":
        return "There is a change to make."
    if verdict == "good":
        return "Looks good."
    if verdict == "skipped":
        return "You skipped the last change. It looks again when the curves change."
    if verdict == "unsaved":
        return "You made the change, but the config Fan Control saved doesn't show it yet."
    if not kept.get("minutes"):
        return "Not used yet since its curves were saved."
    if missing:
        return f"Still watching: the {missing} under heavy load hasn't been seen for long enough."
    return "Still watching: more idle time is needed."


def overview(state: dict, active: dict | None) -> dict:
    """The check as the Machine page and Austin show it."""
    profiles = []
    order = [m.fan_config for m in MODES.values()]
    for name, kept in sorted((state.get("profiles") or {}).items(),
                             key=lambda p: (order.index(p[0]) if p[0] in order else len(order), p[0])):
        target = TARGETS.get(name, TARGETS["normal"])
        profiles.append({
            "name": name, "label": label_of(name), "verdict": kept.get("verdict") or "watching",
            "summary": summary_of(kept), "since": kept.get("since"),
            "heat": [{"part": p, "label": part.label, "target_c": target.hot[p], "limit_c": part.limit,
                      **((kept.get("figures") or {}).get(p) or Heat().figures())}
                     for p, part in PARTS.items()]})
    advice = [{"id": a["id"], "profile": a["profile"], "label": label_of(a["profile"]), "state": a["state"],
               "state_words": ADVICE_WORDS[a["state"]], "at": a["at"], "closed_at": a.get("closed_at"),
               "why": a["why"], "changes": [words(c) for c in a["changes"]], "after": a.get("after"),
               "checking": a["state"] in ("made", "changed") and not a.get("after")
               and any(v is not None for v in a["before"].values())}
              for a in reversed(state.get("advice") or [])]
    advice.sort(key=lambda a: a["state"] != "open")
    return {"enabled": get_settings().fan_check, "looked_at": state.get("at"), "problem": state.get("problem"),
            "active": active and {"profile": active["profile"], "at": active["at"],
                                  "label": label_of(active["profile"]) if active["profile"] else None},
            "profiles": profiles, "advice": advice}


async def overview_now(db: AsyncSession) -> dict:
    state = await load_state(db)
    switches = await read_switches(db, state)
    return overview(state, switches[-1] if switches else None)


async def run_job() -> str | None:
    if not get_settings().fan_check or not morpheus.configured():
        return "skipped"  # src.scheduler.jobs.SKIPPED
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        await look(db)
        unsent = await send_waiting(db)
    if unsent:
        raise RuntimeError(f"{unsent} fan message(s) could not be sent; the next run tries again")
    return None


async def _main() -> int:
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        state = await look(db, save=False)
        switches = await read_switches(db, state)
        await db.rollback()
    shown = overview(state, switches[-1] if switches else None)
    if shown["problem"]:
        print(shown["problem"])
    on = shown["active"]
    print(f"On now: {on['label'] or 'a config the agent does not list'}" if on else
          "On now: not known until you pick a mode once")
    for p in shown["profiles"]:
        print(f"\n{p['label']}: {p['summary']}")
        for h in p["heat"]:
            load = f"{h['load_c']:.0f}°C" if h["load_c"] is not None else "not seen"
            idle = f"{h['idle_c']:.0f}°C" if h["idle_c"] is not None else "not seen"
            print(f"  {h['label']}: idle {idle}, heavy load {load} (wanted {h['target_c']}°C or less, the "
                  f"maker's limit {h['limit_c']}°C)")
    for a in shown["advice"]:
        if a["state"] == "open":
            print(f"\n{a['label']}:\n  " + "\n  ".join([*a["why"], *a["changes"]]))
    print("\nNothing was saved or sent.")
    return 0


if __name__ == "__main__":
    argparse.ArgumentParser(prog="python -m src.machine.fan_check",
                            description="Show what the fan curve check sees now.").parse_args()
    sys.exit(asyncio.run(_main()))
