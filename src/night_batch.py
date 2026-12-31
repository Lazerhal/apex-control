"""The overnight batch: work for the local model while nobody waits on it, kept for review.

Runs once a night, on the "local" model in LiteLLM only (qwen3:14b on this PC), so private repos
never leave the PC. Nothing it makes is used without a person:

1. Local reviews: every open PR of apex-control by the owner or the worker that has none for its
   latest commit gets one, as an advisory comment (src/local_review.py).
2. Summaries: what each change merged into a project lately did, in plain words, to read in the
   report, on the project's page and in /summary (src/scribe/diff_summary.py).
3. Document drafts: for each project, each document Scribe shows as missing something is drafted
   from the project's repo into night_drafts_dir/<KEY>/, never into Scribe's own folder. A draft
   is kept only if Scribe can read it back without a problem. Copying it in is a person's choice.

All run as batch jobs on the GPU broker (src/gpu_broker.py): behind Hunter's own questions, and
not while a hold is on the GPU (/gpu). A hold stops the rest of the night's work, which is left for
the next night rather than waiting for the GPU.

At the end Austin tells the owner what was done. Turned on with NIGHT_BATCH_ENABLED=true.

It is the night shift of Covert mode (master plan, Stage 3): besides its time (1:30), it starts
when the PC switches to Covert (start_in_covert, the covert-batch job), once for each switch.
A run that starts while the PC is in Covert, at either time, stops when the PC leaves Covert:
where it was, with the rest left for the next night, and Austin says so. In Covert means the mode
last switched to with success (src/machine/morpheus.py last_mode). NIGHT_BATCH_COVERT=false turns
this off. One run at a time: one that would start while another runs waits for that one and ends
with its result. Each switch to Covert gets one run: a 1:30 run that begins in it counts.
"""
import asyncio
import hashlib
import json
import logging
import os
import re
import subprocess
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import select

from src import gpu_broker, llm, local_review
from src.config import get_settings
from src.db.models import Project, not_parked
from src.db.session import AsyncSessionLocal
from src.grok_review import REPO, ReviewError, check_pr, gh
from src.scribe import diff_summary
from src.scribe.markdown import parse
from src.scribe.schema import FILES, is_missing, load
from src.scribe.validate import validate
from src.supervisor import send

logger = logging.getLogger(__name__)

# What can be drafted from a repo. Costs, metrics, risks, decisions and handoffs need a person
DRAFTED = ("docs/project-overview.md", "docs/repo-access.md", "docs/tech-stack.md",
           "docs/environment-variables.md", "docs/integrations.md", "docs/what-works.md")
MISSING = "*Missing*"
FACTS = 24_000  # characters of repo facts: with the file and the answer, inside 16,384 tokens
ANSWER_TOKENS = 4096
MODEL_ERRORS = 3  # in a row, before the drafts stop
PR_LIMIT = 200
MESSAGE_LIMIT = 4000  # what supervisor.send passes on to Telegram
SKIP_DIRS = {".git", "node_modules", ".next", "dist", "build", ".venv", "venv", "__pycache__",
             "coverage", ".turbo", ".cache"}
CODE = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".py"}
ENV_NAME = re.compile(r"(?:process\.env\.|import\.meta\.env\.|os\.environ(?:\.get)?\(?\[?[\"']"
                      r"|getenv\([\"'])([A-Z][A-Z0-9_]+)")  # short ones too: CI, TZ
ABOUT = ("README.md", "package.json", "requirements.txt", "pyproject.toml", "railway.json",
         "render.yaml", "vercel.json", "netlify.toml", "Dockerfile")

