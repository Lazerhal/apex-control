"""The speeds of the fans only Fan Control sees (windows/morpheus_agent/fan_speeds.py), read from a
stand-in for its pipe on a local socket. Every sensor here is made up."""
import contextlib
import json
import math
import multiprocessing.connection
import struct
import tempfile
import threading
import time

import pytest

from tests.test_fan_control_files import NEWER, newer
from tests.test_morpheus_agent import NEW_TREE, FakeApex, cfg, settings  # noqa: F401 (cfg is a fixture)
from windows.morpheus_agent import config, fan_control, fan_speeds, lhm
from windows.morpheus_agent.agent import Agent
from windows.morpheus_agent.fan_speeds import SpeedsError, _bytes_field, _varint

HUB = NEWER.HUB
NAME = "Example Hub (0123456789ABCDEF)"


def sensor(ident, name, value=None, kind=2, origin="Example", bare=False):
    """One sensor as version 291 sends it. bare: as 281 did."""
    raw = _bytes_field(1, ident.encode()) + _varint(2 << 3) + _varint(kind) + _bytes_field(3, name.encode()) \
        + _bytes_field(4, origin.encode())
    if bare:
        raw += _varint(5 << 3 | 5) + struct.pack("<f", value)
    else:
        raw += _bytes_field(5, b"" if value is None else b"\x0d" + struct.pack("<f", value))
    return _bytes_field(1, raw)


def delimited(message):
    return _varint(len(message)) + message


END = delimited(_bytes_field(5, b""))  # Trailers: all went well


def answer(payload, apart=False):
    """The packets Fan Control answers with. apart: as it sends a large one."""
    info = _varint(1 << 3) + _varint(len(payload))
    if apart:
        return [delimited(_bytes_field(3, info)) + END, payload]
    return [delimited(_bytes_field(3, info + b"\x10\x01")) + payload + END]


REAL = b"".join([
    sensor(f"{HUB}/SpeedSensor/1", f"{NAME} 1: RX120", 903.5), sensor(f"{HUB}/SpeedSensor/2", f"{NAME} 2: RX120", 911),
    sensor(f"{HUB}/SpeedSensor/3", f"{NAME} 3: RX120"), sensor("/lpc/nct6799d/0/fan/1", "CPU Fan", 1200),
    sensor("NVApiWrapper/0-AD103-A/fan/0", "GPU Fan 1", 1400), sensor(f"{HUB}/SpeedController/1", NAME, 40, kind=1),
    sensor("/amdcpu/0/temperature/2", "Core (Tctl/Tdie)", 61.5, kind=3)])


@pytest.fixture
def pipe():
    """Stands in for Fan Control: serve(packets) gives what fan_speeds.read opens."""
    heard, listeners = [], []

    def serve(packets, wait=0.0):
        listener = multiprocessing.connection.Listener(f"{tempfile.mkdtemp(prefix='fan-pipe-')}/pipe", "AF_UNIX")
        listeners.append(listener)

        def run():
            # A reader that gave up has closed its end
            with contextlib.suppress(OSError), listener.accept() as conn:
                heard.append(conn.recv_bytes())
                time.sleep(wait)
                for packet in packets:
                    conn.send_bytes(packet)
        threading.Thread(target=run, daemon=True).start()
        return lambda timeout: multiprocessing.connection.Client(listener.address, "AF_UNIX")
    serve.heard = heard
    yield serve
    for listener in listeners:
        listener.close()


# ── The pipe ──────────────────────────────────────────────────────

def test_the_one_call_it_makes(pipe):
    assert fan_speeds.read(pipe(answer(REAL)))
    # Byte by byte as GrpcDotNetNamedPipes writes a call without arguments (its transport.proto)
    assert pipe.heard == [b"\x1d\x0a\x1b\x0a\x19/SensorsRPC/GetAllSensors" b"\x02\x12\x00" b"\x04\x1a\x02\x10\x01"]


@pytest.mark.parametrize("apart", [False, True])
def test_the_answer_is_read_in_one_packet_or_two(pipe, apart):
    found = fan_speeds.read(pipe(answer(REAL, apart)))
    assert len(found) == 7 and found[0] == {"id": f"{HUB}/SpeedSensor/1", "type": 2, "name": f"{NAME} 1: RX120",
                                            "origin": "Example", "value": 903.5}
    assert found[2]["value"] is None


