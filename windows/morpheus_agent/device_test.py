"""The OpenRGB device test (master plan, Stage 3): does OpenRGB drive every RGB device in the PC,
the Corsair iCUE Link ones included? If it does, SignalRGB and iCUE can be retired (Hunter
approved the switch on Dec 18, once this passes). The result is Hunter's: this only asks.

Run it at the PC, in a normal PowerShell, with OpenRGB open and its SDK server on, and SignalRGB
and iCUE closed (they hold the devices too, so OpenRGB may miss one or fight over it):

    cd "C:\\Program Files\\APEX\\Morpheus"
    py -3.12 -m morpheus_agent.device_test --restore "normal"

It lists every device OpenRGB found, lights each one (each zone of it, one at a time) in one
colour and asks whether that part of the PC lit up, asks about devices OpenRGB didn't find, and
asks the two iCUE questions OpenRGB can't answer: whether Fan Control drives the iCUE Link fans
and pump, and whether the cooler's LCD needs iCUE. It ends with PASS or FAIL and the reasons,
and writes everything to a JSON file. Exit status: 0 PASS, 1 FAIL, 2 the test couldn't run (or
its result couldn't be written; answers given before it stopped are still written), 3 PASS, but
--restore couldn't put the lights back. It
talks only to OpenRGB on this PC (127.0.0.1); nothing is
sent anywhere else, and it changes nothing but the lights for the length of the test.
"""
import argparse
import json
import socket
import struct
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

from .actions import (CLIENT_PROTOCOL, MAGIC, MAX_REPLY, REQUEST_PROTOCOL_VERSION,
                      SET_CLIENT_NAME, Failed, load_openrgb_profile)

REQUEST_CONTROLLER_COUNT = 0
REQUEST_CONTROLLER_DATA = 1
UPDATE_LEDS = 1050
SET_CUSTOM_MODE = 1100
DEVICE_TYPES = ["motherboard", "RAM", "GPU", "cooler", "LED strip", "keyboard", "mouse",
                "mousemat", "headset", "headset stand", "gamepad", "light", "speaker", "virtual",
                "storage", "case", "microphone", "accessory", "keypad", "laptop", "monitor"]
COLOURS = {"blue": (0, 64, 255), "red": (255, 0, 0), "green": (0, 255, 0),
           "white": (255, 255, 255)}


@dataclass
class Zone:
    name: str
    leds: int
    start: int  # the zone's first LED in the device's LED list


@dataclass
class Device:
    index: int
    name: str
    vendor: str
    kind: str
    location: str
    leds: int
    zones: list[Zone] = field(default_factory=list)

    @property
    def is_icue_link(self) -> bool:
        words = f"{self.name} {self.vendor}".lower()
        return "corsair" in words and "link" in words


class Reader:
    """Reads OpenRGB's little-endian fields in order."""

    def __init__(self, data: bytes):
        self.data, self.at = data, 0

    def take(self, fmt: str):
        try:
            (value,) = struct.unpack_from(fmt, self.data, self.at)
        except struct.error:
            raise Failed("OpenRGB's device description was cut short") from None
        self.at += struct.calcsize(fmt)
        return value

    def skip(self, size: int) -> None:
        if self.at + size > len(self.data):
            raise Failed("OpenRGB's device description was cut short")
        self.at += size

    def text(self) -> str:
        size = self.take("<H")
        start = self.at
        self.skip(size)
        return self.data[start:self.at].rstrip(b"\x00").decode("utf-8", "replace")