JOB = "night-batch"  # its id in src/scheduler/jobs.py
COVERT = "covert_sleep"  # the mode's name in src/machine/modes.py
# How often a run going in Covert mode looks whether the PC is still in it
COVERT_CHECK_SECONDS = 30
# A switch to Covert older than this starts nothing: the batch starts when Hunter switches, not
# hours later because APEX restarted or this was first deployed
COVERT_START_WITHIN = timedelta(hours=12)
LEFT_COVERT = "the PC left Covert mode"
# How a run ended (_run)
FINISHED, HELD, LEFT, SKIPPED = "finished", "held", "left", "skipped"
# Reads of the mode as a run begins, before it goes on without knowing it
READ_TRIES = 3
READ_RETRY_SECONDS = 2
# How long stopping the scheduler waits for the run Covert started to stop
STOP_SECONDS = 10
# Which switch to Covert a run was last started for (its request's key), so a restart doesn't
# start it again for the same one
COVERT_STATE_FILE = Path.home() / ".local/state/apex/covert-batch"

_current: asyncio.Task | None = None  # the run going now, in this process
_started: str | None = None  # the switch to Covert a run last began in, in this process
_finished: str | None = None  # the switch to Covert a run last went to its end in
# When a run last began, in this process: a switch to Covert before it has had its night, also
# when that run couldn't read the mode
_last_began: datetime | None = None
_background: set[asyncio.Task] = set()  # asyncio itself keeps no hold on running tasks
# Set only inside the run start_in_covert starts: the switch to Covert it is for. That run does
# nothing unless the PC is still in that switch when it begins
_for_switch: ContextVar[str | None] = ContextVar("covert_switch", default=None)

SYSTEM = """You fill in a project's documentation file. You get the file as it is now, with *Missing* where
a value is missing, how each field is written, and facts from the project's repository.
Rules:
- Answer with the whole file and nothing else: same front matter, same headings, same table columns.
- Replace *Missing* only where the facts support a value. Where they do not, leave *Missing*.
- Never change a value that is already there.
- Never write a secret value. Environment variables: names only, and Sensitive is yes for keys, tokens,
  passwords, secrets and database URLs.
- Be specific and short. Do not invent services, features or versions the facts do not show."""


@dataclass
class Report:
    reviewed: list[int] = field(default_factory=list)
    changes: list[str] = field(default_factory=list)  # a line each: what a merged change did
    drafted: dict[str, list[str]] = field(default_factory=dict)
    failed: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)  # told beside the rest, and no failure
    held: str | None = None  # why the rest was left for the next night

    def message(self) -> str:
        lines = ["🌙 Overnight batch"]
        if self.reviewed:
            lines.append("Local reviews: " + ", ".join(f"#{n}" for n in self.reviewed))
        if self.changes:
            lines.append("What was merged (summed up by the local model, which can be wrong):")
            lines.extend(f"- {change}" for change in self.changes)
        for key, names in self.drafted.items():
            lines.append(f"{key} drafts: " + ", ".join(Path(n).stem for n in names))
        if self.drafted:
            lines.append(f"Drafts are in {get_settings().night_drafts_dir}, to check before copying in.")
        if self.held:
            lines.append(f"Stopped early, the rest is for the next night: {self.held}")
        if self.failed:
            lines.append("Not done:")
            lines.extend(f"- {failure}" for failure in self.failed)
        if self.notes:
            lines.append("To set right:")
            lines.extend(f"- {note}" for note in self.notes)
        return "\n".join(lines)


def parts(text: str, limit: int = MESSAGE_LIMIT) -> list[str]:
    """The text in messages Telegram takes whole, split between lines where it can be."""
    out: list[str] = []
    for line in text.split("\n"):
        while len(line) > limit:
            out.append(line[:limit])
            line = line[limit:]
        if out and len(out[-1]) + 1 + len(line) <= limit:
            out[-1] += "\n" + line
        else:
            out.append(line)
    return out


class GpuHeld(Exception):
    """A hold is on the GPU (/gpu): the rest of tonight's work waits for the next night."""


async def check_gpu() -> None:
    reason = await gpu_broker.get_broker().batch_held()
    if reason:
        raise GpuHeld(reason)


