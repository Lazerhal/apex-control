"""The fan curve check (src/machine/fan_check.py, fan_curves.py): from a week of readings and the four
Fan Control profiles to what Hunter is told to change, the Machine page and /fans."""
import json
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from src.config import get_settings
from src.events import emit
from src.machine import alerts, fan_check, fan_curves, morpheus
from src.machine.fan_check import TARGETS, Heat, judge
from src.machine.fan_curves import CPU, GPU, HOTSPOT
from tests.test_austin_projects import bot, send  # noqa: F401 (bot is a fixture)

CPU_ID = [{"id": "/amdcpu/0/temperature/2", "name": "Core (Tctl/Tdie)"}]
GPU_ID = [{"id": "NVApiWrapper/0-AD103-A/sensor/0", "name": "GPU"}]
HOT_ID = [{"id": "/gpu-nvidia/0/temperature/2", "name": "GPU Hot Spot"}]
WATER_ID = [{"id": "CorsairLink/0123/TemperatureSensor/0", "name": "Liquid Temp"}]


def curve(name, sensors, *points, kind="graph", **extra):
    return {"name": name, "kind": kind, "sensors": sensors, "points": [list(p) for p in points], **extra}


def fan(name, on, ident="CorsairLink/0123/FanController/1", **extra):
    return {"name": name, "id": ident, "curve": on, "manual": None, "offset": 0.0, "minimum": 0.0,
            "rpm_sensor": None, **extra}


SAFE_TOP = ((84, 90), (88, 100))  # a curve that is near full speed near the limit


def config(*curves, fans=None, saved_at="2026-12-01T00:00:00+00:00"):
    return {"saved_at": saved_at, "fahrenheit": False, "curves": list(curves),
            "controls": fans or [fan(f"{c['name']} fan", c["name"]) for c in curves]}


CPU_CURVE = curve("CPU", CPU_ID, (40, 30), (70, 50), (80, 60), *SAFE_TOP)
GPU_CURVE = curve("GPU", GPU_ID, (40, 30), (70, 50), (80, 80), (88, 100))


def profile(*curves, **kw):
    return fan_curves.parse(config(*curves, **kw))


def heat(**parts):
    """cpu=dict(heavy=71), gpu=...: enough minutes at that temperature for a verdict."""
    found = {"cpu": Heat(), "gpu": Heat()}
    sensors = {"cpu": CPU, "gpu": GPU}
    for name, temps in parts.items():
        also = temps.pop("also", {})
        for kind, value in temps.items():
            getattr(found[name], kind).extend(
                [{sensors[name]: value, **also}] * 30 if kind == "hot" else [value] * 40)
    return found


# ── The curves ────────────────────────────────────────────────────

def test_a_fan_s_speed_at_a_temperature():
    p = profile(CPU_CURVE, GPU_CURVE, curve("Both", [], kind="mix", of=["CPU", "GPU"], max=True),
                curve("Mean", [], kind="mix", of=["CPU", "GPU"], max=False),
                curve("Steps", CPU_ID, (50, 20), (60, 70), kind="trigger"),
                curve("Water", WATER_ID, (30, 40), (40, 90)),
                fans=[fan("a", "CPU"), fan("b", "Both", offset=5.0), fan("c", "Mean"), fan("d", "Steps"),
                      fan("e", "Water"), fan("f", None, manual=45.0), fan("g", "CPU", minimum=55.0)])
    at = {f.name: p.speed(f, {CPU: 75, GPU: 75}) for f in p.fans}
    assert at == {"a": 55, "b": 70, "c": None, "d": 70, "e": None, "f": 45, "g": 55}
    assert p.curves["CPU"].at(20) == 30 and p.curves["CPU"].at(99) == 100
    assert p.curves["Steps"].at(55) is None  # it depends on which way it came


def test_raising_moves_a_near_point_or_adds_one_and_keeps_the_curve_rising():
    p = profile(curve("CPU", CPU_ID, (40, 30), (70, 50), (78, 55), (85, 65)))
    c = p.curves["CPU"]
    near = fan_curves.raised(p, c, 80, 72)
    assert fan_curves.words(near) == (
        'Curve "CPU" (CPU fan): move the point at 78°C from 55% to 75%, and the one at 85°C from 65% to 75%')
    far = fan_curves.raised(p, c, 60, 58)
    assert fan_curves.words(far).startswith(
        'Curve "CPU" (CPU fan): add a point at 60°C with 60% (the curve gives 43.3% there now), and the one at 70°C')
    assert fan_curves.raised(p, c, 85, 65) is None  # it does already


@pytest.mark.parametrize("kind, points, said", [
    ("trigger", ((50, 20), (60, 50)), "set the load fan speed from 50% to 75%"),
    ("trigger", ((50, 20), (88, 90)), "set the load temperature from 88°C to 80°C"),
    ("auto", ((45, 0), (71, 60)), "set the max. fan speed from 60% to 75%"),
    ("linear", ((40, 20), (90, 70)), "set the max. temperature from 90°C to 80°C and the max. speed from 70% to 75%"),
])
def test_raising_the_other_kinds(kind, points, said):
    p = profile(curve("X", CPU_ID, *points, kind=kind))
    change = fan_curves.raised(p, p.curves["X"], 80, 75)
    assert fan_curves.words(change) == f'Curve "X" (X fan): {said}'
    fixed = {"trigger": ((50, 20), (80, 90)) if points[1][1] == 90 else ((50, 20), (60, 75)),
             "auto": ((45, 0), (71, 75)), "linear": ((40, 20), (80, 75))}[kind]
    assert not fan_curves.kept(change, p)
    assert fan_curves.kept(change, profile(curve("X", CPU_ID, *fixed, kind=kind)))


@pytest.mark.parametrize("kind, points, at, to, said", [
    # More speed only from a later temperature on is none at this one
    ("trigger", ((50, 20), (84, 50)), 80, 60,
     "set the load temperature from 84°C to 80°C and the load fan speed from 50% to 60%"),
    ("auto", ((50, 20), (84, 50)), 80, 60,
     "set the load temperature from 84°C to 80°C and the max. fan speed from 50% to 60%"),
    # The lower end stays under the upper one
    ("linear", ((85, 20), (89, 70)), 84, 90, "set the min. temperature from 85°C to 79°C, the max. temperature "
     "from 89°C to 84°C and the max. speed from 70% to 90%"),
    ("trigger", ((82, 20), (88, 100)), 80, 60,
     "set the idle temperature from 82°C to 75°C and the load temperature from 88°C to 80°C"),
])
def test_a_raise_moves_the_temperatures_it_needs(kind, points, at, to, said):
    p = profile(curve("X", CPU_ID, *points, kind=kind))
    change = fan_curves.raised(p, p.curves["X"], at, to)
    assert fan_curves.words(change) == f'Curve "X" (X fan): {said}'
    if change["how"] in ("load_speed", "max_speed"):  # the speed alone isn't the change
        assert not fan_curves.kept(change, profile(curve("X", CPU_ID, points[0], (84, 60), kind=kind)))
        assert not fan_curves.kept(change, profile(curve("X", CPU_ID, points[0], (81, 60), kind=kind)))
        assert fan_curves.kept(change, profile(curve("X", CPU_ID, points[0], (80, 60), kind=kind)))


