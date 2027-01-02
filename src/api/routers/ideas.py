from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from src import approval_rules, approvals, idea_build, idea_intake
from src.api.routers.approvals import owner
from src.auth import get_current_user_or_bot
from src.db.session import get_db
from src.db.models import Idea
from src.api.schemas import IdeaBuildFiled, IdeaCreate, IdeaDetail, IdeaResponse, SafeText
from src.events import emit
import uuid

router = APIRouter(prefix="/api/ideas", tags=["ideas"])

@router.get("", response_model=list[IdeaResponse])
async def list_ideas(status: SafeText | None = None, db: AsyncSession = Depends(get_db)):
    query = select(Idea).where(Idea.deleted_at.is_(None))
    if status:
        query = query.where(Idea.status == status)
    result = await db.execute(query.order_by(Idea.created_at.desc()))
    return result.scalars().all()

@router.post("", response_model=IdeaResponse, status_code=status.HTTP_201_CREATED)
async def create_idea(data: IdeaCreate, db: AsyncSession = Depends(get_db)):
    idea = Idea(**data.model_dump(exclude={"ask"}),
                clarification_state=idea_intake.begin() if data.ask else {})
    db.add(idea)
    await db.commit()
    await db.refresh(idea)
    await emit("idea.created", "api", module="core",
               payload={"idea_id": str(idea.id), "title": idea.title, "idea_source": idea.source})
    return idea

@router.get("/{idea_id}", response_model=IdeaDetail)
async def get_idea(idea_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Idea).where(Idea.id == idea_id, Idea.deleted_at.is_(None)))
    idea = result.scalar_one_or_none()
    if not idea:
        raise HTTPException(status_code=404, detail="Idea not found")
    return idea


@router.post("/{idea_id}/build", response_model=IdeaBuildFiled, status_code=status.HTTP_201_CREATED)
async def build_idea(idea_id: uuid.UUID, request: Request,
                     user: dict = Depends(get_current_user_or_bot),
                     db: AsyncSession = Depends(get_db)):
    """/build: files the idea's spec request (idea.to_spec, L2: Hunter approves it); the
    idea-specs job drafts the spec on the local model once it is approved (src/idea_build.py).
    409 when the idea has a spec, or a request for one waits or is under way."""
    result = await db.execute(select(Idea).where(Idea.id == idea_id, Idea.deleted_at.is_(None))
                              .with_for_update())
    idea = result.scalar_one_or_none()
    if not idea:
        raise HTTPException(status_code=404, detail="Idea not found")
    try:
        owner(request, user)
        automatic, who = True, "hunter"
    except HTTPException:
        # Only Hunter's own request (the dashboard, or Austin with its own key) may be approved
        # at once once the type is L4; anyone else's waits for his OK whatever its level
        automatic, who = False, str(user.get("sub") or "unknown")[:100]
    before = idea.status
    try:
        req = await idea_build.request_spec(db, idea, requested_by=who, automatic=automatic)
    except (idea_build.BuildRefused, approvals.Refused) as e:
        raise HTTPException(status_code=e.status, detail=e.detail) from None
    if idea.status != before:  # out of the backlog
        await emit("idea.moved", "api", module="core", actor=who[:50],
                   payload={"idea_id": str(idea_id), "from": before, "to": idea.status})
    return IdeaBuildFiled(key=approval_rules.key(req.number), level=req.level, status=req.status,
                          idea_ref=idea_build.ref(idea_id))
