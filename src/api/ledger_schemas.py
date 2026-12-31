"""Request and response bodies of Ledger's register (src/api/routers/ledger.py): every
project's costs, dependencies and status. Kept apart from schemas.py, which every module shares.
"""
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from src.api.schemas import MAX_AMOUNT, ProjectKeyRef, RequestModel, TaskBoardProject
from src.ledger.register import MONEY_STATUSES
from src.ledger.rules import (BILLING, CRITICALITY, DEPENDENCY_STATUSES, PURCHASE_SOURCES,
                              VENDOR_CATEGORIES, VENDOR_STATUSES)

MAX_VENDOR_PROJECTS = 50

Billing = Literal[BILLING]
Category = Literal[VENDOR_CATEGORIES]
VendorStatus = Literal[VENDOR_STATUSES]
DependencyStatus = Literal[DEPENDENCY_STATUSES]
Criticality = Literal[CRITICALITY]


def _trimmed(value):
    """Text with its ends trimmed. Blank text is none at all."""
    if value is None:
        return None
    value = value.strip()
    return value or None


class DependencyFields(RequestModel):
    """How one project uses a vendor."""
    model_config = ConfigDict(extra="forbid")

    purpose: Optional[str] = Field(default=None, max_length=500)
    criticality: Criticality = "important"
    status: DependencyStatus = "in-use"
    # The project's percent of the vendor's cost; None: an even split of what is left
    share_pct: Optional[float] = Field(default=None, ge=0, le=100, allow_inf_nan=False)

    @field_validator("purpose")
    @classmethod
    def purpose_trimmed(cls, value):
        return _trimmed(value)


class DependencyIn(DependencyFields):
    """A project, by key, and how it uses the vendor: for creating a vendor with its projects."""
    project: ProjectKeyRef


class DependencyUpdate(DependencyFields):
    """PUT /api/ledger/vendors/{id}/projects/{key}: the whole dependency, made or replaced."""