def test_a_value_as_older_and_newer_versions_send_it():
    for raw in (sensor("a/1", "A", 1250.5), sensor("a/1", "A", 1250.5, bare=True)):
        assert fan_speeds.sensors(raw)[0]["value"] == 1250.5
    assert fan_speeds.sensors(sensor("a/1", "A", 0))[0]["value"] == 0  # stands still, which isn't no reading
    assert fan_speeds.sensors(sensor("a/1", "A"))[0]["value"] is None


@pytest.mark.parametrize("packets, says", [
    ([delimited(_bytes_field(5, b"\x10\x0c"))], "gRPC status 12"),     # Unimplemented: the call is gone
    ([END], "without any sensors"),
    ([delimited(_bytes_field(3, b"\x08\x05")) + END, b"abc"], "can't be read"),
    ([b"\xff" * 20], "can't be read"),
    ([b"\x7f\x00"], "can't be read"),
    (answer(b"\x0a\x7f\x00"), "can't be read"),
    ([], "can't be read"),                                            # it hung up
])
def test_an_answer_it_doesn_t_know(pipe, packets, says):
    with pytest.raises(SpeedsError, match=says):
        fan_speeds.read(pipe(packets))


@pytest.mark.parametrize("error, says", [
    (FileNotFoundError(), "doesn't share"), (PermissionError(), "doesn't let the agent"), (OSError("x"), "OSError")])
def test_a_pipe_that_can_t_be_opened(error, says):
    def refuse(timeout):
        raise error
    with pytest.raises(SpeedsError, match=says):
        fan_speeds.read(refuse)


def test_a_pipe_that_hangs_holds_up_nothing(pipe):
    started = time.monotonic()
    with pytest.raises(SpeedsError, match="in time"):
        fan_speeds.read(pipe(answer(REAL), wait=3), timeout=0.2)
    assert time.monotonic() - started < 2

    stuck = threading.Event()

    def never(timeout):
        stuck.wait(20)
        raise OSError
    with pytest.raises(SpeedsError, match="in time"):
        fan_speeds.read(never, timeout=-0.9)
    with pytest.raises(SpeedsError, match="earlier read"):  # no pile of waiting threads
        fan_speeds.read(pipe(answer(REAL)))
    stuck.set()
    fan_speeds._last.join(5)
    assert fan_speeds.read(pipe(answer(REAL)))


# ── Which fans, and their names ───────────────────────────────────

def test_only_the_fans_nobody_else_reads():
    found = fan_speeds.fans(fan_speeds.sensors(REAL))
    assert [(f["name"], f["rpm"]) for f in found.values()] == [
        (f"{NAME} 1: RX120", 904.0), (f"{NAME} 2: RX120", 911.0), (f"{NAME} 3: RX120", None)]


@pytest.mark.parametrize("value", [-1, 20001, math.nan, math.inf])
def test_a_speed_no_fan_can_have_is_left_out(value):
    found = fan_speeds.fans(fan_speeds.sensors(sensor("X/1", "X", value)))
    assert found["x/1"]["rpm"] is None


def test_a_name_stays_whatever_the_fan_is_called_later(tmp_path):
    path = tmp_path / "fans.json"
    first = fan_speeds.Names(path).give({"x/1": "Top rear", "x/2": "Top rear", "x/3": "CPU Fan"}, {"fan.cpu_fan.rpm"})
    assert first == {"x/1": "fan.top_rear.rpm", "x/2": "fan.top_rear_2.rpm", "x/3": "fan.cpu_fan_2.rpm"}
    again = fan_speeds.Names(path)
    assert again.give({"x/2": "Side", "x/1": "Front"}, set()) == {k: first[k] for k in ("x/2", "x/1")}
    # On another USB port: the same fans under new ids, once the old ones are gone for good
    for _ in range(fan_speeds.GONE_ROUNDS - 1):
        assert again.give({"y/1": "Top rear", "y/2": "Top rear"}, set()) == {}
    assert list(again.give({"y/1": "Top rear", "y/2": "Top rear"}, set()).values()) == list(first.values())[:2]
    assert fan_speeds.Names(path).all() == {"x/3": "fan.cpu_fan_2.rpm", "y/1": "fan.top_rear.rpm",
                                            "y/2": "fan.top_rear_2.rpm"}


