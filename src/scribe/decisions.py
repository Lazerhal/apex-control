"""The decision journal: what was decided on each project and why, so that a later session goes on from
it instead of opening it again.

The decisions are the rows of the decision log (docs/decisions.md), which could only be added in that
file before. They are logged with /decide in Telegram, on the dashboard's Decisions page, or here, by
a Claude session on this PC:

    .venv/bin/python -m src.scribe.decisions list APX              # the ones that stand
    .venv/bin/python -m src.scribe.decisions list APX backup --all # with a word in them, replaced ones too
    .venv/bin/python -m src.scribe.decisions show APX D-12
    .venv/bin/python -m src.scribe.decisions add APX "Backups go to Google Drive" \\
        --why "Free up to 15 GB" --reopen "They grow past 15 GB" --by "Claude Code"

A decision is not changed when the owner changes their mind: a new one takes its place
(--instead-of D-12), and the old one stays, with what replaced it. No model is involved.
"""
import argparse
import asyncio
import re
import sys
import uuid
from datetime import date, datetime

from sqlalchemy import Text, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import Decision, Project
from src.db.session import AsyncSessionLocal
from src.events import emit
from src.scribe.markdown import MISSING
from src.scribe.store import DECISIONS_DELETED, zone
from src.scribe.validate import SECRET, validate

SECTION = "decision-log"
# The most characters each field takes. The first two are their columns' own limits
LIMITS = {"title": 200, "made_by": 100, "decision_made": 5000, "rationale": 5000, "context": 5000,
          "revisit_trigger": 2000}
MAX_OPTIONS, OPTION_CHARS = 20, 500
NAMES = {"title": "The title", "made_by": "Who decided it", "decision_made": "The decision",
         "rationale": "The reason", "context": "What it was about", "options_considered": "The options",
         "revisit_trigger": "What would reopen it", "date": "The date"}
NEEDED = {"decision_made": "Say what was decided.",
          "rationale": "Say why: without the reason it would only be opened again."}
TITLE_CHARS = 120   # of a title made from the decision itself
_REF = re.compile(r"(?:D-?)?(\d{1,8})", re.IGNORECASE)
_SENTENCE_END = re.compile(r"(\S+)[.!?]\s+(?=[^a-z\s\d])")
# Before a full stop, these don't end a sentence, nor does a word with a full stop in it (U.S.)
_SHORT = {"no", "nos", "st", "vs", "approx", "etc", "mr", "mrs", "ms", "dr", "inc", "ltd", "co", "min", "max"}


class DecisionProblem(Exception):
    """Why something can't be done, for the person who asked. status: the HTTP code for it."""

    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


def title_from(decision: str) -> str:
    """The first sentence of a decision, or as much of it as a title should have."""
    text = " ".join(decision.split())
    for end in _SENTENCE_END.finditer(text):
        word = end[1].lstrip("(\"'").casefold()
        if end.end(1) > TITLE_CHARS:
            break
        if end.end(1) >= 8 and len(word) > 1 and "." not in word and word not in _SHORT:
            return text[:end.end(1)]
    if len(text) <= TITLE_CHARS:
        return text.rstrip(".") or text
    return (text[:TITLE_CHARS].rsplit(" ", 1)[0] or text[:TITLE_CHARS]).rstrip(" ,.;:") + "…"


def in_words(decision: Decision) -> str:
    """The title and the decision, or only the decision when the title is just its beginning."""
    said = " ".join(decision.decision_made.split())
    return said if said.startswith(decision.title.rstrip("…")) else f"{decision.title}: {said}"


# ── Reading ───────────────────────────────────────────────────────

def newest_first(decision: Decision) -> tuple:
    return decision.date, decision.created_at


def listing(project_id: uuid.UUID | None = None, words: str = "", standing: bool = False):
    """A query for (decision, its project), the newest first, of the projects that aren't deleted.
    words: each must be somewhere in the decision."""
    query = select(Decision, Project).join(Project, Project.id == Decision.project_id).where(
        Project.deleted_at.is_(None))
    if project_id:
        query = query.where(Decision.project_id == project_id)
    if standing:
        query = query.where(Decision.replaced_by.is_(None))
    text = func.concat_ws(" ", Decision.apex_decision_id, Decision.title, Decision.decision_made,
                          Decision.rationale, Decision.context,
                          func.array_to_string(Decision.options_considered, " "),
                          Decision.revisit_trigger, type_=Text)
    for word in words.split():
        query = query.where(text.icontains(word, autoescape=True))
    return query.order_by(Decision.date.desc(), Decision.created_at.desc(), Decision.id)


async def _all(session: AsyncSession, project_id: uuid.UUID) -> list[Decision]:
    return list(await session.scalars(select(Decision).where(Decision.project_id == project_id)))


def _number(ref: str | None) -> int:
    """12 for D-012, d-12 or 12; 0 for anything else."""
    number = _REF.fullmatch(ref or "")
    return int(number[1]) if number else 0


