"""Voice memos (src/voice.py) and the /api/austin endpoints, with a fake model and a fake GPU."""
import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from src import gpu_broker, voice
from src.api.routers import austin as router
from src.gpu_broker import GpuBroker, Hold, VramReading

GB = 10**9


class Presence:
    def __init__(self, *holds):
        self.holds = list(holds)

    async def read(self):
        return self.holds


class Probe:
    def __init__(self, free):
        self.free = free

    async def read(self):
        return VramReading(free_bytes=self.free, total_bytes=16 * GB, loaded={"gpt-oss:20b": 14 * GB})


def broker(free=4 * GB, *holds):
    return GpuBroker(Presence(*holds), Probe(free), check_seconds=0.01)


class Run:
    """Stands in for faster-whisper: says which device it ran on, and can fail on one."""

    def __init__(self, fail_on=None, text="hello there"):
        self.devices, self.fail_on, self.text = [], fail_on, text

    def __call__(self, data, model, device, language):
        self.devices.append(device)
        if device == self.fail_on:
            raise RuntimeError("CUDA failed with error out of memory")
        return voice.Heard(text=self.text, device=device, seconds=2.5, language=language)


def transcriber(run, device="auto", gpu=None, free_gb=2.0):
    return voice.Transcriber("large-v3-turbo", device=device, gpu_free_gb=free_gb, language="en",
                             broker=gpu or broker(), run=run)


async def test_the_gpu_when_it_has_room(db):
    run = Run()
    heard = await transcriber(run).transcribe(b"OggS")
    assert (heard.text, heard.device, run.devices) == ("hello there", "cuda", ["cuda"])
    row = await db.fetchrow("select * from model_runs where task_type = 'hermes.transcribe'")
    assert (row["model"], row["provider"], row["routing_class"], row["status"],
            row["data_sensitivity"]) == ("faster-whisper/large-v3-turbo", "local", "1", "ok", "high")


async def test_the_processor_when_the_card_is_full():
    run = Run()
    heard = await transcriber(run, gpu=broker(free=1 * GB)).transcribe(b"OggS")
    assert heard.device == "cpu" and run.devices == ["cpu"]


async def test_the_processor_when_the_card_fails():
    run = Run(fail_on="cuda")
    heard = await transcriber(run).transcribe(b"OggS")
    assert heard.device == "cpu" and run.devices == ["cuda", "cpu"]


async def test_the_processor_while_gaming():
    gaming = Hold(level="gaming", source="manual", reason=None,
                  until=datetime.now(timezone.utc) + timedelta(hours=1))
    run = Run()
    heard = await transcriber(run, gpu=broker(4 * GB, gaming)).transcribe(b"OggS")
    assert heard.device == "cpu" and run.devices == ["cpu"]


async def test_cpu_never_asks_for_the_gpu():
    class NoGpu(GpuBroker):
        def job(self, *args, **kwargs):
            raise AssertionError("the GPU was asked for")
    run = Run()
    gpu = NoGpu(Presence(), Probe(4 * GB))
    assert (await transcriber(run, device="cpu", gpu=gpu).transcribe(b"x")).device == "cpu"


async def test_cuda_skips_the_memory_check_but_still_falls_back():
    run = Run()
    assert (await transcriber(run, device="cuda", gpu=broker(free=0)).transcribe(b"x")).device == "cuda"
    run = Run(fail_on="cuda")
    assert (await transcriber(run, device="cuda").transcribe(b"x")).device == "cpu"


async def test_a_memo_waits_for_the_model_on_the_card_to_finish():
    gpu = broker()
    run = Run()
    async with gpu.job("gpt-oss:20b", gpu_broker.INTERACTIVE, "hermes.chat"):
        task = asyncio.create_task(transcriber(run, gpu=gpu).transcribe(b"x"))
        await asyncio.sleep(0.1)
        assert run.devices == [] and not task.done()
    assert (await task).device == "cuda"


@pytest.mark.parametrize("data,message", [
    (b"", "The memo was empty"),
    (b"x" * (voice.MAX_BYTES + 1), "The memo is too big"),
])
async def test_what_is_refused_before_any_work(data, message):
    run = Run()
    with pytest.raises(voice.VoiceError, match=message):
        await transcriber(run).transcribe(data)
    assert run.devices == []


async def test_a_failure_everywhere_is_one_safe_message(db):
    def run(data, model, device, language):
        raise OSError("/home/hunter/.cache/huggingface secret path")
    with pytest.raises(voice.VoiceError) as error:
        await transcriber(run).transcribe(b"x")
    assert str(error.value) == "Could not work out the memo's words (OSError)"
    row = await db.fetchrow("select status, error from model_runs")
    assert (row["status"], row["error"]) == ("failed", "Could not work out the memo's words (OSError)")


async def test_without_faster_whisper_the_reply_says_how_to_turn_it_on(monkeypatch):
    monkeypatch.setattr(voice, "installed", lambda: False)
    with pytest.raises(voice.VoiceError, match="faster-whisper is not installed"):
        await voice.Transcriber("tiny", device="cpu").transcribe(b"x")


def test_a_device_must_be_known():
    with pytest.raises(ValueError):
        voice.Transcriber("tiny", device="tpu")


# ── The API ───────────────────────────────────────────────────────

