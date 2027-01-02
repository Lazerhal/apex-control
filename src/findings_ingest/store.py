"""Writes the readers' drafts into the recommendations table, the Findings page's rows.

A draft's ref is kept as its finding's last supporting signal ("Source: sentry hal-builds/123").
The next run finds the finding by it, so each issue (or site, kind and week) has one finding:

- none yet: it is made, as new
- open (new, reviewed, accepted, in progress): its severity, title, rationale and signals are
  brought up to date; its status is Hunter's and stays
- rejected: left alone for good
- done: left alone, except a Sentry issue that came back after Hunter marked it done (events
  REOPEN_AFTER past that, or Sentry calls it regressed), or a page that Oracle still finds broken
  that long after (src/site_look.py): it is new again, saying so

An open finding of a Sentry project or Plausible site that was read whole this run, with no draft
for it, has stopped: no events in the last 24 hours (or resolved in Sentry), or traffic back in
the usual range. It is marked quiet, once: severity low, its rationale and a signal saying so,
status unchanged. If it starts again, the next draft brings it all up to date.
"""
import logging
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from sqlalchemy import Text, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import Project, Recommendation
from src.events import emit
from src.findings_ingest.sources import REF_PREFIX, Draft

logger = logging.getLogger(__name__)

# What still happens this long after its finding was marked done was not fixed
REOPEN_AFTER = timedelta(hours=24)
OPEN = ("new", "reviewed", "accepted", "in-progress")
CAME_BACK = " It came back after this finding was marked done."
QUIET_SIGNAL = "Quiet at the last read"
NOT_SEEN = "No longer seen at the last look, or Oracle no longer looks at the page. Before: "
# By the first two words of the ref, else by its source
QUIET_RATIONALE = {
    "sentry": "No events in the last 24 hours at the last read (or resolved in Sentry). Before: ",
    "plausible": "Back within the usual range at the last read. Before: ",
    "posthog": "Back within the usual range at the last read. Before: ",
    # Oracle's daily look (src/daily_findings.py)
    "daily": "Oracle's last daily look didn't find this any more. Before: ",
    # The credit watchdog (src/ledger/watchdog.py)
    "ledger": "Not at a threshold at the last look (what is spent, watched or read changed). "
              "Before: ",
    # src/scribe/freshness.py
    "scribe": "Not behind the code any more, or the project is no longer worked on. Before: ",
    # src/kill_score.py
    "oracle": "Not flagged any more, or the project is parked or retired. Before: ",
    # src/site_look.py: what the server answers, and what a picture of the page shows
    "oracle answer": NOT_SEEN,
    "oracle look": NOT_SEEN,
}
# The module a source's findings come from, when it isn't sentinel
MODULES = {"ledger": "ledger", "scribe": "scribe", "oracle": "oracle", "daily": "oracle",
           # src/scout/scan_rules.py
           "scout": "scout"}


def ref_of(signals) -> str | None:
    for signal in signals or []:
        if isinstance(signal, str) and signal.startswith(REF_PREFIX):
            return signal[len(REF_PREFIX):]
    return None


def comes_back(draft: Draft, finding: Recommendation) -> bool:
    if draft.source not in ("sentry", "oracle") or draft.seen_again_at is None:
        return False
    done_at = finding.reviewed_at or finding.updated_at
    if done_at is None:
        return False
    return draft.seen_again_at > done_at + REOPEN_AFTER \
        or (draft.regressed and draft.seen_again_at > done_at)


def fill(finding: Recommendation, draft: Draft, rationale: str | None = None) -> bool:
    """Brings the finding's words and numbers up to date. True when anything changed."""
    values = {"type": draft.type, "severity": draft.severity, "title": draft.title,
              "rationale": rationale or draft.rationale, "supporting_signals": draft.all_signals(),
              "suggested_action": draft.suggested_action, "expected_benefit": draft.expected_benefit,
              "estimated_effort": draft.estimated_effort}
    changed = False
    for name, value in values.items():
        if getattr(finding, name) != value:
            setattr(finding, name, value)
            changed = True
    return changed


def quiet(finding: Recommendation, now: datetime) -> bool:
    """Marks a finding whose source has stopped. False when it is already marked."""
    signals = list(finding.supporting_signals or [])
    if any(isinstance(s, str) and s.startswith(QUIET_SIGNAL) for s in signals):
        return False
    words = (ref_of(signals) or "").split(" ")
    source = " ".join(words[:2])
    if source not in QUIET_RATIONALE:
        source = words[0]
    ref = [s for s in signals if isinstance(s, str) and s.startswith(REF_PREFIX)]
    rest = [s for s in signals if s not in ref]
    finding.supporting_signals = [*rest, f"{QUIET_SIGNAL} ({now:%Y-%m-%d %H:%M} UTC)", *ref]
    finding.rationale = QUIET_RATIONALE.get(source, "Stopped at the last read. Before: ") \
        + (finding.rationale or "")
    finding.severity = "low"
    return True


async def take_turns(db: AsyncSession) -> None:
    """One save at a time, the hourly job and a hand run alike, until commit: two at once would
    both find no finding for a new ref and make it twice. Before any finding is locked, always."""
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext('apex.findings_ingest'))"))


