"""
Enrollments endpoints - CRUD + suspend/reactivate/withdraw

Endpoints completos para gestionar inscripciones incluyendo:
- CRUD básico
- Suspensión (elimina clases futuras)
- Reactivación (valida horario y genera clases)
- Retiro definitivo
"""

# pyrefly: ignore [missing-import]
from fastapi import APIRouter, Depends, HTTPException, status, Query
# pyrefly: ignore [missing-import]
from sqlalchemy.ext.asyncio import AsyncSession
from datetime import date, time
from typing import Optional
import re
# pyrefly: ignore [missing-import]
from pydantic import BaseModel

from app.core.access_scope import ensure_teacher_access, has_org_scope
from app.core.database import get_db
from app.core.security import get_current_teacher, require_permission
from app.services import enrollment_change, institution, lead_guard, recovery
from app.crud import enrollment, student, instrument
from app.models.teacher import Teacher
from app.models.enrollment import Enrollment
from app.api.v1.websocket import notify_data_change
# pyrefly: ignore [missing-import]
from sqlalchemy import select, and_, or_
# pyrefly: ignore [missing-import]
from sqlalchemy.orm import joinedload, selectinload
from app.schemas.enrollment import (
    EnrollmentCreate,
    EnrollmentUpdate,
    EnrollmentResponse,
    EnrollmentSuspendRequest,
    EnrollmentReactivateRequest,
    EnrollmentSuspendResponse,
    EnrollmentReactivateResponse,
    EnrollmentReassignRequest,
    EnrollmentReassignResponse,
)
from app.schemas.credit_transaction import CreditTransactionResponse, LicenseRecoveryStatus
from app.models.attendance import AttendanceStatus
from app.models.credit_transaction import CreditTransaction, CreditTransactionSource
from app.utils.credit_utils import calculate_credit_summary
from app.schemas.suspension import (
    SuspendEnrollmentRequest,
    ReactivateEnrollmentRequest,
)
from app.jobs.class_generator import generate_classes_for_enrollment, months_to_cover
from app.models.schedule import Schedule
from app.models.enrollment import EnrollmentStatus
# pyrefly: ignore [missing-import]
from sqlalchemy import update as sa_update

router = APIRouter()

# Helper function to enrich enrollment with computed fields
async def enrich_enrollment(db: AsyncSession, enrollment_obj: Enrollment | None) -> Enrollment | None:
    """Add teacher_name and instrument_name as computed fields to the enrollment object"""
    if enrollment_obj is None:
        return None

    result = await db.execute(
        select(Enrollment)
        .options(joinedload(Enrollment.teacher), joinedload(Enrollment.instrument))
        .where(Enrollment.id == enrollment_obj.id)
    )
    enriched = result.scalar_one_or_none()
    if enriched:
        # Usar setattr para agregar atributos dinámicamente (no están en el modelo pero están en el schema)
        setattr(enriched, 'teacher_name', enriched.teacher.name if enriched.teacher else None)
        setattr(enriched, 'instrument_name', enriched.instrument.name if enriched.instrument else None)
        return enriched
    return enrollment_obj


# ========================================
# CRUD BÁSICO
# ========================================

@router.get("/", response_model=list[EnrollmentResponse])
async def list_enrollments(
    skip: int = Query(0, ge=0, description="Registros a saltar"),
    limit: int = Query(100, ge=1, le=100, description="Máximo de registros"),
    teacher_id: int | None = Query(None, description="ID del profesor para filtrar inscripciones"),
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(get_current_teacher)
):
    """Listar todas las inscripciones del profesor o de un profesor específico en la misma organización"""
    if teacher_id is not None:
        # Otro profesor distinto al propio: requiere alcance org.access_all_teachers
        await ensure_teacher_access(
            db,
            current_teacher,
            teacher_id,
            detail="No tienes permiso para ver las inscripciones de este profesor",
        )
        target_teacher_id = teacher_id
    else:
        target_teacher_id = current_teacher.id

    enrollments = await enrollment.get_multi(
        db,
        teacher_id=target_teacher_id,
        skip=skip,
        limit=limit
    )
    # Enriquecer con teacher_name e instrument_name para la respuesta
    enriched_enrollments = []
    for e in enrollments:
        enriched = await enrich_enrollment(db, e)
        if enriched:
            enriched_enrollments.append(enriched)

    return enriched_enrollments


@router.post("/", response_model=EnrollmentResponse, status_code=status.HTTP_201_CREATED)
async def create_enrollment(
    enrollment_data: EnrollmentCreate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("students.edit_enrollment"))
):
    """Crear una inscripción nueva"""
    # Validar que el alumno existe y pertenece al profesor
    student_obj = await student.get(db, enrollment_data.student_id)
    
    if not student_obj:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Alumno {enrollment_data.student_id} no encontrado"
        )

    await ensure_teacher_access(
        db,
        current_teacher,
        student_obj.teacher_id,
        detail="No tienes permiso para inscribir este alumno",
    )

    if enrollment_data.teacher_id is not None:
        await ensure_teacher_access(
            db,
            current_teacher,
            enrollment_data.teacher_id,
            detail="No tienes permiso para crear una inscripción para el profesor seleccionado",
        )
    else:
        enrollment_data.teacher_id = student_obj.teacher_id

    # Validar que el instrumento existe y está activo
    instrument_obj = await instrument.get(db, enrollment_data.instrument_id)
    
    if not instrument_obj:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Instrumento {enrollment_data.instrument_id} no encontrado"
        )
    
    if not instrument_obj.active:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"El instrumento '{instrument_obj.name}' no está disponible"
        )

    if getattr(instrument_obj, "organization_id", None) not in (None, current_teacher.organization_id):
        raise HTTPException(status_code=400, detail="Materia no encontrada.")
    if not enrollment_data.level:
        profile = await institution.get_profile(db, current_teacher.organization_id)
        enrollment_data.level = profile["levels"][0]
    
    # NO sobrescribir teacher_id aquí: ya fue validado arriba
    # Si el admin seleccionó un profesor válido, se respeta ese teacher_id
    # Si no, ya fue asignado correctamente arriba

    new_enrollment = await enrollment.create(db, enrollment_data)
    await notify_data_change(enrollment_data.teacher_id, "enrollment", "create", new_enrollment.id)
    return new_enrollment


