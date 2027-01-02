"""The standing watch over the cooling (src/machine/fan_watch.py): what it makes of the last minutes, and
the one message each way that Hunter gets (src/machine/alerts.py)."""
from datetime import timedelta

import pytest

from src.config import get_settings
from src.machine import alerts, collect, fan_check, fan_watch, jobs, store
from src.machine.fan_curves import CPU, GPU
from tests import test_fan_check
from tests.test_fan_check import (  # noqa: F401 (agent, sent and session are fixtures)
    CPU_CURVE, CPU_ID, GPU_CURVE, NOW, agent, config, curve, fan, profile, ran, sent, session, switched)

FAN = "fan.cpu_fan.rpm"
MINE = fan("CPU fan", "CPU", rpm_sensor=FAN)
P = profile(CPU_CURVE, fans=[MINE])
ON = P.fans[0]


def minutes(*values):
    """(rpm, CPU °C) newest first."""
    return [{FAN: rpm, CPU: temp} for rpm, temp in values]


@pytest.mark.parametrize("seen, on, said", [
    (minutes(*[(0, 72)] * 5), ON, 72),
    (minutes(*[(0, 72)] * 5), None, None),                   # no profile known: it may be one that rests
    (minutes(*[(0, 72)] * 4, (900, 72)), ON, None),          # not for long enough yet
    (minutes(*[(0, 72)] * 4), ON, None),
    (minutes(*[(0, 45)] * 5), ON, None),                     # cool: it may rest, and may be broken
    (minutes((900, 45), *[(0, 72)] * 4), ON, 0),             # it turns
])
def test_a_fan_that_stopped(seen, on, said):
    assert fan_watch.stopped(FAN, seen, on, P if on else None) == said


def test_a_fan_fan_control_doesn_t_name():
    """Its speed isn't paired with a fan there: it may be one whose curve lets it stand still."""
    at = minutes(*[(0, 62)] * 5)
    rests = profile(CPU_CURVE, curve("Case", CPU_ID, (65, 0), (80, 60)), fans=[fan("Top", "CPU"), fan("Case", "Case")])
    never = profile(CPU_CURVE, fans=[fan("Top", "CPU")])
    assert fan_watch.stopped(FAN, at, None, rests) is None and fan_watch.stopped(FAN, at, None, never) == 62


def test_a_fan_that_fan_control_doesn_t_drive():
    """Every fan of the profile has its own speed sensor, and this isn't one of them: the board's."""
    paired = profile(CPU_CURVE, fans=[fan("Top", "CPU", rpm_sensor="fan.top.rpm")])
    assert fan_watch.stopped(FAN, minutes(*[(0, 62)] * 5), None, paired) is None


def test_old_minutes_don_t_stand_in_for_new_ones():
    """The card's temperature stopped coming after its fan had sped up."""
    def card(*values):
        return [{fan_watch.GPU_FAN: rpm, **({GPU: temp} if temp else {})} for rpm, temp in values]
    before = [(1000, 75)] * 3 + [(1000, 55)] * 5
    assert fan_watch.slow(fan_watch.GPU_FAN, card(*[(1900, None)] * 3, *before), None, None) is None
    assert fan_watch.slow(fan_watch.GPU_FAN, card(*[(1900, 75)] * 3, *before), None, None) == 0
    assert fan_watch.slow(fan_watch.GPU_FAN, card(*[(1900, None)] * 2, *before), None, None) is None


def test_a_fan_its_curve_lets_rest_has_not_stopped():
    rests = profile(curve("CPU", CPU_ID, (74, 0), (75, 60)), fans=[MINE])
    assert fan_watch.stopped(FAN, minutes(*[(0, 72)] * 5), rests.fans[0], rests) is None
    assert fan_watch.stopped(FAN, minutes(*[(0, 76)] * 5), rests.fans[0], rests) == 76


