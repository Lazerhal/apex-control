"""Forge's Grok lane: Grok Build, for small jobs on apex-control. A trial (Stage 5), off until
FORGE_GROK=true.

    python -m src.forge_worker.grok          # checks the setup; asks Grok nothing and builds nothing
    python -m src.forge_worker.grok --try    # and has it make one file in a throwaway folder

It works like Forge Lite (lite.py): the worker makes the worktree, commits, pushes and opens the
PR, and Hunter merges. Nothing depends on Grok following its instructions:

- It runs in Forge Lite's bubblewrap sandbox: the system's programs, the request's worktree (its
  .git read-only) and nothing else. So none of Claude Code's settings, hooks or MCP servers, no
  .env, no other repo, and nothing of Grok's own folder (~/.grok, with the reviews' sessions).
- It keeps four tools: read_file, grep, search_replace and write. No shell, no web, no
  subagents. It reports its tools and MCP servers as it starts, and is stopped at once if there is
  any other, or if it calls one.
- Its login is this PC's Grok login without the part that renews it (login()): it ends by itself,
  and the worker refuses to publish a change that holds it.
- The worker then checks what changed (may_change, change_problem) before it commits anything.

Reviews come first: a job starts only while less than 100 - FORGE_GROK_RESERVE_PERCENT percent of
the plan's allowance for the period is used (never, if Grok does not say how much is), and at most
FORGE_GROK_JOBS_PER_WEEK start in 7 days.
Grok's review leaves out a PR that Grok wrote (src/grok_review.py).
"""
import asyncio
import json
import logging
import os
import re
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable, Callable

from src.forge_worker import lite
from src.forge_worker.runner import (MAX_SUMMARY, ClaudeRun, _spawn, cut_text, run_claude, run_command,
                                     scrub, stop)
from src.grok_guard import PEM_LINE, PRIVATE_KEY, SECRET_SHAPES, guard
from src.grok_rules import GROK_ENV

logger = logging.getLogger(__name__)

TOOLS = frozenset({"read_file", "grep", "search_replace", "write"})
# --tools keeps only those it names, but MCP's own two tools always stay, and one name that Grok
# does not know makes it keep every tool. So the rest are taken away by name too. A Grok that works
# through its background service finds files with glob in place of list_dir, takes away a tool by the
# service's own name for it, and only warns about a name it does not have
DENIED_TOOLS = (
    "list_dir", "glob", "glob_tool_call",
    "run_terminal_cmd", "web_search", "web_fetch", "x_search", "image_gen", "image_edit",
    "image_to_video", "reference_to_video", "workflow", "monitor", "send_feedback", "search_tool",
    "use_tool", "get_task_output", "kill_task", "ask_user_question", "enter_plan_mode",
    "exit_plan_mode", "todo_write", "Agent",
)
# What Grok would otherwise load from a project or a home folder made for other tools
COMPAT_OFF = {f"GROK_{vendor}_{what}_ENABLED": "false" for vendor in ("CLAUDE", "CURSOR")
              for what in ("HOOKS", "MCPS", "RULES", "AGENTS", "SKILLS", "SESSIONS")}
GROK_HOME = f"{lite.SANDBOX_HOME}/.grok"
PROMPT_FILE = "/opt/prompt.md"

START_SECONDS = 60  # until Grok has reported its tools, normally within 3 seconds
CHECK_SECONDS = 0.5
ALLOWANCE_SECONDS = 45
RENEW_SECONDS = 45  # how long Grok gets to renew its login before a job
MIN_RUN_SECONDS = 10 * 60  # a login that ends sooner than this is not started on
LOGIN_SPARE_SECONDS = 60
MAX_CHANGED_LINES = 600  # added and removed: a larger change is not a small job
MAX_DIFF = 300_000  # characters, for a few very long lines

