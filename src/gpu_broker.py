"""The GPU broker: one queue for every job on this PC's GPU.

Every call to a model on this PC goes through here first: the "local" model in LiteLLM (Scout, the
local reviews, the overnight batch's drafts), Hermes, and image generation (src/images.py, which has
its own program and not Ollama). A job says which model it needs and whether someone waits on it:

- interactive: Austin's replies (Hermes, /scout private), voice memos, pictures and a semantic
  search. They go first.
- batch: the overnight batch, the local reviews, the semantic index and images. They take turns behind
  interactive jobs, and never take the last slot, so a question from Hunter does not wait behind
  them.

The card holds one model at a time (OLLAMA_MAX_LOADED_MODELS=1) and answers two questions at once
(OLLAMA_NUM_PARALLEL=2, infra/ollama). So jobs for the loaded model share its two slots, and a job
for another model waits until the GPU is clear. Before a model is loaded, the broker checks that the
card has the memory for it: Windows and its games use the same card, and a model that does not fit
spills onto the processor and makes both slow.

Holds pause the GPU work while Hunter uses the PC. A hold has a level and an end time:

- in_use: Hunter is using the PC. Batch jobs wait; his own questions still run.
- gaming: everything waits. An interactive job is refused at once, with the reason, rather than
  leaving Austin silent for minutes.

Each hold comes from a source, one row each in gpu_presence: "manual" (/gpu in Telegram, or the
API), "morpheus", the Windows-side agent, which sets its row every minute or so with a short end
time, so a hold it stops renewing ends by itself, and "ups", set by the safe-shutdown flow after a
power loss (src/machine/power.py). The strongest hold that has not ended counts.

The broker lives in the process that runs the jobs (the API, which also runs the scheduler). A
local review run by hand from a shell has a queue of its own, but sees the same holds and checks
the card's memory the same way. GPU_BROKER=false turns it all off: jobs then run at once, as before.
"""
import asyncio
import contextlib
import dataclasses
import itertools
import logging
import shutil
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Protocol

import httpx

logger = logging.getLogger(__name__)

INTERACTIVE, BATCH = "interactive", "batch"
KINDS = (INTERACTIVE, BATCH)

IDLE, IN_USE, GAMING = "idle", "in_use", "gaming"
HOLD_LEVELS = (IN_USE, GAMING)  # what a source can set; no row means idle
_STRENGTH = {IDLE: 0, IN_USE: 1, GAMING: 2}
# "ups": the safe-shutdown flow after a power loss (src/machine/power.py) holds everything
SOURCES = ("manual", "morpheus", "ups")

# OLLAMA_NUM_PARALLEL in infra/ollama/apex.conf: questions the loaded model answers at once
SLOTS = 2
# What each model takes on the card, in Ollama's own (decimal) gigabytes, as measured in
# infra/ollama/README.md with the context LiteLLM gives it. Once Ollama has loaded a model, the size
# it reports is used instead
MODEL_BYTES = {
    "qwen3:14b": int(11.6e9),    # "local": num_ctx 16384, q8_0 cache, 2 slots
    "gpt-oss:20b": int(14.3e9),  # "agent" (Hermes): num_ctx 65536, q8_0 cache, 2 slots
    # "vision" (src/vision.py): num_ctx 16384, q8_0 cache, 2 slots. Not measured yet: its 6.2 GB
    # file, about 2.6 GB of cache and room to work on a picture
    "qwen3-vl:8b-instruct": int(10.5e9),
    # "embed" (src/semantic): num_ctx 4096. Not measured yet: its 0.64 GB file with room to spare
    "qwen3-embedding:0.6b": int(2e9),
    # Image generation (src/images.py), in ComfyUI and not in Ollama. Not measured yet: the larger of
    # its two models is 6.2 GB, with room to work on an image
    "z-image-turbo": int(10e9),
}
HEADROOM_BYTES = 256 * 2**20  # left over for Windows' own changes while a model loads
# How long a job waits for the GPU before it is given up, unless its caller says otherwise
WAIT_SECONDS = {INTERACTIVE: 60, BATCH: 15 * 60}
CHECK_SECONDS = 5         # how often a waiting job looks again at holds and memory
PRESENCE_CACHE_SECONDS = 5
PRESENCE_TIMEOUT = 5      # for one read of the holds; a slower one counts as failed
BATCH_CHECK_SECONDS = 30  # for the batch's own look at the holds (batch_held)
PROBE_TIMEOUT = 3
OLLAMA_URL = "http://127.0.0.1:11434"  # Ollama itself, on this PC
NVIDIA_SMI = ("nvidia-smi", "/usr/lib/wsl/lib/nvidia-smi")  # the second is where WSL keeps it
GB = 1e9


