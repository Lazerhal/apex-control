import uuid
from datetime import datetime, date
from sqlalchemy import (
    Column, String, Text, Boolean, Integer, BigInteger, Numeric, Float, REAL, LargeBinary, Unicode,
    DateTime, Date, ForeignKey, ARRAY, Enum as SAEnum,
    UniqueConstraint, CheckConstraint, Index, Identity, text
)
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func
import enum
from src.db.base import Base
from src.approval_rules import LEVELS as APPROVAL_LEVELS, OUTCOMES as APPROVAL_OUTCOMES, STATUSES as APPROVAL_STATUSES
from src.grok_rules import LEARN_KINDS as GROK_LEARN_KINDS, LESSON_KINDS as GROK_LESSON_KINDS, LESSON_SOURCES as GROK_LESSON_SOURCES, LESSON_STATUSES as GROK_LESSON_STATUSES, MAX_ABOUT as GROK_MAX_ABOUT, MAX_LESSON as GROK_MAX_LESSON, REPO_PATTERN as GROK_REPO_PATTERN
from src.forge_rules import CR_MODELS, CR_STATUSES, MODULES, PROJECT_KEY_PATTERN, sql_list
from src.ledger.rules import KINDS as INCOME_KINDS, SOURCES as INCOME_SOURCES
from src.ledger.rules import CLAUDE_ORIGINS, CLAUDE_TOKEN_KINDS
from src.ledger.rules import (
    BILLING as LEDGER_BILLING, CRITICALITY as LEDGER_CRITICALITY,
    DEPENDENCY_STATUSES as LEDGER_DEPENDENCY_STATUSES,
    PURCHASE_SOURCES as LEDGER_PURCHASE_SOURCES, VENDOR_CATEGORIES as LEDGER_CATEGORIES,
    VENDOR_SOURCES as LEDGER_SOURCES, VENDOR_STATUSES as LEDGER_STATUSES)
from src.machine.power_rules import EVENT_KINDS as POWER_EVENT_KINDS, EVENT_SOURCES as POWER_EVENT_SOURCES, STAGES as POWER_STAGES, UPS_SOURCES
from src.machine.sensors import SOURCES as MACHINE_SOURCES
from src.scribe.prompt_rules import (
    KINDS as PROMPT_KINDS, MAX_LINK as PROMPT_MAX_LINK, MAX_MODEL as PROMPT_MAX_MODEL,
    MAX_PROVIDER as PROMPT_MAX_PROVIDER, MAX_TITLE as PROMPT_MAX_TITLE, SOURCES as PROMPT_SOURCES)


# ── Enums ─────────────────────────────────────────────────────────

class ProjectType(str, enum.Enum):
    product_tool = "product-tool"
    content_engine = "content-engine"
    saas = "saas"
    governed_system = "governed-system"
    infrastructure = "infrastructure"
    idea = "idea"

class ProjectStage(str, enum.Enum):
    idea = "idea"
    planning = "planning"
    active_development = "active-development"
    live = "live"
    paused = "paused"
    # Set aside: listed on the Projects page, left out of the Tasks, Findings and Reports pages,
    # the counts and the morning brief (not_parked below) until it moves to another stage
    parked = "parked"
    retired = "retired"

class TaskPriority(str, enum.Enum):
    critical = "critical"
    high = "high"
    medium = "medium"
    low = "low"
    backlog = "backlog"

class TaskType(str, enum.Enum):
    bug = "bug"
    feature = "feature"
    improvement = "improvement"
    infrastructure = "infrastructure"
    documentation = "documentation"
    research = "research"
    security = "security"

class IssueSeverity(str, enum.Enum):
    critical = "critical"
    high = "high"
    medium = "medium"
    low = "low"

class IssueType(str, enum.Enum):
    bug = "bug"
    security = "security"
    performance = "performance"
    ux = "ux"
    debt = "debt"
    missing_feature = "missing-feature"


# ── Core Tables ───────────────────────────────────────────────────

class Project(Base):
    __tablename__ = "projects"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    apex_id = Column(String(30), unique=True, nullable=False)
    # Short project key such as APX or GGD; change requests are numbered under it
    key = Column(String(5))
    name = Column(String(60), nullable=False)
    type = Column(String(20), nullable=False)
    stage = Column(String(30), nullable=False, default="planning")
    owner = Column(String(100), nullable=False, default="Hunter Lazenby")
    short_description = Column(Text)
    goal = Column(Text)
    status_note = Column(Text)
    live_url = Column(String(500))
    internal_url = Column(String(500))
    github_repo = Column(String(500))
    repo_visibility = Column(String(10))
    primary_branch = Column(String(50), default="main")
    local_path = Column(String(500))
    monthly_cost_usd = Column(Numeric(10, 2), default=0)
    monthly_revenue_usd = Column(Numeric(10, 2), default=0)
    cost_efficiency_flag = Column(String(20), default="healthy")
    completeness_score = Column(Integer, default=0)
    metadata_ = Column("metadata", JSONB, default=dict)
    deleted_at = Column(DateTime(timezone=True))
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    # Relationships
    tasks = relationship("Task", back_populates="project", cascade="all, delete-orphan")
    notes = relationship("Note", back_populates="project", cascade="all, delete-orphan")
    decisions = relationship("Decision", back_populates="project", cascade="all, delete-orphan")
    known_issues = relationship("KnownIssue", back_populates="project", cascade="all, delete-orphan")
    risks = relationship("Risk", back_populates="project", cascade="all, delete-orphan")
    cost_items = relationship("CostItem", back_populates="project", cascade="all, delete-orphan")
    services = relationship("Service", back_populates="project", cascade="all, delete-orphan")
    env_vars = relationship("EnvVarRequirement", back_populates="project", cascade="all, delete-orphan")
    metric_snapshots = relationship("MetricSnapshot", back_populates="project", cascade="all, delete-orphan")
    recommendations = relationship("Recommendation", back_populates="project", cascade="all, delete-orphan")
    handoffs = relationship("Handoff", back_populates="project", cascade="all, delete-orphan")
    experiments = relationship("Experiment", back_populates="project", cascade="all, delete-orphan")
    doc_sync_state = relationship("DocSyncState", back_populates="project", uselist=False, cascade="all, delete-orphan")
    approval_requests = relationship("ApprovalRequest", back_populates="project", cascade="all, delete-orphan")
    change_requests = relationship("ChangeRequest", back_populates="project", cascade="all, delete-orphan")

    __table_args__ = (
        CheckConstraint(f"key ~ '{PROJECT_KEY_PATTERN}'", name="ck_projects_key_format"),
        # A deleted project's key may be reused
        Index("uq_projects_key_live", "key", unique=True, postgresql_where=text("deleted_at IS NULL")),
    )


def not_parked():
    """For a query's where(): leaves out parked projects, whose tasks, findings and requests stay
    stored and come back when the project moves to another stage."""
    return Project.stage != ProjectStage.parked.value


