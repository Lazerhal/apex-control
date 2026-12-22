"""The GPU broker's queue, holds and memory check, with fake holds and a fake card."""
import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from src import gpu_broker
from src.gpu_broker import (BATCH, GAMING, IN_USE, INTERACTIVE, GpuBroker, GpuHeldNow,
                            GpuUnavailable, Hold,
                            StoredPresence, VramProbe, VramReading, strongest)

QWEN, GPT = "qwen3:14b", "gpt-oss:20b"
GiB = 2**30


class FakePresence:
    def __init__(self, *holds, error=None):
        self.holds, self.error = list(holds), error

    async def read(self):
        if self.error:
            raise self.error
        return self.holds


class FakeProbe:
    """A 16 GB card with 1.5 GB used by Windows, and nothing loaded, unless told otherwise."""

    def __init__(self, free=int(14.5 * GiB), loaded=None):
        self.free, self.loaded, self.reads = free, loaded or {}, 0

    async def read(self):
        self.reads += 1
        return VramReading(free_bytes=self.free, total_bytes=16 * GiB, loaded=dict(self.loaded))


def hold(level, minutes=60, source="manual", reason=None):
    return Hold(level=level, source=source, reason=reason,
                until=datetime.now(timezone.utc) + timedelta(minutes=minutes))


def make(*holds, probe=None, **options):
    return GpuBroker(FakePresence(*holds), probe or FakeProbe(), check_seconds=0.01, **options)


@pytest.fixture(autouse=True)
def no_presence_cache(monkeypatch):
    monkeypatch.setattr(gpu_broker, "PRESENCE_CACHE_SECONDS", 0)


class Job:
    """A job that holds its place on the GPU until let go."""

    def __init__(self, broker, model, kind, name, wait=5):
        self.started, self.done = asyncio.Event(), asyncio.Event()
        self.task = asyncio.create_task(self._run(broker, model, kind, name, wait))

    async def _run(self, broker, model, kind, name, wait):
        async with broker.job(model, kind, name, wait):
            self.started.set()
            await self.done.wait()

    async def finish(self):
        self.done.set()
        await self.task


async def settle():
    for _ in range(20):
        await asyncio.sleep(0.005)


async def test_interactive_jobs_go_before_batch_jobs():
    broker = make()
    first = Job(broker, QWEN, INTERACTIVE, "first")
    second = Job(broker, QWEN, INTERACTIVE, "second")
    await asyncio.gather(first.started.wait(), second.started.wait())
    batch = Job(broker, QWEN, BATCH, "night.doc_draft")
    await settle()
    asked = Job(broker, QWEN, INTERACTIVE, "hermes.chat")
    await settle()
    assert [w["name"] for w in broker.status()["waiting"]] == ["hermes.chat", "night.doc_draft"]
    await first.finish()
    await asked.started.wait()
    await settle()
    assert not batch.started.is_set()  # both slots are taken again
    await second.finish()
    await settle()
    assert not batch.started.is_set()  # it would take the last slot
    await asked.finish()
    await batch.started.wait()
    await batch.finish()
    assert broker.status()["running"] == broker.status()["waiting"] == []


async def test_batch_work_never_takes_the_last_slot():
    broker = make()
    one = Job(broker, QWEN, BATCH, "one")
    await one.started.wait()
    two = Job(broker, QWEN, BATCH, "two")
    await settle()
    assert not two.started.is_set()
    assert broker.status()["waiting"][0]["waiting_for"] == "a free slot"
    asked = Job(broker, QWEN, INTERACTIVE, "scout.research")
    await asked.started.wait()  # the slot batch left free
    await one.finish()
    await settle()
    assert not two.started.is_set()  # it would take the last slot
    await asked.finish()
    await two.started.wait()
    await two.finish()