def test_a_trigger_curve_keeps_its_idle_speed_on_the_way_up():
    """Between its two temperatures it runs at either speed, and APEX can't tell which."""
    for idle, said in ((0, None), (30, 64)):
        trigger = profile(curve("CPU", CPU_ID, (50, idle), (75, 70)) | {"kind": "trigger"}, fans=[MINE])
        assert fan_watch.stopped(FAN, minutes(*[(0, 64)] * 5), trigger.fans[0], trigger) == said
    unknown = profile(curve("CPU", CPU_ID) | {"kind": "other"}, fans=[MINE])
    assert fan_watch.stopped(FAN, minutes(*[(0, 64)] * 5), unknown.fans[0], unknown) is None


@pytest.mark.parametrize("now, said", [
    ((900, 84), 84), ((960, 84), 84), ((1400, 84), 0),
    ((900, 65), None),   # not much more is asked of it at 65°C
    ((0, 84), None),     # stopped: said as that
])
def test_a_fan_that_doesn_t_speed_up(now, said):
    assert fan_watch.slow(FAN, minutes(*[now] * 3, *[(900, 50)] * 10), ON, P) == said


def test_the_graphics_card_s_own_fan_needs_no_profile():
    def card(*values):
        return [{fan_watch.GPU_FAN: rpm, GPU: temp} for rpm, temp in values]
    assert fan_watch.stopped(fan_watch.GPU_FAN, card(*[(0, 70)] * 5), None, None) == 70
    assert fan_watch.stopped(fan_watch.GPU_FAN, card(*[(0, 55)] * 5), None, None) is None  # they rest when cool
    assert fan_watch.slow(fan_watch.GPU_FAN, card(*[(1000, 75)] * 3, *[(1000, 55)] * 5), None, None) == 75
    assert fan_watch.slow(fan_watch.GPU_FAN, card(*[(1900, 75)] * 3, *[(1000, 55)] * 5), None, None) == 0


def test_hotter_than_usual():
    def steady(temp, watts=85, n=12):
        return [fan_check.Minute(NOW + timedelta(minutes=i), "normal", {CPU: temp}, {"cpu": watts}, {})
                for i in range(n)]
    usual = {"cpu:4": 68.0}
    assert fan_watch.warmer("cpu", steady(79), usual) == 79
    assert fan_watch.warmer("cpu", steady(74), usual) == 0
    assert fan_watch.warmer("cpu", steady(79, watts=120), usual) is None  # never seen at that much work
    assert fan_watch.warmer("cpu", steady(79, n=6), usual) is None
    # At so little work a stopped pump barely shows: no proof that it runs
    assert fan_watch.warmer("cpu", steady(42, watts=20), usual | {"cpu:1": 41.0}) is None
    assert fan_watch.warmer("cpu", [], usual) is None


def test_the_profile_the_mode_should_have():
    listed = {"normal", "quiet_build"}

    def wrong(*switches, mode="quiet_build"):
        return fan_watch.wrong_profile(mode, [{"profile": p, "how": how} for p, how in switches], listed)
    assert wrong(("quiet_build", "mode"))["quiet_build"] == 0
    assert wrong(("quiet_build", "mode"), ("normal", "files"))["quiet_build"] == 1
    assert wrong(("normal", "mode"))["quiet_build"] == 1                                # the mode ran without its fans
    assert wrong(("quiet_build", "mode"), ("normal", "hand"))["quiet_build"] == 0     # he asked for that
    assert wrong(("normal", "mode"), mode="covert_sleep")["covert_sleep"] == 0          # not set up yet
    assert wrong((None, "unsure"))["quiet_build"] == 0      # a switch that failed: he was told
    assert sum(wrong(mode=None).values()) == sum(wrong().values()) == 0


# ── With the readings ─────────────────────────────────────────────

@pytest.fixture(autouse=True)
def fans_anew():
    global NOW
    NOW = test_fan_check.NOW = store.now().replace(second=0, microsecond=0)
    fan_watch._turning = fan_watch._unused = None
    yield
    fan_watch._turning = fan_watch._unused = None


