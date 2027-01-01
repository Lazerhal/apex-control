"""Austin's helpers on this PC: a voice memo's words, what a picture shows, and what a
plain-language request means.

All of it stays on this PC. POST /api/austin/transcribe takes a voice memo's bytes and returns its
words (src/voice.py). POST /api/austin/picture takes a picture's bytes and returns what it shows, or
what a receipt says (src/vision.py). POST /api/austin/understand asks the local model which Austin
command a message is, when Austin's own rules (src/telegram_bot/plain.py) found none. None of them
stores what was said or shown: only model_runs rows (hermes.transcribe, austin.picture,
austin.receipt, austin.understand) and events without the words.
"""
import asyncio
import contextlib
import logging
import re
import time
from datetime import date
from functools import lru_cache
from typing import Literal, Optional
from urllib.parse import unquote

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from src import gpu_broker, llm, vision, voice
from src.api.schemas import RequestModel
from src.auth import get_current_user_or_bot
from src.config import get_settings
from src.events import emit

router = APIRouter(prefix="/api/austin", tags=["austin"])
logger = logging.getLogger(__name__)

UNDERSTAND_TOKENS = 200
UNDERSTAND_GPU_WAIT = 60


class TranscribeResponse(BaseModel):
    text: str
    device: Literal["cuda", "cpu"]
    seconds: float
    language: Optional[str]


class ReceiptItem(BaseModel):
    name: str
    amount: Optional[float]


class ReceiptResponse(BaseModel):
    shop: str
    day: Optional[date]
    currency: str  # empty when the receipt doesn't say
    items: list[ReceiptItem]
    item_count: int  # of all items read: a long list is cut
    subtotal: Optional[float]
    tax: Optional[float]
    tip: Optional[float]
    total: Optional[float]
    problems: list[str]  # what didn't add up in the reading


class PictureResponse(BaseModel):
    kind: Literal["receipt", "screenshot", "other"]
    answer: str
    text: str
    receipt: Optional[ReceiptResponse]


class UnderstandRequest(RequestModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=2_000)
    # The projects' keys, so the model can name one
    keys: list[str] = Field(default_factory=list, max_length=200)
    # The commands it may answer with, as Austin has them
    commands: list[str] = Field(default_factory=list, max_length=100)


class UnderstandResponse(BaseModel):
    # command: one Austin command, as typed. chat: a message for Hermes. unclear: ask back
    kind: Literal["command", "chat", "unclear"]
    command: Optional[str] = None
    question: Optional[str] = None


@lru_cache()
def get_transcriber() -> voice.Transcriber:
    s = get_settings()
    return voice.Transcriber(s.voice_model, s.voice_device, s.voice_gpu_free_gb, s.voice_language)


def get_reader() -> vision.Reader:
    return vision.make_reader()


def get_understander() -> llm.RoutedModel:
    return llm.RoutedModel("local", get_settings().litellm_apex_key, max_tokens=UNDERSTAND_TOKENS,
                           gpu_kind=gpu_broker.INTERACTIVE, gpu_wait=UNDERSTAND_GPU_WAIT)


async def _record(kind: str, user: dict, started: float, status: str = "ok", **payload):
    await emit(kind, "api", module="austin", target="hermes", status=status, payload=payload,
               actor=str(user.get("sub") or "unknown")[:50],
               latency_ms=int((time.monotonic() - started) * 1000))


DISCONNECT_CHECK_SECONDS = 1.0


async def _unless_gone(request: Request, work):
    """The work's result, or the work cancelled once the caller has gone: the server does not
    cancel a request on its own, and a memo or a picture nobody waits for would keep the GPU until
    it ends. Cancelling runs the work's own clean-up (a worker killed, the card let go)."""
    task = asyncio.ensure_future(work)
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=DISCONNECT_CHECK_SECONDS)
            if done:
                return task.result()
            if await request.is_disconnected():
                logger.info("Austin: the caller went away, stopping its memo or picture")
                raise HTTPException(status_code=499, detail="The caller went away")
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


async def _body(request: Request, most: int, too_big: str) -> bytes:
    """The request's body, refused as soon as it is past the limit."""
    size = request.headers.get("content-length")
    if size and size.isdigit() and int(size) > most:
        raise HTTPException(status_code=413, detail=too_big)
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > most:
            raise HTTPException(status_code=413, detail=too_big)
    return bytes(data)


@router.post("/transcribe", response_model=TranscribeResponse)
async def transcribe(request: Request, user: dict = Depends(get_current_user_or_bot),
                     transcriber: voice.Transcriber = Depends(get_transcriber)):
    """The words of a voice memo sent as the request's body (Telegram's OGG/Opus, or any audio
    faster-whisper reads). The audio is read from memory and not kept."""
    started = time.monotonic()
    data = await _body(request, voice.MAX_BYTES, "The memo is too big")
    try:
        heard = await _unless_gone(request, transcriber.transcribe(data))
    except voice.VoiceError as e:
        await _record("hermes.transcribe.failed", user, started, "error", error=str(e)[:500])
        raise HTTPException(status_code=502, detail=str(e))
    await _record("hermes.transcribe.completed", user, started, device=heard.device,
                  seconds=round(heard.seconds, 1))
    return TranscribeResponse(text=heard.text, device=heard.device, seconds=heard.seconds,
                              language=heard.language)


