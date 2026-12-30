"""The Integrations page: each live project's connected services and its GitHub repo. Read only.

Services come from the project's docs (docs/integrations.md, the services table). The GitHub part
is what Sentinel's GitHub ingestor (src/github_ingest.py) last read into repo_activity. The feeds
are what the service ingestors (src/service_ingest) last read into service_reads (Railway, Render,
Supabase, Search Console), and how Ledger's income reads went (Stripe, Gumroad: src/ledger).
"""
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.schemas import (
    FeedFact, FeedStatus, GithubCommit, GithubIngestInfo, GithubPullRequest, GithubStatus,
    IntegrationProject, IntegrationProjectRef, IntegrationService, IntegrationsResponse,
    ServiceIngestInfo)
from src.config import get_settings
from src.db.models import (
    IncomeRecord, IncomeSource, Project, RepoActivity, Service, ServiceRead, not_parked,
)
from src.db.session import get_db
from src.github_ingest import CI_STATES, COMMITS_PAGE, INTERVAL_MINUTES, STALE_AFTER, repo_name
from src.service_ingest import run as service_ingest
from src.service_ingest.base import HEALTH

router = APIRouter(prefix="/api/integrations", tags=["integrations"])


def web_link(url: str | None) -> str | None:
    """The address if it is http(s) with a host, else None: the page links to it."""
    if not url:
        return None
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    return url.strip() if parts.scheme in ("http", "https") and parts.hostname else None


def _ci(value) -> str | None:
    return value if value in CI_STATES else None


def _pull(repo: str, item) -> GithubPullRequest | None:
    """One stored open PR, or None if the stored entry is not in the shape the ingestor writes."""
    if not isinstance(item, dict) or type(item.get("number")) is not int:
        return None
    updated = item.get("updated_at")
    try:
        updated_at = datetime.fromisoformat(updated.replace("Z", "+00:00")) if isinstance(updated, str) else None
    except ValueError:
        updated_at = None
    ci = _ci(item.get("ci"))
    return GithubPullRequest(
        number=item["number"], title=str(item.get("title") or ""),
        author=item.get("author") if isinstance(item.get("author"), str) else None,
        draft=bool(item.get("draft")), updated_at=updated_at, ci=ci,
        ci_carried=ci is not None and item.get("ci_carried") is True,
        url=f"https://github.com/{repo}/pull/{item['number']}")


def github_status(project: Project, row: RepoActivity | None, now: datetime) -> GithubStatus:
    if not (project.github_repo or "").strip():
        return GithubStatus(state="not_set")
    repo = repo_name(project.github_repo)
    if repo is None:
        return GithubStatus(state="unsupported")
    url = f"https://github.com/{repo}"
    # Never read, or read before the repo changed (owner/name ignore case on GitHub)
    if row is None or row.repo.lower() != repo.lower():
        return GithubStatus(state="waiting", repo=repo, url=url)
    if row.error:
        state = "error"
    elif row.ok_at is None or now - row.ok_at > STALE_AFTER:
        state = "stale"
    else:
        state = "ok"
    commit = None
    if row.last_commit_sha:
        commit = GithubCommit(sha=row.last_commit_sha, message=row.last_commit_message,
                              author=row.last_commit_author, at=row.last_commit_at,
                              url=f"{url}/commit/{row.last_commit_sha}")
    pulls = [p for item in (row.open_prs or []) if (p := _pull(repo, item))]
    return GithubStatus(
        state=state, repo=repo, url=url, default_branch=row.default_branch,
        visibility=row.visibility, pushed_at=row.pushed_at, last_commit=commit,
        commits_7d=row.commits_7d,
        commits_7d_capped=row.commits_7d is not None and row.commits_7d >= COMMITS_PAGE,
        ci=_ci(row.ci_state), open_pr_count=row.open_pr_count,
        open_pr_count_capped=bool(row.open_prs_capped), open_prs=pulls,
        checked_at=row.checked_at, ok_at=row.ok_at, error=row.error)


# Ledger reads every hour (the ledger-income job): past this with no good read, it is stale
LEDGER_STALE_AFTER = timedelta(hours=3)
INCOME_DAYS = 30
SOURCE_NAMES = {**service_ingest.SOURCES, "stripe": "Stripe", "gumroad": "Gumroad"}
FEED_ORDER = list(SOURCE_NAMES)


def _https(url) -> str | None:
    link = web_link(url)
    return link if link and link.startswith("https://") else None