class GpuUnavailable(Exception):
    """The job did not get the GPU. The message is safe to show and to store."""


class GpuHeldNow(GpuUnavailable):
    """A hold kept a job that asked not to wait for one (stop_on_hold)."""


# What a waiting job waits for
_GO, _LOAD, _HELD, _WAIT = "go", "load", "held", "wait"


# ── Holds ─────────────────────────────────────────────────────────

@dataclasses.dataclass(frozen=True)
class Hold:
    level: str           # in_use or gaming
    source: str          # manual or morpheus
    until: datetime
    reason: str | None = None
    set_by: str | None = None

    def describe(self) -> str:
        if self.source == "ups":
            return "the PC is shutting down after a power loss"
        what = "Hunter is gaming" if self.level == GAMING else "the PC is in use"
        return f"{what} ({self.reason})" if self.reason else what


class PresenceSource(Protocol):
    """Where the holds come from. read() gives the holds that have not ended yet."""

    async def read(self) -> list[Hold]: ...


class StoredPresence:
    """The holds in gpu_presence. Each source (/gpu, the API, Morpheus) writes its own row."""

    def __init__(self, session_factory=None):
        self.session_factory = session_factory

    async def read(self) -> list[Hold]:
        from sqlalchemy import select

        from src.db.models import GpuPresence
        sessions = self.session_factory
        if sessions is None:
            from src.db.session import AsyncSessionLocal as sessions
        async with asyncio.timeout(PRESENCE_TIMEOUT), sessions() as session:
            rows = (await session.scalars(
                select(GpuPresence).where(GpuPresence.until > datetime.now(timezone.utc)))).all()
        return [Hold(level=row.level, source=row.source, until=row.until, reason=row.reason,
                     set_by=row.set_by) for row in rows]


def strongest(holds: list[Hold]) -> Hold | None:
    """The hold that counts: gaming before in_use, then the one that lasts longest."""
    holds = [h for h in holds if h.level in HOLD_LEVELS]
    return max(holds, key=lambda h: (_STRENGTH[h.level], h.until), default=None)


# ── The card's memory ─────────────────────────────────────────────

@dataclasses.dataclass(frozen=True)
class VramReading:
    free_bytes: int | None              # None: nvidia-smi could not be asked
    total_bytes: int | None
    loaded: dict[str, int] | None       # what Ollama has on the card now; None: Ollama didn't say
    read_at: float = 0.0


