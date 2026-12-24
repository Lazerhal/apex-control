"""The Reuse page: the shared component and reuse registry (reusable_assets), and Oracle's
reuse suggestions.

The registry holds code, components, prompts and the like that one project has and others can
use. Hunter keeps it from the page for now; Oracle's registry work (Stage 5) seeds and checks it
later. Suggestions are Oracle's open findings of type reuse-suggestion, so the list is empty until
Oracle writes some.
"""
import uuid
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.routers.findings import SEVERITY_ORDER, _live_findings
from src.api.routers.integrations import web_link
from src.api.schemas import (
    FINDING_CLOSED_STATUSES, MessageResponse, ReuseAssetCreate, ReuseAssetItem, ReuseAssetUpdate, ReuseResponse,
    TaskBoardProject,
)
from src.db.models import Project, Recommendation, ReusableAsset
from src.db.session import get_db
from src.events import emit
from src.github_ingest import repo_name

router = APIRouter(prefix="/api/reuse", tags=["reuse"])

SUGGESTION_TYPE = "reuse-suggestion"
SUGGESTION_LIMIT = 100


def _ref(p: Project) -> TaskBoardProject:
    return TaskBoardProject(id=p.id, apex_id=p.apex_id, key=p.key, name=p.name)


def repo_url(repo_path: str | None, source: Project | None) -> str | None:
    """Where the page links an entry to: repo_path itself when it is a web address, else that
    path in the source project's GitHub repo. None when neither works."""
    if not repo_path:
        return None
    if link := web_link(repo_path):
        return link
    if source is None or source.deleted_at is not None or not source.github_repo:
        return None
    repo = repo_name(source.github_repo)
    if repo is None:
        return None
    path = repo_path.strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    parts = [part for part in path.split("/") if part]
    # A path that climbs out of the repo, or names nothing, gets no link
    if not parts or any(part in (".", "..") for part in parts) or ":" in parts[0]:
        return None
    branch = (source.primary_branch or "").strip() or "HEAD"
    return (f"https://github.com/{repo}/blob/{quote(branch, safe='')}/"
            + "/".join(quote(part, safe="") for part in parts))


async def _live_projects(db: AsyncSession, ids) -> dict[uuid.UUID, Project]:
    ids = {i for i in ids if i is not None}
    if not ids:
        return {}
    rows = (await db.execute(select(Project).where(Project.id.in_(ids),
                                                   Project.deleted_at.is_(None)))).scalars()
    return {p.id: p for p in rows}


async def _by_keys(db: AsyncSession, keys: list[str]) -> list[Project]:
    """The live projects with these keys, in the same order; 422 naming any key that has none."""
    if not keys:
        return []
    found = {p.key: p for p in (await db.execute(
        select(Project).where(Project.key.in_(keys), Project.deleted_at.is_(None)))).scalars()}
    missing = [k for k in keys if k not in found]
    if missing:
        raise HTTPException(status_code=422,
                            detail="No live project with key " + ", ".join(missing))
    return [found[k] for k in keys]


def _item(asset: ReusableAsset, projects: dict[uuid.UUID, Project]) -> ReuseAssetItem:
    source = projects.get(asset.source_project_id)
    used = [projects[i] for i in (asset.used_by_projects or []) if i in projects]
    return ReuseAssetItem(
        id=asset.id, name=asset.name, type=asset.type, description=asset.description,
        source_project=_ref(source) if source else None, repo_path=asset.repo_path,
        repo_url=repo_url(asset.repo_path, source),
        used_by=[_ref(p) for p in used],
        used_by_gone=len(asset.used_by_projects or []) - len(used),
        tags=list(asset.tags or []), quality_score=asset.quality_score,
        last_validated=asset.last_validated, created_at=asset.created_at,
        updated_at=asset.updated_at)


async def _items(db: AsyncSession, assets: list[ReusableAsset]) -> list[ReuseAssetItem]:
    ids = set()
    for a in assets:
        ids.add(a.source_project_id)
        ids.update(a.used_by_projects or [])
    projects = await _live_projects(db, ids)
    return [_item(a, projects) for a in assets]


