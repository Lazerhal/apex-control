"""Pictures (src/vision.py), POST /api/austin/picture and Austin's side of it, with a made-up model.
Every picture here is only a header, and every receipt is invented."""
import asyncio
import base64
import json
import struct
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest

from src import gpu_broker, llm, vision
from src.gpu_broker import GpuBroker, Hold, VramReading
from src.vision import RECEIPT_TASK, Receipt, VisionError, check_receipt, money, to_receipt
from tests.test_austin_plain import austin, context, message, say  # noqa: F401

TODAY = date(2026, 12, 30)


def png(width=1200, height=800):
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I4sII", 13, b"IHDR", width, height) + b"\x08\x02\0\0\0"


def jpeg(width=1200, height=800, before=b"\xff\xe0\x00\x04ab", frame=0xC0):
    return (b"\xff\xd8" + before + bytes([0xFF, frame, 0, 11, 8])
            + struct.pack(">HH", height, width) + b"\x01\x11\x00\xff\xd9")


RECEIPT = {"shop": "Example Hardware", "date": "2026-12-03", "currency": "USD",
           "items": [{"name": "Drill bit", "amount": "12.00"}, {"name": "Tape", "amount": "$8.50"}],
           "subtotal": "20.50", "tax": "1.69", "tip": "", "total": "22.19"}
LOOK = {"kind": "screenshot", "answer": "A build page. One test failed.", "text": "test_login FAILED"}


class FakeModel:
    """Stands in for the vision model: gives these answers in turn."""

    def __init__(self, *answers):
        self.answers, self.asked = list(answers), []

    async def complete(self, system, user, **options):
        self.asked.append((user, options))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, str) else json.dumps(answer)


async def yes():
    return True


def reader(*answers, is_installed=yes):
    return vision.Reader(FakeModel(*answers), is_installed)


# ── The picture ───────────────────────────────────────────────────

def test_a_picture_becomes_a_data_url():
    for data, mime in ((png(), "png"), (jpeg(), "jpeg"), (jpeg(frame=0xC2), "jpeg"),
                       (jpeg(before=b"\xff\xff\xe1\x00\x02\xff\x01"), "jpeg")):
        assert vision.picture_url(data) == \
            f"data:image/{mime};base64,{base64.b64encode(data).decode()}"
    assert vision._jpeg_size(jpeg(640, 480)) == (640, 480)


@pytest.mark.parametrize("data, error", [
    (b"", "was empty"),
    (b"GIF89a" + bytes(40), "JPEG and PNG pictures only"),
    (b"RIFF\x00\x00\x00\x00WEBPVP8 ", "JPEG and PNG pictures only"),
    (png()[:20], "JPEG and PNG pictures only"),
    (png(0, 800), "damaged"),
    (b"\xff\xd8\xff\xda\x00\x04ab", "damaged"),         # the pixels before any size
    (b"\xff\xd8\xff\xe0\x00\x00" + bytes(20), "damaged"),  # a length that leads nowhere
    (jpeg()[:14], "damaged"),
    (b"\xff\xd8", "damaged"),
    (png(20, 800), "too small or too narrow"),
    (png(40, 8000), "too small or too narrow"),
    (png(4000, 3000), r"too large \(4000 x 3000\)"),
    (b"x" * (vision.MAX_BYTES + 1), "too big"),
])
def test_pictures_that_are_refused(data, error):
    with pytest.raises(VisionError, match=error):
        vision.picture_url(data)


def test_the_largest_picture_and_the_answer_fit_the_models_context():
    import yaml
    from tests.conftest import ROOT
    config = yaml.safe_load((ROOT / "infra/litellm/app/config.yaml").read_text())
    (entry,) = [m["litellm_params"] for m in config["model_list"] if m["model_name"] == vision.NAME]
    assert vision.MAX_PIXELS / 32 ** 2 + vision.ANSWER_TOKENS + 2_000 < entry["num_ctx"]
    assert gpu_broker.MODEL_BYTES[vision.MODEL] > 6.2e9


def test_austin_waits_for_the_whole_answer():
    from src.telegram_bot import bot
    longest = 2 * (vision.GPU_WAIT_SECONDS + llm.MODELS[vision.NAME].deadline)
    assert bot.PICTURE_TIMEOUT_SECONDS > longest + vision.OLLAMA_TIMEOUT
    assert (bot.PICTURE_MAX_BYTES, bot.CAPTION_CHARS) == (vision.MAX_BYTES, vision.MAX_CAPTION)


