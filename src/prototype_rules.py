"""The rules behind the prototype scorecard (original plan §12.11: "scores new builds on leverage,
quality, speed, monetization, and maintainability").

Five lines, one for each of those, valued from 1 to 10 where higher is better. A line's value comes
from a few checks (LINES' `about` says what they are), each with its points and what it rests on. A
check APEX has no data for is unknown, never 0: the line is worked out from the others, and with no
more than half of its points known it has no value. The score is the average of the lines times 10, so 10 to
100, and it takes ENOUGH of them. A line that makes no sense for a project (earning, for APEX itself)
is left out. Hunter may set a line's value himself, and that always counts.

The plan names the five lines and nothing else, so the checks, their points and the limits below are a
first choice, all of them here. How a new build turned out is all this says. Whether a running project
should stop is the kill score's question (§12.12), and whether an idea is worth building the idea
score's (§21).

Plain rules, no model and no database here: src/prototype_score.py reads the facts, and has the local
model word a result. What it wrote is checked here too (read_words).
"""
import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import date

# A build is new for this long after the first commit on its main branch
NEW_DAYS = 90

LOWEST, HIGHEST = 1, 10
MAX_REASON = 300
SHOWN = 3  # things named of a longer list

LEVERAGE, QUALITY, SPEED = "leverage", "quality", "speed"
MONETIZATION, MAINTAINABILITY = "monetization", "maintainability"


@dataclass(frozen=True)
class Line:
    id: str
    name: str
    weight: int
    about: str


LINES = (
    Line(LEVERAGE, "Leverage", 20,
         "What it shares with your other projects, and what they can take from it"),
    Line(QUALITY, "Quality", 20, "Whether its checks pass, and what is broken"),
    Line(SPEED, "Speed", 20, "How long it took from the first commit until it was live"),
    Line(MONETIZATION, "Monetization", 20, "What it earns, and whether it has a way to be paid"),
    Line(MAINTAINABILITY, "Maintainability", 20,
         "Its documents, its tests, and how many outside services it needs"),
)
BY_ID = {line.id: line for line in LINES}

WELL, MIXED, WEAK, TOO_LITTLE = "went well", "mixed", "needs work", "too little to go on"
RESULTS = (WELL, MIXED, WEAK, TOO_LITTLE)
# From these scores
WELL_AT, MIXED_AT = 70, 45
# The share of the lines that count (by weight) that must have a value before there is a score
ENOUGH = 0.6
# More than this share of a line's points must be known before it has a value. So no open problem in
# APEX is never enough by itself to call a build good: nobody may be looking
HALF_A_LINE = 0.5
# A line from here is one that went well, and one up to here holds the build back
GOOD_FROM, WEAK_TO = 7, 4

# Not made to earn: APEX itself, a trading system. The same as in the kill score
NOT_TO_EARN = ("infrastructure", "governed-system")

# Patterns of the reuse registry (src/reuse/patterns.py) that are a way to be paid
EARNING = {"billing": "taking payment", "affiliate": "affiliate links"}
# Live within this many days gets all the points, after this many none
FAST_DAYS, SLOW_DAYS = 14, 90
# The points of 10 that one which isn't live yet can have
NOT_LIVE_AT_MOST = 6
# A repo with a test file for every so many code files has enough of them
CODE_FILES_A_TEST = 10
# Outside services: up to this many are no burden, from this many they are all the burden there is
FEW_SERVICES, MANY_SERVICES = 3, 10

# States of the main branch's checks (CI_STATES in src/github_ingest.py) that say how it stands
PASSES, FAILS, NO_CHECKS = "success", "failure", "none"


@dataclass(frozen=True)
class Problem:
    severity: str  # critical or high
    text: str


