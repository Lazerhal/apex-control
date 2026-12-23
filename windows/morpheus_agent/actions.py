"""The only things the agent does on the PC for APEX: ALLOWED, with the values the settings file
lists. check() turns a request into a plan, or refuses it; run() carries a plan out.

    power_plan       a plan named in power_plans          powercfg /setactive <GUID>
    display_timeout  0 (never) to the longest allowed     powercfg /change monitor-timeout-ac
                                                          and -dc <n>
    fan_config       a config named in fan_control         FanControl.exe -c <file>
    rgb_profile      a profile listed in openrgb           OpenRGB's SDK server: load profile
    ups_status       nothing                               reads the UPS's state (power.py)
    ups_shutdown     nothing                               shutdown /s /t <ups_shutdown_seconds>,
                                                           only while Windows itself sees the
                                                           PC on the UPS's battery
    shutdown         nothing; only with allow_shutdown     shutdown.exe /s /t <delay>
    reboot           nothing; only with allow_reboot       shutdown.exe /r /t <delay>
                     (delay: shutdown_delay_seconds)

Nothing goes through a shell, and nothing APEX sends ends up in a command line: APEX names a
choice, and the command comes from the settings file. ups_shutdown is the last step of APEX's
UPS-safe shutdown flow (src/machine/power.py, machine.ups_shutdown): the agent checks the UPS
itself first, so neither a wrong reading in APEX nor its key alone can shut the PC down on mains.

Shutdown and reboot on request (/shutdown, /reboot) are L3 in APEX (/approve, then /confirm with
a code) and come only with an APEX approval (server.py); here they are also off until Hunter
turns them on in the settings file. Windows gives shutdown_delay_seconds of notice, so the agent
answers and APEX records it before the PC goes down; then Windows closes every program, unsaved
work included. shutdown /a at the PC cancels it during the notice.
"""
import os
import socket
import struct
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Callable

from . import power
from .config import Config

ALLOWED = {
    "power_plan": "Switch the Windows power plan",
    "display_timeout": "Set when the display turns off (minutes; 0 is never)",
    "fan_config": "Switch the Fan Control config",
    "rgb_profile": "Load an OpenRGB profile",
    "ups_status": "Report the UPS's state",
    "ups_shutdown": "Shut Windows down while the PC runs on the UPS's battery",
    "shutdown": "Shut the PC down (after the notice in shutdown_delay_seconds)",
    "reboot": "Restart the PC (after the notice in shutdown_delay_seconds)",
}
# Turned on one by one in the settings file: off, the agent refuses them
POWER = {"shutdown": ("/s", "allow_shutdown"), "reboot": ("/r", "allow_reboot")}
# Shown by Windows during the notice. Fixed: nothing APEX sends goes into the command line
# No / in it: nothing in the comment can read as one of shutdown.exe's own switches
REQUEST_COMMENT = "APEX: Hunter approved this in Austin or on the dashboard."
# shutdown.exe's answer when a shutdown or restart is already on its way
ALREADY_SCHEDULED = 1190
COMMAND_SECONDS = 20
# Shown by Windows during the UPS safe shutdown's notice
SHUTDOWN_COMMENT = "APEX: safe shutdown after a power loss (UPS on battery)"


class Refused(Exception):
    """Not on the list, or not a value the settings file allows. Logged; nothing is done."""


class Failed(Exception):
    """Allowed, but it did not work."""


class TimedOut(Failed):
    """A command did not finish in time: nobody knows whether it did its part."""


class Unsure(Exception):
    """Allowed and started, but nobody knows whether it happened (a shutdown.exe that never
    answered may still have scheduled the shutdown). Kept as started: never run again, and
    APEX counts it neither way."""


class NotAdded(Exception):
    """Allowed, but Windows already had a shutdown or restart on its way, so this call
    scheduled nothing. Known not done: kept as such, never run again, and APEX counts it
    neither way."""


