"""Alerts on the machine readings: a sensor past its limit for a few minutes in a row.

Each rule watches one kind of sensor. An alert starts when a sensor's last few readings are all
over the rule's limit, and is over when its last few are all at or under the rule's clear level,
which sits a little lower so a reading hovering at the limit does not start and end it again and
again. At most one alert is open per rule and sensor.

Alerts only tell: nothing is changed on the machine. Telling Hunter is the action type
sentinel.monitor in the master plan's approval levels (L4, automatic), so each message is filed as
an approval request of type sentinel.monitor.alert first:

- at L4 it is approved at once, Austin sends the message, and the morning brief lists it;
- while APEX is paused, or if the type has dropped to a lower level, it waits instead, and
  Austin's usual approval notice is the message.

A message that could not be sent is tried again on the next run.
"""
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src import approval_rules, approvals
from src.config import get_settings
from src.db.models import ApprovalRequest, MachineAlert
from src.events import emit
from src.machine import store
from src.machine.sensors import unit_of

logger = logging.getLogger(__name__)

ALERT_TYPE = "sentinel.monitor.alert"
REQUESTED_BY = "sentinel"
# A waiting alert request (APEX paused) expires after this: by then the alert is old news
REQUEST_EXPIRES_MINUTES = 24 * 60
# Readings may come a little late or early: the last n readings must lie within n + this
SLACK_MINUTES = 2
# n readings a minute apart span n - 1 minutes, give or take this
SPREAD_SLACK = timedelta(seconds=20)
# An open alert whose sensor has sent nothing for this long is closed as stale, once APEX itself
# has been taking readings all that time without a break (so not just after the PC woke up)
STALE_MINUTES = 30
# An ended alert whose message never went out is given up after this
TELL_WITHIN = timedelta(hours=24)


# Parts of a sensor's name that read better another way
PART_WORDS = {"cpu": "CPU", "gpu": "GPU", "gpu_fan": "GPU fan", "covert_sleep": "covert"}


@dataclass(frozen=True)
class Rule:
    id: str
    sensors: str  # the sensor names it watches; * stands for one name part, e.g. gpu*.temp_c
    label: str  # what it is called in a message; {} is what * stood for
    over: float  # it starts above this
    clear: float  # and is over at or below this
    minutes: int  # for this many readings in a row (one a minute)
    severity: str = "warning"
    # Its own wording for the start and the end (back under the limit), where the usual "is at
    # 30 min: over 0 min" would say little. {name} is name_of, {part} what * stood for, {value} the
    # figure and {sensor} its name
    starts: str | None = None
    clears: str | None = None

    def pattern(self) -> re.Pattern:
        return re.compile("^" + re.escape(self.sensors).replace(r"\*", "([a-z0-9_-]+)") + "$")

    def like(self) -> str:
        return self.sensors.replace("_", r"\_").replace("*", "%")

    def part_of(self, sensor: str) -> str:
        found = self.pattern().match(sensor)
        part = found.group(1) if found and found.groups() else ""
        return PART_WORDS.get(part, part).replace("_", " ")

    def name_of(self, sensor: str) -> str:
        return self.label.format(self.part_of(sensor)) if "{}" in self.label else self.label


