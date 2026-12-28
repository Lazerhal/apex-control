"""Claude Code's token use, first source: its session log files, read the way ccusage reads them.

Every Claude Code run on this PC (Forge, the Forge worker, Remote Control, Duet and Hunter's own
sessions) writes a JSONL log per session under ~/.claude/projects/<folder>/, with one line per
part of each answer from the API. From those lines Ledger keeps only the answer's ids, its
session, model, time and token counts (input, output, cache read, cache creation), and the
project whose checkout the session ran in. Never what was asked or answered: a line is parsed
only to take those fields, and nothing from it is logged.

The second source is Claude Code's own OpenTelemetry metrics (src/ledger/claude_otel.py). Each
checks the other, and either keeps working if the other breaks.

The claude-tokens job runs this every 15 minutes (`python -m src.ledger tokens` by hand). Each
file is read from where the last run stopped; a file that shrank or was replaced is read again
from the start. An answer read twice, or found in two files (a resumed session), counts once.
"""
import asyncio
import errno
import hashlib
import json
import logging
import os
import re
import stat
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import case, delete, func, select, update
from sqlalchemy.dialects.postgresql import insert

from src.config import get_settings
from src.db.models import ClaudeLogFile, ClaudeLogMessage, Project

logger = logging.getLogger(__name__)

CHUNK = 500  # rows a statement
# A line longer than this is skipped unread: an answer's usage line is never near it, and a
# whole tool result can be huge
MAX_LINE = 16 * 1024 * 1024
MAX_COUNT = 2**40  # more tokens than this in one answer is not a count
SESSION_ID = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
ENTRYPOINT = re.compile(r"^[a-z0-9][a-z0-9_-]{0,19}$")
# An answer's ids: Anthropic's msg_/req_ ids, or anything as tame
MESSAGE_ID = re.compile(r"^[A-Za-z0-9_:.-]{1,120}$")
# The Forge worker's worktrees (FORGE_WORKTREE_ROOT, ~/forge-worktrees/worker/APX-12) and
# interactive Forge ones (~/forge-worktrees/<name>)
WORKTREES = "forge-worktrees"
WORKTREE_NAME = re.compile(r"^([A-Za-z]{2,5})-\d+")
# Claude Code's own model name for an answer it made up itself (an error shown as a message)
SYNTHETIC = "<synthetic>"


def log_dirs() -> list[Path]:
    """The folders to read, from CLAUDE_USAGE_LOGS. Empty: Claude Code's usual places that exist."""
    setting = get_settings().claude_usage_logs.strip()
    if setting.lower() == "off":
        return []
    if setting:
        # Normalized, so a file's saved path and its folder always compare in the same form
        return list(dict.fromkeys(Path(os.path.normpath(os.path.expanduser(p.strip())))
                                  for p in setting.split(",")
                                  if p.strip()))
    found = []
    for config in os.environ.get("CLAUDE_CONFIG_DIR", "").split(","):
        if config.strip():
            found.append(Path(config.strip()).expanduser() / "projects")
    found += [Path.home() / ".config" / "claude" / "projects", Path.home() / ".claude" / "projects"]
    found = [Path(os.path.normpath(p)) for p in found]
    return [p for p in dict.fromkeys(found) if p.is_dir()]


def count(value) -> int:
    """A token count as a log gives it; anything else is 0."""
    return value if type(value) is int and 0 <= value < MAX_COUNT else 0


def parse_time(value) -> datetime | None:
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else None


@dataclass
class Answer:
    """One answer from the API, as a session log has it."""
    key: str
    session_id: str
    cwd: str | None
    entrypoint: str | None
    model: str
    at: datetime
    input: int
    output: int
    cache_read: int
    cache_creation: int

    def merge(self, other: "Answer") -> None:
        """The same answer on another line: each count as its largest (an early line of a long
        answer can carry the output counted so far)."""
        self.input = max(self.input, other.input)
        self.output = max(self.output, other.output)
        self.cache_read = max(self.cache_read, other.cache_read)
        self.cache_creation = max(self.cache_creation, other.cache_creation)
        self.at = min(self.at, other.at)


