"""The Windows agent (windows/morpheus_agent), tested on Linux: its settings, what it reads from
LibreHardwareMonitor and the UPS, its allowlist, its server and its rounds. Nothing here needs
Windows: the commands, OpenRGB and APEX are stand-ins."""
import ctypes
import io
import json
import logging
import os
import socket
import struct
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from windows.morpheus_agent import actions, apex, config, lhm, memory, power, presence, sleep_timers
from windows.morpheus_agent.__main__ import main
from windows.morpheus_agent.agent import Agent
from windows.morpheus_agent.server import allowed_client, make_server

KEY = "agent-test-key-0123456789-abcdefghijkl"
BALANCED = "381b4222-f694-41f0-9685-ff5bb260df2e"
HIGH = "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c"


def settings(tmp_path, **extra) -> dict:
    fan_file = tmp_path / "Quiet.json"
    fan_file.write_text("{}")
    return {"apex_url": "http://127.0.0.1:8001", "key_file": str(tmp_path / "key.txt"),
            "power_plans": {"balanced": BALANCED, "high_performance": HIGH},
            "fan_control": {"exe": r"C:\FanControl\FanControl.exe",
                            "configs": {"quiet": str(fan_file)}},
            "openrgb": {"profiles": ["Normal", "Off"]}, "games": ["Game.exe"],
            "log_dir": str(tmp_path / "logs"), **extra}


@pytest.fixture
def cfg(tmp_path):
    return config.parse(settings(tmp_path), KEY)


# ── Settings ──────────────────────────────────────────────────────

def test_the_settings_and_key_file_are_read(tmp_path):
    (tmp_path / "key.txt").write_text(KEY + "\n")
    path = tmp_path / "morpheus.json"
    path.write_text(json.dumps(settings(tmp_path)))
    cfg = config.load(path)
    assert cfg.key == KEY and cfg.listen_host == "127.0.0.1" and cfg.listen_port == 8766
    assert cfg.power_plans == {"balanced": BALANCED, "high_performance": HIGH}
    assert cfg.games == ("game.exe",)
    assert KEY not in repr(cfg)


def test_the_example_settings_file_is_valid():
    from pathlib import Path
    raw = json.loads((Path(actions.__file__).parent / "morpheus.example.json").read_text())
    cfg = config.parse(raw, KEY)
    assert cfg.power_plans["balanced"] == BALANCED and cfg.fan_configs == {}
    assert cfg.log_dir.endswith("logs")


@pytest.mark.parametrize("change,message", [
    ({"surprise": 1}, "unknown settings"),
    ({"power_plans": {"fast": "not-a-guid"}}, "GUID"),
    ({"power_plans": {"bad;name": BALANCED}}, "not a usable name"),
    ({"lhm_url": "http://192.168.1.5:8085/data.json"}, "on this PC"),
    ({"openrgb": {"host": "10.0.0.2"}}, "openrgb.host"),
    ({"games": ["notepad"]}, "games"),
    ({"listen_port": 80}, "listen_port"),
    ({"listen_host": "localhost"}, "listen_host"),
    ({"listen_host": "0.0.0.0"}, "not 0.0.0.0"),
    ({"listen_host": "::"}, "not 0.0.0.0"),
    ({"allowed_clients": ["nowhere"]}, "allowed_clients"),
    ({"fan_control": {"exe": "x.exe", "configs": {"quiet": "C:/fan.txt"}}}, ".json"),
    ({"apex_url": "ftp://apex"}, "apex_url"),
    # Every call to APEX carries the key: it never goes to another machine
    ({"apex_url": "http://192.168.1.20:8001"}, "apex_url must be on this PC"),
    ({"apex_url": "http://127.0.0.1:bad"}, "apex_url must be .* with a valid port"),
    ({"lhm_url": "http://127.0.0.1:99999/data.json"}, "lhm_url must be .* with a valid port"),
    ({"apex_url": "https://apex.example.com"}, "apex_url must be on this PC"),
])
def test_bad_settings_are_refused(tmp_path, change, message):
    with pytest.raises(config.ConfigError, match=message):
        config.parse({**settings(tmp_path), **change}, KEY)


@pytest.mark.parametrize("key", ["short", "x" * 40 + " y", "é" * 40])
def test_a_bad_key_file_is_refused(tmp_path, key):
    (tmp_path / "key.txt").write_text(key)
    with pytest.raises(config.ConfigError, match="key_file"):
        config.read_key(tmp_path / "key.txt")


def test_a_missing_key_file_is_named_not_shown(tmp_path):
    with pytest.raises(config.ConfigError, match="can't be read"):
        config.read_key(tmp_path / "nothing.txt")


# ── LibreHardwareMonitor ──────────────────────────────────────────

def node(text, value="", children=(), **extra):
    return {"id": 0, "Text": text, "Min": "", "Value": value, "Max": "",
            "Children": list(children), **extra}


def sensor(text, value, sensor_id, kind):
    return node(text, value, SensorId=sensor_id, Type=kind)


NEW_TREE = node("Sensor", children=[node("LAZERHAL", ImageURL="images_icon/computer.png", children=[
    node("ASUS ROG STRIX X670E", ImageURL="images_icon/mainboard.png", children=[
        node("Nuvoton NCT6799D", ImageURL="images_icon/chip.png", children=[
            node("Temperatures", ImageURL="images_icon/temperature.png", children=[
                sensor("Motherboard", "38.0 °C", "/lpc/nct6799d/0/temperature/2", "Temperature"),
                sensor("CPU", "55.0 °C", "/lpc/nct6799d/0/temperature/1", "Temperature")]),
            node("Fans", ImageURL="images_icon/fan.png", children=[
                sensor("CPU Fan", "1020 RPM", "/lpc/nct6799d/0/fan/1", "Fan"),
                sensor("Chassis Fan #1", "880 RPM", "/lpc/nct6799d/0/fan/2", "Fan"),
                sensor("Chassis Fan #1", "870 RPM", "/lpc/nct6799d/0/fan/3", "Fan"),
                sensor("AIO Pump", "2400 RPM", "/lpc/nct6799d/0/fan/4", "Fan"),
                sensor("Fan #7", "0 RPM", "/lpc/nct6799d/0/fan/7", "Fan")]),
            node("Controls", children=[
                sensor("CPU Fan", "45.0 %", "/lpc/nct6799d/0/control/1", "Control")])])]),
    node("AMD Ryzen 9 7950X", ImageURL="images_icon/cpu.png", HardwareId="/amdcpu/0", children=[
        node("Temperatures", children=[
            sensor("Core (Tctl/Tdie)", "61,5 °C", "/amdcpu/0/temperature/2", "Temperature"),
            sensor("CCD1 (Tdie)", "58.0 °C", "/amdcpu/0/temperature/3", "Temperature")]),
        node("Load", children=[sensor("CPU Total", "12.5 %", "/amdcpu/0/load/0", "Load"),
                               sensor("CPU Core #1", "40.0 %", "/amdcpu/0/load/1", "Load")]),
        node("Powers", children=[sensor("Package", "88.2 W", "/amdcpu/0/power/0", "Power")])]),
    node("Generic Memory", ImageURL="images_icon/ram.png", HardwareId="/ram", children=[
        node("Load", children=[sensor("Memory", "47.3 %", "/ram/load/0", "Load")])]),
    node("Virtual Memory", ImageURL="images_icon/ram.png", HardwareId="/vram", children=[
        node("Load", children=[sensor("Virtual Memory", "60.0 %", "/vram/load/0", "Load")])]),
    node("NVIDIA GeForce RTX 4090", ImageURL="images_icon/nvidia.png", HardwareId="/gpu-nvidia/0",
         children=[
             node("Temperatures", children=[
                 sensor("GPU Core", "52.0 °C", "/gpu-nvidia/0/temperature/0", "Temperature"),
                 sensor("GPU Hot Spot", "64.0 °C", "/gpu-nvidia/0/temperature/2", "Temperature")]),
             node("Fans", children=[sensor("GPU Fan 1", "1400 RPM", "/gpu-nvidia/0/fan/1", "Fan")])]),
    node("Samsung SSD 990 PRO 2TB", ImageURL="images_icon/nvme.png", HardwareId="/nvme/0", children=[
        node("Temperatures", children=[
            sensor("Composite Temperature", "41.0 °C", "/nvme/0/temperature/0", "Temperature"),
            sensor("Temperature #2", "50.0 °C", "/nvme/0/temperature/1", "Temperature")])]),
    node("WD Blue 4TB", ImageURL="images_icon/hdd.png", HardwareId="/hdd/1", children=[
        node("Temperatures", children=[
            sensor("Temperature", "95.0 °F", "/hdd/1/temperature/0", "Temperature")])]),
])])


def test_readings_from_a_new_libre_hardware_monitor():
    got = dict(lhm.readings(NEW_TREE, {"Samsung SSD 990 PRO 2TB": "C"}, ("Fan #7",)))
    assert got == {
        "cpu.temp_c": 61.5, "cpu.power_w": 88.2, "host.cpu.util_pct": 12.5,
        "board.temp_c": 38.0, "gpu0.hotspot_c": 64.0,
        "gpu0.fan.rpm": 1400.0, "fan.cpu_fan.rpm": 1020.0, "fan.chassis_fan_1.rpm": 880.0,
        "fan.chassis_fan_1_2.rpm": 870.0, "fan.aio_pump.rpm": 2400.0,
        "drive.c.temp_c": 41.0, "drive.wd_blue_4tb.temp_c": 35.0}


