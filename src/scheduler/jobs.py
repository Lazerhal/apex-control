"""The scheduled jobs. To add one, add a JobSpec to JOBS; to drop one, remove it.

Only the times are stored in the database, never the code: a job is looked up here by its id each
time it runs.
"""
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import tzinfo

from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from src.forge_rules import DEFAULT_MODULE

HEARTBEAT = "heartbeat"


@dataclass(frozen=True)
class JobSpec:
    id: str  # keep it: the stored times hang on it
    name: str
    description: str
    trigger: Callable[[tzinfo], CronTrigger | IntervalTrigger]  # gets APEX_TIMEZONE
    run: Callable[[], Awaitable[None]]
    timeout_seconds: int
    # How late it may still start after APEX was down. None: however late
    grace_seconds: int | None = None
    module: str = DEFAULT_MODULE
    # No event for a run that went well, for jobs that run many times a day
    quiet: bool = False


async def heartbeat() -> None:
    """Nothing to do: that the run gets recorded is the point."""


JOBS = (
    JobSpec(
        id=HEARTBEAT, name="Scheduler heartbeat",
        description="Shows the supervisor that scheduled jobs still run.",
        # Also makes the scheduler look at the clock this often, so after the PC has slept the
        # other jobs are at most this late
        trigger=lambda tz: IntervalTrigger(minutes=10, timezone=tz),
        run=heartbeat, timeout_seconds=30, quiet=True),
)
