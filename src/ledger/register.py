"""Ledger's register: every project's costs, dependencies and status in one place.

The register itself is two tables. ledger_vendors holds each vendor, subscription or service
once (Railway, Supabase, Claude Pro, the lazerhal.dev domain), with its plan, how it bills, its
amount, when it renews and where it stands. ledger_dependencies says which projects use it,
what for, how much they need it and their share of its cost. A vendor no project uses is a
shared cost.

This module only works things out from rows already loaded (the router loads them): each
vendor's monthly cost and how it splits between projects, each project's costs with what its
docs say (cost items and services, src/scribe), its model spend and income, a money status,
and the list of what is still unknown. Ledger never guesses a value: an amount or a billing
nobody has entered stays unknown, and is listed for Hunter to fill in.
"""
import math
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from src.ledger.rules import BILLED_STATUSES

# A renewal this close is listed as coming up
RENEW_SOON_DAYS = 30
# What "a month" is when the window's model spend and income are set against monthly costs
MONTH_DAYS = 30
# Docs and the register disagree when their monthly figures differ by more than this
DIFFER_USD = 0.01

# What a project's money status says, in the Costs page's words
MONEY_STATUSES = ("unknown", "nothing", "no-income", "covered", "short")


def amount(value) -> float | None:
    """A stored amount as a float: None for none at all, or for NaN."""
    if value is None:
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def same_name(a: str | None, b: str | None) -> bool:
    return bool(a and b) and a.strip().casefold() == b.strip().casefold()


def covers(vendor_name: str | None, docs_name: str | None) -> bool:
    """Whether a docs cost item or service is that vendor: the same name, or the vendor's name
    followed by more words or a bracket ("Claude Pro" is Claude, "Plausible (self-hosted CE)" is
    Plausible, "Gumroad fees" is Gumroad). "Claudette" is not Claude."""
    if not (vendor_name and docs_name):
        return False
    vendor, docs = vendor_name.strip().casefold(), docs_name.strip().casefold()
    return bool(vendor) and (docs == vendor or (docs.startswith(vendor)
                                                 and docs[len(vendor)] in " ("))


def owner(docs_name: str | None, vendor_names) -> str | None:
    """The vendor a docs cost item or service belongs to, of those named: the one with the
    longest name that covers it, so "Google Analytics 4" goes to Google Analytics and never to a
    vendor called Google. None when no vendor covers it."""
    found = [name for name in vendor_names if covers(name, docs_name)]
    return max(found, key=lambda name: len(name.strip())) if found else None


def vendor_monthly(billing: str | None, amount_usd, status: str) -> float | None:
    """What a vendor costs a month now. None: not known yet (no billing, or no amount where
    one is needed). Only active and cancelling vendors are billed now; one-time costs are no
    monthly cost; per-use amounts are a typical month."""
    if status not in BILLED_STATUSES:
        return 0.0
    if billing is None:
        return None
    if billing in ("free", "one-time"):
        return 0.0
    value = amount(amount_usd)
    if value is None:
        return None
    if billing == "fixed-annual":
        return round(value / 12, 4)
    return round(value, 4)  # fixed-monthly, per-use


@dataclass
class Split:
    """How one vendor's monthly cost divides between the projects that use it."""
    shares: dict[uuid.UUID, float] = field(default_factory=dict)  # project id: percent
    shared_pct: float = 0.0  # what no project takes
    named_pct: float = 0.0  # what the shares that were set add up to, before any scaling


def split(in_use: list[tuple[uuid.UUID, float | None]]) -> Split:
    """in_use: (project id, share_pct or None) for each project using the vendor now.

    Shares that were set are taken as they are; projects with none split what is left evenly.
    With no project using it, the whole vendor is shared. Shares that add up to more than 100
    are scaled down to 100 (and listed to fix), leaving nothing for the others."""
    result = Split()
    if not in_use:
        result.shared_pct = 100.0
        return result
    named = {pid: pct for pid, pct in in_use if pct is not None}
    rest = [pid for pid, pct in in_use if pct is None]
    total = sum(named.values())
    result.named_pct = round(total, 2)
    if total > 100:
        for pid, pct in named.items():
            result.shares[pid] = pct * 100 / total
        for pid in rest:
            result.shares[pid] = 0.0
        return result
    result.shares.update(named)
    left = 100 - total
    if rest:
        for pid in rest:
            result.shares[pid] = left / len(rest)
    else:
        result.shared_pct = left
    return result


@dataclass(frozen=True)
class Gap:
    """One thing Ledger can't know until Hunter says: shown on the Costs page as a to-do."""
    # amount, billing, renews_on, projects, dependencies, shares, docs, status_note, model_spend
    field: str
    text: str
    project_id: uuid.UUID | None = None
    vendor_id: uuid.UUID | None = None