class Idea(Base):
    __tablename__ = "ideas"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    title = Column(String(120), nullable=False)
    raw_description = Column(Text, nullable=False)
    structured_description = Column(Text)
    clarification_state = Column(JSONB, default=dict)
    score_total = Column(Integer)
    score_breakdown = Column(JSONB)
    score_explanation = Column(Text)
    recommendation = Column(String(30))
    promoted_to_project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id"))
    status = Column(String(20), default="new")
    source = Column(String(50), default="telegram")
    deleted_at = Column(DateTime(timezone=True))
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class Task(Base):
    __tablename__ = "tasks"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    parent_task_id = Column(UUID(as_uuid=True), ForeignKey("tasks.id"))
    apex_task_id = Column(String(10))
    title = Column(String(300), nullable=False)
    description = Column(Text)
    priority = Column(String(20), nullable=False, default="medium")
    type = Column(String(30), nullable=False, default="feature")
    estimated_effort = Column(String(20))
    assigned_to = Column(String(100))
    blocked_by = Column(ARRAY(Text))
    status = Column(String(20), default="open")
    completed_at = Column(DateTime(timezone=True))
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    project = relationship("Project", back_populates="tasks")
    # subtasks relationship defined in migration v2 to avoid self-referential complexity


class Note(Base):
    __tablename__ = "notes"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    content = Column(Text, nullable=False)
    source = Column(String(50), default="dashboard")
    tags = Column(ARRAY(Text), default=list)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    project = relationship("Project", back_populates="notes")


class Decision(Base):
    __tablename__ = "decisions"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    apex_decision_id = Column(String(10))
    date = Column(Date, nullable=False, server_default=func.current_date())
    title = Column(String(200), nullable=False)
    context = Column(Text)
    options_considered = Column(ARRAY(Text))
    decision_made = Column(Text, nullable=False)
    rationale = Column(Text, nullable=False)
    made_by = Column(String(100), default="Hunter Lazenby")
    revisit_trigger = Column(Text)
    # The apex_decision_id of the project's later decision that took its place. NULL: it stands
    replaced_by = Column(String(10))
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    project = relationship("Project", back_populates="decisions")


class KnownIssue(Base):
    __tablename__ = "known_issues"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    apex_issue_id = Column(String(10))
    description = Column(Text, nullable=False)
    severity = Column(String(10), nullable=False)
    type = Column(String(30), nullable=False)
    discovered_date = Column(Date)
    workaround = Column(Text)
    fix_status = Column(String(20), default="open")
    resolved_at = Column(DateTime(timezone=True))
    linked_task_id = Column(UUID(as_uuid=True), ForeignKey("tasks.id"))
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    project = relationship("Project", back_populates="known_issues")


class Risk(Base):
    __tablename__ = "risks"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    apex_risk_id = Column(String(10))
    title = Column(String(200), nullable=False)
    description = Column(Text, nullable=False)
    likelihood = Column(String(10), nullable=False)
    impact = Column(String(10), nullable=False)
    mitigation = Column(Text, nullable=False)
    status = Column(String(20), default="open")
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    project = relationship("Project", back_populates="risks")


