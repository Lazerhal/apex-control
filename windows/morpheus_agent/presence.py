"""Whether Hunter is gaming: a program from the games list is running.

While one is, the agent holds the GPU ("gaming", 3 minutes, renewed every 30 seconds), so the GPU
broker in APEX keeps every local model job off the GPU. When the game ends the hold runs out on
its own within 3 minutes. "In use" (someone at the keyboard) isn't read: a Windows service can't
see the signed-in user's keyboard and mouse.
"""
import csv
import io
import subprocess
import sys

from .actions import decode_output

HOLD_MINUTES = 3
# How often the hold is renewed, on its own timer apart from the readings. With tasklist's 20
# seconds and APEX's 10, a renewal after one failed call still comes well before 3 minutes
EVERY_SECONDS = 30
TASKLIST_SECONDS = 20
# The longest a renewal waits for APEX in all (apex.DEADLINE: the call is cut off then)
CALL_SECONDS = 10


def running_programs() -> set[str] | None:
    """The names of the programs running now, lower case (tasklist; nothing off Windows). None
    when tasklist failed: not knowing is not "no game"."""
    if sys.platform != "win32":
        return set()
    try:
        done = subprocess.run(["tasklist", "/fo", "csv", "/nh"], capture_output=True,
                              timeout=TASKLIST_SECONDS,
                              shell=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired):
        return None
    if done.returncode != 0:
        return None
    # Read like every other Windows tool's output: redirected, tasklist may write UTF-16
    return parse_tasklist(decode_output(done.stdout or b""))


def parse_tasklist(text: str) -> set[str]:
    return {row[0].strip().lower() for row in csv.reader(io.StringIO(text)) if row and row[0].strip()}


def game_running(games: tuple[str, ...], running: set[str]) -> str | None:
    """The first game on the list that runs, or None."""
    return next((game for game in games if game in running), None)