def test_every_reading_is_a_name_apex_takes():
    from src.machine.collect import OWN_SENSORS
    from src.machine.sensors import valid_name
    from src.machine.windows import readings_from
    from datetime import datetime, timezone
    items = lhm.readings(NEW_TREE) + power.readings(power.UpsState(True, 80.0, 12.5)) \
        + memory.readings(47.3) + sleep_timers.readings(PLANS)
    assert all(valid_name(name) and not OWN_SENSORS.match(name) for name, _ in items)
    assert len(readings_from(items, None, datetime.now(timezone.utc))) == len(items)


# ── The never-sleep guard: every power plan's timers ──────────────

PLANS = [sleep_timers.Plan("Balanced", 0, 0), sleep_timers.Plan("Power saver", 1800, None),
         sleep_timers.Plan("High performance", 0, 10800),
         sleep_timers.Plan("Ultimate Performance (APEX build)", 90, 0)]


def test_every_plan_s_sleep_and_hibernate_timers_are_sent_in_minutes():
    assert sleep_timers.readings(PLANS) == [
        ("power.plan.balanced.sleep_ac_min", 0.0), ("power.plan.balanced.hibernate_ac_min", 0.0),
        # A timer the plan doesn't have (hibernate off) is left out, not sent as never
        ("power.plan.power_saver.sleep_ac_min", 30.0),
        ("power.plan.high_performance.sleep_ac_min", 0.0),
        ("power.plan.high_performance.hibernate_ac_min", 180.0),
        ("power.plan.ultimate_performance_apex_build.sleep_ac_min", 1.5),
        ("power.plan.ultimate_performance_apex_build.hibernate_ac_min", 0.0)]


def test_two_plans_with_one_name_keep_their_names_whatever_the_order():
    """Windows' order is not the plans' own: a name goes by the plan's id."""
    a = sleep_timers.Plan("Balanced", 0, 0, guid="381b4222-f694-41f0-9685-ff5bb260df2e")
    b = sleep_timers.Plan("Balanced", 600, 0, guid="9a1d7f3e-0000-4000-8000-000000000001")
    assert sleep_timers.names([a, b]) == sleep_timers.names([b, a])[::-1] \
        == ["balanced", "balanced_9a1d7f3e"]


def test_past_twenty_plans_every_one_that_would_sleep_goes_first_then_the_one_in_use():
    plans = [sleep_timers.Plan(f"Plan {n}", 0, 0) for n in range(25)]
    plans[0] = sleep_timers.Plan("Plan 0", 0, 0, active=True)  # in use, never sleeps
    for n in range(5, 25):
        plans[n] = sleep_timers.Plan(f"Plan {n}", 600, 0)  # 20 that would sleep
    sent = {name.split(".")[2] for name, _ in sleep_timers.readings(plans)}
    assert sent == {f"plan_{n}" for n in range(5, 25)}  # all 20; the one in use has no room
    assert "aren't sent" not in sleep_timers.problems(plans)
    plans[5] = sleep_timers.Plan("Plan 5", 0, 0)  # 19 would sleep: the one in use gets the room
    sent = {name.split(".")[2] for name, _ in sleep_timers.readings(plans)}
    assert "plan_0" in sent and len(sent) == 20


def test_a_plan_with_no_sleep_setting_is_unseen_but_no_hibernate_setting_is_fine():
    plans = [sleep_timers.Plan("Balanced", 0, None), sleep_timers.Plan("Odd", None, 0)]
    assert sleep_timers.unseen(plans) == 1.0
    assert "1 power plans gave no sleep timer setting" in sleep_timers.problems(plans)
    # A sleep timer Windows wouldn't give counts once, not twice
    read = sleep_timers.Plans([sleep_timers.Plan("Odd", None, 0)])
    read.unreadable = [("sleep", "Odd's sleep timer: error 5")]
    assert sleep_timers.unseen(read) == 1.0


def test_timers_cut_to_fit_count_as_unseen(cfg, monkeypatch):
    import windows.morpheus_agent.agent as agent_module
    monkeypatch.setattr(agent_module, "MAX_READINGS", 6)
    cfg = replace(cfg, ups=True)
    agent = Agent(cfg, apex=FakeApex(), read_tree=lambda: NEW_TREE, read_memory=lambda: 52.4,
                  read_ups=lambda: power.UpsState(True, 80.0, 12.5), read_sleep=lambda: PLANS)
    found, problems = agent.readings()
    assert len(found) == 6 and dict(found)["power.guard.unseen"] == 5.0  # 8 timer rows, 3 kept
    assert any("5 power plan timer readings left out" in p for p in problems)


def test_a_name_with_no_latin_letters_takes_the_start_of_its_id():
    plans = [sleep_timers.Plan("省电", 600, 0, guid="a1b2c3d4-0000-4000-8000-000000000000"),
             sleep_timers.Plan("高性能", 0, 0, guid="e5f6a7b8-0000-4000-8000-000000000000")]
    assert sleep_timers.names(plans) == ["plan_a1b2c3d4", "plan_e5f6a7b8"]


def test_the_guard_says_how_many_timers_it_can_t_see():
    assert sleep_timers.unseen(PLANS) == 0.0 and sleep_timers.unseen(None) == 0.0
    plans = sleep_timers.Plans(PLANS)
    plans.unreadable = [("hibernate", "Balanced's hibernate timer: error 5")]
    plans.complete = False
    assert sleep_timers.unseen(plans) == 2.0
    many = [sleep_timers.Plan(f"Plan {n}", 600, 0) for n in range(25)]
    assert sleep_timers.unseen(many) == 5.0


def test_a_round_whose_timer_read_breaks_sends_the_rest_and_says_the_guard_is_blind(cfg):
    def broken():
        raise OSError("powrprof.dll not found")
    agent = Agent(cfg, apex=FakeApex(), read_tree=lambda: NEW_TREE, read_ups=lambda: None,
                  read_memory=lambda: 52.4, read_sleep=broken)
    found, problems = agent.readings()
    got = dict(found)
    assert got["power.guard.unseen"] == 1.0 and got["host.mem.used_pct"] == 52.4
    assert "cpu.temp_c" in got and "OSError: powrprof.dll not found" in problems[0]


def test_a_made_name_never_takes_another_plan_s_own():
    plans = [sleep_timers.Plan("Balanced", 0, 0, guid="11111111-0000-4000-8000-000000000000"),
             sleep_timers.Plan("Balanced", 600, 0, guid="9a1d7f3e-0000-4000-8000-000000000000"),
             sleep_timers.Plan("Balanced 9a1d7f3e", 0, 0, guid="22222222-0000-4000-8000-000000000000")]
    made = sleep_timers.names(plans)
    assert len(set(made)) == 3 and made[2] == "balanced_9a1d7f3e" and made[0] == "balanced"
    assert made[1].startswith("balanced_9a1d7f3e_")


def test_two_plans_with_one_name_stay_two():
    plans = [sleep_timers.Plan("Balanced", 0, 0), sleep_timers.Plan("balanced", 600, 0),
             sleep_timers.Plan("Balanced!", 0, 0)]
    names = [name for name, _ in sleep_timers.readings(plans)]
    assert names[::2] == ["power.plan.balanced.sleep_ac_min", "power.plan.balanced_2.sleep_ac_min",
                          "power.plan.balanced_3.sleep_ac_min"]


def test_a_plan_name_always_makes_a_name_part_apex_takes():
    from src.machine.sensors import valid_name
    plans = [sleep_timers.Plan("Économie d'énergie", 0, 0), sleep_timers.Plan("省电", 0, 0),
             sleep_timers.Plan("x" * 300, 60, 0), sleep_timers.Plan("2 Gaming", 0, 0)]
    names = [name for name, _ in sleep_timers.readings(plans)]
    assert all(valid_name(name) for name in names), names
    assert names[2] == "power.plan.plan.sleep_ac_min"  # nothing left of the name


@pytest.mark.parametrize("seconds, minutes", [
    (None, None), (0, 0.0), (1, 0.1), (2, 0.1), (3, 0.1), (60, 1.0), (90, 1.5), (1800, 30.0)])
def test_only_never_is_sent_as_0(seconds, minutes):
    """A timer of a second or two is still a timer: it never rounds down to Never."""
    assert sleep_timers.minutes(seconds) == minutes


def test_past_twenty_plans_the_ones_that_would_sleep_are_sent_first_and_it_says_so():
    plans = [sleep_timers.Plan(f"Plan {n}", 0, 0) for n in range(30)]
    plans[25] = sleep_timers.Plan("Plan 25", 600, 0)
    found = dict(sleep_timers.readings(plans))
    assert len(found) == 2 * sleep_timers.MAX_PLANS
    assert found["power.plan.plan_25.sleep_ac_min"] == 10.0
    assert "30 power plans" in sleep_timers.problems(plans)
    assert "aren't sent" not in sleep_timers.problems(plans)
    assert sleep_timers.problems(plans[:20]) is None and sleep_timers.problems(None) is None


def test_more_plans_that_would_sleep_than_are_sent_is_said():
    plans = [sleep_timers.Plan(f"Plan {n}", 600, 0) for n in range(25)]
    assert len(sleep_timers.readings(plans)) == 2 * sleep_timers.MAX_PLANS
    assert "5 of the 25 that would let it sleep aren't sent" in sleep_timers.problems(plans)


