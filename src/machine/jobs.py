"""The scheduled jobs of the machine readings and of Morpheus (listed in src/scheduler/jobs.py)."""
import logging

from src.config import get_settings
from src.db.session import AsyncSessionLocal
from src.machine import alerts, fan_watch, store
from src.machine.collect import CollectorError, collect

logger = logging.getLogger(__name__)


async def take_readings() -> None:
    """Every minute: read the machine, save it, start and end alerts and send their messages.
    Raises (so the job counts as failed, and the supervisor says so) when a collector that should
    work did not, or a message could not be sent; what could be done is done first."""
    settings = get_settings()
    if not settings.machine_monitor:
        return
    readings, problems = await collect(settings.machine_disk_list)
    async with AsyncSessionLocal() as db:
        await store.save(db, readings)
        if settings.fan_check:
            try:
                await store.save(db, await fan_watch.watch(db))
            except Exception as e:  # the alerts on the readings themselves still go out
                await db.rollback()
                logger.exception("The fan watch failed")
                problems.append(f"the fan watch failed ({type(e).__name__})")
        if settings.machine_alerts:
            await alerts.evaluate(db)
            if unsent := await alerts.tell_all(db):
                problems.append(f"{unsent} alert message(s) could not be sent")
    if problems:
        for problem in problems:
            logger.warning("Machine readings: %s", problem)
        raise CollectorError("; ".join(problems))


async def morpheus_actions() -> None:
    """Every minute: carries out the approved Morpheus requests (src/machine/morpheus.py).
    Nothing to do while APEX_MORPHEUS_KEY is not set."""
    from src.machine import morpheus
    if not morpheus.configured():
        return
    async with AsyncSessionLocal() as db:
        counts = await morpheus.carry_out_approved(db)
    if counts["ok"] or counts["failed"]:
        logger.info("Morpheus requests: %s", counts)


async def keep_history() -> None:
    """Every hour: write the last hours as hourly rows, and delete what is past its time."""
    async with AsyncSessionLocal() as db:
        await store.roll_up(db)
        counts = await store.prune(db)
    logger.info("Machine history: deleted %s", counts)
