r"""The speeds of the fans and pumps Fan Control sees and LibreHardwareMonitor doesn't, such as
Corsair's iCUE ones, which reach Fan Control through a plugin. Read only.

Fan Control shares its live readings with other programs on this PC through a named pipe,
\\.\pipe\FanControl. What this module knows of it:

- It is gRPC in the way of the open source GrpcDotNetNamedPipes (its transport.proto): each packet
  is a message on the pipe and holds small protobuf messages, each behind its length. A large answer
  comes as a message of its own, after the packet that gives its size.
- One call is used, SensorsRPC.GetAllSensors, which changes nothing. The same pipe also takes calls
  that close Fan Control or load a config. They are not in here, and never should be.
- Fan Control doesn't document any of this, so it may change with an update. Whatever goes wrong
  raises SpeedsError, and the agent's other readings go on without these.

Each fan gets its name in APEX the first time it is seen, from what Hunter calls it in Fan Control,
and keeps it in a small file (fans.json beside the agent's logs): a fan renamed later stays one line in
APEX's history.

The pipe has no password. The agent only takes figures from it, drops the ones no fan can have, and
opens it so that the program at the other end can't act as the agent (SQOS).
"""
import json
import math
import os
import re
import struct
import threading
import time
from pathlib import Path

try:
    import _winapi
    from multiprocessing.connection import PipeConnection
except ImportError:  # not Windows: the tests bring their own pipe
    _winapi = PipeConnection = None

from .lhm import plain_id, slug

PIPE = r"\\.\pipe\FanControl"
METHOD = "/SensorsRPC/GetAllSensors"
TIMEOUT = 5            # seconds for the whole read
MAX_BYTES = 4 * 1024 * 1024
MAX_SENSORS = 2000
MAX_FANS = 40          # more than a PC has
GONE_ROUNDS = 5  # rounds without a fan, after which a new one with its label takes over its name
RPM = 2                # SensorMessageType: Unsupported, Control, RPM, Temperature, ...
MAX_RPM = 20000        # no PC fan or pump turns faster
# The sensors Fan Control has from LibreHardwareMonitor (/lpc/..., /gpu-nvidia/...) and the graphics
# card's, which the agent and APEX read themselves
OTHERS = ("/", "nvapiwrapper/", "adlxwrapper/")
NAMES_FILE = "fans.json"
# SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION: the agent runs as SYSTEM, and a program that took
# the pipe's name may ask who calls, never act in its name
SQOS = 0x00100000 | 0x00010000


class SpeedsError(Exception):
    pass


# ── The pipe's messages ───────────────────────────────────────────

def _varint(number: int) -> bytes:
    out = bytearray()
    while number > 0x7F:
        out.append(number & 0x7F | 0x80)
        number >>= 7
    return bytes([*out, number])


def _bytes_field(number: int, value: bytes) -> bytes:
    return _varint(number << 3 | 2) + _varint(len(value)) + value


def request(method: str = METHOD) -> bytes:
    """The packet that makes one call without arguments."""
    messages = (_bytes_field(1, _bytes_field(1, method.encode())),  # RequestInit: the method's name
                _bytes_field(2, b""),                               # Headers: none
                _bytes_field(3, b"\x10\x01"))                       # PayloadInfo: 0 bytes, in this packet
    return b"".join(_varint(len(m)) + m for m in messages)


def _read_varint(data: bytes, at: int) -> tuple[int, int]:
    number = shift = 0
    while True:
        if at >= len(data) or shift > 63:
            raise SpeedsError("Fan Control's answer can't be read")
        number |= (data[at] & 0x7F) << shift
        at, shift = at + 1, shift + 7
        if data[at - 1] < 0x80:
            return number, at


def _take(data: bytes, at: int, size: int) -> tuple[bytes, int]:
    if at + size > len(data):
        raise SpeedsError("Fan Control's answer can't be read")
    return data[at:at + size], at + size


def fields(data: bytes):
    """Each field of a protobuf message, as (number, value): an int, or bytes."""
    at = 0
    while at < len(data):
        key, at = _read_varint(data, at)
        kind = key & 7
        if kind == 0:
            value, at = _read_varint(data, at)
        elif kind == 2:
            size, at = _read_varint(data, at)
            value, at = _take(data, at, size)
        elif kind in (1, 5):
            value, at = _take(data, at, 8 if kind == 1 else 4)
        else:
            raise SpeedsError("Fan Control's answer can't be read")
        yield key >> 3, value