async def turned(db, *sensors):
    for sensor in sensors:
        await db.execute(
            "insert into machine_readings_hourly (sensor, hour, source, min_value, max_value, avg_value, samples) "
            "values ($1, date_trunc('hour', now()) - interval '5 hours', 'windows', 0, 1500, 900, 60)", sensor)


async def watched(session):
    return {r.sensor: r.value for r in await fan_watch.watch(session, NOW)}


async def test_all_is_well(session, db, agent):
    await turned(db, FAN)
    await switched(db, "normal", 100)
    agent.configs["normal"] = config(CPU_CURVE, GPU_CURVE, fans=[MINE, fan("Side", "GPU")])
    await ran(db, 90, 91, **{FAN: 900, "fan_control.running": 1, "fan.empty.rpm": 0})
    await fan_check.look(session, NOW)
    got = await watched(session)
    assert set(got.values()) == {0} and {
        "watch.stopped.cpu_fan.at_c", "watch.slow.cpu_fan.at_c", "watch.silent.gpu.for_min",
        "watch.silent.windows.for_min", "watch.silent.cpu.for_min", "watch.silent.fan.cpu_fan.for_min",
        "watch.fan_control.closed", "watch.profile.normal.wrong"} <= set(got)
    assert not any("empty" in sensor for sensor in got)  # a header with nothing on it
    for sensor in got:
        assert collect.OWN_SENSORS.match(sensor)          # nobody else may send these
        assert sum(bool(rule.pattern().match(sensor)) for rule in alerts.RULES) == 1


async def test_nothing_is_known_on_a_new_pc(session, db, monkeypatch):
    monkeypatch.setattr(get_settings(), "apex_morpheus_key", "")
    assert await watched(session) == {}


async def test_a_sensor_or_windows_going_silent(session, db, agent):
    await turned(db, FAN)
    await ran(db, 60, 61)
    await db.execute("insert into machine_readings (taken_at, source, sensor, value) "
                     "select now() - make_interval(mins => m), 'windows', $1, 900 from generate_series(25, 60) m", FAN)
    got = await watched(session)
    assert got["watch.silent.fan.cpu_fan.for_min"] >= 24 and got["watch.silent.cpu.for_min"] == 0
    assert "watch.stopped.cpu_fan.at_c" not in got
    # The whole Windows side: one thing is said, not one for each of its sensors
    await db.execute("delete from machine_readings where source = 'windows' and taken_at > $1",
                     NOW - timedelta(minutes=15))
    got = await watched(session)
    assert got["watch.silent.windows.for_min"] >= 15
    assert got["watch.silent.cpu.for_min"] == got["watch.silent.fan.cpu_fan.for_min"] == 0
    # After the PC woke up, nothing was there to send: not silence
    await db.execute("delete from machine_readings where taken_at between $1 and $2",
                     NOW - timedelta(minutes=14), NOW - timedelta(minutes=5))
    assert not any(s.startswith("watch.silent") for s in await watched(session))


TOP = "fan.top.rpm"  # one only Fan Control sees


@pytest.fixture
async def top(session, agent):
    """The agent's list of such fans, as the last look at it kept it."""
    agent.own_fans = [TOP]
    await fan_check.look(session, NOW)


async def sent_by_fan_control(db, first, last, speeds):
    """What the agent sends of Fan Control from first to last minutes ago: speeds 1 with the fan's, 0
    without, None while it is closed."""
    values = {"fan_control.running": float(speeds is not None)} | ({} if speeds is None else {"fan_control.speeds": speeds}) \
        | ({TOP: 800} if speeds else {})
    for sensor, value in values.items():
        await db.execute("insert into machine_readings (taken_at, source, sensor, value) select now() - "
                         "make_interval(mins => m), 'windows', $1, $2 from generate_series($3::int, $4::int) m",
                         sensor, float(value), last, first)


