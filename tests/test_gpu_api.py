"""The GPU broker through the API and Austin: /api/gpu, /gpu, and the model calls that wait on it."""
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from src import gpu_broker, hermes as hermes_module, night_batch
from src.config import get_settings
from src.hermes import Hermes, HermesError
from src.llm import GpuHeldError, ProviderError, RoutedModel
from tests.conftest import INTERNAL_KEY
from tests.test_austin_projects import bot, send  # noqa: F401 (bot is a fixture)
from tests.test_night_batch import folders  # noqa: F401 (a fixture)

BOT = {"X-Bot-Auth": INTERNAL_KEY}


@pytest.fixture(autouse=True)
def no_card(monkeypatch):
    """No nvidia-smi and no Ollama: the memory check is left out."""
    monkeypatch.setattr(gpu_broker.shutil, "which", lambda name: None)

    async def nothing_loaded(self):
        return {}
    monkeypatch.setattr(gpu_broker.VramProbe, "_ollama", nothing_loaded)


async def test_no_hold_at_first(client):
    state = (await client.get("/api/gpu")).json()
    assert state["enabled"] is True and state["slots"] == gpu_broker.SLOTS
    assert (state["hold"], state["holds"], state["running"], state["waiting"]) == (None, [], [], [])


async def test_a_hold_is_set_moved_and_cleared(client, db):
    res = await client.put("/api/gpu/holds/manual",
                           json={"level": "gaming", "reason": " raid night ", "minutes": 90})
    assert res.status_code == 200, res.text
    state = res.json()
    assert state["changed"] is True
    assert {k: state["hold"][k] for k in ("source", "level", "reason", "set_by")} == {
        "source": "manual", "level": "gaming", "reason": "raid night", "set_by": "tester"}
    until = datetime.fromisoformat(state["hold"]["until"])
    assert timedelta(minutes=89) < until - datetime.now(timezone.utc) <= timedelta(minutes=90)
    # The same level again only moves its end
    again = (await client.put("/api/gpu/holds/manual", json={"level": "gaming"})).json()
    assert again["changed"] is False and again["hold"]["reason"] is None
    assert datetime.fromisoformat(again["hold"]["until"]) > until  # 4 hours by default
    kinds = [r["kind"] for r in await db.fetch("select kind from events order by seq")]
    assert kinds == ["gpu.hold.set"]

    cleared = (await client.delete("/api/gpu/holds/manual")).json()
    assert (cleared["changed"], cleared["hold"], cleared["holds"]) == (True, None, [])
    assert (await client.delete("/api/gpu/holds/manual")).json()["changed"] is False
    assert [r["kind"] for r in await db.fetch("select kind from events order by seq")] == [
        "gpu.hold.set", "gpu.hold.cleared"]


async def test_the_strongest_hold_counts(client):
    await client.put("/api/gpu/holds/manual", json={"level": "in_use", "minutes": 600})
    await client.put("/api/gpu/holds/morpheus", json={"level": "gaming"})
    state = (await client.get("/api/gpu")).json()
    assert (state["hold"]["source"], state["hold"]["level"]) == ("morpheus", "gaming")
    assert [h["source"] for h in state["holds"]] == ["manual", "morpheus"]
    # Morpheus's hold lasts 3 minutes unless renewed
    until = datetime.fromisoformat(state["holds"][1]["until"])
    assert until - datetime.now(timezone.utc) <= timedelta(minutes=3)


async def test_a_hold_that_has_ended_does_not_count(client, db):
    await db.execute("insert into gpu_presence (source, level, until) values ('manual', 'gaming', $1)",
                     datetime.now(timezone.utc) - timedelta(seconds=1))
    state = (await client.get("/api/gpu")).json()
    assert (state["hold"], state["holds"]) == (None, [])
    # Clearing it changes nothing anyone could see
    assert (await client.delete("/api/gpu/holds/manual")).json()["changed"] is False


async def test_anyone_signed_in_may_hold_but_only_the_owner_clears(anon, client):
    assert (await anon.get("/api/gpu")).status_code == 401
    res = await anon.put("/api/gpu/holds/manual", json={"level": "in_use"}, headers=BOT)
    assert res.status_code == 200 and res.json()["hold"]["set_by"] == "apex-telegram-bot"
    assert (await anon.delete("/api/gpu/holds/manual", headers=BOT)).status_code == 403
    assert (await client.get("/api/gpu")).json()["hold"]["level"] == "in_use"


