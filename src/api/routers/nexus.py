"""The Nexus map's data: every module's state, the traffic between them in the last day, and how much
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
    last_at: Optional[datetime]  # its newest event or job run


class NexusLink(BaseModel):
    sender: str
    receiver: str
    count: int
    errors: int
    last_at: datetime
    last_what: str


class NexusTrip(BaseModel):
    """One event. Without a sender it is the receiver's own work, or doesn't say who asked."""
    seq: int
    at: datetime
    sender: Optional[str]
    receiver: str
    what: str
    ok: bool


class NexusPace(BaseModel):
    level: Literal["full", "still", "off"]
    why: str


class NexusMap(BaseModel):
    hours: int
    seq: int  # the newest event counted
    pace: NexusPace
    modules: list[NexusModule]
    links: list[NexusLink]
    recent: list[NexusTrip]


@router.get("", response_model=NexusMap)
async def nexus_map(db: AsyncSession = Depends(get_db)):
    return await nexus.build(db)
