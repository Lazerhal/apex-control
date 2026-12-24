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
PowerReadACValueIndex, PowerGetActiveScheme): nothing on Windows is changed. Fixing a timer is Hunter's, in Power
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
MAX_PLANS = 20  # sent: two readings each, well inside what APEX takes in one request
MAX_LISTED = 1000  # read: Windows' list is read to its end, this only stops a runaway
MAX_NAME_PART = 40  # so a sensor name stays inside APEX's 100 characters


class SleepReadError(Exception):
    pass


@dataclass(frozen=True)
class Plan:
    name: str
    sleep_ac_s: int | None  # seconds idle on wall power before sleep; 0 never; None not there
    hibernate_ac_s: int | None  # the same for hibernate
    guid: str | None = None  # the plan's own id, which never changes
    active: bool = False  # the plan Windows uses now


def part(name: str, guid: str | None = None) -> str:
    """A plan's name as a sensor name part, as APEX's sensors.slug makes it ("Power saver" is
    power_saver), cut to MAX_NAME_PART. A name with no letters a to z or digits ("省电") is
    plan_ and the start of the plan's id, so Austin's message still points at one plan."""
    text = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:MAX_NAME_PART].strip("_")
    if text:
        return text
    return f"plan_{guid.replace('-', '')[:8]}" if guid else "plan"


def minutes(seconds: int | None) -> float | None:
    """Seconds as minutes to one decimal. 0 is kept for Never alone: a timer of a few seconds
    is still a timer, so it is at least 0.1."""
    if seconds is None:
        return None
    return 0.0 if seconds <= 0 else max(0.1, round(seconds / 60, 1))


def would_sleep(plan: Plan) -> bool:
    return any(s is not None and s > 0 for s in (plan.sleep_ac_s, plan.hibernate_ac_s))


def names(plans: list[Plan]) -> list[str]:
    """Each plan's name part. Two plans whose names make the same part are told apart by their
    ids: the one with the lowest id keeps the plain part, each other one gets the start of its
    own id (balanced_381b4222), so a name always stays with its plan whatever order Windows
    lists them in. Plans with no id (none on Windows) are numbered in list order instead."""
    bases = [part(plan.name, plan.guid) for plan in plans]
    out = list(bases)
    for base in set(bases):
        same = [i for i, b in enumerate(bases) if b == base]
        if len(same) < 2:
            continue
        if all(plans[i].guid for i in same):
            for i in sorted(same, key=lambda i: plans[i].guid)[1:]:
                out[i] = f"{base}_{plans[i].guid.replace('-', '')[:8]}"
        else:
            for n, i in enumerate(same[1:], start=2):
                out[i] = f"{base}_{n}"
    # A made name can match another plan's own ("Balanced 9a1d7f3e"): the made one moves on
    taken = set(bases)
    seen: set[str] = set()
    for i, name in enumerate(out):
        if name in seen or (name != bases[i] and name in taken - {bases[i]}):
            n, stem = 2, name
            while f"{stem}_{n}" in seen or f"{stem}_{n}" in taken:
                n += 1
            name = out[i] = f"{stem}_{n}"
        seen.add(name)
    return out


def chosen(plans: list[Plan]) -> list[tuple[str, Plan]]:
    """The plans sent, with their names: all of them up to MAX_PLANS; past it, every plan that
    would let the PC sleep first, then the plan in use, then the rest."""
    named = list(zip(names(plans), plans))
    if len(named) <= MAX_PLANS:
        return named
    return sorted(named, key=lambda x: (not would_sleep(x[1]), not x[1].active))[:MAX_PLANS]


def readings(plans: list[Plan] | None) -> list[tuple[str, float]]:
    """Two readings a plan, in minutes (0 never), for the plans chosen() picks. A timer the
    plan doesn't have, or that Windows wouldn't give, is left out (problems says which)."""
    if not plans:
        return []
    out = []
    for name, plan in chosen(plans):
        for kind, seconds in (("sleep", plan.sleep_ac_s), ("hibernate", plan.hibernate_ac_s)):
            if (value := minutes(seconds)) is not None:
                out.append((f"power.plan.{name}.{kind}_ac_min", value))
    return out


class Plans(list):
    """read()'s answer: the plans, whether Windows' list was read to its end, and the timers
    Windows wouldn't give."""
    complete = True

    def __init__(self, *args):
        super().__init__(*args)
        self.unreadable: list[tuple[str, str]] = []  # (sleep or hibernate, what went wrong)


GUARD_SENSOR = "power.guard.unseen"


def _unreadable(plans) -> list[tuple[str, str]]:
    return list(getattr(plans, "unreadable", []))


def no_sleep_setting(plans: list[Plan]) -> int:
    """Plans that gave no "Sleep after" setting, though Windows wasn't asked in vain: Windows
    still has a sleep timeout for them, unseen, so each counts as unseen. A missing hibernate
    setting is just hibernate being off, and counts for nothing."""
    unread = sum(kind == "sleep" for kind, _ in _unreadable(plans))
    return sum(plan.sleep_ac_s is None for plan in plans) - unread