@dataclass(frozen=True)
class Plan:
    action: str
    value: object
    argv: tuple[str, ...] = ()
    then: tuple[tuple[str, ...], ...] = ()  # commands run after argv, in order


def choices(cfg: Config) -> dict[str, object]:
    """What APEX may ask for, with the values allowed: shown by GET /health."""
    return {
        "power_plan": sorted(cfg.power_plans),
        "display_timeout": {"min": 0, "max": cfg.display_timeout_max_minutes},
        "fan_config": sorted(cfg.fan_configs),
        "rgb_profile": list(cfg.openrgb_profiles),
        "ups_status": None,
        "ups_shutdown": None,
        # Listed only when turned on: APEX files no request the agent would refuse
        **{action: None for action, (_, setting) in POWER.items() if getattr(cfg, setting)},
    }


def shutdown_exe() -> str:
    """Windows' own shutdown.exe by its full path, never whatever PATH finds first."""
    return os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "shutdown.exe")


def check(cfg: Config, action, value) -> Plan:
    """The plan for one request. Raises Refused."""
    if not isinstance(action, str) or action not in ALLOWED:
        raise Refused(f"not an allowed action: {str(action)[:40]!r}")
    if action == "power_plan":
        if not isinstance(value, str) or value not in cfg.power_plans:
            raise Refused(f"power_plan must be one of: {', '.join(sorted(cfg.power_plans)) or 'none set'}")
        return Plan(action, value, ("powercfg", "/setactive", cfg.power_plans[value]))
    if action == "display_timeout":
        if not isinstance(value, int) or isinstance(value, bool) \
                or not 0 <= value <= cfg.display_timeout_max_minutes:
            raise Refused(f"display_timeout must be whole minutes from 0 to "
                          f"{cfg.display_timeout_max_minutes}")
        # On mains and on battery alike: the UPS shows up as a battery, so on a power cut
        # Windows goes by the battery's timeout
        return Plan(action, value, ("powercfg", "/change", "monitor-timeout-ac", str(value)),
                    then=(("powercfg", "/change", "monitor-timeout-dc", str(value)),))
    if action == "fan_config":
        if not isinstance(value, str) or value not in cfg.fan_configs:
            raise Refused(f"fan_config must be one of: {', '.join(sorted(cfg.fan_configs)) or 'none set'}")
        return Plan(action, value, (cfg.fan_control_exe, "-c", cfg.fan_configs[value]))
    if action == "rgb_profile":
        if not isinstance(value, str) or value not in cfg.openrgb_profiles:
            raise Refused(f"rgb_profile must be one of: {', '.join(cfg.openrgb_profiles) or 'none set'}")
        return Plan(action, value)
    if action in POWER:
        switch, setting = POWER[action]
        if not getattr(cfg, setting):
            raise Refused(f"{action} is turned off in this agent's settings ({setting})")
        if value is not None:
            raise Refused(f"{action} takes no value")
        # /d last, as in Microsoft's own example (shutdown /r /t 60 /c "..." /f /d p:4:1). /f
        # is implied by any /t above 0; written out, so no program can hold the shutdown up
        return Plan(action, None, (shutdown_exe(), switch, "/t", str(cfg.shutdown_delay_seconds),
                                   "/c", REQUEST_COMMENT, "/f", "/d", "p:0:0"))
    if value is not None:
        raise Refused(f"{action} takes no value")
    if action == "ups_shutdown":
        if not cfg.ups:
            raise Refused("ups is off in the settings, so the agent doesn't watch the UPS and "
                          "doesn't shut down for it")
        return Plan(action, None, ("shutdown", "/s", "/t", str(cfg.ups_shutdown_seconds),
                                   "/c", SHUTDOWN_COMMENT))
    return Plan(action, None)


