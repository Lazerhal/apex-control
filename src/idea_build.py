"""/build: the first step of the idea pipeline, an idea's spec, drafted after Hunter's OK.

/build <idea> files one approval request of type idea.to_spec (L2 in the master plan's "Approval
levels by action type" table: APEX prepares it and waits for Hunter's OK). Once he approves it,
the idea-specs job asks the local model on this PC (never an outside one: ideas can be private
business) for a short build spec, keeps it on the idea (structured_description), marks the idea
spec_ready and has Austin say so. The request's outcome is recorded, so idea.to_spec builds its
record like every other action type.

What he does with the spec then is in src/idea_spec.py: he approves it, changes it himself, or asks
for another draft, with a comment on what should change. That is a new idea.to_spec request at the
type's level (L2), and the version it starts from stays among the earlier ones. It ends when he changes
or approves the spec himself meanwhile: his own word wins.

The step after it (spec -> scaffolded repo, idea.scaffold, L3) is in src/scaffold.py and starts from
idea_spec.approved().

While APEX is paused (/pause) no spec is drafted: the approved requests wait for /resume. While
the GPU is held (/gpu gaming or using) they wait too, and that round stops. A request the model
gives no spec for (an error, a timeout, an empty answer) is tried again in the next rounds, up to
MAX_TRIES tries; then it ends as failed, not counted against the type (the model, not the action,
failed), and Austin says so. An idea deleted, or moved on (NO_NEW_SPEC), before its spec is kept
ends its request the same way, and the idea is left as it is.
"""
import logging
import uuid
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src import approval_rules as rules
from src import approvals, idea_aside, idea_spec
from src.config import get_settings
from src.db.models import ApprovalRequest, Idea
from src.events import emit
from src.idea_spec import (  # noqa: F401 (looks_like_spec, SPEC_READY: also used from here)
    MAX_REDRAFT_CHARS, MAX_SPEC_CHARS, RAW_CHARS, SPEC_APPROVED, SPEC_READY, WITH_SPEC, looks_like_spec)

logger = logging.getLogger(__name__)

KIND = "idea.to_spec"
# Statuses of an idea that /build no longer files a spec request for
NO_NEW_SPEC = WITH_SPEC | {"promoted", "archived", "rejected", "killed"}
REQUESTED_BY = "austin"
# Enough to write a spec of MAX_REDRAFT_CHARS again whole; a first one is far shorter
SPEC_TOKENS = 4_000
# How long one draft may wait for its turn on the GPU in a round, and how often it is tried
GPU_WAIT_SECONDS = 60
MAX_TRIES = 12
# After as many drafts with a section missing the last is kept all the same, and Austin names it
COMPLETE_TRIES = 3
# Rounds a request may get no turn on the GPU (other work holds it) before it ends: a day of rounds
MAX_BUSY_ROUNDS = 288
# Specs drafted in one round: each can take a few minutes on the local model
PER_ROUND = 2

def ref(idea_id: uuid.UUID | str) -> str:
    """The short reference Austin shows for an idea: the first 6 characters of its id."""
    return str(idea_id).replace("-", "")[:6]


