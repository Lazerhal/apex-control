"""The agent's settings: one JSON file (morpheus.example.json shows every field).

Everything an action may do comes from here: the power plans it may switch to, the Fan Control
configs and OpenRGB profiles it may load, the longest display timeout. A value that is not in
this file is refused, whatever APEX asks. The key itself is in its own file (key_file), which
only SYSTEM and Administrators can read; it is never logged.
"""
import ipaddress
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

MIN_KEY_LENGTH = 32
GUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
# A name APEX may send for a power plan, a fan config or an RGB profile
CHOICE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.-]{0,39}$")
GAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.()-]{0,99}\.exe$", re.IGNORECASE)


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Config:
    apex_url: str
    key: str
    listen_host: str = "127.0.0.1"
    listen_port: int = 8766
    allowed_clients: tuple[str, ...] = ("127.0.0.1", "::1")
    readings_every_seconds: int = 60
    lhm_url: str = "http://127.0.0.1:8085/data.json"
    drive_letters: dict[str, str] = field(default_factory=dict)
    ignore_fans: tuple[str, ...] = ()
    ups: bool = True
    # How long Windows waits after APEX's safe shutdown asks it (ups_shutdown), for Austin's
    # message and the last writes
    ups_shutdown_seconds: int = 60
    power_plans: dict[str, str] = field(default_factory=dict)
    display_timeout_max_minutes: int = 240
    fan_control_exe: str = ""
    fan_configs: dict[str, str] = field(default_factory=dict)
    openrgb_host: str = "127.0.0.1"
    openrgb_port: int = 6742
    openrgb_profiles: tuple[str, ...] = ()
    games: tuple[str, ...] = ()
    log_dir: str = ""
    # Shutdown and restart: off unless turned on here, and with this much notice from Windows
    allow_shutdown: bool = False
    allow_reboot: bool = False
    shutdown_delay_seconds: int = 60

    def __repr__(self) -> str:  # never shows the key
        return f"Config(apex_url={self.apex_url!r}, listen={self.listen_host}:{self.listen_port})"


def _url(value, name: str, local_only: bool = False) -> str:
    problem = f"{name} must be an http:// or https:// address"
    if not isinstance(value, str):
        raise ConfigError(problem)
    try:
        parts = urlparse(value)
        parts.port  # a port that isn't a number (or is out of range) raises here, not later
    except ValueError:
        raise ConfigError(f"{problem} with a valid port") from None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ConfigError(problem)
    if local_only and not _is_local(parts.hostname):
        raise ConfigError(f"{name} must be on this PC (127.0.0.1 or localhost)")
    return value.rstrip("/")