class VendorFields(RequestModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(default=None, min_length=1, max_length=100)
    category: Category = Field(default=None)
    plan: Optional[str] = Field(default=None, max_length=100)
    # None: not known yet, and listed to fill in
    billing: Optional[Billing] = None
    amount_usd: Optional[float] = Field(default=None, ge=0, le=MAX_AMOUNT, allow_inf_nan=False)
    renews_on: Optional[date] = None
    status: VendorStatus = Field(default=None)
    notes: Optional[str] = Field(default=None, max_length=5_000)

    @field_validator("plan", "notes")
    @classmethod
    def text_trimmed(cls, value):
        return _trimmed(value)

    @field_validator("name")
    @classmethod
    def name_trimmed(cls, value):
        value = _trimmed(value)
        if value is None:
            raise ValueError("cannot be blank")
        return value

    @field_validator("amount_usd")
    @classmethod
    def cents(cls, value):
        return None if value is None else round(value, 2)


class VendorCreate(VendorFields):
    name: str = Field(min_length=1, max_length=100)
    category: Category = "other"
    status: VendorStatus = "active"
    projects: list[DependencyIn] = Field(default_factory=list, max_length=MAX_VENDOR_PROJECTS)

    @field_validator("projects")
    @classmethod
    def each_project_once(cls, value):
        keys = [d.project for d in value]
        if len(keys) != len(set(keys)):
            raise ValueError("names a project more than once")
        return value


class VendorUpdate(VendorFields):
    """Only the fields sent change. name, category and status cannot be null; plan, billing,
    amount_usd, renews_on and notes may be set to null to clear them."""

    @field_validator("name", "category", "status", mode="before")
    @classmethod
    def not_null(cls, value):
        # Runs only for fields that were sent: leaving one out is fine, null is not
        if value is None:
            raise ValueError("cannot be null")
        return value


class LedgerDependencyItem(BaseModel):
    project: TaskBoardProject
    vendor_id: uuid.UUID
    vendor: str
    category: str
    vendor_status: str
    purpose: Optional[str]
    criticality: str
    status: str
    share_pct_set: Optional[float]  # what was entered; None: an even split
    share_pct: float  # the share it takes now
    monthly_usd: Optional[float]  # its part of the vendor's monthly cost; None: not known
    docs_monthly_usd: Optional[float]  # what the project's docs say, when they name the vendor
    docs_differ: bool


class LedgerGapItem(BaseModel):
    field: str
    text: str
    project: Optional[TaskBoardProject]
    vendor_id: Optional[uuid.UUID]


class LedgerProjectStatus(BaseModel):
    stage: str
    status_note: Optional[str]
    updated_at: Optional[datetime]
    money: Literal[MONEY_STATUSES]
    cost_efficiency_flag: str  # the docs' flag (Oracle sets it later); Ledger only reads it


class LedgerProjectItem(BaseModel):
    project: TaskBoardProject
    status: LedgerProjectStatus
    vendors_monthly_usd: float
    docs_monthly_usd: float
    docs_covered: int  # docs cost items and services the register covers instead
    model_paid_usd: float  # in the window
    total_monthly_usd: float  # a month: vendors, docs, and model spend scaled to 30 days
    income_net_usd: float  # in the window
    has_income: bool
    net_usd: float  # a month: income scaled to 30 days, less total_monthly_usd
    unknown: int  # vendors and docs costs with no monthly figure yet
    dependencies: list[LedgerDependencyItem]
    gaps: list[LedgerGapItem]


class LedgerVendorUse(BaseModel):
    project: TaskBoardProject
    status: str
    share_pct: float


class LedgerVendorItem(BaseModel):
    id: uuid.UUID
    name: str
    category: str
    plan: Optional[str]
    billing: Optional[str]
    amount_usd: Optional[float]
    monthly_usd: Optional[float]  # None: not known yet
    renews_on: Optional[date]
    status: str
    notes: Optional[str]
    source: str
    shared_pct: float  # the part no project takes
    projects: list[LedgerVendorUse]
    created_at: Optional[datetime]
    updated_at: Optional[datetime]


class LedgerRenewalItem(BaseModel):
    vendor_id: uuid.UUID
    vendor: str
    renews_on: date
    days: int
    amount_usd: Optional[float]
    billing: Optional[str]


class LedgerTotals(BaseModel):
    vendors_monthly_usd: float  # every known vendor cost a month, shared part included
    shared_monthly_usd: float
    shared_unknown: int
    projects_monthly_usd: float  # every project's total, shared part not included
    model_paid_usd: float
    income_net_usd: float
    # Billed vendors with no monthly figure, each once, docs costs with none, and projects whose
    # API spend isn't all read yet
    unknown: int
    gaps: int


class LedgerResponse(BaseModel):
    days: int
    since: datetime
    today: date
    totals: LedgerTotals
    projects: list[LedgerProjectItem]
    vendors: list[LedgerVendorItem]
    renewals: list[LedgerRenewalItem]
    gaps: list[LedgerGapItem]


# ── Things bought once (src/ledger/purchases.py) ──────────────────

OLDEST_PURCHASE = date(2000, 1, 1)  # an earlier day is a typo


class PurchaseCreate(RequestModel):
    model_config = ConfigDict(extra="forbid")

    project: Optional[ProjectKeyRef] = None  # None: shared
    bought_on: date = Field(ge=OLDEST_PURCHASE)
    shop: str = Field(min_length=1, max_length=100)
    amount_usd: Decimal = Field(gt=0, le=Decimal(str(MAX_AMOUNT)), decimal_places=2)
    tax_usd: Optional[Decimal] = Field(default=None, ge=0, decimal_places=2)
    note: Optional[str] = Field(default=None, max_length=500)
    source: Literal[PURCHASE_SOURCES] = "dashboard"
    # Book it although one with the same shop, day and amount is there
    again: bool = False

    @field_validator("shop")
    @classmethod
    def shop_on_one_line(cls, value):
        value = " ".join(value.split())
        if not value:
            raise ValueError("cannot be blank")
        return value

    @field_validator("note")
    @classmethod
    def note_trimmed(cls, value):
        return _trimmed(value)

    @model_validator(mode="after")
    def tax_is_part_of_it(self):
        if self.tax_usd is not None and self.tax_usd > self.amount_usd:
            raise ValueError("the tax is more than the amount")
        return self


class PurchaseItem(BaseModel):
    id: uuid.UUID
    project: Optional[TaskBoardProject]
    bought_on: date
    shop: str
    amount_usd: float
    tax_usd: Optional[float]
    note: Optional[str]
    source: str
    created_at: datetime


class PurchaseTotal(BaseModel):
    project: Optional[TaskBoardProject]
    total_usd: float
    count: int


class PurchasesResponse(BaseModel):
    days: int
    since: date  # the first day counted
    timezone: str  # APEX_TIMEZONE: whose day a purchase can't be after
    total_usd: float
    count: int
    projects: list[PurchaseTotal]
    items: list[PurchaseItem]  # the newest first, `most` of them at most
