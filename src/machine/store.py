"""Saving machine readings, and their history.

Every reading is kept for RAW_DAYS. Each complete hour is also kept as one row per sensor (lowest,
highest, average) for HOURLY_DAYS, so the Machine page can show months without keeping every
minute. The rollup job writes those hours and deletes what is past its time.
"""
import math
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, literal, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import MachineAlert, MachineReading, MachineReadingHourly
from src.machine.sensors import Reading

RAW_DAYS = 7
HOURLY_DAYS = 180
# Ended alerts are kept this long
ALERT_DAYS = 180
# A history answer has at most about this many points per sensor
MAX_POINTS = 360
ORIGIN = datetime(2000, 1, 3, tzinfo=timezone.utc)  # a Monday at 0:00, so days and weeks line up


def now() -> datetime:
    return datetime.now(timezone.utc)


async def save(db: AsyncSession, readings: list[Reading], taken_at: datetime | None = None) -> int:
    """Saves readings, all at taken_at (default: now) unless one has its own time. Commits."""
    if not readings:
        return 0
    moment = taken_at or now()
    await db.execute(insert(MachineReading), [
        {"taken_at": reading.taken_at or moment, "source": reading.source,
         "sensor": reading.sensor, "value": float(reading.value)} for reading in readings])
    await db.commit()
    return len(readings)


async def roll_up(db: AsyncSession) -> int:
    """Writes each complete hour that still has readings as one row per sensor, again if it was
    written before (a reading sent in late counts too), so however long the job did not run no
    hour is lost before prune() deletes its readings. A row is only replaced by one with at least
    as many readings: the oldest hour may have lost some to prune() since it was written. Commits.
    Returns the rows written."""
    this_hour = func.date_trunc("hour", func.now())
    hour = func.date_trunc("hour", MachineReading.taken_at).label("hour")
    rows = select(
        MachineReading.sensor, hour, func.min(MachineReading.source),
        func.min(MachineReading.value), func.max(MachineReading.value),
        func.avg(MachineReading.value), func.count(),
    ).where(MachineReading.taken_at < this_hour).group_by(MachineReading.sensor, hour)
    statement = insert(MachineReadingHourly).from_select(
        ["sensor", "hour", "source", "min_value", "max_value", "avg_value", "samples"], rows)
    statement = statement.on_conflict_do_update(
        index_elements=["sensor", "hour"],
        set_={name: statement.excluded[name]
              for name in ("source", "min_value", "max_value", "avg_value", "samples")},
        where=statement.excluded.samples >= MachineReadingHourly.samples)
    result = await db.execute(statement)
    await db.commit()
    return result.rowcount or 0


async def prune(db: AsyncSession) -> dict[str, int]:
    """Deletes readings, hours and ended alerts past their time. Commits."""
    moment = now()
    counts = {}
    for name, statement in (
            ("readings", delete(MachineReading).where(
                MachineReading.taken_at < moment - timedelta(days=RAW_DAYS))),
            ("hours", delete(MachineReadingHourly).where(
                MachineReadingHourly.hour < moment - timedelta(days=HOURLY_DAYS))),
            ("alerts", delete(MachineAlert).where(
                MachineAlert.ended_at < moment - timedelta(days=ALERT_DAYS)))):
        counts[name] = (await db.execute(statement)).rowcount or 0
    await db.commit()
    return counts


async def latest(db: AsyncSession, within: timedelta = timedelta(days=1)) -> list[MachineReading]:
    """The newest reading of each sensor that sent one within the time given."""
    query = (select(MachineReading)
             .where(MachineReading.taken_at >= now() - within)
             .order_by(MachineReading.sensor, MachineReading.taken_at.desc(), MachineReading.id.desc())
             .distinct(MachineReading.sensor))
    return list(await db.scalars(query))


async def recent(db: AsyncSession, sensors_like: list[str], within: timedelta) -> dict[str, list[tuple[datetime, float]]]:
    """Each matching sensor's readings within the time given, newest first. sensors_like are SQL
    LIKE patterns."""
    if not sensors_like:
        return {}
    match = MachineReading.sensor.like(sensors_like[0])
    for pattern in sensors_like[1:]:
        match = match | MachineReading.sensor.like(pattern)
    rows = await db.execute(
        select(MachineReading.sensor, MachineReading.taken_at, MachineReading.value)
        .where(MachineReading.taken_at >= now() - within, match)
        .order_by(MachineReading.sensor, MachineReading.taken_at.desc()))
    found: dict[str, list[tuple[datetime, float]]] = {}
    for sensor, taken_at, value in rows:
        found.setdefault(sensor, []).append((taken_at, value))
    return found


async def last_seen(db: AsyncSession) -> dict[str, datetime]:
    """When each source last sent a reading, within the time readings are kept."""
    rows = await db.execute(select(MachineReading.source, func.max(MachineReading.taken_at))
                            .group_by(MachineReading.source))
    return {source: moment for source, moment in rows}


