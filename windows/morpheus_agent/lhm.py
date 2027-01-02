"""Readings from LibreHardwareMonitor's web server (its data.json), named the way APEX names them
(src/machine/windows.py in apex-control):

    cpu.temp_c  cpu.power_w  host.cpu.util_pct  board.temp_c
    gpu0.hotspot_c  gpu0.fan.rpm  fan.<label>.rpm  drive.<letter or name>.temp_c

Windows' memory use (host.mem.used_pct) is not read here: it comes from Windows itself
(memory.py). LibreHardwareMonitor's RAM readings stay off (ramMenuItem false), and any memory
sensor it still shows is left out.

data.json is a tree: the PC, then each piece of hardware (CPU, motherboard and its fan chip, GPU,
memory, drives), then groups (Temperatures, Fans, Load, Powers), then the sensors, whose Value is
text such as "61.5 °C" or "61,5 °C". Newer versions also give each sensor a SensorId such as
/amdcpu/0/temperature/2, which says what hardware it belongs to; older ones only say it through
the icon (ImageURL), so both are read.

Only what APEX looks for is sent, plus every fan. Readings APEX takes itself in WSL (the GPU's
core temperature, load and memory, through nvidia-smi) are left out.
"""
import json
import re
import urllib.request
from collections import Counter

# Hardware kinds, from the first part of a SensorId (/amdcpu/0/...) or from the icon's name
ID_KINDS = {
    "amdcpu": "cpu", "intelcpu": "cpu", "cpu": "cpu",
    "gpu-nvidia": "gpu", "gpu-amd": "gpu", "gpu-intel": "gpu", "nvidiagpu": "gpu", "atigpu": "gpu",
    "lpc": "board", "mainboard": "board", "motherboard": "board", "ec": "board",
    "ram": "memory", "memory": "memory", "vram": "other",
    "nvme": "drive", "hdd": "drive", "ssd": "drive", "storage": "drive", "ata": "drive",
}
ICON_KINDS = {
    "cpu": "cpu", "nvidia": "gpu", "ati": "gpu", "amd": "gpu", "intel": "gpu", "gpu": "gpu",
    "mainboard": "board", "chip": "board", "ram": "memory", "hdd": "drive", "nvme": "drive",
}
GROUP_TYPES = {
    "temperatures": "temperature", "fans": "fan", "load": "load", "powers": "power",
}
UNIT_TYPES = {"°c": "temperature", "°f": "temperature", "rpm": "fan", "w": "power", "%": "load"}

CPU_TEMPS = ("cpu package", "package", "core (tctl/tdie)", "tctl/tdie", "core (tctl)", "tdie",
             "tctl")
CPU_POWER = ("cpu package", "package")
BOARD_TEMPS = ("motherboard", "system", "mainboard")
HOTSPOT = ("gpu hot spot", "hot spot", "gpu hotspot", "hotspot")
DRIVE_TEMPS = ("temperature", "composite temperature", "temperature 1", "composite")
# The maker part of an NVIDIA GPU's id, or its icon's name in older versions
NVIDIA = ("gpu-nvidia", "nvidiagpu", "nvidia")

_NUMBER = re.compile(r"^\s*(-?\d+(?:[.,]\d+)?)\s*(.*?)\s*$")
# In brackets, with a digit in it: 8 or more of a hex number, or 12 or more of any kind. "(Waterpump)" isn't one
_SERIAL = re.compile(r"\s*\((?=[A-Za-z]*\d)(?:[0-9A-Fa-f]{8,}|[0-9A-Za-z]{12,})\)")
MAX_BYTES = 4 * 1024 * 1024


class LhmError(Exception):
    pass


def slug(text: str) -> str:
    """The same as slug() in src/machine/sensors.py: "CPU Fan #1" is cpu_fan_1."""
    part = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")
    return part[:60]