class CostItem(Base):
    __tablename__ = "cost_items"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    name = Column(String(100), nullable=False)
    type = Column(String(20), nullable=False)
    amount_usd = Column(Numeric(10, 4), nullable=False, default=0)
    billing_date = Column(String(50))
    notes = Column(Text)
    active = Column(Boolean, default=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    project = relationship("Project", back_populates="cost_items")


class Service(Base):
    __tablename__ = "services"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    name = Column(String(100), nullable=False)
    purpose = Column(Text, nullable=False)
    tier = Column(String(50))
    monthly_cost_usd = Column(Numeric(10, 2), default=0)
    dashboard_url = Column(String(500))
    criticality = Column(String(20), nullable=False, default="important")
    status = Column(String(20), default="active")
    notes = Column(Text)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    project = relationship("Project", back_populates="services")


class EnvVarRequirement(Base):
    __tablename__ = "env_var_requirements"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    var_name = Column(String(100), nullable=False)
    purpose = Column(Text, nullable=False)
    required = Column(Boolean, default=True)
    stored_in = Column(String(200))
    sensitive = Column(Boolean, default=True)
    present = Column(Boolean, default=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    project = relationship("Project", back_populates="env_vars")


class MetricSnapshot(Base):
    __tablename__ = "metric_snapshots"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    metric_name = Column(String(100), nullable=False)
    value = Column(Numeric(14, 4))
    value_text = Column(String(200))
    unit = Column(String(30))
    source = Column(String(50), nullable=False)
    period_start = Column(Date)
    period_end = Column(Date)
    snapshot_at = Column(DateTime(timezone=True), server_default=func.now())

    project = relationship("Project", back_populates="metric_snapshots")

    __table_args__ = (
        Index("idx_metric_snapshots_project_metric",
              "project_id", "metric_name", "snapshot_at"),
    )


class Recommendation(Base):
    __tablename__ = "recommendations"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    generated_at = Column(DateTime(timezone=True), server_default=func.now())
    type = Column(String(30), nullable=False)
    severity = Column(String(10), nullable=False)
    title = Column(String(200), nullable=False)
    rationale = Column(Text, nullable=False)
    supporting_signals = Column(ARRAY(Text))
    estimated_effort = Column(String(10))
    expected_benefit = Column(Text)
    suggested_action = Column(Text)
    status = Column(String(20), default="new")
    reviewed_at = Column(DateTime(timezone=True))
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    project = relationship("Project", back_populates="recommendations")


class Handoff(Base):
    __tablename__ = "handoffs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    session_date = Column(Date, nullable=False, server_default=func.current_date())
    session_tool = Column(String(100))
    what_was_done = Column(Text, nullable=False)
    what_remains = Column(Text, nullable=False)
    what_is_blocked = Column(Text, nullable=False, default="Nothing")
    next_model_should = Column(Text, nullable=False)
    context_pack_id = Column(String(100))
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    project = relationship("Project", back_populates="handoffs")


class Experiment(Base):
    __tablename__ = "experiments"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    apex_exp_id = Column(String(10))
    title = Column(String(200), nullable=False)
    hypothesis = Column(Text, nullable=False)
    method = Column(Text, nullable=False)
    start_date = Column(Date, nullable=False)
    end_date = Column(Date)
    result = Column(Text)
    conclusion = Column(String(20))
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    project = relationship("Project", back_populates="experiments")


class DocSyncState(Base):
    __tablename__ = "doc_sync_states"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, unique=True)
    sync_status = Column(String(20), nullable=False, default="in_sync")
    last_db_write = Column(DateTime(timezone=True))
    last_markdown_write = Column(DateTime(timezone=True))
    last_sync_check = Column(DateTime(timezone=True))
    last_github_commit = Column(DateTime(timezone=True))
    freshness_warning = Column(Boolean, default=False)
    conflict_details = Column(Text)
    schema_version = Column(String(10), default="1.0")
    # {path: text} of the project's files as APEX last wrote them, to see what someone changed
    written_files = Column(JSONB)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    project = relationship("Project", back_populates="doc_sync_state")


class ApprovalRequest(Base):
    """Something APEX wants to do that Hunter decides on, or is told about. Rules and levels:
    src/approval_rules.py."""
    __tablename__ = "approval_requests"
    __table_args__ = (
        CheckConstraint(f"status IN {sql_list(APPROVAL_STATUSES)}", name="ck_approval_requests_status"),
        CheckConstraint(f"level IN {sql_list(APPROVAL_LEVELS)}", name="ck_approval_requests_level"),
        CheckConstraint(f"outcome IS NULL OR outcome IN {sql_list(APPROVAL_OUTCOMES)}",
                        name="ck_approval_requests_outcome"),
        Index("idx_approval_requests_status_created", "status", "created_at"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # The short reference, A-<number>, for Telegram and the dashboard
    number = Column(Integer, Identity(), nullable=False, unique=True)
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id"))
    type = Column(String(50), nullable=False)
    level = Column(String(2), nullable=False, server_default="L2")
    title = Column(String(200), nullable=False)
    description = Column(Text, nullable=False)
    proposed_action = Column(JSONB, nullable=False)
    requested_by = Column(String(100), nullable=False)
    status = Column(String(20), nullable=False, server_default="pending")
    expires_at = Column(DateTime(timezone=True))
    # Set once Austin has told Hunter about it, so a restart does not tell him again
    telegram_message_id = Column(String(100))
    # dashboard:<username>, telegram, auto or the requester (a cancel)
    decided_by = Column(String(100))
    responded_at = Column(DateTime(timezone=True))
    response_note = Column(Text)
    # While awaiting_confirm: the code's hash, where it was asked for, and until when it works
    confirm_code_hash = Column(String(64))
    confirm_channel = Column(String(20))
    confirm_expires_at = Column(DateTime(timezone=True))
    # How to undo it, where it can be: shown with the L4 actions in the morning brief
    undo = Column(Text)
    # Once acted on: ok, failed or corrected (src/approval_rules.py OUTCOMES), and by whom
    outcome = Column(String(10))
    outcome_by = Column(String(100))
    outcome_at = Column(DateTime(timezone=True))
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    project = relationship("Project", back_populates="approval_requests")


class ActionLevel(Base):
    """A type's level once it has moved from the master plan's table (src/approval_rules.py),
    and its clean runs in a row since its level last changed. No row: the table's level, no runs."""
    __tablename__ = "action_levels"
    __table_args__ = (
        CheckConstraint(f"level IN {sql_list(APPROVAL_LEVELS)}", name="ck_action_levels_level"),
    )

    type = Column(String(50), primary_key=True)
    level = Column(String(2), nullable=False)
    clean_runs = Column(Integer, nullable=False, server_default="0")
    # Set once Austin has offered to move it up, so it is offered once per level
    offered_at = Column(DateTime(timezone=True))
    changed_by = Column(String(100))
    changed_at = Column(DateTime(timezone=True))
    reason = Column(Text)


class ControlState(Base):
    """APEX-wide switches, one row (id 1). paused: /pause in Telegram or Pause on the dashboard.

    While paused the Forge worker starts no new build, the overnight batch does not run and no
    approval request is approved automatically. Work already running finishes."""
    __tablename__ = "control_state"
    __table_args__ = (CheckConstraint("id = 1", name="ck_control_state_one_row"),)

    id = Column(Integer, primary_key=True, default=1)
    paused = Column(Boolean, nullable=False, server_default=text("false"))
    reason = Column(Text)
    changed_by = Column(String(100))
    changed_at = Column(DateTime(timezone=True))


class GpuPresence(Base):
    """A hold on the GPU work (src/gpu_broker.py), one row per source: "manual" (/gpu in Telegram,
    or the API), "morpheus" (the Windows-side agent) and "ups" (the safe-shutdown flow). in_use: batch jobs wait. gaming:
    every GPU job waits. A row past its until no longer counts; clearing a hold deletes its row."""
    __tablename__ = "gpu_presence"
    __table_args__ = (
        CheckConstraint("source IN ('manual', 'morpheus', 'ups')", name="ck_gpu_presence_source"),
        CheckConstraint("level IN ('in_use', 'gaming')", name="ck_gpu_presence_level"),
    )

    source = Column(String(20), primary_key=True)
    level = Column(String(10), nullable=False)
    reason = Column(Text)
    until = Column(DateTime(timezone=True), nullable=False)
    set_by = Column(String(100))
    set_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class MachineState(Base):
    __tablename__ = "machine_state"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    mode = Column(String(20), nullable=False, default="normal")
    fan_profile = Column(String(50))
    rgb_state = Column(String(20), default="on")
    display_state = Column(String(20), default="on")
    jobs_paused = Column(Boolean, default=False)
    ups_on_battery = Column(Boolean, default=False)
    ups_battery_pct = Column(Integer)
    ups_runtime_minutes = Column(Integer)
    notes = Column(Text)
    set_at = Column(DateTime(timezone=True), server_default=func.now())
    set_by = Column(String(50), default="manual")


class MachineStateHistory(Base):
    __tablename__ = "machine_state_history"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    previous_mode = Column(String(20))
    new_mode = Column(String(20))
    changed_by = Column(String(50))
    reason = Column(Text)
    changed_at = Column(DateTime(timezone=True), server_default=func.now())


class PowerEvent(Base):
    """One entry in the power event log (src/machine/power.py): the UPS's signal found or lost,
    mains lost or back, a low battery, and every part of the safe-shutdown flow. With the UPS's
    figures at that moment where APEX had them. drill: from a simulated power loss."""
    __tablename__ = "power_events"
    __table_args__ = (
        CheckConstraint(f"kind IN {sql_list(POWER_EVENT_KINDS)}", name="ck_power_events_kind"),
        CheckConstraint(f"source IN {sql_list(POWER_EVENT_SOURCES)}", name="ck_power_events_source"),
        Index("idx_power_events_at", "at"),
    )

    id = Column(BigInteger, Identity(), primary_key=True)
    at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    kind = Column(String(30), nullable=False)
    source = Column(String(20), nullable=False)
    on_battery = Column(Boolean)
    charge_pct = Column(Float)
    runtime_min = Column(Float)
    detail = Column(Text)
    drill = Column(Boolean, nullable=False, server_default=text("false"))


class PowerState(Base):
    """Where the UPS watch stands, one row (id 1): the UPS's last reading, the outage going on
    (if any), its cancel window, and how far the safe-shutdown flow got."""
    __tablename__ = "power_state"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_power_state_one_row"),
        CheckConstraint(f"source IS NULL OR source IN {sql_list((*UPS_SOURCES, 'drill'))}",
                        name="ck_power_state_source"),
        CheckConstraint(f"stage IS NULL OR stage IN {sql_list(POWER_STAGES)}",
                        name="ck_power_state_stage"),
    )

    id = Column(Integer, primary_key=True, default=1)
    # The last reading: None while APEX has none
    source = Column(String(20))
    on_battery = Column(Boolean)
    charge_pct = Column(Float)
    runtime_min = Column(Float)
    low_battery = Column(Boolean, nullable=False, server_default=text("false"))
    read_at = Column(DateTime(timezone=True))
    # Whether readings come in: false once none came for a while (signal_lost was logged)
    signal = Column(Boolean, nullable=False, server_default=text("false"))
    # The outage going on: when mains went, and when the cancel window ends (None: no countdown,
    # as with UPS_SHUTDOWN=false). cancelled_*: Hunter's /ups cancel for this outage
    outage_started_at = Column(DateTime(timezone=True))
    due_at = Column(DateTime(timezone=True))
    cancelled_by = Column(String(100))
    cancelled_at = Column(DateTime(timezone=True))
    low_told = Column(Boolean, nullable=False, server_default=text("false"))
    # The flow: its approval request (machine.ups_shutdown) and how far it got
    request_id = Column(UUID(as_uuid=True), ForeignKey("approval_requests.id", ondelete="SET NULL"))
    stage = Column(String(20))
    stage_at = Column(DateTime(timezone=True))
    # A simulated power loss (python -m src.machine.power drill) is going on
    drill = Column(Boolean, nullable=False, server_default=text("false"))
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class MachineReading(Base):
    """One reading of one machine sensor (src/machine): gpu0.temp_c, cpu.util_pct and so on.
    Kept for RAW_DAYS (src/machine/store.py); older ones live on as hourly figures."""
    __tablename__ = "machine_readings"
    __table_args__ = (
        CheckConstraint(f"source IN {sql_list(MACHINE_SOURCES)}", name="ck_machine_readings_source"),
        Index("idx_machine_readings_sensor_taken", "sensor", "taken_at"),
        Index("idx_machine_readings_taken", "taken_at"),
    )

    id = Column(BigInteger, Identity(), primary_key=True)
    taken_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    source = Column(String(20), nullable=False)
    sensor = Column(String(100), nullable=False)
    value = Column(Float, nullable=False)


class MachineReadingHourly(Base):
    """A sensor's readings in one hour: lowest, highest, average and how many. Kept for
    HOURLY_DAYS."""
    __tablename__ = "machine_readings_hourly"

    sensor = Column(String(100), primary_key=True)
    hour = Column(DateTime(timezone=True), primary_key=True)
    source = Column(String(20), nullable=False)
    min_value = Column(Float, nullable=False)
    max_value = Column(Float, nullable=False)
    avg_value = Column(Float, nullable=False)
    samples = Column(Integer, nullable=False)


class MachineAlert(Base):
    """A sensor past an alert rule's limit (src/machine/alerts.py), from when it started until it
    was back under the rule's clear level. At most one open alert per rule and sensor."""
    __tablename__ = "machine_alerts"
    __table_args__ = (
        CheckConstraint("severity IN ('warning', 'critical')", name="ck_machine_alerts_severity"),
        CheckConstraint("ended_why IS NULL OR ended_why IN ('clear', 'stale')",
                        name="ck_machine_alerts_ended_why"),
        Index("uq_machine_alerts_open", "rule", "sensor", unique=True,
              postgresql_where=text("ended_at IS NULL")),
        Index("idx_machine_alerts_started", "started_at"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    rule = Column(String(50), nullable=False)
    sensor = Column(String(100), nullable=False)
    severity = Column(String(10), nullable=False)
    threshold = Column(Float, nullable=False)
    # The latest reading while it lasted, and the furthest past the limit
    value = Column(Float, nullable=False)
    peak = Column(Float, nullable=False)
    started_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    ended_at = Column(DateTime(timezone=True))
    # clear: back under the clear level; stale: the sensor stopped sending
    ended_why = Column(String(10))
    # The approval requests (sentinel.monitor.alert) that told Hunter it started and ended, and
    # when the message went out; not yet told: tried again on the next run
    start_request_id = Column(UUID(as_uuid=True), ForeignKey("approval_requests.id", ondelete="SET NULL"))
    start_told_at = Column(DateTime(timezone=True))
    end_request_id = Column(UUID(as_uuid=True), ForeignKey("approval_requests.id", ondelete="SET NULL"))
    end_told_at = Column(DateTime(timezone=True))


class ModelRun(Base):
    """One call to a model, or one run of a coding tool (src/model_log.py), without what went in
    or came out."""
    __tablename__ = "model_runs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id"))
    task_type = Column(String(100), nullable=False)
    model = Column(String(100), nullable=False)
    provider = Column(String(50), nullable=False)
    routing_class = Column(String(10), nullable=False)
    prompt_package_id = Column(String(100))
    input_tokens = Column(Integer)
    output_tokens = Column(Integer)
    cost_usd = Column(Numeric(10, 6))
    data_sensitivity = Column(String(10), default="low")
    quality_score = Column(Integer)
    fallback_occurred = Column(Boolean, default=False)
    fallback_reason = Column(String(200))
    duration_ms = Column(Integer)
    status = Column(String(10), nullable=False, default="ok", server_default="ok")
    error = Column(String(200))  # why it failed
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        CheckConstraint("status IN ('ok', 'failed')", name="ck_model_runs_status"),
        Index("idx_model_runs_project_provider", "project_id", "provider", "created_at"),
    )


class GrokRepo(Base):
    """A repo whose PRs Grok may review (src/grok_repos.py). Only Hunter adds one: its code goes
    to xAI. A repo that is not here, or not enabled, is never sent."""
    __tablename__ = "grok_repos"

    repo = Column(String(140), primary_key=True)  # owner/name
    project_key = Column(String(5))  # the project its reviews are logged for, if any
    # A few words on what the code is, for the review's first line ("a Next.js site")
    about = Column(String(GROK_MAX_ABOUT))
    enabled = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    added_by = Column(String(100), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        CheckConstraint(f"repo ~ '{GROK_REPO_PATTERN}'", name="ck_grok_repos_repo"),
        CheckConstraint(f"project_key IS NULL OR project_key ~ '{PROJECT_KEY_PATTERN}'",
                        name="ck_grok_repos_project_key"),
    )


class GrokLesson(Base):
    """One thing Grok checks for in every review of a repo, learned from a bug that got past an
    earlier review (src/grok_lessons.py). Only approved lessons go into reviews; Hunter approves
    each one APEX proposes."""
    __tablename__ = "grok_lessons"

    id = Column(BigInteger, Identity(), primary_key=True)
    repo = Column(String(140))  # None: every repo
    text = Column(String(GROK_MAX_LESSON), nullable=False)
    kind = Column(String(12), nullable=False, default="check", server_default="check")
    source = Column(String(12), nullable=False)
    source_url = Column(String(300))  # the PR or finding it was learned from
    status = Column(String(10), nullable=False, default="proposed", server_default="proposed")
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    decided_at = Column(DateTime(timezone=True))
    decided_by = Column(String(100))

    __table_args__ = (
        CheckConstraint(f"status IN {sql_list(GROK_LESSON_STATUSES)}", name="ck_grok_lessons_status"),
        CheckConstraint(f"source IN {sql_list(GROK_LESSON_SOURCES)}", name="ck_grok_lessons_source"),
        CheckConstraint(f"kind IN {sql_list(GROK_LESSON_KINDS)}", name="ck_grok_lessons_kind"),
        CheckConstraint(f"repo IS NULL OR repo ~ '{GROK_REPO_PATTERN}'", name="ck_grok_lessons_repo"),
        Index("idx_grok_lessons_repo_status", "repo", "status"),
    )


class GrokLearnMark(Base):
    """A merged PR the learning step has looked at for one kind of lesson, so it is looked at
    once (src/grok_lessons.py)."""
    __tablename__ = "grok_learn_marks"

    repo = Column(String(140), primary_key=True)
    pr_number = Column(Integer, primary_key=True)
    kind = Column(String(12), primary_key=True)
    lessons = Column(Integer, nullable=False, default=0, server_default="0")  # how many it gave
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        CheckConstraint(f"kind IN {sql_list(GROK_LEARN_KINDS)}", name="ck_grok_learn_marks_kind"),
    )


