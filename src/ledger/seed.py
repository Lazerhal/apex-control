"""`python -m src.ledger seed`: fills the register with the vendors APEX already knows its
projects use, and nothing more.

Every entry below comes from this repo (its infra/ folder, its config, its README) or from the
master plan's stage list. Only what those say is written: a vendor's name, what it does, which
projects use it and how much they need it. A plan, a price or a renewal date nobody wrote down
stays empty, and the Costs page lists it for Hunter to fill in. Billing is set only where it
follows from what the thing is: open-source software APEX runs itself costs nothing, and so do
Telegram's Bot API, Google Analytics and Search Console. Stripe and Gumroad take their fees out
of each sale, and the income Ledger reads is already net of those fees, so their amount is 0
here: anything more (a monthly plan) is Hunter's to add.

The seed only adds. A vendor whose name is already in the register is left exactly as it is,
with the projects that use it, so one Hunter changed or took a project off stays that way. A
project key with no live project is skipped and said so (its use can be added on the Costs
page later). Run it again any time: it never changes what is there.
"""
from dataclasses import dataclass, field

from sqlalchemy import func, select

from src.db.models import LedgerDependency, LedgerVendor, Project
from src.db.session import AsyncSessionLocal
from src.events import emit

# What a seeded vendor's notes start with, so the page and the database say where it came from
SEEN_IN = "Seeded from"


@dataclass(frozen=True)
class Use:
    project: str  # project key
    purpose: str
    criticality: str = "important"
    status: str = "in-use"


@dataclass(frozen=True)
class Known:
    name: str
    category: str
    seen_in: str  # where APEX learned it
    status: str = "active"
    billing: str | None = None
    amount_usd: float | None = None
    plan: str | None = None
    note: str | None = None
    uses: tuple[Use, ...] = field(default_factory=tuple)

    def notes(self) -> str:
        return f"{SEEN_IN} {self.seen_in}." + (f" {self.note}" if self.note else "")


SELF_HOSTED = "Open source, run on the PC: no bill."
FEES_IN_INCOME = ("Its fees come out of each sale, and Ledger's income is already net of them, "
                  "so the amount is 0: add only a plan it charges for.")

