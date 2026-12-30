"""The data fixes from the Stage 4 dashboard check of Dec 29, 2026, in one go:

    .venv/bin/python -m src.ledger fixes           # lists what it would change, saves nothing
    .venv/bin/python -m src.ledger fixes --apply   # makes those changes

The check found the four projects' figures out of step: APEX's status note was from Stage 1,
GGD and DCL had three different monthly costs each, Ledger still had Plausible and PostHog as
planned, VoltForge listed Etsy as live, and the finished Sentry and PostHog tasks were open. The
costs are Hunter's own (Dec 29): APEX pays for Claude Pro and the lazerhal.dev domain ($13.18 a
year), GGD for Railway ($5 a month, its own) and its domain ($11.48 a year), DCL for its domain
($11.48 a year) and the Anthropic API, which Ledger now reads from Anthropic's cost report
(src/service_ingest/anthropic_cost.py) instead of a guessed $5.

Each change is made only over the value the check found (or the value it sets, which is then
skipped as done), so running it again changes nothing, and it never undoes an edit made since:
a value that is neither is listed as a problem and left alone. The Anthropic API vendor's amount
stays unknown until Anthropic's cost report has stored complete days for every target named for
DCL (its spend comes from there); run the command again after that and it sets the amount to 0.
An applying run locks every row before it compares it, and takes Ledger's lock (src/ledger/lock.py),
so an edit saved while it runs is seen and never written over, and two runs take turns. Only APEX's
own database changes; nothing outside APEX is called. After --apply,
`python -m src.ledger totals` (or the hourly job) writes Ledger's monthly figures into each
project's docs.
"""
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from src.db.models import Event, LedgerDependency, LedgerVendor, Project, Service, Task
from src.db.session import AsyncSessionLocal
from src.ledger import spend
from src.ledger.lock import ledger_lock
from src.scribe.store import Store

TODAY = "Dec 29, 2026"
# The event each run with --apply leaves, with the fixes it found done or made
APPLIED = "ledger.dashboard_fixes.applied"

APEX_STATUS = (
    "Stages 1 and 2 of the master plan are complete (Stage 2 on Dec 24). Stage 3 still has the "
    "UPS items (the UPS arrives early January), machine modes, fan and RGB control, sensor "
    "readings with the power event log, and remote power reset. Stage 4 (every project onboarded "
    "and watched) is under way: GGD and DCL onboarding, Listmonk, PostHog and the Plausible and "
    "Sentry findings are done; the dashboard check of all four projects and the Google app "
    "(Jan 5) are left.")
# The note the check found, word for word: any other note was written since and is left alone
APEX_STATUS_WAS = (
    "Stage 1 (Memory and routing, Dec 19 to Jan 4) is nearly done: APScheduler, LiteLLM with "
    "Langfuse, Ollama GPU tuning, Hermes through Austin, Superpowers and the Scribe docs engine "
    "are deployed. Open: the first real automatic handoff, and Austin's remaining commands in "
    "Stage 2.")

# The Anthropic API's amount: None (unknown) until the cost report has been read for this
# project, then 0, since its spend comes from the report into the model spend
ANTHROPIC = "Anthropic API"
ANTHROPIC_PROJECT = "DCL"
ANTHROPIC_AMOUNT = "anthropic-amount"  # the record's key for setting its amount to 0


@dataclass(frozen=True)
class NewVendor:
    name: str
    category: str
    billing: str
    amount_usd: str | None
    notes: str
    project: str
    purpose: str
    criticality: str


NEW_VENDORS = (
    NewVendor("geargamedaily.com domain", "domain", "fixed-annual", "11.48",
              f"Hunter, {TODAY}: $11.48 a year.", "GGD", "The site's address", "critical"),
    NewVendor("diycutlist.com domain", "domain", "fixed-annual", "11.48",
              f"Hunter, {TODAY}: $11.48 a year.", "DCL", "The site's address", "critical"),
    NewVendor(ANTHROPIC, "ai", "per-use", "0",
              "DCL's backend calls it with its own key. What that costs comes from Anthropic's "
              "cost report into DCL's model spend (ANTHROPIC_COST_TARGETS), so the amount is 0 "
              "once the report has been read.", ANTHROPIC_PROJECT,
              "AI features of DCL's backend", "important"),
)

