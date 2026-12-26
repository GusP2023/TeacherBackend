"""
CRUD operations for Schedule model
"""

import logging
from datetime import date, time, timedelta
from datetime import time as datetime_time
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, delete, update as sql_update, and_, or_, func, extract
from sqlalchemy.orm import selectinload
from app.models.room import Room
from app.models.room_period import RoomPeriod
from app.models.teacher import Teacher
from app.services import room_periods
from app.services import license_service
from app.services import institution
from app.models.schedule import Schedule, DayOfWeek
from app.models.attendance import Attendance, AttendanceStatus
from app.models.event import Event
from app.models.recovery import RecoveryRequest
from app.models.enrollment import Enrollment, EnrollmentStatus
from app.models.class_model import ClassFormat, Class, ClassType, ClassStatus
from app.models.student import Student
from app.schemas.schedule import ScheduleCreate, ScheduleUpdate
from app.core.config import settings
from app.jobs.class_generator import generate_classes_for_enrollment, _generate_classes_for_schedule, months_to_cover

logger = logging.getLogger(__name__)


async def get(db: AsyncSession, schedule_id: int) -> Schedule | None:
    """
    Obtener un horario por ID
    
    Args:
        db: Sesión de base de datos
        schedule_id: ID del horario
    
    Returns:
        Schedule si existe, None si no
    """
    result = await db.execute(
        select(Schedule).where(Schedule.id == schedule_id)
    )
    return result.scalar_one_or_none()


async def get_multi(
    db: AsyncSession,
    teacher_id: int,
    skip: int = 0,
    limit: int = 100
) -> list[Schedule]:
    """
    Obtener múltiples horarios de un profesor

    Args:
        db: Sesión de base de datos
        teacher_id: ID del profesor
        skip: Cantidad de registros a saltar (paginación)
        limit: Cantidad máxima de registros a retornar

    Returns:
        Lista de Schedules del profesor, ordenados por día y hora
    """
    result = await db.execute(
        select(Schedule)
        .options(selectinload(Schedule.enrollment))  # Cargar enrollment para validaciones
        .where(Schedule.teacher_id == teacher_id)
        .offset(skip)
        .limit(limit)
        .order_by(Schedule.day, Schedule.time)
    )
    return list(result.scalars().all())


async def get_by_enrollment(
    db: AsyncSession,
    enrollment_id: int
) -> list[Schedule]:
    """
    Obtener todos los horarios de una inscripción
    
    Un alumno puede tener múltiples horarios para el mismo instrumento
    Ejemplo: Piano los Lunes 16:00 y Jueves 18:00
    
    Args:
        db: Sesión de base de datos
        enrollment_id: ID de la inscripción
    
    Returns:
        Lista de Schedules de la inscripción, ordenados por día y hora
    """
    result = await db.execute(
        select(Schedule)
        .where(Schedule.enrollment_id == enrollment_id)
        .order_by(Schedule.day, Schedule.time)
    )
    return list(result.scalars().all())


async def check_schedule_conflict(
    db: AsyncSession,
    teacher_id: int,
    day: str,
    time: time,
    duration: int,
    exclude_schedule_id: int | None = None,
    enrollment_id: int | None = None
) -> Schedule | None:
    """
    Verificar si existe un conflicto de horario para el profesor

    Un conflicto ocurre cuando:
    - Mismo profesor, mismo día, horarios que se superponen
    - EXCEPCIÓN: Horarios grupales NO generan conflicto entre sí (hasta el límite)

    Args:
        db: Sesión de base de datos
        teacher_id: ID del profesor
        day: Día de la semana (monday, tuesday, etc)
        time: Hora de inicio (ej: "16:00:00")
        duration: Duración en minutos
        exclude_schedule_id: ID del schedule a excluir (para updates)
        enrollment_id: ID del enrollment (para consultar el formato)

    Returns:
        Schedule conflictivo si existe, None si no hay conflicto
    """
    from datetime import datetime, timedelta

    # DEBUG: Mostrar datos de entrada
    logger.info(f"\n=== VALIDANDO CONFLICTO ===")
    logger.info(f"Teacher ID: {teacher_id}")
    logger.info(f"Día: {day}")
    logger.info(f"Hora: {time} (tipo: {type(time)})")
    logger.info(f"Duración: {duration}")
    logger.info(f"Enrollment ID: {enrollment_id}")

    # Convertir time string a datetime para cálculos
    if isinstance(time, str):
        time_obj = datetime.strptime(time, "%H:%M:%S").time()
    else:
        time_obj = time

    # Calcular hora de fin del nuevo horario
    start_datetime = datetime.combine(datetime.today(), time_obj)
    end_datetime = start_datetime + timedelta(minutes=duration)
    end_time = end_datetime.time()

    logger.info(f"Hora inicio: {time_obj}, Hora fin: {end_time}")

    # Si se pasa enrollment_id, consultar el formato
    current_format = None
    current_subject = None
    if enrollment_id:
        result = await db.execute(
            select(Enrollment).where(Enrollment.id == enrollment_id)
        )
        enrollment = result.scalar_one_or_none()
        if enrollment:
            current_format = enrollment.format
            current_subject = getattr(enrollment, "instrument_id", None)
            logger.info(f"Formato del enrollment: {current_format}")

    # Función interna para extraer el valor string del formato (Enum o string)
    def extract_format(fmt):
        if not fmt:
            return ""
        val = getattr(fmt, 'value', fmt)
        return str(val).lower().replace("classformat.", "").strip()

    # Buscar schedules del mismo profesor y día que estén activos
    # Cargar enrollments para verificar formato
    query = select(Schedule).options(
        selectinload(Schedule.enrollment)
    ).where(
        and_(
            Schedule.teacher_id == teacher_id,
            Schedule.day == day,
            Schedule.active == True,
            or_(
                Schedule.valid_until == None,
                Schedule.valid_until >= datetime.today().date()
            )
        )
    )

    if exclude_schedule_id:
        query = query.where(Schedule.id != exclude_schedule_id)

    # Solo considerar schedules cuyo enrollment activo está vigente.
    query = query.join(Enrollment, Schedule.enrollment_id == Enrollment.id).where(
        Enrollment.status == EnrollmentStatus.ACTIVE
    )

    result = await db.execute(query)
    existing_schedules = result.scalars().all()

    logger.info(f"Schedules existentes encontrados: {len(existing_schedules)}")


    # Verificar superposición de horarios
    for existing in existing_schedules:
        existing_start = existing.time
        existing_end_datetime = datetime.combine(
            datetime.today(),
            existing_start
        ) + timedelta(minutes=existing.duration)
        existing_end = existing_end_datetime.time()

        logger.info(f"  Comparando con schedule ID {existing.id}: {existing_start} - {existing_end}")
        logger.info(f"  ¿{time_obj} < {existing_end}? {time_obj < existing_end}")
        logger.info(f"  ¿{end_time} > {existing_start}? {end_time > existing_start}")

        # Verificar si los horarios se superponen
        # (nuevo_inicio < existente_fin) AND (nuevo_fin > existente_inicio)
        if time_obj < existing_end and end_time > existing_start:
            # HAY SUPERPOSICIÓN DE TIEMPO
            logger.info(f"  → HAY SUPERPOSICIÓN DE TIEMPO")

            curr_fmt_str = extract_format(current_format)

            if curr_fmt_str == "group":
                existing_enrollment = existing.enrollment
                if not existing_enrollment and existing.enrollment_id is not None:
                    result_enrollment = await db.execute(
                        select(Enrollment).where(Enrollment.id == existing.enrollment_id)
                    )
                    existing_enrollment = result_enrollment.scalar_one_or_none()

                if existing_enrollment:
                    exist_fmt_str = extract_format(existing_enrollment.format)

                    logger.info(f"  → Formato actual normalizado: '{curr_fmt_str}', Formato existente normalizado: '{exist_fmt_str}'")

                    # Mismo horario exacto: Comparamos hora y minuto (ignoramos segundos/microsegundos)
                    is_exact_match = (
                        time_obj.hour == existing_start.hour and
                        time_obj.minute == existing_start.minute and
                        duration == existing.duration
                    )

                    logger.info(f"  → ¿Mismo horario exacto? {is_exact_match} (time: {time_obj.hour}:{time_obj.minute}=={existing_start.hour}:{existing_start.minute}, duration: {duration}=={existing.duration})")

                    same_subject = current_subject is None or (
                        getattr(existing_enrollment, "instrument_id", None) == current_subject
                    )
                    if exist_fmt_str == "group" and is_exact_match and same_subject:
                        logger.info(f"  ✓ Ambos son GRUPALES en el mismo slot - NO es conflicto")
                        continue  # No es conflicto, pueden compartir slot
                    else:
                        logger.warning(f"  ✗ No cumplen condiciones para compartir slot. (Formato existente es '{exist_fmt_str}', Horario coincidente: {is_exact_match})")
                else:
                    logger.warning("  ✗ No se pudo determinar el formato del enrollment existente")

            # Si llegamos aquí, SÍ es un conflicto
            logger.warning(f"  ¡CONFLICTO DETECTADO CON SCHEDULE {existing.id}!")
            return existing

    logger.info(f"No hay conflictos\n")
    return None


