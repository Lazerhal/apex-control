from pydantic import (AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, StrictInt,
                      StrictStr, field_validator)
from typing import Annotated, Literal, Optional, Union
from datetime import date, datetime
from src.db.models import ProjectStage, ProjectType
from src.approval_rules import (LEVELS as APPROVAL_LEVELS, OUTCOMES as APPROVAL_OUTCOMES,
                                STATUSES as APPROVAL_STATUSES, TYPE_PATTERN as APPROVAL_TYPE_PATTERN)
from src import idea_intake
from src.forge_rules import CR_MODELS, CR_STATUSES, MODULES, PROJECT_KEY_PATTERN
from src.machine.sensors import (MAX_SENSOR_CHARS as MACHINE_MAX_SENSOR_CHARS,
                                 SENSOR_PATTERN as MACHINE_SENSOR_PATTERN)
from src.machine.windows import MAX_READINGS as MACHINE_MAX_READINGS
import math
import uuid

# The largest amount a NUMERIC(10, 2) column holds
MAX_AMOUNT = 99_999_999.99
# Deeper event payloads cannot be written out again
MAX_PAYLOAD_DEPTH = 32


def _check_text(value):
    """Rejects text the database cannot store, also inside lists and objects."""
    pending = [value]  # a loop, not recursion: an event payload may be nested very deeply
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            if "\x00" in item:
                raise ValueError("cannot contain a null character")
            if any("\ud800" <= char <= "\udfff" for char in item):
                raise ValueError("must be valid Unicode text")
        elif isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return value


# For path and query parameters
SafeText = Annotated[str, AfterValidator(_check_text)]

Module = Literal[MODULES]
CRModel = Literal[CR_MODELS]
CRStatus = Literal[CR_STATUSES]
ProjectKey = Annotated[str, Field(pattern=PROJECT_KEY_PATTERN)]
# Where a key names an existing project, lower case is accepted too
ProjectKeyRef = Annotated[str, BeforeValidator(lambda v: v.upper() if isinstance(v, str) else v),
                          Field(pattern=PROJECT_KEY_PATTERN)]


class RequestModel(BaseModel):
    """Base for request bodies: no field may hold text the database cannot store."""

    @field_validator("*")
    @classmethod
    def storable_text(cls, value):
        return _check_text(value)


class ProjectCreate(RequestModel):
    model_config = ConfigDict(use_enum_values=True)

    name: str = Field(max_length=60)
    key: Optional[ProjectKey] = None
    type: ProjectType
    stage: ProjectStage = "planning"
    short_description: Optional[str] = None
    goal: Optional[str] = None
    status_note: Optional[str] = None
    live_url: Optional[str] = Field(default=None, max_length=500)
    github_repo: Optional[str] = Field(default=None, max_length=500)
    repo_visibility: Optional[str] = Field(default="private", max_length=10)
    primary_branch: str = Field(default="main", max_length=50)
    local_path: Optional[str] = Field(default=None, max_length=500)
    monthly_cost_usd: float = Field(default=0, ge=-MAX_AMOUNT, le=MAX_AMOUNT, allow_inf_nan=False)
    monthly_revenue_usd: float = Field(default=0, ge=-MAX_AMOUNT, le=MAX_AMOUNT, allow_inf_nan=False)

class ProjectUpdate(RequestModel):
    model_config = ConfigDict(use_enum_values=True)

    name: Optional[str] = Field(default=None, max_length=60)
    key: Optional[ProjectKey] = None
    stage: Optional[ProjectStage] = None
    short_description: Optional[str] = None
    goal: Optional[str] = None
    status_note: Optional[str] = None
    live_url: Optional[str] = Field(default=None, max_length=500)
    github_repo: Optional[str] = Field(default=None, max_length=500)
    monthly_cost_usd: Optional[float] = Field(
        default=None, ge=-MAX_AMOUNT, le=MAX_AMOUNT, allow_inf_nan=False)
    monthly_revenue_usd: Optional[float] = Field(
        default=None, ge=-MAX_AMOUNT, le=MAX_AMOUNT, allow_inf_nan=False)
    cost_efficiency_flag: Optional[str] = Field(default=None, max_length=20)

    @field_validator("name", "stage", "monthly_cost_usd", "monthly_revenue_usd",
                     "cost_efficiency_flag")
    @classmethod
    def not_null(cls, value):
        # Runs only for fields that were sent: leaving one out is fine, null is not
        if value is None:
            raise ValueError("cannot be null")
        return value

class ProjectResponse(BaseModel):
    id: uuid.UUID
    apex_id: str
    key: Optional[str]
    name: str
    type: str
    stage: str
    owner: str
    short_description: Optional[str]
    goal: Optional[str]
    status_note: Optional[str]
    live_url: Optional[str]
    github_repo: Optional[str]
    monthly_cost_usd: float
    monthly_revenue_usd: float
    cost_efficiency_flag: str
    completeness_score: int
    created_at: datetime
    updated_at: datetime
    class Config:
        from_attributes = True

    # Rows saved before nulls were rejected must not break reading projects
    @field_validator("monthly_cost_usd", "monthly_revenue_usd", mode="before")
    @classmethod
    def missing_amount_is_zero(cls, value):
        return 0 if value is None or not math.isfinite(value) else value

    @field_validator("cost_efficiency_flag", mode="before")
    @classmethod
    def missing_flag_is_healthy(cls, value):
        return "healthy" if value is None else value

    @field_validator("completeness_score", mode="before")
    @classmethod
    def missing_score_is_zero(cls, value):
        return 0 if value is None else value

class TaskCreate(RequestModel):
    title: str = Field(max_length=300)
    description: Optional[str] = None
    priority: str = Field(default="medium", max_length=20)
    type: str = Field(default="feature", max_length=30)
    estimated_effort: Optional[str] = Field(default=None, max_length=20)
    assigned_to: Optional[str] = Field(default=None, max_length=100)