async def sensor_last_seen(db: AsyncSession, sensor: str, value: float | None = None) -> datetime | None:
    """When the sensor last sent a reading, or last sent this value."""
    query = select(func.max(MachineReading.taken_at)).where(MachineReading.sensor == sensor)
    return await db.scalar(query if value is None else query.where(MachineReading.value == value))


async def collected_throughout(db: AsyncSession, since: datetime,
                               max_gap: timedelta = timedelta(minutes=3)) -> bool:
    """Whether APEX's own collectors (nvidia, linux) saved readings all the way from since until
    now, with no gap longer than max_gap: the PC was awake and APEX running the whole time."""
    # The newest reading of each minute, by its own time
    minute = func.date_trunc("minute", MachineReading.taken_at)
    times = list(await db.scalars(
        select(func.max(MachineReading.taken_at))
        .where(MachineReading.source.in_(("nvidia", "linux")),
               MachineReading.taken_at >= since - max_gap)
        .group_by(minute).order_by(func.max(MachineReading.taken_at))))
    before = [t for t in times if t <= since]
    if not before:
        return False
    # From the last reading at or before since, not since itself: a gap across it counts too
    points = [before[-1]] + [t for t in times if t > since] + [now()]
    return all(later - earlier <= max_gap for earlier, later in zip(points, points[1:]))


async def last_value(db: AsyncSession, sensor: str, since: datetime,
                     until: datetime) -> float | None:
    """The sensor's newest reading taken from since to until."""
    return await db.scalar(select(MachineReading.value)
                           .where(MachineReading.sensor == sensor,
                                  MachineReading.taken_at >= since, MachineReading.taken_at <= until)
                           .order_by(MachineReading.taken_at.desc(), MachineReading.id.desc())
                           .limit(1))


async def peak_since(db: AsyncSession, sensor: str, since: datetime,
                     until: datetime | None = None) -> float | None:
    query = select(func.max(MachineReading.value)).where(MachineReading.sensor == sensor,
                                                         MachineReading.taken_at >= since)
    if until is not None:
        query = query.where(MachineReading.taken_at <= until)
    return await db.scalar(query)


def bucket_seconds(hours: int, smallest: int) -> int:
    """How long one point of a history answer is: at least smallest seconds, and long enough
    that hours fit in MAX_POINTS points, in whole multiples of smallest."""
    steps = math.ceil(hours * 3600 / MAX_POINTS / smallest)
    return max(1, steps) * smallest


async def history(db: AsyncSession, sensors: list[str], hours: int) -> tuple[int, str, dict]:
    """Each sensor's readings over the last hours, as points of (start, average, lowest,
    highest), oldest first. From the raw readings while they reach back that far, else from the
    hourly rows, with the last hour or two (not rolled up yet) from the raw readings. Returns the
    length of a point in seconds, where it came from, and the points."""
    moment = now()
    since = moment - timedelta(hours=hours)
    raw = MachineReading
    if hours <= RAW_DAYS * 24:
        step, source, cutoff = bucket_seconds(hours, 60), "readings", since
    else:
        step, source = bucket_seconds(hours, 3600), "hourly"
        # The hour before this one is rolled up only at 5 past: both come from the raw readings
        cutoff = moment.replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
    width = literal(timedelta(seconds=step))
    parts = []
    if source == "hourly":
        hourly = MachineReadingHourly
        start = func.date_bin(width, hourly.hour, literal(ORIGIN)).label("start")
        parts.append(select(
            hourly.sensor, start, func.sum(hourly.avg_value * hourly.samples),
            func.sum(hourly.samples), func.min(hourly.min_value), func.max(hourly.max_value))
            .where(hourly.sensor.in_(sensors), hourly.hour >= since, hourly.hour < cutoff)
            .group_by(hourly.sensor, start))
    start = func.date_bin(width, raw.taken_at, literal(ORIGIN)).label("start")
    parts.append(select(
        raw.sensor, start, func.sum(raw.value), func.count(), func.min(raw.value), func.max(raw.value))
        .where(raw.sensor.in_(sensors), raw.taken_at >= max(since, cutoff))
        .group_by(raw.sensor, start))
    # A point that falls on both sides of the cutoff gets the readings of both
    merged: dict[tuple, list] = {}
    for part in parts:
        for sensor, began, total, count, low, high in await db.execute(part):
            if not count:
                continue
            known = merged.setdefault((sensor, began), [0.0, 0, low, high])
            known[0] += total
            known[1] += count
            known[2], known[3] = min(known[2], low), max(known[3], high)
    points: dict[str, list] = {sensor: [] for sensor in sensors}
    for (sensor, began), (total, count, low, high) in sorted(merged.items()):
        points[sensor].append((began, round(total / count, 2), low, high))
    return step, source, points
