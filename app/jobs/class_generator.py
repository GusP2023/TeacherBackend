"""
Generador Automático de Clases

Este módulo contiene la lógica principal para generar clases automáticamente
desde los horarios (Schedules) de los alumnos.

REGLAS DE NEGOCIO:
1. Generar clases desde HOY (o valid_from si es futuro) hasta fin del mes actual + 2 meses completos
   - Ejemplo: Hoy 19 dic → hasta 28 feb (dic + ene + feb)
   - Ejemplo: valid_from 10 ene → hasta 31 mar (ene + feb + mar)
2. Job mensual ejecuta día 1 de cada mes a las 2 AM
3. Saltar clases duplicadas (misma fecha/hora/enrollment)
4. NO generar en feriados
5. Solo generar para enrollments con status='active'
6. Respetar valid_from / valid_until de los Schedules
7. Al cambiar horario: ELIMINAR clases futuras del horario viejo
8. Formato heredado desde Enrollment.format

FUNCIONES PRINCIPALES:
- generate_classes_for_enrollment(): Generar clases para un enrollment
- generate_monthly_classes(): Job mensual automático
- delete_future_classes_for_schedule(): Eliminar clases al cambiar horario
"""

import logging
from datetime import date, timedelta
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, and_, or_, update, delete, insert, func
from sqlalchemy.exc import MultipleResultsFound

from app.models.schedule import Schedule, DayOfWeek
from app.models.class_model import Class, ClassStatus, ClassType
from app.models.enrollment import Enrollment, EnrollmentStatus
from app.models.academic import AcademicBreak, BreakClassMode
from app.models.attendance import Attendance, AttendanceStatus
from app.models.teacher import Teacher
from app.services import room_periods
from app.services import license_service, subscriptions
from app.services.academic_calendar import load_calendar
from sqlalchemy import exists

logger = logging.getLogger(__name__)


# ============================================
# MAPEO DE DÍAS DE LA SEMANA
# ============================================

DAY_MAP = {
    DayOfWeek.MONDAY: 0,
    DayOfWeek.TUESDAY: 1,
    DayOfWeek.WEDNESDAY: 2,
    DayOfWeek.THURSDAY: 3,
    DayOfWeek.FRIDAY: 4,
    DayOfWeek.SATURDAY: 5,
    DayOfWeek.SUNDAY: 6,
}


# ============================================
# UTILIDADES DE FECHA
# ============================================

def get_last_day_of_month(year: int, month: int) -> date:
    """Obtiene el último día de un mes dado."""
    if month == 12:
        return date(year + 1, 1, 1) - timedelta(days=1)
    return date(year, month + 1, 1) - timedelta(days=1)


def add_months(d: date, months: int) -> date:
    """Añade N meses a una fecha, retornando la fecha exacta + N meses (mismo día si posible, último del mes si no)."""
    new_month = d.month + months
    new_year = d.year + (new_month - 1) // 12
    new_month = ((new_month - 1) % 12) + 1
    try:
        return date(new_year, new_month, d.day)
    except ValueError:
        # Día no existe en el mes nuevo, usar último día del mes
        if new_month == 2:
            return date(new_year, 2, 28 if not (new_year % 4 == 0 and (new_year % 100 != 0 or new_year % 400 == 0)) else 29)
        elif new_month in [4, 6, 9, 11]:
            return date(new_year, new_month, 30)
        else:
            return date(new_year, new_month, 31)


def months_to_cover(from_date: date) -> int:
    """months_ahead para que un inicio pasado llegue igual a dos meses después del actual, sin huecos."""
    today = date.today()
    return 2 + max(0, (today.year - from_date.year) * 12 + today.month - from_date.month)


# ============================================
# GENERACIÓN PARA UN ENROLLMENT (ONBOARDING)
# ============================================

