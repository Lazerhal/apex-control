"""What the Windows agent reads from Fan Control's config files (windows/morpheus_agent/fan_control.py),
and GET /fans. The files here are made up, in the shape of real ones."""
import json
import os
import threading
import urllib.request
from dataclasses import replace

import pytest

from tests.test_morpheus_agent import KEY, NEW_TREE, FakeApex, cfg, settings  # noqa: F401 (cfg is a fixture)
from windows.morpheus_agent import config, fan_control, lhm
from windows.morpheus_agent.__main__ import main
from windows.morpheus_agent.actions import Runner
from windows.morpheus_agent.agent import Agent
from windows.morpheus_agent.server import make_server

CPU_SENSOR = {"Identifier": "/amdcpu/0/temperature/2", "IsHidden": False, "Name": "Core (Tctl/Tdie)",
              "NickName": "Core (Tctl/Tdie)"}
GPU_SENSOR = {"Identifier": "NVApiWrapper/0-AD103-A/sensor/0", "IsHidden": False, "Name": "GPU",
              "NickName": "GPU"}
WATER = {"Identifier": "CorsairLink/0123/TemperatureSensor/0", "Name": "Liquid Temp", "NickName": None}


def graph(name, sensor, *points, **extra):
    return {"CommandMode": 0, "IsHidden": False, "MaximumCommand": 100, "MaximumTemperature": 100.0,
            "MinimumTemperature": 20.0, "Name": name, "Points": [f"{t},{p}" for t, p in points],
            "SelectedHysteresis": 2.0, "SelectedResponseTime": 1, "SelectedTempSource": sensor, **extra}


def fan(name, curve, ident="CorsairLink/0123/FanController/1", **extra):
    return {"Calibration": [[0, 0], [100, 2000]], "Enable": True, "ForceApply": False, "Identifier": ident,
            "IsHidden": False, "ManualControl": False, "ManualControlValue": 50, "MinimumPercent": 0,
            "Name": "Fan 1", "NickName": name, "PairedFanSensor": None, "SelectedFanCurve": curve,
            "SelectedOffset": 0, "SelectedStart": 0, "SelectedStop": 0, **extra}


def saved(controls, curves=(), custom=(), **main):
    return {"__VERSION__": "286", "Main": {"Controls": controls, "FanCurves": list(curves),
                                           "CustomSensors": list(custom), "FanSensors": [],
                                           "Fahrenheit": False, **main}, "Sensors": {"SensorCount": 34}}


CPU_CURVE = graph("CPU", CPU_SENSOR, (70.5, 60), (40, 30), (80, 70))


class NEWER:
    """Ids in the form Fan Control 291 gives the fans of its Corsair plugin."""
    HUB = r"CorsairLink/CorsairLink/\\?\hid#vid_0000&pid_0001&mi_00#a&example&0&0000#{example}"


def newer(names, hub_name="Example Hub (0123456789ABCDEF)", **extra):
    """A config as version 291 saves it. names: what each of the hub's fans is called on its control
    card, by its number."""
    water = {"Identifier": f"{NEWER.HUB}/TemperatureSensor/0"}
    return {"__VERSION__": "291", "FanControl": {
        "Controls": [{"NickName": name, "Identifier": f"{NEWER.HUB}/SpeedController/{n}", "IsHidden": False,
                      "Enable": True, "SelectedFanCurve": {"Name": "Case" if n > 1 else "Water"}, "SelectedOffset": 0,
                      "PairedFanSensor": {"Identifier": f"{NEWER.HUB}/SpeedSensor/{n}", "Mode": 0},
                      "MinimumPercent": 0, "MaximumPercent": 100, "ManualControlValue": 50, "ManualControl": False,
                      "Calibration": None} for n, name in names.items()],
        "CustomSensors": [{"NickName": "Case sensor", "Identifier": "Mix/Case sensor", "IsHidden": False,
                           "SelectedMixFunction": 1, "SelectedSensors": [
                               {"Identifier": "NVApiWrapper/0-AD103-A/sensor/0"}]}],
        "FanCurves": [
            {"Name": "Water", "CommandMode": 0, "SelectedTempSource": water, "Points": ["30,30", "45,100"],
             "MaximumTemperature": 120, "MinimumTemperature": 20, "MaximumCommand": 100},
            {"Name": "Case", "CommandMode": 0, "SelectedTempSource": {"Identifier": "Mix/Case sensor"},
             "Points": ["40,30", "80,100"]},
            {"Name": "Always", "CommandMode": 0, "IsHidden": False, "Percent": 70}],
        "FanSensors": [{"Identifier": f"{NEWER.HUB}/SpeedSensor/{n}", "IsHidden": False,
                        "NickName": f"{hub_name} {n}: RX120"} for n in names], "TemperatureSensors": [], **extra},
        "Sensors": {}, "MainWindow": {"Fahrenheit": True}}


