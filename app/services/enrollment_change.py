"""
Cambiar el profesor o la materia de una inscripción activa.

Se hace en un solo paso con el horario nuevo: el anterior se cierra, la duración sale de la materia
nueva y la sala se valida contra ella. Si algo falla no cambia nada.
"""
from datetime import date

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.attendance import Attendance
from app.models.class_model import Class, ClassStatus, ClassType
from app.models.enrollment import Enrollment, EnrollmentStatus
from app.models.recovery import RecoveryRequest
from app.models.room import Room
from app.models.schedule import Schedule
from app.models.student import Student
from app.models.teacher import Teacher
from app.services import institution, license_service, room_periods


def _dates(days: list[date]) -> str:
    shown = ", ".join(f"{d:%d/%m}" for d in days[:5])
    return shown + (f" y {len(days) - 5} más" if len(days) > 5 else "")


async def _blockers(db: AsyncSession, enrollment: Enrollment, change_from: date, new_teacher: bool) -> None:
    marked = (await db.execute(
        select(Class.date).join(Attendance, Attendance.class_id == Class.id).where(
            Class.enrollment_id == enrollment.id, Class.type == ClassType.REGULAR, Class.date >= change_from,
            # Las licencias automáticas de receso se devuelven solas
            Attendance.academic_break_id.is_(None),
        ).order_by(Class.date)
    )).scalars().all()
    if marked:
        raise ValueError(
            f"Hay asistencias o licencias marcadas desde esa fecha ({_dates(list(marked))}). "
            "Elegí una fecha posterior o borrá esas marcas primero."
        )
    if not new_teacher:
        return
    recoveries = (await db.execute(
        select(Class.date).where(
            Class.enrollment_id == enrollment.id, Class.type == ClassType.RECOVERY, Class.date >= change_from,
            Class.status == ClassStatus.SCHEDULED,
        ).order_by(Class.date)
    )).scalars().all()
    if recoveries:
        raise ValueError(
            f"Tiene recuperaciones agendadas con el profesor actual ({_dates(list(recoveries))}). "
            "Movelas o cancelalas antes de cambiar de profesor."
        )
    pending = (await db.execute(
        select(RecoveryRequest.date).where(
            RecoveryRequest.enrollment_id == enrollment.id, RecoveryRequest.status == "pending",
        )
    )).scalars().all()
    if pending:
        raise ValueError(
            f"Tiene recuperaciones pedidas sin responder ({_dates(list(pending))}). "
            "Aprobalas o rechazalas antes de cambiar de profesor."
        )