async def test_another_model_waits_until_the_gpu_is_clear():
    broker = make()
    review = Job(broker, QWEN, BATCH, "local.review")
    await review.started.wait()
    chat = Job(broker, GPT, INTERACTIVE, "hermes.chat")
    await settle()
    assert broker.status()["waiting"][0]["waiting_for"] == f"{QWEN} to finish its jobs"
    # And nothing jumps the queue past it, though it could share the loaded model
    scout = Job(broker, QWEN, INTERACTIVE, "scout.research")
    await settle()
    assert not scout.started.is_set()
    await review.finish()
    await chat.started.wait()
    await chat.finish()
    await scout.started.wait()
    await scout.finish()


async def test_gaming_refuses_questions_at_once_and_holds_batch_work():
    broker = make(hold(GAMING, reason="raid night"))
    with pytest.raises(GpuUnavailable, match=r"Hunter is gaming \(raid night\).*/gpu clear"):
        async with broker.job(GPT, INTERACTIVE, "hermes.chat", wait=5):
            pass
    batch = Job(broker, QWEN, BATCH, "night.doc_draft")
    await settle()
    assert broker.status()["waiting"][0]["waiting_for"] == "Hunter is gaming (raid night)"
    broker.presence.holds = []
    await batch.started.wait()
    await batch.finish()


async def test_in_use_holds_batch_work_but_not_questions():
    broker = make(hold(IN_USE))
    async with broker.job(QWEN, INTERACTIVE, "scout.research", wait=1):
        pass
    with pytest.raises(GpuUnavailable, match="waited for the PC is in use"):
        async with broker.job(QWEN, BATCH, "local.review", wait=0.05):
            pass
    assert broker.status()["waiting"] == []
    assert await broker.batch_held() == "the GPU is held: the PC is in use"


async def test_a_batch_that_would_rather_stop_is_not_kept_waiting():
    broker = make(hold(IN_USE, reason="editing"))
    with pytest.raises(GpuHeldNow, match=r"the GPU is held: the PC is in use \(editing\)"):
        async with broker.job(QWEN, BATCH, "night.doc_draft", wait=600, stop_on_hold=True):
            pass
    assert broker.status()["waiting"] == []
    # Waiting for anything else is still waiting
    broker.presence.holds = []
    running = Job(broker, GPT, INTERACTIVE, "hermes.chat")
    await running.started.wait()
    batch = Job(broker, QWEN, BATCH, "night.doc_draft")
    await settle()
    assert not batch.task.done()
    await running.finish()
    await batch.started.wait()
    await batch.finish()


async def test_the_queue_is_not_locked_while_the_card_is_read():
    gate, reading = asyncio.Event(), asyncio.Event()

    class SlowProbe:
        async def read(self):
            reading.set()
            await gate.wait()
            return VramReading(free_bytes=16 * GiB, total_bytes=16 * GiB, loaded={})
    broker = make(probe=SlowProbe())
    first = Job(broker, QWEN, BATCH, "a")
    await reading.wait()
    assert not broker._cond.locked()
    asked = Job(broker, QWEN, INTERACTIVE, "scout.research")  # joins the queue meanwhile
    await settle()
    assert [w["name"] for w in broker.status()["waiting"]] == ["scout.research", "a"]
    gate.set()
    # The interactive job came first while the card was read, so it starts first
    await asked.started.wait()
    await asked.finish()
    await first.started.wait()
    await first.finish()


@pytest.mark.parametrize("kind, level, error", [
    (INTERACTIVE, GAMING, GpuUnavailable), (BATCH, IN_USE, GpuHeldNow)])
async def test_a_hold_set_while_the_card_is_read_counts(kind, level, error):
    presence = FakePresence()

    class Probe:
        async def read(self):
            presence.holds = [hold(level)]  # set by /gpu just now
            return VramReading(free_bytes=16 * GiB, total_bytes=16 * GiB, loaded={})
    broker = GpuBroker(presence, Probe(), check_seconds=0.01)
    with pytest.raises(error):
        async with broker.job(QWEN, kind, "a", wait=1, stop_on_hold=True):
            pytest.fail("started under the hold")
    assert broker.status()["running"] == broker.status()["waiting"] == []