async def test_fan_control_s_speeds_going_silent_is_one_thing(session, db, agent, top):
    await turned(db, FAN, TOP)
    await ran(db, 60, 61, **{FAN: 900})
    await sent_by_fan_control(db, 60, 21, 1)
    await sent_by_fan_control(db, 20, 0, 0)
    got = await watched(session)
    assert got["watch.silent.fan_speeds.for_min"] >= 20
    assert got["watch.silent.fan.top.for_min"] == got["watch.silent.fan.cpu_fan.for_min"] == 0
    assert "watch.stopped.top.at_c" not in got  # silent is not stopped
    for sensor in got:
        assert sum(bool(rule.pattern().match(sensor)) for rule in alerts.RULES) == 1


async def test_a_board_fan_that_goes_silent_with_them_is_still_said(session, db, agent, top):
    await turned(db, FAN, TOP)
    await ran(db, 60, 61)
    await sent_by_fan_control(db, 60, 21, 1)
    await sent_by_fan_control(db, 20, 0, 0)
    await db.execute("insert into machine_readings (taken_at, source, sensor, value) "
                     "select now() - make_interval(mins => m), 'windows', $1, 900 from generate_series(21, 60) m", FAN)
    got = await watched(session)
    assert got["watch.silent.fan.cpu_fan.for_min"] >= 20 and got["watch.silent.fan_speeds.for_min"] >= 20
    assert got["watch.silent.fan.top.for_min"] == 0


async def test_closed_fan_control_is_said_as_that_and_it_has_time_to_start(session, db, agent, top):
    await turned(db, TOP)
    await ran(db, 60, 61)
    await sent_by_fan_control(db, 60, 31, 1)
    await sent_by_fan_control(db, 30, 0, None)
    got = await watched(session)
    assert got["watch.fan_control.closed"] == 1
    assert got["watch.silent.fan_speeds.for_min"] == got["watch.silent.fan.top.for_min"] == 0
    # Open again for 3 minutes, and its speeds aren't there yet
    await db.execute("delete from machine_readings where sensor like 'fan_control%' and taken_at > $1", NOW - timedelta(minutes=4))
    await sent_by_fan_control(db, 3, 0, 0)
    got = await watched(session)
    assert got["watch.fan_control.closed"] == got["watch.silent.fan_speeds.for_min"] == 0


async def test_a_fan_whose_speed_comes_a_moment_later_isn_t_silent(session, db, agent, top):
    """Open again after half an hour closed: one fan gives its speed already, the other not yet."""
    await turned(db, TOP)
    await ran(db, 60, 61)
    await sent_by_fan_control(db, 60, 31, 1)
    await sent_by_fan_control(db, 30, 3, None)
    await sent_by_fan_control(db, 2, 0, 1)
    await db.execute("delete from machine_readings where sensor = $1 and taken_at > $2", TOP, NOW - timedelta(minutes=20))
    got = await watched(session)
    assert got["watch.silent.fan.top.for_min"] == got["watch.silent.fan_speeds.for_min"] == 0


async def test_one_of_its_fans_going_silent_is_said_of_that_one(session, db, agent, top):
    await turned(db, TOP)
    await ran(db, 60, 61)
    await sent_by_fan_control(db, 60, 0, 1)
    await db.execute("delete from machine_readings where sensor = $1 and taken_at > $2", TOP, NOW - timedelta(minutes=15))
    got = await watched(session)
    assert got["watch.silent.fan.top.for_min"] >= 14 and got["watch.silent.fan_speeds.for_min"] == 0


async def test_without_fan_control_s_speeds_nothing_is_said_of_them(session, db, agent):
    await ran(db, 60, 61, **{"fan_control.running": 1, "fan_control.speeds": 0})
    assert "watch.silent.fan_speeds.for_min" not in await watched(session)