def test_fans_of_one_label_don_t_swap_names_while_fan_control_starts():
    names = fan_speeds.Names(None)
    assert names.give({"a/1": "Fan 1"}, set()) == {"a/1": "fan.fan_1.rpm"}
    assert names.give({"b/1": "Fan 1"}, set()) == {}  # the first hub comes a moment later
    both = {"a/1": "fan.fan_1.rpm", "b/1": "fan.fan_1_2.rpm"}
    assert names.give({"b/1": "Fan 1", "a/1": "Fan 1"}, set()) == both
    # One left out of the readings is no fan that is gone
    for _ in range(fan_speeds.GONE_ROUNDS + 1):
        assert names.give({"c/1": "Fan 1"}, set(), {"a/1", "b/1", "c/1"}) == {"c/1": "fan.fan_1_3.rpm"}


def test_a_name_the_board_comes_to_have_is_the_board_s():
    names = fan_speeds.Names(None)
    assert names.give({"x/1": "Pump"}, set()) == {"x/1": "fan.pump.rpm"}
    assert names.give({"x/1": "Pump"}, {"fan.pump.rpm"}) == names.all() == {"x/1": "fan.pump_2.rpm"}


def test_a_file_that_can_t_be_written_costs_only_the_new_fan(tmp_path, monkeypatch):
    names = fan_speeds.Names(tmp_path / "fans.json")
    names.give({"x/1": "Top"}, set())
    monkeypatch.setattr(fan_speeds.os, "replace", lambda *_: (_ for _ in ()).throw(PermissionError()))
    assert names.give({"x/1": "Top", "x/2": "Rear"}, set()) == {"x/1": "fan.top.rpm"}
    assert "can't be written (PermissionError)" in names.problem
    monkeypatch.undo()
    assert len(names.give({"x/1": "Top", "x/2": "Rear"}, set())) == 2 and names.problem is None


@pytest.mark.parametrize("name, plain", [
    ("Hub (0123456789ABCDEF) 1", "Hub 1"), ("Hub (AB12CD34)", "Hub"), ("Hub (XY12ZW34QR56)", "Hub"),
    ("Cooler (Waterpump)", "Cooler (Waterpump)"), ("Front (Bottomfan)", "Front (Bottomfan)"),
    ("Rear (Slot12)", "Rear (Slot12)"), ("Top (facade)", "Top (facade)")])
def test_only_serials_are_cut_from_a_name(name, plain):
    assert lhm.plain_name(name) == plain


@pytest.mark.parametrize("text", ["{nope", "[]", '{"a": "cpu.temp_c"}', '{"a": []}',
                                  '{"a": "fan.x.rpm", "b": "fan.x.rpm"}'])
def test_a_names_file_it_can_t_read_is_left_alone(tmp_path, text):
    path = tmp_path / "fans.json"
    path.write_text(text)
    with pytest.raises(SpeedsError, match="delete it"):
        fan_speeds.Names(path).give({"x/1": "Top"}, set())
    assert path.read_text() == text


# ── The agent's round ─────────────────────────────────────────────

@pytest.fixture
def make(tmp_path):
    file = tmp_path / "Quiet.json"
    (tmp_path / "logs").mkdir()

    def agent(read=lambda: fan_speeds.sensors(REAL), tree=lambda: NEW_TREE, running=("fancontrol.exe",), **extra):
        made = config.parse(settings(tmp_path, ups=False, **extra), "agent-test-key-0123456789-abcdefghijkl")
        file.write_text(json.dumps(newer({1: "Top", 2: "Rear", 3: f"{NAME} 3: RX120"}, hub_name=NAME)))
        return Agent(made, FakeApex(), read_tree=tree, running=lambda: set(running), read_speeds=read,
                     read_memory=lambda: {}, read_sleep=lambda: None)
    return agent