class IncomeRecord(Base):
    """One piece of income Ledger read from Stripe or Gumroad (src/ledger): a sale, a refund or a
    dispute, with its amounts in the currency's smallest unit as the source gave them. Read only:
    APEX never creates charges, refunds or payouts."""
    __tablename__ = "income_records"

    id = Column(BigInteger, Identity(), primary_key=True)
    source = Column(String(10), nullable=False)
    # Which login it was read with: the project key a Stripe key belongs to, or "gumroad"
    account = Column(String(20), nullable=False)
    # The source's own id: a Stripe balance transaction, or a Gumroad sale (":refund" and
    # ":dispute" after it for what Ledger makes of its flags)
    external_id = Column(String(120), nullable=False)
    # The Gumroad sale a refund or dispute row comes from
    parent_id = Column(String(100))
    kind = Column(String(10), nullable=False)
    # None: shared income, or a project key no live project has
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="SET NULL"))
    product = Column(String(100))  # Gumroad's product id
    occurred_at = Column(DateTime(timezone=True), nullable=False)
    currency = Column(String(3), nullable=False)
    amount_minor = Column(BigInteger, nullable=False)  # signed: a refund is negative
    fee_minor = Column(BigInteger, nullable=False, server_default="0")
    net_minor = Column(BigInteger, nullable=False)
    # Gumroad says a sale was partly refunded but not by how much
    partly_refunded = Column(Boolean, nullable=False, server_default=text("false"))
    synced_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        CheckConstraint(f"source IN {sql_list(INCOME_SOURCES)}", name="ck_income_records_source"),
        CheckConstraint(f"kind IN {sql_list(INCOME_KINDS)}", name="ck_income_records_kind"),
        CheckConstraint("currency ~ '^[a-z]{3}$'", name="ck_income_records_currency"),
        UniqueConstraint("source", "external_id", name="uq_income_records_source_external"),
        Index("idx_income_records_occurred", "occurred_at"),
        Index("idx_income_records_project", "project_id", "occurred_at"),
    )


