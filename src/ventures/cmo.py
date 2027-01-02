"""The CMO role: marketing. For now it suggests how a live project could be promoted (promotion.py)."""
from sqlalchemy.ext.asyncio import AsyncSession

from src.ventures.base import Line, Role


async def view(db: AsyncSession) -> list[Line]:
    from src.ventures import promotion  # it files drafts, which needs the list of roles
    return await promotion.last_look(db)


CMO = Role(
    id="cmo", name="CMO", title="Marketing", who="Scout and the local model",
    about="Drafts what you could say about a live project, and where.",
    kinds={"post": "Social post", "community": "Community post", "email": "Email to a partner",
           "listing": "Directory listing"},
    # An outreach request that is no draft (filed through the API) still has to show somewhere
    approvals=("outreach",), view=view)