def fetch(url: str, timeout: float = 5) -> dict:
    """data.json from LibreHardwareMonitor's web server (Options > Remote Web Server)."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as res:  # noqa: S310 (a local URL)
            body = res.read(MAX_BYTES + 1)
    except OSError as e:
        raise LhmError(f"LibreHardwareMonitor did not answer at {url} ({type(e).__name__}): is "
                       "it running, with its web server on?") from None
    if len(body) > MAX_BYTES:
        raise LhmError("LibreHardwareMonitor's answer is too large")
    try:
        return json.loads(body.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise LhmError("LibreHardwareMonitor's answer is not JSON") from None


def value_of(text) -> tuple[float, str] | None:
    """61.5 and "°c" from "61.5 °C" (or "61,5 °C"). None for no value."""
    if not isinstance(text, str):
        return None
    found = _NUMBER.match(text)
    if not found:
        return None
    number, unit = float(found.group(1).replace(",", ".")), found.group(2).lower()
    if unit == "°f":
        number, unit = round((number - 32) * 5 / 9, 1), "°c"
    return number, unit


def _kind_of(node: dict) -> str | None:
    hardware_id = node.get("HardwareId") or ""
    if isinstance(hardware_id, str) and hardware_id.startswith("/"):
        return ID_KINDS.get(hardware_id.split("/")[1].lower(), "other")
    icon = node.get("ImageURL") or ""
    if isinstance(icon, str) and icon:
        name = icon.rsplit("/", 1)[-1].split(".")[0].lower()
        return ICON_KINDS.get(name)
    return None


def sensors(tree: dict) -> list[dict]:
    return scan(tree)[0]


def scan(tree: dict) -> tuple[list[dict], list[dict]]:
    """Every sensor in the tree, each with its hardware (kind, name, a key that tells two
    pieces of hardware with the same name apart, its maker's part of the id, e.g. gpu-nvidia,
    and the hardware node it sits under), its type, its own name and its value. And every
    piece of hardware, with or without a readable sensor."""
    found = []
    hardware = []
    seen = [0]

    def walk(node, hw, group):
        if not isinstance(node, dict):
            return
        children = node.get("Children") or []
        sensor_id = node.get("SensorId")
        text = str(node.get("Text") or "")
        parsed = value_of(node.get("Value"))
        if not children and parsed is not None and (sensor_id or group):
            kind, key, maker = hw["kind"], hw["key"], hw["maker"]
            if isinstance(sensor_id, str) and sensor_id.startswith("/") and sensor_id.count("/") >= 3:
                # /nvme/0/temperature/0 belongs to the hardware /nvme/0
                maker = sensor_id.split("/")[1].lower()
                kind, key = ID_KINDS.get(maker, "other"), sensor_id.rsplit("/", 2)[0]
            sort = str(node.get("Type") or "").lower() or GROUP_TYPES.get(group) \
                or UNIT_TYPES.get(parsed[1])
            found.append({"id": sensor_id if isinstance(sensor_id, str) else None,
                          "hardware": hw["name"], "key": key, "maker": maker, "kind": kind,
                          "node": hw["key"], "type": sort, "name": text, "value": parsed[0],
                          "unit": parsed[1]})
            return
        node_kind = _kind_of(node)
        # A fan chip under the motherboard is still the board
        if node_kind is not None and text.lower() not in GROUP_TYPES \
                and not (hw["kind"] == "board" and node_kind in ("board", "other")):
            seen[0] += 1
            hardware_id = node.get("HardwareId")
            if isinstance(hardware_id, str) and hardware_id.startswith("/"):
                key, maker = hardware_id, hardware_id.split("/")[1].lower()
            else:
                icon = str(node.get("ImageURL") or "").rsplit("/", 1)[-1].split(".")[0].lower()
                key, maker = f"#{seen[0]}", icon
            hw = {"name": text, "kind": node_kind, "key": key, "maker": maker}
            hardware.append(hw)
        next_group = text.lower() if text.lower() in GROUP_TYPES else group
        for child in children:
            walk(child, hw, next_group)

    walk(tree, {"name": None, "kind": None, "key": None, "maker": None}, None)
    return found, hardware


def _pick(items: list[dict], names: tuple[str, ...]) -> dict | None:
    by_name = {item["name"].lower(): item for item in reversed(items)}
    for name in names:
        if name in by_name:
            return by_name[name]
    return None


def _named_fans(all_sensors: list[dict], ignore: set[str]) -> list[tuple[str, dict]]:
    """Every fan but the GPU's, with APEX's name for it: its label, and two with the same label get
    _2, _3."""
    out: dict[str, dict] = {}
    for fan in all_sensors:
        if fan["type"] != "fan" or fan["unit"] != "rpm" or fan["kind"] == "gpu" \
                or fan["name"].lower() in ignore:
            continue
        base = slug(fan["name"]) or "fan"
        name, n = f"fan.{base}.rpm", 1
        while name in out:
            n += 1
            name = f"fan.{base}_{n}.rpm"
        out[name] = fan
    return list(out.items())


def plain_name(name: str) -> str:
    """A fan's name without its device's serial number, which Fan Control's Corsair plugin puts in it
    ("Hub (0A1B2C3D4E5F) 1") and which has no place in APEX."""
    return " ".join(_SERIAL.sub(" ", name).split())


def plain_id(sensor_id: str) -> str:
    """A fan chip's sensor id without the chip's number, which LibreHardwareMonitor's newer versions
    have and Fan Control's files don't: /lpc/nct6799d/0/fan/1 is /lpc/nct6799d/fan/1."""
    return re.sub(r"^(/lpc/[^/]+)/\d+(/[a-z]+/\d+)$", r"\1\2", sensor_id.lower())


def fan_ids(tree: dict, ignore_fans: tuple[str, ...] = ()) -> dict[str, str]:
    """APEX's name for each of those fans, by its plain_id, which is also how Fan Control names a
    fan's speed sensor. Left out: one that two chips share, since it doesn't say which fan is meant.
    Older versions of LibreHardwareMonitor give no ids."""
    sensors, ignore = scan(tree)[0], {f.lower() for f in ignore_fans}
    times = Counter(plain_id(s["id"]) for s in sensors if s["type"] == "fan" and s["id"])
    return {ident: name for name, fan in _named_fans(sensors, ignore)
            if fan["id"] and times[ident := plain_id(fan["id"])] == 1}


def _cpu_temp(all_sensors: list[dict]) -> tuple[dict | None, bool]:
    """The CPU's temperature as APEX takes it, and whether that is always this one sensor: without
    one for the whole CPU it is the hottest core, whichever that is."""
    cpu = next((s["key"] for s in all_sensors if s["kind"] == "cpu"), None)
    temps = [s for s in all_sensors if s["kind"] == "cpu" and s["type"] == "temperature" and s["key"] == cpu]
    if temp := _pick(temps, CPU_TEMPS):
        return temp, True
    cores = [t for t in temps if t["name"].lower().startswith(("core", "ccd"))]
    return (max(cores, key=lambda t: t["value"]) if cores else None), False


def cpu_temp_id(tree: dict) -> str | None:
    """The id of the sensor cpu.temp_c comes from, which Fan Control's files name the same way. A
    CPU has several, and a curve on another one doesn't follow what APEX sees."""
    temp, always = _cpu_temp(scan(tree)[0])
    return temp["id"].lower() if temp is not None and always and temp["id"] else None