class IncomeSource(Base):
    """How Ledger's last read of one Stripe key or the Gumroad token went. Holds no key."""
    __tablename__ = "income_sources"

    source = Column(String(10), primary_key=True)
    account = Column(String(20), primary_key=True)
    last_run_at = Column(DateTime(timezone=True))
    last_ok_at = Column(DateTime(timezone=True))
    # Ledger's own words, never the source's answer: None after a read that went well
    last_error = Column(String(300))
    last_read = Column(Integer)  # records read by the last read that went well
    # When the year-back read was first read whole: later reads look back less far
    backfilled_at = Column(DateTime(timezone=True))
    # How far back a year-back read cut short got: the next one goes on from there
    backfill_until = Column(DateTime(timezone=True))
    # Where that read stopped, to go on from the very next page: {"since", "until", "cursor"},
    # the window it read (ISO times, until may be null) and the source's page cursor (a Stripe
    # transaction id or a Gumroad page key; no key). Null: go on from backfill_until's day
    backfill_resume = Column(JSONB(none_as_null=True))  # None is SQL null, not JSON null
    # When a read last got everything from its window to the newest record: the next recent
    # read goes back to there (a day before), however long the PC was off
    read_through = Column(DateTime(timezone=True))
    # A recent read cut short: {"since", "cursor", "started"}, its window's start, the page it
    # stopped at and when it started. The next run reads what came in since, then goes on from
    # that page
    recent_resume = Column(JSONB(none_as_null=True))

    __table_args__ = (
        CheckConstraint(f"source IN {sql_list(INCOME_SOURCES)}", name="ck_income_sources_source"),
    )


class ClaudeLogFile(Base):
    """How far Ledger has read one of Claude Code's session log files (src/ledger/claude_tokens.py),
    so each run reads only what was added since."""
    __tablename__ = "claude_log_files"

    path = Column(Text, primary_key=True)
    inode = Column(BigInteger, nullable=False)
    # Bytes read, through the last whole line
    read_to = Column(BigInteger, nullable=False)
    # A hash of the file's first bytes (up to read_to, at most 4 KB): another file in its place,
    # even on the same inode, has another one and is read from the start
    head = Column(String(64))
    scanned_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class ClaudeLogMessage(Base):
    """One answer from the API in a Claude Code session log: its model and tokens, never what was
    asked or answered. A response written on several lines is one row (its key)."""
    __tablename__ = "claude_log_messages"

    id = Column(BigInteger, Identity(), primary_key=True)
    # The message's id and the request's id, as ccusage tells copies of one answer apart
    key = Column(String(250), nullable=False, unique=True)
    session_id = Column(String(100), nullable=False)
    # None: a folder no live project's checkout holds
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="SET NULL"))
    origin = Column(String(10), nullable=False)
    # How Claude Code was started, as its log says (cli, sdk-cli, ...)
    entrypoint = Column(String(20))
    model = Column(String(100), nullable=False)
    at = Column(DateTime(timezone=True), nullable=False)
    input_tokens = Column(BigInteger, nullable=False, server_default="0")
    output_tokens = Column(BigInteger, nullable=False, server_default="0")
    cache_read_tokens = Column(BigInteger, nullable=False, server_default="0")
    cache_creation_tokens = Column(BigInteger, nullable=False, server_default="0")

    __table_args__ = (
        CheckConstraint(f"origin IN {sql_list(CLAUDE_ORIGINS)}", name="ck_claude_log_messages_origin"),
        Index("idx_claude_log_messages_at", "at"),
        Index("idx_claude_log_messages_session", "session_id"),
    )


