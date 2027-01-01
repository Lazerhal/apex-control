"""What the prompt archive's API takes and answers (src/scribe/prompt_archive.py)."""
import uuid
from datetime import datetime
from typing import Annotated, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.api.routers.integrations import web_link
from src.api.schemas import ProjectKeyRef, RequestModel, TaskBoardProject
from src.scribe.prompt_rules import (
    KINDS, MAX_LINK, MAX_MODEL, MAX_NOTE, MAX_PROMPT, MAX_PROVIDER, MAX_RESULT, MAX_TAG, MAX_TAGS,
    MAX_TITLE, SOURCES)

PromptKind = Literal[KINDS]
PromptSource = Literal[SOURCES]
Tag = Annotated[str, Field(max_length=MAX_TAG, pattern=r"^[^,]*$")]


class PromptFields(RequestModel):
    """What Hunter may set on an entry."""
    model_config = ConfigDict(extra="forbid")

    title: str = Field(default=None, max_length=MAX_TITLE)
    kind: PromptKind = Field(default=None)
    prompt: str = Field(default=None, max_length=MAX_PROMPT)
    result: Optional[str] = Field(default=None, max_length=MAX_RESULT)
    link: Optional[str] = Field(default=None, max_length=MAX_LINK)
    project: Optional[ProjectKeyRef] = None
    model: Optional[str] = Field(default=None, max_length=MAX_MODEL)
    provider: Optional[str] = Field(default=None, max_length=MAX_PROVIDER)
    rating: Optional[int] = Field(default=None, ge=1, le=5)
    note: Optional[str] = Field(default=None, max_length=MAX_NOTE)
    tags: list[Tag] = Field(default=None, max_length=MAX_TAGS)

    @field_validator("title", "prompt")
    @classmethod
    def not_blank(cls, value):
        value = value.strip()
        if not value:
            raise ValueError("cannot be blank")
        return value

    @field_validator("result", "model", "provider", "note")
    @classmethod
    def blank_is_none(cls, value):
        return (value.strip() or None) if value is not None else None

    @field_validator("link")
    @classmethod
    def web_address(cls, value):
        if value is None or not value.strip():
            return None
        if (link := web_link(value)) is None:
            raise ValueError("must be a web address (https://...)")
        return link

    @field_validator("tags")
    @classmethod
    def tags_cleaned(cls, value):
        # As typed: Scribe looks for keys in them before it makes them small letters
        return [tag for tag in (t.strip() for t in value) if tag]


class PromptCreate(PromptFields):
    # Left out: the prompt's first line
    title: Optional[str] = Field(default=None, max_length=MAX_TITLE)
    kind: PromptKind = "other"
    prompt: str = Field(max_length=MAX_PROMPT)
    tags: list[Tag] = Field(default_factory=list, max_length=MAX_TAGS)

    @field_validator("title", "prompt")
    @classmethod
    def not_blank(cls, value, info):
        value = (value or "").strip()
        if not value and info.field_name == "prompt":
            raise ValueError("cannot be blank")
        return value or None


class PromptUpdate(PromptFields):
    """Only the fields sent change; title, kind, prompt and tags cannot be null."""


class PromptItem(BaseModel):
    """One entry on the list, its long texts cut to a preview."""
    id: uuid.UUID
    source: PromptSource
    source_ref: Optional[str]  # GGD-14, for a Forge request
    kind: PromptKind
    title: str
    prompt_preview: str
    result_preview: Optional[str]
    link: Optional[str]
    project: Optional[TaskBoardProject]
    model: Optional[str]
    provider: Optional[str]
    # True: it ran on a subscription, so cost_usd is the list price and nothing was paid
    on_a_plan: bool
    fallback_reason: Optional[str]
    tries: Optional[int]
    pr_commits: Optional[int]
    input_tokens: Optional[int]
    output_tokens: Optional[int]
    cost_usd: Optional[float]
    duration_ms: Optional[int]
    rating: Optional[int]
    note: Optional[str]
    tags: list[str]
    used_count: int
    last_used_at: Optional[datetime]
    redacted: bool  # something shaped like a key or token was taken out
    result_pending: bool  # its PR is still to be read
    worked_at: datetime


class PromptDetail(PromptItem):
    prompt: str
    result: Optional[str]


class ModelRouting(BaseModel):
    """What one model did of one kind of work, among the entries."""
    kind: PromptKind
    model: str
    kept: int
    builds: int  # Forge builds whose tries and commits are known, and of those:
    first_time: int  # built at the first try and merged with no commit after it
    rating: Optional[float]
    cost_usd: Optional[float]  # the median
    on_a_plan: bool


class PromptList(BaseModel):
    items: list[PromptItem]
    total: int  # that match, past the limit too
    routing: list[ModelRouting]  # over the whole archive, whatever the filters


class KeptReport(BaseModel):
    entry: PromptDetail
    created: bool  # False: it was in the archive already
