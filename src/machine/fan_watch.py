"""The standing watch over the cooling, every minute (the machine-readings job): what no single
limit on a reading can tell.

- a fan that stopped while the part it cools is warm;
- a fan that doesn't speed up as its temperature climbs;
- a part that runs clearly hotter than it did all week at the same work in the same profile: how a
  fan or a pump shows whose speed APEX can't see;
- a sensor, or the whole Windows side, that has gone silent;
- Fan Control closed, or another of its profiles in use than the one the mode should have.

Each is saved as a reading of its own, watch.*, 0 while all is well: so it starts and ends an alert
by the same rules, messages and history as every other reading (src/machine/alerts.py), one message
when it starts and one when it is over. Too hot is an alert on the temperature itself there.

The curves, which profile is on and the usual temperatures come from the fan curve check's last look
(src/machine/fan_check.py, every 15 minutes). This only reads, and asks the agent nothing.
"""
import logging
import re
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import MachineAlert, MachineReading, MachineReadingHourly
from src.machine import fan_check, fan_curves, morpheus, store
from src.machine.fan_check import PARTS, STEADY, Minute
from src.machine.fan_curves import CPU, GPU, HOTSPOT, Fan, Profile
from src.machine.modes import MODES
from src.machine.sensors import Reading

logger = logging.getLogger(__name__)

SOURCE = "linux"  # worked out here, in WSL
GPU_FAN = "gpu0.fan.rpm"
RUNNING = "fan_control.running"
SPEEDS = "fan_control.speeds"  # 1 when Fan Control gave the speeds of the fans only it sees

SILENT_MINUTES = 10
FRESH = 2             # minutes old at most, for a reading to count as now's
KNOWN_FOR = timedelta(days=14)  # a fan counts as one that turns if it did in this time
TURNS = 200           # rpm: it turned
STOPPED = 50          # rpm and under: it stands still
STOPPED_MINUTES = 5
UNUSED_AFTER = 24     # hours of readings in which a fan never turned: a plug with nothing on it
WARM, WARM_GPU = 60, 65  # °C from which a standing fan is wrong. Many GPU fans rest below about 60
ASKED = 20            # percent: asked for less than this, a fan may stand still
LOOK_BACK = timedelta(minutes=60)
STEP_UP = 25          # points more asked of a fan, after which its speed must have changed
SPEEDS_UP = 1.08      # by at least this
HOTTER = 10           # °C over the usual temperature
HOTTER_MINUTES = 5
FROM = 60             # °C: under this, warmer than usual is no matter


def part_of(sensor: str) -> str:
    """The fan's part of its sensor name: fan.cpu_fan.rpm is cpu_fan."""
    return "gpu_fan" if sensor == GPU_FAN else re.sub(r"^fan\.|\.rpm$", "", sensor)