def _fact(item) -> FeedFact | None:
    """One stored fact, or None if it is not in the shape the ingestors write."""
    if not isinstance(item, dict) or not isinstance(item.get("label"), str) \
            or not isinstance(item.get("value"), str):
        return None
    at = item.get("at")
    try:
        at = datetime.fromisoformat(at) if isinstance(at, str) else None
    except ValueError:
        at = None
    return FeedFact(label=item["label"][:60], value=item["value"][:300], url=_https(item.get("url")),
                    at=at)


def feed_from_row(row: ServiceRead, now: datetime) -> FeedStatus:
    if row.ok_at is None:
        state = "error" if row.error else "waiting"
    elif row.error:
        state = "error"
    elif now - row.ok_at > service_ingest.stale_after(row.source):
        state = "stale"
    else:
        state = "ok"
    return FeedStatus(
        source=row.source, source_name=SOURCE_NAMES.get(row.source, row.source),
        target=row.target, name=row.name, state=state,
        health=row.health if row.health in HEALTH else "unknown", status=row.status,
        url=_https(row.url), facts=[f for item in (row.facts or []) if (f := _fact(item))],
        note=row.note, checked_at=row.checked_at, ok_at=row.ok_at, error=row.error)


def income_fact(income) -> FeedFact:
    figures = income.figures()
    value = f"${figures.net_usd:,.2f} net from {figures.sales} sale{'' if figures.sales == 1 else 's'}"
    if figures.partly_refunded:
        # Gumroad gives no amount for a partial refund: the sale's whole price is still counted
        value += (f" ({figures.partly_refunded} partly refunded by an amount Gumroad does not give, "
                  "so the net may be lower)")
    if figures.other_currency:
        value += f", and {figures.other_currency} in other currencies (not added up)"
    return FeedFact(label=f"Last {INCOME_DAYS} days", value=value)


def ledger_feed(source: str, account: str, state: IncomeSource | None, income, now: datetime,
                configured: bool) -> FeedStatus:
    """How Ledger's reads of one Stripe key or the Gumroad token went, with the project's income
    from it. Ledger keeps a note on a read that went well in last_error too: that read's
    last_ok_at is its last_run_at."""
    name = "Gumroad" if source == "gumroad" else f"Stripe ({account})"
    if state is None or state.last_run_at is None:
        feed_state, error, note = "waiting", None, None
    elif state.last_ok_at is None or state.last_ok_at < state.last_run_at:
        feed_state, error, note = "error", state.last_error, None
    elif now - state.last_ok_at > LEDGER_STALE_AFTER:
        feed_state, error, note = "stale", None, state.last_error
    else:
        feed_state, error, note = "ok", None, state.last_error
    if not configured:
        note = "Its key is no longer set: what it read still counts." + (f" {note}" if note else "")
    return FeedStatus(
        source=source, source_name=SOURCE_NAMES[source], target=account, name=name,
        state=feed_state, health="good" if feed_state == "ok" else "unknown",
        status="income read" if state and state.last_ok_at else None,
        facts=[income_fact(income)], note=note,
        checked_at=state.last_run_at if state else None,
        ok_at=state.last_ok_at if state else None, error=error)


