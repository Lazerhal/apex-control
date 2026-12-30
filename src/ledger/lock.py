"""One Ledger write at a time.

The register's writes (src/api/routers/ledger.py), the job that writes its figures into the docs
(src/ledger/totals.py) and `python -m src.ledger fixes --apply` (src/ledger/dashboard_fixes.py)
each read rows, work something out from them and write. They take this lock first, so none of them
works from what another is changing, and they can't wait for each other's rows in a circle.

It is a Postgres advisory lock of the transaction: it works across processes and ends with the
commit or rollback. Nothing outside Ledger takes it, and scribe-sync's own lock is the project's
row, which Ledger's writers lock after this one.
"""
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def ledger_lock(db: AsyncSession) -> None:
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext('apex.ledger'))"))
