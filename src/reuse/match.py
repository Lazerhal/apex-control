"""The rules of the cross-project suggestions: from what APEX knows of every project to what one of
them could use of another, the best first. Plain Python on facts read elsewhere (suggest.py).

There are five kinds of candidate:

- lacks: the project has none of a known pattern on its main branch, and its own open tasks,
  problems or risks are about it
- worse: it has its own version, with open problems about it, and the other project's has none
- implied: it has none, and what it does calls for it (IMPLIED)
- listed: something Hunter put in the registry himself, that what is open in the project is about
- fix: an open problem that reads like one another project finished

An item is about something when its title says so in the pattern's own words (`asks` in
patterns.py), in two of an entry's tags or in its name, or when semantic search has it close to that
entry and to no other. Words count twice as much as meaning alone.
"""
import re
import uuid
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime

from src.db.models import Project, ProjectStage, ProjectType, ReusableAsset
from src.reuse.check import Memory, inside
from src.reuse.patterns import Pattern, asks_for, spaced

# Who gets suggestions: projects somebody works on or uses. Any project can be where a thing comes from
STAGES = (ProjectStage.planning.value, ProjectStage.active_development.value, ProjectStage.live.value)
WORKED_ON = STAGES[1:]
WEIGHTS = {"critical": 4, "high": 3, "medium": 2}   # of an item by its priority or severity; else 1
STRONGEST = 3               # items that count, so that a long backlog doesn't win from a real problem
LACKS_AT, WORSE_AT = 1.5, 3   # weight, below which it is not worth bringing up
SOLID = 3                   # quality in the registry; what Hunter rated lower isn't offered to others

# Cosine similarity of qwen3-embedding:0.6b. Chosen with care but not measured on real items: the
# preview prints every score it went by, so they can be set by those
CLOSE = 0.55                # a short item and an entry's description
CLEARLY = 0.03              # ... and this much closer than to any other entry
ALSO_READ = CLOSE - CLEARLY # so an entry that is almost as close is seen too
FIX_CLOSE = 0.75            # two items that say the same
SHARED_WORDS, SHARED_PART = 3, 0.5   # without it: words in both titles, and of all in either

WEB = re.compile(r"https?://\S+$")
SMALL, MEDIUM = 300, 1500   # lines
EFFORTS = ("small", "medium", "large")
EFFORT_WORDS = {"small": "a few hours", "medium": "about a day", "large": "a few days"}
SHOWN = 3

# Says nothing about what a title is about
GENERIC = frozenset("""a an and are at be bug by can cannot does doesn don error errors fail failed fails
failing fix fixed fixes for from get has have in into is issue it its no not of on or page problem so the
their there this to when while with won work working works wrong add added adds make new update updated
use used uses using after all also but still that than then they was were will""".split())


@dataclass(frozen=True)
class Need:
    """Something open in a project."""
    kind: str           # task, issue, risk or finding, as semantic search calls them
    id: uuid.UUID
    project_id: uuid.UUID
    title: str
    level: str | None   # its priority or severity
    about: str          # which one it is: "T-012, open, high"
    problem: bool       # something that is wrong, rather than something to make

    @property
    def weight(self) -> int:
        return WEIGHTS.get(self.level or "", 1)

    @property
    def key(self) -> tuple[str, uuid.UUID]:
        return self.kind, self.id


@dataclass(frozen=True)
class Size:
    files: int
    lines: int
    language: str | None = None


@dataclass(frozen=True)
class Solved:
    """Something a project finished."""
    kind: str           # as Need's, or request (Forge's) or change (merged)
    id: uuid.UUID
    project_id: uuid.UUID
    title: str
    about: str
    at: datetime
    place: str | None = None   # where the work itself is
    size: Size | None = None


