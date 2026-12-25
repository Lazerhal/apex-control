"""Checks every 20 minutes that APEX is running, and tells Hunter through Austin if it is not.

    .venv/bin/python -m src.supervisor            # one round, as the timer runs it
    .venv/bin/python -m src.supervisor --dry-run  # print the problems; send and save nothing

A plain script, no AI. It looks, and changes nothing but one thing: once SENTINEL_RESTART is on,
a stuck API, bot, dashboard or Forge worker is restarted (src/sentinel.py). It checks that

- the services run and don't keep restarting;
- the API, the dashboard, the model router, Langfuse and Hermes answer;
- Claude Code is running in Forge's and Remote Control's tmux sessions. systemd can't tell: both
  units stay "active" after it has exited;
- Forge isn't waiting on a question nobody answered, and Remote Control is connected (as far as
  their screens show);
- no change request is stuck in the queue or in a build;
- scheduled jobs run, and the last run of each went well;
- last night's backup worked, and its encrypted off-site copy reached Google Drive (once that
  is installed, infra/backup).

It sends one message when a problem starts, one a day while it lasts, and one when it is over. It
talks to Telegram itself, with Austin's token, so it also works when the bot, the API or the
database is down. Names and times go into a message, never screen contents or error output.
"""
import argparse
import asyncio
import hashlib
import json
import logging
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import asyncpg
import httpx

from src import log_safety, sentinel
from src.config import get_settings
from src.forge_worker.runner import run_command
from src.hermes import HERMES_URL
from src.llm import LITELLM_URL
from src.scheduler.jobs import HEARTBEAT

logger = logging.getLogger(__name__)

SERVICES = {
    "apex-api": "The API", "apex-bot": "Austin", "apex-dashboard": "The dashboard",
    "apex-forge-worker": "The Forge worker", "apex-forge": "Forge", "apex-rc": "Remote Control",
    "cloudflared": "The Cloudflare tunnel", "apex-backup.timer": "The backup timer",
    "apex-heartbeat.timer": "The heartbeat timer",
    "apex-ollama.socket": "The model router's way to Ollama",
}
PAGES = {"The API": sentinel.PAGES["apex-api"], "The dashboard": sentinel.PAGES["apex-dashboard"],
         "The model router (LiteLLM)": f"{LITELLM_URL}/health/liveliness",
         "The model call charts (Langfuse)":
             "http://127.0.0.1:3900/api/public/health?failIfDatabaseUnavailable=true",
         "Hermes": f"{HERMES_URL}/health"}
SCREENS = {"apex-forge": "Forge", "apex-rc": "Remote Control"}

BACKUP_FOLDER = Path("/mnt/f/APEX-backups")
# Written by infra/backup/apex-backup-offsite after each run: only names, sizes and times
OFFSITE_STATUS = Path("/var/lib/apex-backup/offsite.json")
# How the names of each check's problems start
PROBLEMS_OF = {"services": ("service:", "restarts:"), "pages": ("page:",),
               "screens": ("screen:", "question:"), "backup": ("backup",), "off-site backup": ("offsite",),
               "requests": ("database", "building:", "queue", "scheduler", "job:")}

STATE_FILE = Path.home() / ".local/state/apex/supervisor.json"
COMMAND_TIMEOUT = 20
RECHECK_SECONDS = 60       # a deploy or a restart is over by then
RESTARTS_ALLOWED = 3       # between two rounds
REMIND_SECONDS = 24 * 3600
SENTINEL_LINES_KEPT = 8    # of ~250 characters each, while Telegram does not answer
BACKUP_MAX_HOURS = 26      # it runs every night at 3
BACKUP_READ_TRIES = 4      # the F: drive's short failures pass within seconds
BACKUP_READ_WAIT = 5
OFFSITE_MAX_HOURS = 27     # it starts after the 3:00 dump and may take a while
QUEUED_MAX_MINUTES = 30    # with nothing building
BUILDING_MAX_MINUTES = 90  # a build may take 45, plus npm ci, the push and the PR
HEARTBEAT_MAX_MINUTES = 15  # the scheduler's own heartbeat job runs every 10
JOB_TROUBLE = {"failed": "failed", "missed": "missed its last run",
               "interrupted": "was cut off when the API stopped"}