class FakePowrprof:
    """powrprof's three read calls over a list of (name, sleep s, hibernate s or None)."""

    def __init__(self, plans, end=True, active=None):
        self.plans, self.end, self.active = plans, end, active  # active: its 1-based place
        self.by_guid, self.freed = {}, False

    def PowerEnumerate(self, root, scheme, subgroup, access, index, buffer, size):
        assert access == sleep_timers.ACCESS_SCHEME
        if index >= len(self.plans):
            return sleep_timers.ERROR_NO_MORE_ITEMS if self.end else 5
        guid = buffer._obj
        guid.Data1 = index + 1
        self.by_guid[index + 1] = self.plans[index]
        return sleep_timers.ERROR_SUCCESS

    def PowerReadFriendlyName(self, root, scheme, subgroup, setting, buffer, size):
        name = (self.by_guid[scheme._obj.Data1][0] + "\x00").encode("utf-16-le")
        if buffer is None:
            size._obj.value = len(name)
            return sleep_timers.ERROR_MORE_DATA
        ctypes.memmove(buffer, name, len(name))
        return sleep_timers.ERROR_SUCCESS

    def PowerGetActiveScheme(self, root, out):
        if not self.active:
            return 2
        self._active = sleep_timers._Guid()
        self._active.Data1 = self.active
        out._obj.contents = self._active
        return sleep_timers.ERROR_SUCCESS

    def LocalFree(self, pointer):
        self.freed = True

    def PowerReadACValueIndex(self, root, scheme, subgroup, setting, value):
        _, sleep, hibernate = self.by_guid[scheme._obj.Data1]
        which = sleep if bytes(setting._obj) == uuid.UUID(sleep_timers.SLEEP_AFTER).bytes_le \
            else hibernate
        if which is None:
            return sleep_timers.ERROR_FILE_NOT_FOUND
        value._obj.value = which
        return sleep_timers.ERROR_SUCCESS


def test_the_plans_are_read_through_powrprof():
    fake = FakePowrprof([("Balanced", 0, 0), ("Power saver", 1800, None)], active=2)
    plans = sleep_timers.read(fake)
    assert [(p.name, p.sleep_ac_s, p.hibernate_ac_s, p.active) for p in plans] == [
        ("Balanced", 0, 0, False), ("Power saver", 1800, None, True)]
    assert plans[0].guid.startswith("00000001-") and plans[1].guid.startswith("00000002-")
    assert plans.complete and sleep_timers.problems(plans) is None and fake.freed
    # Windows that won't say which plan is in use: read all the same
    assert not any(p.active for p in sleep_timers.read(FakePowrprof([("Balanced", 0, 0)])))


def test_one_timer_windows_won_t_give_keeps_none_of_the_others_back():
    fake = FakePowrprof([("Balanced", 0, 0), ("Power saver", 1800, 0)])
    real = fake.PowerReadACValueIndex

    def flaky(root, scheme, subgroup, setting, value):
        if scheme._obj.Data1 == 1 and bytes(setting._obj) == uuid.UUID(
                sleep_timers.HIBERNATE_AFTER).bytes_le:
            return 5  # access denied, on Balanced's hibernate timer only
        return real(root, scheme, subgroup, setting, value)
    fake.PowerReadACValueIndex = flaky
    plans = sleep_timers.read(fake)
    assert dict(sleep_timers.readings(plans)) == {
        "power.plan.balanced.sleep_ac_min": 0.0, "power.plan.power_saver.sleep_ac_min": 30.0,
        "power.plan.power_saver.hibernate_ac_min": 0.0}
    assert "Balanced's hibernate timer" in sleep_timers.problems(plans)


def test_a_powrprof_error_is_a_problem_not_a_crash():
    with pytest.raises(sleep_timers.SleepReadError, match="PowerEnumerate error 5"):
        sleep_timers.read(FakePowrprof([("Balanced", 0, 0)], end=False))


def test_past_the_read_limit_the_list_is_reported_incomplete(monkeypatch):
    monkeypatch.setattr(sleep_timers, "MAX_LISTED", 3)
    plans = sleep_timers.read(FakePowrprof([(f"Plan {n}", 0, 0) for n in range(5)]))
    assert len(plans) == 3 and not plans.complete
    assert "more than 3 power plans" in sleep_timers.problems(plans)
    exact = sleep_timers.read(FakePowrprof([(f"Plan {n}", 0, 0) for n in range(3)]))
    assert len(exact) == 3 and exact.complete


def test_a_list_windows_didn_t_finish_is_said():
    plans = sleep_timers.Plans([sleep_timers.Plan("Balanced", 0, 0)])
    assert sleep_timers.problems(plans) is None
    plans.complete = False
    assert "more than 1000 power plans" in sleep_timers.problems(plans)


def test_the_ups_readings_keep_their_room(cfg, monkeypatch):
    import windows.morpheus_agent.agent as agent_module
    monkeypatch.setattr(agent_module, "MAX_READINGS", 10)
    cfg = replace(cfg, ups=True)
    agent = Agent(cfg, apex=FakeApex(), read_tree=lambda: NEW_TREE, read_memory=lambda: 52.4,
                  read_ups=lambda: power.UpsState(True, 80.0, 12.5), read_sleep=lambda: PLANS)
    found, _ = agent.readings()
    assert len(found) == 10
    assert [name for name, _ in found[-3:]] == ["ups.on_battery", "ups.charge_pct",
                                                "ups.runtime_min"]


def test_sleep_timers_are_not_read_off_windows():
    if sys.platform != "win32":
        assert sleep_timers.read() is None
    assert sleep_timers.readings(None) == [] and sleep_timers.readings([]) == []


def test_a_round_sends_the_sleep_timers_on_their_own(cfg):
    agent = Agent(cfg, apex=FakeApex(), read_tree=lambda: NEW_TREE, read_ups=lambda: None,
                  read_memory=lambda: 52.4, read_sleep=lambda: PLANS)
    found, problems = agent.readings()
    assert dict(found)["power.plan.power_saver.sleep_ac_min"] == 30.0 and problems == []
    assert dict(found)["power.guard.unseen"] == 0.0
    assert dict(found)["host.mem.used_pct"] == 52.4 and "cpu.temp_c" in dict(found)

    def broken():
        raise sleep_timers.SleepReadError("Windows did not list its power plans")
    agent.read_sleep = broken
    found, problems = agent.readings()
    assert not any(name.startswith("power.plan.") for name, _ in found)
    assert dict(found)["power.guard.unseen"] == 1.0  # blind this round, and APEX hears it
    assert dict(found)["host.mem.used_pct"] == 52.4
    assert problems == ["Windows did not list its power plans"]


# ── Memory, from Windows itself ───────────────────────────────────

def test_libre_hardware_monitor_s_memory_is_never_sent():
    """Its RAM readings stay off (ramMenuItem false); one it still shows is left out, so the
    figure always comes from Windows."""
    assert not any(name.startswith("host.mem") for name, _ in lhm.readings(NEW_TREE))


@pytest.mark.parametrize("total,available,expected", [
    (32 * 2**30, 24 * 2**30, 25.0), (64 * 2**30, 0, 100.0), (64 * 2**30, 64 * 2**30, 0.0),
    (3, 1, 66.7)])
def test_memory_use_is_the_share_of_physical_memory_in_use(total, available, expected):
    assert memory.used_pct(total, available) == expected


@pytest.mark.parametrize("total,available", [(0, 0), (-1, 0), (8, 9), (8, -1)])
def test_memory_figures_that_can_t_be_right_are_refused(total, available):
    with pytest.raises(memory.MemoryReadError, match="can't be right"):
        memory.used_pct(total, available)


def test_memory_is_not_read_off_windows():
    if sys.platform != "win32":
        assert memory.read() is None
    assert memory.readings(None) == []
    assert memory.readings(41.2) == [("host.mem.used_pct", 41.2)]


def test_a_round_sends_windows_memory_and_lhm_s_readings_each_on_their_own(cfg):
    agent = Agent(cfg, apex=FakeApex(), read_tree=lambda: NEW_TREE, read_ups=lambda: None,
                  read_memory=lambda: 52.4, running=lambda: None)
    found, problems = agent.readings()
    assert dict(found)["host.mem.used_pct"] == 52.4 and "cpu.temp_c" in dict(found)
    assert problems == []

    def broken():
        raise memory.MemoryReadError("Windows did not give its memory use")
    agent.read_memory = broken
    found, problems = agent.readings()
    assert "host.mem.used_pct" not in dict(found) and "cpu.temp_c" in dict(found)
    assert problems == ["Windows did not give its memory use"]

    def no_lhm():
        raise lhm.LhmError("LibreHardwareMonitor did not answer")
    agent.read_tree, agent.read_memory = no_lhm, lambda: 52.4
    found, problems = agent.readings()
    assert found == [("host.mem.used_pct", 52.4)]
    assert problems == ["LibreHardwareMonitor did not answer"]


def drive(n, name, temp):
    return node(name, ImageURL="images_icon/nvme.png", HardwareId=f"/nvme/{n}", children=[
        node("Temperatures", children=[
            sensor("Composite Temperature", temp, f"/nvme/{n}/temperature/0", "Temperature")])])


def gpu(hardware_id, name, icon, hotspot):
    return node(name, ImageURL=f"images_icon/{icon}.png", HardwareId=hardware_id, children=[
        node("Temperatures", children=[
            sensor("GPU Hot Spot", hotspot, f"{hardware_id}/temperature/2", "Temperature")])])


