"""The rules behind an idea's score (original plan §21, "Idea Intake and Scoring Framework").

Ten factors, each valued from 1 to 10 where higher is always better: a 9 for complexity is a simple
idea, a 9 for maintenance one that needs little upkeep. The score is their weighted average times 10,
so 10 to 100. The ten factors, the four recommendations and what the score comes with (breakdown,
explanation, what isn't known, next step) are the plan's; it gives no weights, so WEIGHTS and the
limits below are a first choice, all of them here.

Values come from two places: the local model may suggest one, and Hunter may set his own, which always
wins. A suggestion only counts when it is a whole number from 1 to 10 with a reason and quotes words
that really are in what the model was given. A factor without a value isn't known, never a middling 5,
and too many of those give no score, only what is missing.

Plain rules, no model and no database here: src/idea_score.py asks the one and writes the other.
"""
import json
import re
from dataclasses import dataclass
from datetime import datetime

# Goes up when the factors, weights or limits change: stored scores are then worked out again from the
# values they have, without asking the model
RULES = 1

LOWEST, HIGHEST = 1, 10
MAX_REASON = 300
MAX_QUOTE = 200
# A longer one isn't a few words any more
MAX_RAW_QUOTE = 1_000

# The words a suggestion may rest on: the idea's own, or also APEX's list of projects and reusable parts
IDEA, ANYTHING = "idea", "anything"


@dataclass(frozen=True)
class Factor:
    id: str
    name: str
    weight: int
    best: str  # what a 10 means
    worst: str  # what a 1 means
    ask: str  # what to find out when it isn't known
    rests_on: str = IDEA


FACTORS = (
    Factor("time_to_mvp", "Time to MVP", 10,
           "a usable first version within days", "a year or more before anyone can use it",
           "What is the smallest version somebody could use, and how long would that take?"),
    Factor("complexity", "Complexity", 10,
           "simple, with parts that are well understood", "many hard or unknown parts, or hardware",
           "Which parts are hard or new: hardware, live data, payments, other companies' services?"),
    Factor("personal_fit", "Personal fit", 10,
           "Hunter knows the subject and wants to work on it", "nothing to do with him",
           "Do you know this subject, and would you use it yourself?"),
    Factor("code_reuse", "Code reuse potential", 5,
           "mostly built from what other projects already have", "nothing existing helps",
           "Which of your projects already has a part of this?", ANYTHING),
    Factor("cost_to_validate", "Cost to validate", 10,
           "a free test within days shows whether it works", "only a costly build would show it",
           "What is the cheapest way to find out whether anyone wants it?"),
    Factor("monetization", "Monetization likelihood", 15,
           "people clearly pay for this today", "no way to earn from it",
           "Who would pay for it, and for what?"),
    Factor("distribution", "Distribution potential", 15,
           "a known, cheap way to reach many of the right people", "no idea how anyone would find it",
           "How would the first hundred people hear of it?"),
    Factor("maintenance", "Maintenance burden", 10,
           "runs by itself for months", "daily work, moderation or support",
           "What would need doing every week once it is live?"),
    Factor("strategic_fit", "Strategic fit", 10,
           "makes the other projects stronger", "stands apart from all of them",
           "Which of your projects would it help, or be helped by?", ANYTHING),
    Factor("life_improvement", "Personal life improvement", 5,
           "makes Hunter's own days clearly better", "costs him time and gives nothing back",
           "What would it change in your own days?"),
)
BY_ID = {factor.id: factor for factor in FACTORS}
WEIGHTS = {factor.id: factor.weight for factor in FACTORS}
ALL = sum(WEIGHTS.values())  # 100

BUILD, RESEARCH, BACKLOG, REJECT = "build now", "research more", "backlog", "reject"
RECOMMENDATIONS = (BUILD, RESEARCH, BACKLOG, REJECT)
# From these scores: build it now; worth a test, or the backlog when a test isn't cheap; the backlog
BUILD_AT, TEST_AT, KEEP_AT = 62, 50, 40
# What cost to validate must be worth for a middling idea to be tested rather than kept for later
CHEAP_TEST = 5

