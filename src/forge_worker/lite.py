"""Forge Lite: OpenCode with NVIDIA's Nemotron, for small jobs on public repos.

An outside model is not trusted with anything here, and nothing depends on it following its
instructions:

- It runs in a bubblewrap sandbox that holds the system's programs, the request's worktree and
  nothing else: no home folder, no other repo, no .env. The worktree's .git is read-only. This is
  the real barrier. OpenCode's own rules are a second one: on their own they let a model follow a
  symlink out of the project, and write to .git.
- OpenCode offers it five tools (read, glob, grep, edit, write): no shell, no web, no subagents.
- The worker then checks what changed (may_change) before it commits anything.
"""
import asyncio
import json
import os
import re
import shutil
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Awaitable

from src.forge_worker.runner import MAX_SUMMARY, ClaudeRun, cut_text, scrub
from src.model_log import count

# Only the version whose limits tests/test_forge_lite.py has been run against: OpenCode allows
# everything that its rules don't name, and the next major version names them differently
OPENCODE_VERSION = "1.19.6"
NVIDIA_BASE_URL = "https://integrate.api.nvidia.com/v1"
TOOLS = frozenset({"read", "glob", "grep", "edit", "write"})
# In OpenCode's error when the model asks for a tool it was not offered; nothing ran then
NO_SUCH_TOOL = "tried to call unavailable tool"
# For glob and grep. Without it OpenCode downloads one for every run, and when that fails the model
# works without search and nobody is told. In /usr, so the sandbox has it
RIPGREP = Path("/usr/bin/rg")
KEY_VARIABLE ="FORGE_LITE_KEY"
SANDBOX_HOME = "/home/forge"
MAX_CONTEXT_TOKENS, MAX_OUTPUT_TOKENS = 128_000, 16_000
TURN_CHECK_SECONDS = 0.5

# The only code it may change: named one by one, as a file's name does not show whether a safety
# rule depends on it (src/scout/pipeline.py keeps private projects' questions on this PC). A file
# belongs here only if it holds no such rule and the PR's checks test it: nothing else will have
# been run. So none of the dashboard, whose look no check sees.
CODE_FILES = tuple(path for name in ("dashboard", "handoffs", "ideas", "notes", "tasks")
                   for path in (f"src/api/routers/{name}.py", f"tests/test_{name}.py"))
# And docs: any .md file, but not in hidden folders, and not the instructions for AI agents
DOCS = re.compile(r"(?:\w[\w.-]*/)*(?!(?i:claude|agents)\.)\w[\w.-]*\.md")
ALLOWED_TEXT = f"docs (*.md, except CLAUDE.md and AGENTS.md) and these files: {', '.join(CODE_FILES)}"


def may_change(name: str) -> bool:
    return name in CODE_FILES or bool(DOCS.fullmatch(name))


def config(model: str, max_turns: int) -> dict:
    """OpenCode's whole configuration: the project's own is not read (see environment)."""
    return {
        "share": "disabled", "autoupdate": False, "snapshot": False, "lsp": False,
        "formatter": False,
        # small_model too: otherwise OpenCode picks another company's model for small tasks
        "enabled_providers": ["nvidia"], "model": f"nvidia/{model}", "small_model": f"nvidia/{model}",
        "provider": {"nvidia": {
            "npm": "@ai-sdk/openai-compatible",
            "options": {"baseURL": NVIDIA_BASE_URL, "apiKey": f"{{env:{KEY_VARIABLE}}}"},
            "models": {model: {"name": model, "tool_call": True, "limit": {
                "context": MAX_CONTEXT_TOKENS, "output": MAX_OUTPUT_TOKENS}}}}},
        "agent": {"build": {"steps": max_turns}},
        # The last matching rule wins
        "permission": {"*": "deny",
                       "read": {"*": "allow", "*.env": "deny", "*.env.*": "deny"},
                       "glob": "allow", "grep": "allow",
                       # And write. may_change has the final say; this tells the model at once
                       "edit": {"*": "deny", "*.md": "allow", **{f"*/{f}": "allow" for f in CODE_FILES},
                                "*/CLAUDE.md": "deny", "*/AGENTS.md": "deny", "*.git/*": "deny"},
                       "external_directory": "deny"},
    }