@dataclass
class Closeness:
    """What semantic search has close to each other, with the score. Not by an item that changed since it
    was indexed: until the next index run nothing can be said of it."""
    to_asset: dict[tuple[uuid.UUID, str, uuid.UUID], float] = field(default_factory=dict)
    to_problem: dict[tuple[str, uuid.UUID, str, uuid.UUID], float] = field(default_factory=dict)
    changed: set[uuid.UUID] = field(default_factory=set)   # what is open and changed, and its projects
    finished_changed: bool = False                         # something finished did


@dataclass
class Facts:
    projects: dict[uuid.UUID, Project]
    assets: list[ReusableAsset]
    needs: list[Need]
    finished: list[Solved]
    memories: dict[uuid.UUID, Memory]
    patterns: dict[uuid.UUID, Pattern]   # of the entries that are a known pattern
    closeness: Closeness | None = None   # None: semantic search can't say


@dataclass(frozen=True)
class Matched:
    need: Need
    score: float | None = None  # how close in meaning; None: in the same words

    @property
    def weight(self) -> float:
        return self.need.weight / (1 if self.score is None else 2)

    @property
    def line(self) -> str:
        meaning = f" (close in meaning, {self.score:.2f})" if self.score is not None else ""
        return f"{self.need.about}: {self.need.title}{meaning}"


@dataclass(frozen=True)
class Said:
    """A candidate in plain words."""
    title: str
    why: str
    evidence: list[str]
    meaning: str | None     # what semantic search had to say, when the candidate hangs on it
    action: str
    benefit: str


def name_of(project: Project) -> str:
    return project.key or project.apex_id


def weigh(matched: list[Matched]) -> float:
    return sum(sorted((m.weight for m in matched), reverse=True)[:STRONGEST])


def _count(number: int, word: str) -> str:
    return f"{number} {word}{'' if number == 1 else 's'}"


def _about(number: int) -> str:
    """A rough number, that doesn't change with every commit: 1,234 is 1,200."""
    step = 10 ** max(1, len(str(number)) - 2)
    return f"{max(step, round(number / step) * step):,}"


