"""What a Ventures role is. Each role has a module of its own, and roles.py lists them."""
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

READY_TO_COPY = "Approved, it is ready for you to copy. APEX sends and posts nothing itself."


class Line(BaseModel):
    """One line of a role's view."""
    text: str
    # attention: something for Hunter to look at
    tone: Literal["info", "attention"] = "info"
    page: str | None = None  # where more of it is, such as /dashboard/costs


@dataclass(frozen=True)
class Role:
    id: str       # in a draft, for good: rename none
    name: str     # CMO
    title: str    # Marketing
    who: str      # the parts of APEX behind it
    about: str    # what it does, in a sentence
    # The kinds of draft it may file, with how each is called. The kind is part of the request's
    # type: outreach.<kind>, 50 characters at most in all
    kinds: Mapping[str, str] = field(default_factory=dict)
    # Waiting requests of these types, and their sub-types, are shown under it
    approvals: tuple[str, ...] = ()
    # What it has to say now. It gets a database session of its own, and may raise: the page then
    # says that this role could not be read, and the others stand
    view: Callable[[AsyncSession], Awaitable[list[Line]]] | None = None
    # What happens once Hunter approves one of its drafts, in words he reads before he does
    after: str = READY_TO_COPY
    # The same for a kind of draft that has another end
    after_kind: Mapping[str, str] = field(default_factory=dict)
    # Its drafts are about people outside. Then the words are for Hunter alone: the request's title and
    # description don't have them, and only he gets them from the API (drafts.for_everyone)
    private: bool = False

    def what_follows(self, kind: str, level: str) -> str:
        # At L1 APEX carries nothing out, so his approval only makes the words his to copy
        return READY_TO_COPY if level == "L1" else self.after_kind.get(kind, self.after)

    def takes(self, kind: str) -> bool:
        """Whether a request of this type is shown under the role."""
        return any(kind == name or kind.startswith(name + ".") for name in self.approvals)