@router.get("", response_model=ReuseResponse)
async def list_reuse(db: AsyncSession = Depends(get_db)):
    """Every registry entry by name, and Oracle's open reuse suggestions, most severe first."""
    assets = (await db.execute(select(ReusableAsset).order_by(
        func.lower(ReusableAsset.name), ReusableAsset.id))).scalars().all()
    rank = case({name: n for n, name in enumerate(SEVERITY_ORDER)},
                value=Recommendation.severity, else_=len(SEVERITY_ORDER))
    suggestions = (await db.execute(
        _live_findings().where(
            Recommendation.type == SUGGESTION_TYPE,
            Recommendation.status.is_(None)
            | Recommendation.status.not_in(FINDING_CLOSED_STATUSES))
        .order_by(rank, Recommendation.generated_at.desc().nulls_last(),
                  Recommendation.created_at.desc(), Recommendation.id)
        .limit(SUGGESTION_LIMIT))).scalars().all()
    return ReuseResponse(assets=await _items(db, assets), suggestions=suggestions)


@router.post("", response_model=ReuseAssetItem, status_code=201)
async def create_asset(data: ReuseAssetCreate, db: AsyncSession = Depends(get_db)):
    source = (await _by_keys(db, [data.source_project]))[0] if data.source_project else None
    used = await _by_keys(db, data.used_by)
    asset = ReusableAsset(
        name=data.name, type=data.type, description=data.description,
        source_project_id=source.id if source else None, repo_path=data.repo_path,
        used_by_projects=[p.id for p in used], tags=data.tags,
        quality_score=data.quality_score, last_validated=data.last_validated)
    db.add(asset)
    await db.commit()
    await db.refresh(asset)
    await emit("reuse.asset.created", "api", module="oracle",
               project_id=source.id if source else None,
               payload={"asset_id": str(asset.id), "type": asset.type})
    return (await _items(db, [asset]))[0]


@router.patch("/{asset_id}", response_model=ReuseAssetItem)
async def update_asset(asset_id: uuid.UUID, data: ReuseAssetUpdate,
                       db: AsyncSession = Depends(get_db)):
    """Changes only the fields sent. source_project, repo_path, quality_score and
    last_validated may be set to null to clear them."""
    asset = await db.get(ReusableAsset, asset_id, with_for_update=True)
    if asset is None:
        raise HTTPException(status_code=404, detail="Registry entry not found")
    sent = data.model_fields_set
    for field in ("name", "type", "description", "repo_path", "tags", "quality_score",
                  "last_validated"):
        if field in sent:
            setattr(asset, field, getattr(data, field))
    if "source_project" in sent:
        source = (await _by_keys(db, [data.source_project]))[0] if data.source_project else None
        asset.source_project_id = source.id if source else None
    if "used_by" in sent:
        named = [p.id for p in await _by_keys(db, data.used_by)]
        # Projects in the list that no key can name (keyless or deleted) are kept
        current = await _live_projects(db, asset.used_by_projects or [])
        unnamed = [i for i in (asset.used_by_projects or [])
                   if i not in current or not current[i].key]
        asset.used_by_projects = named + [i for i in unnamed if i not in named]
    await db.commit()
    await db.refresh(asset)
    await emit("reuse.asset.updated", "api", module="oracle", project_id=asset.source_project_id,
               payload={"asset_id": str(asset.id), "fields": sorted(sent)})
    return (await _items(db, [asset]))[0]


@router.delete("/{asset_id}", response_model=MessageResponse)
async def delete_asset(asset_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    asset = await db.get(ReusableAsset, asset_id, with_for_update=True)
    if asset is None:
        raise HTTPException(status_code=404, detail="Registry entry not found")
    source_id = asset.source_project_id
    await db.delete(asset)
    await db.commit()
    await emit("reuse.asset.deleted", "api", module="oracle", project_id=source_id,
               payload={"asset_id": str(asset_id)})
    return {"message": "Registry entry deleted"}