class VramProbe:
    """Free memory from nvidia-smi (under WSL it also counts what Windows uses), and what Ollama
    holds from its /api/ps. Either can be missing: what is missing is not checked."""

    def __init__(self, ollama_url: str = OLLAMA_URL, transport=None,
                 run: Callable[..., Awaitable[tuple[int, bytes]]] | None = None):
        self.ollama_url, self.transport = ollama_url, transport
        self._run = run or _run
        self._warned = False

    async def read(self) -> VramReading:
        free, total = await self._smi()
        return VramReading(free_bytes=free, total_bytes=total, loaded=await self._ollama(),
                           read_at=time.time())

    async def _smi(self) -> tuple[int | None, int | None]:
        command = next((path for path in map(shutil.which, NVIDIA_SMI) if path), None)
        if command is None:
            if not self._warned:
                logger.warning("nvidia-smi was not found: the GPU broker can't check free memory")
                self._warned = True
            return None, None
        try:
            code, out = await self._run(command, "--query-gpu=memory.free,memory.total",
                                        "--format=csv,noheader,nounits")
            if code != 0:
                raise ValueError(f"exit code {code}")
            # The first card. MiB, as nvidia-smi gives them
            free, total = (int(part.strip()) * 2**20
                           for part in out.decode().strip().splitlines()[0].split(","))
            return free, total
        except Exception as e:
            logger.warning("Could not read the GPU's memory (%s)", type(e).__name__)
            return None, None

    async def _ollama(self) -> dict[str, int] | None:
        try:
            async with httpx.AsyncClient(transport=self.transport, trust_env=False,
                                         timeout=PROBE_TIMEOUT) as client:
                response = await client.get(f"{self.ollama_url}/api/ps")
            response.raise_for_status()
            models = response.json().get("models") or []
            return {m["name"]: int(m.get("size_vram") or 0) for m in models
                    if isinstance(m, dict) and isinstance(m.get("name"), str)}
        except Exception as e:
            logger.info("Could not ask Ollama what it has loaded (%s)", type(e).__name__)
            return None


