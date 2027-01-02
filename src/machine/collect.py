"""What APEX reads itself, in WSL: the GPU through nvidia-smi, and the CPU, memory and disks of
the Linux side. Temperatures other than the GPU's, the fans, and Windows' own CPU and memory
figures come from the Windows side instead (windows.py).

    .venv/bin/python -m src.machine.collect     # print one round of readings; saves nothing

In WSL the CPU and memory figures are WSL's: the share of the CPU WSL uses, and the memory WSL
was given, not the whole PC's.
"""
import argparse
import asyncio
import hashlib
import logging
import os
import re
import shutil
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from src.forge_worker.runner import run_command
from src.machine.sensors import Reading, slug

logger = logging.getLogger(__name__)

NVIDIA_SMI_TIMEOUT = 15
# A disk that does not answer within this is skipped (a dead network or USB drive in WSL can
# hang in the kernel); it is not asked again until that look has ended
DISK_TIMEOUT = 5
# All disks together get at most this, so the job (50 seconds) still has time for the GPU and saving
DISK_BUDGET = 15
# A disk's part of the sensor name; a longer one is cut and made unique with a hash of its path
DISK_NAME_CHARS = 40
# Where WSL puts nvidia-smi. A systemd service's PATH does not include it
WSL_NVIDIA_SMI = "/usr/lib/wsl/lib/nvidia-smi"
# The name last: nvidia-smi does not quote it, and it may hold a comma
GPU_FIELDS = ("index", "utilization.gpu", "memory.used", "memory.total",
              "temperature.gpu", "fan.speed", "power.draw", "name")
PROC = Path("/proc")

# The sensors these collectors read. Nothing else may send them (windows.py): two sources for one
# sensor would mix in its history and its alerts
OWN_SENSORS = re.compile(
    r"^(gpu\d+\.(util_pct|vram_used_mb|vram_total_mb|vram_used_pct|temp_c|fan_pct|power_w)"
    r"|cpu\.(util_pct|load_1m)|mem\..+|swap\..+|disk\..+|watch\..+)$")


class CollectorError(Exception):
    """A collector that should work did not. The readings the others took are still saved."""


@dataclass(frozen=True)
class Gpu:
    """One GPU as nvidia-smi shows it. None: nvidia-smi has no figure for it (in WSL the fan
    speed often has none). The GPU broker can use the same reading: read_gpus()."""
    index: int
    name: str
    util_pct: float | None
    vram_used_mb: float | None
    vram_total_mb: float | None
    temp_c: float | None
    fan_pct: float | None
    power_w: float | None

    @property
    def vram_used_pct(self) -> float | None:
        if self.vram_used_mb is None or not self.vram_total_mb:
            return None
        return round(100 * self.vram_used_mb / self.vram_total_mb, 1)

    def readings(self) -> list[Reading]:
        values = {"util_pct": self.util_pct, "vram_used_mb": self.vram_used_mb,
                  "vram_total_mb": self.vram_total_mb, "vram_used_pct": self.vram_used_pct,
                  "temp_c": self.temp_c, "fan_pct": self.fan_pct, "power_w": self.power_w}
        return [Reading(f"gpu{self.index}.{name}", value, "nvidia")
                for name, value in values.items() if value is not None]


def nvidia_smi() -> str | None:
    """nvidia-smi's path, or None if this machine has none."""
    found = shutil.which("nvidia-smi")
    if found:
        return found
    return WSL_NVIDIA_SMI if os.access(WSL_NVIDIA_SMI, os.X_OK) else None


def _number(text: str) -> float | None:
    """A figure from nvidia-smi's CSV: "[N/A]", "[Not Supported]" and the like are none."""
    try:
        value = float(text.strip())
    except ValueError:
        return None
    return value


def parse_gpus(output: str) -> list[Gpu]:
    gpus = []
    for line in output.splitlines():
        parts = [part.strip() for part in line.split(",", len(GPU_FIELDS) - 1)]
        if len(parts) != len(GPU_FIELDS) or not parts[0].isdigit():
            continue
        numbers = [_number(part) for part in parts[1:-1]]
        gpus.append(Gpu(int(parts[0]), parts[-1], *numbers))
    return gpus