async def review_open_prs(report: Report) -> None:
    prs = json.loads(await gh("pr", "list", "-R", REPO, "--state", "open", "--limit", str(PR_LIMIT), "--json",
                              "number,headRefOid,author,isCrossRepository,state"))
    for pr in prs:
        try:
            check_pr(pr)  # the code stays on this PC, so the repo need not be on Grok's list
        except ReviewError:
            continue
        number = pr["number"]
        await check_gpu()
        heading = f"### Local review of {pr['headRefOid'][:7]}"
        # One PR's trouble must not cost the others their review
        try:
            comments = json.loads(await gh("pr", "view", str(number), "-R", REPO, "--json", "comments"))
            if any(heading in (c.get("body") or "") for c in comments.get("comments", [])):
                continue
            await local_review.review(number)
            report.reviewed.append(number)
        except llm.GpuHeldError as e:
            raise GpuHeld(str(e)) from None
        except ReviewError as e:
            report.failed.append(f"review of #{number}: {e}")
        except Exception as e:
            logger.exception("The local review of #%s failed", number)
            report.failed.append(f"review of #{number}: {type(e).__name__}")


async def summarize_changes(report: Report, settings) -> None:
    model = llm.RoutedModel(diff_summary.MODEL, settings.litellm_apex_key,
                            gpu_kind=gpu_broker.BATCH, gpu_stop_on_hold=True)
    result = diff_summary.Result()
    try:
        await diff_summary.summarize_new(model, result)
    except llm.GpuHeldError as e:
        raise GpuHeld(str(e)) from None
    finally:  # also what was done before a hold, or before the PC left Covert
        report.changes += [f"{key} {summary.label}: {summary.headline}"
                           + ("" if summary.model else " (its own title)")
                           for key, summary in result.done]
        report.failed += result.failed
        report.notes += result.notes


def formats(name: str) -> str:
    """How each field of the file is written, from the schema: the model invents columns otherwise."""
    lines, schema = [], load()
    for section_name in FILES[name]:
        for spec in schema[section_name].fields.values():
            if spec.type == "enum":
                lines.append(f'{spec.title} is one of: {", ".join(spec.values)}')
            if spec.item == "row":
                header = " | ".join(c.title for c in spec.columns)
                lines.append(f'"### {spec.title}" is a table with exactly these columns: | {header} |')
                lines += [f'  Its column {c.title} is one of: {", ".join(c.values)}'
                          for c in spec.columns if c.type == "enum"]
            elif spec.type == "dict":
                lines.append(f'"### {spec.title}" is lines like "- Python: 3.12" (name, colon, value)')
            elif spec.type == "list":
                lines.append(f'"### {spec.title}" is lines starting with "- "')
    return "\n".join(lines)


def _files(repo: Path):
    for path in sorted(repo.rglob("*")):
        rel = path.relative_to(repo)
        # Never a .env file, nor anything in a folder that is not the project's own code
        if any(part in SKIP_DIRS for part in rel.parts) or path.name.startswith(".env") \
                or path.is_symlink():
            continue
        yield path, rel


def facts(repo: Path) -> str:
    """What the repo says about itself: its files, its own description, the names (never values)
    of the environment variables its code reads, and its recent commits."""
    parts = ["Files (two levels):\n" + "\n".join(str(rel) for _, rel in _files(repo)
                                                if len(rel.parts) <= 2)[:6000]]
    for name in ABOUT:
        path = repo / name
        if path.is_file() and not path.is_symlink():
            text = path.read_text(errors="replace")
            if name == "package.json":
                try:
                    data = json.loads(text)
                    text = json.dumps({k: data.get(k) for k in ("name", "engines", "scripts",
                                                                 "dependencies", "devDependencies")})
                except ValueError:
                    pass
            parts.append(f"{name}:\n{text[:5000]}")
    names = set()
    for path, _ in _files(repo):
        if path.suffix in CODE and path.is_file() and path.stat().st_size < 500_000:
            names.update(ENV_NAME.findall(path.read_text(errors="replace")))
    parts.append("Environment variable names used in the code: " + ", ".join(sorted(names)))
    log = subprocess.run(["git", "-C", str(repo), "log", "-25", "--format=%as %s"],
                         capture_output=True, text=True, timeout=30).stdout
    parts.append("Recent commits:\n" + log)
    return "\n\n".join(parts)[:FACTS]