async def generate_classes_for_enrollment(
    db: AsyncSession,
    enrollment_id: int,
    months_ahead: int = 2,
    from_date: date | None = None
) -> dict:
    """
    Genera clases para una inscripción específica.

    Genera clases desde `from_date` (o hoy si no se especifica) hasta el final
    del mes actual + `months_ahead` meses completos.

    Ejemplos (con months_ahead=2):
    - from_date = 19 dic 2025 → genera hasta 28 feb 2026 (dic + ene + feb)
    - from_date = 10 ene 2026 → genera hasta 31 mar 2026 (ene + feb + mar)

    Args:
        db: Sesión de base de datos
        enrollment_id: ID de la inscripción
        months_ahead: Cuántos meses completos adicionales generar (default: 2)
        from_date: Fecha desde la cual generar (default: hoy)

    Returns:
        dict: Estadísticas de generación
            {
                "created": 16,
                "skipped": 2,
                "errors": [],
                "date_range": {"start": "2025-12-19", "end": "2026-02-28"}
            }
    """
    # Fecha de inicio por defecto: hoy
    if from_date is None:
        from_date = date.today()

    # Obtener enrollment y validar
    enrollment = await db.get(Enrollment, enrollment_id)

    if not enrollment:
        logger.warning(f"generate_classes_for_enrollment: enrollment {enrollment_id} no existe")
        return {"error": "Enrollment no existe", "created": 0, "skipped": 0, "errors": []}

    if enrollment.status != EnrollmentStatus.ACTIVE:
        logger.warning(f"generate_classes_for_enrollment: enrollment {enrollment_id} inactivo (status={enrollment.status})")
        return {
            "error": f"Enrollment no está activo (status: {enrollment.status})",
            "created": 0,
            "skipped": 0,
            "errors": []
        }

    # Obtener schedules activos de esta inscripción
    result = await db.execute(
        select(Schedule).where(
            and_(
                Schedule.enrollment_id == enrollment_id,
                Schedule.active == True
            )
        )
    )
    schedules = result.scalars().all()

    if not schedules:
        return {
            "error": "No hay horarios definidos para este enrollment",
            "created": 0,
            "skipped": 0,
            "errors": []
        }

    stats = {"created": 0, "skipped": 0, "errors": [], "schedules_processed": 0}

    # Para cada Schedule, generar clases
    for schedule in schedules:
        result = await _generate_classes_for_schedule(
            db, schedule, enrollment, months_ahead, from_date
        )
        stats["created"] += result["created"]
        stats["skipped"] += result["skipped"]
        stats["errors"].extend(result["errors"])
        stats["schedules_processed"] += 1
        
        if "date_range" not in stats and "date_range" in result:
            stats["date_range"] = result["date_range"]

    await db.commit()
    return stats


# ============================================
# GENERACIÓN PARA UN SCHEDULE ESPECÍFICO
# ============================================