async def read_gpus() -> list[Gpu]:
    """Every GPU's readings now. [] on a machine without nvidia-smi; CollectorError if it is
    there and fails."""
    command = nvidia_smi()
    if command is None:
        return []
    result = await run_command(
        [command, f"--query-gpu={','.join(GPU_FIELDS)}", "--format=csv,noheader,nounits"],
        cwd="/", timeout=NVIDIA_SMI_TIMEOUT)
    if not result.ok:
        # Its output is not passed on: an error message is no reading
        raise CollectorError(f"nvidia-smi failed (exit code {result.code})")
    gpus = parse_gpus(result.out)
    if not gpus:
        raise CollectorError("nvidia-smi answered with no GPU")
    return gpus


# ── The Linux side ────────────────────────────────────────────────

@dataclass(frozen=True)
class CpuTimes:
    busy: int
    total: int


def parse_cpu_times(stat: str) -> CpuTimes | None:
    """The first line of /proc/stat: the time all CPUs spent, in clock ticks."""
    for line in stat.splitlines():
        if line.startswith("cpu "):
            ticks = [int(part) for part in line.split()[1:9]]
            idle = ticks[3] + ticks[4]  # idle and iowait
            return CpuTimes(busy=sum(ticks) - idle, total=sum(ticks))
    return None


def cpu_util(before: CpuTimes | None, now: CpuTimes | None) -> float | None:
    """The share of CPU time spent busy between two looks, so over the last minute when the job
    runs every minute."""
    if before is None or now is None or now.total <= before.total:
        return None
    return round(100 * (now.busy - before.busy) / (now.total - before.total), 1)


def parse_meminfo(text: str) -> dict[str, float]:
    """MB of memory and swap in total and in use. In use leaves out what the kernel can give back
    at once (MemAvailable), as free does."""
    kb = {}
    for line in text.splitlines():
        name, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            kb[name] = int(parts[0])
    readings = {}
    if kb.get("MemTotal") and "MemAvailable" in kb:
        used = kb["MemTotal"] - kb["MemAvailable"]
        readings.update({"mem.total_mb": kb["MemTotal"] / 1024, "mem.used_mb": used / 1024,
                         "mem.used_pct": 100 * used / kb["MemTotal"]})
    if kb.get("SwapTotal") and "SwapFree" in kb:
        readings["swap.used_pct"] = 100 * (kb["SwapTotal"] - kb["SwapFree"]) / kb["SwapTotal"]
    return {name: round(value, 1) for name, value in readings.items()}


class LinuxCollector:
    """CPU and memory. Keeps the CPU times from its last look: the first look has no CPU
    figure yet."""

    def __init__(self, proc: Path = PROC):
        self.proc = proc
        self.cpu_before: CpuTimes | None = None

    def read(self) -> list[Reading]:
        values: dict[str, float] = {}
        now = parse_cpu_times((self.proc / "stat").read_text())
        if (util := cpu_util(self.cpu_before, now)) is not None:
            values["cpu.util_pct"] = util
        self.cpu_before = now
        load = (self.proc / "loadavg").read_text().split()
        values["cpu.load_1m"] = float(load[0])
        values.update(parse_meminfo((self.proc / "meminfo").read_text()))
        return [Reading(sensor, value, "linux") for sensor, value in values.items()]


_linux = LinuxCollector()
# Disk looks that have not ended yet, by path
_disk_looks: dict[str, asyncio.Future] = {}


def disk_name(path: str) -> str:
    """The disk's part of its sensor names: "/" is root, "/mnt/f" is mnt_f. Kept short, so a long
    path still fits the sensor column."""
    name = slug(path)
    digest = hashlib.sha256(os.fsencode(path)).hexdigest()[:8]  # any path, UTF-8 or not
    if name == "root" and path.strip("/"):  # "//" is the root too (normpath keeps it)
        # /root, not the root of the disk. The hash keeps it apart from a real /root_dir
        return f"root_{digest}"
    if len(name) > DISK_NAME_CHARS:
        name = f"{name[:DISK_NAME_CHARS - 9].rstrip('_')}_{digest}"
    return name