def _clean(answer: str) -> str:
    return re.sub(r"^```[a-z]*\n|\n```\s*$", "", answer.strip()) + "\n"


def changed(old, new, where: str) -> list[str]:
    """The values that are there in `old` and that `new` changes or drops. Missing ones may be
    filled in, and rows added at the end."""
    if is_missing(old):
        return []
    if isinstance(old, dict) and isinstance(new, dict):
        return [p for k in old for p in changed(old[k], new.get(k), f"{where}, {k}")]
    if isinstance(old, list) and isinstance(new, list) and len(new) >= len(old):
        return [p for n, (o, v) in enumerate(zip(old, new), 1) for p in changed(o, v, f"{where} {n}")]
    return [] if old == new else [f"{where}: a value that was there was changed or removed"]


def problems_in(name: str, text: str, identity: dict, current: str | None = None) -> list[str]:
    """What Scribe would find wrong in this file: how it is written, and its values. With
    `current`: also another project's ID, and any value of it that was changed."""
    parsed = parse({name: text})
    if parsed.problems:
        return list(parsed.problems)
    found = []
    if current is not None:
        now = parse({name: current})
        if parsed.apex_id != now.apex_id:
            found.append(f"apex_id must stay {now.apex_id}")
        found += [p for section in FILES[name]
                  for p in changed(now.data.get(section), parsed.data.get(section), section)]
    report = validate(parsed.data, identity.get("type") or "", identity.get("stage") or "",
                      date.today())
    return found + [str(p) for p in report.problems
                    if p.section in FILES[name] and p.severity != "warning"]


async def draft_file(model, name: str, current: str, overview: str,
                     repo_facts: str) -> tuple[str | None, list[str]]:
    """(A draft of one file that Scribe reads and accepts without a problem, or None if the model
    changed nothing; the problems of the last answer if both tries failed)."""
    identity = parse({"docs/project-overview.md": overview}).data["project-identity"]
    problems: list[str] = []
    for _ in range(2):
        ask = (f"Project overview, for context:\n{overview}\n\nRepository facts:\n{repo_facts}\n\n"
               f"How the fields are written:\n{formats(name)}\n\nThe file to fill in ({name}):\n{current}")
        if problems:
            ask += "\n\nYour last answer had these problems, fix them:\n" + "\n".join(problems[:10])
        answer = _clean(await model.complete(SYSTEM, ask, task_type="night.doc_draft", sensitive=True))
        problems = problems_in(name, answer, identity, current)
        if not problems:
            return (answer if answer != current else None), []
    return None, problems


async def projects() -> list[tuple[str | None, str | None]]:
    """Each project's key and local repo folder. Not a parked one's: nothing is drafted for it, or
    told about it in the morning."""
    async with AsyncSessionLocal() as session:
        return list((await session.execute(
            select(Project.key, Project.local_path).where(Project.deleted_at.is_(None), not_parked())
            .order_by(Project.created_at))).all())


class ModelDown(Exception):
    """The model failed several times in a row: the rest would fail the same way."""


def overlap(a: Path, b: Path) -> bool:
    """Whether two folders are the same or one holds the other, once links are followed."""
    a, b = a.resolve(), b.resolve()
    return a.is_relative_to(b) or b.is_relative_to(a)


def _save(target: Path, text: str) -> None:
    """Whole or not at all, so a draft cut off by a crash is never taken for a finished one."""
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = target.with_name(target.name + ".part")
    temporary.write_text(text)
    temporary.chmod(0o600)
    os.replace(temporary, target)


