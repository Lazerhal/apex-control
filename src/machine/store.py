"""Saving machine readings, and their history.

Every reading is kept for RAW_DAYS. Each complete hour is also kept as one row per sensor (lowest,
highest, average) for HOURLY_DAYS, so the Machine page can show months without keeping every
minute. The rollup job writes those hours and deletes what is past its time.
"""
import math
from datetime import datetime, timedelta, timezone

from sqlalchemy import Float, cast, delete, func, literal, select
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
    """Writes each complete hour whose readings are all still kept as one row per sensor, again if
    it was written before (a reading sent in late counts too), so however long the job did not run
    no hour is lost before prune() deletes its readings. Commits. Returns the rows written."""
    this_hour = func.date_trunc("hour", func.now())
    # The oldest hour may have lost readings to prune() already: it was written before that
    first_hour = func.date_trunc("hour", func.now() - timedelta(days=RAW_DAYS)) + timedelta(hours=1)
    hour = func.date_trunc("hour", MachineReading.taken_at).label("hour")
    rows = select(
        MachineReading.sensor, hour, func.min(MachineReading.source),
        func.min(MachineReading.value), func.max(MachineReading.value),
        func.avg(MachineReading.value), func.count(),
    ).where(MachineReading.taken_at >= first_hour,
            MachineReading.taken_at < this_hour).group_by(MachineReading.sensor, hour)
    statement = insert(MachineReadingHourly).from_select(
        ["sensor", "hour", "source", "min_value", "max_value", "avg_value", "samples"], rows)
    statement = statement.on_conflict_do_update(
        index_elements=["sensor", "hour"],
        set_={name: statement.excluded[name]
              for name in ("source", "min_value", "max_value", "avg_value", "samples")})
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


async def sensor_last_seen(db: AsyncSession, sensor: str) -> datetime | None:
    return await db.scalar(select(func.max(MachineReading.taken_at))
                           .where(MachineReading.sensor == sensor))


async def was_reading(db: AsyncSession, moment: datetime,
                      within: timedelta = timedelta(minutes=2)) -> bool:
    """Whether any reading was saved within a couple of minutes of moment: APEX was running then."""
    return bool(await db.scalar(select(func.count()).select_from(
        select(MachineReading.id).where(MachineReading.taken_at.between(
            moment - within, moment + within)).limit(1).subquery())))


def bucket_seconds(hours: int, smallest: int) -> int:
    """How long one point of a history answer is: at least smallest seconds, and long enough
    that hours fit in MAX_POINTS points, in whole multiples of smallest."""
    steps = math.ceil(hours * 3600 / MAX_POINTS / smallest)
    return max(1, steps) * smallest


async def history(db: AsyncSession, sensors: list[str], hours: int) -> tuple[int, str, dict]:
    """Each sensor's readings over the last hours, as points of (start, average, lowest,
    highest), oldest first. From the raw readings while they reach back that far, else from the
    hourly rows. Returns the length of a point in seconds, where it came from, and the points."""
    since = now() - timedelta(hours=hours)
    if hours <= RAW_DAYS * 24:
        step = bucket_seconds(hours, 60)
        table, moment, source = MachineReading, MachineReading.taken_at, "readings"
        average, lowest, highest = (func.avg(MachineReading.value), func.min(MachineReading.value),
                                    func.max(MachineReading.value))
    else:
        step = bucket_seconds(hours, 3600)
        table, moment, source = MachineReadingHourly, MachineReadingHourly.hour, "hourly"
        # Each hour counts as many times as it had readings
        average = (func.sum(MachineReadingHourly.avg_value * MachineReadingHourly.samples)
                   / cast(func.sum(MachineReadingHourly.samples), Float))
        lowest, highest = func.min(MachineReadingHourly.min_value), func.max(MachineReadingHourly.max_value)
    start = func.date_bin(literal(timedelta(seconds=step)), moment, literal(ORIGIN)).label("start")
    rows = await db.execute(
        select(table.sensor, start, average, lowest, highest)
        .where(table.sensor.in_(sensors), moment >= since)
        .group_by(table.sensor, start).order_by(table.sensor, start))
    points: dict[str, list] = {sensor: [] for sensor in sensors}
    for sensor, began, avg, low, high in rows:
        points[sensor].append((began, round(avg, 2), low, high))
    return step, source, points
