"""The Fan Control curves as APEX reads them (the Windows agent's GET /fans), and the arithmetic of
changing one: how fast a fan runs at a temperature, and which figure to type where. Plain rules, no
database, no model.

Nothing here reaches Fan Control: a change is words for Hunter (words()), who makes it himself.

What is known of a curve decides what may be said of it. Its temperature must be one APEX reads
(reading_of), or it is never slowed down; when its kind isn't known, a raise goes through the fan's
own Offset, which every fan has.
"""
import hashlib
import json
import math
import re
from dataclasses import dataclass, field, replace

FLOOR = 30          # percent: no change ever asks for less
MAX_DROP = 10       # points a curve is lowered at once
NEAR = 3            # °C: a point this close is moved, else one is added
FULL = 95           # percent: as good as full speed
# A fan named like this moves water, not air: it is never slowed down
PUMP = re.compile(r"pump|\baio\b|liquid|water", re.IGNORECASE)
CPU, GPU, HOTSPOT = "cpu.temp_c", "gpu0.temp_c", "gpu0.hotspot_c"


# What the agent calls the whole CPU's temperature (CPU_TEMPS in windows/morpheus_agent/lhm.py)
CPU_NAMES = ("cpu package", "package", "core (tctl/tdie)", "tctl/tdie", "core (tctl)", "tdie", "tctl")


def reading_of(sensor: dict, cpu: str | None = None) -> str | None:
    """APEX's own reading for one of Fan Control's temperature sensors; None for one it doesn't
    see, like a cooler's water or one part of the CPU. cpu: the id of the sensor cpu.temp_c comes
    from, where the agent knows it; else its name has to tell."""
    ident, name = str(sensor.get("id", "")).lower(), str(sensor.get("name", "")).lower()
    if ident.startswith(("/amdcpu/", "/intelcpu/")):
        return CPU if (ident == cpu if cpu else name in CPU_NAMES) else None
    if ident.startswith(("/gpu-nvidia/0/", "nvapiwrapper/0")):
        if not name:  # newer files give only the id: the first is the GPU's own
            return GPU if ident.endswith("/0") else None
        if "hot" in name:
            return HOTSPOT
        return None if "mem" in name else GPU
    return None


def number(value: float) -> str:
    return f"{value:g}"


@dataclass(frozen=True)
class Curve:
    name: str
    kind: str  # graph, linear, trigger, auto, flat, mix, or other (not known)
    points: tuple[tuple[float, float], ...] = ()  # (°C, %)
    readings: tuple[str | None, ...] = ()
    of: tuple[str, ...] = ()
    takes_max: bool = False

    @property
    def reading(self) -> str | None:
        """The one reading it follows, if it follows just one and APEX sees it."""
        return self.readings[0] if len(set(self.readings)) == 1 else None

    def at(self, temp: float) -> float | None:
        """Its speed at a temperature. None where that can't be told."""
        points = self.points
        if not points:
            return None
        if self.kind in ("graph", "linear", "flat"):
            if temp <= points[0][0]:
                return points[0][1]
            for (t1, p1), (t2, p2) in zip(points, points[1:]):
                if temp <= t2:
                    return p2 if t2 == t1 else p1 + (p2 - p1) * (temp - t1) / (t2 - t1)
            return points[-1][1]
        # trigger and auto: sure only at either end
        (idle, slow), (load, fast) = points
        return slow if temp <= idle else fast if temp >= load else None

    def at_least(self, temp: float) -> float | None:
        """The slowest it can be at a temperature: between its two, a trigger or auto curve that
        comes from below still runs at its idle speed."""
        now = self.at(temp)
        return self.points[0][1] if now is None and self.kind in ("trigger", "auto") and self.points else now


@dataclass(frozen=True)
class Fan:
    name: str
    id: str = ""
    curve: str | None = None
    manual: float | None = None
    offset: float = 0.0
    minimum: float = 0.0
    rpm_sensor: str | None = None

    @property
    def on_gpu(self) -> bool:
        return self.id.lower().startswith(("/gpu-nvidia/0/", "nvapiwrapper/0"))