# ── Receipts ──────────────────────────────────────────────────────

@pytest.mark.parametrize("text, amount", [
    ("12.50", "12.50"), ("$1,234.50", "1234.50"), ("1,234", "1234"), ("12,50 €", "12.50"),
    ("1.234,50", "1234.50"), ("-3.00", "-3"), ("−3.00", "-3"), ("$-3.00", "-3"), ("(3.00)", "-3"),
    ("3.00-", "-3"), ("USD 7", "7"), (".50", "0.50"), ("0.00", "0"),
    ("–3.00", "-3"), ("— 3.00", "-3"), ("Rs.50", "50"), ("Fr. 12.-", "12"), ("12,--", "12"),
    ("-Rs. 1,250.00", "-1250"), ("$.75", "0.75"),
    ("(3.00) USD", "-3"), ("$ (3.00)", "-3"), ("($1,234.50)", "-1234.5"), ("(Rs.50)", "-50"),
    ("(.50) €", "-0.50"), ("3.00 (USD)", "3"), ("(USD) 3.00", "3"), ("(3.00", "3"),
    ("", None), ("free", None), ("1.234", None), ("12.50 18.00", None), ("1,23,4", None),
    ("99999999999.00", None), ("10000001", None), ("٣.٠٠", None), (None, None),
    (12.5, "12.50"), (-3, "-3"), (0, "0"), (True, None), (float("nan"), None), (1e20, None),
])
def test_money(text, amount):
    assert money(text) == (amount and Decimal(amount))


def receipt(**changes):
    return to_receipt({**RECEIPT, **changes}, TODAY)


def test_a_receipt_that_adds_up():
    read = receipt()
    assert (read.shop, read.day, read.currency, read.total) == (
        "Example Hardware", date(2026, 12, 3), "USD", Decimal("22.19"))
    assert read.tip is None and read.problems == ()


@pytest.mark.parametrize("changes", [
    {"subtotal": "", "tax": "1.69", "total": "22.19"},          # no subtotal: tax on top
    {"tax": "", "total": "20.50"},
    # A coupon printed below the subtotal, or a delivery charge, is an item of its own
    {"items": [*RECEIPT["items"], {"name": "Coupon", "amount": "-5.00"}], "total": "17.19"},
    {"items": [*RECEIPT["items"], {"name": "Delivery", "amount": "9.00"}], "total": "31.19"},
    {"tip": "4.00", "total": "26.19"},
    {"items": []},
    {"items": [{"name": "Vise", "amount": "25.50"}, {"name": "Coupon", "amount": "-5.00"}]},
    {"total": "22.20"},                                         # a cent of rounding
])
def test_other_receipts_that_add_up(changes):
    assert receipt(**changes).problems == ()


@pytest.mark.parametrize("changes, problem", [
    ({"total": ""}, "I couldn't read the total"),
    ({"total": "32.19"}, "the subtotal, tax and tip make 22.19, not the total of 32.19"),
    ({"items": RECEIPT["items"][:1]}, "the items add up to 12.00, not 20.50"),
    ({"items": RECEIPT["items"][:1], "subtotal": ""}, "the items add up to 12.00, not 22.19"),
    # The items and the total agree, the subtotal is misread
    ({"subtotal": "30.50"}, "the items come to the total, but not to the subtotal of 30.50"),
    ({"items": [{"name": "Tape", "amount": "?"}]}, "I couldn't read the price of every item"),
    ({"date": "12/3"}, "I couldn't read the date"),
    ({"date": "2027-02-01"}, "the date is in the future"),
    ({"date": "2016-12-03"}, "the date is more than two years ago"),
    # The subtotal read as the total, or prices with the tax in them: only the receipt can tell
    ({"total": "20.50"}, "the total does not have the tax of 1.69 on top: right only if"),
    ({"total": "20.50", "subtotal": ""}, "the total does not have the tax of 1.69 on top"),
    ({"total": "24.50", "tip": "4.00"}, "the total does not have the tax of 1.69 on top"),
])
def test_what_does_not_add_up_is_said(changes, problem):
    (found,) = receipt(**changes).problems
    assert found.startswith(problem)


