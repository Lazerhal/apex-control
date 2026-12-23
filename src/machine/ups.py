"""Reading the UPS (the APC Smart-UPS SMART1500RM2UN): on mains or on battery, its charge, its
runtime, and whether it says the battery is low. Only reads: what APEX does about it is
src/machine/power.py.

Three sources, picked with UPS_SOURCE:

    morpheus  The UPS on USB to Windows, which sees it as a battery. The Windows agent sends
              ups.on_battery, ups.charge_pct and ups.runtime_min with its readings every minute
              (windows/morpheus_agent/power.py); the newest within FRESH_FOR count.
    nut       A NUT upsd (Network UPS Tools, its usbhid-ups driver), on UPS_HOST:UPS_PORT
              (3493): LIST VAR <UPS_NAME>, read only, no login.
    apcupsd   apcupsd's network information server on UPS_HOST:UPS_PORT (3551): its "status"
              report, as `apcaccess` shows it.

None of them needs a key: they only say how the power is. A false "on battery" could still shut
the PC down, so UPS_HOST may only be this PC (checked at start and before every read).
"""
import asyncio
import logging
import struct
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from src.config import agent_host_is_local, get_settings

logger = logging.getLogger(__name__)

NUT_PORT, APCUPSD_PORT = 3493, 3551
TIMEOUT_SECONDS = 5
MAX_REPLY = 64 * 1024
# Morpheus sends a round every minute: a reading older than this is no longer the UPS's state
FRESH_FOR = timedelta(minutes=3)
MORPHEUS_SENSORS = ("ups.on_battery", "ups.charge_pct", "ups.runtime_min")


class UpsUnreadable(Exception):
    """The UPS could not be read now. The message is safe to log and to show."""


@dataclass(frozen=True)
class UpsReading:
    source: str
    # None: the source doesn't know (Windows' power source "unknown", or no status at all)
    on_battery: bool | None
    charge_pct: float | None = None
    runtime_min: float | None = None
    # The UPS itself says its battery is low (NUT's LB, apcupsd's LOWBATT)
    low_battery: bool = False
    read_at: datetime | None = None

    def summary(self) -> str:
        parts = ["on battery" if self.on_battery else "on mains power"
                 if self.on_battery is False else "power source unknown"]
        if self.charge_pct is not None:
            parts.append(f"{self.charge_pct:.0f}% charged")
        if self.runtime_min is not None:
            parts.append(f"about {self.runtime_min:.0f} minutes of runtime")
        if self.low_battery:
            parts.append("battery low")
        return ", ".join(parts)


def _number(text: str | None) -> float | None:
    """The number at the start of a value: "100.0 Percent", "45.0 Minutes", "1234"."""
    if not text:
        return None
    try:
        return float(text.split()[0])
    except (ValueError, IndexError):
        return None


# ── NUT ───────────────────────────────────────────────────────────

def parse_nut(lines: list[str], name: str) -> UpsReading:
    """A reading from upsd's answer to LIST VAR <name>: lines such as
    VAR ups ups.status "OB DISCHRG", VAR ups battery.charge "64", VAR ups battery.runtime "750"
    (seconds). Raises UpsUnreadable."""
    values: dict[str, str] = {}
    for line in lines:
        if line.startswith("ERR "):
            raise UpsUnreadable(f"NUT says {line[4:].strip()[:60]}")
        prefix = f"VAR {name} "
        if line.startswith(prefix):
            key, _, rest = line[len(prefix):].partition(" ")
            values[key] = rest.strip().strip('"')
    if "ups.status" not in values:
        raise UpsUnreadable(f"NUT gave no ups.status for {name}")
    status = values["ups.status"].split()
    # OL online, OB on battery, LB low battery. Neither OL nor OB (e.g. only "WAIT" while the
    # driver starts): the power source is unknown
    on_battery = True if "OB" in status else False if "OL" in status else None
    runtime = _number(values.get("battery.runtime"))
    return UpsReading(source="nut", on_battery=on_battery,
                      charge_pct=_number(values.get("battery.charge")),
                      runtime_min=round(runtime / 60, 1) if runtime is not None else None,
                      low_battery="LB" in status)


async def _nut_lines(host: str, port: int, name: str) -> list[str]:
    reader, writer = await asyncio.open_connection(host, port)
    try:
        writer.write(f"LIST VAR {name}\n".encode())
        await writer.drain()
        lines, size = [], 0
        while True:
            raw = await reader.readline()
            if not raw:
                raise UpsUnreadable("NUT closed the connection before the list ended")
            size += len(raw)
            if size > MAX_REPLY:
                raise UpsUnreadable("NUT's answer was too long")
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            lines.append(line)
            if line.startswith("ERR ") or line == f"END LIST VAR {name}":
                break
        writer.write(b"LOGOUT\n")
        await writer.drain()
        return lines
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass


# ── apcupsd ───────────────────────────────────────────────────────

def parse_apcupsd(report: list[str]) -> UpsReading:
    """A reading from apcupsd's status report: lines such as "STATUS   : ONBATT LOWBATT",
    "BCHARGE  : 64.0 Percent", "TIMELEFT : 12.5 Minutes". Raises UpsUnreadable."""
    values: dict[str, str] = {}
    for line in report:
        key, sep, value = line.partition(":")
        if sep:
            values[key.strip().upper()] = value.strip()
    if "STATUS" not in values:
        raise UpsUnreadable("apcupsd gave no STATUS")
    status = values["STATUS"].upper().split()
    if "COMMLOST" in status:
        raise UpsUnreadable("apcupsd has lost contact with the UPS (COMMLOST)")
    on_battery = True if "ONBATT" in status else False if "ONLINE" in status else None
    return UpsReading(source="apcupsd", on_battery=on_battery,
                      charge_pct=_number(values.get("BCHARGE")),
                      runtime_min=_number(values.get("TIMELEFT")),
                      low_battery="LOWBATT" in status)


async def _apcupsd_lines(host: str, port: int) -> list[str]:
    """apcupsd's NIS: a request and each line of the answer are a 2-byte length and the text; a
    length of 0 ends the answer."""
    reader, writer = await asyncio.open_connection(host, port)
    try:
        writer.write(struct.pack(">H", 6) + b"status")
        await writer.drain()
        lines, size = [], 0
        while True:
            (length,) = struct.unpack(">H", await reader.readexactly(2))
            if length == 0:
                return lines
            size += length
            if size > MAX_REPLY:
                raise UpsUnreadable("apcupsd's answer was too long")
            lines.append((await reader.readexactly(length)).decode("utf-8", "replace").rstrip("\n"))
    except asyncio.IncompleteReadError:
        raise UpsUnreadable("apcupsd closed the connection before its report ended") from None
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass


# ── The Windows agent's readings ──────────────────────────────────

async def read_morpheus(db, now: datetime | None = None) -> UpsReading:
    """The newest ups.* readings the Windows agent sent within FRESH_FOR. Raises UpsUnreadable
    when there are none (the agent stopped sending, or Windows sees no battery)."""
    from src.machine import store
    moment = now or datetime.now(timezone.utc)
    latest = {r.sensor: r for r in await store.latest(db, within=FRESH_FOR)
              if r.sensor in MORPHEUS_SENSORS and r.taken_at <= moment}
    await db.commit()
    if not latest:
        raise UpsUnreadable("no UPS readings from the Windows agent in the last "
                            f"{int(FRESH_FOR.total_seconds() // 60)} minutes")
    # One round's figures: only those from the newest round (one POST shares one time), so an
    # older on_battery never stands beside a newer charge: the agent leaves on_battery out while
    # Windows doesn't know, and that must read as unknown
    newest = max(r.taken_at for r in latest.values())
    current = {name: r.value for name, r in latest.items() if r.taken_at == newest}
    flag = current.get("ups.on_battery")
    return UpsReading(source="morpheus", on_battery=None if flag is None else flag >= 0.5,
                      charge_pct=current.get("ups.charge_pct"),
                      runtime_min=current.get("ups.runtime_min"), read_at=newest)


# ── Reading the configured source ─────────────────────────────────

def configured() -> bool:
    return get_settings().ups_source != "off"


async def read(db=None) -> UpsReading:
    """The UPS's state from UPS_SOURCE. Raises UpsUnreadable."""
    settings = get_settings()
    source = settings.ups_source
    if source == "off":
        raise UpsUnreadable("UPS_SOURCE is off")
    if source == "morpheus":
        if db is None:
            raise UpsUnreadable("the Windows agent's readings need the database")
        return await read_morpheus(db)
    if not agent_host_is_local(settings.ups_host):
        raise UpsUnreadable(f"UPS_HOST ({settings.ups_host}) is no longer this PC's loopback or "
                            "the Windows host on WSL's network, so APEX didn't read it")
    port = settings.ups_port or (NUT_PORT if source == "nut" else APCUPSD_PORT)
    try:
        async with asyncio.timeout(TIMEOUT_SECONDS):
            if source == "nut":
                reading = parse_nut(await _nut_lines(settings.ups_host, port, settings.ups_name),
                                    settings.ups_name)
            else:
                reading = parse_apcupsd(await _apcupsd_lines(settings.ups_host, port))
    except TimeoutError:
        raise UpsUnreadable(f"{source} did not answer on {settings.ups_host}:{port} within "
                            f"{TIMEOUT_SECONDS} seconds") from None
    except OSError as e:
        raise UpsUnreadable(f"{source} did not answer on {settings.ups_host}:{port} "
                            f"({type(e).__name__})") from None
    return UpsReading(**{**reading.__dict__, "read_at": datetime.now(timezone.utc)})
