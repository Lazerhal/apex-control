"""What a Claude session may read in APEX (the read key). See src/connector/__init__.py.

Each call runs in a transaction that Postgres itself keeps read only. Every text is passed through
the same filter as the prompt archive's: anything shaped like a key or token is hidden.

Left out on purpose (README, "What it leaves out"): costs, income, budgets and findings about them;
environment variables; paths and addresses on this PC; mail, calendar and receipts; machine readings;
notes; events; approval requests other than how many wait.
"""
import json
import re
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any, Literal

from pydantic import ConfigDict, Field
from sqlalchemy import String, Text, case, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src import approval_rules
from src.api.schemas import FINDING_CLOSED_STATUSES, RequestModel
from src.connector import Tool, ToolProblem, find_project, in_reach, label
from src.db.models import (
    ApprovalRequest, ChangeRequest, ControlState, Decision, Handoff, Idea, JobsRegistry, Project,
    Recommendation, Task, not_parked)
from src.findings_ingest.sources import REF_PREFIX
from src.forge_rules import FINISHED
from src.scribe import decisions as journal
from src.scribe.prompt_archive import safe_or_left_out
from src.scribe.schema import is_missing
from src.scribe.store import Store

TEXT = 2_000          # one field in a list
LONG_TEXT = 20_000    # one field of a single thing
ENTRIES = 6_000       # all entries of a list within one thing, such as what a task waits for
ANSWER = 40_000       # a whole list: Claude Code writes an answer over 50,000 characters to a file
MOST_UNDER_WAY = 30
NOT_OPEN_TASKS = ("done", "cancelled")
URGENCY = ("critical", "high", "medium", "low")
# Who made a finding, as the start of its reference (Draft.ref): only these are given. So not those of
# the friction log (they quote approval requests, alerts and what Hunter told Austin), none about reuse
# (they quote other projects, also one that is left out), and none about costs, income or kill scores
FINDINGS_FROM = ("sentry ", "plausible ", "posthog ", "scribe docs ", "oracle look <", "oracle answer <",
                 *(f"daily {rule} " for rule in ("down", "ci", "tag", "traffic", "search", "tasks")))
# A folder or file of this PC's users, in Linux, Windows or Windows seen from Linux. ~/repos stays: it
# says where a project is without saying whose PC this is
_POSIX = r"""/(?:home|root|mnt/[a-z])(?=[/\s'"`),;>]|$)"""
_DRIVE = r"[a-z]:[\\/](?!/)"                                  # C:\..., C:/...
_WSL = r"[\\/]{2}wsl(?:\$|\.localhost)[\\/]"
# At the start of a word, or in a link: file:///home/..., file:///C:/..., vscode://file/home/...
_START = (rf"(?:\b[a-z][a-z0-9+.-]{{0,20}}://(?:file/?)?(?:{_POSIX}|/?{_DRIVE}|(?=wsl)wsl(?:\$|\.localhost)/)"
          rf"|(?:(?<![\w/.])|(?<=\s-[IL]))(?:{_POSIX}|/?{_DRIVE}|{_WSL}))")
# A name on the way may have spaces in it. After a slash that is a guess, so it may take along a few words
# that stand between two paths; better that than to show whose folder it is
_FOLDER = r"""(?:(?:(?<=\\)[ ])?[^\s/'"`),;:<>|]+(?:(?<![.!?])[ ][^\s/'"`),;:<>|]+){0,4}/)"""
_WINDOWS_FOLDER = r"""(?:[^\\/:*?"<>|\r\n]{1,100}\\)"""
# The last name ends at a space, unless what follows reads like the rest of it: words up to a file's
# ending ("tax return.pdf") or words with a capital ("Private Folder")
_LAST = (r"""(?:(?![^\s'"`),;]*\.)[^\s'"`),;]+(?:"""
         r"""(?:[ ][^\s\\/'"`),;:]{1,60}){1,4}?(?<=\.[a-z][a-z0-9])[a-z0-9]{0,3}(?![\w.])"""
         r"""|(?:[ ](?-i:[A-Z0-9])[\w&-]{0,40}){1,5}(?![\w/]))|[^\s'"`),;]*)""")
