"""What the Windows side sends in: the readings APEX can't take from WSL.

WSL sees the GPU (nvidia-smi) but not the CPU's temperature, the fans, the motherboard or
Windows' own CPU and memory figures. Those come from LibreHardwareMonitor on Windows (memory from
Windows itself, since LibreHardwareMonitor's RAM readings stay off), through the Windows agent
(Morpheus, windows/morpheus_agent). Until it runs, nothing sends them: the Machine
page shows the Windows source as not connected, and the alert rules for its sensors stay quiet.

The agent sends them with POST /api/machine/readings (X-Bot-Auth with its own key,
APEX_MORPHEUS_KEY), about once a minute:

    {"source": "windows", "taken_at": "2026-12-21T21:30:00Z",
     "readings": [{"sensor": "cpu.temp_c", "value": 61.5}, {"sensor": "fan.cpu_fan.rpm", "value": 980}]}

taken_at is optional (default: when it arrives) and must be within MAX_SKEW of APEX's clock: the
alert rules only judge readings of the last few minutes. Leave it out if the clocks may differ. The
names follow src/machine/sensors.py, and may not be one APEX reads itself (collect.OWN_SENSORS),
so no sensor has two sources. EXPECTED lists the ones the alert rules and the Machine page
look for; anything else that fits the pattern is kept too.
"""

from datetime import datetime, timedelta

from src.machine.collect import OWN_SENSORS
from src.machine.sensors import Reading, slug, valid_name, valid_value

SOURCE = "windows"

EXPECTED = {
    "cpu.temp_c": "CPU package temperature",
    "cpu.power_w": "CPU package power",
    "host.cpu.util_pct": "Windows' CPU use, all of it (WSL's own is cpu.util_pct)",
    "host.mem.used_pct": "Windows' memory use",
    "gpu0.hotspot_c": "GPU hot spot temperature (nvidia-smi only has the core)",
    "gpu0.fan.rpm": "GPU fan speed, where WSL's nvidia-smi has none",
    "board.temp_c": "Motherboard temperature",
    "fan.<name>.rpm": "Each fan LibreHardwareMonitor shows, named with fan_name(), and each fan or "
                      "pump only Fan Control sees (Corsair's iCUE ones), by its name there",
    "fan_control.running": "1 while Fan Control runs on Windows, else 0 (sent once the agent's "
                           "settings list a Fan Control config)",
    "fan_control.speeds": "1 when Fan Control gave the agent its live speeds this round, else 0 "
                          "(not sent while it is closed)",
    "drive.<letter>.temp_c": "Each drive's temperature, e.g. drive.c.temp_c (the agent's "
                             "drive_letters; without one, the drive's name)",
    "ups.on_battery": "1 while the PC runs on the UPS's battery, else 0",
    "ups.charge_pct": "The UPS battery's charge",
    "ups.runtime_min": "How long the UPS battery lasts at this load, in minutes",
    "power.plan.<plan>.sleep_ac_min": "The never-sleep guard: minutes idle on wall power before "
                                      "this power plan puts the PC to sleep, 0 never (each plan "
                                      "Windows has, its name made a name part: power_saver)",
    "power.plan.<plan>.hibernate_ac_min": "The same for hibernate, 0 never",
    "power.guard.unseen": "How many timers the never-sleep guard can't watch this round, 0 "
                          "when it sees them all",
}

# How far a reading's own time may be from APEX's clock. No more than the alert rules' slack
# (alerts.SLACK_MINUTES), or a slow clock's readings would never count
MAX_SKEW = timedelta(minutes=2)
# Readings in one request
MAX_READINGS = 200


class Rejected(ValueError):
    pass


def fan_name(label: str) -> str:
    """The sensor name for a fan LibreHardwareMonitor shows as label ("CPU Fan #1" is
    fan.cpu_fan_1.rpm)."""
    return f"fan.{slug(label)}.rpm"


def readings_from(items: list[tuple[str, float]], taken_at: datetime | None,
                  moment: datetime) -> list[Reading]:
    """The readings of one request from the Windows side, checked. Raises Rejected."""
    if taken_at is not None and abs(taken_at - moment) > MAX_SKEW:
        raise Rejected("taken_at is more than 2 minutes from APEX's clock: leave it out to use "
                       "the time it arrives")
    if len(items) > MAX_READINGS:
        raise Rejected(f"at most {MAX_READINGS} readings at once")
    seen = set()
    readings = []
    for sensor, value in items:
        if not valid_name(sensor):
            raise Rejected(f"not a sensor name: {sensor[:100]!r}")
        if not valid_value(value):
            raise Rejected(f"{sensor}: not a usable value")
        if OWN_SENSORS.match(sensor):
            raise Rejected(f"{sensor} is read by APEX itself in WSL, not sent in")
        if sensor in seen:
            raise Rejected(f"{sensor} is in the list twice")
        seen.add(sensor)
        readings.append(Reading(sensor, float(value), SOURCE, taken_at or moment))
    return readings
