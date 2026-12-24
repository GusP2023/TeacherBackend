"""Schemas del perfil de la institución y sus materias."""
import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

_HOUR = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class InstitutionProfile(BaseModel):
    institution_type: str
    subject_label: str
    levels: list[str]
    class_duration: int
    day_start: str
    day_end: str
    break_start: str | None = None
    break_end: str | None = None
    hidden_subject_ids: list[int] = []
    license_mode: str = "recovery"
    license_pays_teacher: bool = False
    recovery_needs_approval: bool = True
    subject_durations: dict[str, int] = {}
    charges_monthly_fee: bool = True
    charges_enrollment_fee: bool = True
    offers_single_classes: bool = True
    max_schedules: int = 2
    palette: str = "oro"
    work_days: list[str] = []
    configured: bool = False


class InstitutionProfileUpdate(BaseModel):
    subject_label: str | None = Field(None, min_length=1, max_length=30)
    levels: list[str] | None = Field(None, max_length=30)
    class_duration: int | None = Field(None, ge=15, le=240)
    day_start: str | None = None
    day_end: str | None = None
    # Enviar ambas en null para atender sin pausa
    break_start: str | None = None
    break_end: str | None = None
    license_mode: Literal["recovery", "record", "none"] | None = None
    license_pays_teacher: bool | None = None
    recovery_needs_approval: bool | None = None
    charges_monthly_fee: bool | None = None
    charges_enrollment_fee: bool | None = None
    offers_single_classes: bool | None = None
    max_schedules: int | None = Field(None, ge=1, le=7)
    # Días en que atiende
    work_days: list[Literal["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]] | None = Field(
        None, min_length=1
    )
    # Paleta de colores de la escuela
    palette: Literal["oro", "azul"] | None = None
    # Materias con duración distinta a la de la escuela; reemplaza la lista completa
    subject_durations: dict[int, int] | None = None

    @field_validator("subject_durations")
    @classmethod
    def _durations(cls, value: dict[int, int] | None) -> dict[int, int] | None:
        if value and any(not 15 <= minutes <= 240 for minutes in value.values()):
            raise ValueError("La duración debe estar entre 15 y 240 minutos.")
        return value

    @field_validator("day_start", "day_end", "break_start", "break_end")
    @classmethod
    def _hour(cls, value: str | None) -> str | None:
        if value is not None and not _HOUR.match(value):
            raise ValueError("La hora debe tener el formato HH:MM.")
        return value

    @field_validator("levels")
    @classmethod
    def _levels(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        cleaned = [v.strip() for v in value if v.strip()]
        if not cleaned or len(set(cleaned)) != len(cleaned) or any(len(v) > 50 for v in cleaned):
            raise ValueError("Los niveles no pueden estar vacíos, repetidos ni superar 50 caracteres.")
        return cleaned


class ApplyTemplate(BaseModel):
    institution_type: str


class SubjectCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=50)

    @model_validator(mode="after")
    def _strip(self) -> "SubjectCreate":
        self.name = self.name.strip()
        if not self.name:
            raise ValueError("El nombre no puede estar vacío.")
        return self


class TemplateItem(BaseModel):
    institution_type: str
    name: str
    subject_label: str
    subjects: list[str]
    levels: list[str]
    class_duration: int
