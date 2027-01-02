"""The PC's side of the outside check: a sign of life to Cloudflare every 5 minutes.

    .venv/bin/python -m src.outside_check setup    # once: makes the check, step by step
    .venv/bin/python -m src.outside_check signal   # one signal, as the timer sends it
    .venv/bin/python -m src.outside_check test     # a test message from the check's own bot

Everything else that watches APEX runs on this PC, so none of it can tell that the PC is off. The
check in infra/outside-check runs on Hunter's Cloudflare account and hears this signal. After 15
minutes of silence it sends him a Telegram message from a bot of its own. The signal says:

- this boot's random ID, so the check can tell a restart from a shutdown that was called off;
- whether the supervisor (src/supervisor.py) is late, since nothing on the PC watches that one;
- before a shutdown Hunter asked for (/shutdown, the Machine page), that it is planned: the check
  then stays quiet for a day, in case the shutdown was called off and the PC failed right after.

The two watch each other. The check answers each signal with what is wrong with itself: its
schedule stopped, or Telegram refuses its bot. When that, or no answer at all, lasts an hour while
the internet works, Austin says so.

Only the signal goes out, and nothing can come in: no command, no address of this PC. The check's
address and key are in CONFIG, outside the repo and .env, so a typo in .env can't stop the signal,
and the signal needs nothing but Python itself. Without that file all of this does nothing.
"""
import argparse
import asyncio
import getpass
import http.client
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

CONFIG = Path.home() / ".config/apex/outside-check.json"
STATE = Path.home() / ".local/state/apex/outside-check.json"
# The supervisor saves it every round (supervisor.STATE_FILE; not imported, since that loads all of APEX)
SUPERVISOR_STATE = Path.home() / ".local/state/apex/supervisor.json"
FOLDER = Path(__file__).resolve().parent.parent / "infra/outside-check"
UNITS = ("apex-signal.service", "apex-signal.timer")

TIMEOUT = 20
SHUTDOWN_TIMEOUT = 5            # a shutdown never waits longer for the check
MISSED = 15 * 60                # no signal for this long: the PC was off, asleep or cut off
SUPERVISOR_LATE = 50 * 60       # a round starts 20 minutes after the last and may take 30
TELL_AFTER = 60 * 60
LONGEST_NOTICE = 600            # the Windows agent's own limit for a shutdown's notice
TROUBLE = {
    "schedule": "The outside check on Cloudflare has stopped looking, so nothing would tell you that the "
                "PC is off (infra/outside-check/README.md)",
    "token": "The outside check can't message you: Telegram refuses its bot's token. Run its setup again "
             "(infra/outside-check/README.md)",
    "chat": "The outside check can't message you: open its bot in Telegram and press Start",
    "telegram": "The outside check can't reach Telegram",
    "page": "The outside check can't read your public page, so it can't tell when the tunnel is down. Does "
            "the page open, and show the words in infra/outside-check/wrangler.jsonc?",
    "refused": "The outside check refuses APEX's signal, so it may say that APEX is silent. Run its setup "
               "again (infra/outside-check/README.md)",
    "config": "APEX can't read the outside check's address and key, so it sends no signal and the check will say "
              "that APEX is silent. Run its setup again (infra/outside-check/README.md)",
    "unreachable": "The outside check on Cloudflare doesn't answer, so nothing would tell you that the PC is off",
}
# While these last, the check can't say whether its other troubles are over
BLIND = ("refused", "config", "unreachable")

NODE_AT_LEAST = (22, 19)        # what the pinned Wrangler needs
SCOPES = ("account:read", "user:read", "workers:write", "workers_scripts:write")
TOKEN = re.compile(r"\d{6,}:[A-Za-z0-9_-]{30,}")
NEW_ADDRESS_WAIT = 300          # a new workers.dev address takes a few minutes to work everywhere


class CheckFailed(Exception):
    """The check didn't take it, or wasn't asked. code: one of BLIND."""

    def __init__(self, code: str, why: str):
        super().__init__(why)
        self.code = code


class SetupStopped(Exception):
    """What the setup says when it can't go on."""


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):  # the key goes to the check's own address only
        return None