def _is_local(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _choices(raw, name: str, check_value) -> dict[str, str]:
    if not isinstance(raw, dict):
        raise ConfigError(f"{name} must be an object of name: value")
    out = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not CHOICE.match(key):
            raise ConfigError(f"{name}: {key!r} is not a usable name (letters, digits, space, "
                              "_ . -, at most 40)")
        out[key] = check_value(key, value)
    return out


def _guid(key, value) -> str:
    if not isinstance(value, str) or not GUID.match(value):
        raise ConfigError(f"power_plans.{key} must be a power plan GUID (powercfg /list)")
    return value.lower()


def _json_file(key, value) -> str:
    if not isinstance(value, str) or not value.lower().endswith(".json") or "\n" in value:
        raise ConfigError(f"fan_control.configs.{key} must be the full path of a .json file")
    return value


def _int(raw: dict, name: str, default: int, low: int, high: int) -> int:
    value = raw.get(name, default)
    if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
        raise ConfigError(f"{name} must be a whole number from {low} to {high}")
    return value


def _strings(raw, name: str, pattern: re.Pattern | None = None) -> tuple[str, ...]:
    if not isinstance(raw, list) or not all(isinstance(x, str) and x.strip() for x in raw):
        raise ConfigError(f"{name} must be a list of names")
    if pattern is not None:
        for item in raw:
            if not pattern.match(item):
                raise ConfigError(f"{name}: {item!r} is not a usable name")
    return tuple(dict.fromkeys(raw))


def read_key(path: Path) -> str:
    try:
        key = path.read_text(encoding="utf-8-sig").strip()
    except OSError as e:
        raise ConfigError(f"key_file {path} can't be read ({type(e).__name__})") from None
    if len(key) < MIN_KEY_LENGTH or not key.isascii() or any(ord(c) < 33 or ord(c) == 127
                                                              for c in key):
        raise ConfigError(f"key_file must hold one key of at least {MIN_KEY_LENGTH} plain "
                          "characters (the same as APEX_MORPHEUS_KEY in APEX's .env)")
    return key


def parse(raw: dict, key: str) -> Config:
    """The settings from a parsed JSON object, checked. key: the key, already read."""
    if not isinstance(raw, dict):
        raise ConfigError("the settings file must hold one JSON object")
    known = {"apex_url", "key_file", "listen_host", "listen_port", "allowed_clients",
             "readings_every_seconds", "lhm_url", "drive_letters", "ignore_fans", "ups",
             "ups_shutdown_seconds", "power_plans", "display_timeout_max_minutes", "fan_control",
             "openrgb", "games", "log_dir", "allow_shutdown", "allow_reboot",
             "shutdown_delay_seconds"}
    if unknown := sorted(set(raw) - known - {k for k in raw if k.startswith("_")}):
        raise ConfigError(f"unknown settings: {', '.join(unknown)}")
    if "apex_url" not in raw:
        raise ConfigError("apex_url is missing (APEX's API, e.g. http://127.0.0.1:8001)")
    if not isinstance(raw.get("log_dir"), str) or not raw["log_dir"].strip():
        # Its done.json is how no approval runs twice: there is no agent without it
        raise ConfigError("log_dir is missing: the folder for the agent's logs and done.json, "
                          r"e.g. C:\ProgramData\APEX\Morpheus\logs")
    listen_host = raw.get("listen_host", "127.0.0.1")
    try:
        listen_ip = ipaddress.ip_address(listen_host)
    except (ValueError, TypeError):
        raise ConfigError("listen_host must be an IP address, e.g. 127.0.0.1") from None
    if listen_ip.is_unspecified:
        # 0.0.0.0 or :: would put the action server on every network card
        raise ConfigError("listen_host must be one address (127.0.0.1, or the Windows host's "
                          "WSL address), not 0.0.0.0 or ::")
    clients = _strings(raw.get("allowed_clients", ["127.0.0.1", "::1"]), "allowed_clients")
    for client in clients:
        try:
            ipaddress.ip_network(client, strict=False)
        except ValueError:
            raise ConfigError(f"allowed_clients: {client!r} is not an address or network") from None
    letters = raw.get("drive_letters", {})
    if not isinstance(letters, dict) or not all(
            isinstance(k, str) and isinstance(v, str) and re.fullmatch(r"[A-Za-z]", v)
            for k, v in letters.items()):
        raise ConfigError("drive_letters must map a drive's name (as LibreHardwareMonitor shows "
                          "it) to one letter")
    ups = raw.get("ups", True)
    if not isinstance(ups, bool):
        raise ConfigError("ups must be true or false")
    for name in ("allow_shutdown", "allow_reboot"):
        if not isinstance(raw.get(name, False), bool):
            raise ConfigError(f"{name} must be true or false")
    fan = raw.get("fan_control", {})
    rgb = raw.get("openrgb", {})
    if not isinstance(fan, dict) or not isinstance(rgb, dict):
        raise ConfigError("fan_control and openrgb must be objects")
    if unknown := sorted(set(fan) - {"exe", "configs"}) + sorted(set(rgb) - {"host", "port",
                                                                             "profiles"}):
        raise ConfigError(f"unknown settings in fan_control or openrgb: {', '.join(unknown)}")
    fan_configs = _choices(fan.get("configs", {}), "fan_control.configs", _json_file)
    fan_exe = fan.get("exe", "")
    if fan_configs and (not isinstance(fan_exe, str) or not fan_exe.lower().endswith(".exe")):
        raise ConfigError("fan_control.exe must be the full path of FanControl.exe")
    games = _strings(raw.get("games", []), "games", GAME)
    # The gaming hold is renewed on its own timer (presence.EVERY_SECONDS), whatever this is
    every = _int(raw, "readings_every_seconds", 60, 15, 600)
    rgb_host = rgb.get("host", "127.0.0.1")
    if not isinstance(rgb_host, str) or not _is_local(rgb_host):
        raise ConfigError("openrgb.host must be this PC (127.0.0.1)")
    return Config(
        # APEX runs in WSL on this PC, which Windows reaches on localhost (WSL forwards it, NAT
        # or mirrored): every call carries the agent's key, so it never goes to another machine
        apex_url=_url(raw["apex_url"], "apex_url", local_only=True),
        key=key,
        listen_host=listen_host,
        listen_port=_int(raw, "listen_port", 8766, 1024, 65535),
        allowed_clients=clients,
        readings_every_seconds=every,
        lhm_url=_url(raw.get("lhm_url", "http://127.0.0.1:8085/data.json"), "lhm_url",
                     local_only=True),
        drive_letters={k: v.lower() for k, v in letters.items()},
        ignore_fans=_strings(raw.get("ignore_fans", []), "ignore_fans"),
        ups=ups,
        ups_shutdown_seconds=_int(raw, "ups_shutdown_seconds", 60, 10, 600),
        power_plans=_choices(raw.get("power_plans", {}), "power_plans", _guid),
        display_timeout_max_minutes=_int(raw, "display_timeout_max_minutes", 240, 1, 600),
        fan_control_exe=fan_exe if fan_configs else "",
        fan_configs=fan_configs,
        openrgb_host=rgb_host,
        openrgb_port=_int(rgb, "port", 6742, 1, 65535),
        openrgb_profiles=_strings(rgb.get("profiles", []), "openrgb.profiles", CHOICE),
        games=tuple(g.lower() for g in games),
        log_dir=raw["log_dir"],
        allow_shutdown=raw.get("allow_shutdown", False),
        allow_reboot=raw.get("allow_reboot", False),
        # At least 60 seconds: the agent answers, APEX records it and Austin's message reaches
        # Hunter while shutdown /a can still cancel it. Never lower this
        shutdown_delay_seconds=_int(raw, "shutdown_delay_seconds", 60, 60, 600),
    )


def load(path: Path) -> Config:
    """Reads and checks the settings file and the key file it names. Raises ConfigError."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except OSError as e:
        raise ConfigError(f"{path} can't be read ({type(e).__name__})") from None
    except json.JSONDecodeError as e:
        raise ConfigError(f"{path} is not valid JSON: line {e.lineno}, column {e.colno}") from None
    if not isinstance(raw, dict) or not isinstance(raw.get("key_file"), str):
        raise ConfigError("key_file is missing: the full path of the file that holds the key")
    return parse(raw, read_key(Path(raw["key_file"])))
