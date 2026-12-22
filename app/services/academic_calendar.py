"""
Calendario académico efectivo de una organización (feriados y recesos).

Regla por fecha:
- Cubierta por una gestión de la organización (en cualquier estado, también borrador): valen sus
  recesos y sus feriados. Si no tiene ningún feriado cargado ese año, se usa `core/holidays.py`.
- Sin gestión que la cubra, sin organización o profesor independiente: `core/holidays.py`, sin recesos.
"""
from dataclasses import dataclass, field
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import holidays
from app.models.academic import AcademicBreak, AcademicHoliday, AcademicYear

DEFAULT_LICENSE_ADVANCE_DAYS = 60


@dataclass
class OrgCalendar:
    years: list[tuple[date, date]] = field(default_factory=list)
    holidays: dict[date, str] = field(default_factory=dict)
    breaks: list[AcademicBreak] = field(default_factory=list)
    advance_days: dict[int, int] = field(default_factory=dict)  # por gestión

    def covers(self, day: date) -> bool:
        return any(start <= day <= end for start, end in self.years)

    def is_holiday(self, day: date) -> bool:
        if self.covers(day) and any(d.year == day.year for d in self.holidays):
            return day in self.holidays
        return holidays.is_holiday(day)

    def break_for(self, day: date) -> AcademicBreak | None:
        if not self.covers(day):
            return None
        return next((b for b in self.breaks if b.start_date <= day <= b.end_date), None)

    def license_opens_on(self, academic_break: AcademicBreak) -> date:
        days = self.advance_days.get(academic_break.academic_year_id, DEFAULT_LICENSE_ADVANCE_DAYS)
        return academic_break.start_date - timedelta(days=days)

    def license_open(self, academic_break: AcademicBreak, today: date) -> bool:
        return today >= self.license_opens_on(academic_break)


async def load_calendar(db: AsyncSession, organization_id: int | None) -> OrgCalendar:
    if organization_id is None:
        return OrgCalendar()

    years = (await db.execute(
        select(AcademicYear).where(AcademicYear.organization_id == organization_id)
    )).scalars().all()
    if not years:
        return OrgCalendar()

    rows = (await db.execute(
        select(AcademicHoliday).where(AcademicHoliday.organization_id == organization_id)
    )).scalars().all()
    breaks = (await db.execute(
        select(AcademicBreak).where(AcademicBreak.organization_id == organization_id)
    )).scalars().all()

    return OrgCalendar(
        years=[(y.start_date, y.end_date) for y in years],
        holidays={h.date: h.name for h in rows},
        breaks=list(breaks),
        advance_days={
            y.id: (y.settings or {}).get("license_advance_days", DEFAULT_LICENSE_ADVANCE_DAYS) for y in years
        },
    )