async def _run(*command: str) -> tuple[int, bytes]:
    process = await asyncio.create_subprocess_exec(
        *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        async with asyncio.timeout(PROBE_TIMEOUT):
            out, _ = await process.communicate()
    except TimeoutError:
        process.kill()
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(PROBE_TIMEOUT):
                await process.wait()
        raise
    return process.returncode, out


# ── The queue ─────────────────────────────────────────────────────

@dataclasses.dataclass(eq=False)
class _Ticket:
    model: str
    kind: str
    name: str
    order: tuple[int, int]
    since: float
    waiting_for: str = "its turn"


class GpuBroker:
    def __init__(self, presence: PresenceSource, probe: VramProbe | None = None, slots: int = SLOTS,
                 check_seconds: float = CHECK_SECONDS, enabled: bool = True):
        self.presence, self.probe = presence, probe or VramProbe()
        self.slots, self.check_seconds, self.enabled = slots, check_seconds, enabled
        self._cond = asyncio.Condition()
        self._waiting: list[_Ticket] = []
        self._running: list[_Ticket] = []
        self._numbers = itertools.count()
        self._hold: tuple[float, Hold | None] | None = None  # (read at, hold)
        self._last_hold: Hold | None = None  # the last hold read, cache or not
        self._generation = 0  # moves on each forget_hold()
        self._sizes: dict[str, int] = {}  # what Ollama said each model takes, once loaded
        self.last_reading: VramReading | None = None

    # The one call a job makes
    @contextlib.asynccontextmanager
    async def job(self, model: str, kind: str, name: str, wait: float | None = None,
                  stop_on_hold: bool = False):
        """Holds a place on the GPU for the block. Raises GpuUnavailable if it gets none.
        stop_on_hold: raise GpuHeldNow at once when a hold keeps it, rather than wait for the
        hold to end (for a batch that leaves its work for another night)."""
        if kind not in KINDS:
            raise ValueError(f"kind must be one of {KINDS}")
        if not self.enabled:
            yield
            return
        ticket = _Ticket(model=model, kind=kind, name=name[:100], since=time.monotonic(),
                         order=(KINDS.index(kind), next(self._numbers)))
        await self._acquire(ticket, WAIT_SECONDS[kind] if wait is None else wait, stop_on_hold)
        try:
            yield
        finally:
            await self._release(ticket)

    async def hold(self) -> Hold | None:
        """The hold that counts now, read at most every few seconds."""
        now = time.monotonic()
        if self._hold and now - self._hold[0] < PRESENCE_CACHE_SECONDS:
            return self._hold[1]
        while True:  # a caller bounds it: _acquire by its wait, batch_held by a time limit
            generation = self._generation
            try:
                hold = strongest(await self.presence.read())
            except Exception as e:
                # The last hold read stands. With none ever read, a missing database must not
                # stop Hunter's questions: no hold is known. Not cached: the next look tries again
                logger.warning("Could not read the GPU holds (%s)", type(e).__name__)
                last = self._last_hold
                return last if last and last.until > datetime.now(timezone.utc) else None
            if generation == self._generation:
                self._hold, self._last_hold = (now, hold), hold
                return hold
            # A hold was set or cleared while this read ran: what it read may be from before, so
            # it is never used. Read again
            await asyncio.sleep(0)

    def forget_hold(self) -> None:
        """The next look reads the holds again: one was just set or cleared."""
        self._hold = None
        self._generation += 1

    async def batch_held(self) -> str | None:
        """Why batch work can't start now, or None. For a batch that would rather stop than wait."""
        if not self.enabled:
            return None
        try:
            async with asyncio.timeout(BATCH_CHECK_SECONDS):
                hold = await self.hold()
        except TimeoutError:  # the holds keep changing: stop rather than guess
            return "the GPU holds kept changing while they were read"
        return f"the GPU is held: {hold.describe()}" if hold else None

    def status(self) -> dict:
        now = time.monotonic()
        hold = self._hold[1] if self._hold else None

        def row(t: _Ticket, waiting: bool) -> dict:
            out = {"name": t.name, "model": t.model, "kind": t.kind,
                   "seconds": int(now - t.since)}
            return {**out, "waiting_for": t.waiting_for} if waiting else out
        reading = self.last_reading
        return {
            "enabled": self.enabled, "slots": self.slots,
            "hold": dataclasses.asdict(hold) if hold else None,
            "running": [row(t, False) for t in self._running],
            "waiting": [row(t, True) for t in self._waiting],
            "memory": None if reading is None else {
                "free_gb": None if reading.free_bytes is None else round(reading.free_bytes / GB, 1),
                "total_gb": None if reading.total_bytes is None else round(reading.total_bytes / GB, 1),
                "loaded": {name: round(size / GB, 1) for name, size in (reading.loaded or {}).items()},
                "read_at": datetime.fromtimestamp(reading.read_at, timezone.utc)},
        }

    async def _acquire(self, ticket: _Ticket, wait: float, stop_on_hold: bool) -> None:
        deadline = time.monotonic() + wait
        async with self._cond:
            self._waiting.append(ticket)
            self._waiting.sort(key=lambda t: t.order)
        async def within(read):
            """A read inside what is left of the wait: a hung one must not outlast it."""
            try:
                async with asyncio.timeout(max(0.0, deadline - time.monotonic())):
                    return await read
            except TimeoutError:
                raise GpuUnavailable("no turn on the GPU: reading the holds or the card took "
                                     "longer than the wait") from None

        try:
            while True:
                hold = await within(self.hold())
                if hold and hold.level == GAMING and ticket.kind == INTERACTIVE:
                    raise GpuUnavailable(f"the GPU is paused: {hold.describe()}. "
                                         "/gpu clear lets it work again")
                async with self._cond:
                    reason, why = self._why_not(ticket, hold)
                    if why == _GO and time.monotonic() < deadline:  # no start once the wait is over
                        return self._start(ticket)
                reading = None
                if why == _LOAD:
                    # Not under the lock: the queue keeps moving while the card is read
                    reading = await within(self._read_memory())
                    # A hold may have come while the card was read
                    hold = await within(self.hold())
                    if hold and hold.level == GAMING and ticket.kind == INTERACTIVE:
                        raise GpuUnavailable(f"the GPU is paused: {hold.describe()}. "
                                             "/gpu clear lets it work again")
                async with self._cond:
                    if reading is not None:
                        in_time = time.monotonic() < deadline  # no start once the wait is over
                        reason, why = self._why_not(ticket, hold)  # it may have changed meanwhile
                        if why == _GO and in_time:
                            return self._start(ticket)
                        if why == _LOAD:
                            reason = self._too_big(ticket.model, reading)
                            if reason is None and in_time:
                                return self._start(ticket)
                    ticket.waiting_for = reason = reason or (
                        "the card's memory to be read" if why == _LOAD else "its turn")
                    if why == _HELD and stop_on_hold:
                        raise GpuHeldNow(f"the GPU is held: {reason}")
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise GpuUnavailable(f"no turn on the GPU: waited for {reason}")
                    with contextlib.suppress(TimeoutError):
                        async with asyncio.timeout(min(self.check_seconds, left)):
                            await self._cond.wait()
        except BaseException:
            async with self._cond:
                if ticket in self._waiting:
                    self._waiting.remove(ticket)
                self._cond.notify_all()  # the ones behind it may go now
            raise

    def _start(self, ticket: _Ticket) -> None:
        """Called with the lock held."""
        self._waiting.remove(ticket)
        self._running.append(ticket)
        logger.info("GPU job started: %s (%s, %s)", ticket.name, ticket.kind, ticket.model)

    async def _release(self, ticket: _Ticket) -> None:
        async with self._cond:
            if ticket in self._running:
                self._running.remove(ticket)
            self._cond.notify_all()

    def _why_not(self, ticket: _Ticket, hold: Hold | None) -> tuple[str | None, str]:
        """(what the ticket waits for, why): _GO if it may start now, _LOAD if it may once the
        card has room for its model, _HELD if a hold keeps it, else _WAIT. Called with the lock
        held."""
        # A hold first: a job that would rather stop learns of it wherever it is in the queue
        if hold and (hold.level == GAMING or ticket.kind == BATCH):
            return hold.describe(), _HELD
        if self._waiting[0] is not ticket:
            ahead = self._waiting[0]
            return f"{ahead.name} ({ahead.kind}), ahead of it in the queue", _WAIT
        if self._running:
            loaded = self._running[0].model
            if loaded != ticket.model:
                return f"{loaded} to finish its jobs", _WAIT
            # Batch never takes the last slot: it stays free for Hunter's questions
            limit = self.slots if ticket.kind == INTERACTIVE else max(1, self.slots - 1)
            if len(self._running) >= limit:
                return "a free slot", _WAIT
            return None, _GO
        return None, _LOAD

    async def _read_memory(self) -> VramReading:
        try:
            reading = await self.probe.read()
        except Exception as e:
            logger.warning("Could not read the GPU's memory (%s)", type(e).__name__)
            return VramReading(free_bytes=None, total_bytes=None, loaded=None)
        self.last_reading = reading
        for name, size in (reading.loaded or {}).items():
            if size:
                self._sizes[name] = size
        return reading

    def _too_big(self, model: str, reading: VramReading) -> str | None:
        """None if the card has the memory to load the model (or has it loaded already)."""
        # What can't be read is not checked: with Ollama silent, the model may be loaded already
        if reading.loaded is None or reading.free_bytes is None or model in reading.loaded:
            return None
        need = self._sizes.get(model) or MODEL_BYTES.get(model)
        if need is None:
            return None  # a model the broker knows nothing about: Ollama decides
        # Ollama unloads what it has on the card to load another model
        room = reading.free_bytes + sum(reading.loaded.values())
        if room >= need + HEADROOM_BYTES:
            return None
        return (f"GPU memory: {room / GB:.1f} GB free, {model} needs "
                f"{(need + HEADROOM_BYTES) / GB:.1f} GB")


# ── The broker of this process ────────────────────────────────────

_broker: GpuBroker | None = None


def get_broker() -> GpuBroker:
    global _broker
    if _broker is None:
        from src.config import get_settings
        _broker = GpuBroker(StoredPresence(), make_probe(), enabled=get_settings().gpu_broker)
    return _broker


def make_probe() -> VramProbe:
    """How this process's broker reads the card. Tests put one in that reads no card."""
    return VramProbe()


def reset_broker() -> None:
    """For tests: the next get_broker() makes a new one."""
    global _broker
    _broker = None


def hold_until(minutes: int) -> datetime:
    return datetime.now(timezone.utc) + timedelta(minutes=minutes)