def answer_of(line: bytes) -> Answer | None:
    """The answer a log line carries, or None. Only the fields named here are read."""
    # Most lines are prompts, tool results and the like: skip them before parsing
    if b'"usage"' not in line or b'"assistant"' not in line:
        return None
    try:
        entry = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(entry, dict) or entry.get("type") != "assistant":
        return None
    message = entry.get("message")
    usage = message.get("usage") if isinstance(message, dict) else None
    if not isinstance(usage, dict):
        return None
    model = message.get("model")
    if not isinstance(model, str) or not model or model == SYNTHETIC or len(model) > 100 \
            or not model.isprintable():
        return None
    session = entry.get("sessionId")
    at = parse_time(entry.get("timestamp"))
    if not isinstance(session, str) or not SESSION_ID.match(session) or at is None:
        return None
    message_id, request_id = message.get("id"), entry.get("requestId")
    if isinstance(message_id, str) and MESSAGE_ID.match(message_id):
        key = f"{message_id}:{request_id}" if isinstance(request_id, str) \
            and MESSAGE_ID.match(request_id) else message_id
    else:
        line_id = entry.get("uuid")
        if not isinstance(line_id, str) or not MESSAGE_ID.match(line_id):
            return None
        key = f"{session}:{line_id}"
    found = Answer(
        key=key, session_id=session,
        cwd=entry.get("cwd") if isinstance(entry.get("cwd"), str) else None,
        entrypoint=entry.get("entrypoint") if isinstance(entry.get("entrypoint"), str)
        and ENTRYPOINT.match(entry.get("entrypoint")) else None,
        model=model, at=at,
        input=count(usage.get("input_tokens")), output=count(usage.get("output_tokens")),
        cache_read=count(usage.get("cache_read_input_tokens")),
        cache_creation=count(usage.get("cache_creation_input_tokens")))
    if not (found.input or found.output or found.cache_read or found.cache_creation):
        return None
    return found


@dataclass
class FileRead:
    path: str
    inode: int
    read_to: int
    answers: dict[str, Answer] = field(default_factory=dict)
    head: str | None = None  # head_of() the file once read


def log_files(dirs: list[Path], failed: list[str] | None = None) -> Iterator[Path]:
    """Every *.jsonl file under the folders, subagents' included. Symlinks are not followed. A
    folder that could not be listed goes into failed, and the walk goes on without it."""
    def note(error: OSError) -> None:
        if failed is not None:
            failed.append(os.path.normpath(error.filename) if error.filename else str(error))

    for top in dirs:
        for folder, subfolders, files in os.walk(top, followlinks=False, onerror=note):
            subfolders.sort()
            for name in sorted(files):
                if name.endswith(".jsonl"):
                    path = Path(folder) / name
                    if not path.is_symlink():
                        yield path


HEAD_BYTES = 4096  # how much of a file's start its fingerprint covers


def head_of(fd: int, read_to: int) -> str:
    """A fingerprint of the file's first bytes, up to read_to and HEAD_BYTES: a file replaced by
    another (even one that reuses its inode and is as long) has another start."""
    return hashlib.sha256(os.pread(fd, min(read_to, HEAD_BYTES), 0)).hexdigest()


def read_file(path: Path, inode: int | None, read_to: int,
              head: str | None = None) -> FileRead | None:
    """What was added to the file since read_to (all of it if it was replaced or shrank), up to
    its last whole line. None if it is unchanged, gone or not a file (a symlink now). Any other
    error, such as no permission, is raised. Runs in a thread."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as e:
        if e.errno == errno.ELOOP:  # it became a symlink since it was listed
            return None
        raise
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode):
            return None
        same = inode == info.st_ino and read_to <= info.st_size \
            and (head is None or head == head_of(f.fileno(), read_to))
        start = read_to if same else 0
        if same and start == info.st_size:
            return None
        f.seek(start)
        done = FileRead(path=str(path), inode=info.st_ino, read_to=start)
        while True:
            line = f.readline(MAX_LINE + 1)
            if not line:
                break
            if not line.endswith(b"\n"):
                if len(line) <= MAX_LINE:
                    break  # being written: the next run reads it whole
                # Too long to read: skip to its end, it is not an answer's usage line
                while line and not line.endswith(b"\n"):
                    line = f.readline(MAX_LINE + 1)
                done.read_to = f.tell()
                continue
            done.read_to += len(line)
            answer = answer_of(line)
            if answer is None:
                continue
            if answer.key in done.answers:
                done.answers[answer.key].merge(answer)
            else:
                done.answers[answer.key] = answer
        done.head = head_of(f.fileno(), done.read_to)
        return done


class Projects:
    """Which live project a session's folder belongs to, and which kind of run it was."""

    def __init__(self, projects: list[tuple[object, str | None, str | None]],
                 worker_root: str | None = None):
        # (id, key, local_path): the longest checkout first, so a nested one wins
        self.paths = sorted(
            ((os.path.normpath(os.path.expanduser(path)), pid) for pid, _, path in projects if path),
            key=lambda p: -len(p[0]))
        self.keys = {key.upper(): pid for pid, key, _ in projects if key}
        self.worker_root = worker_root if worker_root is not None else worker_root_setting()
        self.cache: dict[str, object | None] = {}

    def by_path(self, cwd: str):
        for path, pid in self.paths:
            if under(cwd, path):
                return pid
        return None

    def by_name(self, name: str | None):
        """A worktree named after its change request, like APX-12."""
        found = WORKTREE_NAME.match(name) if name else None
        return self.keys.get(found.group(1).upper()) if found else None

    def project(self, cwd: str | None):
        if not cwd or not cwd.startswith("/"):
            return None
        cwd = os.path.normpath(cwd)
        if cwd not in self.cache:
            self.cache[cwd] = self._find(cwd)
        return self.cache[cwd]

    def _find(self, cwd: str):
        found = self.by_path(cwd)
        if found:
            return found
        if under(cwd, self.worker_root):
            found = self.by_name(Path(os.path.relpath(cwd, self.worker_root)).parts[0])
            if found:
                return found
        parts = Path(cwd).parts
        if WORKTREES in parts:
            rest = parts[parts.index(WORKTREES) + 1:]
            if rest and rest[0] == "worker":
                rest = rest[1:]
            found = self.by_name(rest[0] if rest else None)
            if found:
                return found
        # A git worktree elsewhere: the .git file at its top names the checkout it belongs to
        checkout = worktree_checkout(cwd)
        return self.by_path(checkout) if checkout else None