async def test_a_batch_behind_others_stops_on_a_hold_at_once():
    broker = make()
    running = Job(broker, QWEN, BATCH, "running")
    await running.started.wait()
    ahead = Job(broker, GPT, INTERACTIVE, "hermes.chat")  # waits for qwen to finish
    await settle()
    broker.presence.holds = [hold(IN_USE)]
    with pytest.raises(GpuHeldNow):
        async with broker.job(QWEN, BATCH, "local.review", wait=60, stop_on_hold=True):
            pass
    await running.finish()
    await ahead.started.wait()
    await ahead.finish()


async def test_a_read_that_hangs_does_not_outlast_the_wait(monkeypatch):
    monkeypatch.setattr(gpu_broker, "PRESENCE_TIMEOUT", 60)

    class Hung:
        async def read(self):
            await asyncio.sleep(60)
    broker = GpuBroker(Hung(), FakeProbe())
    started = asyncio.get_running_loop().time()
    with pytest.raises(GpuUnavailable, match="took longer than the wait"):
        async with broker.job(QWEN, INTERACTIVE, "a", wait=0.1):
            pass
    assert asyncio.get_running_loop().time() - started < 2
    assert broker.status()["waiting"] == []


async def test_nothing_starts_once_the_wait_is_over():
    broker = make()
    running = Job(broker, QWEN, INTERACTIVE, "running")
    await running.started.wait()
    # A free slot on the loaded model, but no time left to take it
    with pytest.raises(GpuUnavailable, match="waited for its turn"):
        async with broker.job(QWEN, INTERACTIVE, "late", wait=0):
            pytest.fail("started after its wait")
    await running.finish()


async def test_reads_that_keep_overlapping_changes_are_never_used(monkeypatch):
    monkeypatch.setattr(gpu_broker, "BATCH_CHECK_SECONDS", 0.05)

    class Presence:
        async def read(self):
            await asyncio.sleep(0.001)
            broker.forget_hold()  # a /gpu change during every read
            return []  # what each read saw from before the change
    broker = GpuBroker(Presence(), FakeProbe())
    with pytest.raises(GpuUnavailable, match="took longer than the wait"):
        async with broker.job(QWEN, BATCH, "a", wait=0.05):
            pytest.fail("a stale 'no hold' let it through")
    assert await broker.batch_held() == "the GPU holds kept changing while they were read"


async def test_a_read_that_overlaps_one_change_is_read_again():
    reads = []

    class Presence:
        async def read(self):
            reads.append(1)
            if len(reads) == 1:
                broker.forget_hold()  # /gpu gaming, committed during the first read
                return []
            return [hold(GAMING)]
    broker = GpuBroker(Presence(), FakeProbe())
    assert (await broker.hold()).level == GAMING and len(reads) == 2


def test_the_strongest_hold_counts():
    short_gaming, long_use = hold(GAMING, 5), hold(IN_USE, 300, "morpheus")
    assert strongest([long_use, short_gaming]) is short_gaming
    assert strongest([hold(IN_USE, 5), long_use]) is long_use
    assert strongest([]) is None


async def test_holds_that_cannot_be_read_hold_nothing_back():
    broker = GpuBroker(FakePresence(error=OSError("database down")), FakeProbe())
    async with broker.job(QWEN, BATCH, "night.doc_draft", wait=1):
        pass
    assert await broker.batch_held() is None


async def test_holds_that_cannot_be_read_keep_the_last_one_read():
    presence = FakePresence(hold(GAMING))
    broker = GpuBroker(presence, FakeProbe())
    assert (await broker.hold()).level == GAMING
    presence.error = OSError("database blip")
    assert (await broker.hold()).level == GAMING
    with pytest.raises(GpuUnavailable, match="gaming"):
        async with broker.job(QWEN, INTERACTIVE, "a", wait=1):
            pass
    presence.holds, presence.error = [hold(GAMING, minutes=-1)], OSError("still down")
    broker._last_hold = presence.holds[0]  # the last one read has ended since
    assert await broker.hold() is None


