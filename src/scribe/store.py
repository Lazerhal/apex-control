"""A project's documents in the database: collects them as data, and stores changes to them.

What has a column or a table is kept there. The rest is in projects.metadata["docs"], by section and
field; so is an empty list for a table without rows, which says that there are none.
"""
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import Date, DateTime, Numeric, String, null, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import get_settings
from src.db.models import (
    CostItem, Decision, EnvVarRequirement, Experiment, Handoff, KnownIssue, Project,
    ProjectExtContentEngine, ProjectExtGovernedSystem, ProjectExtProductTool, ProjectExtSaas,
    Recommendation, Risk, Service, Task,
)
from src.scribe.schema import SCHEMA_VERSION, is_missing, load
from src.scribe.validate import as_day

DONE_TASKS_SHOWN = timedelta(days=30)
AUTO_TOOL = "APEX (automatic)"   # the tool of a handoff that APEX wrote (handoff.py)
# In projects.metadata: the numbers of deleted decisions. No other one gets them, as a handoff or a
# commit may still name them (decisions.py)
DECISIONS_DELETED = "decisions_deleted"

# Fields with a column of their own in projects, by section: {field: column}
PROJECT_COLUMNS = {
    "project-identity": {"apex_id": "apex_id", "name": "name", "type": "type", "stage": "stage",
                         "owner": "owner", "created_date": "created_at",
                         "last_updated": "updated_at"},
    "project-summary": {name: name for name in ("short_description", "goal", "status_note",
                                                "live_url", "internal_url")},
    "repo-access": {"github_repo": "github_repo", "visibility": "repo_visibility",
                    "primary_branch": "primary_branch", "local_path": "local_path"},
    "costs": {"monthly_total_estimate_usd": "monthly_cost_usd",
              "cost_efficiency_flag": "cost_efficiency_flag"},
    "metrics-kpis": {"revenue_monthly_usd": "monthly_revenue_usd"},
}
# Sections with a table that has one row for the project, and columns named like the fields
EXTENSIONS = {"product-tool-extension": ProjectExtProductTool,
              "content-engine-extension": ProjectExtContentEngine,
              "saas-extension": ProjectExtSaas,
              "governed-system-extension": ProjectExtGovernedSystem}
HANDOFF_COLUMNS = {"last_session_date": "session_date", "last_session_tool": "session_tool",
                   **{name: name for name in ("what_was_done", "what_remains", "what_is_blocked",
                                              "next_model_should", "context_pack_id")}}


@dataclass(frozen=True)
class Table:
    """A section that is a list of rows, each a row in a table of its own."""
    model: type
    field: str
    key: str                    # the column (as in the schema) that says which row it is
    prefix: str | None = None   # for keys APEX hands out: T in T-001
    names: dict[str, str] = field(default_factory=dict)  # columns called otherwise in the database

    def column(self, name: str) -> str:
        return self.names.get(name, name)


TABLES = {
    "environment-variables": Table(EnvVarRequirement, "variables", "name",
                                   names={"name": "var_name"}),
    "services-integrations": Table(Service, "services", "name"),
    "costs": Table(CostItem, "cost_items", "name"),
    "known-issues": Table(KnownIssue, "issues", "description"),
    "task-backlog": Table(Task, "tasks", "id", "T", {
        "id": "apex_task_id", "added_date": "created_at", "completed_date": "completed_at"}),
    "decision-log": Table(Decision, "decisions", "id", "D", {"id": "apex_decision_id"}),
    "risk-log": Table(Risk, "risks", "id", "R", {"id": "apex_risk_id"}),
    "experiments": Table(Experiment, "experiments", "id", "EXP", {"id": "apex_exp_id"}),
}
# A row added to a file may leave these out
TODAY_COLUMNS = {("task-backlog", "added_date"), ("decision-log", "date")}


def zone() -> ZoneInfo:
    return ZoneInfo(get_settings().apex_timezone)


def _shown(value):
    """A value from the database, with the day it was here instead of a moment."""
    return value.astimezone(zone()).date() if isinstance(value, datetime) else value


def to_column(column, value):
    """A value from a file as the column takes it."""
    if is_missing(value):
        return None
    if isinstance(column.type, DateTime):
        return datetime.combine(as_day(value), time(12), zone())
    if isinstance(column.type, Date):
        return as_day(value)
    if isinstance(column.type, Numeric) and column.type.asdecimal:
        return Decimal(str(value))
    return value


