"""Idea intake: Austin's questions about an idea, and what Hunter answers (src/idea_intake.py).

Austin's bot drives it: it polls GET /api/ideas/intake/due for what to do next (have an idea read,
send a question, send the summary) and says when a message went out, so nothing is lost or asked
twice when the bot or the API restarts. Every change is made with the idea's row locked.
"""
import uuid

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field, field_validator, model_validator
from sqlalchemy import String, and_, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src import gpu_broker, idea_build, idea_intake as intake, llm
from src.api.schemas import IdeaIntake, IntakeDue, IntakeReplied, IntakeSet, RequestModel
from src.config import get_settings
from src.db.models import Idea
from src.db.session import get_db
from src.events import emit

router = APIRouter(prefix="/api/ideas", tags=["ideas"])


class Reply(RequestModel):
    """Hunter's reply to one of Austin's questions, which shows the idea's ref and its number."""
    ref: str = Field(pattern=r"^[0-9a-f]{6}$")
    number: int = Field(ge=1, le=1_000)
    text: str = Field(min_length=1, max_length=intake.MAX_ANSWER_CHARS)
    # Its id in Telegram: a memo that took long never replaces what he sent after it
    message: int | None = Field(default=None, ge=1)

    @field_validator("text")
    @classmethod
    def not_blank(cls, value):
        if not value.strip():
            raise ValueError("cannot be blank")
        return value.strip()


class SetField(RequestModel):
    field: str = Field(pattern=f"^({'|'.join(intake.BY_NAME)})$")
    value: str = Field(min_length=1, max_length=intake.MAX_ANSWER_CHARS)
    message: int | None = Field(default=None, ge=1)

    @field_validator("value")
    @classmethod
    def not_blank(cls, value):
        if not value.strip():
            raise ValueError("cannot be blank")
        return value.strip()


class Sent(RequestModel):
    # The question that went out, or the round of the summary that did
    number: int | None = Field(default=None, ge=1, le=1_000)
    round: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def one_of_them(self):
        if (self.number is None) == (self.round is None):
            raise ValueError("give number or round")
        return self


def get_reader() -> llm.RoutedModel:
    return llm.RoutedModel("local", get_settings().litellm_apex_key,
                           max_tokens=intake.READ_TOKENS, gpu_kind=gpu_broker.INTERACTIVE,
                           gpu_wait=intake.GPU_WAIT_SECONDS, gpu_stop_on_hold=True)


async def _locked(db: AsyncSession, idea_id: uuid.UUID) -> Idea:
    idea = (await db.execute(select(Idea).where(Idea.id == idea_id, Idea.deleted_at.is_(None))
                             .with_for_update().execution_options(populate_existing=True)
                             )).scalar_one_or_none()
    if idea is None:
        raise HTTPException(status_code=404, detail="Idea not found")
    return idea


def _refuse(idea: Idea, why: str):
    raise HTTPException(status_code=409, detail=f"{idea_build.ref(idea.id)}: {why}")


def _not_moved_on(idea: Idea) -> None:
    if idea.status in intake.MOVED_ON:
        _refuse(idea, f"the idea is {idea.status}")


async def _keep(db: AsyncSession, idea: Idea, state: dict) -> None:
    """Saves the state and unlocks the idea, which must be locked. The event says that the intake ended, never what was
    said."""
    before = intake.state_of(idea)  # None: one field set by hand, no questions
    ended = state["status"] == intake.DONE and before is not None and before["status"] != intake.DONE
    # What other parts of APEX keep there (a spec's versions) stays as it is
    kept = idea.clarification_state if isinstance(idea.clarification_state, dict) else {}
    idea.clarification_state = {**kept, **state}
    idea_id = idea.id
    await db.commit()
    if ended:
        await emit("idea.intake_done", "api", module="core", payload={
            "idea_id": str(idea_id), "stopped": state["stopped"],
            "said": sum(intake.said(state, f.name) for f in intake.FIELDS)})


@router.get("/intake/due", response_model=list[IntakeDue])
async def due(db: AsyncSession = Depends(get_db)):
    """What Austin does next for each idea, oldest idea first: read it (POST .../intake/read), or
    send its open question or its summary. Nothing for an idea that waits for Hunter's answer."""
    status = Idea.clarification_state["status"].astext
    rows = await db.execute(
        select(Idea).where(
            Idea.deleted_at.is_(None), func.coalesce(Idea.status, "new").not_in(intake.MOVED_ON),
            or_(status.in_((intake.TO_READ, intake.ASKING, intake.TO_FINISH)),
                and_(status == intake.DONE, Idea.clarification_state["told"].astext == "false")))
        .order_by(Idea.created_at, Idea.id))
    found = []
    for idea in rows.scalars():
        state = intake.state_of(idea)
        number = intake.open_question(state)
        if state["status"] in (intake.TO_READ, intake.TO_FINISH):
            what = "read"
        elif state["status"] == intake.DONE:
            what = "summary"
        elif number and not intake.asked(state)[number - 1]["sent"]:
            what = "question"
        else:
            continue
        found.append(IntakeDue(what=what, idea_id=idea.id, ref=idea_build.ref(idea.id),
                               title=idea.title, intake=intake.view(state),
                               round=state["round"] if what == "summary" else None,
                               has_spec=bool(idea.structured_description)))
    return found


