"""
Sync endpoints - Sincronización Offline-First

Endpoints optimizados para apps móviles con Capacitor:
- /sync/initial: Carga inicial pesada (todos los datos del año + horizonte)
- /sync/delta: Sincronización incremental (solo cambios)

Estrategia:
1. Al login → /sync/initial (una sola vez, guardar en localStorage)
2. Cada 5 min → /sync/delta (solo si hay cambios, muy rápido)
3. Offline → usar datos de localStorage (UX instantáneo)
"""

from datetime import datetime, timezone, date, timedelta
from typing import Optional, List, Literal, Any
from pydantic import BaseModel, Field
from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, and_, or_

from app.core.database import get_db
from app.core.security import get_current_teacher
from app.core.config import settings
from app.services.academic_calendar import load_calendar
from app.services import recovery
from app.services import institution
from app.schemas.instrument import InstrumentResponse
from app.models import (
    Teacher,
    Student,
    Enrollment,
    Schedule,
    Class,
    Attendance,
    Instrument,
    EnrollmentNote,
    CreditTransaction,
)
from app.schemas.sync import (
    InitialSyncRequest,
    InitialSyncResponse,
    DeltaSyncResponse,
    SyncMetadata,
    VerifyOperationRequest,
    VerifyOperationsRequest,
    VerifyOperationsResponse,
)

router = APIRouter()


async def _sync_calendar(db: AsyncSession, organization_id: int | None) -> dict | None:
    calendar = await load_calendar(db, organization_id)
    if not calendar.years:
        return None
    return {
        "years": [{"start_date": s, "end_date": e} for s, e in calendar.years],
        "holidays": [{"date": d, "name": n} for d, n in sorted(calendar.holidays.items())],
        "breaks": [
            {"name": b.name, "start_date": b.start_date, "end_date": b.end_date,
             "break_class_mode": b.break_class_mode.value}
            for b in calendar.breaks
        ],
    }