def unseen(plans: list[Plan] | None) -> float:
    """How many timers the guard can't watch: those Windows wouldn't give, plans with no sleep
    setting, the sleep-enabled plans left out past MAX_PLANS, and 1 for a list Windows didn't
    finish. Sent each round as GUARD_SENSOR, so APEX alerts when the guard itself goes blind
    (src/machine/alerts.py)."""
    if not plans:
        return 0.0
    missed = (sum(would_sleep(plan) for plan in plans)
              - sum(would_sleep(plan) for _, plan in chosen(plans))) if len(plans) > MAX_PLANS else 0
    return float(len(_unreadable(plans)) + no_sleep_setting(plans) + missed
                 + (0 if getattr(plans, "complete", True) else 1))


def problems(plans: list[Plan] | None) -> str | None:
    """What to report when not every plan's timers are read and sent, else None."""
    if not plans:
        return None
    found = [text for _, text in _unreadable(plans)]
    if missing := no_sleep_setting(plans):
        found.append(f"{missing} power plans gave no sleep timer setting, so when they let the "
                     f"PC sleep can't be seen")
    if not getattr(plans, "complete", True):
        found.append(f"Windows lists more than {MAX_LISTED} power plans and the rest weren't "
                     f"read, so a plan that lets the PC sleep may be missed")
    if len(plans) > MAX_PLANS:
        sleepy = sum(would_sleep(plan) for plan in plans)
        missed = sleepy - sum(would_sleep(plan) for _, plan in chosen(plans))
        found.append(
            f"Windows has {len(plans)} power plans; only {MAX_PLANS} are sent (every one that "
            f"would let the PC sleep first, then the one in use)"
            + (f", and {missed} of the {sleepy} that would let it sleep aren't sent"
               if missed else "")
            + ". Delete the plans you don't use")
    return "; ".join(found) or None


# ── Reading them on Windows ───────────────────────────────────────

class _Guid(ctypes.Structure):
    # Fixed widths (a GUID is 16 bytes everywhere), so the same layout is tested on Linux
    _fields_ = [("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16),
                ("Data3", ctypes.c_uint16), ("Data4", ctypes.c_uint8 * 8)]


def _guid(text: str) -> _Guid:
    return _Guid.from_buffer_copy(uuid.UUID(text).bytes_le)


def _name(powrprof, scheme: _Guid) -> str:
    size = ctypes.c_uint32(0)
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
    value = ctypes.c_uint32(0)
    err = powrprof.PowerReadACValueIndex(None, ctypes.byref(scheme), ctypes.byref(_guid(
        SLEEP_SUBGROUP)), ctypes.byref(_guid(setting)), ctypes.byref(value))
    if err == ERROR_FILE_NOT_FOUND:
        return None
    if err != ERROR_SUCCESS:
        raise SleepReadError(f"Windows did not give a power plan's sleep timers "
                             f"(PowerReadACValueIndex error {err})")
    return int(value.value)


def _active(powrprof) -> str | None:
    """The id of the plan Windows uses now (PowerGetActiveScheme), or None if it won't say:
    that only changes which plans go first past MAX_PLANS."""
    found = ctypes.POINTER(_Guid)()
    if powrprof.PowerGetActiveScheme(None, ctypes.byref(found)) != ERROR_SUCCESS or not found:
        return None
    try:
        return str(uuid.UUID(bytes_le=bytes(found.contents)))
    finally:
        # Windows allocated it for this call (LocalFree, kernel32); a stand-in brings its own
        free = getattr(powrprof, "LocalFree", None) or ctypes.windll.kernel32.LocalFree  # type: ignore[attr-defined]
        free(found)


def read(powrprof=None) -> list[Plan] | None:
    """Every power plan's timers now. None off Windows (the tests, a check in WSL), unless a
    stand-in for powrprof is given. Raises SleepReadError when Windows doesn't answer."""
    if powrprof is None:
        if sys.platform != "win32":
            return None
        powrprof = ctypes.windll.powrprof  # type: ignore[attr-defined]
    active = _active(powrprof)
    plans = Plans()
    plans.complete = False  # until Windows says there are no more
    for index in range(MAX_LISTED + 1):
        scheme = _Guid()
        size = ctypes.c_uint32(ctypes.sizeof(_Guid))
        err = powrprof.PowerEnumerate(None, None, None, ACCESS_SCHEME, index,
                                      ctypes.byref(scheme), ctypes.byref(size))
        if err == ERROR_NO_MORE_ITEMS:
            plans.complete = True
            break
        if index == MAX_LISTED:
            break  # one more than the limit is there: not read, and reported (problems)
        if err != ERROR_SUCCESS:
            raise SleepReadError(f"Windows did not list its power plans (PowerEnumerate error "
                                 f"{err})")
        guid = str(uuid.UUID(bytes_le=bytes(scheme)))
        name = _name(powrprof, scheme)
        timers = []
        for kind, setting in (("sleep", SLEEP_AFTER), ("hibernate", HIBERNATE_AFTER)):
            try:
                timers.append(_timer(powrprof, scheme, setting))
            except SleepReadError as e:
                # One timer Windows won't give never keeps the others back: it is left out
                # and reported (problems)
                timers.append(None)
                plans.unreadable.append((kind, f"{name}'s {kind} timer: {e}"))
        plans.append(Plan(name, *timers, guid=guid, active=guid == active))
    if not plans:
        raise SleepReadError("Windows listed no power plans")
    return plans