# Vendors the check found planned that are live now, with the projects using them
NOW_LIVE = {"Plausible": ("GGD", "DCL"), "PostHog": ("DCL",)}

# The lazerhal.dev domain: (billing, amount) it is set to, and the amounts the check found
DOMAIN = "lazerhal.dev domain"
DOMAIN_AMOUNT = Decimal("13.18")
DOMAIN_WAS = (Decimal("30"), None)

# Finished tasks still open, by project key and title
DONE_TASKS = (("GGD", "Add Sentry error tracking"),
              ("DCL", "Add Sentry error tracking — backend and frontend"),
              ("DCL", "Add PostHog product analytics"))
OPEN_STATUSES = (None, "open", "in-progress")


@dataclass(frozen=True)
class Item:
    name: str
    type: str
    amount: float
    notes: str
    was: tuple | None = None  # (type, amount) the check found; None: it had no such item


# Cost items each project's docs should have
COST_ITEMS = {
    "GGD": (Item("Railway", "fixed-monthly", 5, f"Hobby plan, GGD has it to itself (Hunter, {TODAY})"),
            Item("geargamedaily.com domain", "fixed-annual", 11.48, f"Hunter, {TODAY}")),
    "DCL": (Item(ANTHROPIC, "per-use", 0, "Read from Anthropic's cost report into Ledger's "
                 "model spend; the old $5 was a guess", was=("per-use", 5)),
            Item("diycutlist.com domain", "fixed-annual", 11.48, f"Hunter, {TODAY}")),
}
# Services whose monthly cost the docs have wrong: (key, name, the check's figure, the right one)
SERVICE_COSTS = (("GGD", "Railway", 0, 5),)
# Services listed as active that aren't yet: (key, name)
NOT_YET = (("VLF", "Etsy"),)


@dataclass
class Result:
    changes: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)  # already done
    problems: list[str] = field(default_factory=list)  # not as the check found it: left alone
    notes: list[str] = field(default_factory=list)  # what is still to do after this run
    # Each fix this run found done or made, by a key such as vendor:NAME or task:KEY:TITLE.
    # An applying run records them, and later runs leave alone any of them changed back since
    done: list[str] = field(default_factory=list)
    before: set = field(default_factory=set)  # the keys earlier applying runs recorded
    # An applying run: every row is locked before its value is compared, until the commit
    locks: bool = False

    def locked(self, query, **options):
        """The query, locking its rows when this run applies its changes."""
        return query.with_for_update(**options) if self.locks else query

    def again(self, key: str, label: str) -> bool:
        """True, and a problem listed, when an earlier run made or found this fix and it has
        been changed back since: that is someone's edit, so it is left alone."""
        if key in self.before:
            self.problems.append(f"{label}: done by an earlier run and changed back since: "
                                 "left as it is")
            return True
        return False


def _same(a, b) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return Decimal(str(a)) == Decimal(str(b))


def _usd(value) -> str:
    return "unknown" if value is None else f"${value}"


async def _vendor(db, name: str, result: Result):
    """Its uses need no lock of their own: whoever changes one holds Ledger's lock."""
    return await db.scalar(result.locked(
        select(LedgerVendor).options(selectinload(LedgerVendor.dependencies))
        .where(func.lower(LedgerVendor.name) == name.lower())))


async def _anthropic_read(db, project, now: datetime) -> bool:
    """Whether every target the settings name for the project (ANTHROPIC_COST_TARGETS) has its
    cost history complete up to recent days: a read with no data yet doesn't count, nor does one
    target of two, nor history that stopped."""
    if project is None or not any(key == project.key for key, _ in spend.named()):
        return False
    return project.id not in await spend.behind(db, now)


