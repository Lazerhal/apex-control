"""What /api/ideas/{id}/score takes and answers (src/idea_score.py)."""
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, StrictInt

from src import idea_rules as rules
from src.api.schemas import RequestModel

FactorId = Literal[tuple(rules.BY_ID)]


class OwnValue(RequestModel):
    """Hunter's own value for one factor. Higher is always better."""
    model_config = ConfigDict(extra="forbid")

    value: StrictInt = Field(ge=rules.LOWEST, le=rules.HIGHEST)
    reason: str = Field(default="", max_length=rules.MAX_REASON)


class IdeaFactor(BaseModel):
    id: FactorId
    name: str
    weight: int
    value: Optional[int]  # None: not known
    points: float  # of the weight; 0 when not known
    by: Optional[Literal["hunter", "model"]]
    reason: str  # why this value, or why it isn't known
    quote: Optional[str]  # the words the model's value rests on
    # What the model suggested, when Hunter's own value counts instead
    suggested: Optional[int]
    suggested_reason: Optional[str]
    best: str  # what a 10 means
    worst: str  # what a 1 means
    ask: str  # what to find out while it isn't known


class IdeaScore(BaseModel):
    """An idea's score with everything behind it."""
    idea_ref: str
    # none: not looked at yet
    state: Literal["none", "scored", "too-little"]
    total: Optional[int]
    recommendation: Optional[Literal[rules.RECOMMENDATIONS]]
    # Where the total would land with the lowest and highest values for what isn't known
    low: Optional[int]
    high: Optional[int]
    explanation: Optional[str]
    next_step: Optional[str]
    factors: list[IdeaFactor]
    waiting: bool  # the job still has to look at it
    asked: bool  # Hunter asked for a new score, which hasn't come yet
    questions_open: bool  # Austin is asking about the idea: a score waits for that, an hour at most
    decided: bool  # promoted, archived, rejected or killed: the score can't be changed any more
    problem: Optional[str]  # why the last try gave no score
    scored_at: Optional[str]
