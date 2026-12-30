"""The sections and fields every project's documents have, read from APEX_MARKDOWN_SCHEMA.md.

That file is the rule, and a copy of schemas/APEX_MARKDOWN_SCHEMA.md in apex-project-templates.
What it leaves open is decided here.
"""
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import yaml

SCHEMA_FILE = Path(__file__).with_name("APEX_MARKDOWN_SCHEMA.md")
SCHEMA_VERSION = "1.0"

# How far along a stage is. A paused or retired project was being worked on, and keeps the documents
# for that, but nothing runs that would need the ones for "live". A parked one may have been set
# aside at any point, so it is asked for no more than one in planning
STAGE_RANK = {"idea": 0, "planning": 1, "active-development": 2, "live": 3, "paused": 2,
              "parked": 1, "retired": 2}

# APEX writes these itself, so nobody can leave them out
MANAGED = {"recommendations", "doc-sync-status"}

# In APEX's database, but not in the schema's list
EXTRA_VALUES = {("task-backlog", "type"): ("security",), ("project-identity", "stage"): ("parked",)}

PATTERNS = {"apex_id": r"APEX-[A-Z]+-\d{6}-[0-9A-Z]{3,4}"}

# The file each section is in, in the schema's order. Section 10 has none there
FILES = {
    "docs/project-overview.md": ("project-identity", "project-summary"),
    "docs/repo-access.md": ("repo-access",),
    "docs/tech-stack.md": ("tech-stack", "local-run", "deploy-method"),
    "docs/environment-variables.md": ("environment-variables",),
    "docs/integrations.md": ("services-integrations",),
    "docs/costs.md": ("costs",),
    "docs/metrics.md": ("metrics-kpis",),
    "docs/what-works.md": ("what-works",),
    "docs/known-issues.md": ("known-issues",),
    "docs/tasks.md": ("task-backlog",),
    "docs/decisions.md": ("decision-log",),
    "docs/risks.md": ("risk-log",),
    "docs/recommendations.md": ("recommendations",),
    "docs/handoff.md": ("handoff",),
    "docs/experiments.md": ("experiments",),
    "docs/product-tool-extension.md": ("product-tool-extension",),
    "docs/content-engine-extension.md": ("content-engine-extension",),
    "docs/saas-extension.md": ("saas-extension",),
    "docs/governed-system-extension.md": ("governed-system-extension",),
}
WEIGHTS = {"handoff": 2.0, "known-issues": 1.5, "task-backlog": 1.5, "environment-variables": 2.0}

_UPPER = {"Url": "URL", "url": "URL", "usd": "USD", "Id": "ID", "id": "ID", "Seo": "SEO",
          "kpis": "KPIs"}


def title_of(name: str) -> str:
    """live_url -> Live URL. The name is found again by looking the title up."""
    words = re.split(r"[-_]", name)
    words[0] = words[0].capitalize()
    return " ".join(_UPPER.get(word, word) for word in words)


@dataclass(frozen=True)
class Field:
    name: str
    type: str                      # string, enum, date, url, number, bool, dict, list
    required: bool = True
    values: tuple[str, ...] = ()   # for an enum
    max_length: int | None = None
    pattern: str | None = None
    live_only: bool = False        # required from "live" on
    item: str | None = None        # for a list: the type of its entries, or "row"
    columns: tuple["Field", ...] = ()  # for a list of rows

    @property
    def title(self) -> str:
        return title_of(self.name)


@dataclass(frozen=True)
class Section:
    name: str
    required: bool
    from_stage: str
    applies_to: tuple[str, ...]    # project types; empty: all
    fields: dict[str, Field] = field(hash=False)

    @property
    def title(self) -> str:
        return title_of(self.name)

    @property
    def managed(self) -> bool:
        return self.name in MANAGED

    def applies(self, project_type: str) -> bool:
        return not self.applies_to or project_type in self.applies_to

    def needed(self, project_type: str, stage: str) -> bool:
        """Whether such a project must have this section, written by a person or a session."""
        return (self.required and not self.managed and self.applies(project_type)
                and rank(stage) >= STAGE_RANK[self.from_stage])

    def wanted(self, project_type: str, stage: str) -> list[str]:
        """The fields such a project must have filled in."""
        if not self.needed(project_type, stage):
            return []
        return [f.name for f in self.fields.values()
                if f.required or f.live_only and rank(stage) >= STAGE_RANK["live"]]


def is_missing(value) -> bool:
    """An empty list is not: it says that there are none."""
    return value is None or isinstance(value, str) and not value.strip()


def rank(stage: str) -> int:
    return STAGE_RANK.get(stage, 0)


def _field(section: str, name: str, spec: dict) -> Field:
    kind, item, columns = spec["type"], None, ()
    if found := re.fullmatch(r"list\[(.+)\]", kind):
        kind = "list"
        item = "row" if "schema" in spec else found[1]
        # A row may leave out what has a default
        columns = tuple(_field(section, n, {"required": "default" not in s, **s})
                        for n, s in spec.get("schema", {}).items())
    values = tuple(spec.get("values", ()))
    if kind == "enum":
        values += EXTRA_VALUES.get((section, name), ())
    pattern = PATTERNS.get(name)
    if numbered := re.fullmatch(r"([A-Z]+-)\{NNN\}", spec.get("format", "")):
        pattern = numbered[1] + r"\d{3,}"
    return Field(name=name, type="date" if kind == "datetime" else kind,
                 required=spec.get("required", True) is True and "required_if" not in spec,
                 values=values, max_length=spec.get("max_length"), pattern=pattern,
                 live_only="required_if" in spec, item=item, columns=columns)


@lru_cache
def load() -> dict[str, Section]:
    """Every section by name, in the order of the schema."""
    sections = {}
    for block in re.findall(r"```yaml\n(.*?)```", SCHEMA_FILE.read_text(encoding="utf-8"), re.DOTALL):
        # list[x] inside {...} needs quotes to be YAML, and the schema has none
        spec = yaml.safe_load(re.sub(r"type: (list\[[\w-]+\])", r"type: '\1'", block))
        if "section" not in spec:
            continue
        name, types = spec["section"], spec.get("applies_to", "all")
        sections[name] = Section(
            name=name, required=spec["required"],
            from_stage=spec.get("required_from_stage", "idea"),
            applies_to=() if types == "all" else tuple(types),
            fields={n: _field(name, n, s) for n, s in spec["fields"].items()})
    return sections