def _minutes(at: time) -> int:
    return at.hour * 60 + at.minute


def _hours(at: time, duration: int) -> str:
    end = _minutes(at) + duration
    return f"de {at:%H:%M} a {end // 60 % 24:02d}:{end % 60:02d}"


async def dated_conflicts(
    db: AsyncSession,
    teacher_id: int,
    day,
    start,
    duration: int,
    from_date: date,
    to_date: date | None = None,
    exclude_enrollment_id: int | None = None,
    exclude_schedule_id: int | None = None,
    group: bool = False,
) -> list[dict]:
    """
    Lo que ocupa al profesor en fechas puntuales de ese día de la semana y se pisa con el horario:
    clases (salvo con licencia), recuperaciones pedidas y eventos. No hace falta que empiecen juntos.
    """
    if isinstance(start, str):
        start = datetime_time.fromisoformat(start)
    day_num = DAY_TO_NUM.get(str(getattr(day, "value", day)).lower())
    if day_num is None:
        return []
    to_date = to_date or from_date + timedelta(days=365)
    begin, end = _minutes(start), _minutes(start) + duration

    def clashes(on: date, at: time, minutes: int) -> bool:
        # isoweekday: lunes 1 ... domingo 7; DAY_TO_NUM: domingo 0
        return on.isoweekday() % 7 == day_num and _minutes(at) < end and begin < _minutes(at) + minutes

    found: list[dict] = []

    query = (
        select(Class, Student)
        .join(Enrollment, Class.enrollment_id == Enrollment.id)
        .join(Student, Enrollment.student_id == Student.id)
        .outerjoin(Attendance, Attendance.class_id == Class.id)
        .where(
            Class.teacher_id == teacher_id,
            Class.date >= from_date,
            Class.date <= to_date,
            Class.status == ClassStatus.SCHEDULED,
            Enrollment.status == EnrollmentStatus.ACTIVE,
            or_(Attendance.id.is_(None), Attendance.status != AttendanceStatus.LICENSE),
        )
    )
    if exclude_enrollment_id is not None:
        query = query.where(Class.enrollment_id != exclude_enrollment_id)
    if exclude_schedule_id is not None:
        query = query.where(or_(Class.schedule_id.is_(None), Class.schedule_id != exclude_schedule_id))
    for cls, student in (await db.execute(query)).all():
        # Los grupales comparten el turno exacto
        shared = group and cls.format == ClassFormat.GROUP and cls.time == start and cls.duration == duration
        if not shared and clashes(cls.date, cls.time, cls.duration):
            found.append({
                "date": cls.date, "time": cls.time, "duration": cls.duration, "type": cls.type.value,
                "student_id": student.id, "student_name": student.name,
                "label": f"{'recuperación' if cls.type == ClassType.RECOVERY else 'clase'} de {student.name}",
            })

    pending = await db.execute(
        select(RecoveryRequest, Student)
        .join(Enrollment, RecoveryRequest.enrollment_id == Enrollment.id)
        .join(Student, Enrollment.student_id == Student.id)
        .where(
            RecoveryRequest.teacher_id == teacher_id,
            RecoveryRequest.status == "pending",
            RecoveryRequest.date >= max(from_date, date.today()),
            RecoveryRequest.date <= to_date,
        )
    )
    for item, student in pending.all():
        if item.enrollment_id != exclude_enrollment_id and clashes(item.date, item.time, item.duration):
            found.append({
                "date": item.date, "time": item.time, "duration": item.duration, "type": "request",
                "student_id": student.id, "student_name": student.name,
                "label": f"recuperación pedida de {student.name}",
            })

    events = await db.execute(
        select(Event).join(Event.teachers)
        .where(Teacher.id == teacher_id, Event.date >= from_date, Event.date <= to_date)
    )
    for event in events.scalars().unique().all():
        if clashes(event.date, event.time_start, event.duration):
            found.append({
                "date": event.date, "time": event.time_start, "duration": event.duration, "type": "event",
                "student_id": 0, "student_name": event.title,
                "label": f"evento «{event.title}»",
            })

    return sorted(found, key=lambda c: (c["date"], c["time"]))