def test_a_file_of_version_291():
    raw = newer({1: "Radiator", 2: "Back", 3: "Example Hub (0123456789ABCDEF) 3: RX120"})
    raw["FanControl"]["Controls"][0]["SelectedFanCurve"] = {"Name": "Always"}
    got = fan_control.parse(raw, {f"{NEWER.HUB}/SpeedSensor/2".lower(): "fan.back.rpm"})
    # A device's serial number stays on the PC
    assert [c["name"] for c in got["controls"]] == ["Radiator", "Back", "Example Hub 3: RX120"]
    assert [c["rpm_sensor"] for c in got["controls"]] == [None, "fan.back.rpm", None]
    assert {c["name"]: (c["kind"], c["points"]) for c in got["curves"]} == {
        "Always": ("flat", [[0.0, 70.0]]), "Case": ("graph", [[40.0, 30.0], [80.0, 100.0]])}
    assert {c["name"]: c["sensors"] for c in got["curves"]} == {
        "Always": [], "Case": [{"id": "NVApiWrapper/0-AD103-A/sensor/0", "name": ""}]}
    # Its window shows °F and the file holds °C
    assert got["shows_fahrenheit"] is True and got["fahrenheit"] is False
    with pytest.raises(fan_control.FanConfigError, match="no Controls"):
        fan_control.parse({"FanControl": {"FanCurves": []}})


def test_what_each_fan_is_called(tmp_path):
    one, two, bad = (tmp_path / f"{n}.json" for n in ("one", "two", "bad"))
    one.write_text(json.dumps(newer({1: "Radiator", 2: "Example Hub (0123456789ABCDEF) 2: RX120"})))
    two.write_text(json.dumps(saved(
        [fan("Rear", None, "CorsairLink/X/SpeedController/2", PairedFanSensor=None),
         fan("Paired", None, "X/control/1", PairedFanSensor={"Identifier": "/lpc/a/0/fan/1"})],
        FanSensors=[{"Identifier": "X/1", "Name": "Same", "NickName": "Same"}, {"Identifier": 5}, "odd"])))
    bad.write_text("{nope")
    names = fan_control.nicknames({"bad": str(bad), "one": str(one), "two": str(two)})
    assert names == {f"{NEWER.HUB}/SpeedSensor/1".lower(): ["Example Hub 1: RX120", "Radiator"],
                     f"{NEWER.HUB}/SpeedSensor/2".lower(): ["Example Hub 2: RX120"] * 2,
                     "x/1": ["Same"], "corsairlink/x/speedsensor/2": ["Rear"], "/lpc/a/fan/1": ["Paired"]}


def test_the_fans_and_their_curves_are_read():
    speed = {"Identifier": "/lpc/nct6799d/fan/1", "Name": "CPU Fan"}
    got = fan_control.parse(saved(
        [fan("Top 1", CPU_CURVE), fan("Rear", CPU_CURVE, "/lpc/nct6799d/control/1", PairedFanSensor=speed,
                                      SelectedOffset=5, MinimumPercent=20),
         fan("Front", None, ManualControl=True),
         fan("Not driven", CPU_CURVE, Enable=False), fan("No curve", None)], [CPU_CURVE]),
        lhm.fan_ids(NEW_TREE))
    assert [(c["name"], c["curve"], c["manual"]) for c in got["controls"]] == [
        ("Top 1", "CPU", None), ("Rear", "CPU", None), ("Front", None, 50.0)]
    # LibreHardwareMonitor calls it /lpc/nct6799d/0/fan/1
    assert got["controls"][1]["rpm_sensor"] == "fan.cpu_fan.rpm" and got["controls"][0]["rpm_sensor"] is None
    assert (got["controls"][1]["offset"], got["controls"][1]["minimum"]) == (5.0, 20.0)
    assert got["curves"] == [{"name": "CPU", "kind": "graph", "points": [[40.0, 30.0], [70.5, 60.0], [80.0, 70.0]],
                              "sensors": [{"id": "/amdcpu/0/temperature/2", "name": "Core (Tctl/Tdie)"}]}]


def test_the_sensor_the_cpu_s_temperature_comes_from():
    assert lhm.cpu_temp_id(NEW_TREE) == CPU_SENSOR["Identifier"]
    # Without one for the whole CPU it is the hottest core, which changes: none to name
    cores = json.loads(json.dumps(NEW_TREE).replace("Core (Tctl/Tdie)", "Core #1"))
    assert lhm.cpu_temp_id(cores) is None and "cpu.temp_c" in dict(lhm.readings(cores))