# The part of the weight that must be known before there is a score
ENOUGH = 70
# Different words an idea needs before the model is asked: a title alone gives it nothing to go by
MIN_WORDS = 15

SCORED, TOO_LITTLE = "scored", "too-little"

NOT_SAID = "The idea doesn't say"
NOT_READ = "Not looked at yet"


# ── What the model answered ───────────────────────────────────────

class BadAnswer(ValueError):
    """The model's answer can't be used at all: it is asked again later."""


def _plain(text: str) -> str:
    """Only its letters and digits, in lower case, with single spaces, so a quote is found whatever
    its quotation marks, dashes and line breaks."""
    return " ".join(re.findall(r"[^\W_]+", text.casefold()))


def words(text: str) -> set[str]:
    return set(_plain(text).split())


def quoted(quote: str, *texts: str) -> bool:
    """Whether these words are in one of the texts, as whole words and in this order. A quote may
    leave something out with an ellipsis, but each part has two words at least: a single one is in
    nearly any text."""
    if len(quote) > MAX_RAW_QUOTE:
        return False
    parts = [part for part in map(_plain, re.split(r"\.{3,}|…", quote)) if part]
    if not parts or any(" " not in part for part in parts):
        return False

    def holds(text: str) -> bool:
        at = 0
        for part in parts:
            if (found := text.find(f" {part} ", at)) < 0:
                return False
            at = found + len(part) + 1  # on the space after it, which the next part may start with
        return True
    return any(holds(f" {_plain(text)} ") for text in texts)


def _line(value, limit: int) -> str:
    """Text on one line that Postgres can keep, cut to the limit; "" for anything else."""
    if not isinstance(value, str):
        return ""
    text = "".join(c for c in value if c != "\x00" and not 0xD800 <= ord(c) <= 0xDFFF)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def value_of(value) -> int | None:
    """A whole number from 1 to 10, or None. 7.0 is one; "7", True and 7.5 aren't."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value) if value in range(LOWEST, HIGHEST + 1) else None


def _says_nothing(given) -> bool:
    """The model said that the idea doesn't tell: not the same as an answer of another shape."""
    return given is None or (isinstance(given, dict) and "value" in given and given["value"] is None)


def nothing_said() -> dict[str, dict]:
    """The suggestions for an idea too thin to ask the model about."""
    return {factor.id: {"value": None, "reason": NOT_SAID, "quote": None} for factor in FACTORS}


def _suggestion(factor: Factor, given, idea: str, around: str) -> dict:
    """What counts of the model's word on one factor: {value, reason, quote}. value None: not known,
    and reason says why."""
    def unknown(why: str) -> dict:
        return {"value": None, "reason": why, "quote": None}
    if _says_nothing(given):
        return unknown(NOT_SAID)
    if not isinstance(given, dict) or "value" not in given:
        return unknown("The model's answer about it couldn't be read")
    value = value_of(given["value"])
    if value is None:
        return unknown(f"The model's value wasn't a whole number from {LOWEST} to {HIGHEST}")
    reason, quote = _line(given.get("reason"), MAX_REASON), _line(given.get("quote"), MAX_QUOTE)
    if not reason:
        return unknown("The model gave no reason for its value")
    texts = (idea, around) if factor.rests_on == ANYTHING else (idea,)
    # Checked whole, not as cut for storing
    if not isinstance(given.get("quote"), str) or not quoted(given["quote"], *texts):
        return unknown("The model's value didn't rest on words that are in the idea"
                       if factor.rests_on == IDEA else
                       "The model's value didn't rest on words that are in the idea or in APEX's projects")
    return {"value": value, "reason": reason, "quote": quote}


