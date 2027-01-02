"""python -m src.forge_worker: runs the Forge worker until stopped (SIGTERM or Ctrl+C)."""
import asyncio
import logging
import signal
import sys

from sqlalchemy.ext.asyncio import create_async_engine

from src import log_safety
from src.forge_worker.runner import redact
from src.forge_worker.settings import WorkerSettings
from src.forge_worker.worker import Worker

logger = logging.getLogger("src.forge_worker")

# Exit status for a setup the worker cannot run with; systemd does not restart on it
EXIT_BAD_SETUP = 78


async def main() -> int:
    settings = WorkerSettings()
    url = settings.database_url.replace("postgresql://", "postgresql+asyncpg://", 1)
    engine = create_async_engine(url, hide_parameters=True, pool_pre_ping=True, pool_size=3, max_overflow=2)
    worker = Worker(settings, engine)
    # Before any request is claimed: an unusable Claude Code would fail every one of them
    if problem := (await worker.claude_problem() or await worker.git_identity_problem()
                   or await worker.github_login_problem()):
        logger.error("Forge worker not started: %s", redact(problem))
        await engine.dispose()
        return EXIT_BAD_SETUP
    task = asyncio.current_task()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        # A job in progress is recorded as failed and its Claude Code run stopped
        loop.add_signal_handler(sig, task.cancel)
    try:
        await worker.run_forever()
    except asyncio.CancelledError:
        logger.info("Forge worker stopped")
    finally:
        await engine.dispose()
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    log_safety.install()
    sys.exit(asyncio.run(main()))
