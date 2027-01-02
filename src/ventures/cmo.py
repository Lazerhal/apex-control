"""The CMO role: marketing. It suggests how a live project could be promoted (promotion.py), and drafts
newsletter issues, which go into Listmonk as drafts once approved (newsletter.py)."""
from sqlalchemy.ext.asyncio import AsyncSession

from src.ventures.base import Line, Role


async def view(db: AsyncSession) -> list[Line]:
    from src.ventures import newsletter, promotion  # they file drafts, which needs the list of roles
    return [*await promotion.last_look(db), *await newsletter.last_look(db)]


CMO = Role(
    id="cmo", name="CMO", title="Marketing", who="Scout and the local model",
    about="Drafts what you could say about a live project, and where, and the newsletter of one with a list.",
    kinds={"post": "Social post", "community": "Community post", "email": "Email to a partner",
           "listing": "Directory listing", "newsletter": "Newsletter issue"},
    after_kind={"newsletter": "Approved, APEX puts it in Listmonk as a draft campaign within a few minutes. "
                              "APEX starts and sends nothing: that is your click in Listmonk."},
    # An outreach request that is no draft (filed through the API) still has to show somewhere
    approvals=("outreach",), view=view)