@dataclass(frozen=True)
class Facts:
    """What APEX holds about one build, as src/prototype_score.py read it."""
    type: str
    today: date
    started: date  # its first commit
    launched: bool
    live_since: date | None = None
    # Why its code couldn't be looked at the last time, or None
    code_unseen: str | None = None
    code_files: int | None = None  # None: never looked at
    test_files: int | None = None
    # The known patterns in its code, by slug: (name, the other projects that have it too). None: the
    # reuse check hasn't looked at it yet
    patterns: dict[str, tuple[str, list[str]]] | None = None
    uses: list[str] = field(default_factory=list)  # registry entries of others that name it as a user
    gives: list[str] = field(default_factory=list)  # registry entries that live in it
    # The main branch's checks as last read; None and why when they weren't
    ci: str | None = None
    ci_unseen: str | None = None
    problems: list[Problem] = field(default_factory=list)
    down: list[str] = field(default_factory=list)  # hosted parts that are down
    # Hosted parts that APEX can't tell of whether they are up: not read lately, or their host doesn't say
    not_read: list[str] = field(default_factory=list)
    # In 30 days, in US dollars
    income_usd: float | None = None  # None: not known
    income_unseen: str | None = None  # why it isn't
    income_from: str = ""
    income_written: bool = False  # only its documents say so: it may be an estimate
    cost_usd: float | None = None  # a month; None: some of it isn't known, or nothing is recorded
    planned_income: list[str] = field(default_factory=list)  # ways to earn its documents name
    docs_score: int | None = None  # None: Scribe hasn't scored them yet
    docs_behind: list[str] = field(default_factory=list)
    services: list[str] | None = None  # what it depends on; None: nothing is recorded


# ── The checks ────────────────────────────────────────────────────

@dataclass(frozen=True)
class Check:
    """One thing a line goes by. got None: not known, and said says why."""
    said: str
    got: float | None
    of: float
    # What would help: to get the missing points, or to know them
    fix: str
    evidence: tuple[str, ...] = ()
    urgent: bool = False  # broken now: it comes before anything else
    # The same without what changes every day, for the local model: it is asked again for other facts
    steady: str | None = None


def plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n:,} {one if n == 1 else many or one + 's'}"


def _named(names: list[str], shown: int = SHOWN) -> str:
    more = len(names) - shown
    return ", ".join(names[:shown]) + (f" and {more} more" if more > 0 else "")


def _ramp(value: float, start: float, end: float) -> float:
    """1 up to start, 0 from end on, in a straight line between."""
    return min(1.0, max(0.0, (end - value) / (end - start)))


def _leverage(f: Facts) -> list[Check]:
    fix = "see on the Reuse page what your other projects already have for its next part"
    if f.patterns is None:
        checks = [Check("The reuse check hasn't looked at its code yet", None, 6,
                        "see that the hourly reuse check can read its code: its local path has to be its "
                        "checkout on this PC")]
    else:
        shared = {name: keys for name, keys in f.patterns.values() if keys}
        names = [*shared, *(name for name in f.uses if name not in shared)]
        evidence = [f"{name}: also in {_named(keys, 5)}" for name, keys in shared.items()]
        evidence += [f"{name}: the reuse registry names it as a user" for name in names
                     if name not in shared]
        checks = [Check(f"It shares {plural(len(names), 'known part')} with your other projects"
                        if names else "It shares no known part with your other projects",
                        6 * min(len(names), 3) / 3, 6, fix, tuple(evidence))]
    checks.append(Check(
        f"{plural(len(f.gives), 'part')} of it {'is' if len(f.gives) == 1 else 'are'} in the reuse registry"
        if f.gives else "No part of it is in the reuse registry",
        4 * min(len(f.gives), 2) / 2, 4,
        "add the part of it that another project could use to the Reuse page",
        tuple(f"In the registry: {name}" for name in f.gives[:SHOWN])))
    return checks


def _quality(f: Facts) -> list[Check]:
    critical = [p for p in f.problems if p.severity == "critical"]
    high = [p for p in f.problems if p.severity != "critical"]
    said = [f"{plural(len(of), f'{what} problem')} open" for what, of in
            (("critical", critical), ("high", high)) if of]
    if f.down:
        said.append(f"{plural(len(f.down), 'hosted part')} down")
    fix = ("bring back what is down: the Integrations page names it" if f.down else
           "solve its critical problems first: the Findings page and its known issues have them" if critical else
           "work through its high problems: the Findings page and its known issues have them")
    if f.not_read and not said:
        problems = Check("No critical or high problem is open in APEX, but whether what hosts it is up isn't known",
                         None, 5, "look at its hosts on the Integrations page: APEX can't tell whether all of it is up",
                         tuple(f"Not known to be up: {name}" for name in f.not_read[:SHOWN]))
    else:
        problems = Check(
            " and ".join(said) if said else "No critical or high problem is open in APEX",
            max(0.0, 5 - 2.5 * (len(critical) + len(f.down)) - len(high)), 5, fix,
            tuple([f"Down: {name}" for name in f.down[:SHOWN]]
                  + [f"{p.severity.capitalize()}: {p.text}" for p in (critical + high)[:SHOWN]]
                  + [f"Not known to be up: {name}" for name in f.not_read[:SHOWN]]),
            urgent=bool(critical or f.down))
    states = {PASSES: ("The checks on its main branch pass", 5),
              FAILS: ("The checks on its main branch fail", 0),
              NO_CHECKS: ("No checks run on its main branch", 0)}
    if f.ci not in states:
        why = f.ci_unseen or {"pending": "they haven't all ended yet",
                              "partial": "there are more of them than APEX reads"}.get(
                                  f.ci, "GitHub doesn't say")
        return [problems, Check(
            f"How its checks went isn't known: {why}", None, 5,
            "look at its GitHub repo on the Integrations page: APEX doesn't know how its checks went")]
    said, got = states[f.ci]
    return [problems, Check(
        said, got, 5, "fix what makes the checks on its main branch fail" if f.ci == FAILS else
        "have its tests run on GitHub for every push to its main branch", urgent=f.ci == FAILS)]


