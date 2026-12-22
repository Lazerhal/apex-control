"""The Machine page's data: the latest readings, their history, alerts, and readings sent in by
the Windows side. How they are taken and kept: src/machine. Also the Windows agent (Morpheus):
whether APEX reaches it, and asking it for an action (src/machine/morpheus.py).
"""
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src import approval_rules, approvals
from src.api.routers.approvals import owner
from src.auth import get_current_user_bot_or_morpheus, get_current_user_or_bot
from src.api.schemas import (
    MachineAlertItem, MachineHistoryResponse, MachineNowResponse, MachinePoint, MachineReadingNow,
    MachineReadingsIn, MachineReadingsStored, MachineRuleItem, MachineSensor, MachineSeries,
    MachineModeIn, MachineModes, MachinePowerIn, MachineSourceState, MorpheusActionFiled,
    MorpheusActionIn, MorpheusStatus)
from src.db.models import MachineAlert
from src.db.session import get_db
from src.machine import alerts, modes, morpheus, store, windows
from src.machine.sensors import SOURCES, unit_of

router = APIRouter(prefix="/api/machine", tags=["machine"])
# The one route the Windows agent's own key opens (src/main.py includes it with that key)
agent_router = APIRouter(prefix="/api/machine", tags=["machine"])

# A source counts as connected with a reading this recent (they come once a minute)
CONNECTED_WITHIN = timedelta(minutes=5)
MAX_SENSORS = 20
MAX_HOURS = store.HOURLY_DAYS * 24


@router.get("/now", response_model=MachineNowResponse)
async def machine_now(db: AsyncSession = Depends(get_db)):
    """The newest reading of each sensor from the last day, whether each source is sending, and
    the open alerts."""
    latest = await store.latest(db)
    seen = await store.last_seen(db)
    moment = store.now()
    open_alerts = await db.scalars(select(MachineAlert).where(MachineAlert.ended_at.is_(None))
                                   .order_by(MachineAlert.started_at.desc()))
    return MachineNowResponse(
        sensors=[MachineReadingNow(sensor=r.sensor, value=r.value, unit=unit_of(r.sensor),
                                   source=r.source, taken_at=r.taken_at) for r in latest],
        sources=[MachineSourceState(
            source=source, last_seen=seen.get(source),
            connected=source in seen and moment - seen[source] <= CONNECTED_WITHIN)
            for source in SOURCES],
        alerts=list(open_alerts))


@router.get("/history", response_model=MachineHistoryResponse)
async def machine_history(sensor: list[MachineSensor] = Query(..., max_length=MAX_SENSORS),
                          hours: int = Query(24, ge=1, le=MAX_HOURS),
                          db: AsyncSession = Depends(get_db)):
    """Each sensor named (sensor=gpu0.temp_c&sensor=cpu.util_pct) over the last hours, as at most
    about 360 points of average, lowest and highest. Up to 7 days from every reading, beyond that
    from the hourly rows (up to 180 days)."""
    names = list(dict.fromkeys(sensor))
    step, resolution, points = await store.history(db, names, hours)
    return MachineHistoryResponse(
        hours=hours, step_seconds=step, resolution=resolution,
        series=[MachineSeries(sensor=name, unit=unit_of(name), points=[
            MachinePoint(start=start, avg=avg, min=low, max=high)
            for start, avg, low, high in points[name]]) for name in names])


@router.get("/alerts", response_model=list[MachineAlertItem])
async def machine_alerts(include_ended: bool = True, limit: int = Query(50, ge=1, le=500),
                         db: AsyncSession = Depends(get_db)):
    """Alerts, newest first: open ones and, unless include_ended is false, ended ones too (kept
    for 180 days)."""
    query = select(MachineAlert)
    if not include_ended:
        query = query.where(MachineAlert.ended_at.is_(None))
    return list(await db.scalars(
        query.order_by(MachineAlert.started_at.desc(), MachineAlert.id).limit(limit)))


@router.get("/rules", response_model=list[MachineRuleItem])
async def machine_rules():
    """The alert rules in force: when each starts and ends."""
    return alerts.rules_summary()


@router.get("/agent", response_model=MorpheusStatus)
async def agent_status():
    """Whether APEX reaches the Windows agent (Morpheus), and what it may ask it for."""
    return MorpheusStatus(**await morpheus.status(), actions=morpheus.ACTIONS)


