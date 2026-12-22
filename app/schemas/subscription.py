"""Schemas de suscripciones y del superadmin."""
import datetime as dt
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, model_validator

Plan = Literal["school", "independent_free", "independent_paid"]
Status = Literal["trial", "active", "suspended"]


class SubscriptionProfile(BaseModel):
    plan: Plan
    state: str
    ends_on: dt.date | None = None
    read_only_from: dt.date | None = None
    read_only: bool
    student_limit: int | None = None
    panel_enabled: bool


class SubscriptionUpdate(BaseModel):
    plan: Plan
    status: Status
    trial_ends_at: dt.date | None = None
    period_ends_at: dt.date | None = None
    grace_days: int = Field(7, ge=0, le=90)
    student_limit: int | None = Field(None, ge=1, le=100000)
    notes: str | None = Field(None, max_length=2000)

    model_config = ConfigDict(extra="forbid")


class SubscriptionOut(BaseModel):
    plan: Plan
    status: Status
    state: str
    trial_ends_at: dt.date | None
    period_ends_at: dt.date | None
    grace_days: int
    student_limit: int | None
    archived_at: dt.datetime | None
    notes: str | None


class OrganizationRow(BaseModel):
    id: int
    name: str
    created_at: dt.datetime
    teachers: int
    students: int
    subscription: SubscriptionOut | None


class SchoolCreate(BaseModel):
    name: str = Field(..., min_length=2, max_length=255)
    admin_email: EmailStr
    admin_name: str = Field(..., min_length=2, max_length=100)
    trial_months: int = Field(6, ge=0, le=36)


class SchoolCreated(BaseModel):
    organization: OrganizationRow
    temporary_password: str


class ArchiveRequest(BaseModel):
    archived: bool


class PaymentCreate(BaseModel):
    amount: Decimal = Field(..., gt=0, max_digits=10, decimal_places=2)
    paid_at: dt.date
    period_from: dt.date
    period_to: dt.date | None = None
    method: str | None = Field(None, max_length=30)
    notes: str | None = Field(None, max_length=2000)

    @model_validator(mode="after")
    def _period(self) -> "PaymentCreate":
        if self.period_to is not None and self.period_to < self.period_from:
            raise ValueError("El fin del período no puede ser anterior al inicio.")
        return self


class PaymentOut(BaseModel):
    id: int
    amount: Decimal
    paid_at: dt.date
    period_from: dt.date
    period_to: dt.date | None
    method: str | None
    notes: str | None

    model_config = ConfigDict(from_attributes=True)