LOCAL_PATH = re.compile(
    rf"(?im)(?:{_START}[\\/]?(?:{_WINDOWS_FOLDER}|{_FOLDER})*{_LAST})")
# One that fills a pair of quotes or brackets goes as far as they do
ENCLOSED_PATH = re.compile(
    rf"""(?im)(?P<open>["'`(<\[])(?={_START})(?:(?<=")[^"\r\n]{{1,300}}(?=")|(?<=')[^'\r\n]{{1,300}}(?=')"""
    rf"""|(?<=`)[^`\r\n]{{1,300}}(?=`)|(?<=\()[^()\r\n]{{1,300}}(?=\))|(?<=<)[^<>\r\n]{{1,300}}(?=>)"""
    rf"""|(?<=\[)[^\[\]\r\n]{{1,300}}(?=\]))""")
PATH_SHOWN = "[a path on this PC]"
# An address on the network at home or on Tailscale, old (192.168.1.20) or new (fd7a:..., fe80:...). Not
# 127.0.0.1 or ::1, which say nothing
HOME_ADDRESS = re.compile(r"(?i)(?<![\w.])(?:f[cd][\da-f]{2}|fe[89ab][\da-f])(?::[\da-f]{0,4}){2,7}(?:(?:\.\d{1,3}){3})?(?:%[\w-]+)?"
                          r"|(?<![\d.])(?:10\.\d{1,3}|192\.168|172\.(?:1[6-9]|2\d|3[01])|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7]))"
                          r"(?:\.\d{1,3}){2}(?![\d.]*\d)")
ADDRESS_SHOWN = "[an address at home]"
# A line of a handoff APEX wrote itself that quotes one of the project's notes (src/scribe/handoff.py)
NOTE_LINE = re.compile(r"(?m)^[ \t>]*- Note: .*\n?")

# Scribe's documents, each with the sections, fields and (of a table) columns it gives
DOCUMENTS: dict[str, dict[str, dict[str, tuple[str, ...]]]] = {
    "summary": {
        "project-summary": {"short_description": (), "goal": (), "status_note": (), "live_url": ()},
        "repo-access": {"github_repo": (), "visibility": (), "primary_branch": ()}},
    "tech-stack": {
        "tech-stack": {"frontend": (), "backend": (), "database": (), "hosting": (),
                       "language_versions": (), "notable_dependencies": ()},
        "local-run": {"prerequisites": (), "run_steps": (), "default_ports": (),
                      "known_local_quirks": ()},
        "deploy-method": {"deploy_trigger": (), "deploy_steps": (), "rollback_method": (),
                          "environment_promotion": ()}},
    "integrations": {"services-integrations": {
        "services": ("name", "purpose", "criticality")}},
    "what-works": {"what-works": {"working_features": ()}},
    "known-issues": {"known-issues": {"issues": (
        "description", "severity", "type", "discovered_date", "workaround", "fix_status")}},
    "risks": {"risk-log": {"risks": (
        "id", "title", "description", "likelihood", "impact", "mitigation", "status")}},
    "experiments": {"experiments": {"experiments": (
        "id", "title", "hypothesis", "method", "start_date", "end_date", "result", "conclusion")}},
    "features": {
        "product-tool-extension": {"feature_inventory": ("name", "description", "status"),
                                   "maturity_level": ()},
        "content-engine-extension": {"publishing_cadence": (), "content_pipeline": (),
                                     "content_runway": (), "seo_status": ()},
        "saas-extension": {"auth_flow": ()}},
    "handoff": {"handoff": {
        "last_session_date": (), "last_session_tool": (), "what_was_done": (), "what_remains": (),
        "what_is_blocked": (), "next_model_should": ()}},
}


class Arguments(RequestModel):
    model_config = ConfigDict(extra="forbid")


