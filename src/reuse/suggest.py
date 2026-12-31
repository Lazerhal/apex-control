"""Oracle's cross-project suggestions: what one project already has that would help another.

    .venv/bin/python -m src.reuse.suggest          # what it would suggest, and why; saves nothing
    .venv/bin/python -m src.reuse.suggest GGD      # only what is for this project
    .venv/bin/python -m src.reuse.suggest --save   # what the daily job does, now

Facts decide, from what APEX already stores (match.py has the rules, nothing here is guessed by a
model):

- the reuse registry, and where the hourly reuse check found each known pattern (check.py)
- each project's own open tasks, known issues, risks and findings: what it needs
- what other projects finished: tasks, issues, findings, Forge requests and merged changes
- semantic search (src/semantic), when it is set up: what is close in meaning, and not only in the
  same words. Without it there are fewer suggestions, and what it said before still counts (remember)

At most MAX_OPEN suggestions wait for an answer at a time, MAX_EACH a project. Each is a finding of
type reuse-suggestion, so the Reuse page, the Findings page and /recommend show it. Rejecting one
(Dismiss on the Reuse page), or marking it done, is for good: it isn't made again. One that nobody
decided on is withdrawn when what it went by is no longer so. It only suggests: no project is
changed.

The local model on this PC puts the reason in a sentence of its own, above the plain facts
(wording.py). Nothing goes to an outside model.
"""
import argparse
import asyncio
import logging
import sys
import uuid
from collections import Counter
from collections.abc import Container, Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import get_settings
from src.db.models import (
    ChangeRequest, KnownIssue, Project, Recommendation, ReusableAsset, Risk, Task,
)
from src.db.session import AsyncSessionLocal
from src.findings_ingest.sources import Draft
from src.findings_ingest.store import QUIET_SIGNAL, ref_of, take_turns
from src.findings_ingest.store import save as save_findings
from src.llm import EMBEDDING_MODELS
from src.reuse.check import inside, memory_of, own_file
from src.reuse.match import (
    ALSO_READ, FIX_CLOSE, IN_MEANING, Candidate, Closeness, Facts, Need, Size, Solved, candidates,
    entry_ref, fix_ref, name_of,
)
from src.reuse.patterns import BY_ID
from src.reuse.wording import Writer, wrong_with
from src.scribe.context_pack import CODE, GENERATED, Blob, PackRefused, head, tree, under
from src.scribe.diff_summary import summaries
from src.scribe.handoff import GitFailed, one_line
from src.semantic.index import SemanticError, index_state, indexed_as_is
from src.semantic.search import similar_items

logger = logging.getLogger(__name__)

SUGGESTION_TYPE = "reuse-suggestion"
SOURCE = "oracle"
JOB = "reuse-suggestions"
FAMILY = f"{SOURCE} reuse "             # and the candidate's own ref
MAX_OPEN, MAX_EACH = 5, 2               # that wait for an answer, in all and for one project
UNDECIDED = (None, "new", "reviewed")   # Hunter hasn't said what he does with it
CLOSED = ("rejected", "done")
WITHDRAWN = "Withdrawn by Oracle"       # how the signal on one it closed itself starts
OVER = "what it went by is no longer so"
FINISHED_SINCE = timedelta(days=365)
TITLE_CHARS = 120
# Findings about the project itself, not Oracle's own or about its documents and costs
FINDING_SOURCES = (None, "sentry", "plausible", "posthog")
PROBLEM_FINDINGS = ("bug-fix", "ux-improvement", "performance", "security")
FIXES_READ = 10                         # the closest for each
BYTES_A_LINE = 40
# What someone has to read to take a thing over, beside code: not pictures, data or lock files
TEXT = frozenset(("sh", "ps1", "sql", "yml", "yaml", "toml", "json", "md", "txt", "css", "scss", "html",
                  "service", "timer", "conf", "j2", "dockerfile"))


# ── The facts ─────────────────────────────────────────────────────

def _title(text: str | None) -> str:
    """The first line of a text, short enough to quote."""
    return one_line(next((line for line in (text or "").splitlines() if line.strip()), ""), TITLE_CHARS)


def _source(finding: Recommendation) -> str | None:
    return (ref_of(finding.supporting_signals) or "").split(" ", 1)[0] or None