def _text(value) -> str:
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else ""


def sensors(payload: bytes) -> list[dict]:
    """GetAllSensorsReply: every sensor Fan Control has, with its id, type, name, where it comes
    from, and its value (None while it has none)."""
    found = []
    for number, raw in fields(payload):
        if number != 1 or not isinstance(raw, bytes):
            continue
        if len(found) >= MAX_SENSORS:
            raise SpeedsError(f"Fan Control lists more than {MAX_SENSORS} sensors")
        one = {"id": "", "type": 0, "name": "", "origin": "", "value": None}
        for part, value in fields(raw):
            if part in (1, 3, 4):
                one[{1: "id", 3: "name", 4: "origin"}[part]] = _text(value)
            elif part == 2 and isinstance(value, int):
                one["type"] = value
            elif part == 5 and isinstance(value, bytes):
                # In version 281 the float itself, in 291 a message with the float in it, and an empty
                # message for a plug without a reading
                if len(value) != 4:
                    value = next((v for n, v in fields(value) if n == 1), b"")
                if isinstance(value, bytes) and len(value) == 4:
                    one["value"] = struct.unpack("<f", value)[0]
        found.append(one)
    return found


# ── One read ──────────────────────────────────────────────────────

def connect(timeout: float):
    """The pipe, opened for one call. A connection of Python's own multiprocessing, whose
    send_bytes and recv_bytes carry one pipe message each."""
    if _winapi is None:
        raise SpeedsError("Fan Control only runs on Windows")
    end = time.monotonic() + timeout
    while True:
        try:
            _winapi.WaitNamedPipe(PIPE, 500)
            handle = _winapi.CreateFile(
                PIPE, _winapi.GENERIC_READ | _winapi.GENERIC_WRITE, 0, _winapi.NULL,
                _winapi.OPEN_EXISTING, _winapi.FILE_FLAG_OVERLAPPED | SQOS, _winapi.NULL)
            break
        except OSError as e:
            busy = e.winerror in (_winapi.ERROR_SEM_TIMEOUT, _winapi.ERROR_PIPE_BUSY)
            if not busy or time.monotonic() >= end:
                raise
    try:
        _winapi.SetNamedPipeHandleState(handle, _winapi.PIPE_READMODE_MESSAGE, None, None)
    except OSError:
        _winapi.CloseHandle(handle)
        raise
    return PipeConnection(handle)


def call(pipe, end: float) -> bytes:
    """Makes the call and gives the answer's payload."""
    def message() -> bytes:
        if not pipe.poll(max(0.0, end - time.monotonic())):
            raise SpeedsError("Fan Control did not answer in time")
        return pipe.recv_bytes(MAX_BYTES)
    pipe.send_bytes(request())
    payload = None
    while True:
        packet, at = message(), 0
        while at < len(packet):
            size, at = _read_varint(packet, at)
            raw, at = _take(packet, at, size)
            for number, value in fields(raw):
                if number == 3:  # PayloadInfo: its size, and whether it is in this packet
                    info = dict(fields(value))
                    if info.get(2):
                        payload, at = _take(packet, at, info.get(1, 0))
                    else:
                        payload = message()
                        if len(payload) != info.get(1, 0):
                            raise SpeedsError("Fan Control's answer can't be read")
                elif number == 5:  # Trailers: how the call ended
                    status = dict(fields(value))
                    if status.get(2, 0):
                        raise SpeedsError(f"Fan Control refused (gRPC status {status[2]}): its way to "
                                          "share readings may have changed")
                    if payload is None:
                        raise SpeedsError("Fan Control answered without any sensors")
                    return payload


_last: threading.Thread | None = None


