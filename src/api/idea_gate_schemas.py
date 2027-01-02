"""What /api/idea-gates takes and answers (src/idea_gates.py)."""
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

from src.api.schemas import RequestModel


class IdeaMove(RequestModel):
    model_config = ConfigDict(extra="forbid")

    to: Literal["backlog", "drop", "resume"]


class IdeaStart(RequestModel):
    """task: the number of an open task of the project, such as T-002. Left out: its first one."""
    model_config = ConfigDict(extra="forbid")

    task: Optional[str] = Field(default=None, pattern=r"^[Tt]-\d{1,6}$")


class IdeaGate(BaseModel):
    """Where one idea stands on its way to a first build."""
    idea_id: str
    ref: str
    title: str
    status: str
    score_total: Optional[int]
    recommendation: Optional[str]
    stage: Literal["closed", "backlog", "idea", "asked", "spec", "repo", "github", "build", "built"]
    waits_for: Optional[Literal["you", "apex"]]  # null: nothing is going on
    now: str
    next: Optional[str]  # what to send Austin
    request: Optional[str]  # the approval request that waits for Hunter
    url: Optional[str]  # the pull request to look at
    can: list[Literal["backlog", "drop", "resume", "start"]]


class IdeaMoved(BaseModel):
    changed: bool  # False: it was there already
    gate: IdeaGate