@router.get("/student/{student_id}", response_model=list[EnrollmentResponse])
async def get_student_enrollments(
    student_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(get_current_teacher)
):
    """Obtener las inscripciones de un alumno (todas con alcance; solo las propias sin alcance)"""
    # Sin filtrar por active — el admin puede ver inscripciones de alumnos inactivos
    from app.models.student import Student as StudentModel
    raw_result = await db.execute(select(StudentModel).where(StudentModel.id == student_id))
    student_obj = raw_result.scalar_one_or_none()

    if not student_obj:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Alumno {student_id} no encontrado"
        )
    
    await ensure_teacher_access(
        db,
        current_teacher,
        student_obj.teacher_id,
        detail="No tienes permiso para ver este alumno",
    )
    
    enrollments = await enrollment.get_by_student(db, student_id)

    # Un alumno puede tener inscripciones de otros profesores: sin alcance organizacional
    # (org.access_all_teachers) solo se devuelven las propias; con alcance, todas.
    if not has_org_scope(current_teacher):
        enrollments = [e for e in enrollments if e.teacher_id == current_teacher.id]

    # Enriquecer con teacher_name e instrument_name
    enriched_enrollments = []
    for e in enrollments:
        enriched = await enrich_enrollment(db, e)
        if enriched:
            enriched_enrollments.append(enriched)

    return enriched_enrollments


@router.get("/{enrollment_id}", response_model=EnrollmentResponse)
async def get_enrollment(
    enrollment_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(get_current_teacher)
):
    """Obtener una inscripción específica por ID"""
    enrollment_obj = await enrollment.get(db, enrollment_id)
    
    if not enrollment_obj:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Inscripción {enrollment_id} no encontrada"
        )
    
    await ensure_teacher_access(
        db,
        current_teacher,
        enrollment_obj.teacher_id,
        detail="No tienes permiso para ver esta inscripción",
    )

    enriched = await enrich_enrollment(db, enrollment_obj)
    if enriched:
        return enriched
    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"Inscripción {enrollment_id} no encontrada"
    )