def _by_minute(readings: dict[str, list[tuple[datetime, float]]]) -> dict[int, dict[str, float]]:
    """Each minute's newest value of each sensor."""
    found: dict[int, dict[str, float]] = {}
    for sensor, values in readings.items():
        for at, value in values:  # newest first
            found.setdefault(int(at.timestamp() // 60), {}).setdefault(sensor, value)
    return found


def _temp_for(fan: Fan | None, profile: Profile | None, values: dict[str, float]) -> float | None:
    """The temperature a fan answers to: the hottest of those its curve follows, else of the CPU
    and the GPU."""
    follows = {leaf.reading for leaf in profile.leaves(fan.curve)} - {None} if fan and profile else set()
    temps = [values[s] for s in (follows or (CPU, GPU)) if s in values]
    return max(temps) if temps else None


# Each of these says the temperature while something is wrong, 0 when it has seen that all is well,
# and None when this minute can't tell (the part is cool, another profile is on): an open alert then
# stays as it is, since a fan that stands still in a cool PC isn't a fan that turns again

def stopped(sensor: str, minutes: list[dict[str, float]], fan: Fan | None, profile: Profile | None) -> float | None:
    """The temperature at which the fan stands still when it shouldn't. minutes: the newest first."""
    last = minutes[:STOPPED_MINUTES]
    if last and last[0].get(sensor, 0) >= TURNS:
        return 0
    if len(last) < STOPPED_MINUTES or any(m.get(sensor, TURNS) > STOPPED for m in last):
        return None
    temps = [m.get(GPU) if sensor == GPU_FAN else _temp_for(fan, profile, m) for m in last]
    if None in temps or min(temps) < (WARM_GPU if sensor == GPU_FAN else WARM):
        return None
    if profile is None and sensor != GPU_FAN:
        return None  # no curve to go by, and a fan may well be let rest at this temperature
    if fan is None and profile and sensor != GPU_FAN:
        # Fan Control doesn't say whose speed this is. It may be a fan that may rest, or one that
        # Fan Control doesn't drive at all
        maybe = [profile.least(f) for f in profile.fans if not f.rpm_sensor and not f.on_gpu]
        if not maybe or any(least is None or least < ASKED for least in maybe):
            return None
    if fan and profile:
        for asked in (profile.speed(fan, m) for m in last):
            # Where its curve doesn't say, it may stand still if it does at the curve's lowest
            at_least = asked if asked is not None else profile.least(fan)
            if at_least is None or at_least < ASKED:
                return None
    return temps[0]


def slow(sensor: str, minutes: list[dict[str, float]], fan: Fan | None, profile: Profile | None) -> float | None:
    """The temperature at which the fan runs no faster than when much less was asked of it.
    minutes: the newest first, all with this profile on."""
    def asked(values: dict[str, float]) -> float | None:
        if fan and profile:
            return profile.speed(fan, values)
        # The card's own fans, on its own curve: 15°C more, and warm, is a good deal more speed
        return values[GPU] * STEP_UP / 15 if sensor == GPU_FAN and GPU in values else None
    def seen(some: list[dict[str, float]]) -> list[tuple[float, float, dict[str, float]]]:
        return [(a, m[sensor], m) for m in some if sensor in m and (a := asked(m)) is not None]
    # Now is the newest minutes, whether or not they have the temperature: older ones are no stand-in
    now, before = seen(minutes[:3]), [s for s in seen(minutes[3:]) if s[1] >= TURNS]
    if len(now) < 3 or not before:
        return None
    least = min(before, key=lambda s: s[0])
    temp = now[0][2].get(GPU) if sensor == GPU_FAN else _temp_for(fan, profile, now[0][2])
    if temp is None or temp < (WARM_GPU if sensor == GPU_FAN else WARM):
        return None
    if any(a - least[0] < STEP_UP or rpm <= STOPPED for a, rpm, _ in now):
        return None
    return temp if all(rpm < least[1] * SPEEDS_UP for _, rpm, _ in now) else 0


def warmer(part: str, minutes: list[Minute], usual: dict[str, float]) -> float | None:
    """The part's temperature when it has been HOTTER than usual for this much work for some
    minutes. minutes: oldest first."""
    temps = [m.temps[PARTS[part].readings[0]] for m in minutes[-HOTTER_MINUTES:]]
    at = fan_check.band(part, minutes)
    if not temps or at is None or usual.get(at, 0) + HOTTER < FROM:
        return None
    return temps[-1] if min(temps) >= usual[at] + HOTTER else 0


def wrong_profile(mode: str | None, switches: list[dict], listed: set[str]) -> dict[str, float]:
    """Per mode, 1 when it is the one on and its fan profile isn't. A config Hunter asked for by
    hand since is his choice, one the agent doesn't list yet can't be on, and after a switch
    nobody could tell the end of (he was told) neither can this."""
    found = {m.name: 0.0 for m in MODES.values()}
    if mode in MODES and switches and MODES[mode].fan_config in listed:
        last = switches[-1]
        found[mode] = float(last["profile"] != MODES[mode].fan_config and last["how"] not in ("hand", "unsure"))
    return found


_turning: tuple[datetime, set[str]] | None = None


async def turning_fans(db: AsyncSession, now: datetime) -> set[str]:
    """The fans that turned in the last KNOWN_FOR, looked up once an hour: a header with nothing on
    it always reads 0 and is no stopped fan."""
    global _turning
    if _turning is None or not timedelta(0) <= now - _turning[0] < timedelta(hours=1):
        hourly = MachineReadingHourly
        found = await db.scalars(
            select(hourly.sensor).where(hourly.hour >= now - KNOWN_FOR,
                                        hourly.sensor.like("fan.%.rpm") | (hourly.sensor == GPU_FAN))
            .group_by(hourly.sensor).having(func.max(hourly.max_value) >= TURNS))
        _turning = (now, set(found))
    return _turning[1]


def _own(state: dict) -> set[str]:
    """The fans only Fan Control sees, as the agent last listed them."""
    return set(state.get("own_fans") or [])


_unused: tuple[datetime, set[str], datetime] | None = None


async def unused_plugs(db: AsyncSession, now: datetime) -> set[str]:
    """The fan plugs with nothing on them: no turning in all the hours that are kept (store.HOURLY_DAYS),
    at least UNUSED_AFTER of them, nor since. So a fan that stops is never taken for one, and neither is one only Fan Control sees: an
    empty port there has no speed at all, so one at 0 has a fan on it. The hours are looked up once an hour."""
    global _unused
    if _unused is None or not timedelta(0) <= now - _unused[0] < timedelta(hours=1):
        hourly = MachineReadingHourly
        fans = hourly.sensor.like("fan.%.rpm")
        newest = await db.scalar(select(func.max(hourly.hour)).where(fans))
        found = await db.scalars(select(hourly.sensor).where(fans).group_by(hourly.sensor)
                                 .having(func.max(hourly.max_value) <= STOPPED, func.count() >= UNUSED_AFTER))
        _unused = (now, set(found), newest or now)
    if not _unused[1]:
        return set()
    unused = _unused[1] - _own(await fan_check.load_state(db))
    raw = MachineReading  # what came after the newest hour that is summed up
    return unused - set(await db.scalars(select(raw.sensor).where(
        raw.sensor.in_(unused), raw.taken_at >= _unused[2], raw.value > STOPPED).distinct()))


async def silent(db: AsyncSession, fans: set[str], now: datetime, runs: bool | None,
                 own: set[str]) -> dict[str, float | None]:
    """Minutes since each thing last sent a reading, 0 while it sends: only once APEX itself has
    been reading all that time (not just after the PC woke up). With the whole Windows side silent,
    only that is said: of its sensors nothing can be told then (None), as of one never seen or
    last seen before the readings that are kept. The same when Fan Control (runs: whether it does) no
    longer gives its speeds: that is one thing, not one for each fan that came from it. own: the
    fans only Fan Control sees."""
    async def quiet(at: datetime | None) -> float | None:
        if at is None:
            return None
        minutes = (now - at).total_seconds() / 60
        return round(minutes, 1) if minutes >= SILENT_MINUTES else 0.0
    if not await store.collected_throughout(db, now - timedelta(minutes=SILENT_MINUTES)):
        return {}
    found = {"gpu": await quiet(await store.sensor_last_seen(db, GPU))}
    if morpheus.configured():
        windows = found["windows"] = await quiet((await store.last_seen(db)).get("windows"))
        found["cpu"] = None if windows != 0 else await quiet(await store.sensor_last_seen(db, CPU))
        given = await store.sensor_last_seen(db, SPEEDS, 1)
        # Closed, Fan Control gives none, and that is said on its own: the minutes count from its start,
        # and one fan may have its speed a moment before the next
        closed = await store.sensor_last_seen(db, RUNNING, 0)
        for fan in fans:
            at = await store.sensor_last_seen(db, fan)
            # It went silent when Fan Control's speeds did, so it is one of those
            among = fan in own and at and given and now - given > timedelta(minutes=FRESH) \
                and abs(at - given) <= timedelta(minutes=FRESH)
            found[f"fan.{part_of(fan)}"] = None if windows != 0 or among else \
                await quiet(max(at, closed) if at and closed and runs and fan in own else at)
        if given:
            found["fan_speeds"] = await quiet(max(given, closed or given)) if windows == 0 and runs else None
    return found


async def watch(db: AsyncSession, now: datetime | None = None) -> list[Reading]:
    """This minute's watch.* readings."""
    now = now or store.now()
    state = await fan_check.load_state(db)
    switches = await fan_check.read_switches(db, state)
    on = switches[-1] if switches else None
    kept = (state.get("profiles") or {}).get(on["profile"] or "") if on else None
    recent = await store.recent(
        db, ["fan.%.rpm", GPU_FAN, CPU, GPU, HOTSPOT, r"cpu.power\_w", r"gpu0.power\_w", r"fan\_control.running"],
        LOOK_BACK)
    minutes, newest = _by_minute(recent), int(now.timestamp() // 60)
    running = recent.get(RUNNING) or []
    runs = running[0][1] != 0 if running and newest - running[0][0].timestamp() // 60 <= FRESH else None
    # While Fan Control is closed its curves decide nothing: the board and the card do
    profile = fan_curves.parse(kept["config"]) if runs is not False and kept and kept.get("config") else None
    by_rpm = {f.rpm_sensor: f for f in profile.fans if f.rpm_sensor} if profile else {}
    for fan in profile.fans if profile else ():
        if fan.on_gpu:  # the card's speed is one reading, whichever of its fans
            by_rpm.setdefault(GPU_FAN, fan)
    fans = await turning_fans(db, now)
    since = int(on["at"].timestamp() // 60) if on else 0
    # A fan's speed is held against what asked for it: these curves, with Fan Control open or closed
    # as it is now
    curves_since = fan_check.curves_since(kept) if profile else None
    other = next((at for at, value in running if (value != 0) != runs), None) if runs is not None else None
    fans_since = max(since, *(int(at.timestamp() // 60) for at in (curves_since, other) if at), 0)
    values: dict[str, float | None] = {}
    for sensor in sorted(fans):
        if newest - max((m for m in minutes if sensor in minutes[m]), default=0) > FRESH:
            continue  # silent: said as that
        # The Windows side sends at its own moment, so the newest minute may not have it yet
        its = [(m, minutes[m]) for m in sorted(minutes, reverse=True) if m > fans_since and sensor in minutes[m]]
        # Minutes in a row: after a gap (the PC asleep, the agent stopped) the count starts again
        row = [v for n, (m, v) in enumerate(its) if its[0][0] - m <= n + FRESH]
        fan, name = by_rpm.get(sensor), part_of(sensor)
        values[f"watch.stopped.{name}.at_c"] = stopped(sensor, row, fan, profile)
        values[f"watch.slow.{name}.at_c"] = slow(sensor, [v for _, v in its], fan, profile) \
            if len(row) >= 3 else None
    for part, about in PARTS.items():
        temp, power = about.readings[0], f"{'gpu0' if part == 'gpu' else part}.power_w"
        steady = [Minute(datetime.fromtimestamp(m * 60, now.tzinfo), on["profile"],
                         {temp: minutes[m][temp]}, {part: minutes[m][power]}, {})
                  for m in sorted(minutes) if m > since and newest - m <= STEADY + FRESH
                  and temp in minutes[m] and power in minutes[m]] if on else []
        if kept and kept.get("usual"):
            values[f"watch.warm.{part}.at_c"] = warmer(part, steady, kept["usual"])
    for name, minutes_silent in (await silent(db, fans, now, runs, _own(state))).items():
        values[f"watch.silent.{name}.for_min"] = minutes_silent
    if runs is not None:
        values["watch.fan_control.closed"] = float(not runs)
    if state.get("profiles"):
        current = (await morpheus.last_mode(db))["current"]
        for mode, wrong in wrong_profile(current and current["mode"], switches,
                                         set(state["profiles"])).items():
            values[f"watch.profile.{mode}.wrong"] = wrong
    still = {a.sensor: a.value for a in await db.scalars(select(MachineAlert).where(
        MachineAlert.sensor.like("watch.%"), MachineAlert.ended_at.is_(None)))}
    return [Reading(sensor, value if value is not None else still.get(sensor, 0), SOURCE)
            for sensor, value in values.items()]
