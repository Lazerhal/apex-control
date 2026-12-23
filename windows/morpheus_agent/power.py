"""The UPS's state as Windows sees it (the "UPS signal" of the master plan).

The APC Smart-UPS on USB shows up in Windows as a battery, so GetSystemPowerStatus says whether
the PC runs on mains or on the battery, how full it is and how long it lasts. This only reads:
the UPS-safe shutdown flow is its own item in Stage 3 and lives in APEX Core, not here.
"""
import ctypes
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

NO_BATTERY = 128
UNKNOWN = 255
UNKNOWN_TIME = 0xFFFFFFFF


@dataclass(frozen=True)
class UpsState:
    on_battery: bool | None  # None: Windows doesn't know the power source (ACLineStatus 255)
    charge_pct: float | None
    runtime_min: float | None

    def as_dict(self) -> dict:
        return {"on_battery": self.on_battery, "charge_pct": self.charge_pct,
                "runtime_min": self.runtime_min}


class _SystemPowerStatus(ctypes.Structure):
    _fields_ = [("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte),
                ("BatteryLifePercent", ctypes.c_ubyte), ("SystemStatusFlag", ctypes.c_ubyte),
                ("BatteryLifeTime", ctypes.c_ulong), ("BatteryFullLifeTime", ctypes.c_ulong)]


def from_status(ac_line: int, battery_flag: int, percent: int, seconds: int) -> UpsState | None:
    """The state from GetSystemPowerStatus's fields. None: Windows sees no battery (no UPS).

    BatteryFlag is a set of bits, 128 meaning no battery; 255 is not a set of bits but
    "unknown", so it doesn't say there is no battery and the power source is still read."""
    if battery_flag != UNKNOWN and battery_flag & NO_BATTERY:
        return None
    # 0 offline (on battery), 1 online, 255 unknown: unknown is never reported as mains
    return UpsState(on_battery=None if ac_line == UNKNOWN else ac_line == 0,
                    charge_pct=None if percent == UNKNOWN else float(percent),
                    runtime_min=None if seconds in (UNKNOWN_TIME, -1) else round(seconds / 60, 1))


def read() -> UpsState | None:
    """The UPS's state now. None off Windows, or when Windows sees no battery."""
    if sys.platform != "win32":
        return None
    status = _SystemPowerStatus()
    if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status)):  # type: ignore[attr-defined]
        return None
    return from_status(status.ACLineStatus, status.BatteryFlag, status.BatteryLifePercent,
                       status.BatteryLifeTime)


def booted_at(uptime_ms: int | None = None, now: datetime | None = None) -> str | None:
    """When Windows last booted, in UTC to the second: now less GetTickCount64. APEX reads it
    in /health to tell a Windows reboot after its UPS shutdown from WSL or this agent restarting
    alone. The flow's `shutdown /s` is a full shutdown (Fast Startup only applies to /hybrid),
    so the count starts again at the next boot. None off Windows."""
    if uptime_ms is None:
        if sys.platform != "win32":
            return None
        tick = ctypes.windll.kernel32.GetTickCount64  # type: ignore[attr-defined]
        tick.restype = ctypes.c_uint64
        uptime_ms = int(tick())
    moment = (now or datetime.now(timezone.utc)) - timedelta(milliseconds=uptime_ms)
    return moment.replace(microsecond=0).isoformat()


def readings(state: UpsState | None) -> list[tuple[str, float]]:
    if state is None:
        return []
    out = [] if state.on_battery is None else [("ups.on_battery",
                                                1.0 if state.on_battery else 0.0)]
    if state.charge_pct is not None:
        out.append(("ups.charge_pct", state.charge_pct))
    if state.runtime_min is not None:
        out.append(("ups.runtime_min", state.runtime_min))
    return out
