"""Voice memos: Hermes's speech-to-text, on this PC, with faster-whisper.

Austin downloads a voice memo from Telegram and hands its bytes to the API (POST
/api/austin/transcribe). The words are worked out here, in the API's process, and nothing is sent
anywhere else: no outside service ever hears the memo. The audio is read from memory and never
written to disk; the words go back to Austin only (no database, no events, no logs).

The GPU first: the job waits for its turn with the GPU broker as an interactive job (ahead of
batch work) and runs on the card if it has VOICE_GPU_FREE_GB free next to whatever Ollama keeps
loaded. Otherwise, or when the GPU is held for gaming, or the card fails (no CUDA libraries, out of
memory), it runs on the processor, which is slower but always there. The model is loaded for each
memo and let go after it, so it never keeps card memory from Ollama.

faster-whisper is not in requirements.txt: install it from requirements-voice.txt. Without it, a
voice memo gets a reply that says so. The model itself (VOICE_MODEL) is downloaded once from
Hugging Face by faster-whisper the first time it is used, then read from its cache.
"""
import asyncio
import contextlib
import gc
import io
import logging
import time
from dataclasses import dataclass
from decimal import Decimal

from src import gpu_broker
from src.db.models import ModelRun
from src.model_log import log_run

logger = logging.getLogger(__name__)

# Telegram lets a bot download files up to 20 MB; a memo past this is refused before it is read
MAX_BYTES = 20 * 1024 * 1024
MAX_SECONDS = 300           # the longest memo taken (Austin checks Telegram's duration first)
GPU_WAIT_SECONDS = 90       # how long a memo waits for its turn on the GPU before the processor
# How long a memo waits for the one before it. The work itself has no time limit: a thread can't
# be stopped, so the GPU and the turn are held until faster-whisper is done (MAX_SECONDS bounds it)
QUEUE_SECONDS = 600
MAX_WORDS_CHARS = 4000      # the words handed back: more than any 5-minute memo


class VoiceError(Exception):
    """No words came out of the memo. The message is safe to show and to store."""


@dataclass(frozen=True)
class Heard:
    text: str
    device: str        # "cuda" or "cpu"
    seconds: float     # the memo's length, as the model read it
    language: str | None


def installed() -> bool:
    try:
        import faster_whisper  # noqa: F401
    except ImportError:
        return False
    return True


def _transcribe(data: bytes, model_name: str, device: str, language: str | None) -> Heard:
    """Blocking: runs in a thread. Loads the model, reads the memo, lets the model go."""
    from faster_whisper import WhisperModel
    compute = "int8_float16" if device == "cuda" else "int8"
    model = WhisperModel(model_name, device=device, compute_type=compute)
    try:
        segments, info = model.transcribe(io.BytesIO(data), language=language or None,
                                          beam_size=5, vad_filter=True,
                                          condition_on_previous_text=False)
        if info.duration and info.duration > MAX_SECONDS + 5:
            raise VoiceError(f"The memo is longer than {MAX_SECONDS // 60} minutes")
        words = " ".join(segment.text.strip() for segment in segments).strip()
        return Heard(text=" ".join(words.split())[:MAX_WORDS_CHARS], device=device,
                     seconds=float(info.duration or 0), language=info.language)
    finally:
        del model
        gc.collect()


async def _room_on_card(broker: gpu_broker.GpuBroker, need_bytes: int) -> bool:
    """Whether the card has the memory free next to what is loaded on it. Not known: try it."""
    try:
        reading = await broker.probe.read()
    except Exception as e:
        logger.warning("Voice memo: could not read the GPU's memory (%s)", type(e).__name__)
        return True
    return reading.free_bytes is None or reading.free_bytes >= need_bytes


class Transcriber:
    def __init__(self, model: str, device: str = "auto", gpu_free_gb: float = 2.0,
                 language: str = "", broker: gpu_broker.GpuBroker | None = None,
                 session_factory=None, run=None):
        """device: auto (the GPU when there is room, else the processor), cuda or cpu.
        run is for tests: it stands in for _transcribe."""
        if device not in ("auto", "cuda", "cpu"):
            raise ValueError("device must be auto, cuda or cpu")
        self.model, self.device, self.language = model, device, language.strip()
        self.need_bytes = int(gpu_free_gb * 1e9)
        self.broker, self.session_factory = broker, session_factory
        self.run = run or _transcribe
        self.turn = asyncio.Lock()  # one memo at a time: each loads the whole model

    async def transcribe(self, data: bytes) -> Heard:
        if not data:
            raise VoiceError("The memo was empty")
        if len(data) > MAX_BYTES:
            raise VoiceError("The memo is too big")
        if self.run is _transcribe and not installed():
            raise VoiceError("Voice memos are off: faster-whisper is not installed. "
                             "Install requirements-voice.txt and restart the API")
        run = ModelRun(task_type="hermes.transcribe", model=f"faster-whisper/{self.model}"[:100],
                       provider="local", routing_class="1", data_sensitivity="high",
                       cost_usd=Decimal(0), status="failed", error="cut off")
        started = time.monotonic()
        try:
            try:
                async with asyncio.timeout(QUEUE_SECONDS):
                    await self.turn.acquire()
            except TimeoutError:
                raise VoiceError("Still working on an earlier memo: try again in a minute") from None
            try:
                heard = await self._on_a_device(data)
            finally:
                self.turn.release()
            run.status, run.error = "ok", None
            return heard
        except VoiceError as e:
            run.error = str(e)[:200]
            raise
        finally:
            run.duration_ms = int((time.monotonic() - started) * 1000)
            await log_run(run, self.session_factory)

    async def _on_a_device(self, data: bytes) -> Heard:
        if self.device != "cpu":
            broker = self.broker or gpu_broker.get_broker()
            try:
                async with broker.job(f"whisper:{self.model}", gpu_broker.INTERACTIVE, "voice memo",
                                      GPU_WAIT_SECONDS):
                    if self.device == "cuda" or await _room_on_card(broker, self.need_bytes):
                        try:
                            return await self._run("cuda", data)
                        except VoiceError:
                            raise
                        except Exception as e:
                            # No CUDA libraries, out of memory: the processor still can
                            logger.warning("Voice memo on the GPU failed (%s): on the processor",
                                           type(e).__name__)
                    else:
                        logger.info("Voice memo: no room on the GPU, on the processor")
            except gpu_broker.GpuUnavailable as e:
                logger.info("Voice memo: no GPU turn (%s), on the processor", e)
        try:
            return await self._run("cpu", data)
        except VoiceError:
            raise
        except Exception as e:  # only the type: the message could hold a path
            logger.error("Voice memo failed (%s)", type(e).__name__)
            raise VoiceError(f"Could not work out the memo's words ({type(e).__name__})") from None

    async def _run(self, device: str, data: bytes) -> Heard:
        """Waits for the thread to finish even when the caller gives up (the client left, a
        timeout): until then the model may hold card memory, so the GPU and the turn stay held."""
        work = asyncio.ensure_future(
            asyncio.to_thread(self.run, data, self.model, device, self.language or None))
        try:
            return await asyncio.shield(work)
        except asyncio.CancelledError:
            with contextlib.suppress(BaseException):
                await work
            raise