async def draft_project(report: Report, model, key: str, repo: Path, folder: Path, drafts: Path,
                        errors_in_a_row: list[int]) -> None:
    overview_file = folder / "docs/project-overview.md"
    overview = overview_file.read_text() if overview_file.exists() else ""
    identity = parse({"docs/project-overview.md": overview}).data.get("project-identity", {})
    if not identity.get("type") or not identity.get("stage"):
        report.failed.append(f"{key}: its project overview gives no type and stage")
        return
    repo_facts = None
    for name in DRAFTED:
        live, target = folder / name, drafts / key / name
        source = target.with_name(target.name + ".source")  # the live file the draft was made from
        if not live.exists() or MISSING not in (current := live.read_text()):
            continue
        fingerprint = hashlib.sha256(current.encode()).hexdigest()
        if source.exists() and source.read_text().strip() == fingerprint:
            continue  # already tried on this version of the file
        if overlap(target.parent, live.parent):  # a link in the drafts folder must not reach a live file
            report.failed.append(f"{key} {Path(name).stem}: its draft folder leads into Scribe's folder")
            continue
        # A draft of an older version of the file must not pass for one of this version
        target.unlink(missing_ok=True)
        # Reading a repo takes a while: not on the API's event loop
        repo_facts = repo_facts or await asyncio.to_thread(facts, repo)
        await check_gpu()
        try:
            draft, problems = await draft_file(model, name, current, overview, repo_facts)
            errors_in_a_row[0] = 0
        except llm.GpuHeldError as e:  # not a model error: the rest waits for the next night
            raise GpuHeld(str(e)) from None
        except llm.ProviderError as e:
            report.failed.append(f"{key} {Path(name).stem}: {e}")
            errors_in_a_row[0] += 1
            if errors_in_a_row[0] >= MODEL_ERRORS:
                raise ModelDown from None
            continue
        if live.read_text() != current:
            continue  # changed while it was drafted: next night, from the new version
        if problems:
            report.failed.append(f"{key} {Path(name).stem}: draft rejected ({problems[0]})")
        elif draft:
            _save(target, draft)
            report.drafted.setdefault(key, []).append(name)
        _save(source, fingerprint + "\n")


async def draft_documents(report: Report, model, projects: list[tuple[str | None, str | None]]) -> None:
    settings = get_settings()
    docs = Path(settings.scribe_docs_dir).expanduser()
    drafts = Path(settings.night_drafts_dir).expanduser()
    if overlap(docs, drafts):
        # Scribe would read the drafts as live documents, with no person checking them first
        report.failed.append("drafts: NIGHT_DRAFTS_DIR must be outside SCRIBE_DOCS_DIR")
        return
    errors_in_a_row = [0]
    for key, local_path in projects:
        repo = Path(local_path).expanduser() if local_path else None
        folder = docs / (key or "")
        if not key or not repo or not (repo / ".git").exists() or not folder.is_dir():
            continue
        try:
            await draft_project(report, model, key, repo, folder, drafts, errors_in_a_row)
        except ModelDown:
            report.failed.append(f"drafts stopped after {MODEL_ERRORS} model errors in a row")
            return
        except GpuHeld:
            raise
        except Exception as e:  # one project's trouble must not cost the others their drafts
            logger.exception("The drafts of %s failed", key)
            report.failed.append(f"{key} drafts: {type(e).__name__}")


async def apex_paused() -> bool:
    from src.approvals import is_paused
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        return await is_paused(db)


async def work(report: Report, settings) -> None:
    """The night's work: the local reviews, the summaries, then the drafts. A hold on the GPU stops
    the rest."""
    try:
        await check_gpu()
        try:
            await review_open_prs(report)
        except GpuHeld:
            raise
        except Exception as e:
            logger.exception("The local reviews failed")
            report.failed.append(f"reviews: {e if isinstance(e, ReviewError) else type(e).__name__}")
        try:
            await summarize_changes(report, settings)
        except GpuHeld:
            raise
        except Exception as e:
            logger.exception("The summaries failed")
            report.failed.append(f"summaries: {type(e).__name__}")
        try:
            model = llm.RoutedModel("local", settings.litellm_apex_key, max_tokens=ANSWER_TOKENS,
                                    gpu_kind=gpu_broker.BATCH, gpu_stop_on_hold=True)
            await draft_documents(report, model, await projects())
        except GpuHeld:
            raise
        except Exception as e:
            logger.exception("The drafts failed")
            report.failed.append(f"drafts: {type(e).__name__}")
    except GpuHeld as e:
        logger.info("Overnight batch stopped: %s", e)
        report.held = str(e)