# What it may change: Forge Lite's files (docs, and the API's simplest routes with their tests) and
# a few more that hold no safety rule and that the PR's checks test. Named one by one, for the
# reasons given in lite.py. Nothing about sign-in, approvals, money, migrations, secrets, power or
# Forge itself belongs here.
# The dashboard's pages too: the PR's checks build them. Left out are the ones about what is named
# above (approvals, costs, ventures, machine, forge, reports with its spending, and images, the layout
# and the menu, which use the login), an idea's steps that wait for an approval, removing a project,
# and Scout, where a private project's questions are asked.
PAGES = (*(f"src/dashboard/app/dashboard/{name}.tsx" for name in (
    "page", "decisions/page", "findings/page", "findings/daily-section", "findings/friction-section",
    "ideas/page", "ideas/score-section", "integrations/page", "map/page", "projects/page",
    "projects/prototype-section", "projects/[id]/page", "reports/kill-score-section",
    "reports/review-section", "reuse/page", "reuse/prompt-section", "reuse/suggestions-section",
    "tasks/page", "workflow/page")), "src/dashboard/app/dashboard/workflow/workflow.module.css", *(
    f"src/dashboard/components/{name}.tsx" for name in (
        "activity-feed", "nexus-view", "nexus-wall", "project-changes")))
CODE_FILES = (*lite.CODE_FILES, *(
    path for name in ("findings", "task_board")
    for path in (f"src/api/routers/{name}.py", f"tests/test_{name}.py")), *(
    path for name in ("event-feed", "findings", "ideas", "tasks")
    for path in (f"src/dashboard/lib/{name}.ts", f"src/dashboard/tests/{name}.test.mjs")), *PAGES)
ALLOWED_TEXT = f"docs (*.md, except CLAUDE.md and AGENTS.md) and these files: {', '.join(CODE_FILES)}"


def may_change(name: str) -> bool:
    return name in CODE_FILES or lite.may_change(name)


def holds(text: str, key: str, piece: int = 24) -> bool:
    """Whether text has the login's key in it, or a longer piece of it: also cut short, spread over
    lines or with Markdown in between, all of which publishing would put together again."""
    plain, key = (re.sub(r"[^A-Za-z0-9]", "", part) for part in (text, key))
    return any(key[at:at + piece] in plain for at in range(max(len(key) - piece, 0) + 1)) if key else False


def change_problem(diff: str, key: str) -> str | None:
    """Why this staged diff may not be published, or None: Grok's login or another credential in
    what it adds, or too large a change. Never quotes the diff."""
    if len(diff) > MAX_DIFF:
        return (f"the change's diff is over {MAX_DIFF:,} characters; nothing was committed or pushed. Queue a "
                "smaller request, or this one for Claude")
    if holds(diff, key):
        return "the changes hold Grok's login; nothing was committed or pushed. Sign Grok out and in again"
    added, changed, in_hunk = [], 0, False
    for line in diff.split("\n"):
        if line.startswith("diff --git "):
            in_hunk = False
            added.append(line)  # a file's name is published too
        elif line.startswith("@@"):
            in_hunk = True
        elif not in_hunk and re.fullmatch(r"new (file )?mode (?!100644).*", line):
            # Its tools can't make one, but a link out of the worktree would pass may_change()
            return "the changes add a link, a submodule or an executable file; nothing was committed or pushed"
        elif in_hunk and line[:1] in ("+", "-"):
            changed += 1
            if line[0] == "+":
                added.append(line[1:])
    text = "\n".join(added)
    if any(pattern.search(text) for pattern in (SECRET_SHAPES, PRIVATE_KEY, PEM_LINE)):
        return "the changes add something shaped like a key or token; nothing was committed or pushed"
    if changed > MAX_CHANGED_LINES:
        return (f"the change is {changed} lines, more than the {MAX_CHANGED_LINES} a Grok job may be; "
                "nothing was committed or pushed. Queue a smaller request, or this one for Claude")
    return None


# ── The sandbox ───────────────────────────────────────────────────

def find_grok(name: str) -> str | None:
    """Grok's real file. Its installer uses ~/.local/bin, which a service's PATH does not have."""
    found = lite.find_program(name)
    if found is None and os.sep not in name:
        found = lite.find_program(str(Path.home() / ".local" / "bin" / name))
    return found


def own_folder() -> Path:
    return Path(os.environ.get("GROK_HOME") or Path.home() / ".grok")