def parse_device(index: int, data: bytes, version: int) -> Device:
    """A device from OpenRGB's answer to REQUEST_CONTROLLER_DATA, as its SDK documentation
    lays it out (Documentation/OpenRGBSDK.md), for protocols 0 to 3: what the test asks for."""
    r = Reader(data)
    r.take("<I")  # data_size
    kind = r.take("<i")
    name = r.text()
    vendor = r.text() if version >= 1 else ""
    r.text()  # description
    r.text()  # version
    r.text()  # serial
    location = r.text()
    modes = r.take("<H")
    r.take("<i")  # active mode
    for _ in range(modes):
        r.text()
        r.skip(4 * (4 if version < 3 else 6))  # value, flags, speed min/max (+ brightness)
        r.skip(4 * (5 if version < 3 else 6))  # colours min/max, speed (+ brightness), dir, mode
        r.skip(4 * r.take("<H"))  # the mode's colours
    zones, start = [], 0
    for _ in range(r.take("<H")):
        zone_name = r.text()
        r.skip(4 * 3)  # type, LEDs min and max
        count = r.take("<I")
        r.skip(r.take("<H"))  # the matrix: height, width and the map, in bytes
        zones.append(Zone(zone_name, count, start))
        start += count
    leds = r.take("<H")
    return Device(index, name, vendor,
                  DEVICE_TYPES[kind] if 0 <= kind < len(DEVICE_TYPES) else "other",
                  location, leds, zones)


class OpenRgb:
    """One connection to OpenRGB's SDK server."""

    def __init__(self, host: str = "127.0.0.1", port: int = 6742, timeout: float = 10):
        try:
            self.sock = socket.create_connection((host, port), timeout=timeout)
            self.lit = False  # whether any colours were set: the lights then need putting back
        except OSError as e:
            raise Failed(f"OpenRGB's SDK server did not answer on port {port} "
                         f"({type(e).__name__}): open OpenRGB and turn on Settings > SDK Server"
                         ) from None
        self.send(SET_CLIENT_NAME, b"APEX device test\x00")
        self.send(REQUEST_PROTOCOL_VERSION, struct.pack("<I", CLIENT_PROTOCOL))
        (server,) = struct.unpack("<I", self.reply(REQUEST_PROTOCOL_VERSION)[:4])
        self.version = min(server, CLIENT_PROTOCOL)

    def close(self) -> None:
        self.sock.close()

    def send(self, kind: int, data: bytes = b"", device: int = 0) -> None:
        self.sock.sendall(MAGIC + struct.pack("<III", device, kind, len(data)) + data)

    def _read(self, size: int) -> bytes:
        data = b""
        while len(data) < size:
            part = self.sock.recv(size - len(data))
            if not part:
                raise Failed("OpenRGB closed the connection")
            data += part
        return data

    def reply(self, kind: int) -> bytes:
        head = self._read(16)
        magic, (_, got, size) = head[:4], struct.unpack("<III", head[4:])
        if magic != MAGIC or got != kind or size > MAX_REPLY:
            raise Failed("OpenRGB's answer was not understood")
        return self._read(size)

    def devices(self) -> list[Device]:
        self.send(REQUEST_CONTROLLER_COUNT)
        (count,) = struct.unpack("<I", self.reply(REQUEST_CONTROLLER_COUNT)[:4])
        found = []
        for index in range(count):
            body = struct.pack("<I", self.version) if self.version >= 1 else b""
            self.send(REQUEST_CONTROLLER_DATA, body, device=index)
            found.append(parse_device(index, self.reply(REQUEST_CONTROLLER_DATA), self.version))
        return found

    def light(self, device: Device, zone: Zone | None, colour: tuple[int, int, int]) -> None:
        """The zone (or the whole device) in one colour, the rest of the device off."""
        colours = []
        for led in range(device.leds):
            inside = zone is None or zone.start <= led < zone.start + zone.leds
            colours.append(struct.pack("<BBBB", *(colour if inside else (0, 0, 0)), 0))
        self.lit = True
        self.send(SET_CUSTOM_MODE, device=device.index)
        payload = struct.pack("<H", len(colours)) + b"".join(colours)
        self.send(UPDATE_LEDS, struct.pack("<I", 4 + len(payload)) + payload, device=device.index)
        # OpenRGB answers nothing to these, but handles one client's requests in order: its
        # answer to the next request means the colours have been set before the question
        self.send(REQUEST_PROTOCOL_VERSION, struct.pack("<I", CLIENT_PROTOCOL))
        self.reply(REQUEST_PROTOCOL_VERSION)


