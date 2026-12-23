"""
Ajusta las clases ya generadas cuando cambian los feriados de la escuela.

Solo se tocan clases regulares futuras, programadas y sin asistencia. Al poner un feriado se
quitan; al quitarlo se vuelven a crear en esa fecha (así el cambio se puede deshacer).
"""
from calendar import monthrange
from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.academic import BreakClassMode
from app.models.attendance import Attendance
from app.models.class_model import Class, ClassStatus, ClassType
from app.models.enrollment import Enrollment, EnrollmentStatus
from app.models.schedule import Schedule
from app.models.teacher import Teacher
from app.services import room_periods
from app.services.academic_calendar import load_calendar

MONTHS_AHEAD = 2  # mismo alcance que el generador mensual


def horizon(today: date) -> date:
    month = today.month - 1 + MONTHS_AHEAD
    year, month = today.year + month // 12, month % 12 + 1
    return date(year, month, monthrange(year, month)[1])


async def sync(db: AsyncSession, org_id: int, restore: set[date] | None = None) -> dict:
    """No hace commit. `restore`: fechas que dejaron de ser feriado."""
    await db.flush()
    calendar = await load_calendar(db, org_id)
    today = date.today()
    result = {"removed": 0, "restored": 0, "teachers": {}}

    days = [d for d in calendar.holidays if d >= today and calendar.covers(d)]
    if days:
        rows = (await db.execute(
            select(Class)
            .join(Teacher, Teacher.id == Class.teacher_id)
            .outerjoin(Attendance, Attendance.class_id == Class.id)
            .where(
                Teacher.organization_id == org_id, Class.date.in_(days), Class.status == ClassStatus.SCHEDULED,
                Class.type == ClassType.REGULAR, Attendance.id.is_(None),
            )
        )).scalars().all()
        for cls in rows:
            result["teachers"][cls.teacher_id] = cls.id
            await db.delete(cls)
        result["removed"] = len(rows)

    for day in sorted(restore or ()):
        if day < today or day > horizon(today) or calendar.is_holiday(day):
            continue
        academic_break = calendar.break_for(day)
        if academic_break and (
            academic_break.break_class_mode == BreakClassMode.NO_GENERATE
            or calendar.license_open(academic_break, today)
        ):
            continue
        schedules = (await db.execute(
            select(Schedule, Enrollment)
            .join(Enrollment, Enrollment.id == Schedule.enrollment_id)
            .join(Teacher, Teacher.id == Schedule.teacher_id)
            .where(
                Teacher.organization_id == org_id, Schedule.active == True,  # noqa: E712
                Enrollment.status == EnrollmentStatus.ACTIVE, Schedule.valid_from <= day,
            )
        )).all()
        for schedule, enrollment in schedules:
            if room_periods.WEEKDAYS[day.weekday()] != getattr(schedule.day, "value", schedule.day):
                continue
            if schedule.valid_until and schedule.valid_until < day:
                continue
            exists = (await db.execute(
                select(Class.id).where(
                    Class.enrollment_id == enrollment.id, Class.date == day, Class.time == schedule.time,
                    Class.type == ClassType.REGULAR,
                )
            )).first()
            if exists:
                continue
            periods, outages = await room_periods.rules_for(db, schedule, org_id)
            db.add(Class(
                schedule_id=schedule.id, enrollment_id=enrollment.id, teacher_id=schedule.teacher_id, date=day,
                time=schedule.time, duration=schedule.duration, status=ClassStatus.SCHEDULED,
                type=ClassType.REGULAR, format=enrollment.format,
                room_id=room_periods.effective_room(schedule, day, periods, outages),
            ))
            result["restored"] += 1
            result["teachers"].setdefault(schedule.teacher_id, 0)
    await db.flush()
    return result