async def reassign(db: AsyncSession, enrollment: Enrollment, organization_id: int | None, teacher_id: int,
                   instrument_id: int, class_format, change_from: date, slots: list) -> dict:
    """`slots`: lo que trae cada horario nuevo (day, time, room_id). Lanza ValueError y no guarda nada."""
    from app.crud.schedule import ensure_slot_free
    from app.jobs.class_generator import _generate_classes_for_schedule, months_to_cover

    if enrollment.status != EnrollmentStatus.ACTIVE:
        raise ValueError("La inscripción no está activa: el horario se elige al reactivarla.")
    if teacher_id == enrollment.teacher_id and instrument_id == enrollment.instrument_id:
        raise ValueError("El profesor y la materia son los mismos que ya tiene.")
    repeated = (await db.execute(
        select(Enrollment.id).where(
            Enrollment.student_id == enrollment.student_id, Enrollment.instrument_id == instrument_id,
            Enrollment.id != enrollment.id,
        )
    )).scalars().first()
    if repeated is not None:
        raise ValueError("El alumno ya tiene otra inscripción en esa materia.")

    profile = await institution.get_profile(db, organization_id)
    if not slots:
        raise ValueError("Elegí el horario nuevo.")
    if len(slots) > profile["max_schedules"]:
        raise ValueError(f"Cada inscripción admite hasta {profile['max_schedules']} horario(s).")

    old_teacher_id = enrollment.teacher_id
    await _blockers(db, enrollment, change_from, teacher_id != old_teacher_id)

    old = (await db.execute(
        select(Schedule).where(Schedule.enrollment_id == enrollment.id, Schedule.active == True)  # noqa: E712
    )).scalars().all()
    await license_service.revert_break_licenses(db, enrollment.id, max(change_from, date.today()))
    deleted = (await db.execute(
        delete(Class).where(
            Class.enrollment_id == enrollment.id, Class.type == ClassType.REGULAR, Class.date >= change_from,
            Class.status == ClassStatus.SCHEDULED,
            ~select(Attendance.id).where(Attendance.class_id == Class.id).exists(),
        )
    )).rowcount
    for item in old:
        item.active = False
        item.valid_until = change_from

    enrollment.teacher_id = teacher_id
    enrollment.instrument_id = instrument_id
    if class_format is not None:
        enrollment.format = class_format
    await db.flush()

    duration = institution.duration_for(profile, instrument_id)
    created: list[Schedule] = []
    for slot in slots:
        group_room = await ensure_slot_free(db, teacher_id, slot.day, slot.time, duration, enrollment.id)
        if group_room and slot.room_id and slot.room_id != group_room:
            raise ValueError("A esa hora el grupo ya está en otra sala. Elegí la sala del grupo.")
        if not (slot.room_id or group_room) and await has_rooms(db, organization_id):
            raise ValueError("Elegí la sala de cada horario.")
        schedule = Schedule(
            enrollment_id=enrollment.id, teacher_id=teacher_id, day=slot.day, time=slot.time, duration=duration,
            valid_from=change_from, valid_until=None, active=True, room_id=slot.room_id or group_room,
        )
        db.add(schedule)
        await db.flush()
        created.append(schedule)
        if schedule.room_id is not None:
            await check_room(db, organization_id, schedule, enrollment, change_from)

    generated = 0
    for schedule in created:
        stats = await _generate_classes_for_schedule(
            db, schedule, enrollment, months_ahead=months_to_cover(change_from), from_date=change_from
        )
        if stats["errors"]:
            raise ValueError(f"No se pudieron generar las clases: {stats['errors'][0]}")
        generated += stats["created"]

    await _move_student(db, enrollment, old_teacher_id)
    await db.commit()
    return {
        "old_teacher_id": old_teacher_id, "schedules_created": len(created),
        "classes_deleted": deleted, "classes_generated": generated,
    }


async def has_rooms(db: AsyncSession, organization_id: int | None) -> bool:
    """Con salas cargadas, cada horario lleva una: define también la sucursal de ese día."""
    return (await db.execute(
        select(Room.id).where(Room.organization_id == organization_id, Room.active.is_(True)).limit(1)
    )).first() is not None


async def check_room(db: AsyncSession, organization_id: int | None, schedule: Schedule,
                      enrollment: Enrollment, change_from: date) -> None:
    room = (await db.execute(
        select(Room).options(selectinload(Room.instruments)).where(Room.id == schedule.room_id)
    )).scalar_one_or_none()
    if room is None or room.organization_id != organization_id or not room.active:
        raise ValueError("Sala no encontrada en tu organización.")
    if not room_periods.fits({i.id for i in room.instruments}, enrollment):
        raise ValueError(f"{room.name}: {room_periods.NOT_FOR_SUBJECT}.")
    start = max(change_from, date.today())
    occupancy = await room_periods.Occupancy.load(db, organization_id, start, None)
    item = next((other for other in occupancy.schedules if other.id == schedule.id), schedule)
    problem = occupancy.conflict(
        room.id, item, room_periods.occurrences(item, start, None), ignore_schedules={schedule.id}
    )
    if problem:
        raise ValueError(f"{room.name}: {problem}.")


async def _move_student(db: AsyncSession, enrollment: Enrollment, old_teacher_id: int) -> None:
    """La app lista los alumnos por su profesor titular: si ya no le queda nada con el anterior, pasa al nuevo."""
    if enrollment.teacher_id == old_teacher_id:
        return
    student = await db.get(Student, enrollment.student_id)
    if student is None or student.teacher_id != old_teacher_id:
        return
    still = (await db.execute(
        select(Enrollment.id).where(
            Enrollment.student_id == student.id, Enrollment.teacher_id == old_teacher_id,
            Enrollment.id != enrollment.id,
        )
    )).scalars().first()
    if still is None:
        student.teacher_id = enrollment.teacher_id