@router.post("/initial", response_model=InitialSyncResponse)
async def sync_initial(
    request: InitialSyncRequest,
    current_teacher: Teacher = Depends(get_current_teacher),
    db: AsyncSession = Depends(get_db),
):
    """
    Sincronización inicial - Carga TODOS los datos del año especificado + horizonte.

    Esta es una carga pesada que se ejecuta UNA SOLA VEZ al login:
    - Todos los alumnos del profesor
    - Todas las inscripciones activas
    - Todos los horarios
    - Todas las clases del año + 3 meses del siguiente (horizonte de planificación)
    - Todos los instrumentos disponibles

    El frontend guarda todo en localStorage y lo usa offline.

    Args:
        request: Año a sincronizar (ej: 2025)
        current_teacher: Profesor autenticado (automático)
        db: Sesión de base de datos

    Returns:
        Objeto con TODOS los datos del año + metadata de sync
    """
    # Timestamp de sincronización
    sync_time = datetime.now(timezone.utc) - timedelta(seconds=30)  # margen: ver sync_delta

    # ========================================
    # RANGO DE FECHAS EXTENDIDO
    # ========================================
    # Desde: 1 de enero del año solicitado
    # Hasta: 31 de marzo del año siguiente (para cubrir horizonte de clases)
    # Esto asegura que las clases generadas 2-3 meses adelante se sincronicen
    year_start = date(request.year, 1, 1)
    year_end = date(request.year + 1, 3, 31)  # ⬅️ EXTENDIDO: hasta marzo del siguiente año

    # ========================================
    # 1. CARGAR ALUMNOS DEL PROFESOR (todos, activos e inactivos)
    # ========================================
    # Se envían todos para evitar problemas de referencia en histórico
    students_query = select(Student).where(
        Student.teacher_id == current_teacher.id
    )
    students_result = await db.execute(students_query)
    students = students_result.scalars().all()

    # ========================================
    # 2. CARGAR INSCRIPCIONES
    # ========================================
    enrollments_query = select(Enrollment).where(
        Enrollment.teacher_id == current_teacher.id
    )
    enrollments_result = await db.execute(enrollments_query)
    enrollments = enrollments_result.scalars().all()

    # ========================================
    # 3. CARGAR HORARIOS (todos, activos e inactivos)
    # ========================================
    # Se envían todos para evitar que el frontend borre clases asociadas
    # a horarios inactivos pero que tienen historial o clases futuras manuales.
    schedules_query = select(Schedule).where(
        Schedule.teacher_id == current_teacher.id
    )
    schedules_result = await db.execute(schedules_query)
    schedules = schedules_result.scalars().all()

    # ========================================
    # 4. CARGAR CLASES (año + horizonte)
    # ========================================
    classes_query = select(Class).where(
        and_(
            Class.teacher_id == current_teacher.id,
            Class.date >= year_start,
            Class.date <= year_end,
        )
    )
    classes_result = await db.execute(classes_query)
    classes = classes_result.scalars().all()

    # ========================================
    # 5. CARGAR ASISTENCIAS (año + horizonte)
    # ========================================
    attendances_query = (
        select(Attendance)
        .join(Class, Attendance.class_id == Class.id)
        .where(
            and_(
                Class.teacher_id == current_teacher.id,
                Class.date >= year_start,
                Class.date <= year_end,
            )
        )
    )
    attendances_result = await db.execute(attendances_query)
    attendances = attendances_result.scalars().all()

    # ========================================
    # 6. CARGAR INSTRUMENTOS
    # ========================================
    profile, instruments = await institution.sync_payload(db, current_teacher.organization_id)
    profile = {**profile, "recovery_approval": await recovery.needs_approval(db, current_teacher)}

    # ========================================
    # 7. CARGAR NOTAS DEL PROFESOR
    # ========================================
    # Solo notas propias del teacher (teacher_id).
    # Las notas de profesores anteriores se cargan
    # on-demand cuando el profesor abre el historial del alumno.
    notes_query = select(EnrollmentNote).where(
        EnrollmentNote.teacher_id == current_teacher.id
    )
    notes_result = await db.execute(notes_query)
    notes = notes_result.scalars().all()

    # ========================================
    # 8. CARGAR CREDIT_TRANSACTIONS DEL PROFESOR
    # ========================================
    # Todas las transacciones de créditos de los enrollments del profesor
    # NO implementamos Delta Purging para créditos porque el ledger
    # CreditTransaction no hace hard delete en operación normal.
    # Las transacciones solo se crean o actualizan (ej. liberar consumed_credit_tx_id).
    credit_tx_query = select(CreditTransaction).where(
        CreditTransaction.enrollment_id.in_(
            select(Enrollment.id).where(Enrollment.teacher_id == current_teacher.id)
        )
    )
    credit_tx_result = await db.execute(credit_tx_query)
    credit_transactions = credit_tx_result.scalars().all()

    # ========================================
    # 9. METADATA
    # ========================================
    total_records = (
        len(students)
        + len(enrollments)
        + len(schedules)
        + len(classes)
        + len(attendances)
        + len(instruments)
        + len(notes)
        + len(credit_transactions)
    )

    metadata = SyncMetadata(
        sync_timestamp=sync_time,
        total_records=total_records,
    )

    # ========================================
    # 10. RESPUESTA
    # ========================================
    return InitialSyncResponse(
        students=list(students),  # type: ignore
        enrollments=list(enrollments),  # type: ignore
        schedules=list(schedules),  # type: ignore
        classes=list(classes),  # type: ignore
        attendances=list(attendances),  # type: ignore
        instruments=list(instruments),  # type: ignore
        notes=list(notes),  # type: ignore
        credit_transactions=list(credit_transactions),  # type: ignore
        calendar=await _sync_calendar(db, current_teacher.organization_id),
        institution=profile,
        data_version=settings.CURRENT_DATA_VERSION,
        metadata=metadata,
    )


