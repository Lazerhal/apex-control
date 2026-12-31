"""Writes a project's handoff from what APEX knows happened since the last one: merged pull requests
and commits, finished tasks, change requests, decisions, solved issues and notes.

No model is involved, so nothing in it is made up. What only a person or a session can know (why, and
what they had in mind) comes from the last handoff one of them wrote, quoted with its date.
"""
import asyncio
import logging
import os
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import and_, or_, select, update

from src.db.models import ChangeRequest, Decision, DocSyncState, Handoff, KnownIssue, Note, Project, Task
from src.db.session import AsyncSessionLocal
from src.events import emit
from src.scribe.decisions import in_words, newest_first
from src.scribe.schema import load
from src.scribe.store import AUTO_TOOL, Store, live_projects, zone
from src.scribe.sync import sync_project
from src.scribe.validate import SECRETS, validate

logger = logging.getLogger(__name__)

FIRST_HANDOFF_LOOKS_BACK = timedelta(days=14)
QUOTED_FOR = timedelta(days=30)   # how long the last handoff by a person or session is repeated
STAGES = ("active-development", "live")
MAX_LINES, MAX_LINE, MAX_QUOTE = 25, 200, 1500
GIT_TIMEOUT_SECONDS = 15
# In projects.metadata, what the automatic handoffs have covered: the commits they went up to, and the
# tasks and change requests they named
MEMORY = "auto_handoff"
REMEMBERED = 300
# A task finished in a file has a day, not a time: it may seem to be from before the last handoff
TASK_DAYS = timedelta(days=3)
HANDOFF_FILE = "docs/handoff.md"
LEFT_OUT = "(left out: it looks like it holds a key, token or password)"
DECISIONS_NAMED = 8   # of the ones that stand, in every handoff
DECIDED = ("Already decided, so not to be opened again without a new reason (docs/decisions.md says why, "
           "and what would reopen each):")
# The list compose writes under it, and what one of its own lines looks like: any other line that is
# between them or right after them was typed by somebody
_DECIDED_BLOCK = re.compile(re.escape(DECIDED) + r"[ \t]*((?:\n(?:- |  ).*)*)\n*")
_NAMED = re.compile(rf"- (?:D-\d+: .*|and \d+ earlier ones|{re.escape(LEFT_OUT)})\s*")
UNDER_WAY = ("queued", "planning", "building", "review", "approved")


class GitFailed(Exception):
    pass


@dataclass
class Outcome:
    handoff: Handoff | None = None
    nothing_new: bool = False
    refused: str | None = None   # why there may be no handoff yet


def shortened(text: str, limit: int) -> str:
    """Checked before it is cut: the part that is left of a secret may not look like one."""
    if SECRETS.search(text):
        return LEFT_OUT
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def one_line(text, limit: int = MAX_LINE) -> str:
    return shortened(" ".join(str(text or "").split()), limit)


def listed(lines: list[str]) -> str:
    more = len(lines) - MAX_LINES
    # Also as a whole: "Decided: token: x" has its parts from different fields
    return "\n".join([f"- {LEFT_OUT if SECRETS.search(line) else line}" for line in lines[:MAX_LINES]]
                     + ([f"- and {more} more"] if more > 0 else []))


# ── Git ───────────────────────────────────────────────────────────