def too_big(column, value) -> bool:
    if isinstance(column.type, String) and column.type.length and isinstance(value, str):
        return len(value) > column.type.length
    if isinstance(column.type, Numeric) and column.type.precision and isinstance(value, (int, float)):
        places = column.type.scale or 0  # the database rounds first
        limit = 10 ** (column.type.precision - places)
        return abs(value) >= limit or abs(round(Decimal(str(value)), places)) >= limit
    return False


def column_of(section: str, name: str):
    """The column a field, or a column of a section's table, is kept in. None: in the metadata."""
    table = TABLES.get(section)
    if table and name != table.field and name in {c.name for c in load()[section].fields[
            table.field].columns}:
        return table.model.__table__.columns[table.column(name)]
    if name in PROJECT_COLUMNS.get(section, {}):
        return Project.__table__.columns[PROJECT_COLUMNS[section][name]]
    if section == "handoff":
        return Handoff.__table__.columns[HANDOFF_COLUMNS[name]]
    return EXTENSIONS[section].__table__.columns.get(name) if section in EXTENSIONS else None


class Store:
    """One project's documents. `data` is what is there; `rows` has the database's own rows, in the
    order of the rows in `data`."""

    def __init__(self, session: AsyncSession, project: Project):
        self.session, self.project = session, project
        self.data: dict[str, dict] = {}
        self.rows: dict[str, list] = {}
        self.extension = None
        self.handoff: Handoff | None = None

    async def load(self) -> "Store":
        self.data, self.rows = {}, {}
        kept = (self.project.metadata_ or {}).get("docs") or {}
        for name, section in load().items():
            if section.applies(self.project.type):
                self.data[name] = {f: kept[name][f] for f in section.fields if f in kept.get(name, {})}
        for name, columns in PROJECT_COLUMNS.items():
            self.data[name] |= {f: _shown(getattr(self.project, c)) for f, c in columns.items()}
        self.data["project-identity"]["apex_version"] = SCHEMA_VERSION
        for name, model in EXTENSIONS.items():
            if name in self.data:
                self.extension = await self.session.get(model, self.project.id)
                if self.extension:
                    self.data[name] |= {f: getattr(self.extension, f) for f in load()[name].fields
                                        if f in model.__table__.columns}
        for name, table in TABLES.items():
            if rows := await self._rows(name, table):
                columns = load()[name].fields[table.field].columns
                self.data[name][table.field] = [
                    {c.name: _shown(getattr(row, table.column(c.name))) for c in columns}
                    for row in rows]
            self.rows[name] = rows
        await self._load_handoff()
        await self._load_recommendations()
        return self

    async def _rows(self, name: str, table: Table) -> list:
        model = table.model
        rows = list(await self.session.scalars(
            select(model).where(model.project_id == self.project.id)
            .order_by(model.created_at, getattr(model, table.column(table.key)), model.id)))
        if table.prefix:
            for row in rows:
                if not getattr(row, table.column(table.key)):
                    setattr(row, table.column(table.key), self._next_id(table, rows))
        if model is Task:  # the old ones would only be in the way
            since = datetime.now(zone()) - DONE_TASKS_SHOWN
            rows = [t for t in rows if t.status != "cancelled"
                    and (t.status != "done" or t.completed_at and t.completed_at >= since)]
        elif model is CostItem:
            rows = [item for item in rows if item.active is not False]
        elif model is Service:
            rows = [service for service in rows if service.status in (None, "active")]
        return rows

    def _next_id(self, table: Table, rows: list) -> str:
        ids = [getattr(row, table.column(table.key)) or "" for row in rows]
        numbers = [int(i[len(table.prefix) + 1:]) for i in ids
                   if re.fullmatch(rf"{table.prefix}-\d+", i)]
        if table.model is Decision:
            numbers += (self.project.metadata_ or {}).get(DECISIONS_DELETED) or []
        return f"{table.prefix}-{max(numbers, default=0) + 1:03d}"

    async def _load_handoff(self) -> None:
        self.handoff = await self.session.scalar(
            select(Handoff).where(Handoff.project_id == self.project.id)
            .order_by(Handoff.created_at.desc(), Handoff.id).limit(1))
        if self.handoff:
            self.data["handoff"] = {f: getattr(self.handoff, c) for f, c in HANDOFF_COLUMNS.items()}

    async def _load_recommendations(self) -> None:
        rows = list(await self.session.scalars(
            select(Recommendation).where(Recommendation.project_id == self.project.id)
            .order_by(Recommendation.created_at, Recommendation.id)))
        shown = [(n, r) for n, r in enumerate(rows, 1) if r.status not in ("rejected", "done")]
        if shown:
            self.data["recommendations"] = {"recommendations": [
                {"id": f"REC-{n:03d}", "generated_date": _shown(r.generated_at),
                 **{c: getattr(r, c) for c in (
                     "type", "severity", "title", "rationale", "supporting_signals",
                     "estimated_effort", "expected_benefit", "suggested_action", "status")}}
                for n, r in shown]}

    # ── Storing ───────────────────────────────────────────────────

    async def set_field(self, section: str, name: str, value) -> None:
        column = column_of(section, name)
        if column is None:
            docs = dict((self.project.metadata_ or {}).get("docs") or {})
            values = {k: v for k, v in docs.get(section, {}).items() if k != name}
            docs[section] = values if is_missing(value) else {**values, name: value}
            # A new dict: SQLAlchemy doesn't see a change inside the old one
            self.project.metadata_ = {**(self.project.metadata_ or {}), "docs": docs}
        elif column.table is Project.__table__:
            setattr(self.project, column.name, to_column(column, value))
        else:
            if self.extension is None:
                model = EXTENSIONS[section]
                # Not the columns' defaults, which None would give: nobody has said those
                self.extension = model(project_id=self.project.id, **{
                    c.name: null() for c in model.__table__.columns if not c.primary_key})
                self.session.add(self.extension)
            setattr(self.extension, name, to_column(column, value))

    async def add_row(self, section: str, values: dict) -> None:
        table = TABLES[section]
        row = table.model(project_id=self.project.id)
        self._fill(section, row, {k: v for k, v in values.items() if not is_missing(v)})
        now = datetime.now(zone())
        # The database would give all rows of one sync the same time. A row dated today was made
        # now, so it comes after the ones made earlier today and not at noon
        if row.created_at is None or row.created_at.astimezone(zone()).date() == now.date():
            row.created_at = now
        if table.prefix and not values.get(table.key):
            # Of all rows, not only the ones the files show
            ids = await self.session.scalars(select(table.model).where(
                table.model.project_id == self.project.id))
            setattr(row, table.column(table.key), self._next_id(table, list(ids)))
        self.session.add(row)
        await self.session.flush()  # so that the next row gets the next number

    async def has_id(self, section: str, row_id: str) -> bool:
        """Whether a row has this ID, or a decision that was deleted had it."""
        table = TABLES[section]
        deleted = (self.project.metadata_ or {}).get(DECISIONS_DELETED) or []
        if table.model is Decision and row_id.removeprefix("D-").lstrip("0") in map(str, deleted):
            return True
        column = getattr(table.model, table.column(table.key))
        return await self.session.scalar(select(table.model.id).where(
            table.model.project_id == self.project.id, column == row_id).limit(1)) is not None

    def change_row(self, section: str, index: int, values: dict) -> None:
        self._fill(section, self.rows[section][index], values)

    def _fill(self, section: str, row, values: dict) -> None:
        table = TABLES[section]
        for name, value in values.items():
            attribute = table.column(name)
            setattr(row, attribute, to_column(table.model.__table__.columns[attribute], value))
        if table.model is Task and "completed_date" in values:
            if row.completed_at:
                row.status = "done"
            elif row.status == "done":
                row.status = "open"
        if table.model is KnownIssue and "fix_status" in values:
            row.resolved_at = datetime.now(zone()) if row.fix_status == "resolved" else None

    def set_handoff(self, values: dict, today: date) -> None:
        """Only a handoff of today, by the same tool, is corrected. Else it is a new one, so that an
        earlier one isn't lost when a session forgets to change the date."""
        last, day = self.handoff, as_day(values.get("last_session_date")) or today
        if last and day == last.session_date:
            day = today
        values = {**values, "last_session_date": day}
        if values.get("last_session_tool") == AUTO_TOOL:
            values["last_session_tool"] = "Not given"  # someone changed APEX's: it is theirs now
        if (last is None or last.session_date != day
                or (last.session_tool or None) != (values.get("last_session_tool") or None)):
            last = Handoff(project_id=self.project.id)
            self.session.add(last)
        for name, attribute in HANDOFF_COLUMNS.items():
            setattr(last, attribute, values.get(name) or None)
        self.handoff = last


async def live_projects(session: AsyncSession, stages: tuple[str, ...] = ()) -> list:
    """The projects that are not deleted, in one of these stages if any are given."""
    query = select(Project.id).where(Project.deleted_at.is_(None)).order_by(Project.created_at)
    return list(await session.scalars(query.where(Project.stage.in_(stages)) if stages else query))