def disk_readings(path: str, usage) -> list[Reading]:
    name = f"disk.{disk_name(path)}"
    used = round(100 * usage.used / usage.total, 1) if usage.total else 0.0
    return [Reading(f"{name}.used_pct", used, "linux"),
            Reading(f"{name}.free_gb", round(usage.free / 1024 ** 3, 1), "linux")]


async def read_disks(disks: list[str], timeout: float = DISK_TIMEOUT,
                     budget: float = DISK_BUDGET) -> tuple[list[Reading], list[str]]:
    """Free space on each disk. One that is not there now (an unplugged drive) is left out; one
    that does not answer in time is a problem, and is not asked again until its look ends, so
    stuck looks don't pile up a thread a minute. All of them together take at most budget
    seconds: what was read by then is kept."""
    readings, problems = [], []
    named: dict[str, str] = {}
    loop = asyncio.get_running_loop()
    deadline = loop.time() + budget
    for path in disks:
        # Two paths that make the same sensor name would mix in one series
        name = disk_name(path)
        if named.setdefault(name, path) != path:
            problems.append(f"the disks {named[name]} and {path} both make disk.{name}: "
                            f"{path} is left out")
            continue
        look = _disk_looks.get(path)
        if look is not None and not look.done():
            problems.append(f"the disk {path} has still not answered")
            continue
        wait = min(timeout, deadline - loop.time())
        if wait <= 0:
            problems.append(f"no time was left to read the disk {path}")
            continue
        look = asyncio.ensure_future(asyncio.to_thread(shutil.disk_usage, path))
        try:
            usage = await asyncio.wait_for(asyncio.shield(look), wait)
        except TimeoutError:
            _disk_looks[path] = look
            # Its result or error is of no use any more, once it comes
            look.add_done_callback(lambda done: done.cancelled() or done.exception())
            problems.append(f"the disk {path} did not answer within {wait:.3g} seconds")
            continue
        except FileNotFoundError:
            continue  # not there now (an unplugged drive): left out
        except OSError as e:
            problems.append(f"the disk {path} could not be read ({type(e).__name__})")
            continue
        finally:
            if look.done():
                _disk_looks.pop(path, None)
        readings += disk_readings(path, usage)
    return readings, problems


async def collect(disks: list[str]) -> tuple[list[Reading], list[str]]:
    """One round of readings, and what went wrong. A collector that fails leaves out only its
    own readings."""
    readings, problems = [], []
    try:
        readings += await asyncio.to_thread(_linux.read)
    except (OSError, ValueError, IndexError) as e:
        problems.append(f"the Linux readings failed ({type(e).__name__})")
    found, trouble = await read_disks(disks)
    readings += found
    problems += trouble
    try:
        for gpu in await read_gpus():
            readings += gpu.readings()
    except CollectorError as e:
        problems.append(str(e))
    return readings, problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m src.machine.collect",
                                     description="Print one round of machine readings.")
    parser.add_argument("--disk", action="append", default=None,
                        help="a disk to read (default: MACHINE_DISKS)")
    args = parser.parse_args(argv)
    from src.machine.sensors import unit_of
    disks = args.disk
    if disks is None:
        from src.config import get_settings
        disks = get_settings().machine_disk_list
    # A first look for the CPU figure to compare with
    _linux.read()
    time.sleep(1)
    # Not asyncio.run: its end waits for every thread, so a disk that hangs would hold the
    # command for minutes
    loop = asyncio.new_event_loop()
    try:
        readings, problems = loop.run_until_complete(collect(disks))
    finally:
        loop.close()
    for reading in sorted(readings, key=lambda r: r.sensor):
        print(f"{reading.sensor:28} {reading.value:>10g} {unit_of(reading.sensor):4} {reading.source}")
    for problem in problems:
        print(f"Problem: {problem}")
    return 1 if problems else 0


if __name__ == "__main__":
    code = main()
    if any(not look.done() for look in _disk_looks.values()):
        # A disk still hangs in the kernel: Python would wait for its thread before exiting
        sys.stdout.flush()
        os._exit(code)
    raise SystemExit(code)
