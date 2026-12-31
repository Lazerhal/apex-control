"""What GET, POST and PATCH /api/friction take and answer (src/friction.py)."""
import uuid
from datetime import datetime
from typing import Annotated, Literal, Optional

from pydantic import (
    BaseModel, BeforeValidator, ConfigDict, Field, field_validator, model_validator,
)

from src.api.schemas import ProjectKeyRef, RequestModel, TaskBoardProject
from src.forge_rules import PROJECT_KEY_PATTERN
from src.friction import KINDS, REF_CHARS, STATUSES

FrictionKind = Literal[KINDS]
# An item's ref, or its start: Austin and the page show the first 6 characters
REF_PATTERN = rf"^[0-9a-f]{{6,{REF_CHARS}}}$"
# A note's id, or its start: which report to split off
NOTE_PATTERN = r"^[0-9a-f]{6}[0-9a-f-]{0,30}$"
MAX_SAID = 1000
# A project by its key, or by its APEX id (APEX-SAAS-202612-1A2B) when it has none
ProjectName = Annotated[
    str, BeforeValidator(lambda v: v.upper() if isinstance(v, str) else v),
    Field(max_length=30, pattern=rf"{PROJECT_KEY_PATTERN}|^[A-Z0-9]+(-[A-Z0-9]+)+$")]


class FrictionReport(RequestModel):
    """Something that got in Hunter's way, in his words."""
    model_config = ConfigDict(extra="forbid")

    project: Optional[ProjectKeyRef] = None  # with again, the report's own
    text: Optional[str] = Field(default=None, max_length=MAX_SAID)
    # Annoyance if not given; one that counts for an older report has that one's kind
    kind: Optional[FrictionKind] = None
    source: str = Field(default="dashboard", max_length=50)
    # The ref of a report this is about, however it is worded; its own words if there is no text
    again: Optional[str] = Field(default=None, pattern=REF_PATTERN)

    @field_validator("text")
    @classmethod
    def not_blank(cls, value):
        if value is None:
            return value
        value = value.strip()
        if not value:
            raise ValueError("cannot be blank")
        return value

    @model_validator(mode="after")
    def says_something(self):
        if self.again is None and (self.text is None or self.project is None):
            raise ValueError("needs a project and a text, or the ref of a report (again)")
        if self.again and self.project:
            raise ValueError("a report said again is about its own project: leave project out")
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
