"""What /api/ventures takes and answers (src/ventures)."""
import uuid
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.api.schemas import RequestModel
from src.ventures.base import Line
from src.ventures.drafts import MAX_SUBJECT, MAX_TEXT, Handed, Source, State


class DraftChange(RequestModel):
    """Hunter's own words. What is left out stays."""
    model_config = ConfigDict(extra="forbid")

    text: Optional[str] = Field(default=None, max_length=MAX_TEXT)
    subject: Optional[str] = Field(default=None, max_length=MAX_SUBJECT)
    # The version he was looking at. None: whichever it is now
    base: Optional[int] = Field(default=None, ge=1)

    @field_validator("text", "subject")
    @classmethod
    def trimmed(cls, value):
        if value is not None and not value.strip():
            raise ValueError("cannot be blank")
        return value if value is None else value.strip()


class VentureDraft(BaseModel):
    id: uuid.UUID            # the approval request's, as are the key, level and dates
    key: str
    state: State
    status: str
    level: str
    role: str
    role_name: str
    kind: str
    kind_name: str
    project_key: Optional[str]
    private: bool            # only Hunter gets this one
    where: str
    subject: Optional[str]
    text: str
    why: str
    sources: list[Source]
    after: str               # what happens once it is approved
    handed: Optional[Handed]  # where APEX put it after that, for a kind it puts somewhere
    version: int
    filed_text: Optional[str]     # as the role wrote it, once Hunter changed it
    filed_subject: Optional[str]
    created_at: datetime
    expires_at: Optional[datetime]
    responded_at: Optional[datetime]
    response_note: Optional[str]


class VentureRequest(BaseModel):
    """A waiting approval request that belongs with a role and is no draft."""
    key: str
    type: str
    level: str
    title: str
    project_key: Optional[str]
    created_at: datetime


class VentureRole(BaseModel):
    id: str
    name: str
    title: str
    who: str
    about: str
    kinds: list[str]
    lines: list[Line]
    unread: bool             # its view could not be made just now
    requests: list[VentureRequest]


class Ventures(BaseModel):
    roles: list[VentureRole]
    drafts: list[VentureDraft]  # waiting first, then ready to copy, then those that are over