@router.patch("/{enrollment_id}", response_model=EnrollmentResponse)
async def update_enrollment(
    enrollment_id: int,
    enrollment_data: EnrollmentUpdate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("students.edit_enrollment"))
):
    """Actualizar una inscripción existente"""
    enrollment_obj = await enrollment.get(db, enrollment_id)
    
    if not enrollment_obj:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Inscripción {enrollment_id} no encontrada"
        )
    
    await ensure_teacher_access(
        db,
        current_teacher,
        enrollment_obj.teacher_id,
        detail="No tienes permiso para actualizar esta inscripción",
    )
    
    # Validar nuevo instrumento si se está cambiando
    if enrollment_data.instrument_id is not None:
        instrument_obj = await instrument.get(db, enrollment_data.instrument_id)
        if not instrument_obj:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Instrumento {enrollment_data.instrument_id} no encontrado"
            )
        if not instrument_obj.active:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"El instrumento '{instrument_obj.name}' no está disponible"
            )
        if getattr(instrument_obj, "organization_id", None) not in (None, current_teacher.organization_id):
            raise HTTPException(status_code=400, detail="Materia no encontrada.")

    # Validar nuevo profesor si se está cambiando
    if enrollment_data.teacher_id is not None:
        new_teacher = await db.get(Teacher, enrollment_data.teacher_id)
        if not new_teacher:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Profesor {enrollment_data.teacher_id} no encontrado"
            )
        # Reasignar a otro profesor requiere alcance (misma organización); lo propio siempre se permite
        await ensure_teacher_access(
            db,
            current_teacher,
            enrollment_data.teacher_id,
            detail="No tienes permiso para reasignar esta inscripción al profesor seleccionado",
        )

    # Detectar si se está reactivando (cambio a ACTIVE)
    # Nota: enrollment_data.status es opcional, puede ser None
    is_reactivating = (
        enrollment_data.status == EnrollmentStatus.ACTIVE and
        enrollment_obj.status != EnrollmentStatus.ACTIVE
    )

    # Detectar cambio de enrolled_date antes de actualizar
    old_enrolled_date = enrollment_obj.enrolled_date
    new_enrolled_date = enrollment_data.enrolled_date  # None si no cambió

    try:
        updated_enrollment = await enrollment.update(db, enrollment_id, enrollment_data, current_teacher.id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    # Enriquecer con teacher_name e instrument_name para la respuesta
    if updated_enrollment is not None:
        enriched = await enrich_enrollment(db, updated_enrollment)
        if enriched:
            updated_enrollment = enriched

    # Si se reactivó manualmente vía PATCH:
    # 1. Reactivar schedules (asumimos que quiere recuperar su horario anterior)
    # 2. Generar clases
    if is_reactivating:
        print(f"🔄 [UpdateEnrollment] Reactivación manual detectada para Enrollment {enrollment_id}")
        
        # 1. Reactivar sólo los schedules que estaban vigentes al momento de la suspensión
        #    Evitar reactivar schedules históricos anteriores que sólo existen para historial.
        today = date.today()
        # pyrefly: ignore [missing-import]
        from sqlalchemy import and_
        await db.execute(
            sa_update(Schedule)
            .where(
                and_(
                    Schedule.enrollment_id == enrollment_id,
                    Schedule.valid_from <= today,
                    or_(
                        Schedule.valid_until.is_(None),
                        Schedule.valid_until >= today,
                    )
                )
            )
            .values(active=True)
        )
        await db.flush() # Asegurar que estén activos antes de generar
        
        # 2. Generar clases
        gen_result = await generate_classes_for_enrollment(
            db, 
            enrollment_id, 
            months_ahead=2,
            from_date=today
        )
        
        if "error" in gen_result:
            print(f"⚠️ [UpdateEnrollment] Error generando clases: {gen_result['error']}")
        else:
            print(f"✅ [UpdateEnrollment] Clases generadas: {gen_result['created']}")
            
        # Commit final (aunque update() ya hizo uno, necesitamos guardar los schedules y classes)
        await db.commit()

    # Si cambió enrolled_date: reconciliar clases
    elif new_enrolled_date and new_enrolled_date != old_enrolled_date:
        # pyrefly: ignore [missing-import]
        from sqlalchemy import delete as sa_delete, and_, select
        from app.models.class_model import Class, ClassStatus, ClassType
        from app.models.attendance import Attendance

        print(f"📅 [UpdateEnrollment] enrolled_date cambió: {old_enrolled_date} → {new_enrolled_date}")

        # Actualizar valid_from de todos los schedules activos para que coincida
        await db.execute(
            sa_update(Schedule)
            .where(
                and_(
                    Schedule.enrollment_id == enrollment_id,
                    Schedule.active == True,
                )
            )
            .values(valid_from=new_enrolled_date)
        )

        if new_enrolled_date > old_enrolled_date:
            # Fecha se movió hacia adelante: eliminar clases sin asistencia antes de la nueva fecha
            # (las que tienen asistencia se mantienen para histórico)
            classes_with_att_subq = (
                select(Attendance.class_id)
                .where(Attendance.class_id == Class.id)
                .correlate(Class)
                .exists()
            )
            del_result = await db.execute(
                sa_delete(Class).where(
                    and_(
                        Class.enrollment_id == enrollment_id,
                        Class.date < new_enrolled_date,
                        Class.type == ClassType.REGULAR,
                        Class.status == ClassStatus.SCHEDULED,
                        ~classes_with_att_subq,
                    )
                )
            )
            print(f"✅ [UpdateEnrollment] {del_result.rowcount} clases eliminadas antes de la nueva fecha")

        # Siempre generar clases faltantes desde la nueva fecha (idempotente: salta las existentes)
        gen_result = await generate_classes_for_enrollment(
            db,
            enrollment_id,
            months_ahead=months_to_cover(new_enrolled_date),
            from_date=new_enrolled_date,
        )
        print(f"✅ [UpdateEnrollment] Clases generadas tras cambio de fecha: {gen_result.get('created', 0)}")
        await db.commit()

    if updated_enrollment:
        await notify_data_change(updated_enrollment.teacher_id, "enrollment", "update", updated_enrollment.id)
    return updated_enrollment


@router.put(
    "/{enrollment_id}/reassign",
    response_model=EnrollmentReassignResponse,
    dependencies=[Depends(require_permission("students.edit_schedule"))],
)
async def reassign_enrollment(
    enrollment_id: int,
    data: EnrollmentReassignRequest,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("students.edit_enrollment"))
):
    """Cambiar de profesor o de materia, con el horario nuevo en el mismo paso."""
    enrollment_obj = await enrollment.get(db, enrollment_id)
    if not enrollment_obj:
        raise HTTPException(status_code=404, detail="Inscripción no encontrada")

    for teacher_id, detail in (
        (enrollment_obj.teacher_id, "No tienes permiso para actualizar esta inscripción"),
        (data.teacher_id, "No tienes permiso para reasignar esta inscripción al profesor seleccionado"),
    ):
        await ensure_teacher_access(db, current_teacher, teacher_id, detail=detail)

    teacher = (await db.execute(
        select(Teacher).options(selectinload(Teacher.instruments)).where(Teacher.id == data.teacher_id)
    )).scalar_one_or_none()
    if teacher is None or (data.teacher_id != enrollment_obj.teacher_id
                           and not (teacher.active and teacher.is_instructor)):
        raise HTTPException(status_code=400, detail="Ese profesor no puede recibir alumnos.")
    instrument_obj = await instrument.get(db, data.instrument_id)
    if (not instrument_obj or not instrument_obj.active
            or instrument_obj.organization_id not in (None, current_teacher.organization_id)):
        raise HTTPException(status_code=400, detail="Materia no encontrada.")
    if teacher.instruments and data.instrument_id not in {i.id for i in teacher.instruments}:
        raise HTTPException(status_code=400, detail=f"{teacher.name} no dicta {instrument_obj.name}.")

    old_teacher_id = enrollment_obj.teacher_id
    try:
        result = await enrollment_change.reassign(
            db, enrollment_obj, teacher.organization_id, data.teacher_id, data.instrument_id,
            data.format, data.change_from, data.schedules,
        )
    except ValueError as e:
        await db.rollback()
        raise HTTPException(status_code=409, detail=str(e))

    for teacher_id in {old_teacher_id, data.teacher_id}:
        await notify_data_change(teacher_id, "enrollment", "update", enrollment_id)
    await recovery.notify_schedule(
        db, data.teacher_id, current_teacher.id, enrollment_id, "Tenés un horario nuevo",
        ", ".join(recovery.slot_text(s.day, s.time) for s in data.schedules) + f", desde el {data.change_from:%d/%m}",
    )
    return EnrollmentReassignResponse(**{k: result[k] for k in ("schedules_created", "classes_deleted", "classes_generated")})


@router.delete("/{enrollment_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_enrollment(
    enrollment_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("students.edit_enrollment"))
):
    """Eliminar una inscripción FÍSICAMENTE (hard-delete)"""
    enrollment_obj = await enrollment.get(db, enrollment_id)
    
    if not enrollment_obj:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Inscripción {enrollment_id} no encontrada"
        )
    
    await ensure_teacher_access(
        db,
        current_teacher,
        enrollment_obj.teacher_id,
        detail="No tienes permiso para eliminar esta inscripción",
    )
        
    teacher_id = enrollment_obj.teacher_id

    success = await enrollment.remove(db, enrollment_id)
    
    if not success:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Error al eliminar la inscripción"
        )
    await notify_data_change(teacher_id, "enrollment", "delete", enrollment_id)
    return None


# ========================================
# SUSPENSIÓN / REACTIVACIÓN / RETIRO
# ========================================