def grok_command(bwrap: str, grok: str, worktree: Path, prompt_file: Path, max_turns: int,
                 effort: str, model: str = "") -> list[str]:
    return lite.sandbox(
        bwrap, worktree, grok, "--prompt-file", PROMPT_FILE, "--verbatim",
        "--output-format", "streaming-messages-json",
        "--tools", ",".join(sorted(TOOLS)), "--disallowed-tools", ",".join(DENIED_TOOLS),
        "--disable-web-search", "--no-subagents", "--no-memory", "--no-plan",
        # Whatever would ask is refused, but for edits, which the sandbox keeps in the worktree.
        # /proc holds Grok's own environment, and its login with it
        "--permission-mode", "dontAsk", "--allow", "Edit", "--allow", "Write",
        "--deny", "Bash", "--deny", "WebFetch", "--deny", "MCPTool",
        "--deny", "Read(/proc/**)", "--deny", "Grep(/proc/**)",
        "--max-turns", str(max_turns), "--reasoning-effort", effort,
        *(["--model", model] if model else []),
        also=("--ro-bind", str(prompt_file), PROMPT_FILE))


def environment(login: dict) -> dict[str, str]:
    """All that the sandbox gets. The login is in here and not in the arguments, which every
    program on this PC can see."""
    return {"HOME": lite.SANDBOX_HOME, "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", **GROK_ENV,
            **COMPAT_OFF, "GROK_HOME": GROK_HOME, "GROK_AUTH": json.dumps(login),
            # It cannot be renewed in there, so it is used up to its end
            "GROK_AUTH_EARLY_INVALIDATION_SECS": "0"}


async def setup_problem(bwrap_bin: str, grok_bin: str, timeout: float) -> str | None:
    """Why Grok cannot be run in the sandbox, or None. Checked for each request, not when the
    worker starts: requests for Claude do not need it."""
    bwrap, grok = lite.find_program(bwrap_bin), find_grok(grok_bin)
    for name, found in ((bwrap_bin, bwrap), (grok_bin, grok)):
        if not found:
            return f"{name} is not installed (see The Grok lane in the README)"
    if not lite.RIPGREP.is_file():
        return "ripgrep is not installed; run sudo apt install ripgrep"
    with tempfile.TemporaryDirectory(prefix="forge-grok-") as folder:
        Path(folder, ".git").mkdir()
        started = await run_command(lite.sandbox(bwrap, Path(folder), grok, "--version"), folder, timeout,
                                    gh_config=Path("/dev/null/no-gh-login"))
    return None if started.ok else f"Grok does not start in the sandbox: {started.message()}"


# ── The login and the allowance ───────────────────────────────────

# What Grok needs of its login. Left out: refresh_token, which would let the sandbox renew the
# login for ever (and renewing it there would sign the reviews out), the name and the email
LOGIN_FIELDS = ("key", "auth_mode", "create_time", "user_id", "expires_at", "oidc_issuer",
                "oidc_client_id", "principal_type", "principal_id", "team_id",
                "coding_data_retention_opt_out")


def _time(value) -> datetime | None:
    try:
        found = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return found if found.tzinfo else found.replace(tzinfo=timezone.utc)


def login(folder: Path) -> tuple[dict, float, str | None]:
    """This PC's Grok login without what renews it, how many seconds it still lasts, and why it
    can't be used (or None). Only a grok.com login, as an API key would be paid for by use. Never
    quotes the file."""
    try:
        stored = json.loads((folder / "auth.json").read_text())
    except (OSError, ValueError) as e:
        return {}, 0, f"could not read Grok's login ({type(e).__name__}); run grok login"
    usable = [(ends, entry) for entry in (stored.values() if isinstance(stored, dict) else ())
              if isinstance(entry, dict) and entry.get("auth_mode") == "oidc"
              and isinstance(entry.get("key"), str) and len(entry["key"]) >= 20
              and (ends := _time(entry.get("expires_at")))]
    if not usable:
        return {}, 0, "Grok has no grok.com login that ends at a set time here; run grok login"
    ends, entry = max(usable, key=lambda found: found[0])
    kept = {name: entry[name] for name in LOGIN_FIELDS if entry.get(name) is not None}
    return kept, (ends - datetime.now(timezone.utc)).total_seconds(), None


@dataclass(frozen=True)
class Allowance:
    """How much of the plan's allowance is used, as Grok's own /usage shows it."""
    used: float  # percent
    ends: str | None = None  # when the period ends and the count starts again

    def __str__(self) -> str:
        ends = _time(self.ends)
        return f"{self.used:g}% used" + (f", new on {ends:%b} {ends.day}" if ends else "")