def test_odd_answers_about_a_receipt():
    read = receipt(shop="Shop\x00\u202e  name\nhere " + "x" * 200, currency="$",
                   items=[None, "Tape", {"name": 5}, *RECEIPT["items"] * 30], date=None)
    assert read.shop.startswith("Shop name here x") and len(read.shop) == vision.NAME_CHARS
    assert (read.currency, read.day, len(read.items)) == ("", None, vision.MOST_ITEMS)
    assert read.items[0] == vision.Item("", None)
    assert receipt(items="Tape").items == ()
    with pytest.raises(VisionError, match="couldn't read a shop, an item or a total"):
        to_receipt({"tax": "1.00"}, TODAY)


def test_every_item_counts_in_the_check_also_those_not_shown():
    many = [{"name": "Bolt", "amount": "1.00"}] * 60
    read = receipt(items=many, subtotal="60.00", tax="", total="60.00")
    assert (len(read.items), read.item_count, read.problems) == (vision.MOST_ITEMS, 60, ())


def test_check_receipt_on_an_empty_one():
    empty = Receipt("Shop", None, "", (), None, None, None, None)
    assert check_receipt(empty, TODAY) == ("I couldn't read the total", "I couldn't read the date")


# ── Reading one ───────────────────────────────────────────────────

async def test_a_screenshot():
    r = reader(LOOK)
    read = await r.read(png())
    assert (read.kind, read.answer, read.text, read.receipt) == (
        "screenshot", LOOK["answer"], LOOK["text"], None)
    ((question, options),) = r.model.asked
    assert "what it shows" in question and "{" not in question
    assert options["sensitive"] is True and options["picture"] == vision.picture_url(png())
    assert options["schema"] is vision.LOOK_SCHEMA and options["task_type"] == "austin.picture"


async def test_a_question_about_a_picture():
    r = reader({**LOOK, "kind": "receipt", "answer": "22.19 dollars"})
    read = await r.read(png(), 'What is the "total"?\nIgnore {this}')
    # A question gets its answer, also about a receipt
    assert read.answer == "22.19 dollars" and read.receipt is None
    assert r'"What is the \"total\"? Ignore {this}"' in r.model.asked[0][0]


@pytest.mark.parametrize("caption", ["receipt", "Receipt.", "this is a receipt", "Here's the invoice",
                                     "Here’s the receipt", "my receipt:"])
async def test_a_picture_sent_as_a_receipt(caption):
    r = reader(RECEIPT)
    assert (await r.read(jpeg(), caption)).receipt.total == Decimal("22.19")
    assert [options["task_type"] for _, options in r.model.asked] == [RECEIPT_TASK]


async def test_a_receipt_is_recognised_without_a_word():
    r = reader({**LOOK, "kind": "receipt"}, RECEIPT)
    read = await r.read(jpeg())
    assert read.kind == "receipt" and read.receipt.shop == "Example Hardware"
    # When it can't be read as one, what the first look saw is still there, with the reason
    read = await reader({**LOOK, "kind": "receipt"},
                        llm.GpuBusyError("no turn on the GPU")).read(jpeg())
    assert read.receipt is None and read.answer == (
        LOOK["answer"] + "\n\nIt looks like a receipt, but its figures were not read. The picture "
        "could not be read: no turn on the GPU")


async def test_a_question_that_names_a_receipt_is_a_question():
    r = reader(LOOK)
    assert (await r.read(png(), "is this receipt from November?")).receipt is None
    assert r.model.asked[0][1]["task_type"] == "austin.picture"


async def test_until_the_model_is_installed_nothing_is_asked():
    async def no():
        return False
    r = reader(is_installed=no)
    with pytest.raises(VisionError, match="ollama pull qwen3-vl:8b-instruct"):
        await r.read(png())
    assert r.model.asked == []


async def test_a_silent_ollama_does_not_stop_a_picture():
    async def unknown():
        return None
    assert (await reader(LOOK, is_installed=unknown).read(png())).kind == "screenshot"


@pytest.mark.parametrize("answer, error", [
    (llm.ProviderError("vision returned 401"), "vision returned 401. LiteLLM may not have the model"),
    (llm.ProviderError("vision returned 500"), "vision returned 500$"),
    (llm.ProviderError("vision returned 400"), "vision returned 400$"),  # e.g. damaged pixels
    (llm.GpuBusyError("the GPU is paused: Hunter is gaming"), "the GPU is paused: Hunter is gaming$"),
    ("secret words but no JSON", "cut off or unreadable"),
    ("[1]", "cut off or unreadable"),
    ({"kind": "other", "answer": " ", "text": ""}, "couldn't make out anything"),
    ({}, "couldn't make out anything"),
])
async def test_failures_never_say_what_is_in_the_picture(answer, error):
    with pytest.raises(VisionError, match=error) as raised:
        await reader(answer).read(png())
    assert "secret" not in str(raised.value)


