"""Sentinel's restarts: the supervisor restarts a stuck APEX service itself (L4), and Austin says so.

systemd already restarts a service that crashes (Restart=always on the four below). This covers
what it can't see, or has given up on:

- a service systemd gave up on: "failed" after too many crashes in a row;
- a service that runs but is stuck: its page (the API's /health, the dashboard's login page) did
  not answer at two looks a minute apart.

Each restart is an approval request of type sentinel.restart, filed at its level. At L4 it is
done at once, and its outcome recorded: ok once the service is back within COME_BACK_SECONDS,
failed if not, which drops the type to L3: from then on Sentinel only tells Hunter. While APEX is
paused, or at any other level, it restarts nothing and says so. A service is restarted at most
once per COOLDOWN_SECONDS. Nothing happens during a deploy, nor while the database does not answer
(the request could not be filed), nor to Forge or Remote Control (a restart would end their work).

Off until SENTINEL_RESTART=true. A restart needs root: the polkit rule in
infra/polkit/50-apex-sentinel.rules lets only the supervisor's own service restart these four
services, and nothing else. The drill proves it on the live machine: it freezes the dashboard,
waits for the timer's next supervisor round, and checks that Sentinel restarted it and that it answers again. Austin
sends what Sentinel did:

    .venv/bin/python -m src.sentinel drill
"""
import argparse
import asyncio
import json
import logging
import os
import re
import signal
import sys
import time
from datetime import datetime
from pathlib import Path

import httpx

from src import approval_rules as rules
from src.config import get_settings
from src.forge_worker.runner import run_command

logger = logging.getLogger(__name__)

KIND = "sentinel.restart"
# The services Sentinel may restart, with the page that shows a stuck one (None: no page)
PAGES = {"apex-api": "http://127.0.0.1:8001/health", "apex-dashboard": "http://127.0.0.1:3000/login"}
RESTARTABLE = ("apex-api", "apex-bot", "apex-dashboard", "apex-forge-worker")
WHY = {"failed": "had stopped: systemd gave up restarting it",
       "stuck": "was running but did not answer"}

COMMAND_TIMEOUT = 20
# Longer than systemd waits for a stuck process to stop (TimeoutStopSec, 90 by default) before
# it kills it, plus the start
RESTART_TIMEOUT = 150
SETTLE_SECONDS = 10        # a service that crashes again right away does so within this
CHECK_EVERY = 5
# After this it counts as failed, which drops the level: generous, as both start in seconds
COME_BACK_SECONDS = 120
COOLDOWN_SECONDS = 6 * 3600
# No restart starts after this long: the round must end within the supervisor unit's
# TimeoutStartSec (1800), and then send Austin's message
BUDGET_SECONDS = 900
# systemctl's answer when polkit says no
NOT_ALLOWED = re.compile(r"access denied|authentication (is )?required|not authorized", re.IGNORECASE)
DEPLOY_PROGRAM = "apex-deploy"
CGROUPS = Path("/sys/fs/cgroup/system.slice")
SUPERVISOR = "apex-supervisor"
# Written by the drill: Sentinel is on for the dashboard until then, also while SENTINEL_RESTART is
# off. Only the dashboard: anyone who can write the file can already stop the dashboard, and
# Sentinel only restarts it when it is stuck
DRILL_FILE = Path.home() / ".local/state/apex/sentinel-drill.json"
DRILL_UNIT = "apex-dashboard"
DRILL_SECONDS = 2400
ROUND_WAIT_SECONDS = 1800  # the timer runs a round 20 minutes after the last one ended
DRILL_CHECK_EVERY = 10


def stuck_services(problems: dict[str, str], states: dict[str, str]) -> dict[str, str]:
    """{service: why} for what Sentinel may restart, from what this round saw itself. A problem
    carried over because its check failed this time is not enough."""
    found = {}
    for unit in RESTARTABLE:
        state = states.get(unit)
        url = PAGES.get(unit)
        if state == "failed" and f"service:{unit}" in problems:
            found[unit] = "failed"
        elif (state == "active" and url and f"page:{url}" in problems
              and "check:pages" not in problems):
            found[unit] = "stuck"
    return found


