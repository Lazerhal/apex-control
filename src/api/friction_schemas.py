"""What GET, POST and PATCH /api/friction take and answer (src/friction.py)."""
import uuid
from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from src.api.schemas import ProjectKeyRef, RequestModel, TaskBoardProject
from src.friction import KINDS, REF_CHARS, STATUSES

FrictionKind = Literal[KINDS]
# An item's ref, or its start: Austin and the page show the first 6 characters
REF_PATTERN = rf"^[0-9a-f]{{6,{REF_CHARS}}}$"
MAX_SAID = 1000


class FrictionReport(RequestModel):
    """Something that got in Hunter's way, in his words."""
    model_config = ConfigDict(extra="forbid")

    project: ProjectKeyRef
    text: str = Field(max_length=MAX_SAID)
    kind: Optional[FrictionKind] = None  # annoyance, unless it counts for one that is there
    source: str = Field(default="dashboard", max_length=50)
    # The ref of a report this is about, however it is worded
    again: Optional[str] = Field(default=None, pattern=REF_PATTERN)
    # A new item, even if one sounds like it
    separate: bool = False

    @field_validator("text")
    @classmethod
    def not_blank(cls, value):
        value = value.strip()
        if not value:
            raise ValueError("cannot be blank")
        return value

    @model_validator(mode="after")
    def one_or_the_other(self):
        if self.again and self.separate:
            raise ValueError("again and separate can't go together")
        return self


class FrictionMark(RequestModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal[STATUSES]


class FrictionSaid(BaseModel):
    at: datetime
    text: str


class FrictionItem(BaseModel):
    ref: str
    source: str  # report, event, approval, alert, finding or issue
    kind: FrictionKind
    severity: str
    title: str
    detail: Optional[str]
    project: Optional[TaskBoardProject]
    # None for a finding or a known issue, which are open or closed and not counted
    times: Optional[int]
    days: Optional[int]
    first_at: Optional[datetime]
    last_at: Optional[datetime]
    status: Literal[STATUSES]
    came_back: bool
    said: list[FrictionSaid]
    # findings or docs: where it is closed. None: PATCH /api/friction/{ref} marks it
    close_in: Optional[str]


class FrictionLog(BaseModel):
    days: int  # the window repeats are counted in
    items: list[FrictionItem]
    more: int  # items past the limit


class FrictionReported(BaseModel):
    item: FrictionItem
    counted: bool  # it counts for an item that was there already
    note_id: uuid.UUID
