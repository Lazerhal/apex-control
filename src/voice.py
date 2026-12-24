"""Voice memos: Hermes's speech-to-text, on this PC, with faster-whisper.

Austin downloads a voice memo from Telegram and hands its bytes to the API (POST
/api/austin/transcribe). The words are worked out on this PC and nothing is sent anywhere else: no
outside service ever hears the memo. The audio goes to the worker through a pipe and is never
written to disk; the words go back to Austin only (no database, no events, no logs).

faster-whisper runs in a process of its own (src/voice_worker.py), one per step, so a step that
hangs (a download, a decode, a CUDA call) is killed after its time limit, or when the memo is given
up on, and its card memory goes with the process. The model's weights are fetched first, outside
any turn on the GPU: only once they are on disk does the memo ask the GPU broker for a turn, as an
interactive job (ahead of batch work). It runs on the card if it has VOICE_GPU_FREE_GB free next to
whatever Ollama keeps loaded. Otherwise, or when the GPU is held for gaming, or the card fails (no
CUDA libraries, out of memory, too slow), it runs on the processor, which is slower but always
there.

faster-whisper is not in requirements.txt: install it from requirements-voice.txt. Without it, a
voice memo gets a reply that says so. The model itself (VOICE_MODEL) is downloaded once from
Hugging Face the first time it is used, then read from its cache.
"""
import asyncio
import contextlib
import importlib.util
import json
import logging
import sys
import time
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from src import gpu_broker
from src.db.models import ModelRun
from src.model_log import log_run

logger = logging.getLogger(__name__)

# Telegram lets a bot download files up to 20 MB; a memo past this is refused before it is read
MAX_BYTES = 20 * 1024 * 1024
MAX_SECONDS = 300           # the longest memo taken (Austin checks Telegram's duration first)
GPU_WAIT_SECONDS = 90       # how long a memo waits for its turn on the GPU before the processor
# How long a memo waits for the one before it to be worked out: its worst case, on the card
# and then on the processor after a GPU wait (fetching the weights waits apart, see below)
QUEUE_SECONDS = 2 * 600 + 90 + 60
DOWNLOAD_SECONDS = 1800     # fetching the weights the first time (about 1.6 GB)
TRANSCRIBE_SECONDS = 600    # loading the model and working out a memo of MAX_SECONDS
ROOT = Path(__file__).resolve().parent.parent
WORKER = (sys.executable, "-m", "src.voice_worker")
OUTPUT_LIMIT = 64 * 1024    # the worker prints one short JSON line


class VoiceError(Exception):
    """No words came out of the memo. The message is safe to show and to store."""


class _StepFailed(Exception):
    """A worker step failed or took too long; on the GPU the processor is tried next."""


@dataclass(frozen=True)
class Heard:
    text: str
    device: str        # "cuda" or "cpu"
    seconds: float     # the memo's length, as the model read it
    language: str | None


def installed() -> bool:
    """Whether faster-whisper is there, found without importing it: an import here could fail for
    reasons of its own (CUDA libraries) that the worker handles by falling back to the processor."""
    try:
        return importlib.util.find_spec("faster_whisper") is not None
    except (ImportError, ValueError):
        return False


async def _room_on_card(broker: gpu_broker.GpuBroker, need_bytes: int) -> bool:
    """Whether the card has the memory free next to what is loaded on it. Not known: try it."""
    try:
        reading = await broker.probe.read()
    except Exception as e:
        logger.warning("Voice memo: could not read the GPU's memory (%s)", type(e).__name__)
        return True
    return reading.free_bytes is None or reading.free_bytes >= need_bytes