# A menu of numbered answers in Claude Code, with the few lines above it that ask the question
QUESTION = re.compile(r"(?:^.*\n){0,8}^\W*❯\s*\d+\.\s.*$", re.MULTILINE)
DISCONNECTED = re.compile(r"reconnecting|disconnected", re.IGNORECASE)


# Each check returns {name of the problem: what to tell Hunter}. The name stays the same for as
# long as the problem lasts; the text may change (a number of minutes).

async def check_services(previous: dict, seen: dict) -> dict[str, str]:
    result = await run_command(
        ["systemctl", "show", "-p", "Id,ActiveState,NRestarts", *SERVICES], cwd="/",
        timeout=COMMAND_TIMEOUT)
    if not result.ok:
        raise RuntimeError("no answer from systemctl")
    units = {}
    for block in result.out.split("\n\n"):
        values = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        units[values.get("Id", "").removesuffix(".service")] = values
    problems, restarts, states = {}, {}, {}
    for unit, label in SERVICES.items():
        values = units.get(unit, {})
        state = states[unit] = values.get("ActiveState", "unknown")
        if state != "active":
            problems[f"service:{unit}"] = f"{label} is not running ({unit}: {state})"
        count = values.get("NRestarts", "")
        restarts[unit] = int(count) if count.isdigit() else 0
        # The count starts again at 0 when someone starts the service by hand
        # or after a boot
        before = (previous.get("restarts") or {}).get(unit, restarts[unit])
        if restarts[unit] < before:
            before = 0
        if restarts[unit] - before >= RESTARTS_ALLOWED:
            problems[f"restarts:{unit}"] = (
                f"{label} restarted {restarts[unit] - before} times since the last check ({unit})")
    seen["restarts"] = restarts
    seen["states"] = states  # for Sentinel, this round only
    return problems


async def check_pages() -> dict[str, str]:
    problems = {}
    async with httpx.AsyncClient(timeout=COMMAND_TIMEOUT, trust_env=False) as client:
        for label, url in PAGES.items():
            try:
                code = (await client.get(url)).status_code
                trouble = None if code < 400 else f"answers with an error ({code})"
            except httpx.HTTPError:
                trouble = "does not answer"
            if trouble:
                problems[f"page:{url}"] = f"{label} {trouble}"
    return problems


async def check_screens(previous: dict, seen: dict) -> dict[str, str]:
    problems = {}
    for name, label in SCREENS.items():
        shown = await run_command(["tmux", "-L", name, "capture-pane", "-p", "-t", name], cwd="/",
                                  timeout=COMMAND_TIMEOUT)
        if not shown.ok:
            problems[f"screen:{name}"] = (f"{label} has stopped: Claude Code is not running in its "
                                          f"tmux session ({name})")
        elif name == "apex-rc" and DISCONNECTED.search(shown.out.strip().split("\n")[0]):
            # Its first line is the status; session titles come further down
            problems[f"screen:{name}"] = f"{label} is not connected. After an outage, restart {name}"
        elif name == "apex-forge" and (question := QUESTION.search(shown.out)):
            # Only a fingerprint of the question is kept. Hunter may be answering right now, so it
            # counts once the same question was there a round earlier
            mark = hashlib.sha256(question[0].encode()).hexdigest()
            seen["question"] = mark
            if previous.get("question") == mark:
                problems[f"question:{mark}"] = f"{label} is waiting for an answer to a question"
    return problems


