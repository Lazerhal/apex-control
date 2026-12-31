"""The answer of GET /api/costs/local-work (src/api/routers/gpu_backlog.py): which kinds of work the
models on this PC do well enough. Kept apart from schemas.py."""
from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel


class LocalModelMark(BaseModel):
    model: str
    # can_move: as good as Claude. uncompared: good, not set against Claude yet. behind: good, and
    # Claude is better. not_yet: not good enough. testing: rounds are still missing
    verdict: Literal["can_move", "uncompared", "behind", "not_yet", "testing"]
    mark: Optional[float]     # 0 to 1; None until every sample has an answer
    right: int                # samples it has right every time
    rounds: int
    seconds: Optional[float]  # an answer, on average


class WorkKind(BaseModel):
    key: str
    name: str
    about: str
    note: Optional[str]  # what the samples don't show
    samples: int
    summary: str         # what to make of it, in words
    money: str           # the money it is about, in words; empty when nothing is known
    models: list[LocalModelMark]    # the best first
    claude_mark: Optional[float]
    claude_right: int
    claude_answers: Optional[int]  # samples it answered; None: its answers can't be read
    runs_here: int       # in the last days
    runs_elsewhere: int
    paid_usd: float      # paid for them elsewhere in the last days
    on_claude_usd: float  # what the ones here would have cost on Claude


class ClaudeLimits(BaseModel):
    on: bool             # GPU_BACKLOG_CLAUDE
    model: str
    # None: the record of what was spent can't be read, so nothing more is
    tonight_usd: Optional[float]
    total_usd: Optional[float]
    night_limit_usd: float
    total_limit_usd: float


class LocalWorkResponse(BaseModel):
    on: bool             # GPU_BACKLOG
    hours: str           # GPU_BACKLOG_HOURS
    days: int            # what the runs and their cost cover
    rounds: int          # of every sample, before a model is judged
    last_at: Optional[datetime]   # its last round since APEX started
    last_done: list[str]
    last_stopped: Optional[str]
    last_notes: list[str]
    claude: ClaudeLimits
    kinds: list[WorkKind]