def parts(device: Device) -> list[Zone | None]:
    """What gets lit one at a time: each zone that has LEDs, or the whole device when it has one
    zone or none."""
    lit = [z for z in device.zones if z.leds > 0]
    return lit if len(lit) > 1 else [None]


def run(client, ask: Callable[[str], str], say: Callable[[str], None],
        colour: str = "blue", checks: list | None = None) -> dict:
    """The test itself. ask() puts a question and returns the answer; say() prints. checks: a
    list the answers go into as they come, so a run cut short still has them."""
    rgb = COLOURS[colour]
    devices = client.devices()
    say(f"OpenRGB found {len(devices)} device(s):")
    for d in devices:
        zones = ", ".join(f"{z.name} ({z.leds})" for z in d.zones) or "no zones"
        say(f"  {d.index + 1}. {d.name} [{d.kind}{', ' + d.vendor if d.vendor else ''}]: "
            f"{d.leds} LEDs; {zones}")
    checks = [] if checks is None else checks
    for d in devices:
        if d.leds == 0:
            checks.append({"device": d.name, "zone": None, "lit": None,
                           "note": "no LEDs: size its zones in OpenRGB first"})
            say(f"\n{d.name} has no LEDs set up in OpenRGB (a resizable zone left at 0?): skipped.")
            continue
        for zone in parts(d):
            where = f"{d.name}" + (f", zone \"{zone.name}\"" if zone else "")
            client.light(d, zone, rgb)
            answer = yes_no(ask, f"\nDid {where} light up {colour}, and nothing else on it? "
                                 "[y/n, s to skip] ", allow_skip=True)
            checks.append({"device": d.name, "zone": zone.name if zone else None,
                           "lit": answer, "note": ""})
    missing = []
    say("\nNow the devices OpenRGB didn't list, if any (the iCUE Link hub, its fans, the pump "
        "head, the RAM, the case lights, a strip...).")
    while name := ask("Name one RGB device it missed, or press Enter if none: ").strip():
        missing.append(name[:100])
    link = [d.name for d in devices if d.is_icue_link]
    if link:
        # OpenRGB found them, so they are there: the Fan Control question is always asked
        has_link = True
        say(f"\nOpenRGB lists Corsair iCUE Link: {', '.join(link)}.")
    else:
        has_link = yes_no(ask, "\nDoes the PC have Corsair iCUE Link devices (fans, pump, hub)? "
                               "[y/n] ")
    fan_control_link = None
    if has_link:
        fan_control_link = yes_no(ask, "In Fan Control, with iCUE closed, can you see and set the "
                                       "iCUE Link fans and the pump (its Corsair Link plugin)? "
                                       "[y/n] ")
    lcd = yes_no(ask, "\nDoes the cooler have an LCD screen you want to keep using? [y/n] ")
    reasons = []
    for c in checks:
        if c["lit"] is False:
            reasons.append(f"{c['device']}{' / ' + c['zone'] if c['zone'] else ''} didn't light "
                           "up right")
        elif c["lit"] is None:
            reasons.append(f"{c['device']}{' / ' + c['zone'] if c['zone'] else ''} wasn't checked"
                           + (f" ({c['note']})" if c["note"] else ""))
    reasons += [f"OpenRGB doesn't list {m}" for m in missing]
    if has_link and not link:
        reasons.append("OpenRGB lists no Corsair iCUE Link device")
    if has_link and fan_control_link is False:
        reasons.append("Fan Control can't drive the iCUE Link fans and pump, so iCUE is still "
                       "needed for them")
    if not devices:
        reasons.append("OpenRGB found no devices")
    notes = []
    if lcd:
        notes.append("OpenRGB doesn't drive the cooler's LCD: with iCUE gone it shows its own "
                     "default. Whether that's fine is Hunter's call.")
    return {"passed": not reasons, "reasons": reasons, "notes": notes,
            "protocol": client.version, "colour": colour,
            "devices": [asdict(d) | {"icue_link": d.is_icue_link} for d in devices],
            "checks": checks, "missing": missing, "has_icue_link": has_link,
            "fan_control_drives_icue_link": fan_control_link, "cooler_lcd_in_use": lcd}