class ClaudeOtelPoint(Base):
    """Tokens Claude Code reported over OpenTelemetry for one interval (claude_code.token.usage),
    for one session, model and kind of token. Only these numbers are kept."""
    __tablename__ = "claude_otel_points"

    id = Column(BigInteger, Identity(), primary_key=True)
    session_id = Column(String(100), nullable=False)  # "" when the launch sends none
    model = Column(String(100), nullable=False)
    kind = Column(String(15), nullable=False)
    # What the launch said it is, if it said (OTEL_RESOURCE_ATTRIBUTES apex.origin, apex.project)
    origin = Column(String(20))
    project_key = Column(String(5))
    # The live project that had project_key when the point came in: a key used again later by
    # another project does not take these tokens with it
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="SET NULL"))
    start_ns = Column(BigInteger, nullable=False)
    time_ns = Column(BigInteger, nullable=False)
    at = Column(DateTime(timezone=True), nullable=False)
    # Tokens in this interval. For a cumulative series, its own total minus the one before
    tokens = Column(BigInteger, nullable=False)
    # A cumulative series' total as sent; None for a delta point
    total = Column(BigInteger)
    received_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        CheckConstraint(f"kind IN {sql_list(CLAUDE_TOKEN_KINDS)}", name="ck_claude_otel_points_kind"),
        UniqueConstraint("session_id", "model", "kind", "start_ns", "time_ns",
                         name="uq_claude_otel_points_point"),
        Index("idx_claude_otel_points_at", "at"),
    )


class LedgerVendor(Base):
    """One vendor, subscription or service a project depends on, kept once however many
    projects use it (src/ledger/register.py). A value nobody knows yet stays null, and the Costs
    page lists it for Hunter to fill in: Ledger never guesses an amount."""
    __tablename__ = "ledger_vendors"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = Column(String(100), nullable=False)
    category = Column(String(20), nullable=False, default="other", server_default="other")
    plan = Column(String(100))  # the vendor's own name for it: Free, Pro, Hobby
    billing = Column(String(20))  # None: not known yet
    amount_usd = Column(Numeric(10, 2))  # None: not known yet
    renews_on = Column(Date)  # next bill, or when a trial ends
    status = Column(String(20), nullable=False, default="active", server_default="active")
    notes = Column(Text)
    source = Column(String(10), nullable=False, default="hunter", server_default="hunter")
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    # The database deletes a vendor's dependencies with it (ON DELETE CASCADE)
    dependencies = relationship("LedgerDependency", back_populates="vendor",
                                cascade="all, delete-orphan", passive_deletes=True)

    __table_args__ = (
        CheckConstraint(f"category IN {sql_list(LEDGER_CATEGORIES)}", name="ck_ledger_vendors_category"),
        CheckConstraint(f"billing IS NULL OR billing IN {sql_list(LEDGER_BILLING)}",
                        name="ck_ledger_vendors_billing"),
        CheckConstraint(f"status IN {sql_list(LEDGER_STATUSES)}", name="ck_ledger_vendors_status"),
        CheckConstraint(f"source IN {sql_list(LEDGER_SOURCES)}", name="ck_ledger_vendors_source"),
        CheckConstraint("amount_usd IS NULL OR amount_usd >= 0", name="ck_ledger_vendors_amount"),
        # One row per vendor, whatever its case
        Index("uq_ledger_vendors_name", func.lower(name), unique=True),
    )


class LedgerDependency(Base):
    """A project's use of a Ledger vendor: what for, how much it matters, and its share of the
    cost. share_pct None: an even split of what the shares named leave."""
    __tablename__ = "ledger_dependencies"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    vendor_id = Column(UUID(as_uuid=True), ForeignKey("ledger_vendors.id", ondelete="CASCADE"),
                       nullable=False)
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"),
                        nullable=False)
    purpose = Column(Text)
    criticality = Column(String(20), nullable=False, default="important",
                         server_default="important")
    status = Column(String(20), nullable=False, default="in-use", server_default="in-use")
    share_pct = Column(Numeric(5, 2))
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    vendor = relationship("LedgerVendor", back_populates="dependencies")

    __table_args__ = (
        CheckConstraint(f"criticality IN {sql_list(LEDGER_CRITICALITY)}",
                        name="ck_ledger_dependencies_criticality"),
        CheckConstraint(f"status IN {sql_list(LEDGER_DEPENDENCY_STATUSES)}",
                        name="ck_ledger_dependencies_status"),
        CheckConstraint("share_pct IS NULL OR (share_pct >= 0 AND share_pct <= 100)",
                        name="ck_ledger_dependencies_share"),
        UniqueConstraint("vendor_id", "project_id", name="uq_ledger_dependencies_vendor_project"),
        Index("idx_ledger_dependencies_project", "project_id"),
    )


class LedgerPurchase(Base):
    """One thing bought once (src/ledger/purchases.py), as Hunter booked it. A record only: it is in
    no monthly figure, and nothing here pays."""
    __tablename__ = "ledger_purchases"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # None: shared, or a project that was removed for good
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="SET NULL"))
    bought_on = Column(Date, nullable=False)
    shop = Column(String(100), nullable=False)
    amount_usd = Column(Numeric(10, 2), nullable=False)  # what was paid, tax included
    tax_usd = Column(Numeric(10, 2))  # the tax in it, when known
    note = Column(String(500))
    source = Column(String(10), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        CheckConstraint("amount_usd > 0", name="ck_ledger_purchases_amount"),
        CheckConstraint("tax_usd IS NULL OR (tax_usd >= 0 AND tax_usd <= amount_usd)",
                        name="ck_ledger_purchases_tax"),
        CheckConstraint(f"source IN {sql_list(LEDGER_PURCHASE_SOURCES)}",
                        name="ck_ledger_purchases_source"),
        Index("idx_ledger_purchases_bought_on", "bought_on"),
        Index("idx_ledger_purchases_project", "project_id"),
    )


