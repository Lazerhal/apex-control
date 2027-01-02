"""The bodies and answers of /api/images (src/api/routers/images.py). Kept apart from schemas.py."""
import uuid
from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field

from src.api.schemas import ProjectKeyRef, RequestModel, TaskBoardProject
from src.images import MAX_PROMPT, MAX_SEED, MOST_AT_ONCE

ImageShape = Literal["square", "landscape", "wide", "portrait"]


class ImageRequest(RequestModel):
    prompt: str = Field(min_length=1, max_length=MAX_PROMPT)
    project: Optional[ProjectKeyRef] = None
    shape: ImageShape = "square"
    count: int = Field(1, ge=1, le=MOST_AT_ONCE)
    # The same seed, prompt and shape give the same image. Left out: a new one
    seed: Optional[int] = Field(None, ge=0, le=MAX_SEED)


class ImageItem(BaseModel):
    id: uuid.UUID
    created_at: datetime
    project: Optional[TaskBoardProject]
    prompt: str
    shape: ImageShape
    width: int
    height: int
    seed: int
    status: Literal["waiting", "making", "made", "failed"]
    error: Optional[str]      # why it failed
    made_at: Optional[datetime]
    seconds: Optional[float]  # how long it took to make
    model: str
    requested_by: str


class ImageList(BaseModel):
    on: bool                    # IMAGE_GENERATION
    waiting: int                # of every project, with the one being made
    why_waiting: Optional[str]  # why they aren't made yet, in words; None: one is being made
    total: int                  # with this project filter
    stored_bytes: int           # of every project's images
    images: list[ImageItem]     # the newest first
