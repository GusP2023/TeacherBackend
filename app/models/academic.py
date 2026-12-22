"""
Gestión académica: gestiones, recesos y feriados por organización, y plantilla global de feriados.

Paso 1: solo datos. El generador de clases y los cobros todavía NO leen estas tablas.
"""

import enum
from datetime import date
from typing import Any

from sqlalchemy import (
    CheckConstraint, Date, Enum as SQLEnum, ForeignKey, Index, String, UniqueConstraint, text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, TimestampMixin


class AcademicYearStatus(str, enum.Enum):
    DRAFT = "draft"
    OPEN = "open"
    CLOSED = "closed"


class HolidayScope(str, enum.Enum):
    NATIONAL = "national"
    DEPARTMENTAL = "departmental"


class BreakClassMode(str, enum.Enum):
    NO_GENERATE = "no_generate"  # no se generan clases
    LICENSE = "license"          # las clases se generan y se anotan como licencia


class AcademicYear(Base, TimestampMixin):
    __tablename__ = "academic_years"

    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(50), nullable=False)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[AcademicYearStatus] = mapped_column(
        SQLEnum(AcademicYearStatus, native_enum=False, length=10,
                values_callable=lambda x: [e.value for e in x]),
        nullable=False,
        default=AcademicYearStatus.DRAFT,
        server_default="draft",
    )
    # Reglas de la gestión; se validan con `AcademicSettings` (schemas/academic.py)
    settings: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'")
    )

    __table_args__ = (
        UniqueConstraint("organization_id", "name", name="uq_academic_year_org_name"),
        CheckConstraint("start_date <= end_date", name="check_academic_year_dates"),
        CheckConstraint("status IN ('draft', 'open', 'closed')", name="check_academic_year_status"),
        # Máximo una gestión abierta por organización
        Index(
            "uq_academic_year_one_open", "organization_id", unique=True,
            postgresql_where=text("status = 'open'"), sqlite_where=text("status = 'open'"),
        ),
    )


class AcademicBreak(Base, TimestampMixin):
    __tablename__ = "academic_breaks"

    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    academic_year_id: Mapped[int] = mapped_column(
        ForeignKey("academic_years.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)  # primer día sin clases
    end_date: Mapped[date] = mapped_column(Date, nullable=False)    # último día sin clases
    admin_start_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    admin_end_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    break_class_mode: Mapped[BreakClassMode] = mapped_column(
        SQLEnum(BreakClassMode, native_enum=False, length=20,
                values_callable=lambda x: [e.value for e in x]),
        nullable=False,
        default=BreakClassMode.NO_GENERATE,
        server_default="no_generate",
    )

    __table_args__ = (
        CheckConstraint("start_date <= end_date", name="check_academic_break_dates"),
        CheckConstraint(
            "(admin_start_date IS NULL AND admin_end_date IS NULL) OR "
            "(admin_start_date IS NOT NULL AND admin_end_date IS NOT NULL "
            "AND admin_start_date <= admin_end_date)",
            name="check_academic_break_admin_dates",
        ),
        CheckConstraint(
            "break_class_mode IN ('no_generate', 'license')", name="check_academic_break_class_mode"
        ),
    )


class AcademicHoliday(Base, TimestampMixin):
    __tablename__ = "academic_holidays"

    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    date: Mapped["date"] = mapped_column("date", Date, nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    scope: Mapped[HolidayScope] = mapped_column(
        SQLEnum(HolidayScope, native_enum=False, length=20,
                values_callable=lambda x: [e.value for e in x]),
        nullable=False,
        default=HolidayScope.NATIONAL,
        server_default="national",
    )

    __table_args__ = (
        UniqueConstraint("organization_id", "date", name="uq_academic_holiday_org_date"),
        CheckConstraint("scope IN ('national', 'departmental')", name="check_academic_holiday_scope"),
    )


class HolidayTemplate(Base, TimestampMixin):
    """
    Plantilla global de feriados (sin organización). La administra el dueño del sistema con
    `app/scripts/manage_holidays.py`; cada organización recibe una copia editable.
    """
    __tablename__ = "holiday_templates"

    id: Mapped[int] = mapped_column(primary_key=True)
    date: Mapped["date"] = mapped_column("date", Date, nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    scope: Mapped[HolidayScope] = mapped_column(
        SQLEnum(HolidayScope, native_enum=False, length=20,
                values_callable=lambda x: [e.value for e in x]),
        nullable=False,
        default=HolidayScope.NATIONAL,
        server_default="national",
    )

    __table_args__ = (
        UniqueConstraint("date", name="uq_holiday_template_date"),
        CheckConstraint("scope IN ('national', 'departmental')", name="check_holiday_template_scope"),
    )