def ask_again(idea_id, action: dict) -> str:
    """What Hunter sends to ask for the request's draft once more."""
    again = "" if "base" not in action else " redo <what to change>" if action.get("comment") else " redo"
    return f"/build {ref(idea_id)}{again}"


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
    waits or is under way. Hunter's own request (automatic) takes an idea out of the backlog. idea must
    be locked, so two /build at once file one request."""
    resumes = automatic and idea.status == idea_aside.BACKLOG and idea_aside.before(idea) not in WITH_SPEC
    if resumes:
        # At L1 it is only a suggestion: APEX drafts nothing, so the idea stays where he put it. Held, in
        # create()'s order, so that the level can't drop between here and the filing
        await approvals.control_state(db, share=True)
        if (await approvals.type_level(db, KIND, share=True)).level != "L1":
            idea_aside.bring_back(idea)
    elif idea.status in NO_NEW_SPEC | idea_aside.ASIDE:
        name = ref(idea.id)
        detail = (f"its spec is ready: /build {name} shows it" if idea.status in WITH_SPEC
                  else f"it is {idea.status}" + (f". /build {name} resume picks it up again"
                                                 if idea.status in idea_aside.ASIDE else ""))
        raise BuildRefused(409, f"No spec request for {name}: {detail}")
    return await _file(
        db, idea, title=f"Draft a build spec for the idea: {idea.title}",
        description=("APEX asks the local model on this PC (never an outside one) for a short "
                     "build spec of this idea: problem, users, first-version features, what is "
                     "out of scope, technical approach, open questions and first steps. It is "
                     "kept on the idea; nothing else changes. Scaffolding a repo is a later "
                     "step with its own approval (L3).\n\n"
                     f"Idea {ref(idea.id)}: {idea.title}\n\n{idea.raw_description}"),
        action={"idea_id": str(idea.id), "step": "spec"},
        requested_by=requested_by, automatic=automatic)


async def request_redraft(db: AsyncSession, idea: Idea, comment: str | None, *, requested_by: str,
                          base: int | None = None) -> ApprovalRequest:
    """Files Hunter's request for another draft of the idea's spec: the one there is with the change
    he asks for, or without a comment a new one from the idea as it is now. One of his that still
    waits is replaced. An approved spec waits for his approval again. base: the version he was looking at,
    when that is known. idea must be locked."""
    now, name = idea_spec.current(idea), ref(idea.id)
    if idea.status not in WITH_SPEC or now is None:
        raise BuildRefused(409, f"No new draft for {name}: " + (
            f"the idea is {idea.status}" if idea.status in NO_NEW_SPEC | idea_aside.ASIDE
            else f"it has no spec yet. /build {name} asks for one"))
    if base is not None:
        try:
            idea_spec.wanted(idea, base)
        except idea_spec.SpecRefused as e:
            raise BuildRefused(409, f"{name}: {e}") from None
    if comment and len(now.text) > MAX_REDRAFT_CHARS:
        raise BuildRefused(409, f"The spec for {name} is too long for the local model to write again "
                                f"({len(now.text):,} characters, it can do {MAX_REDRAFT_CHARS:,}). "
                                "Change it on the Ideas page")
    # At L1 it is only a suggestion: APEX drafts nothing, so what he approved stands, and so does a
    # request from before that can still be drafted. Held, in create()'s order, so that the level can't
    # drop between here and the filing
    await approvals.control_state(db, share=True)
    drafts = (await approvals.type_level(db, KIND, share=True)).level != "L1"
    if drafts:
        idea_spec.reopen(idea)
    what = (f"with this change:\n\n{comment}\n\nThe rest stays as it is." if comment
            else "from the start, with what is known of the idea now.")
    return await _file(
        db, idea, title=f"Draft the build spec again for the idea: {idea.title}",
        description=(f"APEX asks the local model on this PC (never an outside one) to write the build "
                     f"spec of the idea {name} again, {what}\n\nVersion {now.number}, the one there is, "
                     "stays among the earlier versions. The new one waits for your approval."),
        action={"idea_id": str(idea.id), "step": "spec", "base": now.number, "comment": comment},
        requested_by=requested_by, automatic=True, replace=drafts)


async def end_redrafts(db: AsyncSession, idea: Idea) -> None:
    """Hunter changed or approved the spec himself: a draft he had asked for before that isn't wanted
    any more, and a repo from another version can't be made any more. idea must be locked. Commits."""
    from src.scaffold import KIND as SCAFFOLD  # scaffold imports this module
    now = idea_spec.current(idea)
    # An approved one is left to its job, which may be at it just now, and ends it with a message
    other = (ApprovalRequest.type == SCAFFOLD) & ApprovalRequest.status.in_(tuple(rules.OPEN)) & (
        ApprovalRequest.proposed_action["spec"].astext != str(now.number if now else None))
    await end_requests(db, idea, "Not needed any more: the spec was changed or approved since",
                       ((ApprovalRequest.type == KIND)
                        & ApprovalRequest.proposed_action["base"].astext.is_not(None)) | other)