def deploy_running() -> bool:
    """Whether apex-deploy is running: it restarts the services itself, and the dashboard may
    not answer while it is being built. Any mention counts (sudo -E apex-deploy, bash
    apex-deploy): a restart left out is safer than one in the middle of a deploy."""
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            args = (entry / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue  # gone, or not ours to read
        if any(os.path.basename(arg.decode(errors="replace")) == DEPLOY_PROGRAM for arg in args):
            return True
    return False


def allowed_units() -> tuple[str, ...]:
    """What Sentinel may restart now: all four once it is on, else the dashboard during a drill."""
    if get_settings().sentinel_restart:
        return RESTARTABLE
    try:
        drill = json.loads(DRILL_FILE.read_text())
        if drill["unit"] == DRILL_UNIT and time.time() < float(drill["until"]):
            return (DRILL_UNIT,)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return ()


class Unknown(Exception):
    """systemctl did not say how the service is."""


async def unit_values(unit: str, names: str) -> dict[str, str]:
    result = await run_command(["systemctl", "show", "-p", names, unit], cwd="/",
                               timeout=COMMAND_TIMEOUT)
    values = dict(line.split("=", 1) for line in result.out.splitlines() if "=" in line)
    if not result.ok or "ActiveState" in names and "ActiveState" not in values:
        raise Unknown(unit)
    return values


async def unit_state(unit: str) -> tuple[str, int]:
    """The service's state and its automatic restarts since it was last started by hand.
    Raises Unknown when systemctl does not tell."""
    values = await unit_values(unit, "Id,ActiveState,NRestarts")
    count = values.get("NRestarts", "")
    return values["ActiveState"], int(count) if count.isdigit() else 0


async def answers(url: str | None) -> bool:
    if url is None:
        return True
    try:
        async with httpx.AsyncClient(timeout=COMMAND_TIMEOUT, trust_env=False) as client:
            return (await client.get(url)).status_code < 400
    except httpx.HTTPError:
        return False


async def came_back(unit: str) -> bool:
    """Running, not restarted by systemd since (it would have crashed again), and its page
    answers, within COME_BACK_SECONDS. Raises Unknown when systemctl did not tell at the last
    look: then it is not known to have failed."""
    await asyncio.sleep(SETTLE_SECONDS)
    deadline = time.monotonic() + COME_BACK_SECONDS
    while True:
        try:
            state, restarts = await unit_state(unit)
            unknown = None
        except Unknown as e:
            state, restarts, unknown = "unknown", 0, e
        if state == "active" and restarts == 0 and await answers(PAGES.get(unit)):
            return True
        if time.monotonic() >= deadline:
            if unknown:
                raise unknown
            return False
        await asyncio.sleep(CHECK_EVERY)


async def _locked(db, req):
    from sqlalchemy import select
    from src.db.models import ApprovalRequest
    return (await db.execute(select(ApprovalRequest).where(ApprovalRequest.id == req.id)
                             .with_for_update())).scalar_one()


async def restart(unit: str, why: str, label: str, starting=lambda: True,
                  not_run=lambda: None) -> tuple[str, bool]:
    """Files the request and, at L4, restarts the service: starting() is called right before
    systemctl, not_run() if polkit refused it. Returns the line for Austin's message and whether
    the service is back. No database session stays open during the restart: the request is
    saved first, its outcome in a session of its own."""
    from src import approvals
    from src.db.session import AsyncSessionLocal
    seen = f"{label} ({unit}) {WHY[why]}"
    async with AsyncSessionLocal() as db:
        req = await approvals.create(
            db, kind=KIND, title=f"Restart {label} ({unit})",
            description=f"{seen}. Sentinel restarts it with systemctl restart {unit}.",
            requested_by="sentinel", proposed_action={"unit": unit, "why": why})
        name = rules.key(req.number)
        if req.status != "approved":
            paused = await approvals.is_paused(db)
            await approvals.cancel(db, await _locked(db, req), "sentinel")
            because = ("APEX is paused" if paused
                       else f"its restarts wait for your OK now ({req.level})")
            return (f"{seen}. Sentinel did not restart it: {because}. To restart it yourself: "
                    f"sudo systemctl restart {unit}"), False
    try:
        if not starting():
            # Without the time saved, the next round could restart it again at once
            return (f"{seen}. Sentinel did not restart it: the supervisor can't save its state "
                    f"({name} has no result)"), False
        result = await run_command(["systemctl", "--no-ask-password", "restart", unit],
                                   cwd="/", timeout=RESTART_TIMEOUT)
        if not result.ok and NOT_ALLOWED.search(result.err + result.out):
            # Not Sentinel's failure: the root step is missing. No outcome, so no drop
            logger.error("Not allowed to restart %s: the polkit rule is not in place", unit)
            not_run()
            return (f"{seen}, but Sentinel may not restart it: the polkit rule "
                    f"(infra/polkit/50-apex-sentinel.rules) is not in place. {name} has no "
                    "result"), False
        if not result.ok:
            # A timeout too: systemd may still be stopping it. What counts is whether it is back
            logger.error("systemctl restart %s: %s", unit, result.message())
        back = await came_back(unit)
        async with AsyncSessionLocal() as db:
            await approvals.record_outcome(db, await _locked(db, req),
                                           "ok" if back else "failed", "sentinel")
    except Exception as e:
        # No outcome stored: no 6-hour wait either, so the next round looks again
        logger.error("Sentinel's restart of %s went wrong: %s", unit, type(e).__name__)
        not_run()
        return (f"{seen}. Something went wrong while Sentinel restarted it ({name} has no "
                "result): check that it runs"), False
    if back:
        return f"{seen}. Sentinel restarted it and it is back ({name})", True
    return f"{seen}. Sentinel restarted it, but it is not back ({name}): it needs a look", False


async def act(problems: dict[str, str], seen: dict, previous: dict, labels: dict[str, str],
              remember=lambda times: True) -> tuple[list[str], set[str]]:
    """Restarts what is stuck. Returns the lines for Austin's message and the problems that are
    over because their service is back. Keeps the restart times in seen["sentinel"], and has
    remember save them right before each restart."""
    began = time.monotonic()
    moment = time.time()
    last = {unit: at for unit, at in (previous.get("sentinel") or {}).items()
            if isinstance(at, (int, float)) and moment - at < COOLDOWN_SECONDS}
    seen["sentinel"] = last
    allowed = allowed_units()
    if not allowed or "database" in problems:
        return [], set()
    found = {unit: why for unit, why in stuck_services(problems, seen.get("states", {})).items()
             if unit in allowed and unit not in last}
    if not found:
        return [], set()
    from src.db.session import engine
    lines, over = [], set()
    try:
        for unit, why in found.items():
            label = labels.get(unit, unit)
            if time.monotonic() - began > BUDGET_SECONDS:
                lines.append(f"{label} ({unit}) {WHY[why]}. Sentinel had no time left this round")
                continue
            if await asyncio.to_thread(deploy_running):
                logger.info("A deploy is running: Sentinel restarts nothing")
                break

            def starting(unit=unit) -> bool:
                # Kept before the restart: a round stopped halfway must not restart it again
                last[unit] = time.time()
                return remember(dict(last)) is not False

            def not_run(unit=unit):
                # Refused by polkit: nothing was restarted, so the next round may try
                last.pop(unit, None)
                remember(dict(last))
            try:
                line, back = await restart(unit, why, label, starting, not_run)
            except Exception as e:  # filing the request failed: nothing was restarted
                logger.error("Sentinel could not file a restart of %s: %s", unit, type(e).__name__)
                line, back = (f"{label} ({unit}) {WHY[why]}. Sentinel could not file its restart "
                              "request, so it did not restart it"), False
            lines.append(line)
            if back:
                over |= {f"service:{unit}", f"page:{PAGES.get(unit)}"}
    finally:
        await engine.dispose()
    return lines, over


# ── The drill ─────────────────────────────────────────────────────

def processes(unit: str) -> list[int]:
    return [int(pid) for pid in (CGROUPS / f"{unit}.service" / "cgroup.procs").read_text().split()]


def signal_all(pids: list[int], sig: int) -> list[int]:
    """Signals each process; returns those it reached."""
    reached = []
    for pid in pids:
        try:
            os.kill(pid, sig)
            reached.append(pid)
        except OSError:  # gone, or not ours
            pass
    return reached


async def next_round(before: str) -> bool:
    """Waits until a supervisor round that started after `before` (an InvocationID) has
    ended well."""
    deadline = time.monotonic() + ROUND_WAIT_SECONDS
    while time.monotonic() < deadline:
        await asyncio.sleep(DRILL_CHECK_EVERY)
        try:
            now = await unit_values(SUPERVISOR, "ActiveState,InvocationID,Result")
        except Unknown:
            continue
        if now.get("InvocationID") != before and now["ActiveState"] == "inactive":
            return now.get("Result") == "success"
    return False


async def drill(unit: str = DRILL_UNIT) -> int:
    """Freezes the service (SIGSTOP: it keeps running but answers nothing), waits for the
    timer's next supervisor round, with Sentinel on for this service, and checks the result.
    It starts no round itself, so it needs no right to. The frozen processes are let go at the
    end whatever happened."""
    from src import supervisor
    url = PAGES[unit]
    if not await answers(url):
        print(f"{unit} does not answer now: no drill")
        return 1
    at = (supervisor.load_state(supervisor.STATE_FILE).get("sentinel") or {}).get(unit)
    if isinstance(at, (int, float)) and time.time() - at < COOLDOWN_SECONDS:
        print(f"Sentinel restarted {unit} less than {COOLDOWN_SECONDS // 3600} hours ago, so it "
              "would not restart it again yet: no drill")
        return 1
    before = await unit_values(SUPERVISOR, "ActiveState,InvocationID")
    if before["ActiveState"] != "inactive":
        print("A supervisor round is running: try again in a few minutes")
        return 1
    pids = processes(unit)
    if not pids:
        print(f"{unit} has no processes to freeze: no drill")
        return 1
    DRILL_FILE.parent.mkdir(parents=True, exist_ok=True)
    DRILL_FILE.write_text(json.dumps({"unit": unit, "until": time.time() + DRILL_SECONDS}))
    frozen = []
    try:
        print(f"{datetime.now():%H:%M:%S} Freezing {unit} ({len(pids)} processes) until the "
              "next supervisor round has run: up to 20 minutes, then about 3 more")
        frozen = signal_all(pids, signal.SIGSTOP)
        if len(frozen) != len(pids):
            print(f"Could freeze only {len(frozen)} of {len(pids)} processes: no drill")
            return 1
        # The timer's round runs in its own service, where the polkit rule lets it restart
        round_ran = await next_round(before.get("InvocationID", ""))
    finally:
        signal_all(frozen, signal.SIGCONT)  # the old processes, if they are still there
        DRILL_FILE.unlink(missing_ok=True)
    state, _ = await unit_state(unit)
    # Every frozen process gone means systemd restarted it: nothing else ends them
    restarted = set(frozen).isdisjoint(processes(unit))
    ok = round_ran and state == "active" and restarted and await answers(url)
    if not round_ran:
        print("No supervisor round ran to its end in time: is apex-supervisor.timer running?")
    print(f"{datetime.now():%H:%M:%S} {unit}: {state}, " + (
        "restarted by Sentinel and answering. Austin's message tells the rest" if ok
        else "not restarted as it should be: see journalctl -u apex-supervisor -n 30 and "
             "Austin's message"))
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m src.sentinel")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("drill", help="freeze the dashboard and check that Sentinel restarts it")
    parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    from src import log_safety
    log_safety.install()
    return asyncio.run(drill())


if __name__ == "__main__":
    sys.exit(main())
