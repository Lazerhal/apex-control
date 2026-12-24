"""How a machine reading is named, and what unit it is in.

A sensor name is a dotted, lower-case name whose last part ends in its unit, or is it:

    gpu0.temp_c   gpu0.vram_used_pct   cpu.util_pct   disk.root.used_pct   fan.cpu_fan.rpm

The unit comes from the name, so a reading is just a name, a value and a time. Each reading also
says which source sent it (SOURCES).
"""
import math
import re
from dataclasses import dataclass
from datetime import datetime

# Where readings come from: APEX's own collectors in WSL, and the Windows side (Morpheus)
SOURCES = ("nvidia", "linux", "windows")

# Letters, digits and _ or -, in dotted parts. At most MAX_SENSOR_CHARS
SENSOR_PATTERN = r"^[a-z][a-z0-9_]*(\.[a-z0-9][a-z0-9_-]*)*$"
MAX_SENSOR_CHARS = 100
_SENSOR = re.compile(SENSOR_PATTERN)

# The end of the name, and the unit it means. A name with none of these has no unit
UNITS = (
    ("_pct", "%"), ("_c", "°C"), ("_mb", "MB"), ("_gb", "GB"), ("_w", "W"), ("_rpm", "rpm"),
    ("_mhz", "MHz"), ("_v", "V"), ("_min", "min"),
)

# No real reading is this large; anything beyond is a fault in what sent it
MAX_ABS_VALUE = 1e9


@dataclass(frozen=True)
class Reading:
    sensor: str
    value: float
    source: str
    taken_at: datetime | None = None  # None: when it is saved


def valid_name(sensor: str) -> bool:
    return len(sensor) <= MAX_SENSOR_CHARS and bool(_SENSOR.match(sensor))


def valid_value(value: float) -> bool:
    return math.isfinite(value) and abs(value) <= MAX_ABS_VALUE


def unit_of(sensor: str) -> str:
    last = sensor.rsplit(".", 1)[-1]
    for ending, unit in UNITS:
        if last.endswith(ending) or last == ending[1:]:  # fan.cpu_fan.rpm as well as power_w
            return unit
    return ""


def slug(text: str) -> str:
    """A name part made from free text: a disk path or a fan's label. "/" is root, "/mnt/f" is
    mnt_f, "CPU Fan #1" is cpu_fan_1."""
    part = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")
    return part or "root"
