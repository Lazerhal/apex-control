"""The Integrations page: each live project's connected services and its GitHub repo. Read only.

Services come from the project's docs (docs/integrations.md, the services table). The GitHub part
is what Sentinel's GitHub ingestor (src/github_ingest.py) last read into repo_activity.
"""
from datetime import datetime, timezone
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.schemas import (
    GithubCommit, GithubIngestInfo, GithubPullRequest, GithubStatus, IntegrationProject,
    IntegrationProjectRef, IntegrationService, IntegrationsResponse)
from src.config import get_settings
from src.db.models import Project, RepoActivity, Service
from src.db.session import get_db
from src.github_ingest import CI_STATES, COMMITS_PAGE, INTERVAL_MINUTES, STALE_AFTER, repo_name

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


@router.get("", response_model=IntegrationsResponse)
async def list_integrations(db: AsyncSession = Depends(get_db)):
    """Every live project, by key (projects without one last), with its services and GitHub."""
    now = datetime.now(timezone.utc)
    projects = (await db.execute(
        select(Project).where(Project.deleted_at.is_(None))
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
    return IntegrationsResponse(
        github_ingest=GithubIngestInfo(enabled=get_settings().github_ingest,
                                       interval_minutes=INTERVAL_MINUTES, last_checked_at=last),
        projects=[IntegrationProject(
            project=IntegrationProjectRef(id=p.id, apex_id=p.apex_id, key=p.key, name=p.name),
            github=github_status(p, rows.get(p.id), now),
            services=services.get(p.id, [])) for p in projects])
