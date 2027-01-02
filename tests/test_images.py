"""Image generation (src/images.py, src/comfy.py, /api/images) against a stand-in for ComfyUI. No model
and no GPU: what the real ComfyUI does is only known once it runs on Hunter's PC."""
import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import threading
import uuid
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from src import comfy, gpu_broker, images
from src.db.session import AsyncSessionLocal
from tests.conftest import INTERNAL_KEY

ROOT = Path(__file__).parent.parent
SECRET = "a zebra nobody may hear about"
GIB = 2**30


def chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def png(width: int, height: int, *extra: bytes) -> bytes:
    return (comfy.PNG + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)) + b"".join(extra)
            + chunk(b"IDAT", zlib.compress(b"\0" * (width + 1) * height)) + chunk(b"IEND", b""))


class FakeComfyUI:
    """ComfyUI's API, as far as APEX uses it."""

    def __init__(self):
        self.calls: list[str] = []
        self.graphs: list[dict] = []
        self.freed = []
        self.up = True
        self.hang = False             # never finishes
        self.forgets = 0              # so many jobs are lost, as when it ends and is started again
        self.refuse: dict | None = None
        self.fail: dict | None = None  # the status of a failed run
        self.during = None            # called with each piece of work

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api")
        self.calls.append(path)
        if self.up is not True:
            raise self.up("no")
        if path == "/system_stats":
            return httpx.Response(200, json={})
        if path == "/prompt":
            graph = json.loads(request.content)["prompt"]
            self.graphs.append(graph)
            if self.during:
                await self.during()
            if self.refuse:
                return httpx.Response(400, json=self.refuse)
            return httpx.Response(200, json={"prompt_id": str(len(self.graphs)), "number": 1})
        if path == "/queue":
            going = [[1, str(len(self.graphs)), {}, {}, []]] if self.hang else []
            return httpx.Response(200, json={"queue_running": going, "queue_pending": []})
        if path.startswith("/history/"):
            id_ = path.rsplit("/", 1)[1]
            if self.hang or len(self.graphs) <= self.forgets:
                return httpx.Response(200, json={})
            return httpx.Response(200, json={id_: {
                "status": self.fail or {"status_str": "success", "completed": True, "messages": []},
                "outputs": {node: {"images": [{"filename": f"{node}_{id_}.png", "subfolder": "", "type": "temp"}]}
                            for node in ("full", "small")}}})
        if path == "/view":
            assert request.url.params["type"] == "temp"
            node, id_ = request.url.params["filename"].removesuffix(".png").split("_")
            size = self.graphs[int(id_) - 1]["canvas" if node == "full" else "smaller"]["inputs"]
            return httpx.Response(200, content=png(
                size["width"], size["height"], chunk(b"tEXt", b"prompt\0" + SECRET.encode())))
        if path in ("/interrupt", "/free"):
            self.freed.append((path, json.loads(request.content)))
            return httpx.Response(200)
        raise AssertionError(path)


class Presence:
    def __init__(self):
        self.holds = []

    async def read(self):
        return list(self.holds)

    def game(self):
        self.holds = [gpu_broker.Hold(level="gaming", source="morpheus",
                                      until=datetime.now(timezone.utc) + timedelta(minutes=3))]