# The temperature limits are under the makers' own (fan_check.PARTS: 89°C for the CPU, 90°C for the
# GPU). The CPU slows itself down to stay at 89°C, so a limit at or over that would never be passed.
# Sensors marked Windows come from the Windows side (windows.py), and watch.* from fan_watch.py
RULES = (
    Rule("gpu_temp", "gpu*.temp_c", "GPU {} temperature", over=85, clear=78, minutes=3),
    Rule("gpu_hotspot", "gpu*.hotspot_c", "GPU {} hot spot", over=100, clear=90, minutes=3),  # Windows
    Rule("gpu_vram", "gpu*.vram_used_pct", "GPU {} memory (VRAM)", over=97, clear=90, minutes=10),
    Rule("cpu_temp", "cpu.temp_c", "CPU temperature", over=86, clear=80, minutes=3),  # Windows
    Rule("wsl_memory", "mem.used_pct", "WSL memory use", over=95, clear=85, minutes=5),
    Rule("pc_memory", "host.mem.used_pct", "PC memory use", over=95, clear=85, minutes=5),  # Windows
    Rule("disk_full", "disk.*.used_pct", "Disk {}", over=90, clear=85, minutes=3),
    # The never-sleep guard (Windows, sleep_timers.py): any power plan that would let the PC
    # sleep or hibernate on wall power, the modes' plans or any other, since a mode switches
    # plans. 0 is never; the display turning off is fine and not read
    Rule("plan_sleep", "power.plan.*.sleep_ac_min", "Power plan {}", over=0, clear=0, minutes=2,
         starts="😴 {name} would put the PC to sleep after {value} idle on wall power. Set "
                "\"Put the computer to sleep\" to Never for it in Power Options ({sensor})",
         clears="✅ {name} no longer puts the PC to sleep on wall power"),  # Windows
    Rule("plan_hibernate", "power.plan.*.hibernate_ac_min", "Power plan {}", over=0, clear=0, minutes=2,
         starts="😴 {name} would hibernate the PC after {value} idle on wall power. Set "
                "\"Hibernate after\" to Never for it in Power Options ({sensor})",
         clears="✅ {name} no longer hibernates the PC on wall power"),  # Windows
    # The guard itself going blind: timers Windows wouldn't give, or plans it couldn't send
    Rule("guard_unseen", "power.guard.unseen", "Never-sleep guard", over=0, clear=0, minutes=2,
         starts="😴 The never-sleep guard can't see {value} of the power plans' timers, so a "
                "plan could let the PC sleep without an alert. Morpheus's agent.log says why "
                "({sensor})",
         clears="✅ The never-sleep guard sees every power plan's timers again"),  # Windows
    # The standing watch over the cooling (fan_watch.py): 0 while all is well. It has waited its
    # minutes before it says more, so these ask for few
    Rule("fan_stopped", "watch.stopped.*.at_c", "Stopped fan: {}", over=0, clear=0, minutes=1,
         starts="🌀 The {part} has stopped, with its temperature at {value}. Check that it turns and "
                "that nothing blocks it ({sensor})",
         clears="✅ The {part} turns again"),
    Rule("fan_slow", "watch.slow.*.at_c", "Fan not speeding up: {}", over=0, clear=0, minutes=3,
         starts="🌀 The {part} doesn't speed up as it gets hotter: it is at {value} and runs no faster "
                "than when it was cool. Check its profile in Fan Control, and the fan ({sensor})",
         clears="✅ The {part} follows its temperature again"),
    Rule("fans_warm", "watch.warm.*.at_c", "Hotter than usual: {}", over=0, clear=0, minutes=3,
         starts="🌡️ The {part} is at {value}, at least 10°C more than usual for this much work in this "
                "profile. A fan or the pump may have stopped, or a filter is full: have a look "
                "({sensor})",
         clears="✅ The {part} is back to its usual temperature"),
    Rule("silent_windows", "watch.silent.windows.for_min", "No readings from Windows", over=0, clear=0,
         minutes=1,
         starts="🔇 Windows has sent nothing for {value}, so I can't see the CPU's temperature or the "
                "fans. Check the ApexMorpheus service on Windows ({sensor})",
         clears="✅ Windows sends its readings again"),
    Rule("silent_cpu", "watch.silent.cpu.for_min", "No CPU temperature", over=0, clear=0, minutes=1,
         starts="🔇 The CPU's temperature hasn't come in for {value}, so I can't tell whether it gets "
                "too hot. Check that LibreHardwareMonitor runs on Windows ({sensor})",
         clears="✅ The CPU's temperature comes in again"),
    Rule("silent_gpu", "watch.silent.gpu.for_min", "No GPU temperature", over=0, clear=0, minutes=1,
         starts="🔇 The GPU's temperature hasn't come in for {value}, so I can't tell whether it gets "
                "too hot. In WSL, check that nvidia-smi answers ({sensor})",
         clears="✅ The GPU's temperature comes in again"),
    Rule("silent_fan", "watch.silent.fan.*.for_min", "No fan speed: {}", over=0, clear=0, minutes=1,
         starts="🔇 The speed of the {part} hasn't come in for {value}. Check it in "
                "LibreHardwareMonitor, or in Fan Control for a fan only that one shows ({sensor})",
         clears="✅ The speed of the {part} comes in again"),
    Rule("silent_fan_speeds", "watch.silent.fan_speeds.for_min", "No speeds from Fan Control", over=0, clear=0,
         minutes=1,
         starts="🔇 Fan Control runs, but hasn't given the speeds of its own fans and pumps for {value}, so I "
                "can't tell whether they turn. It still drives them. Restart Fan Control; if that doesn't "
                "help, an update may have changed how it shares them ({sensor})",
         clears="✅ Fan Control gives its speeds again"),
    Rule("fan_control_closed", "watch.fan_control.closed", "Fan Control closed", over=0, clear=0,
         minutes=3,
         starts="🌀 Fan Control isn't running, so no profile drives the fans: the board and the "
                "graphics card decide. Start it on Windows ({sensor})",
         clears="✅ Fan Control runs again"),
    Rule("fan_profile", "watch.profile.*.wrong", "Wrong fan profile: {}", over=0, clear=0, minutes=2,
         starts="🌀 The PC is in {part} mode, but its fans run another profile, as far as Fan Control's "
                "own files show. Pick the {part} one in Fan Control, or ask for the mode again with "
                "/mode ({sensor})",
         clears="✅ The fans run the profile they should again"),
)