async def test_a_read_that_overlaps_a_new_hold_is_not_kept(monkeypatch):
    monkeypatch.setattr(gpu_broker, "PRESENCE_CACHE_SECONDS", 60)
    gate, reading = asyncio.Event(), asyncio.Event()
    old = []

    class Presence:
        def __init__(self):
            self.holds = []

        async def read(self):
            holds = list(self.holds)  # what the database had when the read began
            if not old:
                old.append(holds)
                reading.set()
                await gate.wait()
            return holds
    presence = Presence()
    broker = GpuBroker(presence, FakeProbe())
    looking = asyncio.create_task(broker.hold())
    await reading.wait()
    presence.holds = [hold(GAMING)]  # /gpu gaming, committed meanwhile
    broker.forget_hold()
    gate.set()
    assert (await looking).level == GAMING  # read again, not the stale "no hold"
    assert (await broker.hold()).level == GAMING


async def test_a_model_waits_for_the_memory_to_load_it():
    probe = FakeProbe(free=int(9 * GiB))  # a game holds the rest
    broker = make(probe=probe)
    with pytest.raises(GpuUnavailable, match=r"GPU memory: 9\.7 GB free, qwen3:14b needs 11\.9 GB"):
        async with broker.job(QWEN, BATCH, "night.doc_draft", wait=0.05):
            pass
    waiting = Job(broker, QWEN, INTERACTIVE, "scout.research")
    await settle()
    assert not waiting.started.is_set()
    probe.free = int(14.5 * GiB)  # the game was closed
    await waiting.started.wait()
    await waiting.finish()


async def test_what_ollama_has_loaded_is_counted_as_room():
    # gpt-oss is loaded and Ollama would unload it: its memory is room for qwen
    probe = FakeProbe(free=int(1.5 * GiB), loaded={GPT: int(14.3e9)})
    broker = make(probe=probe)
    async with broker.job(QWEN, BATCH, "night.doc_draft", wait=1):
        pass
    # A loaded model needs no room at all
    probe.free, probe.loaded = 0, {QWEN: int(11e9)}
    async with broker.job(QWEN, INTERACTIVE, "scout.research", wait=1):
        pass


async def test_the_size_ollama_reports_is_used_once_seen():
    probe = FakeProbe(loaded={QWEN: int(6e9)})
    broker = make(probe=probe)
    async with broker.job(QWEN, BATCH, "a", wait=1):
        pass
    probe.loaded, probe.free = {}, int(7e9)  # unloaded since; 6 GB is what it took
    async with broker.job(QWEN, BATCH, "b", wait=1):
        pass


@pytest.mark.parametrize("reading", [
    VramReading(free_bytes=None, total_bytes=None, loaded={}),  # no nvidia-smi
    VramReading(free_bytes=0, total_bytes=16 * GiB, loaded={}),
    VramReading(free_bytes=0, total_bytes=16 * GiB, loaded=None)])  # Ollama didn't answer
async def test_an_unknown_card_or_model_is_not_checked(reading):
    class Probe:
        async def read(self):
            return reading
    broker = make(probe=Probe())
    if reading.free_bytes is None or reading.loaded is None:
        async with broker.job(QWEN, BATCH, "a", wait=1):
            pass
    async with broker.job("whisper-large-v3", INTERACTIVE, "voice memo", wait=1):
        pass


async def test_memory_is_read_only_to_load_a_model():
    probe = FakeProbe()
    broker = make(probe=probe)
    first = Job(broker, QWEN, INTERACTIVE, "a")
    await first.started.wait()
    async with broker.job(QWEN, INTERACTIVE, "b", wait=1):
        pass
    await first.finish()
    assert probe.reads == 1


async def test_a_job_given_up_or_cancelled_leaves_the_queue():
    broker = make()
    running = Job(broker, QWEN, BATCH, "running")
    await running.started.wait()
    behind = Job(broker, GPT, INTERACTIVE, "behind", wait=0.05)
    later = Job(broker, GPT, INTERACTIVE, "later")
    await settle()
    with pytest.raises(GpuUnavailable, match=f"waited for {QWEN} to finish its jobs"):
        await behind.task
    later.task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await later.task
    assert broker.status()["waiting"] == []
    await running.finish()
    async with broker.job(GPT, INTERACTIVE, "next", wait=1):
        assert [r["name"] for r in broker.status()["running"]] == ["next"]


