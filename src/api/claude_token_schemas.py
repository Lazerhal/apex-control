"""The answer of GET /api/costs/claude-code (src/api/routers/claude_tokens.py): Claude Code's
tokens per project, session and day, from both sources. Kept apart from schemas.py."""
from datetime import date, datetime
from typing import Optional

from pydantic import BaseModel

from src.api.schemas import CostProjectRef


class Tokens(BaseModel):
    """Tokens of one kind each. input is what was not read from the cache; total is all four."""
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_creation: int = 0
    total: int = 0


class BySource(BaseModel):
    """The same tokens as each source counted them: logs (the session log files) and live
    (OpenTelemetry)."""
    logs: Tokens
    live: Tokens


class LogsState(BaseModel):
    on: bool  # CLAUDE_USAGE_LOGS is not "off"
    folders: list[str]  # where they are read from now
    files: int  # log files read so far
    last_scan_at: Optional[datetime]
    newest_at: Optional[datetime]  # the newest answer read, of any day


class LiveState(BaseModel):
    on: bool  # APEX_CLAUDE_OTEL_KEY is set
    newest_at: Optional[datetime]  # the newest point taken in, of any day
    received_at: Optional[datetime]


class ProjectTokens(BySource):
    project: Optional[CostProjectRef]  # None: a folder that is no project's checkout
    sessions: int


class OriginTokens(BySource):
    # worker, forge or other, from the session's folder; or the launch's own apex.origin
    origin: str
    sessions: int


class DayTokens(BySource):
    day: date  # in APEX_TIMEZONE


class ModelTokens(BySource):
    model: str


class SessionTokens(BySource):
    session: str  # the first 8 characters of its id
    project: Optional[CostProjectRef]
    origin: str
    entrypoint: Optional[str]
    models: list[str]
    first_at: datetime
    last_at: datetime
    # None: only one source has it. False: the two differ by more than CHECK_SHARE
    agree: Optional[bool]


class SourceCheck(BaseModel):
    """How the two sources compare, session by session."""
    both: int
    logs_only: int
    live_only: int
    differ: int


class ClaudeTokensResponse(BaseModel):
    days: int
    since: datetime
    timezone: str
    logs_state: LogsState
    live_state: LiveState
    totals: BySource
    projects: list[ProjectTokens]
    origins: list[OriginTokens]
    by_day: list[DayTokens]
    models: list[ModelTokens]
    sessions: list[SessionTokens]  # the largest ones, at most MAX_SESSIONS
    session_count: int
    # Live tokens sent with no session id: in the totals, projects, kinds of run, days and models,
    # but in no session, since several launches can share their labels
    live_unnamed: int
    check: SourceCheck