async def test_plugs_with_nothing_on_them(client, db):
    await db.execute("insert into machine_readings_hourly (sensor, hour, source, min_value, max_value, avg_value, samples) "
                     "select s, date_trunc('hour', now()) - make_interval(hours => h), 'windows', 0, "
                     "case when s = 'fan.stopped.rpm' and h = 29 then 900 else 0 end, 0, 60 "
                     "from unnest(array['fan.empty.rpm', 'fan.stopped.rpm', 'fan.just_plugged_in.rpm', 'gpu0.fan.rpm']) s, "
                     "generate_series(1, 30) h")
    for sensor, value in (("fan.empty.rpm", 0), ("fan.stopped.rpm", 0), ("fan.just_plugged_in.rpm", 850),
                          ("fan.new_pc.rpm", 0), ("gpu0.fan.rpm", 0)):
        await db.execute("insert into machine_readings (source, sensor, value) values ('windows', $1, $2)", sensor, float(value))
    body = (await client.get("/api/machine/now")).json()
    assert body["unused_fans"] == ["fan.empty.rpm"] and len(body["sensors"]) == 5
    # It turned for a while since, and stands still again: no empty plug
    await db.execute("insert into machine_readings (taken_at, source, sensor, value) "
                     "values (now() - interval '20 minutes', 'windows', 'fan.empty.rpm', 700)")
    assert (await client.get("/api/machine/now")).json()["unused_fans"] == []


async def test_a_fan_only_fan_control_sees_is_no_empty_plug(client, db, top):
    """One with nothing on it has no speed there, so one that reads 0 all day is a fan that rests, or is broken."""
    for sensor in (TOP, "fan.empty.rpm"):
        await db.execute("insert into machine_readings_hourly (sensor, hour, source, min_value, max_value, avg_value, samples) "
                         "select $1, date_trunc('hour', now()) - make_interval(hours => h), 'windows', 0, 0, 0, 60 "
                         "from generate_series(1, 30) h", sensor)
        await db.execute("insert into machine_readings (source, sensor, value) values ('windows', $1, 0)", sensor)
    assert (await client.get("/api/machine/now")).json()["unused_fans"] == ["fan.empty.rpm"]


async def test_the_hours_not_summed_up_yet_count_too(client, db):
    """The hourly job is five hours behind, and the fan turned three and a half hours ago."""
    await db.execute("insert into machine_readings_hourly (sensor, hour, source, min_value, max_value, avg_value, samples) "
                     "select 'fan.side.rpm', date_trunc('hour', now()) - make_interval(hours => h), 'windows', 0, 0, 0, 60 "
                     "from generate_series(5, 40) h")
    await db.execute("insert into machine_readings (taken_at, source, sensor, value) values "
                     "(now() - interval '210 minutes', 'windows', 'fan.side.rpm', 800), (now(), 'windows', 'fan.side.rpm', 0)")
    assert (await client.get("/api/machine/now")).json()["unused_fans"] == []


async def test_after_a_gap_the_minutes_count_again(session, db, agent):
    """Four minutes of standing still before the PC slept and one after it aren't five in a row."""
    await turned(db, FAN)
    await on_normal(session, db, agent)
    await ran(db, 40, 5, cpu=(72, 85, 95), **{FAN: 0})
    await ran(db, 0, 1, cpu=(72, 85, 95), **{FAN: 0})
    assert (await watched(session))["watch.stopped.cpu_fan.at_c"] == 0
    await ran(db, 5, 5, cpu=(72, 85, 95), **{FAN: 0})
    assert (await watched(session))["watch.stopped.cpu_fan.at_c"] == 72


