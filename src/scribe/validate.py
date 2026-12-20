"""Checks a project's documents: what is missing, what is wrong, and how complete they are (0-100).

The rules are those of APEX_MARKDOWN_SCHEMA.md ("Validation Rules"). A problem names the section and
the field, never what is written there: it may be a secret.
"""
import math
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal

from src.scribe.schema import WEIGHTS, Field, is_missing, load

BUILD_READY, HANDOFF_READY, LIVE_READY = 85, 90, 95
HANDOFF_MAX_AGE = timedelta(days=7)

# Things shaped like a key, token, password or connection string
SECRETS = re.compile("|".join([
    r"\bsk[-_][A-Za-z0-9_-]{16,}", r"\b[rs]k_(?:live|test)_[A-Za-z0-9]{10,}",
    r"\bwhsec_[A-Za-z0-9]{16,}",
    r"\bgh[pousr]_[A-Za-z0-9]{20,}", r"\bgithub_pat_[A-Za-z0-9_]{20,}", r"\bglpat-[\w-]{16,}",
    r"\bnvapi-[\w-]{16,}", r"\bxai-[\w-]{16,}", r"\bxox[abposr]-[\w-]{10,}",
    r"\bAIza[\w-]{30,}", r"\bya29\.[\w-]{20,}",
    r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b", r"\bre_[A-Za-z0-9]{8,}_[A-Za-z0-9]{10,}",
    r"\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{8,}",                          # a JWT
    r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b",                                # a Telegram bot token
    r"-----BEGIN [A-Z ]*PRIVATE KEY",
    r"\b[a-z][a-z0-9+]{1,20}://[^\s:/@]{0,100}:[^\s:/@<>\[\]{}$*]{3,}@",  # user:password@ in a URL
    r"(?i:\bbearer\s+)(?=[\w.~+/-]*\d)[\w.~+/-]{20,}",
    # NAME_KEY=value or name: value, but not NAME_KEY=<your key>, $VARIABLE or similar
    r"(?i:(?:password|passwd|secret|token|api ?key|private ?key|[_-]key)\w*['\"]?\s*[:=]\s*)['\"]?"
    r"(?=[^\s'\"]*\d)[A-Za-z0-9_+/.~-]{12,}",
]))


@dataclass(frozen=True)
class Problem:
    severity: str           # critical: must not be written out. error: wrong. warning: needs a look
    section: str
    field: str | None
    message: str

    def __str__(self) -> str:
        where = ", ".join(part for part in (self.section, self.field) if part)
        return f"{where}: {self.message}"


@dataclass
class Report:
    score: int
    live: bool
    missing: dict[str, list[str]] = field(default_factory=dict)  # fields by section
    empty_sections: list[str] = field(default_factory=list)      # needed, and nothing is there
    problems: list[Problem] = field(default_factory=list)

    @property
    def has_secret(self) -> bool:
        return any(p.severity == "critical" and p.message == SECRET for p in self.problems)

    @property
    def accepted(self) -> bool:
        """Whether the documents will do. A live project's must be all but complete."""
        wrong = any(p.severity in ("critical", "error") for p in self.problems)
        return not wrong and not (self.live and (self.empty_sections or self.score < LIVE_READY))

    @property
    def handoff_blockers(self) -> list[str]:
        """The sections without which no handoff may be written. Not the handoff itself."""
        return [name for name in self.empty_sections if name != "handoff"]


SECRET = "holds something that looks like a key, token or password"


def as_day(value) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return datetime.fromisoformat(value).date()
    except (TypeError, ValueError):
        return None


def _wrong(spec: Field, value) -> str | None:
    """What is wrong with a value that is there, or None."""
    if spec.type == "string":
        if not isinstance(value, str):
            return "must be text"
        if spec.max_length and len(value) > spec.max_length:
            return f"is longer than {spec.max_length} characters"
        if spec.pattern and not re.fullmatch(spec.pattern, value):
            return "doesn't have the right form"
    elif spec.type == "enum" and value not in spec.values:
        return f"must be one of {', '.join(spec.values)}"
    elif spec.type == "number" and (isinstance(value, bool)
                                    or not isinstance(value, (int, float, Decimal))
                                    or not math.isfinite(value)):
        return "must be a number"
    elif spec.type == "bool" and not isinstance(value, bool):
        return "must be yes or no"
    elif spec.type == "date" and as_day(value) is None:
        return "must be a date such as 2026-12-31"
    elif spec.type == "url" and not (isinstance(value, str)
                                     and re.fullmatch(r"https?://[^\s/]+\S*", value)):
        return "must be a web address"
    elif spec.type == "dict" and not isinstance(value, dict):
        return "must be a list of names and values"
    elif spec.type == "list" and not isinstance(value, list):
        return "must be a list"
    return None