def busy_message(conflicts: list[dict]) -> str:
    """Aviso, no bloqueo: un profesor puede salir un momento de su clase a un ensayo."""
    shown = "; ".join(
        f"{c['date']:%d/%m} {_hours(c['time'], c['duration'])} ({c['label']})" for c in conflicts[:3]
    )
    more = f" y {len(conflicts) - 3} más" if len(conflicts) > 3 else ""
    return f"Aviso: el profesor también tiene algo el {shown}{more}. Se puede guardar igual."


async def group_mates(db: AsyncSession, teacher_id: int, day, start, duration: int, instrument_id: int,
                      exclude_enrollment_id: int) -> list[Schedule]:
    """Los otros alumnos del mismo grupo: profesor, materia, día, hora y duración."""
    query = (
        select(Schedule)
        .options(selectinload(Schedule.enrollment))
        .join(Enrollment, Schedule.enrollment_id == Enrollment.id)
        .where(
            Schedule.teacher_id == teacher_id, Schedule.day == day, Schedule.time == start,
            Schedule.duration == duration, Schedule.active == True,  # noqa: E712
            or_(Schedule.valid_until.is_(None), Schedule.valid_until >= date.today()),
            Enrollment.status == EnrollmentStatus.ACTIVE, Enrollment.format == ClassFormat.GROUP,
            Enrollment.instrument_id == instrument_id, Enrollment.id != exclude_enrollment_id,
        )
    )
    return list((await db.execute(query)).scalars().all())


async def group_of(db: AsyncSession, schedule: Schedule) -> list[Schedule]:
    """Los compañeros de grupo de un horario (vacío si es individual)."""
    enrollment_obj = await db.get(Enrollment, schedule.enrollment_id)
    if enrollment_obj is None or enrollment_obj.format != ClassFormat.GROUP:
        return []
    return await group_mates(
        db, schedule.teacher_id, schedule.day, schedule.time, schedule.duration,
        enrollment_obj.instrument_id, enrollment_obj.id,
    )


async def _group_limit(db: AsyncSession, teacher_id: int, instrument_id: int | None) -> int:
    teacher = await db.get(Teacher, teacher_id)
    profile = await institution.get_profile(db, getattr(teacher, "organization_id", None))
    return institution.group_size_for(profile, instrument_id)


async def ensure_slot_free(db: AsyncSession, teacher_id: int, day, start, duration: int, enrollment_id: int,
                           exclude_schedule_id: int | None = None) -> int | None:
    """
    Dos horarios fijos no pueden pisarse: ni del profesor ni del alumno.
    Si el alumno se suma a un grupo, devuelve la sala en la que ese grupo ya está.
    """
    if isinstance(start, str):
        start = datetime_time.fromisoformat(start)
    other = await check_schedule_conflict(
        db, teacher_id=teacher_id, day=day, time=start, duration=duration,
        exclude_schedule_id=exclude_schedule_id, enrollment_id=enrollment_id,
    )
    if other:
        raise ValueError(
            f"Conflicto de horario: el profesor no puede estar en dos lugares a la vez, "
            f"ya tiene un horario {_hours(other.time, other.duration)} ese día."
        )

    enrollment_obj = await db.get(Enrollment, enrollment_id)
    if enrollment_obj is None:
        return
    query = (
        select(Schedule)
        .join(Enrollment, Schedule.enrollment_id == Enrollment.id)
        .where(
            Enrollment.student_id == enrollment_obj.student_id,
            Enrollment.status == EnrollmentStatus.ACTIVE,
            Schedule.day == day,
            Schedule.active == True,  # noqa: E712
            or_(Schedule.valid_until.is_(None), Schedule.valid_until >= date.today()),
        )
    )
    if exclude_schedule_id is not None:
        query = query.where(Schedule.id != exclude_schedule_id)
    begin = _minutes(start)
    for mine in (await db.execute(query)).scalars().all():
        if _minutes(mine.time) < begin + duration and begin < _minutes(mine.time) + mine.duration:
            raise ValueError(
                f"Conflicto de horario: el alumno no puede estar en dos clases a la vez, "
                f"ya tiene clase {_hours(mine.time, mine.duration)} ese día."
            )

    if enrollment_obj.format != ClassFormat.GROUP:
        return None
    mates = await group_mates(db, teacher_id, day, start, duration, enrollment_obj.instrument_id, enrollment_id)
    limit = await _group_limit(db, teacher_id, enrollment_obj.instrument_id)
    if len(mates) >= limit:
        raise ValueError(f"Ese grupo está lleno ({len(mates)}/{limit}).")
    return next((mate.room_id for mate in mates if mate.room_id is not None), None)


