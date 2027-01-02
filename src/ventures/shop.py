"""The machine shop's side of the CRO role: the facts Hunter wrote down about it, what he asks a
draft for, and the drafts that are being written.

The facts are in a file on this PC (VENTURES_SHOP_FILE), not in the database: no other part of APEX
reads it, and nothing of the shop is in this repo. Each draft begins with something Hunter asks for
(Ask): a reply to a message he gives it, a follow-up on one he approved, or a first message to a
business he names. One at a time, never a list. shop_words.py has the local model write it, and it is
filed for his OK like every Ventures draft. Nothing here sends, reads a mailbox or looks anyone up.

An Ask holds a customer's words. It stays in the draft it led to and in this process's memory: it is
in no event and no log, and neither is the draft (Role.private).

What belongs to one lead for longer, such as a quote, has no place here yet. The Ask is kept in the
draft's details["ask"], with the draft it follows, so a later part can pick it up from there.
"""
import asyncio
import itertools
import json
import logging
import os
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src import approval_rules as rules
from src import approvals, llm
from src.config import get_settings
from src.db.models import ApprovalRequest
from src.db.session import AsyncSessionLocal
from src.ventures import drafts
from src.ventures.shop_kinds import NAMES

logger = logging.getLogger(__name__)

ROLE = "cro"
MODEL = "local"            # on this PC. Customers' words never go to another one
TOKENS = 1_200
GPU_WAIT = 600             # seconds for the model's turn
MAX_WRITING = 5            # at once
FAILED_FOR = timedelta(hours=24)  # how long the page shows one that came to nothing

Kind = Literal["reply", "followup", "intro"]


# ── The shop's facts ──────────────────────────────────────────────

class Facts(BaseModel):
    """What Hunter wrote down about the shop. An empty one isn't known."""
    name: str = Field("", max_length=200)
    work: str = Field("", max_length=2_000)        # what it makes and does
    machines: str = Field("", max_length=2_000)
    area: str = Field("", max_length=500)          # where it is, and how far it serves
    more: str = Field("", max_length=2_000)        # materials, tolerances, terms, whatever else may be said
    signature: str = Field("", max_length=500)     # how he signs. Code puts it under each draft


LABELS = {"name": "the shop's name", "work": "what it makes", "machines": "its machines",
          "area": "its area", "signature": "how you sign"}


def missing(facts: Facts) -> list[str]:
    """What he hasn't written down yet. "more" is whatever he likes, so it is never missing."""
    return [label for name, label in LABELS.items() if not getattr(facts, name)]


class FactsUnreadable(Exception):
    """The file is there but can't be read. Never taken for "nothing written down": saving over it
    would lose what is in it."""


def _file() -> Path:
    return Path(get_settings().ventures_shop_file).expanduser()