@router.put("/{enrollment_id}/suspend", status_code=status.HTTP_200_OK)
async def suspend_enrollment_put(
    enrollment_id: int,
    data: SuspendEnrollmentRequest,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("students.suspend"))
):
    """
    Suspende un enrollment desde una fecha específica.

    Validaciones:
    - Enrollment debe existir y pertenecer al profesor
    - No puede haber clases con asistencia marcada después de suspended_at
    - suspended_until debe ser >= suspended_at (si se especifica)

    Acciones:
    - Cambia status a 'suspended'
    - Marca schedules como is_active=false
    - Elimina clases regulares futuras (mantiene recuperaciones)
    - Crea registro en suspension_history
    """
    from app.crud.enrollment import validate_suspension, suspend_enrollment as suspend_enroll_crud
    from app.models.enrollment import Enrollment, EnrollmentStatus

    # Verificar que enrollment existe
    enroll_result = await db.execute(
        select(Enrollment).where(
            Enrollment.id == enrollment_id
        )
    )
    enrollment_obj = enroll_result.scalar_one_or_none()

    if not enrollment_obj:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Enrollment no encontrado"
        )

    await ensure_teacher_access(
        db,
        current_teacher,
        enrollment_obj.teacher_id,
        detail="No tienes permiso para realizar esta acción",
    )

    if enrollment_obj.status == EnrollmentStatus.SUSPENDED:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El enrollment ya está suspendido"
        )

    # Validar conflictos con asistencias
    conflicting_dates = await validate_suspension(
        db,
        enrollment_id,
        data.suspended_at,
        None
    )

    if conflicting_dates:
        # Formatear fechas para mensaje
        dates_str = ", ".join([d.strftime('%d-%b') for d in conflicting_dates[:3]])
        if len(conflicting_dates) > 3:
            dates_str += f" (y {len(conflicting_dates) - 3} más)"

        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"No se puede suspender. Las siguientes clases tienen asistencia marcada: {dates_str}"
        )

    # Ejecutar suspensión
    try:
        result = await suspend_enroll_crud(
            db,
            enrollment_id,
            data.suspended_at,
            None,
            data.reason
        )

        if result:
            await notify_data_change(result.teacher_id, "enrollment", "suspend", result.id)
            return {
                "id": result.id,
                "status": result.status.value,
                "suspended_at": result.suspended_at,
                "suspended_until": None,
                "message": "Enrollment suspendido exitosamente"
            }
        else:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Error al suspender enrollment: resultado nulo"
            )

    except Exception as e:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error al suspender enrollment: {str(e)}"
        )


@router.post("/{enrollment_id}/suspend", response_model=EnrollmentSuspendResponse)
async def suspend_enrollment_endpoint(
    enrollment_id: int,
    request: EnrollmentSuspendRequest,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("students.suspend"))
):
    """
    Forma anterior de suspender. Antes ignoraba la fecha pedida y borraba clases marcadas:
    ahora es el mismo camino que PUT.
    """
    from app.crud.enrollment import count_regular_classes_from

    deleted = await count_regular_classes_from(db, enrollment_id, request.suspended_at)
    await suspend_enrollment_put(
        enrollment_id, SuspendEnrollmentRequest(suspended_at=request.suspended_at, reason=request.reason),
        db, current_teacher,
    )
    suspended = await enrollment.get(db, enrollment_id)

    return EnrollmentSuspendResponse(
        enrollment_id=suspended.id,
        status=suspended.status,
        suspended_at=suspended.suspended_at,
        suspended_reason=suspended.suspended_reason,
        classes_deleted=deleted,
        message=f"Inscripción suspendida. Se eliminaron {deleted} clases."
    )


@router.put("/{enrollment_id}/reactivate", status_code=status.HTTP_200_OK)
async def reactivate_enrollment_put(
    enrollment_id: int,
    data: ReactivateEnrollmentRequest,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("students.suspend"))
):
    """
    Reactiva un enrollment suspendido.

    Validaciones:
    - Enrollment debe existir, pertenecer al profesor y estar suspendido
    - Horarios deben estar disponibles desde reactivate_from
    - Debe especificar al menos 1 horario

    Acciones:
    - Cambia status a 'active'
    - Crea nuevos schedules (is_active=true)
    - Genera clases desde reactivate_from
    - Actualiza suspension_history con reactivated_at
    """
    from app.crud.enrollment import reactivate_enrollment as reactivate_enroll_crud
    from app.crud.schedule import check_schedule_availability_dates
    from app.models.enrollment import Enrollment, EnrollmentStatus
    from app.models.class_model import Class
    # pyrefly: ignore [missing-import]
    from sqlalchemy import select, and_

    # Verificar enrollment
    enroll_result = await db.execute(
        select(Enrollment).where(
            Enrollment.id == enrollment_id
        )
    )
    enrollment_obj = enroll_result.scalar_one_or_none()

    if not enrollment_obj:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Enrollment no encontrado"
        )

    await ensure_teacher_access(
        db,
        current_teacher,
        enrollment_obj.teacher_id,
        detail="No tienes permiso para realizar esta acción",
    )

    if enrollment_obj.status != EnrollmentStatus.SUSPENDED:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El enrollment no está suspendido"
        )

    if not data.schedules or len(data.schedules) == 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Debe especificar al menos un horario"
        )

    # Validar disponibilidad de cada horario
    # Usar el teacher_id del enrollment, no el del admin que ejecuta la acción
    target_teacher_id = enrollment_obj.teacher_id
    conflicts_all = []
    for schedule_data in data.schedules:
        conflicts = await check_schedule_availability_dates(
            db=db,
            day=schedule_data.day,
            time_str=schedule_data.time,
            teacher_id=target_teacher_id,
            from_date=data.reactivate_from,
            exclude_enrollment_id=enrollment_id,
            duration=schedule_data.duration or 45,
        )
        if conflicts:
            conflicts_all.extend(conflicts)

    if conflicts_all:
        # Formatear conflictos
        conflict_msgs = []
        for c in conflicts_all[:3]:
            conflict_msgs.append(
                f"{c['date'].strftime('%d-%b')} - {c['student_name']} ({c['type']})"
            )

        if len(conflicts_all) > 3:
            conflict_msgs.append(f"y {len(conflicts_all) - 3} más")

        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Horarios ocupados en: {', '.join(conflict_msgs)}"
        )

    # Ejecutar reactivación
    try:
        # Convertir schedules de Pydantic a dict
        schedules_dict = [
            {
                "day": s.day,
                "time": s.time,
                "duration": s.duration,
                "end_date": s.end_date,
                "room_id": getattr(s, "room_id", None),
            }
            for s in data.schedules
        ]
        
        result = await reactivate_enroll_crud(
            db=db,
            enrollment_id=enrollment_id,
            reactivate_from=data.reactivate_from,
            schedules_data=schedules_dict,
            confirm_delete_classes=data.confirm_delete_classes
        )

        # Si REQUIERE CONFIRMACIÓN
        if not result.get("success") and result.get("requires_confirmation"):
            classes_to_delete = [
                {
                    "class_id": c["class_id"],
                    "date": c["date"].isoformat() if hasattr(c["date"], "isoformat") else str(c["date"]),
                    "day": c["day"],
                    "time": str(c["time"]),
                    "student_name": enrollment_obj.student.name if enrollment_obj.student else "Unknown"
                }
                for c in result.get("validation", {}).get("own_classes_without_attendance", [])
            ]
            
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "requires_confirmation": True,
                    "classes_to_delete": classes_to_delete,
                    "message": f"El alumno tiene {len(classes_to_delete)} clases que serán eliminadas. ¿Continuar?"
                }
            )

        # Si hay error en la reactivación
        if not result.get("success"):
            validation = result.get("validation", {})
            error_msg = result.get("error", "Error desconocido")
            
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=error_msg
            )

        # ÉXITO - Enrollment fue reactivado
        reactivated_enrollment = result.get("enrollment")
        if not reactivated_enrollment:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="No se devolvió el enrollment reactivado"
            )
        await notify_data_change(reactivated_enrollment.teacher_id, "enrollment", "reactivate", reactivated_enrollment.id)
        await recovery.notify_schedule(
            db, reactivated_enrollment.teacher_id, current_teacher.id, reactivated_enrollment.id,
            "Volvió un alumno a tu horario",
            ", ".join(recovery.slot_text(s.day, s.time) for s in data.schedules) + f", desde el {data.reactivate_from:%d/%m}",
        )
        return {
            "id": reactivated_enrollment.id,
            "status": reactivated_enrollment.status.value,
            "schedules_created": result.get("schedules_created", 0),
            "classes_generated": result.get("classes_generated", 0),
            "classes_deleted": result.get("classes_deleted", 0),
            "message": "Enrollment reactivado exitosamente"
        }

    except HTTPException:
        await db.rollback()
        raise
    except Exception as e:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error al reactivar enrollment: {str(e)}"
        )