def test_slowing_is_small_never_under_the_floor_and_never_blind():
    p = profile(curve("CPU", CPU_ID, (40, 50), (60, 70), (84, 90)))
    change = fan_curves.lowered(p, p.curves["CPU"], 60, 30)
    assert (change["from"], change["to"]) == (70, 60)
    low = profile(curve("CPU", CPU_ID, (40, 33), (60, 33)))
    assert fan_curves.lowered(low, low.curves["CPU"], 60, 30) is None
    for curves, fans in (
            ([curve("W", WATER_ID, (30, 80))], [fan("Top", "W")]),               # APEX can't see the water
            ([curve("W", CPU_ID, (30, 80))], [fan("AIO Pump", "W")]),            # a pump
            ([curve("W", CPU_ID, (30, 80))], [fan("Top", "W"), fan("Pump", "W")]),  # with a pump on it
            ([curve("W", CPU_ID, (30, 80)), curve("M", [], kind="mix", of=["W"], max=True)], [fan("Top", "M")]),
            ([curve("W", CPU_ID + GPU_ID, (30, 80))], [fan("Top", "W")])):
        p = profile(*curves, fans=fans)
        assert fan_curves.lowered(p, p.curves["W"], 60, 30) is None


def test_a_fahrenheit_file_s_figures_are_not_trusted():
    p = fan_curves.parse(config(CPU_CURVE) | {"fahrenheit": True})
    assert p.curves["CPU"].kind == "other" and p.curves["CPU"].at(60) is None


def test_a_flat_curve_is_a_speed_set_by_hand():
    """A pump at 70% all the time: nothing to change in it, and a watch that knows it must turn."""
    flat = curve("Pump", [], (0, 70), kind="flat")
    mix = {"name": "Both", "kind": "mix", "sensors": [], "points": [], "of": ["Pump", "CPU"], "max": True}
    p = fan_curves.parse(config(CPU_CURVE, flat, mix, fans=[fan("Pump", "Pump", offset=5.0), fan("Case", "Both")]))
    pump, case = p.fans
    assert (pump.curve, p.speed(pump, {}), p.least(pump)) == (None, 75, 75)
    assert p.speed(case, {"cpu.temp_c": 40}) == 70 and p.speed(case, {"cpu.temp_c": 88}) == 100
    assert p.best(p.curves["CPU"], 40) == 70  # it never runs slower, whatever that curve asks


def test_sensors_newer_files_give_only_an_id():
    def reads(ident):
        return fan_curves.reading_of({"id": ident, "name": ""}, "/amdcpu/0/temperature/2")
    assert reads("NVApiWrapper/0-AD103-A/sensor/0") == reads("/gpu-nvidia/0/temperature/0") == "gpu0.temp_c"
    assert reads("NVApiWrapper/0-AD103-A/sensor/1") is None  # the hot spot or the memory: not known which
    assert reads("/amdcpu/0/temperature/2") == "cpu.temp_c" and reads("/amdcpu/0/temperature/3") is None


def test_a_window_in_fahrenheit_gets_its_own_figures():
    shown = config(CPU_CURVE, GPU_CURVE) | {"shows_fahrenheit": True}
    found = judge(heat(cpu={"heavy": 84, "hot": 84}, gpu={"heavy": 70}), fan_curves.parse(shown), HIGH)
    said = [fan_curves.words(c) for c in found.changes]
    assert "at 80°C (176°F)" in said[0]
    plain = judge(heat(cpu={"heavy": 84, "hot": 84}, gpu={"heavy": 70}), profile(CPU_CURVE, GPU_CURVE), HIGH)
    assert [s.replace(" (176°F)", "").replace(" (183.2°F)", "").replace(" (190.4°F)", "") for s in said] \
        == [fan_curves.words(c) for c in plain.changes]
    assert fan_curves.fingerprint(shown) == fan_curves.fingerprint(config(CPU_CURVE, GPU_CURVE))


def test_the_same_curves_have_the_same_fingerprint():
    one = config(CPU_CURVE, GPU_CURVE)
    again = json.loads(json.dumps(one)) | {"saved_at": "2027-01-01T00:00:00+00:00"}
    again["curves"].reverse()
    again["controls"][0]["rpm_sensor"] = "fan.cpu_fan.rpm"
    assert fan_curves.fingerprint(one) == fan_curves.fingerprint(again)
    again["controls"][0]["offset"] = 5.0
    assert fan_curves.fingerprint(one) != fan_curves.fingerprint(again)


# ── The verdict ───────────────────────────────────────────────────

HIGH, QUIET = TARGETS["high_performance"], TARGETS["quiet_build"]


def test_the_same_figures_in_another_unit_are_other_curves():
    one = config(CPU_CURVE)
    assert fan_curves.fingerprint(one) != fan_curves.fingerprint(one | {"fahrenheit": True})


def test_too_hot_asks_for_more_than_it_had_and_already_at_the_target():
    found = judge(heat(cpu={"heavy": 84, "hot": 84}, gpu={"heavy": 70}), profile(CPU_CURVE, GPU_CURVE), HIGH)
    assert found.state == "change" and found.hot == ["cpu"]
    # It had 90% at 84°C, and wasn't cool enough with it: so 100% from 80°C
    assert [fan_curves.words(c) for c in found.changes] == [
        'Curve "CPU" (CPU fan): move the point at 80°C from 60% to 100%, and the one at 84°C from 90% to 100%']
    assert found.why == ["The CPU stayed at 84°C under load. This profile should keep it at 80°C or less "
                         "(AMD's limit is 89°C)."]


def test_at_full_speed_no_curve_helps():
    found = judge(heat(cpu={"hot": 88}), profile(CPU_CURVE), HIGH)
    assert [c["how"] for c in found.changes] == ["full"] and "dust" in found.changes[0]["text"]


def test_fans_on_a_temperature_apex_can_t_see_are_raised_by_their_offset():
    found = judge(heat(cpu={"hot": 83}), profile(
        curve("Water", WATER_ID, (30, 40), (40, 90)), curve("GPU", GPU_ID, (30, 40), (85, 90)),
        fans=[fan("Top 1", "Water"), fan("Card", "GPU", "NVApiWrapper/0-AD103-A/control/0")]), HIGH)
    assert [(c["how"], c["fans"], c["to"]) for c in found.changes] == [("offset", ["Top 1"], 10.0)]


def test_a_hot_part_no_fan_follows_is_said():
    found = judge(heat(gpu={"hot": 79}), profile(CPU_CURVE), HIGH)
    assert "No fan in this profile follows the GPU" in found.changes[0]["text"]