async def _now_live(db, projects: dict, result: Result) -> None:
    for name, keys in NOW_LIVE.items():
        vendor = await _vendor(db, name, result)
        if vendor is None:
            result.problems.append(f"Ledger has no vendor {name}")
            continue
        mark = f"live:{name}"
        if vendor.status == "active":
            result.skipped.append(f"Ledger: {vendor.name} is active")
            result.done.append(mark)
        elif vendor.status == "planned" and not result.again(mark, f"Ledger: {vendor.name}"):
            vendor.status = "active"
            result.changes.append(f"Ledger: {vendor.name} planned → active")
            result.done.append(mark)
        else:
            if vendor.status != "planned":
                result.problems.append(f"Ledger: {vendor.name} is {vendor.status}, not planned")
            continue  # its uses stay as they are too
        for key in keys:
            project = projects.get(key)
            dep = next((d for d in vendor.dependencies
                        if project is not None and d.project_id == project.id), None)
            mark = f"live:{name}:{key}"
            if dep is None:
                result.problems.append(f"Ledger: {vendor.name} has no use by {key}")
            elif dep.status == "in-use":
                result.skipped.append(f"Ledger: {vendor.name} for {key} is in use")
                result.done.append(mark)
            elif dep.status == "planned":
                if not result.again(mark, f"Ledger: {vendor.name} for {key}"):
                    dep.status = "in-use"
                    result.changes.append(f"Ledger: {vendor.name} for {key} planned → in use")
                    result.done.append(mark)
            else:
                result.problems.append(f"Ledger: {vendor.name} for {key} is {dep.status}, "
                                       "not planned")


async def _domain(db, result: Result) -> None:
    domain = await _vendor(db, DOMAIN, result)
    if domain is None:
        result.problems.append(f"Ledger has no vendor {DOMAIN}")
    elif domain.billing == "fixed-annual" and _same(domain.amount_usd, DOMAIN_AMOUNT):
        result.skipped.append(f"Ledger: {DOMAIN} is $13.18 a year")
        result.done.append("domain")
    elif domain.billing in ("fixed-annual", None) and any(
            _same(domain.amount_usd, was) for was in DOMAIN_WAS):
        if result.again("domain", f"Ledger: {DOMAIN}"):
            return
        result.done.append("domain")
        was = f"{domain.billing or 'no billing'}, {_usd(domain.amount_usd)}"
        domain.billing, domain.amount_usd = "fixed-annual", DOMAIN_AMOUNT
        domain.notes = ((domain.notes or "").rstrip() + f" Hunter, {TODAY}: $13.18 a year.").strip()
        result.changes.append(f"Ledger: {DOMAIN} ({was}) → $13.18 a year")
    else:
        result.problems.append(f"Ledger: {DOMAIN} is {domain.billing}, "
                               f"{_usd(domain.amount_usd)}, not what the check found")


async def _new_vendors(db, projects: dict, result: Result, now: datetime) -> None:
    for new in NEW_VENDORS:
        project = projects.get(new.project)
        amount = new.amount_usd
        if new.name == ANTHROPIC and not await _anthropic_read(db, project, now):
            amount = None
        vendor = await _vendor(db, new.name, result)
        if vendor is not None:
            dep = next((d for d in vendor.dependencies
                        if project is not None and d.project_id == project.id), None)
            if dep is None or dep.status != "in-use" or vendor.billing != new.billing \
                    or vendor.status != "active":
                result.problems.append(f"Ledger: {vendor.name} is there, but not as this "
                                       f"would add it ({new.billing}, in use by {new.project})")
            elif new.name == ANTHROPIC and _same(vendor.amount_usd, new.amount_usd):
                # Already $0: done, whatever the cost history says today
                result.skipped.append(f"Ledger: {vendor.name} is there")
                result.done += [f"vendor:{new.name}", ANTHROPIC_AMOUNT]
            elif _same(vendor.amount_usd, amount):
                result.done.append(f"vendor:{new.name}")
                if amount is not None:
                    result.skipped.append(f"Ledger: {vendor.name} is there")
                elif not result.again(ANTHROPIC_AMOUNT, f"Ledger: {vendor.name}'s amount"):
                    # Unknown because the report isn't read yet, not because an earlier run's $0
                    # was cleared since: that one isn't set again when the report is read
                    result.skipped.append(f"Ledger: {vendor.name} is there")
                    result.notes.append(_waiting(new))
            elif new.name == ANTHROPIC and vendor.amount_usd is None and amount is not None:
                # The one fix a later run is meant for, recorded under its own key: if someone
                # clears the amount after it is set, a run after that leaves it alone
                result.done.append(f"vendor:{new.name}")
                if not result.again(ANTHROPIC_AMOUNT, f"Ledger: {vendor.name}'s amount"):
                    vendor.amount_usd = Decimal(amount)
                    result.done.append(ANTHROPIC_AMOUNT)
                    result.changes.append(f"Ledger: {vendor.name} unknown → $0 (the cost "
                                          "report has been read)")
            else:
                result.problems.append(f"Ledger: {vendor.name} is {_usd(vendor.amount_usd)}, "
                                       f"not {_usd(amount)}")
            continue
        if project is None:
            result.problems.append(f"No live project {new.project} for {new.name}")
            continue
        if f"vendor:{new.name}" in result.before:
            # An earlier run added or found it, so someone has taken it out since
            result.problems.append(f"Ledger: {new.name} was there at an earlier run and "
                                   "removed since: left out")
            continue
        result.done.append(f"vendor:{new.name}")
        if new.name == ANTHROPIC and amount is not None:
            result.done.append(ANTHROPIC_AMOUNT)
        vendor = LedgerVendor(name=new.name, category=new.category, billing=new.billing,
                              amount_usd=None if amount is None else Decimal(amount),
                              status="active", notes=new.notes, source="hunter")
        db.add(vendor)
        await db.flush()
        db.add(LedgerDependency(vendor_id=vendor.id, project_id=project.id, purpose=new.purpose,
                                criticality=new.criticality, status="in-use"))
        result.changes.append(f"Ledger: added {new.name} ({new.billing}, {_usd(amount)}) "
                              f"for {new.project}")
        if amount is None:
            result.notes.append(_waiting(new))


