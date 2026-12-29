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

Every change checks what is there first: one already made is skipped, so running it twice
changes nothing the second time, and anything that isn't as the check found it (a vendor or
task with another name, a project missing) is listed and left alone. Only APEX's own database
changes; nothing outside APEX is called. After --apply, `python -m src.ledger totals` (or the
hourly job) writes Ledger's monthly figures into each project's docs.
"""
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from src.db.models import LedgerDependency, LedgerVendor, Project, Service, Task
from src.db.session import AsyncSessionLocal
from src.events import emit
from src.scribe.store import Store

TODAY = "Dec 29, 2026"

APEX_STATUS = (
    "Stages 1 and 2 of the master plan are complete (Stage 2 on Dec 24). Stage 3 still has the "
    "UPS items (the UPS arrives early January), machine modes, fan and RGB control, sensor "
    "readings with the power event log, and remote power reset. Stage 4 (every project onboarded "
    "and watched) is under way: GGD and DCL onboarding, Listmonk, PostHog and the Plausible and "
    "Sentry findings are done; the dashboard check of all four projects and the Google app "
    "(Jan 5) are left.")


@dataclass(frozen=True)
class NewVendor:
    name: str
    category: str
    billing: str
    amount_usd: str
    notes: str
    project: str
    purpose: str
    criticality: str


NEW_VENDORS = (
    NewVendor("geargamedaily.com domain", "domain", "fixed-annual", "11.48",
              f"Hunter, {TODAY}: $11.48 a year.", "GGD", "The site's address", "critical"),
    NewVendor("diycutlist.com domain", "domain", "fixed-annual", "11.48",
              f"Hunter, {TODAY}: $11.48 a year.", "DCL", "The site's address", "critical"),
    NewVendor("Anthropic API", "ai", "per-use", "0",
              "DCL's backend calls it with its own key. What that costs comes from Anthropic's "
              "cost report into DCL's model spend (ANTHROPIC_COST_TARGETS), so the amount here "
              "is 0.", "DCL", "AI features of DCL's backend", "important"),
)

# Vendors the check found planned that are live now, with the projects using them
NOW_LIVE = {"Plausible": ("GGD", "DCL"), "PostHog": ("DCL",)}

# Finished tasks still open, by project key and title
DONE_TASKS = (("GGD", "Add Sentry error tracking"),
              ("DCL", "Add Sentry error tracking — backend and frontend"),
              ("DCL", "Add PostHog product analytics"))

# Cost items each project's docs should have: (name, type, amount, notes). An item with the
# name already there is corrected to this, else it is added
COST_ITEMS = {
    "GGD": (("Railway", "fixed-monthly", 5, f"Hobby plan, GGD has it to itself (Hunter, {TODAY})"),
            ("geargamedaily.com domain", "fixed-annual", 11.48, f"Hunter, {TODAY}")),
    "DCL": (("Anthropic API", "per-use", 0, "Read from Anthropic's cost report into Ledger's "
             "model spend; the old $5 was a guess"),
            ("diycutlist.com domain", "fixed-annual", 11.48, f"Hunter, {TODAY}")),
}
# Services whose monthly cost the docs have wrong: (key, name, monthly)
SERVICE_COSTS = (("GGD", "Railway", 5),)
# Services listed as active that aren't yet: (key, name)
NOT_YET = (("VLF", "Etsy"),)


@dataclass
class Result:
    changes: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)  # already done
    problems: list[str] = field(default_factory=list)  # not as the check found it: left alone


def _same(a, b) -> bool:
    return a is not None and Decimal(str(a)) == Decimal(str(b))


async def _vendor(db, name: str):
    return await db.scalar(select(LedgerVendor).options(selectinload(LedgerVendor.dependencies))
                           .where(func.lower(LedgerVendor.name) == name.lower()))


async def _ledger(db, projects: dict, result: Result) -> None:
    for name, keys in NOW_LIVE.items():
        vendor = await _vendor(db, name)
        if vendor is None:
            result.problems.append(f"Ledger has no vendor {name}")
            continue
        if vendor.status == "planned":
            vendor.status = "active"
            result.changes.append(f"Ledger: {vendor.name} planned → active")
        else:
            result.skipped.append(f"Ledger: {vendor.name} is {vendor.status}")
        for key in keys:
            project = projects.get(key)
            dep = next((d for d in vendor.dependencies
                        if project is not None and d.project_id == project.id), None)
            if dep is None:
                result.problems.append(f"Ledger: {vendor.name} has no use by {key}")
            elif dep.status == "planned":
                dep.status = "in-use"
                result.changes.append(f"Ledger: {vendor.name} for {key} planned → in use")
            else:
                result.skipped.append(f"Ledger: {vendor.name} for {key} is {dep.status}")

    domain = await _vendor(db, "lazerhal.dev domain")
    if domain is None:
        result.problems.append("Ledger has no vendor lazerhal.dev domain")
    elif domain.billing == "fixed-annual" and _same(domain.amount_usd, "13.18"):
        result.skipped.append("Ledger: lazerhal.dev domain is $13.18 a year")
    else:
        was = f"{domain.billing or 'no billing'}, {domain.amount_usd if domain.amount_usd is not None else 'no amount'}"
        domain.billing, domain.amount_usd = "fixed-annual", Decimal("13.18")
        domain.notes = ((domain.notes or "").rstrip() + f" Hunter, {TODAY}: $13.18 a year.").strip()
        result.changes.append(f"Ledger: lazerhal.dev domain ({was}) → $13.18 a year")

    for new in NEW_VENDORS:
        if await _vendor(db, new.name) is not None:
            result.skipped.append(f"Ledger: {new.name} is there")
            continue
        project = projects.get(new.project)
        if project is None:
            result.problems.append(f"No live project {new.project} for {new.name}")
            continue
        vendor = LedgerVendor(name=new.name, category=new.category, billing=new.billing,
                              amount_usd=Decimal(new.amount_usd), status="active",
                              notes=new.notes, source="hunter")
        db.add(vendor)
        await db.flush()
        db.add(LedgerDependency(vendor_id=vendor.id, project_id=project.id, purpose=new.purpose,
                                criticality=new.criticality, status="in-use"))
        result.changes.append(f"Ledger: added {new.name} ({new.billing}, ${new.amount_usd}) "
                              f"for {new.project}")


async def _docs(db, projects: dict, result: Result) -> None:
    apex = projects.get("APX")
    if apex is None:
        result.problems.append("No live project APX")
    elif (apex.status_note or "").strip() == APEX_STATUS:
        result.skipped.append("APX: status note is current")
    else:
        store = await Store(db, apex).load()
        await store.set_field("project-summary", "status_note", APEX_STATUS)
        result.changes.append("APX: status note → Stages 1 and 2 complete, Stage 4 under way")

    for key, items in COST_ITEMS.items():
        project = projects.get(key)
        if project is None:
            result.problems.append(f"No live project {key}")
            continue
        store = await Store(db, project).load()
        rows = store.data.get("costs", {}).get("cost_items") or []
        for name, kind, amount, notes in items:
            index = next((i for i, row in enumerate(rows)
                          if (row.get("name") or "").strip().lower() == name.lower()), None)
            values = {"type": kind, "amount_usd": amount, "notes": notes}
            if index is None:
                await store.add_row("costs", {"name": name, **values})
                result.changes.append(f"{key} docs: added cost item {name} ({kind}, ${amount})")
            elif rows[index].get("type") == kind and _same(rows[index].get("amount_usd"), amount):
                result.skipped.append(f"{key} docs: {name} is {kind}, ${amount}")
            else:
                store.change_row("costs", index, values)
                result.changes.append(f"{key} docs: {name} ({rows[index].get('type')}, "
                                      f"${rows[index].get('amount_usd')}) → {kind}, ${amount}")

    for key, name, monthly in SERVICE_COSTS:
        service = await _service(db, projects, key, name, result)
        if service is None:
            continue
        if _same(service.monthly_cost_usd, monthly):
            result.skipped.append(f"{key} docs: service {name} is ${monthly} a month")
        else:
            result.changes.append(f"{key} docs: service {name} ${service.monthly_cost_usd} → "
                                  f"${monthly} a month")
            service.monthly_cost_usd = Decimal(str(monthly))

    for key, name in NOT_YET:
        service = await _service(db, projects, key, name, result)
        if service is None:
            continue
        if service.status == "planned":
            result.skipped.append(f"{key} docs: service {name} is planned")
        else:
            result.changes.append(f"{key} docs: service {name} {service.status} → planned")
            service.status = "planned"


async def _service(db, projects: dict, key: str, name: str, result: Result):
    project = projects.get(key)
    found = [] if project is None else list(await db.scalars(select(Service).where(
        Service.project_id == project.id, func.lower(Service.name) == name.lower())))
    if len(found) != 1:
        result.problems.append(f"{key} docs: {len(found)} services named {name}, not one")
        return None
    return found[0]


async def _tasks(db, projects: dict, result: Result, now: datetime) -> None:
    for key, title in DONE_TASKS:
        project = projects.get(key)
        found = [] if project is None else list(await db.scalars(select(Task).where(
            Task.project_id == project.id, Task.title == title)))
        if len(found) != 1:
            result.problems.append(f"{key}: {len(found)} tasks titled \"{title}\", not one")
            continue
        task = found[0]
        if task.status == "done":
            result.skipped.append(f"{key}: \"{title}\" is done")
        else:
            result.changes.append(f"{key}: \"{title}\" {task.status} → done")
            task.status, task.completed_at = "done", now


async def run(apply: bool = False, session_factory=AsyncSessionLocal,
              now: datetime | None = None) -> Result:
    now = now or datetime.now(timezone.utc)
    result = Result()
    async with session_factory() as db:
        projects = {p.key: p for p in await db.scalars(
            select(Project).where(Project.deleted_at.is_(None), Project.key.is_not(None)))}
        await _ledger(db, projects, result)
        await _docs(db, projects, result)
        await _tasks(db, projects, result, now)
        if apply:
            await db.commit()
        else:
            await db.rollback()
    if apply and result.changes:
        await emit("ledger.dashboard_fixes.applied", "cli", module="ledger",
                   payload={"changes": len(result.changes)})
    return result