def test_a_hot_spot_curve_is_changed_at_the_hot_spot_s_temperature():
    found = judge(heat(gpu={"hot": 78, "also": {HOTSPOT: 92}}),
                  profile(curve("Hot", HOT_ID, (50, 30), (100, 80)), fans=[fan("Side", "Hot")]), HIGH)
    assert found.changes[0]["at"] == 89  # 75°C on the core, 14 more on the hot spot


def test_without_the_curves_it_still_says_which_way():
    found = judge(heat(cpu={"hot": 84}), None, HIGH)
    assert found.state == "change" and "can't read this profile's curves" in found.changes[0]["text"]


def test_near_the_limit_the_fans_must_be_near_full_speed_before_it_ever_gets_there():
    flat = curve("CPU", CPU_ID, (40, 25), (100, 40))
    found = judge(heat(), profile(flat), QUIET)
    assert found.state == "change" and found.changes[0]["at"] == 84 and found.changes[0]["to"] == 90
    # One such fan is enough, and the card's own fans are the card's business unless Fan Control has them
    case = curve("Case", GPU_ID, (40, 25), (100, 40))
    assert judge(heat(), profile(flat, CPU_CURVE, case), QUIET).state == "watching"
    own = profile(CPU_CURVE, case, fans=[fan("a", "CPU"), fan("Card", "Case", "/gpu-nvidia/0/control/1")])
    assert judge(heat(), own, QUIET).changes[0]["curve"] == "Case"


def test_near_the_limit_a_trigger_counts_at_its_idle_speed():
    """On the way up it runs at that until its load temperature, so above 84°C that comes too late."""
    def first(*points):
        found = judge(heat(), profile(curve("CPU", CPU_ID, *points, kind="trigger")), QUIET).changes
        return fan_curves.words(found[0]).split(": ", 1)[1] if found else None
    assert first((50, 20), (88, 50)) == ("set the load temperature from 88°C to 84°C and the load fan speed from "
                                         "50% to 90%")
    assert first((50, 20), (88, 100)) == "set the load temperature from 88°C to 83°C"
    assert first((50, 20), (84, 100)) is None


def test_room_for_less_noise_only_with_everything_seen_and_cool():
    p = profile(curve("CPU", CPU_ID, (40, 50), (65, 70), *SAFE_TOP), GPU_CURVE)
    cool = judge(heat(cpu={"heavy": 64, "idle": 40}, gpu={"heavy": 60, "idle": 40}), p, QUIET)
    assert cool.state == "change" and all(c["lower"] for c in cool.changes)
    assert (cool.changes[0]["curve"], cool.changes[0]["at"], cool.changes[0]["to"]) == ("CPU", 65, 60)
    assert judge(heat(cpu={"heavy": 64}), p, QUIET).state == "watching"           # the GPU wasn't seen
    warm = judge(heat(cpu={"heavy": 64, "idle": 40}, gpu={"heavy": 75, "idle": 40}), p, QUIET)
    assert warm.state == "good" and not warm.changes                                # one of them isn't cool
    assert judge(heat(cpu={"heavy": 64, "idle": 40}, gpu={"heavy": 60}), p, HIGH).state == "good"  # never there


def test_a_change_never_goes_the_wrong_way():
    def steep(*points):
        found = judge(heat(), profile(curve("CPU", CPU_ID, *points), fans=[fan("CPU fan", "CPU")]), QUIET)
        return [(c["how"], c["at"], c["from"], c["to"]) for c in found.changes]
    # 86°C has more than enough already, 84°C doesn't: the point near it stays as it is
    assert steep((40, 30), (80, 30), (86, 100)) == [("add", 84, 76.7, 90)]
    assert steep((40, 30), (80, 50), (86, 90)) == [("add", 84, 76.7, 90)]
    # Making it quieter: the point 2°C on is 25 points faster, so it isn't the one to lower
    p = profile(curve("CPU", CPU_ID, (55, 40), (62, 80), (84, 90)), GPU_CURVE)
    quieter = fan_curves.lowered(p, p.curves["CPU"], 60, 30)
    assert (quieter["how"], quieter["at"], quieter["to"]) == ("add", 60, 60) and quieter["from"] - 60 <= 10


def test_a_fan_s_own_offset_and_minimum_count():
    """What matters is how fast the fan runs, not what its curve says alone."""
    low = curve("CPU", CPU_ID, (40, 30), (84, 70))
    def near_limit(**kw):
        return judge(heat(), profile(low, fans=[fan("CPU fan", "CPU", **kw)]), QUIET).changes
    assert near_limit(offset=20) == [] and near_limit(minimum=85) == []
    assert near_limit(offset=5)[0]["to"] == 85  # 85% and its 5 make 90%
    full = profile(curve("CPU", CPU_ID, (40, 30), (84, 100)), fans=[fan("CPU fan", "CPU", offset=-30)])
    assert [(c["how"], c["from"], c["to"]) for c in judge(heat(), full, QUIET).changes] == [("offset", -30, -10)]
    # And the floor is the fan's: 45% with -15 runs at 30% already
    def quieter(**kw):
        p = profile(curve("CPU", CPU_ID, (40, 45), (60, 45), (84, 100)), fans=[fan("CPU fan", "CPU", **kw)])
        return fan_curves.lowered(p, p.curves["CPU"], 60, 30)
    assert quieter()["to"] == 35 and quieter(offset=-15) is None and quieter(minimum=50) is None


def test_each_fan_keeps_its_own_offset():
    """Two fans on a curve APEX can't read, one with more Offset than the other: both go up."""
    water = {"name": "Water", "kind": "graph", "sensors": [{"id": "CorsairLink/0", "name": "Liquid"}],
             "points": [[30, 40]]}
    fans = [fan("Top 1", "Water"), fan("Top 2", "Water", offset=20.0)]
    p = profile(water, fans=fans)
    change = fan_curves.more_offset(list(p.fans), 10)
    text = fan_curves.words(change)
    assert "card of Top 1, set Offset from 0% to 10%" in text and "card of Top 2, set Offset from 20% to 30%" in text
    assert not fan_curves.kept(change, p)
    half = profile(water, fans=[fan("Top 1", "Water", offset=10.0), fans[1]])
    both = profile(water, fans=[fan("Top 1", "Water", offset=10.0), fan("Top 2", "Water", offset=30.0)])
    assert not fan_curves.kept(change, half) and fan_curves.kept(change, both)


def test_only_the_cpu_temperature_apex_takes_counts_as_it():
    core = {"id": "/amdcpu/0/temperature/5", "name": "CCD1 (Tdie)"}
    whole = {"id": "/amdcpu/0/temperature/2", "name": ""}  # Fan Control's files don't always name them
    reads = fan_curves.reading_of
    assert reads(CPU_ID[0]) == CPU and reads(core) is None and reads(whole) is None
    assert reads(whole, "/amdcpu/0/temperature/2") == CPU and reads(core, "/amdcpu/0/temperature/2") is None
    assert parse_cpu(whole).curves["CPU"].reading == CPU