@router.post("/{enrollment_id}/reactivate", response_model=EnrollmentReactivateResponse)
async def reactivate_enrollment(
    enrollment_id: int,
    request: EnrollmentReactivateRequest,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("students.suspend"))
):
    """
    Reactivar una inscripción suspendida.
    
    Flujo:
    1. Valida disponibilidad del horario anterior (si use_previous_schedule=True)
    2. Si hay conflicto → retorna error con lista de conflictos
    3. Si está disponible → activa y genera clases
    """
    # Verificar permisos
    enrollment_obj = await enrollment.get(db, enrollment_id)
    
    if not enrollment_obj:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Inscripción {enrollment_id} no encontrada"
        )
    
    await ensure_teacher_access(
        db,
        current_teacher,
        enrollment_obj.teacher_id,
        detail="No tienes permiso para reactivar esta inscripción",
    )
    
    # Ejecutar reactivación
    result = await enrollment.reactivate(
        db,
        enrollment_id,
        use_previous_schedule=request.use_previous_schedule
    )
    
    if "error" in result:
        # Si hay conflictos de horario, retornar los detalles
        if result.get("schedule_conflicts"):
            return EnrollmentReactivateResponse(
                enrollment_id=enrollment_id,
                status=enrollment_obj.status,  # Sigue siendo suspended
                previous_schedule_available=False,
                classes_generated=0,
                schedule_conflicts=result["schedule_conflicts"],
                message="El horario anterior está ocupado. Debes asignar un nuevo horario."
            )
        
        # Otro tipo de error
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=result["error"]
        )
    
    reactivated = result["enrollment"]
    
    return EnrollmentReactivateResponse(
        enrollment_id=reactivated.id,
        status=reactivated.status,
        previous_schedule_available=result.get("previous_schedule_available", True),
        classes_generated=result.get("classes_generated", 0),
        schedule_conflicts=[],
        message=f"Inscripción reactivada. Se generaron {result.get('classes_generated', 0)} clases."
    )


@router.post("/{enrollment_id}/withdraw", response_model=EnrollmentSuspendResponse)
async def withdraw_enrollment(
    enrollment_id: int,
    reason: str | None = Query(None, max_length=255),
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("students.suspend"))
):
    """
    Retirar una inscripción definitivamente.
    
    Acciones automáticas:
    - Cambia status → 'withdrawn'
    - ELIMINA todas las clases futuras
    - Desactiva los schedules
    - Mantiene historial de clases pasadas
    """
    # Verificar permisos
    enrollment_obj = await enrollment.get(db, enrollment_id)
    
    if not enrollment_obj:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Inscripción {enrollment_id} no encontrada"
        )
    
    await ensure_teacher_access(
        db,
        current_teacher,
        enrollment_obj.teacher_id,
        detail="No tienes permiso para retirar esta inscripción",
    )
    
    # Ejecutar retiro
    result = await enrollment.withdraw(db, enrollment_id, reason)
    
    if "error" in result and result["enrollment"] is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=result["error"]
        )
    
    withdrawn = result["enrollment"]
    await notify_data_change(withdrawn.teacher_id, "enrollment", "withdraw", withdrawn.id)
    
    return EnrollmentSuspendResponse(
        enrollment_id=withdrawn.id,
        status=withdrawn.status,
        suspended_at=withdrawn.withdrawn_date,  # Usamos suspended_at del response para withdrawn_date
        suspended_reason=None,
        classes_deleted=result["classes_deleted"],
        message=f"Inscripción retirada definitivamente. Se eliminaron {result['classes_deleted']} clases futuras."
    )