async def check_requests(database_url: str, previous: dict, seen: dict) -> dict[str, str]:
    """The queue and the scheduled jobs. This is also the check that the database answers."""
    url = re.sub(r"^postgres(ql)?(\+\w+)?://", "postgresql://", database_url)
    try:
        connection = await asyncpg.connect(url, timeout=COMMAND_TIMEOUT, command_timeout=COMMAND_TIMEOUT)
        try:
            # The worker leaves the queued requests of a deleted project alone
            rows = await connection.fetch(
                "SELECT r.key, r.status, "
                "(extract(epoch FROM now() - r.updated_at) / 60)::int AS minutes "
                "FROM change_requests r JOIN projects p ON p.id = r.project_id "
                "WHERE r.status = 'building' OR (r.status = 'queued' AND p.deleted_at IS NULL) "
                "ORDER BY r.created_at")
            # While APEX is paused (/pause) the queue waits on purpose
            paused = bool(await connection.fetchval(
                "SELECT paused FROM control_state WHERE id = 1"))
            jobs = await connection.fetch(
                "SELECT apscheduler_id AS id, name, last_result, "
                "(extract(epoch FROM now() - coalesce(last_run, created_at)) / 60)::int AS minutes "
                "FROM jobs_registry ORDER BY name")
        finally:
            await connection.close(timeout=COMMAND_TIMEOUT)
    except (OSError, TimeoutError, asyncpg.PostgresError, asyncpg.InterfaceError) as e:
        logger.warning("The database check failed: %s", type(e).__name__)
        return {"database": "The database does not answer"}
    problems = {}
    building = [row for row in rows if row["status"] == "building"]
    for row in building:
        if row["minutes"] >= BUILDING_MAX_MINUTES:
            problems[f"building:{row['key']}"] = (
                f"{row['key']} has been building for {row['minutes']} minutes")
    waiting = [row for row in rows if row["status"] == "queued" and row["minutes"] >= QUEUED_MAX_MINUTES]
    if waiting and not building and not paused:
        oldest = waiting[0]
        problems[f"queue:{oldest['key']}"] = (
            f"{oldest['key']} has been queued for {oldest['minutes']} minutes "
            "and nothing is being built")
    already_open = previous.get("open", {})
    beat = next((job["minutes"] for job in jobs if job["id"] == HEARTBEAT), None)
    if beat is None:
        problems["scheduler"] = "The scheduler has never started, so no scheduled jobs run"
    elif beat >= HEARTBEAT_MAX_MINUTES:
        # It counts once it was late a round earlier too: after the PC has slept, the heartbeat
        # can take up to 10 minutes to come
        seen["heartbeat_late"] = True
        if previous.get("heartbeat_late") or "scheduler" in already_open:
            problems["scheduler"] = f"The scheduler has run no jobs for {beat} minutes"
    for job in jobs:
        name = f"job:{job['id']}"
        if trouble := JOB_TROUBLE.get(job["last_result"]):
            problems[name] = f"The scheduled job \"{job['name']}\" {trouble}"
        elif job["last_result"] == "running" and name in already_open:
            problems[name] = already_open[name]["text"]  # over once this run went well
    return problems


def _newest_backup() -> float | None:
    """The time of the newest backup that is not empty, or None if there is none. Not
    Path.glob: it takes a folder it cannot read for an empty one."""
    newest = None
    with os.scandir(BACKUP_FOLDER) as entries:
        for entry in entries:
            if entry.name.startswith("apex-") and entry.name.endswith(".dump"):
                info = entry.stat()
                if info.st_size and (newest is None or info.st_mtime > newest):
                    newest = info.st_mtime
    return newest


async def newest_backup() -> float | None:
    """The F: drive in WSL sometimes fails a read for a moment ("Cannot allocate memory"):
    tried again a few times before the check counts as failed."""
    for attempt in range(1, BACKUP_READ_TRIES + 1):
        try:
            return await asyncio.to_thread(_newest_backup)
        except OSError as e:
            if attempt == BACKUP_READ_TRIES:
                raise
            logger.warning("Could not read %s (%s), trying again", BACKUP_FOLDER, type(e).__name__)
            await asyncio.sleep(BACKUP_READ_WAIT)


async def check_backup() -> dict[str, str]:
    result = await run_command(["systemctl", "show", "-p", "Result", "apex-backup"], cwd="/",
                               timeout=COMMAND_TIMEOUT)
    if not result.out.startswith("Result="):
        raise RuntimeError("no answer from systemctl")
    if result.out.strip() != "Result=success":
        return {"backup": "The last backup failed (apex-backup)"}
    # systemd forgets that at a boot, so the files themselves count too
    newest = await newest_backup()
    if newest is None:
        return {"backup": f"There is no backup in {BACKUP_FOLDER}"}
    hours = (time.time() - newest) / 3600
    if hours > BACKUP_MAX_HOURS:
        return {"backup": f"The newest backup is {hours:.0f} hours old (apex-backup)"}
    return {}