def read_usage(answer) -> Allowance | None:
    """The allowance in Grok's answer to x.ai/billing, or None if it does not say."""
    answer = answer.get("result", answer) if isinstance(answer, dict) else {}
    config = answer.get("config") if isinstance(answer, dict) else None
    if not isinstance(config, dict):
        return None
    period = config.get("currentPeriod") if isinstance(config.get("currentPeriod"), dict) else {}
    # Its server leaves out a number that is 0
    used = config.get("creditUsagePercent", 0 if period.get("end") else None)
    if isinstance(used, bool) or not isinstance(used, (int, float)) or not 0 <= used < 1000:
        return None
    return Allowance(float(used), period.get("end") if isinstance(period.get("end"), str) else None)


def read_usage_command(text: str) -> tuple[Allowance | None, str]:
    """The allowance that `grok usage --json` printed, or None and why there is none."""
    try:
        said = json.loads(text)
    except ValueError:
        said = None
    if not isinstance(said, dict):
        return None, "answered something else than JSON"
    used, ends = said.get("usedPercent"), said.get("resetsAt")
    if isinstance(used, bool) or not isinstance(used, (int, float)) or not 0 <= used < 1000:
        # Also when the figure is null: Grok's manual says that it then doesn't know, not that it is 0
        return None, f"answered without a figure (status {_said(said.get('status'))})"
    if part := said.get("partialFailure"):
        return None, f"could not read all of it ({_said(part)})"
    if (over := _time(ends)) and over <= datetime.now(timezone.utc):
        return None, "gave the figure of a period that has ended"
    return Allowance(float(used), ends if isinstance(ends, str) else None), ""


# Long enough for a login or an account's id. Not hidden: plain words in small letters, such as the
# name of a tool
LONG = re.compile(r"(?<![\w+/=-])(?![a-z]+(?:[_-][a-z]+)+(?![\w+/=-]))[\w+/=-]{20,}")


def _said(value, limit: int = 200) -> str:
    """The end of something Grok said, short and safe to show: no login, address or account's id."""
    text = re.sub(r"\S+@\S+", "[address]", scrub(str(value)))
    return cut_text(" ".join(LONG.sub("[hidden]", text).split()), limit, keep_end=True)


class Refused(ValueError):
    """Grok answered a request with an error, or ended before it answered."""


async def read_allowance(grok: str, lasts: float = 0) -> tuple[Allowance | None, str]:
    """What Grok says is used, or None and why it did not say. Asked over the protocol editors use
    (grok agent stdio), and if that has no figure with `grok usage`, which is where a Grok that works
    through its background service has it. No prompt, so nothing of the allowance goes to it. It runs
    outside the sandbox, on its own login and in an empty folder, and also renews a login that would
    end within `lasts` seconds: there only, so the reviews keep a login that works."""
    folder = own_folder()
    lasts = max(lasts, 300)  # Grok renews its login by itself this long before the end
    renewable = not login(folder)[2]
    # Grok's background service may still write there for a moment
    with tempfile.TemporaryDirectory(prefix="forge-grok-", ignore_cleanup_errors=True) as home:
        env = _outside_environment(home) | {"GROK_AUTH_EARLY_INVALIDATION_SECS": str(int(lasts))}
        try:
            proc = await _spawn([grok, "agent", "--no-leader", "stdio"], home, asyncio.subprocess.PIPE,
                                env=env)
        except OSError as e:
            return None, f"it did not start ({type(e).__name__})"
        errors = asyncio.ensure_future(proc.stderr.read())  # or a full pipe would block Grok
        asked, found, why = "its start", None, "answered without a figure"
        try:  # the worker may be stopped at any point here, and must not leave Grok running
            try:
                await asyncio.wait_for(_ask(proc, 1, "initialize", {
                    "protocolVersion": 1, "clientCapabilities": {}}), ALLOWANCE_SECONDS)
                asked = "x.ai/billing"
                found = read_usage(await asyncio.wait_for(_ask(proc, 2, "_x.ai/billing", {}),
                                                          ALLOWANCE_SECONDS))
            except TimeoutError:
                why = f"no answer in {ALLOWANCE_SECONDS:g} seconds"
            except Refused as e:
                why = str(e)
            except (OSError, ValueError) as e:
                why = f"failed ({type(e).__name__})"
            until = time.monotonic() + RENEW_SECONDS
            # Never cut it off while it may be renewing: the new login would be lost, and the old
            # one no longer works. A file that can't be read for a moment is one being written
            while renewable and proc.returncode is None and time.monotonic() < until:
                _, left, problem = login(folder)
                if not problem and left >= lasts:
                    break
                await asyncio.sleep(CHECK_SECONDS)
        finally:
            await stop(proc)
            errors.cancel()
        if found:
            return found, ""
        why = f"{asked}: {why}"
        _, left, problem = login(folder)
        # This one may be cut off, so it must have no reason to renew the login
        if problem or left < 2 * ALLOWANCE_SECONDS:
            return None, f"{why}; grok usage: not asked, the login has ended or is about to"
        said, also = await _outside([grok, "usage", "--json"], home, {"GROK_AUTH_EARLY_INVALIDATION_SECS": "0"})
        found, also = (None, also) if also else read_usage_command(said)
    return found, "" if found else f"{why}; grok usage: {also}"