async def removed_keys(db: AsyncSession) -> set[str]:
    """The keys of projects Hunter took out of APEX, in capitals. The settings may go on naming them: that
    is no mistake, and nothing is read for them."""
    here = select(func.upper(Project.key)).where(Project.deleted_at.is_(None), Project.key.is_not(None))
    return set(await db.scalars(select(func.upper(Project.key)).where(
        Project.deleted_at.is_not(None), Project.key.is_not(None), func.upper(Project.key).not_in(here))))


async def save(db: AsyncSession, drafts: list[Draft], now: datetime | None = None,
               covered: list[tuple[str, str]] = (), keys_read: list[str] = (),
               made_by: str = "findings-ingest") -> dict:
    """Makes and updates findings from the drafts, in one commit; covered lists the (project
    key, ref start) of each source read whole, whose open findings with no draft are marked
    quiet; keys_read, the project keys read with or without a finding. Returns the counts:
    made, updated, reopened, unchanged, quieted, left (rejected or done) and unknown_projects
    (keys with no live project, which get nothing). made_by: the source the events of new
    findings name (the credit watchdog saves its own here too)."""
    now = now or datetime.now(timezone.utc)
    await take_turns(db)
    counts = {"made": 0, "updated": 0, "reopened": 0, "unchanged": 0, "quieted": 0, "left": 0}
    unknown: set[str] = set()
    keys = ({d.project_key.upper() for d in drafts} | {key.upper() for key, _ in covered}
            | {key.upper() for key in keys_read})
    projects = {}
    if keys:
        rows = (await db.execute(select(Project.key, Project.id).where(
            func.upper(Project.key).in_(keys), Project.deleted_at.is_(None)))).all()
        projects = {key.upper(): pid for key, pid in rows}
    by_ref: dict[tuple, Recommendation] = {}
    by_project: dict = defaultdict(list)
    if projects:
        existing = (await db.execute(select(Recommendation).where(
            Recommendation.project_id.in_(list(projects.values())),
            func.array_to_string(Recommendation.supporting_signals, "\n", type_=Text)
            .contains(REF_PREFIX, autoescape=True))
            .order_by(Recommendation.created_at.desc(), Recommendation.id)
            # Locked until commit, so a mark Hunter makes meanwhile waits and then wins, and one
            # made before is the status read here (never one this session read earlier)
            .with_for_update(of=Recommendation)
            .execution_options(populate_existing=True))).scalars().all()
        for finding in existing:
            ref = ref_of(finding.supporting_signals)
            if ref is not None:
                by_ref.setdefault((finding.project_id, ref), finding)
                by_project[finding.project_id].append(finding)

    made, reopened, seen, touched = [], [], set(), set()
    for draft in drafts:
        project_id = projects.get(draft.project_key.upper())
        if project_id is None:
            unknown.add(draft.project_key)
            continue
        if (project_id, draft.ref) in seen:
            continue
        seen.add((project_id, draft.ref))
        finding = by_ref.get((project_id, draft.ref))
        if finding is None and draft.family:
            # The same kind of finding from an earlier week, still open: updated, not made again
            finding = next((f for f in by_project[project_id]
                            if (f.status in OPEN or f.status is None)
                            and (ref_of(f.supporting_signals) or "").startswith(draft.family)),
                           None)
        if finding is not None:
            touched.add(id(finding))
        if finding is None:
            finding = Recommendation(project_id=project_id, generated_at=now, status="new")
            fill(finding, draft)
            db.add(finding)
            touched.add(id(finding))
            by_ref[(project_id, draft.ref)] = finding
            by_project[project_id].insert(0, finding)
            made.append((finding, draft))
            counts["made"] += 1
        elif finding.status == "rejected":
            counts["left"] += 1
        elif finding.status == "done":
            if comes_back(draft, finding):
                fill(finding, draft, draft.rationale + CAME_BACK)
                finding.status = "new"
                finding.reviewed_at = None
                finding.generated_at = now
                reopened.append((finding, draft))
                counts["reopened"] += 1
            else:
                counts["left"] += 1
        elif fill(finding, draft):
            counts["updated"] += 1
        else:
            counts["unchanged"] += 1

    for key, start in covered:
        project_id = projects.get(key.upper())
        if project_id is None:
            unknown.add(key)
        for finding in by_project.get(project_id, []) if project_id else []:
            if id(finding) in touched or not (finding.status in OPEN or finding.status is None):
                continue
            if (ref_of(finding.supporting_signals) or "").startswith(start) and quiet(finding, now):
                counts["quieted"] += 1
    for key in keys_read:
        if key.upper() not in projects:
            unknown.add(key)
    if unknown:
        gone = await removed_keys(db)
        unknown = {key for key in unknown if key.upper() not in gone}
    await db.commit()

    for kind, items in (("finding.created", made), ("finding.reopened", reopened)):
        for finding, draft in items:
            await emit(kind, made_by, project_id=finding.project_id,
                       module=MODULES.get(draft.source, "sentinel"),
                       payload={"finding_id": str(finding.id), "source": draft.source,
                                "severity": draft.severity, "type": draft.type})
    if unknown:
        logger.warning("Findings ingestor: no live project with the key %s",
                       ", ".join(sorted(unknown)))
    counts["unknown_projects"] = sorted(unknown)
    return counts