MAX_GIT_DEPTH = 30  # folders looked up from a session's folder for the worktree's .git file
GITDIR = re.compile(r"gitdir:\s*(\S+)/\.git/worktrees/[^/\s]+\s*$")


def worktree_checkout(cwd: str) -> str | None:
    """The main checkout of the git worktree that cwd is in, from the nearest .git above it, or
    None. Only a .git file is read (at most 1,000 bytes), never followed if it is a symlink."""
    folder = Path(cwd)
    for _ in range(MAX_GIT_DEPTH):
        path = folder / ".git"
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            if path.is_dir() and not path.is_symlink():
                return None
            fd = None
        if fd is not None:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                os.close(fd)
                return None  # a main checkout's .git folder: by_path has had its chance
            with os.fdopen(fd, "rb") as f:
                text = f.read(1000).decode("utf-8", "replace")
            found = GITDIR.match(text)
            return os.path.normpath(found.group(1)) if found else None
        if folder.parent == folder:
            return None
        folder = folder.parent
    return None


def under(path: str, folder: str | None) -> bool:
    return bool(folder) and (path == folder or path.startswith(folder.rstrip("/") + "/"))


def worker_root_setting() -> str:
    """The Forge worker's worktree folder, as CLAUDE_USAGE_WORKER_ROOT gives it (the worker's own
    FORGE_WORKTREE_ROOT is in its own settings, which the API doesn't read)."""
    root = get_settings().claude_usage_worker_root.strip() or "~/forge-worktrees/worker"
    return os.path.normpath(os.path.expanduser(root))


def origin_of(cwd: str | None, worker_root: str | None = None) -> str:
    if not cwd:
        return "other"
    if under(os.path.normpath(cwd), worker_root if worker_root is not None else worker_root_setting()):
        return "worker"
    parts = Path(cwd).parts
    if WORKTREES not in parts:
        return "other"
    rest = parts[parts.index(WORKTREES) + 1:]
    return "worker" if rest and rest[0] == "worker" else "forge"


@dataclass
class ScanResult:
    folders: list[str]
    files: int = 0
    files_read: int = 0
    answers: int = 0
    errors: list[str] = field(default_factory=list)