class ReusableAsset(Base):
    __tablename__ = "reusable_assets"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = Column(String(100), nullable=False)
    type = Column(String(30), nullable=False)
    description = Column(Text, nullable=False)
    source_project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id"))
    repo_path = Column(String(500))
    used_by_projects = Column(ARRAY(UUID(as_uuid=True)))
    tags = Column(ARRAY(Text), default=list)
    quality_score = Column(Integer)
    last_validated = Column(Date)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class PromptArchive(Base):
    """A prompt that worked, what it gave, and which model did it (src/scribe/prompt_archive.py).
    Its texts are stored with anything shaped like a key or token taken out."""
    __tablename__ = "prompt_archive"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="SET NULL"))
    source = Column(String(10), nullable=False)
    source_id = Column(UUID(as_uuid=True))  # the change request or Scout report it was made from
    source_ref = Column(String(20))  # as people name it, e.g. GGD-14
    kind = Column(String(10), nullable=False)
    title = Column(String(PROMPT_MAX_TITLE), nullable=False)
    prompt = Column(Text, nullable=False)
    result = Column(Text)
    link = Column(String(PROMPT_MAX_LINK))  # where the result is, such as the PR
    # The routing: which model, how it was reached and what it took. Null: not known
    model = Column(String(PROMPT_MAX_MODEL))
    provider = Column(String(PROMPT_MAX_PROVIDER))
    routing_class = Column(String(10))  # as in model_runs; "plan" is a subscription
    fallback_reason = Column(Text)
    tries = Column(Integer)  # builds it took, for a Forge request
    pr_commits = Column(Integer)  # 1: merged as it was built
    input_tokens = Column(Integer)
    output_tokens = Column(Integer)
    cost_usd = Column(Numeric(10, 6))
    duration_ms = Column(BigInteger)
    # Hunter's own
    rating = Column(Integer)
    note = Column(Text)
    tags = Column(ARRAY(Text), nullable=False, default=list, server_default=text("'{}'::text[]"))
    used_count = Column(Integer, nullable=False, default=0, server_default="0")
    last_used_at = Column(DateTime(timezone=True))
    redacted = Column(Boolean, nullable=False, default=False, server_default="false")
    # A Forge entry whose PR is still to be read for what the builder said it did
    result_pending = Column(Boolean, nullable=False, default=False, server_default="false")
    checked_at = Column(DateTime(timezone=True))  # when that was last tried
    # Hunter wrote or emptied the result: the PR's text never takes its place
    result_edited = Column(Boolean, nullable=False, default=False, server_default="false")
    worked_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
    # Hunter deleted this automatic entry: its texts are gone, and the row only keeps the job from
    # adding it again
    dropped_at = Column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint("source", "source_id", name="uq_prompt_archive_source"),
        CheckConstraint(f"source IN {sql_list(PROMPT_SOURCES)}", name="ck_prompt_archive_source"),
        CheckConstraint(f"kind IN {sql_list(PROMPT_KINDS)}", name="ck_prompt_archive_kind"),
        CheckConstraint("rating BETWEEN 1 AND 5", name="ck_prompt_archive_rating"),
        Index("idx_prompt_archive_worked", "worked_at"),
    )


class SemanticChunk(Base):
    """One piece of an item that semantic search finds (src/semantic), with its vector. Made from
    the item's own table by the semantic-index job, so it can always be made again. The vector is
    a plain real[], cast to pgvector's type when it is compared: this table, and every migration,
    then works on a Postgres without pgvector too."""
    __tablename__ = "semantic_chunks"

    id = Column(BigInteger, Identity(), primary_key=True)
    # One of KINDS in src/semantic/sources.py, and the item's id in that kind's table
    kind = Column(String(20), nullable=False)
    item_id = Column(UUID(as_uuid=True), nullable=False)
    piece = Column(Integer, nullable=False)  # from 0; a short item has one
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"))
    title = Column(String(300), nullable=False)
    content = Column(Text, nullable=False)
    # Of the whole item as it was indexed: another one now means it changed
    content_hash = Column(String(64), nullable=False)
    # Whose vector it is: vectors of different models can't be compared
    model = Column(String(100), nullable=False)
    embedding = Column(ARRAY(REAL), nullable=False)
    indexed_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("kind", "item_id", "piece", name="uq_semantic_chunks_piece"),
        Index("idx_semantic_chunks_project", "project_id"),
    )


class SchedulerJob(Base):
    """APScheduler's own table, in the form its SQLAlchemyJobStore expects. Only APScheduler
    reads and writes it; it is here so that Alembic knows it."""
    __tablename__ = "apscheduler_jobs"

    id = Column(Unicode(191), primary_key=True)
    next_run_time = Column(Float(25), index=True)
    job_state = Column(LargeBinary, nullable=False)


class JobsRegistry(Base):
    """The scheduled jobs (src/scheduler/jobs.py) and how the last run of each went."""
    __tablename__ = "jobs_registry"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    apscheduler_id = Column(String(100), unique=True)
    name = Column(String(100), nullable=False)
    description = Column(Text)
    schedule = Column(String(100))
    last_run = Column(DateTime(timezone=True))
    last_result = Column(String(20))
    last_error = Column(Text)
    run_in_mode = Column(ARRAY(Text))
    overnight_safe = Column(Boolean, default=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class Event(Base):
    __tablename__ = "events"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    # Counts up with every insert: the order to list events in. Not created_at: events in one
    # transaction share it, and the clock it comes from can step backwards.
    seq = Column(BigInteger, nullable=False, server_default=text("nextval('events_seq_seq')"))
    kind = Column(String(50), nullable=False)
    source = Column(String(30), nullable=False)
    module = Column(String(20), nullable=False, default="core", server_default="core")
    target = Column(String(50))
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="SET NULL"))
    actor = Column(String(50))
    status = Column(String(20), nullable=False, default="ok", server_default="ok")
    latency_ms = Column(Integer)
    cost_usd = Column(Numeric(10, 6))
    payload = Column(JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"))

    __table_args__ = (
        Index("idx_events_seq", "seq"),
        Index("idx_events_created_seq", "created_at", "seq"),
        Index("idx_events_project_created", "project_id", "created_at"),
        Index("idx_events_kind", "kind"),
        Index("idx_events_module_created", "module", "created_at"),
        CheckConstraint(f"module IN {sql_list(MODULES)}", name="ck_events_module"),
    )


class ChangeRequest(Base):
    """A change Forge is asked to make to one project, from request to merged PR."""
    __tablename__ = "change_requests"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    key = Column(String(20), nullable=False, unique=True)  # e.g. GGD-14
    number = Column(Integer, nullable=False)  # the 14 in GGD-14, counted per project
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    requested_by = Column(String(100), nullable=False)
    text = Column(Text, nullable=False)
    model = Column(String(20), nullable=False, default="claude", server_default="claude")
    status = Column(String(20), nullable=False, default="queued", server_default="queued")
    branch = Column(String(200))
    worktree_path = Column(String(500))
    pr_url = Column(String(500))
    pr_number = Column(Integer)
    turns_used = Column(Integer, nullable=False, default=0, server_default="0")
    error = Column(Text)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
    finished_at = Column(DateTime(timezone=True))
    # When Hunter took this finished request out of the lists and counts. Null: shown
    hidden_at = Column(DateTime(timezone=True))

    project = relationship("Project", back_populates="change_requests")

    __table_args__ = (
        UniqueConstraint("project_id", "number", name="uq_change_requests_project_number"),
        CheckConstraint(f"model IN {sql_list(CR_MODELS)}", name="ck_change_requests_model"),
        CheckConstraint(f"status IN {sql_list(CR_STATUSES)}", name="ck_change_requests_status"),
        CheckConstraint("turns_used >= 0", name="ck_change_requests_turns_used"),
        Index("idx_change_requests_status_created", "status", "created_at"),
        Index("idx_change_requests_project_created", "project_id", "created_at"),
    )


class ScoutReport(Base):
    """One question Scout researched, and its answer with sources."""
    __tablename__ = "scout_reports"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    question = Column(Text, nullable=False)
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="SET NULL"))
    sensitive = Column(Boolean, nullable=False, default=False, server_default="false")
    provider_used = Column(String(20), nullable=False)
    model = Column(String(100), nullable=False)
    answer = Column(Text, nullable=False)
    sources = Column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    fallback_reason = Column(Text)
    requested_by = Column(String(100), nullable=False)
    latency_ms = Column(Integer)

    __table_args__ = (
        CheckConstraint("provider_used IN ('nvidia', 'local', 'grok')",
                        name="ck_scout_reports_provider"),
        Index("idx_scout_reports_created", "created_at"),
    )