@pytest.fixture
def words(app):
    run = Run(text="add a task to APX")
    app.dependency_overrides[router.get_transcriber] = lambda: transcriber(run, device="cpu")
    yield run
    app.dependency_overrides.pop(router.get_transcriber, None)


async def test_transcribe(client, words, db):
    res = await client.post("/api/austin/transcribe", content=b"OggS memo",
                            headers={"Content-Type": "audio/ogg"})
    assert res.status_code == 200, res.text
    assert res.json() == {"text": "add a task to APX", "device": "cpu", "seconds": 2.5,
                          "language": "en"}
    event = await db.fetchrow("select kind, payload::text from events where kind like 'hermes.%'")
    assert event["kind"] == "hermes.transcribe.completed" and "APX" not in event["payload"]


async def test_transcribe_refusals(client, words, db):
    res = await client.post("/api/austin/transcribe", content=b"")
    assert (res.status_code, res.json()["detail"]) == (502, "The memo was empty")
    res = await client.post("/api/austin/transcribe", content=b"x" * (voice.MAX_BYTES + 1))
    assert res.status_code == 413
    assert await db.fetchval("select count(*) from events where kind = 'hermes.transcribe.failed'") == 1


@pytest.mark.parametrize("path", ["/api/austin/transcribe", "/api/austin/understand"])
async def test_needs_a_login(anon, path):
    res = await anon.post(path, json={"text": "x"})
    assert res.status_code == 401


LITELLM = "http://127.0.0.1:4000/v1/chat/completions"


def model_answering(content, seen):
    async def handler(request: httpx.Request):
        assert str(request.url) == LITELLM
        seen.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}],
                                         "usage": {"prompt_tokens": 300, "completion_tokens": 9}})
    from src import llm
    return llm.RoutedModel("local", "sk-test", transport=httpx.MockTransport(handler),
                           gpu_kind=gpu_broker.INTERACTIVE)


@pytest.mark.parametrize("content,expected", [
    ("/task APX Fix the login", {"kind": "command", "command": "/task APX Fix the login",
                                 "question": None}),
    ("`/today`\nbecause they asked", {"kind": "command", "command": "/today", "question": None}),
    ("CHAT", {"kind": "chat", "command": None, "question": None}),
    ("UNCLEAR: Which project?", {"kind": "unclear", "command": None, "question": "Which project?"}),
    ("<think>hmm</think>CHAT", {"kind": "chat", "command": None, "question": None}),
])
async def test_understand(app, client, db, content, expected):
    seen = []
    app.dependency_overrides[router.get_understander] = lambda: model_answering(content, seen)
    try:
        res = await client.post("/api/austin/understand", json={
            "text": "remind me to fix the login on apx", "keys": ["APX", "bad key!"],
            "commands": ["task", "today", "NOT A COMMAND"]})
    finally:
        app.dependency_overrides.pop(router.get_understander, None)
    assert res.status_code == 200, res.text
    assert res.json() == expected
    import json
    body = json.loads(seen[0].content)
    assert body["model"] == "local"
    prompt = body["messages"][1]["content"]
    assert "Project keys: APX\n" in prompt and "Commands this Austin has: /task, /today\n" in prompt
    assert "remind me to fix the login on apx" in prompt
    row = await db.fetchrow("select task_type, data_sensitivity from model_runs")
    assert tuple(row) == ("austin.understand", "high")
    event = await db.fetchrow("select payload::text from events where kind = 'austin.understand.completed'")
    assert "login" not in event["payload"]


async def test_understand_when_the_model_fails(app, client):
    from src import llm

    class Down:
        async def complete(self, *args, **kwargs):
            raise llm.ProviderError("LiteLLM could not be reached (ConnectError)")
    app.dependency_overrides[router.get_understander] = lambda: Down()
    try:
        res = await client.post("/api/austin/understand", json={"text": "x"})
    finally:
        app.dependency_overrides.pop(router.get_understander, None)
    assert (res.status_code, res.json()["detail"]) == (502, "LiteLLM could not be reached (ConnectError)")


@pytest.mark.parametrize("body", [{}, {"text": ""}, {"text": "x" * 2001}, {"text": "x", "other": 1},
                                  {"text": "x", "keys": ["K"] * 201}])
async def test_understand_validation(client, body):
    assert (await client.post("/api/austin/understand", json=body)).status_code == 422


def test_the_understander_is_the_local_model_for_someone_waiting():
    model = router.get_understander()
    assert (model.name, model.spec.on_this_pc, model.gpu_kind) == ("local", True, gpu_broker.INTERACTIVE)


async def test_a_memo_given_up_on_keeps_the_gpu_until_its_thread_is_done():
    import threading
    started, release = threading.Event(), threading.Event()

    def slow(data, model, device, language):
        started.set()
        release.wait(5)
        return voice.Heard(text="late", device=device, seconds=1, language=None)
    gpu = broker()
    t = transcriber(slow, gpu=gpu)
    task = asyncio.create_task(t.transcribe(b"x"))
    while not started.is_set():
        await asyncio.sleep(0.01)
    task.cancel()
    await asyncio.sleep(0.1)
    # The thread can't be stopped: the turn and the GPU job are still held, so no second model loads
    assert t.turn.locked() and [j["name"] for j in gpu.status()["running"]] == ["voice memo"]
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not t.turn.locked() and gpu.status()["running"] == []