async def create(db: AsyncSession, schedule_data: ScheduleCreate) -> Schedule:
    """
    Crear un horario nuevo (template recurrente)

    Este horario se usará para generar clases automáticamente
    Ejemplo: "Martes 16:00" genera clases todos los martes

    VALIDACIÓN: No permite crear horarios que se superpongan con otros
    del mismo profesor en el mismo día

    Args:
        db: Sesión de base de datos
        schedule_data: Datos del horario a crear

    Returns:
        Schedule creado con id asignado

    Raises:
        ValueError: Si hay conflicto de horarios
    """
    group_room = await ensure_slot_free(
        db, schedule_data.teacher_id, schedule_data.day, schedule_data.time, schedule_data.duration,
        schedule_data.enrollment_id,
    )
    if group_room and schedule_data.room_id and schedule_data.room_id != group_room:
        raise ValueError("A esa hora el grupo ya está en otra sala: el profesor no puede estar en dos.")

    schedule = Schedule(**schedule_data.model_dump())
    if group_room:
        schedule.room_id = group_room

    db.add(schedule)
    await db.commit()
    await db.refresh(schedule)

    # 🔥 GENERAR CLASES AUTOMÁTICAMENTE (mes actual + 2 meses siguientes)
    logger.info(f"Generando clases automáticas para enrollment {schedule_data.enrollment_id}...")
    try:
        stats = await generate_classes_for_enrollment(
            db,
            schedule_data.enrollment_id,
            months_ahead=months_to_cover(schedule.valid_from),
            from_date=schedule.valid_from
        )
        logger.info(f"Clases generadas: {stats}")

        if stats.get('error'):
            msg = f"Error al generar clases: {stats['error']}"
            logger.error(msg)
            raise ValueError(msg)
        if stats.get('errors'):
            msg = f"Generación parcial/errores: {stats['errors']}"
            logger.error(msg)
            raise ValueError(msg)

        # Persistir las clases generadas en la misma transacción.
        await db.commit()

    except Exception as e:
        logger.error(f"Error al generar clases automáticas para schedule {schedule.id}: {e}", exc_info=True)
        raise

    return schedule


async def update(
    db: AsyncSession,
    schedule_id: int,
    schedule_data: ScheduleUpdate
) -> Schedule | None:
    """
    Actualizar un horario existente

    VALIDACIÓN: Si se cambia día, hora o duración, verifica que no haya conflictos

    Args:
        db: Sesión de base de datos
        schedule_id: ID del horario a actualizar
        schedule_data: Datos a actualizar (solo campos no None)

    Returns:
        Schedule actualizado si existe, None si no

    Raises:
        ValueError: Si hay conflicto de horarios al actualizar
    """
    # Obtener el horario
    result = await db.execute(
        select(Schedule).where(Schedule.id == schedule_id)
    )
    schedule_obj = result.scalar_one_or_none()

    if not schedule_obj:
        return None

    # Actualizar solo campos que no sean None
    update_data = schedule_data.model_dump(exclude_unset=True)

    # Si se está modificando día, hora o duración, validar conflictos
    if any(field in update_data for field in ['day', 'time', 'duration']):
        new_day = update_data.get('day', schedule_obj.day)
        new_time = update_data.get('time', schedule_obj.time)
        new_duration = update_data.get('duration', schedule_obj.duration)

        await ensure_slot_free(
            db, schedule_obj.teacher_id, new_day, new_time, new_duration, schedule_obj.enrollment_id,
            exclude_schedule_id=schedule_id,
        )

    room_changed = 'room_id' in update_data and update_data.get('room_id') != schedule_obj.room_id
    if room_changed and update_data['room_id'] is not None:
        room = await db.get(Room, update_data['room_id'], options=[selectinload(Room.instruments)])
        enrollment_obj = await db.get(Enrollment, schedule_obj.enrollment_id)
        if room and not room_periods.fits({i.id for i in room.instruments}, enrollment_obj):
            raise ValueError(f"{room.name}: {room_periods.NOT_FOR_SUBJECT}.")

    for field, value in update_data.items():
        setattr(schedule_obj, field, value)

    if room_changed:
        await db.execute(
            sql_update(Class)
            .where(
                Class.schedule_id == schedule_id,
                Class.date >= date.today(),
                Class.status == ClassStatus.SCHEDULED,
            )
            .values(room_id=update_data.get('room_id'))
        )
        await db.flush()
        await room_periods.apply_to_classes(db, schedule_obj, date.today())

    await db.commit()
    await db.refresh(schedule_obj)

    return schedule_obj