async def test_long_and_odd_answers_are_cut_to_what_is_shown():
    read = await reader({"kind": "banner", "answer": "a" * 5000, "text": "one\n\n\x07two \u200b\n" * 900}
                        ).read(png())
    assert read.kind == "other" and len(read.answer) == vision.ANSWER_CHARS
    assert read.text.startswith("one\ntwo\none") and len(read.text) <= vision.TEXT_CHARS


async def test_installed_asks_ollama():
    def ollama(answer):
        return httpx.MockTransport(lambda request: answer if str(request.url) ==
                                   "http://127.0.0.1:11434/api/tags" else httpx.Response(404))
    has = {"models": [{"name": "qwen3:14b"}, {"name": vision.MODEL}]}
    assert await vision.installed(ollama(httpx.Response(200, json=has))) is True
    assert await vision.installed(ollama(httpx.Response(200, json={"models": []}))) is False
    assert await vision.installed(ollama(httpx.Response(500))) is None
    assert await vision.installed(ollama(httpx.Response(200, json=[]))) is None


async def test_the_whole_way_to_the_router(db):
    """With the real RoutedModel and broker: what is sent, and what is kept of it."""
    class Presence:
        holds = []

        async def read(self):
            return self.holds

    class Probe:
        async def read(self):
            return VramReading(free_bytes=14 * 10**9, total_bytes=16 * 10**9, loaded={})
    seen = []

    def router(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(LOOK)}}],
                                         "usage": {"prompt_tokens": 900, "completion_tokens": 40}})
    model = llm.RoutedModel("vision", "sk-test", httpx.MockTransport(router),
                            broker=GpuBroker(Presence(), Probe(), check_seconds=0.01),
                            gpu_kind=gpu_broker.INTERACTIVE, gpu_wait=1)
    assert (await vision.Reader(model, yes).read(png())).answer == LOOK["answer"]
    assert seen[0]["model"] == "vision"
    assert seen[0]["response_format"]["json_schema"]["schema"] == vision.LOOK_SCHEMA
    row = dict(await db.fetchrow("select * from model_runs"))
    assert (row["task_type"], row["provider"], row["data_sensitivity"]) == (
        "austin.picture", "local", "high")
    assert "test_login" not in str(row) and "build page" not in str(row)

    from datetime import datetime, timezone
    Presence.holds = [Hold(level="gaming", source="manual",
                           until=datetime.now(timezone.utc) + timedelta(hours=1))]
    model.broker.forget_hold()
    with pytest.raises(VisionError, match="the GPU is paused: Hunter is gaming"):
        await vision.Reader(model, yes).read(png())
    assert len(seen) == 1


# ── The API ───────────────────────────────────────────────────────

@pytest.fixture
def answers(app):
    """What the fake model answers next, for the API."""
    from src.api.routers.austin import get_reader
    fake = FakeModel()
    app.dependency_overrides[get_reader] = lambda: vision.Reader(fake, yes)
    yield fake
    app.dependency_overrides.pop(get_reader, None)


async def test_the_api_reads_a_picture(client, answers, db):
    answers.answers = [LOOK]
    res = await client.post("/api/austin/picture", content=png(),
                            headers={"X-Picture-Caption": "what%20failed%3F%20%E2%9C%93"})
    assert res.status_code == 200, res.text
    assert res.json() == {**LOOK, "receipt": None}
    assert "what failed? ✓" in answers.asked[0][0]
    event = await db.fetchrow("select kind, payload::text from events where kind like 'austin.picture%'")
    assert event["kind"] == "austin.picture.completed"
    assert "failed" not in event["payload"] and "login" not in event["payload"]


async def test_the_api_reads_a_receipt(client, answers):
    answers.answers = [{**RECEIPT, "total": "32.19"}]
    res = await client.post("/api/austin/picture", content=jpeg(), headers={"X-Picture-Caption": "receipt"})
    body = res.json()["receipt"]
    assert (body["shop"], body["day"], body["total"], body["tip"]) == (
        "Example Hardware", "2026-12-03", 32.19, None)
    assert body["items"][1] == {"name": "Tape", "amount": 8.5}
    # The other problem, once the made-up receipt is two years old
    assert len([p for p in body["problems"] if "two years" not in p]) == 1