async def scan(session_factory=None) -> ScanResult:
    """Reads what the logs gained since the last run and saves it. Never raises for one file:
    the others are still read, and the result says what failed."""
    if session_factory is None:
        from src.db.session import AsyncSessionLocal as session_factory
    dirs = log_dirs()
    result = ScanResult(folders=[str(d) for d in dirs])
    # Folders named in CLAUDE_USAGE_LOGS must be there; the usual ones are only looked for
    missing = [d for d in dirs if not d.is_dir()]
    result.errors += [f"{d} is not a folder" for d in missing]
    async with session_factory() as db:
        known = {row.path: row for row in await db.scalars(select(ClaudeLogFile))}
        projects = Projects([tuple(r) for r in (await db.execute(
            select(Project.id, Project.key, Project.local_path)
            .where(Project.deleted_at.is_(None)))).all()])
    failed: list[str] = []
    paths = await asyncio.to_thread(
        lambda: list(log_files([d for d in dirs if d not in missing], failed)))
    result.errors += [f"could not list {folder}" for folder in failed]
    # A folder that is gone for now keeps its files' places too
    failed += [os.path.normpath(d) for d in missing]
    result.files = len(paths)
    for path in paths:
        state = known.get(str(path))
        try:
            read = await asyncio.to_thread(
                read_file, path, state.inode if state else None, state.read_to if state else 0,
                state.head if state else None)
        except OSError as e:
            result.errors.append(f"{path.name}: {type(e).__name__}")
            continue
        if read is None:
            continue
        result.files_read += 1
        result.answers += len(read.answers)
        try:
            await save(read, projects, session_factory)
        except Exception as e:
            logger.error("Could not save Claude Code tokens from %s (%s)", path.name,
                         type(e).__name__)
            result.errors.append(f"{path.name}: could not save ({type(e).__name__})")
    # Every file looked at counts as read now, changed or not: the Costs page's "last read"
    looked = [str(p) for p in paths if str(p) in known]
    if looked:
        async with session_factory() as db:
            for i in range(0, len(looked), CHUNK):
                await db.execute(update(ClaudeLogFile)
                                 .where(ClaudeLogFile.path.in_(looked[i:i + CHUNK]))
                                 .values(scanned_at=func.now()))
            await db.commit()
    # Files that are gone: their answers stay, only where-to-read-from goes. One in a folder
    # that could not be listed this time may still be there: it keeps its place
    gone = {path for path in set(known) - {str(p) for p in paths}
            if not any(under(os.path.normpath(path), folder) for folder in failed)}
    if gone:
        async with session_factory() as db:
            await db.execute(delete(ClaudeLogFile).where(ClaudeLogFile.path.in_(gone)))
            await db.commit()
    return result


async def save(read: FileRead, projects: Projects, session_factory) -> None:
    """The file's answers and how far it was read, in one transaction."""
    rows = [dict(key=a.key, session_id=a.session_id, project_id=projects.project(a.cwd),
                 origin=origin_of(a.cwd, projects.worker_root), entrypoint=a.entrypoint, model=a.model, at=a.at,
                 input_tokens=a.input, output_tokens=a.output, cache_read_tokens=a.cache_read,
                 cache_creation_tokens=a.cache_creation)
            for a in read.answers.values()]
    async with session_factory() as db:
        for i in range(0, len(rows), CHUNK):
            stmt = insert(ClaudeLogMessage).values(rows[i:i + CHUNK])
            new = stmt.excluded
            await db.execute(stmt.on_conflict_do_update(
                index_elements=[ClaudeLogMessage.key],
                set_={name: func.greatest(getattr(ClaudeLogMessage, name), getattr(new, name))
                      for name in ("input_tokens", "output_tokens", "cache_read_tokens",
                                   "cache_creation_tokens")}
                | {"at": func.least(ClaudeLogMessage.at, new.at),
                   # Read again (a resumed session's copy, a replaced file): what is known now
                   # wins over what was not known before, never the other way
                   "project_id": func.coalesce(new.project_id, ClaudeLogMessage.project_id),
                   "origin": case((new.origin != "other", new.origin),
                                  else_=ClaudeLogMessage.origin),
                   "entrypoint": func.coalesce(new.entrypoint, ClaudeLogMessage.entrypoint)}))
        stmt = insert(ClaudeLogFile).values(path=read.path, inode=read.inode, read_to=read.read_to,
                                            head=read.head, scanned_at=datetime.now(timezone.utc))
        await db.execute(stmt.on_conflict_do_update(
            index_elements=[ClaudeLogFile.path],
            set_={"inode": stmt.excluded.inode, "read_to": stmt.excluded.read_to,
                  "head": stmt.excluded.head, "scanned_at": stmt.excluded.scanned_at}))
        await db.commit()


class ScanFailed(RuntimeError):
    pass


async def run_job() -> None:
    """The claude-tokens job: a scan, and an error the supervisor sees if part of it failed."""
    result = await scan()
    if result.errors:
        raise ScanFailed("; ".join(result.errors[:5]) + (
            f" and {len(result.errors) - 5} more" if len(result.errors) > 5 else ""))