def read_config() -> dict | None:
    """The check's address and key, or None while it isn't set up. Raises CheckFailed for a file
    that is there but broken: the check has heard signals, so their end must not look like success."""
    try:
        config = json.loads(CONFIG.read_text())
        url, key = config["url"], config["key"]
        if not isinstance(url, str) or not isinstance(key, str) or not key or not _safe(url):
            raise ValueError
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise CheckFailed("config", f"{CONFIG}: {type(e).__name__}") from None
    return {"url": url.rstrip("/"), "key": key}


def _safe(url: str) -> bool:
    parts = urlsplit(url)
    return bool(parts.hostname) and (parts.scheme == "https"
                                     or parts.scheme == "http" and parts.hostname == "127.0.0.1")


def post(config: dict, path: str, body: dict, timeout: float = TIMEOUT) -> dict:
    """One POST to the check. Its answer, or CheckFailed. Errors never name the address."""
    request = urllib.request.Request(
        config["url"] + path, data=json.dumps(body).encode(), method="POST",
        headers={"Authorization": f"Bearer {config['key']}", "Content-Type": "application/json",
                 # Cloudflare may turn Python's own name away as a bot's
                 "User-Agent": "apex-outside-check"})
    try:
        with urllib.request.build_opener(_NoRedirects).open(request, timeout=timeout) as response:
            answer = json.loads(response.read(10_000))
    except urllib.error.HTTPError as e:
        e.close()
        code = "refused" if e.code < 500 and e.code != 429 else "unreachable"
        raise CheckFailed(code, f"it answered {e.code}") from None
    except (OSError, ValueError, http.client.HTTPException) as e:
        # A URLError wraps what went wrong: its kind tells a name that isn't found from a refusal
        why = e.reason if isinstance(getattr(e, "reason", None), Exception) else e
        raise CheckFailed("unreachable", type(why).__name__) from None
    if not isinstance(answer, dict) or not isinstance(answer.get("trouble"), list):
        raise CheckFailed("unreachable", "not the check's answer")
    return answer


def boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


def supervisor_late(now: float | None = None, up: float | None = None) -> bool | None:
    """Whether the supervisor should have ended a round by now. Counted from the boot at the
    earliest: after a day off, its last round is a day old. None: it hasn't ended one since the
    boot, and it is too early to call that late."""
    now = time.time() if now is None else now
    up = time.clock_gettime(time.CLOCK_BOOTTIME) if up is None else up
    try:
        age = now - SUPERVISOR_STATE.stat().st_mtime
    except OSError:
        age = float("inf")
    if min(age, up) > SUPERVISOR_LATE:
        return True
    return False if age < up else None


async def announce_shutdown(seconds: object = None) -> None:
    """planned_shutdown from the API, given up after SHUTDOWN_TIMEOUT whatever it hangs on (a DNS
    lookup has no limit of its own): the shutdown's outcome must still be stored before the PC
    goes down."""
    try:
        await asyncio.wait_for(asyncio.to_thread(planned_shutdown, seconds), SHUTDOWN_TIMEOUT)
    except TimeoutError:
        logger.warning("The outside check wasn't told of the shutdown in time")


def planned_shutdown(seconds: object = None) -> None:
    """Tells the check that the PC is about to shut down because Hunter asked for it. Never
    raises: the shutdown goes on either way, and then the check just says that APEX is silent."""
    try:
        config = read_config()
        if not config:
            return
        known = isinstance(seconds, (int, float)) and not isinstance(seconds, bool)
        post(config, "/signal", {"boot": boot_id(), "shutdown_in": seconds if known else LONGEST_NOTICE},
             SHUTDOWN_TIMEOUT)
    except Exception as e:
        logger.warning("The outside check wasn't told of the shutdown: %s", type(e).__name__)


def send_signal() -> int:
    try:
        config = read_config()
        if not config:
            print("The outside check isn't set up on this PC: no signal sent")
            return 0
        answer = post(config, "/signal", {"boot": boot_id(), "supervisor_late": supervisor_late()})
        troubles, failed = _known(answer), False
    except CheckFailed as e:
        logger.error("The outside check didn't get the signal: %s", e)
        troubles, failed = [e.code], True
    for code in troubles:
        logger.warning("%s", TROUBLE[code])
    follow(troubles)
    if not failed:
        print("Signal sent" + ("" if troubles else ", and the check works"))
    return int(failed)


