"""The Covert stop test (src/covert_drill.py): a stand-in batch under the overnight batch's own
watch, stopped when the PC leaves Covert, with how long after the switch away that was."""
import asyncio
import re
from datetime import datetime, timedelta, timezone

import pytest

from src import covert_drill, night_batch
from src.config import get_settings
from tests.test_machine_modes import agent  # noqa: F401 (a fixture)


def now():
    return datetime.now(timezone.utc)


@pytest.fixture(autouse=True)
def fast(monkeypatch, tmp_path):
    monkeypatch.setattr(night_batch, "COVERT_CHECK_SECONDS", 0.01)
    monkeypatch.setattr(night_batch, "READ_RETRY_SECONDS", 0)
    monkeypatch.setattr(night_batch, "COVERT_STATE_FILE", tmp_path / "state/covert-batch")
    monkeypatch.setattr(night_batch, "_started", None)


class Pc:
    """The mode as the test reads it: in Covert or not, and the switch away."""

    def __init__(self):
        self.covert, self.error = True, None
        self.covert_at = now() - timedelta(minutes=5)
        self.away = {"mode": "normal", "label": "Normal", "key": "APR-0009", "status": "approved",
                     "at": now()}

    async def covert_stay(self):
        if self.error:
            raise self.error
        return {"mode": "covert_sleep", "label": "Covert", "key": "APR-0008", "status": "approved",
                "at": self.covert_at} if self.covert else None

    async def switched_away(self, since):
        assert since == self.covert_at  # timed from the switch to Covert the test began in
        return self.away


@pytest.fixture
def pc(monkeypatch):
    fake = Pc()
    monkeypatch.setattr(night_batch, "covert_stay", fake.covert_stay)
    monkeypatch.setattr(covert_drill, "switched_away", fake.switched_away)
    return fake


@pytest.fixture
def sent(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "telegram_bot_token", "token")
    monkeypatch.setattr(settings, "telegram_owner_chat_id", "42")
    messages = []

    async def send(token, chat, text):
        messages.append(text)
        return True
    import src.supervisor
    monkeypatch.setattr(src.supervisor, "send", send)
    return messages


async def leave_soon(pc, after=0.05):
    await asyncio.sleep(after)
    pc.away["at"] = now()
    pc.covert = False


async def test_the_stand_in_stops_when_the_pc_leaves_covert(pc, sent):
    leaving = asyncio.ensure_future(leave_soon(pc))
    code = await covert_drill.main_async(minutes=1, quiet=False)
    await leaving
    assert code == 0
    found = re.match(r"🧪 Covert stop test passed: the stand-in batch stopped (\d+) s after the "
                     r"switch to Normal \(APR-0009\)", sent[0]) if len(sent) == 1 else None
    # A slow test machine can take a while; anything within the limit is on time
    limit = night_batch.COVERT_CHECK_SECONDS + covert_drill.LATE_SLACK_SECONDS
    assert found and int(found[1]) <= limit
    # The batch's own record of which switch had its run is left alone
    assert not night_batch.COVERT_STATE_FILE.exists() and night_batch._started is None


async def test_a_late_stop_fails(pc, sent, monkeypatch):
    pc.away["at"] = now() - timedelta(minutes=5)  # the switch away was long before the stop
    in_covert = await pc.covert_stay()
    reads = iter([in_covert])  # in Covert as it begins, then out at the first look

    async def covert_stay():
        return next(reads, None)
    monkeypatch.setattr(night_batch, "covert_stay", covert_stay)
    result = await covert_drill.drill(minutes=1)
    assert (result.ok, result.code) == (False, 1) and "later than the" in result.text


async def test_not_in_covert_starts_nothing_and_tells_austin_nothing(pc, sent, capsys):
    pc.covert = False
    assert await covert_drill.main_async(minutes=1, quiet=False) == 1
    assert "isn't in Covert mode" in capsys.readouterr().out and sent == []


