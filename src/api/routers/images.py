"""Image generation: ask for images, see them, download them, delete them. All of it is in
src/images.py. Other parts of APEX use the same routes with their key, or src.images.get_maker()."""
import asyncio
import re
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src import images
from src.api.image_schemas import ImageItem, ImageList, ImageRequest
from src.api.schemas import MessageResponse, ProjectKeyRef, TaskBoardProject
from src.auth import get_current_user_or_bot
from src.config import get_settings
from src.db.models import Project
from src.db.session import get_db
from src.images import Maker, Picture, get_maker

router = APIRouter(prefix="/api/images", tags=["images"])


async def _items(db: AsyncSession, maker: Maker, pictures: list[Picture]) -> list[ImageItem]:
    """With their projects. A deleted project's images stay, without the project."""
    ids = {uuid.UUID(p.project_id) for p in pictures if p.project_id}
    projects = {str(p.id): TaskBoardProject.model_validate(p) for p in (await db.scalars(
        select(Project).where(Project.id.in_(ids), Project.deleted_at.is_(None)))).all()} if ids else {}
    return [ImageItem(
        id=p.id, created_at=p.created_at, project=projects.get(p.project_id), prompt=p.prompt,
        shape=p.shape, width=p.size[0], height=p.size[1], seed=p.seed, status=maker.status_of(p), error=p.error,
        made_at=p.made_at, seconds=p.seconds, model=p.model, requested_by=p.requested_by)
        for p in pictures]


async def _project_id(db: AsyncSession, key: str) -> str:
    found = await db.scalar(select(Project.id).where(Project.key == key, Project.deleted_at.is_(None)))
    if found is None:
        raise HTTPException(status_code=404, detail=f"No project with key {key}")
    return str(found)


async def _get(maker: Maker, image_id: uuid.UUID) -> Picture:
    picture = await asyncio.to_thread(maker.store.get, str(image_id))
    if picture is None:
        raise HTTPException(status_code=404, detail="Image not found")
    return picture


@router.get("", response_model=ImageList)
async def list_images(project: ProjectKeyRef | None = None, limit: int = Query(24, ge=1, le=1000),
                      db: AsyncSession = Depends(get_db), maker: Maker = Depends(get_maker)):
    """The newest first. `project` is a live project's key."""
    project_id = await _project_id(db, project) if project else None
    everything = await asyncio.to_thread(maker.store.all)
    waiting = sum(p.status in (images.WAITING, images.MAKING) for p in everything)
    found = [p for p in everything if project_id is None or p.project_id == project_id]
    return ImageList(on=get_settings().image_generation, waiting=waiting,
                     why_waiting=maker.why_waiting() if waiting else None, total=len(found),
                     stored_bytes=await asyncio.to_thread(maker.store.bytes_used),
                     images=await _items(db, maker, found[:limit]))


@router.post("", response_model=list[ImageItem], status_code=status.HTTP_201_CREATED)
async def ask_for_images(data: ImageRequest, db: AsyncSession = Depends(get_db),
                         user: dict = Depends(get_current_user_or_bot),
                         maker: Maker = Depends(get_maker)):
    """Puts images in the queue and answers at once. Each is made once the GPU is free for it:
    GET /api/images/{id} says when its status is made, and /file then gives it."""
    if not get_settings().image_generation:
        raise HTTPException(status_code=503, detail=images.OFF)
    project_id = await _project_id(db, data.project) if data.project else None
    try:
        asked = await maker.request(data.prompt, data.shape, data.count, str(user.get("sub") or "unknown"),
                                    project_id, data.seed)
    except images.ImageProblem as e:
        raise HTTPException(status_code=409, detail=str(e)) from None
    return await _items(db, maker, asked)


@router.get("/{image_id}", response_model=ImageItem)
async def get_image(image_id: uuid.UUID, db: AsyncSession = Depends(get_db),
                    maker: Maker = Depends(get_maker)):
    return (await _items(db, maker, [await _get(maker, image_id)]))[0]


@router.get("/{image_id}/file", response_class=Response,
            responses={200: {"content": {"image/png": {}}}})
async def get_file(image_id: uuid.UUID, small: bool = False, maker: Maker = Depends(get_maker)):
    """The PNG, or its small copy. It holds the picture alone: not the prompt, nor that it was generated."""
    picture = await _get(maker, image_id)
    # Made, not only there: a full disk can keep the picture and lose the word that it was made
    data = await asyncio.to_thread(maker.store.image, picture.id, small) if picture.status == images.MADE else None
    if data is None:
        raise HTTPException(status_code=404, detail="This image isn't made yet")
    # A few words of the prompt, in letters that are safe in a file's name and in a header
    words = "-".join(re.findall(r"[a-z0-9]+", picture.prompt.lower())[:6])[:60] or "image"
    return Response(data, media_type="image/png", headers={
        "Content-Disposition": f'inline; filename="{words}-{image_id.hex[:6]}.png"',
        # Kept nowhere: one that was deleted is gone, and it takes a sign-in each time
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


@router.delete("/{image_id}", response_model=MessageResponse)
async def delete_image(image_id: uuid.UUID, maker: Maker = Depends(get_maker)):
    """For good. One that still waits is not made, and one being made is stopped."""
    if not await maker.delete(str(image_id)):
        raise HTTPException(status_code=404, detail="Image not found")
    return {"message": "Image deleted"}