def yes_no(ask: Callable[[str], str], question: str, allow_skip: bool = False) -> bool | None:
    while True:
        answer = ask(question).strip().lower()
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False
        if allow_skip and answer in ("s", "skip"):
            return None


def save_partial(out: Path, checks: list, why: str) -> bool:
    """The answers given before the test stopped, with no PASS or FAIL: only what was seen.
    Returns whether a file was written."""
    if not checks:
        return False
    try:
        out.write_text(json.dumps({"passed": None, "incomplete": True, "error": why,
                                   "checks": checks}, indent=2), encoding="utf-8")
    except OSError:
        return False
    print(f"The answers so far are in {out.resolve()}")
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="py -3.12 -m morpheus_agent.device_test",
        description="Checks that OpenRGB drives every RGB device in the PC.")
    parser.add_argument("--port", type=int, default=6742, help="OpenRGB's SDK server port")
    parser.add_argument("--colour", choices=sorted(COLOURS), default="blue")
    parser.add_argument("--restore", metavar="PROFILE",
                        help="an OpenRGB profile to load at the end, to put the lights back")
    parser.add_argument("--out", type=Path, help="where the result goes (default: "
                        "openrgb-device-test-<date>.json in your user folder)")
    args = parser.parse_args(argv)
    # Not the current folder: the documented one is under Program Files, which a normal
    # PowerShell can't write to
    # To the second, so two runs in a minute keep both results
    out = args.out or Path.home() / f"openrgb-device-test-{datetime.now():%Y-%m-%d-%H%M%S}.json"
    print("Close SignalRGB and iCUE first (from the tray icons): they hold the devices too.\n"
          "OpenRGB must be open, with Settings > SDK Server started.\n")
    client = None
    checks: list = []
    not_restored = False  # a --restore that failed: the lights stay on the test colour
    try:
        client = OpenRgb(port=args.port)
        result = run(client, input, print, args.colour, checks)
    except (Failed, OSError, struct.error) as e:
        # A dropped connection or an answer cut short is the test not running, not a FAIL
        why = str(e) if isinstance(e, Failed) else f"OpenRGB stopped answering ({type(e).__name__})"
        print(f"\nThe test couldn't run: {why}")
        save_partial(out, checks, why)
        return 2
    except (KeyboardInterrupt, EOFError):
        print("\nStopped.")
        if not save_partial(out, checks, "stopped by hand"):
            print("Nothing was written.")
        return 130
    finally:
        if client is not None:
            client.close()
        if client is None or not client.lit:
            pass  # no colour was set: nothing to put back
        elif args.restore:
            try:
                load_openrgb_profile("127.0.0.1", args.port, args.restore)
                print(f"Loaded the profile {args.restore!r} again.")
            except Failed as e:
                not_restored = True
                print(f"Couldn't load {args.restore!r} again ({e}): load it in OpenRGB.")
        else:
            print("Load your usual profile in OpenRGB to put the lights back.")
    result["tested_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    # The summary first: a file that can't be written never costs the answers
    print("\n" + ("PASS: OpenRGB drove every device." if result["passed"] else "FAIL:"))
    for reason in result["reasons"]:
        print(f"  - {reason}")
    for note in result["notes"]:
        print(f"  Note: {note}")
    try:
        out.write_text(json.dumps(result, indent=2), encoding="utf-8")
    except OSError as e:
        print(f"\nThe result couldn't be written to {out} ({type(e).__name__}): run it again with "
              "--out and a folder you can write to, or copy the lines above.")
        return 2
    print(f"\nThe whole result is in {out.resolve()}")
    if not result["passed"]:
        return 1  # a FAIL stays a FAIL, put back or not (the line above says if not)
    return 3 if not_restored else 0  # 3: it passed, but the lights weren't put back


if __name__ == "__main__":
    sys.exit(main())
