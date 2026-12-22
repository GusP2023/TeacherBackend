"""Schemas del perfil de la institución y sus materias."""
import re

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