async def commits(local_path: str | None, branch: str | None, since: datetime,
                  covered: list[str] | None = None) -> tuple[list[str], list[str], bool]:
    """(what was merged or committed on the main branch, newest first; the commits that brings us to;
    whether any of it is from after `since`). Only reads the checkout, and fetches nothing.

    covered: the commits the last automatic handoff went up to. With those the time doesn't matter:
    what was merged before a handoff but came into the checkout after it counts too."""
    folder = Path(local_path).expanduser() if local_path else None
    if folder is None or not (folder / ".git").exists():
        return [], [], False
    heads = []
    for ref in (f"refs/remotes/origin/{branch or 'main'}", f"refs/heads/{branch or 'main'}"):
        if head := await _git(folder, "rev-parse", "--verify", "--quiet", ref):
            heads.append(head.strip())
    if not heads:
        return [], [], False
    log, newer = None, False
    options = ["log", "--first-parent", "--no-show-signature", "--format=%ct%x1f%s%x1f%b%x1e"]
    if covered and all(re.fullmatch(r"[0-9a-f]{40,64}", commit) for commit in covered):
        log = await _git(folder, *options, *heads, "--not", *covered, "--")
    by_time = log is None  # also when the history was rewritten and those commits are gone
    if by_time:
        log = await _git(folder, *options, f"--since={since.isoformat()}", *heads, "--")
        if log is None:
            raise GitFailed("git log")
    lines = []
    for entry in log.split("\x1e"):
        parts = entry.strip("\n").split("\x1f", 2)
        if len(parts) != 3 or not parts[0].isdigit():
            continue  # the end, or a message with such characters in it
        when, subject, body = parts
        is_newer = int(when) > since.timestamp()  # git itself looks at whole seconds
        if by_time and not is_newer:
            continue
        newer = newer or is_newer
        if merged := re.match(r"Merge pull request #(\d+) ", subject):
            title = next((line for line in body.splitlines() if line.strip()), "")
            lines.append(one_line(f"PR #{merged[1]} merged" + (f": {title}" if title else "")))
        elif subject.strip():
            lines.append(one_line(f"Commit: {subject}"))
    return lines, heads, newer


async def _git(folder: Path, *arguments: str, timeout: float | None = None) -> str | None:
    """What git prints, or None if it says no. GitFailed if it doesn't answer, or can't read the
    repo."""
    process = await asyncio.create_subprocess_exec(
        "git", "-c", "core.fsmonitor=false", "-C", str(folder), *arguments,
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env={"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", ""),
             "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1",
             "LC_ALL": "C.UTF-8"})
    try:
        output, _ = await asyncio.wait_for(process.communicate(), timeout or GIT_TIMEOUT_SECONDS)
    except BaseException as e:
        if process.returncode is None:
            process.kill()
            await process.wait()
        if isinstance(e, TimeoutError):
            raise GitFailed("no answer in time") from None
        raise
    # These two say 1 for "nothing found", and anything else is trouble
    if process.returncode not in (0, 1) and arguments[0] in ("rev-parse", "grep"):
        raise GitFailed("the repo can't be read")
    return output.decode("utf-8", "replace") if process.returncode == 0 else None


# ── What it says ──────────────────────────────────────────────────

async def what_happened(session, project: Project, since: datetime,
                        named: list[str]) -> tuple[list[list[str]], list[str]]:
    """(everything but the commits, by kind; what to remember). named: what earlier handoffs
    remembered."""
    async def rows(model, *conditions, order):
        return list(await session.scalars(
            select(model).where(model.project_id == project.id, *conditions).order_by(order)))
    requests, tasks, lines, names = [], [], [], []
    for cr in await rows(ChangeRequest, ChangeRequest.updated_at > since,
                         ChangeRequest.status.in_(("review", "approved", "merged")),
                         order=ChangeRequest.number):
        what = "merged" if cr.status == "merged" else "built, its PR is open"
        if f"{cr.key} {what}" in named:
            continue  # something else about it changed
        names.append(f"{cr.key} {what}")
        requests.append(f"{cr.key} {what}: {one_line(cr.text, 120)}"
                        + (f" ({cr.pr_url})" if cr.pr_url else ""))
    finished = or_(Task.completed_at > since, and_(Task.updated_at > since,
                                                   Task.completed_at > since - TASK_DAYS))
    for task in await rows(Task, Task.status == "done", finished, order=Task.completed_at):
        # With the time: it may have been opened again, and finished again
        name = f"{task.id} {task.completed_at.timestamp()}"
        if name in named:
            continue
        names.append(name)
        tasks.append(f"Task {task.apex_task_id or ''} done: {one_line(task.title)}")
    for issue in await rows(KnownIssue, KnownIssue.resolved_at > since, order=KnownIssue.resolved_at):
        lines.append(f"Issue solved: {one_line(issue.description)}")
    for decision in await rows(Decision, Decision.created_at > since, order=Decision.created_at):
        lines.append(f"Decided: {one_line(in_words(decision))}")
    for note in await rows(Note, Note.created_at > since, order=Note.created_at):
        lines.append(f"Note: {one_line(note.content)}")
    return [requests, tasks, lines], names