async def covert_stay() -> dict | None:
    """The switch to Covert the PC is in now (its request's key, and when it was done), or
    None when the mode last switched to with success is another one, or there is none."""
    from src.machine import morpheus
    async with AsyncSessionLocal() as db:
        current = (await morpheus.last_mode(db))["current"]
    return current if current and current["mode"] == COVERT else None


async def covert_now() -> tuple[dict | None, bool]:
    """(covert_stay, True), or (None, False) when the mode can't be read in READ_TRIES tries."""
    for attempt in range(1, READ_TRIES + 1):
        try:
            return await covert_stay(), True
        except Exception as e:
            logger.warning("Could not read the machine mode (%s), try %s of %s",
                           type(e).__name__, attempt, READ_TRIES)
            if attempt < READ_TRIES:
                await asyncio.sleep(READ_RETRY_SECONDS)
    return None, False


async def left_covert(known: bool = True, reads: list | None = None) -> bool:
    """True once the PC is no longer in Covert mode. A mode that can't be read is no reason to
    stop: it looks again next time. Started with the mode unknown (no read worked as the run
    began), the first read that works decides: in Covert, the switch is noted and watched from
    then on; not in Covert, it returns False and the run goes on unwatched, as a 1:30 run
    outside Covert does. reads, if given, gets each read: the stay, None (not in Covert), or
    the exception of a read that failed."""
    while True:
        await asyncio.sleep(COVERT_CHECK_SECONDS)
        try:
            stay = await covert_stay()
        except Exception as e:
            logger.warning("Could not read the machine mode (%s): the overnight batch goes on",
                           type(e).__name__)
            if reads is not None:
                reads.append(e)
            continue
        if reads is not None:
            reads.append(stay)
        if not known:
            if stay is None:
                return False
            _note_started(stay["key"])
            known = True
        elif stay is None:
            return True


async def until_left_covert(job, known: bool = True, reads: list | None = None) -> bool:
    """Runs job (a coroutine) to its end, unless the PC leaves Covert mode first: then the job is
    stopped where it is. True when it was stopped that way. known=False: whether the PC is in
    Covert is not known yet (left_covert). reads: as left_covert's (the Covert stop test)."""
    task = asyncio.ensure_future(job)
    watch = asyncio.ensure_future(left_covert(known, reads))
    try:
        await asyncio.wait({task, watch}, return_when=asyncio.FIRST_COMPLETED)
        if not task.done() and watch.result() is False:
            await task  # not in Covert after all: it runs on, unwatched
        if task.done():
            task.result()  # its own exception, if it had one
            return False
        logger.info("The PC left Covert mode: the overnight batch stops")
        return True
    finally:
        # Also when this is stopped itself (the job's time limit): nothing goes on behind it
        for running in (task, watch):
            running.cancel()
        await asyncio.gather(task, watch, return_exceptions=True)