async def validate_slot_availability(
    db: AsyncSession,
    teacher_id: int,
    day: str,
    time: str,
    format: ClassFormat,
    duration: int = 45,
    exclude_schedule_id: int | None = None,
    instrument_id: int | None = None,
    from_date: date | None = None,
) -> dict:
    from datetime import datetime, timedelta

    if isinstance(time, str):
        if len(time) == 5:
            time = f"{time}:00"
        time_obj = datetime.strptime(time, "%H:%M:%S").time()
    else:
        time_obj = time

    group_limit = await _group_limit(db, teacher_id, instrument_id)
    new_start = time_obj
    new_end = (datetime.combine(datetime.today(), time_obj) + timedelta(minutes=duration)).time()

    result = await db.execute(
        select(Schedule)
        .options(selectinload(Schedule.enrollment).selectinload(Enrollment.student))
        .join(Enrollment, Schedule.enrollment_id == Enrollment.id)
        .where(
            and_(
                Schedule.teacher_id == teacher_id,
                Schedule.day == day,
                Schedule.active == True,
                Enrollment.status == EnrollmentStatus.ACTIVE,
                or_(
                    Schedule.valid_until == None,
                    Schedule.valid_until >= datetime.today().date()
                )
            )
        )
    )
    # El horario que se está cambiando no choca consigo mismo
    all_day_schedules = [s for s in result.scalars().all() if s.id != exclude_schedule_id]

    overlapping = []
    for s in all_day_schedules:
        s_start = s.time
        s_end = (datetime.combine(datetime.today(), s_start) + timedelta(minutes=s.duration)).time()
        if new_start < s_end and new_end > s_start:
            overlapping.append(s)

    # Con fecha de inicio solo importa lo que pasa desde ahí, durante un mes
    dated = await dated_conflicts(
        db, teacher_id, day, time_obj, duration, from_date or date.today(),
        to_date=institution.end_of_month(from_date) if from_date else None,
        exclude_schedule_id=exclude_schedule_id, group=format == ClassFormat.GROUP,
    )
    if not overlapping:
        max_capacity = group_limit if format == ClassFormat.GROUP else 1
        return {
            "available": True,
            "message": "Horario disponible",
            "current_students": 0,
            "max_students": max_capacity,
            "existing_format": None,
            "conflict": False,
            "warning": busy_message(dated) if dated else None,
        }

    exact_matches = [s for s in overlapping if s.time == time_obj and s.duration == duration]
    partial_overlaps = [s for s in overlapping if not (s.time == time_obj and s.duration == duration)]

    if partial_overlaps:
        first = partial_overlaps[0]
        enrollment_obj = first.enrollment or (await db.execute(
            select(Enrollment).where(Enrollment.id == first.enrollment_id)
        )).scalar_one()
        overlap_start = first.time.strftime('%H:%M')
        overlap_end = (datetime.combine(datetime.today(), first.time) + timedelta(minutes=first.duration)).strftime('%H:%M')
        student_name = None
        if getattr(enrollment_obj, 'student', None):
            student_name = enrollment_obj.student.name
        else:
            student_record = await db.execute(select(Student).where(Student.id == enrollment_obj.student_id))
            student_record = student_record.scalar_one_or_none()
            student_name = student_record.name if student_record else None
        student_suffix = f" de {student_name}" if student_name else ''
        return {
            "available": False,
            "message": f"Conflicto con clase de {overlap_start} a {overlap_end}{student_suffix}",
            "current_students": len(overlapping),
            "max_students": group_limit if format == ClassFormat.GROUP else 1,
            "existing_format": enrollment_obj.format.value,
            "conflict": True
        }

    first = exact_matches[0]
    existing_enrollment = first.enrollment or (await db.execute(
        select(Enrollment).where(Enrollment.id == first.enrollment_id)
    )).scalar_one()
    existing_format = existing_enrollment.format

    if existing_format != format:
        format_name = "individual" if existing_format == ClassFormat.INDIVIDUAL else "grupal"
        return {
            "available": False,
            "message": f"Este horario ya existe como {format_name}",
            "current_students": len(exact_matches),
            "max_students": group_limit if existing_format == ClassFormat.GROUP else 1,
            "existing_format": existing_format.value,
            "conflict": True
        }

    current_count = len(exact_matches)

    if instrument_id is not None and existing_format == ClassFormat.GROUP and any(
        getattr(s.enrollment, "instrument_id", instrument_id) != instrument_id for s in exact_matches
    ):
        return {
            "available": False,
            "message": "A esa hora el profesor tiene un grupo de otra materia",
            "current_students": current_count,
            "max_students": group_limit,
            "existing_format": existing_format.value,
            "conflict": True
        }

    if existing_format == ClassFormat.INDIVIDUAL:
        exact_start = first.time.strftime('%H:%M')
        exact_end = (datetime.combine(datetime.today(), first.time) + timedelta(minutes=first.duration)).strftime('%H:%M')
        student_name = None
        if getattr(existing_enrollment, 'student', None):
            student_name = existing_enrollment.student.name
        else:
            student_record = await db.execute(select(Student).where(Student.id == existing_enrollment.student_id))
            student_record = student_record.scalar_one_or_none()
            student_name = student_record.name if student_record else None
        student_suffix = f" de {student_name}" if student_name else ''
        return {
            "available": False,
            "message": f"Conflicto con clase individual de {exact_start} a {exact_end}{student_suffix}",
            "current_students": current_count,
            "max_students": 1,
            "existing_format": existing_format.value,
            "conflict": False
        }

    max_capacity = group_limit
    if current_count >= max_capacity:
        return {
            "available": False,
            "message": f"Horario Grupal lleno ({current_count}/{max_capacity})",
            "current_students": current_count,
            "max_students": max_capacity,
            "existing_format": existing_format.value,
            "conflict": False
        }

    return {
        "available": True,
        "message": f"Horario Grupal con {current_count}/{max_capacity} alumnos",
        "current_students": current_count,
        "max_students": max_capacity,
        "existing_format": existing_format.value,
        "conflict": False,
        "group_room_id": next((s.room_id for s in exact_matches if getattr(s, "room_id", None)), None),
    }


async def validate_schedule_removal(
    db: AsyncSession,
    schedule_id: int,
    remove_from: date
) -> dict:
    """
    Valida que se pueda eliminar un horario desde una fecha.
    
    Validaciones:
    1. Schedule existe
    2. No hay clases con asistencia desde remove_from
    3. No hay recuperaciones futuras en ese día/hora
    
    Returns:
        {
            "valid": bool,
            "classes_with_attendance": [...],
            "recovery_conflicts": [...],
            "classes_to_delete": int
        }
    """
    from app.models.attendance import Attendance
    
    # Obtener schedule
    result = await db.execute(
        select(Schedule).where(Schedule.id == schedule_id)
    )
    schedule = result.scalar_one_or_none()
    
    if not schedule:
        return {
            "valid": False,
            "error": "Schedule no encontrado"
        }
    
    # 1. Buscar clases con asistencia desde remove_from
    classes_with_attendance_result = await db.execute(
        select(Class)
        .join(Attendance, Attendance.class_id == Class.id)
        .where(
            and_(
                Class.schedule_id == schedule_id,
                Class.date >= remove_from,
                Class.type == ClassType.REGULAR,
                Class.status == ClassStatus.SCHEDULED
            )
        )
        .order_by(Class.date)
    )
    classes_with_attendance = classes_with_attendance_result.scalars().all()
    
    # 2. Buscar recuperaciones futuras en ese día/hora/enrollment
    # Mapeo de días a PostgreSQL dow (0=Domingo, 1=Lunes...6=Sábado)
    PG_DAY_MAP = {
        'monday': 1,
        'tuesday': 2,
        'wednesday': 3,
        'thursday': 4,
        'friday': 5,
        'saturday': 6,
        'sunday': 0,
    }
    target_dow = PG_DAY_MAP[schedule.day.value]
    
    recovery_conflicts_result = await db.execute(
        select(Class)
        .where(
            and_(
                Class.enrollment_id == schedule.enrollment_id,
                Class.type == ClassType.RECOVERY,
                Class.date >= remove_from,
                Class.time == schedule.time,
                extract('dow', Class.date) == target_dow,
                Class.status == ClassStatus.SCHEDULED
            )
        )
        .order_by(Class.date)
    )
    recovery_conflicts = recovery_conflicts_result.scalars().all()
    
    # 3. Contar clases que SE ELIMINARÍAN
    classes_to_delete_result = await db.execute(
        select(func.count(Class.id))
        .where(
            and_(
                Class.schedule_id == schedule_id,
                Class.date >= remove_from,
                Class.type == ClassType.REGULAR,
                Class.status == ClassStatus.SCHEDULED
            )
        )
    )
    classes_to_delete = classes_to_delete_result.scalar() or 0
    
    # Determinar si es válido
    valid = (
        len(classes_with_attendance) == 0 and
        len(recovery_conflicts) == 0
    )
    
    return {
        "valid": valid,
        "classes_with_attendance": [
            {
                "class_id": cls.id,
                "date": cls.date,
                "time": cls.time
            }
            for cls in classes_with_attendance
        ],
        "recovery_conflicts": [
            {
                "class_id": cls.id,
                "date": cls.date,
                "time": cls.time
            }
            for cls in recovery_conflicts
        ],
        "classes_to_delete": classes_to_delete
    }