def _without_named(text: str) -> str:
    """The text without the decisions APEX had named in it, and with what somebody typed among them."""
    def typed(block: re.Match) -> str:
        lines = [line for line in block[1].splitlines() if line and not _NAMED.fullmatch(line)]
        return "\n".join(lines) + "\n\n" if lines else ""
    return _DECIDED_BLOCK.sub(typed, text)


def _quote(last: Handoff | None, name: str) -> str | None:
    """What the last handoff by a person or a session said."""
    # The decisions that stand are named anew, and one it named may be replaced since
    text = _without_named(getattr(last, name) or "").strip() if last else ""
    if not text or name == "what_is_blocked" and text.rstrip(".").casefold() in (
            "nothing", "none", "nothing that apex knows of"):
        return None
    return (f"From the handoff of {last.session_date} ({one_line(last.session_tool) or 'no tool given'}):\n"
            + shortened(text, MAX_QUOTE))


def compose(happened: str, store: Store, requests: list[ChangeRequest],
            last: Handoff | None) -> dict[str, str]:
    """The four answers. `last`: the last handoff a person or session wrote, if not too old."""
    rank = {priority: n for n, priority in enumerate(("critical", "high", "medium", "low"))}
    tasks = sorted((t for t in store.rows["task-backlog"] if t.status != "done"),
                   key=lambda t: rank.get(t.priority, len(rank)))
    issues = [i for i in store.rows["known-issues"]
              if i.severity == "critical" and i.fix_status in (None, "open", "in-progress")]
    waiting = [cr for cr in requests if cr.status in UNDER_WAY]
    failed = [cr for cr in requests if cr.status == "failed"]

    def named(task):
        return f"{task.apex_task_id or 'Task'} ({task.priority}): {one_line(task.title)}"
    remains = listed([f"{cr.key} is {cr.status}: {one_line(cr.text, 120)}" for cr in waiting]
                     + [named(t) for t in tasks]) or "There are no open tasks in APEX."
    blocked = listed(
        [f"{named(t)}, waiting for {one_line(', '.join(t.blocked_by))}" for t in tasks if t.blocked_by]
        + [f"Critical issue: {one_line(i.description)}" for i in issues]
        + [f"{cr.key} failed: {one_line(cr.text, 120)}" for cr in failed])
    review = next((cr for cr in waiting if cr.status == "review"), None)
    free = next((t for t in tasks if not t.blocked_by), None)
    if review:
        where = one_line(review.pr_url, 500) or "its PR is in review"
        following = f"See whether {review.key} can be merged: {where}."
    elif free:
        following = f"Start with {named(free)}." + (
            f"\n{one_line(free.description, 500)}" if free.description else "")
    else:
        following = "Ask the owner what comes first: APEX has no open task that can be started."
    stand = sorted((d for d in store.rows["decision-log"] if not d.replaced_by),
                   key=newest_first, reverse=True)
    decided = listed([f"{d.apex_decision_id}: {one_line(d.title, 120)}" for d in stand[:DECISIONS_NAMED]]
                     + ([f"and {len(stand) - DECISIONS_NAMED} earlier ones"]
                        if len(stand) > DECISIONS_NAMED else []))
    if decided:
        decided = f"{DECIDED}\n{decided}"

    def both(*parts):
        return "\n\n".join(part for part in parts if part)
    return {"what_was_done": happened,
            "what_remains": both(remains, _quote(last, "what_remains")),
            "what_is_blocked": both(blocked, _quote(last, "what_is_blocked"))
            or "Nothing that APEX knows of",
            "next_model_should": both(following, decided, _quote(last, "next_model_should"))}


# ── One project ───────────────────────────────────────────────────