async def test_a_job_that_fails_gives_its_slot_back():
    broker = make()
    with pytest.raises(RuntimeError):
        async with broker.job(QWEN, INTERACTIVE, "a", wait=1):
            raise RuntimeError("model down")
    assert broker.status()["running"] == []


async def test_turned_off_nothing_waits():
    broker = make(hold(GAMING), probe=FakeProbe(free=0), enabled=False)
    async with broker.job(QWEN, BATCH, "a", wait=0):
        async with broker.job(GPT, INTERACTIVE, "b", wait=0):
            assert broker.status()["running"] == []
    assert await broker.batch_held() is None


async def test_a_kind_must_be_known():
    with pytest.raises(ValueError):
        async with make().job(QWEN, "urgent", "a"):
            pass


async def test_the_status_shows_the_hold_and_the_card():
    broker = make(hold(IN_USE, reason="editing video"), probe=FakeProbe(loaded={QWEN: int(11.6e9)}))
    async with broker.job(QWEN, INTERACTIVE, "scout.research", wait=1):
        status = broker.status()
    assert status["hold"]["level"] == IN_USE and status["hold"]["reason"] == "editing video"
    assert status["running"][0] == {"name": "scout.research", "model": QWEN, "kind": INTERACTIVE,
                                    "seconds": 0}
    assert status["memory"]["loaded"] == {QWEN: 11.6}
    assert status["memory"]["free_gb"] == round(14.5 * GiB / 1e9, 1)


# ── Reading the card and the holds ────────────────────────────────

async def test_the_probe_reads_nvidia_smi_and_ollama(monkeypatch):
    monkeypatch.setattr(gpu_broker.shutil, "which", lambda name: "/usr/bin/nvidia-smi")
    asked = []

    async def run(*command):
        asked.append(command)
        return 0, b"14848, 16376\n"

    def ollama(request):
        assert str(request.url) == "http://127.0.0.1:11434/api/ps"
        return httpx.Response(200, json={"models": [{"name": QWEN, "size_vram": 11_600_000_000},
                                                    "junk"]})
    reading = await VramProbe(transport=httpx.MockTransport(ollama), run=run).read()
    assert asked[0][0] == "/usr/bin/nvidia-smi"
    assert (reading.free_bytes, reading.total_bytes) == (14848 * 2**20, 16376 * 2**20)
    assert reading.loaded == {QWEN: 11_600_000_000}


async def test_the_probe_gives_what_it_can(monkeypatch):
    monkeypatch.setattr(gpu_broker.shutil, "which", lambda name: None)

    def down(request):
        raise httpx.ConnectError("no ollama")
    reading = await VramProbe(transport=httpx.MockTransport(down)).read()
    assert (reading.free_bytes, reading.loaded) == (None, None)

    monkeypatch.setattr(gpu_broker.shutil, "which", lambda name: "/usr/bin/nvidia-smi")

    async def broken(*command):
        return 9, b""
    reading = await VramProbe(transport=httpx.MockTransport(down), run=broken).read()
    assert reading.free_bytes is None


async def test_stored_holds_that_have_ended_do_not_count(db):
    now = datetime.now(timezone.utc)
    await db.execute("insert into gpu_presence (source, level, reason, until, set_by) values "
                     "('manual', 'gaming', 'raid', $1, 'telegram'), "
                     "('morpheus', 'in_use', null, $2, 'morpheus')",
                     now + timedelta(hours=1), now - timedelta(minutes=1))
    (only,) = await StoredPresence().read()
    assert (only.source, only.level, only.reason, only.set_by) == ("manual", GAMING, "raid", "telegram")


async def test_the_database_allows_only_known_sources_and_levels(db):
    import asyncpg
    until = datetime.now(timezone.utc)
    for source, level in (("windows", "gaming"), ("manual", "idle")):
        with pytest.raises(asyncpg.CheckViolationError):
            await db.execute("insert into gpu_presence (source, level, until) values ($1, $2, $3)",
                             source, level, until)