def fans_of(agent):
    return {name: value for name, value in agent.readings()[0] if name.startswith("fan")}


def test_a_round_sends_them_by_hunter_s_own_names(make):
    agent = make()
    got = fans_of(agent)
    assert got["fan.top.rpm"] == 904 and got["fan.rear.rpm"] == 911 and got["fan_control.speeds"] == 1
    assert got["fan.cpu_fan.rpm"] == dict(lhm.readings(NEW_TREE))["fan.cpu_fan.rpm"]  # the board's own, as before
    assert agent.fans()["own_fans"] == ["fan.example_hub_3_rx120.rpm", "fan.rear.rpm", "fan.top.rpm"]
    assert not [n for n in got if "0123" in n or "gpu" in n]
    # The curve check learns whose speed is whose
    assert [c["rpm_sensor"] for c in agent.fans()["configs"]["quiet"]["controls"]] == [
        "fan.top.rpm", "fan.rear.rpm", "fan.example_hub_3_rx120.rpm"]


def test_without_the_pipe_everything_else_goes_on(make):
    def gone():
        raise SpeedsError("Fan Control doesn't share its readings now")
    before = fans_of(make())
    agent = make(gone)
    readings, problems = agent.readings()
    got = {n: v for n, v in readings if n.startswith("fan")}
    assert got["fan_control.speeds"] == 0 and got["fan_control.running"] == 1
    assert problems == ["Fan Control doesn't share its readings now"]
    assert set(before) - set(got) == {"fan.top.rpm", "fan.rear.rpm"}
    assert agent.fans()["configs"]["quiet"]["controls"][1]["rpm_sensor"] == "fan.rear.rpm"  # still whose it is


def test_closed_fan_control_isn_t_asked(make):
    def asked():
        raise AssertionError
    got = fans_of(make(asked, running=()))
    assert got["fan_control.running"] == 0 and "fan_control.speeds" not in got


def test_a_new_fan_waits_for_the_board_s_names(make):
    def silent():
        raise lhm.LhmError("closed")
    assert set(fans_of(make(tree=silent))) == {"fan_control.running", "fan_control.speeds"}
    make().readings()
    assert fans_of(make(tree=silent))["fan.top.rpm"] == 904  # one it knows comes without the board's


def test_a_fan_is_ignored_by_any_of_its_names_also_later(make):
    make().readings()
    assert "fan.top.rpm" not in fans_of(make(ignore_fans=["Top"]))
    assert "fan.top.rpm" not in fans_of(make(ignore_fans=[f"{NAME} 1: RX120"]))


def test_the_speeds_are_given_also_when_none_is_sent(make):
    names = [f"{NAME} {n}: RX120" for n in (1, 2, 3)]
    got = fans_of(make(ignore_fans=names))
    assert got["fan_control.speeds"] == 1 and "fan.top.rpm" not in got
    none = b"".join(sensor(f"{HUB}/SpeedSensor/{n}", name) for n, name in enumerate(names, 1))  # the plugin lost them
    assert fans_of(make(lambda: fan_speeds.sensors(none)))["fan_control.speeds"] == 0


def test_a_pc_without_such_fans_says_nothing_of_them(make):
    assert "fan_control.speeds" not in fans_of(make(lambda: []))


def test_without_their_names_it_is_one_thing(make, tmp_path):
    agent = make()
    (tmp_path / "logs" / "fans.json").write_text("{nope")
    readings, problems = agent.readings()
    assert dict(readings)["fan_control.speeds"] == 0 and "delete it" in problems[0]
    assert agent.fans()["own_fans"] == []


def test_a_problem_with_the_names_is_said(make, monkeypatch):
    agent = make()
    monkeypatch.setattr(fan_speeds.Names, "_save", lambda *_: (_ for _ in ()).throw(OSError()))
    readings, problems = agent.readings()
    assert "can't be written" in problems[0] and dict(readings)["fan_control.running"] == 1


def test_ignored_fans(make):
    got = fans_of(make(ignore_fans=["top", "CPU Fan"]))
    assert "fan.top.rpm" not in got and "fan.cpu_fan.rpm" not in got and "fan.rear.rpm" in got