def load_facts() -> Facts:
    try:
        return Facts.model_validate_json(_file().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return Facts()
    except (OSError, ValueError) as e:
        # Without the error's own words: they can quote the file
        logger.error("The shop's facts could not be read (%s)", type(e).__name__)
        raise FactsUnreadable("The file with the shop's facts can't be read. It is the one that "
                              "VENTURES_SHOP_FILE names; look at it on the PC.") from None


def save_facts(facts: Facts) -> None:
    path = _file()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # In one step, so that a crash leaves no half file. mkstemp makes it for this user alone (0600)
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            json.dump(facts.model_dump(), file, ensure_ascii=False, indent=1)
            file.write("\n")
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


# ── What he asks for ──────────────────────────────────────────────

class Ask(BaseModel):
    kind: Kind
    who: str = Field("", max_length=120)           # the person or business, as he names them
    theirs: str = Field("", max_length=6_000)      # what they wrote, pasted. Somebody else's words
    say: str = Field("", max_length=2_000)         # what Hunter wants to say: his own words
    follows: str = Field("", max_length=12)        # the draft it follows up on: A-12


class NotAsked(Exception):
    """Something is missing in what he asked. The message is for him."""


async def check(db: AsyncSession, ask: Ask) -> drafts.Stored | None:
    """The approved draft the ask follows up on, if it names one. NotAsked when it can't be written."""
    if ask.kind == "reply" and not ask.theirs:
        raise NotAsked("Paste the message to reply to")
    if ask.kind == "intro" and not ask.who:
        raise NotAsked("Name the business it is for")
    if ask.kind == "intro" and not ask.say:
        raise NotAsked("Say in a few words what it should be about")
    if ask.kind != "followup":
        return None
    if not ask.follows:
        if not ask.theirs:
            raise NotAsked("Name the draft it follows up on, such as A-12, or paste the last message")
        return None
    number = ask.follows.upper().removeprefix("A-").removeprefix("A")
    req = await db.scalar(select(ApprovalRequest).where(ApprovalRequest.number == int(number))) \
        if number.isdecimal() and len(number) < 10 else None
    draft = drafts.of(req) if req else None
    if draft is None or draft.role != ROLE:
        raise NotAsked(f"{ask.follows} is none of the shop's drafts")
    if drafts.state(req) not in ("ready", "posted"):
        raise NotAsked(f"{rules.key(req.number)} isn't approved, so there is nothing to follow up on")
    ask.follows = rules.key(req.number)
    return draft


# ── Writing ───────────────────────────────────────────────────────

@dataclass
class Job:
    """One draft being written, or one that came to nothing."""
    id: int
    ask: Ask
    since: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    problem: str | None = None
    task: asyncio.Task | None = None


_jobs: dict[int, Job] = {}
_ids = itertools.count(1)


class Busy(Exception):
    """As many as may be written at once are."""


def jobs() -> list[Job]:
    """Those being written, and those that failed lately."""
    for job in list(_jobs.values()):
        if job.problem is not None and datetime.now(timezone.utc) - job.since > FAILED_FOR:
            _jobs.pop(job.id, None)
    return list(_jobs.values())


def forget(job_id: int) -> bool:
    """Takes a failed one off the list."""
    job = _jobs.get(job_id)
    if job is None or job.problem is None:
        return False
    del _jobs[job_id]
    return True


def model() -> llm.RoutedModel:
    # interactive: he is waiting for it, so it goes before the batch work
    return llm.RoutedModel(MODEL, get_settings().litellm_apex_key, max_tokens=TOKENS, gpu_wait=GPU_WAIT,
                           gpu_kind="interactive", gpu_stop_on_hold=True)


def start(ask: Ask, facts: Facts, earlier: drafts.Stored | None) -> Job:
    """Begins to write the draft. Austin says when it is there, like of any request, or why it isn't."""
    if sum(job.problem is None for job in jobs()) >= MAX_WRITING:
        raise Busy(f"{MAX_WRITING} drafts are being written. Wait for one of them")
    job = Job(next(_ids), ask)
    _jobs[job.id] = job
    job.task = asyncio.create_task(_write(job, facts, earlier))
    return job


async def _write(job: Job, facts: Facts, earlier: drafts.Stored | None) -> None:
    from src.ventures import shop_words
    draft, what = None, f"The draft you asked for ({NAMES[job.ask.kind].lower()})"
    try:
        draft = await shop_words.write(model(), job.ask, facts, earlier)
        async with AsyncSessionLocal() as db:
            await drafts.file(db, draft)
    except llm.GpuHeldError:
        job.problem = "the GPU is held (/gpu clear ends that)"
    except llm.ProviderError as e:
        job.problem = f"the local model gave no answer ({e})"
    except shop_words.Unusable as e:
        job.problem = str(e)
    except Exception as e:
        # The error itself can quote the customer's words, so neither it nor its trace is logged
        logger.error("A draft for the shop could not be filed (%s)", type(e).__name__)
        job.problem = "something went wrong in APEX"
        # Past these, the draft can be there: the connection may break after it was saved
        if draft is not None and not isinstance(e, (ValueError, approvals.Refused)):
            job.problem = ("or saved without APEX hearing of it: the database broke off. Look among the drafts "
                           "before you ask again")
            await approvals.tell_owner(f"{what} may not have been saved: the database broke off. Look among the "
                                       "drafts before you ask again; what you typed is still on the Ventures page.")
            return
    else:
        _jobs.pop(job.id, None)
        return
    await approvals.tell_owner(f"{what} was not written: {job.problem}. Nothing was filed. Ask for it again when "
                               "you like; what you typed is still on the Ventures page.")