def _quiet(finding: Recommendation) -> bool:
    """It stopped by itself, and only waits for Hunter to close it (findings_ingest/store.py)."""
    return any(isinstance(s, str) and s.startswith(QUIET_SIGNAL) for s in finding.supporting_signals or [])


async def _needs(db: AsyncSession, ids: list) -> list[Need]:
    """What is open in each project."""
    needs = []
    for t in await db.scalars(select(Task).where(
            Task.project_id.in_(ids), or_(Task.status.is_(None), Task.status.not_in(("done", "cancelled"))),
            Task.type.not_in(("documentation", "research")))):
        needs.append(Need("task", t.id, t.project_id, _title(t.title), t.priority,
                          f"{t.apex_task_id or 'a task'}, open, {t.priority}", t.type in ("bug", "security")))
    for i in await db.scalars(select(KnownIssue).where(
            KnownIssue.project_id.in_(ids),
            or_(KnownIssue.fix_status.is_(None), KnownIssue.fix_status.not_in(("resolved", "wont-fix"))))):
        needs.append(Need("issue", i.id, i.project_id, _title(i.description), i.severity,
                          f"{i.apex_issue_id or 'a known issue'}, open, {i.severity}",
                          i.type != "missing-feature"))
    for r in await db.scalars(select(Risk).where(
            Risk.project_id.in_(ids), or_(Risk.status.is_(None), Risk.status == "open"))):
        needs.append(Need("risk", r.id, r.project_id, _title(r.title), r.impact,
                          f"{r.apex_risk_id or 'a risk'}, open risk", False))
    for f in await db.scalars(select(Recommendation).where(
            Recommendation.project_id.in_(ids), Recommendation.type.in_(PROBLEM_FINDINGS),
            or_(Recommendation.status.is_(None), Recommendation.status.not_in(CLOSED)))):
        if _source(f) in FINDING_SOURCES and not _quiet(f):
            needs.append(Need("finding", f.id, f.project_id, _title(f.title), f.severity,
                              f"an open finding, {f.severity}", True))
    return [need for need in needs if need.title]


async def _finished(db: AsyncSession, projects: Iterable[Project], now: datetime) -> list[Solved]:
    """What was finished in each project in the last year, with where the work is when APEX knows."""
    since, ids, found = now - FINISHED_SINCE, [p.id for p in projects], []
    for t in await db.scalars(select(Task).where(
            Task.project_id.in_(ids), Task.status == "done", Task.completed_at >= since)):
        found.append(Solved("task", t.id, t.project_id, _title(t.title), t.apex_task_id or "a task",
                            t.completed_at))
    for i in await db.scalars(select(KnownIssue).where(
            KnownIssue.project_id.in_(ids), KnownIssue.fix_status == "resolved",
            KnownIssue.resolved_at >= since)):
        found.append(Solved("issue", i.id, i.project_id, _title(i.description),
                            i.apex_issue_id or "a known issue", i.resolved_at))
    for f in await db.scalars(select(Recommendation).where(
            Recommendation.project_id.in_(ids), Recommendation.type.in_(PROBLEM_FINDINGS),
            Recommendation.status == "done", Recommendation.reviewed_at >= since)):
        if _source(f) in FINDING_SOURCES:
            found.append(Solved("finding", f.id, f.project_id, _title(f.title), "a finding", f.reviewed_at))
    for c in await db.scalars(select(ChangeRequest).where(
            ChangeRequest.project_id.in_(ids), ChangeRequest.status == "merged",
            ChangeRequest.finished_at >= since)):
        found.append(Solved("request", c.id, c.project_id, _title(c.text), c.key, c.finished_at,
                            place=f"PR #{c.pr_number}" if c.pr_number else None))
    for project in projects:
        for s in await summaries(db, project.id, since):
            found.append(Solved("change", uuid.uuid5(project.id, s.commit), project.id, _title(s.title),
                                s.label, s.merged_at, place=f"commit {s.commit[:7]}",
                                size=Size(s.files, s.added) if s.files else None))
    return [one for one in found if one.title]


