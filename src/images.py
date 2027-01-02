"""Images made on this PC's GPU, for the projects' sites and posts: any part of APEX can ask for one.

A request waits in a queue of its own until the GPU is free. ComfyUI (src/comfy.py, infra/images) then
makes it with Z-Image Turbo, and it is kept with its prompt and its project until Hunter deletes it.
Nothing is posted anywhere, and neither the prompt nor the image leaves the PC: ComfyUI has no internet.

It takes turns with everything else on the card (src/gpu_broker.py), as a batch job:

- Hunter's own questions go first. One that comes while images are made waits for the image going now,
  which takes seconds, and not for the rest. One that comes while ComfyUI starts or reads the model from
  disk stops that.
- It never runs while a hold is on the GPU, as when Hunter games: an image that is going when one comes
  is stopped within seconds and made again later. A program that set no hold and keeps the card busy is
  noticed before a turn and between two images. It doesn't run while APEX is paused (/pause) either.
- Before a turn the chat model is taken off the card, and after it ComfyUI ends, so that the card's
  memory is free for the next model before anyone else gets a turn.

What is kept are files, no database: IMAGES_DIR holds <id>.json (the request), <id>.png and
<id>-small.png. They are also the queue: after a restart what was waiting goes on. The prompts are in
those files only, never in the events, model_runs or the logs.

Off until IMAGE_GENERATION=true. Once it is, this asks the running API for one image, as a test:

    .venv/bin/python -m src.images "A red apple on a wooden table, morning light"
"""
import argparse
import asyncio
import contextlib
import dataclasses
import errno
import json
import logging
import os
import random
import shutil
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import httpx

from src import comfy, gpu_broker
from src.config import get_settings
from src.db.models import ModelRun
from src.events import emit
from src.model_log import log_run

logger = logging.getLogger(__name__)

MODEL = "z-image-turbo"  # its name for the GPU broker and in model_runs
TASK = "image.make"      # its name in the GPU's queue and in model_runs
# About a megapixel each, what the model was made for, in multiples of 16
SHAPES = {"square": (1024, 1024), "landscape": (1216, 832), "wide": (1344, 768), "portrait": (832, 1216)}
MAX_PROMPT = 2000
MOST_AT_ONCE = 4
MOST_WAITING = 24
MAX_SEED = 2**32 - 1

WAITING, MAKING, MADE, FAILED = "waiting", "making", "made", "failed"
STATUSES = (WAITING, MAKING, MADE, FAILED)

WATCH_SECONDS = 3       # between two looks at whether an image may go on
MOST_IN_A_TURN = 8      # images before the other batch work gets a turn
MOST_TRIES = 3          # of an image that APEX stopped in the middle of, before it counts as failed
DISK_ROOM = 500 * 10**6  # free on the disk before a turn starts. An image takes a few MB
CLEAR_SECONDS = 30      # for the card's memory to come free, before and after a turn
STOP_SECONDS = 12       # how long the API's own stop waits for a turn to end
OFF = "Making images is off. How to set it up is in the README, Image generation"


class ImageProblem(Exception):
    """The request can't be taken. The message is safe to show."""


class NotNow(Exception):
    """The GPU isn't to be had: what waits goes on waiting. The message says why."""


class _GiveWay(Exception):
    """Hunter asks something: this turn ends, and the next one waits behind it."""


class _Deleted(Exception):
    """The image going now was deleted."""


# ── What is kept ──────────────────────────────────────────────────

@dataclass
class Picture:
    id: str
    created_at: str          # UTC, ISO
    prompt: str
    shape: str
    seed: int
    requested_by: str
    project_id: str | None = None
    status: str = WAITING
    error: str | None = None  # why it failed
    made_at: str | None = None
    seconds: float | None = None  # how long the image took
    model: str = MODEL
    tries: int = 0

    @property
    def size(self) -> tuple[int, int]:
        return SHAPES[self.shape]