async def end_requests(db: AsyncSession, idea: Idea, note: str, *which, held: bool = False) -> None:
    """Ends the idea's requests among these that wait for Hunter, or are approved and not done. idea must
    be locked. Commits. held: for one that was held then, of an idea that was set aside. idea mustn't be
    locked: the request is waited for, and then the idea, in the order the jobs take them."""
    # One that is held just now is left: the job that ends it waits for the idea. Should another hold
    # it, the spec's view leaves it out (gone), and the next request or step of his ends it
    asked = (await db.execute(
        select(ApprovalRequest)
        .where(*which,
               ApprovalRequest.proposed_action["idea_id"].astext == str(idea.id),
               ApprovalRequest.status.in_(tuple(rules.OPEN))
               | ((ApprovalRequest.status == "approved") & ApprovalRequest.outcome.is_(None)
                  & (ApprovalRequest.level != "L1")))  # an approved L1 is only marked as seen
        .order_by(ApprovalRequest.number).with_for_update(skip_locked=not held))).scalars().all()
    if held and asked and await db.scalar(
            select(Idea.status).where(Idea.id == idea.id).with_for_update()) not in idea_aside.ASIDE:
        asked = []  # he picked it up again meanwhile
    for req in asked:
        req.response_note = req.response_note or note
    cancelled = [req for req in asked if req.status in rules.OPEN]
    for req in cancelled:
        _cancel(req)
    for req in asked:
        if req not in cancelled:
            await approvals.record_outcome(db, req, "failed", "idea-specs" if req.type == KIND else
                                           "idea-scaffolds", counts=False)
    await db.commit()
    for req in cancelled:
        await approvals.approval_event("approval.cancelled", req, REQUESTED_BY, to="cancelled")


def _cancel(req: ApprovalRequest) -> None:
    req.status, req.decided_by, req.responded_at = "cancelled", REQUESTED_BY, approvals.now()
    req.confirm_code_hash = req.confirm_channel = req.confirm_expires_at = None