async def _closeness(db: AsyncSession, assets: list[ReusableAsset], needs: list[Need],
                     finished: list[Solved]) -> Closeness:
    """What semantic search has close to each registry entry and to each open problem."""
    if not get_settings().semantic_search:
        return Closeness(searched=False)
    model = EMBEDDING_MODELS["embed"].model
    try:
        indexed, _ = await index_state(db, model)
        if not indexed:
            return Closeness(searched=False)
        close = Closeness()
        kinds = ["task", "issue", "risk", "finding"]
        # An item may have changed or been closed since it was indexed: only what is still so counts
        current = await indexed_as_is(db, model)
        close.changed = {one.id for one in (*assets, *needs, *finished) if one.id not in current}
        open_now = [need.id for need in needs if need.id in current]
        for asset in assets:
            if asset.id not in current:
                continue
            for hit in await similar_items(db, model, "asset", asset.id, kinds=kinds, item_ids=open_now,
                                           limit=len(open_now), min_score=ALSO_READ):
                close.to_asset[asset.id, hit.kind, hit.item_id] = hit.score
        done = [one.id for one in finished if one.kind in kinds and one.id in current]
        for need in needs:
            if not need.problem or need.id not in current:
                continue
            for hit in await similar_items(db, model, need.kind, need.id, kinds=kinds, item_ids=done,
                                           limit=FIXES_READ, not_project_id=need.project_id,
                                           min_score=FIX_CLOSE):
                close.to_problem[need.kind, need.id, hit.kind, hit.item_id] = hit.score
        return close
    except SemanticError as e:
        logger.info("Reuse suggestions go by words alone: %s", e)
        return Closeness(searched=False)


def remember(facts: Facts, findings: list[Recommendation]) -> None:
    """While semantic search can't say what is close, what it said when a suggestion was made still
    counts, for as long as the item is there under the same title. So the suggestion goes on as long as
    its reason, and no longer."""
    close = facts.closeness
    for finding in findings:
        ref, signals = ref_of(finding.supporting_signals) or "", finding.supporting_signals or []
        said = {signal[:found.start()]: float(found[1]) for signal in signals
                if isinstance(signal, str) and (found := IN_MEANING.search(signal))}
        if not said or not ref.startswith(FAMILY) or finding.status in CLOSED:
            continue
        for need in facts.needs:
            score = next((score for text, score in said.items() if text.endswith(f": {need.title}")), None)
            if need.project_id != finding.project_id or score is None:
                continue
            for asset in facts.assets:
                if ref == f"{FAMILY}{entry_ref(asset.id)}" and close.silent_on(asset.id, need.id):
                    close.to_asset[asset.id, need.kind, need.id] = score
            if ref == f"{FAMILY}{fix_ref(need)}":
                for one in facts.finished:
                    if f'"{one.title}"' in finding.rationale and close.silent_on(one.id, need.id):
                        close.to_problem[need.kind, need.id, one.kind, one.id] = score


