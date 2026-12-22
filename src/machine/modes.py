"""The four machine modes (master plan, Stage 3): Normal, Quiet Build, Covert Sleep and High
Performance. A mode is a short list of the Windows agent's own actions (src/machine/morpheus.py
ACTIONS), done in order: the power plan, then when the display turns off, then, once they are set
up, the Fan Control config and the OpenRGB profile.

A mode adds nothing to what the agent may do. Every step is one of its allowed actions, with a
value its own settings file must list (the power plans' names are the ones in
windows/morpheus_agent/morpheus.example.json); anything else the agent refuses.

Fans and lights come later in Stage 3: a mode's fan_config and rgb_profile stay None until Hunter
has made the Fan Control configs and OpenRGB profiles on Windows. Fill them in here then, and the
steps include them. The cooler's LCD is not on the agent's allowlist; adding it needs Hunter's OK.
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class Mode:
    name: str
    label: str
    about: str
    power_plan: str
    display_timeout: int  # minutes; 0 is never
    fan_config: str | None = None  # a config named in the agent's fan_control.configs
    rgb_profile: str | None = None  # a profile listed in the agent's openrgb.profiles

    def steps(self) -> list[dict]:
        """The agent's actions for this mode, in the order they are done."""
        steps = [{"action": "power_plan", "value": self.power_plan},
                 {"action": "display_timeout", "value": self.display_timeout}]
        if self.fan_config is not None:
            steps.append({"action": "fan_config", "value": self.fan_config})
        if self.rgb_profile is not None:
            steps.append({"action": "rgb_profile", "value": self.rgb_profile})
        return steps

    def as_dict(self) -> dict:
        return {"name": self.name, "label": self.label, "about": self.about,
                "steps": self.steps()}


MODES = {mode.name: mode for mode in (
    Mode("normal", "Normal", "Everyday use: balanced power, the display off after 15 minutes.",
         power_plan="balanced", display_timeout=15),
    Mode("quiet_build", "Quiet Build",
         "Builds and local models run while the room stays quiet: balanced power, the display off "
         "after 10 minutes. A quiet fan config joins it once Fan Control is set up.",
         power_plan="balanced", display_timeout=10),
    Mode("covert_sleep", "Covert Sleep",
         "Overnight: the power saver plan and the display off after a minute. Dark lights and slow "
         "fans join it once OpenRGB and Fan Control are set up.",
         power_plan="power_saver", display_timeout=1),
    Mode("high_performance", "High Performance",
         "Gaming and heavy batches: the high performance plan, the display off after 30 minutes.",
         power_plan="high_performance", display_timeout=30),
)}

# Other words Austin takes for a mode: /mode quiet, /mode covert, /mode high
ALIASES = {"quiet": "quiet_build", "build": "quiet_build", "covert": "covert_sleep",
           "sleep": "covert_sleep", "high": "high_performance", "performance": "high_performance",
           "perf": "high_performance"}


def find(word: str) -> Mode | None:
    """The mode a word names: its name, its label in any case, or one of ALIASES."""
    key = word.strip().lower().replace(" ", "_").replace("-", "_")
    return MODES.get(ALIASES.get(key, key))


def missing_choices(mode: Mode, choices: dict | None) -> list[str]:
    """The steps of a mode that the agent's settings, as its /health lists them, don't allow:
    empty when they all fit, or when the agent's choices are not known."""
    if not isinstance(choices, dict):
        return []
    missing = []
    for step in mode.steps():
        allowed = choices.get(step["action"])
        if step["action"] == "display_timeout":
            # Allowed only inside a range the agent states; no range means it takes none
            low = allowed.get("min") if isinstance(allowed, dict) else None
            high = allowed.get("max") if isinstance(allowed, dict) else None
            if not (isinstance(low, int) and isinstance(high, int)):
                missing.append(f"display_timeout {step['value']} (the agent lists no range)")
            elif not low <= step["value"] <= high:
                missing.append(f"display_timeout {step['value']} (the agent allows {low} to "
                               f"{high})")
        elif not isinstance(allowed, list) or step["value"] not in allowed:
            missing.append(f"{step['action']} {step['value']}")
    return missing