class PartialRecoverySession(BaseModel):
    date: str
    time: str
    minutes: int


@router.post("/{enrollment_id}/partial-recovery", response_model=EnrollmentResponse)
async def add_partial_recovery(
    enrollment_id: int,
    session: PartialRecoverySession,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("students.edit_enrollment"))
):
    """Agregar una sesión parcial de recuperación al enrollment."""
    enrollment_obj = await enrollment.get(db, enrollment_id)
    if not enrollment_obj:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Inscripción {enrollment_id} no encontrada"
        )
    await ensure_teacher_access(
        db,
        current_teacher,
        enrollment_obj.teacher_id,
        detail="No tienes permiso para modificar esta inscripción",
    )

    date_str = session.date
    time_str = session.time
    minutes = session.minutes

    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El campo 'date' debe tener el formato YYYY-MM-DD"
        )
    try:
        date.fromisoformat(date_str)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El campo 'date' no es una fecha válida"
        )

    if not re.fullmatch(r"^(?:[01]\d|2[0-3]):[0-5]\d$", time_str):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El campo 'time' debe tener el formato HH:MM válido"
        )

    duration = await institution.enrollment_duration(db, enrollment_obj)
    if not isinstance(minutes, int) or minutes < 1 or minutes >= duration:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"El campo 'minutes' debe ser un entero entre 1 y {duration - 1}"
        )

    current_sessions = enrollment_obj.partial_sessions or []
    total_minutes = sum((s.get("minutes") or 0) for s in current_sessions) + minutes
    if total_minutes > duration:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"El total acumulado supera los {duration} minutos"
        )

    for existing in current_sessions:
        if (
            existing.get("date") == date_str and
            existing.get("time") == time_str and
            existing.get("minutes") == minutes
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Ya existe una sesión parcial idéntica"
            )

    leading = await lead_guard.lead_conflict(
        db, enrollment_obj.teacher_id, date.fromisoformat(date_str), time.fromisoformat(time_str), minutes
    )
    if leading:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=leading)

    success = await enrollment.add_partial_session(
        db,
        enrollment_id,
        {"date": date_str, "time": time_str, "minutes": minutes}
    )

    if not success:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="No se pudo agregar la sesión parcial"
        )

    updated_enrollment = await enrollment.get(db, enrollment_id)
    if updated_enrollment:
        await notify_data_change(updated_enrollment.teacher_id, "enrollment", "update", enrollment_id)
    return updated_enrollment


@router.delete("/{enrollment_id}/partial-recovery/{session_index}", response_model=EnrollmentResponse)
async def delete_partial_recovery(
    enrollment_id: int,
    session_index: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("students.edit_enrollment"))
):
    """Eliminar una sesión parcial de recuperación por índice."""
    enrollment_obj = await enrollment.get(db, enrollment_id)
    if not enrollment_obj:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Inscripción {enrollment_id} no encontrada"
        )
    await ensure_teacher_access(
        db,
        current_teacher,
        enrollment_obj.teacher_id,
        detail="No tienes permiso para modificar esta inscripción",
    )

    # Asegurarse que enrollment_obj no es None para el type checker
    if enrollment_obj is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Inscripción {enrollment_id} no encontrada"
        )

    current_sessions = enrollment_obj.partial_sessions or []
    if not current_sessions:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No hay sesiones parciales"
        )
    if session_index < 0 or session_index >= len(current_sessions):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Índice fuera de rango"
        )

    success = await enrollment.remove_partial_session(db, enrollment_id, session_index)
    if not success:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="No se pudo eliminar la sesión parcial"
        )

    updated_enrollment = await enrollment.get(db, enrollment_id)
    if updated_enrollment:
        await notify_data_change(updated_enrollment.teacher_id, "enrollment", "update", enrollment_id)
    return updated_enrollment


@router.delete("/{enrollment_id}/partial-recoveries", response_model=EnrollmentResponse)
async def clear_partial_recoveries(
    enrollment_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("students.edit_enrollment"))
):
    """Limpiar todas las sesiones parciales de recuperación."""
    enrollment_obj = await enrollment.get(db, enrollment_id)
    if not enrollment_obj:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Inscripción {enrollment_id} no encontrada"
        )
    await ensure_teacher_access(
        db,
        current_teacher,
        enrollment_obj.teacher_id,
        detail="No tienes permiso para modificar esta inscripción",
    )

    # Asegurarse que enrollment_obj no es None para el type checker
    if enrollment_obj is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Inscripción {enrollment_id} no encontrada"
        )

    success = await enrollment.clear_partial_sessions(db, enrollment_id)
    if not success:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="No se pudieron limpiar las sesiones parciales"
        )

    updated_enrollment = await enrollment.get(db, enrollment_id)
    if updated_enrollment:
        await notify_data_change(updated_enrollment.teacher_id, "enrollment", "update", enrollment_id)
    return updated_enrollment


# ========================================
# VERIFICAR DISPONIBILIDAD DE HORARIO
# ========================================

@router.get("/{enrollment_id}/check-schedule", response_model=list[dict])
async def check_schedule_availability(
    enrollment_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(get_current_teacher)
):
    """
    Verificar si los horarios del enrollment están disponibles.
    
    Útil antes de reactivar para saber si hay conflictos.
    
    Returns:
        Lista de conflictos (vacía si todo está disponible)
    """
    enrollment_obj = await enrollment.get(db, enrollment_id)
    
    if not enrollment_obj:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Inscripción {enrollment_id} no encontrada"
        )
    
    await ensure_teacher_access(
        db,
        current_teacher,
        enrollment_obj.teacher_id,
        detail="No tienes permiso para ver esta inscripción",
    )
    
    # Los conflictos se evalúan contra la agenda del DUEÑO de la inscripción (no la de quien llama)
    conflicts = await enrollment.check_schedule_availability(
        db,
        enrollment_obj.teacher_id,
        enrollment_id
    )

    return conflicts


# ========================================
# CRÉDITOS - LEDGER DE TRANSACCIONES
# ========================================

