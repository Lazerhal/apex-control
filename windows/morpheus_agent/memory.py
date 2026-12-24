"""Windows' memory use, straight from Windows (GlobalMemoryStatusEx), sent as host.mem.used_pct.

LibreHardwareMonitor's RAM readings stay off for good (ramMenuItem false in its config): its
memory reads collided with SignalRGB on the memory bus and froze the PC twice (master plan,
Stage 3, Hunter, Dec 23). Windows' own figure needs no driver and touches no hardware: it is the
same "In use" share Task Manager shows, physical memory only, without the page file.
"""
import ctypes
import sys


class MemoryReadError(Exception):
    pass


class _MemoryStatusEx(ctypes.Structure):
    _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]


def used_pct(total: int, available: int) -> float:
    """The share of physical memory in use, to one decimal, from GlobalMemoryStatusEx's bytes.
    Raises MemoryReadError for figures that can't be right (no memory, more free than there is),
    so a bad answer is reported, never sent."""
    if total <= 0 or available < 0 or available > total:
        raise MemoryReadError(f"Windows gave memory figures that can't be right "
                              f"(total {total}, available {available})")
    return round(100 * (total - available) / total, 1)


def read() -> float | None:
    """Windows' memory use now, in percent. None off Windows (the tests, a check in WSL)."""
    if sys.platform != "win32":
        return None
    status = _MemoryStatusEx()
    status.dwLength = ctypes.sizeof(_MemoryStatusEx)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):  # type: ignore[attr-defined]
        raise MemoryReadError("Windows did not give its memory use (GlobalMemoryStatusEx failed)")
    return used_pct(status.ullTotalPhys, status.ullAvailPhys)


def readings(value: float | None) -> list[tuple[str, float]]:
    return [] if value is None else [("host.mem.used_pct", value)]
