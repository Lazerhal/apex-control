"""Machine readings (src/machine): collectors, history, alerts, the jobs and the API."""
import asyncio
import math
import os
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.machine import alerts, collect, jobs, sensors, store, windows
from src.machine.sensors import Reading
from tests.conftest import INTERNAL_KEY

BOT = {"X-Bot-Auth": INTERNAL_KEY}


@pytest.fixture
async def session():
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as s:
        yield s


async def add(db, sensor, value, minutes_ago=0.0, source="nvidia"):
    await db.execute(
        "insert into machine_readings (taken_at, source, sensor, value) "
        "values (now() - make_interval(secs => $1), $2, $3, $4)",
        minutes_ago * 60, source, sensor, value)


async def series(db, sensor, values, source="nvidia"):
    """values oldest first, one a minute, the last one now."""
    for i, value in enumerate(values):
        await add(db, sensor, value, minutes_ago=len(values) - 1 - i, source=source)


@pytest.fixture
def sent(monkeypatch):
    """What Austin sends for alerts; set sent.ok = False to make sending fail."""
    class Sent(list):
        ok = True
    messages = Sent()

    async def send(text):
        messages.append(text)
        return messages.ok
    monkeypatch.setattr(alerts, "_send", send)
    return messages


# ── Names and units ───────────────────────────────────────────────

@pytest.mark.parametrize("sensor, unit", [
    ("gpu0.temp_c", "°C"), ("gpu0.vram_used_pct", "%"), ("gpu0.vram_used_mb", "MB"),
    ("disk.root.free_gb", "GB"), ("gpu0.power_w", "W"), ("fan.cpu_fan.rpm", "rpm"),
    ("gpu0.fan.rpm", "rpm"), ("cpu.load_1m", ""), ("cpu.clock_mhz", "MHz"),
    ("power.plan.balanced.sleep_ac_min", "min"), ("ups.runtime_min", "min")])
def test_unit_comes_from_the_name(sensor, unit):
    assert sensors.unit_of(sensor) == unit


@pytest.mark.parametrize("name, ok", [
    ("gpu0.temp_c", True), ("disk.mnt_f.used_pct", True), ("fan.cpu-fan.rpm", True),
    ("GPU0.temp_c", False), ("gpu0..temp_c", False), ("0gpu.temp_c", False), ("gpu0.temp c", False),
    ("a" * 101, False), ("", False)])
def test_sensor_names(name, ok):
    assert sensors.valid_name(name) is ok


def test_slug():
    assert sensors.slug("/") == "root"
    assert sensors.slug("/mnt/f") == "mnt_f"
    assert windows.fan_name("CPU Fan #1") == "fan.cpu_fan_1.rpm"


# ── Collectors ────────────────────────────────────────────────────

NVIDIA_OUTPUT = ("0, 12, 9876, 12282, 54, [N/A], 35.21, NVIDIA GeForce RTX 4070\n"
                 "1, [Not Supported], 0, 0, 40, 30, 10, Other, with a comma\n")


def test_nvidia_smi_output():
    gpu, other = collect.parse_gpus(NVIDIA_OUTPUT + "garbage\n")
    assert gpu.name == "NVIDIA GeForce RTX 4070" and gpu.temp_c == 54 and gpu.fan_pct is None
    assert gpu.vram_used_pct == round(100 * 9876 / 12282, 1)
    named = {r.sensor: r.value for r in gpu.readings()}
    assert "gpu0.fan_pct" not in named and named["gpu0.vram_total_mb"] == 12282
    assert all(r.source == "nvidia" for r in gpu.readings())
    assert other.name == "Other, with a comma" and other.temp_c == 40
    # No total: no share; no figure: no reading
    assert other.vram_used_pct is None and "gpu1.util_pct" not in {r.sensor for r in other.readings()}


def fake_nvidia_smi(folder: Path, script: str) -> None:
    path = folder / "nvidia-smi"
    path.write_text("#!/bin/sh\n" + script + "\n")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