@router.post("/intake/reply", response_model=IntakeReplied)
async def reply(data: Reply, db: AsyncSession = Depends(get_db)):
    """An answer, skip or stop. Safe to send again: the same answer twice changes nothing."""
    ids = (await db.execute(
        select(Idea.id).where(Idea.deleted_at.is_(None),
                              cast(Idea.id, String).like(data.ref + "%"),
                              Idea.clarification_state["questions"][data.number - 1].astext
                              .is_not(None)))).scalars().all()
    if not ids:
        raise HTTPException(status_code=404, detail=f"No question {data.number} for the idea {data.ref}")
    if len(ids) > 1:
        raise HTTPException(status_code=409, detail=f"More than one idea starts with {data.ref}")
    idea = await _locked(db, ids[0])
    _not_moved_on(idea)
    state = intake.state_of(idea)
    try:
        result = intake.reply(state, data.number, data.text, data.message)
    except intake.IntakeRefused as e:
        _refuse(idea, str(e))
    title = idea.title
    await _keep(db, idea, state)
    return IntakeReplied(ref=data.ref, title=title, what=result.what, label=result.label,
                         was=result.was, last=result.last)


@router.post("/{idea_id}/intake/read", response_model=IdeaIntake)
async def read(idea_id: uuid.UUID, db: AsyncSession = Depends(get_db),
               model: llm.RoutedModel = Depends(get_reader)):
    """Has the local model read the idea, then asks about what is missing, or finishes. Can take
    some minutes. With no local model the fixed questions are asked."""
    idea = await _locked(db, idea_id)
    state = intake.state_of(idea)
    if state is None or state["status"] not in (intake.TO_READ, intake.TO_FINISH):
        _refuse(idea, "there is nothing to read")
    step, text, own = state["status"], intake.text_of(idea), intake.own_words(idea)
    await db.commit()  # no lock and no connection held while the model works
    reading = await intake.read(model, text, own)
    idea = await _locked(db, idea_id)
    state = intake.state_of(idea)
    if state is not None and state["status"] == step:  # else he stopped it meanwhile
        # He may have changed an answer meanwhile, which the model quoted from
        now = intake.own_words(idea)
        intake.apply_reading(state, intake.still_said(reading, now), changed=now != own)
        await _keep(db, idea, state)
    return intake.view(state)


@router.post("/{idea_id}/intake/sent", response_model=IdeaIntake)
async def sent(idea_id: uuid.UUID, data: Sent, db: AsyncSession = Depends(get_db)):
    """Austin sent the question, or the summary: it is not sent again. The word that an earlier
    round's summary went out says nothing about this one's."""
    idea = await _locked(db, idea_id)
    state = intake.state_of(idea)
    if state is None or (data.number or 0) > len(intake.asked(state)):
        _refuse(idea, "that question isn't known")
    if data.number is None:
        state["told"] = state["told"] or data.round == state["round"]
    else:
        intake.asked(state)[data.number - 1]["sent"] = True
    await _keep(db, idea, state)
    return intake.view(state)


@router.post("/{idea_id}/intake/ask", response_model=IdeaIntake)
async def ask(idea_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """/idea <ref> ask: questions about what Hunter has said nothing about yet."""
    idea = await _locked(db, idea_id)
    _not_moved_on(idea)
    try:
        state = intake.ask_again(intake.state_of(idea))
    except intake.IntakeRefused as e:
        _refuse(idea, str(e))
    await _keep(db, idea, state)
    return intake.view(state)


@router.post("/{idea_id}/intake/stop", response_model=IdeaIntake)
async def stop(idea_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """/idea <ref> stop: no more questions about it."""
    idea = await _locked(db, idea_id)
    state = intake.state_of(idea)
    if state is None:
        _refuse(idea, "no questions are open for it")
    try:
        intake.stop(state)
    except intake.IntakeRefused as e:
        _refuse(idea, str(e))
    await _keep(db, idea, state)
    return intake.view(state)


@router.post("/{idea_id}/intake/field", response_model=IntakeSet)
async def set_field(idea_id: uuid.UUID, data: SetField, db: AsyncSession = Depends(get_db)):
    """/idea <ref> <word> <text>: one field in Hunter's own words, in place of what it held."""
    idea = await _locked(db, idea_id)
    _not_moved_on(idea)
    state, was = intake.set_field(intake.state_of(idea), data.field, data.value, data.message)
    await _keep(db, idea, state)
    return IntakeSet(intake=intake.view(state), was=was)