def read(open_pipe=connect, timeout: float = TIMEOUT) -> list[dict]:
    """Every sensor Fan Control has now. Raises SpeedsError, within about `timeout` seconds
    whatever Fan Control does: a call that hangs is closed, and no second one starts until it has
    ended."""
    global _last
    if _last is not None and _last.is_alive():
        raise SpeedsError("Fan Control still hasn't answered an earlier read")
    done: dict = {}

    def work() -> None:
        pipe = None
        try:
            pipe = done["pipe"] = open_pipe(timeout)
            done["found"] = sensors(call(pipe, time.monotonic() + timeout))
        except SpeedsError as e:
            done["error"] = str(e)
        except FileNotFoundError:
            done["error"] = ("Fan Control doesn't share its readings now: it isn't running, or this "
                             "version doesn't do it")
        except PermissionError:
            done["error"] = "Windows doesn't let the agent read Fan Control's readings"
        except (OSError, EOFError, ValueError, AssertionError) as e:
            done["error"] = f"Fan Control's readings can't be read ({type(e).__name__})"
        finally:
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass
    _last = threading.Thread(target=work, name="morpheus-fan-speeds", daemon=True)
    _last.start()
    _last.join(timeout + 1)
    if "found" in done:
        return done["found"]
    if _last.is_alive() and "pipe" in done:
        try:
            done["pipe"].close()  # ends the call that hangs, so that the next read can try again
        except OSError:
            pass
    raise SpeedsError(done.get("error") or "Fan Control did not answer in time")


# ── The fans ──────────────────────────────────────────────────────

def fans(found: list[dict]) -> dict[str, dict]:
    """The fans and pumps only Fan Control sees, by their sensor's id. rpm is None for one without a
    value now, or with one no fan can have."""
    out: dict[str, dict] = {}
    for one in found:
        ident = plain_id(one["id"])
        if one["type"] != RPM or not ident or ident.startswith(OTHERS) or ident in out:
            continue
        value = one["value"]
        good = value is not None and math.isfinite(value) and 0 <= value <= MAX_RPM
        out[ident] = {"name": one["name"], "rpm": float(round(value)) if good else None}
        if len(out) == MAX_FANS:
            break
    return out


class Names:
    """Which sensor of APEX's is which fan, by the id Fan Control has for it. Given once and kept."""

    def __init__(self, path: Path | None):
        self.path = path
        self._names: dict[str, str] | None = None
        self._missed: dict[str, int] = {}  # rounds in a row without this fan
        self.problem: str | None = None  # of the last give()

    def all(self) -> dict[str, str]:
        if self._names is None:
            self._names = self._read()
        return dict(self._names)

    def _read(self) -> dict[str, str]:
        if self.path is None:
            return {}
        try:
            names = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as e:
            names = type(e).__name__
        if not isinstance(names, dict) or not all(
                isinstance(n, str) and re.fullmatch(r"fan\.[a-z0-9_]{1,80}\.rpm", n) for n in names.values()) \
                or len(set(names.values())) != len(names):
            # Starting over would give a renamed fan a new name and split its history: he decides
            raise SpeedsError(f"{self.path} can't be read: put it right, or delete it and the fans are "
                              "named anew")
        return names

    def give(self, labels: dict[str, str], taken: set[str], there: set[str] | None = None) -> dict[str, str]:
        """The names of these fans: the ones they have, and a new one from its label for each that has
        none. taken: names other sensors have. there: every fan Fan Control has now, also one left out
        of labels. A fan without a name yet is left out; problem says why when that is worth saying."""
        there = set(labels) if there is None else there
        names, self.problem = self.all(), None
        self._missed = {i: self._missed.get(i, 0) + 1 for i in names if i not in there}
        given = dict(names)
        # A name one of the board's fans came to have is that one's now: two fans never share one
        for ident in [i for i in labels if i not in names or names[i] in taken]:
            base = slug(labels[ident]) or "fan"
            name, n = f"fan.{base}.rpm", 1
            while True:
                owner = next((i for i, other in given.items() if other == name and i != ident), None)
                if name not in taken and (owner is None or owner not in there):
                    break
                n += 1
                name = f"fan.{base}_{n}.rpm"
            if owner is not None and self._missed.get(owner, 0) < GONE_ROUNDS:
                continue  # its owner may only be late, as while Fan Control starts: wait and see
            # A fan that was called so and is gone: the same one on another USB port, most likely,
            # which gives it a new id. Its history goes on
            given.pop(owner, None)
            given[ident] = name
        if given != names:
            try:
                self._save(given)
                self._names = names = given
            except OSError as e:
                self.problem = (f"{self.path} can't be written ({type(e).__name__}), so a new fan from Fan "
                                "Control has no lasting name yet and is left out")
        return {ident: names[ident] for ident in labels if ident in names and names[ident] not in taken}

    def _save(self, names: dict[str, str]) -> None:
        if self.path is None:
            return
        part = self.path.with_suffix(".part")
        part.write_text(json.dumps(names, indent=1), encoding="utf-8")
        os.replace(part, self.path)
