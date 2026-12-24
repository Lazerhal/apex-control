"""The never-sleep guard's readings: every power plan's sleep and hibernate timers on wall power.

The build node must never sleep or hibernate while it runs on wall power: it went to sleep once
under the default timers of power plans that had just been added (master plan, Stage 3, Hunter,
Dec 23). So every round reads, for each power plan Windows has (not only the active one, since
the modes switch plans), how long the PC may sit idle on wall power before it sleeps and before
it hibernates, and sends it as

    power.plan.<plan>.sleep_ac_min        0 means never
    power.plan.<plan>.hibernate_ac_min    0 means never

<plan> is the plan's name made into a name part ("Power saver" is power_saver). APEX alerts
through Austin when any of them is above 0 (src/machine/alerts.py). The display turning off is
fine and not read here.

This only reads, through powrprof's read calls (PowerEnumerate, PowerReadFriendlyName,
PowerReadACValueIndex): nothing on Windows is changed. Fixing a timer is Hunter's, in Power
Options. Battery (DC) timers are left out: on battery the UPS-safe shutdown flow decides.
"""
import ctypes
import re
import sys
import uuid
from dataclasses import dataclass

# powrprof's names for the settings (winnt.h)
SLEEP_SUBGROUP = "238c9fa8-0aad-41ed-83f4-97be242c8f20"  # GUID_SLEEP_SUBGROUP
SLEEP_AFTER = "29f6c1db-86da-48c5-9fdb-f2b67b1f44da"  # GUID_STANDBY_TIMEOUT: "Sleep after"
HIBERNATE_AFTER = "9d7815a6-7ee4-497e-8888-515a05f02364"  # GUID_HIBERNATE_TIMEOUT
ACCESS_SCHEME = 16
ERROR_SUCCESS = 0
ERROR_FILE_NOT_FOUND = 2  # a setting the plan doesn't have (e.g. hibernate where it's off)
ERROR_MORE_DATA = 234
ERROR_NO_MORE_ITEMS = 259
MAX_PLANS = 20  # two readings each, well inside what APEX takes in one request
MAX_NAME_PART = 40  # so a sensor name stays inside APEX's 100 characters


class SleepReadError(Exception):
    pass


@dataclass(frozen=True)
class Plan:
    name: str
    sleep_ac_s: int | None  # seconds idle on wall power before sleep; 0 never; None not there
    hibernate_ac_s: int | None  # the same for hibernate


def part(name: str) -> str:
    """A plan's name as a sensor name part, as APEX's sensors.slug makes it ("Power saver" is
    power_saver), cut to MAX_NAME_PART."""
    text = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:MAX_NAME_PART].strip("_")
    return text or "plan"


def minutes(seconds: int | None) -> float | None:
    return None if seconds is None else round(seconds / 60, 1)


def readings(plans: list[Plan] | None) -> list[tuple[str, float]]:
    """Two readings a plan, in minutes (0 never). Two plans whose names make the same part are
    told apart by _2, _3... in the order Windows lists them. A timer the plan doesn't have is
    left out."""
    if not plans:
        return []
    out, seen = [], set()
    for plan in plans[:MAX_PLANS]:
        base = name = part(plan.name)
        n = 1
        while name in seen:
            n += 1
            name = f"{base}_{n}"
        seen.add(name)
        for kind, seconds in (("sleep", plan.sleep_ac_s), ("hibernate", plan.hibernate_ac_s)):
            if (value := minutes(seconds)) is not None:
                out.append((f"power.plan.{name}.{kind}_ac_min", value))
    return out


# ── Reading them on Windows ───────────────────────────────────────

class _Guid(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_ulong), ("Data2", ctypes.c_ushort),
                ("Data3", ctypes.c_ushort), ("Data4", ctypes.c_ubyte * 8)]


def _guid(text: str) -> _Guid:
    return _Guid.from_buffer_copy(uuid.UUID(text).bytes_le)


def _name(powrprof, scheme: _Guid) -> str:
    size = ctypes.c_ulong(0)
    err = powrprof.PowerReadFriendlyName(None, ctypes.byref(scheme), None, None, None,
                                         ctypes.byref(size))
    if err not in (ERROR_SUCCESS, ERROR_MORE_DATA) or size.value == 0:
        return str(uuid.UUID(bytes_le=bytes(scheme)))
    buffer = ctypes.create_string_buffer(size.value)
    if powrprof.PowerReadFriendlyName(None, ctypes.byref(scheme), None, None, buffer,
                                      ctypes.byref(size)) != ERROR_SUCCESS:
        return str(uuid.UUID(bytes_le=bytes(scheme)))
    return buffer.raw[:size.value].decode("utf-16-le", errors="replace").rstrip("\x00")


def _timer(powrprof, scheme: _Guid, setting: str) -> int | None:
    value = ctypes.c_ulong(0)
    err = powrprof.PowerReadACValueIndex(None, ctypes.byref(scheme), ctypes.byref(_guid(
        SLEEP_SUBGROUP)), ctypes.byref(_guid(setting)), ctypes.byref(value))
    if err == ERROR_FILE_NOT_FOUND:
        return None
    if err != ERROR_SUCCESS:
        raise SleepReadError(f"Windows did not give a power plan's sleep timers "
                             f"(PowerReadACValueIndex error {err})")
    return int(value.value)


def read() -> list[Plan] | None:
    """Every power plan's timers now. None off Windows (the tests, a check in WSL). Raises
    SleepReadError when Windows doesn't answer."""
    if sys.platform != "win32":
        return None
    powrprof = ctypes.windll.powrprof  # type: ignore[attr-defined]
    plans = []
    for index in range(MAX_PLANS):
        scheme = _Guid()
        size = ctypes.c_ulong(ctypes.sizeof(_Guid))
        err = powrprof.PowerEnumerate(None, None, None, ACCESS_SCHEME, index,
                                      ctypes.byref(scheme), ctypes.byref(size))
        if err == ERROR_NO_MORE_ITEMS:
            break
        if err != ERROR_SUCCESS:
            raise SleepReadError(f"Windows did not list its power plans (PowerEnumerate error "
                                 f"{err})")
        plans.append(Plan(_name(powrprof, scheme), _timer(powrprof, scheme, SLEEP_AFTER),
                          _timer(powrprof, scheme, HIBERNATE_AFTER)))
    if not plans:
        raise SleepReadError("Windows listed no power plans")
    return plans