async def _file(db: AsyncSession, idea: Idea, *, title: str, description: str, action: dict,
                requested_by: str, automatic: bool, replace: bool = False) -> ApprovalRequest:
    """replace: a request that still waits for Hunter's OK gives way to this one."""
    # Locked before anything is decided: an /approve of one at the same moment is over by now, or waits
    waiting = (await db.execute(
        select(ApprovalRequest)
        .where(ApprovalRequest.type == KIND, ApprovalRequest.status.in_(tuple(rules.OPEN)),
               ApprovalRequest.proposed_action["idea_id"].astext == str(idea.id))
        .with_for_update())).scalars().all()
    pending = await open_request(db, idea.id)
    if pending is not None and not (replace and pending.status in rules.OPEN):
        what = ("is approved and waits for the local model (it runs every 5 minutes, not while "
                "APEX is paused or the GPU is held)" if pending.status == "approved"
                else "waits for your OK: /approve " + rules.key(pending.number))
        raise BuildRefused(409, f"The spec for {ref(idea.id)} {what}")
    # A waiting L1 request (filed while the type was L1) is replaced by this one, so they don't
    # pile up; held in this transaction with the idea's lock
    stale = [old for old in waiting if replace or old.level == "L1"]
    for old in stale:
        _cancel(old)
    req = await approvals.create(db, kind=KIND, title=title[:200], description=description[:20_000],
                                 requested_by=requested_by, proposed_action=action,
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


def storable(text: str) -> str:
    """The text as Postgres can keep it: no NUL, no lone surrogate."""
    return "".join(c for c in text if c != "\x00" and not 0xD800 <= ord(c) <= 0xDFFF).strip()


def gone(idea: Idea | None, action: dict) -> str | None:
    """Why no spec is kept for the idea any more, or None if it still wants the one the request
    (its proposed_action) asks for."""
    if idea is None or idea.deleted_at is not None:
        return "the idea was deleted"
    if "base" not in action:
        return f"the idea is {idea.status} now" if idea.status in NO_NEW_SPEC | idea_aside.ASIDE else None
    now = idea_spec.current(idea)
    if idea.status not in WITH_SPEC or now is None:
        return f"the idea is {idea.status} now"
    if now.number != action["base"]:
        return f"version {now.number} of its spec came in meanwhile"
    return f"you approved version {now.number} meanwhile" if idea.status == SPEC_APPROVED else None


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
                   f"for it in {MAX_BUSY_ROUNDS} rounds ({why}). "
                   f"{ask_again(idea_id, req.proposed_action)} asks again.",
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
        action = req.proposed_action or {}
        if why := gone(idea, action):
            await _end(db, req, "failed", f"{name}: no spec drafted, {why}.", counts=False)
            return why
        if await approvals.is_paused(db):
            await db.rollback()
            return "paused"
        title, comment = idea.title, action.get("comment")
        system, user = idea_spec.prompt(idea, comment)
        before = idea.structured_description if comment else None
        answers = idea_spec.answers(idea)
        await db.commit()  # no lock held while the model works
    try:
        answer = await model.complete(system, user, task_type="idea.spec", sensitive=True, whole=True)
        spec = idea_spec.unwrapped(storable(answer or ""))
        problem = (None if looks_like_spec(spec) and spec != before else
                   "the model gave an empty answer" if not spec else
                   "the model changed nothing" if spec == before else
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
    absent = [] if problem else idea_spec.missing(spec[:MAX_SPEC_CHARS])
    async with session_factory() as db:
        req = await _locked(db, request_id)
        if req is None:
            return "done meanwhile"
        # Held until this transaction ends, so a /pause at the same moment waits for it
        if (await approvals.control_state(db, share=True)).paused:
            # Paused while the model worked: nothing is kept, and it is drafted again after /resume
            await db.rollback()
            return "paused"
        tries = _count(req, "tries") + 1
        # Counted apart: a try that gave no draft at all (a timeout) says nothing about what's missing
        incomplete = _count(req, "incomplete") + bool(absent)
        if problem or (absent and incomplete < COMPLETE_TRIES and tries < MAX_TRIES):
            problem = problem or f"nothing under {idea_spec.listed(absent)}"
            if tries < MAX_TRIES:
                req.proposed_action = {**(req.proposed_action or {}), "tries": tries,
                                       "incomplete": incomplete}
                await db.commit()
                logger.info("%s: no spec yet (%s), try %s of %s", name, problem, tries, MAX_TRIES)
                return "later"
            await _end(db, req, "failed",
                       f"{name}: no spec drafted for the idea {ref(idea_id)} in {MAX_TRIES} "
                       f"tries ({problem}). {ask_again(idea_id, action)} asks again.", counts=False)
            return "gave up"
        idea = await _idea(db, idea_id, lock=True)
        if why := gone(idea, action):
            # Moved on while the model worked: the idea is left as it is
            await _end(db, req, "failed", f"{name}: no spec kept, {why}.", counts=False)
            return why
        number = idea_spec.keep(idea, spec[:MAX_SPEC_CHARS], idea_spec.MODEL, comment).number
        missed = idea_spec.answers(idea) != answers
        await approvals.record_outcome(db, req, "ok", "idea-specs")
    await _tell(f"Spec ready for the idea {ref(idea_id)}{f', version {number}' if number > 1 else ''}: "
                f"{title[:100]}\n"
                + (f"Nothing under {idea_spec.listed(absent)}: the local model left that out.\n"
                   if absent else "")
                + (f"What you said about the idea while it was drafted is not in it: /build {ref(idea_id)} "
                   "redo drafts it again with that.\n" if missed else "")
                + f"/build {ref(idea_id)} shows it, to approve or change.")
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