@router.get("/{enrollment_id}/credit-transactions", response_model=list[CreditTransactionResponse])
async def get_credit_transactions(
    enrollment_id: int,
    limit: int = Query(30, ge=1, le=100),
    skip: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(get_current_teacher)
):
    """
    Obtener el historial de transacciones de créditos de una inscripción

    Devuelve todas las transacciones ordenadas por created_at DESC (más recientes primero).
    Útil para el tab "historial" de StudentDrawer (admin) y FinanzasScreen (mobile).

    Args:
        enrollment_id: ID de la inscripción
        db: Sesión de base de datos
        current_teacher: Profesor autenticado (desde JWT)

    Returns:
        Lista de transacciones de créditos

    Raises:
        404: Si la inscripción no existe
        403: Si la inscripción no pertenece al profesor
    """
    from app.models.credit_transaction import CreditTransaction, CreditTransactionReferenceType
    from app.models.attendance import Attendance
    from app.models.class_model import Class as ClassModel
    from sqlalchemy.orm import aliased
    from sqlalchemy import case, literal

    # Verificar que la inscripción existe y pertenece al profesor
    enrollment_obj = await enrollment.get(db, enrollment_id)

    if not enrollment_obj:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Inscripción {enrollment_id} no encontrada"
        )

    await ensure_teacher_access(
        db,
        current_teacher,
        enrollment_obj.teacher_id,
        detail="No tienes permiso para ver esta inscripción",
    )

    # Query con JOIN condicional para resolver class_date según reference_type
    ClassAlias = aliased(ClassModel)
    AttendanceAlias = aliased(Attendance)

    # Subquery para resolver class_date:
    # - Si reference_type='attendance': Attendance → Class.date
    # - Si reference_type='class': Class.date directo
    # - Si reference_type=null (MANUAL_ADJUSTMENT): NULL
    result = await db.execute(
        select(
            CreditTransaction,
            case(
                (CreditTransaction.reference_type == CreditTransactionReferenceType.ATTENDANCE,
                 select(ClassAlias.date)
                 .where(AttendanceAlias.id == CreditTransaction.reference_id)
                 .where(AttendanceAlias.class_id == ClassAlias.id)
                 .scalar_subquery()),
                (CreditTransaction.reference_type == CreditTransactionReferenceType.CLASS,
                 select(ClassAlias.date)
                 .where(ClassAlias.id == CreditTransaction.reference_id)
                 .scalar_subquery()),
                else_=literal(None)
            ).label('class_date')
        )
        .where(CreditTransaction.enrollment_id == enrollment_id)
        .order_by(CreditTransaction.created_at.desc())
        .limit(limit)
        .offset(skip)
    )
    rows = result.all()

    # Construir respuesta con class_date agregado
    transactions = []
    for tx, class_date in rows:
        resp = CreditTransactionResponse.model_validate(tx, from_attributes=True)
        resp.class_date = class_date
        transactions.append(resp)

    return transactions