async def test_read_gpus(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    fake_nvidia_smi(tmp_path, "printf '%s' '" + NVIDIA_OUTPUT + "'")
    assert [gpu.index for gpu in await collect.read_gpus()] == [0, 1]
    fake_nvidia_smi(tmp_path, "echo 'NVIDIA-SMI has failed' >&2; exit 9")
    with pytest.raises(collect.CollectorError, match="exit code 9"):
        await collect.read_gpus()
    fake_nvidia_smi(tmp_path, "echo")
    with pytest.raises(collect.CollectorError, match="no GPU"):
        await collect.read_gpus()


async def test_no_nvidia_smi_means_no_gpu(monkeypatch):
    monkeypatch.setattr(collect, "nvidia_smi", lambda: None)
    assert await collect.read_gpus() == []


def test_cpu_use_between_two_looks():
    before = collect.parse_cpu_times("cpu  100 0 100 700 100 0 0 0 0 0\ncpu0 1 2 3 4\n")
    after = collect.parse_cpu_times("cpu  200 0 200 1300 100 0 0 0 0 0\n")
    assert before == collect.CpuTimes(busy=200, total=1000)
    assert collect.cpu_util(before, after) == 25.0
    assert collect.cpu_util(None, after) is None
    assert collect.cpu_util(after, after) is None


def test_memory_leaves_out_what_can_be_given_back():
    found = collect.parse_meminfo("MemTotal: 16384000 kB\nMemFree: 1000 kB\n"
                                  "MemAvailable: 4096000 kB\nSwapTotal: 1000 kB\nSwapFree: 250 kB\n")
    assert found == {"mem.total_mb": 16000.0, "mem.used_mb": 12000.0, "mem.used_pct": 75.0,
                     "swap.used_pct": 75.0}
    assert collect.parse_meminfo("MemTotal: 0 kB\nSwapTotal: 0 kB\n") == {}


def test_linux_collector(tmp_path):
    (tmp_path / "stat").write_text("cpu  100 0 100 800 0 0 0 0\n")
    (tmp_path / "loadavg").write_text("0.52 0.40 0.30 1/200 999\n")
    (tmp_path / "meminfo").write_text("MemTotal: 2048 kB\nMemAvailable: 1024 kB\n")
    linux = collect.LinuxCollector(proc=tmp_path)
    first = {r.sensor: r.value for r in linux.read()}
    assert "cpu.util_pct" not in first  # nothing to compare with yet
    assert first["cpu.load_1m"] == 0.52 and first["mem.used_pct"] == 50.0
    (tmp_path / "stat").write_text("cpu  150 0 150 900 0 0 0 0\n")
    assert {r.sensor: r.value for r in linux.read()}["cpu.util_pct"] == 50.0


async def test_disks():
    found, problems = await collect.read_disks(["/", "/no/such/disk"])
    named = {r.sensor: r.value for r in found}
    assert set(named) == {"disk.root.used_pct", "disk.root.free_gb"} and problems == []
    assert 0 <= named["disk.root.used_pct"] <= 100
    assert collect.disk_name("/") == collect.disk_name("//") == "root"
    # /root is kept apart from both / and a real /root_dir
    assert collect.disk_name("/root").startswith("root_")
    assert len({collect.disk_name(p) for p in ("/", "/root", "/root_dir")}) == 3
    assert collect.disk_name("/root_dir") == "root_dir"
    # A path that is not UTF-8 (os.listdir hands it over with surrogates) still gets a name
    assert collect.disk_name("/mnt/" + "x" * 50 + "\udcff").startswith("mnt_x")
    # A long path is cut to fit the sensor column, and kept unique
    long_path = "/mnt/" + "x" * 120
    name = collect.disk_name(long_path)
    assert len(name) == collect.DISK_NAME_CHARS and name != collect.disk_name(long_path + "y")
    assert sensors.valid_name(f"disk.{name}.used_pct")
    # Two paths that would share a name: the second is left out, and said so
    found, problems = await collect.read_disks(["/tmp/a_b", "/tmp/a/b"])
    assert problems == ["the disks /tmp/a_b and /tmp/a/b both make disk.tmp_a_b: /tmp/a/b is left out"]


async def test_a_disk_that_cannot_be_read_is_a_problem(monkeypatch):
    def usage(path):
        raise PermissionError(13, "no")
    monkeypatch.setattr(collect.shutil, "disk_usage", usage)
    found, problems = await collect.read_disks(["/x"])
    assert found == [] and problems == ["the disk /x could not be read (PermissionError)"]


async def test_a_disk_that_hangs_is_skipped_until_it_answers(monkeypatch):
    import threading
    release = threading.Event()
    real = collect.shutil.disk_usage

    def usage(path):
        if path.startswith("/hung"):
            release.wait(5)
        return real("/")
    monkeypatch.setattr(collect.shutil, "disk_usage", usage)
    found, problems = await collect.read_disks(["/hung", "/"], timeout=0.1)
    assert [r.sensor for r in found] == ["disk.root.used_pct", "disk.root.free_gb"]
    assert problems == ["the disk /hung did not answer within 0.1 seconds"]
    found, problems = await collect.read_disks(["/hung"], timeout=0.1)
    assert found == [] and problems == ["the disk /hung has still not answered"]
    # All disks share one budget: what is left after it is not read this round
    found, problems = await collect.read_disks(["/hung2", "/"], timeout=1, budget=0.1)
    assert found == [] and problems[1] == "no time was left to read the disk /"
    release.set()
    await asyncio.sleep(0.2)
    found, problems = await collect.read_disks(["/hung"], timeout=1)
    assert len(found) == 2 and problems == []


async def test_one_failing_collector_leaves_the_others(monkeypatch):
    async def broken():
        raise collect.CollectorError("nvidia-smi failed (exit code 1)")
    monkeypatch.setattr(collect, "read_gpus", broken)
    readings, problems = await collect.collect(["/"])
    assert problems == ["nvidia-smi failed (exit code 1)"]
    assert any(r.sensor == "mem.used_pct" for r in readings)


# ── Saving and history ────────────────────────────────────────────

async def test_save_and_latest(session, db):
    await add(db, "gpu0.temp_c", 50, minutes_ago=2)
    await add(db, "cpu.util_pct", 9, minutes_ago=3, source="linux")
    await add(db, "gpu0.temp_c", 99, minutes_ago=60 * 25)  # older than a day
    assert await store.save(session, [Reading("gpu0.temp_c", 61, "nvidia"),
                                      Reading("cpu.temp_c", 55, "windows")]) == 2
    assert await store.save(session, []) == 0
    latest = {r.sensor: r.value for r in await store.latest(session)}
    assert latest == {"gpu0.temp_c": 61, "cpu.util_pct": 9, "cpu.temp_c": 55}
    assert set(await store.last_seen(session)) == {"nvidia", "linux", "windows"}


async def test_hours_are_rolled_up_and_old_rows_deleted(session, db):
    hour = "date_trunc('hour', now())"
    await db.execute("insert into machine_readings (taken_at, source, sensor, value) values "
                     f"({hour} - interval '50 minutes', 'nvidia', 'gpu0.temp_c', 40),"
                     f"({hour} - interval '20 minutes', 'nvidia', 'gpu0.temp_c', 60),"
                     f"({hour} + interval '1 second', 'nvidia', 'gpu0.temp_c', 99),"
                     # The job may not have run for longer than readings are kept: still written
                     f"({hour} - interval '9 days', 'nvidia', 'gpu0.temp_c', 10)")
    assert await store.roll_up(session) == 2  # the hour that is not over yet waits
    old = await db.fetchval("select samples from machine_readings_hourly "
                            "where hour < now() - interval '8 days'")
    assert old == 1
    row = await db.fetchrow("select * from machine_readings_hourly where hour > now() - interval '1 day'")
    assert (row["min_value"], row["max_value"], row["avg_value"], row["samples"]) == (40, 60, 50, 2)
    # A late reading changes the hour on the next run
    await db.execute("insert into machine_readings (taken_at, source, sensor, value) values "
                     f"({hour} - interval '30 minutes', 'nvidia', 'gpu0.temp_c', 80)")
    await store.roll_up(session)
    assert await db.fetchval("select samples from machine_readings_hourly "
                             "where hour > now() - interval '1 day'") == 3
    # An hour that lost readings to the prune keeps the row written while it had them all
    await db.execute("update machine_readings_hourly set samples = 60, avg_value = 33 "
                     "where hour < now() - interval '8 days'")
    await store.roll_up(session)
    assert await db.fetchval("select avg_value from machine_readings_hourly "
                             "where hour < now() - interval '8 days'") == 33
    await db.execute("insert into machine_readings_hourly values "
                     "('gpu0.temp_c', now() - interval '200 days', 'nvidia', 1, 1, 1, 1)")
    await db.execute("insert into machine_alerts (id, rule, sensor, severity, threshold, value, peak, "
                     "started_at, ended_at) values (gen_random_uuid(), 'gpu_temp', 'gpu0.temp_c', "
                     "'warning', 85, 70, 90, now() - interval '200 days', now() - interval '199 days'),"
                     "(gen_random_uuid(), 'gpu_temp', 'gpu1.temp_c', 'warning', 85, 90, 90, "
                     "now() - interval '200 days', null)")
    assert await store.prune(session) == {"readings": 1, "hours": 1, "alerts": 1}
    assert await db.fetchval("select count(*) from machine_alerts") == 1  # still open: kept


def test_history_point_length():
    assert store.bucket_seconds(1, 60) == 60
    assert store.bucket_seconds(24, 60) == 240
    assert store.bucket_seconds(24 * 7, 60) == 1680
    assert store.bucket_seconds(24 * 180, 3600) == 43200


# ── Alerts ────────────────────────────────────────────────────────

RULE = alerts.rule_by_id("gpu_temp")


def test_judging_the_last_readings():
    moment = datetime.now(timezone.utc)

    def readings(*values):  # newest first, one a minute
        return [(moment - timedelta(minutes=i), v) for i, v in enumerate(values)]
    assert alerts.judge(RULE, readings(90, 88, 86), moment) == "over"
    assert alerts.judge(RULE, readings(90, 88, 80), moment) is None  # not all over
    assert alerts.judge(RULE, readings(90, 88), moment) is None  # too few
    assert alerts.judge(RULE, readings(78, 70, 60), moment) == "clear"
    assert alerts.judge(RULE, readings(79, 70, 60), moment) is None  # between the two levels
    late = [(moment - timedelta(minutes=i + 10), v) for i, v in enumerate((90, 90, 90))]
    assert alerts.judge(RULE, late, moment) is None  # old readings tell nothing about now
    # The same reading sent three times in a second is not three minutes
    again = [(moment - timedelta(seconds=i), 90) for i in range(5)]
    assert alerts.judge(RULE, again, moment) is None
    assert alerts.judge(RULE, again + readings(90, 90, 90)[1:], moment) == "over"
    # Three distinct minutes but only seconds apart (12:00:59, 12:01:00, 12:02:01) is not enough
    edge = datetime(2026, 12, 21, 12, 2, 1, tzinfo=timezone.utc)
    close = [(edge, 90), (edge - timedelta(seconds=61), 90), (edge - timedelta(seconds=62), 90)]
    assert alerts.judge(RULE, close, edge) is None


def test_rules_match_only_their_sensors():
    assert RULE.pattern().match("gpu0.temp_c") and not RULE.pattern().match("gpu0.x.temp_c")
    assert RULE.name_of("gpu0.temp_c") == "GPU 0 temperature"
    assert alerts.rule_by_id("disk_full").name_of("disk.mnt_f.used_pct") == "Disk mnt f"
    assert alerts.fmt("gpu0.temp_c", 87.0) == "87°C" and alerts.fmt("disk.root.free_gb", 3.25) == "3.2 GB"
    ids = [rule.id for rule in alerts.RULES]
    # A gap between the two keeps a reading at the limit from starting and ending it again; the
    # sleep timers are a yes or no (above 0, or never), so theirs is none
    assert len(ids) == len(set(ids)) and all(
        rule.clear < rule.over or rule.id in ("plan_sleep", "plan_hibernate", "guard_unseen")
        or rule.sensors.startswith("watch.") for rule in alerts.RULES)  # so is the watch over the cooling


async def test_an_alert_starts_is_told_and_ends(session, db, sent):
    await series(db, "gpu0.temp_c", [70, 86, 88, 91])
    await series(db, "gpu1.temp_c", [86, 87, 70])  # came back down: no alert
    started, ended = await alerts.evaluate(session)
    assert [(a.sensor, a.value, a.peak) for a in started] == [("gpu0.temp_c", 91, 91)] and not ended
    # Run again: the same alert, not a second one
    assert await alerts.evaluate(session) == ([], [])
    assert await alerts.tell_all(session) == 0
    assert sent == ["⚠️ GPU 0 temperature is at 91°C: over 85°C for 3 minutes (gpu0.temp_c)"]
    req = await db.fetchrow("select * from approval_requests")
    assert (req["type"], req["level"], req["status"], req["outcome"], req["decided_by"]) == (
        "sentinel.monitor.alert", "L4", "approved", "ok", "auto")
    assert req["proposed_action"]  # says it only tells
    assert await alerts.tell_all(session) == 0 and len(sent) == 1  # told once

    await db.execute("delete from machine_readings")
    await series(db, "gpu0.temp_c", [78, 75, 74])
    started, ended = await alerts.evaluate(session)
    assert not started and [(a.value, a.peak) for a in ended] == [(74, 91)]
    await alerts.tell_all(session)
    assert sent[1].startswith("✅ GPU 0 temperature is back to 74°C (highest 91°C, over the limit for")
    assert await db.fetchval("select count(*) from approval_requests where outcome = 'ok'") == 2
    kinds = [r["kind"] for r in await db.fetch("select kind from events where module = 'sentinel' "
                                               "order by seq")]
    assert kinds == ["machine.alert_started", "machine.alert_ended"]
    assert await db.fetchval("select count(*) from machine_alerts where end_told_at is not null") == 1


async def test_the_never_sleep_guard_alerts_on_a_plan_that_would_sleep(session, db, sent):
    """Any power plan with a sleep or hibernate timer on wall power starts an alert in its own
    words; 0 (never) is fine, and setting it back to never ends it."""
    await series(db, "power.plan.power_saver.sleep_ac_min", [30, 30], source="windows")
    await series(db, "power.plan.power_saver.hibernate_ac_min", [0, 0], source="windows")
    await series(db, "power.plan.balanced.sleep_ac_min", [0, 0], source="windows")
    await series(db, "power.plan.high_performance.hibernate_ac_min", [180, 180], source="windows")
    started, ended = await alerts.evaluate(session)
    assert sorted((a.rule, a.sensor) for a in started) == [
        ("plan_hibernate", "power.plan.high_performance.hibernate_ac_min"),
        ("plan_sleep", "power.plan.power_saver.sleep_ac_min")] and not ended
    await alerts.tell_all(session)
    assert sorted(sent) == sorted([
        "😴 Power plan power saver would put the PC to sleep after 30 min idle on wall power. "
        "Set \"Put the computer to sleep\" to Never for it in Power Options "
        "(power.plan.power_saver.sleep_ac_min)",
        "😴 Power plan high performance would hibernate the PC after 180 min idle on wall power. "
        "Set \"Hibernate after\" to Never for it in Power Options "
        "(power.plan.high_performance.hibernate_ac_min)"])

    await db.execute("delete from machine_readings")
    await series(db, "power.plan.power_saver.sleep_ac_min", [0, 0], source="windows")
    await series(db, "power.plan.high_performance.hibernate_ac_min", [0, 0], source="windows")
    started, ended = await alerts.evaluate(session)
    assert not started and len(ended) == 2
    await alerts.tell_all(session)
    assert sorted(sent[2:]) == ["✅ Power plan high performance no longer hibernates the PC on wall power",
                                "✅ Power plan power saver no longer puts the PC to sleep on wall power"]


async def test_a_guard_that_can_t_see_some_timers_alerts(session, db, sent):
    await series(db, "power.guard.unseen", [2, 2], source="windows")
    started, _ = await alerts.evaluate(session)
    assert [a.rule for a in started] == ["guard_unseen"]
    await alerts.tell_all(session)
    assert sent == ["😴 The never-sleep guard can't see 2 of the power plans' timers, so a plan "
                    "could let the PC sleep without an alert. Morpheus's agent.log says why "
                    "(power.guard.unseen)"]


async def test_one_reading_of_a_sleep_timer_is_not_yet_an_alert(session, db, sent):
    await series(db, "power.plan.balanced.sleep_ac_min", [15], source="windows")
    assert await alerts.evaluate(session) == ([], [])


async def test_the_opening_peak_is_from_the_minutes_judged(session, db, sent):
    minute = "date_trunc('minute', now())"
    await db.execute(
        "insert into machine_readings (taken_at, source, sensor, value) values "
        f"({minute} - interval '170 seconds', 'nvidia', 'gpu0.temp_c', 99),"  # before the judged minutes
        f"({minute} - interval '115 seconds', 'nvidia', 'gpu0.temp_c', 97),"  # in a judged minute,
        f"({minute} - interval '105 seconds', 'nvidia', 'gpu0.temp_c', 95),"  # behind its newest
        f"({minute} - interval '30 seconds', 'nvidia', 'gpu0.temp_c', 90),"
        f"({minute}, 'nvidia', 'gpu0.temp_c', 88), ({minute}, 'nvidia', 'gpu0.temp_c', 87)")
    (alert,), _ = await alerts.evaluate(session)
    assert alert.peak == 97


async def test_without_telegram_alerts_wait_untold(session, db, sent, monkeypatch):
    from src.config import get_settings
    monkeypatch.setattr(get_settings(), "telegram_bot_token", "")
    await series(db, "gpu0.temp_c", [90, 90, 90])
    await alerts.evaluate(session)
    assert await alerts.tell_all(session) == 0
    assert sent == [] and await db.fetchval("select count(*) from approval_requests") == 0
    assert await db.fetchval("select start_told_at from machine_alerts") is None
    monkeypatch.setattr(get_settings(), "telegram_bot_token", "set-now")
    await alerts.tell_all(session)
    assert len(sent) == 1


async def test_while_paused_the_alert_waits_as_an_approval_notice(session, db, sent):
    from src import approvals
    await approvals.set_paused(session, True, "test")
    await series(db, "mem.used_pct", [96] * 5, source="linux")
    await alerts.evaluate(session)
    assert await alerts.tell_all(session) == 0
    assert sent == []  # Austin's approval notice tells Hunter instead
    req = await db.fetchrow("select level, status from approval_requests")
    assert (req["level"], req["status"]) == ("L2", "pending")
    # Told once Austin's notice has gone out
    assert await db.fetchval("select start_told_at from machine_alerts") is None
    await db.execute("update approval_requests set telegram_message_id = '7'")
    assert await alerts.tell_all(session) == 0
    assert await db.fetchval("select start_told_at is not null from machine_alerts")
    assert await db.fetchval("select count(*) from approval_requests") == 1


async def test_a_notice_that_never_went_out_is_filed_again_once_expired(session, db, sent):
    from src import approvals
    await approvals.set_paused(session, True, "test")
    await series(db, "mem.used_pct", [96] * 5, source="linux")
    await alerts.evaluate(session)
    await alerts.tell_all(session)
    await db.execute("update approval_requests set status = 'expired'")
    await alerts.tell_all(session)
    assert await db.fetchval("select count(*) from approval_requests") == 2
    assert await db.fetchval("select start_told_at from machine_alerts") is None


async def test_a_late_run_still_finds_the_highest_reading(session, db, sent):
    await db.execute("insert into machine_alerts (id, rule, sensor, severity, threshold, value, peak, "
                     "started_at, start_told_at) values (gen_random_uuid(), 'gpu_temp', 'gpu0.temp_c', "
                     "'warning', 85, 90, 90, now() - interval '10 minutes', now())")
    await add(db, "gpu0.temp_c", 99, minutes_ago=9)  # outside the rule's few minutes
    await series(db, "gpu0.temp_c", [90, 90, 90])
    await alerts.evaluate(session)
    assert await db.fetchval("select peak from machine_alerts") == 99


async def test_a_notice_that_went_out_is_not_filed_again(session, db, sent):
    from src import approvals
    await approvals.set_paused(session, True, "test")
    await series(db, "mem.used_pct", [96] * 5, source="linux")
    await alerts.evaluate(session)
    await alerts.tell_all(session)
    # Austin told Hunter, then the request expired before the next run
    await db.execute("update approval_requests set telegram_message_id = '7', status = 'expired'")
    await alerts.tell_all(session)
    assert await db.fetchval("select count(*) from approval_requests") == 1
    assert await db.fetchval("select start_told_at is not null from machine_alerts")


async def test_an_open_alert_keeps_its_highest_reading(session, db, sent):
    await series(db, "gpu0.temp_c", [90, 90, 90])
    (alert,), _ = await alerts.evaluate(session)
    await db.execute("update machine_alerts set started_at = now() - interval '10 minutes'")
    # Two readings since the last run: the 99 is not the newest, but it counts
    await add(db, "gpu0.temp_c", 99, minutes_ago=0.02)
    await add(db, "gpu0.temp_c", 94, minutes_ago=0.01)
    await alerts.evaluate(session)
    assert await db.fetchval("select peak from machine_alerts") == 99


async def test_a_dropped_level_is_followed(session, db, sent):
    await db.execute("insert into action_levels (type, level, clean_runs) "
                     "values ('sentinel.monitor', 'L1', 0)")
    await series(db, "disk.root.used_pct", [95, 95, 96], source="linux")
    await alerts.evaluate(session)
    await alerts.tell_all(session)
    assert sent == []
    assert await db.fetchval("select level from approval_requests") == "L1"


async def test_a_message_that_failed_is_sent_again_without_filing_again(session, db, sent):
    sent.ok = False
    await series(db, "gpu0.vram_used_pct", [99] * 10)
    await alerts.evaluate(session)
    assert await alerts.tell_all(session) == 1
    assert await db.fetchval("select start_told_at from machine_alerts") is None
    assert await db.fetchval("select outcome from approval_requests") is None
    sent.ok = True
    assert await alerts.tell_all(session) == 0
    assert len(sent) == 2 and await db.fetchval("select count(*) from approval_requests") == 1
    assert await db.fetchval("select outcome from approval_requests") == "ok"


async def test_a_silent_sensor_closes_its_alert_as_stale(session, db, sent):
    await db.execute("insert into machine_alerts (id, rule, sensor, severity, threshold, value, peak, "
                     "started_at, start_told_at) values (gen_random_uuid(), 'cpu_temp', 'cpu.temp_c', "
                     "'warning', 90, 93, 95, now() - interval '2 hours', now() - interval '2 hours')")
    await add(db, "cpu.temp_c", 93, minutes_ago=40, source="windows")
    # Just woken up: APEX itself has no readings from 30 minutes ago, so it waits
    await add(db, "cpu.util_pct", 5, minutes_ago=0, source="linux")
    assert await alerts.evaluate(session) == ([], [])
    # A reading 31 minutes ago but a sleep since: still not long enough awake
    await add(db, "cpu.util_pct", 5, minutes_ago=31, source="linux")
    await add(db, "cpu.util_pct", 5, minutes_ago=30, source="linux")
    assert await alerts.evaluate(session) == ([], [])
    for minute in range(1, 30):  # awake and reading the whole time
        await add(db, "cpu.util_pct", 5, minutes_ago=minute, source="linux")
    started, ended = await alerts.evaluate(session)
    assert not started and [a.ended_why for a in ended] == ["stale"]
    await alerts.tell_all(session)
    assert sent == ["❔ CPU temperature has sent no readings for 30 minutes, so its alert is closed "
                    "(last 93°C, highest 95°C)"]


async def test_a_stale_close_keeps_the_highest_reading(session, db, sent):
    await db.execute("insert into machine_alerts (id, rule, sensor, severity, threshold, value, peak, "
                     "started_at, start_told_at) values (gen_random_uuid(), 'cpu_temp', 'cpu.temp_c', "
                     "'warning', 90, 93, 93, now() - interval '40 minutes', now() - interval '40 minutes')")
    await add(db, "cpu.temp_c", 99, minutes_ago=39, source="windows")
    await add(db, "cpu.temp_c", 96, minutes_ago=38, source="windows")  # then the sensor stopped
    for minute in range(0, 33):
        await add(db, "cpu.util_pct", 5, minutes_ago=minute, source="linux")
    _, ended = await alerts.evaluate(session)
    # Its highest reading, and its last one, as the end message says
    assert [(a.ended_why, a.peak, a.value) for a in ended] == [("stale", 99, 96)]


async def test_a_gap_across_the_start_of_the_silence_is_a_gap(session, db, sent):
    await db.execute("insert into machine_alerts (id, rule, sensor, severity, threshold, value, peak, "
                     "started_at, start_told_at) values (gen_random_uuid(), 'cpu_temp', 'cpu.temp_c', "
                     "'warning', 90, 93, 95, now() - interval '2 hours', now() - interval '2 hours')")
    await add(db, "cpu.temp_c", 93, minutes_ago=40, source="windows")
    await add(db, "cpu.util_pct", 5, minutes_ago=32.5, source="linux")  # then nothing for 5 minutes
    for minute in range(0, 28):
        await add(db, "cpu.util_pct", 5, minutes_ago=minute, source="linux")
    assert await alerts.evaluate(session) == ([], [])


async def test_a_start_never_sent_goes_out_with_the_end(session, db, sent):
    sent.ok = False
    await series(db, "gpu0.temp_c", [90, 90, 90])
    await alerts.evaluate(session)
    assert await alerts.tell_all(session) == 1
    sent.ok = True
    await db.execute("delete from machine_readings")
    await series(db, "gpu0.temp_c", [70, 70, 70])
    await alerts.evaluate(session)
    assert await alerts.tell_all(session) == 0
    assert sent[-1].startswith("✅ GPU 0 temperature is back to 70°C")
    # One request, the start's, and it has its outcome
    assert [tuple(r) for r in await db.fetch("select outcome from approval_requests")] == [("ok",)]
    assert await db.fetchval("select end_told_at = start_told_at from machine_alerts")


async def test_a_request_that_is_gone_is_filed_again(session, db, sent):
    from src import approvals
    await approvals.set_paused(session, True, "test")
    await series(db, "gpu0.temp_c", [90, 90, 90])
    await alerts.evaluate(session)
    await alerts.tell_all(session)  # waits as an approval notice
    await approvals.set_paused(session, False, "test")
    await db.execute("update approval_requests set status = 'expired'")
    await db.execute("update machine_alerts set start_told_at = null")
    assert await alerts.tell_all(session) == 0
    assert len(sent) == 1 and await db.fetchval("select count(*) from approval_requests") == 2


async def test_a_cancelled_request_is_final(session, db, sent):
    from src import approvals
    await approvals.set_paused(session, True, "test")
    await series(db, "mem.used_pct", [96] * 5, source="linux")
    await alerts.evaluate(session)
    await alerts.tell_all(session)
    await db.execute("update approval_requests set status = 'cancelled'")
    for _ in range(2):
        await alerts.tell_all(session)
    assert await db.fetchval("select count(*) from approval_requests") == 1
    assert await db.fetchval("select start_told_at is not null from machine_alerts")


async def test_an_end_withdraws_a_start_still_waiting(session, db, sent):
    from src import approvals
    await approvals.set_paused(session, True, "test")
    await series(db, "mem.used_pct", [96] * 5, source="linux")
    await alerts.evaluate(session)
    await alerts.tell_all(session)  # the start waits for Austin's notice
    await db.execute("delete from machine_readings")
    await series(db, "mem.used_pct", [50] * 5, source="linux")
    await alerts.evaluate(session)
    await alerts.tell_all(session)
    rows = [tuple(r) for r in await db.fetch(
        "select proposed_action->>'message', status from approval_requests order by number")]
    assert rows == [("start", "cancelled"), ("end", "pending")]


async def test_an_end_leaves_a_start_whose_notice_went_out(session, db, sent):
    from src import approvals
    await approvals.set_paused(session, True, "test")
    await series(db, "mem.used_pct", [96] * 5, source="linux")
    await alerts.evaluate(session)
    await alerts.tell_all(session)
    await db.execute("update approval_requests set telegram_message_id = '7'")  # Austin told him
    await db.execute("delete from machine_readings")
    await series(db, "mem.used_pct", [50] * 5, source="linux")
    await alerts.evaluate(session)
    await alerts.tell_all(session)
    rows = [tuple(r) for r in await db.fetch(
        "select proposed_action->>'message', status from approval_requests order by number")]
    assert rows == [("start", "pending"), ("end", "pending")]


async def test_an_end_leaves_a_start_being_confirmed(session, db, sent):
    from src import approvals
    await approvals.set_paused(session, True, "test")
    await series(db, "mem.used_pct", [96] * 5, source="linux")
    await alerts.evaluate(session)
    await alerts.tell_all(session)
    await db.execute("update approval_requests set status = 'awaiting_confirm'")  # on the dashboard
    await db.execute("delete from machine_readings")
    await series(db, "mem.used_pct", [50] * 5, source="linux")
    await alerts.evaluate(session)
    await alerts.tell_all(session)
    rows = [tuple(r) for r in await db.fetch(
        "select proposed_action->>'message', status from approval_requests order by number")]
    assert rows == [("start", "awaiting_confirm"), ("end", "pending")]


async def test_an_end_never_told_is_given_up_after_a_day(session, db, sent):
    await db.execute("insert into machine_alerts (id, rule, sensor, severity, threshold, value, peak, "
                     "started_at, ended_at) values (gen_random_uuid(), 'gpu_temp', 'gpu0.temp_c', "
                     "'warning', 85, 70, 90, now() - interval '3 days', now() - interval '2 days')")
    assert await alerts.tell_all(session) == 0
    assert sent == [] and await db.fetchval("select end_told_at is not null from machine_alerts")


# ── The jobs ──────────────────────────────────────────────────────

@pytest.fixture
def readings_now(monkeypatch):
    """What the collectors find: set .readings and .problems."""
    class Found:
        readings = [Reading("gpu0.temp_c", 50, "nvidia"), Reading("cpu.util_pct", 5, "linux")]
        problems: list = []

    async def fake(disks):
        return list(Found.readings), list(Found.problems)
    monkeypatch.setattr(jobs, "collect", fake)
    return Found


async def test_the_readings_job_saves_and_alerts(db, readings_now, sent):
    await add(db, "gpu0.temp_c", 90, minutes_ago=2)
    await add(db, "gpu0.temp_c", 90, minutes_ago=1)
    readings_now.readings = [Reading("gpu0.temp_c", 92, "nvidia")]
    await jobs.take_readings()
    assert await db.fetchval("select count(*) from machine_readings") == 3
    assert await db.fetchval("select count(*) from machine_alerts") == 1 and len(sent) == 1


async def test_a_failed_collector_fails_the_job_after_saving_the_rest(db, readings_now, sent):
    readings_now.problems = ["nvidia-smi failed (exit code 1)"]
    with pytest.raises(collect.CollectorError, match="nvidia-smi failed"):
        await jobs.take_readings()
    assert await db.fetchval("select count(*) from machine_readings") == 2


async def test_switches(db, readings_now, sent, monkeypatch):
    from src.config import get_settings
    await series(db, "gpu0.temp_c", [90, 90, 90])
    monkeypatch.setattr(get_settings(), "machine_alerts", False)
    await jobs.take_readings()
    assert await db.fetchval("select count(*) from machine_alerts") == 0
    monkeypatch.setattr(get_settings(), "machine_monitor", False)
    await jobs.take_readings()
    assert await db.fetchval("select count(*) from machine_readings") == 5  # 3 + 2, not 7


async def test_the_history_job(db):
    await db.execute("insert into machine_readings (taken_at, source, sensor, value) values "
                     "(date_trunc('hour', now()) - interval '10 minutes', 'linux', 'cpu.util_pct', 4)")
    await jobs.keep_history()
    assert await db.fetchval("select count(*) from machine_readings_hourly") == 1


def test_the_jobs_are_scheduled():
    from src.scheduler.jobs import JOBS
    ours = {spec.id: spec for spec in JOBS if spec.id.startswith("machine-")}
    assert set(ours) == {"machine-readings", "machine-history"}
    assert all(spec.module == "sentinel" and spec.quiet for spec in ours.values())


def test_settings_disk_list(monkeypatch):
    from src.config import Settings
    settings = Settings(machine_disks=" /, /mnt/f ,,/ , /mnt/f/")
    assert settings.machine_disk_list == ["/", "/mnt/f"]


# ── The API ───────────────────────────────────────────────────────

async def test_now(client, db):
    await add(db, "gpu0.temp_c", 55, minutes_ago=1)
    await add(db, "cpu.util_pct", 12, minutes_ago=30, source="linux")
    await db.execute("insert into machine_alerts (id, rule, sensor, severity, threshold, value, peak, "
                     "started_at, ended_at) values (gen_random_uuid(), 'gpu_temp', 'gpu0.temp_c', "
                     "'warning', 85, 90, 91, now(), null), (gen_random_uuid(), 'gpu_temp', "
                     "'gpu1.temp_c', 'warning', 85, 70, 90, now() - interval '1 hour', now())")
    res = await client.get("/api/machine/now")
    assert res.status_code == 200, res.text
    body = res.json()
    assert {(s["sensor"], s["value"], s["unit"]) for s in body["sensors"]} == {
        ("gpu0.temp_c", 55, "°C"), ("cpu.util_pct", 12, "%")}
    sources = {s["source"]: s for s in body["sources"]}
    assert sources["nvidia"]["connected"] and not sources["linux"]["connected"]
    assert sources["windows"] == {"source": "windows", "last_seen": None, "connected": False}
    assert [a["sensor"] for a in body["alerts"]] == ["gpu0.temp_c"]


async def test_history(client, db):
    await series(db, "gpu0.temp_c", [50, 60, 70])
    res = await client.get("/api/machine/history",
                           params={"sensor": ["gpu0.temp_c", "cpu.util_pct", "gpu0.temp_c"], "hours": 1})
    assert res.status_code == 200, res.text
    body = res.json()
    assert (body["hours"], body["step_seconds"], body["resolution"]) == (1, 60, "readings")
    temp, cpu = body["series"]
    assert temp["sensor"] == "gpu0.temp_c" and temp["unit"] == "°C" and cpu["points"] == []
    assert len(temp["points"]) == 3  # a minute apart: one point each
    assert min(p["min"] for p in temp["points"]) == 50 and max(p["max"] for p in temp["points"]) == 70


async def test_long_history_comes_from_the_hours(client, db):
    # Two hours in the same 4-hour point
    start = "date_bin('4 hours', now() - interval '30 days', timestamptz '2000-01-03 00:00Z')"
    await db.execute("insert into machine_readings_hourly values "
                     f"('gpu0.temp_c', {start}, 'nvidia', 40, 80, 50, 30),"
                     f"('gpu0.temp_c', {start} + interval '1 hour', 'nvidia', 60, 70, 65, 10)")
    res = await client.get("/api/machine/history", params={"sensor": "gpu0.temp_c", "hours": 24 * 60})
    body = res.json()
    assert body["resolution"] == "hourly" and body["step_seconds"] == 4 * 3600
    (point,) = body["series"][0]["points"]
    assert (point["min"], point["max"], point["avg"]) == (40, 80, 53.75)  # weighted by readings


async def test_long_history_includes_the_hours_not_rolled_up_yet(client, db):
    await add(db, "gpu0.temp_c", 70, minutes_ago=1)
    res = await client.get("/api/machine/history", params={"sensor": "gpu0.temp_c", "hours": 24 * 30})
    body = res.json()
    assert body["resolution"] == "hourly"
    assert [p["max"] for p in body["series"][0]["points"]] == [70]


@pytest.mark.parametrize("params", [
    {}, {"sensor": "GPU0"}, {"sensor": "gpu0.temp_c", "hours": 0},
    {"sensor": "gpu0.temp_c", "hours": 180 * 24 + 1}, {"sensor": [f"s{i}.x_c" for i in range(21)]}])
async def test_history_refuses(client, params):
    assert (await client.get("/api/machine/history", params=params)).status_code == 422


async def test_alerts_and_rules(client, db):
    await db.execute("insert into machine_alerts (id, rule, sensor, severity, threshold, value, peak, "
                     "started_at, ended_at) values (gen_random_uuid(), 'gpu_temp', 'gpu0.temp_c', "
                     "'warning', 85, 90, 91, now(), null), (gen_random_uuid(), 'gpu_temp', "
                     "'gpu1.temp_c', 'warning', 85, 70, 90, now() - interval '1 hour', now())")
    every = (await client.get("/api/machine/alerts")).json()
    assert [a["sensor"] for a in every] == ["gpu0.temp_c", "gpu1.temp_c"]
    open_ = (await client.get("/api/machine/alerts", params={"include_ended": "false"})).json()
    assert [a["sensor"] for a in open_] == ["gpu0.temp_c"] and open_[0]["ended_why"] is None
    rules = (await client.get("/api/machine/rules")).json()
    assert {"id": "gpu_temp", "sensors": "gpu*.temp_c", "label": "GPU {} temperature", "over": 85,
            "clear": 78, "minutes": 3, "severity": "warning", "unit": "°C"} in rules


async def test_the_windows_side_sends_readings(anon, client, db):
    body = {"source": "windows", "readings": [{"sensor": "cpu.temp_c", "value": 61.5},
                                              {"sensor": "fan.cpu_fan_1.rpm", "value": 980}]}
    assert (await anon.post("/api/machine/readings", json=body)).status_code == 401
    # Readings can start alerts: a dashboard login may not send them
    assert (await client.post("/api/machine/readings", json=body)).status_code == 403
    res = await anon.post("/api/machine/readings", json=body, headers=BOT)
    assert res.status_code == 201, res.text
    assert res.json() == {"stored": 2}
    rows = await db.fetch("select source, sensor, value from machine_readings order by sensor")
    assert [tuple(r) for r in rows] == [("windows", "cpu.temp_c", 61.5),
                                        ("windows", "fan.cpu_fan_1.rpm", 980)]
    # Its own time, when near APEX's clock
    when = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    res = await anon.post("/api/machine/readings", headers=BOT, json={
        "source": "windows", "taken_at": when, "readings": [{"sensor": "board.temp_c", "value": 40}]})
    assert res.status_code == 201, res.text
    taken = await db.fetchval("select taken_at from machine_readings where sensor = 'board.temp_c'")
    assert abs(taken - datetime.fromisoformat(when)) < timedelta(seconds=1)


@pytest.mark.parametrize("change", [
    {"source": "nvidia"},
    {"readings": []},
    {"readings": [{"sensor": "CPU temp", "value": 1}]},
    {"readings": [{"sensor": "cpu.temp_c", "value": 1}, {"sensor": "cpu.temp_c", "value": 2}]},
    {"readings": [{"sensor": "cpu.temp_c", "value": 1e12}]},
    {"readings": [{"sensor": f"s{i}.x_c", "value": 1} for i in range(201)]},
    {"readings": [{"sensor": "gpu0.temp_c", "value": 1}]},  # APEX reads it itself
    {"readings": [{"sensor": "mem.used_pct", "value": 1}]},
    {"readings": [{"sensor": "disk.c.used_pct", "value": 1}]},
    {"taken_at": "2026-01-01T00:00:00"},  # no time zone
    {"taken_at": (datetime.now(timezone.utc) - timedelta(minutes=3)).isoformat()},
    {"taken_at": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()},
    {"taken_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()},
])
async def test_the_windows_side_is_checked(anon, db, change):
    body = {"source": "windows", "readings": [{"sensor": "cpu.temp_c", "value": 61.5}], **change}
    res = await anon.post("/api/machine/readings", json=body, headers=BOT)
    assert res.status_code == 422, res.text
    assert await db.fetchval("select count(*) from machine_readings") == 0


def test_not_a_number_is_refused():
    moment = datetime.now(timezone.utc)
    for value in (math.nan, math.inf):
        with pytest.raises(windows.Rejected):
            windows.readings_from([("cpu.temp_c", value)], None, moment)