@router.post("/picture", response_model=PictureResponse)
async def picture(request: Request, user: dict = Depends(get_current_user_or_bot),
                  reader: vision.Reader = Depends(get_reader)):
    """What a picture (JPEG or PNG) sent as the request's body shows, as the vision model on this PC
    reads it. What was written under it, a question or "receipt", comes percent-encoded in the
    X-Picture-Caption header: an address would end up in the access log. The picture is read from
    memory and not kept."""
    started = time.monotonic()
    data = await _body(request, vision.MAX_BYTES, "The picture is too big")
    caption = unquote(request.headers.get("x-picture-caption", ""))
    try:
        reading = await _unless_gone(request, reader.read(data, caption))
    except vision.VisionError as e:
        await _record("austin.picture.failed", user, started, "error", error=str(e)[:500])
        raise HTTPException(status_code=502, detail=str(e))
    await _record("austin.picture.completed", user, started, read_as=reading.kind)
    receipt = reading.receipt
    return PictureResponse(
        kind=reading.kind, answer=reading.answer, text=reading.text,
        receipt=receipt and ReceiptResponse(
            **{name: getattr(receipt, name) for name in (
                "shop", "day", "currency", "item_count", "subtotal", "tax", "tip", "total")},
            items=[ReceiptItem(name=item.name, amount=item.amount) for item in receipt.items],
            problems=list(receipt.problems)))


SYSTEM = """You sort messages that a person sends to Austin, their assistant bot. Answer with exactly
one line and nothing else:

- If the message asks Austin to do one of the commands below, the command as it would be typed,
  starting with /, e.g. /task APX Fix the login page
- If it is a question or a chat for the assistant to talk about, or you are not sure: CHAT
- If it clearly asks for a command but a needed part is missing (which project?): UNCLEAR: <a
  short question to ask back>

Never answer with a command the message does not ask for. Never invent a project key: use one from
the list. Keep the person's own words for a task's title, a note or an idea.

Commands:
/status (portfolio summary), /projects, /project KEY, /summary KEY, /missing KEY (what its docs
lack), /task KEY (list its tasks), /task KEY <title> (add a task), /note KEY (list notes),
/note KEY <text> (add a note), /decide KEY (list decisions), /decide KEY D-12 (one with
its reasons), /decide KEY ? <words> (search them), /decide KEY <what> because <why> (log a
decision, only when the person gives the reason), /friction (what keeps getting in the way),
/friction KEY <text> (log something that annoys the person or their users),
/idea <title> | <description>, /costs, /bought KEY <amount in dollars> <shop or thing> (book
something bought once; shared instead of KEY when it is for no project), /today (calendar),
/inbox (email), /approvals, /brief (morning brief now), /forge status, /forge KEY <change to make
in code>, /scout <question> (web research), /scout private <question> (offline),
/scout live <question> (live web and X search through Grok), /mode (show),
/mode normal|quiet|covert|high, /pause [reason], /resume, /gpu, /gpu gaming [hours],
/gpu using [hours], /gpu clear, /shutdown, /reboot, /ups, /new (new conversation)"""


def _prompt(data: UnderstandRequest) -> str:
    keys = ", ".join(k for k in data.keys if re.fullmatch(r"[A-Z][A-Z0-9]{1,9}", k)) or "none"
    commands = ", ".join("/" + c for c in data.commands if re.fullmatch(r"[a-z]{2,20}", c))
    return (f"Project keys: {keys}\nCommands this Austin has: {commands}\n\n"
            f"Message:\n<<<\n{data.text}\n>>>")


def parse_answer(answer: str) -> UnderstandResponse:
    """The first line that is an answer: a command, UNCLEAR: or CHAT. Anything the model puts
    before it, a reasoning block it was told to leave out included, is skipped."""
    text = re.sub(r"<think>.*?(</think>|$)", "", answer or "", flags=re.S | re.I)
    for line in text.splitlines():
        line = line.strip().strip("`").strip()
        if line.startswith("/"):
            return UnderstandResponse(kind="command", command=line[:2_000])
        if line.upper().startswith("UNCLEAR"):
            question = line.split(":", 1)[1].strip() if ":" in line else ""
            return UnderstandResponse(kind="unclear", question=question[:300] or None)
        if line.upper().startswith("CHAT"):
            break
    return UnderstandResponse(kind="chat")


@router.post("/understand", response_model=UnderstandResponse)
async def understand(data: UnderstandRequest, user: dict = Depends(get_current_user_or_bot),
                     model: llm.RoutedModel = Depends(get_understander)):
    """Which command a message is, as the local model reads it. Austin checks the answer with its
    own rules before using it, and asks the owner before any command that changes something."""
    started = time.monotonic()
    try:
        answer = await model.complete(SYSTEM, _prompt(data), task_type="austin.understand",
                                      sensitive=True)
    except llm.ProviderError as e:
        await _record("austin.understand.failed", user, started, "error", error=str(e)[:500])
        raise HTTPException(status_code=502, detail=str(e))
    result = parse_answer(answer)
    await _record("austin.understand.completed", user, started, answer=result.kind)
    return result