def parse_cpu(sensor):
    return fan_curves.parse(config(curve("CPU", [sensor], (40, 30))) | {"cpu_sensor": "/amdcpu/0/temperature/2"})


def test_a_curve_in_an_average_is_no_proof_of_the_fan_s_speed():
    full = curve("CPU", CPU_ID, (40, 30), (80, 100))
    def mixed(highest):
        mix = {"name": "Both", "kind": "mix", "sensors": [], "of": ["CPU", "GPU"], "max": highest}
        return profile(full, GPU_CURVE, mix, fans=[fan("Top", "Both")])
    hot = heat(cpu={"hot": 84})
    assert [c["how"] for c in judge(hot, mixed(True), QUIET).changes] == ["full"]
    assert [c["how"] for c in judge(hot, mixed(False), QUIET).changes] == ["offset"]


def test_idle_fans_are_slowed_last():
    loud = profile(curve("CPU", CPU_ID, (40, 60), (68, 30.0), *SAFE_TOP), GPU_CURVE)
    found = judge(heat(cpu={"heavy": 68, "idle": 40}, gpu={"heavy": 42, "idle": 38}), loud, QUIET)
    assert [(c["at"], c["from"], c["to"]) for c in found.changes] == [(40, 60, 50)]
    assert "idle" in found.why[0]


def test_covert_needs_no_heavy_cpu_work():
    p = profile(CPU_CURVE, GPU_CURVE)
    assert judge(heat(gpu={"heavy": 72, "idle": 40}), p, TARGETS["covert_sleep"]).state == "good"
    assert judge(heat(gpu={"heavy": 72, "idle": 40}), p, QUIET).missing == ["cpu"]


def test_targets_stay_under_the_alerts_and_the_makers_limits():
    over = {"cpu": alerts.rule_by_id("cpu_temp").over, "gpu": alerts.rule_by_id("gpu_temp").over}
    for target in TARGETS.values():
        for part, about in fan_check.PARTS.items():
            assert target.hot[part] < over[part] < about.limit
            assert target.cool is None or target.cool[part] < target.hot[part]


# ── From the readings ─────────────────────────────────────────────

NOW = datetime.now(timezone.utc).replace(second=0, microsecond=0)


@pytest.fixture(autouse=True)
def this_minute():
    """NOW is when a test starts, not when the file was read: a whole run takes longer than what the
    watch calls silent."""
    global NOW
    NOW = datetime.now(timezone.utc).replace(second=0, microsecond=0)


class Agent:
    """GET /fans, and /health as the other tests' agent gives it."""

    def __init__(self):
        self.configs = {name: config(CPU_CURVE, GPU_CURVE) for name in TARGETS}
        self.last_closed, self.booted_at, self.status, self.asked = None, None, 200, []
        self.cpu_sensor, self.own_fans = None, []

    def __call__(self, request):
        self.asked.append((request.method, request.url.path))
        return httpx.Response(self.status, json={"configs": self.configs, "last_closed": self.last_closed,
                                                 "booted_at": self.booted_at, "cpu_sensor": self.cpu_sensor,
                                                 "own_fans": self.own_fans})


@pytest.fixture
def agent(monkeypatch):
    fake, real = Agent(), morpheus.call

    async def call(method, path, body=None, transport=None, **kw):
        return await real(method, path, body, transport=httpx.MockTransport(fake), **kw)
    monkeypatch.setattr(morpheus, "call", call)
    return fake


@pytest.fixture
async def session():
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as s:
        yield s


@pytest.fixture
def sent(monkeypatch):
    class Sent(list):
        ok = True
    messages = Sent()

    async def send_it(text):
        messages.append(text)
        return messages.ok
    monkeypatch.setattr(alerts, "_send", send_it)
    monkeypatch.setattr(fan_check, "may_send", lambda now: True)
    return messages


async def switched(db, mode, ago, fan_step=True, kind="machine.mode"):
    """A switch done that many minutes ago: a mode, or one config asked for by hand."""
    asked = ({"action": "fan_config", "value": mode} if kind == "machine.control" else
             {"mode": mode, "steps": [{"action": "power_plan", "value": "balanced"}]
              + ([{"action": "fan_config", "value": mode}] if fan_step else [])})
    await db.execute(
        "insert into approval_requests (id, type, level, title, description, proposed_action, requested_by, status, "
        "outcome, outcome_at) values ($1, $2, 'L2', 't', 'd', $3, 'hunter', 'approved', 'ok', $4)",
        uuid.uuid4(), kind, json.dumps(asked), NOW - timedelta(minutes=ago))


async def ran(db, start, minutes, cpu=(45, 30, 5), gpu=(40, 25, 3), **extra):
    """Readings for some minutes from start minutes ago: each part's °C, W and % in use."""
    sensors = {CPU: cpu[0], "cpu.power_w": cpu[1], "host.cpu.util_pct": cpu[2], GPU: gpu[0],
               "gpu0.power_w": gpu[1], "gpu0.util_pct": gpu[2], **extra}
    await db.executemany(
        "insert into machine_readings (taken_at, source, sensor, value) values ($1, $2, $3, $4)",
        [(NOW - timedelta(minutes=start - i), "nvidia" if s.startswith("gpu0") else "windows", s, float(v))
         for i in range(minutes) for s, v in sensors.items()])


BUSY_CPU, BUSY_GPU = (71, 85, 95), (70, 260, 98)


async def settled(db, start, cpu=BUSY_CPU, gpu=BUSY_GPU):
    """An hour idle, and half an hour of everything at once."""
    await ran(db, start, 60)
    await ran(db, start - 60, 30, cpu, gpu)


async def test_a_profile_that_is_fine_is_said_once(session, db, agent, sent):
    await switched(db, "high_performance", 200)
    await settled(db, 180)
    state = await fan_check.look(session, NOW)
    kept = state["profiles"]["high_performance"]
    assert kept["verdict"] == "good"
    assert kept["figures"]["cpu"] == {"idle_c": 45, "idle_minutes": 52, "load_c": 71, "load_minutes": 20,
                                      "hot_minutes": 0}
    assert await fan_check.send_waiting(session, NOW) == 0
    assert list(sent) == ["✅ High Performance: the fan curves look good. Under load the CPU stays at 71°C and the "
                          "GPU stays at 70°C."]
    # Filed like an alert, so it is on record and a pause holds it
    assert await db.fetchval("select level || status || outcome from approval_requests where type = $1",
                             fan_check.TELL_TYPE) == "L4approvedok"
    await fan_check.look(session, NOW + timedelta(minutes=15))
    await fan_check.send_waiting(session, NOW)
    assert len(sent) == 1
    assert await db.fetchval("select count(*) from events where kind = $1", fan_check.KIND) == 1
    # The agent was only ever read from
    assert set(agent.asked) == {("GET", "/fans")}