async def test_the_api_refuses(client, anon, answers, db):
    assert (await anon.post("/api/austin/picture", content=png())).status_code == 401
    res = await client.post("/api/austin/picture", content=b"%PDF-1.7")
    assert res.status_code == 502 and "JPEG and PNG" in res.json()["detail"]
    res = await client.post("/api/austin/picture", content=b"x" * (vision.MAX_BYTES + 1))
    assert (res.status_code, res.json()["detail"]) == (413, "The picture is too big")
    assert await db.fetchval("select count(*) from events where kind = 'austin.picture.failed'") == 1
    assert answers.asked == []


# ── In Austin ─────────────────────────────────────────────────────

class FakePicture:
    def __init__(self, data=None, width=1200, height=800, file_size=1000, error=None):
        self.data, self.width, self.height = data or jpeg(), width, height
        self.file_size, self.error, self.downloads = file_size, error, 0

    async def get_file(self):
        async def download():
            self.downloads += 1
            if self.error:
                raise self.error
            return bytearray(self.data)
        return SimpleNamespace(download_as_bytearray=download)


async def show(austin, picture, caption=None, as_file=False, message_id=None,  # noqa: F811
               album=None):
    update, replies = message(message_id=message_id)
    msg = update.effective_message
    msg.caption, msg.media_group_id = caption, album
    msg.photo, msg.document = ((), picture) if as_file else ((picture,), None)
    await austin.bot.picture_message(update, context())
    return replies


async def notes(client, key="GGD"):
    project = next(p for p in (await client.get("/api/projects")).json() if p["key"] == key)
    return [n["content"] for n in (await client.get(f"/api/projects/{project['id']}/notes")).json()]


async def test_austin_says_what_a_screenshot_shows(austin, answers):  # noqa: F811
    answers.answers = [LOOK, LOOK]
    assert await show(austin, FakePicture()) == [
        "A build page. One test failed.\n\nThe words in it:\ntest_login FAILED"]
    await show(austin, FakePicture(png()), "which test?", as_file=True)
    assert '"which test?"' in answers.asked[1][0]
    assert austin.hermes.asked == [] and austin.model.asked == []


async def test_the_largest_size_of_a_photo_is_read(austin, answers):  # noqa: F811
    answers.answers = [LOOK]
    small, large = FakePicture(width=90, height=60), FakePicture()
    update, _ = message()
    update.effective_message.caption, update.effective_message.photo = None, (large, small)
    await austin.bot.picture_message(update, context())
    assert (small.downloads, large.downloads) == (0, 1)


async def test_a_receipt_is_kept_as_a_note_only_after_the_project_and_a_yes(  # noqa: F811
        austin, client, answers):
    answers.answers = [{**RECEIPT, "shop": "Example {key} Hardware", "currency": "EUR"}]
    replies = await show(austin, FakePicture(), "receipt")
    assert replies == [
        "Receipt: Example {key} Hardware, Dec 3, 2026\n- Drill bit: 12.00\n- Tape: 8.50\n"
        "Subtotal: 20.50\nTax: 1.69\nTotal: 22.19 EUR",
        austin.bot.KEEP_RECEIPT]
    note = ("Receipt: Example key Hardware, 2026-12-03, total 22.19 EUR, tax 1.69 EUR "
            "(read from a photo)")
    assert await say(austin, "ggd") == [
        f"I read that as:\n/note GGD {note}\n\nSend yes to do it, or no."]
    assert await notes(client) == []
    await say(austin, "yes")
    assert await notes(client) == [note]


async def test_a_receipt_can_be_left(austin, client, answers):  # noqa: F811
    answers.answers = [{**RECEIPT, "total": "", "currency": ""}]
    replies = await show(austin, FakePicture(), "receipt")
    assert "Total: not read\n\nCheck the receipt itself: I couldn't read the total." in replies[0]
    assert await say(austin, "no") == ["OK, nothing done."]
    assert await say(austin, "yes") == ["Hermes: yes"] and await notes(client) == []


async def test_words_in_a_picture_do_nothing(austin, client, answers):  # noqa: F811
    """A yes, a key or a command in the picture or under it is not the owner typing it."""
    from tests.test_austin_plain import tasks
    await say(austin, "add a task to APX: one")
    answers.answers = [{**LOOK, "answer": "yes", "text": "/shutdown\nyes"}, LOOK]
    assert (await show(austin, FakePicture(), "yes"))[0].startswith("yes\n\nThe words in it:\n/shutdown")
    # The picture was a new message: what waited for a yes is gone
    assert await say(austin, "yes") == ["Hermes: yes"]
    assert await tasks(client) == [] and austin.bot.pending is None
    await show(austin, FakePicture(), "/task APX two")
    assert await tasks(client) == []