def test_two_drives_of_one_model_stay_two():
    tree = node("Sensor", children=[node("PC", children=[
        drive(0, "Samsung SSD 990 PRO 2TB", "41.0 °C"), drive(1, "Samsung SSD 990 PRO 2TB", "44.0 °C")])])
    assert dict(lhm.readings(tree)) == {"drive.samsung_ssd_990_pro_2tb.temp_c": 41.0,
                                        "drive.samsung_ssd_990_pro_2tb_2.temp_c": 44.0}
    # A letter for each, by its id
    assert dict(lhm.readings(tree, {"/nvme/0": "C", "/nvme/1": "D"})) == {
        "drive.c.temp_c": 41.0, "drive.d.temp_c": 44.0}


def test_gpu0_is_the_nvidia_card_not_an_integrated_one():
    amd_first = node("Sensor", children=[node("PC", children=[
        gpu("/gpu-amd/0", "AMD Radeon(TM) Graphics", "amd", "50.0 °C"),
        gpu("/gpu-nvidia/0", "NVIDIA GeForce RTX 4090", "nvidia", "66.0 °C")])])
    assert dict(lhm.readings(amd_first)) == {"gpu0.hotspot_c": 66.0}
    only_amd = node("Sensor", children=[node("PC", children=[
        gpu("/gpu-amd/0", "AMD Radeon(TM) Graphics", "amd", "50.0 °C")])])
    assert lhm.readings(only_amd) == []
    # Two NVIDIA cards: which is nvidia-smi's 0 can't be told, so neither is sent as gpu0
    two = node("Sensor", children=[node("PC", children=[
        gpu("/gpu-nvidia/0", "NVIDIA GeForce RTX 4090", "nvidia", "66.0 °C"),
        gpu("/gpu-nvidia/1", "NVIDIA GeForce RTX 3060", "nvidia", "55.0 °C")])])
    assert lhm.readings(two) == []
    # The same when the first card has nothing readable: it still counts
    quiet_first = node("Sensor", children=[node("PC", children=[
        node("NVIDIA GeForce RTX 4090", ImageURL="images_icon/nvidia.png",
             HardwareId="/gpu-nvidia/0", children=[]),
        gpu("/gpu-nvidia/1", "NVIDIA GeForce RTX 3060", "nvidia", "55.0 °C")])])
    assert lhm.readings(quiet_first) == []


OLD_TREE = node("Sensor", children=[node("PC", ImageURL="images_icon/computer.png", children=[
    node("Intel Core i9-13900K", ImageURL="images_icon/cpu.png", children=[
        node("Temperatures", children=[node("CPU Package", "71.0 °C"),
                                       node("CPU Core #1", "66.0 °C")]),
        node("Load", children=[node("CPU Total", "33.0 %")])]),
    node("MSI Z790", ImageURL="images_icon/mainboard.png", children=[
        node("Nuvoton NCT6687D", ImageURL="images_icon/chip.png", children=[
            node("Temperatures", children=[node("System", "36.0 °C")]),
            node("Fans", children=[node("System Fan #1", "750 RPM")])])]),
])])


def test_readings_from_an_older_one_without_sensor_ids():
    assert dict(lhm.readings(OLD_TREE)) == {
        "cpu.temp_c": 71.0, "host.cpu.util_pct": 33.0, "board.temp_c": 36.0,
        "fan.system_fan_1.rpm": 750.0}


@pytest.mark.parametrize("text,expected", [
    ("61.5 °C", (61.5, "°c")), ("61,5 °C", (61.5, "°c")), ("980 RPM", (980.0, "rpm")),
    ("212 °F", (100.0, "°c")), ("", None), ("n/a", None), (None, None)])
def test_values(text, expected):
    assert lhm.value_of(text) == expected


def test_a_missing_libre_hardware_monitor_is_named():
    with pytest.raises(lhm.LhmError, match="LibreHardwareMonitor did not answer"):
        lhm.fetch("http://127.0.0.1:9/data.json", timeout=1)


# ── UPS and games ─────────────────────────────────────────────────

def test_ups_state():
    assert power.from_status(1, 128, 255, 0xFFFFFFFF) is None  # no battery: no UPS
    on_mains = power.from_status(1, 1, 100, 0xFFFFFFFF)
    assert on_mains == power.UpsState(False, 100.0, None)
    on_battery = power.from_status(0, 8, 64, 750)
    assert power.readings(on_battery) == [("ups.on_battery", 1.0), ("ups.charge_pct", 64.0),
                                          ("ups.runtime_min", 12.5)]
    assert power.readings(None) == [] and power.read() is None  # not Windows
    # Windows doesn't know the power source: never reported as mains
    unknown = power.from_status(255, 8, 64, 750)
    assert unknown.on_battery is None
    assert power.readings(unknown) == [("ups.charge_pct", 64.0), ("ups.runtime_min", 12.5)]
    # BatteryFlag unknown (255) isn't "no battery": an outage is still reported
    outage = power.from_status(0, 255, 255, 0xFFFFFFFF)
    assert power.readings(outage) == [("ups.on_battery", 1.0)]
    assert power.from_status(1, 128 | 8, 255, 0xFFFFFFFF) is None  # the no-battery bit


def test_games():
    running = presence.parse_tasklist('"System Idle Process","0","Services","0","8 K"\r\n'
                                      '"Game.exe","4242","Console","1","2,000,000 K"\r\n')
    assert "game.exe" in running
    assert presence.game_running(("other.exe", "game.exe"), running) == "game.exe"
    assert presence.game_running(("other.exe",), running) is None


def test_a_tasklist_that_writes_utf16_still_shows_the_game(monkeypatch):
    import subprocess
    listing = '"Game.exe","4242","Console","1","2,000,000 K"\r\n'.encode("utf-16")
    monkeypatch.setattr(presence.sys, "platform", "win32")
    monkeypatch.setattr(presence.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
        a, 0, stdout=listing, stderr=b""))
    assert presence.running_programs() == {"game.exe"}


# ── The allowlist ─────────────────────────────────────────────────

@pytest.mark.parametrize("action,value,reason", [
    ("shutdown", None, r"turned off in this agent's settings \(allow_shutdown\)"),
    ("reboot", None, r"turned off in this agent's settings \(allow_reboot\)"),
    ("powercfg /h off", None, "not an allowed action"),
    ("power_plan", "ultimate", "power_plan must be one of"),
    ("power_plan", BALANCED, "power_plan must be one of"),  # a GUID is not a name in the list
    ("display_timeout", 9999, "display_timeout"),
    ("display_timeout", True, "display_timeout"),
    ("display_timeout", "10", "display_timeout"),
    ("fan_config", "C:/evil.json", "fan_config must be one of"),
    ("rgb_profile", "Rainbow", "rgb_profile must be one of"),
    ("ups_status", "now", "takes no value"),
    (None, None, "not an allowed action"),
])
def test_anything_off_the_list_is_refused(cfg, action, value, reason):
    with pytest.raises(actions.Refused, match=reason):
        actions.check(cfg, action, value)


def test_plans_come_from_the_settings_not_from_apex(cfg):
    assert actions.check(cfg, "power_plan", "high_performance").argv == (
        "powercfg", "/setactive", HIGH)
    display = actions.check(cfg, "display_timeout", 0)
    assert display.argv == ("powercfg", "/change", "monitor-timeout-ac", "0")
    # On the UPS's battery too
    assert display.then == (("powercfg", "/change", "monitor-timeout-dc", "0"),)
    assert actions.check(cfg, "fan_config", "quiet").argv[:2] == (
        r"C:\FanControl\FanControl.exe", "-c")
    assert actions.choices(cfg)["power_plan"] == ["balanced", "high_performance"]


class Commands:
    def __init__(self, active=HIGH, code=0):
        self.ran, self.active, self.code, self.fail_on = [], active, code, None
        self.stall_on = None  # a command with this argument never finishes

    def __call__(self, argv, timeout=20):
        self.ran.append(argv)
        if self.stall_on and self.stall_on in argv:
            raise actions.TimedOut(f"{argv[0]} did not finish in {timeout} seconds")
        if self.fail_on and self.fail_on in argv:
            return 1, "denied"
        if argv[1] == "/getactivescheme":
            return 0, f"Power Scheme GUID: {self.active}  (High performance)"
        return self.code, "done"


def test_a_power_plan_is_switched_and_checked(cfg):
    commands = Commands()
    runner = actions.Runner(cfg, command=commands)
    assert runner.run(actions.check(cfg, "power_plan", "high_performance")) == {"done": True}
    assert commands.ran == [("powercfg", "/setactive", HIGH), ("powercfg", "/getactivescheme")]
    with pytest.raises(actions.Failed, match="did not switch"):
        actions.Runner(cfg, command=Commands(active=BALANCED)).run(
            actions.check(cfg, "power_plan", "high_performance"))
    with pytest.raises(actions.Failed, match="ended with 1"):
        actions.Runner(cfg, command=Commands(code=1)).run(actions.check(cfg, "display_timeout", 5))
    commands = Commands()
    actions.Runner(cfg, command=commands).run(actions.check(cfg, "display_timeout", 15))
    assert commands.ran == [("powercfg", "/change", "monitor-timeout-ac", "15"),
                            ("powercfg", "/change", "monitor-timeout-dc", "15")]


