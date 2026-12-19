"""Hermes: chat with the local assistant. Austin passes the owner's ordinary messages on to this."""
import logging
import time
from functools import lru_cache

from fastapi import APIRouter, Depends, HTTPException

from src.api.schemas import HermesChatRequest, HermesChatResponse
from src.auth import get_current_user_or_bot
from src.config import get_settings
from src.events import emit
from src.hermes import Hermes, HermesError

router = APIRouter(prefix="/api/hermes", tags=["hermes"])
logger = logging.getLogger(__name__)


@lru_cache()
def get_hermes() -> Hermes:
    return Hermes(get_settings().hermes_api_key)


@router.post("/chat", response_model=HermesChatResponse)
async def chat(data: HermesChatRequest, user: dict = Depends(get_current_user_or_bot),
               hermes: Hermes = Depends(get_hermes)):
    """Asks Hermes in the current conversation. What is said stays out of events and logs."""
    started = time.monotonic()

    async def record(kind: str, status: str = "ok", **payload):
        await emit(kind, "api", module="austin", target="hermes", status=status, payload=payload,
                   actor=str(user.get("sub") or "unknown")[:50],
                   latency_ms=int((time.monotonic() - started) * 1000))

    try:
        answer = await hermes.ask(data.message)
    except HermesError as e:
        await record("hermes.chat.failed", "error", error=str(e)[:500])
        raise HTTPException(status_code=502, detail=str(e))
    await record("hermes.chat.completed")
    return HermesChatResponse(answer=answer)


@router.post("/new", status_code=204)
async def new_conversation(hermes: Hermes = Depends(get_hermes)):
    """The next message starts a new conversation."""
    try:
        await hermes.forget()
    except HermesError as e:
        raise HTTPException(status_code=502, detail=str(e))
