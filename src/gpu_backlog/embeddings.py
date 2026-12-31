"""Keeps semantic search's vectors fit for use: once a night, before the sample jobs.

The hourly semantic-index job adds what is new or changed, and stops while the PC is in use. What
that left is done here. And vectors only compare with ones made by the same model: when the model
behind the name was changed (a new `ollama pull`, another size), the ones there are no longer fit
the ones made from then on, without anything failing. So a few are made again and compared; when
they came out different, all of them are made again, over as many nights as that takes. The old ones
stay in use until each is replaced.
"""
import logging
import math

from sqlalchemy import func, select, update

from src.db.models import SemanticChunk
from src.semantic.embedder import Embedder, worded
from src.semantic.index import Outcome, require_pgvector, update_index

logger = logging.getLogger(__name__)

CHECKED = 8
# How alike two vectors of the same text are (1: the same). The same model gives 0.999 and up
SAME = 0.98
STALE = ""  # as content_hash: the item is indexed again, as if it had changed


def alike(a: list[float], b: list[float]) -> float:
    """The cosine of the two, or 0 when they can't be compared."""
    size = math.hypot(*a) * math.hypot(*b)
    return sum(x * y for x, y in zip(a, b)) / size if size and len(a) == len(b) else 0.0


async def model_changed(embedder: Embedder, session_factory) -> bool:
    """Whether the model now gives other vectors for texts it was given before."""
    async with session_factory() as db:
        chunks = (await db.scalars(
            select(SemanticChunk).where(SemanticChunk.model == embedder.model,
                                        SemanticChunk.content_hash != STALE)
            .order_by(func.random()).limit(CHECKED))).all()
    if not chunks:
        return False
    vectors = await embedder.texts([worded(c.title, c.content) for c in chunks])
    different = sum(alike(c.embedding, v) < SAME for c, v in zip(chunks, vectors))
    return different > len(chunks) / 2


async def refresh(embedder: Embedder, session_factory=None) -> Outcome:
    """Raises NotSetUpError without pgvector, SemanticError while the hourly job runs, and
    ProviderError when the model doesn't answer the check."""
    if session_factory is None:
        from src.db.session import AsyncSessionLocal as session_factory
    async with session_factory() as db:
        await require_pgvector(db, create=True)
    if await model_changed(embedder, session_factory):
        logger.warning("%s gives other vectors than before: all are made again", embedder.model)
        async with session_factory() as db:
            await db.execute(update(SemanticChunk).where(SemanticChunk.model == embedder.model)
                             .values(content_hash=STALE))
            await db.commit()
    return await update_index(embedder, session_factory)
