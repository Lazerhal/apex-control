"""The four machine modes (master plan, Stage 3): Normal, Quiet Build, Covert and High
Performance. A mode is a short list of the Windows agent's own actions (src/machine/morpheus.py
ACTIONS), done in order: the power plan, then when the display turns off, then the Fan Control
config, then the OpenRGB profile.

A mode adds nothing to what the agent may do. Every step is one of its allowed actions, with a
value its own settings file must list (the power plans' names are the ones in
windows/morpheus_agent/morpheus.example.json); anything else the agent refuses.

Fans and lights: each mode names a Fan Control config and an OpenRGB profile after itself
(quiet_build, covert_sleep...). They are the mode's "extra" steps: one joins the mode once the
agent's settings list that name (its fan_control.configs or openrgb.profiles, shown by its
/health), and until then the mode runs without it and says so. So a mode works before Fan Control
and OpenRGB are set up, and a missing fan config never turns the whole mode down. The power plan
and the display timeout are always in; a value the agent lacks for them turns the mode down.

The cooler's LCD is not on the agent's allowlist; adding it needs Hunter's OK.
"""
from dataclasses import dataclass
from typing import Any

# The steps a mode may leave out, in the order they run after the power plan and display
EXTRA_ACTIONS = ("fan_config", "rgb_profile")


@dataclass(frozen=True)
class Mode:
    name: str
    label: str
    about: str
    power_plan: str
    display_timeout: int  # minutes; 0 is never
    fan_config: str | None = None  # a config named in the agent's fan_control.configs
    rgb_profile: str | None = None  # a profile listed in the agent's openrgb.profiles

    def base_steps(self) -> list[dict]:
        """The steps every switch to this mode runs."""
        return [{"action": "power_plan", "value": self.power_plan},
                {"action": "display_timeout", "value": self.display_timeout}]

    def extra_steps(self) -> list[dict]:
        """The fan and light steps, each run only when the agent's settings list its name."""
        steps = []
        if self.fan_config is not None:
            steps.append({"action": "fan_config", "value": self.fan_config})
        if self.rgb_profile is not None:
            steps.append({"action": "rgb_profile", "value": self.rgb_profile})
        return steps

    def all_steps(self) -> list[dict]:
        """Every step the mode can run, in order, as when everything is set up."""
        return self.base_steps() + self.extra_steps()

    def steps(self, choices: Any = None) -> list[dict]:
        """The steps a switch runs now, in order: the base steps, then each extra step whose
        value the agent's choices (its /health) list. With no choices (the agent not reached),
        the base steps only: nothing is sent that the agent might not have."""
        return self.base_steps() + [s for s in self.extra_steps() if is_set_up(choices, s)]

    def left_out(self, choices: Any = None) -> list[dict]:
        """The extra steps a switch leaves out now, because the agent's settings don't list them."""
        return [s for s in self.extra_steps() if not is_set_up(choices, s)]

    def allows(self, steps: Any) -> bool:
        """Whether a request's steps are this mode's own: the base steps, then any of the extra
        steps in their order. Anything else (another value, another order, a step of its own)
        is not this mode."""
        if not isinstance(steps, list):
            return False
        base = self.base_steps()
        if steps[:len(base)] != base:
            return False
        rest = steps[len(base):]
        return rest == [s for s in self.extra_steps() if s in rest]

    def as_dict(self, choices: Any = None, known: bool = False) -> dict:
        """known: whether choices are the agent's (it answered). Unknown, set_up is None."""
        return {"name": self.name, "label": self.label, "about": self.about,
                "steps": self.steps(choices),
                "extras": [{**s, "set_up": is_set_up(choices, s) if known else None}
                           for s in self.extra_steps()]}


def is_set_up(choices: Any, step: dict) -> bool:
    """Whether the agent's choices list this step's value."""
    listed = choices.get(step["action"]) if isinstance(choices, dict) else None
    return isinstance(listed, list) and step["value"] in listed


MODES = {mode.name: mode for mode in (
    Mode("normal", "Normal",
         "Everyday use: balanced power, the display off after 15 minutes, everyday fans and "
         "lights.",
         power_plan="balanced", display_timeout=15, fan_config="normal", rgb_profile="normal"),
    Mode("quiet_build", "Quiet Build",
         "Builds and local models run while the room stays quiet: balanced power, the display off "
         "after 10 minutes, quiet fans, soft lights.",
         power_plan="balanced", display_timeout=10, fan_config="quiet_build",
         rgb_profile="quiet_build"),
    # Shown as Covert, not Covert Sleep, so its name doesn't suggest the PC sleeps (it never
    # should: the never-sleep guard). Its name stays covert_sleep: the saved requests, the
    # agent's fan config and OpenRGB profile, and morpheus.json all use it
    Mode("covert_sleep", "Covert",
         "Overnight, with the PC awake: the power saver plan, the display off after a minute, "
         "slow fans and the lights off.",
         power_plan="power_saver", display_timeout=1, fan_config="covert_sleep",
         rgb_profile="covert_sleep"),
    Mode("high_performance", "High Performance",
         "Gaming and heavy batches: the high performance plan, the display off after 30 minutes, "
         "fans ready for the heat.",
         power_plan="high_performance", display_timeout=30, fan_config="high_performance",
         rgb_profile="high_performance"),
)}

# Other words Austin takes for a mode: /mode quiet, /mode covert, /mode high
ALIASES = {"quiet": "quiet_build", "build": "quiet_build", "covert": "covert_sleep",
           "sleep": "covert_sleep", "high": "high_performance", "performance": "high_performance",
           "perf": "high_performance"}


def find(word: str) -> Mode | None:
    """The mode a word names: its name, its label in any case, or one of ALIASES."""
    key = word.strip().lower().replace(" ", "_").replace("-", "_")
    return MODES.get(ALIASES.get(key, key))
