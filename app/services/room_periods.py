"""Qué sala corresponde a un horario en cada fecha, y si una sala está libre."""
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.attendance import AttendanceStatus
from app.models.class_model import Class, ClassStatus
from app.models.enrollment import Enrollment
from app.models.room import Room
from app.models.room_period import RoomOutage, RoomPeriod
from app.models.schedule import Schedule
from app.models.teacher import Teacher

WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
HORIZON_DAYS = 365  # hasta dónde se revisan choques cuando no hay fecha de fin


def _value(item) -> str:
    return getattr(item, "value", item)


NOT_FOR_SUBJECT = "Esta sala no está preparada para esa materia"


def fits(room_subjects: set[int] | None, enrollment) -> bool:
    subject = getattr(enrollment, "instrument_id", None)
    return not room_subjects or subject is None or subject in room_subjects


def covers(item, day: date) -> bool:
    return item.start_date <= day and (item.end_date is None or day <= item.end_date)


def effective_room(schedule: Schedule, day: date, periods: list, outages: list) -> int | None:
    room_id = schedule.room_id
    for period in sorted(periods, key=lambda p: p.id):
        if period.schedule_id == schedule.id and covers(period, day):
            room_id = period.room_id
    if room_id is not None and any(o.room_id == room_id and covers(o, day) for o in outages):
        return None
    return room_id


def occurrences(schedule: Schedule, start: date, end: date | None) -> list[date]:
    """Fechas en las que el horario tiene clase dentro del rango."""
    first = max(start, schedule.valid_from)
    last = end or first + timedelta(days=HORIZON_DAYS)
    if schedule.valid_until:
        last = min(last, schedule.valid_until)
    day = first + timedelta(days=(WEEKDAYS.index(_value(schedule.day)) - first.weekday()) % 7)
    days = []
    while day <= last:
        days.append(day)
        day += timedelta(weeks=1)
    return days


def _minutes(item) -> tuple[int, int]:
    start = item.time.hour * 60 + item.time.minute
    return start, start + item.duration


async def rules_for(db: AsyncSession, schedule: Schedule, organization_id: int | None) -> tuple[list, list]:
    periods = (await db.execute(
        select(RoomPeriod).where(RoomPeriod.schedule_id == schedule.id)
    )).scalars().all()
    outages = []
    if organization_id is not None:
        outages = (await db.execute(
            select(RoomOutage).where(RoomOutage.organization_id == organization_id)
        )).scalars().all()
    return list(periods), list(outages)


async def apply_to_classes(db: AsyncSession, schedule: Schedule, start: date) -> int:
    """
    Pone en las clases del horario desde `start` la sala que corresponde. Las pasadas solo se
    tocan si `start` es anterior a hoy (corrección del registro). No hace commit.
    """
    teacher = await db.get(Teacher, schedule.teacher_id)
    periods, outages = await rules_for(db, schedule, teacher.organization_id if teacher else None)
    today = date.today()
    classes = (await db.execute(
        select(Class).where(Class.schedule_id == schedule.id, Class.date >= start)
    )).scalars().all()
    changed = 0
    for cls in classes:
        if cls.date >= today and cls.status != ClassStatus.SCHEDULED:
            continue
        room_id = effective_room(schedule, cls.date, periods, outages)
        if cls.room_id != room_id:
            cls.room_id = room_id
            changed += 1
    return changed