@dataclass(frozen=True)
class Profile:
    fans: tuple[Fan, ...]
    curves: dict[str, Curve] = field(default_factory=dict)
    shows_f: bool = False  # Fan Control's window shows °F

    def leaves(self, name: str | None, depth: int = 0) -> list[Curve]:
        """The curves that read a temperature: the curve itself, or those a mix is made of."""
        curve = self.curves.get(name or "")
        if curve is None or depth > 5:
            return []
        if curve.kind != "mix":
            return [curve]
        return [leaf for part in curve.of for leaf in self.leaves(part, depth + 1)]

    def curve_speed(self, name: str | None, temps: dict[str, float], depth: int = 0) -> float | None:
        curve = self.curves.get(name or "")
        if curve is None or depth > 5:
            return None
        if curve.kind == "mix":
            speeds = [self.curve_speed(part, temps, depth + 1) for part in curve.of]
            # Only Max is known for sure, and only with every part known
            return max(speeds) if curve.takes_max and speeds and None not in speeds else None
        if curve.kind == "flat":
            return curve.points[0][1]
        temp = temps.get(curve.reading or "")
        return None if temp is None else curve.at(temp)

    def speed(self, fan: Fan, temps: dict[str, float]) -> float | None:
        """How fast this profile asks the fan to run at these temperatures, in percent."""
        base = fan.manual if fan.manual is not None else self.curve_speed(fan.curve, temps)
        return None if base is None else min(100.0, max(fan.minimum, base + fan.offset, 0.0))

    def least(self, fan: Fan) -> float | None:
        """The slowest this profile ever asks the fan to run. None when its curve can't be read."""
        if fan.manual is not None:
            base = fan.manual
        else:
            leaves = self.leaves(fan.curve)
            if not leaves or any(not leaf.points for leaf in leaves):
                return None
            base = min(p for leaf in leaves for _, p in leaf.points)
        return min(100.0, max(fan.minimum, base + fan.offset, 0.0))

    def best(self, curve: Curve, at: float) -> float | None:
        """How fast the fastest fan (no pump: that moves no air) on a curve runs, at least, when the curve's temperature is at,
        with the fan's own Offset and Minimum. None where the curve doesn't say, or reaches its fans
        only through a mix that isn't the highest of its parts: then they can run slower."""
        base = curve.at_least(at)
        speeds = [min(100.0, max(f.minimum, max(base, self.flat_part(f.curve)) + f.offset, 0.0))
                  for f in self.on(curve.name)
                  if self.reaches(f.curve, curve.name) and not PUMP.search(f.name)] if base is not None else []
        return max(speeds) if speeds else None

    def flat_part(self, name: str | None, depth: int = 0) -> float:
        """The highest flat curve in a mix that takes the highest: it never asks for less. 0 without one."""
        curve = self.curves.get(name or "")
        if curve is None or depth > 5:
            return 0.0
        if curve.kind == "flat":
            return curve.points[0][1]
        return max((self.flat_part(part, depth + 1) for part in curve.of), default=0.0) if curve.takes_max else 0.0

    def reaches(self, name: str | None, curve: str, depth: int = 0) -> bool:
        """Whether what this curve asks for is the least that name asks for: it is the curve, or the
        highest of some with it among them."""
        if name == curve:
            return True
        mix = self.curves.get(name or "")
        return mix is not None and depth <= 5 and mix.takes_max \
            and any(self.reaches(part, curve, depth + 1) for part in mix.of)

    def on(self, curve: str) -> list[Fan]:
        """The fans a curve drives, on its own or in a mix."""
        return [f for f in self.fans if any(leaf.name == curve for leaf in self.leaves(f.curve))]

    def following(self, readings: tuple[str, ...]) -> list[Curve]:
        """The curves in use that follow one of these readings."""
        found = {leaf.name: leaf for f in self.fans for leaf in self.leaves(f.curve)
                 if leaf.reading in readings}
        return list(found.values())


def parse(config: dict) -> Profile:
    """One config of the agent's answer (windows/morpheus_agent/fan_control.py, parse), with the
    answer's cpu_sensor in it."""
    fahrenheit = config.get("fahrenheit") is True
    curves = {}
    for raw in config.get("curves") or []:
        kind, points = str(raw.get("kind")), tuple((float(t), float(p)) for t, p in raw.get("points") or [])
        if fahrenheit and points:
            kind, points = "other", ()  # which unit the file's figures are in isn't known
        curves[raw["name"]] = Curve(raw["name"], kind, points,
                                    tuple(reading_of(s, config.get("cpu_sensor")) for s in raw.get("sensors") or []),
                                    tuple(raw.get("of") or ()), raw.get("max") is True)
    fans = tuple(Fan(c.get("name") or "a fan", c.get("id") or "", c.get("curve"), c.get("manual"),
                     float(c.get("offset") or 0), float(c.get("minimum") or 0), c.get("rpm_sensor"))
                 for c in config.get("controls") or [])
    # One speed at every temperature: to the check and the watch the same as a speed set by hand
    fans = tuple(replace(f, curve=None, manual=curves[f.curve].points[0][1])
                 if f.manual is None and f.curve in curves and curves[f.curve].kind == "flat" else f for f in fans)
    return Profile(fans, curves, config.get("shows_fahrenheit") is True)