async def remove_schedule_with_history(
    db: AsyncSession,
    schedule_id: int,
    remove_from: date
) -> dict:
    """
    Elimina un horario CON histórico (soft-delete).
    
    Flujo:
    1. Validar que se puede eliminar
    2. Eliminar clases regulares scheduled desde remove_from
    3. Marcar schedule: valid_until=remove_from, active=False
    4. NO eliminar físicamente el schedule
    
    Transacción atómica: Si falla cualquier paso → rollback
    
    Returns:
        {
            "schedule_id": int,
            "classes_deleted": int,
            "valid_until": date,
            "message": str
        }
    
    Raises:
        ValueError: Si hay conflictos que impiden la eliminación
    """
    
    # Validar
    validation = await validate_schedule_removal(db, schedule_id, remove_from)
    
    if not validation.get("valid"):
        # Formatear errores
        errors = []
        
        if validation.get("classes_with_attendance"):
            dates = [c["date"].strftime('%d-%b') for c in validation["classes_with_attendance"][:3]]
            if len(validation["classes_with_attendance"]) > 3:
                dates.append(f"y {len(validation['classes_with_attendance']) - 3} más")
            errors.append(f"Clases con asistencia: {', '.join(dates)}")
        
        if validation.get("recovery_conflicts"):
            dates = [c["date"].strftime('%d-%b') for c in validation["recovery_conflicts"][:3]]
            if len(validation["recovery_conflicts"]) > 3:
                dates.append(f"y {len(validation['recovery_conflicts']) - 3} más")
            errors.append(f"Recuperaciones en conflicto: {', '.join(dates)}")
        
        if validation.get("error"):
            errors.append(validation["error"])
        
        raise ValueError(". ".join(errors))
    
    # Obtener schedule
    result = await db.execute(
        select(Schedule).where(Schedule.id == schedule_id)
    )
    schedule = result.scalar_one()

    # Validar que no se intente extender un horario ya inactivo hacia el futuro
    if not schedule.active and schedule.valid_until and remove_from > schedule.valid_until:
        raise ValueError("No puedes extender la fecha de un horario inactivo porque el cupo pudo haber sido ocupado. Usa el botón 'Reactivar' en su lugar.")
    
    await license_service.revert_break_licenses(
        db, schedule.enrollment_id, remove_from, schedule_id=schedule_id
    )

    # Eliminar clases regulares scheduled desde remove_from
    delete_result = await db.execute(
        delete(Class).where(
            and_(
                Class.schedule_id == schedule_id,
                Class.date >= remove_from,
                Class.type == ClassType.REGULAR,
                Class.status == ClassStatus.SCHEDULED
            )
        )
    )
    classes_deleted = delete_result.rowcount
    
    # Marcar schedule como inactivo (SOFT-DELETE)
    schedule.valid_until = remove_from
    schedule.active = False
    
    await db.commit()
    await db.refresh(schedule)
    
    return {
        "schedule_id": schedule.id,
        "classes_deleted": classes_deleted,
        "valid_until": schedule.valid_until,
        "message": f"Horario eliminado exitosamente. Se eliminaron {classes_deleted} clases futuras."
    }


async def remove(db: AsyncSession, schedule_id: int) -> bool:
    """
    Eliminar un horario (eliminación física)

    IMPORTANTE: Esto NO elimina las clases ya generadas
    Solo evita que se generen nuevas clases en el futuro

    Args:
        db: Sesión de base de datos
        schedule_id: ID del horario a eliminar

    Returns:
        True si se eliminó correctamente, False si no existe
    """
    # Obtener el horario
    result = await db.execute(
        select(Schedule).where(Schedule.id == schedule_id)
    )
    schedule = result.scalar_one_or_none()

    if not schedule:
        return False

    # Eliminar físicamente (las clases ya creadas permanecen)
    await db.delete(schedule)
    await db.commit()

    return True

# ========================================
# PASO 4: VALIDACIÓN DE DISPONIBILIDAD
# ========================================

# Mapeo de días a números PostgreSQL (extract('dow'): 0=Domingo, 1=Lunes, ..., 6=Sábado)
DAY_TO_NUM = {
    'sunday': 0,
    'monday': 1,
    'tuesday': 2,
    'wednesday': 3,
    'thursday': 4,
    'friday': 5,
    'saturday': 6,
}


async def check_schedule_availability_dates(
    db: AsyncSession,
    day: str,
    time_str: str,
    teacher_id: int,
    from_date: date,
    to_date: date | None = None,
    exclude_enrollment_id: int | None = None,
    duration: int = 45,
) -> list[dict]:
    """Lo que impide reactivar un horario: otro horario fijo que se pisa. Lo puntual solo avisa."""
    start = datetime_time.fromisoformat(time_str) if isinstance(time_str, str) else time_str
    other = await check_schedule_conflict(
        db, teacher_id=teacher_id, day=day, time=start, duration=duration, enrollment_id=exclude_enrollment_id,
    )
    if other is None or other.enrollment_id == exclude_enrollment_id:
        return []
    student = (await db.execute(
        select(Student).join(Enrollment, Enrollment.student_id == Student.id)
        .where(Enrollment.id == other.enrollment_id)
    )).scalars().first()
    day_num = DAY_TO_NUM.get(str(getattr(day, "value", day)).lower(), 0)
    first = from_date + timedelta(days=(day_num - from_date.isoweekday() % 7) % 7)
    return [{
        "date": first, "type": "regular",
        "student_id": student.id if student else 0,
        "student_name": student.name if student else "otro alumno",
    }]