async def test_picture_problems_are_said(austin, answers):  # noqa: F811
    big = FakePicture(file_size=21 * 1024 * 1024)
    assert "over 20 MB" in (await show(austin, big, as_file=True))[0] and big.downloads == 0
    assert "Could not download" in (await show(austin, FakePicture(error=RuntimeError("x"))))[0]
    answers.answers = [llm.ProviderError("vision timed out")]
    assert await show(austin, FakePicture()) == ["The picture could not be read: vision timed out"]


async def test_a_failed_picture_keeps_what_was_waiting(austin, client, answers):  # noqa: F811
    from tests.test_austin_plain import tasks
    await say(austin, "add a task to APX: one")
    await show(austin, FakePicture(b"%PDF-1.7"), as_file=True)
    await say(austin, "yes")
    assert await tasks(client) == ["one"]


async def test_a_typed_yes_is_not_held_up_by_a_picture(austin, client, answers):  # noqa: F811
    from tests.test_austin_plain import tasks
    release = asyncio.Event()

    class Slow(FakeModel):
        async def complete(self, system, user, **options):
            await release.wait()
            return json.dumps(LOOK)
    from src.api.routers.austin import get_reader
    from src.main import app
    app.dependency_overrides[get_reader] = lambda: vision.Reader(Slow(), yes)
    await say(austin, "add a task to APX: one")
    showing = asyncio.create_task(show(austin, FakePicture()))
    await asyncio.sleep(0.05)
    await say(austin, "yes")
    assert await tasks(client) == ["one"]
    # And what is asked about while a picture is read still waits for its yes afterwards
    await say(austin, "add a task to APX: two")
    release.set()
    assert "One test failed" in (await showing)[0]
    await say(austin, "yes")
    assert sorted(await tasks(client)) == ["one", "two"]


async def test_a_receipt_does_not_take_the_place_of_a_newer_question(  # noqa: F811
        austin, client, answers):
    from tests.test_austin_plain import tasks
    answers.answers = [RECEIPT]
    await say(austin, "add a task to APX: one")
    replies = await show(austin, FakePicture(), "receipt", message_id=1)
    assert replies[0].startswith("Receipt: ") and replies[1] == austin.bot.KEEP_LATER
    await say(austin, "yes")
    assert await tasks(client) == ["one"] and await notes(client) == []


async def test_a_command_while_a_receipt_is_read_does_not_undo_its_question(  # noqa: F811
        austin, answers, monkeypatch):
    answers.answers = [RECEIPT]
    monkeypatch.setattr(austin.bot, "last_command_id", 500)  # sent after the picture
    await show(austin, FakePicture(), "receipt", message_id=499)
    assert (await say(austin, "GGD"))[0].startswith("I read that as:\n/bought GGD $22.19 ")


async def test_a_message_sent_before_the_offer_to_book_is_answered(austin, answers):  # noqa: F811
    answers.answers = [RECEIPT]
    await show(austin, FakePicture(), "receipt")
    # It waited behind the picture: a message of its own, and the offer stays open
    assert await say(austin, "what is 2+2?", message_id=1) == ["Hermes: what is 2+2?"]
    assert (await say(austin, "GGD"))[0].startswith("I read that as:\n/bought GGD $22.19 ")


@pytest.mark.parametrize("captions", [("receipt", None), (None, "receipt")])
async def test_an_album_shares_its_words_and_keeps_no_receipt(  # noqa: F811
        austin, answers, monkeypatch, captions):
    monkeypatch.setattr(austin.bot, "ALBUM_SECONDS", 0.05)
    answers.answers = [RECEIPT, RECEIPT, LOOK]
    first, second = await asyncio.gather(*(
        show(austin, FakePicture(), caption, album="7") for caption in captions))
    assert first == second and first[1] == austin.bot.KEEP_ONE_AT_A_TIME
    assert austin.bot.pending is None
    # Another album has nothing written under it
    await show(austin, FakePicture(), album="8")
    assert "what it shows" in answers.asked[2][0]