class Store:
    """The folder of images. Its methods read and write files: call them off the event loop (at)."""

    def __init__(self, folder: Path):
        self.folder = folder

    def _path(self, id_: str, end: str) -> Path:
        return self.folder / f"{uuid.UUID(id_).hex}{end}"  # only ever an id: never a path

    def _write(self, path: Path, data: bytes) -> None:
        """Whole or not at all, and for Hunter's user only."""
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        part = path.with_suffix(f"{path.suffix}.part")
        try:
            with open(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as file:
                file.write(data)
            os.replace(part, path)
        except OSError:  # a full disk: what there is of it would take the room of something else
            with contextlib.suppress(OSError):
                part.unlink(missing_ok=True)
            raise

    def check_room(self) -> None:
        """Raises OSError when an image could not be kept: too little room, or nothing can be written."""
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        if shutil.disk_usage(self.folder).free < DISK_ROOM:
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        check = self.folder / "room.check"
        self._write(check, b"\0" * 4096)
        check.unlink(missing_ok=True)

    def save(self, picture: Picture) -> None:
        self._write(self._path(picture.id, ".json"),
                    json.dumps(dataclasses.asdict(picture), ensure_ascii=False, indent=1).encode())

    def get(self, id_: str) -> Picture | None:
        try:
            return self._read(self._path(id_, ".json"))
        except FileNotFoundError:
            return None

    def _read(self, path: Path) -> Picture | None:
        try:
            values = json.loads(path.read_text())
            picture = Picture(**{f.name: values[f.name] for f in dataclasses.fields(Picture)
                                 if f.name in values})
            if picture.shape not in SHAPES or picture.status not in STATUSES \
                    or uuid.UUID(picture.id).hex != path.stem:
                raise ValueError("not a request")
            datetime.fromisoformat(picture.created_at)
            for name, kinds in (("prompt", str), ("requested_by", str), ("model", str), ("seed", int), ("tries", int),
                                ("error", str | None), ("seconds", int | float | None)):
                if not isinstance(getattr(picture, name), kinds):
                    raise TypeError("not a request")
            if picture.project_id is not None:
                uuid.UUID(picture.project_id)
            if picture.made_at is not None:
                datetime.fromisoformat(picture.made_at)
            return picture
        except (ValueError, TypeError, AttributeError) as e:  # a file someone else put there, or edited
            logger.warning("An image's request can't be read and is left out (%s)", type(e).__name__)
            return None

    def all(self) -> list[Picture]:
        """The newest first."""
        found = []
        for path in self.folder.glob("*.json"):
            with contextlib.suppress(FileNotFoundError):  # deleted since it was listed
                found.append(self._read(path))
        return sorted((p for p in found if p), key=lambda p: (p.created_at, p.id), reverse=True)

    def image(self, id_: str, small: bool = False) -> bytes | None:
        try:
            return self._path(id_, "-small.png" if small else ".png").read_bytes()
        except FileNotFoundError:
            return None

    def keep(self, picture: Picture, full: bytes, small: bytes) -> None:
        self._write(self._path(picture.id, ".png"), full)
        self._write(self._path(picture.id, "-small.png"), small)
        self.save(picture)

    def delete(self, id_: str) -> bool:
        """The image first: when this is cut short, the request is still there to delete again."""
        for end in ("-small.png", ".png", "-small.png.part", ".png.part", ".json.part"):
            self._path(id_, end).unlink(missing_ok=True)
        try:
            self._path(id_, ".json").unlink()
            return True
        except FileNotFoundError:
            return False

    def bytes_used(self) -> int:
        total = 0
        for path in self.folder.glob("*.png"):
            with contextlib.suppress(FileNotFoundError):
                total += path.stat().st_size
        return total


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _whole(work: Callable, *args):
    """A write to the store, in a thread, which a stop waits for. A thread can't be stopped: it would
    write on after the lock is let go, over what the next one did."""
    task = asyncio.ensure_future(asyncio.to_thread(work, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.wait({task})
        raise


def _project(picture: Picture) -> uuid.UUID | None:
    return uuid.UUID(picture.project_id) if picture.project_id else None


# ── Making them ───────────────────────────────────────────────────

class Maker:
    """The one queue of this process. At most one turn on the GPU at a time."""

    def __init__(self, store: Store, broker: gpu_broker.GpuBroker | None = None,
                 new_comfy: Callable[[], comfy.Comfy] = comfy.Comfy, sessions=None,
                 card_busy=None, paused=None, ollama_url: str = gpu_broker.OLLAMA_URL, transport=None):
        """broker, new_comfy, sessions, card_busy, paused and transport: for tests."""
        self.store, self.new_comfy, self.sessions = store, new_comfy, sessions
        self._broker, self._card_busy, self._paused = broker, card_busy, paused
        self.ollama_url, self.transport = ollama_url, transport
        self.held_up: str | None = None  # why the last turn didn't come
        self.making: str | None = None       # the image going now
        # Held while a request's file is read and then changed, so that a delete is never undone
        self.changing = asyncio.Lock()
        self._loaded = False  # the model is read from disk: this turn has made an image
        self._task: asyncio.Task | None = None
        self._asked = False  # something was asked for since the queue was last looked at

    @property
    def broker(self) -> gpu_broker.GpuBroker:
        return self._broker or gpu_broker.get_broker()

    # What the API calls

    async def request(self, prompt: str, shape: str, count: int, requested_by: str,
                      project_id: str | None = None, seed: int | None = None) -> list[Picture]:
        if not (prompt := prompt.strip()):
            raise ImageProblem("Say what should be in the image")
        async with self.changing:
            waiting = len(self._queue(await asyncio.to_thread(self.store.all)))
            if waiting + count > MOST_WAITING:
                raise ImageProblem(f"{waiting} images wait already, and at most {MOST_WAITING} can. "
                                   "Try again once some are made")
            now, seed = _now(), random.randint(0, MAX_SEED) if seed is None else seed
            # A moment apart, so they are made and listed in one order. Each has a seed of its own:
            # the same one would give the same image
            pictures = [Picture(id=str(uuid.uuid4()), prompt=prompt, shape=shape,
                                created_at=(now + timedelta(microseconds=n)).isoformat(timespec="microseconds"),
                                seed=(seed + n) % (MAX_SEED + 1), requested_by=requested_by[:100],
                                project_id=project_id) for n in range(count)]
            try:
                for picture in pictures:
                    await _whole(self.store.save, picture)
            except OSError as e:
                for picture in pictures:  # all of them or none
                    with contextlib.suppress(OSError):
                        await _whole(self.store.delete, picture.id)
                raise ImageProblem(f"This can't be stored on the PC ({e.strerror})") from None
        self.kick()
        return pictures

    async def delete(self, id_: str) -> bool:
        """Also one that waits, or that is made right now: that is stopped."""
        async with self.changing:
            return await _whole(self.store.delete, id_)

    def kick(self) -> None:
        """Starts on what waits, unless that is going on already."""
        self._asked = True
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self._work())

    async def stop(self) -> None:
        """The API stops. What is going is left for the next start."""
        if self._task and not self._task.done():
            self._task.cancel()
            await asyncio.wait({self._task}, timeout=STOP_SECONDS)

    def why_waiting(self) -> str | None:
        """Why the queue doesn't move, for the page."""
        if self.making:
            return None
        ticket = next((t for t in self.broker.status()["waiting"] if t["name"] == TASK), None)
        return f"in the GPU's queue, for {ticket['waiting_for']}" if ticket else self.held_up

    def status_of(self, picture: Picture) -> str:
        """One that is "making" and isn't waits: APEX stopped in the middle of it."""
        return WAITING if picture.status == MAKING and picture.id != self.making else picture.status

    # The work

    def _queue(self, pictures: list[Picture]) -> list[Picture]:
        """What is to be made, the oldest first."""
        return [p for p in reversed(pictures) if self.status_of(p) == WAITING]

    async def _next(self) -> Picture | None:
        queue = self._queue(await asyncio.to_thread(self.store.all))
        return queue[0] if queue else None

    async def _change(self, picture: Picture, **values) -> bool:
        """Writes it down, unless it was deleted meanwhile."""
        async with self.changing:
            if await asyncio.to_thread(self.store.get, picture.id) is None:
                return False
            for name, value in values.items():
                setattr(picture, name, value)
            await _whole(self.store.save, picture)
            return True

    async def _work(self) -> None:
        try:
            while self._asked:
                self._asked = False
                while await self._next():
                    with contextlib.suppress(_GiveWay):
                        await self._turn()
        except (NotNow, gpu_broker.GpuUnavailable) as e:
            self.held_up = str(e)  # the images job looks again within a minute
        except Exception as e:
            # Never lost in silence, and the images job tries again. Only the type: a message could
            # hold a prompt
            self.held_up = f"something failed ({type(e).__name__}). APEX tries again"
            logger.error("Making images failed (%s)", type(e).__name__)

    async def _turn(self) -> None:
        """One turn on the GPU, for as many images as it may make."""
        broker = self.broker
        if not broker.enabled:
            raise NotNow("the GPU broker is off (GPU_BROKER), and without it images could run into a "
                         "game or a question")
        await self._not_paused()
        async with broker.job(MODEL, gpu_broker.BATCH, TASK, stop_on_hold=True):
            # Nothing else of APEX runs on the card now: whatever keeps it busy is someone else's
            if busy := await self._busy():
                raise NotNow(busy)
            try:  # before the chat model goes off the card: in vain, that would come back every minute
                await _whole(self.store.check_room)
            except OSError as e:
                raise NotNow(f"images can't be stored on the PC ({e.strerror})") from None
            self.held_up, self._loaded = "ComfyUI is starting", False
            free = await self._make_room()
            try:
                async with self.new_comfy() as maker:
                    try:
                        if await self._start(maker):
                            self.held_up = None
                            await self._images(maker)
                    finally:
                        # Also when this is cancelled: the card is let go of in any case
                        await asyncio.shield(maker.stop())
            finally:
                if not asyncio.current_task().cancelling():  # the API stops: it doesn't wait for this
                    await self._card_free(free)

    async def _start(self, maker: comfy.Comfy) -> bool:
        try:
            await self._while_allowed(maker.start(), None, gives_way=True)
            return True
        except comfy.NotRunning as e:
            self.held_up = None
            # It would fail the same way every minute, each time taking the chat model off the card
            for picture in self._queue(await asyncio.to_thread(self.store.all)):
                await self._failed(picture, str(e))
            return False

    async def _images(self, maker: comfy.Comfy) -> None:
        for number in range(MOST_IN_A_TURN):
            # Before every image, not only while it is made: one can be done before the first look
            await self._may_go_on(gives_way=True)
            if number and (busy := await self._busy()):  # a game that set no hold
                raise NotNow(busy)
            picture = await self._next()
            if picture is None or not await self._one(maker, picture):
                return

    async def _one(self, maker: comfy.Comfy, picture: Picture) -> bool:
        """Makes one image. Returns whether the turn can go on."""
        if picture.tries >= MOST_TRIES:
            await self._failed(picture, f"APEX stopped or failed {MOST_TRIES} times while it made this one")
            return True
        if not await self._change(picture, status=MAKING, tries=picture.tries + 1):
            return True
        self.making = picture.id
        started = time.monotonic()
        try:
            # The first reads the model from disk, which can take minutes: a question doesn't wait for
            # that. The others take seconds
            images = await self._while_allowed(
                maker.make(picture.prompt, *picture.size, picture.seed), picture,
                gives_way=not self._loaded)
            self._loaded = True
            seconds = round(time.monotonic() - started, 1)
            async with self.changing:
                if await asyncio.to_thread(self.store.get, picture.id) is None:
                    return True
                picture.status, picture.error, picture.seconds = MADE, None, seconds
                picture.made_at = _now().isoformat()
                try:
                    await _whole(self.store.keep, picture, images[comfy.FULL], images[comfy.SMALL])
                except OSError as e:  # a full disk: made again, it would end the same way
                    raise comfy.ComfyError(f"The image was made but could not be stored ({e.strerror})") from None
            await self._log(picture, started, None)
            await emit("image.made", "api", module="core", target=picture.id,
                       project_id=_project(picture), latency_ms=int(seconds * 1000),
                       payload={"shape": picture.shape}, session_factory=self.sessions)
            return True
        except (NotNow, _GiveWay):  # no fault of the image's, and no failed run
            await self._change(picture, status=WAITING, tries=picture.tries - 1)
            raise
        except _Deleted:
            return False  # ComfyUI still works on it: a new turn for the rest
        except comfy.ComfyError as e:
            await self._log(picture, started, str(e))
            if isinstance(e, comfy.NotRunning) and picture.tries < MOST_TRIES:
                # ComfyUI went away, which may not be this image's doing: once more, in a new turn
                await self._change(picture, status=WAITING)
                return False
            if isinstance(e, comfy.NoMemory) and picture.tries < MOST_TRIES:
                # Another program may have taken it since the turn began: it gets a minute
                await self._change(picture, status=WAITING)
                raise NotNow("the graphics card ran out of memory. APEX tries again") from None
            await self._failed(picture, str(e))
            return False
        finally:
            self.making = None

    async def _log(self, picture: Picture, started: float, error: str | None) -> None:
        await log_run(ModelRun(
            task_type=TASK, model=MODEL, provider="local", routing_class="1", data_sensitivity="high",
            cost_usd=Decimal(0), status="failed" if error else "ok", error=error and error[:200],
            project_id=_project(picture), duration_ms=int((time.monotonic() - started) * 1000)),
            self.sessions)

    async def _failed(self, picture: Picture, why: str) -> None:
        if await self._change(picture, status=FAILED, error=why):
            await emit("image.failed", "api", module="core", target=picture.id, status="error",
                       project_id=_project(picture),
                       payload={"error": why[:500]}, session_factory=self.sessions)

    async def _may_go_on(self, gives_way: bool) -> None:
        """Raises what this turn has to stop for, if anything."""
        if held := await self.broker.batch_held():
            raise NotNow(held)
        await self._not_paused()
        if gives_way and any(job["kind"] == gpu_broker.INTERACTIVE for job in self.broker.status()["waiting"]):
            raise _GiveWay

    async def _while_allowed(self, work, picture: Picture | None, gives_way: bool):
        """The result of work (a coroutine), which is stopped where it is for a hold, a pause, or a
        question when it gives way to one, and when its image is deleted."""
        async def watch():
            while True:
                await self._may_go_on(gives_way)
                if picture and await asyncio.to_thread(self.store.get, picture.id) is None:
                    raise _Deleted
                await asyncio.sleep(WATCH_SECONDS)
        task, watching = asyncio.ensure_future(work), asyncio.ensure_future(watch())
        try:
            done, _ = await asyncio.wait({task, watching}, return_when=asyncio.FIRST_COMPLETED)
            return (task if task in done else watching).result()
        finally:
            for going in (task, watching):
                going.cancel()
            await asyncio.gather(task, watching, return_exceptions=True)

    # The card

    async def _busy(self) -> str | None:
        if self._card_busy is None:
            from src.gpu_backlog.run import card_busy  # here: it brings in much that asking for one doesn't need
            return await card_busy()
        return await self._card_busy()

    async def _not_paused(self) -> None:
        from src import night_batch
        try:
            paused = await (self._paused or night_batch.apex_paused)()
        except Exception as e:  # the database is away for a moment: better not than against a pause
            raise NotNow(f"APEX can't tell whether it is paused ({type(e).__name__})") from None
        if paused:
            raise NotNow("APEX is paused (/pause)")

    async def _make_room(self) -> int:
        """Takes Ollama's models off the card, which Ollama does by itself only for a model of its
        own. Returns the memory that is free then. Nothing starts on a card that can't be read."""
        need = gpu_broker.MODEL_BYTES[MODEL] + gpu_broker.HEADROOM_BYTES
        deadline = time.monotonic() + CLEAR_SECONDS
        asked: set[str] = set()
        while True:
            await self._may_go_on(gives_way=True)
            reading = await self.broker.probe.read()
            for name in set(reading.loaded or {}) - asked:
                asked.add(name)
                await self._unload(name)
            free = reading.free_bytes
            if not reading.loaded and free is not None and free >= need:
                return free
            if time.monotonic() >= deadline:
                if free is None:
                    raise NotNow("the graphics card's memory can't be read (nvidia-smi)")
                raise NotNow(f"GPU memory: {free / gpu_broker.GB:.1f} GB free, an image needs "
                             f"{need / gpu_broker.GB:.1f} GB")
            await asyncio.sleep(1)

    async def _unload(self, name: str) -> None:
        try:
            async with httpx.AsyncClient(transport=self.transport, trust_env=False, timeout=10) as client:
                await client.post(f"{self.ollama_url}/api/generate", json={"model": name, "keep_alive": 0})
        except httpx.HTTPError as e:
            logger.warning("Ollama did not unload a model (%s)", type(e).__name__)

    async def _card_free(self, before: int) -> None:
        """Waits until ComfyUI has given the card's memory back, before the next one gets its turn."""
        deadline = time.monotonic() + CLEAR_SECONDS
        while True:
            free = (await self.broker.probe.read()).free_bytes
            if free is not None and free >= before - 10**9:  # None: it can't be read just now
                return
            if time.monotonic() >= deadline:
                logger.warning("The card's memory did not come free after making images")
                return
            await asyncio.sleep(1)


# ── The maker of this process ─────────────────────────────────────

_maker: Maker | None = None


async def get_maker() -> Maker:
    """On the event loop (so async): two calls at once never make two."""
    global _maker
    if _maker is None:
        _maker = Maker(Store(Path(get_settings().images_dir).expanduser()))
    return _maker


async def reset_maker() -> None:
    """For tests, and when the API stops: the next get_maker() makes a new one."""
    global _maker
    if _maker is not None:
        await _maker.stop()
        _maker = None


async def run_job() -> str:
    """The images job, every minute: goes on with what waits, after a hold or a restart. It only
    starts the work, which goes on behind it."""
    from src.scheduler.jobs import SKIPPED
    if get_settings().image_generation:
        (await get_maker()).kick()
    return SKIPPED


# ── By hand ───────────────────────────────────────────────────────

API = "http://127.0.0.1:8001"


async def try_one(prompt: str, shape: str, client: httpx.AsyncClient, poll_seconds: float = 2) -> int:
    """Asks the running API for one image and waits for it: the whole way, as the page goes it."""
    answer = await client.post("/api/images", json={"prompt": prompt, "shape": shape})
    if answer.status_code != 201:
        try:
            said = answer.json()["detail"]
        except (KeyError, TypeError, ValueError):
            said = ""
        print(f"not taken ({answer.status_code}) {said if isinstance(said, str) else ''}".rstrip())
        return 1
    id_, said = answer.json()[0]["id"], None
    while True:
        page = (await client.get("/api/images", params={"limit": 1})).raise_for_status().json()
        found = await client.get(f"/api/images/{id_}")
        if found.status_code == 404:
            print("deleted")
            return 1
        picture = found.raise_for_status().json()
        if picture["status"] == MADE:
            print(f"ok: made in {picture['seconds']} seconds. It is on the dashboard's Images page")
            return 0
        if picture["status"] == FAILED:
            print(f"failed: {picture['error']}")
            return 1
        now = "making it" if picture["status"] == MAKING else f"waiting: {page['why_waiting'] or 'for its turn'}"
        if now != said:
            print(now, flush=True)
            said = now
        await asyncio.sleep(poll_seconds)


async def _main() -> int:
    parser = argparse.ArgumentParser(prog="python -m src.images",
                                     description="One image, through the running API.")
    parser.add_argument("prompt")
    parser.add_argument("--shape", choices=SHAPES, default="square")
    args = parser.parse_args()
    async with httpx.AsyncClient(base_url=API, trust_env=False, timeout=30,
                                 headers={"X-Bot-Auth": get_settings().apex_internal_key}) as client:
        try:
            return await try_one(args.prompt, args.shape, client)
        except httpx.HTTPError as e:
            print(f"the API did not answer ({type(e).__name__})")
            return 1


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))
