"""Oracle's friction log: what keeps getting in the way, across every project (original plan §12.14:
"recurring user pain, bugs, repeated owner annoyances, and adoption friction").

One list, worked out when it is asked for (GET /api/friction, /friction, the Findings page) from

- report:   what Hunter says bugs him (/friction KEY text). Said again in similar words, it counts
            once more instead of making another item;
- event:    the same error on APEX's event bus REPEATS times or more: a job, Forge, Scout...;
- approval: a type of request he keeps turning down or correcting;
- alert:    a machine alert that keeps starting;
- finding:  an open finding about a bug, or about visitors who stop short (Sentry, Plausible,
            PostHog);
- issue:    an open known issue in a project's documents.

No table of its own. A report is a note on the project, tagged, so it also shows in /note and the
handoffs. A mark (fixed, ignored, open again) is an event, friction.marked, and the last one
counts. After "fixed" only what happens later counts, so an item that isn't fixed comes back;
"ignored" stays away, except a report Hunter makes again. Findings and known issues are closed
where they live, not here.

No model reads anything here. Oracle's daily look (src/daily_findings.py) reads friction_log().
"""
import hashlib
import re
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import Text, and_, any_, case, cast, false, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import get_settings
from src.db.models import (
    ApprovalRequest, Event, KnownIssue, MachineAlert, Note, Project, ProjectStage, Recommendation,
)
from src.findings_ingest.store import ref_of
from src.machine.alerts import RULES
from src.scheduler.jobs import JOBS
from src.scribe.handoff import one_line
from src.ventures.drafts import PRIVATE_TYPES

KINDS = ("pain", "bug", "annoyance", "adoption")
STATUSES = ("open", "fixed", "ignored")
SEVERITIES = ("critical", "high", "medium", "low")  # most severe first
DEFAULT_DAYS, MAX_DAYS = 30, 90
REF_CHARS = 12       # of an item's own hash; Austin and the page show the first 6
TITLE_CHARS = 200
DETAIL_CHARS = 300
SAID_SHOWN = 5       # the last times Hunter said it

# How often it must happen in the window before it is friction and not a one-off
REPEATS = {"event": 3, "approval": 2, "alert": 3}
# On this many days a repeat is medium instead of low
MEDIUM_DAYS = 3
# Said this often, a report is high instead of medium
HIGH_REPORTS = 3

# What APEX's own jobs and machine do belongs to this project, when there is a live one
APEX_KEY = "APX"
# A parked project's items are left out unless it is asked for
PARKED = ProjectStage.parked.value

# The tags of a report's note: every report has the first; the first one of an item has its kind,
# and each later one the id of that first note
TAG, KIND_TAG, AGAIN_TAG = "friction", "friction:", "friction-again:"
MARKED = "friction.marked"
LOCK = "apex.friction"

# Errors on the event bus that say nothing new: a failed Forge request also sends
# change_request.status_changed, a failed income read fails its job, and machine alerts and
# sign-ins have their own place
SKIPPED_EVENTS = ("forge.%", "auth.%", "test.%", "machine.%", "ledger.income.failed")
# What an item of each kind of event is called; {} is the job's name. Any other kind of error
# still counts, under its own name
EVENT_TITLES = {
    "job.failed": "The {} job keeps failing",
    "job.missed": "The {} job keeps missing its runs",
    "job.interrupted": "The {} job keeps being cut off by an API restart",
    "change_request.status_changed": "Forge requests keep failing",
    "scout.research.failed": "Scout questions keep failing",
    "hermes.chat.failed": "Chat with Hermes keeps failing",
    "hermes.transcribe.failed": "Voice memos keep failing to be read",
    "austin.understand.failed": "Plain-language requests keep failing",
    "approval.confirm_failed": "Confirm codes keep failing or running out",
}
# The ones that are a nuisance to Hunter more than something broken
ANNOYING_EVENTS = ("approval.confirm_failed", "job.interrupted")