@dataclass
class VendorRow:
    vendor: object  # LedgerVendor
    monthly_usd: float | None
    split: Split
    # (dependency, live project) for every live project that uses it or plans to
    uses: list = field(default_factory=list)


@dataclass
class DependencyLine:
    """One vendor as one project sees it."""
    vendor: object
    dependency: object
    monthly_usd: float | None  # this project's share; None: not known
    share_pct: float  # its share of the vendor, after the split
    docs_monthly_usd: float | None = None  # what the project's docs say it costs, if they name it
    docs_differ: bool = False


@dataclass
class ProjectLedger:
    project: object
    dependencies: list[DependencyLine] = field(default_factory=list)
    vendors_usd: float = 0.0  # the project's share of every vendor known
    docs_usd: float = 0.0  # its docs' cost items and services that no vendor covers
    docs_named: int = 0  # cost items and services the register covers instead
    model_paid_usd: float = 0.0  # in the window
    income_net_usd: float = 0.0  # in the window
    has_income: bool = False
    unknown: int = 0  # vendors and docs costs it has whose monthly cost isn't known
    docs_unknown: int = 0  # the docs costs among them
    recorded: bool = False  # anything in use recorded, even at $0 (build says what counts)
    total_usd: float = 0.0  # a month, model spend scaled from the window
    net_usd: float = 0.0  # a month: income scaled from the window, less total_usd
    money: str = "nothing"
    gaps: list[Gap] = field(default_factory=list)


@dataclass
class Renewal:
    vendor: object
    renews_on: date
    days: int  # negative: the date has passed


@dataclass
class Register:
    vendors: list[VendorRow]
    projects: list[ProjectLedger]
    shared_usd: float  # the parts of known vendor costs no project takes
    shared_unknown: int  # shared vendors whose cost isn't known
    unknown_vendors: int  # billed vendors whose cost isn't known, each counted once
    # Those vendors, every project's docs costs with no monthly figure, and each project whose API
    # spend isn't all read yet (once, however many keys)
    unknown_total: int
    renewals: list[Renewal]
    gaps: list[Gap]  # every gap: the projects' first, then the vendors' own


def money_status(p: ProjectLedger) -> str:
    if p.unknown:
        return "unknown"
    if p.total_usd <= 0 and not p.has_income:
        return "nothing"
    if not p.has_income:
        return "no-income"
    return "covered" if p.net_usd >= 0 else "short"


def _docs_monthly(item_monthly, services, name: str, vendor_names) -> float | None:
    """What a project's docs say a vendor costs a month: its cost items that belong to the
    vendor (owner()) and have a monthly figure, or else its services that do. None when the
    docs name it nowhere, or give it no figure (a per-use item is no figure, not $0).
    vendor_names: every vendor the project has, so a name goes to one vendor only."""
    figures = [month for item_name, month in item_monthly
               if month is not None and same_name(owner(item_name, vendor_names), name)]
    if not figures:
        figures = [value for service in services
                   if same_name(owner(service.name, vendor_names), name)
                   and (value := amount(service.monthly_cost_usd)) is not None]
    return round(sum(figures), 4) if figures else None


