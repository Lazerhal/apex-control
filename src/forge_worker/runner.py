"""Running git, gh and headless Claude Code as child processes."""
import asyncio
import json
import os
import re
import signal
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

from src.log_safety import TOKEN_VALUE, TUNNEL_TOKEN
from src.model_log import reported_usage

# The only environment variables a child process gets: never the worker's own settings
PASSED_ENV = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR",
              "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME",
              "XDG_RUNTIME_DIR", "SSH_AUTH_SOCK")
# Claude Code's stream-json lines can be large (whole tool results)
LINE_LIMIT = 32 * 1024 * 1024
STOP_GRACE_SECONDS = 10
READ_GRACE_SECONDS = 5
EXIT_POLL_SECONDS = 0.2


# Field names that hold secrets: token, password, secret, key, auth, credential (any case, any
# prefix or suffix, e.g. apiKey, privatekey, access_token, Authorization, client-secret).
# Only a name that is, as a whole, one of the harmless ones is left out. Any other name is
# redacted, also one that contains a harmless word (author_token, my_monkey), so an unknown
# name can't leak.
_HARMLESS_FIELD = (r"[.-]*(?:(?:co-?)?author(?:s|ed|ity)?(?:-by)?|monkeys?|turkeys?|keyboards?"
                   r"|keywords?|tokenizers?)(?![\w.-])")
_SECRET_FIELD = (rf"(?!{_HARMLESS_FIELD})"
                 r"[\w.-]*(?:token|passw(?:or)?d|passphrase|pwd|secret|key|auth|credentials?)[\w.-]*")
# Names whose value after a colon can have spaces in it: a pass phrase, Authorization: Digest ...
_SPACED_FIELD = r"[\w.-]*(?:passw(?:or)?d|passphrase|pwd|authorization)[\w.-]*"
# A field value: a quoted string (escapes included), or a bare word up to , } ] or a space.
# Never one already redacted, or a second pass would leave a stray ]
_QUOTED = r"(?:\"(?:[^\"\\\n]|\\.)*\"|'(?:[^'\\\n]|\\.)*')"
_FIELD_VALUE = rf"(?![\"']?\[redacted\])(?:{_QUOTED}|[^\s,}}\]]+)"
# A value that can have spaces in it: quoted as a whole, else the rest of the line (which a
# carriage return alone does not end)
_SPACED_VALUE = rf"(?=\S)(?:{_QUOTED}(?=[\s,}}\]]|\Z)|(?:[^\r\n]|\r(?!\n))+)"
# Fields whose value can have spaces in it. One pattern, so the text is read once from left to
# right and the outer field wins: in token="a password: b" the token's whole value is hidden, and
# in password: a token="b" c the whole line. As separate rules, one would cut the other's value up
_FIELD = re.compile(
    r"(?i)(?:"
    # "password": x y (YAML). Not a plain JSON value such as null, which the next one hides
    rf"(?P<named>(?P<mark>[\"']){_SPACED_FIELD}(?P=mark)[ \t]*:[ \t]*)(?![\"']?\[redacted\])"
    rf"(?!(?:null|true|false|-?[\d.]+)\s*[,}}\]]){_SPACED_VALUE}"
    # JSON, YAML or Python style with a quoted name: "token": "x", 'password': 'x', "apiKey":"x"
    rf"|(?P<json>(?P<quote>[\"']){_SECRET_FIELD}(?P=quote)\s*[:=]\s*){_FIELD_VALUE}"
    # password: x y, Authorization: Digest x. An already redacted one is left if nothing but a
    # closing quote follows it (a header in a command, see _REDACT_COMMAND)
    rf"|(?<![\w.-])(?P<spaced>{_SPACED_FIELD}[ \t]*:(?![ \t]*\[redacted\](?:[\"'\r\n]|\Z))[ \t]*)"
    rf"{_SPACED_VALUE}"
    # token="x y", apiKey: 'x y'. Not if the quotes hold the name of the next field, whose value
    # would stay visible (bad key: "password": "x")
    rf"|(?<![\w.-])(?P<plain>{_SECRET_FIELD}\s*[=:]\s*)(?![\"']\[redacted\])"
    rf"(?![\"']{_SECRET_FIELD}[\"']\s*[:=]){_QUOTED}"
    r")")


def _hide_field(match: re.Match) -> str:
    if name := match["named"] or match["json"]:
        return name + '"[redacted]"'
    return (match["spaced"] or match["plain"]) + "[redacted]"