FINDING_KINDS = {"bug-fix": "bug", "ux-improvement": "pain", "performance": "pain"}
# PostHog's and Plausible's findings about visitors who stop short, by the word in their ref
ADOPTION_REFS = {("posthog", "plans"), ("posthog", "checkout"), ("plausible", "bounce")}
FINDING_CLOSED = ("rejected", "done")
ISSUE_KINDS = {"ux": "pain", "performance": "pain", "missing-feature": "pain"}  # others: bug
ISSUE_CLOSED = ("resolved", "wont-fix")


@dataclass(frozen=True)
class Mark:
    status: str
    at: datetime
    source: str
    key: tuple[str, ...]


@dataclass
class Item:
    source: str
    key: tuple[str, ...]  # what makes it this item within its source
    kind: str
    severity: str
    title: str
    project: Project | None
    detail: str | None = None
    # None for a finding or an issue: open is all APEX knows of those
    times: int | None = None
    days: int | None = None  # how many different days
    first_at: datetime | None = None
    last_at: datetime | None = None
    status: str = "open"
    came_back: bool = False  # it happened again after it was marked fixed
    said: list[tuple[datetime, str]] = field(default_factory=list)  # a report's last times
    notes: list[Note] = field(default_factory=list)  # a report's notes, oldest first, uncut
    # Where a finding or an issue is closed; None: it can be marked here
    close_in: str | None = None

    @property
    def ref(self) -> str:
        return ref_for(self.source, self.key)


def ref_for(source: str, key: tuple[str, ...]) -> str:
    return hashlib.sha256("\n".join((source, *key)).encode()).hexdigest()[:REF_CHARS]


# ── Whether two reports are about the same thing ──────────────────

_SMALL_WORDS = frozenset(
    "a about again all always am an and are as at be been but by can do does doing don for from "
    "get gets getting has have i in is isn it its just keep keeps me my not of on or so still that "
    "the there they this to too very was we when which why with you".split())


def _stem(word: str) -> str:
    """Rough on purpose: takes, taking and take are one word."""
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        word = word[:-1]
    for ending in ("ing", "ed"):
        if word.endswith(ending) and len(word) > len(ending) + 2:
            word = word[:-len(ending)]
            break
    return word[:-1] if len(word) > 3 and word.endswith("e") else word


def words_of(said: str) -> frozenset[str]:
    # Without what an apostrophe leaves behind: "don't" is "don", "it's" is "it"
    whole = re.sub(r"['’](?:s|t|d|m|ll|re|ve)\b", "", said.lower())
    words = {_stem(w) for w in re.findall(r"[^\W_]+", whole) if w not in _SMALL_WORDS}
    # A capital A inside a sentence is a name (the A axis), not the small word
    return frozenset(words | ({"a"} if re.search(r"[^\s.!?:]\s+A\b", said) else set()))


def _names(words: frozenset[str]) -> frozenset[str]:
    """The words that tell two things of a kind apart: stage 3, v5, the X axis."""
    return frozenset(w for w in words if len(w) == 1 or any(c.isdigit() for c in w))


def likeness(a: str, b: str) -> float:
    """0 (nothing alike) to 1: the share of their words two reports have in common. 0 unless at
    least two are shared, or both say just the same; 0 also when each has a number or a letter
    that the other has not."""
    one, two = words_of(a), words_of(b)
    if not one or not two:
        return 1.0 if a.split() == b.split() else 0.0
    if _names(one) - _names(two) and _names(two) - _names(one):
        return 0.0
    shared = len(one & two)
    return shared / len(one | two) if shared >= 2 or one == two else 0.0


# Likeness from which a report counts as the same thing said again. Above a half on purpose: "the
# login page is slow" and "the login page is ugly" share two of their four words
SAME = 0.6


# ── Reading ───────────────────────────────────────────────────────