def fmt(sensor: str, value: float) -> str:
    unit = unit_of(sensor)
    number = f"{value:.0f}" if abs(value) >= 100 or value == int(value) else f"{value:.1f}"
    return f"{number}{unit}" if unit in ("%", "°C", "") else f"{number} {unit}"


def duration(start: datetime, end: datetime) -> str:
    minutes = max(1, round((end - start).total_seconds() / 60))
    if minutes < 90:
        return f"{minutes} minutes" if minutes != 1 else "1 minute"
    return f"{minutes / 60:.1f} hours"


def start_text(rule: Rule, alert: MachineAlert) -> str:
    if rule.starts:
        return rule.starts.format(name=rule.name_of(alert.sensor), part=rule.part_of(alert.sensor),
                                  value=fmt(alert.sensor, alert.value), sensor=alert.sensor)
    return (f"⚠️ {rule.name_of(alert.sensor)} is at {fmt(alert.sensor, alert.value)}: over "
            f"{fmt(alert.sensor, rule.over)} for {rule.minutes} minutes ({alert.sensor})")


def end_text(rule: Rule, alert: MachineAlert) -> str:
    if alert.ended_why == "stale":
        return (f"❔ {rule.name_of(alert.sensor)} has sent no readings for {STALE_MINUTES} minutes, "
                f"so its alert is closed (last {fmt(alert.sensor, alert.value)}, highest "
                f"{fmt(alert.sensor, alert.peak)})")
    if rule.clears:
        return rule.clears.format(name=rule.name_of(alert.sensor), part=rule.part_of(alert.sensor),
                                  value=fmt(alert.sensor, alert.value), sensor=alert.sensor)
    return (f"✅ {rule.name_of(alert.sensor)} is back to {fmt(alert.sensor, alert.value)} "
            f"(highest {fmt(alert.sensor, alert.peak)}, over the limit for "
            f"{duration(alert.started_at, alert.ended_at)})")


def rule_by_id(rule_id: str) -> Rule | None:
    return next((rule for rule in RULES if rule.id == rule_id), None)