# What redact() hides: credentials in URLs, known token formats, and secret-looking fields
_REDACT = (
    # First: a password in a URL can look like a field (https://me:password:x@host)
    (re.compile(r"(\w+://)[^\s/@]+@"), r"\1[redacted]@"),
    # Whole secret fields first, so a value that merely starts like a token goes whole
    (_FIELD, _hide_field),
    # The same names with a bare value: token=x, apiKey: x (YAML, env, logs). Tried only at the
    # start of a name: at every - or . in it, a long one would take seconds
    (re.compile(rf"(?i)(?<![\w.-])({_SECRET_FIELD})(\s*[=:]\s*){_FIELD_VALUE}"), r"\1\2[redacted]"),
    # A Cloudflare tunnel token or a JWT, whole: base64 with / in it, which the long-string
    # pattern below would only take in pieces; and --token <x>
    (TUNNEL_TOKEN, "[redacted]"),
    (TOKEN_VALUE, r"\1[redacted]"),
    (re.compile(r"\b(gh[pousr]_|github_pat_|glpat-|xox[abpr]-|sk-(ant-)?)[\w-]{8,}"), "[redacted]"),
    (re.compile(r"(?i)\b(bearer|token|basic)\s+[\w.~+/=-]{8,}"), r"\1 [redacted]"),
    # Long opaque strings (not paths: no / or .), e.g. an unknown token format
    (re.compile(r"\b[A-Za-z0-9+_-]{40,}={0,2}"), "[redacted]"),
)
MAX_LOGGED = 500
MAX_SUMMARY = 1000