async def _marks(db: AsyncSession) -> dict[str, Mark]:
    """The last mark of each item, by its ref."""
    rows = await db.execute(
        select(Event.target, Event.created_at, Event.payload).where(Event.kind == MARKED)
        .order_by(Event.seq))
    marks = {}
    for ref, at, payload in rows:
        source, key = payload.get("source"), payload.get("key")
        # Anyone signed in may post an event: one in another shape is not a mark, and leaves the
        # one before it as it was
        if payload.get("status") in STATUSES and isinstance(source, str) \
                and isinstance(key, list) and all(isinstance(part, str) for part in key) \
                and ref_for(source, tuple(key)) == ref:
            marks[ref] = Mark(payload["status"], at, source, tuple(key))
    return marks


@dataclass
class _Span:
    """The times something happened, before or after it was marked fixed."""
    times: int = 0
    days: set = field(default_factory=set)
    first: datetime | None = None
    last: datetime | None = None
    newest: int | None = None  # the newest row's number, to read what it says

    def add(self, times, day, first, last, newest) -> None:
        self.times += times
        self.days.add(day)
        self.first = min(self.first or first, first)
        self.last = max(self.last or last, last)
        if newest is not None:
            self.newest = max(self.newest or newest, newest)

    def and_also(self, other: "_Span") -> "_Span":
        both = _Span(self.times + other.times, self.days | other.days)
        both.first = min((s.first for s in (self, other) if s.first), default=None)
        both.last = max((s.last for s in (self, other) if s.last), default=None)
        both.newest = max((s.newest for s in (self, other) if s.newest is not None), default=None)
        return both


async def _repeats(db: AsyncSession, source: str, columns, when, where, marks: dict[str, Mark],
                   since: datetime, number=None) -> list[tuple[tuple[str, ...], _Span, str, bool]]:
    """What happened REPEATS[source] times or more since then: rows that share the columns, as
    (key, span, status, came back). number: a column that counts up, to find the newest row by.

    Counted in the database, a day at a time: a job that fails every 15 seconds leaves thousands
    of rows a day."""
    parts = [func.coalesce(cast(column, Text), "").label(f"part{n}")
             for n, column in enumerate(columns)]
    fixed = [m for m in marks.values()
             if m.source == source and m.status == "fixed" and len(m.key) == len(parts)]
    before = or_(false(), *(and_(when <= m.at, *(p.element == k for p, k in zip(parts, m.key)))
                            for m in fixed))
    rows = (select(*parts, before.label("before"), when.label("at"),
                   func.date(func.timezone(get_settings().apex_timezone, when)).label("day"),
                   (number if number is not None else cast(None, Text)).label("number"))
            .where(when >= since, *where).subquery())
    by = [rows.c[p.name] for p in parts]
    counted = await db.execute(
        select(*by, rows.c.before, rows.c.day, func.count(), func.min(rows.c.at),
               func.max(rows.c.at), func.max(rows.c.number))
        .group_by(*by, rows.c.before, rows.c.day))
    spans: dict[tuple, dict[bool, _Span]] = defaultdict(lambda: {True: _Span(), False: _Span()})
    for row in counted:
        key, (was_before, day, times, first, last, newest) = tuple(row[:len(by)]), row[len(by):]
        spans[key][was_before].add(times, day, first, last, newest)

    found = []
    for key, span in spans.items():
        mark = marks.get(ref_for(source, key))
        whole = span[True].and_also(span[False])
        if span[False].times >= REPEATS[source]:
            status = "ignored" if mark and mark.status == "ignored" else "open"
            found.append((key, span[False], status, bool(mark and mark.status == "fixed")))
        elif mark and mark.status == "fixed" and whole.times >= REPEATS[source]:
            found.append((key, whole, "fixed", False))
    return found


def _repeat_severity(span: _Span) -> str:
    return "medium" if len(span.days) >= MEDIUM_DAYS else "low"


def _counted(span: _Span) -> dict:
    return {"times": span.times, "days": len(span.days), "first_at": span.first,
            "last_at": span.last, "severity": _repeat_severity(span)}