async def test_a_hot_profile_to_the_change_and_what_it_did(session, db, agent, sent):
    await switched(db, "high_performance", 300)
    await settled(db, 290, cpu=(85, 90, 97))
    agent.configs["high_performance"] = config(curve("CPU", CPU_ID, (40, 30), (80, 60), (84, 80), (88, 100)), GPU_CURVE)
    await fan_check.look(session, NOW - timedelta(minutes=190))
    await fan_check.send_waiting(session, NOW)
    assert sent[0].split("\n") == [
        "🌀 High Performance: the fans need a change.",
        "The CPU stayed at 85°C under load. This profile should keep it at 80°C or less (AMD's limit is 89°C).",
        "", "In Fan Control, in high_performance:",
        '1. Curve "CPU" (CPU fan): move the point at 80°C from 60% to 95%, and the one at 84°C from 80% to 95%.',
        "", "I see it once it's saved, and check again. Not doing it: /fans skip high. All four: /fans"]
    # Nothing new while it waits
    await fan_check.look(session, NOW - timedelta(minutes=180))
    await fan_check.send_waiting(session, NOW)
    assert len(sent) == 1
    # He makes it: seen in the file, and only what comes after it counts
    agent.configs["high_performance"] = config(
        curve("CPU", CPU_ID, (40, 30), (80, 95), (84, 95), (88, 100)), GPU_CURVE,
        saved_at=(NOW - timedelta(minutes=170)).isoformat())
    await db.execute("delete from machine_readings where taken_at > $1", NOW - timedelta(minutes=170))
    state = await fan_check.look(session, NOW - timedelta(minutes=165))
    assert [a["state"] for a in state["advice"]] == ["made"]
    assert state["profiles"]["high_performance"]["verdict"] == "watching"
    shown = fan_check.overview(state, None)["advice"][0]
    assert shown["checking"] and shown["after"] is None
    await settled(db, 150, cpu=(77, 90, 97))
    state = await fan_check.look(session, NOW)
    await fan_check.send_waiting(session, NOW)
    assert state["advice"][0]["after"] == (
        "The CPU is at 77°C under load now, 85°C before; the GPU is at 70°C under load now, 70°C before")
    assert len(sent) == 2 and sent[1].startswith("✅ High Performance") and "After your change, the CPU is at 77°C" in sent[1]


async def test_a_change_made_before_its_message_went_out_is_not_asked_for(session, db, agent, sent):
    flat = curve("CPU", CPU_ID, (40, 25), (100, 40))
    agent.configs["normal"] = config(flat, GPU_CURVE)
    state = await fan_check.look(session, NOW - timedelta(hours=8))
    assert [m["kind"] for m in state["to_send"]] == ["change"]
    agent.configs["normal"] = config(curve("CPU", CPU_ID, (40, 25), (84, 90), (100, 90)), GPU_CURVE)
    state = await fan_check.look(session, NOW)
    assert state["advice"][0]["state"] == "made" and state["to_send"] == []


async def test_a_looks_good_that_waits_is_dropped_when_the_curves_change(session, db, agent, sent):
    await switched(db, "normal", 130)
    await settled(db, 120)
    state = await fan_check.look(session, NOW - timedelta(minutes=20))
    assert [(m["kind"], m["about"]) for m in state["to_send"]] == [("good", ["normal"])]
    agent.configs["normal"] = config(curve("CPU", CPU_ID, (40, 30), (70, 50), (84, 92), (88, 100)), GPU_CURVE)
    state = await fan_check.look(session, NOW)
    assert state["to_send"] == [] and state["profiles"]["normal"]["verdict"] == "watching"


async def test_a_config_no_longer_listed_leaves_nothing_open(session, db, agent, sent):
    agent.configs["normal"] = config(curve("CPU", CPU_ID, (40, 25), (100, 40)), GPU_CURVE)
    await fan_check.look(session, NOW)
    del agent.configs["normal"]
    state = await fan_check.look(session, NOW)
    assert state["to_send"] == [] and [a["state"] for a in state["advice"]] == ["over"]


async def test_the_sensor_the_agent_named_is_remembered(session, db, agent):
    bare = [{"id": "/amdcpu/0/temperature/2", "name": ""}]
    agent.configs = {"normal": config(curve("CPU", bare, (40, 25), (100, 40)), GPU_CURVE)}
    agent.cpu_sensor = "/amdcpu/0/temperature/2"
    state = await fan_check.look(session, NOW)
    assert state["advice"][0]["changes"][0]["curve"] == "CPU"
    agent.cpu_sensor = None  # LibreHardwareMonitor was closed for a while
    state = await fan_check.look(session, NOW)
    assert state["profiles"]["normal"]["config"]["cpu_sensor"] == "/amdcpu/0/temperature/2"
    assert len(state["advice"]) == 1


async def test_said_to_be_made_but_not_saved(session, db, agent, sent):
    agent.configs["normal"] = config(curve("CPU", CPU_ID, (40, 25), (100, 40)), GPU_CURVE)
    await fan_check.look(session, NOW)
    await fan_check.answer_advice(session, "normal", True)
    for _ in range(2):
        state = await fan_check.look(session, NOW)
    await fan_check.send_waiting(session, NOW)
    assert list(sent) == ["🌀 Normal: the config Fan Control saved as normal doesn't show that change yet. "
                          "Save it there, and I check it again."]
    assert state["profiles"]["normal"]["verdict"] == "unsaved" and len(state["advice"]) == 1
    assert "doesn't show it yet" in fan_check.overview(state, None)["profiles"][0]["summary"]


def test_skipping_one_change_hides_no_other():
    cpu, gpu = ({"how": "full", "text": f"The {part}", "parts": [part]} for part in ("cpu", "gpu"))
    point = {"how": "move", "curve": "CPU", "parts": ["cpu"]}
    sig = fan_check._sig
    assert sig(cpu) != sig(gpu) and sig(point) == sig(point | {"how": "add"})
    assert sig(point) != sig(point | {"early": True}) and sig(point) != sig(point | {"lower": True})


@pytest.mark.parametrize("fan_step, said", [
    (None, ("normal", "mode")),          # never sent, or it stopped at the power plan: the fans stayed
    (True, ("quiet_build", "mode")),     # the lights failed after them
    (False, (None, "unsure")),           # no answer to the fan step itself
])
async def test_a_mode_that_failed_counts_as_far_as_it_got(session, db, fan_step, said):
    await switched(db, "normal", 60)
    await switched(db, "quiet_build", 30)
    number = await db.fetchval("update approval_requests set outcome = 'failed' where outcome_at = $1 returning id",
                               NOW - timedelta(minutes=30))
    if fan_step is not None:
        await emit(morpheus.FAN_STEP, "morpheus", payload={"request": str(number), "done": fan_step})
    last = (await fan_check.read_switches(session, {}))[-1]
    assert (last["profile"], last["how"]) == said


async def fans_said(db, request, ago, **payload):
    await emit(morpheus.FAN_STEP, "morpheus", payload={"request": str(request), **payload})
    await db.execute("update events set created_at = $1 where seq = (select max(seq) from events)",
                     NOW - timedelta(minutes=ago))