def test_a_mix_an_average_and_a_curve_only_named_by_its_fan():
    both = {"Name": "Both", "CommandMode": 0, "SelectedMixFunction": 0,
            "SelectedFanCurves": [CPU_CURVE, {"Name": "GPU"}]}
    average = {"Identifier": "Time/GPU avg", "Name": "GPU avg", "SelectedTime": 5, "SelectedTempSource": GPU_SENSOR}
    got = fan_control.parse(saved(
        [fan("Case", {"Name": "Both"})],
        [both, graph("GPU", {"Identifier": "Time/GPU avg", "Name": "GPU avg"}, (50, 30), (80, 90)),
         graph("Not used", CPU_SENSOR, (1, 1))], [average]))
    curves = {c["name"]: c for c in got["curves"]}
    assert set(curves) == {"Both", "CPU", "GPU"}
    assert curves["Both"]["of"] == ["CPU", "GPU"] and curves["Both"]["max"] is True
    assert curves["GPU"]["sensors"] == [{"id": "NVApiWrapper/0-AD103-A/sensor/0", "name": "GPU"}]


def test_sensors_that_name_each_other_are_followed_once():
    names = [f"Mix/{i}" for i in range(40)]
    custom = [{"Identifier": n, "SelectedSensors": [CPU_SENSOR, *({"Identifier": o, "Name": o} for o in names)]}
              for n in names]
    found = fan_control._sensors(custom[0], {c["Identifier"]: c for c in custom})
    assert CPU_SENSOR["Identifier"] in {s["id"] for s in found} and len(found) <= fan_control.MAX_ITEMS


def test_a_sensor_first_met_too_deep_is_found_by_a_shorter_way():
    deep = [{"Identifier": f"Mix/{i}", "SelectedSensors": [{"Identifier": f"Mix/{i + 1}"}]} for i in range(5)]
    deep[0]["SelectedSensors"].append({"Identifier": "Mix/5"})
    deep.append({"Identifier": "Mix/5", "SelectedSensors": [CPU_SENSOR]})
    found = fan_control._sensors(deep[0], {c["Identifier"]: c for c in deep})
    assert CPU_SENSOR["Identifier"] in {s["id"] for s in found}


def test_long_names_that_start_the_same_stay_two():
    one, two = ("x" * 60 + end for end in (" CPU", " GPU"))
    got = fan_control.parse(saved([fan("A", graph(one, CPU_SENSOR, (40, 30))), fan("B", graph(two, GPU_SENSOR, (40, 60)))]))
    assert [c["curve"] for c in got["controls"]] == [c["name"] for c in got["curves"]]
    assert len({c["name"] for c in got["curves"]}) == 2 and all(len(c["name"]) <= 60 for c in got["curves"])


def test_a_speed_sensor_two_chips_share_is_nobody_s():
    assert lhm.fan_ids(NEW_TREE)["/lpc/nct6799d/fan/1"] == "fan.cpu_fan.rpm"
    two = json.loads(json.dumps(NEW_TREE).replace("/lpc/nct6799d/0/fan/2", "/lpc/nct6799d/1/fan/1"))
    ids = lhm.fan_ids(two)
    assert "/lpc/nct6799d/fan/1" not in ids and "/lpc/nct6799d/fan/3" in ids


@pytest.mark.parametrize("raw, kind, points", [
    ({"IdleTemperature": 51.0, "IdleFanSpeed": 0, "LoadTemperature": 54.0, "LoadFanSpeed": 20}, "trigger",
     [[51.0, 0.0], [54.0, 20.0]]),
    ({"IdleTemperature": 45, "MinFanSpeed": 0, "LoadTemperature": 71, "MaxFanSpeed": 80, "Step": 2}, "auto",
     [[45.0, 0.0], [71.0, 80.0]]),
    ({"SomethingNew": 3}, "other", None),
    ({"Points": ["40,30", "warm,50"]}, "other", None),
    ({"Points": ["40,900", "60,1800"], "CommandMode": 1}, "other", None),  # its speeds are rpm
])
def test_other_kinds_of_curve(raw, kind, points):
    curve = {"Name": "X", "CommandMode": 0, "SelectedTempSource": CPU_SENSOR, **raw}
    got = fan_control.parse(saved([fan("A", curve)], [curve]))["curves"][0]
    assert got["kind"] == kind and got.get("points") == points


def test_a_shifted_sensor_is_not_taken_for_its_source():
    shifted = {"Identifier": "Offset/CPU+10", "Name": "CPU+10", "SelectedTempSource": CPU_SENSOR, "Offset": 10}
    got = fan_control.parse(saved([fan("A", graph("X", shifted, (40, 30)))]))
    assert got["curves"][0]["sensors"] == [{"id": "Offset/CPU+10", "name": "CPU+10"}]


