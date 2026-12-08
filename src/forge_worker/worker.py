"""The Forge worker: takes queued change requests oldest first and builds them one at a time.

A change request goes queued -> building -> review (a PR is open) or failed (with the reason).
"""
import asyncio
import json
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from src.db.models import ChangeRequest, Handoff, Project
from src.events import emit
from src.forge_rules import FINISHED, can_transition
from src.forge_worker.runner import ClaudeRun, run_claude, run_command
from src.forge_worker.settings import WorkerSettings

logger = logging.getLogger(__name__)

SOURCE = "forge_worker"
ACTOR = "forge-worker"
# Held while a job runs, so two workers never build at the same time
LOCK_KEY = 0x464F524745  # "FORGE"
SUPPORTED_MODELS = frozenset({"claude"})
MAX_ERROR_LENGTH = 4000
MAX_CLAUDE_MD_LENGTH = 50_000
# The only MCP configuration Claude gets: no servers
EMPTY_MCP_CONFIG = '{"mcpServers":{}}'


@dataclass
class Job:
    id: uuid.UUID
    key: str  # e.g. APX-12
    text: str
    model: str
    status: str  # building, or failed if it could not start
    project_id: uuid.UUID
    project_key: str
    local_path: str | None
    base_branch: str
    branch: str
    worktree: Path
    handoff: dict | None
    # From an earlier attempt at this request, if it was queued again after failing
    previous_worktree: str | None = None
    previous_pr: str | None = None

    def payload(self, **extra) -> dict:
        return {"change_request_id": str(self.id), "key": self.key, **extra}