def _speed(f: Facts) -> list[Check]:
    first = f"First commit: {f.started}"
    if f.live_since is not None:
        days = max((f.live_since - f.started).days, 0)
        return [Check(f"Live {plural(days, 'day')} after its first commit",
                      10 * _ramp(days, FAST_DAYS, SLOW_DAYS), 10,
                      "cut the next version down to what somebody can use within two weeks",
                      (first, f"Live since {f.live_since}"))]
    if f.launched:
        return [Check("It is live, but APEX doesn't know since when", None, 10,
                      "set the value for speed yourself: APEX never saw it before it was live", (first,))]
    days = max((f.today - f.started).days, 0)
    if days <= FAST_DAYS:
        return [Check(f"{plural(days, 'day')} since its first commit: too early to say", None, 10,
                      "put a first version live, however small", (first,))]
    # It can only take longer than this, and what isn't live yet hasn't gone well yet
    return [Check(f"Its stage isn't live yet, {plural(days, 'day')} after its first commit",
                  min(NOT_LIVE_AT_MOST, 10 * _ramp(days, FAST_DAYS, SLOW_DAYS)), 10,
                  "put a first version live, however small", (first,), steady="Its stage isn't live yet")]


def _monetization(f: Facts) -> list[Check]:
    checks = []
    # What did come in before it was live counts all the same, but not what its documents expect
    if not f.launched and (f.income_written or not (f.income_usd or 0) > 0):
        checks.append(Check("It isn't live yet, so whether it earns can't be known", None, 6,
                            "put a first version live, however small"))
    else:
        fix = "find out what somebody would pay for, and ask for it on the site"
        if f.income_usd is None:
            checks.append(Check(f"What it earns isn't known: {f.income_unseen or 'APEX reads no income for it'}",
                                None, 6, "add its Stripe or Gumroad account to Ledger, or write its monthly "
                                "revenue in its documents"))
        elif f.income_usd <= 0:
            checks.append(Check("It earned nothing in the last 30 days", 0, 6, fix, (f.income_from,)))
        else:
            earned = (f"Its documents say it earns ${f.income_usd:,.2f} a month" if f.income_written else
                      f"It earned ${f.income_usd:,.2f} in 30 days")
            evidence = [f.income_from]
            if f.cost_usd is None:
                said, got = f"{earned}; what it costs isn't all known", 4
                fix = "fill in what it costs on the Costs page"
            else:
                covered = f.income_usd >= f.cost_usd
                said = f"{earned}, {'which covers its' if covered else 'less than its'} costs"
                got = 6 if covered else 4
                evidence.append(f"Costs: ${f.cost_usd:,.2f} a month")
            checks.append(Check(said, got, 6, fix, tuple(evidence)))
    found = [f.patterns[slug][0] for slug in EARNING if slug in (f.patterns or {})]
    fix = "choose one way it could earn, and build the smallest version of that"
    if found:
        checks.append(Check(f"Its code has a way to be paid: {_named([EARNING[s] for s in EARNING if s in f.patterns])}",
                            4, 4, fix, tuple(f"Found in its code: {name}" for name in found)))
    elif f.patterns is None:
        checks.append(Check("Whether its code has a way to be paid isn't known yet", None, 4,
                            "check that its repo has a checkout on this PC, set as its local path"))
    elif f.planned_income:
        checks.append(Check("Its documents name a way to earn, but its code doesn't have one yet", 2, 4,
                            "build the first of the ways to earn that its documents name",
                            tuple(f"In its documents: {name}" for name in f.planned_income[:SHOWN])))
    else:
        checks.append(Check("Neither its code nor its documents have a way to be paid", 0, 4, fix))
    return checks


