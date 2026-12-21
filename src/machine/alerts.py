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

from src import approvals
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
# An ended alert whose message never went out is given up after this
TELL_WITHIN = timedelta(hours=24)


@dataclass(frozen=True)
class Rule:
    id: str
    sensors: str  # the sensor names it watches; * stands for one name part, e.g. gpu*.temp_c
    label: str  # what it is called in a message; {} is what * stood for
    over: float  # it starts above this
    clear: float  # and is over at or below this
    minutes: int  # for this many readings in a row (one a minute)
    severity: str = "warning"

    def pattern(self) -> re.Pattern:
        return re.compile("^" + re.escape(self.sensors).replace(r"\*", "([a-z0-9_-]+)") + "$")

    def like(self) -> str:
        return self.sensors.replace("_", r"\_").replace("*", "%")

    def name_of(self, sensor: str) -> str:
        found = self.pattern().match(sensor)
        part = found.group(1) if found and found.groups() else ""
        return self.label.format(part.replace("_", " ")) if "{}" in self.label else self.label


# The GPU, CPU and disk limits are well under what the parts stand (most GPUs slow themselves down
# at about 83 to 90°C). Sensors marked Windows come from the Windows side (windows.py)
RULES = (
    Rule("gpu_temp", "gpu*.temp_c", "GPU {} temperature", over=85, clear=78, minutes=3),
    Rule("gpu_hotspot", "gpu*.hotspot_c", "GPU {} hot spot", over=100, clear=90, minutes=3),  # Windows
    Rule("gpu_vram", "gpu*.vram_used_pct", "GPU {} memory (VRAM)", over=97, clear=90, minutes=10),
    Rule("cpu_temp", "cpu.temp_c", "CPU temperature", over=90, clear=80, minutes=3),  # Windows
    Rule("wsl_memory", "mem.used_pct", "WSL memory use", over=95, clear=85, minutes=5),
    Rule("pc_memory", "host.mem.used_pct", "PC memory use", over=95, clear=85, minutes=5),  # Windows
    Rule("disk_full", "disk.*.used_pct", "Disk {}", over=90, clear=85, minutes=3),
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
    return (f"⚠️ {rule.name_of(alert.sensor)} is at {fmt(alert.sensor, alert.value)}: over "
            f"{fmt(alert.sensor, rule.over)} for {rule.minutes} minutes ({alert.sensor})")


def end_text(rule: Rule, alert: MachineAlert) -> str:
    return (f"✅ {rule.name_of(alert.sensor)} is back to {fmt(alert.sensor, alert.value)} "
            f"(highest {fmt(alert.sensor, alert.peak)}, over the limit for "
            f"{duration(alert.started_at, alert.ended_at)})")


def rule_by_id(rule_id: str) -> Rule | None:
    return next((rule for rule in RULES if rule.id == rule_id), None)


def judge(rule: Rule, readings: list[tuple[datetime, float]], moment: datetime) -> str | None:
    """"over" if the last rule.minutes readings are all over the limit, "clear" if all at or under
    the clear level, else None. readings are newest first."""
    last = readings[:rule.minutes]
    if len(last) < rule.minutes or last[-1][0] < moment - timedelta(minutes=rule.minutes + SLACK_MINUTES):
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
        select(MachineAlert).where(MachineAlert.ended_at.is_(None)))}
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
            alert = open_alerts.get((rule.id, sensor))
            if alert:
                alert.value, alert.peak = newest, max(alert.peak, newest)
                if verdict == "clear":
                    alert.ended_at = moment
                    ended.append(alert)
            elif verdict == "over":
                alert = MachineAlert(rule=rule.id, sensor=sensor, severity=rule.severity,
                                     threshold=rule.over, value=newest,
                                     peak=max(value for _, value in readings[:rule.minutes]),
                                     started_at=moment)
                db.add(alert)
                started.append(alert)
    await db.commit()
    for alert in started:
        await emit("machine.alert_started", "sentinel", module="sentinel", target=alert.sensor[:50],
                   status="error", payload={"rule": alert.rule, "sensor": alert.sensor,
                                            "value": alert.value, "threshold": alert.threshold})
    for alert in ended:
        await emit("machine.alert_ended", "sentinel", module="sentinel", target=alert.sensor[:50],
                   payload={"rule": alert.rule, "sensor": alert.sensor, "value": alert.value,
                            "peak": alert.peak})
    return started, ended


async def _send(text: str) -> bool:
    from src.supervisor import send  # Austin's token, straight to Telegram, as the supervisor does
    settings = get_settings()
    if not (settings.telegram_bot_token and settings.telegram_owner_chat_id):
        logger.warning("Machine alert not sent: Telegram is not set up")
        return True  # nowhere to send it: trying again would not help
    return await send(settings.telegram_bot_token, settings.telegram_owner_chat_id, text)


async def tell(db: AsyncSession, alert: MachineAlert, which: str, text: str) -> bool:
    """Tells Hunter that an alert started or ended (which: "start" or "end"), through an approval
    request at sentinel.monitor's level. True once he has been told, or the request waits for him
    (Austin's approval notice tells him then). Commits."""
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
    req = (await db.execute(select(ApprovalRequest).where(ApprovalRequest.id == request_id)
                            .with_for_update())).scalar_one_or_none()
    told = True
    if req is not None and req.status == "approved" and req.level == "L4" and req.outcome is None:
        told = await _send(text)
        if told:
            await approvals.record_outcome(db, req, "ok", REQUESTED_BY)
    # Otherwise it waits for Hunter, and Austin's approval notice is the message; or he has
    # already decided on it, or it is gone
    if told:
        setattr(alert, f"{which}_told_at", store.now())
    await db.commit()
    return told


async def tell_all(db: AsyncSession) -> int:
    """Sends every alert message not sent yet: open alerts' starts, then ended alerts' ends.
    Returns how many could not be sent."""
    unsent = 0
    moment = store.now()
    starts = list(await db.scalars(
        select(MachineAlert).where(MachineAlert.start_told_at.is_(None),
                                   MachineAlert.ended_at.is_(None))
        .order_by(MachineAlert.started_at)))
    for alert in starts:
        rule = rule_by_id(alert.rule)
        if rule and not await tell(db, alert, "start", start_text(rule, alert)):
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
        if alert.start_told_at is None:
            # Never told it started (Telegram was down all along): the end message says it all
            alert.start_told_at = moment
        if not await tell(db, alert, "end", end_text(rule, alert)):
            unsent += 1
    return unsent


def rules_summary() -> list[dict]:
    return [{"id": rule.id, "sensors": rule.sensors, "label": rule.label, "over": rule.over,
             "clear": rule.clear, "minutes": rule.minutes, "severity": rule.severity,
             "unit": unit_of(rule.sensors)} for rule in RULES]