def _known(answer: dict) -> list[str]:
    return [code for code in answer["trouble"] if isinstance(code, str) and code in TROUBLE]


def follow(troubles: list[str], now: float | None = None) -> None:
    """Tells Hunter, through Austin, of a trouble that has lasted TELL_AFTER, and when it is over."""
    now = time.time() if now is None else now
    state = _load_state()
    known = state["open"]
    if now - state["at"] > MISSED:
        # A trouble before and after a night with the PC off didn't last all night
        state["since"] = {code: at for code, at in state["since"].items() if code in known}
    since = {code: state["since"].get(code, now) for code in troubles}
    if any(code in BLIND for code in troubles):
        # Told already: not over. Not told yet: nobody knows whether it lasts, so it starts anew
        since = {**{code: at for code, at in state["since"].items() if code in known and code not in BLIND},
                 **since}
    problems = {code: TROUBLE[code] for code in since if code in known or now - since[code] >= TELL_AFTER}
    if problems or known:
        # All of APEX's code loads here: only when there is something to compare
        from src.config import get_settings
        from src.supervisor import compose, send
        message, open_now = compose(problems, known, now)
        if message:
            settings = get_settings()
            if asyncio.run(send(settings.telegram_bot_token, settings.telegram_owner_chat_id, message)):
                known = open_now
        # Not sent (the internet is out, say): the next signal finds the same and tries again
    _save(STATE, {"at": now, "since": since, "open": known})


def _load_state() -> dict:
    try:
        state = json.loads(STATE.read_text())
        at, since, known = state["at"], state["since"], state["open"]
        if (isinstance(at, (int, float)) and all(isinstance(at, (int, float)) for at in since.values())
                and all({"text", "since", "told"} <= entry.keys() for entry in known.values())):
            return {"at": at, "since": since, "open": known}
    except FileNotFoundError:
        pass
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        logger.warning("The saved state could not be read; starting afresh")
    return {"at": 0, "since": {}, "open": {}}


def _save(path: Path, content: dict) -> None:
    """In one step, and readable by this user only."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=path.parent)  # mode 600
    try:
        with os.fdopen(handle, "w") as file:
            json.dump(content, file)
        os.replace(name, path)
    except OSError:
        os.unlink(name)
        raise


def send_test() -> int:
    try:
        config = read_config()
        if not config:
            print("The outside check isn't set up on this PC")
            return 1
        troubles = post(config, "/test", {}).get("trouble")
    except CheckFailed as e:
        print(f"{TROUBLE[e.code]} ({e})")
        return 1
    if troubles:
        print("\n".join(TROUBLE.get(str(code), str(code)) for code in troubles))
        return 1
    print("Sent. It comes from the check's own bot, not from Austin")
    return 0


# ── Setup ─────────────────────────────────────────────────────────

def find_node() -> Path:
    """A Node that Wrangler runs on: the one on PATH, or one of nvm's, newest first."""
    found = [shutil.which("node"), *sorted(
        map(str, Path.home().glob(".nvm/versions/node/v*/bin/node")), reverse=True,
        key=lambda path: [int(n) for n in re.findall(r"\d+", Path(path).parent.parent.name)])]
    for node in filter(None, found):
        try:
            shown = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=15).stdout
        except (OSError, subprocess.TimeoutExpired):
            continue
        version = tuple(int(n) for n in re.findall(r"\d+", shown)[:2])
        if version >= NODE_AT_LEAST and (Path(node).parent / "npm").exists():
            return Path(node)
    raise SetupStopped(f"Wrangler needs Node {'.'.join(map(str, NODE_AT_LEAST))} or newer, and there is none "
                       "here. Run `nvm install 22` and start the setup again. What APEX runs on stays as it is.")


def telegram(token: str, method: str, **body) -> tuple[int, dict]:
    """Telegram's answer to the check's own bot: the status (0: no answer) and its result. The
    address holds the token, so no error shows it."""
    request = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}",
                                     data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            return response.status, json.loads(response.read(100_000)).get("result") or {}
    except urllib.error.HTTPError as e:
        e.close()
        return e.code, {}
    except (OSError, ValueError, http.client.HTTPException):
        return 0, {}