@dataclass(frozen=True)
class Candidate:
    kind: str
    ref: str                      # stable: an answer to it holds for good
    target_id: uuid.UUID
    source_id: uuid.UUID
    points: float
    asset: ReusableAsset | None = None
    path: str | None = None       # in the source project
    matched: tuple[Matched, ...] = ()
    solved: Solved | None = None
    because: str | None = None    # of an implied one
    hangs_on_meaning: bool = False
    size: Size | None = None
    target_language: str | None = None

    @property
    def need_keys(self) -> frozenset:
        return frozenset(m.need.key for m in self.matched)

    @property
    def severity(self) -> str:
        """Never high: that would count against the project's health on the Reports page."""
        return "medium" if any(m.weight >= WEIGHTS["high"] for m in self.matched) else "low"

    @property
    def other_language(self) -> bool:
        return bool(self.size and self.size.language and self.target_language
                    and self.size.language != self.target_language)

    @property
    def effort(self) -> str | None:
        if self.size is None:
            return None
        step = 0 if self.size.lines <= SMALL else 1 if self.size.lines <= MEDIUM else 2
        return EFFORTS[min(step + self.other_language, len(EFFORTS) - 1)]

    def text(self, facts: Facts) -> Said:
        source, target = (name_of(facts.projects[i]) for i in (self.source_id, self.target_id))
        evidence = [f"Where it lives: {source}, {self._place(facts)}"]
        if self.kind in ("lacks", "implied"):
            memory = facts.memories[self.target_id]
            evidence.append(f"{target}'s main branch: none found, as of {memory.day}")
        elif self.kind == "worse":
            own = facts.memories[self.target_id].found[facts.patterns[self.asset.id].slug]
            more = f" and {own.more} more" if own.more else ""
            evidence.append(f"{target}'s own: {', '.join(own.places)}{more}")
        evidence += [f"{target}, {m.line}" for m in self.matched[:SHOWN]]
        if (more := len(self.matched) - SHOWN) > 0:
            evidence.append(f"{target} has {_count(more, 'more open item')} about it")
        evidence.append(self._work(target))
        scores = [m.score for m in self.matched if m.score is not None]
        title, why, action, benefit = getattr(self, f"_{self.kind}")(facts, source, target)
        return Said(title[:200], why, evidence, "Semantic search matched it, with a score of "
                    f"{max(scores):.2f}" if self.hangs_on_meaning and scores else None, action, benefit)

    def _place(self, facts: Facts) -> str:
        if self.solved:
            return ", ".join(filter(None, (self.solved.about, self.solved.place)))
        checked = self.asset.last_validated if self.path == self.asset.repo_path \
            else facts.memories[self.source_id].checked
        quality = f", rated {self.asset.quality_score} of 5" if self.asset.quality_score else ""
        return f"{self.path}" + (f" (there on {checked})" if checked else "") + quality

    def _work(self, target: str) -> str:
        if self.size is None:
            return "Work: not known, " + ("APEX doesn't have the change itself" if self.solved
                                          else "how large it is can't be read on this PC")
        what = f"about {_about(self.size.lines)} lines"
        if self.size.language and not self.solved:
            what += f" of {self.size.language}"
        what += f" in {_count(self.size.files, 'file')}"
        if self.other_language:
            what += f"; {target} is mostly {self.target_language}, so it is to be written again"
        return f"Work: {EFFORT_WORDS[self.effort]} at a guess, {what}"

    def _start(self, target: str, source: str) -> str:
        how = "as an example to go by" if self.other_language else "and take what fits"
        return (f"Open {self._path_in(source)} {how}. When {target} has it, name {target} under "
                "\"used by\" of the entry on the Reuse page, so that it isn't suggested again.")

    def _path_in(self, source: str) -> str:
        return self.path if WEB.match(self.path) else f"{self.path} in {source}"

    def _first(self) -> str:
        return f"\"{self.matched[0].need.title}\""

    def _lacks(self, facts: Facts, source: str, target: str):
        items = _count(len(self.matched), "open item") + (" is" if len(self.matched) == 1 else " are")
        return (f"{target} could use {source}'s {self.asset.name}",
                f"{target} has none of it on its main branch, and "
                f"{items} about it, such as {self._first()}. {source} has it already.",
                self._start(target, source), "It doesn't have to be made from nothing")

    def _listed(self, facts: Facts, source: str, target: str):
        items = _count(len(self.matched), "open item") + (" is" if len(self.matched) == 1 else " are")
        return (f"{target} could use {source}'s {self.asset.name}",
                f"In {target}, {items} about what this registry entry does, such as {self._first()}, "
                f"and the entry doesn't name {target} as using it.",
                self._start(target, source), "It doesn't have to be made from nothing")

    def _worse(self, facts: Facts, source: str, target: str):
        return (f"{source}'s {self.asset.name} may be better than {target}'s",
                f"{target} has its own, with {_count(len(self.matched), 'open problem')} about it, such as "
                f"{self._first()}. {source} has one too, and no open problem about it.",
                f"Before fixing it in {target}, compare it with {self._path_in(source)}, and take over "
                "what is done better there.", "One good version, not two to keep right")

    def _implied(self, facts: Facts, source: str, target: str):
        return (f"{target} could use {source}'s {self.asset.name}",
                f"{target} {self.because}, and none of it was found on its main branch. "
                f"{source} has it already.",
                self._start(target, source), "It is there before it is missed")

    def _fix(self, facts: Facts, source: str, target: str):
        return (f"{source} finished something like {target}'s {self._first()}",
                f"It is open in {target}, and reads like \"{self.solved.title}\" in {source}, which was "
                f"done on {self.solved.at:%Y-%m-%d}.",
                f"See how {source} did it ({self._place(facts)}) before starting on it in {target}.",
                "The same problem isn't solved twice")


# ── What is about what ────────────────────────────────────────────