async def test_closed_fan_control_s_curves_ask_nothing(session, db, agent):
    """The board decides then, and may well stop a fan."""
    await turned(db, FAN)
    await on_normal(session, db, agent)
    await ran(db, 30, 31, cpu=(72, 85, 95), **{FAN: 0, "fan_control.running": 1})
    assert (await watched(session))["watch.stopped.cpu_fan.at_c"] == 72
    await db.execute("update machine_readings set value = 0 where sensor = 'fan_control.running'")
    got = await watched(session)
    assert got["watch.stopped.cpu_fan.at_c"] == 0 and got["watch.fan_control.closed"] == 1
    # Open again for three minutes: what the board did before says nothing
    await db.execute("update machine_readings set value = 1 where sensor = 'fan_control.running' and taken_at > $1",
                     NOW - timedelta(minutes=3))
    got = await watched(session)
    assert got["watch.stopped.cpu_fan.at_c"] == 0 and got["watch.fan_control.closed"] == 0


async def test_new_curves_aren_t_held_against_old_speeds(session, db, agent):
    await turned(db, FAN)
    await on_normal(session, db, agent)
    agent.configs["normal"] = config(curve("CPU", CPU_ID, (40, 0), (80, 0), (84, 90)), GPU_CURVE, fans=[MINE])
    await fan_check.look(session, NOW - timedelta(minutes=20))
    await ran(db, 19, 20, cpu=(72, 85, 95), **{FAN: 0})
    assert (await watched(session))["watch.stopped.cpu_fan.at_c"] == 0
    agent.configs["normal"] = config(CPU_CURVE, GPU_CURVE, fans=[MINE],
                                     saved_at=(NOW - timedelta(minutes=3)).isoformat())
    await fan_check.look(session, NOW)
    assert (await watched(session))["watch.stopped.cpu_fan.at_c"] == 0


async def test_without_the_agent_s_key_there_is_no_watch(db, agent, sent, rounds, monkeypatch):
    await ran(db, 30, 30)
    count = "select count(*) from machine_readings where sensor like 'watch.%'"
    with monkeypatch.context() as without:
        without.setattr(get_settings(), "apex_morpheus_key", "")
        await rounds(cpu__temp_c=50)
    assert await db.fetchval(count) == 0
    await rounds(cpu__temp_c=50)
    assert await db.fetchval(count) > 0


async def test_an_unseen_pump_or_fan_shows_as_heat(session, db, agent):
    await switched(db, "normal", 600)
    await ran(db, 500, 200, cpu=(66, 85, 95))
    await ran(db, 300, 280)
    await ran(db, 20, 21, cpu=(79, 86, 95))
    await fan_check.look(session, NOW)
    got = await watched(session)
    assert got["watch.warm.cpu.at_c"] == 79 and got["watch.warm.gpu.at_c"] == 0
    # While that is open, the fault doesn't become what is usual
    before = (await fan_check.load_state(session))["profiles"]["normal"]["usual"]
    await db.execute("insert into machine_alerts (id, rule, sensor, severity, threshold, value, peak) values "
                     "(gen_random_uuid(), 'fans_warm', 'watch.warm.cpu.at_c', 'warning', 0, 79, 79)")
    await db.execute("update machine_readings set value = 79 where sensor = $1", CPU)
    await fan_check.look(session, NOW)
    assert (await fan_check.load_state(session))["profiles"]["normal"]["usual"] == before


# ── The messages ──────────────────────────────────────────────────

@pytest.fixture
def rounds(db, monkeypatch, sent):  # noqa: F811
    """One round of the machine-readings job, with what Windows sends in that minute."""
    async def nothing(disks):
        from src.machine.sensors import Reading
        return [Reading(GPU, 45, "nvidia")], []
    monkeypatch.setattr(jobs, "collect", nothing)

    async def run(**values):
        for sensor, value in values.items():
            await db.execute("insert into machine_readings (source, sensor, value) values ('windows', $1, $2)",
                             sensor.replace("__", "."), float(value))
        await jobs.take_readings()
    return run


async def on_normal(session, db, agent):
    """Normal has been on for a while, and the check has read its curves."""
    await switched(db, "normal", 100)
    agent.configs["normal"] = config(CPU_CURVE, GPU_CURVE, fans=[MINE])
    await fan_check.look(session, NOW)