def _maintainability(f: Facts) -> list[Check]:
    if f.docs_score is None:
        docs = Check("Its documents haven't been scored yet", None, 4, "write its first documents")
    else:
        said = f"Its documents are {f.docs_score}% complete"
        if f.docs_behind:
            behind = "one is" if len(f.docs_behind) == 1 else f"{len(f.docs_behind)} are"
            said += f", and {behind} behind its code"
        docs = Check(said, max(0.0, 4 * f.docs_score / 100 - len(f.docs_behind)), 4,
                     "bring the documents that its code left behind up to date" if f.docs_behind else
                     "fill in what its documents still miss: /missing lists it",
                     tuple(f"Behind the code: {path}" for path in f.docs_behind[:SHOWN]))
    if f.code_files is None or f.test_files is None:
        tests = Check(f"Whether it has tests isn't known: {f.code_unseen or 'its code was not looked at yet'}",
                      None, 3, "check that its repo has a checkout on this PC, set as its local path")
    else:
        seen = plural(f.test_files, "test file") + " for " + plural(f.code_files, "code file")
        share = min(1.0, f.test_files * CODE_FILES_A_TEST / f.code_files) if f.code_files else 0.0
        tests = Check(f"It has {seen}" if f.test_files else f"It has no tests for {plural(f.code_files, 'code file')}",
                      3 * share, 3, "add tests for the part that would hurt most if it broke")
    if f.services is None:
        services = Check("What it depends on isn't recorded", None, 3,
                         "record the services it needs on the Costs page")
    else:
        services = Check(f"It needs {plural(len(f.services), 'outside service')}",
                         3 * _ramp(len(f.services), FEW_SERVICES, MANY_SERVICES), 3,
                         "drop an outside service that it could do without",
                         (_named(f.services, 6),) if f.services else ())
    return [docs, tests, services]


CHECKS = {LEVERAGE: _leverage, QUALITY: _quality, SPEED: _speed, MONETIZATION: _monetization,
          MAINTAINABILITY: _maintainability}


# ── The lines and the score ───────────────────────────────────────

@dataclass(frozen=True)
class Scored:
    """One line as it counts: Hunter's own value, else the one worked out."""
    line: Line
    checks: list[Check]
    left_out: str | None  # why it doesn't count for this build
    worked_out: int | None  # what APEX makes of it, also when Hunter's own value counts
    own: int | None = None
    own_reason: str = ""

    @property
    def value(self) -> int | None:
        return self.worked_out if self.own is None else self.own

    @property
    def by(self) -> str | None:
        return "hunter" if self.own is not None else None if self.worked_out is None else "apex"

    @property
    def counts(self) -> bool:
        return self.left_out is None or self.own is not None

    @property
    def reason(self) -> str:
        """What APEX makes of it, in one line."""
        if self.left_out and self.own is not None:
            return f"APEX would leave it out: {self.left_out}"
        if self.left_out:
            return f"Left out: {self.left_out}"
        return ". ".join(check.said for check in self.checks)

    @property
    def steady(self) -> str:
        """The reason as the local model gets it."""
        return self.left_out or ". ".join(check.steady or check.said for check in self.checks)

    @property
    def evidence(self) -> list[str]:
        return [said for check in self.checks for said in check.evidence if said]


@dataclass(frozen=True)
class Card:
    lines: list[Scored]
    result: str  # one of RESULTS
    score: int | None  # None with too little to go on
    # Where the score would land with the lowest and the highest values for what isn't known
    low: int
    high: int
    summary: str
    next_step: str

    def line(self, line_id: str) -> Scored:
        return next(one for one in self.lines if one.line.id == line_id)

    @property
    def strong(self) -> list[Scored]:
        return [one for one in self.lines if one.value is not None and one.value >= GOOD_FROM]

    @property
    def weak(self) -> list[Scored]:
        return [one for one in self.lines if one.value is not None and one.value <= WEAK_TO]