async def _generate_classes_for_schedule(
    db: AsyncSession,
    schedule: Schedule,
    enrollment: Enrollment,
    months_ahead: int,
    from_date: date
) -> dict:
    """
    Genera clases para un horario específico (función interna).

    Args:
        db: Sesión de base de datos
        schedule: Horario desde el cual generar
        enrollment: Inscripción asociada
        months_ahead: Cuántos meses completos adicionales generar
        from_date: Fecha base desde la cual calcular

    Returns:
        dict: Estadísticas {created, skipped, errors, date_range}
    """
    stats = {"created": 0, "skipped": 0, "errors": []}

    # BUG FIX: Respetar valid_from del schedule.
    # Si el alumno se inscribió DESPUÉS de from_date, no generar clases
    # anteriores a su inscripción.
    start_date = max(from_date, schedule.valid_from)

    # Fecha final: último día del mes resultante (mes actual + months_ahead meses completos)
    # Ejemplo: start_date = 19 dic, months_ahead = 2 → end_date = 28 feb
    target_date = add_months(start_date, months_ahead)
    end_date = get_last_day_of_month(target_date.year, target_date.month)

    # Si hay valid_until en el schedule, usar el menor
    if schedule.valid_until:
        end_date = min(end_date, schedule.valid_until)

    stats["date_range"] = {"start": str(start_date), "end": str(end_date)}

    if end_date < start_date:
        msg = f"Rango inválido para schedule {schedule.id}: end_date {end_date} < start_date {start_date}"
        stats["errors"].append(msg)
        logger.warning(msg)
        return stats

    # Obtener día de la semana objetivo (0=Lunes, 6=Domingo)
    target_weekday = DAY_MAP[schedule.day]

    # Encontrar el primer día que coincida con el día de la semana del Schedule
    current_date = start_date
    days_searched = 0
    while current_date.weekday() != target_weekday:
        current_date += timedelta(days=1)
        days_searched += 1
        
        # Protección: si no encontramos el día en 7 días, hay un error
        if days_searched > 7:
            stats["errors"].append(
                f"No se pudo encontrar {schedule.day} desde {start_date}"
            )
            return stats

    # Feriados y recesos de la organización del profesor (o los nacionales si no tiene gestión)
    teacher = await db.get(Teacher, schedule.teacher_id)
    calendar = await load_calendar(db, teacher.organization_id if teacher else None)
    today = date.today()
    # Salas por período y salas no disponibles
    periods, outages = await room_periods.rules_for(db, schedule, teacher.organization_id if teacher else None)

    # Generar clases semana por semana
    classes_to_insert = []
    license_dates = []  # (fecha, receso en modo licencia)
    while current_date <= end_date:
        # Feriado (tiene prioridad sobre el receso) o receso sin clases
        academic_break = None if calendar.is_holiday(current_date) else calendar.break_for(current_date)
        if calendar.is_holiday(current_date) or (
            academic_break and academic_break.break_class_mode == BreakClassMode.NO_GENERATE
        ):
            stats["skipped"] += 1
            current_date += timedelta(weeks=1)
            continue

        # Licencia solo desde hoy y con la ventana de anticipación abierta; si no, clase normal
        # (el job diario la convierte en licencia al abrirse la ventana)
        if academic_break and current_date >= today and calendar.license_open(academic_break, today):
            license_dates.append((current_date, academic_break))
            current_date += timedelta(weeks=1)
            continue

        # Semana del receso ya cubierta por licencias (cambio de horario): no dejar otra sin marcar
        if (
            academic_break
            and academic_break.break_class_mode == BreakClassMode.LICENSE
            and await _week_covered(db, enrollment.id, current_date, academic_break)
        ):
            stats["skipped"] += 1
            current_date += timedelta(weeks=1)
            continue

        classes_to_insert.append({
            'schedule_id': schedule.id,
            'enrollment_id': enrollment.id,
            'teacher_id': schedule.teacher_id,
            'date': current_date,
            'time': schedule.time,
            'duration': schedule.duration,
            'status': ClassStatus.SCHEDULED,
            'type': ClassType.REGULAR,
            'format': enrollment.format,
            'room_id': room_periods.effective_room(schedule, current_date, periods, outages),
        })

        # Avanzar una semana
        current_date += timedelta(weeks=1)

    # Insertar clases filtrando duplicados manualmente
    # ON CONFLICT DO NOTHING no funciona con índices parciales en PostgreSQL
    if classes_to_insert:
        try:
          # Obtener fechas que ya existen para este enrollment en el rango
          # Esto evita depender del tipo de índice (parcial o total)
          dates_to_check = [c['date'] for c in classes_to_insert]
          
          existing_result = await db.execute(
            select(Class.date, Class.time, Class.type).where(
              and_(
                Class.enrollment_id == enrollment.id,
                Class.date.in_(dates_to_check),
                Class.type == ClassType.REGULAR
              )
            )
          )
          existing_keys = {
            (row.date, row.time, row.type) 
            for row in existing_result
          }
          
          # Filtrar solo clases que NO existen
          new_classes = [
            c for c in classes_to_insert
            if (c['date'], c['time'], c['type']) not in existing_keys
          ]
          
          stats["skipped"] += len(classes_to_insert) - len(new_classes)
          
          if new_classes:
            await db.execute(insert(Class).values(new_classes))
            stats["created"] = len(new_classes)
            
        except Exception as e:
          stats["errors"].append(f"Error al insertar clases: {str(e)}")

    for day, academic_break in license_dates:
        try:
            async with db.begin_nested():
                created = await _create_license_class(db, schedule, enrollment, day, academic_break)
            stats["created" if created else "skipped"] += 1
        except Exception as e:
            stats["errors"].append(f"Error al generar licencia de receso ({day}): {str(e)}")

    return stats


