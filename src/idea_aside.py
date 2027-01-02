"""An idea that Hunter sets aside, and picks up again: only the idea's own fields, no database here.

    backlog    worth keeping, not now. Nothing is asked or made for it until he goes on with it
    rejected   dropped. It stays readable, and can still be picked up again

What it was before is kept in ideas.clarification_state under "aside" ({"from": status, "at": time}),
so picking it up brings back the spec he had, and his approval of that very text.
"""
from datetime import datetime, timezone

from src import idea_intake, idea_spec
from src.db.models import Idea

NEW = "new"
BACKLOG = "backlog"
DROPPED = "rejected"
# Given up, whichever way. Only he brings one back
CLOSED = frozenset({DROPPED, "archived", "killed"})
ASIDE = CLOSED | {BACKLOG}


def _state(idea: Idea) -> dict:
    return idea.clarification_state if isinstance(idea.clarification_state, dict) else {}


def before(idea: Idea) -> str:
    """The status an idea that is set aside comes back with."""
    state = _state(idea)
    kept = state.get("aside")
    was = kept.get("from") if isinstance(kept, dict) else None
    if was is None and (isinstance(state.get("spec"), dict)
                        or idea_spec.looks_like_spec(idea.structured_description or "")):
        was = idea_spec.SPEC_APPROVED  # closed before APEX kept this: the spec's own state says more
    if was not in idea_spec.WITH_SPEC or idea_spec.current(idea) is None:
        return NEW
    return was if was == idea_spec.SPEC_READY or idea_spec.stands(idea) else idea_spec.SPEC_READY


def with_spec(idea: Idea) -> bool:
    """Whether its spec can be read: also of one in the backlog."""
    return (before(idea) if idea.status == BACKLOG else idea.status) in idea_spec.WITH_SPEC


def set_aside(idea: Idea, to: str) -> None:
    """to: BACKLOG or DROPPED. Questions that are still open about it end: /idea <ref> ask goes on."""
    state = dict(_state(idea))
    if idea.status not in ASIDE:
        state["aside"] = {"from": idea.status or NEW,
                          "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    asked = idea_intake.state_of(idea)
    if asked is not None:
        if asked["status"] != idea_intake.DONE:
            idea_intake.stop(asked)
        state |= {**asked, "told": True}  # no summary any more: this was his word, and Austin answers it
    idea.status, idea.clarification_state = to, state


def bring_back(idea: Idea) -> None:
    idea.status = before(idea)
    idea.clarification_state = {name: value for name, value in _state(idea).items() if name != "aside"}