class Card:
    """16 GB, of which Ollama's model and ComfyUI take their part."""

    def __init__(self):
        self.ollama = {"qwen3:14b": int(11e9)}
        self.other = int(1.5e9)
        self.comfyui = 0  # what ComfyUI holds
        self.unloaded = []

    async def read(self):
        free = 16 * GIB - self.other - self.comfyui - sum(self.ollama.values())
        return gpu_broker.VramReading(free_bytes=free, total_bytes=16 * GIB, loaded=dict(self.ollama))

    def answer(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert request.url.path == "/api/generate" and body["keep_alive"] == 0
        self.unloaded.append(body["model"])
        self.ollama.pop(body["model"], None)
        return httpx.Response(200, json={"done": True})


@pytest.fixture
def quick(monkeypatch):
    monkeypatch.setattr(images, "WATCH_SECONDS", 0.02)
    monkeypatch.setattr(gpu_broker, "PRESENCE_CACHE_SECONDS", 0)


@pytest.fixture
def comfyui():
    return FakeComfyUI()


@pytest.fixture
def presence():
    return Presence()


@pytest.fixture
def card():
    return Card()


@pytest.fixture
async def maker(tmp_path, quick, comfyui, presence, card):
    async def no(): return None
    def new():
        return comfy.Comfy(transport=httpx.MockTransport(comfyui), poll_seconds=0.01, start_seconds=0.05,
                           make_seconds=2)
    made = images.Maker(
        images.Store(tmp_path / "images"), gpu_broker.GpuBroker(presence, card, check_seconds=0.02), new,
        card_busy=no, paused=no, transport=httpx.MockTransport(card.answer))
    yield made
    await made.stop()


async def ask(maker, prompt=SECRET, count=1, shape="square", **rest):
    return await maker.request(prompt, shape, count, "tester", **rest)


async def done(maker):
    await asyncio.wait_for(maker._task, 5)


def now(maker, picture):
    return maker.store.get(picture.id)


# ── The work for ComfyUI ──────────────────────────────────────────

def test_the_graph_hangs_together_and_uses_the_files_setup_gets():
    graph = comfy.graph("a deer", 1216, 832, 7)
    for node in graph.values():
        for value in node["inputs"].values():
            if isinstance(value, list):
                assert value[0] in graph
    assert graph["prompt"]["inputs"]["text"] == "a deer"
    assert graph["sampled"]["inputs"]["seed"] == 7 and graph["sampled"]["inputs"]["steps"] == 8
    got = {line.split()[1] for line in (ROOT / "infra/images/models.txt").read_text().splitlines()}
    assert got == {f"diffusion_models/{comfy.DIFFUSION}", f"text_encoders/{comfy.TEXT_ENCODER}",
                   f"vae/{comfy.VAE}"}


def test_every_shape_is_one_the_model_takes():
    for width, height in images.SHAPES.values():
        assert width % 16 == height % 16 == 0 and 0.9e6 < width * height < 1.2e6


def test_a_png_keeps_the_picture_and_loses_the_words():
    words = chunk(b"tEXt", b"prompt\0" + SECRET.encode()), chunk(b"eXIf", b"x"), chunk(b"iTXt", b"workflow")
    assert comfy.clean_png(png(4, 3, *words), 4, 3) == png(4, 3)


@pytest.mark.parametrize("data", [
    b"", b"GIF89a", png(4, 4), png(4, 3)[:-5], png(4, 3).replace(b"IDAT", b"IDAX"),
    comfy.PNG + chunk(b"tEXt", b"first") + png(4, 3)[8:]])
def test_anything_else_is_no_image(data):
    with pytest.raises(comfy.ComfyError):
        comfy.clean_png(data, 4, 3)


# ── The queue ─────────────────────────────────────────────────────

async def test_an_image_is_made_and_kept_with_its_prompt(maker, comfyui, card, db):
    picture, = await ask(maker, shape="wide", seed=5)
    assert now(maker, picture).status == "waiting"
    await done(maker)
    kept = now(maker, picture)
    assert (kept.status, kept.prompt, kept.seed, kept.error) == ("made", SECRET, 5, None)
    assert maker.store.image(picture.id) == png(1344, 768)
    assert maker.store.image(picture.id, small=True) == png(504, 288)
    # The chat model was taken off the card first, and ComfyUI let go of it after
    assert card.unloaded == ["qwen3:14b"]
    assert [path for path, _ in comfyui.freed] == ["/interrupt", "/free"]
    assert comfyui.freed[1][1] == {"unload_models": True, "free_memory": True}
    assert maker.broker.status()["running"] == []
    row = await db.fetchrow("select * from model_runs")
    assert (row["task_type"], row["model"], row["status"], row["cost_usd"]) == (
        "image.make", "z-image-turbo", "ok", 0)


async def test_several_are_made_in_one_turn_each_with_its_own_seed(maker, comfyui):
    asked = await ask(maker, count=3, seed=images.MAX_SEED - 1)
    await done(maker)
    assert [g["sampled"]["inputs"]["seed"] for g in comfyui.graphs] == [images.MAX_SEED - 1, images.MAX_SEED, 0]
    assert comfyui.calls.count("/free") == 1
    assert [p.id for p in maker.store.all()] == [p.id for p in reversed(asked)]


async def test_the_prompt_is_in_its_file_alone(maker, comfyui, db, caplog):
    caplog.set_level(logging.DEBUG)
    await ask(maker)
    await done(maker)
    comfyui.fail = {"status_str": "error", "messages": [["execution_error", {
        "node_type": "KSampler", "exception_type": "RuntimeError", "exception_message": SECRET}]]}
    failed, = await ask(maker)
    await done(maker)
    assert now(maker, failed).error == "ComfyUI failed in KSampler (RuntimeError)"
    comfyui.fail, comfyui.refuse = None, {"error": {"type": "x", "message": SECRET}, "node_errors": {"prompt": {
        "class_type": "UNETLoader", "errors": [{"type": "value_not_in_list", "details": SECRET,
                                                "extra_info": {"input_name": "unet_name"}}]}}}
    refused, = await ask(maker)
    await done(maker)
    assert "UNETLoader: value_not_in_list unet_name" in now(maker, refused).error
    for table in ("events", "model_runs"):
        assert SECRET not in str([dict(r) for r in await db.fetch(f"select * from {table}")])
    assert await db.fetchval("select count(*) from events where kind = 'image.failed'") == 2
    assert SECRET not in caplog.text and SECRET.encode() not in maker.store.image(
        next(p.id for p in maker.store.all() if p.status == "made"))


async def test_files_are_for_hunters_user_only(maker):
    picture, = await ask(maker)
    await done(maker)
    assert stat.S_IMODE(maker.store.folder.stat().st_mode) == 0o700
    files = list(maker.store.folder.iterdir())
    assert len(files) == 3 and all(stat.S_IMODE(f.stat().st_mode) == 0o600 for f in files)
    assert maker.store.bytes_used() == sum(f.stat().st_size for f in files if f.suffix == ".png")


async def test_too_many_waiting_are_refused(maker, presence):
    presence.game()
    await ask(maker, count=images.MOST_WAITING - 1)
    with pytest.raises(images.ImageProblem, match="23 images wait already"):
        await ask(maker, count=2)
    with pytest.raises(images.ImageProblem, match="Say what"):
        await ask(maker, prompt="  ")


# ── Never in the way ──────────────────────────────────────────────

async def test_nothing_starts_while_hunter_games(maker, presence, comfyui, card):
    presence.game()
    picture, = await ask(maker)
    await done(maker)
    assert now(maker, picture).status == "waiting" and comfyui.calls == [] and card.unloaded == []
    assert "Hunter is gaming" in maker.why_waiting()
    presence.holds = []
    maker.kick()  # as the images job does every minute
    await done(maker)
    assert now(maker, picture).status == "made" and maker.why_waiting() is None


async def test_a_game_stops_the_image_going_now_which_is_made_later(maker, presence, comfyui, db):
    comfyui.hang = True
    async def game(): presence.game()
    comfyui.during = game
    first, second = await ask(maker, count=2)
    await done(maker)
    assert [now(maker, p).status for p in (first, second)] == ["waiting", "waiting"]
    assert now(maker, first).tries == 0  # no fault of its own
    assert len(comfyui.graphs) == 1 and [p for p, _ in comfyui.freed] == ["/interrupt", "/free"]
    assert maker.broker.status()["running"] == []
    assert await db.fetchval("select count(*) from model_runs") == 0  # nothing failed
    comfyui.hang, comfyui.during, presence.holds = False, None, []
    maker.kick()
    await done(maker)
    assert [now(maker, p).status for p in (first, second)] == ["made", "made"]


async def test_a_hold_while_comfyui_starts_stops_it_too(maker, presence, comfyui):
    class Starting(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            presence.game()
            await asyncio.sleep(0 if "free" in str(request.url) or "interrupt" in str(request.url) else 10)
            return httpx.Response(200)
    maker.new_comfy = lambda: comfy.Comfy(transport=Starting(), poll_seconds=0.01)
    picture, = await ask(maker)
    await done(maker)
    assert now(maker, picture).status == "waiting" and "gaming" in maker.held_up


@pytest.mark.parametrize("which, why", [("_card_busy", "something else is using the GPU (80%)"),
                                        ("_paused", "APEX is paused (/pause)")])
async def test_a_busy_card_or_a_pause_keeps_it_waiting(maker, comfyui, card, which, why):
    async def yes(): return why
    setattr(maker, which, yes)
    picture, = await ask(maker)
    await done(maker)
    assert now(maker, picture).status == "waiting" and maker.why_waiting() == why
    assert comfyui.calls == [] and card.unloaded == []


async def test_without_the_broker_nothing_is_made(maker, comfyui):
    maker._broker.enabled = False
    await ask(maker)
    await done(maker)
    assert comfyui.calls == [] and "GPU_BROKER" in maker.why_waiting()


async def test_too_little_memory_keeps_it_waiting(maker, card, comfyui, monkeypatch):
    monkeypatch.setattr(images, "CLEAR_SECONDS", 0)
    card.other = int(9e9)  # the broker itself sees that it doesn't fit, whatever Ollama gives back
    monkeypatch.setitem(gpu_broker.WAIT_SECONDS, gpu_broker.BATCH, 0.1)
    await ask(maker)
    await done(maker)
    assert comfyui.calls == [] and "GPU memory" in maker.why_waiting()


async def test_ollama_that_keeps_its_model_keeps_it_waiting(maker, card, comfyui, monkeypatch):
    monkeypatch.setattr(images, "CLEAR_SECONDS", 0)
    maker.transport = httpx.MockTransport(lambda request: httpx.Response(500))
    await ask(maker)
    await done(maker)
    assert comfyui.calls == [] and "GPU memory: 4.7 GB free, an image needs" in maker.why_waiting()


async def test_a_question_goes_before_the_rest(maker, comfyui):
    order, asked = [], None

    async def question():
        async with maker.broker.job("qwen3:14b", gpu_broker.INTERACTIVE, "scout", 5):
            order.append("question")

    async def during():
        nonlocal asked
        order.append("image")
        if len(order) == 2:  # the model is loaded by then: this one is let finish
            asked = asyncio.create_task(question())
            await asyncio.sleep(0.05)
    comfyui.during = during
    pictures = await ask(maker, count=3)
    await done(maker)
    await asked
    assert order == ["image", "image", "question", "image"]
    assert {now(maker, p).status for p in pictures} == {"made"}


async def test_a_question_stops_the_start_and_the_loading(maker, comfyui):
    """Either can take minutes, and a question waits at most one."""
    order, questions, new = [], [], maker.new_comfy

    async def question(name):
        async with maker.broker.job("qwen3:14b", gpu_broker.INTERACTIVE, name, 5):
            order.append(name)

    class Slow(httpx.AsyncBaseTransport):
        """The first ComfyUI never starts and the second never ends its first image."""
        async def handle_async_request(self, request):
            path = request.url.path
            if len(questions) == 0 and path == "/api/system_stats":
                questions.append(asyncio.create_task(question("while it starts")))
                await asyncio.sleep(10)
            if len(questions) == 1 and "/history/" in path:
                questions.append(asyncio.create_task(question("while it loads")))
                await asyncio.sleep(10)
            return await comfyui(request)
    maker.new_comfy = lambda: comfy.Comfy(transport=Slow(), poll_seconds=0.01)
    # One that is given up on comes first: the next is still the one that loads the model
    maker.store.save(images.Picture(id=str(uuid.uuid4()), created_at="2026-01-01T00:00:00+00:00", prompt="x",
                                    shape="square", seed=1, requested_by="t", status="making", tries=3))
    picture, = await ask(maker)
    await done(maker)
    await asyncio.gather(*questions)
    assert order == ["while it starts", "while it loads"]
    assert now(maker, picture).status == "made" and now(maker, picture).tries == 1


@pytest.mark.parametrize("what", ["pause", "game", "unseen game"])
async def test_what_comes_between_two_quick_images_stops_the_rest(maker, comfyui, presence, monkeypatch, what):
    monkeypatch.setattr(images, "WATCH_SECONDS", 60)  # they are made faster than it looks
    came = False
    async def paused(): return came and what == "pause"
    async def busy(): return "something else is using the GPU (90%)" if came and what == "unseen game" else None
    maker._paused, maker._card_busy = paused, busy
    async def during():
        nonlocal came
        came = True
        if what == "game":
            presence.game()
    comfyui.during = during
    await ask(maker, count=3)
    await done(maker)
    assert len(comfyui.graphs) == 1 and [p.status for p in maker.store.all()] == ["waiting", "waiting", "made"]
    assert maker.why_waiting()


async def test_one_asked_for_as_the_queue_ends_is_made_too(maker, comfyui, monkeypatch):
    second = None
    real = maker._next
    async def next_():
        nonlocal second
        found = await real()
        if found is None and second is None:  # the folder was read, and only then this one came
            second, = await ask(maker)
        return found
    monkeypatch.setattr(maker, "_next", next_)
    await ask(maker)
    await done(maker)
    assert now(maker, second).status == "made"


async def test_an_old_reason_is_not_shown_once_it_is_over(maker, presence, comfyui):
    presence.game()
    await ask(maker)
    await done(maker)
    presence.holds = []
    seen = []
    async def during(): seen.append(maker.why_waiting())
    async def busy(): return None
    async def start(request):
        seen.append(maker.why_waiting())
        return await comfyui(request)
    comfyui.during = during
    maker.new_comfy = lambda: comfy.Comfy(transport=httpx.MockTransport(start), poll_seconds=0.01)
    maker.kick()
    await done(maker)
    assert seen[0] == "ComfyUI is starting" and set(seen[1:]) == {None} and maker.why_waiting() is None


@pytest.mark.parametrize("ends", ["made", "failed"])
async def test_the_next_one_gets_its_turn_once_the_memory_is_back(maker, comfyui, card, ends):
    """Also one whose size the broker doesn't know, so that it looks at no memory itself."""
    seen, asked = [], []

    async def question():
        async with maker.broker.job("a model of unknown size", gpu_broker.INTERACTIVE, "scout", 5):
            seen.append(card.comfyui)

    async def during():
        card.comfyui = int(9e9)
        if ends == "failed":
            comfyui.fail = {"status_str": "error", "messages": []}

    async def answer(request):
        if request.url.path == "/api/free":  # it takes a while to end
            asked.append(asyncio.create_task(question()))
            asyncio.get_running_loop().call_later(0.3, lambda: setattr(card, "comfyui", 0))
        return await comfyui(request)
    comfyui.during = during
    maker.new_comfy = lambda: comfy.Comfy(transport=httpx.MockTransport(answer), poll_seconds=0.01)
    picture, = await ask(maker)
    await done(maker)
    await asked[0]
    assert seen == [0] and now(maker, picture).status == ends


async def test_images_wait_behind_what_runs_and_say_so(maker):
    async with maker.broker.job("qwen3:14b", gpu_broker.BATCH, "night"):
        await ask(maker)
        await asyncio.sleep(0.1)
        assert maker.why_waiting() == "in the GPU's queue, for qwen3:14b to finish its jobs"
    await done(maker)


# ── When it goes wrong ────────────────────────────────────────────

@pytest.mark.parametrize("error, said", [(httpx.ConnectError, "isn't there"), (httpx.ReadError, "did not start")])
async def test_a_service_that_does_not_start_fails_all_at_once(maker, comfyui, error, said):
    comfyui.up = error
    pictures = await ask(maker, count=2)
    await done(maker)
    assert all(now(maker, p).status == "failed" and said in now(maker, p).error for p in pictures)
    assert maker.broker.status()["running"] == []


async def test_an_address_that_opens_again_within_seconds_is_waited_for(maker, comfyui):
    comfyui.up = httpx.ConnectError
    asyncio.get_running_loop().call_later(0.02, lambda: setattr(comfyui, "up", True))
    picture, = await ask(maker)
    await done(maker)
    assert now(maker, picture).status == "made"


@pytest.mark.parametrize("times, status", [(1, "made"), (3, "failed")])
async def test_one_whose_comfyui_goes_away_is_made_again_three_times_at_most(maker, comfyui, times, status):
    async def crash():
        if len(comfyui.graphs) <= times:
            raise httpx.ReadError("gone")
    comfyui.during = crash
    picture, = await ask(maker)
    await done(maker)
    assert now(maker, picture).status == status and len(comfyui.graphs) == min(times + 1, 3)
    assert status == "made" or "went away" in now(maker, picture).error


@pytest.mark.parametrize("for_good", [False, True])
async def test_nothing_starts_on_a_card_that_can_not_be_read(maker, card, comfyui, monkeypatch, for_good):
    reads, real = [], card.read
    async def read():
        reads.append(1)
        return gpu_broker.VramReading(None, None, None) if for_good or len(reads) < 4 else await real()
    monkeypatch.setattr(card, "read", read)
    monkeypatch.setattr(images, "CLEAR_SECONDS", 0 if for_good else 30)
    picture, = await ask(maker)
    await asyncio.wait_for(maker._task, 15)
    if for_good:
        assert comfyui.calls == [] and now(maker, picture).status == "waiting"
        assert maker.why_waiting() == "the graphics card's memory can't be read (nvidia-smi)"
    else:
        assert card.unloaded == ["qwen3:14b"] and now(maker, picture).status == "made"


@pytest.mark.parametrize("times, status", [(1, "made"), (3, "failed")])
async def test_one_a_new_comfyui_knows_nothing_of_is_made_again(maker, comfyui, times, status):
    comfyui.forgets = times
    picture, = await ask(maker)
    await done(maker)
    assert now(maker, picture).status == status and len(comfyui.graphs) == min(times + 1, 3)
    assert now(maker, picture).error == (None if status == "made" else "The image service started again while it worked")


async def test_a_hold_takes_back_its_own_try_alone(maker, comfyui, presence):
    picture, = await ask(maker)
    picture.tries = 2  # it failed twice before
    maker.store.save(picture)
    comfyui.hang = True
    async def game(): presence.game()
    comfyui.during = game
    await done(maker)
    assert (now(maker, picture).status, now(maker, picture).tries) == ("waiting", 2)


async def test_a_card_that_can_not_be_read_for_a_moment_is_read_again(maker, card, monkeypatch):
    reads, real = [], card.read
    async def read():
        reads.append(1)
        reading = await real()
        return gpu_broker.VramReading(None, None, None) if len(reads) == 1 else reading
    monkeypatch.setattr(card, "read", read)
    await maker._card_free(int(1e9))
    assert len(reads) == 2


async def test_a_stop_waits_for_a_write_that_has_begun(maker, monkeypatch):
    begun, go_on, keep = threading.Event(), threading.Event(), maker.store.keep
    def slow(*args):
        begun.set()
        go_on.wait(5)
        return keep(*args)
    monkeypatch.setattr(maker.store, "keep", slow)
    picture, = await ask(maker)
    await asyncio.to_thread(begun.wait, 5)
    stopping = asyncio.create_task(maker.stop())
    deleting = asyncio.create_task(maker.delete(picture.id))
    await asyncio.sleep(0.05)
    assert not stopping.done() and not deleting.done()
    go_on.set()
    await stopping
    assert await deleting and maker.store.all() == [] and not list(maker.store.folder.glob(f"{picture.id}*"))


async def test_one_that_fails_does_not_keep_the_rest(maker, comfyui):
    comfyui.fail = {"status_str": "error", "messages": [["execution_error", {
        "node_type": "VAEDecode", "exception_type": "RuntimeError"}]]}
    async def later():
        if len(comfyui.graphs) == 2:
            comfyui.fail = None
    comfyui.during = later
    first, second = await ask(maker, count=2)
    await done(maker)
    assert now(maker, first).error == "ComfyUI failed in VAEDecode (RuntimeError)"
    assert now(maker, second).status == "made"


@pytest.mark.parametrize("times, status, kind, message", [
    (1, "made", "torch.OutOfMemoryError", "Allocation failed"), (3, "failed", "torch.OutOfMemoryError", None),
    (1, "made", "RuntimeError", "CUDA error: Out of memory")])
async def test_one_that_runs_out_of_memory_is_made_again_three_times_at_most(
        maker, comfyui, times, status, kind, message):
    async def full():
        comfyui.fail = {"status_str": "error", "messages": [["execution_error", {
            "node_type": "VAEDecode", "exception_type": kind, "exception_message": message}]]} \
            if len(comfyui.graphs) <= times else None
    comfyui.during = full
    picture, = await ask(maker)
    await done(maker)
    # Not at once: what took the memory gets until the images job looks again
    assert now(maker, picture).status == "waiting" and len(comfyui.graphs) == 1
    assert maker.why_waiting() == "the graphics card ran out of memory. APEX tries again"
    for _ in range(3):
        maker.kick()
        await done(maker)
    assert now(maker, picture).status == status and len(comfyui.graphs) == min(times + 1, 3)
    assert now(maker, picture).error == (None if status == "made" else "The graphics card ran out of memory")


async def test_the_chat_model_stays_while_another_program_has_the_memory(maker, card, comfyui):
    card.other, card.ollama = int(9e9), {"qwen3:8b": int(5e9)}
    await ask(maker)
    await asyncio.sleep(0.1)
    assert card.unloaded == [] and comfyui.calls == [] and "in the GPU's queue" in maker.why_waiting()


async def test_one_that_takes_too_long_is_stopped(maker, comfyui):
    comfyui.hang = True
    new = maker.new_comfy
    def short():
        made = new()
        made.make_seconds = 0.05
        return made
    maker.new_comfy = short
    picture, = await ask(maker)
    await done(maker)
    assert "took longer" in now(maker, picture).error and ("/interrupt", {}) in comfyui.freed


@pytest.mark.parametrize("answer", [{}, {"1": {"status": {"status_str": "success"}, "outputs": {}}}, []])
async def test_an_answer_of_another_shape_is_a_failure(maker, comfyui, answer):
    async def odd(request):
        if "/history/" in request.url.path:
            return httpx.Response(200, json=answer)
        return await comfyui(request)
    maker.new_comfy = lambda: comfy.Comfy(transport=httpx.MockTransport(odd), poll_seconds=0.01, make_seconds=0.1)
    picture, = await ask(maker)
    await done(maker)
    assert now(maker, picture).status == "failed"


async def test_what_was_going_when_apex_stopped_is_made_after_it(maker, comfyui, tmp_path):
    comfyui.hang = True
    picture, = await ask(maker)
    while not comfyui.graphs:
        await asyncio.sleep(0.01)
    await maker.stop()
    assert now(maker, picture).status == "making" and maker.status_of(picture) == "waiting"
    assert [p for p, _ in comfyui.freed] == ["/interrupt", "/free"]
    assert maker.broker.status()["running"] == []
    comfyui.hang = False
    maker.kick()
    await done(maker)
    assert now(maker, picture).status == "made"


async def test_the_scheduler_stops_before_the_queue(app, monkeypatch):
    """Its images job would start the queue again."""
    import contextlib
    from src import main
    order = []

    @contextlib.asynccontextmanager
    async def scheduler():
        yield
        order.append("scheduler")
    async def reset(): order.append("images")
    monkeypatch.setattr(main, "scheduler_running", scheduler)
    monkeypatch.setattr(main, "reset_maker", reset)
    async with main.lifespan(app):
        pass
    assert order == ["scheduler", "images"]


async def test_one_apex_never_gets_through_is_given_up(maker, comfyui):
    picture = images.Picture(id=str(uuid.uuid4()), created_at=datetime.now(timezone.utc).isoformat(), prompt="x",
                             shape="square", seed=1, requested_by="t", status="making", tries=3)
    maker.store.save(picture)
    maker.kick()
    await done(maker)
    assert now(maker, picture).status == "failed" and comfyui.graphs == []


async def test_a_deleted_one_is_not_made(maker, presence, comfyui):
    presence.game()
    gone, kept = await ask(maker, count=2)
    await done(maker)
    assert await maker.delete(gone.id) and not await maker.delete(gone.id)
    presence.holds = []
    maker.kick()
    await done(maker)
    assert len(comfyui.graphs) == 1 and now(maker, gone) is None and now(maker, kept).status == "made"


async def test_deleting_the_one_being_made_stops_it_and_leaves_nothing(maker, comfyui):
    comfyui.hang = True
    gone, kept = await ask(maker, count=2)
    while not comfyui.graphs:
        await asyncio.sleep(0.01)
    comfyui.hang = True
    await maker.delete(gone.id)
    while len(comfyui.graphs) < 2:
        await asyncio.sleep(0.01)
    comfyui.hang = False
    await done(maker)
    assert {f.name.split(".")[0].removesuffix("-small") for f in maker.store.folder.iterdir()} == {
        uuid.UUID(kept.id).hex}


@pytest.mark.parametrize("full", ["little room", "no writing"])
async def test_a_full_disk_leaves_the_chat_model_on_the_card(maker, comfyui, card, monkeypatch, full):
    picture, = await ask(maker)
    def refuse(*args): raise OSError(28, "No space left on device")
    with monkeypatch.context() as patch:
        if full == "little room":
            patch.setattr(images.shutil, "disk_usage", lambda path: shutil._ntuple_diskusage(10**9, 10**9, 10**8))
        else:
            patch.setattr(maker.store, "_write", refuse)
        for _ in range(2):  # every minute
            await done(maker)
            assert card.unloaded == [] and comfyui.calls == [] and now(maker, picture).status == "waiting"
            assert maker.why_waiting() == "images can't be stored on the PC (No space left on device)"
            maker.kick()
        await done(maker)
    maker.kick()
    await done(maker)
    assert now(maker, picture).status == "made"
    assert sorted(f.suffix for f in maker.store.folder.iterdir()) == [".json", ".png", ".png"]


async def test_a_request_that_can_not_be_stored_is_refused_whole(maker, monkeypatch):
    replace, calls = os.replace, []
    def full(*args):
        calls.append(1)
        if len(calls) == 2:
            raise OSError(28, "No space left on device")
        replace(*args)
    monkeypatch.setattr(images.os, "replace", full)
    with pytest.raises(images.ImageProblem, match="No space left on device"):
        await ask(maker, count=3)
    assert len(calls) == 2 and list(maker.store.folder.iterdir()) == []


async def test_a_full_disk_is_said(maker, comfyui, monkeypatch):
    def full(*args): raise OSError(28, "No space left on device")
    monkeypatch.setattr(maker.store, "keep", full)
    picture, = await ask(maker)
    await done(maker)
    assert "could not be stored (No space left on device)" in now(maker, picture).error
    assert len(comfyui.graphs) == 1


async def test_what_nobody_foresaw_is_tried_three_times(maker, comfyui):
    async def odd(): raise RuntimeError(SECRET)
    comfyui.during = odd
    picture, = await ask(maker)
    for _ in range(3):
        await done(maker)
        assert maker.why_waiting() == "something failed (RuntimeError). APEX tries again"
        maker.kick()
    await done(maker)
    assert now(maker, picture).status == "failed" and len(comfyui.graphs) == 3


async def test_a_database_that_is_away_costs_no_try(maker, comfyui):
    async def away(): raise OSError("no database")
    maker._paused = away
    picture, = await ask(maker)
    await done(maker)
    assert now(maker, picture).tries == 0 and "can't tell whether it is paused" in maker.why_waiting()
    assert comfyui.calls == []


async def test_files_that_are_no_request_are_left_out(maker):
    picture, = await ask(maker)
    await done(maker)
    folder = maker.store.folder
    (folder / "notes.json").write_text("[]")
    (folder / f"{uuid.uuid4().hex}.json").write_text("{broken")
    good = json.loads((folder / f"{uuid.UUID(picture.id).hex}.json").read_text())
    for wrong in ({"id": 5}, {"project_id": "shop"}, {"prompt": None}, {"created_at": 5}, {"shape": []}, {"seed": None},
                  {"made_at": "soon"}, {"seconds": "3"}):
        other = str(uuid.uuid4())
        (folder / f"{uuid.UUID(other).hex}.json").write_text(json.dumps({**good, "id": other, **wrong}))
    (folder / f"{uuid.uuid4().hex}.json").write_text((folder / f"{uuid.UUID(picture.id).hex}.json").read_text())
    assert [p.id for p in maker.store.all()] == [picture.id]


def test_an_id_is_never_a_path(tmp_path):
    with pytest.raises(ValueError):
        images.Store(tmp_path).image("../../etc/passwd")


# ── /api/images ───────────────────────────────────────────────────

@pytest.fixture
async def on(app, maker, monkeypatch):
    from src.config import get_settings
    monkeypatch.setattr(get_settings(), "image_generation", True)
    app.dependency_overrides[images.get_maker] = lambda: maker
    yield maker
    del app.dependency_overrides[images.get_maker]


async def test_ask_see_download_delete(client, on, db):
    await client.post("/api/projects", json={"name": "Demo", "key": "DMO", "type": "saas"})
    res = await client.post("/api/images", json={
        "prompt": "A Deer, at dawn: fog & frost", "project": "dmo", "shape": "portrait", "count": 2})
    assert res.status_code == 201, res.text
    first = res.json()[0]
    assert (first["status"], first["project"]["key"], first["width"], first["height"]) == (
        "waiting", "DMO", 832, 1216)
    await done(on)
    assert (await client.get(f"/api/images/{first['id']}")).json()["status"] == "made"
    page = (await client.get("/api/images", params={"project": "DMO", "limit": 1})).json()
    assert (page["on"], page["total"], page["waiting"], page["why_waiting"], len(page["images"])) == (
        True, 2, 0, None, 1)
    assert page["stored_bytes"] > 0
    file = await client.get(f"/api/images/{first['id']}/file")
    assert file.content == png(832, 1216) and file.headers["content-type"] == "image/png"
    assert re.fullmatch(r'inline; filename="a-deer-at-dawn-fog-frost-[0-9a-f]{6}\.png"',
                        file.headers["content-disposition"])
    assert file.headers["x-content-type-options"] == "nosniff" and file.headers["cache-control"] == "no-store"
    small = await client.get(f"/api/images/{first['id']}/file", params={"small": True})
    assert small.content == png(312, 456)
    assert (await client.delete(f"/api/images/{first['id']}")).status_code == 200
    for path in ("", "/file"):
        assert (await client.get(f"/api/images/{first['id']}{path}")).status_code == 404
    assert (await client.delete(f"/api/images/{first['id']}")).status_code == 404
    assert await db.fetchval("select project_id is not null from model_runs limit 1")


async def test_other_parts_use_it_with_their_key(anon, on):
    headers = {"X-Bot-Auth": INTERNAL_KEY}
    res = await anon.post("/api/images", json={"prompt": "A deer"}, headers=headers)
    assert res.status_code == 201 and res.json()[0]["requested_by"] == "apex-telegram-bot"
    assert (await anon.get("/api/images")).status_code == 401
    assert (await anon.get(f"/api/images/{res.json()[0]['id']}/file")).status_code == 401
    assert (await anon.post("/api/images", json={"prompt": "A deer"})).status_code == 401


async def test_it_is_off_until_turned_on(client, app, maker, comfyui):
    app.dependency_overrides[images.get_maker] = lambda: maker
    try:
        res = await client.post("/api/images", json={"prompt": "A deer"})
        assert res.status_code == 503 and "README" in res.json()["detail"]
        assert (await client.get("/api/images")).json()["on"] is False
        assert await images.run_job() == "skipped" and images._maker is None
    finally:
        del app.dependency_overrides[images.get_maker]
    assert comfyui.calls == []


@pytest.mark.parametrize("body", [
    {}, {"prompt": ""}, {"prompt": "x" * 2001}, {"prompt": "x", "shape": "huge"}, {"prompt": "x", "count": 5},
    {"prompt": "x", "count": 0}, {"prompt": "x", "seed": -1}, {"prompt": "x\0y"}])
async def test_odd_requests_are_refused(client, on, body):
    assert (await client.post("/api/images", json=body)).status_code == 422
    assert on.store.all() == []


async def test_blank_words_and_unknown_projects_are_refused(client, on):
    assert (await client.post("/api/images", json={"prompt": "  "})).status_code == 409
    assert (await client.post("/api/images", json={"prompt": "x", "project": "NOPE"})).status_code == 404
    assert (await client.get("/api/images", params={"project": "NOPE"})).status_code == 404


async def test_one_that_waits_has_no_file_yet(client, on, presence):
    presence.game()
    id_ = (await client.post("/api/images", json={"prompt": "A deer"})).json()[0]["id"]
    assert (await client.get(f"/api/images/{id_}/file")).status_code == 404
    on.store._write(on.store._path(id_, ".png"), png(4, 4))  # there, but never said to be made
    assert (await client.get(f"/api/images/{id_}/file")).status_code == 404
    await done(on)
    page = (await client.get("/api/images")).json()
    assert page["waiting"] == 1 and "gaming" in page["why_waiting"]


async def test_a_deleted_projects_images_stay(client, on):
    project = (await client.post("/api/projects", json={"name": "Demo", "key": "DMO", "type": "saas"})).json()
    await client.post("/api/images", json={"prompt": "A deer", "project": "DMO"})
    await done(on)
    assert (await client.delete(f"/api/projects/{project['id']}")).status_code in (200, 204)
    page = (await client.get("/api/images")).json()
    assert page["total"] == 1 and page["images"][0]["project"] is None


async def test_by_hand(client, on, comfyui, capsys):
    assert await images.try_one("A deer", "square", client, poll_seconds=0.01) == 0
    assert "ok: made in" in capsys.readouterr().out
    await done(on)
    comfyui.up = httpx.ConnectError
    assert await images.try_one("A deer", "square", client, poll_seconds=0.01) == 1
    assert "failed: The image service isn't there" in capsys.readouterr().out


async def test_the_job_goes_on_with_what_waits(on, presence, monkeypatch):
    monkeypatch.setattr(images, "_maker", on)
    presence.game()
    picture, = await ask(on)
    await done(on)
    presence.holds = []
    assert await images.run_job() == "skipped"
    await done(on)
    assert now(on, picture).status == "made"


async def test_the_real_checks_are_the_ones_used(maker, monkeypatch):
    """What the other tests stand in for: the card's own look, and /pause."""
    from src import night_batch
    from src.gpu_backlog import run
    async def busy(): return "busy"
    async def paused(): return True
    monkeypatch.setattr(run, "card_busy", busy)
    monkeypatch.setattr(night_batch, "apex_paused", paused)
    maker._card_busy = maker._paused = None
    assert await maker._busy() == "busy"
    with pytest.raises(images.NotNow, match="paused"):
        await maker._not_paused()


# ── infra/images ──────────────────────────────────────────────────

def unit(name: str) -> str:
    return (ROOT / "infra/images" / name).read_text()


def test_the_service_is_this_pcs_alone_and_has_no_internet():
    assert "ListenStream=127.0.0.1:8188\n" in unit("apex-images.socket")
    assert comfy.URL == "http://127.0.0.1:8188"
    for name in ("apex-images.service", "apex-comfyui.service"):
        assert "PrivateNetwork=yes" in unit(name) and "DynamicUser=yes" in unit(name)
    start = re.search(r"^ExecStart=(.*)$", unit("apex-comfyui.service"), re.M)[1]
    for option in ("--listen 127.0.0.1", "--disable-all-custom-nodes", "--offline", "--disable-metadata"):
        assert option in start
    assert "--exit-idle-time=10s" in unit("apex-images.service") and "StopWhenUnneeded=yes" in unit("apex-comfyui.service")


def test_everything_it_gets_is_at_one_version_with_its_sum():
    lines = unit("requirements.txt").splitlines()
    packages = [line for line in lines if line and not line.startswith(("#", " "))]
    assert len(packages) > 90 and all(re.fullmatch(r"[\w.-]+==[\w.]+ \\", p) for p in packages)
    for at, line in enumerate(lines):
        if line in packages:
            assert re.fullmatch(r"    --hash=sha256:[0-9a-f]{64}( \\)?", lines[at + 1])
    assert all(re.fullmatch(r"[0-9a-f]{64} [\w/.]+ \d+", line) for line in unit("models.txt").splitlines())
    setup = unit("setup.sh")
    assert re.search(r"^COMMIT=[0-9a-f]{40}$", setup, re.M) and re.search(r"/resolve/[0-9a-f]{40}/", setup)
    assert "--require-hashes" in setup and "--only-binary :all:" in setup


# Stand-ins for the programs setup.sh calls: they write down what they were asked and get nothing
FAKES = {
    "git": """
case "$*" in
  "init -q "*) mkdir -p "$3" ;;
  *"rev-parse FETCH_HEAD"*) echo "$FAKE_COMMIT" ;;
  *"rev-parse HEAD") cat "$2/HEAD" 2>/dev/null || exit 1 ;;
  *"checkout -q "*) echo "${@: -1}" > "$2/HEAD"; touch "$2/requirements.txt" ;;
esac""",
    "curl": """
while [[ $1 != --output ]]; do shift; done
printf '%s' "$FAKE_MODEL" > "$2" """,
    "python3.12": """
case "$*" in
  *version_info*) echo 3.12 ;;
  "-m venv "*) mkdir -p "$3/bin"; cp "$0" "$3/bin/python" ;;
  *get_device_name*) echo "  A card" ;;
esac""",
}


@pytest.fixture
def setup(tmp_path):
    """Runs a copy of setup.sh whose models are one small file."""
    bin_, here, home = tmp_path / "bin", tmp_path / "infra", tmp_path / "home"
    for folder in (bin_, here):
        folder.mkdir()
    for name, body in FAKES.items():
        (bin_ / name).write_text(f'#!/usr/bin/env bash\necho "{name} $*" >> "$FAKE_LOG"\n{body}\n')
        (bin_ / name).chmod(0o755)
    for name in ("setup.sh", "requirements.txt"):
        shutil.copy(ROOT / "infra/images" / name, here)
    (here / "models.txt").write_text(f"{hashlib.sha256(b'a model').hexdigest()} vae/ae.safetensors 1\n")
    log = tmp_path / "log"
    commit = re.search(r"^COMMIT=(\w+)$", (here / "setup.sh").read_text(), re.M)[1]

    def run(*args, **env):
        log.write_text("")
        done = subprocess.run(["bash", str(here / "setup.sh"), *args], capture_output=True, text=True, timeout=30, env={
            "PATH": f"{bin_}:{os.environ['PATH']}", "HOME": str(tmp_path), "FAKE_LOG": str(log),
            "FAKE_COMMIT": commit, "FAKE_MODEL": "a model", "APEX_IMAGES_HOME": str(home),
            "APEX_IMAGES_PYTHON": str(bin_ / "python3.12"), "APEX_IMAGES_ALLOW_ROOT": "1", **env})
        return done, log.read_text()
    run.home = home
    return run


@pytest.mark.skipif(sys.platform != "linux", reason="setup.sh is for Linux")
def test_setup_gets_everything_once(setup):
    assert setup("--check")[0].returncode == 1
    done, asked = setup()
    assert done.returncode == 0, done.stderr
    assert "--require-hashes" in asked and asked.count("curl ") == 1
    assert (setup.home / "models/vae/ae.safetensors").read_text() == "a model"
    assert (setup.home / "comfyui/HEAD").exists() and (setup.home / "venv/bin/python").exists()
    checked, _ = setup("--check")
    assert checked.returncode == 0 and checked.stdout.count("ok ") == 3
    done, asked = setup()
    assert done.returncode == 0 and "curl" not in asked and "pip install" not in asked and "fetch" not in asked


def test_setup_refuses_another_file_or_version(setup):
    done, _ = setup(FAKE_MODEL="something else")
    assert done.returncode == 1 and "is not the file APEX was made for" in done.stderr
    assert not [f for f in (setup.home / "models").rglob("*") if f.is_file()]
    shutil.rmtree(setup.home)
    done, asked = setup(FAKE_COMMIT="0" * 40)
    assert done.returncode == 1 and "Nothing was installed" in done.stderr
    assert "pip install" not in asked and not (setup.home / "comfyui").exists()
