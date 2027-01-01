"""Keeps semantic_chunks in step with what there is to search (sources.py).

Each run reads every item, and only sends the model what is new or changed since it was indexed.
Items that are gone are taken out. A long item is stored in pieces, each with its own vector, and
all its pieces are replaced in one commit, so an item is either indexed whole or not at all. A run
that stops early (a /gpu hold, the job's time limit) keeps what it did; the next one goes on.
"""
import hashlib
import logging
from collections import deque
from dataclasses import dataclass

from sqlalchemy import delete, func, select, text, tuple_
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import Project, SemanticChunk
from src.llm import GpuBusyError, GpuHeldError, ProviderError
from src.semantic.embedder import Embedder, pieces, worded
from src.semantic.sources import Item, read_items

logger = logging.getLogger(__name__)

BATCH_PIECES = 32   # sent in one call. Between two calls a question from Hunter gets its turn
# Raise it when how an item is cut up or worded changes: everything is then indexed again
FORMAT = 1
# After this many single items in a row that the model gave nothing for, it is asked for a plain
# text: if that fails too the model is down, and the run stops
GIVE_UP_AFTER, PROBE = 3, "test"
DELETE_AT_ONCE = 1_000


class SemanticError(Exception):
    """The index or a search can't work. The message is safe to show and to store."""


class AlreadyRunning(SemanticError):
    """Another index run is going."""


class NotSetUpError(SemanticError):
    """APEX's Postgres has no pgvector, or nothing was indexed yet."""


@dataclass
class Outcome:
    items: int = 0      # all there are
    indexed: int = 0
    removed: int = 0
    failed: int = 0
    left: int = 0       # for the next run
    stopped: str | None = None  # why it left them
    error: str | None = None    # the last one


async def require_pgvector(db: AsyncSession, create: bool = False) -> None:
    """Raises unless vectors can be compared in this database. create: adds the extension when the
    server has it and the database doesn't yet, so no migration ever depends on it."""
    row = (await db.execute(text(
        "SELECT installed_version FROM pg_available_extensions WHERE name = 'vector'"))).first()
    if row is None:
        raise NotSetUpError("APEX's Postgres has no pgvector (README: Semantic search)")
    if row.installed_version:
        return
    if not create:
        raise NotSetUpError("nothing is indexed yet: run python -m src.semantic index")
    try:
        await db.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        await db.commit()
    except DBAPIError as e:
        await db.rollback()
        raise SemanticError("pgvector could not be added to the database "
                            f"({type(e.orig).__name__})") from None


def content_hash(item: Item) -> str:
    return hashlib.sha256(
        f"{FORMAT}\n{item.project_id}\n{item.fingerprint}".encode()).hexdigest()


async def update_index(embedder: Embedder, session_factory=None) -> Outcome:
    """One run. Raises NotSetUpError without pgvector, and AlreadyRunning while another run goes."""
    if session_factory is None:
        from src.db.session import AsyncSessionLocal as session_factory
    async with session_factory() as holder:
        # One run at a time, the job's or a hand run's: held by this connection's transaction,
        # which nothing else uses, until the run ends however it ends. Idle like this it holds no
        # snapshot, so vacuum goes on
        if not await holder.scalar(text(
                "SELECT pg_try_advisory_xact_lock(hashtext('apex.semantic_index'))")):
            raise AlreadyRunning("another index run is going")
        async with session_factory() as db:
            await require_pgvector(db, create=True)
            items = await read_items(db)
            hashes = {(i.kind, i.id): content_hash(i) for i in items}
            stored = {(kind, item_id): (hash_, model) for kind, item_id, hash_, model in
                      await db.execute(select(
                          SemanticChunk.kind, SemanticChunk.item_id, SemanticChunk.content_hash,
                          SemanticChunk.model).where(SemanticChunk.piece == 0))}
            gone = [key for key in stored if key not in hashes]
            for start in range(0, len(gone), DELETE_AT_ONCE):
                await db.execute(delete(SemanticChunk).where(
                    tuple_(SemanticChunk.kind, SemanticChunk.item_id)
                    .in_(gone[start:start + DELETE_AT_ONCE])))
            await db.commit()
        outcome = Outcome(items=len(items), removed=len(gone))
        changed = [(i, pieces(i.text)) for i in items
                   if stored.get((i.kind, i.id)) != (hashes[(i.kind, i.id)], embedder.model)]
        await _index(changed, embedder, session_factory, outcome)
    return outcome


