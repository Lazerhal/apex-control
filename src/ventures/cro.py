"""The CRO role: sales, for the machine shop. It drafts a message when Hunter asks for one (shop.py)
and starts none by itself."""
from sqlalchemy.ext.asyncio import AsyncSession

from src.ventures.base import Line, Role
from src.ventures.shop_kinds import NAMES

PAGE = "/dashboard/ventures#shop"


async def view(db: AsyncSession) -> list[Line]:
    """What anyone signed in may read: nothing of the shop, and nobody's name."""
    from src.ventures import shop  # it files drafts, which needs the list of roles
    try:
        gaps = shop.missing(shop.load_facts())
    except shop.FactsUnreadable as e:
        return [Line(text=str(e), tone="attention")]
    lines = [Line(text="The shop's facts are written down.")]
    if len(gaps) == len(shop.LABELS):
        lines = [Line(text="Write down the shop's facts first, so that a draft can use them.", tone="attention",
                      page=PAGE)]
    elif gaps:
        lines = [Line(text=f"Not written down yet: {', '.join(gaps)}.", tone="attention", page=PAGE)]
    if writing := sum(job.problem is None for job in shop.jobs()):
        lines.append(Line(text=f"{writing} draft{'' if writing == 1 else 's'} being written now."))
    return lines


CRO = Role(
    id="cro", name="CRO", title="Sales", who="the local model",
    about="Drafts messages to the machine shop's leads and customers, one at a time, when you ask.",
    kinds=NAMES, view=view, private=True)