def read_answer(answer: str, idea: str, around: str = "") -> dict[str, dict]:
    """Each factor's suggestion from the model's JSON answer, checked against what it was given:
    idea, the idea's own words, and around, APEX's list of projects and reusable parts.

    BadAnswer when it isn't the JSON that was asked for, or when it gave values and none of them
    stands: that says something about the answer, not about the idea."""
    start, end = answer.find("{"), answer.rfind("}")
    try:
        data = json.loads(answer[start:end + 1]) if 0 <= start < end else None
    except (ValueError, RecursionError):
        data = None
    if isinstance(data, dict) and isinstance(data.get("factors"), dict):
        data = data["factors"]
    if not isinstance(data, dict):
        raise BadAnswer("the answer wasn't the JSON that was asked for")
    if absent := [factor.id for factor in FACTORS if factor.id not in data]:
        raise BadAnswer(f"the answer left out {len(absent)} of the {len(FACTORS)} factors")
    found = {factor.id: _suggestion(factor, data[factor.id], idea, around) for factor in FACTORS}
    if all(one["value"] is None for one in found.values()) and not all(
            _says_nothing(data[key]) for key in found):
        raise BadAnswer("none of the answer's values rested on what the idea says")
    return found


# ── The score ─────────────────────────────────────────────────────

@dataclass(frozen=True)
class Valued:
    """One factor as it counts: Hunter's own value, else the model's suggestion."""
    factor: Factor
    value: int | None
    by: str | None  # hunter, model, or None when it isn't known
    reason: str
    quote: str | None = None
    # What the model suggested, when Hunter's own value counts instead
    suggested: int | None = None
    suggested_reason: str | None = None

    @property
    def points(self) -> float:
        return self.factor.weight * (self.value or 0) / HIGHEST


@dataclass(frozen=True)
class Judged:
    factors: list[Valued]
    total: int | None  # None with too little to go on
    recommendation: str | None
    # Where the score would land with the lowest and the highest values for what isn't known
    low: int
    high: int
    explanation: str

    @property
    def state(self) -> str:
        return TOO_LITTLE if self.total is None else SCORED

    @property
    def unknown(self) -> list[Valued]:
        """What isn't known, the heaviest first."""
        return sorted((v for v in self.factors if v.value is None), key=lambda v: -v.factor.weight)

    def value(self, factor_id: str) -> int | None:
        return next(v.value for v in self.factors if v.factor.id == factor_id)


def valued(suggested: dict, own: dict) -> list[Valued]:
    """Every factor with the value that counts. Both as stored in score_breakdown, which a person may
    have edited: what isn't usable there counts as not known."""
    result = []
    for factor in FACTORS:
        model, mine = ({} if not isinstance(where.get(factor.id), dict) else where[factor.id]
                       for where in (suggested, own))
        guess, guess_reason = value_of(model.get("value")), _line(model.get("reason"), MAX_REASON)
        if (value := value_of(mine.get("value"))) is not None:
            result.append(Valued(factor, value, "hunter", _line(mine.get("reason"), MAX_REASON),
                                 suggested=guess, suggested_reason=guess_reason or None))
        elif guess is not None:
            result.append(Valued(factor, guess, "model", guess_reason,
                                 _line(model.get("quote"), MAX_QUOTE) or None))
        else:
            result.append(Valued(factor, None, None, guess_reason or NOT_READ))
    return result


def _rounded(numerator: int, denominator: int) -> int:
    """To the nearest whole number, halves up (round() would take 62.5 to 62)."""
    return (2 * numerator + denominator) // (2 * denominator)


def _band(score: int) -> int:
    """0 reject, 1 backlog, 2 in the middle, 3 build."""
    return sum(score >= limit for limit in (KEEP_AT, TEST_AT, BUILD_AT))


def _at(score: int, test_value: int | None) -> str:
    """What to do with an idea of exactly this score."""
    if _band(score) == 2:
        return RESEARCH if test_value is None or test_value >= CHEAP_TEST else BACKLOG
    return (REJECT, BACKLOG, None, BUILD)[_band(score)]


