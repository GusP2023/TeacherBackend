"""
Schemas Pydantic de la gestión académica.
"""
import datetime as dt
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models.academic import AcademicYearStatus, BreakClassMode, HolidayScope


class AcademicSettings(BaseModel):
    """Reglas de una gestión. Claves desconocidas se rechazan."""
    model_config = ConfigDict(extra="forbid")

    annual_fee_enabled: bool = False
    annual_fee_amount: Decimal | None = Field(None, ge=0)
    charge_fees_during_break: bool = False
    # Solo genera un aviso; el crédito vencido se puede seguir usando
    credit_expiry_warning_days: int = Field(30, ge=1, le=3650)
    # Días antes del receso en que se crean sus licencias y créditos (modo licencia)
    license_advance_days: int = Field(60, ge=0, le=365)


def _check_range(start: dt.date | None, end: dt.date | None) -> None:
    if start and end and start > end:
        raise ValueError("La fecha de inicio no puede ser posterior a la fecha de fin.")


class _Named(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")


class AcademicYearCreate(_Named):
    name: str = Field(..., min_length=1, max_length=50)
    start_date: dt.date
    end_date: dt.date
    # Parcial: se aplica sobre los settings copiados de la gestión anterior
    settings: dict[str, Any] | None = None
    # Los feriados nacionales de la plantilla se copian siempre; los departamentales, si se pide
    include_departmental: bool = False

    @model_validator(mode="after")
    def _dates(self) -> "AcademicYearCreate":
        _check_range(self.start_date, self.end_date)
        return self


class AcademicYearUpdate(_Named):
    name: str | None = Field(None, min_length=1, max_length=50)
    start_date: dt.date | None = None
    end_date: dt.date | None = None
    settings: dict[str, Any] | None = None


class AcademicYearResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    organization_id: int
    name: str
    start_date: dt.date
    end_date: dt.date
    status: AcademicYearStatus
    settings: AcademicSettings
    created_at: dt.datetime
    updated_at: dt.datetime
    classes_removed: int = 0  # por los feriados cargados al crearla


class AcademicBreakCreate(_Named):
    name: str = Field(..., min_length=1, max_length=100)
    start_date: dt.date
    end_date: dt.date
    admin_start_date: dt.date | None = None
    admin_end_date: dt.date | None = None
    break_class_mode: BreakClassMode = BreakClassMode.NO_GENERATE


class AcademicBreakUpdate(_Named):
    name: str | None = Field(None, min_length=1, max_length=100)
    start_date: dt.date | None = None
    end_date: dt.date | None = None
    # Enviar ambas en null para quitar el receso administrativo
    admin_start_date: dt.date | None = None
    admin_end_date: dt.date | None = None
    break_class_mode: BreakClassMode | None = None


class AcademicBreakResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    organization_id: int
    academic_year_id: int
    name: str
    start_date: dt.date
    end_date: dt.date
    admin_start_date: dt.date | None
    admin_end_date: dt.date | None
    break_class_mode: BreakClassMode
    created_at: dt.datetime
    updated_at: dt.datetime


class AcademicHolidayCreate(_Named):
    date: dt.date
    name: str = Field(..., min_length=1, max_length=100)
    scope: HolidayScope = HolidayScope.NATIONAL


class AcademicHolidayUpdate(_Named):
    date: dt.date | None = None
    name: str | None = Field(None, min_length=1, max_length=100)
    scope: HolidayScope | None = None


class AcademicHolidayResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    organization_id: int
    date: dt.date
    name: str
    scope: HolidayScope
    created_at: dt.datetime
    updated_at: dt.datetime
    classes_removed: int = 0
    classes_restored: int = 0


class BreakApplyItem(BaseModel):
    class_id: int
    date: dt.date
    time: dt.time
    teacher_id: int
    student_name: str | None
    action: str  # license | delete | skip | manual
    reason: str
    past: bool


class BreakApplyPreview(BaseModel):
    break_class_mode: BreakClassMode
    items: list[BreakApplyItem]
    totals: dict[str, int]


class BreakApplyRequest(_Named):
    # Clases confirmadas desde la vista previa
    class_ids: list[int] = Field(..., min_length=1, max_length=5000)


class BreakApplyResult(BaseModel):
    licensed: list[int]
    deleted: list[int]
    ignored: list[int]  # confirmadas que ya no corresponde tocar


class NationalHolidaysCopyRequest(_Named):
    year: int = Field(..., ge=2000, le=2100)
    include_departmental: bool = False


class NationalHolidaysCopyResponse(BaseModel):
    created: list[AcademicHolidayResponse]
    skipped_existing: list[dt.date]
