"""/build: the first step of the idea pipeline, an idea's spec, drafted after Hunter's OK.

/build <idea> files one approval request of type idea.to_spec (L2 in the master plan's "Approval
levels by action type" table: APEX prepares it and waits for Hunter's OK). Once he approves it,
the idea-specs job asks the local model on this PC (never an outside one: ideas can be private
business) for a short build spec, keeps it on the idea (structured_description), marks the idea
spec_ready and has Austin say so. The request's outcome is recorded, so idea.to_spec builds its
record like every other action type.

The steps after it (spec -> scaffolded repo, idea.scaffold, L3) come with the idea pipeline in
Stage 6 of the master plan; /build says so for an idea whose spec is ready.

While APEX is paused (/pause) no spec is drafted: the approved requests wait for /resume. While
the GPU is held (/gpu gaming or using) they wait too, and that round stops. A request the model
gives no spec for (an error, a timeout, an empty answer) is tried again in the next rounds, up to
MAX_TRIES tries; then it ends as failed, not counted against the type (the model, not the action,
failed), and Austin says so. An idea deleted, or moved on (NO_NEW_SPEC), before its spec is kept
ends its request the same way, and the idea is left as it is.
"""
import logging
import re
import uuid
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src import approval_rules as rules
from src import approvals, idea_intake
from src.config import get_settings
from src.db.models import ApprovalRequest, Idea
from src.events import emit

logger = logging.getLogger(__name__)

KIND = "idea.to_spec"
SPEC_READY = "spec_ready"
# Statuses of an idea that /build no longer files a spec request for
NO_NEW_SPEC = frozenset({SPEC_READY, "promoted", "archived", "rejected", "killed"})
REQUESTED_BY = "austin"
# Short enough to read in Telegram, long enough for a first spec
SPEC_TOKENS = 1500
MAX_SPEC_CHARS = 20_000
# How long one draft may wait for its turn on the GPU in a round, and how often it is tried
GPU_WAIT_SECONDS = 60
MAX_TRIES = 12
# Rounds a request may get no turn on the GPU (other work holds it) before it ends: a day of rounds
MAX_BUSY_ROUNDS = 288
# Specs drafted in one round: each can take a few minutes on the local model
PER_ROUND = 2
# Of the idea's text, what the model gets: its context (16,384 tokens) also holds the answer
RAW_CHARS = 8_000

SYSTEM = """You turn a raw product or project idea into a short build spec for its owner.
Write plain Markdown with exactly these sections, in this order:
## Problem
## Who it is for
## Core features for a first version
## Out of scope for now
## Technical approach
## Open questions
## First three steps
Keep it under 600 words. Use short bullet points. Say only what the idea supports; where it does \
not say, list the gap under Open questions instead of inventing an answer. Do not add a title."""


def ref(idea_id: uuid.UUID | str) -> str:
    """The short reference Austin shows for an idea: the first 6 characters of its id."""
    return str(idea_id).replace("-", "")[:6]