def last_minutes(rule: Rule, readings: list[tuple[datetime, float]]) -> list[tuple[datetime, float]]:
    """The newest reading of each of the last rule.minutes minutes that have one, newest first."""
    last, minutes = [], set()
    for taken_at, value in readings:
        minute = int(taken_at.timestamp() // 60)
        if minute not in minutes:
            minutes.add(minute)
            last.append((taken_at, value))
        if len(last) == rule.minutes:
            break
    return last


def judge(rule: Rule, readings: list[tuple[datetime, float]], moment: datetime) -> str | None:
    """"over" if the last rule.minutes readings are all over the limit, "clear" if all at or under
    the clear level, else None. readings are newest first. Only one reading a minute counts, and
    they must span the minutes the rule asks for: the same reading sent three times in a second
    is not three minutes."""
    last = last_minutes(rule, readings)
    if (len(last) < rule.minutes
            or last[-1][0] < moment - timedelta(minutes=rule.minutes + SLACK_MINUTES)
            or last[0][0] - last[-1][0] < timedelta(minutes=rule.minutes - 1) - SPREAD_SLACK):
        return None  # not enough recent readings to tell
    if all(value > rule.over for _, value in last):
        return "over"
    if all(value <= rule.clear for _, value in last):
        return "clear"
    return None


async def evaluate(db: AsyncSession) -> tuple[list[MachineAlert], list[MachineAlert]]:
    """Starts and ends alerts from the readings saved so far. Commits. Returns the alerts that
    started and those that ended."""
    moment = store.now()
    open_alerts = {(a.rule, a.sensor): a for a in await db.scalars(
        select(MachineAlert).where(MachineAlert.ended_at.is_(None))
        .execution_options(populate_existing=True))}
    started, ended = [], []
    for rule in RULES:
        pattern = rule.pattern()
        found = await store.recent(db, [rule.like()],
                                   timedelta(minutes=rule.minutes + SLACK_MINUTES))
        for sensor, readings in found.items():
            if not pattern.match(sensor):
                continue
            newest = readings[0][1]
            verdict = judge(rule, readings, moment)
            alert = open_alerts.pop((rule.id, sensor), None)
            if alert:
                # Every reading since it started counts, however late a run came
                highest = await store.peak_since(db, sensor, alert.started_at)
                alert.value = newest
                alert.peak = max(v for v in (alert.peak, newest, highest) if v is not None)
                if verdict == "clear":
                    alert.ended_at, alert.ended_why = moment, "clear"
                    ended.append(alert)
            elif verdict == "over":
                # Every reading in the minutes judged, not only the newest of each minute
                oldest = int(last_minutes(rule, readings)[-1][0].timestamp() // 60)
                alert = MachineAlert(rule=rule.id, sensor=sensor, severity=rule.severity,
                                     threshold=rule.over, value=newest,
                                     peak=max(value for taken_at, value in readings
                                              if taken_at.timestamp() // 60 >= oldest),
                                     started_at=moment)
                db.add(alert)
                started.append(alert)
    # What is left had no recent readings: a disk that is gone, nvidia-smi failing, the Windows
    # side stopped. Closed once it has been silent for STALE_MINUTES while APEX kept reading
    silent_since = moment - timedelta(minutes=STALE_MINUTES)
    if open_alerts and await store.collected_throughout(db, silent_since):
        for alert in open_alerts.values():
            last = await store.sensor_last_seen(db, alert.sensor)
            if last is None or last < silent_since:
                # Its readings since the last run, too old for the window above, still count,
                # up to the reading the silence was judged by (not one saved since)
                highest = (await store.peak_since(db, alert.sensor, alert.started_at, last)
                           if last is not None else None)
                if highest is not None:
                    alert.peak = max(v for v in (alert.peak, highest) if v is not None)
                    # And its last figure is that same last reading, as the end message says
                    final = await store.last_value(db, alert.sensor, alert.started_at, last)
                    if final is not None:
                        alert.value = final
                alert.ended_at, alert.ended_why = moment, "stale"
                ended.append(alert)
    await db.commit()
    for alert in started:
        await emit("machine.alert_started", "sentinel", module="sentinel", target=alert.sensor[:50],
                   status="error", payload={"rule": alert.rule, "sensor": alert.sensor,
                                            "value": alert.value, "threshold": alert.threshold})
    for alert in ended:
        await emit("machine.alert_ended", "sentinel", module="sentinel", target=alert.sensor[:50],
                   payload={"rule": alert.rule, "sensor": alert.sensor, "value": alert.value,
                            "peak": alert.peak, "why": alert.ended_why})
    return started, ended


def can_send() -> bool:
    settings = get_settings()
    return bool(settings.telegram_bot_token and settings.telegram_owner_chat_id)


async def _send(text: str) -> bool:
    from src.supervisor import send  # Austin's token, straight to Telegram, as the supervisor does
    settings = get_settings()
    return await send(settings.telegram_bot_token, settings.telegram_owner_chat_id, text)


async def _request(db: AsyncSession, request_id, lock: bool = False) -> ApprovalRequest | None:
    query = select(ApprovalRequest).where(ApprovalRequest.id == request_id).execution_options(
        populate_existing=True)
    if lock:
        query = query.with_for_update()
    return (await db.execute(query)).scalar_one_or_none()


TOLD, WAITING, FAILED = "told", "waiting", "failed"


async def tell(db: AsyncSession, alert: MachineAlert, which: str, text: str,
               refile: bool = True) -> str:
    """Tells Hunter that an alert started or ended (which: "start" or "end"), through an approval
    request at sentinel.monitor's level. Commits. Returns
    - TOLD: sent, or Austin's approval notice for the request went out, or Hunter decided on it;
    - WAITING: the request waits for Austin's notice; looked at again on the next run;
    - FAILED: the message could not be sent; tried again on the next run."""
    request_id = getattr(alert, f"{which}_request_id")
    if request_id is None:
        req = await approvals.create(
            db, kind=ALERT_TYPE, title=text[:200], description=text, requested_by=REQUESTED_BY,
            proposed_action={"notify_only": True, "rule": alert.rule, "sensor": alert.sensor,
                             "alert_id": str(alert.id), "message": which},
            expires_in_minutes=REQUEST_EXPIRES_MINUTES)
        setattr(alert, f"{which}_request_id", req.id)
        await db.commit()
        request_id = req.id
    req = await _request(db, request_id)
    if req is not None and (req.status == "cancelled"
                            or (req.status == "expired" and req.telegram_message_id)):
        pass  # someone cancelled it, or Austin's notice went out before it expired: final
    elif req is None or req.status == "expired":
        # Gone, or expired before it reached Hunter: filed again, once
        setattr(alert, f"{which}_request_id", None)
        await db.commit()
        return await tell(db, alert, which, text, refile=False) if refile else FAILED
    result = TOLD
    if req.status == "approved" and req.level == "L4" and req.outcome is None:
        await db.commit()  # nothing stays held while Telegram answers
        result = TOLD if await _send(text) else FAILED
        if result == TOLD and (req := await _request(db, request_id, lock=True)) and req.outcome is None:
            await approvals.record_outcome(db, req, "ok", REQUESTED_BY)
    elif req.status in approval_rules.OPEN and not req.telegram_message_id:
        # Austin's approval notice is the message, and it has not gone out yet. If it never does,
        # the request expires and is filed again
        result = WAITING
    # Otherwise the notice went out, or Hunter decided on it, or it was sent before
    if result == TOLD:
        setattr(alert, f"{which}_told_at", store.now())
    await db.commit()
    return result


async def tell_all(db: AsyncSession) -> int:
    """Sends every alert message not sent yet: open alerts' starts, then ended alerts' ends.
    Returns how many could not be sent. Without Telegram set up nothing is filed or sent: the
    alerts wait untold, and go out once it is (an ended one only within TELL_WITHIN)."""
    if not can_send():
        return 0
    unsent = 0
    moment = store.now()
    starts = list(await db.scalars(
        select(MachineAlert).where(MachineAlert.start_told_at.is_(None),
                                   MachineAlert.ended_at.is_(None))
        .order_by(MachineAlert.started_at)))
    for alert in starts:
        rule = rule_by_id(alert.rule)
        if rule and await tell(db, alert, "start", start_text(rule, alert)) == FAILED:
            unsent += 1
    ends = list(await db.scalars(
        select(MachineAlert).where(MachineAlert.end_told_at.is_(None),
                                   MachineAlert.ended_at.is_not(None))
        .order_by(MachineAlert.ended_at)))
    for alert in ends:
        rule = rule_by_id(alert.rule)
        if rule is None or alert.ended_at < moment - TELL_WITHIN:
            alert.end_told_at = moment  # given up: too old, or its rule is gone
            await db.commit()
            continue
        if alert.start_told_at is None and alert.start_request_id is not None:
            # One read, under the lock, decides what the start needs, so a decision made in
            # between (APEX resumed and it was approved, or Hunter acted on it) can't slip past
            start = await _request(db, alert.start_request_id, lock=True)
            if start and start.status == "approved" and start.level == "L4" and start.outcome is None:
                # Its start was filed but never sent (Telegram was down all along): the end
                # message goes out on the start's request, which then has its outcome
                result = await tell(db, alert, "start", end_text(rule, alert))
                if result == TOLD:
                    alert.end_told_at = alert.start_told_at
                    await db.commit()
                unsent += result == FAILED
                continue
            # Still waiting for Austin's notice: withdrawn, so "over the limit" does not come
            # after the recovery. One whose notice went out, or that Hunter began confirming,
            # stays as it is: he has seen it, and it expires
            if start is not None and start.status == "pending" and start.telegram_message_id is None:
                await approvals.cancel(db, start, REQUESTED_BY)
        if alert.start_told_at is None:
            alert.start_told_at = moment  # told by its notice, or never: the end message follows
        if await tell(db, alert, "end", end_text(rule, alert)) == FAILED:
            unsent += 1
    return unsent


def rules_summary() -> list[dict]:
    return [{"id": rule.id, "sensors": rule.sensors, "label": rule.label, "over": rule.over,
             "clear": rule.clear, "minutes": rule.minutes, "severity": rule.severity,
             "unit": unit_of(rule.sensors)} for rule in RULES]