def recommend(low: int, high: int, test_value: int | None) -> str:
    """What to do with an idea whose score lies between low and high. When what isn't known could
    change the answer, finding that out comes first."""
    answer = _at(low, test_value)
    return answer if answer == _at(high, test_value) else RESEARCH


def _said(v: Valued) -> str:
    reason = v.reason.rstrip(".")
    return f"{v.factor.name} {v.value}" + (f" ({reason})" if reason else "")


def _names(values: list[Valued]) -> str:
    names = [v.factor.name.lower() for v in values]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _explain(factors: list[Valued], total: int | None, recommendation: str | None, low: int,
             high: int) -> str:
    unknown = [v for v in factors if v.value is None]
    if total is None:
        known = ALL - sum(v.factor.weight for v in unknown)
        return (f"Too little to go on for a score: only {known} of the {ALL} points of weight are "
                f"known, and it takes {ENOUGH}. Not known: {_names(unknown)}.")
    middle = (LOWEST + HIGHEST) / 2
    pulls = sorted(((v.factor.weight * (v.value - middle), v) for v in factors if v.value is not None),
                   key=lambda pull: pull[0])
    against = [v for pull, v in pulls[:2] if pull < 0]
    for_it = [v for pull, v in reversed(pulls[-3:]) if pull > 0]
    parts = [f"{total} of 100: {recommendation}"]
    if for_it:
        parts.append("Most for it: " + "; ".join(map(_said, for_it)))
    if against:
        parts.append("Most against it: " + "; ".join(map(_said, against)))
    if unknown:
        parts.append(f"Not known: {_names(unknown)}. Depending on that it lands between {low} and "
                     f"{high}")
    return ". ".join(parts) + "."


def judge(suggested: dict, own: dict) -> Judged:
    factors = valued(suggested, own)
    known = [v for v in factors if v.value is not None]
    weight = sum(v.factor.weight for v in known)
    points = sum(v.factor.weight * v.value for v in known)
    low, high = (_rounded(points + (ALL - weight) * value, ALL // 10) for value in (LOWEST, HIGHEST))
    total = _rounded(10 * points, weight) if weight >= ENOUGH else None
    test_value = next(v.value for v in factors if v.factor.id == "cost_to_validate")
    recommendation = None if total is None else recommend(low, high, test_value)
    return Judged(factors, total, recommendation, low, high,
                  _explain(factors, total, recommendation, low, high))


def next_step(judged: Judged, ref: str, has_spec: bool) -> str:
    """What to do with the idea now, one sentence. Not stored: it changes with the idea."""
    if judged.recommendation == BUILD:
        return (f"Its spec is ready: /build {ref} shows it." if has_spec
                else f"/build {ref} in Telegram drafts a build spec; you approve it first.")
    test = next(v for v in judged.factors if v.factor.id == "cost_to_validate")
    if judged.total is None or _at(judged.low, test.value) != _at(judged.high, test.value):
        return f"Find out first: {judged.unknown[0].factor.ask}"
    # From here on no value for what isn't known would change the answer, but whether a test is cheap
    if judged.recommendation == RESEARCH:
        return (f"Find out first: {test.factor.ask}" if test.value is None
                else "Test it before building it, in the cheapest way there is.")
    if judged.recommendation == BACKLOG and _band(judged.total) == 2:
        return f"Keep it for later: it would need a test first, and that isn't cheap (cost to validate {test.value})."
    if judged.recommendation == BACKLOG:
        # Where the most points are missing
        weakest = max((v for v in judged.factors if v.value is not None),
                      key=lambda v: v.factor.weight - v.points)
        return f"Keep it for later. {weakest.factor.name} holds it back most."
    return "Let it go, unless you see a factor differently: then set your own value."


def own_value(value: int, reason: str, at: datetime) -> dict:
    """Hunter's own value, as it is stored."""
    return {"value": value, "reason": _line(reason, MAX_REASON), "at": at.isoformat()}