def _named(asset: ReusableAsset, text: str) -> bool:
    """Whether a title is about something Hunter put in himself: it has two of its tags, or its name."""
    words = spaced(text)
    if sum(1 for tag in set(asset.tags or []) if len(tag) > 1 and spaced(tag).strip()
           and spaced(tag) in words) >= 2:
        return True
    name = telling(asset.name)
    return len(name) >= 2 and name <= telling(text)


def telling(text: str) -> frozenset[str]:
    """The words of a title that say what it is about, without their endings: "templates", "template"
    and "templating" are the same."""
    return frozenset(re.sub(r"(?<=\w{4})e$", "", re.sub(r"(?<=\w{4})(?:ing|ed|es|s)$", "", word))
                     for word in spaced(text).split() if word not in GENERIC and len(word) > 1)


def about(facts: Facts) -> dict[tuple[uuid.UUID, uuid.UUID], list[Matched]]:
    """What is open about each entry in each project, the heaviest first: (entry, project) to items."""
    found: dict[tuple, list[Matched]] = defaultdict(list)
    scores: dict[tuple, dict[uuid.UUID, float]] = defaultdict(dict)
    if facts.closeness:
        for (asset_id, *key), score in facts.closeness.to_asset.items():
            scores[tuple(key)][asset_id] = score
    for need in facts.needs:
        close = sorted(scores.get(need.key, {}).items(), key=lambda item: -item[1])
        clearly = close and close[0][1] >= CLOSE and (
            len(close) == 1 or close[0][1] - close[1][1] >= CLEARLY)
        for asset in facts.assets:
            pattern = facts.patterns.get(asset.id)
            if asks_for(pattern, need.title) if pattern else _named(asset, need.title):
                found[asset.id, need.project_id].append(Matched(need))
            elif clearly and close[0][0] == asset.id:
                found[asset.id, need.project_id].append(Matched(need, close[0][1]))
    for matched in found.values():
        matched.sort(key=lambda m: (-m.weight, m.need.title, str(m.need.id)))
    return found


# ── The candidates ────────────────────────────────────────────────

def _keeps_accounts_or_money(project: Project, memory: Memory) -> str | None:
    if project.stage in WORKED_ON and {"auth", "billing"} & memory.found.keys():
        does = " and ".join(words for slug, words in (("auth", "signs people in"), ("billing", "takes payments"))
                            if slug in memory.found)
        return f"{does}, so its log could hold keys or tokens"
    return None


def _has_visitors(project: Project, memory: Memory) -> str | None:
    if project.stage == ProjectStage.live.value and project.live_url and project.type not in (
            ProjectType.governed_system.value, ProjectType.infrastructure.value):
        return "is live at its own address"
    return None


# What a project that does something should also have, by the pattern
IMPLIED = {"logging": _keeps_accounts_or_money, "analytics": _has_visitors}


def _source(facts: Facts, asset: ReusableAsset, target: Project, matched) -> tuple[Project, str] | None:
    """Whose version to go by, and where it is: the entry's own, or the best one the check found when
    that one is gone or has open problems and another has none."""
    def troubled(project: Project) -> bool:
        return any(m.need.problem for m in matched.get((asset.id, project.id), ()))
    named, source = None, facts.projects.get(asset.source_project_id)
    if source is not None and source.id == target.id:
        return None  # the good one is its own
    if source is not None and (inside(asset.repo_path) or WEB.match(asset.repo_path or "")) \
            and facts.memories[source.id].missing.get(str(asset.id)) != asset.repo_path:
        named = source, asset.repo_path
        if not troubled(source):
            return named
    if (pattern := facts.patterns.get(asset.id)) is None:
        return named
    others = []
    for project in facts.projects.values():
        if project.id != target.id and (found := facts.memories[project.id].found.get(pattern.slug)):
            others.append((troubled(project), project.stage != ProjectStage.live.value,
                           -len(found.places) - found.more, name_of(project), project, found.places[0]))
    best = min(others, key=lambda o: o[:4], default=None)
    return best[4:] if best and not (named and best[0]) else named