async def _event_items(db, marks, projects: dict, since) -> list[Item]:
    found = await _repeats(
        db, "event", (Event.kind, Event.target, Event.project_id), Event.created_at,
        (Event.status == "error", *(Event.kind.not_like(kind) for kind in SKIPPED_EVENTS)),
        marks, since, number=Event.seq)
    newest = {}
    if found:
        rows = await db.execute(select(Event.seq, Event.payload).where(
            Event.seq.in_([span.newest for _, span, _, _ in found])))
        newest = dict(rows.all())
    jobs = {spec.id[:50]: spec.name for spec in JOBS}
    items = []
    for key, span, status, back in found:
        kind, target, project_id = key
        if project_id and project_id not in projects:
            continue  # deleted
        payload = newest.get(span.newest) or {}
        name = jobs.get(target) or payload.get("job") or target
        title = EVENT_TITLES.get(kind, f"{kind} keeps going wrong" + (f" ({target})" if target else ""))
        said = payload.get("error") or payload.get("reason") or payload.get("key")
        items.append(Item(
            "event", key, "annoyance" if kind in ANNOYING_EVENTS else "bug",
            title=one_line(title.replace("{}", str(name)), TITLE_CHARS),
            project=projects.get(project_id) or projects.get(APEX_KEY),
            detail=f"Last time: {one_line(said, DETAIL_CHARS)}" if isinstance(said, str) and said
            else None,
            status=status, came_back=back, **_counted(span)))
    return items


def _his_own() -> tuple[str, ...]:
    """What requested_by holds on a request Hunter made: with his own key or the dashboard, at the
    PC's keyboard, or through Austin."""
    return "hunter", get_settings().apex_dashboard_username, "keyboard", "apex-telegram-bot"


async def _approval_items(db, marks, projects: dict, since) -> list[Item]:
    corrected = ApprovalRequest.outcome == "corrected"
    when = case((corrected, ApprovalRequest.outcome_at), else_=ApprovalRequest.responded_at)
    # Not one that Hunter asked for himself and then turned down: he changed his mind
    where = (or_(corrected, and_(ApprovalRequest.status == "rejected",
                                 ApprovalRequest.requested_by.not_in(_his_own()))),
             ApprovalRequest.type.not_like("test.%"),
             # Turning down a Ventures draft is a matter of taste, not something in the way
             or_(corrected, ApprovalRequest.type.not_like("outreach.%")))
    of = (ApprovalRequest.type, ApprovalRequest.project_id)
    found = await _repeats(db, "approval", of, when, where, marks, since)
    newest = {}
    if found:
        # By when he answered or corrected it, not by its number: he may correct an old one late
        rows = await db.execute(
            select(*of, ApprovalRequest.number, ApprovalRequest.title,
                   ApprovalRequest.response_note)
            .where(when >= since, *where).distinct(*of)
            .order_by(*of, when.desc(), ApprovalRequest.number.desc()))
        newest = {(kind, str(project_id or "")): rest for kind, project_id, *rest in rows}
    items = []
    for key, span, status, back in found:
        kind, project_id = key
        if project_id and project_id not in projects:
            continue
        number, title, note = newest[key]
        items.append(Item(
            "approval", key, "annoyance",
            title=f"APEX keeps asking for {kind}, and you turn it down or correct it",
            project=projects.get(project_id) or projects.get(APEX_KEY),
            detail=one_line(f"A-{number}: {title}" + (f" (you said: {note})" if note and kind not in PRIVATE_TYPES else ""),
                            DETAIL_CHARS),
            status=status, came_back=back, **_counted(span)))
    return items


async def _alert_items(db, marks, projects: dict, since) -> list[Item]:
    rules = {rule.id: rule for rule in RULES}
    items = []
    for key, span, status, back in await _repeats(
            db, "alert", (MachineAlert.rule, MachineAlert.sensor), MachineAlert.started_at, (),
            marks, since):
        rule, sensor = key
        name = rules[rule].name_of(sensor) if rule in rules else rule
        items.append(Item("alert", key, "annoyance",
                          title=one_line(f"{name}: the same alert keeps starting", TITLE_CHARS),
                          project=projects.get(APEX_KEY), detail=f"Sensor: {sensor}",
                          status=status, came_back=back, **_counted(span)))
    return items