async def all_feeds(db: AsyncSession, projects: list[Project], now: datetime) -> dict:
    """{project id: [FeedStatus]}: the service ingestors' rows, the targets set up but not read
    yet, and each project's Stripe and Gumroad from Ledger."""
    from src.api.routers.costs import Income
    from src.ledger.sync import accounts

    by_key = {p.key: p.id for p in projects if p.key}
    ids = [p.id for p in projects]
    feeds: dict = {}
    seen = set()
    if ids:
        for row in (await db.execute(select(ServiceRead).where(
                ServiceRead.project_id.in_(ids), ServiceRead.source.in_(list(service_ingest.SOURCES)))
                .order_by(ServiceRead.source, ServiceRead.target))).scalars():
            feeds.setdefault(row.project_id, []).append(feed_from_row(row, now))
            seen.add((row.project_id, row.source, row.target))
    for target in service_ingest.targets():
        pid = by_key.get(target.project_key)
        if pid is not None and (pid, target.source, target.target) not in seen:
            seen.add((pid, target.source, target.target))
            feeds.setdefault(pid, []).append(FeedStatus(
                source=target.source, source_name=SOURCE_NAMES[target.source],
                target=target.target, state="waiting"))
    # Ledger: income of the last INCOME_DAYS by project and source
    since = now - timedelta(days=INCOME_DAYS)
    usd = (IncomeRecord.currency == "usd").label("usd")
    income: dict = {}
    if ids:
        for row in (await db.execute(
                select(IncomeRecord.project_id, IncomeRecord.source, IncomeRecord.kind, usd,
                       func.count().label("n"),
                       func.count().filter(IncomeRecord.partly_refunded).label("partly"),
                       func.coalesce(func.sum(IncomeRecord.amount_minor), 0).label("amount"),
                       func.coalesce(func.sum(IncomeRecord.fee_minor), 0).label("fee"),
                       func.coalesce(func.sum(IncomeRecord.net_minor), 0).label("net"))
                .where(IncomeRecord.occurred_at >= since, IncomeRecord.project_id.in_(ids))
                .group_by(IncomeRecord.project_id, IncomeRecord.source, IncomeRecord.kind,
                          usd))).all():
            income.setdefault((row.project_id, row.source), Income()).add(row)
    states = {(s.source, s.account): s for s in (await db.execute(select(IncomeSource))).scalars()}
    settings = get_settings()
    stripe_keys = {a.account for a in accounts(settings) if a.source == "stripe"}
    gumroad_on = any(a.source == "gumroad" for a in accounts(settings))
    gumroad_projects = set(settings.ledger_gumroad_product_map.values())
    for project in projects:
        key = project.key
        stripe_state = states.get(("stripe", key)) if key else None
        if key and (key in stripe_keys or stripe_state is not None):
            feeds.setdefault(project.id, []).append(ledger_feed(
                "stripe", key, stripe_state, income.get((project.id, "stripe"), Income()), now,
                configured=key in stripe_keys))
        has_gumroad = (project.id, "gumroad") in income
        if (key and key in gumroad_projects) or has_gumroad:
            feeds.setdefault(project.id, []).append(ledger_feed(
                "gumroad", "gumroad", states.get(("gumroad", "gumroad")),
                income.get((project.id, "gumroad"), Income()), now, configured=gumroad_on))
    for items in feeds.values():
        items.sort(key=lambda f: (FEED_ORDER.index(f.source), f.target))
    return feeds


@router.get("", response_model=IntegrationsResponse)
async def list_integrations(include_parked: bool = True, db: AsyncSession = Depends(get_db)):
    """Every live project, by key (projects without one last), with its services and GitHub.
    Parked ones too, unless `include_parked` is false (the morning brief)."""
    now = datetime.now(timezone.utc)
    live = select(Project).where(Project.deleted_at.is_(None))
    projects = (await db.execute(
        (live if include_parked else live.where(not_parked()))
        .order_by(Project.key.is_(None), Project.key, Project.name, Project.id))).scalars().all()
    ids = [p.id for p in projects]
    rows = {r.project_id: r for r in (await db.execute(
        select(RepoActivity).where(RepoActivity.project_id.in_(ids)))).scalars()} if ids else {}
    services: dict = {}
    if ids:
        for s in (await db.execute(select(Service).where(Service.project_id.in_(ids))
                                   .order_by(func.lower(Service.name), Service.id))).scalars():
            services.setdefault(s.project_id, []).append(IntegrationService(
                id=s.id, name=s.name, purpose=s.purpose, tier=s.tier, status=s.status,
                criticality=s.criticality, dashboard_url=web_link(s.dashboard_url)))
    last = await db.scalar(select(func.max(RepoActivity.checked_at)))
    feeds = await all_feeds(db, projects, now)
    settings = get_settings()
    return IntegrationsResponse(
        github_ingest=GithubIngestInfo(enabled=settings.github_ingest,
                                       interval_minutes=INTERVAL_MINUTES, last_checked_at=last),
        service_ingest=ServiceIngestInfo(
            enabled=settings.service_ingest, interval_minutes=service_ingest.INTERVAL_MINUTES,
            last_checked_at=await db.scalar(select(func.max(ServiceRead.checked_at))),
            sources=service_ingest.configured_sources(settings)),
        projects=[IntegrationProject(
            project=IntegrationProjectRef(id=p.id, apex_id=p.apex_id, key=p.key, name=p.name),
            github=github_status(p, rows.get(p.id), now),
            services=services.get(p.id, []), feeds=feeds.get(p.id, [])) for p in projects])