async def requests_of(db):
    return [r["id"] for r in await db.fetch("select id from approval_requests order by outcome_at")]


async def test_a_switch_is_when_the_fans_were_switched(session, db):
    await switched(db, "normal", 60)
    await switched(db, "quiet_build", 30)
    first, second = await requests_of(db)
    await fans_said(db, first, 61, done=True)
    await fans_said(db, second, 31, done=True)
    # Corrected an hour later: the fans weren't touched then
    await db.execute("update approval_requests set outcome = 'corrected', outcome_at = $1 where id = $2", NOW, first)
    got = await fan_check.read_switches(session, {})
    assert [(s["profile"], s["at"]) for s in got] == [("normal", NOW - timedelta(minutes=61)),
                                                      ("quiet_build", NOW - timedelta(minutes=31))]


async def test_the_fans_of_a_mode_still_under_way_count(session, db):
    """The lights were busy: the next rounds do every step again, and the fans were switched once."""
    await switched(db, "normal", 60)
    await switched(db, "quiet_build", 30)
    _, request = await requests_of(db)
    await db.execute("update approval_requests set outcome = null, outcome_at = null where id = $1", request)
    await fans_said(db, request, 12, done=False)
    assert (await fan_check.read_switches(session, {}))[-1]["profile"] == "normal"  # not known yet
    await fans_said(db, request, 11, done=True)
    await fans_said(db, request, 10, done=True)
    last = (await fan_check.read_switches(session, {}))[-1]
    assert (last["profile"], last["at"]) == ("quiet_build", NOW - timedelta(minutes=11))


async def test_a_mode_that_left_its_fans_out_switched_nothing(session, db):
    await switched(db, "normal", 60)
    await switched(db, "quiet_build", 30)
    await fans_said(db, (await requests_of(db))[1], 30, done=False, skipped=True)
    assert [s["profile"] for s in await fan_check.read_switches(session, {})] == ["normal"]


def test_every_hot_part_gets_its_change_and_its_reason():
    """Three curves for the CPU and one for the GPU, both too hot, and a message holds three."""
    def low(name, sensor):
        return curve(name, sensor, (40, 30), (80, 50), *SAFE_TOP)
    p = profile(low("A", CPU_ID), low("B", CPU_ID), low("C", CPU_ID), low("G", GPU_ID))
    found = judge(heat(cpu={"hot": 83}, gpu={"hot": 80}), p, HIGH)
    assert [c["curve"] for c in found.changes] == ["A", "G", "B", "C"] and found.hot == ["cpu", "gpu"]


async def test_a_change_he_skipped_takes_no_other_s_place(session, db, agent, sent):
    def low(name, sensor):
        return curve(name, sensor, (40, 30), (80, 50), *SAFE_TOP)
    agent.configs["high_performance"] = config(low("A", CPU_ID), low("B", CPU_ID), low("C", CPU_ID), low("G", GPU_ID))
    await switched(db, "high_performance", 200)
    await settled(db, 180, cpu=(83, 90, 97))
    state = await fan_check.look(session, NOW - timedelta(minutes=60))
    assert [c["curve"] for c in state["advice"][0]["changes"]] == ["A", "B", "C"]
    await fan_check.answer_advice(session, "high_performance", False, NOW - timedelta(minutes=60))
    await ran(db, 50, 40, (83, 90, 97), (80, 260, 98))
    state = await fan_check.look(session, NOW)
    new = state["advice"][-1]
    assert [c["curve"] for c in new["changes"]] == ["G"]
    assert len(new["why"]) == 1 and new["why"][0].startswith("The GPU stayed at 80°C under load")


async def test_what_was_only_in_case_gives_way_to_what_was_measured(session, db, agent, sent):
    agent.configs["normal"] = config(curve("CPU", CPU_ID, (40, 25), (100, 40)), GPU_CURVE)
    state = await fan_check.look(session, NOW - timedelta(minutes=100))
    assert state["advice"][0]["hot"] == ["cpu, early"]
    await switched(db, "normal", 95)
    await settled(db, 90, cpu=(85, 90, 97))
    state = await fan_check.look(session, NOW)
    assert [(a["state"], a["hot"]) for a in state["advice"]] == [("replaced", ["cpu, early"]), ("open", ["cpu"])]
    assert "stayed at 85°C" in state["advice"][1]["why"][0] and len(state["to_send"]) == 1
    assert len((await fan_check.look(session, NOW))["advice"]) == 2


def test_a_pump_is_no_fan():
    """At full speed it says nothing about how much air there is."""
    slow, water = curve("CPU", CPU_ID, (40, 25), (100, 40)), curve("Pump", CPU_ID, (30, 100), (90, 100))
    p = profile(slow, water, fans=[fan("Top", "CPU"), fan("AIO Pump", "Pump")])
    assert [(c["curve"], c["to"]) for c in judge(heat(), p, QUIET).changes] == [("CPU", 90)]
    full = profile(curve("CPU", CPU_ID, (40, 30), (80, 60), *SAFE_TOP), water, fans=[fan("Top", "CPU"), fan("AIO Pump", "Pump")])
    assert [c["curve"] for c in judge(heat(cpu={"hot": 84}), full, HIGH).changes] == ["CPU"]


async def test_a_minute_with_no_reading_ends_no_hot_spell(session, db, agent):
    await switched(db, "normal", 100)
    await ran(db, 90, 88, cpu=(84, 90, 97))
    await db.execute("delete from machine_readings where sensor = $1 and extract(minute from taken_at)::int % 4 = 0", CPU)
    state = await fan_check.look(session, NOW)
    assert state["profiles"]["normal"]["figures"]["cpu"]["hot_minutes"] > 50


async def test_heat_from_before_the_switch_doesn_t_count(session, db, agent):
    """Quiet Build may run at 82°C, and the water takes some minutes to cool down after it."""
    await ran(db, 300, 300, cpu=(70, 40, 40))
    for ago in (290, 190, 90):
        await switched(db, "quiet_build", ago + 30)
        await switched(db, "normal", ago)
        await db.execute("update machine_readings set value = 82 where sensor = $1 and taken_at between $2 and $3",
                         CPU, NOW - timedelta(minutes=ago + 20), NOW - timedelta(minutes=ago - 6))
    state = await fan_check.look(session, NOW)
    assert state["profiles"]["normal"]["figures"]["cpu"]["hot_minutes"] == 0 and state["advice"] == []


async def test_a_short_visit_to_another_profile_ends_the_run(session, db, agent):
    """Twelve minutes, one of another profile and twelve more aren't 24 of the same."""
    await switched(db, "normal", 300)
    await switched(db, "quiet_build", 88)
    await switched(db, "normal", 87)
    await ran(db, 100, 24, cpu=(85, 90, 97))
    state = await fan_check.look(session, NOW)
    # Four settled minutes before it, and three after: 16 if they were one run
    assert state["profiles"]["normal"]["figures"]["cpu"]["hot_minutes"] == 0