def cut_text(text: str, limit: int, keep_end: bool = False) -> str:
    """The text cut to about `limit` characters, at a word break, with "…" where it was cut:
    its start is kept (the end is dropped), or with keep_end its end (the start is dropped).
    A text within the limit is returned as it is."""
    if len(text) <= limit:
        return text
    if not keep_end:
        piece = text[:limit]
        # Back to the last space or line break, unless that would drop most of the text
        at = max(piece.rfind(" "), piece.rfind("\n"))
        return (piece[:at] if at > limit // 2 else piece).rstrip() + "…"
    piece = text[-limit:]
    at = min((i for i in (piece.find(" "), piece.find("\n")) if i >= 0), default=-1)
    return "…" + (piece[at + 1:] if 0 <= at < limit // 2 else piece).lstrip()


def scrub(text: str) -> str:
    """Text with credentials hidden, whole. Anything cut short is scrubbed first, so a cut
    cannot separate a secret from the name that marks it."""
    for pattern, replacement in _REDACT:
        text = pattern.sub(replacement, text)
    return text


def redact(text: str) -> str:
    """Text from a child process (stderr, gh output) made safe to log: tokens hidden, cut short."""
    return scrub(text)[:MAX_LOGGED]


# Credentials in a command line, on top of _REDACT. Applied first, while values are whole.
# Stricter than _SECRET_FIELD: harmless names such as --author are hidden here too.
_SECRET_NAME = r"[\w-]*(?:token|secret|passw(?:or)?d|pass|pwd|key|auth|credentials?)[\w-]*"
_REDACT_COMMAND = (
    # A whole header value: Authorization: Bearer x, Proxy-Authorization, X-Api-Key, Cookie
    (re.compile(r"(?i)\b((proxy-)?authorization|cookie|x-[\w-]*(token|key|auth)[\w-]*)\s*:\s*[^'\"\n]*"),
     r"\1: [redacted]"),
    # curl/wget style user:password, as --user x, --user=x, -u x or -ux, quoted or not. A -u
    # value without a colon is left: that is a plain user name (curl asks for the password),
    # or another tool's -u flag (sort -u, git push -u origin)
    (re.compile(r"(?i)(--(?:proxy-)?user(?:=|\s+))('[^']*'|\"[^\"]*\"|[^\s'\"]+)"), r"\1[redacted]"),
    (re.compile(r"(?<!\S)(-u\s*)('[^']*:[^']*'|\"[^\"]*:[^\"]*\"|[^\s'\"]*:[^\s'\"]*)"), r"\1[redacted]"),
    # user:password@ in a URL, with or without a scheme
    (re.compile(r"(?<![\w/])([^\s/@'\":]+):[^\s/@'\"]+@"), r"[redacted]@"),
    # token=x, --api-key=x, password: x
    (re.compile(rf"(?i)\b({_SECRET_NAME})(\s*[=:]\s*)(['\"]?)[^\s'\"&]+\3"), r"\1\2[redacted]"),
    # --token x, --password x (a flag, then its value)
    (re.compile(rf"(?i)(?<!\S)(--?{_SECRET_NAME})(\s+)(?!-)(['\"]?)[^\s'\"]+\3"), r"\1\2[redacted]"),
)
MAX_COMMAND = 200


def redact_command(text: str) -> str:
    """A command, or a refused tool call as Tool(detail), made safe to publish: credentials
    hidden, then cut to MAX_COMMAND characters. In Tool(detail) only the detail is redacted, so
    a value at its end cannot take the closing parenthesis with it."""
    wrapped = re.fullmatch(r"(\w+)\((.*)\)", text, re.DOTALL)
    inner = wrapped.group(2) if wrapped else text
    for pattern, replacement in _REDACT_COMMAND:
        inner = pattern.sub(replacement, inner)
    inner = redact(inner)
    if not wrapped:
        return inner if len(inner) <= MAX_COMMAND else inner[:MAX_COMMAND - 3] + "..."
    text = f"{wrapped.group(1)}({inner})"
    return text if len(text) <= MAX_COMMAND else text[:MAX_COMMAND - 4] + "...)"


def child_env(path_first: str | None = None, gh_config: Path | None = None) -> dict[str, str]:
    """path_first: a folder put at the front of PATH, e.g. so npm's #!/usr/bin/env node finds
    the node installed next to it. gh_config: the folder gh reads its GitHub login from, and so
    git too, where gh is its credential helper; None: gh's own default."""
    env = {name: os.environ[name] for name in PASSED_ENV if name in os.environ}
    if path_first:
        env["PATH"] = os.pathsep.join(p for p in (path_first, env.get("PATH")) if p)
    if gh_config:
        env["GH_CONFIG_DIR"] = str(gh_config)
    # Nothing may wait for a person to type a password or answer a prompt
    env.update(GIT_TERMINAL_PROMPT="0", GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1")
    return env


async def _spawn(args: list[str], cwd: str, stdin, path_first: str | None = None,
                 gh_config: Path | None = None,
                 env: dict[str, str] | None = None) -> asyncio.subprocess.Process:
    """env: the child's whole environment, instead of child_env()'s."""
    # Its own process group, so a timeout stops everything it started too
    return await asyncio.create_subprocess_exec(
        *args, cwd=cwd, env=child_env(path_first, gh_config) if env is None else env, stdin=stdin,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True,
        limit=LINE_LIMIT)


def _signal_group(proc: asyncio.subprocess.Process, sig: int) -> None:
    try:
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        pass  # the whole group is gone already


async def stop(proc: asyncio.subprocess.Process) -> None:
    """Stops a child's whole process group, even if the child itself already exited:
    politely first, then by force. Nothing it started in the background is left running."""
    _signal_group(proc, signal.SIGTERM)
    if proc.returncode is None:
        try:
            await asyncio.wait_for(proc.wait(), STOP_GRACE_SECONDS)
        except TimeoutError:
            pass
    _signal_group(proc, signal.SIGKILL)
    if proc.returncode is None:
        await proc.wait()


@dataclass
class CommandResult:
    code: int
    out: str
    err: str

    @property
    def ok(self) -> bool:
        return self.code == 0

    def message(self) -> str:
        """The end of the error output (or the output), scrubbed before it is cut."""
        return scrub(self.err.strip() or self.out.strip())[-1000:] or f"exit code {self.code}"


async def run_command(args: list[str], cwd: str, timeout: float, path_first: str | None = None,
                      gh_config: Path | None = None) -> CommandResult:
    proc = await _spawn(args, cwd, asyncio.subprocess.DEVNULL, path_first, gh_config)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        return CommandResult(-1, "", f"{os.path.basename(args[0])} timed out after {timeout:g}s")
    finally:
        await stop(proc)  # also on cancel; and git or gh may have left something behind
    return CommandResult(proc.returncode, out.decode(errors="replace"), err.decode(errors="replace"))


@dataclass
class ClaudeRun:
    """What one headless Claude Code run did, read from its stream-json output."""
    exit_code: int | None = None
    timed_out: bool = False
    stopped: str | None = None  # set when it was stopped because the request changed: the new status
    result: dict | None = None  # the final "result" message, if it got that far
    stderr: str = ""
    message_ids: set = field(default_factory=set)
    model: str = ""  # the one it started with, as it reported it
    spawned: bool = False  # the program was started at all

    def observe(self, line: bytes) -> None:
        try:
            message = json.loads(line)
        except ValueError:
            return
        if not isinstance(message, dict):
            return
        if message.get("type") == "assistant":
            inner = message.get("message") if isinstance(message.get("message"), dict) else {}
            self.message_ids.add(inner.get("id") or f"unnamed-{len(self.message_ids)}")
        elif message.get("type") == "result":
            self.result = message
        elif message.get("subtype") == "init" and isinstance(message.get("model"), str):
            self.model = message["model"]

    @property
    def usage(self) -> dict:
        """Tokens and cost for model_runs. All None if it never finished: it only says at the end."""
        return reported_usage(self.result)

    @property
    def failure(self) -> str | None:
        """Why it did not succeed, in a few fixed words, or None."""
        # Forge Lite can end well on its last turn, and the worker still fails that request
        if self.succeeded and not self.hit_turn_cap:
            return None
        if self.timed_out:
            return "timed out"
        if self.stopped:
            return f"stopped: {self.stopped}"
        if self.exit_code is None:
            return "cut off"
        if self.hit_turn_cap:
            return "turn cap"
        return f"exit code {self.exit_code}" if self.exit_code else "ended with an error"

    @property
    def turns(self) -> int:
        """Turns taken: Claude's own count, or the replies seen so far if it never finished."""
        counted = (self.result or {}).get("num_turns")
        return counted if isinstance(counted, int) and counted >= 0 else len(self.message_ids)

    @property
    def hit_turn_cap(self) -> bool:
        return (self.result or {}).get("subtype") == "error_max_turns"

    @property
    def succeeded(self) -> bool:
        result = self.result or {}
        return (self.exit_code == 0 and not self.timed_out and not self.stopped
                and result.get("subtype") == "success" and not result.get("is_error"))

    @property
    def denials(self) -> list[str]:
        """Each tool call refused because it needed approval, as Tool(detail), in order."""
        found = []
        for denial in (self.result or {}).get("permission_denials") or []:
            if not isinstance(denial, dict):
                continue
            tool = str(denial.get("tool_name") or "unknown tool")
            given = denial.get("tool_input") if isinstance(denial.get("tool_input"), dict) else {}
            detail = next((given[k] for k in ("command", "file_path", "path", "url") if given.get(k)),
                          None)
            text = f"{tool}({detail})" if detail else tool
            if text not in found:
                found.append(text)
        return found

    @property
    def summary(self) -> str:
        """Claude's last message from its start (a long one ends with "…"), or, if it said
        nothing, the end of its error output (a cut one starts with "…"). Scrubbed before cut."""
        text = (self.result or {}).get("result")
        if isinstance(text, str) and text.strip():
            return cut_text(scrub(text.strip()), MAX_SUMMARY)
        return cut_text(scrub(self.stderr.strip()), MAX_SUMMARY, keep_end=True)


async def run_claude(args: list[str], prompt: str, cwd: str, timeout: float,
                     watch: Callable[[], Awaitable[str]] | None = None,
                     gh_config: Path | None = None, run: ClaudeRun | None = None,
                     env: dict[str, str] | None = None) -> ClaudeRun:
    """Runs Claude Code until it exits, the timeout passes, or watch() returns (with the reason).
    Forge Lite runs OpenCode with it too: run then reads its output, and env is all it gets."""
    run = ClaudeRun() if run is None else run
    proc = await _spawn(args, cwd, asyncio.subprocess.PIPE, gh_config=gh_config, env=env)
    run.spawned = True

    async def send_prompt():
        try:
            proc.stdin.write(prompt.encode())
            await proc.stdin.drain()
            proc.stdin.close()
        except (BrokenPipeError, ConnectionResetError):
            pass  # it exited early; its exit code says why

    async def read_output():
        async for line in proc.stdout:
            run.observe(line)

    async def read_errors():
        run.stderr = scrub((await proc.stderr.read()).decode(errors="replace"))[-4000:]

    async def claude_exited():
        # Not proc.wait(): that also waits for every pipe to close
        while proc.returncode is None:
            await asyncio.sleep(EXIT_POLL_SECONDS)

    readers = asyncio.gather(send_prompt(), read_output(), read_errors())
    exited = asyncio.ensure_future(claude_exited())
    watcher = asyncio.ensure_future(watch()) if watch else None
    try:
        # Waits for Claude itself, not its output: a background child holding the pipes open
        # must not keep the build going
        done, _ = await asyncio.wait({exited, watcher} - {None}, timeout=timeout,
                                     return_when=asyncio.FIRST_COMPLETED)
        if exited not in done:
            if watcher in done:
                run.stopped = watcher.result()
            else:
                run.timed_out = True
        await stop(proc)
        try:
            await asyncio.wait_for(readers, READ_GRACE_SECONDS)  # what is still in the pipes
        except TimeoutError:
            pass
    finally:
        for task in (exited, watcher, readers):
            if task is not None and not task.done():
                task.cancel()
        await stop(proc)  # also when the worker is stopping: leave nothing running
    run.exit_code = proc.returncode
    return run
