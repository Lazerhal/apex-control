"""The Nexus map's data: the state of every module and project, the traffic between them in the last day, and how much
of it the page may draw now. All of it is in src/nexus.py. The page asks again when the event stream
(GET /api/events/stream) brings something, so this holds no stream of its own."""
from datetime import datetime
from typing import Literal, Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from src import nexus
from src.db.session import get_db

router = APIRouter(prefix="/api/nexus", tags=["nexus"])


class NexusModule(BaseModel):
    id: str
    name: str
    about: str
    state: Literal["trouble", "paused", "working", "fine", "quiet"]
    words: str  # the state in words
    events: int
    waiting: int  # requests of its own that wait for an OK and name no project
    last_at: Optional[datetime]  # its newest event or job run


class NexusProject(BaseModel):
    id: str  # project:EXS
    key: str
    name: str
    color: int  # a number that stays its own; the page has the colors
    state: Literal["waiting", "working", "fine", "quiet"]
    words: str
    events: int
    waiting: int
    last_at: Optional[datetime]


class NexusLink(BaseModel):
    """Between two modules, or from a module to a project. One that only runs now has no events yet."""
    sender: str
    receiver: str
    count: int
    errors: int
    last_at: Optional[datetime]
    last_what: str
    lately: dict[str, int]  # the events of the last 15 minutes by project ("" without one)
    running: bool


class NexusTrip(BaseModel):
    """One event. Without a sender it is the receiver's own work, or doesn't say who asked. With a
    project it goes on from the receiver to that."""
    seq: int
    at: datetime
    sender: Optional[str]
    receiver: str
    project: Optional[str]
    what: str
    ok: bool


class NexusPace(BaseModel):
    level: Literal["full", "still", "off"]
    why: str


class NexusWaiting(BaseModel):
    key: str  # A-31
    node: str  # the project it is about, else the module that asked
    since: datetime


class NexusNumbers(BaseModel):
    """What the full screen shows at its sides. The machine's are None without a fresh reading."""
    waiting: int
    building: int
    queued: int
    jobs: int  # scheduled jobs running now
    hour: int  # events
    day: int
    errors: int  # of the day's events
    gpu_pct: Optional[float]
    gpu_c: Optional[float]
    cpu_pct: Optional[float]
    memory_pct: Optional[float]


class NexusMap(BaseModel):
    hours: int
    seq: int  # the newest event counted
    pace: NexusPace
    modules: list[NexusModule]
    projects: list[NexusProject]
    projects_left_out: int
    waiting: list[NexusWaiting]  # the oldest ones
    numbers: NexusNumbers
    links: list[NexusLink]
    recent: list[NexusTrip]


@router.get("", response_model=NexusMap)
async def nexus_map(db: AsyncSession = Depends(get_db)):
    return await nexus.build(db)
