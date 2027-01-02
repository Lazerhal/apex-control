"""The machine shop's side of the Ventures page: its facts, and asking for a draft (src/ventures/shop.py).

All of it is Hunter's alone, since it holds the shop's facts and customers' words. A draft is written in
the background and filed as an approval request. Nothing here sends anything."""
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, field_validator, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.routers.approvals import owner
from src.api.schemas import RequestModel
from src.auth import get_current_user_or_bot
from src.db.session import get_db
from src.ventures import shop
from src.ventures.shop_kinds import NAMES


def hunter(request: Request, user: dict = Depends(get_current_user_or_bot)) -> None:
    try:
        owner(request, user)
    except HTTPException as e:
        raise HTTPException(status_code=e.status_code, detail="The shop's part of Ventures is Hunter's alone") from None


router = APIRouter(prefix="/api/ventures/shop", tags=["ventures"], dependencies=[Depends(hunter)])


class _Trimmed(RequestModel):
    model_config = ConfigDict(extra="forbid")

    @field_validator("*")
    @classmethod
    def trimmed(cls, value):
        return value.strip() if isinstance(value, str) else value


class FactsChange(_Trimmed, shop.Facts):
    """All of the shop's facts, as they are to be. Each has to be there: one left out isn't one to empty."""

    @model_validator(mode="after")
    def whole(self):
        if left_out := [name for name in shop.Facts.model_fields if name not in self.model_fields_set]:
            raise ValueError(f"left out: {', '.join(left_out)}")
        return self


class ShopAsk(_Trimmed, shop.Ask):
    """What a draft is asked for."""


class ShopJob(BaseModel):
    """A draft being written, or one that came to nothing (problem)."""
    id: int
    kind_name: str
    since: datetime
    problem: Optional[str]
    ask: shop.Ask            # so that the page can put it back in the form


class Shop(BaseModel):
    facts: Optional[shop.Facts]   # None: the file can't be read, and problem says so
    problem: Optional[str]
    missing: list[str]
    jobs: list[ShopJob]


def _shop() -> Shop:
    facts, problem = None, None
    try:
        facts = shop.load_facts()
    except shop.FactsUnreadable as e:
        problem = str(e)
    return Shop(facts=facts, problem=problem, missing=shop.missing(facts) if facts else [],
                jobs=[ShopJob(id=job.id, kind_name=NAMES[job.ask.kind], since=job.since, problem=job.problem,
                              ask=job.ask) for job in shop.jobs()])


@router.get("", response_model=Shop)
async def get_shop():
    return _shop()


@router.put("/facts", response_model=Shop)
async def put_facts(data: FactsChange):
    try:
        shop.load_facts()  # a file that can't be read is not written over
        shop.save_facts(shop.Facts(**data.model_dump()))
    except shop.FactsUnreadable as e:
        raise HTTPException(status_code=409, detail=str(e)) from None
    except OSError:
        raise HTTPException(status_code=503, detail="The facts could not be written to this PC's disk") from None
    return _shop()


@router.post("/drafts", response_model=Shop, status_code=status.HTTP_202_ACCEPTED)
async def ask_for_draft(data: ShopAsk, db: AsyncSession = Depends(get_db)):
    """Begins to write one. It is filed for Hunter's OK when it's there, and Austin tells him."""
    ask = shop.Ask(**data.model_dump())
    try:
        earlier, facts = await shop.check(db, ask), shop.load_facts()
        shop.start(ask, facts, earlier)
    except shop.NotAsked as e:
        raise HTTPException(status_code=422, detail=str(e)) from None
    except (shop.Busy, shop.FactsUnreadable) as e:
        raise HTTPException(status_code=409, detail=str(e)) from None
    return _shop()


@router.delete("/jobs/{job_id}", response_model=Shop)
async def forget_job(job_id: int):
    """Takes one that came to nothing off the page."""
    shop.forget(job_id)
    return _shop()