async def write_handoff(project_id: uuid.UUID) -> Outcome | None:
    """A new handoff if something happened since the last one and the rules allow it. None if there
    is no such project."""
    # First what is in the files: a session may have written its handoff there
    synced = await sync_project(project_id)
    if synced is None:
        return None
    if unread := synced.left.get(HANDOFF_FILE):
        # A new one now would make a conflict of what a session wrote there
        return await _refused(project_id, "There is a handoff in the file that can't be read in. "
                              + "; ".join(unread))
    async with AsyncSessionLocal() as session:
        project = await session.scalar(
            select(Project).where(Project.id == project_id, Project.deleted_at.is_(None))
            .with_for_update(key_share=True))
        if project is None:
            return None
        try:
            outcome = await _write(session, project)
        except GitFailed as e:
            outcome = Outcome(refused=f"Git could not say what was merged: {e}")
        if outcome.handoff:
            await session.commit()
            await session.refresh(outcome.handoff)
    if outcome.handoff:
        await emit("handoff.created", "scribe", module="scribe", project_id=project_id,
                   payload={"handoff_id": str(outcome.handoff.id), "session_tool": AUTO_TOOL})
        try:
            await sync_project(project_id)
        except Exception:  # it is stored, and the next sync writes the file
            logger.exception("The handoff of project %s is not in its file yet", project_id)
    elif outcome.refused:
        return await _refused(project_id, outcome.refused)
    return outcome


async def _refused(project_id: uuid.UUID, reason: str) -> Outcome:
    await emit("handoff.refused", "scribe", module="scribe", project_id=project_id,
               payload={"reason": reason})
    return Outcome(refused=reason)


async def _write(session, project: Project) -> Outcome:
    store, now = await Store(session, project).load(), datetime.now(zone())
    since = store.handoff.created_at if store.handoff else now - FIRST_HANDOFF_LOOKS_BACK
    memory = (project.metadata_ or {}).get(MEMORY) or {}
    ours = store.handoff is not None and store.handoff.session_tool == AUTO_TOOL
    merged, heads, newer = await commits(project.local_path, project.primary_branch, since,
                                         memory.get("commits"))
    others, names = await what_happened(session, project, since, memory.get("named") or [])
    # Commits from before a session's handoff are most likely in it. They are named again, as one may
    # have come into the checkout later, but are no reason for a new handoff
    if not any(others) and not newer and not (merged and ours):
        return Outcome(nothing_new=True)
    # Each kind is cut by itself: many commits must not push the finished tasks out
    happened = "\n".join(listed(lines) for lines in (merged, *others) if lines)
    last = await session.scalar(
        select(Handoff).where(Handoff.project_id == project.id,
                              Handoff.session_tool.is_distinct_from(AUTO_TOOL),
                              Handoff.created_at > now - QUOTED_FOR)
        .order_by(Handoff.created_at.desc()).limit(1))
    requests = list(await session.scalars(
        select(ChangeRequest).where(ChangeRequest.project_id == project.id)
        .order_by(ChangeRequest.number)))
    answers = compose(happened, store, requests, last)
    data = {**store.data, "handoff": {**answers, "last_session_date": now.date(),
                                      "last_session_tool": AUTO_TOOL}}
    report = validate(data, project.type, project.stage, now.date())
    if blockers := report.handoff_blockers:
        return Outcome(refused="These documents are still empty: " + ", ".join(
            load()[name].title for name in blockers))
    wrong = [str(p) for p in report.problems
             if p.section == "handoff" and p.severity in ("critical", "error")]
    if wrong:
        return Outcome(refused="; ".join(wrong))
    handoff = Handoff(project_id=project.id, session_date=now.date(), session_tool=AUTO_TOOL, **answers)
    session.add(handoff)
    memory = {"commits": heads or memory.get("commits"),
              "named": ((memory.get("named") or []) + names)[-REMEMBERED:]}
    await session.execute(
        update(Project).where(Project.id == project.id)
        # Not a change to the project, so its updated_at stays
        .values(metadata_={**(project.metadata_ or {}), MEMORY: memory}, updated_at=Project.updated_at)
        .execution_options(synchronize_session=False))
    state = await session.scalar(select(DocSyncState).where(DocSyncState.project_id == project.id))
    if state:
        state.last_db_write = now
        if state.sync_status == "in_sync":  # a conflict is still one
            state.sync_status = "db_ahead"
    return Outcome(handoff=handoff)


async def write_handoffs() -> None:
    """The scheduled job, for the projects that are being worked on or live."""
    async with AsyncSessionLocal() as session:
        ids = await live_projects(session, STAGES)
    failed = 0
    for project_id in ids:
        try:
            await write_handoff(project_id)
        except Exception:
            logger.exception("The handoff of project %s could not be written", project_id)
            failed += 1
    if failed:
        raise RuntimeError(f"{failed} of {len(ids)} handoffs could not be written")