def test_fan_control_and_openrgb(cfg, tmp_path):
    started, loaded = [], []
    runner = actions.Runner(cfg, start=lambda argv: started.append(argv) or (0, ""),
                            openrgb=loaded.append, ups=lambda: power.UpsState(False, 100.0, 30.0),
                            running=lambda: {"fancontrol.exe", "explorer.exe"})
    assert runner.run(actions.check(cfg, "fan_config", "quiet")) == {"done": True}
    assert runner.run(actions.check(cfg, "rgb_profile", "Off")) == {"done": True}
    assert loaded == ["Off"] and started[0][-1].endswith("Quiet.json")
    assert runner.run(actions.check(cfg, "ups_status", None))["ups"]["on_battery"] is False
    (tmp_path / "Quiet.json").unlink()
    with pytest.raises(actions.Failed, match="is not there"):
        runner.run(actions.check(cfg, "fan_config", "quiet"))


def test_shutdown_and_reboot_are_off_unless_the_settings_turn_them_on(tmp_path):
    off = config.parse(settings(tmp_path), KEY)
    assert (off.allow_shutdown, off.allow_reboot, off.shutdown_delay_seconds) == (False, False, 60)
    assert "shutdown" not in actions.choices(off) and "reboot" not in actions.choices(off)
    on = config.parse(settings(tmp_path, allow_shutdown=True, shutdown_delay_seconds=120), KEY)
    assert actions.choices(on)["shutdown"] is None and "reboot" not in actions.choices(on)
    plan = actions.check(on, "shutdown", None)
    assert plan.argv[0].lower().endswith(r"system32\shutdown.exe") or plan.argv[0].endswith(
        "System32/shutdown.exe")
    assert plan.argv[1:] == ("/s", "/t", "120", "/c", actions.REQUEST_COMMENT, "/f", "/d",
                             "p:0:0")
    # The comments hold nothing shutdown.exe could take for a switch (/a would abort), and the
    # UPS's own shutdown keeps its own
    for comment in (actions.REQUEST_COMMENT, actions.SHUTDOWN_COMMENT):
        assert "/" not in comment and "-" not in comment
    assert actions.REQUEST_COMMENT != actions.SHUTDOWN_COMMENT
    with pytest.raises(actions.Refused, match="allow_reboot"):
        actions.check(on, "reboot", None)
    with pytest.raises(actions.Refused, match="takes no value"):
        actions.check(on, "shutdown", 0)
    both = config.parse(settings(tmp_path, allow_shutdown=True, allow_reboot=True), KEY)
    assert actions.check(both, "reboot", None).argv[1:4] == ("/r", "/t", "60")


def test_shutdown_exe_is_windows_own_never_whatever_path_finds(monkeypatch, tmp_path):
    # Another shutdown.exe first on PATH is never the one run
    fake = tmp_path / "shutdown.exe"
    fake.write_text("not Windows' own")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("SystemRoot", r"D:\Win")
    expected = os.path.join(r"D:\Win", "System32", "shutdown.exe")
    assert actions.shutdown_exe() == expected
    cfg = config.parse(settings(tmp_path, allow_shutdown=True), KEY)
    plan = actions.check(cfg, "shutdown", None)
    assert plan.argv[0] == expected and str(tmp_path) not in plan.argv[0]


@pytest.mark.parametrize("change,message", [
    ({"allow_shutdown": "yes"}, "allow_shutdown must be true or false"),
    ({"allow_reboot": 1}, "allow_reboot must be true or false"),
    ({"shutdown_delay_seconds": 5}, "shutdown_delay_seconds must be a whole number from 60"),
    ({"shutdown_delay_seconds": 30}, "shutdown_delay_seconds must be a whole number from 60"),
    ({"shutdown_delay_seconds": 601}, "shutdown_delay_seconds"),
])
def test_bad_shutdown_settings_are_refused(tmp_path, change, message):
    with pytest.raises(config.ConfigError, match=message):
        config.parse({**settings(tmp_path), **change}, KEY)


def test_a_shutdown_is_scheduled_and_answered_before_the_pc_goes_down(tmp_path):
    cfg = config.parse(settings(tmp_path, allow_shutdown=True, allow_reboot=True), KEY)
    commands = Commands()
    runner = actions.Runner(cfg, command=commands)
    assert runner.run(actions.check(cfg, "reboot", None)) == {"done": True, "in_seconds": 60}
    assert commands.ran[0][1:3] == ("/r", "/t")
    # Another one already scheduled is not this one's failure, and this one wasn't added
    with pytest.raises(actions.NotAdded, match="wasn't added"):
        actions.Runner(cfg, command=Commands(code=actions.ALREADY_SCHEDULED)).run(
            actions.check(cfg, "shutdown", None))
    with pytest.raises(actions.Failed, match="shutdown.exe ended with 5"):
        actions.Runner(cfg, command=Commands(code=5)).run(actions.check(cfg, "shutdown", None))


def test_a_shutdown_exe_that_never_answers_is_unsure_not_failed(tmp_path):
    cfg = config.parse(settings(tmp_path, allow_shutdown=True), KEY)

    def stalls(argv, timeout=20):
        raise actions.TimedOut("shutdown.exe did not finish in 20 seconds")
    with pytest.raises(actions.Unsure, match="may or may not be scheduled"):
        actions.Runner(cfg, command=stalls).run(actions.check(cfg, "shutdown", None))
    # Anything else that times out stays a plain failure
    with pytest.raises(actions.Failed):
        actions.Runner(cfg, command=stalls).run(actions.check(cfg, "display_timeout", 5))


def test_a_real_shutdown_exe_timeout_reaches_the_runner_as_unsure(tmp_path, monkeypatch):
    import subprocess
    cfg = config.parse(settings(tmp_path, allow_shutdown=True, allow_reboot=True), KEY)

    def stalls(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))
    monkeypatch.setattr(actions.subprocess, "run", stalls)
    for action in ("shutdown", "reboot"):
        with pytest.raises(actions.Unsure, match="did not finish in 20 seconds"):
            actions.Runner(cfg).run(actions.check(cfg, action, None))
    # Through run_command itself, a timeout is still a Failed for every other action
    with pytest.raises(actions.TimedOut):
        actions.run_command(("powercfg", "/list"))


def test_a_shutdown_windows_already_had_answers_not_added_and_is_never_run_again(power_served):
    send, log, commands = power_served
    commands.code = actions.ALREADY_SCHEDULED
    body = {"action": "reboot", "request": "A-6"}
    status, answer = send("POST", "/actions", body)
    assert status == 409 and answer["not_added"] is True and "wasn't added" in answer["refused"]
    assert log[-1]["outcome"] == "not_added"
    # A repeat gets the same answer, never a second shutdown.exe that could then add it
    commands.code = 0
    status, again = send("POST", "/actions", body)
    assert status == 409 and again["not_added"] is True and again["repeated"] is True
    assert len(commands.ran) == 1


def test_an_unsure_shutdown_answers_500_and_is_never_run_again(power_served):
    send, log, commands = power_served
    commands.stall_on = "/s"
    body = {"action": "shutdown", "request": "A-5"}
    status, answer = send("POST", "/actions", body)
    assert status == 500 and "may or may not be scheduled" in answer["failed"]
    assert log[-1]["outcome"] == "unsure"
    # Kept as started: a repeat is refused (409, unknown to APEX), never a second shutdown.exe
    status, _ = send("POST", "/actions", body)
    assert status == 409 and len(commands.ran) == 1


def test_a_fan_config_switches_only_the_fan_control_already_running(cfg):
    started = []
    # Not running at the desktop: nothing is started (it would run unseen, in the service's session)
    runner = actions.Runner(cfg, start=lambda argv: started.append(argv) or (0, ""),
                            running=lambda: {"explorer.exe"})
    with pytest.raises(actions.Failed, match="isn't running"):
        runner.run(actions.check(cfg, "fan_config", "quiet"))
    assert started == []
    # A launch that stays up became a copy of its own: stopped, and the switch failed
    runner = actions.Runner(cfg, start=lambda argv: (None, "kept running, so it was stopped"),
                            running=lambda: {"fancontrol.exe"})
    with pytest.raises(actions.Failed, match="copy of its own") as failed:
        runner.run(actions.check(cfg, "fan_config", "quiet"))
    assert "start it again" not in str(failed.value)
    # Had that copy taken over from the desktop one, stopping it left none: Hunter is told
    seen = iter([{"fancontrol.exe"}, {"explorer.exe"}])
    runner = actions.Runner(cfg, start=lambda argv: (None, "kept running, so it was stopped"),
                            running=lambda: next(seen))
    with pytest.raises(actions.Failed, match="isn't running now, so start it again"):
        runner.run(actions.check(cfg, "fan_config", "quiet"))
    with pytest.raises(actions.Failed, match="ended with 3"):
        actions.Runner(cfg, start=lambda argv: (3, ""), running=lambda: {"fancontrol.exe"}).run(
            actions.check(cfg, "fan_config", "quiet"))
    # tasklist failed: not knowing isn't "not running", so the switch is tried
    assert actions.Runner(cfg, start=lambda argv: (0, ""), running=lambda: None).run(
        actions.check(cfg, "fan_config", "quiet")) == {"done": True}


def test_only_a_fan_control_at_a_desktop_counts():
    listing = ('"System Idle Process","0","Services","0","8 K"\r\n'
               '"FanControl.exe","4120","Services","0","90,112 K"\r\n'
               '"explorer.exe","5016","Console","1","120,004 K"\r\n')
    # The copy in session 0 (the service's own) is left out, and names are lower case
    assert actions.desktop_programs(listing) == {"explorer.exe"}
    assert actions.desktop_programs(listing.replace('","4120","Services","0"',
                                                    '","4120","Console","1"')) == {
        "fancontrol.exe", "explorer.exe"}