async def test_each_minute_counts_for_the_profile_that_was_on(session, db, agent):
    await switched(db, "normal", 400)
    await switched(db, "high_performance", 100, kind="machine.control")
    await settled(db, 300)
    await ran(db, 95, 40, cpu=(85, 90, 97))
    state = await fan_check.look(session, NOW)
    assert state["profiles"]["normal"]["figures"]["cpu"]["load_c"] == 71
    assert state["profiles"]["high_performance"]["figures"]["cpu"]["load_c"] == 85
    assert state["profiles"]["quiet_build"]["minutes"] == 0


async def test_readings_from_before_the_curves_were_saved_don_t_count(session, db, agent):
    await switched(db, "normal", 400)
    await settled(db, 300, cpu=(86, 90, 97))
    agent.configs["normal"]["saved_at"] = (NOW - timedelta(minutes=20)).isoformat()
    state = await fan_check.look(session, NOW)
    assert state["profiles"]["normal"]["verdict"] == "watching" and not state["advice"]


async def test_short_or_broken_loads_say_nothing(session, db, agent):
    await switched(db, "normal", 600)
    for start in range(500, 100, -40):
        await ran(db, start, 9, cpu=(79, 90, 97), gpu=(77, 260, 98))  # then the PC is off a while
    state = await fan_check.look(session, NOW)
    assert state["profiles"]["normal"]["figures"]["cpu"]["load_minutes"] == 0


async def test_a_config_fan_control_started_with_is_the_one_in_use(session, db, agent):
    await switched(db, "high_performance", 300)
    # Windows started 100 minutes ago, and Fan Control with what it had written down when it closed
    agent.last_closed = {"config": "normal", "at": (NOW - timedelta(minutes=500)).isoformat()}
    agent.booted_at = (NOW - timedelta(minutes=100)).isoformat()
    state = await fan_check.look(session, NOW)
    shown = await fan_check.overview_now(session)
    assert shown["active"]["profile"] == "normal" and len(state["noticed"]) == 1
    assert len((await fan_check.look(session, NOW))["noticed"]) == 1
    # A switch made since is newer than that
    await switched(db, "quiet_build", 50)
    await fan_check.look(session, NOW)
    assert (await fan_check.overview_now(session))["active"]["profile"] == "quiet_build"


async def test_an_older_agent_and_a_silent_one(session, db, agent, sent):
    agent.status = 404
    state = await fan_check.look(session, NOW)
    assert "older version" in state["problem"] and state["profiles"] == {}
    agent.status = 200
    assert (await fan_check.look(session, NOW))["problem"] is None
    agent.status = 503
    state = await fan_check.look(session, NOW)
    assert "as APEX last read them" in state["problem"] and len(state["profiles"]) == 4


async def test_a_config_that_can_t_be_read(session, db, agent):
    agent.configs["normal"] = {"error": "normal.json isn't JSON"}
    await switched(db, "normal", 200)
    await settled(db, 180, cpu=(85, 90, 97))
    state = await fan_check.look(session, NOW)
    assert "can't read this profile's curves" in state["advice"][0]["changes"][0]["text"]
    shown = fan_check.overview(state, None)
    assert shown["profiles"][0]["summary"] == "Its curves can't be read: normal.json isn't JSON"


async def test_a_load_that_never_comes_up_is_offered_once_and_never_started(session, db, agent, sent):
    await switched(db, "normal", 7 * 24 * 60)
    for days in (6, 4, 2):
        await ran(db, days * 24 * 60, 120)
    await fan_check.look(session, NOW)
    await fan_check.send_waiting(session, NOW)
    assert len(sent) == 1 and "• Normal: the CPU and the GPU under heavy load" in sent[0]
    assert "/mode normal, then run a CPU benchmark such as Cinebench" in sent[0]
    await fan_check.look(session, NOW)
    await fan_check.send_waiting(session, NOW)
    assert len(sent) == 1
    assert set(agent.asked) == {("GET", "/fans")}


async def test_it_waits_while_he_games_and_at_night(session, db, agent, sent, monkeypatch):
    await switched(db, "high_performance", 200)
    await settled(db, 180)
    await fan_check.look(session, NOW)
    await db.execute("insert into gpu_presence (source, level, until) values ('morpheus', 'gaming', $1)",
                     NOW + timedelta(minutes=3))
    await fan_check.send_waiting(session, NOW)
    assert not sent
    await db.execute("delete from gpu_presence")
    monkeypatch.undo()
    assert not fan_check.may_send(datetime(2027, 1, 2, 9, tzinfo=timezone.utc))   # 3 AM in Chicago
    assert fan_check.may_send(datetime(2027, 1, 2, 18, tzinfo=timezone.utc))      # noon


async def test_a_message_that_failed_goes_out_later_on_the_same_request(session, db, agent, sent):
    await switched(db, "high_performance", 200)
    await settled(db, 180)
    await fan_check.look(session, NOW)
    sent.ok = False
    assert await fan_check.send_waiting(session, NOW) == 1
    await fan_check.look(session, NOW)
    sent.ok = True
    assert await fan_check.send_waiting(session, NOW) == 0 and len(sent) == 2
    assert await db.fetchval("select count(*) from approval_requests where type = $1", fan_check.TELL_TYPE) == 1
    assert (await fan_check.load_state(session))["to_send"] == []


@pytest.mark.parametrize("paused", [False, True])
async def test_answered_while_its_message_was_being_filed(session, db, agent, sent, monkeypatch, paused):
    await db.execute("insert into control_state (id, paused) values (1, $1) on conflict (id) do update set paused = $1",
                     paused)
    await hot(session, db)
    from src import approvals
    create = approvals.create

    async def slow_create(*args, **kw):
        req = await create(*args, **kw)
        await fan_check.answer_advice(session, "quiet_build", done=False, now=NOW)
        await session.refresh(req)
        return req
    monkeypatch.setattr(approvals, "create", slow_create)
    assert await fan_check.send_waiting(session, NOW) == 0
    assert not sent and not (await fan_check.load_state(session))["to_send"]
    found = await db.fetchrow("select status, outcome, outcome_by from approval_requests where type = $1",
                              fan_check.TELL_TYPE)
    assert tuple(found) == (("cancelled", None, None) if paused else ("approved", "ok", "sentinel (not counted)"))
    await db.execute("update control_state set paused = false")


async def test_while_paused_austin_s_notice_is_the_message(session, db, agent, sent):
    await db.execute("insert into control_state (id, paused) values (1, true) on conflict (id) do update set paused = true")
    await switched(db, "high_performance", 200)
    await settled(db, 180)
    await fan_check.look(session, NOW)
    await fan_check.send_waiting(session, NOW)
    assert not sent
    assert await db.fetchval("select status from approval_requests where type = $1", fan_check.TELL_TYPE) == "pending"
    await db.execute("update control_state set paused = false")