def _named(decisions: list[Decision], ref: str) -> Decision | None:
    """The decision a person means with D-012, d-12 or 12."""
    ref = ref.strip()
    if exact := next((d for d in decisions if d.apex_decision_id == ref.upper()), None):
        return exact
    number = _number(ref)
    return next((d for d in decisions if number and _number(d.apex_decision_id) == number), None)


async def find(session: AsyncSession, project_id: uuid.UUID, ref: str) -> Decision | None:
    return _named(await _all(session, project_id), ref)


async def replaced_ones(session: AsyncSession, project_ids) -> dict[tuple[uuid.UUID, str], list[str]]:
    """{(project, ID of a decision): the IDs of those it took the place of}."""
    found: dict[tuple[uuid.UUID, str], list[str]] = {}
    for project_id, ref, by in await session.execute(
            select(Decision.project_id, Decision.apex_decision_id, Decision.replaced_by)
            .where(Decision.project_id.in_(set(project_ids)), Decision.replaced_by.is_not(None),
                   Decision.apex_decision_id.is_not(None))
            .order_by(Decision.apex_decision_id)):
        found.setdefault((project_id, by), []).append(ref)
    return found


# ── Writing ───────────────────────────────────────────────────────
# The caller has the project's row locked, as Scribe's sync does: writes to one project take turns

async def locked_project(session: AsyncSession, condition) -> Project | None:
    return await session.scalar(select(Project).where(condition, Project.deleted_at.is_(None))
                                .with_for_update(key_share=True))


def _cleaned(values: dict) -> dict:
    """The values as they are stored: trimmed, and nothing instead of an empty text."""
    cleaned = {}
    for name, value in values.items():
        if name == "options_considered":
            value = [option.strip() for option in value or [] if option.strip()] or None
            if value and (len(value) > MAX_OPTIONS or any(len(o) > OPTION_CHARS for o in value)):
                raise DecisionProblem(f"At most {MAX_OPTIONS} options, of {OPTION_CHARS} characters each.")
        elif name in LIMITS:
            value = (value or "").strip()
            if value in ("", MISSING):  # docs/decisions.md reads MISSING as nothing too
                value = None
            if name == "title" and value:
                value = " ".join(value.split())
            if value and len(value) > LIMITS[name]:
                raise DecisionProblem(f"{NAMES[name]} can have {LIMITS[name]} characters at most.")
        cleaned[name] = value
    return cleaned


def _check(decision: Decision, project: Project) -> None:
    """Refuses what Scribe could not write to docs/decisions.md or read back from there: one such row
    would keep the whole file from being written."""
    for name, message in NEEDED.items():
        if not getattr(decision, name):
            raise DecisionProblem(message)
    row = {"id": "D-000", **{name: getattr(decision, name) for name in NAMES}}
    for problem in validate({SECTION: {"decisions": [row]}}, project.type, project.stage,
                            datetime.now(zone()).date()).problems:
        if problem.section != SECTION:
            continue
        raise DecisionProblem("Not saved: it " + SECRET + "." if problem.message == SECRET
                              else f"Not saved: {problem.message.removeprefix('row 1, ')}.")


def _next_ref(project: Project, decisions: list[Decision]) -> str:
    deleted = (project.metadata_ or {}).get(DECISIONS_DELETED) or []
    return f"D-{max([0, *deleted, *(_number(d.apex_decision_id) for d in decisions)]) + 1:03d}"


async def record(session: AsyncSession, project: Project, values: dict,
                 instead_of: str | None = None) -> Decision:
    """Adds a decision, not committed yet. instead_of: the ID of the one whose place it takes."""
    others = await _all(session, project.id)
    old = None
    if instead_of:
        if (old := _named(others, instead_of)) is None:
            raise DecisionProblem(f"There is no decision {instead_of.strip()[:20]} on this project.", 404)
        if old.replaced_by:
            raise DecisionProblem(f"{old.apex_decision_id} was already replaced by {old.replaced_by}. "
                                  "Name that one instead, if it is the one that changes.", 409)
    now = datetime.now(zone())
    values = _cleaned({name: values.get(name) for name in NAMES})
    if values["decision_made"] and not values["title"]:
        values["title"] = title_from(values["decision_made"])
    decision = Decision(project_id=project.id, apex_decision_id=_next_ref(project, others),
                        created_at=now,
                        **{**values, "date": values["date"] or now.date(),
                           "made_by": values["made_by"] or project.owner})
    _check(decision, project)
    session.add(decision)
    if old is not None:
        old.replaced_by = decision.apex_decision_id
    await session.flush()
    return decision


