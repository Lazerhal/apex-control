"""The CEO role: what to do next, from what Oracle already worked out."""
from sqlalchemy.ext.asyncio import AsyncSession

from src.ventures.base import Line, Role

MOST = 3  # of Oracle's findings


async def view(db: AsyncSession) -> list[Line]:
    from src import daily_findings, weekly_review
    from src.api.schemas import FINDING_CLOSED_STATUSES
    lines = []
    if (daily := await daily_findings.newest(db)) is None:
        lines.append(Line(text="Oracle has made no daily list yet.", page="/dashboard/findings"))
    else:
        day = f"{daily.day:%b} {daily.day.day}"
        waiting = [p for p in daily.picks if p.status not in FINDING_CLOSED_STATUSES]
        lines += [Line(text=f"{p.project.key or p.project.name}: {p.title} (Oracle, {day})", tone="attention",
                       page="/dashboard/findings") for p in waiting[:MOST]]
        if not waiting:
            lines.append(Line(text=f"Nothing waits on Oracle's list of {day}.", page="/dashboard/findings"))
        elif len(waiting) > MOST:
            lines.append(Line(text=f"{len(waiting) - MOST} more on Oracle's list.", page="/dashboard/findings"))
    for review in await weekly_review.reviews(db, 1):
        lines.append(Line(text=f"Last weekly review: {review.headline.text}", page="/dashboard/reports"))
    return lines


CEO = Role(
    id="ceo", name="CEO", title="Direction", who="Oracle",
    about="What matters most now, from Oracle's findings and weekly review.",
    approvals=("oracle", "idea"), view=view)
