"""What /api/ideas/{id}/spec takes and answers (src/idea_spec.py)."""
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from src import idea_spec
from src.api.schemas import IdeaBuildFiled, RequestModel


def _trimmed(value: str) -> str:
    if not value.strip():
        raise ValueError("cannot be blank")
    return value.strip()


class SpecChange(RequestModel):
    """Hunter's own text for the spec."""
    model_config = ConfigDict(extra="forbid")

    text: str = Field(max_length=idea_spec.MAX_SPEC_CHARS)
    base: int = Field(ge=1)  # the version he started from

    trimmed = field_validator("text")(_trimmed)


class SpecApprove(RequestModel):
    model_config = ConfigDict(extra="forbid")

    version: int = Field(ge=1)  # the one he read


class SpecRedraft(RequestModel):
    model_config = ConfigDict(extra="forbid")

    # What to change in the spec there is. None: a new draft from the idea as it is now
    comment: Optional[str] = Field(default=None, max_length=idea_spec.MAX_COMMENT_CHARS)
    # The version he was looking at. None: whichever is the newest
    base: Optional[int] = Field(default=None, ge=1)

    @field_validator("comment")
    @classmethod
    def trimmed(cls, value):
        return value if value is None else _trimmed(value)


class SpecRedraftFiled(IdeaBuildFiled):
    base: int  # the version that is changed, or that the new one comes after
    reopened: bool  # it was approved, and waits for Hunter's approval again


class SpecVersion(BaseModel):
    number: int
    by: Literal["model", "hunter"]
    at: Optional[str]  # None: from before versions were kept
    comment: Optional[str]  # what Hunter asked for, when the model drafted it again


class SpecVersionText(SpecVersion):
    text: str


class SpecRequest(BaseModel):
    """A draft that was asked for and isn't there yet."""
    key: str
    level: str
    approved: bool  # False: it waits for Hunter's OK. True: for the local model
    comment: Optional[str]


class IdeaSpec(BaseModel):
    """An idea's spec, where it stands, and the versions before it."""
    idea_ref: str
    idea_status: str
    state: Literal["none", "ready", "approved"]
    closed: bool  # the idea has moved on: its spec can't be changed or approved any more
    now: Optional[SpecVersionText]
    missing: list[str]  # the sections with nothing under them
    approved_at: Optional[str]
    earlier: list[SpecVersion]  # newest first
    request: Optional[SpecRequest]