async def _week_covered(db: AsyncSession, enrollment_id: int, day: date, academic_break: AcademicBreak) -> bool:
    """True si esa semana del receso ya tiene tantas licencias como horarios activos."""
    monday = day - timedelta(days=day.weekday())
    week_licenses = (await db.execute(
        select(func.count()).select_from(Class)
        .join(Attendance, Attendance.class_id == Class.id)
        .where(
            Class.enrollment_id == enrollment_id,
            Class.type == ClassType.REGULAR,
            Class.date >= max(monday, academic_break.start_date),
            Class.date <= min(monday + timedelta(days=6), academic_break.end_date),
            Attendance.status == AttendanceStatus.LICENSE,
        )
    )).scalar_one()
    active_schedules = (await db.execute(
        select(func.count()).select_from(Schedule).where(
            Schedule.enrollment_id == enrollment_id, Schedule.active == True
        )
    )).scalar_one()
    return week_licenses >= active_schedules


async def _create_license_class(
    db: AsyncSession,
    schedule: Schedule,
    enrollment: Enrollment,
    day: date,
    academic_break: AcademicBreak,
) -> bool:
    """
    Crea la clase de un receso en modo licencia y le registra la licencia con su crédito.
    Devuelve False si ya existe o si la semana ya tiene tantas licencias como horarios
    (así un cambio de hora o de día no regala otro crédito).
    """
    exists = (await db.execute(
        select(Class.id).where(
            Class.enrollment_id == enrollment.id,
            Class.date == day,
            Class.time == schedule.time,
            Class.type == ClassType.REGULAR,
        ).limit(1)
    )).scalars().first()
    if exists is not None:
        return False

    if await _week_covered(db, enrollment.id, day, academic_break):
        return False

    teacher = await db.get(Teacher, schedule.teacher_id)
    class_obj = Class(
        schedule_id=schedule.id,
        enrollment_id=enrollment.id,
        teacher_id=schedule.teacher_id,
        date=day,
        time=schedule.time,
        duration=schedule.duration,
        status=ClassStatus.SCHEDULED,
        type=ClassType.REGULAR,
        format=enrollment.format,
        room_id=room_periods.effective_room(
            schedule, day, *await room_periods.rules_for(db, schedule, teacher.organization_id if teacher else None)
        ),
    )
    db.add(class_obj)
    await db.flush()
    await license_service.grant_break_license(db, class_obj, enrollment, academic_break)
    return True


# ============================================
# JOB MENSUAL AUTOMÁTICO
# ============================================

async def generate_monthly_classes(db: AsyncSession, from_date: date | None = None) -> dict:
    """
    Job mensual: Genera clases para todos los enrollments activos.

    Args:
        db: Sesión de base de datos
        from_date: Fecha desde la cual generar (default: hoy).
                   Pasar date.today().replace(day=1) para backfill desde inicio de mes.

    Returns:
        dict: Estadísticas de generación
    """
    if from_date is None:
        from_date = date.today()

    query = select(Enrollment).where(Enrollment.status == EnrollmentStatus.ACTIVE)
    # Escuelas con la suscripción vencida o suspendida: sin generación automática
    blocked = await subscriptions.read_only_org_ids(db)
    if blocked:
        query = query.join(Teacher, Teacher.id == Enrollment.teacher_id).where(
            or_(Teacher.organization_id.is_(None), Teacher.organization_id.not_in(blocked))
        )
    result = await db.execute(query)
    enrollments = result.scalars().all()

    logger.info(f"generate_monthly_classes: procesando {len(enrollments)} enrollments desde {from_date}")

    total_stats = {
        "created": 0,
        "skipped": 0,
        "enrollments_processed": 0,
        "errors": []
    }

    for enrollment in enrollments:
        result = await generate_classes_for_enrollment(
            db,
            enrollment.id,
            months_ahead=2,
            from_date=from_date
        )

        if "error" not in result:
            total_stats["created"] += result["created"]
            total_stats["skipped"] += result["skipped"]
            total_stats["errors"].extend(result.get("errors", []))
            total_stats["enrollments_processed"] += 1
            logger.info(f"generate_monthly_classes: enrollment {enrollment.id} -> created {result['created']} skipped {result['skipped']}")
        else:
            total_stats["errors"].append(
                f"Enrollment {enrollment.id}: {result['error']}"
            )
            logger.warning(f"generate_monthly_classes: enrollment {enrollment.id} error {result['error']}")

    await db.commit()
    return total_stats


