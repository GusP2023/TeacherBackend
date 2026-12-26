"""
Schemas Pydantic para Teacher (Profesor)
"""
from app.schemas.subscription import SubscriptionProfile
from datetime import datetime, date
from decimal import Decimal
from pydantic import BaseModel, EmailStr, Field, ConfigDict, field_validator, model_validator

from app.core.compensation import validate_compensation


class InstrumentSimple(BaseModel):
    """Representación mínima de instrumento para incluir en TeacherResponse"""
    id: int
    name: str
    model_config = ConfigDict(from_attributes=True)


class TeacherBase(BaseModel):
    """
    Campos comunes para Teacher.
    Tarifas tienen defaults sensatos para que el registro sea simple.
    """
    email: EmailStr
    name: str = Field(..., min_length=1, max_length=100)
    phone: str | None = Field(default=None, max_length=20)
    birthdate: date | None = None
    bio: str | None = Field(default=None, max_length=500)
    avatar_url: str | None = Field(default=None, max_length=500)
    tariff_individual: Decimal = Field(default=Decimal('50.00'), gt=0, decimal_places=2)
    tariff_group: Decimal = Field(default=Decimal('30.00'), gt=0, decimal_places=2)


class TeacherCreate(TeacherBase):
    """
    Schema para crear un Teacher (POST /register o /teachers)
    Incluye password
    """
    password: str = Field(..., min_length=8, max_length=100)


class TeacherUpdate(BaseModel):
    """
    Schema para actualizar un Teacher (PUT/PATCH)
    Todos los campos son opcionales
    """
    email: EmailStr | None = None
    name: str | None = Field(default=None, min_length=1, max_length=100)
    phone: str | None = Field(default=None, max_length=20)
    birthdate: date | None = None
    bio: str | None = Field(default=None, max_length=500)
    avatar_url: str | None = Field(default=None, max_length=500)
    password: str | None = Field(None, min_length=8, max_length=100)
    tariff_individual: Decimal | None = Field(None, gt=0, decimal_places=2)
    tariff_group: Decimal | None = Field(None, gt=0, decimal_places=2)
    payment_mode:    str | None = Field(None, pattern="^(per_class|monthly_fixed|mixed)$")
    monthly_salary:  Decimal | None = Field(None, gt=0, decimal_places=2)
    is_instructor: bool | None = None

    @field_validator("email", mode="before")
    @classmethod
    def _strip_email(cls, value):
        if isinstance(value, str):
            return value.strip().lower()
        return value


class TeacherResponse(TeacherBase):
    """
    Schema para respuestas (GET)
    Incluye campos de BD, NO incluye password.
    El campo `permissions` contiene los permisos efectivos ya resueltos
    (defaults del rol + overrides de la organización). El cliente no necesita
    conocer la lógica de resolución — solo lee este dict.
    """
    # La respuesta no valida reglas de alta: una cuenta sin tarifas cargadas (0) es válida
    tariff_individual: Decimal = Field(default=Decimal('0'), ge=0)
    tariff_group: Decimal | None = Field(default=None, ge=0)
    id: int
    active: bool
    is_instructor: bool = True
    created_at: datetime
    updated_at: datetime
    role: str = "org_admin"
    organization_id: int | None = None
    instruments: list[InstrumentSimple] = []
    permissions: dict[str, bool] = {}
    payment_mode:   str = "per_class"
    monthly_salary: Decimal | None = None
    must_change_password: bool = False
    is_superadmin: bool = False
    subscription: SubscriptionProfile | None = None

    model_config = ConfigDict(from_attributes=True)


class TeacherDirectoryItem(BaseModel):
    """Representación mínima no sensible para GET /admin/teachers/directory."""
    id: int
    name: str
    active: bool
    is_instructor: bool = True
    role: str
    instruments: list[InstrumentSimple] = []

    model_config = ConfigDict(from_attributes=True)


class StaffCreate(BaseModel):
    """Body para crear personal desde el panel administrativo (POST /admin/teachers)."""
    email: EmailStr
    name: str = Field(..., min_length=1, max_length=100)
    phone: str | None = Field(default=None, max_length=20)
    birthdate: date | None = None
    role: str = Field(default="teacher", pattern="^(teacher|coordinator|administrative)$")
    is_instructor: bool = True
    payment_mode: str = Field(default="per_class", pattern="^(per_class|monthly_fixed|mixed)$")
    monthly_salary: Decimal | None = None
    tariff_individual: Decimal | None = None
    tariff_group: Decimal | None = None

    @model_validator(mode="after")
    def validate_fields(self):
        stripped_name = self.name.strip()
        if not stripped_name:
            raise ValueError("El nombre no puede estar vacío.")
        self.name = stripped_name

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


class StaffCreateResponse(BaseModel):
    """Respuesta de POST /admin/teachers con contraseña temporal de única visualización."""
    teacher: TeacherResponse
    temporary_password: str
    email_sent: bool = False


class ResetPasswordResponse(BaseModel):
    """Respuesta de POST /admin/teachers/{id}/reset-password."""
    temporary_password: str
    email_sent: bool = False


class ChangePasswordRequest(BaseModel):
    """Body de POST /teachers/me/change-password."""
    current_password: str = Field(..., min_length=1, max_length=100)
    new_password: str = Field(..., min_length=8, max_length=100)