class TaskUpdate(RequestModel):
    """The only task fields a client may change. Anything else is rejected."""
    model_config = ConfigDict(extra="forbid")

    # A None default with a non-Optional type: may be left out, but not set to null
    title: str = Field(default=None, max_length=300)
    description: Optional[str] = None
    priority: str = Field(default=None, max_length=20)
    type: str = Field(default=None, max_length=30)
    estimated_effort: Optional[str] = Field(default=None, max_length=20)
    assigned_to: Optional[str] = Field(default=None, max_length=100)
    blocked_by: Optional[list[str]] = None
    status: str = Field(default=None, max_length=20)

class TaskResponse(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    apex_task_id: Optional[str]
    title: str
    description: Optional[str]
    priority: str
    type: str
    estimated_effort: Optional[str]
    assigned_to: Optional[str]
    status: str
    created_at: datetime
    class Config:
        from_attributes = True

class TaskBoardProject(BaseModel):
    """The project a task on the cross-project Tasks page belongs to."""
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    apex_id: str
    key: Optional[str]
    name: str

class TaskBoardItem(TaskResponse):
    """One task on the cross-project Tasks page: the task plus what the page shows about it."""
    # The column allows null, and the page lists such a task as unfinished rather than failing
    status: Optional[str]
    parent_task_id: Optional[uuid.UUID]
    blocked_by: Optional[list[str]]
    completed_at: Optional[datetime]
    updated_at: Optional[datetime]
    project: TaskBoardProject

# The statuses a finding may have (APEX_MARKDOWN_SCHEMA.md, section recommendations).
# Rejected and done mean nothing more is needed; the Findings page leaves them out by default.
FINDING_STATUSES = ("new", "reviewed", "accepted", "rejected", "in-progress", "done")
FINDING_CLOSED_STATUSES = ("rejected", "done")

class FindingUpdate(RequestModel):
    """The only thing the Findings page changes on a finding: its status."""
    model_config = ConfigDict(extra="forbid")

    status: Literal[FINDING_STATUSES]

class FindingItem(BaseModel):
    """One finding (a row of recommendations) on the Findings page, with its project."""
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    project_id: uuid.UUID
    generated_at: Optional[datetime]
    type: str
    severity: str
    title: str
    rationale: str
    supporting_signals: Optional[list[str]]
    estimated_effort: Optional[str]
    expected_benefit: Optional[str]
    suggested_action: Optional[str]
    # The column allows null, and the page lists such a finding as new rather than failing
    status: Optional[str]
    reviewed_at: Optional[datetime]
    created_at: Optional[datetime]
    updated_at: Optional[datetime]
    project: TaskBoardProject

# The kinds of thing the reuse registry (reusable_assets) holds; the Reuse page offers these
REUSE_TYPES = ("code", "component", "prompt", "template", "workflow", "config", "doc", "other")
REUSE_MAX_TAGS = 20
REUSE_MAX_USED_BY = 50

def _clean_tags(value):
    """Tags trimmed, lower case, without blanks or repeats, in the order given."""
    if value is None:
        return value
    seen = []
    for tag in value:
        tag = tag.strip().lower()
        if tag and tag not in seen:
            seen.append(tag)
    return seen

# A tag is one word or phrase: no comma, which the page uses between tags
ReuseTag = Annotated[str, Field(max_length=40, pattern=r"^[^,]*$")]

class ReuseAssetFields(RequestModel):
    """What the Reuse page may set on a registry entry. Projects are named by key."""
    model_config = ConfigDict(extra="forbid")

    name: str = Field(default=None, min_length=1, max_length=100)
    type: Literal[REUSE_TYPES] = Field(default=None)
    description: str = Field(default=None, min_length=1, max_length=5_000)
    # Where it lives: the project it comes from, and a path or link in that repo
    source_project: Optional[ProjectKeyRef] = None
    repo_path: Optional[str] = Field(default=None, max_length=500)
    used_by: list[ProjectKeyRef] = Field(default=None, max_length=REUSE_MAX_USED_BY)
    tags: list[ReuseTag] = Field(default=None, max_length=REUSE_MAX_TAGS)
    # 1 (rough) to 5 (proven in several projects); None: not rated
    quality_score: Optional[int] = Field(default=None, ge=1, le=5)
    last_validated: Optional[date] = None

    @field_validator("name", "description", "repo_path")
    @classmethod
    def trimmed(cls, value):
        if value is None:
            return value
        value = value.strip()
        if not value:
            raise ValueError("cannot be blank")
        return value

    @field_validator("tags")
    @classmethod
    def tags_cleaned(cls, value):
        return _clean_tags(value)

    @field_validator("used_by")
    @classmethod
    def used_by_once(cls, value):
        return None if value is None else list(dict.fromkeys(value))

class ReuseAssetCreate(ReuseAssetFields):
    name: str = Field(min_length=1, max_length=100)
    type: Literal[REUSE_TYPES]
    description: str = Field(min_length=1, max_length=5_000)
    used_by: list[ProjectKeyRef] = Field(default_factory=list, max_length=REUSE_MAX_USED_BY)
    tags: list[ReuseTag] = Field(default_factory=list, max_length=REUSE_MAX_TAGS)

class ReuseAssetUpdate(ReuseAssetFields):
    """Only the fields sent change; name, type, description, used_by and tags cannot be null.
    used_by names projects by key: projects without a key, and deleted ones, already in the
    list stay in it, since no key can name them."""

class ReusePlace(BaseModel):
    path: str
    url: Optional[str]

class ReuseFound(BaseModel):
    """Where a project has a known pattern (src/reuse), as the last check found it."""
    project: TaskBoardProject
    places: list[ReusePlace]
    more: int  # other places, counted

class ReuseCheck(BaseModel):
    """How the last look at a project for the registry went."""
    project: TaskBoardProject
    checked: Optional[date]
    # Why it couldn't be looked at the last time; what is shown of it is then from `checked`, if ever
    refused: Optional[str]

class ReuseAssetItem(BaseModel):
    id: uuid.UUID
    name: str
    type: str
    description: str
    source_project: Optional[TaskBoardProject]
    repo_path: Optional[str]
    # A link to open when repo_path is a web address, or a path in the source project's GitHub repo
    repo_url: Optional[str]
    used_by: list[TaskBoardProject]
    # Projects in used_by that are deleted or gone: counted, not named
    used_by_gone: int
    tags: list[str]
    quality_score: Optional[int]
    last_validated: Optional[date]
    # The last check didn't find repo_path on the source project's main branch
    path_missing: bool
    # An entry made from a known pattern: the projects that have one, by key
    found_in: list[ReuseFound]
    created_at: Optional[datetime]
    updated_at: Optional[datetime]

class ReuseResponse(BaseModel):
    assets: list[ReuseAssetItem]
    checks: list[ReuseCheck]
    # Oracle's open findings of type reuse-suggestion: chances to share something
    suggestions: list[FindingItem]

# The Reports page (GET /api/reports): a summary of the last day or week, and each project's health
REPORT_PERIODS = ("day", "week")
HEALTH_LEVELS = ("good", "watch", "attention")

class ReportTask(BaseModel):
    id: uuid.UUID
    title: str
    priority: str
    status: Optional[str]
    completed_at: Optional[datetime]
    created_at: Optional[datetime]
    project: TaskBoardProject

class ReportChange(BaseModel):
    """A Forge change request that finished or failed in the period."""
    id: uuid.UUID
    key: str
    text: str
    status: str
    pr_url: Optional[str]
    error: Optional[str]
    finished_at: Optional[datetime]
    project: TaskBoardProject

class ReportPullRequest(BaseModel):
    """An open PR nobody has touched for a while, from the GitHub ingestor's last read."""
    number: int
    title: str
    updated_at: Optional[datetime]
    url: str
    project: TaskBoardProject

class ReportSpend(BaseModel):
    project: Optional[TaskBoardProject]  # None: calls with no project
    cost_usd: float
    calls: int

class ReportIncome(BaseModel):
    currency: str
    gross_minor: int
    net_minor: int
    sales: int
    refunds: int

class ReportMoney(BaseModel):
    # Paid calls only. Runs on a plan (a subscription) store a list price, counted apart
    model_cost_usd: float
    model_plan_usd: float
    model_calls: int
    model_failures: int
    spend_by_project: list[ReportSpend]
    income: list[ReportIncome]
    # What the projects' own monthly figures add up to now (not per period)
    monthly_cost_usd: float
    monthly_revenue_usd: float

class ReportActivity(BaseModel):
    events: int
    errors: int
    by_module: dict[str, int]

class ReportIntake(BaseModel):
    ideas: int
    findings: int
    scout_reports: int
    approvals_requested: int

class ReportMachine(BaseModel):
    alerts_started: int
    critical_alerts: int
    open_alerts: int

class ReportStuck(BaseModel):
    """How things stand now, whatever the period. Lists are capped; the counts are whole."""
    blocked_tasks: list[ReportTask]
    blocked_count: int
    forge_failed: list[ReportChange]  # still failed: not queued again since
    forge_failed_count: int
    approvals_pending: int
    oldest_pending_approval_at: Optional[datetime]
    stale_prs: list[ReportPullRequest]
    stale_pr_count: int
    # True: some repo has more open PRs than the GitHub ingestor keeps, or a live project's repo
    # has no good read yet, so an idle PR may not be counted
    stale_prs_partial: bool
    ci_failing: list[TaskBoardProject]

class ReportShipped(BaseModel):
    tasks_done: list[ReportTask]
    tasks_done_count: int
    forge_merged: list[ReportChange]
    forge_merged_count: int
    # Commits on default branches in the last 7 days, from the GitHub ingestor, each repo once;
    # week only. capped: a repo had a full page of commits, or a live project's repo has no
    # good read yet, so the sum is a lower bound
    commits_7d: Optional[int]
    commits_7d_capped: bool

class ProjectHealth(BaseModel):
    project: TaskBoardProject
    stage: str
    health: Literal[HEALTH_LEVELS]
    reasons: list[str]
    completeness_score: int
    doc_sync: Optional[str]
    doc_freshness_warning: bool
    open_tasks: int
    critical_tasks: int
    blocked_tasks: int
    open_findings: int
    urgent_findings: int
    github: Optional[str]  # the GitHub ingestor's state for the repo, None with no repo set
    ci: Optional[str]
    last_commit_at: Optional[datetime]
    open_prs: Optional[int]
    monthly_cost_usd: float
    monthly_revenue_usd: float
    cost_efficiency_flag: str

class ReportResponse(BaseModel):
    period: Literal[REPORT_PERIODS]
    since: datetime
    until: datetime
    shipped: ReportShipped
    stuck: ReportStuck
    next_up: list[ReportTask]
    money: ReportMoney
    activity: ReportActivity
    intake: ReportIntake
    machine: ReportMachine
    projects: list[ProjectHealth]
    parked: list[TaskBoardProject]  # left out of all the above but the money totals

class NoteCreate(RequestModel):
    content: str
    source: str = Field(default="dashboard", max_length=50)
    tags: list[str] = []

class NoteResponse(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    content: str
    source: str
    tags: list[str]
    created_at: datetime
    class Config:
        from_attributes = True

class HandoffCreate(RequestModel):
    session_tool: Optional[str] = Field(default=None, max_length=100)
    what_was_done: str
    what_remains: str
    what_is_blocked: str = "Nothing"
    next_model_should: str

class HandoffResponse(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    session_date: str
    session_tool: Optional[str]
    what_was_done: str
    what_remains: str
    what_is_blocked: str
    next_model_should: str
    created_at: datetime
    class Config:
        from_attributes = True

class MissingFields(BaseModel):
    section: str
    fields: list[str]

class DocProblem(BaseModel):
    severity: str
    text: str

class DocsResponse(BaseModel):
    score: int
    accepted: bool
    missing: list[MissingFields]
    problems: list[DocProblem]
    sync_status: str
    sync_details: list[str]
    last_sync_check: Optional[datetime]
    last_markdown_write: Optional[datetime]
    folder: str

class IdeaCreate(RequestModel):
    title: str = Field(max_length=120)
    raw_description: str
    source: str = Field(default="dashboard", max_length=50)
    # Have Austin ask about what the idea leaves out (src/idea_intake.py)
    ask: bool = False

class IntakeField(BaseModel):
    name: str
    word: str  # what /idea <ref> calls it
    label: str
    value: Optional[str]
    # said: Hunter's own words. guess: the local model's. null: nothing yet
    source: Optional[Literal["said", "guess"]]

class IntakeQuestion(BaseModel):
    number: int
    total: int
    text: str

class IdeaIntake(BaseModel):
    """What is known of an idea, field by field (src/idea_intake.py)."""
    status: Literal["to_read", "asking", "to_finish", "done"]
    stopped: bool
    asked: bool  # whether there were questions at all: not when fields were only set by hand
    fields: list[IntakeField]
    question: Optional[IntakeQuestion]

class IntakeDue(BaseModel):
    what: Literal["read", "question", "summary"]
    idea_id: uuid.UUID
    ref: str
    title: str
    intake: IdeaIntake
    round: Optional[int]  # of a summary
    has_spec: bool  # the build spec was drafted already, so it knows nothing of what he says now

class IntakeReplied(BaseModel):
    ref: str
    title: str
    what: Literal["answered", "changed", "skipped", "stopped", "unchanged", "older"]
    label: str
    was: Optional[str]
    last: bool

class IntakeSet(BaseModel):
    intake: IdeaIntake
    was: Optional[str]

class IdeaResponse(BaseModel):
    id: uuid.UUID
    title: str
    raw_description: str
    score_total: Optional[int]
    recommendation: Optional[str]
    status: str
    source: str
    created_at: datetime
    # null for an idea that was never read or asked about
    intake: Annotated[Optional[IdeaIntake], BeforeValidator(idea_intake.view)] = Field(
        default=None, validation_alias="clarification_state")
    class Config:
        from_attributes = True

class IdeaDetail(IdeaResponse):
    """One idea with its build spec, drafted after /build (src/idea_build.py), once there is one.
    Kept off the list: a spec can be 20,000 characters."""
    structured_description: Optional[str] = None

class IdeaBuildFiled(BaseModel):
    """The spec request /build filed for an idea (idea.to_spec), and the idea's short ref."""
    key: str
    level: str
    status: str
    idea_ref: str

class EventCreate(RequestModel):
    kind: str = Field(min_length=1, max_length=50)
    source: str = Field(min_length=1, max_length=30)
    # Left out: austin when source is bot, otherwise core
    module: Optional[Module] = None
    target: Optional[str] = Field(default=None, max_length=50)
    project_id: Optional[uuid.UUID] = None
    actor: Optional[str] = Field(default=None, max_length=50)
    status: str = Field(default="ok", min_length=1, max_length=20)
    payload: dict = Field(default_factory=dict)
    latency_ms: Optional[int] = Field(default=None, ge=0, le=2_147_483_647)
    cost_usd: Optional[float] = Field(default=None, ge=0, le=9_999.999999)  # NUMERIC(10, 6)

    @field_validator("payload")
    @classmethod
    def payload_can_be_stored(cls, value):
        pending = [(value, 1)]
        while pending:
            item, depth = pending.pop()
            if isinstance(item, float) and not math.isfinite(item):
                raise ValueError("cannot contain NaN or Infinity")
            if isinstance(item, (dict, list)):
                if depth > MAX_PAYLOAD_DEPTH:
                    raise ValueError(f"cannot be nested more than {MAX_PAYLOAD_DEPTH} levels deep")
                children = item.values() if isinstance(item, dict) else item
                pending.extend((child, depth + 1) for child in children)
        return value

class EventResponse(BaseModel):
    id: uuid.UUID
    seq: int  # the order events were written in
    created_at: datetime
    kind: str
    source: str
    module: str
    target: Optional[str]
    project_id: Optional[uuid.UUID]
    actor: Optional[str]
    status: str
    latency_ms: Optional[int]
    cost_usd: Optional[float]
    payload: dict
    class Config:
        from_attributes = True

class ChangeRequestCreate(RequestModel):
    model_config = ConfigDict(extra="forbid")

    project: ProjectKeyRef
    text: str = Field(min_length=1, max_length=20_000)
    model: CRModel = "claude"

    @field_validator("text")
    @classmethod
    def not_blank(cls, value):
        if not value.strip():
            raise ValueError("cannot be blank")
        return value

class ChangeRequestUpdate(RequestModel):
    """A status change, and the run details Forge records along the way."""
    model_config = ConfigDict(extra="forbid")

    status: Optional[CRStatus] = None
    branch: Optional[str] = Field(default=None, max_length=200)
    worktree_path: Optional[str] = Field(default=None, max_length=500)
    pr_url: Optional[str] = Field(default=None, max_length=500)
    pr_number: Optional[int] = Field(default=None, ge=1, le=2_147_483_647)
    turns_used: Optional[int] = Field(default=None, ge=0, le=2_147_483_647)
    error: Optional[str] = Field(default=None, max_length=20_000)

    @field_validator("status", "turns_used")
    @classmethod
    def not_null(cls, value):
        if value is None:
            raise ValueError("cannot be null")
        return value

class ChangeRequestResponse(BaseModel):
    id: uuid.UUID
    key: str
    project_id: uuid.UUID
    project_key: str
    requested_by: str
    text: str
    model: str
    status: str
    branch: Optional[str]
    worktree_path: Optional[str]
    pr_url: Optional[str]
    pr_number: Optional[int]
    turns_used: int
    error: Optional[str]
    created_at: datetime
    updated_at: datetime
    finished_at: Optional[datetime]
    hidden_at: Optional[datetime]

class ScoutResearchRequest(RequestModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=2_000)
    project: Optional[ProjectKeyRef] = None
    # True answers offline: no web search, only the local model, no sources
    sensitive: bool = False
    # True asks Grok first, with its live web and X search (src/scout/grok.py). Only the question
    # goes; never with sensitive (which wins) or for a local-only project
    live: bool = False

    @field_validator("question")
    @classmethod
    def not_blank(cls, value):
        if not value.strip():
            raise ValueError("cannot be blank")
        return value.strip()

class ScoutScanRequest(RequestModel):
    """One scan of a live project (src/scout/scans.py)."""
    model_config = ConfigDict(extra="forbid")

    project: ProjectKeyRef
    kind: Literal["growth", "competitors"]
    # True: Austin sends what came of it to Telegram
    tell: bool = False

class ScoutSource(BaseModel):
    title: str
    url: str

class ScoutResearchResponse(BaseModel):
    id: uuid.UUID
    answer: str
    sources: list[ScoutSource]
    provider_used: str
    # True: answered from the local model's own knowledge, with no search and no sources
    offline: bool
    # Why an earlier tier gave no answer (Grok for a live question, NVIDIA), in Scout's own words
    fallback_reason: Optional[str] = None

class ScoutReportItem(BaseModel):
    """One stored Scout report on the Scout page's list: the answer cut to a preview. A
    sensitive report's question and preview are left out (null) of the list; only the report
    itself (ScoutReportDetail) holds them."""
    id: uuid.UUID
    created_at: datetime
    question: Optional[str]
    project: Optional[TaskBoardProject]
    # True: asked as private, answered offline by the local model alone
    sensitive: bool
    provider_used: str
    model: str
    answer_preview: Optional[str]
    source_count: int
    fallback_reason: Optional[str]
    requested_by: str
    latency_ms: Optional[int]

class ScoutReportDetail(ScoutReportItem):
    """One stored Scout report whole. A source the page cannot link to has no url."""
    question: str
    answer_preview: str
    answer: str
    sources: list[ScoutSource]

class HermesChatRequest(RequestModel):
    model_config = ConfigDict(extra="forbid")

    message: str = Field(min_length=1, max_length=20_000)

    @field_validator("message")
    @classmethod
    def not_blank(cls, value):
        if not value.strip():
            raise ValueError("cannot be blank")
        return value.strip()

class HermesChatResponse(BaseModel):
    answer: str

class MessageResponse(BaseModel):
    message: str

# ── Approvals ─────────────────────────────────────────────────────

ApprovalStatus = Literal[APPROVAL_STATUSES]
ApprovalLevel = Literal[APPROVAL_LEVELS]
ApprovalOutcome = Literal[APPROVAL_OUTCOMES]


def _not_blank(value):
    if value is not None and not value.strip():
        raise ValueError("cannot be blank")
    return value


class ApprovalCreate(RequestModel):
    model_config = ConfigDict(extra="forbid")

    # Its type sets its level (src/approval_rules.py ACTION_LEVELS)
    type: str = Field(min_length=1, max_length=50, pattern=APPROVAL_TYPE_PATTERN)
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=20_000)
    # What will be done once approved: shown on the dashboard, read by whoever asked
    proposed_action: dict = Field(default_factory=dict)
    # The part of APEX asking, e.g. sentinel or forge
    requested_by: str = Field(min_length=1, max_length=100)
    project: Optional[ProjectKeyRef] = None
    expires_in_minutes: Optional[int] = Field(default=None, ge=1, le=60 * 24 * 30)
    # At most this level: a requester may ask for more of Hunter than its type needs, never less
    max_level: Optional[ApprovalLevel] = None
    # How to undo it, where it can be: shown with automatic (L4) actions in the morning brief
    undo: Optional[str] = Field(default=None, max_length=500)

    @field_validator("title", "description", "requested_by")
    @classmethod
    def not_blank(cls, value):
        return _not_blank(value)

    @field_validator("proposed_action")
    @classmethod
    def small_enough(cls, value):
        if _depth(value) > MAX_PAYLOAD_DEPTH:
            raise ValueError(f"must be nested at most {MAX_PAYLOAD_DEPTH} levels deep")
        return value


def _depth(value) -> int:
    depth, pending = 0, [(value, 1)]
    while pending:
        item, level = pending.pop()
        depth = max(depth, level)
        if isinstance(item, dict):
            pending.extend((v, level + 1) for v in item.values())
        elif isinstance(item, list):
            pending.extend((v, level + 1) for v in item)
    return depth


class ApprovalDecision(RequestModel):
    model_config = ConfigDict(extra="forbid")

    note: Optional[str] = Field(default=None, max_length=2_000)
    # Of a Ventures draft, to approve it: the version whose words were on the screen
    draft_version: Optional[int] = Field(default=None, ge=1)


class ApprovalConfirm(RequestModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=1, max_length=20)


class ApprovalNotified(RequestModel):
    model_config = ConfigDict(extra="forbid")

    message_id: str = Field(min_length=1, max_length=100)


class ApprovalResponse(BaseModel):
    id: uuid.UUID
    number: int
    key: str
    project_id: Optional[uuid.UUID]
    project_key: Optional[str]
    type: str
    level: str
    title: str
    description: str
    proposed_action: dict
    undo: Optional[str]
    outcome: Optional[str]
    outcome_at: Optional[datetime]
    requested_by: str
    status: str
    expires_at: Optional[datetime]
    telegram_message_id: Optional[str]
    decided_by: Optional[str]
    responded_at: Optional[datetime]
    response_note: Optional[str]
    confirm_expires_at: Optional[datetime]
    created_at: datetime
    updated_at: datetime
    # Whether the requester may now carry it out: approved, and not an L1 (Hunter acts on those)
    apex_may_act: bool


class ApprovalDecisionResponse(ApprovalResponse):
    # Only in the answer to an approve that needs confirming: the code to send back within
    # confirm_expires_at. It is never stored or shown again
    confirm_code: Optional[str] = None


class ApprovalOutcomeReport(RequestModel):
    model_config = ConfigDict(extra="forbid")

    # ok counts towards moving the type up; failed or corrected drops it back one level
    outcome: ApprovalOutcome


class ActionLevelResponse(BaseModel):
    type: str
    level: str
    level_name: str
    # The master plan's level, and whether it may ever move up
    table_level: str
    fixed: bool
    clean_runs: int
    promote_after: int
    changed_by: Optional[str]
    changed_at: Optional[datetime]
    reason: Optional[str]


class PauseRequest(RequestModel):
    model_config = ConfigDict(extra="forbid")

    reason: Optional[str] = Field(default=None, max_length=500)


class ControlResponse(BaseModel):
    paused: bool
    reason: Optional[str]
    changed_by: Optional[str]
    changed_at: Optional[datetime]
    # False when the switch was already where it was asked to be
    changed: Optional[bool] = None


# ── GPU broker (/api/gpu) ────────────────────────────────────────

class GpuHoldRequest(RequestModel):
    """A hold on the GPU work. in_use: batch jobs wait. gaming: every GPU job waits. minutes: how
    long it lasts (by default 4 hours for "manual", 3 minutes for "morpheus", which renews it)."""
    model_config = ConfigDict(extra="forbid")

    level: Literal["in_use", "gaming"]
    reason: Optional[str] = Field(default=None, max_length=200)
    minutes: Optional[int] = Field(default=None, ge=1, le=24 * 60)


class GpuHold(BaseModel):
    source: str
    level: str
    reason: Optional[str]
    until: datetime
    set_by: Optional[str]


class GpuJob(BaseModel):
    name: str
    model: str
    kind: str
    seconds: int
    waiting_for: Optional[str] = None


class GpuMemory(BaseModel):
    free_gb: Optional[float]
    total_gb: Optional[float]
    loaded: dict[str, float]
    read_at: datetime


class GpuStatusResponse(BaseModel):
    """enabled: false when GPU_BROKER is off. hold: the one that counts; holds: every one that has
    not ended. memory: the card as last read, when a model was about to load (none yet: null)."""
    enabled: bool
    slots: int
    hold: Optional[GpuHold]
    holds: list[GpuHold]
    running: list[GpuJob]
    waiting: list[GpuJob]
    memory: Optional[GpuMemory]
    # False when the source was already at that level (its end time still moves)
    changed: Optional[bool] = None


# ── Costs page (GET /api/costs) ──────────────────────────────────

class CostProjectRef(BaseModel):
    """The project a cost belongs to. deleted: a model run of a project that was since deleted."""
    id: uuid.UUID
    apex_id: str
    key: Optional[str]
    name: str
    deleted: bool = False

class IncomeFigures(BaseModel):
    """Income Ledger read from Stripe and Gumroad in the window (src/ledger), in US dollars.
    Records in another currency are counted in other_currency, not added in."""
    sales_usd: float = 0       # money in
    refunds_usd: float = 0     # refunds and disputes: zero or less (a won dispute adds back)
    fees_usd: float = 0        # what Stripe and Gumroad kept
    net_usd: float = 0         # what is left, as the sources give it
    sales: int = 0             # how many sales
    other_currency: int = 0
    partly_refunded: int = 0   # Gumroad sales refunded in part, by an amount it does not give

class CostProjectRow(BaseModel):
    """One live project: the figures written in its docs, and what the rows below add up to."""
    project: CostProjectRef
    stage: str
    monthly_cost_usd: float      # the estimate in the project's costs section
    # In its docs: the last 30 days' net income where Ledger reads it (src/ledger/totals.py),
    # otherwise an estimate. What came in over the window is income below
    monthly_revenue_usd: float
    income: IncomeFigures        # read from Stripe and Gumroad, in the window
    cost_efficiency_flag: str
    items_monthly_usd: float     # its cost items with a fixed price, per month
    per_use_items: int           # its cost items priced by use, which have no monthly figure
    model_paid_usd: float        # paid model calls in the window
    # Its own API key's cost isn't all read yet (or not at all): model_paid_usd is what is known
    model_paid_incomplete: bool
    model_plan_usd: float        # runs on a plan or login of its own, at list price: not paid

class CostItemRow(BaseModel):
    """A cost item from a project's costs section. kind is what the page groups by: recurring
    (fixed-monthly, fixed-annual), per-use, free, one-time, or other for a type it can't place."""
    id: uuid.UUID
    project: CostProjectRef
    name: str
    type: str
    kind: Literal["recurring", "per-use", "free", "one-time", "other"]
    amount_usd: Optional[float]
    monthly_usd: Optional[float]  # None when it has no monthly figure (per-use, one-time, other)
    billing_date: Optional[str]
    notes: Optional[str]

class CostServiceRow(BaseModel):
    """An active service a project uses: its vendors."""
    id: uuid.UUID
    project: CostProjectRef
    name: str
    tier: Optional[str]
    monthly_cost_usd: Optional[float]
    criticality: Optional[str]

class ModelSpendRow(BaseModel):
    """Model runs in the window, for one project (None: no project, shared) and one model."""
    project: Optional[CostProjectRef]
    provider: str
    model: str
    on_plan: bool         # cost_usd is the list price of runs on a plan: nothing was paid
    runs: int
    failed: int
    unpriced: int         # runs that reported no cost
    cost_usd: float

class CostTotals(BaseModel):
    projects_monthly_usd: float   # the projects' own estimates added up
    items_monthly_usd: float
    revenue_monthly_usd: float
    model_paid_usd: float
    model_paid_incomplete: bool   # some project's is
    model_plan_usd: float
    shared_model_paid_usd: float  # paid model calls that belong to no project
    income: IncomeFigures         # every project's and the shared income, in the window
    shared_income: IncomeFigures  # income of no live project: a product or key not mapped

class IncomeSourceRow(BaseModel):
    """One Stripe key or the Gumroad token, and how its last read went. Never the key."""
    source: Literal["stripe", "gumroad"]
    account: str
    name: str
    configured: bool  # False: its key was taken out; what it read still counts
    last_run_at: Optional[datetime]
    last_ok_at: Optional[datetime]
    error: Optional[str]  # what went wrong or was left out, in Ledger's own words
    last_read: Optional[int]

class CostsResponse(BaseModel):
    days: int
    since: datetime
    totals: CostTotals
    projects: list[CostProjectRow]
    items: list[CostItemRow]
    services: list[CostServiceRow]
    models: list[ModelSpendRow]
    income_sources: list[IncomeSourceRow]


# ── Machine page (src/machine) ────────────────────────────────────

MachineSensor = Annotated[str, Field(pattern=MACHINE_SENSOR_PATTERN, max_length=MACHINE_MAX_SENSOR_CHARS)]

class MachineReadingNow(BaseModel):
    sensor: str
    value: float
    unit: str
    source: str
    taken_at: datetime

class MachineSourceState(BaseModel):
    """nvidia (nvidia-smi), linux (WSL's CPU, memory and disks) or windows (the Windows agent)."""
    source: str
    last_seen: Optional[datetime]  # None: never, within the readings kept
    connected: bool                # a reading within the last few minutes

class MachineAlertItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    rule: str
    sensor: str
    severity: str
    threshold: float
    value: float  # the latest reading while it lasted
    peak: float
    started_at: datetime
    ended_at: Optional[datetime]
    ended_why: Optional[Literal["clear", "stale"]]  # back under the limit, or no readings any more

class MachineNowResponse(BaseModel):
    sensors: list[MachineReadingNow]
    sources: list[MachineSourceState]
    alerts: list[MachineAlertItem]  # the open ones
    unused_fans: list[str]  # of the sensors: fan plugs that never turned, so nothing is on them

class MachinePoint(BaseModel):
    start: datetime
    avg: float
    min: float
    max: float

class MachineSeries(BaseModel):
    sensor: str
    unit: str
    points: list[MachinePoint]

class MachineHistoryResponse(BaseModel):
    hours: int
    step_seconds: int  # how long each point is
    resolution: Literal["readings", "hourly"]  # from every reading, or from the hourly rows
    series: list[MachineSeries]

class MachineRuleItem(BaseModel):
    id: str
    sensors: str  # * stands for one part of the name
    label: str
    over: float
    clear: float
    minutes: int
    severity: str
    unit: str

class MachineReadingIn(BaseModel):
    sensor: MachineSensor
    value: float

class MachineReadingsIn(BaseModel):
    """Readings from the Windows side (src/machine/windows.py)."""
    source: Literal["windows"]
    taken_at: Optional[datetime] = None
    readings: list[MachineReadingIn] = Field(min_length=1, max_length=MACHINE_MAX_READINGS)

    @field_validator("taken_at")
    @classmethod
    def taken_at_has_a_zone(cls, value):
        if value is not None and value.tzinfo is None:
            raise ValueError("taken_at needs a time zone, e.g. 2026-12-21T21:30:00Z")
        return value

class MachineReadingsStored(BaseModel):
    stored: int

class MorpheusStatus(BaseModel):
    """Whether APEX can reach the Windows agent, and what it may ask it for (its choices come
    from the agent's own settings file)."""
    configured: bool
    reachable: bool
    version: Optional[str] = None
    actions: dict[str, str]
    choices: Optional[dict] = None
    error: Optional[str] = None

class MorpheusActionIn(RequestModel):
    """One action for the Windows agent. It is filed as an approval request (machine.control,
    L2) and carried out once approved. value: the plan, config or profile's name, or the
    display timeout in minutes; none for ups_status."""
    model_config = ConfigDict(extra="forbid")

    action: Literal["power_plan", "display_timeout", "fan_config", "rgb_profile", "ups_status"]
    value: Optional[Union[Annotated[StrictStr, Field(min_length=1, max_length=40)],
                          Annotated[StrictInt, Field(ge=0, le=600)]]] = None
    reason: Optional[str] = Field(default=None, max_length=300)

class MorpheusActionFiled(BaseModel):
    key: str
    level: str
    status: str
    outcome: Optional[str] = None

class MachineModeIn(RequestModel):
    """A machine mode (src/machine/modes.py), filed as one approval request (machine.mode, L2)."""
    model_config = ConfigDict(extra="forbid")

    mode: Literal["normal", "quiet_build", "covert_sleep", "high_performance"]
    reason: Optional[str] = Field(default=None, max_length=300)

class MachinePowerIn(RequestModel):
    """Shut the PC down or restart it: one approval request (machine.shutdown or machine.reboot,
    L3: Hunter approves, then confirms the code)."""
    model_config = ConfigDict(extra="forbid")

    action: Literal["shutdown", "reboot"]
    reason: Optional[str] = Field(default=None, max_length=300)

class MachineModeStep(BaseModel):
    action: str
    value: Optional[Union[StrictStr, StrictInt]] = None

class MachineModeExtra(MachineModeStep):
    """A mode's fan or light step. set_up: whether the agent's settings list it (it runs with
    the mode only then); None while the agent isn't answering."""
    set_up: Optional[bool] = None

class MachineModeItem(BaseModel):
    name: str
    label: str
    about: str
    steps: list[MachineModeStep]
    extras: list[MachineModeExtra] = []

class MachineModeRequest(BaseModel):
    mode: str
    label: str
    key: str
    status: str
    at: Optional[datetime] = None

class MachineModes(BaseModel):
    """The modes, the one last switched to with success, and a mode request still waiting."""
    modes: list[MachineModeItem]
    agent_reachable: bool = False
    current: Optional[MachineModeRequest] = None
    waiting: Optional[MachineModeRequest] = None

class FanHeat(BaseModel):
    """One part's temperatures in one Fan Control profile, from normal use (src/machine/fan_check.py)."""
    part: str
    label: str
    target_c: int  # what the profile should keep it under
    limit_c: int   # the maker's own limit
    idle_c: Optional[float] = None  # None: not seen for long enough
    idle_minutes: int = 0
    load_c: Optional[float] = None
    load_minutes: int = 0
    hot_minutes: int = 0

class FanProfile(BaseModel):
    name: str
    label: str
    verdict: str  # change, good, watching or skipped
    summary: str
    since: Optional[datetime] = None  # only readings from then on count
    heat: list[FanHeat]

class FanAdvice(BaseModel):
    """One suggested change to a profile's curves. Hunter makes it in Fan Control himself."""
    id: uuid.UUID
    profile: str
    label: str
    state: str  # open, made, changed, skipped, replaced or over
    state_words: str
    at: datetime
    closed_at: Optional[datetime] = None
    why: list[str]
    changes: list[str]
    after: Optional[str] = None  # what the next look found
    checking: bool = False       # made, and not measured again yet

class FanActive(BaseModel):
    profile: Optional[str] = None  # None: a config the agent's settings don't list
    label: Optional[str] = None
    at: datetime

class FanOverview(BaseModel):
    """The fan curve check: where each profile stands, and every change it suggested."""
    enabled: bool
    looked_at: Optional[datetime] = None
    problem: Optional[str] = None
    active: Optional[FanActive] = None
    profiles: list[FanProfile]
    advice: list[FanAdvice]

class FanAnswer(RequestModel):
    """What Hunter did with the open change of a profile."""
    model_config = ConfigDict(extra="forbid")

    done: bool  # false: he won't make it
    # The change he saw, so that an answer never lands on one that took its place meanwhile
    advice_id: Optional[str] = Field(default=None, max_length=40)

class PowerEventItem(BaseModel):
    """One entry in the power event log (src/machine/power.py)."""
    model_config = ConfigDict(from_attributes=True)
    id: int
    at: datetime
    kind: str
    source: str
    on_battery: Optional[bool]
    charge_pct: Optional[float]
    runtime_min: Optional[float]
    detail: Optional[str]
    drill: bool

class PowerSettings(BaseModel):
    """The UPS watch's settings (.env): where the UPS is read, and what a power loss does."""
    source: str  # off, morpheus, nut or apcupsd
    shutdown: bool  # false: a power loss is logged and told, nothing else
    cancel_minutes: int
    critical_charge_pct: int
    critical_runtime_min: int
    stop_projects: list[str]

class PowerNow(BaseModel):
    """The UPS's last reading and the outage going on, if any."""
    model_config = ConfigDict(from_attributes=True)
    source: Optional[str] = None
    signal: bool = False
    on_battery: Optional[bool] = None
    charge_pct: Optional[float] = None
    runtime_min: Optional[float] = None
    low_battery: bool = False
    read_at: Optional[datetime] = None
    outage_started_at: Optional[datetime] = None
    # When the cancel window ends and the safe shutdown starts (None: no countdown)
    due_at: Optional[datetime] = None
    cancelled_by: Optional[str] = None
    cancelled_at: Optional[datetime] = None
    # filed, running, done, failed or cancelled; None: no flow yet
    stage: Optional[str] = None
    stage_at: Optional[datetime] = None
    request_key: Optional[str] = None
    drill: bool = False

class PowerStatus(BaseModel):
    settings: PowerSettings
    now: PowerNow
    events: list[PowerEventItem]
    # Containers the flow stopped that wait to be started again
    stopped_containers: list[str]


# ── Integrations page (GET /api/integrations) ────────────────────

class IntegrationProjectRef(BaseModel):
    id: uuid.UUID
    apex_id: str
    key: Optional[str]
    name: str

class GithubCommit(BaseModel):
    sha: str
    message: Optional[str]
    author: Optional[str]
    at: Optional[datetime]
    url: str

class GithubPullRequest(BaseModel):
    number: int
    title: str
    author: Optional[str]
    draft: bool
    updated_at: Optional[datetime]
    # One of CI_STATES (src/github_ingest.py); None: not read (only the newest ones are)
    ci: Optional[str]
    # True: ci is from an earlier read of the same head commit (a time limit skipped it now)
    ci_carried: bool = False
    url: str

class GithubStatus(BaseModel):
    """A project's GitHub repo as the ingestor last read it.

    state: not_set (no github_repo), unsupported (not a GitHub repo address), waiting (not read
    yet), ok, stale (no good read for a while: the ingestor is off or not running) or error (the
    last read failed; the data shown is the last good one)."""
    state: Literal["not_set", "unsupported", "waiting", "ok", "stale", "error"]
    repo: Optional[str] = None
    url: Optional[str] = None
    default_branch: Optional[str] = None
    visibility: Optional[str] = None
    pushed_at: Optional[datetime] = None
    last_commit: Optional[GithubCommit] = None
    commits_7d: Optional[int] = None
    # True: there were at least this many (one page), maybe more
    commits_7d_capped: bool = False
    ci: Optional[str] = None
    open_pr_count: Optional[int] = None
    # True: at least this many open PRs (every page counted was full), maybe more
    open_pr_count_capped: bool = False
    open_prs: list[GithubPullRequest] = []
    checked_at: Optional[datetime] = None
    ok_at: Optional[datetime] = None
    error: Optional[str] = None

class IntegrationService(BaseModel):
    """A service the project's docs list (docs/integrations.md)."""
    id: uuid.UUID
    name: str
    purpose: str
    tier: Optional[str]
    status: Optional[str]
    criticality: Optional[str]
    # Only an http(s) address, else None
    dashboard_url: Optional[str]

class FeedFact(BaseModel):
    label: str
    value: str
    url: Optional[str] = None  # only https
    at: Optional[datetime] = None

class FeedStatus(BaseModel):
    """One part of a project as a service ingestor (src/service_ingest) or Ledger last read it.

    state: waiting (set up, not read yet), ok, stale (no good read for a while) or error (the
    last read failed; the data shown is the last good one). health is the service's own state:
    good, warn (deploying, a failed deploy with an older one live), bad (down, suspended,
    paused) or unknown."""
    source: Literal["railway", "render", "supabase", "search_console", "ga4", "anthropic", "stripe", "gumroad"]
    source_name: str
    target: str
    name: Optional[str] = None
    state: Literal["waiting", "ok", "stale", "error"]
    health: Literal["good", "warn", "bad", "unknown"] = "unknown"
    status: Optional[str] = None
    url: Optional[str] = None
    facts: list[FeedFact] = []
    note: Optional[str] = None
    checked_at: Optional[datetime] = None
    ok_at: Optional[datetime] = None
    error: Optional[str] = None

class IntegrationProject(BaseModel):
    project: IntegrationProjectRef
    github: GithubStatus
    services: list[IntegrationService]
    # Railway, Render, Supabase, Search Console, GA4, Stripe and Gumroad, in that order
    feeds: list[FeedStatus] = []

class GithubIngestInfo(BaseModel):
    enabled: bool
    interval_minutes: int
    # The newest read of any repo
    last_checked_at: Optional[datetime]

class ServiceIngestInfo(BaseModel):
    enabled: bool
    interval_minutes: int
    # The newest read of any target
    last_checked_at: Optional[datetime]
    # The sources with something set up to read, as in FeedStatus.source
    sources: list[str]

class IntegrationsResponse(BaseModel):
    github_ingest: GithubIngestInfo
    service_ingest: ServiceIngestInfo
    projects: list[IntegrationProject]