KNOWN: tuple[Known, ...] = (
    # ── APEX itself (this repo) ──
    Known("Claude", "ai", "the master plan (Claude Code sessions and Forge Lite run on the plan)",
          note="Model calls on the plan show under model spend at list price; nothing extra is "
               "paid for them.",
          uses=(Use("APX", "Claude Code sessions, Forge Lite and reviews", "critical"),)),
    Known("Grok", "ai", "the README (Automatic Grok reviews)",
          uses=(Use("APX", "Automatic Grok reviews of every pull request"),)),
    Known("GitHub", "code", "the README (GitHub ingestor, CI)",
          uses=(Use("APX", "The repo, CI and the GitHub ingestor", "critical"),)),
    Known("Cloudflare", "network", "infra/cloudflared (the tunnel to apex.lazerhal.dev)",
          uses=(Use("APX", "The tunnel and DNS for the dashboard and API", "critical"),)),
    Known("lazerhal.dev domain", "domain", "infra/cloudflared (apex.lazerhal.dev)",
          billing="fixed-annual", note="Domains are paid a year at a time.",
          uses=(Use("APX", "The dashboard's and API's address", "critical"),)),
    Known("Telegram", "messaging", "the README (Austin and Hermes bots)", billing="free",
          note="The Bot API costs nothing.",
          uses=(Use("APX", "Austin and Hermes, the Telegram bots", "critical"),)),
    Known("Bitwarden", "security", "the README (every key goes into Bitwarden first)",
          uses=(Use("APX", "Keeps APEX's keys and tokens"),)),
    Known("Coolify", "hosting", "the master plan (Coolify service configs in the nightly backup)",
          uses=(Use("APX", "Runs the shared self-hosted services"),)),
    Known("Ollama", "self-hosted", "infra/ollama", billing="free", note=SELF_HOSTED,
          uses=(Use("APX", "Local models on the GPU", "critical"),)),
    Known("LiteLLM", "self-hosted", "infra/litellm", billing="free", note=SELF_HOSTED,
          uses=(Use("APX", "The model router and spend tracking"),)),
    Known("Langfuse", "self-hosted", "infra/langfuse", billing="free", note=SELF_HOSTED,
          uses=(Use("APX", "Model call traces and cost per project", "optional"),)),
    Known("SearXNG", "self-hosted", "infra/searxng", billing="free", note=SELF_HOSTED,
          uses=(Use("APX", "Scout's web search"),)),
    Known("Uptime Kuma, Dozzle and Beszel", "self-hosted", "infra/monitoring", billing="free",
          note=SELF_HOSTED, uses=(Use("APX", "Uptime, logs and host monitoring", "optional"),)),
    # ── Watching the projects (the master plan's Stage 4 list) ──
    Known("Sentry", "monitoring", "the master plan (Sentry on GGD and DCL, and APEX)",
          uses=(Use("GGD", "Error tracking"), Use("DCL", "Error tracking"),
                Use("APX", "Error tracking", "optional"))),
    Known("Plausible", "analytics", "the master plan (Plausible on Coolify; scripts on GGD and DCL)",
          status="planned", billing="free", note="To run on Coolify: no bill of its own.",
          uses=(Use("GGD", "Site analytics", status="planned"),
                Use("DCL", "Site analytics", status="planned"))),
    Known("Listmonk", "email", "the master plan (Listmonk on Coolify, shared newsletter)",
          status="planned", billing="free", note="To run on Coolify: no bill of its own."),
    Known("Google Analytics", "analytics", "the master plan (GGD's GA4 ingestor)", billing="free",
          uses=(Use("GGD", "Site analytics (GA4)"),)),
    Known("Google Search Console", "analytics", "the master plan (Search Console ingestor)",
          billing="free"),
    Known("Metricool", "marketing", "the master plan (Metricool ingestor)", status="planned"),
    # ── The projects' own stacks (the master plan's onboarding items) ──
    Known("Railway", "hosting", "the master plan (GGD's Railway ingestor)",
          uses=(Use("GGD", "Hosting", "critical"),)),
    Known("Render", "hosting", "the master plan (Render ingestor)"),
    Known("Supabase", "database", "the master plan (DCL's Supabase ingestor)",
          uses=(Use("DCL", "Database and sign-in", "critical"),)),
    Known("Stripe", "payments", "the README (Ledger income, DCL's Stripe key)",
          billing="per-use", amount_usd=0, note=FEES_IN_INCOME,
          uses=(Use("DCL", "Payments", "critical"),)),
    Known("Resend", "email", "the master plan (Resend transactional email in DCL)",
          status="planned", uses=(Use("DCL", "Welcome, billing and password emails",
                                      status="planned"),)),
    Known("PostHog", "analytics", "the master plan (PostHog Cloud free tier in DCL)",
          status="planned", plan="Free tier", billing="free",
          uses=(Use("DCL", "Replays, funnels and feature flags", "optional", "planned"),)),
    Known("Gumroad", "payments", "the README (Ledger income from Gumroad sales)",
          billing="per-use", amount_usd=0, note=FEES_IN_INCOME,
          uses=(Use("VLF", "Sales", "critical"),)),
)


@dataclass
class SeedResult:
    vendors_added: list[str] = field(default_factory=list)
    vendors_kept: list[str] = field(default_factory=list)
    uses_added: list[str] = field(default_factory=list)  # "VENDOR → KEY"
    missing_projects: list[str] = field(default_factory=list)  # keys with no live project


async def seed(session_factory=AsyncSessionLocal, known=KNOWN) -> SeedResult:
    """Adds the vendors that aren't in the register yet, each with its uses. Changes nothing
    else."""
    result = SeedResult()
    async with session_factory() as db:
        projects = {p.key: p for p in await db.scalars(
            select(Project).where(Project.deleted_at.is_(None), Project.key.is_not(None)))}
        for entry in known:
            vendor = await db.scalar(select(LedgerVendor).where(
                func.lower(LedgerVendor.name) == entry.name.lower()))
            if vendor is None:
                vendor = LedgerVendor(name=entry.name, category=entry.category, plan=entry.plan,
                                      billing=entry.billing, amount_usd=entry.amount_usd,
                                      status=entry.status, notes=entry.notes(), source="seed")
                db.add(vendor)
                await db.flush()
                result.vendors_added.append(entry.name)
            else:
                # Already there: Hunter's, or seeded before and maybe changed since. Its uses
                # are left too, so a project he took off it stays off
                result.vendors_kept.append(vendor.name)
                continue
            for use in entry.uses:
                project = projects.get(use.project)
                if project is None:
                    if use.project not in result.missing_projects:
                        result.missing_projects.append(use.project)
                    continue
                db.add(LedgerDependency(vendor_id=vendor.id, project_id=project.id,
                                        purpose=use.purpose, criticality=use.criticality,
                                        status=use.status))
                result.uses_added.append(f"{vendor.name} → {use.project}")
        await db.commit()
    if result.vendors_added or result.uses_added:
        await emit("ledger.register.seeded", "cli", module="ledger",
                   payload={"vendors": len(result.vendors_added), "uses": len(result.uses_added)})
    return result
