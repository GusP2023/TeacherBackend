"""Desde qué fecha pueden generarse las clases de una inscripción nueva. La fecha la elige siempre la persona."""
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.academic import AcademicYear, AcademicYearStatus
from app.services.academic_calendar import OrgCalendar


async def open_year(db: AsyncSession, organization_id: int) -> AcademicYear | None:
    return (await db.execute(select(AcademicYear).where(
        AcademicYear.organization_id == organization_id,
        AcademicYear.status == AcademicYearStatus.OPEN,
    ))).scalars().first()


def earliest(year: AcademicYear | None, today: date) -> date:
    """Nunca antes de la gestión abierta; sin gestión abierta, nunca antes de hoy."""
    return year.start_date if year else today


def days_off(calendar: OrgCalendar, minimum: date, today: date) -> list[date]:
    """Feriados y recesos desde el mes mínimo hasta un año adelante, para contar las clases del primer mes."""
    day, end = minimum.replace(day=1), max(minimum, today) + timedelta(days=400)
    result = []
    while day <= end:
        if calendar.is_holiday(day) or calendar.break_for(day):
            result.append(day)
        day += timedelta(days=1)
    return result