async def check_offsite() -> dict[str, str]:
    """The encrypted off-site copy (infra/backup). Says nothing until its unit is installed."""
    result = await run_command(["systemctl", "show", "-p", "LoadState", "-p", "Result",
                                "apex-backup-offsite"], cwd="/", timeout=COMMAND_TIMEOUT)
    shown = dict(line.split("=", 1) for line in result.out.splitlines() if "=" in line)
    if "LoadState" not in shown:
        raise RuntimeError("no answer from systemctl")
    if shown["LoadState"] == "not-found":
        return {}
    if shown["LoadState"] != "loaded":  # masked, or its file has an error
        return {"offsite": f"The off-site backup unit can't run (LoadState={shown['LoadState']})"}
    if shown.get("Result", "success") != "success":
        return {"offsite": "The last off-site backup failed (apex-backup-offsite)"}
    try:
        status = json.loads(await asyncio.to_thread(OFFSITE_STATUS.read_text))
    except FileNotFoundError:
        return {"offsite": "There is no off-site backup yet (apex-backup-offsite)"}
    if status.get("result") != "ok":
        return {"offsite": "The last off-site backup failed (apex-backup-offsite)"}
    finished = datetime.fromisoformat(status["finished"].replace("Z", "+00:00"))
    hours = (datetime.now(timezone.utc) - finished).total_seconds() / 3600
    if hours > OFFSITE_MAX_HOURS:
        return {"offsite": f"The newest off-site backup is {hours:.0f} hours old (apex-backup-offsite)"}
    return {}


async def find_problems(previous: dict, database_url: str) -> tuple[dict[str, str], dict]:
    """The problems now, and what the next round needs to compare with."""
    seen = {}
    checks = {"services": check_services(previous, seen), "pages": check_pages(),
              "screens": check_screens(previous, seen),
              "requests": check_requests(database_url, previous, seen),
              "backup": check_backup(), "off-site backup": check_offsite()}
    problems, unseen = {}, []
    for name, found in zip(checks, await asyncio.gather(*checks.values(), return_exceptions=True)):
        if isinstance(found, Exception):
            # One broken check must not hide what the others found, nor look like all is well
            logger.error("The check of %s failed: %s", name, type(found).__name__)
            found = {f"check:{name}": f"The supervisor could not check the {name}"}
            unseen += PROBLEMS_OF[name]
            if name == "screens" and "question" in previous:
                seen.setdefault("question", previous["question"])
        problems.update(found)
    if "database" in problems:
        unseen += ["building:", "queue", "scheduler", "job:"]
    # What can't be seen now is not over
    for name, known in previous.get("open", {}).items():
        if name.startswith(tuple(unseen)):
            problems.setdefault(name, known["text"])
    if "restarts" not in seen and "restarts" in previous:
        seen["restarts"] = previous["restarts"]
    return problems, seen


def compose(problems: dict[str, str], open_before: dict[str, dict], now: float) -> tuple[str, dict]:
    """The message to send ("" for none), and the open problems to remember once it is sent."""
    new, still, open_now = [], [], {}
    for name, text in problems.items():
        known = open_before.get(name)
        if not known:
            new.append(text)
            open_now[name] = {"text": text, "since": now, "told": now}
        elif now - known["told"] >= REMIND_SECONDS:
            since = datetime.fromtimestamp(known["since"], timezone.utc).astimezone()
            still.append(f"{text} (since {since:%b %d, %H:%M})")
            open_now[name] = {**known, "text": text, "told": now}
        else:
            open_now[name] = known
    over = [known["text"] for name, known in open_before.items() if name not in problems]
    parts = [title + "\n" + "\n".join(f"• {text}" for text in texts) for title, texts in (
        ("⚠️ APEX needs a look:", new), ("⏳ Still not fixed:", still), ("✅ Over now:", over)) if texts]
    return "\n\n".join(parts), open_now


