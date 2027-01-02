"""Filing a change request for Forge: /forge and the dashboard (src/api/routers/change_requests.py), and an
idea's first build (src/first_build.py)."""
import uuid

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import ChangeRequest, Project
from src.events import emit


def number_taken(error: IntegrityError) -> bool:
    """Whether another request got the same number at the same moment."""
    return any(name in str(error.orig) for name in ("uq_change_requests_project_number",
                                                    "change_requests_key_key"))


async def add(db: AsyncSession, project: Project, text: str, model: str, requested_by: str) -> ChangeRequest:
    """A new request, queued under the project's next number. project must be locked, so that two can't
    pick the same number. The caller commits, and then calls created()."""
    # Counting this key's earlier requests too keeps numbers unique if a key moves to a project
    prefix = f"{project.key}-"
    last = await db.scalar(
        select(func.max(ChangeRequest.number))
        .where(or_(ChangeRequest.project_id == project.id,
                   func.left(ChangeRequest.key, len(prefix)) == prefix)))
    number = (last or 0) + 1
    cr = ChangeRequest(id=uuid.uuid4(), key=f"{prefix}{number}", number=number, project_id=project.id,
                       requested_by=requested_by[:100], text=text, model=model)
    db.add(cr)
    return cr


async def created(cr: ChangeRequest) -> None:
    await emit("change_request.created", "api", module="forge", project_id=cr.project_id,
               actor=cr.requested_by[:50],
               payload={"change_request_id": str(cr.id), "key": cr.key, "model": cr.model, "to": cr.status})