def _of_entry(facts: Facts, asset: ReusableAsset, target: Project, matched) -> Candidate | None:
    if asset.quality_score is not None and asset.quality_score < SOLID \
            or target.id in (asset.used_by_projects or []):
        return None
    if (found := _source(facts, asset, target, matched)) is None:
        return None
    source, path = found
    pattern, memory = facts.patterns.get(asset.id), facts.memories[target.id]
    items = matched.get((asset.id, target.id), [])
    better = (asset.quality_score or SOLID) - SOLID

    def made(kind: str, points: float, taken: list[Matched] = (), at: float = 0, because: str | None = None):
        said = weigh([m for m in taken if m.score is None])
        return Candidate(kind, f"entry {asset.id}", target.id, source.id, points + better, asset, path,
                         tuple(taken), because=because, hangs_on_meaning=said < at)
    if pattern is None:
        return made("listed", weigh(items), items, LACKS_AT) if weigh(items) >= LACKS_AT else None
    if memory.commit is None:
        return None  # what it has isn't known
    if pattern.slug in memory.found:
        problems = [m for m in items if m.need.problem]
        if weigh(problems) < WORSE_AT or any(
                m.need.problem for m in matched.get((asset.id, source.id), ())):
            return None
        return made("worse", weigh(problems), problems, WORSE_AT)
    if weigh(items) >= LACKS_AT:
        return made("lacks", 1 + weigh(items), items, LACKS_AT)
    if (implied := IMPLIED.get(pattern.slug)) and (because := implied(target, memory)):
        return made("implied", 1, items, because=because)
    return None


def _fixes(facts: Facts, targets: dict[uuid.UUID, Project]) -> Iterator[Candidate]:
    """Open problems that another project has finished before."""
    words = {(s.kind, s.id): telling(s.title) for s in facts.finished}
    solved = {(s.kind, s.id): s for s in facts.finished}
    having = defaultdict(list)
    for key, its in words.items():
        for word in its:
            having[word].append(key)
    close = defaultdict(dict)
    if facts.closeness:
        for (kind, id_, *other), score in facts.closeness.to_problem.items():
            close[kind, id_][tuple(other)] = score
    for need in facts.needs:
        if not need.problem or need.project_id not in targets or need.weight < LACKS_AT:
            continue
        its, options = telling(need.title), []
        shared = Counter(key for word in its for key in having[word])
        for key in shared.keys() | close[need.key].keys():
            one, both = solved.get(key), shared[key]
            if one is None or one.project_id == need.project_id:
                continue
            by_words = both >= SHARED_WORDS and both / len(its | words[key]) >= SHARED_PART
            score = None if by_words else close[need.key].get(key)
            if by_words or score is not None:
                options.append((score is None, one.place is not None, both, score or 0, one.at, str(one.id),
                                one, score))
        if options:
            *_, one, score = max(options, key=lambda o: o[:6])
            matched = Matched(need, score)
            yield Candidate("fix", f"fix {need.kind} {need.id}", need.project_id, one.project_id,
                            1 + matched.weight, matched=(matched,), solved=one, size=one.size,
                            hangs_on_meaning=score is not None)


def candidates(facts: Facts) -> list[Candidate]:
    """Everything worth suggesting, the best first. There can be more than Hunter is shown."""
    # Findings are kept by their project's key, so one without a key can't have any
    targets = {i: p for i, p in facts.projects.items() if p.stage in STAGES and p.key}
    matched = about(facts)
    found = [candidate for asset in facts.assets for target in targets.values()
             if (candidate := _of_entry(facts, asset, target, matched))]
    found += _fixes(facts, targets)
    return sorted(found, key=lambda c: (-c.points, c.kind == "implied",
                                        name_of(facts.projects[c.target_id]), c.ref))
