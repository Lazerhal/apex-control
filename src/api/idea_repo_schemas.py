"""What /api/ideas/{id}/repo takes and answers (src/scaffold.py)."""
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.api.schemas import RequestModel


class RepoOptions(RequestModel):
    """What Hunter chose for the new repo. Left out: APEX's own suggestion. src/scaffold.py checks them."""
    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = Field(default=None, max_length=200)
    key: Optional[str] = Field(default=None, max_length=20)
    type: Optional[str] = Field(default=None, max_length=50)
    folder: Optional[str] = Field(default=None, max_length=200)

    @field_validator("*")
    @classmethod
    def blank_is_left_out(cls, value):
        return value.strip() or None if value is not None else None

    @field_validator("key")
    @classmethod
    def upper(cls, value):
        return value.upper() if value else value


class RepoAsk(RepoOptions):
    """seen: the fingerprint of the preview he read, if he asks for exactly that."""
    seen: Optional[str] = Field(default=None, max_length=64)


class RepoType(BaseModel):
    type: str
    about: str


class RepoFile(BaseModel):
    path: str
    text: str


class RepoPreview(BaseModel):
    """Exactly what a request with these options would make."""
    name: str
    key: str
    type: str
    guessed_type: bool
    folder: str
    description: str  # the request's own text
    files: list[RepoFile]
    types: list[RepoType]
    contents: str  # a fingerprint of the files, to send back as "seen"


class RepoRequest(BaseModel):
    """A request that isn't carried out yet."""
    key: str
    level: str
    approved: bool  # False: it waits for Hunter's OK and code. True: it starts within a minute
    step: Literal["scaffold", "github"]
    description: str


class RepoFailure(BaseModel):
    """What became of the newest request that was carried out, when that failed."""
    key: str
    said: str


class RepoProject(BaseModel):
    id: str
    key: Optional[str]
    name: str
    local_path: Optional[str]
    github_repo: Optional[str]


class IdeaRepo(BaseModel):
    """Where an idea is on its way from an approved spec to a repo."""
    idea_ref: str
    state: Literal["no_spec", "ready", "made"]
    project: Optional[RepoProject]
    request: Optional[RepoRequest]
    failed: Optional[RepoFailure]  # only while no other request is under way
