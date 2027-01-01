"""Which kinds of work the models on this PC do as well as Claude, from the sample jobs the nightly
GPU backlog runs (src/gpu_backlog). Read only: nothing here moves a job or asks a model."""
from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.gpu_backlog_schemas import ClaudeLimits, LocalModelMark, LocalWorkResponse, WorkKind
from src.config import get_settings
from src.db.session import get_db
from src.gpu_backlog import bench, claude, run
from src.ledger.register import MONTH_DAYS

router = APIRouter(prefix="/api/costs/local-work", tags=["costs"])


def kind_row(result: bench.TypeResult) -> WorkKind:
    job, use = result.job, result.use
    return WorkKind(
        key=job.key, name=job.name, about=job.about, note=job.note, samples=len(job.samples),
        summary=bench.in_words(result), money=bench.money_words(result),
        models=[LocalModelMark(**vars(m)) for m in result.models],
        claude_mark=result.claude_mark, claude_right=result.claude_right,
        claude_answers=result.claude_answers, runs_here=use.here, runs_elsewhere=use.elsewhere,
        paid_usd=round(use.paid_usd, 6), on_claude_usd=round(use.on_claude_usd, 6))


@router.get("", response_model=LocalWorkResponse)
async def get_local_work(db: AsyncSession = Depends(get_db)):
    settings = get_settings()
    now = datetime.now(ZoneInfo(settings.apex_timezone))
    try:
        tonight, total = map(float, await claude.spent(db, now))
    except claude.LimitReached:
        tonight = total = None
    last_at, last = run.last or (None, run.Round())
    return LocalWorkResponse(
        on=settings.gpu_backlog, hours=settings.gpu_backlog_hours, days=MONTH_DAYS,
        rounds=bench.ROUNDS, last_at=last_at, last_done=last.done, last_stopped=last.stopped,
        last_notes=last.notes,
        claude=ClaudeLimits(
            on=settings.gpu_backlog_claude, model=claude.MODEL, tonight_usd=tonight, total_usd=total,
            night_limit_usd=settings.gpu_backlog_claude_night_usd,
            total_limit_usd=settings.gpu_backlog_claude_total_usd),
        kinds=[kind_row(r) for r in await bench.results(db, now)])
