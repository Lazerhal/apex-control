"""The search: which indexed items are closest in meaning to a vector or to another item.

    vector = await embedder.question("checkout breaks on phones")   # or embedder.item(title, body)
    hits = await closest(db, vector, embedder.model, kinds=["finding"])

Ask the embedder first and open the session after: the model may have to wait for the GPU.

Every vector is compared (no approximate index): that finds the true closest ones, also with
filters, and takes milliseconds for the few thousand pieces APEX has. A score is the cosine
similarity, 1 for the same meaning. What counts as close enough depends on the use, so callers set
min_score; the scores of real items decide it, not a guess here.

A deleted project or idea is gone from the results at once. Any other item changed or removed since
the last index run is found as it was: a caller that acts on a hit reads the item itself first.
"""
import uuid
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from src.semantic.index import require_pgvector
from src.semantic.sources import SOURCES

LIMIT = 10


@dataclass(frozen=True)
class Hit:
    kind: str           # one of KINDS in sources.py
    item_id: uuid.UUID
    project_id: uuid.UUID | None
    title: str
    content: str        # the piece of it that is closest
    score: float


_SQL = """
WITH scored AS (
    SELECT c.kind, c.item_id, c.title, c.content,
           {project} AS project_id,
           1 - (CAST(c.embedding AS vector) <=> CAST(q.embedding AS vector)) AS score
    FROM semantic_chunks c
    CROSS JOIN ({query}) q
    LEFT JOIN projects p ON p.id = c.project_id
    WHERE c.model = :model
      AND (p.deleted_at IS NULL OR c.kind = ANY(CAST(:outliving AS text[])))
      AND NOT (c.kind = 'idea' AND EXISTS (
          SELECT 1 FROM ideas i WHERE i.id = c.item_id AND i.deleted_at IS NOT NULL))
      {filters}
), best AS (
    SELECT DISTINCT ON (kind, item_id) * FROM scored ORDER BY kind, item_id, score DESC
)
SELECT * FROM best ORDER BY score DESC, kind, item_id LIMIT :limit
"""
# As in read_items: these stay when their project is deleted, without it, also for the filters
_PROJECT = "CASE WHEN p.deleted_at IS NULL THEN c.project_id END"
_OUTLIVING =[kind for kind, source in SOURCES.items() if source.outlives_project]
_A_VECTOR ="SELECT CAST(:vector AS real[]) AS embedding"
_AN_ITEM = ("SELECT embedding FROM semantic_chunks "
            "WHERE kind = :of_kind AND item_id = :of_id AND model = :model")


async def _search(db: AsyncSession, query: str, values: dict, model: str, *,
                  kinds: list[str] | None = None, project_id: uuid.UUID | None = None,
                  not_project_id: uuid.UUID | None = None,
                  item_ids: list[uuid.UUID] | None = None, limit: int = LIMIT,
                  min_score: float | None = None) -> list[Hit]:
    await require_pgvector(db)
    filters, values = [], {**values, "model": model, "limit": limit, "outliving": _OUTLIVING}
    if "of_id" in values:
        filters.append("AND NOT (c.kind = :of_kind AND c.item_id = :of_id)")
    if kinds is not None:
        filters.append("AND c.kind = ANY(CAST(:kinds AS text[]))")
        values["kinds"] = list(kinds)
    if project_id is not None:
        filters.append(f"AND {_PROJECT} = :project_id")
        values["project_id"] = project_id
    if not_project_id is not None:
        filters.append(f"AND {_PROJECT} IS DISTINCT FROM CAST(:not_project_id AS uuid)")
        values["not_project_id"] = not_project_id
    if item_ids is not None:
        filters.append("AND c.item_id = ANY(CAST(:item_ids AS uuid[]))")
        values["item_ids"] = list(item_ids)
    rows = await db.execute(text(_SQL.format(query=query, project=_PROJECT,
                                             filters=" ".join(filters))), values)
    return [Hit(**row) for row in rows.mappings()
            if min_score is None or row["score"] >= min_score]


async def closest(db: AsyncSession, vector: list[float], model: str, **filters) -> list[Hit]:
    """The items closest to a vector of this model, the closest first.

    filters: kinds, project_id (only this project's), not_project_id (only what is not this
    project's), item_ids (only these), limit and min_score."""
    return await _search(db, _A_VECTOR, {"vector": vector}, model, **filters)


async def similar_items(db: AsyncSession, model: str, kind: str, item_id: uuid.UUID,
                        **filters) -> list[Hit]:
    """The items closest to an indexed one, without it; filters as in closest(). Uses the stored
    vectors, so it needs no GPU. Nothing for an item that is not indexed yet. Of two long items the
    two closest pieces count, so a shared part is found wherever it stands in either."""
    return await _search(db, _AN_ITEM, {"of_kind": kind, "of_id": item_id}, model, **filters)