async def _report_items(db, marks, projects: dict,
                        project_id: uuid.UUID | None = None) -> list[Item]:
    """Every report, however old: what bugs him goes on bugging him until it is fixed."""
    query = select(Note).where(any_(Note.tags) == TAG)
    if project_id:
        query = query.where(Note.project_id == project_id)
    notes = [n for n in (await db.execute(query.order_by(Note.created_at, Note.id))).scalars()
             if str(n.project_id) in projects]
    ids = {(n.project_id, str(n.id)) for n in notes}
    said: dict[str, list[Note]] = defaultdict(list)
    for note in notes:
        first = next((t[len(AGAIN_TAG):] for t in note.tags if t.startswith(AGAIN_TAG)), None)
        said[first if (note.project_id, first) in ids else str(note.id)].append(note)
    zone = _zone()
    items = []
    for first_id, group in said.items():
        key = (first_id,)
        mark = marks.get(ref_for("report", key))
        since_mark = [n for n in group if mark is None or n.created_at > mark.at]
        status = "open" if since_mark or mark.status == "open" else mark.status
        fixed = mark is not None and mark.status == "fixed"
        counted = since_mark if fixed and since_mark else group
        first = next((n for n in group if str(n.id) == first_id), group[0])
        kind = next((t[len(KIND_TAG):] for t in first.tags if t.startswith(KIND_TAG)), None)
        items.append(Item(
            "report", key, kind if kind in KINDS else "annoyance",
            severity="high" if len(counted) >= HIGH_REPORTS else "medium",
            title=one_line(first.content, TITLE_CHARS), project=projects[str(first.project_id)],
            times=len(counted), days=len({n.created_at.astimezone(zone).date() for n in counted}),
            first_at=counted[0].created_at, last_at=counted[-1].created_at,
            status=status, came_back=fixed and bool(since_mark),
            said=[(n.created_at, one_line(n.content, DETAIL_CHARS))
                  for n in reversed(counted[-SAID_SHOWN:])], notes=group))
    return items


def _finding_kind(finding: Recommendation) -> str | None:
    """None: a finding about something else (more traffic, costs, docs), so no friction."""
    words = (ref_of(finding.supporting_signals) or "").split()
    if words[:1] == ["daily"] and words[1:2] not in (["down"], ["ci"], ["tag"]):
        # Oracle's daily look (src/daily_findings.py) reads this log, and makes findings of its worst
        # items: they would come back as items of their own. What is broken still counts
        return None
    if finding.type == "bug-fix":  # nobody can make a plan at all: something broke
        return "bug"
    if len(words) > 2 and (words[0], words[2]) in ADOPTION_REFS:
        return "adoption"
    return FINDING_KINDS.get(finding.type)


async def _finding_items(db, projects: dict) -> list[Item]:
    rows = (await db.execute(select(Recommendation).where(
        or_(Recommendation.status.is_(None), Recommendation.status.not_in(FINDING_CLOSED))
    ))).scalars()
    return [Item("finding", (str(f.id),), kind, f.severity,
                 title=one_line(f.title, TITLE_CHARS), project=projects[str(f.project_id)],
                 detail=one_line(f.rationale, DETAIL_CHARS), first_at=f.created_at,
                 last_at=f.generated_at or f.created_at, close_in="findings")
            for f in rows if str(f.project_id) in projects and (kind := _finding_kind(f))]


async def _issue_items(db, projects: dict) -> list[Item]:
    rows = (await db.execute(select(KnownIssue).where(
        or_(KnownIssue.fix_status.is_(None), KnownIssue.fix_status.not_in(ISSUE_CLOSED))
    ))).scalars()
    return [Item("issue", (str(i.id),), ISSUE_KINDS.get(i.type, "bug"), i.severity,
                 title=one_line(i.description, TITLE_CHARS), project=projects[str(i.project_id)],
                 detail=f"Workaround: {one_line(i.workaround, DETAIL_CHARS)}" if i.workaround
                 else None,
                 first_at=i.created_at, last_at=i.updated_at or i.created_at, close_in="docs")
            for i in rows if str(i.project_id) in projects]


