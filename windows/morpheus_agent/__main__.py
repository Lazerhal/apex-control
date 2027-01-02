"""Running the agent by hand, for setup and tests (the service itself: ../morpheus_service.py).

    py -m morpheus_agent check            reads the settings, the key and LibreHardwareMonitor,
                                          and prints what it would send (sends nothing)
    py -m morpheus_agent check --send     the same, then sends one round to APEX
    py -m morpheus_agent run              runs the agent in this window until Ctrl+C

--config names the settings file (default: MORPHEUS_CONFIG, else
C:\\ProgramData\\APEX\\Morpheus\\morpheus.json).
"""
import argparse
import json
import os
import sys
from pathlib import Path

from . import VERSION, fan_control
from .actions import choices
from .agent import Agent, setup_logging
from .apex import ApexError
from .config import ConfigError, load

DEFAULT_CONFIG = r"C:\ProgramData\APEX\Morpheus\morpheus.json"


def config_path(given: str | None) -> Path:
    return Path(given or os.environ.get("MORPHEUS_CONFIG") or DEFAULT_CONFIG)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="morpheus_agent", description=f"APEX Morpheus {VERSION}")
    parser.add_argument("command", choices=("check", "run"))
    parser.add_argument("--config", help="the settings file")
    parser.add_argument("--send", action="store_true", help="check: also send one round to APEX")
    args = parser.parse_args(argv)
    try:
        cfg = load(config_path(args.config))
    except ConfigError as e:
        print(f"Settings: {e}", file=sys.stderr)
        return 2
    agent = Agent(cfg)
    if args.command == "check":
        readings, problems = agent.readings()
        print(f"Settings OK. Listening would be on {cfg.listen_host}:{cfg.listen_port}.")
        print("Allowed actions:", json.dumps(choices(cfg), indent=2))
        for problem in problems:
            print(f"Problem: {problem}")
        print(f"{len(readings)} readings:")
        for name, value in readings:
            print(f"  {name} = {value}")
        if cfg.fan_configs:
            print("Fan Control configs, as read for APEX's fan check (nothing is changed):")
            for name, config in agent.fans()["configs"].items():
                print("\n".join(fan_control.in_words(name, config)))
        if args.send:
            try:
                print(f"APEX stored {agent.apex.send_readings(readings)} readings.")
            except ApexError as e:
                print(f"Sending failed: {e}", file=sys.stderr)
                return 1
        return 1 if problems else 0
    setup_logging(cfg)
    try:
        agent.serve()
    except KeyboardInterrupt:
        agent.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