@router.get("/{enrollment_id}/license-recovery-status", response_model=list[LicenseRecoveryStatus])
async def get_license_recovery_status(
    enrollment_id: int,
    month: int | None = Query(None, description="Mes para filtrar (1-12)"),
    year: int | None = Query(None, description="Año para filtrar"),
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(get_current_teacher)
):
    """
    Obtener el estado de recuperación de licencias de una inscripción

    Para cada asistencia tipo 'license' del enrollment, determina si está recuperada o pendiente.
    Usa FIFO pero SOLO sobre transacciones source_type='license' vs source_type='recovery_class'.
    EXCLUYENDO créditos que vinieron de 'clase_suelta_payment' o 'manual_adjustment' del conteo
    de "licencias disponibles para recuperar".

    Esto corrige el bug donde el cliente infería FIFO global, marcando como recuperadas
    licencias que en realidad se cubrieron con créditos comprados.

    IMPORTANTE: Esta imputación sigue siendo FIFO (no hay vínculo explícito 1 a 1 elegido por el usuario),
    pero ahora corregido para no confundir orígenes de créditos.

    Args:
        enrollment_id: ID de la inscripción
        db: Sesión de base de datos
        current_teacher: Profesor autenticado (desde JWT)

    Returns:
        Lista de estados de licencias (cada una con attendance_id, fecha, estado y recovery_class_id si aplica)

    Raises:
        404: Si la inscripción no existe
        403: Si la inscripción no pertenece al profesor
    """
    from app.models.credit_transaction import CreditTransaction
    from app.models.attendance import Attendance
    from app.models.class_model import Class

    # Verificar que la inscripción existe y pertenece al profesor
    enrollment_obj = await enrollment.get(db, enrollment_id)

    if not enrollment_obj:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Inscripción {enrollment_id} no encontrada"
        )

    await ensure_teacher_access(
        db,
        current_teacher,
        enrollment_obj.teacher_id,
        detail="No tienes permiso para ver esta inscripción",
    )

    # 1. Obtener todas las asistencias tipo 'license' del enrollment
    license_attendances_result = await db.execute(
        select(Attendance, Class)
        .join(Class, Attendance.class_id == Class.id)
        .where(
            Class.enrollment_id == enrollment_id,
            Attendance.status == AttendanceStatus.LICENSE
        )
        .order_by(Class.date, Class.time)
    )
    license_attendances = license_attendances_result.all()

    # 2. Obtener todas las transacciones de licencias (source_type='license')
    license_transactions_result = await db.execute(
        select(CreditTransaction)
        .where(
            CreditTransaction.enrollment_id == enrollment_id,
            CreditTransaction.source_type == CreditTransactionSource.LICENSE
        )
        .order_by(CreditTransaction.created_at.asc())
    )
    raw_license_transactions = license_transactions_result.scalars().all()

    # 2.1 Obtener los reversos de licencias para filtrar las anuladas
    license_reversals_result = await db.execute(
        select(CreditTransaction.reference_id)
        .where(
            CreditTransaction.enrollment_id == enrollment_id,
            CreditTransaction.source_type == CreditTransactionSource.LICENSE_REVERSAL
        )
    )
    reversed_license_ids = set(license_reversals_result.scalars().all())

    # Filtrar las transacciones de licencia que fueron anuladas
    license_transactions = [
        tx for tx in raw_license_transactions 
        if tx.reference_id not in reversed_license_ids and tx.amount > 0
    ]
    # Licencias anotadas sin crédito: no esperan recuperación
    creditless_ids = {
        tx.reference_id for tx in raw_license_transactions if tx.amount == 0
    } - {tx.reference_id for tx in license_transactions}


    # 3. Obtener todas las transacciones de recuperaciones (source_type='recovery_class')
    recovery_transactions_result = await db.execute(
        select(CreditTransaction)
        .where(
            CreditTransaction.enrollment_id == enrollment_id,
            CreditTransaction.source_type == CreditTransactionSource.RECOVERY_CLASS
        )
        .order_by(CreditTransaction.created_at.asc())
    )
    raw_recovery_transactions = recovery_transactions_result.scalars().all()

    # 3.1 Obtener los borrados de recuperaciones para filtrar las anuladas
    recovery_deletions_result = await db.execute(
        select(CreditTransaction.reference_id)
        .where(
            CreditTransaction.enrollment_id == enrollment_id,
            CreditTransaction.source_type == CreditTransactionSource.RECOVERY_CLASS_DELETED
        )
    )
    deleted_recovery_ids = set(recovery_deletions_result.scalars().all())

    # Filtrar las recuperaciones que fueron borradas
    recovery_transactions = [
        tx for tx in raw_recovery_transactions
        if tx.reference_id not in deleted_recovery_ids
    ]

    # 3.2 Preparar pools de vinculación exacta y FIFO
    
    # Pool 1: Vinculaciones exactas (consumed_credit_tx_id)
    exact_matches = {} # dict de license_tx.id -> recovery_tx
    unlinked_recovery_transactions = []
    
    for tx in recovery_transactions:
        if tx.consumed_credit_tx_id is not None:
            exact_matches[tx.consumed_credit_tx_id] = tx
        else:
            unlinked_recovery_transactions.append(tx)
            
    # Pool 2: Preparar FIFO viejo
    unlinked_license_transactions = [
        tx for tx in license_transactions 
        if tx.id not in exact_matches
    ]
    
    # Calcular FIFO por adelantado para las licencias no vinculadas
    fifo_matches = {} # dict de license_tx.id -> recovery_tx
    # Reconstruir la lógica FIFO original, pero solo con los pools filtrados
    consumed_license_tx_queue = list(unlinked_license_transactions)
    for recovery_tx in unlinked_recovery_transactions:
        if consumed_license_tx_queue:
            consumed_license_tx = consumed_license_tx_queue.pop(0)
            fifo_matches[consumed_license_tx.id] = recovery_tx

    # 4. Determinar estado de cada licencia
    license_status_list = []

    for attendance, class_obj in license_attendances:
        # Buscar la transacción de licencia correspondiente a esta asistencia
        license_tx = next(
            (tx for tx in license_transactions if tx.reference_id == attendance.id),
            None
        )

        if license_tx:
            is_recovered = False
            recovery_class_id = None
            recovery_time = None

            # PRIORIDAD 1: Usar vínculo explícito si existe
            if license_tx.id in exact_matches:
                matching_recovery = exact_matches[license_tx.id]
                is_recovered = True
                recovery_class_id = matching_recovery.reference_id
            
            # PRIORIDAD 2: Fallback a FIFO viejo si no hay vínculo explícito
            elif license_tx.id in fifo_matches:
                matching_recovery = fifo_matches[license_tx.id]
                is_recovered = True
                recovery_class_id = matching_recovery.reference_id
                
            if is_recovered and recovery_class_id:
                # Obtener la hora de la clase de recuperación
                recovery_class_result = await db.execute(
                    select(Class).where(Class.id == recovery_class_id)
                )
                recovery_class = recovery_class_result.scalar_one_or_none()
                if recovery_class:
                    recovery_time = recovery_class.time.strftime("%H:%M")

            license_status_list.append(
                LicenseRecoveryStatus(
                    attendance_id=attendance.id,
                    class_date=class_obj.date,
                    status="recovered" if is_recovered else "pending",
                    recovery_class_id=recovery_class_id,
                    recovery_time=recovery_time
                )
            )
        elif attendance.id in creditless_ids:
            license_status_list.append(
                LicenseRecoveryStatus(
                    attendance_id=attendance.id,
                    class_date=class_obj.date,
                    status="no_recovery",
                    recovery_class_id=None,
                    recovery_time=None
                )
            )
        else:
            # Caso edge: asistencia license sin transacción (shouldn't happen pero por seguridad)
            license_status_list.append(
                LicenseRecoveryStatus(
                    attendance_id=attendance.id,
                    class_date=class_obj.date,
                    status="pending",
                    recovery_class_id=None,
                    recovery_time=None
                )
            )

    # 6. Aplicar filtro por mes/año si se proporcionaron (después del cálculo FIFO)
    if month is not None and year is not None:
        license_status_list = [
            status for status in license_status_list
            if status.class_date.month == month and status.class_date.year == year
        ]

    return license_status_list


@router.get(
    "/{enrollment_id}/credit-summary",
    summary="Resumen de licencias y recuperaciones de un enrollment",
)
async def get_credit_summary(
    enrollment_id: int,
    year: int = Query(..., ge=2020, le=2100),
    month: int = Query(..., ge=1, le=12),
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(get_current_teacher),
):
    # 1. Verificar que el enrollment pertenece al teacher
    result = await db.execute(
        select(Enrollment).where(
            Enrollment.id == enrollment_id,
            Enrollment.teacher_id == current_teacher.id,
        )
    )
    enrollment = result.scalar_one_or_none()
    if not enrollment:
        raise HTTPException(status_code=404, detail="Enrollment no encontrado.")

    # 2. Cargar TODAS las credit_transactions del enrollment
    #    (la función pura necesita el historial completo para
    #    el pairing correcto, no solo las del mes)
    tx_result = await db.execute(
        select(CreditTransaction)
        .where(CreditTransaction.enrollment_id == enrollment_id)
        .order_by(CreditTransaction.created_at.asc())
    )
    transactions = list(tx_result.scalars().all())

    # 3. Calcular y retornar
    return calculate_credit_summary(transactions, year, month)