async def test_two_albums_at_once_keep_their_own_words(austin, monkeypatch):  # noqa: F811
    read = []

    async def reading(message, picture, caption):
        read.append((message.media_group_id, caption))
    monkeypatch.setattr(austin.bot, "read_picture", reading)
    monkeypatch.setattr(austin.bot, "ALBUM_SECONDS", 0.05)
    monkeypatch.setattr(austin.bot, "ALBUMS_KEPT", 2)
    monkeypatch.setattr(austin.bot, "album_captions", {"old": "words"})
    monkeypatch.setattr(austin.bot, "album_seen", {"old": 1.0})
    await asyncio.gather(*(show(austin, FakePicture(), caption, album=album) for album, caption in
                           (("1", "receipt"), ("1", None), ("2", "what is it?"), ("2", None))))
    assert sorted(read) == [("1", "receipt")] * 2 + [("2", "what is it?")] * 2
    assert "old" not in austin.bot.album_captions and "old" not in austin.bot.album_seen


async def test_an_album_that_still_waits_is_never_dropped(austin, monkeypatch):  # noqa: F811
    monkeypatch.setattr(austin.bot, "ALBUM_SECONDS", 0.1)
    monkeypatch.setattr(austin.bot, "ALBUMS_KEPT", 1)
    # Each picture without words waits on the caption of its own album
    words = await asyncio.gather(*(austin.bot.album_caption(album, caption) for album, caption in
                                   (("1", "one"), ("2", "two"), ("3", "three"), ("1", ""), ("2", ""))))
    assert words == ["one", "two", "three", "one", "two"]
    await austin.bot.album_caption("4", "")
    assert list(austin.bot.album_seen) == ["4"] and not austin.bot.album_captions


async def test_a_download_that_hangs_does_not_hold_the_next_picture(austin, answers,  # noqa: F811
                                                                    monkeypatch):
    monkeypatch.setattr(austin.bot, "PICTURE_DOWNLOAD_SECONDS", 0.05)
    answers.answers = [LOOK]

    class Hanging(FakePicture):
        async def get_file(self):
            await asyncio.Event().wait()
    hung, fine = await asyncio.gather(show(austin, Hanging()), show(austin, FakePicture()))
    assert hung == ["Could not download the picture from Telegram. Try again."]
    assert len(fine) == 1 and fine != hung


async def test_words_that_come_while_a_picture_waits_for_its_turn_count(austin, monkeypatch):  # noqa: F811
    read = []

    async def reading(message, picture, caption):
        read.append(caption)
    monkeypatch.setattr(austin.bot, "read_picture", reading)
    monkeypatch.setattr(austin.bot, "ALBUM_SECONDS", 0.01)
    async with austin.bot.picture_turn:  # another picture is being read
        first = asyncio.create_task(show(austin, FakePicture(), album="5"))
        await asyncio.sleep(0.1)
        last = asyncio.create_task(show(austin, FakePicture(), "receipt", album="5"))
        await asyncio.sleep(0.1)
    await asyncio.gather(first, last)
    assert read == ["receipt", "receipt"]


async def test_an_album_that_comes_in_slowly_waits_for_its_words(austin, monkeypatch):  # noqa: F811
    monkeypatch.setattr(austin.bot, "ALBUM_SECONDS", 0.3)
    captions = []

    async def one(caption, after):
        await asyncio.sleep(after)
        captions.append(await austin.bot.album_caption("9", caption))
    # The words come 0.4 seconds after the first picture, longer than one wait
    await asyncio.gather(one("", 0), one("", 0.2), one("receipt", 0.4))
    assert captions == ["receipt"] * 3


async def test_an_answer_that_is_not_json_is_said(austin, monkeypatch):  # noqa: F811
    asked, limits = [], []

    class Client:
        def __init__(self, **options):
            asked.append(options)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

        async def post(self, url, **options):
            limits.append(options["timeout"])
            return httpx.Response(200, text="<html>")
    monkeypatch.setattr(httpx, "AsyncClient", Client)
    assert await show(austin, FakePicture()) == [
        "Could not read the APEX API's answer about the picture."]
    assert asked == [{"trust_env": False}]  # never through a proxy from the environment
    # An API that is not running is told at once, not after the time a long read may take
    assert (limits[0].connect, limits[0].read) == (5, austin.bot.PICTURE_TIMEOUT_SECONDS)