class RepoActivity(Base):
    """What Sentinel's GitHub ingestor (src/github_ingest.py) last read of a project's repo: the
    newest commit on its default branch, the commits of the last 7 days, the open PRs and CI.
    One row per project. A failed read keeps the last good data and sets error."""
    __tablename__ = "repo_activity"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"),
                        nullable=False, unique=True)
    # owner/name, as read from the project's github_repo
    repo = Column(String(200), nullable=False)
    default_branch = Column(String(255))
    visibility = Column(String(20))
    pushed_at = Column(DateTime(timezone=True))
    last_commit_sha = Column(String(40))
    last_commit_message = Column(String(300))
    last_commit_author = Column(String(100))
    last_commit_at = Column(DateTime(timezone=True))
    # On the default branch in the 7 days before checked_at, at most COMMITS_PAGE
    commits_7d = Column(Integer)
    # The default branch's newest commit: one of CI_STATES in src/github_ingest.py
    ci_state = Column(String(10))
    open_pr_count = Column(Integer)
    # True: GitHub's search could not count past the first full page, so there may be more
    open_prs_capped = Column(Boolean, nullable=False, default=False, server_default="false")
    # [{number, title, author, draft, updated_at, ci}], newest updated first
    open_prs = Column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    checked_at = Column(DateTime(timezone=True), nullable=False)
    # The last read that worked
    ok_at = Column(DateTime(timezone=True))
    error = Column(Text)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class ServiceRead(Base):
    """What one of Sentinel's service ingestors (src/service_ingest) last read of one part of a
    project: a Railway or Render service, a Supabase project, a Search Console site or a GA4
    property. One row
    per project, source and target. A failed read keeps the last good data and sets error."""
    __tablename__ = "service_reads"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"),
                        nullable=False)
    # One of SOURCES in src/service_ingest/run.py
    source = Column(String(20), nullable=False)
    # What was read: a service id, a Supabase ref, a Search Console site or a GA4 property ID,
    # never a key
    target = Column(String(300), nullable=False)
    name = Column(String(100))
    # The service's own word for its state (SUCCESS, live, ACTIVE_HEALTHY), from the last good read
    status = Column(String(40))
    # good, warn, bad or unknown (HEALTH in src/service_ingest/base.py)
    health = Column(String(10))
    url = Column(String(500))
    # [{label, value, url, at}] for the page, and a note on what the read left out
    facts = Column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    note = Column(String(300))
    checked_at = Column(DateTime(timezone=True), nullable=False)
    ok_at = Column(DateTime(timezone=True))
    error = Column(Text)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        UniqueConstraint("project_id", "source", "target", name="uq_service_reads_target"),
    )


class ApiSpendDay(Base):
    """What a project paid a model provider on one UTC day for one model, as the provider's own
    cost report says (src/service_ingest/anthropic_cost.py: Anthropic's Usage and Cost Analytics
    API). Calls APEX makes itself are in model_runs; these are the projects' own API keys, such as
    DCL's backend. Ledger adds them to each project's paid model spend. One row per project,
    source, target, day and model; each read replaces the days it covered."""
    __tablename__ = "api_spend_days"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"),
                        nullable=False)
    source = Column(String(20), nullable=False)  # as service_reads.source: anthropic
    target = Column(String(300), nullable=False)  # as service_reads.target: an id, never a key
    day = Column(Date, nullable=False)
    model = Column(String(100), nullable=False, default="", server_default="")  # "": none named
    amount_usd = Column(Numeric(12, 6), nullable=False)  # after discounts, before credits
    requests = Column(Integer)
    read_at = Column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        UniqueConstraint("project_id", "source", "target", "day", "model",
                         name="uq_api_spend_days_row"),
        CheckConstraint("amount_usd >= 0", name="ck_api_spend_days_amount"),
        Index("idx_api_spend_days_project_day", "project_id", "day"),
    )


class ApiSpendRead(Base):
    """How far one target's cost report has been read into api_spend_days: every day in
    [read_from, read_to) is complete and stored (a day with no spend has no row). The next read
    starts at read_to, or 30 days back if that is earlier, so a gap left by an outage is filled
    and a day the provider revised is corrected. No row: no complete day stored yet, so the next
    read goes back as far as the report allows."""
    __tablename__ = "api_spend_reads"

    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"),
                        primary_key=True)
    source = Column(String(20), primary_key=True)
    target = Column(String(300), primary_key=True)
    read_from = Column(Date, nullable=False)
    read_to = Column(Date, nullable=False)
    read_at = Column(DateTime(timezone=True), nullable=False)


# ── Project Type Extensions ───────────────────────────────────────

class ProjectExtProductTool(Base):
    __tablename__ = "project_ext_product_tool"

    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True)
    maturity_level = Column(String(20), default="prototype")
    monetisation_options = Column(ARRAY(Text))
    distribution_channels = Column(ARRAY(Text))
    premium_upgrade_roadmap = Column(Text)
    marketplace_listings = Column(JSONB, default=list)


class ProjectExtContentEngine(Base):
    __tablename__ = "project_ext_content_engine"

    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True)
    publishing_cadence = Column(String(100))
    content_pipeline = Column(Text)
    content_runway = Column(String(200))
    seo_status = Column(Text)
    analytics_status = Column(Text)
    scheduler_health = Column(String(20), default="unknown")
    monetisation_sources = Column(JSONB, default=list)
    promotion_channels = Column(ARRAY(Text))
    image_sources = Column(ARRAY(Text))


class ProjectExtSaas(Base):
    __tablename__ = "project_ext_saas"

    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True)
    auth_flow = Column(Text)
    billing_flow = Column(Text)
    pricing_model = Column(JSONB, default=list)
    free_tier_limits = Column(Text)
    free_tier_enforcement = Column(String(20), default="client-side")
    conversion_funnel = Column(Text)
    churn_risks = Column(ARRAY(Text))
    growth_levers = Column(ARRAY(Text))
    affiliate_setup = Column(JSONB, default=list)
    mrr_usd = Column(Numeric(10, 2), default=0)
    active_subscribers = Column(Integer, default=0)


class ProjectExtGovernedSystem(Base):
    __tablename__ = "project_ext_governed_system"

    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True)
    current_stage = Column(String(30), default="stage-0-architecture")
    stage_gate_status = Column(JSONB, default=dict)
    governance_policy = Column(Text)
    approval_tree = Column(Text)
    risk_limits = Column(JSONB, default=list)
    champion_strategy = Column(Text)
    challenger_strategies = Column(ARRAY(Text))
    promotion_criteria = Column(Text)
    emergency_controls = Column(ARRAY(Text))
    safety_constraints = Column(ARRAY(Text))
    reference_frameworks = Column(ARRAY(Text))