@router.get("/delta", response_model=DeltaSyncResponse)
async def sync_delta(
    last_sync: str = Query(..., description="ISO datetime del último sync"),
    client_data_version: int = Query(None, description="Versión de datos del cliente"),
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(get_current_teacher)
):
    """
    Delta sync mejorado que incluye:
    - Registros nuevos/actualizados
    - Schedules desactivados recientemente
    - Enrollments suspendidos/reactivados
    - Credit transactions actualizadas
    - Data version check (forzar full sync si versión desactualizada)
    """
    from datetime import datetime

    # La próxima sincronización parte de ANTES de leer, con margen: lo que se guarde mientras
    # se arma esta respuesta vuelve a llegar, en vez de perderse. La app pisa por id.
    started = datetime.now() - timedelta(seconds=30)

    # ========================================
    # CHECK DATA VERSION
    # ========================================
    # Si el cliente no envía versión o está desactualizado, forzar full sync
    if client_data_version is None or client_data_version < settings.CURRENT_DATA_VERSION:
        return {
            "needs_full_sync": True,
            "schedules": {"active": [], "deactivated": []},
            "enrollments": [],
            "classes": [],
            "students": [],
            "attendances": [],
            "notes": [],
            "credit_transactions": [],
            "valid_class_ids": [],
            "valid_attendance_ids": [],
            "valid_note_ids": [],
            "sync_timestamp": datetime.now().isoformat()
        }
    
    # Parsear fecha, manejando posible espacio en lugar de + para timezone
    try:
        last_sync_date = datetime.fromisoformat(last_sync.replace('Z', '+00:00'))
    except ValueError:
        # Fallback si el formato no es exacto
        last_sync_date = datetime.now()

    # 1. Schedules activos actualizados
    active_schedules_result = await db.execute(
        select(Schedule).where(
            and_(
                Schedule.teacher_id == current_teacher.id,
                Schedule.updated_at > last_sync_date,
                Schedule.active == True
            )
        )
    )
    active_schedules = active_schedules_result.scalars().all()
    
    # 2. ✅ NUEVO: Schedules desactivados recientemente
    deactivated_schedules_result = await db.execute(
        select(Schedule).where(
            and_(
                Schedule.teacher_id == current_teacher.id,
                Schedule.active == False,
                or_(
                    Schedule.updated_at > last_sync_date,
                    Schedule.valid_until >= (last_sync_date.date() if last_sync_date else date.today())
                )
            )
        )
    )
    deactivated_schedules = deactivated_schedules_result.scalars().all()
    
    # 3. Enrollments actualizados (incluye suspendidos/reactivados)
    enrollments_result = await db.execute(
        select(Enrollment).where(
            and_(
                Enrollment.teacher_id == current_teacher.id,
                Enrollment.updated_at > last_sync_date
            )
        )
    )
    enrollments = enrollments_result.scalars().all()
    
    # 4. Clases actualizadas
    classes_result = await db.execute(
        select(Class).where(
            and_(
                Class.teacher_id == current_teacher.id,
                Class.updated_at > last_sync_date
            )
        )
    )
    classes = classes_result.scalars().all()
    
    # 5. Estudiantes actualizados
    students_result = await db.execute(
        select(Student).where(
            and_(
                Student.teacher_id == current_teacher.id,
                Student.updated_at > last_sync_date
            )
        )
    )
    students = students_result.scalars().all()

    # 6. Asistencias actualizadas (join con clases del profesor)
    attendances_result = await db.execute(
        select(Attendance)
        .join(Class, Attendance.class_id == Class.id)
        .where(
            and_(
                Class.teacher_id == current_teacher.id,
                Attendance.updated_at > last_sync_date
            )
        )
    )
    attendances = attendances_result.scalars().all()

    # 7. Notas del profesor actualizadas desde el último sync
    notes_result = await db.execute(
        select(EnrollmentNote).where(
            and_(
                EnrollmentNote.teacher_id == current_teacher.id,
                EnrollmentNote.updated_at > last_sync_date,
            )
        )
    )
    notes = notes_result.scalars().all()

    # 8. Credit transactions actualizadas desde el último sync
    # NO implementamos Delta Purging para créditos porque el ledger
    # CreditTransaction no hace hard delete en operación normal.
    credit_tx_result = await db.execute(
        select(CreditTransaction).where(
            and_(
                CreditTransaction.enrollment_id.in_(
                    select(Enrollment.id).where(Enrollment.teacher_id == current_teacher.id)
                ),
                CreditTransaction.updated_at > last_sync_date
            )
        )
    )
    credit_transactions = credit_tx_result.scalars().all()

    # 9. IDs de TODAS las notas vigentes del profesor (para purgar eliminadas en mobile)
    valid_notes_result = await db.execute(
        select(EnrollmentNote.id).where(
            EnrollmentNote.teacher_id == current_teacher.id
        )
    )
    valid_note_ids = [row[0] for row in valid_notes_result.all()]

    # 9. IDs de todas las clases vigentes del profesor (para que el móvil
    #    pueda detectar y purgar clases que fueron eliminadas en el backend).
    #    Solo seleccionamos la columna id → query muy liviana.
    today = datetime.now(timezone.utc).date()
    range_start = date(today.year, 1, 1)
    range_end   = date(today.year + 1, 3, 31)

    valid_ids_result = await db.execute(
        select(Class.id).where(
            and_(
                Class.teacher_id == current_teacher.id,
                Class.date >= range_start,
                Class.date <= range_end,
            )
        )
    )
    valid_class_ids = [row[0] for row in valid_ids_result.all()]

    valid_att_result = await db.execute(
        select(Attendance.id).join(Class, Attendance.class_id == Class.id).where(
            and_(
                Class.teacher_id == current_teacher.id,
                Class.date >= range_start,
                Class.date <= range_end,
            )
        )
    )
    valid_attendance_ids = [row[0] for row in valid_att_result.all()]

    profile, instruments = await institution.sync_payload(db, current_teacher.organization_id)
    profile = {**profile, "recovery_approval": await recovery.needs_approval(db, current_teacher)}
    return {
        "needs_full_sync": False,
        "schedules": {
            "active": active_schedules,
            "deactivated": deactivated_schedules
        },
        "enrollments": list(enrollments),
        "classes": list(classes),
        "students": list(students),
        "attendances": list(attendances),
        "notes": list(notes),
        "credit_transactions": list(credit_transactions),
        "valid_class_ids": list(valid_class_ids),
        "valid_attendance_ids": list(valid_attendance_ids),
        "valid_note_ids": list(valid_note_ids),
        "calendar": await _sync_calendar(db, current_teacher.organization_id),
        "institution": profile,
        "instruments": [InstrumentResponse.model_validate(s) for s in instruments],
        "sync_timestamp": started.isoformat()
    }