async def _index(changed: list[tuple[Item, list[str]]], embedder: Embedder, session_factory,
                 outcome: Outcome) -> None:
    """Indexes the items in batches. A batch the model gives nothing for is tried again one item
    at a time, so one odd text can't keep the others out."""
    queue, in_a_row = deque(_batches(changed)), 0
    while queue:
        batch = queue.popleft()
        try:
            vectors = await embedder.texts([worded(item.title, piece)
                                            for item, cut in batch for piece in cut])
        except (GpuHeldError, GpuBusyError) as e:
            outcome.stopped = str(e)
            break
        except ProviderError as e:
            if len(batch) > 1:
                queue.extendleft([one] for one in reversed(batch))
                continue
            outcome.failed += 1
            outcome.error = str(e)
            in_a_row += 1
            if in_a_row >= GIVE_UP_AFTER:
                # The items or the model? They come first in the next run too, so going by them
                # alone could keep all that follow out for good
                try:
                    await embedder.texts([PROBE])
                except ProviderError as down:
                    outcome.stopped = str(down)
                    break
                in_a_row = 0
            continue
        in_a_row = 0
        async with session_factory() as db:
            outcome.indexed += await _store(db, batch, vectors, embedder.model)
    outcome.left = len(changed) - outcome.indexed - outcome.failed


def _batches(changed):
    batch, size = [], 0
    for item, cut in changed:
        if batch and size + len(cut) > BATCH_PIECES:
            yield batch
            batch, size = [], 0
        batch.append((item, cut))
        size += len(cut)
    if batch:
        yield batch


async def _store(db: AsyncSession, batch, vectors, model: str) -> int:
    """Replaces the items' pieces, in one commit. How many items were stored: one whose project
    was removed meanwhile is left to the next run."""
    named = {item.project_id for item, _ in batch if item.project_id}
    there = set((await db.scalars(select(Project.id).where(Project.id.in_(named))
                                  .with_for_update(read=True, key_share=True))).all())
    vector, count = iter(vectors), 0
    for item, cut in batch:
        rows = [(n, piece, next(vector)) for n, piece in enumerate(cut)]
        if item.project_id and item.project_id not in there:
            continue
        await db.execute(delete(SemanticChunk).where(SemanticChunk.kind == item.kind,
                                                     SemanticChunk.item_id == item.id))
        db.add_all(SemanticChunk(
            kind=item.kind, item_id=item.id, piece=n, project_id=item.project_id,
            title=item.title, content=piece, content_hash=content_hash(item), model=model,
            embedding=embedding) for n, piece, embedding in rows)
        count += 1
    await db.commit()
    return count


async def index_state(db: AsyncSession, model: str) -> tuple[int, object]:
    """How many items can be found now, and when the newest was indexed."""
    return (await db.execute(select(func.count(), func.max(SemanticChunk.indexed_at)).where(
        SemanticChunk.piece == 0, SemanticChunk.model == model))).one()


async def indexed_as_is(db: AsyncSession, model: str) -> set:
    """The ids of the items whose vectors are of what they say now. For a use that acts on a match
    without a look at both items."""
    stored = dict((await db.execute(select(SemanticChunk.item_id, SemanticChunk.content_hash).where(
        SemanticChunk.piece == 0, SemanticChunk.model == model))).tuples().all())
    return {item.id for item in await read_items(db) if stored.get(item.id) == content_hash(item)}


async def run_job() -> str | None:
    """The semantic-index job. Fails when the model gave nothing for an item, so the supervisor
    says so; a run that a hold or other GPU work kept from finishing is no failure."""
    from src.config import get_settings
    from src.scheduler.jobs import SKIPPED
    settings = get_settings()
    if not settings.semantic_search:
        return SKIPPED
    try:
        outcome = await update_index(Embedder.for_index(settings))
    except (NotSetUpError, AlreadyRunning) as e:  # AlreadyRunning: the nightly GPU backlog's, say
        logger.info("Semantic index: %s", e)
        return SKIPPED
    if outcome.indexed or outcome.removed or outcome.left:
        logger.info("Semantic index: %s", outcome)
    if outcome.failed:
        raise SemanticError(f"{outcome.failed} item(s) could not be indexed: {outcome.error}")
