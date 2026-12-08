"""python -m src.forge_worker: runs the Forge worker until stopped (SIGTERM or Ctrl+C)."""
import asyncio
import logging
import signal

from sqlalchemy.ext.asyncio import create_async_engine

from src.forge_worker.settings import WorkerSettings
from src.forge_worker.worker import Worker

logger = logging.getLogger("src.forge_worker")


async def main() -> None:
    settings = WorkerSettings()
    url = settings.database_url.replace("postgresql://", "postgresql+asyncpg://", 1)
    engine = create_async_engine(url, pool_pre_ping=True, pool_size=3, max_overflow=2)
    task = asyncio.current_task()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        # A job in progress is recorded as failed and its Claude Code run stopped
        loop.add_signal_handler(sig, task.cancel)
    try:
        await Worker(settings, engine).run_forever()
    except asyncio.CancelledError:
        logger.info("Forge worker stopped")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(main())