def _outside_environment(home: str) -> dict[str, str]:
    """For Grok outside the sandbox: on its own login, in an empty home folder, and with a background
    service of its own if it uses one, so that stopping it never stops a review's."""
    env = {name: os.environ[name] for name in ("PATH", "LANG", "LC_ALL", "TZ") if name in os.environ}
    return env | {**GROK_ENV, **COMPAT_OFF, "GROK_SHARED_DAEMON": "false", "HOME": home,
                  "GROK_HOME": str(own_folder())}


async def _outside(args: list[str], home: str, env: dict[str, str] | None = None) -> tuple[str, str]:
    """What a short Grok command outside the sandbox printed, and why it failed (or "")."""
    try:
        proc = await _spawn(args, home, asyncio.subprocess.DEVNULL, env=_outside_environment(home) | (env or {}))
    except OSError as e:
        return "", f"did not start ({type(e).__name__})"
    out, err = bytearray(), bytearray()

    async def keep(stream: asyncio.StreamReader, kept: bytearray) -> None:
        while piece := await stream.read(65536):
            kept += piece

    # Not communicate(): that also waits for a background service that Grok started, if it holds the
    # same output, and drops what Grok itself printed
    reading = [asyncio.ensure_future(keep(proc.stdout, out)), asyncio.ensure_future(keep(proc.stderr, err))]
    try:
        until = time.monotonic() + ALLOWANCE_SECONDS
        while proc.returncode is None:
            if time.monotonic() > until:
                return "", f"no answer in {ALLOWANCE_SECONDS:g} seconds"
            await asyncio.sleep(0.05)
        await asyncio.wait(reading, timeout=1)  # what is still on its way
    finally:
        await stop(proc)
        for reader in reading:
            reader.cancel()
    if proc.returncode:
        return "", f"exit {proc.returncode}, {_said(err.decode(errors='replace')) or 'no reason given'}"
    return out.decode(errors="replace"), ""


async def _ask(proc: asyncio.subprocess.Process, number: int, method: str, params: dict):
    """One JSON-RPC request's result. Raises Refused if there is none."""
    request = {"jsonrpc": "2.0", "id": number, "method": method, "params": params}
    proc.stdin.write(json.dumps(request).encode() + b"\n")
    await proc.stdin.drain()
    async for line in proc.stdout:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if isinstance(message, dict) and message.get("id") == number and "method" not in message:
            if (error := message.get("error")) is not None:
                parts = [error.get(name) for name in ("code", "message", "data")] if isinstance(error, dict) else [error]
                raise Refused("refused, " + _said(" ".join(str(part) for part in parts if part is not None)))
            return message.get("result")
    raise Refused("Grok ended without an answer")


# ── One run ───────────────────────────────────────────────────────

def _name(value) -> str:
    """A tool's name as Grok reported it, safe to show: letters, digits, _ . - only."""
    return re.sub(r"[^\w.-]", "?", value[:40]) if isinstance(value, str) else "?"