def ask_token(austin: str, chat: str, keep: bool) -> str | None:
    """The new bot's token, tried out with Telegram. None: keep the one the check has."""
    print("\nThe check needs a bot of its own. In Telegram, open BotFather, send /newbot, and give it a name "
          "such as APEX Watch. Save the token it shows in Bitwarden.")
    while True:
        token = getpass.getpass("The new bot's token (nothing shows while you paste"
                                + ("; Enter keeps the one in use" if keep else "") + "): ").strip()
        if not token and keep:
            return None
        if not TOKEN.fullmatch(token):
            print("That isn't a bot token: it looks like 123456789:AbC...")
            continue
        if token.split(":")[0] == austin.split(":")[0]:
            print("That is Austin's token. It must not leave this PC: make a new bot for the check.")
            continue
        status, bot = telegram(token, "getMe")
        if status == 0:
            raise SetupStopped("Telegram can't be reached. Try again later.")
        if status != 200:
            print("Telegram doesn't know that token. Copy it from BotFather again.")
            continue
        break
    asked = False
    while (status := telegram(token, "sendChatAction", chat_id=chat, action="typing")[0]) != 200:
        if status not in (400, 403):
            raise SetupStopped("Telegram can't be reached. Try again later." if status == 0
                               else f"Telegram answered {status}. Try again later.")
        if asked:
            print("The bot still can't write to you. Is TELEGRAM_OWNER_CHAT_ID in .env your own chat?")
        input(f"Now open https://t.me/{bot.get('username')} in Telegram, press Start, and then Enter here: ")
        asked = True
    return token


def deployed_address(output: Path) -> str:
    """The address from the record Wrangler writes of what it did (one JSON object a line)."""
    try:
        lines = [json.loads(line) for line in output.read_text().splitlines() if line.strip()]
    except (OSError, ValueError):
        lines = []
    for line in reversed(lines):
        for target in line.get("targets") or [] if line.get("type") == "deploy" else []:
            url = target if "://" in target else f"https://{target}"
            if (urlsplit(url).hostname or "").endswith(".workers.dev") and _safe(url):
                return url.rstrip("/")
    raise SetupStopped("Wrangler didn't say at which address the check is.")