class Occupancy:
    """Foto de la organización para responder si una sala está libre."""

    def __init__(self, schedules, classes, periods, outages, subjects=None):
        self.schedules, self.classes = schedules, classes
        self.periods, self.outages = periods, outages
        self.subjects: dict[int, set[int]] = subjects or {}  # sala -> materias (vacío = todas)
        self.reserved: list[tuple[int, date, int, int, str]] = []  # elegidas en la misma operación
        self.freed: set[tuple[int, date]] = set()  # (horario, fecha) con licencia: ese día no ocupa sala

    @classmethod
    async def load(cls, db: AsyncSession, organization_id: int, start: date, end: date | None) -> "Occupancy":
        last = end or start + timedelta(days=HORIZON_DAYS)
        with_names = (selectinload(Schedule.teacher), selectinload(Schedule.enrollment).selectinload(Enrollment.student))
        schedules = (await db.execute(
            select(Schedule).options(*with_names)
            .join(Teacher, Teacher.id == Schedule.teacher_id)
            .where(Teacher.organization_id == organization_id, Schedule.active == True)  # noqa: E712
        )).scalars().all()
        classes = (await db.execute(
            select(Class).options(selectinload(Class.teacher), selectinload(Class.attendance),
                                  selectinload(Class.enrollment).selectinload(Enrollment.student))
            .join(Teacher, Teacher.id == Class.teacher_id)
            .where(
                Teacher.organization_id == organization_id, Class.status == ClassStatus.SCHEDULED,
                Class.date >= start, Class.date <= last,
            )
        )).scalars().all()
        periods = (await db.execute(
            select(RoomPeriod).where(RoomPeriod.organization_id == organization_id)
        )).scalars().all()
        outages = (await db.execute(
            select(RoomOutage).where(RoomOutage.organization_id == organization_id)
        )).scalars().all()
        rooms = (await db.execute(
            select(Room).options(selectinload(Room.instruments)).where(Room.organization_id == organization_id)
        )).scalars().all()
        subjects = {room.id: {i.id for i in room.instruments} for room in rooms}
        licensed = [c for c in classes if c.attendance and c.attendance.status == AttendanceStatus.LICENSE]
        found = cls(list(schedules), [c for c in classes if c not in licensed], list(periods), list(outages), subjects)
        found.freed = {(c.schedule_id, c.date) for c in licensed if c.schedule_id}
        return found

    def room_for(self, schedule: Schedule, day: date) -> int | None:
        return effective_room(schedule, day, self.periods, self.outages)

    def conflict(self, room_id: int, item, days: list[date], ignore_schedules=(), ignore_classes=()) -> str | None:
        """Texto del primer choque, o None. `item` aporta hora, duración, profesor y formato."""
        start, end = _minutes(item)
        group = self._group_key(item)
        if not fits(self.subjects.get(room_id), getattr(item, "enrollment", None)):
            return NOT_FOR_SUBJECT
        for day in days:
            if any(o.room_id == room_id and covers(o, day) for o in self.outages):
                return f"No disponible el {day:%d/%m/%Y}"
            for r_room, r_day, r_start, r_end, r_group in self.reserved:
                if r_room == room_id and r_day == day and r_start < end and r_end > start and r_group != group:
                    return f"Elegida para otra clase el {day:%d/%m/%Y}"
            for other in self.schedules:
                if other.id in ignore_schedules or (other.id, day) in self.freed or day not in occurrences(other, day, day):
                    continue
                o_start, o_end = _minutes(other)
                if o_start < end and o_end > start and self._group_key(other) != group and self.room_for(other, day) == room_id:
                    return f"Ocupada el {day:%d/%m/%Y} por {self.describe(other)}"
            for cls in self.classes:
                if cls.date != day or cls.room_id != room_id or cls.id in ignore_classes or cls.schedule_id in ignore_schedules:
                    continue
                o_start, o_end = _minutes(cls)
                if o_start < end and o_end > start and self._group_key(cls) != group:
                    return f"Ocupada el {day:%d/%m/%Y} por {self.describe(cls)}"
        return None

    def reserve(self, room_id: int, item, days: list[date]) -> None:
        start, end = _minutes(item)
        self.reserved.extend((room_id, day, start, end, self._group_key(item)) for day in days)

    @staticmethod
    def _group_key(item) -> str:
        """Los alumnos de una misma clase grupal comparten sala sin chocar."""
        enrollment = getattr(item, "enrollment", None)
        kind = _value(getattr(item, "format", None) or getattr(enrollment, "format", None))
        if kind != "group":
            return f"one:{type(item).__name__}:{item.id}"
        return f"group:{item.teacher_id}:{item.time}"

    @staticmethod
    def describe(item) -> str:
        enrollment = item.enrollment
        student = enrollment.student.name if enrollment and enrollment.student else "otro alumno"
        teacher = item.teacher.name if item.teacher else "otro profesor"
        return f"{student} con {teacher}"