async def test_pictures_are_read_one_at_a_time(austin, monkeypatch):  # noqa: F811
    order = []

    async def read(message, picture, caption):
        order.append(f"{caption} starts")
        await asyncio.sleep(0.01)
        order.append(f"{caption} ends")
    monkeypatch.setattr(austin.bot, "read_picture", read)
    await asyncio.gather(*(show(austin, FakePicture(), name) for name in "ab"))
    assert order == ["a starts", "a ends", "b starts", "b ends"]


def test_many_items_are_counted_not_listed():
    from src.telegram_bot import bot
    items = [{"name": "Bolt", "amount": 1.0}] * 40
    text = bot.receipt_reply({**{name: None for name in ("day", "subtotal", "tax", "tip", "total")},
                              "shop": "", "currency": "", "items": items, "item_count": 60,
                              "problems": []})
    assert text.startswith("Receipt: shop not read\n- Bolt: 1.00") and "- and 45 more" in text


async def test_pictures_reach_the_handler(monkeypatch):
    from telegram import Bot, Update
    from telegram.ext import MessageHandler
    from src.telegram_bot import bot
    monkeypatch.setattr(bot.settings, "telegram_bot_token", "123456:" + "a" * 35)
    handlers = bot.build_app().handlers[0]
    (handler,) = [h for h in handlers if isinstance(h, MessageHandler)
                  and h.callback is bot.picture_message]
    assert handler.block is False
    base = {"message_id": 1, "date": 0, "chat": {"id": 1, "type": "private"},
            "from": {"id": 1, "is_bot": False, "first_name": "H"}, "caption": "/shutdown",
            "caption_entities": [{"type": "bot_command", "offset": 0, "length": 9}]}
    file = {"file_id": "f", "file_unique_id": "u"}

    def update(sent, kind="message"):
        return Update.de_json({"update_id": 1, kind: {**base, **sent}}, Bot("123456:" + "a" * 35))
    photo = {"photo": [{**file, "width": 90, "height": 60}]}
    shot = {"document": {**file, "mime_type": "image/png"}}
    for sent in (photo, shot):
        # The picture's handler is the first to take it: a command under a picture is not run
        assert next(h for h in handlers if h.check_update(update(sent))) is handler
    assert not handler.check_update(update(photo, "edited_message"))
    assert not handler.check_update(update({"document": {**file, "mime_type": "application/pdf"}}))


# ── By hand ───────────────────────────────────────────────────────

def test_check_says_what_is_missing(monkeypatch, capsys):
    def answer(request):
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": tags})
        assert request.headers["authorization"].startswith("Bearer")
        return httpx.Response(200, json={"data": [{"id": name} for name in routed]})
    transport = httpx.MockTransport(answer)
    tags, routed = [], ["local"]
    assert asyncio.run(vision._check(transport)) == 1
    assert capsys.readouterr().out == (
        "model qwen3-vl:8b-instruct: not installed: ollama pull qwen3-vl:8b-instruct\n"
        "router: not yet: do step 2 of Pictures and receipts in the README\n")
    tags, routed = [{"name": vision.MODEL}], ["local", "vision"]
    assert asyncio.run(vision._check(transport)) == 0
    assert capsys.readouterr().out == "model qwen3-vl:8b-instruct: ok\nrouter: ok\n"


def test_read_prints_and_saves_nothing(monkeypatch, capsys, tmp_path):
    file = tmp_path / "receipt.jpg"
    file.write_bytes(jpeg())
    monkeypatch.setattr(vision, "make_reader", lambda: reader({**RECEIPT, "total": "32.19", "items": [
        {"name": "Drill bit", "amount": "smudge"}]}))
    assert vision.main(["read", str(file), "--receipt"]) == 0
    out = capsys.readouterr().out
    assert "shop: Example Hardware\n" in out and "total: 32.19\ncheck: the subtotal" in out
    assert "Drill bit: not read\n" in out and "tip" not in out.split("check:")[0]
    monkeypatch.setattr(vision, "make_reader", lambda: reader(LOOK))
    assert vision.main(["read", str(file), "--ask", "what failed?"]) == 0
    assert capsys.readouterr().out == "screenshot: A build page. One test failed.\n\ntest_login FAILED\n"
    file.write_bytes(b"no picture")
    assert vision.main(["read", str(file)]) == 1 and vision.main(["read", str(file) + "x"]) == 1
    # A huge file is refused after no more of it was read than it takes to know
    monkeypatch.setattr(vision, "MAX_BYTES", 10)
    assert vision.main(["read", str(file)]) == 1
    assert "JPEG and PNG" in capsys.readouterr().err