def test_every_config_is_read_on_its_own_and_none_is_written(tmp_path):
    good, bad = tmp_path / "normal.json", tmp_path / "quiet_build.json"
    good.write_text("\ufeff" + json.dumps(saved([fan("Top", CPU_CURVE)])), encoding="utf-8")
    bad.write_text("{nope")
    (tmp_path / "CACHE").write_text(json.dumps({"CurrentConfigFileName": "Normal.json"}))
    os.utime(good, (1_800_000_000, 1_800_000_000))
    before = {p.name: (p.read_bytes(), p.stat().st_mtime) for p in tmp_path.iterdir()}
    got = fan_control.read_all({"normal": str(good), "quiet_build": str(bad), "gone": str(tmp_path / "no.json")})
    assert got["configs"]["normal"]["saved_at"] == "2027-01-15T08:00:00+00:00"
    assert got["configs"]["quiet_build"] == {"error": "quiet_build.json isn't JSON"}
    assert "can't be read" in got["configs"]["gone"]["error"]
    assert got["last_closed"]["config"] == "normal"
    assert before == {p.name: (p.read_bytes(), p.stat().st_mtime) for p in tmp_path.iterdir()}


@pytest.mark.parametrize("cache", [None, "not json", "{}"])
def test_without_a_usable_cache_file_nothing_is_said_of_the_last_one(tmp_path, cache):
    (tmp_path / "normal.json").write_text(json.dumps(saved([])))
    if cache is not None:
        (tmp_path / "CACHE").write_text(cache)
    assert fan_control.read_all({"normal": str(tmp_path / "normal.json")})["last_closed"] is None


@pytest.mark.parametrize("data", [{}, {"Main": []}, {"Main": {"Controls": {}}}, [1]])
def test_a_file_that_is_no_fan_control_config(tmp_path, data):
    (tmp_path / "x.json").write_text(json.dumps(data))
    assert "Fan Control config" in fan_control.read_all({"x": str(tmp_path / "x.json")})["configs"]["x"]["error"]


def test_odd_values_never_break_it():
    odd = saved([fan(None, {"Name": None}), fan(5, "curve"), "fan", {"Enable": True},
                 fan("A", graph("X", "sensor", ("nan", 3))), fan("B", graph("Y", CPU_SENSOR, (40, "1e999")))])
    got = fan_control.parse(odd)
    assert [c["kind"] for c in got["curves"]] == ["other", "other"]
    json.dumps(got, allow_nan=False)


@pytest.fixture
def agent(cfg, tmp_path):  # noqa: F811
    (tmp_path / "Quiet.json").write_text(json.dumps(saved([fan("Top", CPU_CURVE)])))
    return Agent(cfg, apex=FakeApex(), read_tree=lambda: NEW_TREE, read_ups=lambda: None, read_memory=lambda: None,
                 read_sleep=lambda: None, running=lambda: {"fancontrol.exe"})


def test_apex_gets_them_with_the_key_only(cfg, agent):  # noqa: F811
    agent.readings()
    server = make_server(replace(cfg, listen_port=0), Runner(cfg), fans=agent.fans)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/fans"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"X-Morpheus-Key": KEY}), timeout=5) as res:
            got = json.loads(res.read())
        assert got["cpu_sensor"] == "/amdcpu/0/temperature/2"
        assert list(got["configs"]) == ["quiet"] and got["configs"]["quiet"]["curves"][0]["name"] == "CPU"
        with pytest.raises(urllib.error.HTTPError, match="401"):
            urllib.request.urlopen(url, timeout=5)
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("running, said", [({"fancontrol.exe"}, 1.0), ({"explorer.exe"}, 0.0), (None, None)])
def test_whether_fan_control_runs_is_a_reading(agent, running, said):
    agent.running = lambda: running
    assert dict(agent.readings()[0]).get("fan_control.running") == said


def test_without_a_config_listed_it_is_not_looked_for(tmp_path, agent):
    agent.cfg = config.parse({**settings(tmp_path), "fan_control": {}}, KEY)
    assert "fan_control.running" not in dict(agent.readings()[0])
    assert agent.fans()["configs"] == {}


def test_check_prints_them(tmp_path, capsys):
    path = tmp_path / "morpheus.json"
    path.write_text(json.dumps(settings(tmp_path)))
    (tmp_path / "key.txt").write_text(KEY)
    (tmp_path / "Quiet.json").write_text(json.dumps(saved(
        [fan("Top", CPU_CURVE), fan("Pump", None, ManualControl=True), fan("Side", graph("Water", WATER, (30, 40)))])))
    main(["check", "--config", str(path)])
    out = capsys.readouterr().out
    assert 'Top: curve "CPU", speed seen by APEX: no' in out and "Pump: always 50%" in out
    assert 'curve "CPU" (graph), from Core (Tctl/Tdie): 40°C=30% 70.5°C=60% 80°C=70%' in out
    assert 'curve "Water" (graph), from Liquid Temp: 30°C=40%' in out