def fingerprint(config: dict) -> str:
    """The same for the same fans on the same curves, however often Fan Control saves the file.
    Which fan's speed APEX sees isn't part of it: LibreHardwareMonitor can be closed for a while."""
    what = {"fahrenheit": config.get("fahrenheit") is True,  # whether the figures can be used at all
            "curves": sorted(config.get("curves") or [], key=lambda c: c["name"]),
            "controls": [{k: v for k, v in c.items() if k != "rpm_sensor"}
                         for c in config.get("controls") or []]}
    return hashlib.sha256(json.dumps(what, sort_keys=True).encode()).hexdigest()[:16]


# ── Changes ───────────────────────────────────────────────────────
# A change is a plain dict, kept in the check's state:
#   how:   move, add, load_speed, max_speed, offset, full or none
#   curve, fans: whose; at: °C; from, to: percent; also: later or earlier points to change with it
#   load, idle: [from, to] in °C, where an end of a curve with only two has to come earlier with it

def up(value: float) -> int:
    return int(min(100, -(-value // 5) * 5))


def _edit(curve: Curve, at: float, to: int, lower: bool) -> dict | None:
    """The point to move or add on a graph so that it gives to at that whole degree, and the points
    that must go along so the curve never falls as it gets hotter. A point close by is moved when
    moving it does that, and never the wrong way: a raise only ever raises, and nothing is lowered by
    more than MAX_DROP. None when it can't be said that way."""
    near = [p for p in curve.points if (at <= p[0] <= at + NEAR and to < p[1] <= to + MAX_DROP
                                        if lower else at - NEAR <= p[0] <= at and p[1] < to)]
    if near:
        where, now = min(near, key=lambda p: abs(p[0] - at))
    else:
        where = at
        now = curve.at(where)
        if any(t == where for t, _ in curve.points) or (now <= to if lower else now >= to):
            return None
    also = [{"at": t, "from": p} for t, p in curve.points
            if t != where and (t < where and p > to if lower else t > where and p < to)]
    if lower and any(p["from"] - to > MAX_DROP for p in also):
        return None
    return {"how": "move" if near else "add", "curve": curve.name, "at": where,
            "from": round(now, 1), "to": to, **({"also": also} if also else {})}


def raised(profile: Profile, curve: Curve, at: float, to: float) -> dict | None:
    """The change that makes a curve give at least to percent (its own figure, before a fan's Offset)
    at a temperature; None when it does already."""
    to, fans = up(to), [f.name for f in profile.on(curve.name)]
    at = float(math.floor(at))  # a point has a whole degree, and the one before comes no later than asked
    now = curve.at(at)
    if now is not None and now >= to - 1:
        return None
    if curve.kind in ("graph", "linear") and now is not None:
        if curve.kind == "linear":
            # A line has two ends only: its maximum comes earlier, or is higher
            change = {"how": "line", "curve": curve.name, "at": min(at, curve.points[-1][0]),
                      "from": curve.points[-1][1], "to": max(to, int(curve.points[-1][1])),
                      "was_at": curve.points[-1][0]}
            change |= _start(curve, change["at"])
        else:
            change = _edit(curve, at, to, lower=False)
        return change and change | {"fans": fans}
    if curve.kind in ("trigger", "auto"):
        load, fast = curve.points[1]
        if fast < to:
            change = {"how": "load_speed" if curve.kind == "trigger" else "max_speed",
                      "curve": curve.name, "from": fast, "to": to, "fans": fans}
            # More speed from a later temperature on is none at this one
            return change | ({"load": [load, at], **_start(curve, at)} if load > at else {})
        earlier = math.floor(min(load - 5, at))
        return {"how": "load_temp", "curve": curve.name, "from": load, "to": earlier, "fans": fans,
                **_start(curve, earlier)}
    return None


def _start(curve: Curve, end: float) -> dict:
    """What its lower temperature has to become when the upper one comes down to end: it stays
    under it."""
    idle = curve.points[0][0]
    return {"idle": [idle, end - 5]} if idle >= end else {}


def more_offset(fans: list[Fan], step: int) -> dict:
    """For fans whose curve can't be told what to do: each one's own Offset lifts the whole of it,
    from where that fan has it now."""
    return {"how": "offset", "fans": [f.name for f in fans], "from": fans[0].offset,
            "to": fans[0].offset + step, "each": [[f.name, f.offset, f.offset + step] for f in fans]}


def lowered(profile: Profile, curve: Curve, at: float, to: float) -> dict | None:
    """The change that slows a curve's fans at a temperature, or None when nothing may be slowed:
    only a graph that drives its fans directly, follows a temperature APEX sees, and moves no
    water; at most MAX_DROP at once. No fan on it ends under to or FLOOR, its own Offset counted."""
    at = float(math.ceil(at))  # a point has a whole degree, and the next one up is the safe one
    fans, now = profile.on(curve.name), curve.at(at)
    if curve.kind != "graph" or now is None or curve.reading is None or not fans \
            or any(f.curve != curve.name or PUMP.search(f.name) for f in fans) \
            or PUMP.search(curve.name):
        return None
    least = max(max(to, FLOOR) - f.offset for f in fans)
    new = up(max(least, now - MAX_DROP, 0))
    if now - new < 5 or all(f.minimum >= now + f.offset - 1 for f in fans):  # its Minimum holds it up
        return None
    change = _edit(curve, at, new, lower=True)
    return None if change is None or change["from"] - new < 5 \
        else change | {"fans": [f.name for f in fans], "lower": True}


def kept(change: dict, profile: Profile) -> bool:
    """Whether a config now has the change in it, whoever made it and however."""
    if change["how"] == "offset":
        least: dict[str, float] = {}
        for f in profile.fans:
            least[f.name] = min(f.offset, least.get(f.name, f.offset))
        return all(name in least and least[name] >= to - 1 for name, _, to in change["each"])
    curve = profile.curves.get(change.get("curve") or "")
    if curve is None or not curve.points:
        return False
    if change["how"] in ("load_speed", "max_speed"):
        return curve.points[-1][1] >= change["to"] - 1 \
            and ("load" not in change or curve.points[-1][0] <= change["load"][1])
    if change["how"] == "load_temp":
        return curve.points[-1][0] <= change["to"]
    if "at" not in change or (speed := curve.at(change["at"])) is None:
        return False
    return speed <= change["to"] + 2 if change.get("lower") else speed >= change["to"] - 2


def _list(names: list[str]) -> str:
    names = list(dict.fromkeys(names))
    return ", ".join(names[:6]) + (f" and {len(names) - 6} more" if len(names) > 6 else "")


def degrees(celsius: float, shows_f: bool) -> str:
    """A temperature to type in Fan Control, with its °F where that is what its window takes."""
    return f"{number(celsius)}°C" + (f" ({number(round(celsius * 9 / 5 + 32, 1))}°F)" if shows_f else "")


def words(change: dict) -> str:
    """One change, as what to do in Fan Control."""
    n, how = number, change["how"]

    def t(celsius: float) -> str:
        return degrees(celsius, bool(change.get("shows_f")))
    if how == "offset":
        groups: dict[tuple, list[str]] = {}
        for name, was, to in change["each"]:
            groups.setdefault((was, to), []).append(name)
        text = "; ".join(f"on the card of {_list(names)}, set Offset from {n(was)}% to {n(to)}%"
                         for (was, to), names in groups.items())
        return text[0].upper() + text[1:] + (" (its curve alone can't be used for this, and Offset lifts all of it)")
    if how in ("full", "none"):
        return change["text"]
    who = f"Curve \"{change['curve']}\" ({_list(change['fans'])}): "
    if how in ("load_speed", "max_speed", "load_temp", "line"):
        speed = f"from {n(change['from'])}% to {n(change['to'])}%"
        temps = {"load_temp": [change["from"], change["to"]], "line": [change.get("was_at"), change.get("at")]}
        load, idle = change.get("load") or temps.get(how), change.get("idle")
        low, top = ("min.", "max.") if how == "line" else ("idle", "load")
        said = [f"the {name} temperature from {t(was)} to {t(to)}"
                for name, (was, to) in ((low, idle or (0, 0)), (top, load or (0, 0))) if was != to]
        if how != "load_temp":
            said.append({"load_speed": "the load fan speed ", "max_speed": "the max. fan speed ",
                         "line": "the max. speed "}[how] + speed)
        return who + "set " + (", ".join(said[:-1]) + " and " if said[1:] else "") + said[-1]
    if how == "move":
        text = f"move the point at {t(change['at'])} from {n(change['from'])}% to {n(change['to'])}%"
    else:
        text = (f"add a point at {t(change['at'])} with {n(change['to'])}% (the curve gives "
                f"{n(change['from'])}% there now)")
    if also := change.get("also"):
        text += ", and " + " and ".join(
            f"the one at {t(p['at'])} from {n(p['from'])}% to {n(change['to'])}%" for p in also)
    return who + text