def environment(settings_json: dict, key: str) -> dict[str, str]:
    """All that the sandbox gets. The key is in here and not in the arguments, which every
    program on this PC can see."""
    off = ("PROJECT_CONFIG", "CLAUDE_CODE", "EXTERNAL_SKILLS", "DEFAULT_PLUGINS", "MODELS_FETCH",
           "AUTOUPDATE", "LSP_DOWNLOAD")
    return {"HOME": SANDBOX_HOME, "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", KEY_VARIABLE: key,
            "OPENCODE_CONFIG_CONTENT": json.dumps(settings_json),
            **{f"OPENCODE_DISABLE_{name}": "1" for name in off}}


def sandbox(bwrap: str, worktree: Path, program: str, *args: str, also: tuple[str, ...] = ()) -> list[str]:
    """The command that runs program with only the system's files and the worktree in sight.
    also: more of bubblewrap's options, for a file the program reads (the Grok lane's prompt)."""
    work = str(worktree)
    return [bwrap, "--unshare-all", "--share-net", "--die-with-parent", "--new-session",
            "--cap-drop", "ALL",
            "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin",
            "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
            "--ro-bind", "/etc/ssl", "/etc/ssl",
            "--ro-bind", os.path.realpath("/etc/resolv.conf"), "/etc/resolv.conf",
            "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--dir", SANDBOX_HOME,
            "--bind", work, work, "--ro-bind", f"{work}/.git", f"{work}/.git",
            "--ro-bind", program, "/opt/program", *also, "--chdir", work, "/opt/program", *args]


def opencode_command(bwrap: str, opencode: str, worktree: Path) -> list[str]:
    """Takes the prompt on stdin. Without --auto, whatever OpenCode would ask about is refused."""
    return sandbox(bwrap, worktree, opencode, "run", "--pure", "--format", "json",
                   "--title", "Forge Lite", "--dir", str(worktree))


def find_program(name: str) -> str | None:
    """The program's real file: npm installs a symlink, which would lead nowhere in the sandbox."""
    found = shutil.which(name)
    return os.path.realpath(found) if found else None


def read_key(path: Path) -> tuple[str, str | None]:
    """The NVIDIA key, and why it can't be used (or None). Never quotes the file's contents."""
    try:
        if path.stat().st_mode & 0o077:
            return "", f"{path} can be read by others; run chmod 600 on it"
        key = path.read_text().strip()
    except (OSError, ValueError) as e:
        return "", f"could not read the NVIDIA key file {path} ({type(e).__name__})"
    if len(key) < 20 or any(c.isspace() for c in key):
        return "", f"{path} does not hold one NVIDIA key"
    return key, None


def remove_nested_git(worktree: Path) -> list[str]:
    """Removes every .git below the worktree's top, and says which. The model can write files, and
    git status runs programs that a nested repo's config names, so this comes before any git."""
    found = []
    for folder, dirs, files in os.walk(worktree):
        here = Path(folder)
        names = [n for n in (*dirs, *files) if n.lower() == ".git"]
        dirs[:] = [d for d in dirs if d.lower() != ".git"]
        if here == worktree:
            continue
        for name in names:
            path = here / name
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
            found.append(str(path.relative_to(worktree)))
    return found