def build(*, projects, vendors, items_by_project, services_by_project, model_paid,
          income_net, today: date, days: int = MONTH_DAYS, spend_behind: dict | None = None,
          spend_reported: set | None = None) -> Register:
    """projects: live projects in the order to show them. vendors: every LedgerVendor, with
    .dependencies loaded. items_by_project: project id to [(cost item name, monthly or None,
    kind)] for its active cost items (src/api/routers/costs.monthly and item_kind).
    services_by_project: project id to its active services. model_paid: project id to paid
    model spend in the window of `days` days. income_net: project id to (net USD, any income at
    all) in that window.

    Vendor and docs costs are a month; model spend and income are the window's. A project's
    total and net are a month: the window's model spend and income are scaled to MONTH_DAYS
    first, so a 90-day window's income is never set against one month's costs.

    spend_behind: project id to the API cost-report targets whose history isn't complete yet
    (src/ledger/spend.behind): that project's model spend is unknown. spend_reported: the
    projects with a cost-report target named, which counts as something recorded."""
    spend_behind, spend_reported = spend_behind or {}, spend_reported or set()
    per_month = MONTH_DAYS / days
    live = {p.id: p for p in projects}
    rows: list[VendorRow] = []
    lines = defaultdict(list)
    shared_usd, shared_unknown = 0.0, 0
    vendor_gaps: list[Gap] = []
    renewals: list[Renewal] = []

    for v in vendors:
        uses = [(d, live[d.project_id]) for d in v.dependencies if d.project_id in live]
        in_use = [(d.project_id, amount(d.share_pct)) for d, _ in uses if d.status == "in-use"]
        monthly = vendor_monthly(v.billing, v.amount_usd, v.status)
        parts = split(in_use)
        row = VendorRow(vendor=v, monthly_usd=monthly, split=parts, uses=uses)
        rows.append(row)
        billed = v.status in BILLED_STATUSES
        if parts.shared_pct:
            if monthly is None:
                if billed:
                    shared_unknown += 1
            else:
                shared_usd += monthly * parts.shared_pct / 100
        for d, p in uses:
            pct = parts.shares.get(d.project_id, 0.0)
            share = None if monthly is None else round(monthly * pct / 100, 4)
            lines[p.id].append(DependencyLine(vendor=v, dependency=d, monthly_usd=share,
                                              share_pct=round(pct, 2)))
        # The vendor's own gaps
        if billed or v.status == "trial":
            if v.billing is None:
                cost = ", and what does it cost" if amount(v.amount_usd) is None else ""
                vendor_gaps.append(Gap("billing", f"{v.name}: how does it bill (monthly, yearly, "
                                       f"per use, free or one-time){cost}?", vendor_id=v.id))
            elif v.billing not in ("free",) and amount(v.amount_usd) is None:
                vendor_gaps.append(Gap("amount", f"{v.name}: what does it cost?", vendor_id=v.id))
            needs_date = v.status == "trial" or (billed and v.billing == "fixed-annual")
            if needs_date and v.renews_on is None:
                what = "the trial end" if v.status == "trial" else "the next renewal"
                vendor_gaps.append(Gap("renews_on", f"{v.name}: when is {what}?", vendor_id=v.id))
            if not uses:
                vendor_gaps.append(Gap("projects", f"{v.name}: which projects use it? (Leave it "
                                       "without one if it is shared by all.)", vendor_id=v.id))
        if parts.named_pct > 100:
            vendor_gaps.append(Gap("shares", f"{v.name}: the projects' shares add up to "
                                   f"{parts.named_pct:g}%, more than 100%", vendor_id=v.id))
        if v.renews_on is not None and (billed or v.status == "trial"):
            days = (v.renews_on - today).days
            if days <= RENEW_SOON_DAYS:
                renewals.append(Renewal(vendor=v, renews_on=v.renews_on, days=days))
                if days < 0:
                    vendor_gaps.append(Gap("renews_on", f"{v.name}: its renewal date "
                                           f"({v.renews_on.isoformat()}) has passed: what is the "
                                           "next one?", vendor_id=v.id))

    by_vendor_monthly = {r.vendor.id: r.monthly_usd for r in rows}
    ledgers = []
    for p in projects:
        pl = ProjectLedger(project=p)
        items = items_by_project.get(p.id, [])
        services = services_by_project.get(p.id, [])
        mine = sorted(lines.get(p.id, []), key=lambda line: (
            line.dependency.status != "in-use", -(line.monthly_usd or 0),
            line.vendor.name.casefold()))
        # Only a vendor the project uses now stands in for its docs' figure: a planned one
        # costs nothing yet, so the docs' cost still counts (and is listed to check, below)
        names = [line.vendor.name for line in mine if line.dependency.status == "in-use"]
        # A docs name goes to the register vendor it fits best, whether or not this project
        # uses it: "Google Analytics 4" is Google Analytics even when only a "Google" vendor is
        # linked here, and then nothing this project uses covers it
        every_name = [v.name for v in vendors]
        item_pairs = [(name, month) for name, month, _ in items]
        for line in mine:
            line.docs_monthly_usd = _docs_monthly(item_pairs, services, line.vendor.name,
                                                  every_name)
            if line.dependency.status == "planned":
                if line.docs_monthly_usd:
                    pl.gaps.append(Gap(
                        "docs", f"{line.vendor.name}: {p.name}'s docs say "
                        f"${line.docs_monthly_usd:,.2f} a month, but Ledger has it as planned: "
                        "is it in use now?", project_id=p.id, vendor_id=line.vendor.id))
                continue
            if line.monthly_usd is None:
                if line.vendor.status in BILLED_STATUSES:
                    pl.unknown += 1
            else:
                pl.vendors_usd += line.monthly_usd
                # The docs may give the project's share or the vendor's whole bill: either
                # agrees. Only a figure that is neither is listed
                whole = by_vendor_monthly.get(line.vendor.id)
                docs = line.docs_monthly_usd
                if (docs is not None and abs(docs - line.monthly_usd) > DIFFER_USD
                        and (whole is None or abs(docs - whole) > DIFFER_USD)):
                    line.docs_differ = True
                    pl.gaps.append(Gap(
                        "docs", f"{line.vendor.name}: {p.name}'s docs say "
                        f"${docs:,.2f} a month, Ledger has ${line.monthly_usd:,.2f} for "
                        f"{p.name}" + (f" (${whole:,.2f} in all)" if whole is not None
                                        and abs(whole - line.monthly_usd) > DIFFER_USD
                                        else "") + ": which is right?",
                        project_id=p.id, vendor_id=line.vendor.id))
        pl.dependencies = mine
        # The docs' own costs, less what the register covers (by name: covers()), each counted
        # once: a cost item first, a service only when no cost item has its name. A name that
        # belongs to a vendor this project doesn't use now (planned, or not linked) isn't covered
        def in_use(docs_name) -> bool:
            return owner(docs_name, every_name) in names

        for item_name, month, kind in items:
            if in_use(item_name):
                pl.docs_named += 1
            elif month is not None:
                pl.docs_usd += month
            elif kind not in ("one-time", "free"):
                # Per use, a recurring cost with no amount, or a type the schema doesn't know:
                # no monthly figure to add, so it is unknown, never 0. A vendor with its name and
                # what a month costs settles it. Free is $0 with or without an amount
                pl.unknown += 1
                pl.docs_unknown += 1
                how = {"per-use": "per use, with no monthly figure",
                       "recurring": "with no amount"}.get(kind, "with a type Ledger can't read")
                pl.gaps.append(Gap(
                    "docs", f"{item_name}: {p.name}'s docs list it {how}: add it as a vendor "
                    "with what a month costs", project_id=p.id))
        for service in services:
            if in_use(service.name):
                pl.docs_named += 1
            elif not any(same_name(service.name, item_name) for item_name, _, _ in items):
                value = amount(service.monthly_cost_usd)
                if value is not None:
                    pl.docs_usd += value
                else:
                    # No figure in the docs: unknown, never free
                    pl.unknown += 1
                    pl.docs_unknown += 1
                    pl.gaps.append(Gap(
                        "docs", f"{service.name}: {p.name}'s docs give it no monthly cost: add "
                        "it as a vendor with what it costs", project_id=p.id))
        pl.model_paid_usd = round(model_paid.get(p.id, 0.0), 6)
        if p.id in spend_behind:
            # Its missing days would count as $0: the spend isn't known yet
            pl.unknown += 1
            targets = spend_behind[p.id]
            pl.gaps.append(Gap(
                "model_spend", f"{p.name}: " + (
                    "its API cost report isn't complete for recent days yet: Ledger waits for "
                    "it" if targets else "it uses the Anthropic API, but no key of it is set "
                    "in ANTHROPIC_COST_TARGETS: its spend isn't read"), project_id=p.id))
        # Anything in use recorded, even at $0: an in-use vendor, a docs cost item or service,
        # paid model spend, or a cost report read for it
        pl.recorded = (any(line.dependency.status == "in-use" for line in mine) or bool(items)
                       or bool(services) or pl.model_paid_usd > 0 or p.id in spend_reported)
        net, any_income = income_net.get(p.id, (0.0, False))
        pl.income_net_usd, pl.has_income = round(net, 2), any_income
        pl.vendors_usd = round(pl.vendors_usd, 4)
        pl.docs_usd = round(pl.docs_usd, 4)
        pl.total_usd = round(pl.vendors_usd + pl.docs_usd + pl.model_paid_usd * per_month, 4)
        pl.net_usd = round(pl.income_net_usd * per_month - pl.total_usd, 2)
        pl.money = money_status(pl)
        if not mine and not items and not services:
            pl.gaps.insert(0, Gap("dependencies", f"{p.name}: no vendors or services recorded "
                                  "yet: what does it run on and pay for?", project_id=p.id))
        if not (p.status_note or "").strip():
            pl.gaps.append(Gap("status_note", f"{p.name}: no status note: where does it stand?",
                               project_id=p.id))
        ledgers.append(pl)

    # A vendor's gaps also show under each project using it, so a project's list is whole
    by_vendor = defaultdict(list)
    for g in vendor_gaps:
        by_vendor[g.vendor_id].append(g)
    for pl in ledgers:
        for line in pl.dependencies:
            pl.gaps.extend(by_vendor.get(line.vendor.id, []))

    renewals.sort(key=lambda r: (r.renews_on, r.vendor.name.casefold()))
    project_gaps = [g for pl in ledgers for g in pl.gaps if g.vendor_id is None or g.field == "docs"]
    unknown_vendors = sum(1 for r in rows
                          if r.monthly_usd is None and r.vendor.status in BILLED_STATUSES)
    return Register(vendors=rows, projects=ledgers, shared_usd=round(shared_usd, 4),
                    shared_unknown=shared_unknown, unknown_vendors=unknown_vendors,
                    unknown_total=unknown_vendors + sum(
                        pl.docs_unknown + (pl.project.id in spend_behind) for pl in ledgers),
                    renewals=renewals,
                    gaps=project_gaps + vendor_gaps)