async def send(token: str, chat_id: str, text: str) -> bool:
    """One Telegram message from Austin. The URL holds the token, so no error is logged with it."""
    try:
        async with httpx.AsyncClient(timeout=COMMAND_TIMEOUT) as client:
            response = await client.post(f"https://api.telegram.org/bot{token}/sendMessage",
                                         json={"chat_id": chat_id, "text": text[:4000]})
    except httpx.HTTPError as e:
        logger.error("Telegram could not be reached: %s", type(e).__name__)
        return False
    if response.status_code != 200:
        logger.error("Telegram refused the message (%s)", response.status_code)
    return response.status_code == 200


def load_state(path: Path) -> dict:
    """What the last round saved. Nothing if there is none or it can't be read: then every open
    problem is told again, which is better than never."""
    try:
        state = json.loads(path.read_text())
        if isinstance(state, dict) and all(
                isinstance(known, dict) and {"text", "since", "told"} <= known.keys()
                for known in state.get("open", {}).values()):
            return state
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, AttributeError):
        pass
    logger.warning("The saved state could not be read; starting afresh")
    return {}


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as file:
        try:
            json.dump(state, file)
            file.flush()
            os.replace(file.name, path)  # in one step, so a crash can't leave half a file
        except OSError:
            os.unlink(file.name)
            raise


async def run_round(state_file: Path = STATE_FILE, dry_run: bool = False) -> int:
    settings = get_settings()
    state = load_state(state_file)
    known = state.get("open", {})
    problems, seen = await find_problems(state, settings.database_url)
    first_look = set(problems)
    if any(name not in known for name in problems):
        # Something new: look twice, so a restart during a deploy is no alarm
        await asyncio.sleep(RECHECK_SECONDS)
        again, seen_again = await find_problems(state, settings.database_url)
        problems = {name: text for name, text in again.items() if name in problems or name in known}
        # Restarts between the two looks are left for the next round to count
        seen = {**seen_again, "restarts": seen.get("restarts", {})}
    for text in problems.values():
        logger.warning("%s", text)
    if not problems:
        logger.info("All is well")
    if dry_run:
        return 0

    def remember(times: dict) -> bool:
        # Before each restart: a round that is stopped halfway must not restart it again
        try:
            save_state(state_file, {**state, "sentinel": times})
            return True
        except OSError as e:
            logger.error("The state could not be saved: %s", type(e).__name__)
            return False

    # Only what both looks saw: a page that failed once is no reason to restart
    restarted, over = await sentinel.act(
        {name: text for name, text in problems.items() if name in first_look},
        seen, state, SERVICES, remember)
    seen.pop("states", None)
    # What Sentinel did in a round whose message did not get through; the newest few, so the
    # message stays within Telegram's length
    earlier = state.get("sentinel_lines")
    if isinstance(earlier, list):
        restarted = [line for line in earlier if isinstance(line, str)] + restarted
    restarted = restarted[-SENTINEL_LINES_KEPT:]
    problems = {name: text for name, text in problems.items() if name not in over}
    message, open_now = compose(problems, known, time.time())
    if restarted:
        message = "\n\n".join(filter(None, ["🔁 Sentinel:\n" + "\n".join(
            f"• {line}" for line in restarted), message]))
    # Saved first as not told: if the message fails, the next round finds the same and tries again
    untold = {**seen, "open": known, "restarts": state.get("restarts", seen.get("restarts", {})),
              "sentinel_lines": restarted}
    told = {**seen, "open": open_now}
    try:
        save_state(state_file, untold if message else told)
    except OSError as e:
        logger.error("The state could not be saved: %s", type(e).__name__)
        # Repeating itself is better than silence, for instance when the disk is full
        message = (f"{message}\n\n" if message else "") + (
            "⚠️ The supervisor can't save its state, so it repeats its messages every round")
    if not message:
        return 0
    if not await send(settings.telegram_bot_token, settings.telegram_owner_chat_id, message):
        return 1
    try:
        save_state(state_file, told)
    except OSError:
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="supervisor", description="Checks that APEX is running.")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the problems; send and save nothing")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    log_safety.install()
    return asyncio.run(run_round(dry_run=args.dry_run))


if __name__ == "__main__":
    sys.exit(main())