async def test_a_notice_that_never_went_out_isn_t_forgotten(session, db, agent, sent):
    agent.configs["normal"] = config(curve("CPU", CPU_ID, (40, 25), (100, 40)), GPU_CURVE)
    await db.execute("insert into control_state (id, paused) values (1, true) on conflict (id) do update set paused = true")
    await fan_check.look(session, NOW)
    for _ in range(2):
        assert await fan_check.send_waiting(session, NOW) == 0
    assert [r["status"] for r in await db.fetch("select status from approval_requests")] == ["pending"]
    # It expired unseen: filed again
    await db.execute("update approval_requests set status = 'expired'")
    await fan_check.send_waiting(session, NOW)
    found = await db.fetch("select id, status from approval_requests order by number")
    assert [r["status"] for r in found] == ["expired", "pending"] and not sent
    # And made meanwhile: no notice about it any more
    agent.configs["normal"] = config(curve("CPU", CPU_ID, (40, 25), (84, 90), (100, 90)), GPU_CURVE)
    await fan_check.look(session, NOW)
    assert await db.fetchval("select status from approval_requests where id = $1", found[1]["id"]) == "cancelled"
    await db.execute("update control_state set paused = false")


async def test_the_job(db, agent, sent, monkeypatch):
    assert await fan_check.run_job() is None
    monkeypatch.setattr(get_settings(), "fan_check", False)
    assert await fan_check.run_job() == "skipped"
    from src.scheduler.jobs import JOBS
    assert "fan-check" in {job.id for job in JOBS}


async def test_the_command_saves_and_sends_nothing(db, agent, sent, capsys):
    await switched(db, "high_performance", 200)
    await settled(db, 180, cpu=(85, 90, 97))
    assert await fan_check._main() == 0
    out = capsys.readouterr().out
    assert "On now: High Performance" in out and 'Curve "CPU"' in out and "Nothing was saved or sent." in out
    assert not sent and await db.fetchval("select count(*) from events where kind = $1", fan_check.KIND) == 0


# ── The page and Austin ───────────────────────────────────────────

async def hot(session, db):
    await switched(db, "quiet_build", 200)
    await settled(db, 180, cpu=(85, 90, 97))
    await fan_check.look(session, NOW)


async def test_the_page_s_answer_and_a_skip(client, session, db, agent, sent):
    await hot(session, db)
    got = (await client.get("/api/machine/fans")).json()
    assert [p["name"] for p in got["profiles"]] == ["normal", "quiet_build", "covert_sleep", "high_performance"]
    assert got["active"]["label"] == "Quiet Build" and got["advice"][0]["state"] == "open"
    res = await client.post("/api/machine/fans/quiet_build", json={"done": False})
    assert res.status_code == 200 and res.json()["advice"][0]["state_words"] == "Skipped"
    assert (await client.post("/api/machine/fans/quiet_build", json={"done": False})).status_code == 404
    assert (await client.post("/api/machine/fans/nope", json={"done": True})).status_code == 404
    # Not said again for these curves, nor sent when it hadn't gone out yet
    await fan_check.look(session, NOW)
    await fan_check.send_waiting(session, NOW)
    assert not sent and (await client.get("/api/machine/fans")).json()["profiles"][1]["verdict"] == "skipped"


async def test_done_by_hand_starts_a_new_look(client, session, db, agent, sent):
    await hot(session, db)
    got = (await client.post("/api/machine/fans/quiet_build", json={"done": True})).json()
    assert got["advice"][0]["state"] == "made" and got["advice"][0]["checking"]
    state = await fan_check.look(session, NOW + timedelta(seconds=30))
    assert state["profiles"]["quiet_build"]["verdict"] == "watching" and len(state["advice"]) == 1


async def replaced(session, db):
    """The open change, and the one that took its place before its own message went out."""
    await hot(session, db)
    await fan_check.send_waiting(session, NOW)
    state = await fan_check.load_state(session)
    old = state["advice"][-1]
    new = old | {"id": str(uuid.uuid4()), "at": NOW.isoformat()}
    fan_check._close(old, "replaced", NOW)
    state["advice"].append(new)
    fan_check._say(state, "change", ["quiet_build"], "newer", NOW)
    await fan_check._keep(session, state)
    return old, new


async def test_an_answer_to_the_one_before_changes_nothing(client, session, db, agent, sent):
    old, new = await replaced(session, db)
    res = await client.post("/api/machine/fans/quiet_build", json={"done": False, "advice_id": old["id"]})
    assert res.status_code == 409 and "newer change for Quiet Build" in res.json()["detail"]
    state = await fan_check.load_state(session)
    assert state["advice"][-1]["state"] == "open" and [m["text"] for m in state["to_send"]] == ["newer"]
    res = await client.post("/api/machine/fans/quiet_build", json={"done": False, "advice_id": new["id"]})
    assert res.status_code == 200 and not (await fan_check.load_state(session))["to_send"]


async def test_austin_shows_the_newer_one_before_it_takes_an_answer(bot, session, db, agent, sent):  # noqa: F811
    await replaced(session, db)
    said = await send(bot, "/fans skip quiet")
    assert "There is a newer change for Quiet Build by now:" in said and '1. Curve "CPU"' in said
    assert (await fan_check.load_state(session))["advice"][-1]["state"] == "open"
    assert (await send(bot, "/fans skip quiet")).startswith("Skipped.")


async def test_nobody_reads_it_without_signing_in(anon):
    assert (await anon.get("/api/machine/fans")).status_code == 401
    assert (await anon.post("/api/machine/fans/look")).status_code == 401


async def test_only_hunter_answers(anon, client, session, db, agent, sent):
    from tests.conftest import INTERNAL_KEY, MORPHEUS_KEY
    await hot(session, db)
    for key, status in ((INTERNAL_KEY, 403), (MORPHEUS_KEY, 401)):
        res = await anon.post("/api/machine/fans/quiet_build", json={"done": True}, headers={"X-Bot-Auth": key})
        assert res.status_code == status


async def test_austin_s_fans(bot, client, session, db, agent, sent):  # noqa: F811
    assert "On now" not in await send(bot, "/fans")
    await hot(session, db)
    said = await send(bot, "/fans")
    assert "On now: Quiet Build" in said and "Quiet Build: There is a change to make. Under load: CPU 85°C, GPU 70°C." in said
    assert '1. Curve "CPU"' in said
    assert "Usage" in await send(bot, "/fans done") and "Usage" in await send(bot, "/fans paint quiet")
    assert await send(bot, "/fans skip quiet") == ("Skipped. I won't suggest that again for Quiet Build until its "
                                                   "curves change.")
    assert "No open change for Quiet Build" in await send(bot, "/fans done quiet build")
    assert "Last changes:\n• Quiet Build: Skipped." in await send(bot, "/fans")


async def test_nothing_looked_at_yet(client):
    got = (await client.get("/api/machine/fans")).json()
    assert got["profiles"] == [] and got["looked_at"] is None and got["enabled"] is True
