"""
Quitar una licencia devuelve el turno a la clase: no se puede si mientras tanto se ocupó.
Bloquea otra clase o recuperación, un pedido pendiente, una sesión parcial o un evento a cargo del
profesor. Un evento donde solo participa avisa y deja.
"""
from datetime import time

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.attendance import AttendanceStatus
from app.models.class_model import Class, ClassFormat, ClassStatus, ClassType
from app.models.enrollment import Enrollment
from app.models.event import Event
from app.models.recovery import RecoveryRequest
from app.models.teacher import Teacher


def _minutes(at: time | str) -> int:
    hour, minute = (at[:5].split(":") if isinstance(at, str) else (at.hour, at.minute))
    return int(hour) * 60 + int(minute)


def _hours(at, duration: int) -> str:
    start = _minutes(at)
    end = start + duration
    return f"de {start // 60:02d}:{start % 60:02d} a {end // 60 % 24:02d}:{end % 60:02d}"


def _room(item) -> int | None:
    if item.room_id is not None:
        return item.room_id
    schedule = getattr(item, "schedule", None)
    return schedule.room_id if schedule else None


def _name(enrollment) -> str:
    student = enrollment.student if enrollment else None
    return student.name if student else "otro alumno"


async def ensure_can_remove(db: AsyncSession, class_id: int) -> str | None:
    """ValueError con el motivo si no se puede quitar la licencia; si no, el aviso (o None)."""
    cls = (await db.execute(
        select(Class)
        .options(selectinload(Class.schedule), selectinload(Class.enrollment).selectinload(Enrollment.student))
        .where(Class.id == class_id)
    )).scalars().first()
    if cls is None:
        return None
    teacher = await db.get(Teacher, cls.teacher_id)
    org_id = teacher.organization_id if teacher else None
    start, end = _minutes(cls.time), _minutes(cls.time) + cls.duration
    room_id = _room(cls)
    student_id = cls.enrollment.student_id if cls.enrollment else None

    def overlaps(at, duration: int) -> bool:
        begin = _minutes(at)
        return start < begin + duration and begin < end

    blocking: list[str] = []
    warnings: list[str] = []

    others = select(Class).options(
        selectinload(Class.schedule), selectinload(Class.attendance), selectinload(Class.teacher),
        selectinload(Class.enrollment).selectinload(Enrollment.student),
    ).join(Teacher, Teacher.id == Class.teacher_id).where(
        Class.date == cls.date, Class.id != cls.id, Class.status != ClassStatus.CANCELLED,
        Teacher.organization_id == org_id if org_id is not None else Class.teacher_id == cls.teacher_id,
    )
    for other in (await db.execute(others)).scalars().all():
        attendance = other.attendance
        if not overlaps(other.time, other.duration) or (attendance and attendance.status == AttendanceStatus.LICENSE):
            continue
        # Los compañeros de una clase grupal comparten profesor, sala y turno
        if (cls.format == ClassFormat.GROUP and other.format == ClassFormat.GROUP
                and other.teacher_id == cls.teacher_id and other.time == cls.time):
            continue
        same_student = other.enrollment is not None and other.enrollment.student_id == student_id
        same_room = room_id is not None and _room(other) == room_id
        if other.teacher_id == cls.teacher_id or same_student or same_room:
            kind = "la recuperación" if other.type == ClassType.RECOVERY else "la clase"
            who = f"{kind} de {_name(other.enrollment)}"
            if other.teacher_id != cls.teacher_id:
                who += f" (con {other.teacher.name})"
            blocking.append(f"{who} {_hours(other.time, other.duration)}")

    requests = (await db.execute(
        select(RecoveryRequest).where(
            RecoveryRequest.date == cls.date, RecoveryRequest.status == "pending",
            RecoveryRequest.teacher_id == cls.teacher_id,
        )
    )).scalars().all()
    blocking += [f"una recuperación pedida {_hours(r.time, r.duration)}" for r in requests
                 if overlaps(r.time, r.duration)]

    enrollments = (await db.execute(
        select(Enrollment).options(selectinload(Enrollment.student))
        .where(or_(Enrollment.teacher_id == cls.teacher_id, Enrollment.student_id == student_id))
    )).scalars().all()
    for enrollment in enrollments:
        for part in enrollment.partial_sessions or []:
            if str(part.get("date")) == cls.date.isoformat() and overlaps(part["time"], int(part["minutes"])):
                blocking.append(f"una sesión parcial de {_name(enrollment)} {_hours(part['time'], int(part['minutes']))}")

    if org_id is not None:
        events = (await db.execute(
            select(Event).options(selectinload(Event.teachers))
            .where(Event.organization_id == org_id, Event.date == cls.date)
        )).scalars().all()
        for event in events:
            if not overlaps(event.time_start, event.duration):
                continue
            joins = any(t.id == cls.teacher_id for t in event.teachers)
            text = f"«{event.title}» {_hours(event.time_start, event.duration)}"
            if joins and event.lead_teacher_id == cls.teacher_id:
                blocking.append(f"el evento {text}, donde es el encargado")
            elif joins or (room_id is not None and event.room_id == room_id):
                warnings.append(text)

    if blocking:
        raise ValueError(f"No se puede quitar la licencia: a esa hora ya está {'; '.join(blocking)}.")
    return f"Aviso: a esa hora también está el evento {'; '.join(warnings)}." if warnings else None