async def earlier(db, minutes):
    """Moves every reading back, as if that many minutes went by."""
    await db.execute("update machine_readings set taken_at = taken_at - make_interval(mins => $1)", minutes)


async def test_a_stopped_fan_is_said_once_and_once_when_it_turns_again(session, db, agent, sent, rounds):
    await turned(db, FAN)
    await on_normal(session, db, agent)
    for _ in range(5):
        assert not sent
        await rounds(cpu__temp_c=71, fan__cpu_fan__rpm=0)
        await earlier(db, 1)
    assert list(sent) == ["🌀 The cpu fan has stopped, with its temperature at 71°C. Check that it turns and that "
                          "nothing blocks it (watch.stopped.cpu_fan.at_c)"]
    # The PC cools down and the fan still stands: that isn't good news
    for _ in range(4):
        await rounds(cpu__temp_c=45, fan__cpu_fan__rpm=0)
        await earlier(db, 1)
    assert len(sent) == 1
    await rounds(cpu__temp_c=66, fan__cpu_fan__rpm=900)
    assert sent[1:] == ["✅ The cpu fan turns again"]


async def test_a_silent_sensor_isn_t_back_when_the_rest_goes_silent_too(session, db, agent):
    await ran(db, 60, 61)
    await db.execute("delete from machine_readings where sensor = $1 and taken_at > $2", CPU,
                     NOW - timedelta(minutes=30))
    assert (await watched(session))["watch.silent.cpu.for_min"] >= 29
    await db.execute("insert into machine_alerts (id, rule, sensor, severity, threshold, value, peak) values "
                     "(gen_random_uuid(), 'silent_cpu', 'watch.silent.cpu.for_min', 'warning', 0, 29, 29)")
    await db.execute("delete from machine_readings where source = 'windows' and taken_at > $1",
                     NOW - timedelta(minutes=15))
    got = await watched(session)
    assert got["watch.silent.windows.for_min"] >= 14 and got["watch.silent.cpu.for_min"] == 29


async def test_fan_control_closed(db, agent, sent, rounds):
    for _ in range(3):
        await rounds(fan_control__running=0)
        await earlier(db, 1)
    assert len(sent) == 1 and sent[0].startswith("🌀 Fan Control isn't running")
    await rounds(fan_control__running=1)
    await earlier(db, 1)
    await rounds(fan_control__running=1)
    await earlier(db, 1)
    await rounds(fan_control__running=1)
    assert sent[1:] == ["✅ Fan Control runs again"]


async def test_the_cpu_near_its_limit_is_an_alert_of_its_own(db, agent, sent, rounds):
    for _ in range(3):
        await rounds(cpu__temp_c=88)
        await earlier(db, 1)
    assert list(sent) == ["⚠️ CPU temperature is at 88°C: over 86°C for 3 minutes (cpu.temp_c)"]


async def test_every_message_of_the_watch_reads_well():
    from src.db.models import MachineAlert
    for rule in alerts.RULES:
        if rule.sensors.startswith("watch."):
            alert = MachineAlert(rule=rule.id, sensor=rule.sensors.replace("*", "covert_sleep"), value=12, peak=12)
            for text in (alerts.start_text(rule, alert), alerts.end_text(rule, alert)):
                assert "{" not in text and "_sleep mode" not in text and len(text) < 400


async def test_a_watch_that_fails_leaves_the_alerts_working(db, agent, sent, rounds, monkeypatch):
    async def broken(db):
        raise RuntimeError("no")
    monkeypatch.setattr(fan_watch, "watch", broken)
    for _ in range(3):
        with pytest.raises(collect.CollectorError, match="the fan watch failed"):
            await rounds(cpu__temp_c=88)
        await earlier(db, 1)
    assert len(sent) == 1
    monkeypatch.setattr(get_settings(), "fan_check", False)
    await rounds(cpu__temp_c=88)
    assert store  # the job ends well with the watch off