@dataclass
class Checkouts:
    """The files on the main branches, listed once a project. Only their names and sizes are read."""
    listed: dict[uuid.UUID, list[Blob] | None] = field(default_factory=dict)

    async def files(self, project: Project) -> list[Blob]:
        if project.id not in self.listed:
            self.listed[project.id] = await self._list(project)
        return self.listed[project.id] or []

    @staticmethod
    async def _list(project: Project) -> list[Blob] | None:
        folder = Path(project.local_path).expanduser() if project.local_path else None
        if folder is None or not (folder / ".git").exists():
            return None
        try:
            commit = await head(folder, project.primary_branch or "main")
            return [blob for blob in await tree(folder, commit.sha) if blob.regular and own_file(blob.path)]
        except (GitFailed, PackRefused, OSError) as e:
            logger.info("The size of what %s has is not known: %s", name_of(project), e)
            return None

    async def size(self, project: Project, path: str | None) -> Size | None:
        """Of a file or a folder of the project."""
        if (place := inside(path)) is None:
            return None
        files = [blob for blob in await self.files(project)
                 if under(blob.path, (place,)) and _to_read(blob.path)]
        if not files:
            return None
        return Size(len(files), max(1, sum(blob.size for blob in files) // BYTES_A_LINE), language(files))

    async def language(self, project: Project) -> str | None:
        return language(await self.files(project))


def _to_read(path: str) -> bool:
    name = path.rpartition("/")[2].lower()
    return ("." not in name or name.rpartition(".")[2] in CODE | TEXT) \
        and name != "package-lock.json" and not GENERATED.search(name)


LANGUAGES = {"Python": ("py",), "JavaScript or TypeScript": (
    "js", "jsx", "cjs", "mjs", "ts", "tsx", "mts", "cts", "vue")}
_LANGUAGE_OF = {ending: name for name, endings in LANGUAGES.items() for ending in endings}


def language(files: list[Blob]) -> str | None:
    """What most of the code in these files is written in."""
    amounts = Counter()
    for blob in files:
        ending = blob.path.rpartition(".")[2].lower()
        if ending in CODE:
            amounts[_LANGUAGE_OF.get(ending, ending.upper())] += blob.size
    return amounts.most_common(1)[0][0] if amounts else None


async def gather(db: AsyncSession, now: datetime) -> Facts:
    projects = {p.id: p for p in await db.scalars(
        select(Project).where(Project.deleted_at.is_(None)).order_by(Project.created_at, Project.id))}
    assets = list(await db.scalars(select(ReusableAsset).order_by(ReusableAsset.name, ReusableAsset.id)))
    needs = await _needs(db, list(projects))
    finished = await _finished(db, projects.values(), now)
    return Facts(projects=projects, assets=assets, needs=needs, finished=finished,
                 memories={i: memory_of(p) for i, p in projects.items()},
                 patterns={a.id: BY_ID[a.id] for a in assets if a.id in BY_ID},
                 closeness=await _closeness(db, assets, needs, finished))


async def measured(found: list[Candidate], facts: Facts) -> list[Candidate]:
    """With how large the thing is, and what both projects are written in, where a checkout says."""
    checkouts, result = Checkouts(), []
    for candidate in found:
        source = facts.projects[candidate.source_id]
        size = candidate.size or await checkouts.size(source, candidate.path)
        result.append(replace(candidate, size=size, target_language=await checkouts.language(
            facts.projects[candidate.target_id])))
    return result


# ── Which ones ────────────────────────────────────────────────────

@dataclass
class Choice:
    """What becomes of the candidates, and of the suggestions there are."""
    chosen: list[Candidate] = field(default_factory=list)      # open ones that still hold, and new ones
    answered: list[Candidate] = field(default_factory=list)    # rejected or done: not again
    waiting: list[Candidate] = field(default_factory=list)     # there are enough open ones
    over: list[Recommendation] = field(default_factory=list)   # what they went by is no longer so
    returned: list[Recommendation] = field(default_factory=list)  # withdrawn once, and chosen again


def _mark(at: datetime) -> str:
    return f"{WITHDRAWN} on {at.astimezone(timezone.utc):%Y-%m-%d at %H:%M:%S} UTC: {OVER}"


def _withdrawn(finding: Recommendation) -> bool:
    """Closed by Oracle, and not marked by Hunter since: that would have changed reviewed_at."""
    return finding.status == "done" and finding.reviewed_at is not None \
        and _mark(finding.reviewed_at) in (finding.supporting_signals or [])


def choose(found: list[Candidate], findings: list[Recommendation], only: Container | None = None) -> Choice:
    """found: every candidate, the best first. findings: the suggestions made so far, the newest first.
    only: the project and ref of those that may be suggested now, if not all."""
    choice, by_ref = Choice(), {}
    for finding in findings:
        if (ref := ref_of(finding.supporting_signals)) and ref.startswith(FAMILY):
            by_ref.setdefault((finding.project_id, ref), finding)
    there = {(c.target_id, FAMILY + c.ref): c for c in found}
    waiting = Counter()  # for Hunter's answer, by project
    used = set()         # what a project needs, that something was suggested for
    new = []
    for key, finding in by_ref.items():
        if finding.status in CLOSED:
            continue
        if candidate := there.get(key):
            choice.chosen.append(candidate)
            used |= candidate.need_keys
        else:
            choice.over.append(finding)
            continue
        if finding.status in UNDECIDED:
            waiting[finding.project_id] += 1
    for candidate in found:
        finding = by_ref.get((candidate.target_id, FAMILY + candidate.ref))
        if finding is None or _withdrawn(finding):
            new.append((candidate, finding))
        elif finding.status in CLOSED:
            choice.answered.append(candidate)
            used |= candidate.need_keys  # the same need isn't brought up again with something else
    for candidate, finding in new:
        if candidate.need_keys and candidate.need_keys <= used \
                or only is not None and (candidate.target_id, candidate.ref) not in only:
            continue
        if waiting.total() >= MAX_OPEN or waiting[candidate.target_id] >= MAX_EACH:
            choice.waiting.append(candidate)
            continue
        waiting[candidate.target_id] += 1
        used |= candidate.need_keys
        choice.chosen.append(candidate)
        if finding is not None:
            choice.returned.append(finding)
    return choice


async def _suggestions(db: AsyncSession, hold: bool = False) -> list[Recommendation]:
    query = (select(Recommendation).where(Recommendation.type == SUGGESTION_TYPE)
             .order_by(Recommendation.created_at.desc(), Recommendation.id)
             .execution_options(populate_existing=True))
    return list(await db.scalars(query.with_for_update() if hold else query))


# ── Saving it ─────────────────────────────────────────────────────

def draft_of(candidate: Candidate, facts: Facts, words: str | None = None) -> Draft:
    """The finding for a candidate. words: the local model's, above the plain facts."""
    said = candidate.text(facts)
    return Draft(
        source=SOURCE, project_key=facts.projects[candidate.target_id].key, ref=FAMILY + candidate.ref,
        type=SUGGESTION_TYPE, severity=candidate.severity, title=said.title,
        rationale=f"{words}\n\n{said.why}" if words else said.why,
        signals=said.evidence,
        suggested_action=said.action, expected_benefit=said.benefit, estimated_effort=candidate.effort)


def words_kept(finding: Recommendation | None, candidate: Candidate, facts: Facts) -> str | None:
    """The model's words on a finding, while its reason and the open items it goes by are the same and
    every name and number in them is still in the facts."""
    said = candidate.text(facts)
    if finding is None or not set(said.items) <= {s for s in finding.supporting_signals or []
                                                  if isinstance(s, str)}:
        return None
    text, plain = finding.rationale, f"\n\n{said.why}"
    if not text.endswith(plain) or wrong_with(words := text.removesuffix(plain), candidate, facts):
        return None
    return words


async def _again(facts: Facts, asked: dict[tuple, Candidate]) -> list[Candidate]:
    """Every candidate once more, from facts that were read again. What was measured is only of the
    same thing in the same project."""
    found = []
    for candidate in candidates(facts):
        if was := asked.get((candidate.target_id, candidate.ref)):
            if (was.source_id, was.path, was.solved) == (candidate.source_id, candidate.path, candidate.solved):
                candidate = replace(candidate, size=was.size, target_language=was.target_language)
            else:
                (candidate,) = await measured([candidate], facts)
        found.append(candidate)
    return found


def _end(finding: Recommendation, now: datetime) -> None:
    """What it went by is gone: the project has one now, or what asked for it is closed."""
    signals = [s for s in finding.supporting_signals or []
               if not (isinstance(s, str) and s.startswith((WITHDRAWN, OVER.capitalize())))]
    if finding.status in UNDECIDED:
        finding.status, finding.reviewed_at = "done", now
        finding.supporting_signals = [_mark(now), *signals]
    else:  # Hunter decided to do it, so when it is done is his to say
        finding.severity = "low"
        finding.supporting_signals = [OVER.capitalize(), *signals]


@dataclass
class Result:
    facts: Facts
    choice: Choice
    counts: dict | None = None   # of store.save, when it was saved
    worded: int = 0


async def look(now: datetime | None = None, session_factory=AsyncSessionLocal
               ) -> tuple[Facts, list[Candidate], list[Recommendation]]:
    async with session_factory() as db:
        facts = await gather(db, now or datetime.now(timezone.utc))
        findings = await _suggestions(db)
        db.expunge_all()
    remember(facts, findings)
    return facts, await measured(candidates(facts), facts), findings


async def suggest(save: bool = False, writer: Writer | None = None, now: datetime | None = None,
                  session_factory=AsyncSessionLocal) -> Result:
    now = now or datetime.now(timezone.utc)
    facts, found, before = await look(now, session_factory)
    choice = choose(found, before)
    if not save:
        return Result(facts, choice)
    # The model may take minutes, so it is asked before anything is locked
    by_ref = {(f.project_id, ref_of(f.supporting_signals)): f for f in reversed(before)}
    words, asked = {}, {(c.target_id, c.ref): c for c in choice.chosen}
    for key, candidate in asked.items():
        said = candidate.text(facts)
        finding = by_ref.get((candidate.target_id, FAMILY + candidate.ref))
        text = words_kept(finding, candidate, facts) or (
            await writer.sentence(candidate, facts) if writer else None)
        words[key] = text, said.why, said.items
    async with session_factory() as db:
        # Once more, held until they are saved: Hunter may have answered one meanwhile, or closed what
        # it was about, or the project may have it now. What only came up since waits for the next run
        await take_turns(db)
        facts, findings = await gather(db, now), await _suggestions(db, hold=True)
        remember(facts, findings)
        kept_back = choice.waiting
        choice = choose(await _again(facts, asked), findings, only=asked)
        choice.waiting += kept_back
        for finding in choice.over:
            _end(finding, now)
        for finding in choice.returned:
            finding.status, finding.reviewed_at, finding.generated_at = "new", None, now
        by_ref = {(f.project_id, ref_of(f.supporting_signals)): f for f in reversed(findings)}
        drafts, worded = [], 0
        for candidate in choice.chosen:
            if (key := (candidate.target_id, candidate.ref)) not in asked:
                continue  # another run made it meanwhile, or its reason came back: it stays as it is
            (text, *about), said = words[key], candidate.text(facts)
            finding = by_ref.get((candidate.target_id, FAMILY + candidate.ref))
            if not text or about != [said.why, said.items] or wrong_with(text, candidate, facts):
                # None, or about what was there then: those that another run saved may do
                text = words_kept(finding, candidate, facts)
            drafts.append(draft_of(candidate, facts, text))
            worded += text is not None
        counts = await save_findings(db, drafts, now, made_by=JOB)
    return Result(facts, choice, counts, worded)


async def run_job() -> None:
    """The scheduled job."""
    await suggest(save=True, writer=Writer.local())


# ── By hand ───────────────────────────────────────────────────────

def lines_of(candidate: Candidate, facts: Facts) -> list[str]:
    said = candidate.text(facts)
    return [said.title, f"  Why: {said.why}", *(f"  - {line}" for line in said.evidence),
            f"  Do: {said.action}"]


async def _main(key: str | None, save: bool) -> int:
    async with AsyncSessionLocal() as db:
        keys = set(await db.scalars(select(Project.key).where(Project.deleted_at.is_(None))))
    if key and key.upper() not in keys:  # before anything is saved
        print(f"There is no project {key.upper()[:20]}")
        return 1
    result = await suggest(save, Writer.local() if save else None)
    facts, choice = result.facts, result.choice
    wanted = {p.id for p in facts.projects.values() if key is None or p.key == key.upper()}

    def ours(found: list[Candidate]) -> list[Candidate]:
        return [c for c in found if c.target_id in wanted]
    for candidate in ours(choice.chosen):
        print("\n".join(lines_of(candidate, facts)) + "\n")
    if not ours(choice.chosen):
        print("Nothing to suggest.")
    for title, found in (("Answered before, so not suggested again", choice.answered),
                         (f"Kept back, since at most {MAX_OPEN} wait for an answer, {MAX_EACH} a project",
                          choice.waiting)):
        if found := ours(found):
            print(f"{title}:\n" + "\n".join(f"  - {c.text(facts).title}" for c in found))
    print("Semantic search was used." if facts.closeness.searched
          else "Semantic search is not set up or off, so only the same words were matched.")
    if result.counts:
        print(f"Findings: {result.counts['made']} made, {result.counts['updated']} updated, "
              f"{len(choice.over)} over. {result.worded} in the local model's words.")
    else:
        print("Nothing was saved.")
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m src.reuse.suggest", description="What one project has that another could use.")
    parser.add_argument("key", nargs="?", help="only what is for this project, such as GGD")
    parser.add_argument("--save", action="store_true",
                        help="also make the findings of every project, as the daily job does")
    args = parser.parse_args(argv)
    if args.key and args.save:
        parser.error("--save is for every project at once: at most a few wait for an answer in all")
    return asyncio.run(_main(args.key, args.save))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
