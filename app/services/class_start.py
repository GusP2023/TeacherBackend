"""Desde qué fecha pueden generarse las clases de una inscripción nueva. La fecha la elige siempre la persona."""
from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.academic import AcademicYear, AcademicYearStatus


async def open_year(db: AsyncSession, organization_id: int) -> AcademicYear | None:
    return (await db.execute(select(AcademicYear).where(
        AcademicYear.organization_id == organization_id,
        AcademicYear.status == AcademicYearStatus.OPEN,
    ))).scalars().first()


def earliest(year: AcademicYear | None, today: date) -> date:
    """Nunca antes de la gestión abierta; sin gestión abierta, nunca antes de hoy."""
    return year.start_date if year else today
