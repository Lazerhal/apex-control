"""Semantic search (src/semantic) for the dashboard and Austin: what APEX holds about every project,
found by meaning."""
import uuid
from datetime import datetime
from functools import lru_cache
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.schemas import ProjectKeyRef, RequestModel, TaskBoardProject
from src.config import get_settings
from src.db.models import Project
from src.db.session import get_db
from src.llm import GpuBusyError, GpuHeldError, ProviderError
from src.semantic.embedder import Embedder
from src.semantic.index import SemanticError, index_state, require_pgvector
from src.semantic.search import LIMIT, closest
from src.semantic.sources import KINDS

router = APIRouter(prefix="/api/search", tags=["search"])


class SearchRequest(RequestModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=2_000)
    kinds: Optional[list[Literal[KINDS]]] = Field(default=None, min_length=1, max_length=len(KINDS))
    project: Optional[ProjectKeyRef] = None
    limit: int = Field(default=LIMIT, ge=1, le=50)

    @field_validator("query")
    @classmethod
    def query_has_words(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value.strip()


class SearchHit(BaseModel):
    kind: str
    id: uuid.UUID
    project: Optional[TaskBoardProject]
    title: str
    # The piece of the item that is closest to the question
    excerpt: str
    # Cosine similarity: 1 is the same meaning. The closest items come back even when none fits
    score: float


class SearchResponse(BaseModel):
    hits: list[SearchHit]
    # What there was to find: how many items are indexed, and when the newest was
    indexed: int
    indexed_at: Optional[datetime]


@lru_cache()
def get_embedder() -> Embedder:
    return Embedder.for_search(get_settings())


@router.post("", response_model=SearchResponse)
async def search(data: SearchRequest, db: AsyncSession = Depends(get_db),
                 embedder: Embedder = Depends(get_embedder)):
    """The items closest in meaning to the query, the closest first. A POST, so that what is
    searched for stays out of the access log. 503 while search is off, not set up or the GPU is
    not free."""
    if not get_settings().semantic_search:
        raise HTTPException(status_code=503, detail="Semantic search is off (SEMANTIC_SEARCH)")
    project_id = None
    if data.project:
        project_id = await db.scalar(select(Project.id).where(
            Project.key == data.project, Project.deleted_at.is_(None)))
        if project_id is None:
            raise HTTPException(status_code=404, detail=f"No project with key {data.project}")
    try:
        await require_pgvector(db)  # before the GPU is asked for anything
        await db.commit()  # gives the connection back while the model works
        vector = await embedder.question(data.query)
        hits = await closest(db, vector, embedder.model, kinds=data.kinds, project_id=project_id,
                             limit=data.limit)
    except (SemanticError, GpuHeldError, GpuBusyError) as e:
        raise HTTPException(status_code=503, detail=f"Search can't run now: {e}")
    except ProviderError as e:
        raise HTTPException(status_code=502, detail=f"Search got no answer from the model: {e}")
    ids = {hit.project_id for hit in hits if hit.project_id}
    projects = {p.id: p for p in (await db.scalars(select(Project).where(Project.id.in_(ids))))}
    count, newest = await index_state(db, embedder.model)
    return SearchResponse(
        hits=[SearchHit(kind=hit.kind, id=hit.item_id, title=hit.title, excerpt=hit.content,
                        project=projects.get(hit.project_id), score=round(hit.score, 4))
              for hit in hits],
        indexed=count, indexed_at=newest)
