"""What the Fan Control configs in the settings file hold: which curve drives each fan, from which
temperature, at which speeds. Read only. Nothing here writes a config or changes a curve; switching
to a listed config stays the fan_config action (actions.py).

APEX (src/machine/fan_check.py) asks for it with GET /fans, to say in Hunter's own curve names what
to change. Only that is passed on, never the file itself.

Fan Control has no published format for its .json files. What is read here is what real files hold:
Controls (the fans, each with its SelectedFanCurve), FanCurves, CustomSensors and FanSensors, under
Main in versions up to 286 at least and under FanControl in 291 (_main). A kind of curve this doesn't
know is passed on as "other", with its name, and never guessed at.
"""
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from .lhm import plain_id, plain_name

MAX_BYTES = 4 * 1024 * 1024
MAX_ITEMS = 64  # fans, curves, points and sensors: more than a PC has
NAME_CHARS = 60
# The file beside the configs in which Fan Control keeps the name of the one it runs. It writes it
# only when it exits, so it is right at its next start and can be out of date after that
CACHE = "CACHE"


class FanConfigError(Exception):
    pass


def _json(path: Path) -> dict:
    try:
        with path.open("rb") as file:
            body = file.read(MAX_BYTES + 1)
    except OSError as e:
        raise FanConfigError(f"{path.name} can't be read ({type(e).__name__})") from None
    if len(body) > MAX_BYTES:
        raise FanConfigError(f"{path.name} is too large")
    try:
        data = json.loads(body.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise FanConfigError(f"{path.name} isn't JSON") from None
    if not isinstance(data, dict):
        raise FanConfigError(f"{path.name} isn't a Fan Control config")
    return data


def _name(value) -> str:
    text = value if isinstance(value, str) else ""
    text = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    if len(text) <= NAME_CHARS:
        return text
    # Fans and curves are matched by name, so two long ones that start the same stay two
    return f"{text[:NAME_CHARS - 9]}~{hashlib.sha256(text.encode('utf-8', 'replace')).hexdigest()[:8]}"


def _main(data: dict) -> dict:
    """The part with the fans and their curves."""
    part = data.get("FanControl", data.get("Main"))
    return part if isinstance(part, dict) else {}


def _number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not -1000 < value < 100000:
        return None  # NaN too
    return round(float(value), 1)


def _items(value) -> list[dict]:
    return [x for x in value if isinstance(x, dict)][:MAX_ITEMS] if isinstance(value, list) else []


def _sensors(sensor, custom: dict[str, dict], depth: int = 0,
             seen: dict[str, int] | None = None) -> list[dict]:
    """The real sensors behind a curve's temperature source: a mix or an average over time is
    followed to what it is made of, each once (again only by a shorter way). One that shifts its source or reads a file is not
    followed: its figure isn't the sensor's."""
    seen = {} if seen is None else seen
    if not isinstance(sensor, dict) or depth > 5:
        return []
    ident = sensor.get("Identifier") if isinstance(sensor.get("Identifier"), str) else ""
    if ident.startswith(("Time/", "Mix/")):
        if seen.get(ident, depth + 1) <= depth:
            return []
        seen[ident] = depth
        whole = custom.get(ident, {}) | sensor
        inner = [whole["SelectedTempSource"]] if isinstance(whole.get("SelectedTempSource"), dict) \
            else _items(whole.get("SelectedSensors"))
        found = [s for one in inner for s in _sensors(one, custom, depth + 1, seen)]
        if found:
            return found[:MAX_ITEMS]
    return [{"id": _name(ident), "name": _name(sensor.get("NickName") or sensor.get("Name"))}]


def _points(raw) -> list[list[float]] | None:
    """[[temperature, speed], ...] from Fan Control's "65.5,40" texts, by temperature."""
    points = []
    for text in raw if isinstance(raw, list) else []:
        parts = text.split(",") if isinstance(text, str) else []
        try:
            pair = [_number(float(p)) for p in parts]
        except ValueError:
            return None
        if len(pair) != 2 or None in pair:
            return None
        points.append(pair)
    return sorted(points) if 0 < len(points) <= MAX_ITEMS else None


def _curve(raw: dict, custom: dict[str, dict]) -> dict:
    """One curve: its kind and the figures shown for it in Fan Control."""
    out: dict = {"name": _name(raw.get("Name")), "kind": "other",
                 "sensors": _sensors(raw.get("SelectedTempSource"), custom)}
    if raw.get("CommandMode") not in (None, 0):
        return out  # its speeds are rpm, not percent
    if isinstance(raw.get("SelectedFanCurves"), list):
        parts = [_name(c.get("Name")) for c in _items(raw["SelectedFanCurves"])]
        return out | {"kind": "mix", "of": [p for p in parts if p],
                      # 0 is Max, by the order of Fan Control's own list and the files seen
                      "max": raw.get("SelectedMixFunction") == 0}
    if (points := _points(raw.get("Points"))) is not None:
        return out | {"kind": "graph", "points": points}
    if (always := _number(raw.get("Percent"))) is not None:
        return out | {"kind": "flat", "points": [[0.0, always]]}
    for kind, keys in (
            ("trigger", ("IdleTemperature", "IdleFanSpeed", "LoadTemperature", "LoadFanSpeed")),
            ("auto", ("IdleTemperature", "MinFanSpeed", "LoadTemperature", "MaxFanSpeed")),
            ("linear", ("MinimumTemperature", "MinimumCommand", "MaximumTemperature",
                        "MaximumCommand"))):
        figures = [_number(raw.get(key)) for key in keys]
        if None not in figures:
            return out | {"kind": kind, "points": [figures[:2], figures[2:]]}
    return out


def _speed_sensor(control: dict) -> str | None:
    """The id of the speed sensor of a fan Fan Control drives: the one paired with it, else the one the
    Corsair plugin has for the same plug."""
    paired = control.get("PairedFanSensor")
    ident = paired.get("Identifier") if isinstance(paired, dict) else None
    if isinstance(ident, str) and ident:
        return plain_id(ident)
    own = control.get("Identifier")
    if isinstance(own, str) and own.startswith("CorsairLink/") and "/SpeedController/" in own:
        return plain_id(own.replace("/SpeedController/", "/SpeedSensor/"))
    return None


def nicknames(configs: dict[str, str]) -> dict[str, list[str]]:
    """What each fan's cards are called in Fan Control, by its speed sensor's id: its speed card's name,
    then its control card's, config by config. One nobody changed is the sensor's own name. A config
    that can't be read is left out."""
    found: dict[str, list[str]] = {}
    for where in configs.values():
        try:
            main = _main(_json(Path(where)))
        except FanConfigError:
            continue
        cards = [(s.get("Identifier"), s) for s in _items(main.get("FanSensors"))]
        cards += [(_speed_sensor(c), c) for c in _items(main.get("Controls"))]
        for ident, card in cards:
            name = card.get("NickName")
            if isinstance(ident, str) and isinstance(name, str) and (name := plain_name(name)):
                found.setdefault(plain_id(ident), []).append(name)
    return found


def parse(data: dict, rpm_sensors: dict[str, str] | None = None) -> dict:
    """The fans Fan Control drives in this config, and every curve they use. rpm_sensors: APEX's
    name for each fan speed it reads, by its sensor's id (lhm.fan_ids, fan_speeds.Names)."""
    main = _main(data)
    if not isinstance(main.get("Controls"), list):
        raise FanConfigError("it isn't a Fan Control config: it has no Controls")
    custom = {c["Identifier"]: c for c in _items(main.get("CustomSensors"))
              if isinstance(c.get("Identifier"), str)}
    raws: dict[str, dict] = {}

    def add(raw) -> None:
        if not isinstance(raw, dict) or not _name(raw.get("Name")):
            return
        name = _name(raw["Name"])
        # A fan's copy of its curve may hold only the name: the one that says more counts
        if len(raw) > len(raws.get(name, {})) and len(raws) < MAX_ITEMS:
            raws[name] = raw
        for part in _items(raw.get("SelectedFanCurves")):
            add(part)
    for raw in _items(main.get("FanCurves")):
        add(raw)
    controls = []
    for control in _items(main["Controls"]):
        if control.get("Enable") is not True:
            continue  # not driven by Fan Control: the board or the card decides
        curve = control.get("SelectedFanCurve")
        manual = _number(control.get("ManualControlValue")) if control.get("ManualControl") is True \
            else None
        if manual is None and not isinstance(curve, dict):
            continue
        add(curve)
        controls.append({
            "name": _name(plain_name(str(control.get("NickName") or control.get("Name") or ""))),
            "id": _name(control.get("Identifier")),
            "curve": None if manual is not None else _name(curve.get("Name")),
            "manual": manual,
            "offset": _number(control.get("SelectedOffset")) or 0.0,
            "minimum": _number(control.get("MinimumPercent")) or 0.0,
            "rpm_sensor": (rpm_sensors or {}).get(_speed_sensor(control) or "")})
    used = set()

    def use(name, depth=0) -> None:
        if name in raws and name not in used and depth < 6:
            used.add(name)
            for part in _items(raws[name].get("SelectedFanCurves")):
                use(_name(part.get("Name")), depth + 1)
    for control in controls:
        use(control["curve"])
    curves = [_curve(raw, custom) for name, raw in raws.items() if name in used]
    window = data.get("MainWindow")
    shows = isinstance(window, dict) and window.get("Fahrenheit") is True
    return {"controls": controls, "curves": curves,
            # Shown in °F by an older version: whether the file's own figures are then °F too isn't known
            "fahrenheit": main.get("Fahrenheit") is True,
            # In 291 they stay °C, whatever the window shows
            "shows_fahrenheit": shows or main.get("Fahrenheit") is True}


def _when(path: Path) -> str:
    return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()


def read_all(configs: dict[str, str], rpm_sensors: dict[str, str] | None = None) -> dict:
    """Every config the settings list, by its name there, each on its own: one that can't be read
    says why. last_closed: the config Fan Control ran when it last closed, and when that was."""
    found: dict[str, dict] = {}
    for name, where in configs.items():
        path = Path(where)
        try:
            found[name] = {"saved_at": _when(path), **parse(_json(path), rpm_sensors)}
        except FanConfigError as e:
            found[name] = {"error": str(e)}
        except OSError as e:
            found[name] = {"error": f"{path.name} can't be read ({type(e).__name__})"}
    return {"configs": found, "last_closed": _last_closed(configs)}


def _last_closed(configs: dict[str, str]) -> dict | None:
    for folder in dict.fromkeys(Path(where).parent for where in configs.values()):
        try:
            file = _json(folder / CACHE).get("CurrentConfigFileName")
            at = _when(folder / CACHE)
        except (FanConfigError, OSError):
            continue
        if isinstance(file, str) and file:
            last = file.replace("\\", "/").rsplit("/", 1)[-1].lower()
            name = next((n for n, where in configs.items()
                         if Path(where).parent == folder and Path(where).name.lower() == last), None)
            return {"config": name, "at": at}  # None: one the settings don't list
    return None


def in_words(name: str, config: dict) -> list[str]:
    """A config as lines to read at the PC (python -m morpheus_agent check)."""
    if "error" in config:
        return [f"  {name}: {config['error']}"]
    lines = [f"  {name}: {len(config['controls'])} fans driven by Fan Control"]
    for control in config["controls"]:
        speed = f"always {control['manual']:g}%" if control["curve"] is None \
            else f"curve \"{control['curve']}\""
        lines.append(f"    {control['name']}: {speed}, speed seen by APEX: "
                     + (control["rpm_sensor"] or "no"))
    for curve in config["curves"]:
        about = ", ".join(s["name"] or s["id"] for s in curve["sensors"]) or "-"
        figures = " ".join(f"{t:g}°C={p:g}%" for t, p in curve.get("points", []))
        lines.append(f"    curve \"{curve['name']}\" ({curve['kind']}), from {about}: "
                     + (figures or ", ".join(curve.get("of", [])) or "figures not known"))
    return lines