@dataclass
class GrokRun(ClaudeRun):
    """What one Grok run did. Its events have the shape of Claude Code's."""
    key: str = field(default="", repr=False)  # the login's, never to be shown
    problem: str = ""  # a limit that did not hold
    reported: bool = False  # it said which tools it has, and they are the right ones

    def observe(self, line: bytes) -> None:
        try:
            event = json.loads(line)
        except ValueError:
            return
        if not isinstance(event, dict):
            return
        if not self.problem:
            self.problem = self.check(event)
        super().observe(line)

    def check(self, event: dict) -> str:
        """What is wrong with this event, or "". Anything unknown counts as wrong."""
        if not self.reported:
            tools, servers = event.get("tools"), event.get("mcp_servers")
            if event.get("type") != "system" or event.get("subtype") != "init" or not isinstance(tools, list):
                return "Grok did not report its tools first, so it was stopped"
            if others := [tool for tool in tools if not isinstance(tool, str) or tool not in TOOLS]:
                return ("Grok started with tools it may not have ("
                        + ", ".join(_name(tool) for tool in others[:5]) + "), so it was stopped")
            if servers != []:
                return "Grok did not report that it has no MCP servers, so it was stopped"
            self.reported = True
            return ""
        # Its last message becomes the commit, the PR's title and its text, all public
        if event.get("type") == "result" and any(
                holds(text, self.key) for text in (str(event.get("result")), json.dumps(event))):
            return ("Grok's last message held its login; nothing was committed or pushed. Sign Grok out and "
                    "in again")
        message = event.get("message")
        blocks = message.get("content") if isinstance(message, dict) else None
        for block in blocks if isinstance(blocks, list) else []:
            kind = str(block.get("type")) if isinstance(block, dict) else ""
            # A tool_result has no name, and only answers a call that was checked. Any other kind
            # with "tool" in it (a search on xAI's side) is not one of the four
            if kind == "tool_result" or "tool" not in kind:
                continue
            name = block.get("name")
            if kind != "tool_use" or not isinstance(name, str) or name not in TOOLS:
                return f"Grok used the tool {_name(name or kind)}, which it may not, so it was stopped"
        return ""

    def hide(self, text: str) -> str:
        return text.replace(self.key, "[redacted]") if self.key else text

    @property
    def succeeded(self) -> bool:
        return super().succeeded and self.reported and not self.problem

    @property
    def last_message(self) -> str:
        """What it said at the end, without anything that looks like a key or token, or ""."""
        text = (self.result or {}).get("result")
        return cut_text(scrub(guard(self.hide(text.strip()))), MAX_SUMMARY) if isinstance(text, str) else ""

    @property
    def summary(self) -> str:
        if self.problem:
            return self.problem
        if self.last_message:
            return self.last_message
        self.stderr = self.hide(self.stderr)
        return super().summary


async def watch(run: GrokRun, changed: Awaitable[str]) -> str:
    """Why the run must stop: what changed() says, or that a limit did not hold."""
    waiting, started = asyncio.ensure_future(changed), time.monotonic()
    try:
        while not waiting.done():
            if not run.reported and not run.problem and time.monotonic() - started > START_SECONDS:
                run.problem = f"Grok did not report its tools within {START_SECONDS:g} seconds"
            if run.problem:
                return "a limit did not hold"
            await asyncio.wait({waiting}, timeout=CHECK_SECONDS)
        return waiting.result()
    finally:
        waiting.cancel()


async def start(settings, run: GrokRun, login: dict, worktree: Path, limit: float,
                changed: Callable[[], Awaitable[str]], asked: str) -> None:
    """Runs Grok on this prompt in the sandbox until it ends, limit seconds pass, changed() says why
    to stop, or a limit does not hold. What it did is in run."""
    with tempfile.TemporaryDirectory(prefix="forge-grok-") as folder:
        prompt_file = Path(folder, "prompt.md")
        prompt_file.write_text(asked, encoding="utf-8")
        args = grok_command(lite.find_program(settings.bwrap_bin), find_grok(settings.grok_bin), worktree,
                            prompt_file, settings.max_turns, settings.grok_effort, settings.grok_model)
        await run_claude(args, "", str(worktree), limit, watch=lambda: watch(run, changed()), run=run,
                         env=environment(login))