class Worker:
    def __init__(self, settings: WorkerSettings, engine: AsyncEngine):
        self.settings = settings
        self.engine = engine
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        self.recovered = False

    # ── The loop ──────────────────────────────────────────────────

    async def run_forever(self) -> None:
        logger.info("Forge worker started: max %d turns, %g minute timeout",
                    self.settings.max_turns, self.settings.timeout_minutes)
        while True:
            try:
                busy = await self.run_once()
            except Exception:
                logger.exception("Forge worker poll failed")
                busy = False
            if not busy:
                await asyncio.sleep(self.settings.poll_seconds)

    async def run_once(self) -> bool:
        """Builds the oldest queued change request, if no other worker is building. True if it did."""
        async with self.engine.connect() as conn:
            locked = (await conn.execute(text("select pg_try_advisory_lock(:k)"),
                                         {"k": LOCK_KEY})).scalar()
            await conn.commit()  # the lock belongs to the session, not the transaction
            if not locked:
                return False
            try:
                if not self.recovered:
                    await self.recover()
                    self.recovered = True
                job = await self.claim()
                if job is None:
                    return False
                if job.status == "building":
                    await self.build(job)
                return True
            finally:
                await conn.execute(text("select pg_advisory_unlock(:k)"), {"k": LOCK_KEY})
                await conn.commit()

    # ── Claiming ──────────────────────────────────────────────────

    async def recover(self) -> None:
        """Fails builds a previous worker left unfinished (killed, crashed, power cut).

        Runs once, holding the lock, so no other worker can be building them.
        """
        async with self.sessions() as session:
            rows = (await session.execute(
                select(ChangeRequest, Project.key)
                .join(Project, Project.id == ChangeRequest.project_id)
                .where(ChangeRequest.status == "building",
                       ChangeRequest.branch == func.concat("forge/", ChangeRequest.key))
                .with_for_update(of=ChangeRequest))).all()
            for cr, _ in rows:
                cr.status, cr.error = "failed", "the Forge worker stopped during the build and restarted"
                cr.finished_at = datetime.now(timezone.utc)
            await session.commit()
        for cr, project_key in rows:
            job = Job(id=cr.id, key=cr.key, text="", model=cr.model, status="failed",
                      project_id=cr.project_id, project_key=project_key, local_path=None,
                      base_branch="", branch=cr.branch, worktree=Path(cr.worktree_path or "."),
                      handoff=None)
            logger.warning("Forge job %s was left building; marked failed", cr.key)
            await self.status_event(job, "building", "failed")
            await self.event("forge.job_failed", job, "error", error=cr.error)

    async def claim(self) -> Job | None:
        """Moves the oldest queued request to building, or to failed if its model is not supported."""
        async with self.sessions() as session:
            row = (await session.execute(
                select(ChangeRequest, Project)
                .join(Project, Project.id == ChangeRequest.project_id)
                .where(ChangeRequest.status == "queued", Project.deleted_at.is_(None))
                .order_by(ChangeRequest.created_at, ChangeRequest.number, ChangeRequest.id)
                .limit(1)
                .with_for_update(of=ChangeRequest, skip_locked=True))).one_or_none()
            if row is None:
                return None
            cr, project = row
            handoff = (await session.execute(
                select(Handoff).where(Handoff.project_id == project.id)
                .order_by(Handoff.created_at.desc()).limit(1))).scalar_one_or_none()
            job = Job(
                id=cr.id, key=cr.key, text=cr.text, model=cr.model, status="building",
                project_id=project.id, project_key=project.key, local_path=project.local_path,
                base_branch=project.primary_branch or "main", branch=f"forge/{cr.key}",
                worktree=self.settings.worktree_root / cr.key,
                handoff=None if handoff is None else {
                    "date": str(handoff.session_date), "done": handoff.what_was_done,
                    "remains": handoff.what_remains, "blocked": handoff.what_is_blocked,
                    "next": handoff.next_model_should},
                previous_worktree=cr.worktree_path, previous_pr=cr.pr_url)
            error = None
            cr.pr_url, cr.pr_number, cr.turns_used = None, None, 0  # this attempt starts clean
            if cr.model not in SUPPORTED_MODELS:
                job.status = "failed"
                error = (f"model '{cr.model}' is not yet supported by the Forge worker "
                         "(Forge Lite comes in a later release)")
                cr.finished_at = datetime.now(timezone.utc)
            else:
                cr.branch, cr.worktree_path = job.branch, str(job.worktree)
            cr.status, cr.error = job.status, error
            await session.commit()
        await self.status_event(job, "queued", job.status)
        if error:
            await self.event("forge.job_failed", job, "error", error=error)
        else:
            await self.event("forge.job_started", job, model=job.model, branch=job.branch,
                             worktree_path=str(job.worktree))
        return job

    # ── Building ──────────────────────────────────────────────────

    async def build(self, job: Job) -> None:
        try:
            if problem := await self.prepare_worktree(job):
                await self.finish(job, "failed", problem)
                return
            await self.event("forge.worktree_created", job, branch=job.branch,
                             worktree_path=str(job.worktree), base=f"origin/{job.base_branch}")
            run = await run_claude(self.claude_args(), self.prompt(job), str(job.worktree),
                                   self.settings.timeout_minutes * 60,
                                   watch=lambda: self.wait_until_not_building(job))
            cost = (run.result or {}).get("total_cost_usd")
            await self.event("forge.claude_finished", job, "ok" if run.succeeded else "error",
                             cost_usd=cost if isinstance(cost, (int, float)) else None,
                             turns_used=run.turns, timed_out=run.timed_out,
                             stopped_because=run.stopped, exit_code=run.exit_code,
                             session_id=(run.result or {}).get("session_id"))
            await self.conclude(job, run)
        except asyncio.CancelledError:
            await self.finish(job, "failed", "the Forge worker was stopped during the build")
            raise
        except Exception as e:
            logger.exception("Forge job %s failed", job.key)
            await self.finish(job, "failed", f"Forge worker error: {type(e).__name__}: {e}")

    async def git(self, *args: str, cwd: str) -> str | None:
        """Runs git; None if it worked, else what went wrong."""
        result = await run_command([self.settings.git_bin, *args], cwd,
                                   self.settings.command_timeout_seconds)
        return None if result.ok else f"git {args[0]} failed: {result.message()}"

    async def wait_until_not_building(self, job: Job) -> str:
        """Returns the request's new status once it is no longer building (e.g. cancelled)."""
        while True:
            await asyncio.sleep(self.settings.status_check_seconds)
            try:
                async with self.sessions() as session:
                    status = (await session.execute(select(ChangeRequest.status).where(
                        ChangeRequest.id == job.id))).scalar_one_or_none()
            except Exception:
                logger.warning("Could not check the status of %s; build goes on", job.key)
                continue
            if status != "building":
                return str(status)

    def rules_problem(self) -> str | None:
        """Why the rules file cannot be trusted, or None. Claude -p silently ignores a bad one."""
        path = self.settings.rules_file
        try:
            rules = json.loads(path.read_text())
        except FileNotFoundError:
            return f"rules file {path} not found; Claude will not run without it"
        except (OSError, ValueError) as e:
            return f"rules file {path} could not be read as JSON ({e}); Claude will not run without it"
        permissions = rules.get("permissions") if isinstance(rules, dict) else None
        if not isinstance(permissions, dict) or not all(
                isinstance(permissions.get(k), list) for k in ("allow", "deny")):
            return f"rules file {path} has no permissions allow and deny lists; Claude will not run without them"
        return None

    async def prepare_worktree(self, job: Job) -> str | None:
        """Makes the job's worktree and branch from fresh origin/<base>; None, or why it could not."""
        if problem := self.rules_problem():
            return problem
        local = str(Path(job.local_path).expanduser()) if job.local_path else None
        if not local or not (Path(local) / ".git").exists():
            return f"project {job.project_key} has no local git checkout (local_path) to work from"
        if job.previous_worktree == str(job.worktree) and not job.previous_pr:
            # This request was queued again after failing: its last attempt's worktree and
            # branch go, so it starts again from fresh origin
            if job.worktree.exists():
                if problem := await self.git("worktree", "remove", "--force", str(job.worktree),
                                             cwd=local):
                    return problem
            await self.git("worktree", "prune", cwd=local)
            await self.git("branch", "-D", job.branch, cwd=local)  # may not exist: fine
        elif job.previous_pr:
            return (f"an earlier attempt opened {job.previous_pr}; close it and remove worktree "
                    f"{job.worktree} and branch {job.branch} before queueing the request again")
        if job.worktree.exists():
            return (f"{job.worktree} already exists; remove that worktree and its branch "
                    f"{job.branch}, then queue the request again")
        job.worktree.parent.mkdir(parents=True, exist_ok=True)
        return (await self.git("fetch", "origin", job.base_branch, cwd=local)
                or await self.git("worktree", "add", "-b", job.branch, str(job.worktree),
                                  f"origin/{job.base_branch}", cwd=local))

    def claude_args(self) -> list[str]:
        s = self.settings
        args = [s.claude_bin, "-p", "--output-format", "stream-json", "--verbose",
                "--permission-mode", "acceptEdits",
                # Nobody is there to approve: anything that would ask is refused and reported
                "--permission-prompts", "none",
                # Only the user's settings plus the Forge rules: a repo cannot widen its own rules
                "--setting-sources", "user", "--settings", str(s.rules_file),
                # No MCP servers at all, plugin ones included: a headless run that started the
                # Telegram plugin would poll the same bot and knock out the live connection.
                # --strict-mcp-config skips servers from .mcp.json, ~/.claude.json and plugins,
                # and the empty --mcp-config is the only source left. Never add --channels,
                # --plugin-dir or --plugin-url here.
                "--strict-mcp-config", f"--mcp-config={EMPTY_MCP_CONFIG}",
                "--max-turns", str(s.max_turns)]
        if s.claude_model:
            args += ["--model", s.claude_model]
        return args

    def prompt(self, job: Job) -> str:
        claude_md = job.worktree / "CLAUDE.md"
        rules = (claude_md.read_text(errors="replace")[:MAX_CLAUDE_MD_LENGTH]
                 if claude_md.is_file() else "(this project has no CLAUDE.md)")
        if job.handoff:
            h = job.handoff
            handoff = (f"Session of {h['date']}\n- Done: {h['done']}\n- Remains: {h['remains']}\n"
                       f"- Blocked: {h['blocked']}\n- Next session should: {h['next']}")
        else:
            handoff = "(no handoff recorded for this project)"
        return f"""You are Forge, working unattended on change request {job.key} for project {job.project_key}.
You are in a git worktree on branch {job.branch}, made from origin/{job.base_branch}.

# The request
{job.text}

# How to work
- Work only in this worktree and on branch {job.branch}. Do not switch branches.
- Never read, print or edit .env files, tokens or other secrets.
- Keep the change small. Run the project's build or tests if they exist and fix failures.
- For a large change (security, auth, database or more than ~200 changed lines), run /code-review on the diff before opening the PR and fix what it finds.
- When done: commit, push with `git push -u origin {job.branch}`, and open a PR against {job.base_branch} with `gh pr create`. Put {job.key} at the start of the PR title.
- Never merge and never deploy.
- Nobody can answer questions or approve commands while you run. If a command is refused, do not work around it: finish what you can and name the refused command in your last message.

# The project's CLAUDE.md
{rules}

# The last handoff
{handoff}
"""

    async def find_pr(self, job: Job) -> tuple[str, int] | str | None:
        """The open PR for the job's branch as (url, number), None if there is none, or an error."""
        result = await run_command(
            [self.settings.gh_bin, "pr", "list", "--head", job.branch, "--state", "open",
             "--json", "number,url", "--limit", "1"],
            str(job.worktree), self.settings.command_timeout_seconds)
        if not result.ok:
            return f"could not look up the PR with gh: {result.message()}"
        try:
            prs = json.loads(result.out)
            return (str(prs[0]["url"]), int(prs[0]["number"])) if prs else None
        except (ValueError, KeyError, IndexError, TypeError):
            return f"could not read gh's answer: {result.out[:200]!r}"

    async def conclude(self, job: Job, run: ClaudeRun) -> None:
        s = self.settings
        problems = []
        if run.timed_out:
            problems.append(f"timed out after {s.timeout_minutes:g} minutes")
        if denials := run.denials:
            problems.append(f"needs approval in headless mode: {', '.join(denials)} "
                            f"(add to the allow rules in {s.rules_file} if safe)")
        if run.hit_turn_cap:
            problems.append(f"hit the turn cap ({s.max_turns} turns) before finishing")
        if not problems and not run.succeeded:
            problems.append(f"Claude Code failed (exit code {run.exit_code}): {run.summary}")
        fields = {"turns_used": run.turns}
        pr = await self.find_pr(job)
        if isinstance(pr, tuple):
            fields["pr_url"], fields["pr_number"] = pr
        elif isinstance(pr, str):
            problems.append(pr)
        elif not problems:
            problems.append(f"Claude Code finished without opening a PR: {run.summary}")
        if problems:
            await self.finish(job, "failed", "; ".join(problems), **fields)
        else:
            await self.finish(job, "review", None, **fields)

    async def finish(self, job: Job, new: str, error: str | None, **fields) -> None:
        """Records the outcome, unless someone else changed the request's status meanwhile."""
        error = error[:MAX_ERROR_LENGTH] if error else None
        async with self.sessions() as session:
            cr = (await session.execute(select(ChangeRequest).where(ChangeRequest.id == job.id)
                                        .with_for_update())).scalar_one_or_none()
            current = cr.status if cr else None
            if current != "building" or not can_transition(current, new):
                await session.rollback()
                logger.warning("Forge job %s ended as %s, but it is now %s; left as it is",
                               job.key, new, current)
                await self.event("forge.job_discarded", job, "error", outcome=new, now=current)
                return
            for name, value in fields.items():
                setattr(cr, name, value)
            cr.status, cr.error = new, error
            cr.finished_at = datetime.now(timezone.utc) if new in FINISHED else None
            await session.commit()
        await self.status_event(job, "building", new)
        turns = fields.get("turns_used")
        if new == "review":
            await self.event("forge.pr_opened", job, pr_url=fields["pr_url"],
                             pr_number=fields["pr_number"], turns_used=turns)
        else:
            await self.event("forge.job_failed", job, "error", error=error[:500], turns_used=turns,
                             pr_url=fields.get("pr_url"))

    # ── Events ────────────────────────────────────────────────────

    async def event(self, kind: str, job: Job, status: str = "ok", cost_usd=None, **payload):
        await emit(kind, SOURCE, module="forge", project_id=job.project_id, actor=ACTOR,
                   status=status, cost_usd=cost_usd, payload=job.payload(**payload),
                   session_factory=self.sessions)

    async def status_event(self, job: Job, old: str, new: str) -> None:
        """The same event the API emits for a status change, so the feed shows both alike."""
        await self.event("change_request.status_changed", job,
                         "error" if new == "failed" else "ok", **{"from": old, "to": new})