def _zone():
    from zoneinfo import ZoneInfo
    return ZoneInfo(get_settings().apex_timezone)


def _order(item: Item):
    rank = {name: n for n, name in enumerate(SEVERITIES)}
    last = item.last_at.timestamp() if item.last_at else 0
    return (rank.get(item.severity, len(rank)), -(item.days or 1), -(item.times or 1), -last,
            item.ref)


async def _projects(db: AsyncSession) -> dict:
    """The live projects by their id, and APEX itself by its key too."""
    rows = (await db.execute(select(Project).where(Project.deleted_at.is_(None)))).scalars().all()
    return {str(p.id): p for p in rows} | {p.key: p for p in rows if p.key == APEX_KEY}


async def friction_log(db: AsyncSession, days: int = DEFAULT_DAYS, project: str | None = None,
                       kind: str | None = None, include_closed: bool = False,
                       include_parked: bool = False, include_findings: bool = True,
                       now: datetime | None = None) -> list[Item]:
    """The items, worst first: by severity, then by how many days and times they came up.

    days: how far back repeats are counted; reports, findings and issues count while they are
    open, whatever their age. project: a key, or the APEX id of one without a key. Open items only,
    unless include_closed.
    include_findings: false for the Findings page, which lists those itself."""
    since = (now or datetime.now(timezone.utc)) - timedelta(days=days)
    projects, marks = await _projects(db), await _marks(db)
    items = [*await _report_items(db, marks, projects),
             *await _event_items(db, marks, projects, since),
             *await _approval_items(db, marks, projects, since),
             *await _alert_items(db, marks, projects, since),
             *(await _finding_items(db, projects) if include_findings else ()),
             *await _issue_items(db, projects)]

    def wanted(item: Item) -> bool:
        if project:
            if not (item.project and project in (item.project.key, item.project.apex_id)):
                return False
        elif not include_parked and item.project and item.project.stage == PARKED:
            return False
        return (include_closed or item.status == "open") and (not kind or item.kind == kind)
    return sorted(filter(wanted, items), key=_order)


# ── Writing ───────────────────────────────────────────────────────

class FrictionError(Exception):
    """Nothing was changed; the text says why, for Hunter. status: the HTTP status."""

    def __init__(self, status: int, text: str):
        super().__init__(text)
        self.status = status


def find(items: list[Item], ref: str) -> Item:
    """The item whose ref starts with this (Austin shows 6 characters)."""
    found = [item for item in items if item.ref.startswith(ref)]
    if not found:
        raise FrictionError(404, f"No friction item {ref}")
    if len(found) > 1:
        raise FrictionError(409, f"More than one item starts with {ref}: give more of its ref")
    return found[0]


async def _take_turns(db: AsyncSession) -> None:
    """One change at a time until commit: two reports at once would both find nothing like them,
    and a mark must not land between a report and its count."""
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:name))"), {"name": LOCK})


def _closest(known: list[Item], said: str) -> Item | None:
    """The report this one repeats, if any. Against each time it was said, in full: it may have
    been worded differently since. Of two just as close, an open one, then the last said."""
    def close(item: Item) -> tuple:
        like = max(likeness(said, words) for words in {note.content for note in item.notes})
        return like, item.status == "open", item.last_at
    best = max(known, default=None, key=close)
    return best if best and close(best)[0] >= SAME else None


async def _find_report(db, marks, projects: dict, ref: str) -> Item:
    try:
        return find(await _report_items(db, marks, projects), ref)
    except FrictionError as e:
        if e.status != 404:
            raise
        raise FrictionError(404, f"No report of yours has the ref {ref}; everything else in the "
                                 "log is counted by itself") from None