def _round(value: float) -> int:
    """To the nearest whole number, halves up (round() would take 6.5 to 6)."""
    return int(value + 0.5 + 1e-9)


def value_of(value) -> int | None:
    """A whole number from 1 to 10, or None. 7.0 is one; "7", True and 7.5 aren't."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value) if value in range(LOWEST, HIGHEST + 1) else None


def text_of(value, limit: int = MAX_REASON) -> str:
    """Text on one line that Postgres can keep, cut to the limit; "" for anything else."""
    if not isinstance(value, str):
        return ""
    text = "".join(c for c in value if c != "\x00" and not 0xD800 <= ord(c) <= 0xDFFF)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _worth(checks: list[Check]) -> int | None:
    known = [check for check in checks if check.got is not None]
    of = sum(check.of for check in known)
    # What is broken is no less broken while the rest isn't known
    if not known or (of <= HALF_A_LINE * sum(check.of for check in checks)
                     and not any(check.urgent for check in known)):
        return None
    return _round(LOWEST + (HIGHEST - LOWEST) * sum(check.got for check in known) / of)


def _names(lines: list[Scored]) -> str:
    names = [one.line.name.lower() for one in lines]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _lost(one: Scored, check: Check) -> float:
    """How much of the score the check's missing points take."""
    known = sum(c.of for c in one.checks if c.got is not None)
    return one.line.weight * (check.of - check.got) / known


def _next_step(lines: list[Scored], score: int | None) -> str:
    """One thing to do. What is broken now comes first, then, without a score, what would give one, else
    what costs the most points in the lines that didn't go well, else what isn't known, else the most
    of the points still missing. Nothing from a line whose value Hunter set: he looked at it already."""
    def said(fix: str) -> str:
        return fix[0].upper() + fix[1:] + "."
    for one in lines:
        for check in one.checks:
            if check.urgent:
                return said(check.fix)
    open_lines = [one for one in lines if one.left_out is None and one.own is None]
    unknown = [check for one in open_lines for check in one.checks if check.got is None]
    if score is None and unknown:
        no_value = [check for one in open_lines if one.value is None for check in one.checks
                    if check.got is None]
        return said(max(no_value or unknown, key=lambda check: check.of).fix)
    lost = [(_lost(one, check), one.value < GOOD_FROM, check) for one in open_lines if one.value is not None
            for check in one.checks if check.got is not None and check.got < check.of]
    lost.sort(key=lambda each: -each[0])  # stable: the plan's order within the same loss
    if low := [check for _, is_low, check in lost if is_low]:
        return said(low[0].fix)
    if unknown:
        return said(max(unknown, key=lambda check: check.of).fix)
    if lost:
        return said(lost[0][2].fix)
    return "Nothing holds it back that APEX can see. Keep going."


def _band(score: int) -> str:
    return WELL if score >= WELL_AT else MIXED if score >= MIXED_AT else WEAK


def _broken(lines: list[Scored]) -> bool:
    return any(check.urgent for one in lines for check in one.checks)


def _summary(lines: list[Scored], score: int | None, result: str, low: int, high: int) -> str:
    unknown = [one for one in lines if one.counts and one.value is None]
    if score is None:
        known = sum(one.value is not None for one in lines)
        return (f"Too little to go on for a score: {plural(known, 'line')} of "
                f"{sum(one.counts for one in lines)} {'has' if known == 1 else 'have'} a value. "
                f"Not known: {_names(unknown)}.")
    parts = [f"{score} of 100: {result}"]
    if result != _band(score):
        parts.append("Something is broken now, so it isn't called better than that")
    strong = sorted((one for one in lines if one.value is not None and one.value >= GOOD_FROM),
                    key=lambda one: -one.value)
    weak = sorted((one for one in lines if one.value is not None and one.value <= WEAK_TO),
                  key=lambda one: one.value)
    if strong:
        parts.append(f"Best: {_names(strong)}")
    if weak:
        parts.append(f"Held back by {_names(weak)}")
    if unknown:
        parts.append(f"Not known: {_names(unknown)}. Depending on that it lands between {low} and {high}")
    return ". ".join(parts) + "."