def readings(tree: dict, drive_letters: dict[str, str] | None = None,
             ignore_fans: tuple[str, ...] = ()) -> list[tuple[str, float]]:
    """The readings to send, as (sensor, value), in a steady order."""
    drive_letters = {k.lower(): slug(v) for k, v in (drive_letters or {}).items()}
    ignore = {f.lower() for f in ignore_fans}
    all_sensors, all_hardware = scan(tree)
    out: dict[str, float] = {}

    def of(kind, sort, key=None):
        return [s for s in all_sensors if s["kind"] == kind and s["type"] == sort
                and (key is None or s["key"] == key)]

    def first_hardware(kind):
        return next((s["key"] for s in all_sensors if s["kind"] == kind), None)

    cpu = first_hardware("cpu")
    if cpu is not None:
        temp, _ = _cpu_temp(all_sensors)
        if temp is not None:
            out["cpu.temp_c"] = temp["value"]
        if power := _pick(of("cpu", "power", cpu), CPU_POWER):
            out["cpu.power_w"] = power["value"]
        if load := _pick(of("cpu", "load", cpu), ("cpu total", "total")):
            out["host.cpu.util_pct"] = load["value"]
    if board := _pick(of("board", "temperature"), BOARD_TEMPS):
        out["board.temp_c"] = board["value"]
    # gpu0 is the NVIDIA GPU that nvidia-smi in WSL calls 0: never an integrated one. With more
    # than one NVIDIA GPU, which of them is 0 can't be told from here, so none is sent as gpu0
    # Counted by hardware node, read or not: a card with no readable sensor still counts
    nvidia = [h["key"] for h in all_hardware if h["kind"] == "gpu" and h["maker"] in NVIDIA]
    if len(nvidia) == 1:
        gpu_sensors = [s for s in all_sensors if s["node"] == nvidia[0] and s["kind"] == "gpu"]
        temps = [s for s in gpu_sensors if s["type"] == "temperature"]
        if hotspot := _pick(temps, HOTSPOT):
            out["gpu0.hotspot_c"] = hotspot["value"]
        fans = [f for f in gpu_sensors if f["type"] == "fan" and f["unit"] == "rpm"]
        if fans:
            out["gpu0.fan.rpm"] = fans[0]["value"]
    for name, fan in _named_fans(all_sensors, ignore):
        out[name] = fan["value"]
    # Each drive by its own id, so two of the same model stay two (the second gets _2). Its
    # letter comes from drive_letters, by its id (e.g. /nvme/1) or its name
    drives: dict[str, str] = {}
    for drive in all_sensors:
        if drive["kind"] == "drive" and drive["key"] not in drives:
            drives[drive["key"]] = str(drive["hardware"])
    for key, hardware in drives.items():
        temps = of("drive", "temperature", key)
        temp = _pick(temps, DRIVE_TEMPS) or next(iter(temps), None)
        part = drive_letters.get(key.lower()) or drive_letters.get(hardware.lower()) \
            or slug(hardware)
        if temp is None or not part:
            continue
        name, n = f"drive.{part}.temp_c", 1
        while name in out:
            n += 1
            name = f"drive.{part}_{n}.temp_c"
        out[name] = temp["value"]
    return list(out.items())