def test_a_hand_over_with_no_fan_control_left_is_no_switch(cfg):
    seen = iter([{"fancontrol.exe"}, {"explorer.exe"}])
    runner = actions.Runner(cfg, start=lambda argv: (0, ""), running=lambda: next(seen))
    with pytest.raises(actions.Failed, match="isn't running at your desktop any more"):
        runner.run(actions.check(cfg, "fan_config", "quiet"))


def test_a_launch_that_keeps_running_is_stopped():
    started = time.monotonic()
    code, note = actions.start_command((sys.executable, "-c", "import time; time.sleep(30)"),
                                       wait=0.5)
    assert code is None and "stopped" in note and time.monotonic() - started < 10
    assert actions.start_command((sys.executable, "-c", "pass"), wait=10) == (0, "")


def test_a_launch_that_cannot_be_stopped_says_so(monkeypatch):
    import subprocess

    class Stuck:
        def __init__(self, *a, **kw):
            self.killed = False

        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired("FanControl.exe", timeout)

        def kill(self):
            self.killed = True
    monkeypatch.setattr(actions.subprocess, "Popen", Stuck)
    code, note = actions.start_command(("FanControl.exe", "-c", "x.json"), wait=0)
    assert code is None and "couldn't be stopped" in note and "Task Manager" in note


def test_a_command_that_is_not_there_fails_cleanly():
    with pytest.raises(actions.Failed, match="was not found"):
        actions.run_command(("no-such-program-morpheus",))


class FakeOpenRgb:
    """OpenRGB's SDK server, as far as the agent uses it."""

    def __init__(self, profiles=("Normal", "Off"), version=4, stop_after_load=False):
        self.profiles, self.version, self.loaded, self.names = profiles, version, [], []
        self.stop_after_load = stop_after_load
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen()
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self.serve, daemon=True).start()

    def reply(self, conn, kind, data):
        conn.sendall(b"ORGB" + struct.pack("<III", 0, kind, len(data)) + data)

    def serve(self):
        conn, _ = self.sock.accept()
        with conn:
            while True:
                try:
                    head = actions._read(conn, 16)
                except actions.Failed:
                    return
                _, kind, size = struct.unpack("<III", head[4:])
                data = actions._read(conn, size) if size else b""
                if kind == actions.SET_CLIENT_NAME:
                    self.names.append(data)
                elif kind == actions.REQUEST_PROTOCOL_VERSION:
                    self.reply(conn, kind, struct.pack("<I", self.version))
                elif kind == actions.REQUEST_PROFILE_LIST:
                    body = struct.pack("<H", len(self.profiles)) + b"".join(
                        struct.pack("<H", len(p) + 1) + p.encode() + b"\x00" for p in self.profiles)
                    # As OpenRGB's ProfileManager::GetProfileListDescription lays it out: a
                    # uint32 data_size (counting itself), then the uint16 count and the names
                    self.reply(conn, kind, struct.pack("<I", 4 + len(body)) + body)
                elif kind == actions.REQUEST_LOAD_PROFILE:
                    self.loaded.append(data.rstrip(b"\x00").decode())
                    if self.stop_after_load:  # an OpenRGB that went away mid-load
                        return


def test_a_slow_round_does_not_push_the_next_one_later(monkeypatch):
    import windows.morpheus_agent.agent as agent_module
    clock, waits = [0.0], []

    class Stopping:
        def is_set(self):
            return len(waits) >= 3

        def wait(self, seconds):
            waits.append(seconds)
            clock[0] += seconds

    def slow_round():  # a tasklist and a call at their time limits
        clock[0] += presence.TASKLIST_SECONDS + apex.DEADLINE

    monkeypatch.setattr(agent_module.time, "monotonic", lambda: clock[0])
    holder = type("Holder", (), {"stopping": Stopping()})()
    Agent._repeat(holder, slow_round, presence.EVERY_SECONDS, "presence")
    # Each round starts EVERY_SECONDS after the one before, however long it took
    assert waits == [max(0.0, presence.EVERY_SECONDS - presence.TASKLIST_SECONDS - apex.DEADLINE)] * 3


def test_an_openrgb_profile_is_loaded_over_its_sdk_server():
    fake = FakeOpenRgb()
    actions.load_openrgb_profile("127.0.0.1", fake.port, "Off")
    # Done only once OpenRGB answered the request after the load: it has been carried out
    assert fake.loaded == ["Off"] and fake.names == [b"APEX Morpheus\x00"]


def test_an_openrgb_that_never_finishes_the_load_is_not_done():
    with pytest.raises(actions.Failed):
        actions.load_openrgb_profile("127.0.0.1", FakeOpenRgb(stop_after_load=True).port, "Off",
                                     timeout=1)


def test_a_profile_openrgb_lacks_or_an_old_openrgb_fails():
    with pytest.raises(actions.Failed, match="no profile named"):
        actions.load_openrgb_profile("127.0.0.1", FakeOpenRgb(profiles=("Normal",)).port, "Off")
    with pytest.raises(actions.Failed, match="too old"):
        actions.load_openrgb_profile("127.0.0.1", FakeOpenRgb(version=1).port, "Off")
    with pytest.raises(actions.Failed, match="did not answer"):
        actions.load_openrgb_profile("127.0.0.1", 9, "Off", timeout=1)


# ── The server ────────────────────────────────────────────────────

class Recorder(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        self.lines.append(json.loads(record.getMessage()))


@pytest.fixture
def served(cfg):
    yield from serve(cfg)


@pytest.fixture
def power_served(tmp_path):
    """The same, with shutdown and reboot turned on in the settings."""
    yield from serve(config.parse(settings(tmp_path, allow_shutdown=True, allow_reboot=True), KEY))


def serve(cfg):
    """The agent's server on a free port, with stand-ins for the commands. Yields a function
    that sends a request and returns (status, body), and the actions log."""
    commands = Commands()
    runner = actions.Runner(cfg, command=commands, openrgb=lambda name: None)
    server = make_server(replace(cfg, listen_port=0), runner)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log = Recorder()
    audit = logging.getLogger("morpheus.actions")
    audit.addHandler(log)
    audit.setLevel(logging.INFO)

    def send(method, path, body=None, key=KEY, raw=None):
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method,
                                     headers={"X-Morpheus-Key": key} if key else {})
        try:
            with urllib.request.urlopen(req, timeout=5) as res:
                return res.status, json.loads(res.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    yield send, log.lines, commands
    audit.removeHandler(log)
    server.shutdown()
    server.server_close()


def test_a_client_that_connects_and_stalls_is_cut_off(cfg, monkeypatch):
    import time
    from windows.morpheus_agent import server as server_module
    monkeypatch.setattr(server_module, "READ_SECONDS", 0.3)
    server = make_server(replace(cfg, listen_port=0), actions.Runner(cfg, command=Commands()))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with socket.create_connection(("127.0.0.1", server.server_address[1]), timeout=5) as sock:
            sock.sendall(b"GET /health HTTP/1.1\r\n")  # and never the rest
            started = time.monotonic()
            assert sock.recv(1024) == b""  # the agent hung up
            assert time.monotonic() - started < 3
    finally:
        server.shutdown()
        server.server_close()


def test_health_lists_what_apex_may_ask_for(served):
    send, _, _ = served
    status, body = send("GET", "/health")
    assert status == 200 and body["ok"] is True
    assert set(body["actions"]) == set(actions.ALLOWED)
    assert body["choices"]["rgb_profile"] == ["Normal", "Off"]
    # When Windows booted (None off Windows): APEX's sign that Windows itself came back after
    # a UPS shutdown
    assert "booted_at" in body and body["booted_at"] == power.booted_at()


def test_windows_boot_time_is_now_less_the_uptime():
    now = datetime(2026, 12, 23, 2, 0, 0, 500000, tzinfo=timezone.utc)
    assert power.booted_at(uptime_ms=90 * 60 * 1000, now=now) == "2026-12-23T00:30:00+00:00"


@pytest.mark.parametrize("key", [None, "wrong", KEY[:-1]])
def test_no_key_no_entry_and_it_is_logged(served, key):
    send, log, commands = served
    status, _ = send("POST", "/actions", {"action": "power_plan", "value": "balanced"}, key=key)
    assert status == 401 and commands.ran == []
    assert log[-1]["outcome"] == "refused" and log[-1]["reason"] == "no key or a wrong key"
    assert KEY not in json.dumps(log)


def test_an_allowed_action_is_done_and_logged(served):
    send, log, commands = served
    status, body = send("POST", "/actions", {"action": "power_plan", "value": "high_performance",
                                             "request": "A-12"})
    assert status == 200 and body == {"action": "power_plan", "value": "high_performance",
                                      "done": True}
    assert commands.ran[0] == ("powercfg", "/setactive", HIGH)
    assert log[-1] == {"client": "127.0.0.1", "outcome": "done", "action": "power_plan",
                       "value": "high_performance", "request": "A-12", "reason": ""}


@pytest.mark.parametrize("body,status", [
    ({"action": "shutdown"}, 422),
    ({"action": "power_plan", "value": "turbo"}, 422),
    ({"action": "power_plan", "value": "balanced", "command": "format c:"}, 400),
    (["power_plan"], 400),
])
def test_anything_else_is_refused_and_logged(served, body, status):
    send, log, commands = served
    got, answer = send("POST", "/actions", body)
    assert got == status and "refused" in answer and commands.ran == []
    assert log[-1]["outcome"] == "refused"


def test_health_lists_shutdown_only_once_turned_on(served, power_served):
    assert "shutdown" not in served[0]("GET", "/health")[1]["choices"]
    choices = power_served[0]("GET", "/health")[1]["choices"]
    assert choices["shutdown"] is None and choices["reboot"] is None


@pytest.mark.parametrize("request_key", [None, "", "B-3", "A-0", "A-1; x", 7])
def test_a_shutdown_without_its_approval_is_refused(power_served, request_key):
    send, log, commands = power_served
    body = {"action": "shutdown"} if request_key is None else {"action": "shutdown",
                                                               "request": request_key}
    status, answer = send("POST", "/actions", body)
    assert status == 422 and "APEX approval" in answer["refused"] and commands.ran == []
    assert log[-1]["outcome"] == "refused"


def test_a_shutdown_runs_once_for_its_approval(power_served):
    send, log, commands = power_served
    body = {"action": "reboot", "request": "A-41"}
    status, answer = send("POST", "/actions", body)
    assert status == 200 and answer == {"action": "reboot", "value": None, "done": True,
                                        "in_seconds": 60}
    assert len(commands.ran) == 1 and commands.ran[0][1] == "/r"
    # Asked again for the same approval (APEX missed the answer, or the PC came back up): the
    # answer again, never a second restart
    status, again = send("POST", "/actions", body)
    assert status == 200 and again["repeated"] is True and len(commands.ran) == 1
    assert log[-1]["reason"] == "already done: not run again"


def test_a_shutdown_the_settings_turn_off_is_refused_with_its_approval(served):
    send, _, commands = served
    status, answer = send("POST", "/actions", {"action": "shutdown", "request": "A-3"})
    assert status == 422 and "allow_shutdown" in answer["refused"] and commands.ran == []


def test_one_approval_is_done_once(served):
    send, log, commands = served
    body = {"action": "power_plan", "value": "high_performance", "request": "A-7"}
    assert send("POST", "/actions", body)[0] == 200
    status, again = send("POST", "/actions", body)
    assert status == 200 and again["repeated"] is True and again["done"] is True
    assert commands.ran.count(("powercfg", "/setactive", HIGH)) == 1
    assert log[-1]["reason"] == "already done: not run again"
    # Another approval for the same change runs
    assert send("POST", "/actions", {**body, "request": "A-8"})[0] == 200
    assert commands.ran.count(("powercfg", "/setactive", HIGH)) == 2


def test_a_restart_remembers_what_was_done_and_what_was_cut_off(cfg, tmp_path):
    from windows.morpheus_agent.server import KEEP_SECONDS, Done
    path = tmp_path / "done.json"
    body = {"action": "power_plan", "value": "high_performance", "request": "A-9"}
    key = json.dumps([body["request"], body["action"], body["value"]])

    def post(done, body):
        commands = Commands()
        server = make_server(replace(cfg, listen_port=0), actions.Runner(cfg, command=commands),
                             done=done)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        req = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}/actions",
                                     data=json.dumps(body).encode(), method="POST",
                                     headers={"X-Morpheus-Key": KEY})
        try:
            with urllib.request.urlopen(req, timeout=5) as res:
                status, answer = res.status, json.loads(res.read())
        except urllib.error.HTTPError as e:
            status, answer = e.code, json.loads(e.read())
        server.shutdown()
        server.server_close()
        return status, answer, commands.ran

    status, _, ran = post(Done(path), body)
    assert status == 200 and len(ran) == 2
    # After a restart: the answer again, nothing run
    status, answer, ran = post(Done(path), body)
    assert status == 200 and answer["repeated"] is True and ran == []
    # Cut off mid-way by a restart: never run a second time
    other = {**body, "request": "A-10"}
    cut = Done(path)
    cut.put(json.dumps([other["request"], other["action"], other["value"]]), "started")
    status, answer, ran = post(Done(path), other)
    assert status == 409 and "not run again" in answer["refused"] and ran == []
    # An hour on, it is forgotten
    later = Done(path, clock=lambda: __import__("time").time() + KEEP_SECONDS + 1)
    assert later.get(key) is None