async def report(db: AsyncSession, project_key: str | None, said: str | None,
                 kind: str | None = None, source: str = "dashboard",
                 again: str | None = None) -> tuple[Item, bool, Note]:
    """Stores what Hunter said about a project, in one commit. Returns the item it counts for,
    whether that one was there already, and the note.

    again: instead of a project, the ref of the report this is about, however it is worded.
    Without a text, its first words are said again."""
    await _take_turns(db)
    projects, marks = await _projects(db), await _marks(db)
    match = await _find_report(db, marks, projects, again) if again else None
    # The project's row stays locked until commit, so it cannot be deleted in between
    project_id = await db.scalar(
        select(Project.id).where(Project.id == match.project.id if match
                                 else Project.key == project_key, Project.deleted_at.is_(None))
        .with_for_update(key_share=True))
    if project_id is None:
        raise FrictionError(404, "Its project was deleted just now" if match
                            else f"No live project with the key {project_key}")
    if not match:
        # Closed ones too: said again, a fixed or ignored item is open again. The projects once
        # more, now that this one's row is locked: it may have been made or given its key since
        projects = await _projects(db)
        match = _closest(await _report_items(db, marks, projects, project_id), said)
    # The kind also on one that counts for another: split() may make it an item of its own
    tags = [TAG, KIND_TAG + (kind or "annoyance")] + ([AGAIN_TAG + match.key[0]] if match else [])
    # Not now(), the start of this transaction: it may have waited its turn behind a mark
    note = Note(id=uuid.uuid4(), project_id=project_id, content=said or match.notes[0].content,
                source=source, tags=tags, created_at=func.clock_timestamp())
    db.add(note)
    await db.flush()
    item = await _with_note(db, marks, projects, note)
    await db.commit()
    return item, match is not None, note


async def _with_note(db, marks, projects: dict, note: Note) -> Item:
    return next(item for item in await _report_items(db, marks, projects, note.project_id)
                if any(n.id == note.id for n in item.notes))


async def split(db: AsyncSession, ref: str, note: str | None = None) -> Item:
    """Something counted for a report was about something else: makes it an item of its own, in
    one commit, and returns that. The older item is then as it was before, closed ones too.

    note: the start of the id of what was said, as report() returned it; without it, the last
    thing said, which may be a newer one."""
    await _take_turns(db)
    projects, marks = await _projects(db), await _marks(db)
    item = await _find_report(db, marks, projects, ref)
    counted = [n for n in item.notes if any(t.startswith(AGAIN_TAG) for t in n.tags)]
    if len(item.notes) < 2 or not counted:
        raise FrictionError(409, "That was said only once, so there is nothing to split off")
    if note:
        start = note.replace("-", "")
        counted = [n for n in counted if n.id.hex.startswith(start)]
        if len(counted) != 1:
            raise FrictionError(409, "That is not counted for this item, or not any more")
    said = counted[-1]
    said.tags = [t for t in said.tags if not t.startswith(AGAIN_TAG)]
    await db.flush()
    made = await _with_note(db, marks, projects, said)
    await db.commit()
    return made


async def mark(db: AsyncSession, ref: str, status: str, actor: str) -> Item:
    """Marks an item fixed, ignored or open, in one commit, and returns it as it was."""
    await _take_turns(db)
    item = find(await friction_log(db, MAX_DAYS, include_closed=True, include_parked=True), ref)
    if item.close_in == "findings":
        finding = uuid.UUID(item.key[0]).hex[:6]
        raise FrictionError(409, "This one is a finding: mark it done on the Findings page, or "
                                 f"with /recommend {finding} done")
    if item.close_in == "docs":
        raise FrictionError(409, "This one is a known issue in the project's documents: change its "
                                 "fix_status in docs/known-issues.md")
    db.add(Event(kind=MARKED, source="api", module="oracle", target=item.ref,
                 project_id=item.project.id if item.project else None, actor=actor[:50],
                 created_at=func.clock_timestamp(),
                 payload={"status": status, "from": item.status, "title": item.title,
                          "source": item.source, "key": list(item.key)}))
    await db.commit()
    return item
