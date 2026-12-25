import asyncio
import sys

from src.service_ingest.run import _main

sys.exit(asyncio.run(_main()))