def test_without_a_usable_done_json_no_action_runs(cfg, tmp_path):
    """If the agent can't remember what it ran, it runs nothing: APEX tries again later (503)."""
    from windows.morpheus_agent.server import Done
    body = {"action": "power_plan", "value": "balanced", "request": "A-11"}

    def post(done, body=body):
        commands = Commands(active=BALANCED)
        server = make_server(replace(cfg, listen_port=0), actions.Runner(cfg, command=commands),
                             done=done)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        req = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}/actions",
                                     data=json.dumps(body).encode(), method="POST",
                                     headers={"X-Morpheus-Key": KEY})
        try:
            with urllib.request.urlopen(req, timeout=5) as res:
                status = res.status
        except urllib.error.HTTPError as e:
            status = e.code
        server.shutdown()
        server.server_close()
        return status, commands.ran

    broken = tmp_path / "broken" / "done.json"
    broken.parent.mkdir()
    broken.write_text("{broken")
    assert post(Done(broken)) == (503, [])
    # Not even without an approval key, which would skip the record itself
    assert post(Done(broken), {"action": "power_plan", "value": "balanced"}) == (503, [])
    # A UPS read changes nothing, so it still answers
    assert post(Done(broken), {"action": "ups_status", "request": "A-12"})[0] == 200
    # A file that can't be written: the "started" record can't be saved, so nothing runs
    stuck = tmp_path / "stuck"
    stuck.mkdir()
    (stuck / "done.tmp").mkdir()  # the temporary file's name is taken by a folder
    assert post(Done(stuck / "done.json")) == (503, [])
    assert post(Done(tmp_path / "fine" / "done.json"))[0] == 200


def test_settings_need_a_log_folder(tmp_path):
    raw = settings(tmp_path)
    del raw["log_dir"]
    with pytest.raises(config.ConfigError, match="log_dir is missing"):
        config.parse(raw, KEY)


def test_windows_tool_output_is_read_whatever_its_encoding():
    line = f"Power Scheme GUID: {HIGH}  (High performance)"
    for raw in (line.encode("utf-16"), line.encode("utf-16-le"), line.encode("utf-8"),
                line.encode("cp437")):
        assert HIGH in actions.decode_output(raw)
    assert actions.decode_output(b"") == ""


def test_a_failed_action_says_so(served):
    send, log, commands = served
    commands.code = 2
    status, body = send("POST", "/actions", {"action": "display_timeout", "value": 10})
    assert status == 502 and "ended with 2" in body["failed"]
    assert log[-1]["outcome"] == "failed"


def test_a_failed_approval_is_not_run_again(served):
    """It may have changed something before failing (the AC timeout, then not the DC one): a
    repeat after a lost answer gets the failure again, and nothing runs."""
    send, log, commands = served
    commands.fail_on = "monitor-timeout-dc"  # the AC timeout is set, then the DC one fails
    body = {"action": "display_timeout", "value": 10, "request": "A-21"}
    status, _ = send("POST", "/actions", body)
    status2, again = send("POST", "/actions", body)
    assert (status, status2) == (502, 502) and again["repeated"] is True
    assert "denied" in again["failed"]
    assert commands.ran == [("powercfg", "/change", "monitor-timeout-ac", "10"),
                            ("powercfg", "/change", "monitor-timeout-dc", "10")]
    assert log[-1]["reason"] == "already failed: not run again"


def test_oversized_bodies_other_paths_and_methods_are_refused(served):
    send, log, _ = served
    assert send("POST", "/actions", raw=b"x" * 5000)[0] == 413
    assert send("POST", "/actions", raw=b"{not json")[0] == 400
    assert send("GET", "/actions")[0] == 404
    assert send("DELETE", "/health")[0] == 405
    assert all(line["outcome"] == "refused" for line in log)


def test_only_allowed_addresses_get_in():
    assert allowed_client("127.0.0.1", ("127.0.0.1", "::1"))
    assert allowed_client("::ffff:127.0.0.1", ("127.0.0.1",))
    assert allowed_client("172.24.10.3", ("172.16.0.0/12",))
    assert not allowed_client("192.168.1.20", ("127.0.0.1", "::1"))
    assert not allowed_client("not an ip", ("127.0.0.1",))


def test_a_caller_from_another_address_is_refused(cfg):
    server = make_server(replace(cfg, listen_port=0, allowed_clients=("10.0.0.0/8",)),
                         actions.Runner(cfg, command=Commands()))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    req = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}/health",
                                 headers={"X-Morpheus-Key": KEY})
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req, timeout=5)
    assert e.value.code == 403
    server.shutdown()
    server.server_close()


# ── Talking to APEX, and the rounds ───────────────────────────────

class Opener:
    def __init__(self, fail=None):
        self.sent, self.fail = [], fail

    def __call__(self, request, timeout):
        self.sent.append((request.get_method(), request.full_url, dict(request.header_items()),
                          json.loads(request.data)))
        if self.fail:
            raise self.fail
        return io.BytesIO(b'{"stored": 3}')


def test_readings_and_the_gpu_hold_go_to_apex_with_the_agent_s_key():
    opener = Opener()
    client = apex.Apex("http://127.0.0.1:8001/", KEY, opener=opener)
    assert client.send_readings([("cpu.temp_c", 60.0)]) == 3
    client.hold_gpu("game.exe", 3)
    (m1, url1, headers, body1), (m2, url2, _, body2) = opener.sent
    assert (m1, url1) == ("POST", "http://127.0.0.1:8001/api/machine/readings")
    assert headers["X-bot-auth"] == KEY and "taken_at" not in body1
    assert body1 == {"source": "windows", "readings": [{"sensor": "cpu.temp_c", "value": 60.0}]}
    assert (m2, url2) == ("PUT", "http://127.0.0.1:8001/api/gpu/holds/morpheus")
    assert body2 == {"level": "gaming", "minutes": 3, "reason": "game.exe is running"}
    assert KEY not in repr(client)