@dataclass
class LiteRun(ClaudeRun):
    """What one OpenCode run did, from its JSON events, in the shape the worker knows."""
    max_turns: int = 0
    key: str = field(default="", repr=False)
    problem: str = ""  # an error OpenCode reported, or a limit that did not hold
    texts: dict = field(default_factory=dict)  # message ID -> its text
    # Over all steps so far; None until a step says
    input_tokens: int | None = None
    output_tokens: int | None = None

    def observe(self, line: bytes) -> None:
        try:
            event = json.loads(line)
        except ValueError:
            return
        if not isinstance(event, dict):
            return
        kind, part = event.get("type"), event.get("part")
        part = part if isinstance(part, dict) else {}
        message = str(part.get("messageID"))
        if kind == "step_start":
            self.message_ids.add(message)
        elif kind == "text":
            self.texts[message] = (self.texts.get(message, "") + "\n" + str(part.get("text") or "")).strip()
        elif kind == "tool_use":
            tool = str(part.get("tool"))
            state = part.get("state") if isinstance(part.get("state"), dict) else {}
            not_offered = state.get("status") == "error" and NO_SUCH_TOOL in str(state.get("error"))
            if tool not in TOOLS and not not_offered:
                self.problem = f"OpenCode used the tool {tool[:50]!r}, which it should not have"
        elif kind == "step_finish":
            self.count_tokens(part.get("tokens"))
            reason = part.get("reason")
            if reason == "stop":
                self.result = {"subtype": "success", "result": self.hide(self.texts.get(message, "")),
                               "session_id": event.get("sessionID")}
            elif reason != "tool-calls":
                self.problem = self.problem or f"the model stopped early ({str(reason)[:50]})"
        elif kind == "error":
            error = event.get("error") if isinstance(event.get("error"), dict) else {}
            data = error.get("data") if isinstance(error.get("data"), dict) else {}
            self.problem = self.hide(str(data.get("message") or error.get("name") or "unknown error"))

    def count_tokens(self, tokens) -> None:
        """Adds one step's tokens. OpenCode counts cached input and reasoning apart."""
        if not isinstance(tokens, dict):
            return
        cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
        for name, parts in (("input_tokens", (tokens.get("input"), cache.get("read"), cache.get("write"))),
                            ("output_tokens", (tokens.get("output"), tokens.get("reasoning")))):
            if any(count(n) is not None for n in parts):
                setattr(self, name, (getattr(self, name) or 0) + sum(count(n) or 0 for n in parts))

    @property
    def usage(self) -> dict:
        return {"input_tokens": count(self.input_tokens), "output_tokens": count(self.output_tokens),
                "cost_usd": Decimal(0)}  # NVIDIA's free tier

    def hide(self, text: str) -> str:
        return text.replace(self.key, "[redacted]") if self.key else text

    @property
    def hit_turn_cap(self) -> bool:
        # On its last turn OpenCode tells the model to stop and say what is left to do
        return 0 < self.max_turns <= self.turns

    @property
    def succeeded(self) -> bool:
        return super().succeeded and not self.problem

    @property
    def summary(self) -> str:
        if self.problem:
            return cut_text(scrub(self.problem), MAX_SUMMARY)
        self.stderr = self.hide(self.stderr)
        return super().summary


async def watch(run: LiteRun, changed: Awaitable[str]) -> str:
    """Why the run must stop: what changed() says, or that it went past its turn cap. OpenCode
    only tells the model about the cap, and one that goes on anyway is not stopped."""
    waiting = asyncio.ensure_future(changed)
    try:
        while not waiting.done():
            if run.turns > run.max_turns:
                return "past the turn cap"
            await asyncio.wait({waiting}, timeout=TURN_CHECK_SECONDS)
        return waiting.result()
    finally:
        waiting.cancel()


def prompt(key: str, project: str, request: str, rules: str) -> str:
    """No handoff, unlike Claude's: that is not public."""
    return f"""You are Forge Lite, working unattended on change request {key} for project {project}.
You are in a checkout of the project. Your tools are read, glob, grep, edit and write.

# The request
{request}

# How to work
- Read the files involved before you change them, and follow the style around your change.
- Keep the change small, and change nothing the request does not ask for.
- You may only change {ALLOWED_TEXT}. If the request needs any other file, change nothing and say so: it is then a job for Claude.
- You cannot run commands or tests, so check your change by reading it again. Never say that you ran anything.
- Nobody can answer questions while you run. If a tool call is refused, don't try to work around it.
- Don't commit: the Forge worker does that, and opens the pull request.
- End with a short final message. Its first line is a one-line summary of the change, under 70 characters: it becomes the commit and PR title. Put any details after it.

# The project's CLAUDE.md
{rules}
"""