async def _worker(command: tuple[str, ...], data: bytes | None, seconds: float) -> dict:
    """One worker step's JSON answer. The process is killed if it takes longer than `seconds`
    or the caller gives up, and always waited for: when this returns or raises, it is gone."""
    process = await asyncio.create_subprocess_exec(
        *command, cwd=ROOT, stdin=asyncio.subprocess.PIPE if data is not None else
        asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL)
    try:
        async with asyncio.timeout(seconds):
            out, _ = await process.communicate(data)
    except TimeoutError:
        raise _StepFailed("took too long") from None
    finally:
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            with contextlib.suppress(Exception):
                await asyncio.shield(process.wait())
    try:
        answer = json.loads(out[:OUTPUT_LIMIT].decode("utf-8", "replace").strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise _StepFailed(f"no answer (exit {process.returncode})") from None
    if not isinstance(answer, dict):
        raise _StepFailed("an unexpected answer")
    if isinstance(answer.get("refused"), str):
        raise VoiceError(answer["refused"][:200])
    if process.returncode != 0 or "error" in answer:
        raise _StepFailed(str(answer.get("error") or f"exit {process.returncode}")[:80])
    return answer


class Transcriber:
    def __init__(self, model: str, device: str = "auto", gpu_free_gb: float = 2.0,
                 language: str = "", broker: gpu_broker.GpuBroker | None = None,
                 session_factory=None, run=None, worker: tuple[str, ...] = WORKER,
                 step_seconds: float = TRANSCRIBE_SECONDS):
        """device: auto (the GPU when there is room, else the processor), cuda or cpu.
        run is for tests: a function (data, model, device, language) -> Heard that stands in for
        the worker. worker: the worker's command line, for tests too."""
        if device not in ("auto", "cuda", "cpu"):
            raise ValueError("device must be auto, cuda or cpu")
        self.model, self.device, self.language = model, device, language.strip()
        self.need_bytes = int(gpu_free_gb * 1e9)
        self.broker, self.session_factory = broker, session_factory
        self.run, self.worker, self.step_seconds = run, tuple(worker), step_seconds
        self.path: str | None = None  # the weights' folder, once fetched
        self.turn = asyncio.Lock()  # one memo at a time: each loads the whole model
        self.fetching = asyncio.Lock()  # one download of the weights, which later memos wait for

    async def transcribe(self, data: bytes) -> Heard:
        if not data:
            raise VoiceError("The memo was empty")
        if len(data) > MAX_BYTES:
            raise VoiceError("The memo is too big")
        if self.run is None and self.worker == WORKER and not installed():
            raise VoiceError("Voice memos are off: faster-whisper is not installed. "
                             "Install requirements-voice.txt and restart the API")
        run = ModelRun(task_type="hermes.transcribe", model=f"faster-whisper/{self.model}"[:100],
                       provider="local", routing_class="1", data_sensitivity="high",
                       cost_usd=Decimal(0), status="failed", error="cut off")
        started = time.monotonic()
        try:
            path = await self._weights()
            try:
                # asyncio.Lock never takes the lock for a waiter that was cancelled
                async with asyncio.timeout(QUEUE_SECONDS):
                    await self.turn.acquire()
            except TimeoutError:
                raise VoiceError("Still working on an earlier memo: try again in a few "
                                 "minutes") from None
            try:
                heard = await self._on_a_device(data, path)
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

    async def _weights(self) -> str:
        """The weights' folder, fetched outside any GPU turn: a slow download never holds the card."""
        if self.run is not None:
            return self.model
        if self.path is not None:
            return self.path
        async with self.fetching:  # a memo sent during the first download waits for it
            if self.path is not None:
                return self.path
            try:
                answer = await _worker((*self.worker, "download", self.model), None, DOWNLOAD_SECONDS)
            except _StepFailed as e:
                logger.error("Voice memo: the model could not be fetched (%s)", e)
                # Not the model's name: VOICE_MODEL can be a folder, and this is shown and stored
                raise VoiceError(f"Could not get the voice model ({e})") from None
            if not isinstance(answer.get("path"), str):
                raise VoiceError("Could not get the voice model (an unexpected answer)")
            self.path = answer["path"]
        return self.path

    async def _on_a_device(self, data: bytes, path: str) -> Heard:
        if self.device != "cpu":
            broker = self.broker or gpu_broker.get_broker()
            try:
                async with broker.job(f"whisper:{self.model}", gpu_broker.INTERACTIVE, "voice memo",
                                      GPU_WAIT_SECONDS):
                    if self.device == "cuda" or await _room_on_card(broker, self.need_bytes):
                        try:
                            return await self._step("cuda", data, path)
                        except VoiceError:
                            raise
                        except Exception as e:
                            # No CUDA libraries, out of memory, stuck: the processor still can
                            logger.warning("Voice memo on the GPU failed (%s): on the processor",
                                           e if isinstance(e, _StepFailed) else type(e).__name__)
                    else:
                        logger.info("Voice memo: no room on the GPU, on the processor")
            except gpu_broker.GpuUnavailable as e:
                logger.info("Voice memo: no GPU turn (%s), on the processor", e)
        try:
            return await self._step("cpu", data, path)
        except VoiceError:
            raise
        except _StepFailed as e:
            logger.error("Voice memo failed on the processor (%s)", e)
            raise VoiceError(f"Could not work out the memo's words ({e})") from None
        except Exception as e:  # only the type: the message could hold a path
            logger.error("Voice memo failed (%s)", type(e).__name__)
            raise VoiceError(f"Could not work out the memo's words ({type(e).__name__})") from None

    async def _step(self, device: str, data: bytes, path: str) -> Heard:
        if self.run is not None:  # tests
            return await asyncio.to_thread(self.run, data, path, device, self.language or None)
        answer = await _worker((*self.worker, "transcribe", path, device, self.language), data,
                               self.step_seconds)
        text, seconds, language = answer.get("text"), answer.get("seconds"), answer.get("language")
        if not isinstance(text, str) or not isinstance(seconds, (int, float)):
            raise _StepFailed("an unexpected answer")
        return Heard(text=text, device=device, seconds=float(seconds),
                     language=language if isinstance(language, str) else None)