def _check_field(section: str, spec: Field, value, problems: list[Problem]) -> None:
    if wrong := _wrong(spec, value):
        problems.append(Problem("error", section, spec.name, wrong))
    elif spec.item == "row":
        for number, row in enumerate(value, 1):
            for column in spec.columns:
                cell = row.get(column.name) if isinstance(row, dict) else None
                if is_missing(cell):
                    wrong = "is missing" if column.required else None
                else:
                    wrong = _wrong(column, cell)
                if wrong:
                    problems.append(Problem("error", section, spec.name,
                                            f"row {number}, {column.title} {wrong}"))
    elif spec.type == "list":
        for number, entry in enumerate(value, 1):
            if wrong := _wrong(Field(spec.name, spec.item), entry):
                problems.append(Problem("error", section, spec.name, f"entry {number} {wrong}"))


def _texts(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, entry in value.items():
            yield f"{key}={entry}" if isinstance(entry, str) else str(key)
            yield from _texts(entry)
    elif isinstance(value, list):
        for entry in value:
            yield from _texts(entry)


def _rules(data: dict[str, dict], project_type: str, stage: str, today: date) -> list[Problem]:
    """The rules that look at more than one value."""
    problems = []
    if stage in ("active-development", "live"):
        last = as_day((data.get("handoff") or {}).get("last_session_date"))
        if last and today - last > HANDOFF_MAX_AGE:
            problems.append(Problem("warning", "handoff", "last_session_date",
                                    "the last handoff is more than 7 days old"))
    if project_type == "saas" and stage == "live":
        issues = (data.get("known-issues") or {}).get("issues") or []
        logged = any(isinstance(i, dict) and i.get("type") == "security"
                     and i.get("severity") == "critical" and i.get("fix_status") != "resolved"
                     for i in issues)
        if ((data.get("saas-extension") or {}).get("free_tier_enforcement") == "client-side"
                and not logged):
            problems.append(Problem("critical", "saas-extension", "free_tier_enforcement",
                                    "is client-side, without a critical security issue for it"))
    if project_type == "governed-system":
        extension = data.get("governed-system-extension") or {}
        if extension.get("current_stage") in ("stage-3-small-live", "stage-4-expansion") and any(
                not (isinstance(limit, dict) and limit.get("enforced_in_code") is True)
                for limit in extension.get("risk_limits") or [None]):
            problems.append(Problem("critical", "governed-system-extension", "risk_limits",
                                    "every limit must be enforced in code at this stage"))
    return problems


def validate(data: dict[str, dict], project_type: str, stage: str, today: date) -> Report:
    missing, empty, problems, present, total = {}, [], [], 0.0, 0.0
    for section in load().values():
        values = data.get(section.name) or {}
        wanted = section.wanted(project_type, stage)
        gone = [name for name in wanted if is_missing(values.get(name))]
        for spec in section.fields.values():
            if not is_missing(values.get(spec.name)):
                _check_field(section.name, spec, values[spec.name], problems)
                if any(SECRETS.search(text) for text in _texts(values[spec.name])):
                    problems.append(Problem("critical", section.name, spec.name, SECRET))
        weight = WEIGHTS.get(section.name, 1.0)
        total += weight * len(wanted)
        present += weight * (len(wanted) - len(gone))
        if gone:
            missing[section.name] = gone
        if wanted and all(is_missing(value) for value in values.values()):
            empty.append(section.name)
    problems += _rules(data, project_type, stage, today)
    # Rounded down: 100 means that nothing is missing
    return Report(score=int(100 * present / total) if total else 100, live=stage == "live",
                  missing=missing, empty_sections=empty, problems=problems)