def test_apex_s_refusal_is_reported_with_its_reason():
    error = urllib.error.HTTPError("http://x", 403, "Forbidden", {},
                                   io.BytesIO(b'{"detail": "Only the Windows agent sends readings"}'))
    with pytest.raises(apex.ApexError, match="403.*Only the Windows agent"):
        apex.Apex("http://x", KEY, opener=Opener(fail=error)).send_readings([("cpu.temp_c", 1.0)])
    with pytest.raises(apex.ApexError, match="did not answer"):
        apex.Apex("http://x", KEY, opener=Opener(fail=OSError())).send_readings([("a", 1.0)])


class FakeApex:
    def __init__(self, fail=False):
        self.readings, self.holds, self.fail = [], [], fail

    def send_readings(self, readings):
        if self.fail:
            raise apex.ApexError("APEX did not answer")
        self.readings.append(readings)
        return len(readings)

    def hold_gpu(self, game, minutes):
        self.holds.append((game, minutes))


def test_a_round_sends_readings_and_holds_the_gpu_while_a_game_runs(cfg):
    fake = FakeApex()
    agent = Agent(cfg, apex=fake, read_tree=lambda: OLD_TREE,
                  read_ups=lambda: power.UpsState(False, 100.0, 40.0),
                  running=lambda: {"game.exe", "explorer.exe"})
    agent.round()
    assert ("ups.charge_pct", 100.0) in fake.readings[0] and ("cpu.temp_c", 71.0) in fake.readings[0]
    assert fake.holds == [("game.exe", 3)]
    agent.running = lambda: {"explorer.exe"}
    agent.round()
    assert len(fake.holds) == 1


def test_a_hold_apex_refused_is_not_said_to_run_on(cfg, caplog):
    fake = FakeApex()

    def refused(game, minutes):
        raise apex.ApexError("APEX did not answer")
    fake.hold_gpu = refused
    answers = iter([{"game.exe"}, None])
    agent = Agent(cfg, apex=fake, read_tree=lambda: OLD_TREE, read_ups=lambda: None,
                  running=lambda: next(answers))
    with caplog.at_level(logging.WARNING):
        agent.presence_round()
        agent.presence_round()
    assert "tasklist did not answer, so games can't be seen" in caplog.text
    assert "last renewal" not in caplog.text


def test_while_tasklist_fails_the_hold_runs_on_from_its_last_renewal_only(cfg, caplog):
    """Not renewed while nobody knows (so it never outlasts that renewal's HOLD_MINUTES), not
    dropped either (a short outage changes nothing); renewed again once tasklist answers."""
    fake = FakeApex()
    answers = iter([{"game.exe"}, None, None, None, {"game.exe"}, set()])
    agent = Agent(cfg, apex=fake, read_tree=lambda: OLD_TREE, read_ups=lambda: None,
                  running=lambda: next(answers))
    with caplog.at_level(logging.WARNING):
        for _ in range(6):
            agent.presence_round()
    assert fake.holds == [("game.exe", 3)] * 2
    assert "runs on from its last renewal" in caplog.text
    # With no game seen before, the failure is still logged
    caplog.clear()
    agent = Agent(cfg, apex=FakeApex(), read_tree=lambda: OLD_TREE, read_ups=lambda: None,
                  running=lambda: None)
    with caplog.at_level(logging.WARNING):
        agent.presence_round()
    assert "tasklist did not answer, so games can't be seen" in caplog.text
    assert "last renewal" not in caplog.text


def test_the_hold_is_renewed_on_its_own_timer(cfg, monkeypatch):
    """However long the readings take, or however far apart they are, the hold goes on."""
    fake = FakeApex()
    monkeypatch.setattr(presence, "EVERY_SECONDS", 0.02)
    agent = Agent(replace(cfg, readings_every_seconds=600), apex=fake, read_tree=lambda: OLD_TREE,
                  read_ups=lambda: None, running=lambda: {"game.exe"})
    runner = threading.Thread(target=agent.loop, daemon=True)
    runner.start()
    for _ in range(200):
        if len(fake.holds) >= 5:
            break
        threading.Event().wait(0.01)
    agent.stop()
    runner.join(timeout=5)
    assert len(fake.readings) == 1 and len(fake.holds) >= 5


def test_one_failed_renewal_never_lets_the_hold_run_out(cfg, monkeypatch):
    """The real presence loop on a fake clock, every step at its slowest: tasklist takes its
    full TASKLIST_SECONDS, every call to APEX its full CALL_SECONDS, and one renewal fails."""
    clock = {"now": 0.0}
    renewed = []

    class SlowApex(FakeApex):
        def hold_gpu(self, game, minutes):
            clock["now"] += presence.CALL_SECONDS
            if len(self.holds) == 2 and not getattr(self, "failed", False):
                self.failed = True
                raise apex.ApexError("APEX did not answer in time")
            self.holds.append((game, minutes))
            renewed.append(clock["now"])

    def slow_tasklist():
        clock["now"] += presence.TASKLIST_SECONDS
        return {"game.exe"}

    class FakeWait:
        def __init__(self):
            self.rounds = 0

        def is_set(self):
            return self.rounds >= 8

        def wait(self, seconds):
            clock["now"] += seconds
            self.rounds += 1

    import windows.morpheus_agent.agent as agent_module
    monkeypatch.setattr(agent_module.time, "monotonic", lambda: clock["now"])
    agent = Agent(cfg, apex=SlowApex(), read_tree=lambda: OLD_TREE, read_ups=lambda: None,
                  running=slow_tasklist)
    agent.stopping = FakeWait()
    agent._repeat(agent.presence_round, presence.EVERY_SECONDS, "presence")
    assert agent.apex.failed and len(renewed) == 7
    gaps = [b - a for a, b in zip(renewed, renewed[1:])]
    # Each hold lasts HOLD_MINUTES from its renewal: the next one comes with half a minute spare
    assert max(gaps) <= presence.HOLD_MINUTES * 60 - 30
    # Rounds start EVERY_SECONDS apart however slow each is: one failure costs one round
    assert max(gaps) <= 2 * presence.EVERY_SECONDS


@pytest.mark.parametrize("closing", [b"", b"Connection: close\r\n"])
def test_an_answer_that_trickles_in_is_cut_off_at_the_deadline(monkeypatch, closing):
    """A socket timeout resets on every read: a server that sends a byte a little at a time
    would hold a call forever. The deadline ends the whole call, also when the answer says
    Connection: close (http.client then hands the socket to the answer)."""
    import time
    assert presence.CALL_SECONDS == apex.DEADLINE
    monkeypatch.setattr(apex, "DEADLINE", 0.5)
    stop = threading.Event()
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen()

    def trickle():
        conn, _ = sock.accept()
        conn.recv(65536)
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n" + closing + b"\r\n")
        while not stop.is_set():
            try:
                conn.sendall(b" ")
            except OSError:
                return
            time.sleep(0.05)
        conn.close()

    threading.Thread(target=trickle, daemon=True).start()
    client = apex.Apex(f"http://127.0.0.1:{sock.getsockname()[1]}", KEY)
    started = time.monotonic()
    with pytest.raises(apex.ApexError, match="did not answer"):
        client.hold_gpu("game.exe", 3)
    assert time.monotonic() - started < 3
    stop.set()
    sock.close()


def test_the_bounded_call_still_works_and_reports_refusals():
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            ok = self.headers["X-Bot-Auth"] == KEY and body["source"] == "windows"
            data = json.dumps({"stored": 1} if ok else {"detail": "no"}).encode()
            self.send_response(201 if ok else 403)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    assert apex.Apex(url, KEY).send_readings([("cpu.temp_c", 50.0)]) == 1
    with pytest.raises(apex.ApexError, match="403 to POST /api/machine/readings: no"):
        apex.Apex(url, "x" * 40).send_readings([("cpu.temp_c", 50.0)])
    server.shutdown()
    server.server_close()


def test_a_problem_is_logged_once_and_its_end_too(cfg, caplog):
    fake = FakeApex(fail=True)
    agent = Agent(cfg, apex=fake, read_tree=lambda: OLD_TREE, read_ups=lambda: None,
                  running=set)
    with caplog.at_level(logging.INFO, logger="morpheus"):
        agent.round()
        agent.round()
        fake.fail = False
        agent.round()
    messages = [r.getMessage() for r in caplog.records if r.name == "morpheus"]
    assert messages == ["APEX did not answer", "Working again (was: APEX did not answer)"]


def test_check_prints_what_it_would_send(tmp_path, capsys):
    (tmp_path / "key.txt").write_text(KEY)
    path = tmp_path / "morpheus.json"
    path.write_text(json.dumps(settings(tmp_path, lhm_url="http://127.0.0.1:9/data.json")))
    assert main(["check", "--config", str(path)]) == 1  # LibreHardwareMonitor isn't running here
    out = capsys.readouterr().out
    assert "Settings OK" in out and "LibreHardwareMonitor did not answer" in out
    assert KEY not in out
    path.write_text("{")
    assert main(["check", "--config", str(path)]) == 2