class BuildRefused(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


async def open_request(db: AsyncSession, idea_id: uuid.UUID) -> ApprovalRequest | None:
    """The idea's spec request that is still waiting for Hunter, or approved and not done."""
    waiting = ApprovalRequest.status.in_(tuple(rules.OPEN))
    not_done = (ApprovalRequest.status == "approved") & ApprovalRequest.outcome.is_(None)
    query = (select(ApprovalRequest)
             # An L1 request is a suggestion only, waiting or approved: APEX never drafts it, so
             # it holds up no new request (after /promote idea.to_spec)
             .where(ApprovalRequest.type == KIND, ApprovalRequest.level != "L1",
                    waiting | not_done,
                    ApprovalRequest.proposed_action["idea_id"].astext == str(idea_id))
             .order_by(ApprovalRequest.created_at.desc()).limit(1))
    return (await db.execute(query)).scalar_one_or_none()


async def request_spec(db: AsyncSession, idea: Idea, *, requested_by: str,
                       automatic: bool = True) -> ApprovalRequest:
    """Files the idea's spec request (idea.to_spec), unless it has a spec, or a request for one
    waits or is under way. idea must be locked, so two /build at once file one request."""
    if idea.status in NO_NEW_SPEC:
        detail = ("its spec is ready: /build " + ref(idea.id) + " shows it"
                  if idea.status == SPEC_READY else f"it is {idea.status}")
        raise BuildRefused(409, f"No spec request for {ref(idea.id)}: {detail}")
    if (pending := await open_request(db, idea.id)) is not None:
        what = ("is approved and waits for the local model (it runs every 5 minutes, not while "
                "APEX is paused or the GPU is held)" if pending.status == "approved"
                else "waits for your OK: /approve " + rules.key(pending.number))
        raise BuildRefused(409, f"The spec for {ref(idea.id)} {what}")
    # A waiting L1 request (filed while the type was L1) is replaced by this one, so they don't
    # pile up; held in this transaction with the idea's lock
    stale = (await db.execute(
        select(ApprovalRequest)
        .where(ApprovalRequest.type == KIND, ApprovalRequest.level == "L1",
               ApprovalRequest.status.in_(tuple(rules.OPEN)),
               ApprovalRequest.proposed_action["idea_id"].astext == str(idea.id))
        .with_for_update())).scalars().all()
    for old in stale:
        old.status, old.decided_by, old.responded_at = "cancelled", REQUESTED_BY, approvals.now()
        old.confirm_code_hash = old.confirm_channel = old.confirm_expires_at = None
    req = await approvals.create(
        db, kind=KIND, title=f"Draft a build spec for the idea: {idea.title}"[:200],
        description=("APEX asks the local model on this PC (never an outside one) for a short "
                     "build spec of this idea: problem, users, first-version features, what is "
                     "out of scope, technical approach, open questions and first steps. It is "
                     "kept on the idea; nothing else changes. Scaffolding a repo is a later "
                     "step with its own approval (L3).\n\n"
                     f"Idea {ref(idea.id)}: {idea.title}\n\n{idea.raw_description}")[:20_000],
        requested_by=requested_by,
        proposed_action={"idea_id": str(idea.id), "step": "spec"},
        automatic=automatic)
    for old in stale:
        await approvals.approval_event("approval.cancelled", old, REQUESTED_BY, to="cancelled")
    return req


# ── The idea-specs job ────────────────────────────────────────────

def _model():
    from src import gpu_broker, llm
    return llm.RoutedModel("local", get_settings().litellm_apex_key, max_tokens=SPEC_TOKENS,
                           gpu_kind=gpu_broker.BATCH, gpu_wait=GPU_WAIT_SECONDS,
                           gpu_stop_on_hold=True)


async def _due(db: AsyncSession) -> list[uuid.UUID]:
    rows = await db.execute(
        select(ApprovalRequest.id)
        .where(ApprovalRequest.type == KIND, ApprovalRequest.status == "approved",
               ApprovalRequest.level != "L1", ApprovalRequest.outcome.is_(None))
        .order_by(ApprovalRequest.responded_at, ApprovalRequest.number).limit(PER_ROUND))
    return list(rows.scalars())


async def _locked(db: AsyncSession, request_id: uuid.UUID) -> ApprovalRequest | None:
    """The request, locked, if it still waits for its spec."""
    req = (await db.execute(select(ApprovalRequest).where(ApprovalRequest.id == request_id)
                            .with_for_update())).scalar_one_or_none()
    return req if req and req.status == "approved" and req.outcome is None else None


async def _end(db: AsyncSession, req: ApprovalRequest, outcome: str, why: str,
               counts: bool) -> None:
    # record_outcome commits (and so unlocks the request) before Austin is told
    await approvals.record_outcome(db, req, outcome, "idea-specs", counts=counts)
    await _tell(why)


async def _tell(text: str) -> None:
    """Best effort: what it reports is already saved."""
    try:
        await approvals.tell_owner(text)
    except Exception:
        logger.exception("Austin could not be told: %s", text.split("\n")[0])


# The headings SYSTEM asks for, each on a line of its own
SECTIONS = ("Problem", "Who it is for", "Core features for a first version", "Out of scope for now",
            "Technical approach", "Open questions", "First three steps")
# A refusal or a line of junk is no spec: at least this many of SECTIONS must be there
MIN_SECTIONS = 4


def looks_like_spec(text: str) -> bool:
    return sum(bool(re.search(rf"^##\s+{re.escape(heading)}\s*$", text, re.MULTILINE))
               for heading in SECTIONS) >= MIN_SECTIONS


def storable(text: str) -> str:
    """The text as Postgres can keep it: no NUL, no lone surrogate."""
    return "".join(c for c in text if c != "\x00" and not 0xD800 <= ord(c) <= 0xDFFF).strip()


def _gone(idea: Idea | None) -> str | None:
    """Why no spec is kept for the idea any more, or None if it still wants one."""
    if idea is None or idea.deleted_at is not None:
        return "the idea was deleted"
    if idea.status in NO_NEW_SPEC:
        return f"the idea is {idea.status} now"
    return None


async def _idea(db: AsyncSession, idea_id, lock: bool = False) -> Idea | None:
    try:
        query = select(Idea).where(Idea.id == uuid.UUID(str(idea_id)))
    except ValueError:
        return None
    return (await db.execute(query.with_for_update() if lock else query)).scalar_one_or_none()


def _count(req: ApprovalRequest, name: str) -> int:
    """A counter kept in the request's proposed_action. One that isn't a whole number (edited by
    hand) reads as used up, so that request ends rather than failing the whole round."""
    value = (req.proposed_action or {}).get(name) or 0
    try:
        return max(int(value), 0)
    except (TypeError, ValueError):
        return 10 ** 6


async def _busy(session_factory, request_id, name: str, idea_id, why: str) -> str:
    async with session_factory() as db:
        req = await _locked(db, request_id)
        if req is None:
            return "done meanwhile"
        busy = _count(req, "busy") + 1
        if busy < MAX_BUSY_ROUNDS:
            req.proposed_action = {**(req.proposed_action or {}), "busy": busy}
            await db.commit()
            return "busy"  # the round goes on: the next request may get a turn
        await _end(db, req, "failed",
                   f"{name}: no spec drafted for the idea {ref(idea_id)}: the GPU had no turn "
                   f"for it in {MAX_BUSY_ROUNDS} rounds ({why}). /build {ref(idea_id)} asks again.",
                   counts=False)
        return "gave up"


async def draft_one(request_id: uuid.UUID, session_factory, model) -> str:
    """Drafts one approved request's spec. Returns what happened: drafted, held (the GPU is held:
    stop the round), later (no spec this time: tried again), or why the request ended."""
    from src.llm import GpuBusyError, GpuHeldError, ProviderError
    async with session_factory() as db:
        req = await _locked(db, request_id)
        if req is None:
            return "already done"
        name = rules.key(req.number)
        idea_id = (req.proposed_action or {}).get("idea_id")
        idea = await _idea(db, idea_id)
        if why := _gone(idea):
            await _end(db, req, "failed", f"{name}: no spec drafted, {why}.", counts=False)
            return why
        if await approvals.is_paused(db):
            await db.rollback()
            return "paused"
        title = idea.title
        # With what Hunter answered when Austin asked about it
        answers = idea_intake.answers_text(idea)
        raw = idea.raw_description[:RAW_CHARS] + answers
        await db.commit()  # no lock held while the model works
    try:
        answer = await model.complete(SYSTEM, f"Idea: {title}\n\n{raw}", task_type="idea.spec",
                                      sensitive=True)
        spec = storable(answer or "")
        problem = (None if looks_like_spec(spec) else
                   "the model gave an empty answer" if not spec else
                   "the answer wasn't a spec (too few of its sections)")
    except GpuHeldError:
        return "held"  # not a try: the GPU is Hunter's for now
    except GpuBusyError as e:
        # Not a try either, but counted apart, so a GPU that never frees up ends it in time
        return await _busy(session_factory, request_id, name, idea_id, str(e))
    except ProviderError as e:
        spec, problem = "", str(e) or "the model gave no answer"
    except Exception as e:  # anything else counts as a try too, so it can't repeat for ever
        logger.exception("%s: the spec draft failed", name)
        spec, problem = "", f"the draft failed ({type(e).__name__})"
    async with session_factory() as db:
        req = await _locked(db, request_id)
        if req is None:
            return "done meanwhile"
        # Held until this transaction ends, so a /pause at the same moment waits for it
        if (await approvals.control_state(db, share=True)).paused:
            # Paused while the model worked: nothing is kept, and it is drafted again after /resume
            await db.rollback()
            return "paused"
        if problem:
            tries = _count(req, "tries") + 1
            if tries < MAX_TRIES:
                req.proposed_action = {**(req.proposed_action or {}), "tries": tries}
                await db.commit()
                logger.info("%s: no spec yet (%s), try %s of %s", name, problem, tries, MAX_TRIES)
                return "later"
            await _end(db, req, "failed",
                       f"{name}: no spec drafted for the idea {ref(idea_id)} in {MAX_TRIES} "
                       f"tries ({problem}). /build {ref(idea_id)} asks again.", counts=False)
            return "gave up"
        idea = await _idea(db, idea_id, lock=True)
        if why := _gone(idea):
            # Moved on while the model worked: the idea is left as it is
            await _end(db, req, "failed", f"{name}: no spec kept, {why}.", counts=False)
            return why
        idea.structured_description = spec[:MAX_SPEC_CHARS]
        idea.status = SPEC_READY
        missed = ("\nWhat you said about the idea while it was drafted is not in it."
                  if idea_intake.answers_text(idea) != answers else "")
        await approvals.record_outcome(db, req, "ok", "idea-specs")
    await _tell(f"Spec ready for the idea {ref(idea_id)}: {title[:100]}\n"
                f"/build {ref(idea_id)} shows it.{missed}")
    try:
        await emit("idea.spec_ready", "api", module="core",
                   payload={"idea_id": str(idea_id), "approval": name})
    except Exception:
        logger.exception("%s: the spec is kept, but its event was not recorded", name)
    return "drafted"


async def draft_specs(session_factory=None, model=None) -> None:
    """The idea-specs job: drafts the specs Hunter approved, PER_ROUND at a time."""
    if session_factory is None:
        from src.db.session import AsyncSessionLocal as session_factory
    async with session_factory() as db:
        if await approvals.is_paused(db):
            return
        due = await _due(db)
    if not due:
        return
    model = model or _model()
    for request_id in due:
        result = await draft_one(request_id, session_factory, model)
        logger.info("Idea spec %s: %s", request_id, result)
        if result in ("held", "paused"):
            break  # the GPU is held, or APEX paused: the others wait for the next round too
