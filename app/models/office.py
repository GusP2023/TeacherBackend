"""Reportes de cierre, numeración de recibos y enlaces de un solo uso por correo."""
from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, TimestampMixin


class AcademicYearReport(Base, TimestampMixin):
    """Foto de la gestión al cerrarla: el PDF se arma siempre desde estos datos."""
    __tablename__ = "academic_year_reports"

    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), index=True)
    academic_year_id: Mapped[int] = mapped_column(ForeignKey("academic_years.id", ondelete="CASCADE"), index=True)
    data: Mapped[dict] = mapped_column(JSON().with_variant(JSONB, "postgresql"), nullable=False)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("teachers.id", ondelete="SET NULL"))


class Receipt(Base, TimestampMixin):
    """Número correlativo por escuela. Un cobro combinado (mismo lote) comparte recibo."""
    __tablename__ = "receipts"
    __table_args__ = (UniqueConstraint("organization_id", "number", name="uq_receipts_org_number"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), index=True)
    payment_id: Mapped[int] = mapped_column(ForeignKey("payments.id", ondelete="CASCADE"), unique=True)
    number: Mapped[int] = mapped_column(Integer, nullable=False)


class AuthToken(Base, TimestampMixin):
    """Verificación de correo y recuperación de contraseña. Solo se guarda el hash."""
    __tablename__ = "auth_tokens"

    id: Mapped[int] = mapped_column(primary_key=True)
    teacher_id: Mapped[int] = mapped_column(ForeignKey("teachers.id", ondelete="CASCADE"), index=True)
    purpose: Mapped[str] = mapped_column(String(10), nullable=False)  # verify | reset
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