def setup(device: bool = False) -> int:
    from src.config import get_settings
    settings = get_settings()
    chat = str(settings.telegram_owner_chat_id)
    node = find_node()
    try:
        before = read_config()
    except CheckFailed:
        before = None  # broken: everything anew
    token = ask_token(settings.telegram_bot_token, chat, keep=before is not None)
    # One key for good: a second setup that stops halfway leaves the signal working
    key = before["key"] if before else secrets.token_hex(32)

    with tempfile.TemporaryDirectory(prefix="apex-outside-check-") as place:
        output = Path(place) / "deployed.ndjson"
        env = {name: value for name, value in os.environ.items()
               if not name.startswith(("CLOUDFLARE_", "CF_", "WRANGLER_"))}
        # A home of its own: the login made here is gone at the end, and one that another project
        # has stays as it is
        env.update(PATH=f"{node.parent}:{env.get('PATH', '/usr/bin:/bin')}", HOME=place,
                   XDG_CONFIG_HOME=place, WRANGLER_SEND_METRICS="false", WRANGLER_HIDE_BANNER="true",
                   WRANGLER_OUTPUT_FILE_PATH=str(output))

        def run(*command: str, stdin: str | None = None) -> None:
            try:
                result = subprocess.run(command, cwd=FOLDER, env=env, input=stdin, text=True)
            except OSError as e:
                raise SetupStopped(f"`{command[0]}` can't be started ({type(e).__name__}).") from None
            if result.returncode:
                raise SetupStopped(f"`{' '.join(command[:3])}` failed: see above.")

        wrangler = str(FOLDER / "node_modules/.bin/wrangler")
        print("\nGetting Wrangler, Cloudflare's own setup tool...")
        run("npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund")
        print("\nCloudflare asks in the browser whether Wrangler may change Workers on your account. That is for "
              "this setup only: it is signed out again at the end.")
        try:
            run(wrangler, "login", *(("--device",) if device else ()), "--scopes", *SCOPES)
            print("\nPutting the check on Cloudflare. The first time, Cloudflare asks for a name for your "
                  "workers.dev address: any name will do, and only APEX uses it.")
            run(wrangler, "deploy")
            address = deployed_address(output)
            run(wrangler, "secret", "bulk", stdin=json.dumps(
                {"CHAT_ID": chat, "SIGNAL_KEY": key, **({"BOT_TOKEN": token} if token else {})}))
        finally:
            subprocess.run([wrangler, "logout"], cwd=FOLDER, env=env, stdin=subprocess.DEVNULL)

    config = {"url": address, "key": key}
    print("\nSending a test message. A new address can take a few minutes to work...")
    wait_for_test(config)
    _save(CONFIG, config)
    print("The check's bot just sent you a test message in Telegram.")
    print("\nStarting the signal. This asks for your Linux password (sudo).")
    for command in (["sudo", "install", "-m", "644", "-o", "root", "-g", "root",
                     *(str(FOLDER / unit) for unit in UNITS), "/etc/systemd/system/"],
                    ["sudo", "systemctl", "daemon-reload"],
                    ["sudo", "systemctl", "enable", "--now", "apex-signal.timer"]):
        if subprocess.run(command).returncode:
            raise SetupStopped(f"`{' '.join(command[:3])}` failed. The check is ready, but gets no signal yet: "
                               "run the setup again, and press Enter at the token.")
    if why := wait_for_signal(config):
        print(f"\nEverything is set up, but the first signal didn't get through yet: {why}. The timer tries again "
              "every 5 minutes, so don't run the setup again. To see whether it gets through, in a while:\n"
              f"cd {FOLDER.parent.parent} && .venv/bin/python -m src.outside_check signal")
        return 1
    print("\nDone. APEX signals every 5 minutes, and 15 minutes of silence gets you a message.")
    return 0


def _keep_trying(attempt: Callable[[], str]) -> str:
    """Runs attempt, which says what is wrong or "", until it works or NEW_ADDRESS_WAIT is over: a
    new address can answer one call and not the next. Returns what was wrong the last time, or ""."""
    deadline = time.monotonic() + NEW_ADDRESS_WAIT
    while (why := attempt()) and time.monotonic() < deadline:
        time.sleep(10)
    return why


def _what_failed(e: CheckFailed) -> str:
    return f"the check {'refuses the key' if e.code == 'refused' else 'does not answer'} ({e})"


def wait_for_test(config: dict) -> None:
    def attempt() -> str:
        try:
            return "; ".join(TROUBLE.get(str(code), str(code)) for code in post(config, "/test", {})["trouble"])
        except CheckFailed as e:
            return _what_failed(e)
    if why := _keep_trying(attempt):
        raise SetupStopped(f"The test message didn't get through: {why}. Run the setup again in a while.")


def wait_for_signal(config: dict) -> str:
    """What is wrong if no signal got through, else "". What the check says of itself is shown."""
    def attempt() -> str:
        try:
            for code in _known(post(config, "/signal", {"boot": boot_id(), "supervisor_late": supervisor_late()})):
                logger.warning("%s", TROUBLE[code])
            return ""
        except CheckFailed as e:
            return _what_failed(e)
    return _keep_trying(attempt)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m src.outside_check",
                                     description="APEX's sign of life to the outside check.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("signal", help="send one signal, as the timer does")
    sub.add_parser("test", help="have the check send a test message")
    making = sub.add_parser("setup", help="make the check on Cloudflare, or bring it up to date")
    making.add_argument("--device", action="store_true",
                        help="sign in to Cloudflare with a code, if the browser can't reach this PC")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    from src import log_safety
    log_safety.install()
    if args.command == "signal":
        return send_signal()
    if args.command == "test":
        return send_test()
    try:
        return setup(args.device)
    except SetupStopped as e:
        print(f"\nStopped: {e}")
        return 1
    except KeyboardInterrupt:
        print("\nStopped.")
        return 1


if __name__ == "__main__":
    sys.exit(main())
