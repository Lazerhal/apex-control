"""Writes the readers' drafts into the recommendations table, the Findings page's rows.

A draft's ref is kept as its finding's last supporting signal ("Source: sentry hal-builds/123").
The next run finds the finding by it, so each issue (or site, kind and week) has one finding:

- none yet: it is made, as new
- open (new, reviewed, accepted, in progress): its severity, title, rationale and signals are
  brought up to date; its status is Hunter's and stays
- rejected: left alone for good
- done: left alone, except a Sentry issue that came back after Hunter marked it done (events
  REOPEN_AFTER past that, or Sentry calls it regressed): it is new again, saying so
"""
import logging
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from sqlalchemy import Text, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import Project, Recommendation
from src.events import emit
from src.findings_ingest.sources import REF_PREFIX, Draft

logger = logging.getLogger(__name__)

# A Sentry issue still happening this long after its finding was marked done was not fixed
REOPEN_AFTER = timedelta(hours=24)
OPEN = ("new", "reviewed", "accepted", "in-progress")
CAME_BACK = " It came back after this finding was marked done."


def ref_of(signals) -> str | None:
    for signal in signals or []:
        if isinstance(signal, str) and signal.startswith(REF_PREFIX):
            return signal[len(REF_PREFIX):]
    return None


def comes_back(draft: Draft, finding: Recommendation) -> bool:
    if draft.source != "sentry" or draft.seen_again_at is None:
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
              "suggested_action": draft.suggested_action, "expected_benefit": draft.expected_benefit}
    changed = False
    for name, value in values.items():
        if getattr(finding, name) != value:
            setattr(finding, name, value)
            changed = True
    return changed


async def save(db: AsyncSession, drafts: list[Draft], now: datetime | None = None) -> dict:
    """Makes and updates findings from the drafts, in one commit. Returns the counts: made,
    updated, reopened, unchanged, left (rejected or done) and unknown_projects (keys with no
    live project, which get nothing)."""
    now = now or datetime.now(timezone.utc)
    counts = {"made": 0, "updated": 0, "reopened": 0, "unchanged": 0, "left": 0}
    unknown: set[str] = set()
    keys = {d.project_key.upper() for d in drafts}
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
            # The stored status, never one this session read earlier: Hunter may have marked it
            .execution_options(populate_existing=True))).scalars().all()
        for finding in existing:
            ref = ref_of(finding.supporting_signals)
            if ref is not None:
                by_ref.setdefault((finding.project_id, ref), finding)
                by_project[finding.project_id].append(finding)

    made, reopened, seen = [], [], set()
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
        if finding is None:
            finding = Recommendation(project_id=project_id, generated_at=now, status="new")
            fill(finding, draft)
            db.add(finding)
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
    await db.commit()

    for kind, items in (("finding.created", made), ("finding.reopened", reopened)):
        for finding, draft in items:
            await emit(kind, "findings-ingest", module="sentinel", project_id=finding.project_id,
                       payload={"finding_id": str(finding.id), "source": draft.source,
                                "severity": draft.severity, "type": draft.type})
    if unknown:
        logger.warning("Findings ingestor: no live project with the key %s",
                       ", ".join(sorted(unknown)))
    counts["unknown_projects"] = sorted(unknown)
    return counts