def judge(facts: Facts, own: dict | None = None) -> Card:
    """The scorecard. own: Hunter's values by line, as they are stored: {"value", "reason"}. What isn't
    usable there doesn't count."""
    lines = []
    for line in LINES:
        mine = (own or {}).get(line.id)
        mine = mine if isinstance(mine, dict) else {}
        left_out = (f"{'an' if facts.type[0] in 'aeiou' else 'a'} {facts.type} project isn't made "
                    "to earn" if line.id == MONETIZATION and facts.type in NOT_TO_EARN else None)
        checks = [] if left_out else CHECKS[line.id](facts)
        lines.append(Scored(line, checks, left_out, _worth(checks), value_of(mine.get("value")),
                            text_of(mine.get("reason"))))
    counted = [one for one in lines if one.counts]
    valued = [one for one in counted if one.value is not None]
    weight, whole = (sum(one.line.weight for one in some) for some in (valued, counted))
    points = sum(one.line.weight * one.value for one in valued)
    score = _round(10 * points / weight) if weight >= ENOUGH * whole else None
    low, high = (_round(10 * (points + (whole - weight) * end) / whole) for end in (LOWEST, HIGHEST))
    result = TOO_LITTLE if score is None else _band(score)
    if result == WELL and _broken(lines):
        result = MIXED
    return Card(lines, result, score, low, high, _summary(lines, score, result, low, high),
                _next_step(lines, score))


# ── The local model's words ───────────────────────────────────────

MAX_WORDS = 220
GOOD, BAD = "went_well", "holds_back"

SYSTEM = f"""You put a scorecard of a new software build into words for its owner.
You get the lines that went well and the lines that hold it back, each with its facts.
Answer with JSON only:
{{"{GOOD}": "one plain sentence, or null", "{BAD}": "one plain sentence, or null"}}
Rules:
- {GOOD}: only from the lines under "Went well", and name one of them. null when there are none.
- {BAD}: only from the lines under "Holds it back", and name one of them. null when there are none.
- Use a line's name exactly as it is written there. At most 30 words a sentence.
- Say only what the facts say, in their own words. Give a number only if it is written there. No advice, no
  praise, no guesses."""

# A number the facts don't have, written as a word
_COUNTED = re.compile(
    r"\b(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|\w+teen|twenty|thirty|forty|fifty"
    r"|sixty|seventy|eighty|ninety|hundreds?|thousands?|dozens?|half|third|quarter|once|twice|double\w*"
    r"|triple\w*|several|many|few|most|all)\b", re.IGNORECASE)
_WORD = r"[^\W_]+(?:['’][^\W_]+)*"
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
# What a sentence about what went well can't say, unless its facts say it
_TROUBLE = re.compile(
    r"\b(?:not?|\w+n['’]t|never|nothing|none|without|lacks?|lacking|missing|fail\w*|broken?|weak\w*|poor\w*"
    r"|low|slow\w*|bad\w*|incomplete|suffer\w*|down|behind|critical|but|although|however|except|despite)\b", re.IGNORECASE)
# And one about what holds it back
_PRAISE = re.compile(
    r"\b(?:pass(?:es|ed|ing)?|good|great|strong\w*|well|solid|excellent|fast|quick\w*|healthy|stable"
    r"|complete|covers?|covered|high(?!\s+problem)|but|although|however|except|despite)\b", re.IGNORECASE)

# What a sentence may say besides the words of its facts: what holds words together, and how it went. Any
# other word may be something made up
_PLAIN = frozenset("""
a an the and or so as at by for from in into of on to with within than that this these those which
it its it's is was were are be been being has have had having do does did done can could may might will would
because since due after before while when where there also only just still yet even both each more less much
very quite rather about around over under between during until then now here overall
build builds project line lines score scores scored value values result results part
go goes going went gone hold holds held holding back keep keeps kept keeping show shows showing mean means
meaning make makes making made help helps helped helping hurt hurts get gets got take takes took taken taking
time launch launched reach reached well fine good strong strongest solid best better fast quick quickly ok okay
weak weaker weakest weakness poor low slow slowly limited lack lacks lacking miss misses missing no not without
nothing none incomplete suffer suffers suffered but although however except despite
""".split())

# Where one statement ends and the next begins, and what turns one around
_CLAUSE = re.compile(r"[.;:,!]\s|\b(?:and|but|while|because|since|although|so|as)\b", re.IGNORECASE)
_NEGATED = re.compile(r"\b(?:no|not|\w+n['’]t|never|nothing|none|neither|without|lack\w*|missing)\b", re.IGNORECASE)