def prompt(key: str, project: str, request: str, rules: str) -> str:
    """No handoff, unlike Claude's: that is not public."""
    return guard(f"""You are Forge's Grok lane, working unattended on change request {key} for project {project}.
You are in a checkout of the project. Your tools are read_file, grep, search_replace and write. None lists a folder: find files with grep.

# The request
{request}

# How to work
- Read the files involved before you change them, and follow the style around your change.
- Keep the change small, and change nothing the request does not ask for.
- When you change how code behaves, change or add its test too. A dashboard page has none: the pull request's checks only build it.
- You may only change {ALLOWED_TEXT}. If the request needs any other file, change nothing and say so: it is then a job for Claude.
- You cannot run commands or tests, so check your change by reading it again. Never say that you ran anything.
- Never write a key, token or password, not even a made-up one.
- Nobody can answer questions while you run. If a tool call is refused, don't try to work around it.
- Don't commit: the Forge worker does that, and opens the pull request.
- End with a short final message. Its first line is a one-line summary of the change, under 70 characters: it becomes the commit and PR title. Put any details after it.

# The project's CLAUDE.md
{rules}
""")


# ── The check by hand ─────────────────────────────────────────────

async def try_out(settings) -> bool:
    """One small job for the real Grok, in the sandbox but in a throwaway folder: whether this version
    of Grok starts with the right tools and can edit. Uses a little of the allowance."""
    found, left, problem = login(own_folder())
    if not problem and left < LOGIN_SPARE_SECONDS:
        problem = "not tried, as Grok's login has ended or is about to; run grok login"
    run = GrokRun(key=found.get("key", ""))
    with tempfile.TemporaryDirectory(prefix="forge-grok-try-") as folder:
        Path(folder, ".git").mkdir()
        if not problem:
            await start(settings, run, found, Path(folder), min(300, left), asyncio.Event().wait,
                        "Use your write tool to make a file hello.md that holds the one word hello, then say Done.")
        made = Path(folder, "hello.md")
        works = run.succeeded and made.is_file() and "hello" in made.read_text()
    print(f"Try:       {'Grok made its file, with only its four tools' if works else problem or run.summary or run.failure}")
    if not works and (notes := run.hide(run.stderr).strip()):  # such as a tool it could not take away
        print(f"Its notes: {_said(notes, 800)}")
    return works


async def check(settings, trying: bool = False) -> bool:
    """Prints whether the lane could run now. True if nothing stands in its way but the switch. With
    trying, it also has Grok make a file, even if Grok did not say what is used."""
    problem = await setup_problem(settings.bwrap_bin, settings.grok_bin, settings.command_timeout_seconds)
    print(f"Sandbox:   {problem or 'Grok starts in it'}")
    if problem:
        return False
    program = find_grok(settings.grok_bin)
    with tempfile.TemporaryDirectory(prefix="forge-grok-", ignore_cleanup_errors=True) as home:
        version, failed = await _outside([program, "--version"], home)
    print(f"Version:   {failed or _said(version) or 'Grok did not say'}")
    used, why = await read_allowance(program, settings.timeout_minutes * 60 + LOGIN_SPARE_SECONDS)
    _, left, no_login = login(own_folder())
    short = "" if no_login or left >= MIN_RUN_SECONDS + LOGIN_SPARE_SECONDS else " (too short; run grok login)"
    lasts = f"{left // 86400:.0f} more days" if left > 2 * 86400 else f"{left / 60:.0f} more minutes{short}"
    print(f"Login:     {no_login or f'good for {lasts}'}")
    unknown = "" if used or not settings.grok_reserve_percent else ", so no job starts unless FORGE_GROK_RESERVE_PERCENT=0"
    print(f"Allowance: {used or f'Grok did not say{unknown} ({why})'}")
    print(f"Limits:    builds stop at {100 - settings.grok_reserve_percent}% used, "
          f"{settings.grok_jobs_per_week} jobs in 7 days")
    print(f"Switch:    FORGE_GROK is {'on' if settings.grok else 'off'}")
    print("The limits and the switch are this shell's; the worker reads its own from "
          "~/.config/apex/forge-worker.env")
    works = not trying or await try_out(settings)
    return works and not (no_login or short or unknown)


if __name__ == "__main__":
    from src.forge_worker.settings import WorkerSettings

    async def main() -> bool:
        return await check(WorkerSettings(database_url=""), "--try" in sys.argv[1:])

    sys.exit(0 if asyncio.run(main()) else 1)