async def test_only_the_owner_makes_a_hold_weaker_or_shorter(anon, client):
    assert (await client.put("/api/gpu/holds/manual",
                             json={"level": "gaming", "minutes": 600})).status_code == 200
    for body in ({"level": "in_use", "minutes": 900}, {"level": "gaming", "minutes": 1}):
        res = await anon.put("/api/gpu/holds/manual", json=body, headers=BOT)
        assert res.status_code == 403 and "weaker or shorter" in res.json()["detail"]
    # Stronger or longer is fine for anyone
    assert (await anon.put("/api/gpu/holds/manual", json={"level": "gaming", "minutes": 900},
                           headers=BOT)).status_code == 200
    # And the owner may do either
    res = await client.put("/api/gpu/holds/manual", json={"level": "in_use", "minutes": 5})
    assert res.status_code == 200 and res.json()["hold"]["level"] == "in_use"


@pytest.mark.parametrize("path, body", [
    ("/api/gpu/holds/windows", {"level": "gaming"}),
    ("/api/gpu/holds/manual", {"level": "idle"}),
    ("/api/gpu/holds/manual", {"level": "gaming", "minutes": 0}),
    ("/api/gpu/holds/manual", {"level": "gaming", "minutes": 24 * 60 + 1}),
    ("/api/gpu/holds/manual", {"level": "gaming", "until": "never"}),
    ("/api/gpu/holds/manual", {"level": "gaming", "reason": "x" * 201})])
async def test_a_bad_hold_is_refused(client, path, body):
    assert (await client.put(path, json=body)).status_code == 422


async def test_turned_off_it_says_so(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "gpu_broker", False)
    gpu_broker.reset_broker()
    assert (await client.get("/api/gpu")).json()["enabled"] is False


# ── Austin's /gpu ─────────────────────────────────────────────────

async def test_gpu_from_telegram(bot, client):
    assert (await send(bot, "/gpu")).startswith("GPU free: no hold.\nNothing running.")
    reply = await send(bot, "/gpu gaming 2 raid night")
    assert reply.startswith("GPU held: raid night. Pausing all GPU work (gaming) until ")
    assert "set by manual" in reply and reply.endswith("/gpu clear to let it go on.")
    hold = (await client.get("/api/gpu")).json()["hold"]
    assert (hold["level"], hold["reason"], hold["set_by"]) == ("gaming", "raid night", "telegram")
    until = datetime.fromisoformat(hold["until"]) - datetime.now(timezone.utc)
    assert timedelta(minutes=119) < until <= timedelta(minutes=120)
    assert "Pausing batch work (PC in use)" in await send(bot, "/gpu using")
    assert (await send(bot, "/gpu clear")).startswith("GPU holds cleared.\nGPU free")
    assert (await send(bot, "/gpu clear")).startswith("There was no GPU hold.")


async def test_gpu_clear_ends_every_source_s_hold(bot, client, db):
    await client.put("/api/gpu/holds/morpheus", json={"level": "gaming", "minutes": 600})
    await client.put("/api/gpu/holds/manual", json={"level": "in_use"})
    assert (await send(bot, "/gpu clear")).startswith("GPU holds cleared.\nGPU free")
    assert await db.fetchval("select count(*) from gpu_presence") == 0
    events = await db.fetch("select payload from events where kind = 'gpu.hold.cleared' order by seq")
    assert [e["payload"] for e in events] in (
        ['{"source": "manual"}', '{"source": "morpheus"}'],
        [{"source": "manual"}, {"source": "morpheus"}])


async def test_clearing_every_hold_is_for_the_owner(anon):
    assert (await anon.delete("/api/gpu/holds", headers=BOT)).status_code == 403


@pytest.mark.parametrize("text", ["/gpu nap", "/gpu clear now", "/gpu free"])
async def test_gpu_usage(bot, text):
    assert (await send(bot, text)).startswith("Usage:\n/gpu")


@pytest.mark.parametrize("hours", ["25", "-1", "100", "0", "0.001"])
async def test_gpu_hours_are_checked(bot, client, hours):
    assert (await send(bot, f"/gpu gaming {hours} raid")).startswith(
        "Hours must be at least a minute and at most 24")
    assert (await client.get("/api/gpu")).json()["hold"] is None


async def test_gpu_hours_can_be_a_fraction(bot, client):
    await send(bot, "/gpu using 0.25")
    until = datetime.fromisoformat((await client.get("/api/gpu")).json()["hold"]["until"])
    assert timedelta(minutes=14) < until - datetime.now(timezone.utc) <= timedelta(minutes=15)


