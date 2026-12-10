"""
Schemas Pydantic para Invitation
"""
from datetime import datetime
from decimal import Decimal
from pydantic import BaseModel, EmailStr, Field, ConfigDict, field_validator, model_validator  # noqa: F401

from app.core.compensation import (
    DEFAULT_TARIFF_GROUP,
    DEFAULT_TARIFF_INDIVIDUAL,
    validate_compensation,
)
from app.utils.invitation_utils import normalize_invite_token

_COMPENSATION_FIELDS = frozenset({
    "is_instructor",
    "payment_mode",
    "monthly_salary",
    "tariff_individual",
    "tariff_group",
})


class InvitationCreate(BaseModel):
    """Body del request para crear una invitación"""
    email: EmailStr
    role: str = Field(default="teacher", pattern="^(teacher|coordinator|administrative)$")
    name: str | None = Field(default=None, max_length=100)
    is_instructor: bool = True
    payment_mode: str = Field(default="per_class", pattern="^(per_class|monthly_fixed|mixed)$")
    monthly_salary: Decimal | None = None
    tariff_individual: Decimal | None = None
    tariff_group: Decimal | None = None

    @model_validator(mode="after")
    def validate_fields(self):
        if self.name is not None:
            stripped = self.name.strip()
            self.name = stripped if stripped else None

        # TODO: eliminar este modo de compatibilidad cuando el panel envíe siempre la ficha (Paso 4)
        if not (self.model_fields_set & _COMPENSATION_FIELDS):
            self.is_instructor = True
            self.payment_mode = "per_class"
            self.monthly_salary = None
            self.tariff_individual = DEFAULT_TARIFF_INDIVIDUAL
            self.tariff_group = DEFAULT_TARIFF_GROUP

        comp = validate_compensation(
            is_instructor=self.is_instructor,
            payment_mode=self.payment_mode,
            monthly_salary=self.monthly_salary,
            tariff_individual=self.tariff_individual,
            tariff_group=self.tariff_group,
        )
        self.is_instructor = comp.is_instructor
        self.payment_mode = comp.payment_mode
        self.monthly_salary = comp.monthly_salary
        self.tariff_individual = comp.tariff_individual
        self.tariff_group = comp.tariff_group
        return self


class InvitationUpdateEmail(BaseModel):
    """Body del request para corregir el email de una invitación pendiente"""
    email: EmailStr


class InviteInfoRequest(BaseModel):
    """Body del request para consultar información pública de una invitación"""
    token: str = Field(...)

    @field_validator("token", mode="before")
    @classmethod
    def validate_and_normalize_token(cls, v):
        return normalize_invite_token(v)


class InviteInfoResponse(BaseModel):
    """Información pública mínima de una invitación válida (sin datos sensibles)"""
    organization_name: str
    role: str
    email: str
    name: str | None = None
    expires_at: datetime


class InvitationResponse(BaseModel):
    id: int
    organization_id: int
    email: str
    role: str
    name: str | None = None
    is_instructor: bool = True
    payment_mode: str = "per_class"
    monthly_salary: Decimal | None = None
    tariff_individual: Decimal | None = None
    tariff_group: Decimal | None = None
    token: str          # Necesario para que el admin pueda copiarlo y enviarlo
    expires_at: datetime
    used_at: datetime | None
    invited_by_id: int
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AcceptInviteRequest(BaseModel):
    """
    Body del request para aceptar una invitación y registrarse.
    La ficha de remuneración proviene de la invitación.
    """
    token: str = Field(...)
    email: EmailStr
    name: str | None = Field(default="", max_length=100)
    phone: str | None = Field(default=None, max_length=20)
    password: str = Field(..., min_length=8, max_length=100)
    # DEPRECATED: ignorados al aceptar; se mantienen por compatibilidad con apps instaladas
    tariff_individual: float = Field(default=50.0, gt=0)
    # DEPRECATED: ignorados al aceptar; se mantienen por compatibilidad con apps instaladas
    tariff_group: float = Field(default=30.0, gt=0)

    @field_validator("token", mode="before")
    @classmethod
    def validate_and_normalize_token(cls, v):
        return normalize_invite_token(v)