async def reactivate_schedule(
    db: AsyncSession,
    schedule_id: int,
    valid_from: date
) -> dict:
    """
    Reactiva un horario inactivo creando un nuevo schedule con el mismo día/hora/duración.

    Diferencias con change_schedule:
    - El schedule original puede estar inactivo (active=False)
    - No elimina clases (ya no había)
    - Valida disponibilidad del slot desde valid_from
    - Si el slot está ocupado, lanza ValueError con detalle de conflictos

    Flujo:
    1. Obtener schedule original
    2. Verificar que esté inactivo (si está activo, rechazar — usar change en su lugar)
    3. Verificar disponibilidad del slot desde valid_from
    4. Crear nuevo schedule activo (mismo day/time/duration/enrollment/teacher)
    5. Generar clases desde valid_from
    6. Commit atómico

    Raises:
        ValueError: schedule activo, slot ocupado, o error de generación
    """
    result = await db.execute(select(Schedule).where(Schedule.id == schedule_id))
    old_schedule = result.scalar_one_or_none()
    if not old_schedule:
        raise ValueError("Horario no encontrado")

    if old_schedule.active:
        raise ValueError("El horario ya está activo. Usa 'Cambiar horario' en su lugar.")

    group_room = await ensure_slot_free(
        db, old_schedule.teacher_id, old_schedule.day, old_schedule.time, old_schedule.duration,
        old_schedule.enrollment_id, exclude_schedule_id=schedule_id,
    )

    new_schedule = Schedule(
        enrollment_id=old_schedule.enrollment_id,
        teacher_id=old_schedule.teacher_id,
        day=old_schedule.day,
        time=old_schedule.time,
        duration=old_schedule.duration,
        valid_from=valid_from,
        valid_until=None,
        active=True,
        room_id=group_room,
    )
    db.add(new_schedule)
    await db.flush()

    enrollment_obj = await db.get(Enrollment, new_schedule.enrollment_id)
    if not enrollment_obj:
        raise ValueError("Enrollment no encontrado al generar clases")

    stats = await _generate_classes_for_schedule(
        db, new_schedule, enrollment_obj, months_ahead=2, from_date=valid_from
    )

    if stats.get('errors'):
        msg = f"Generación parcial/errores: {stats.get('errors')}"
        raise ValueError(msg)

    classes_generated = stats.get("created", 0)

    await db.commit()

    return {
        "old_schedule_id": schedule_id,
        "new_schedule_id": new_schedule.id,
        "classes_generated": classes_generated,
    }


async def _carry_rooms(db: AsyncSession, old: Schedule, new: Schedule, change_from: date) -> None:
    """El horario nuevo conserva la sala (si está libre) y las salas por período vigentes."""
    teacher = await db.get(Teacher, new.teacher_id)
    if old.room_id is not None and teacher is not None and teacher.organization_id is not None:
        occupancy = await room_periods.Occupancy.load(db, teacher.organization_id, change_from, None)
        item = next((s for s in occupancy.schedules if s.id == new.id), None)
        days = [d for d in room_periods.occurrences(new, change_from, None) if d >= date.today()]
        if item is not None and not occupancy.conflict(old.room_id, item, days, ignore_schedules={new.id, old.id}):
            new.room_id = old.room_id
    periods = (await db.execute(select(RoomPeriod).where(RoomPeriod.schedule_id == old.id))).scalars().all()
    for p in periods:
        if p.end_date is None or p.end_date >= change_from:
            db.add(RoomPeriod(
                organization_id=p.organization_id, schedule_id=new.id, room_id=p.room_id,
                start_date=max(p.start_date, change_from), end_date=p.end_date, outage_id=p.outage_id,
            ))
    await db.flush()


async def _ensure_room(db: AsyncSession, new: Schedule, change_from: date) -> None:
    """La sala elegida tiene que ser de la escuela, servir para la materia y estar libre."""
    teacher = await db.get(Teacher, new.teacher_id)
    room = (await db.execute(
        select(Room).options(selectinload(Room.instruments)).where(Room.id == new.room_id)
    )).scalar_one_or_none()
    if room is None or teacher is None or room.organization_id != teacher.organization_id or not room.active:
        raise ValueError("Sala no encontrada en tu organización.")
    start = max(change_from, date.today())
    occupancy = await room_periods.Occupancy.load(db, teacher.organization_id, start, None)
    item = next((s for s in occupancy.schedules if s.id == new.id), new)
    problem = occupancy.conflict(
        room.id, item, room_periods.occurrences(item, start, None), ignore_schedules={new.id}
    )
    if problem:
        raise ValueError(f"{room.name}: {problem}.")