# ============================================
# REGENERAR CLASES MANUALMENTE (FRONTEND)
# ============================================

async def regenerate_classes_manual(
    db: AsyncSession,
    from_date: date,
    teacher_id: int
) -> dict:
    """
    Regenera clases manualmente desde una fecha específica hacia 3 meses exactos.
    
    VALIDACIONES DE SEGURIDAD (RESET TOTAL):
    1. Elimina TODAS las clases futuras scheduled >= from_date (pierde asistencias futuras)
    2. No toca recuperaciones (solo 'regular' y 'extra')
    3. Solo genera para enrollments ACTIVOS (no suspendidos/retirados)
    4. Respeta vigencia de schedules (valid_from/valid_until)
    5. Transacción TODO-o-NADA (rollback si hay error)
    6. Requiere conexión a backend (backend debe estar activo)
    
    RANGO DE FECHAS:
    - Permite seleccionar hasta 1 mes atrás desde hoy
    - Genera exactamente hasta el final del tercer mes (incluyendo el mes de inicio)
    - Ejemplo: Si seleccionas 1-mar, genera hasta el 31-may
    
    FLUJO:
    - Usuario selecciona fecha inicio (puede ser 1 mes atrás o más adelante)
    - Se eliminan TODAS las clases scheduled >= from_date (reset total)
    - Se generan clases nuevas según schedules activos desde from_date
    
    Args:
        db: Sesión de base de datos (requiere backend activo)
        from_date: Fecha inicial para regeneración (YYYY-MM-DD)
        teacher_id: ID del profesor (para filtrar sus enrollments)
    
    Returns:
        dict: Estadísticas con validaciones y resultados
        {
            "success": bool,
            "message": str,
            "stats": {
                "enrollments_processed": int,
                "classes_deleted": int,
                "classes_created": int,
                "skipped": int,
                "errors": [str]
            },
            "validation_warnings": [str]
        }
    """
    stats = {
        "enrollments_processed": 0,
        "classes_deleted": 0,
        "classes_created": 0,
        "skipped": 0,
        "errors": []
    }
    warnings = []
    
    try:
        # ====== VALIDACIÓN 1: Verificar fecha ======
        today = date.today()
        min_date = today - timedelta(days=30)  # Permite hasta 1 mes atrás
        
        if from_date < min_date:
            return {
                "success": False,
                "message": f"La fecha no puede ser anterior a {min_date}",
                "stats": stats,
                "validation_warnings": []
            }
        
        # ====== CALCULAR RANGO: exactamente 3 meses ======
        end_date = add_months(from_date, 3)
        
        # ====== OBTENER ENROLLMENTS DEL PROFESOR (SOLO ACTIVOS) ======
        result = await db.execute(
            select(Enrollment).where(
                and_(
                    Enrollment.teacher_id == teacher_id,
                    Enrollment.status == EnrollmentStatus.ACTIVE
                )
            )
        )
        enrollments = result.scalars().all()
        
        if not enrollments:
            return {
                "success": False,
                "message": "No hay inscripciones activas para este profesor",
                "stats": stats,
                "validation_warnings": []
            }
        
        # ====== PROCESAR CADA ENROLLMENT ======
        for enrollment in enrollments:
            # ====== FASE 1: ELIMINAR CLASES FUTURAS SIN ASISTENCIA (RESET SEGURO) ======
            # BUG FIX: Solo eliminar clases que NO tienen asistencia registrada.
            # Las clases con asistencia ya marcada se preservan y luego son
            # saltadas como duplicados en la regeneración.
            classes_with_attendance_subq = (
                select(Attendance.class_id).where(
                    Attendance.class_id == Class.id
                ).correlate(Class).exists()
            )

            result = await db.execute(
                delete(Class).where(
                    and_(
                        Class.enrollment_id == enrollment.id,
                        Class.date >= from_date,
                        Class.date <= end_date,
                        Class.status == ClassStatus.SCHEDULED,
                        Class.type != ClassType.RECOVERY,  # NO tocar recuperaciones
                        ~classes_with_attendance_subq       # NO tocar clases con asistencia
                    )
                )
            )
            stats["classes_deleted"] += result.rowcount
            
            # ====== FASE 2: GENERAR NUEVAS CLASES ======
            result = await generate_classes_for_enrollment(
                db,
                enrollment.id,
                months_ahead=2,  # Mes actual + 2 siguientes hasta fin de mes (3 meses totales)
                from_date=from_date
            )
            
            if "error" not in result:
                stats["classes_created"] += result["created"]
                stats["skipped"] += result["skipped"]
                stats["errors"].extend(result.get("errors", []))
                stats["enrollments_processed"] += 1
            else:
                warnings.append(
                    f"Enrollment {enrollment.id}: {result['error']}"
                )
        
        await db.commit()
        
        return {
            "success": True,
            "message": f"Regeneración completada: {stats['classes_created']} clases creadas, {stats['classes_deleted']} eliminadas",
            "stats": stats,
            "validation_warnings": warnings
        }
        
    except MultipleResultsFound as mr:
        await db.rollback()
        # error específico para filas múltiples
        stats["errors"].append(f"MultipleResultsFound: {mr}")
        return {
            "success": False,
            "message": f"Error en regeneración (filas múltiples): {mr}",
            "stats": stats,
            "validation_warnings": warnings
        }
    except Exception as e:
        await db.rollback()
        import traceback
        tb = traceback.format_exc()
        stats["errors"].append(f"Error crítico: {str(e)}")
        return {
            "success": False,
            "message": f"Error en regeneración: {str(e)}\n{tb}",
            "stats": stats,
            "validation_warnings": warnings
        }