def change(project: Project, decision: Decision, values: dict) -> None:
    """Corrects how a decision is written down. One that was changed is a new decision instead."""
    values = _cleaned(values)
    # A title that was made from the decision goes along with it
    made = decision.title == title_from(decision.decision_made)
    if not values.get("title") and ("title" in values or made and values.get("decision_made")):
        values["title"] = title_from(values.get("decision_made") or decision.decision_made)
    if "made_by" in values and not values["made_by"]:
        values["made_by"] = project.owner
    for name, value in values.items():
        if name == "date" and value is None:
            raise DecisionProblem("Give it a date.")
        setattr(decision, name, value)
    _check(decision, project)


async def remove(session: AsyncSession, project: Project, decision: Decision) -> None:
    """Takes out a decision that should never have been logged. What it had replaced is replaced by
    what replaced it, or stands again. Its number is not given out again."""
    for other in await _all(session, decision.project_id):
        if decision.apex_decision_id and other.replaced_by == decision.apex_decision_id:
            other.replaced_by = decision.replaced_by
    metadata = project.metadata_ or {}
    deleted = {*(metadata.get(DECISIONS_DELETED) or []), _number(decision.apex_decision_id)} - {0}
    await session.execute(
        update(Project).where(Project.id == project.id)
        # Not a change to the project, so its updated_at stays
        .values(metadata_={**metadata, DECISIONS_DELETED: sorted(deleted)}, updated_at=Project.updated_at)
        .execution_options(synchronize_session=False))
    await session.delete(decision)


# ── Command line ──────────────────────────────────────────────────

def line(decision: Decision) -> str:
    gone = f" (replaced by {decision.replaced_by})" if decision.replaced_by else ""
    return f"{decision.apex_decision_id or 'D-?'}  {decision.date}  {decision.title}{gone}"


def described(decision: Decision, replaces: list[str]) -> str:
    parts = [("Decided", decision.decision_made), ("Why", decision.rationale),
             ("What it was about", decision.context),
             ("Options", "; ".join(decision.options_considered or [])),
             ("Reopen if", decision.revisit_trigger), ("By", decision.made_by),
             ("Takes the place of", ", ".join(replaces))]
    return "\n".join([line(decision), *(f"{name}: {text}" for name, text in parts if text)])


async def _main(args) -> int:
    key = args.key.upper()
    try:
        async with AsyncSessionLocal() as session:
            if args.action == "add":
                project = await locked_project(session, Project.key == key)
            else:
                project = await session.scalar(select(Project).where(Project.key == key,
                                                                     Project.deleted_at.is_(None)))
            if project is None:
                raise DecisionProblem(f"There is no project {key}.")
            if args.action == "list":
                rows = (await session.execute(listing(
                    project.id, " ".join(args.words), standing=not args.all))).all()
                print("\n".join(line(decision) for decision, _ in rows)
                      or "No decisions" + (" with those words." if args.words else " yet."))
                return 0
            if args.action == "show":
                decision = await find(session, project.id, args.ref)
                if decision is None:
                    raise DecisionProblem(f"There is no decision {args.ref} on {key}.")
                replaces = await replaced_ones(session, [project.id])
                print(described(decision, replaces.get((project.id, decision.apex_decision_id), [])))
                return 0
            decision = await record(session, project, {
                "decision_made": args.decision, "rationale": args.why, "title": args.title,
                "context": args.context, "options_considered": args.option,
                "revisit_trigger": args.reopen, "made_by": args.by, "date": args.date}, args.instead_of)
            await session.commit()
        await emit("decision.created", "cli", module="scribe", project_id=project.id,
                   payload={"decision_id": str(decision.id), "ref": decision.apex_decision_id})
        print("Logged " + line(decision))
        return 0
    except DecisionProblem as e:
        print(e, file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m src.scribe.decisions",
                                     description="What was decided on a project, and why.")
    sub = parser.add_subparsers(dest="action", required=True)
    listed = sub.add_parser("list", help="the decisions that stand, the newest first")
    listed.add_argument("key", help="the project's key, such as APX")
    listed.add_argument("words", nargs="*", help="only those with all of these words")
    listed.add_argument("--all", action="store_true", help="also the ones that were replaced")
    show = sub.add_parser("show", help="one decision, with its reasons")
    show.add_argument("key")
    show.add_argument("ref", help="its ID, such as D-12")
    add = sub.add_parser("add", help="log a decision")
    add.add_argument("key")
    add.add_argument("decision", help="what was decided, in a sentence or two")
    add.add_argument("--why", required=True, help="the reason")
    add.add_argument("--by", required=True, help="who decided it: the owner's name, or the tool")
    add.add_argument("--context", help="what it was about, or why it had to be decided")
    add.add_argument("--option", action="append", help="something else that was considered; may be repeated")
    add.add_argument("--reopen", help="what would be a reason to look at it again")
    add.add_argument("--instead-of", metavar="D-n", help="the earlier decision whose place it takes")
    add.add_argument("--title", help="a short title; otherwise its first sentence")
    add.add_argument("--date", type=date.fromisoformat, help="the day it was decided, if not today")
    return asyncio.run(_main(parser.parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