async def change_schedule(
    db: AsyncSession,
    schedule_id: int,
    new_day: DayOfWeek,
    new_time: time,
    change_from: date,
    room_id: int | None = None,
) -> dict:
    """
    Cambia el horario de un alumno de forma atómica.

    Flujo:
    1. Obtener schedule antiguo y su enrollment
    2. Validar que nuevo día/hora no es igual al actual
    3. Validar que no haya clases con asistencia desde change_from → error bloqueante
    4. Validar que no haya recuperaciones del mismo alumno que caigan en nuevo día/hora → error bloqueante
    5. Eliminar clases type='regular' + status='scheduled' desde change_from del schedule antiguo
    6. Marcar schedule antiguo: valid_until=change_from, active=false
    7. Crear nuevo schedule: valid_from=change_from, active=true (mismo enrollment, teacher, duration)
    8. Generar clases desde change_from para el nuevo schedule
    9. Commit. Si falla cualquier paso → rollback automático.

    Returns:
        dict con old_schedule_id, new_schedule_id, classes_deleted, classes_generated

    Raises:
        ValueError: Si nuevo día/hora es igual al actual
        ValueError: Si hay clases con asistencia (incluye fechas específicas en el mensaje)
        ValueError: Si hay recuperaciones en conflicto (incluye fechas específicas en el mensaje)
    """
    # 1. Obtener schedule antiguo
    result = await db.execute(
        select(Schedule).where(Schedule.id == schedule_id)
    )
    old_schedule = result.scalar_one_or_none()
    if not old_schedule:
        raise ValueError("Schedule no encontrado")

    # 2. Validar que nuevo día/hora es diferente
    if old_schedule.day == new_day and old_schedule.time == new_time:
        raise ValueError("El nuevo horario es igual al actual")

    enrollment_id = old_schedule.enrollment_id

    # 3. Validar clases con asistencia desde change_from
    # "tiene asistencia" = existe registro en Attendance para esa clase
    result = await db.execute(
        select(Class)
        .join(Attendance, Attendance.class_id == Class.id)
        .where(
            and_(
                Class.schedule_id == schedule_id,
                Class.date >= change_from,
                Class.type == ClassType.REGULAR,
                Class.status == ClassStatus.SCHEDULED
            )
        )
        .order_by(Class.date)
    )
    classes_with_attendance = result.scalars().all()

    if classes_with_attendance:
        dates_str = ", ".join(
            [c.date.strftime('%d-%b') for c in classes_with_attendance[:5]]
        )
        if len(classes_with_attendance) > 5:
            dates_str += f" (y {len(classes_with_attendance) - 5} más)"
        raise ValueError(
            f"No se puede cambiar el horario. Clases con asistencia marcada: {dates_str}. "
            f"Elimina las asistencias o ajusta la fecha de cambio."
        )

    # 4. Validar recuperaciones que caigan en nuevo día/hora
    # Las recuperaciones tienen schedule_id = NULL, buscar por enrollment_id
    # Un conflicto ocurre si: la fecha de la recuperación es el mismo día de semana
    # que new_day Y la hora es new_time
    #
    # Mapeo de DayOfWeek a número (PostgreSQL: dow 0=Domingo, 1=Lunes...6=Sábado)
    PG_DAY_MAP = {
        'monday': 1,
        'tuesday': 2,
        'wednesday': 3,
        'thursday': 4,
        'friday': 5,
        'saturday': 6,
        'sunday': 0,
    }
    target_dow = PG_DAY_MAP[new_day.value]

    result = await db.execute(
        select(Class).where(
            and_(
                Class.enrollment_id == enrollment_id,
                Class.type == ClassType.RECOVERY,
                Class.date >= change_from,
                Class.time == new_time,
                extract('dow', Class.date) == target_dow
            )
        )
        .order_by(Class.date)
    )
    recovery_conflicts = result.scalars().all()

    if recovery_conflicts:
        dates_str = ", ".join(
            [c.date.strftime('%d-%b') for c in recovery_conflicts[:5]]
        )
        if len(recovery_conflicts) > 5:
            dates_str += f" (y {len(recovery_conflicts) - 5} más)"
        raise ValueError(
            f"No se puede cambiar al horario {new_day.value} {new_time.strftime('%H:%M')}. "
            f"Hay recuperaciones en ese horario: {dates_str}. "
            f"Mueve o cancela las recuperaciones primero."
        )

    group_room = await ensure_slot_free(
        db, old_schedule.teacher_id, new_day, new_time, old_schedule.duration, enrollment_id,
        exclude_schedule_id=schedule_id,
    )
    if group_room and room_id and room_id != group_room:
        raise ValueError("A esa hora el grupo ya está en otra sala: el profesor no puede estar en dos.")

    # Licencias automáticas de receso de hoy en adelante con crédito sin usar: se devuelven y el
    # generador las vuelve a crear según las fechas del horario nuevo (puede haber más o menos).
    await license_service.revert_break_licenses(
        db, enrollment_id, max(change_from, date.today()), schedule_id=schedule_id
    )

    # 5. Eliminar clases regulares + scheduled desde change_from
    result = await db.execute(
        select(Class).where(
            and_(
                Class.schedule_id == schedule_id,
                Class.date >= change_from,
                Class.type == ClassType.REGULAR,
                Class.status == ClassStatus.SCHEDULED
            )
        )
    )
    classes_to_delete = result.scalars().all()
    classes_deleted = len(classes_to_delete)

    for cls in classes_to_delete:
        await db.delete(cls)

    # 6. Marcar schedule antiguo como histórico
    old_schedule.valid_until = change_from
    old_schedule.active = False

    # 7. Crear nuevo schedule (copia datos del antiguo excepto vigencia y estado)
    new_schedule = Schedule(
        enrollment_id=old_schedule.enrollment_id,
        teacher_id=old_schedule.teacher_id,
        day=new_day,
        time=new_time,
        duration=old_schedule.duration,
        valid_from=change_from,
        valid_until=None,  # Indefinido
        active=True
    )
    db.add(new_schedule)
    await db.flush()  # Para obtener el ID del nuevo schedule

    if group_room or room_id:
        new_schedule.room_id = group_room or room_id
        await db.flush()
        if room_id and not group_room:
            await _ensure_room(db, new_schedule, change_from)
    else:
        await _carry_rooms(db, old_schedule, new_schedule, change_from)

    # 8. Generar clases desde change_from
    # Requerimiento: siempre generar hasta hoy + 2 meses, independientemente de change_from
    from datetime import date as date_type, timedelta
    
    today = date_type.today()
    # Calcular primer día de hoy + 2 meses
    target_month = today.month + 2
    target_year = today.year
    if target_month > 12:
        target_month -= 12
        target_year += 1
    target_end = date_type(target_year, target_month, 1)
    
    if change_from < today:
        # Calcular cuántos meses se necesitan desde change_from para llegar a target_end
        years_diff = target_end.year - change_from.year
        months_diff = target_end.month - change_from.month
        days_diff = target_end.day - change_from.day
        months_needed = years_diff * 12 + months_diff + (1 if days_diff > 0 else 0)
        months_ahead = max(months_needed, 2)
    else:
        # change_from es futuro o hoy: 2 meses es suficiente
        months_ahead = 2
    
    stats = await generate_classes_for_enrollment(
        db,
        enrollment_id=enrollment_id,
        months_ahead=months_ahead,
        from_date=change_from
    )
    classes_generated = stats.get("created", 0)

    # 9. Commit
    await db.commit()

    return {
        "old_schedule_id": schedule_id,
        "new_schedule_id": new_schedule.id,
        "classes_deleted": classes_deleted,
        "classes_generated": classes_generated,
    }