@router.post("/actions", response_model=MorpheusActionFiled, status_code=201)
async def ask_agent(data: MorpheusActionIn, request: Request,
                    user: dict = Depends(get_current_user_or_bot),
                    db: AsyncSession = Depends(get_db)):
    """Asks the Windows agent for one action. It is filed as an approval request
    (machine.control, L2: Hunter approves it) and carried out within a minute of the approval.
    A value the agent's settings don't list (its /health choices) is refused here, 422, before
    anything is filed; while the agent doesn't answer, nothing is filed (503)."""
    if not morpheus.configured():
        raise HTTPException(status_code=409, detail="APEX_MORPHEUS_KEY is not set: the Windows "
                                                    "agent isn't set up")
    if data.action == "ups_status" and data.value is not None:
        raise HTTPException(status_code=422, detail="ups_status takes no value")
    if data.action != "ups_status" and data.value is None:
        raise HTTPException(status_code=422, detail=f"{data.action} needs a value")
    if (data.action == "display_timeout") != isinstance(data.value, int):
        raise HTTPException(status_code=422, detail="display_timeout takes minutes; the others "
                                                    "take a name")
    automatic, who = _requester(request, user)
    try:
        req = await morpheus.request(db, data.action, data.value, requested_by=who,
                                     why=(data.reason or "").strip(), automatic=automatic)
    except approvals.Refused as e:
        raise HTTPException(status_code=e.status, detail=e.detail) from None
    return MorpheusActionFiled(key=approval_rules.key(req.number), level=req.level,
                               status=req.status, outcome=req.outcome)


def _requester(request: Request, user: dict) -> tuple[bool, str]:
    """(whether an L4 request may be approved at once, who asked). Hunter and APEX itself may;
    anyone else's request waits for his OK whatever its level."""
    try:
        owner(request, user)
        return True, "hunter"
    except HTTPException:
        return user.get("type") == "bot", str(user.get("sub") or "unknown")[:100]


@router.get("/modes", response_model=MachineModes)
async def machine_modes(db: AsyncSession = Depends(get_db)):
    """The four machine modes and what each asks the Windows agent for, the mode last switched
    to, and a mode request still waiting."""
    return MachineModes(modes=[m.as_dict() for m in modes.MODES.values()],
                        **await morpheus.last_mode(db))


@router.post("/mode", response_model=MorpheusActionFiled, status_code=201)
async def ask_mode(data: MachineModeIn, request: Request,
                   user: dict = Depends(get_current_user_or_bot),
                   db: AsyncSession = Depends(get_db)):
    """Asks for a machine mode: one approval request (machine.mode, L2: Hunter approves it),
    carried out within a minute of the approval. A mode whose power plan or other value the
    agent's settings don't list is refused here, 422, before anything is filed; while the agent
    doesn't answer, nothing is filed (503)."""
    if not morpheus.configured():
        raise HTTPException(status_code=409, detail="APEX_MORPHEUS_KEY is not set: the Windows "
                                                    "agent isn't set up")
    mode = modes.MODES[data.mode]
    automatic, who = _requester(request, user)
    try:
        req = await morpheus.request_mode(db, mode, requested_by=who,
                                          why=(data.reason or "").strip(), automatic=automatic)
    except approvals.Refused as e:
        raise HTTPException(status_code=e.status, detail=e.detail) from None
    return MorpheusActionFiled(key=approval_rules.key(req.number), level=req.level,
                               status=req.status, outcome=req.outcome)


@router.post("/power", response_model=MorpheusActionFiled, status_code=201)
async def ask_power(data: MachinePowerIn, request: Request,
                    user: dict = Depends(get_current_user_or_bot),
                    db: AsyncSession = Depends(get_db)):
    """Asks to shut the PC down or restart it: one approval request (machine.shutdown or
    machine.reboot, L3: Hunter approves it, then confirms the code within 60 seconds), sent to
    the Windows agent at the morpheus-actions job's next round, never more than 5 minutes after
    the confirm; Windows then gives its notice. Refused here, before anything is
    filed, while the agent doesn't answer (503) or its settings don't turn the action on (422)."""
    if not morpheus.configured():
        raise HTTPException(status_code=409, detail="APEX_MORPHEUS_KEY is not set: the Windows "
                                                    "agent isn't set up")
    kind = {"shutdown": morpheus.SHUTDOWN_KIND, "reboot": morpheus.REBOOT_KIND}[data.action]
    _, who = _requester(request, user)
    try:
        req = await morpheus.request_power(db, kind, requested_by=who,
                                           why=(data.reason or "").strip())
    except approvals.Refused as e:
        raise HTTPException(status_code=e.status, detail=e.detail) from None
    return MorpheusActionFiled(key=approval_rules.key(req.number), level=req.level,
                               status=req.status, outcome=req.outcome)


@agent_router.post("/readings", response_model=MachineReadingsStored, status_code=201)
async def add_readings(data: MachineReadingsIn,
                       user: dict = Depends(get_current_user_bot_or_morpheus),
                       db: AsyncSession = Depends(get_db)):
    """Readings from the Windows side (Morpheus, with LibreHardwareMonitor): CPU and board
    temperatures, fans, and Windows' own CPU and memory figures. See src/machine/windows.py.
    Only with the agent's key (APEX_MORPHEUS_KEY) or the bot key, as X-Bot-Auth: readings can
    start alerts, so no dashboard login sends them."""
    if user.get("type") not in ("morpheus", "bot"):
        raise HTTPException(status_code=403, detail="Only the Windows agent sends readings, "
                                                    "with its key")
    try:
        readings = windows.readings_from([(r.sensor, r.value) for r in data.readings],
                                         data.taken_at, store.now())
    except windows.Rejected as e:
        raise HTTPException(status_code=422, detail=str(e))
    return MachineReadingsStored(stored=await store.save(db, readings))