PROJECT = Field(min_length=1, max_length=30, description="The project's key, such as APX")
ANY_PROJECT = Field(default="", max_length=30,
                    description="Only this project's, by its key. Empty: every project's")


class Paged(Arguments):
    limit: int = Field(default=20, ge=1, le=50, description="How many at most")
    offset: int = Field(default=0, ge=0, le=100_000,
                        description="Where to go on: next_offset of the answer before")
    whole_texts: bool = Field(default=False, description=(
        "Long texts whole, up to 20,000 characters each. Otherwise one that is too long for a list ends in "
        "an ellipsis. To read just one entry, ask with limit 1 and its place in the list as offset"))


# ── Making an answer ──────────────────────────────────────────────

def shown(value: Any, limit: int = TEXT) -> Any:
    """The value as JSON can hold it, every text in it cleaned and at most this long."""
    if isinstance(value, str):
        value = LOCAL_PATH.sub(PATH_SHOWN, ENCLOSED_PATH.sub(rf"\g<open>{PATH_SHOWN}", value))
        value = HOME_ADDRESS.sub(ADDRESS_SHOWN, value)
        return safe_or_left_out(value, limit)[0]
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dict):
        return {shown(str(name), limit): shown(item, limit) for name, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [shown(item, limit) for item in value]
    return value if value is None or isinstance(value, (bool, int, float)) else shown(str(value), limit)


def _fitting(value: Any, whole: bool) -> Any:
    """A list within a row as far as it fits, and how many entries that leaves out: a row can't be asked
    for in parts, so one long list would make the answer too long whatever the limit."""
    if not isinstance(value, list):
        return value
    size = 0
    for n, entry in enumerate(value):
        size += len(json.dumps(entry, ensure_ascii=False))
        if n and size > (LONG_TEXT if whole else ENTRIES):
            return [*value[:n], f"({len(value) - n} more left out)"]
    return value


def page(name: str, rows: list[dict], args: Paged) -> dict:
    """The rows as one answer. rows holds one more than asked for if there are more; fewer than asked
    for are given when they would make the answer too long."""
    given, size = [], 0
    for row in rows[:args.limit]:
        row = {field: _fitting(shown(value, LONG_TEXT if args.whole_texts else TEXT), args.whole_texts)
               for field, value in row.items() if value not in (None, "", [])}
        size += len(json.dumps(row, ensure_ascii=False))
        if given and size > ANSWER:
            break
        given.append(row)
    more = len(rows) > len(given)
    return {name: given, "next_offset": args.offset + len(given) if more else None}


def _by_urgency(column):
    return case({name: n for n, name in enumerate(URGENCY)}, value=column, else_=len(URGENCY))


# ── Projects ──────────────────────────────────────────────────────

class NoArguments(Arguments):
    pass


class OneProject(Arguments):
    project: str = PROJECT


async def list_projects(db: AsyncSession, args: NoArguments) -> dict:
    open_tasks = dict((await db.execute(
        select(Task.project_id, func.count()).where(func.coalesce(Task.status, "open").not_in(NOT_OPEN_TASKS))
        .group_by(Task.project_id))).all())
    found = await db.scalars(select(Project).where(in_reach()).order_by(Project.created_at, Project.id))
    return {"projects": [
        {"project": label(p), "name": shown(p.name), "type": p.type, "stage": p.stage,
         "about": shown(p.short_description, 500), "open_tasks": open_tasks.get(p.id, 0)}
        for p in found]}


async def get_project(db: AsyncSession, args: OneProject) -> dict:
    project = await find_project(db, args.project)
    tasks = dict((await db.execute(
        select(Task.priority, func.count())
        .where(Task.project_id == project.id, func.coalesce(Task.status, "open").not_in(NOT_OPEN_TASKS))
        .group_by(Task.priority))).all())
    findings = await db.scalar(select(func.count()).select_from(Recommendation).where(
        Recommendation.project_id == project.id, *_open_findings()))
    standing = await db.scalar(select(func.count()).select_from(Decision).where(
        Decision.project_id == project.id, Decision.replaced_by.is_(None)))
    handoff = await db.scalar(select(Handoff).where(Handoff.project_id == project.id)
                              .order_by(Handoff.created_at.desc(), Handoff.id).limit(1))
    documents = await _documents(db, project)
    return {
        "project": label(project), "name": shown(project.name), "type": project.type,
        "stage": project.stage, "about": shown(project.short_description), "goal": shown(project.goal),
        "status": shown(project.status_note), "live_url": shown(project.live_url),
        "github_repo": shown(project.github_repo), "main_branch": shown(project.primary_branch),
        "documents_complete_percent": project.completeness_score,
        "documents": sorted(name for name, sections in documents.items() if sections),
        "open_tasks_by_priority": shown(tasks), "open_findings": findings,
        "decisions_that_stand": standing,
        "last_handoff": handoff and {
            "date": shown(handoff.session_date), "by": shown(handoff.session_tool),
            "done": shown(without_notes(handoff.what_was_done)),
            "remains": shown(without_notes(handoff.what_remains)),
            "blocked": shown(without_notes(handoff.what_is_blocked)),
            "next": shown(without_notes(handoff.next_model_should))}}


def without_notes(text: str | None) -> str | None:
    """A handoff's text without the notes quoted in it: notes stay inside."""
    return text and NOTE_LINE.sub("", text)


# ── Documents ─────────────────────────────────────────────────────

class OneDocument(OneProject):
    document: Literal[tuple(DOCUMENTS)] = Field(description="Which of its documents")


async def _documents(db: AsyncSession, project: Project) -> dict[str, dict]:
    """{document: {section: {field: value}}}, only what DOCUMENTS names and the project has."""
    with db.no_autoflush:  # only looking: the store gives rows without an ID one, and it isn't kept
        data = (await Store(db, project).load()).data
    found = {}
    for document, sections in DOCUMENTS.items():
        found[document] = {}
        for section, fields in sections.items():
            values = {}
            for field, columns in fields.items():
                value = (data.get(section) or {}).get(field)
                if is_missing(value):
                    continue
                if columns:
                    value = [{column: row.get(column) for column in columns
                              if not is_missing(row.get(column))}
                             for row in value if isinstance(row, dict)]
                if section == "handoff" and isinstance(value, str):
                    value = without_notes(value)
                values[field] = value
            if values:
                found[document][section] = values
    return found


async def read_document(db: AsyncSession, args: OneDocument) -> dict:
    project = await find_project(db, args.project)
    sections = (await _documents(db, project))[args.document]
    if not sections:
        raise ToolProblem(f"{label(project)} has nothing in that document yet.")
    return {"project": label(project), "document": args.document, "sections": shown(sections, LONG_TEXT)}


# ── Tasks, findings, decisions ────────────────────────────────────

class Tasks(Paged):
    project: str = ANY_PROJECT
    include_finished: bool = Field(default=False, description="Also the done and cancelled ones")


async def _of_project(db: AsyncSession, query, ref: str):
    """The query narrowed to one project, or without the parked ones, as APEX's own pages do."""
    if ref.strip():
        return query.where(Project.id == (await find_project(db, ref)).id)
    return query.where(in_reach(), not_parked())


async def list_tasks(db: AsyncSession, args: Tasks) -> dict:
    query = select(Task, Project).join(Project, Project.id == Task.project_id)
    if not args.include_finished:
        query = query.where(func.coalesce(Task.status, "open").not_in(NOT_OPEN_TASKS))
    query = (await _of_project(db, query, args.project)).order_by(
        _by_urgency(Task.priority), Task.created_at.desc(), Task.id)
    rows = (await db.execute(query.limit(args.limit + 1).offset(args.offset))).all()
    return page("tasks", [
        {"project": label(p), "task": t.apex_task_id, "title": t.title, "description": t.description,
         "priority": t.priority, "type": t.type, "status": t.status or "open",
         "effort": t.estimated_effort, "blocked_by": t.blocked_by, "added": t.created_at,
         "finished": t.completed_at} for t, p in rows], args)


class Findings(Paged):
    project: str = ANY_PROJECT
    include_closed: bool = Field(default=False, description="Also the rejected and done ones")


def _open_findings(closed: bool = False):
    signals = "\n" + func.array_to_string(Recommendation.supporting_signals, "\n", type_=Text)
    conditions = [or_(*(signals.contains(f"\n{REF_PREFIX}{made_by}", autoescape=True)
                        for made_by in FINDINGS_FROM))]
    if not closed:
        conditions.append(func.coalesce(Recommendation.status, "new").not_in(FINDING_CLOSED_STATUSES))
    return conditions


async def list_findings(db: AsyncSession, args: Findings) -> dict:
    query = (select(Recommendation, Project).join(Project, Project.id == Recommendation.project_id)
             .where(*_open_findings(args.include_closed)))
    query = (await _of_project(db, query, args.project)).order_by(
        _by_urgency(Recommendation.severity), Recommendation.generated_at.desc().nulls_last(),
        Recommendation.id)
    rows = (await db.execute(query.limit(args.limit + 1).offset(args.offset))).all()
    return page("findings", [
        {"project": label(p), "severity": f.severity, "type": f.type, "title": f.title,
         "why": f.rationale, "suggested": f.suggested_action,
         "evidence": [s for s in f.supporting_signals or [] if not s.startswith(REF_PREFIX)],
         "benefit": f.expected_benefit, "effort": f.estimated_effort, "status": f.status or "new",
         "found": f.generated_at} for f, p in rows], args)


class Decisions(Paged):
    project: str = ANY_PROJECT
    words: str = Field(default="", max_length=200, description="Words that must all be in it")
    include_replaced: bool = Field(default=False,
                                   description="Also those a later decision took the place of")


async def list_decisions(db: AsyncSession, args: Decisions) -> dict:
    # A parked project's decisions are listed too: what was decided still says why
    query = journal.listing(None, args.words, not args.include_replaced).where(in_reach())
    if args.project.strip():
        query = query.where(Project.id == (await find_project(db, args.project)).id)
    rows = (await db.execute(query.limit(args.limit + 1).offset(args.offset))).all()
    return page("decisions", [
        {"project": label(p), "decision": d.apex_decision_id, "date": d.date, "title": d.title,
         "decided": d.decision_made, "why": d.rationale, "about": d.context,
         "also_considered": d.options_considered, "would_reopen_it": d.revisit_trigger,
         "by": d.made_by, "replaced_by": d.replaced_by} for d, p in rows], args)


# ── Ideas ─────────────────────────────────────────────────────────

class OneIdea(Arguments):
    idea: str = Field(pattern=r"^[0-9a-fA-F]{6,32}$",
                      description="The idea's reference, as list_ideas gives it")


def _ideas():
    """The ideas that aren't deleted, without those that became a project that is left out."""
    return (select(Idea).outerjoin(Project, Project.id == Idea.promoted_to_project_id)
            .where(Idea.deleted_at.is_(None), Idea.promoted_to_project_id.is_(None) | in_reach()))


def _idea_ref():
    return func.replace(cast(Idea.id, String), "-", "")


async def list_ideas(db: AsyncSession, args: Paged) -> dict:
    rows = list(await db.scalars(_ideas().order_by(Idea.created_at.desc(), Idea.id)
                                 .limit(args.limit + 1).offset(args.offset)))
    return page("ideas", [
        {"idea": i.id.hex[:6], "title": i.title, "text": shown(i.raw_description, LONG_TEXT if args.whole_texts else 500),
         "status": i.status, "score": i.score_total, "recommendation": i.recommendation,
         "has_spec": bool(i.structured_description), "added": i.created_at} for i in rows], args)


async def get_idea(db: AsyncSession, args: OneIdea) -> dict:
    found = list(await db.scalars(_ideas().where(
        _idea_ref().startswith(args.idea.lower(), autoescape=True)).limit(5)))
    if not found:
        raise ToolProblem("There is no idea with that reference. list_ideas gives them.")
    if len(found) > 1:
        raise ToolProblem("More than one idea starts with that reference. Ask for one of these: "
                          + ", ".join(sorted(idea.id.hex for idea in found)))
    idea = found[0]
    return {"idea": idea.id.hex if len(args.idea) > 6 else idea.id.hex[:6], "title": shown(idea.title),
            "text": shown(idea.raw_description, LONG_TEXT), "status": idea.status,
            "score": idea.score_total, "score_why": shown(idea.score_explanation),
            "recommendation": shown(idea.recommendation), "added": shown(idea.created_at),
            "spec": shown(idea.structured_description, LONG_TEXT)}


# ── How APEX stands ───────────────────────────────────────────────

async def get_status(db: AsyncSession, args: NoArguments) -> dict:
    paused = await db.scalar(select(ControlState.paused).where(ControlState.id == 1))
    waiting = await db.scalar(select(func.count()).select_from(ApprovalRequest).where(
        ApprovalRequest.status.in_(tuple(approval_rules.OPEN)),
        ApprovalRequest.expires_at.is_(None) | (ApprovalRequest.expires_at > func.now())))
    under_way = (await db.execute(
        select(ChangeRequest, Project).join(Project, Project.id == ChangeRequest.project_id)
        .where(in_reach(), ChangeRequest.status.not_in(tuple(FINISHED)))
        .order_by(ChangeRequest.created_at.desc(), ChangeRequest.number.desc()).limit(MOST_UNDER_WAY + 1))).all()
    failing = await db.scalars(select(JobsRegistry.name).where(JobsRegistry.last_result == "failed")
                               .order_by(JobsRegistry.name))
    return {
        "paused": bool(paused), "approvals_waiting_for_hunter": waiting,
        "change_requests_under_way": [
            {"request": cr.key, "project": label(p), "status": cr.status,
             "asks_for": shown(cr.text, 300), "pull_request": shown(cr.pr_url),
             "asked": shown(cr.created_at)} for cr, p in under_way[:MOST_UNDER_WAY]],
        "older_change_requests_left_out": len(under_way) > MOST_UNDER_WAY,
        "jobs_whose_last_run_failed": list(failing)}


TOOLS = {tool.name: tool for tool in (
    Tool("list_projects", "List projects",
         "Every project in APEX: key, name, type, stage, what it is, and how many tasks are open. "
         "Start here: the other tools take the key.", NoArguments, list_projects),
    Tool("get_project", "Get a project",
         "One project: goal, status, links, which documents it has, counts of open tasks and findings, "
         "and the last handoff (what was done, what remains, what is blocked, what comes next).",
         OneProject, get_project),
    Tool("read_document", "Read a project's document",
         "One of a project's documents. Tasks, decisions and findings have tools of their own.",
         OneDocument, read_document),
    Tool("list_tasks", "List tasks",
         "Open tasks of one project or of all, the most urgent first.", Tasks, list_tasks),
    Tool("list_findings", "List findings",
         "What APEX found worth a look (errors, builds, traffic, documents behind the code), the most "
         "severe first, with its evidence. Those about money, reuse or friction are left out.",
         Findings, list_findings),
    Tool("list_decisions", "List decisions",
         "What was decided and why, the newest first. Look here before you reopen a question: a "
         "decision that stands isn't reopened without a new reason.", Decisions, list_decisions),
    Tool("list_ideas", "List ideas", "The ideas in APEX, the newest first, with their score.",
         Paged, list_ideas),
    Tool("get_idea", "Get an idea", "One idea whole, with its build spec if it has one.",
         OneIdea, get_idea),
    Tool("get_status", "Get APEX's status",
         "How APEX stands now: whether it is paused, how many approvals wait, the change requests "
         "Forge has under way, and jobs whose last run failed.", NoArguments, get_status),
)}