async def test_a_mode_that_can_t_be_read_starts_nothing(pc, sent):
    pc.error = RuntimeError("database down")
    result = await covert_drill.drill(minutes=1)
    assert (result.code, result.ran) == (2, False)


async def test_still_in_covert_at_the_end_is_not_a_pass(pc, sent):
    assert await covert_drill.main_async(minutes=0.001, quiet=False) == 1
    assert len(sent) == 1 and "Still in Covert after" in sent[0]


async def test_quiet_sends_nothing(pc, sent):
    leaving = asyncio.ensure_future(leave_soon(pc))
    assert await covert_drill.main_async(minutes=1, quiet=True) == 0
    await leaving
    assert sent == []


async def test_a_stop_whose_switch_away_can_t_be_timed_is_not_a_pass(pc, sent, monkeypatch):
    async def broken(since):
        raise RuntimeError("database down")
    monkeypatch.setattr(covert_drill, "switched_away", broken)
    leaving = asyncio.ensure_future(leave_soon(pc))
    result = await covert_drill.drill(minutes=1)
    await leaving
    assert (result.ok, result.code, result.ran) == (False, 2, True)
    assert "can't say it stopped in time" in result.text


async def test_a_watch_that_never_reads_the_mode_says_so(pc, sent, monkeypatch):
    first = await pc.covert_stay()
    calls = iter([first])

    async def covert_stay():  # works as the test begins, never again
        if (stay := next(calls, None)) is not None:
            return stay
        raise RuntimeError("database down")
    monkeypatch.setattr(night_batch, "covert_stay", covert_stay)
    result = await covert_drill.drill(minutes=0.002)
    assert (result.code, result.ran) == (2, True) and "couldn't be read at all" in result.text


async def test_a_switch_away_the_stand_in_outran_is_not_still_in_covert(pc, sent, monkeypatch):
    """The stand-in ends on its own in the very turn the watch reads the PC out of Covert: the
    real watch then returns that the job ended first. That is a failed stop, not "still in
    Covert"."""
    done = asyncio.Event()
    in_covert = await pc.covert_stay()
    reads = iter([in_covert])  # in Covert as the test begins

    async def covert_stay():
        stay = next(reads, None)
        if stay is None:
            done.set()  # the stand-in's own end, in the same turn as this read
        return stay
    monkeypatch.setattr(night_batch, "covert_stay", covert_stay)
    result = await covert_drill.drill(minutes=1, work=done.wait)
    assert (result.code, result.ran) == (1, True) and "was not stopped" in result.text


async def test_a_wait_shorter_than_one_look_is_still_in_covert_not_unreadable(pc, sent,
                                                                            monkeypatch):
    monkeypatch.setattr(night_batch, "COVERT_CHECK_SECONDS", 5)  # no look before the end
    result = await covert_drill.drill(minutes=0.001)
    assert result.code == 1 and "Still in Covert" in result.text


def test_minutes_are_checked():
    with pytest.raises(SystemExit):
        covert_drill.main(["--minutes", "0"])
    with pytest.raises(SystemExit):
        covert_drill.main(["--minutes", "500"])


async def test_the_stop_is_timed_from_the_first_switch_away(agent):  # noqa: F811 (the fixture)
    """A second switch before the stop (back to Covert and out again, or Normal twice) never
    makes a late stop look on time: the first one after the switch to Covert counts."""
    from src.db.session import AsyncSessionLocal
    from src.machine import modes, morpheus

    async def switch(name):
        async with AsyncSessionLocal() as session:
            return await morpheus.request_mode(session, modes.MODES[name], requested_by="test",
                                               scheduled=True)
    await switch("normal")  # before the switch to Covert: never counts
    await switch("covert_sleep")
    since = (await night_batch.covert_stay())["at"]
    assert await covert_drill.switched_away(since) is None
    first = await switch("quiet_build")
    await switch("covert_sleep")
    await switch("normal")
    away = await covert_drill.switched_away(since)
    assert (away["label"], away["key"]) == ("Quiet Build", morpheus.rules.key(first.number))