def _waiting(new: NewVendor) -> str:
    return (f"Ledger: {new.name}'s amount stays unknown until Anthropic's cost report has been "
            f"read for {new.project}: set ANTHROPIC_COST_TARGETS and ANTHROPIC_ADMIN_KEY, then "
            "run this again")


async def _status_note(db, projects: dict, result: Result) -> None:
    apex = projects.get("APX")
    note = (apex.status_note or "").strip() if apex is not None else ""
    if apex is None:
        result.problems.append("No live project APX")
    elif note == APEX_STATUS:
        result.skipped.append("APX: status note is current")
        result.done.append("status")
    elif note == APEX_STATUS_WAS and not result.again("status", "APX: status note"):
        result.done.append("status")
        store = await Store(db, apex).load()
        await store.set_field("project-summary", "status_note", APEX_STATUS)
        result.changes.append("APX: status note → Stages 1 and 2 complete, Stage 4 under way")
    elif note != APEX_STATUS_WAS:
        result.problems.append("APX: the status note has changed since the check: left as it is")


async def _cost_items(db, projects: dict, result: Result) -> None:
    for key, items in COST_ITEMS.items():
        project = projects.get(key)
        if project is None:
            result.problems.append(f"No live project {key}")
            continue
        store = await Store(db, project).load()
        rows = store.data.get("costs", {}).get("cost_items") or []
        for item in items:
            index = next((i for i, row in enumerate(rows)
                          if (row.get("name") or "").strip().lower() == item.name.lower()), None)
            values = {"type": item.type, "amount_usd": item.amount, "notes": item.notes}
            row = rows[index] if index is not None else None
            mark = f"item:{key}:{item.name}"
            if row is None and item.was:
                # The check found it, so someone has taken it out since: theirs to put back
                result.problems.append(f"{key} docs: {item.name} has been removed since the "
                                       "check: left out")
            elif row is None and mark in result.before:
                result.problems.append(f"{key} docs: {item.name} was there at an earlier run "
                                       "and removed since: left out")
            elif row is None:
                result.done.append(mark)
                await store.add_row("costs", {"name": item.name, **values})
                result.changes.append(f"{key} docs: added cost item {item.name} "
                                      f"({item.type}, ${item.amount})")
            elif row.get("type") == item.type and _same(row.get("amount_usd"), item.amount):
                result.skipped.append(f"{key} docs: {item.name} is {item.type}, ${item.amount}")
                result.done.append(mark)
            elif item.was and row.get("type") == item.was[0] \
                    and _same(row.get("amount_usd"), item.was[1]):
                if result.again(mark, f"{key} docs: {item.name}"):
                    continue
                result.done.append(mark)
                store.change_row("costs", index, values)
                result.changes.append(f"{key} docs: {item.name} ({item.was[0]}, "
                                      f"${item.was[1]}) → {item.type}, ${item.amount}")
            else:
                result.problems.append(f"{key} docs: {item.name} is {row.get('type')}, "
                                       f"${row.get('amount_usd')}, not what the check found")