# ============================================
# ELIMINAR CLASES FUTURAS (CAMBIO DE HORARIO)
# ============================================

async def delete_future_classes_for_schedule(
    db: AsyncSession,
    schedule_id: int,
    from_date: date
) -> int:
    """
    ELIMINA (físicamente) todas las clases futuras de un horario desde una fecha.

    Usado al cambiar de horario. Las clases se eliminan de la BD, NO se cancelan.

    IMPORTANTE: Solo elimina clases con status='scheduled' (no las completadas).

    Args:
        db: Sesión de base de datos
        schedule_id: ID del horario que cambió
        from_date: Fecha desde la cual eliminar (inclusiva)

    Returns:
        int: Cantidad de clases eliminadas
    """
    result = await db.execute(
        delete(Class).where(
            and_(
                Class.schedule_id == schedule_id,
                Class.date >= from_date,
                Class.status == ClassStatus.SCHEDULED
            )
        )
    )
    await db.commit()
    return result.rowcount


# ============================================
# CANCELAR CLASES FUTURAS (SUSPENSIÓN/RETIRO)
# ============================================

async def cancel_future_classes_for_enrollment(
    db: AsyncSession,
    enrollment_id: int,
    from_date: date
) -> int:
    """
    CANCELA clases futuras de una inscripción desde una fecha.

    Usado al suspender o retirar un alumno. Las clases se CANCELAN (status='cancelled'),
    NO se eliminan. Se mantienen en la BD para histórico.

    IMPORTANTE: Solo cancela clases con status='scheduled' (no las completadas).

    Args:
        db: Sesión de base de datos
        enrollment_id: ID de la inscripción
        from_date: Fecha desde la cual cancelar (inclusiva)

    Returns:
        int: Cantidad de clases canceladas
    """
    # Actualizar status a 'cancelled' para clases futuras scheduled
    result = await db.execute(
        update(Class).where(
            and_(
                Class.enrollment_id == enrollment_id,
                Class.date >= from_date,
                Class.status == ClassStatus.SCHEDULED
            )
        ).values(status=ClassStatus.CANCELLED)
    )
    await db.commit()
    return result.rowcount