async def run_night_batch() -> None:
    """The scheduled job, also the run that Covert mode starts (start_in_covert)."""
    global _current
    while True:
        if running():
            # One run at a time. This one takes the result of the run that is going, and ends
            # with it: the night-batch job's result (jobs_registry) never says a run ended while
            # it goes. Before the checks below, which only keep a new run from starting (/pause
            # stops none). The 1:30 run that waited on a run stopped by leaving Covert, or on one
            # that found its switch gone and did nothing, does the night's work itself, then
            logger.info("An overnight batch is already running: this one waits for it")
            if await _join(_current) not in (LEFT, SKIPPED) or _for_switch.get():
                return
            logger.info("The run it waited for left the rest undone: this one goes on")
            # That run's job has recorded its end: the row says running again while this goes,
            # so a crash now is marked interrupted, and this run's result is the last word
            # once that job has written its end (it runs in _background), never before it
            others = [task for task in _background if task is not asyncio.current_task()]
            if others:
                await asyncio.wait(others)  # wait() cancels nothing if this one is stopped
            from src.scheduler.service import record
            await record(JOB, "running")
            continue
        settings = get_settings()
        if not settings.night_batch_enabled:
            return
        if await apex_paused():
            logger.info("APEX is paused (/pause): no overnight batch tonight")
            return
        if not running():  # one may have begun while this one read the pause
            break
    # Its owner's time limit stops it (awaiting a task passes the cancel on), a joiner's doesn't
    _current = asyncio.ensure_future(_run(settings))
    await _current


def running() -> bool:
    return _current is not None and not _current.done()


async def _join(run: asyncio.Task) -> str:
    """Waits for the run that is going and ends with its result (how it ended: _run). When that
    run was stopped (its owner's time limit, or the API stopping) this one fails rather than
    looking cancelled itself; a stop aimed at this one still stops only this one."""
    try:
        return await asyncio.shield(run)
    except asyncio.CancelledError:
        if run.cancelled() and not asyncio.current_task().cancelling():
            raise RuntimeError("The overnight batch this run waited for was stopped") from None
        raise


async def _run(settings) -> str:
    """One run. Returns how it ended: FINISHED, HELD (by the GPU), LEFT (Covert) or SKIPPED."""
    report, told, outcome, finished_key = Report(), True, SKIPPED, None
    try:
        stay, known = await covert_now() if settings.night_batch_covert else (None, True)
        wanted = _for_switch.get()
        if wanted and (stay is None or stay["key"] != wanted):
            # Started for a switch to Covert the PC has left (or whose mode can't be read now):
            # never a run outside Covert. Not noted, so a switch still current is tried again
            logger.info("The PC is no longer in the switch to Covert %s: no overnight batch now",
                        wanted)
            return SKIPPED  # did nothing: a 1:30 run that waited on it does the night's run
        if stay and wanted is None and recent(stay) \
                and stay["key"] in (_finished, _last_finished()):
            # The 1:30 run, and this night's switch to Covert has had a run that went to its
            # end: one a night. One that was held, stopped or cut off leaves the rest to 1:30.
            # A switch older than COVERT_START_WITHIN (Covert for days) gets the 1:30 run again
            logger.info("The overnight batch already ran in this switch to Covert (%s)",
                        stay["key"])
            return SKIPPED
        global _last_began
        _last_began = datetime.now(timezone.utc)
        if stay or not known:
            before = _started
            if stay:
                # This switch to Covert has had its run, whoever started it (1:30 or the switch)
                _note_started(stay["key"])
            # Mode unknown (no read worked): watched as soon as a read shows Covert, and that
            # switch is noted then (left_covert)
            if await until_left_covert(work(report, settings), known):
                report.held = LEFT_COVERT
            elif not report.held and not report.failed:
                # Went to its end with nothing left over: that night's 1:30 run is skipped, once
                # the report has reached Hunter too (below). A part that failed, or a report
                # that didn't arrive, is tried again at 1:30, and its result is the job's
                finished_key = stay["key"] if stay else (_started if _started != before else None)
        else:
            await work(report, settings)
        outcome = LEFT if report.held == LEFT_COVERT else HELD if report.held else FINISHED
    finally:  # what was done is told even if the job is stopped (its time limit)
        if (report.reviewed or report.changes or report.drafted or report.failed or report.held
                or report.notes) and settings.telegram_bot_token:
            for part in parts(report.message()):
                told = await send(settings.telegram_bot_token, settings.telegram_owner_chat_id,
                                  part) and told
    if report.failed:
        raise RuntimeError(f"{len(report.failed)} parts of the overnight batch failed")
    if not told:  # the drafts would not be made again: the job's own failure is the notice
        raise RuntimeError("The overnight batch's report did not reach Telegram")
    if finished_key:
        _note_started(finished_key, finished=True)
    return outcome