async def _services(db, projects: dict, result: Result) -> None:
    for key, name, was, monthly in SERVICE_COSTS:
        service = await _service(db, projects, key, name, result)
        if service is None:
            continue
        mark = f"service:{key}:{name}"
        if _same(service.monthly_cost_usd, monthly):
            result.skipped.append(f"{key} docs: service {name} is ${monthly} a month")
            result.done.append(mark)
        elif _same(service.monthly_cost_usd, was):
            if not result.again(mark, f"{key} docs: service {name}"):
                result.changes.append(f"{key} docs: service {name} ${was} → ${monthly} a month")
                service.monthly_cost_usd = Decimal(str(monthly))
                result.done.append(mark)
        else:
            result.problems.append(f"{key} docs: service {name} is "
                                   f"{_usd(service.monthly_cost_usd)} a month, not ${was}")
    for key, name in NOT_YET:
        service = await _service(db, projects, key, name, result)
        if service is None:
            continue
        mark = f"planned:{key}:{name}"
        if service.status == "planned":
            result.skipped.append(f"{key} docs: service {name} is planned")
            result.done.append(mark)
        elif service.status in (None, "active"):
            if not result.again(mark, f"{key} docs: service {name}"):
                result.changes.append(f"{key} docs: service {name} active → planned")
                service.status = "planned"
                result.done.append(mark)
        else:
            result.problems.append(f"{key} docs: service {name} is {service.status}")


async def _service(db, projects: dict, key: str, name: str, result: Result):
    project = projects.get(key)
    found = [] if project is None else list(await db.scalars(result.locked(select(Service).where(
        Service.project_id == project.id, func.lower(Service.name) == name.lower())
        .order_by(Service.id))))
    if len(found) != 1:
        result.problems.append(f"{key} docs: {len(found)} services named {name}, not one")
        return None
    return found[0]


async def _tasks(db, projects: dict, result: Result, now: datetime) -> None:
    for key, title in DONE_TASKS:
        project = projects.get(key)
        found = [] if project is None else list(await db.scalars(result.locked(
            select(Task).where(Task.project_id == project.id, Task.title == title)
            .order_by(Task.id))))
        if len(found) != 1:
            result.problems.append(f"{key}: {len(found)} tasks titled \"{title}\", not one")
            continue
        task, mark = found[0], f"task:{key}:{title}"
        if task.status == "done":
            result.skipped.append(f"{key}: \"{title}\" is done")
            result.done.append(mark)
        elif task.status in OPEN_STATUSES:
            if not result.again(mark, f"{key}: \"{title}\""):
                result.changes.append(f"{key}: \"{title}\" {task.status or 'open'} → done")
                task.status, task.completed_at = "done", now
                result.done.append(mark)
        else:
            result.problems.append(f"{key}: \"{title}\" is {task.status}: left as it is")


async def run(apply: bool = False, session_factory=AsyncSessionLocal,
              now: datetime | None = None) -> Result:
    now = now or datetime.now(timezone.utc)
    result = Result(locks=apply)
    async with session_factory() as db:
        if apply:
            await ledger_lock(db)
        # A project's row is what scribe-sync and the API lock to change its docs: its status
        # note and cost items can't change under this run either
        projects = {p.key: p for p in await db.scalars(result.locked(
            select(Project).where(Project.deleted_at.is_(None), Project.key.is_not(None))
            .order_by(Project.id), key_share=True))}
        result.before = await _done_before(db)
        await _now_live(db, projects, result)
        await _domain(db, result)
        await _new_vendors(db, projects, result, now)
        await _status_note(db, projects, result)
        await _cost_items(db, projects, result)
        await _services(db, projects, result)
        await _tasks(db, projects, result, now)
        if apply and set(result.done) - result.before:
            # With the changes, in one transaction: each fix found done or made, so a later run
            # never redoes one that has been changed back or taken out since
            db.add(Event(kind=APPLIED, source="cli", module="ledger",
                         payload={"changes": len(result.changes), "done": result.done}))
        if apply:
            await db.commit()
        else:
            await db.rollback()
    return result


async def _done_before(db) -> set[str]:
    """The fixes earlier runs with --apply found done or made."""
    payloads = await db.scalars(select(Event.payload).where(Event.kind == APPLIED))
    return {a for p in payloads for a in ((p or {}).get("done") or []) if isinstance(a, str)}