def run_command(argv: tuple[str, ...], timeout: float = COMMAND_SECONDS) -> tuple[int, str]:
    """Runs a command, never through a shell. Returns its exit code and the end of its output."""
    try:
        done = subprocess.run(list(argv), capture_output=True, timeout=timeout, shell=False,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except FileNotFoundError:
        raise Failed(f"{Path(argv[0]).name} was not found") from None
    except subprocess.TimeoutExpired:
        raise TimedOut(f"{Path(argv[0]).name} did not finish in {timeout:.0f} seconds") from None
    out = decode_output(done.stdout or b"") + decode_output(done.stderr or b"")
    return done.returncode, out.strip()[-300:]


def decode_output(raw: bytes) -> str:
    """A Windows tool's captured output as text. powercfg and others may write UTF-16 (with or
    without a BOM) when their output isn't a console, or the OEM code page: read as UTF-8 a GUID
    in UTF-16 would never match."""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    if len(raw) > 1 and raw.count(b"\x00") * 3 >= len(raw):  # UTF-16 without a BOM
        return raw.decode("utf-16-le", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("oem" if sys.platform == "win32" else "latin-1", errors="replace")


def start_command(argv: tuple[str, ...], wait: float = 15) -> tuple[int | None, str]:
    """Starts a command that should hand its work to a copy already running and end (FanControl.exe
    -c <config> passes the config to the Fan Control that runs at Hunter's desktop). Returns its
    exit code, or None if it still ran after wait seconds: then it became a copy of its own (in
    the service's session, where nobody sees it), and it is stopped, so two never drive the fans."""
    try:
        proc = subprocess.Popen(list(argv), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                shell=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except FileNotFoundError:
        raise Failed(f"{Path(argv[0]).name} was not found") from None
    try:
        return proc.wait(timeout=wait), ""
    except subprocess.TimeoutExpired:
        if sys.platform == "win32":
            # The whole tree: on Windows, killing the process leaves any it started running
            try:
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                               capture_output=True, timeout=10, shell=False,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except (OSError, subprocess.TimeoutExpired):
                pass  # the kill below still ends the process itself, and its wait says if not
        try:
            proc.kill()
        except OSError:
            pass  # already ended
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            # Still there: say so, so a hidden copy never runs on unnoticed
            return None, f"kept running and couldn't be stopped: end {Path(argv[0]).name} " \
                         "in Task Manager's Details tab (the one not in your session)"
        return None, "kept running, so it was stopped"


class Runner:
    """Carries plans out. Its parts are replaced in the tests."""

    def __init__(self, cfg: Config, command: Callable = run_command, start: Callable = start_command,
                 openrgb: Callable | None = None, ups: Callable = power.read,
                 running: Callable | None = None):
        self.cfg = cfg
        self.command = command
        self.start = start
        self.running = running or _running_programs
        self.openrgb = openrgb or (lambda name: load_openrgb_profile(cfg.openrgb_host,
                                                                     cfg.openrgb_port, name))
        self.ups = ups

    def run(self, plan: Plan) -> dict:
        """Returns what happened. Raises Failed."""
        if plan.action in ("power_plan", "display_timeout"):
            for argv in (plan.argv, *plan.then):
                code, out = self.command(argv)
                if code != 0:
                    raise Failed(f"powercfg ended with {code}: {out[:200]}")
            if plan.action == "power_plan":
                code, out = self.command(("powercfg", "/getactivescheme"))
                if code != 0 or plan.argv[-1] not in out.lower():
                    raise Failed("powercfg did not switch the plan")
            return {"done": True}
        if plan.action == "fan_config":
            if not Path(plan.argv[-1]).is_file():
                raise Failed(f"the Fan Control config {Path(plan.argv[-1]).name} is not there")
            # Only a Fan Control already running at the desktop switches configs: started from
            # here, it would run in the service's own session, unseen, beside any other copy
            running = self.running()
            if running is not None and PureWindowsPath(plan.argv[0]).name.lower() not in running:
                raise Failed("Fan Control isn't running, so its config can't be switched: start "
                             "it at your desktop (its \"Start with Windows\" option keeps it on)")
            code, note = self.start(plan.argv)
            if code is None:
                # If that copy had taken over from the desktop one, stopping it left none: say so
                after = self.running()
                gone = after is not None and PureWindowsPath(plan.argv[0]).name.lower() not in after
                raise Failed("Fan Control started a copy of its own instead of switching the one "
                             f"at your desktop ({note}): the config wasn't switched"
                             + ("; Fan Control isn't running now, so start it again at your "
                                "desktop" if gone else ""))
            if code != 0:
                raise Failed(f"Fan Control ended with {code}")
            # Handed over and ended: the desktop copy must still be there to have taken it
            after = self.running()
            if after is not None and PureWindowsPath(plan.argv[0]).name.lower() not in after:
                raise Failed("Fan Control isn't running at your desktop any more, so the config "
                             "can't have been switched: start it again")
            return {"done": True}
        if plan.action == "rgb_profile":
            self.openrgb(plan.value)
            return {"done": True}
        if plan.action in POWER:
            try:
                code, out = self.command(plan.argv)
            except TimedOut as e:
                # Windows may have scheduled it all the same: not a failure that counts
                raise Unsure(f"{e}, so the {plan.action} may or may not be scheduled") from None
            if code == ALREADY_SCHEDULED:
                # Not this action's failure, and nothing was scheduled by this call: APEX keeps
                # the type's level, says plainly that it wasn't added, and doesn't send it again
                raise NotAdded(f"a shutdown or restart was already on its way on this PC, so "
                               f"this {plan.action} wasn't added to it (shutdown /a at the PC "
                               "cancels the one on its way)")
            if code != 0:
                raise Failed(f"shutdown.exe ended with {code}: {out[:200]}")
            # Windows only scheduled it: the agent answers now, well before the PC goes down
            return {"done": True, "in_seconds": self.cfg.shutdown_delay_seconds}
        if plan.action == "ups_shutdown":
            # The agent's own look at the UPS decides, not APEX's word
            state = self.ups()
            if state is None or state.on_battery is not True:
                raise Failed("the PC is not on the UPS's battery as Windows sees it, so it is "
                             "not shut down")
            code, out = self.command(plan.argv)
            if code == ALREADY_SCHEDULED:
                # A shutdown or restart Hunter asked for is in its notice. On battery the UPS's
                # shutdown takes its place (a restart would bring the PC back up during the
                # outage): cancel that one, then schedule this one
                cancelled, _ = self.command((plan.argv[0], "/a"))
                if cancelled == 0:
                    try:
                        code, out = self.command(plan.argv)
                    except TimedOut as e:
                        raise Failed(f"the shutdown or restart on its way was cancelled for the "
                                     f"UPS's shutdown, which then {e}, so it may or may not be "
                                     "scheduled") from None
                    except Failed as e:
                        code, out = -1, str(e)
                    if code == ALREADY_SCHEDULED:
                        raise Failed("the shutdown or restart on its way was cancelled for the "
                                     "UPS's shutdown, but another one was scheduled before it "
                                     "could be, so that one is on its way now")
                    if code != 0:
                        # Nothing is on its way now: said plainly, so the UPS flow's failure
                        # note doesn't read as if the earlier shutdown would still happen
                        raise Failed(f"the shutdown or restart on its way was cancelled for the "
                                     f"UPS's shutdown, which then ended with {code}: {out[:200]}. "
                                     "Nothing is scheduled now")
            if code != 0:
                raise Failed(f"shutdown ended with {code}: {out[:200]}")
            return {"done": True, "seconds": int(plan.argv[3]), "ups": state.as_dict()}
        state = self.ups()
        return {"done": True, "ups": state.as_dict() if state else None}


def _running_programs() -> set[str] | None:
    """The programs running at someone's desktop now, lower case: session 0 (services, and any
    copy this agent started there) left out, so a hidden Fan Control never counts as the one at
    Hunter's desktop. None when tasklist failed; nothing off Windows."""
    if sys.platform != "win32":
        return set()
    try:
        done = subprocess.run(["tasklist", "/fo", "csv", "/nh"], capture_output=True,
                              timeout=COMMAND_SECONDS, shell=False,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired):
        return None
    if done.returncode != 0:
        return None
    return desktop_programs(decode_output(done.stdout or b""))


def desktop_programs(text: str) -> set[str]:
    """The image names in tasklist's CSV (image, PID, session name, session number, memory)
    outside session 0, lower case."""
    import csv
    import io
    return {row[0].strip().lower() for row in csv.reader(io.StringIO(text))
            if len(row) >= 4 and row[0].strip() and row[3].strip() != "0"}


# ── OpenRGB's SDK server (Settings > SDK Server in OpenRGB, port 6742) ──

MAGIC = b"ORGB"
SET_CLIENT_NAME = 50
REQUEST_PROTOCOL_VERSION = 40
REQUEST_PROFILE_LIST = 150
REQUEST_LOAD_PROFILE = 152
CLIENT_PROTOCOL = 3
MAX_REPLY = 1024 * 1024


def _packet(kind: int, data: bytes = b"") -> bytes:
    return MAGIC + struct.pack("<III", 0, kind, len(data)) + data


def _read(sock: socket.socket, size: int) -> bytes:
    data = b""
    while len(data) < size:
        part = sock.recv(size - len(data))
        if not part:
            raise Failed("OpenRGB closed the connection")
        data += part
    return data


def _reply(sock: socket.socket, kind: int) -> bytes:
    head = _read(sock, 16)
    magic, (_, got, size) = head[:4], struct.unpack("<III", head[4:])
    if magic != MAGIC or got != kind or size > MAX_REPLY:
        raise Failed("OpenRGB's answer was not understood")
    return _read(sock, size)


def profile_names(data: bytes) -> list[str]:
    """The names in an answer to REQUEST_PROFILE_LIST. OpenRGB's ProfileManager::
    GetProfileListDescription writes a uint32 data_size first, then the uint16 count at offset 4,
    then each name as a uint16 length and the name with its NUL."""
    try:
        (count,) = struct.unpack_from("<H", data, 4)
        names, at = [], 6
        for _ in range(count):
            (length,) = struct.unpack_from("<H", data, at)
            names.append(data[at + 2:at + 2 + length].rstrip(b"\x00").decode("utf-8", "replace"))
            at += 2 + length
        return names
    except struct.error:
        raise Failed("OpenRGB's profile list was not understood") from None


def load_openrgb_profile(host: str, port: int, name: str, timeout: float = 5) -> None:
    """Loads a profile OpenRGB already has (made and saved in OpenRGB itself)."""
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.sendall(_packet(SET_CLIENT_NAME, b"APEX Morpheus\x00"))
            sock.sendall(_packet(REQUEST_PROTOCOL_VERSION, struct.pack("<I", CLIENT_PROTOCOL)))
            (server,) = struct.unpack("<I", _reply(sock, REQUEST_PROTOCOL_VERSION)[:4])
            if min(server, CLIENT_PROTOCOL) < 2:
                raise Failed("this OpenRGB is too old for profiles over its SDK server")
            sock.sendall(_packet(REQUEST_PROFILE_LIST))
            if name not in profile_names(_reply(sock, REQUEST_PROFILE_LIST)):
                raise Failed(f"OpenRGB has no profile named {name!r}")
            sock.sendall(_packet(REQUEST_LOAD_PROFILE, name.encode() + b"\x00"))
            # OpenRGB sends no answer to a load, but handles one client's requests in order:
            # its answer to the next request means the load has been carried out, not just
            # sent, before this says done and closes the connection
            sock.sendall(_packet(REQUEST_PROTOCOL_VERSION, struct.pack("<I", CLIENT_PROTOCOL)))
            _reply(sock, REQUEST_PROTOCOL_VERSION)
    except OSError as e:
        raise Failed(f"OpenRGB's SDK server did not answer on port {port} "
                     f"({type(e).__name__}): is OpenRGB running with its SDK server on?") from None