def _root(word: str) -> str:
    """Without the ending that changes with the sentence: earns, earned and earning are one word."""
    word = word.casefold().replace("’", "'").removesuffix("'s")
    return re.sub(r"(?<=\w{3})(?:ing|ed|es|(?<!s)s|e)$", "", word)


def _clauses(text: str) -> dict[bool, set[str]]:
    """The roots of its words, by whether the clause they are in says no."""
    found = {True: set(), False: set()}
    for clause in _CLAUSE.split(text + " "):
        found[bool(_NEGATED.search(clause))] |= {_root(word) for word in re.findall(_WORD, clause)}
    return found


def _lines_for_model(lines: list[Scored]) -> list[str]:
    """Only sentences written here: never a finding's title or anything else that others wrote."""
    return [f"{one.line.name}: {one.steady}." for one in lines]


def _worked_out(lines: list[Scored]) -> list[Scored]:
    """Without those Hunter set himself: the facts may say something else than his value does."""
    return [one for one in lines if one.own is None]


def prompt(card: Card) -> str | None:
    """What the model gets, or None when there is nothing for it to word."""
    strong, weak = _worked_out(card.strong), _worked_out(card.weak)
    if card.score is None or not (strong or weak):
        return None
    return "\n".join(["Went well:", *(_lines_for_model(strong) or ["(none)"]), "",
                      "Holds it back:", *(_lines_for_model(weak) or ["(none)"])])


def basis(card: Card) -> str | None:
    """Another one when the model would get something else to word."""
    text = prompt(card)
    return hashlib.sha256(f"{SYSTEM}\n{text}".encode()).hexdigest()[:32] if text else None


def _fits(sentence, about: list[Scored], others: list[Scored], banned: re.Pattern) -> str:
    """The sentence when it is about these lines and says nothing that their facts don't, else ""."""
    text = text_of(sentence, 2 * MAX_WORDS)  # longer than what is kept: a cut one must not pass
    if text and text[-1] not in ".!":
        text += "."
    if not text or len(text) > MAX_WORDS or re.search(r"https?:|www\.|[<>`{}\[\]]", text):
        return ""
    # Names are looked for as whole words
    said = {word.casefold() for word in re.findall(_WORD, text)}
    if not any(one.line.id in said for one in about) or any(one.line.id in said for one in others):
        return ""
    facts = " ".join(one.steady for one in about if one.line.id in said)
    if not set(_NUMBER.findall(text)) <= set(_NUMBER.findall(facts)):
        return ""
    known = {word.casefold() for word in re.findall(_WORD, facts)}
    if any(word[0].casefold() not in known for of in (banned, _COUNTED) for word in of.finditer(text)):
        return ""
    # Every other word is from the facts, and from one that says yes or no as its clause does: "no checks
    # pass" isn't said by "no problem is open" and "the checks pass"
    plain = {_root(word) for word in (*_PLAIN, *(one.line.id for one in about))}
    there = _clauses(facts)
    for says_no, roots in _clauses(text).items():
        if any(root not in there[says_no] for root in roots - plain if not root.isdigit()):
            return ""
    return text


def read_words(answer: str, card: Card) -> dict[str, str]:
    """The model's sentences that can stand, by GOOD and BAD. Each must be about lines that belong
    there, with no number, no judgment and no word of substance that their facts don't have. The checks go
    by words, so they stop what is made up, not everything that is misread: the page says that a model wrote
    it."""
    start, end = answer.find("{"), answer.rfind("}")
    try:
        data = json.loads(answer[start:end + 1]) if 0 <= start < end else None
    except (ValueError, RecursionError):
        data = None
    return fitting(data, card)


def fitting(words, card: Card) -> dict[str, str]:
    """Those of these sentences that fit the card as it is now."""
    if not isinstance(words, dict) or card.score is None:
        return {}
    strong, weak = _worked_out(card.strong), _worked_out(card.weak)
    kept = {}
    for name, about, banned in ((GOOD, strong, _TROUBLE), (BAD, weak, _PRAISE)):
        others = [one for one in card.lines if one not in about]
        if sentence := _fits(words.get(name), about, others, banned):
            kept[name] = sentence
    return kept


def complete(words: dict[str, str], card: Card) -> bool:
    """Whether there is a sentence for each side that has lines to word."""
    return ((GOOD in words or not _worked_out(card.strong))
            and (BAD in words or not _worked_out(card.weak)))