async def test_a_long_gpu_reply_is_split(bot, monkeypatch):
    from tests.test_austin_projects import message
    waiting = [{"name": f"job {n}", "kind": "batch", "model": "qwen3:14b", "seconds": n,
                "waiting_for": "a free slot " + "x" * 60} for n in range(200)]

    async def state(*args, **kwargs):
        return {"enabled": True, "hold": None, "running": [], "waiting": waiting, "memory": None}
    monkeypatch.setattr(bot, "api_json", state)
    update, replies = message("/gpu")
    await bot.cmd_gpu(update, None)
    assert len(replies) > 1 and all(len(r) <= 4096 for r in replies)
    assert "job 199" in replies[-1]


async def test_a_hold_is_not_set_by_an_edited_message(bot, client):
    assert (await send(bot, "/gpu gaming", edited=True)).startswith("Edited messages are not acted on")
    assert (await client.get("/api/gpu")).json()["hold"] is None


def test_the_reply_shows_jobs_and_memory():
    from src.telegram_bot.bot import gpu_reply
    reply = gpu_reply({
        "enabled": False, "hold": None,
        "running": [{"name": "hermes.chat", "kind": "interactive", "model": "gpt-oss:20b",
                     "seconds": 12}],
        "waiting": [{"name": "night.doc_draft", "kind": "batch", "model": "qwen3:14b",
                     "seconds": 3, "waiting_for": "gpt-oss:20b to finish its jobs"}],
        "memory": {"free_gb": 2.1, "total_gb": 17.2, "loaded": {"gpt-oss:20b": 14.3}}})
    assert reply == (
        "The GPU broker is off (GPU_BROKER=false): local model calls run at once.\n"
        "GPU free: no hold.\nRunning:\n- hermes.chat (interactive, gpt-oss:20b, 12s)\n"
        "Waiting:\n- night.doc_draft (batch, qwen3:14b, 3s): waiting for gpt-oss:20b to finish "
        "its jobs\nMemory: 2.1 of 17.2 GB free, loaded: gpt-oss:20b 14.3 GB")


# ── The model calls that wait on it ───────────────────────────────

async def gaming(client):
    res = await client.put("/api/gpu/holds/manual", json={"level": "gaming", "reason": "raid"})
    assert res.status_code == 200


async def test_a_question_to_the_local_model_is_refused_while_gaming(client, db):
    await gaming(client)
    asked = []
    model = RoutedModel("local", "key", httpx.MockTransport(lambda r: asked.append(r)),
                        gpu_kind=gpu_broker.INTERACTIVE)
    with pytest.raises(ProviderError, match=r"GPU is paused: Hunter is gaming \(raid\)"):
        await model.complete("s", "u", task_type="scout.research", sensitive=True)
    assert asked == []
    row = await db.fetchrow("select status, error from model_runs")
    assert row["status"] == "failed" and "gaming" in row["error"]


async def test_an_outside_model_does_not_wait_for_the_gpu(client):
    await gaming(client)
    answer = {"choices": [{"message": {"content": "ok"}}]}
    model = RoutedModel("nemotron", "key", httpx.MockTransport(
        lambda r: httpx.Response(200, json=answer)))
    assert await model.complete("s", "u", task_type="t", sensitive=False) == "ok"


async def test_a_model_call_takes_its_place_on_the_gpu(db):
    seen = []

    def handler(request):
        seen.append(gpu_broker.get_broker().status()["running"])
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})
    model = RoutedModel("local", "key", httpx.MockTransport(handler))
    assert await model.complete("s", "u", task_type="local.review", sensitive=True) == "ok"
    [[job]] = seen
    assert (job["name"], job["kind"], job["model"]) == ("local.review", "batch", "qwen3:14b")
    assert gpu_broker.get_broker().status()["running"] == []


def test_a_gpu_kind_must_be_known():
    with pytest.raises(ValueError):
        RoutedModel("local", "key", gpu_kind="urgent")


def test_scout_asks_the_local_model_as_interactive():
    from src.scout.pipeline import Scout
    scout = Scout.from_settings(get_settings())
    assert scout.providers["local"].gpu_kind == gpu_broker.INTERACTIVE
    assert scout.providers["nvidia"].spec.on_this_pc is False


async def test_hermes_is_refused_while_gaming(client, tmp_path, db):
    await gaming(client)
    hermes = Hermes("key", tmp_path / "s", httpx.MockTransport(lambda r: pytest.fail("asked")))
    with pytest.raises(HermesError, match=r"can't answer now: the GPU is paused: Hunter is gaming"):
        await hermes.ask("hello")
    assert (await db.fetchrow("select status from model_runs"))["status"] == "failed"