@router.post("/verify-operations", response_model=VerifyOperationsResponse)
async def verify_operations(
    request: VerifyOperationsRequest,
    current_teacher: Teacher = Depends(get_current_teacher),
    db: AsyncSession = Depends(get_db),
):
    """
    Verifica si las operaciones UPDATE/DELETE fueron aplicadas en el backend.
    """
    operations = request.operations
    results = []

    # Agrupar IDs por entidad para hacer queries en bloque
    ids_by_entity: dict[str, set[int]] = {
        "student": set(),
        "enrollment": set(),
        "schedule": set(),
        "class": set(),
        "attendance": set(),
    }

    for op in operations:
        ids_by_entity[op.entity_type].add(op.entity_id)

    entities: dict[str, dict[int, Any]] = {
        "student": {},
        "enrollment": {},
        "schedule": {},
        "class": {},
        "attendance": {},
    }

    if ids_by_entity["student"]:
        students_result = await db.execute(
            select(Student).where(
                and_(
                    Student.teacher_id == current_teacher.id,
                    Student.id.in_(ids_by_entity["student"]),
                )
            )
        )
        entities["student"] = {s.id: s for s in students_result.scalars().all()}

    if ids_by_entity["enrollment"]:
        enrollments_result = await db.execute(
            select(Enrollment).where(
                and_(
                    Enrollment.teacher_id == current_teacher.id,
                    Enrollment.id.in_(ids_by_entity["enrollment"]),
                )
            )
        )
        entities["enrollment"] = {e.id: e for e in enrollments_result.scalars().all()}

    if ids_by_entity["schedule"]:
        schedules_result = await db.execute(
            select(Schedule).where(
                and_(
                    Schedule.teacher_id == current_teacher.id,
                    Schedule.id.in_(ids_by_entity["schedule"]),
                )
            )
        )
        entities["schedule"] = {s.id: s for s in schedules_result.scalars().all()}

    if ids_by_entity["class"]:
        classes_result = await db.execute(
            select(Class).where(
                and_(
                    Class.teacher_id == current_teacher.id,
                    Class.id.in_(ids_by_entity["class"]),
                )
            )
        )
        entities["class"] = {c.id: c for c in classes_result.scalars().all()}

    if ids_by_entity["attendance"]:
        attendances_result = await db.execute(
            select(Attendance)
            .join(Class, Attendance.class_id == Class.id)
            .where(
                and_(
                    Class.teacher_id == current_teacher.id,
                    Attendance.id.in_(ids_by_entity["attendance"]),
                )
            )
        )
        entities["attendance"] = {a.id: a for a in attendances_result.scalars().all()}

    for op in operations:
        entity = entities[op.entity_type].get(op.entity_id)
        verdict = "not_found"
        server_updated_at = None

        if entity is not None:
            server_updated_at = entity.updated_at
            if op.type in {
                "DELETE_STUDENT",
                "DELETE_ENROLLMENT",
                "DELETE_SCHEDULE",
                "DELETE_CLASS",
                "DELETE_ATTENDANCE",
            }:
                verdict = "not_applied"
            elif op.type == "CANCEL_CLASS":
                verdict = "applied" if getattr(entity, "status", None) == "cancelled" else "not_applied"
            else:
                verdict = "applied" if entity.updated_at >= op.sent_at else "not_applied"

        else:
            if op.type in {
                "DELETE_STUDENT",
                "DELETE_ENROLLMENT",
                "DELETE_SCHEDULE",
                "DELETE_CLASS",
                "DELETE_ATTENDANCE",
                "CANCEL_CLASS",
            }:
                verdict = "applied"
            else:
                verdict = "not_found"

        results.append(
            {
                "operation_id": op.operation_id,
                "entity_type": op.entity_type,
                "entity_id": op.entity_id,
                "verdict": verdict,
                "server_updated_at": server_updated_at,
            }
        )

    return {"results": results}