def _state() -> list[str]:
    """The state file's lines: the switch's key, then "finished" once a run in it went to its
    end."""
    try:
        return COVERT_STATE_FILE.read_text().split()
    except (OSError, UnicodeDecodeError):
        return []


def _last_started() -> str | None:
    return (_state() or [None])[0]


def _last_finished() -> str | None:
    lines = _state()
    return lines[0] if lines[1:2] == ["finished"] else None


def _note_started(key: str, finished: bool = False) -> None:
    """Notes that a run began in this switch to Covert, and with finished that it went to its
    end (not held by the GPU, not stopped by leaving Covert, not cut off). Never raises: the key
    is also kept in this process, so a file that can't be written costs at most one more run
    after a restart."""
    global _started, _finished
    _started = key
    if finished:
        _finished = key
    try:
        COVERT_STATE_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        new = COVERT_STATE_FILE.with_name(COVERT_STATE_FILE.name + ".new")
        new.write_text(key + ("\nfinished\n" if finished else "\n"))
        os.replace(new, COVERT_STATE_FILE)
    except OSError as e:
        logger.error("Could not note which switch to Covert started the overnight batch (%s)",
                     type(e).__name__)


def recent(stay: dict) -> bool:
    """Whether a switch to Covert was made within COVERT_START_WITHIN."""
    at = stay["at"]
    return at is not None and datetime.now(timezone.utc) - at <= COVERT_START_WITHIN


async def stop_background() -> None:
    """When the scheduler stops: the run start_in_covert started is no scheduler job, so it is
    stopped here, before another process can take the scheduler over. Like a job cut off, it
    stays recorded as running, and the next start marks it as interrupted. It waits at most
    STOP_SECONDS: a cancel ends the run's awaits at once, and work already handed to a thread or
    another process (reading a repo, gh, the model's answer) can't be stopped from here anyway,
    so the API's shutdown never waits on it."""
    tasks = list(_background)
    if not tasks:
        return
    for task in tasks:
        task.cancel()
    _, pending = await asyncio.wait(tasks, timeout=STOP_SECONDS)
    if pending:
        logger.warning("The overnight batch didn't stop within %s s of the cancel", STOP_SECONDS)
    _background.difference_update(set(tasks) - pending)


async def start_in_covert() -> None:
    """Every minute (the covert-batch job): once the PC has switched to Covert, starts the
    overnight batch, once for that switch. It runs as the night-batch job itself (its time limit,
    and its result where the supervisor looks), in the background, so this job ends at once.
    The run itself notes the switch once it begins (_run): one that never began, because it was
    paused or turned off meanwhile, is started again the next minute it can be."""
    settings = get_settings()
    if not (settings.night_batch_enabled and settings.night_batch_covert):
        return
    if running() or _background:
        return  # a run is going, or about to begin: it's never started twice
    stay = await covert_stay()
    if stay is None or stay["key"] in (_started, _last_started()):
        return
    if not recent(stay):
        return
    if _last_began is not None and _last_began >= stay["at"]:
        return  # a run began after the switch (one that couldn't read the mode, too)
    if await apex_paused():
        return  # if Hunter resumes while the PC is still in Covert, it starts then
    logger.info("The PC switched to Covert mode (%s): the overnight batch starts", stay["key"])
    from src.scheduler.service import run_job  # it imports the job list, which imports this
    # run_job applies the night-batch job's own time limit (3 hours), as for the 1:30 run. The
    # task gets a copy of this context, so the switch it is for is set in it alone
    token = _for_switch.set(stay["key"])
    try:
        task = asyncio.get_running_loop().create_task(run_job(JOB))
    finally:
        _for_switch.reset(token)
    _background.add(task)
    task.add_done_callback(_background.discard)