async def test_hermes_holds_its_place_while_it_answers(tmp_path):
    seen = []

    def handler(request):
        seen.append(gpu_broker.get_broker().status()["running"])
        if request.url.path == "/api/sessions":
            return httpx.Response(201, json={"session": {"id": "api_1"}})
        return httpx.Response(200, json={"status": "completed", "session_id": "api_1",
                                         "message": {"content": "hi"}})
    hermes = Hermes("key", tmp_path / "s", httpx.MockTransport(handler))
    assert await hermes.ask("hello") == "hi"
    assert all(jobs == [{"name": "hermes.chat", "model": hermes_module.MODEL,
                         "kind": "interactive", "seconds": jobs[0]["seconds"]}] for jobs in seen)


async def test_the_overnight_batch_stops_while_the_gpu_is_held(client, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "night_batch_enabled", True)
    monkeypatch.setattr(settings, "telegram_bot_token", "token")
    await client.put("/api/gpu/holds/manual", json={"level": "in_use", "reason": "editing"})
    sent = []

    async def send_message(token, chat, text):
        sent.append(text)
        return True

    async def never(*args, **kwargs):
        raise AssertionError("ran while the GPU is held")
    monkeypatch.setattr(night_batch, "send", send_message)
    monkeypatch.setattr(night_batch, "review_open_prs", never)
    monkeypatch.setattr(night_batch, "draft_documents", never)
    await night_batch.run_night_batch()  # not a failure
    assert sent == ["🌙 Overnight batch\nStopped early, the rest is for the next night: "
                    "the GPU is held: the PC is in use (editing)"]


async def test_a_batch_call_under_a_hold_fails_at_once(client):
    await client.put("/api/gpu/holds/manual", json={"level": "in_use"})
    model = RoutedModel("local", "key", httpx.MockTransport(lambda r: pytest.fail("asked")),
                        gpu_stop_on_hold=True, gpu_wait=600)
    with pytest.raises(GpuHeldError, match="the GPU is held: the PC is in use"):
        await model.complete("s", "u", task_type="night.doc_draft", sensitive=True)


async def test_a_hold_during_a_draft_leaves_the_rest_for_the_next_night(folders):
    _, live, repo = folders

    class Held:
        async def complete(self, *args, **kwargs):
            raise GpuHeldError("the GPU is held: Hunter is gaming")
    report = night_batch.Report()
    with pytest.raises(night_batch.GpuHeld, match="Hunter is gaming"):
        await night_batch.draft_documents(report, Held(), [("GGD", str(repo))])
    assert (report.failed, report.drafted) == ([], {})  # not counted as a model error


async def test_a_held_local_review_stops_the_reviews(monkeypatch):
    async def gh(*args):
        if args[:2] == ("pr", "list"):
            return ('[{"number": 1, "headRefOid": "1abcdefg", "author": {"login": "Lazerhal"}, '
                    '"isCrossRepository": false, "state": "OPEN"}]')
        return '{"comments": []}'

    async def review(number):
        raise GpuHeldError("the GPU is held: Hunter is gaming")
    monkeypatch.setattr(night_batch, "gh", gh)
    monkeypatch.setattr(night_batch.local_review, "review", review)
    report = night_batch.Report()
    with pytest.raises(night_batch.GpuHeld, match="Hunter is gaming"):
        await night_batch.review_open_prs(report)
    assert report.failed == []


def test_a_local_review_by_hand_under_a_hold_says_so(monkeypatch, capsys):
    from src import local_review

    async def held(number, dry_run=False):
        raise GpuHeldError("the GPU is held: Hunter is gaming")
    monkeypatch.setattr(local_review, "review", held)
    assert local_review.main(["7"]) == 1
    assert capsys.readouterr().err == "No review: the GPU is held: Hunter is gaming\n"


async def test_a_hold_during_the_batch_stops_the_rest(client, monkeypatch):
    calls = []

    async def gh(*args):
        if args[:2] == ("pr", "list"):
            return '[' + ", ".join(
                f'{{"number": {n}, "headRefOid": "{n}abcdefg", "author": {{"login": "Lazerhal"}}, '
                f'"isCrossRepository": false, "state": "OPEN"}}' for n in (1, 2)) + ']'
        return '{"comments": []}'

    async def review(number):
        calls.append(number)
        await client.put("/api/gpu/holds/manual", json={"level": "gaming"})
        gpu_broker.get_broker().forget_hold()
    monkeypatch.setattr(night_batch, "gh", gh)
    monkeypatch.setattr(night_batch.local_review, "review", review)
    report = night_batch.Report()
    with pytest.raises(night_batch.GpuHeld, match="Hunter is gaming"):
        await night_batch.review_open_prs(report)
    assert calls == [1] and report.reviewed == [1]
