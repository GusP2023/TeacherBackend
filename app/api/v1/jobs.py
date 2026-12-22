"""
Jobs Endpoints - Generación de clases y tareas automatizadas

Endpoints para ejecutar manualmente los jobs del sistema:
- Generación mensual de clases
- Generación para enrollment específico
- Eliminación de clases futuras al cambiar horario
- Cancelación de clases por suspensión/retiro
"""

from datetime import date as date_type
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.access_scope import ensure_teacher_access
from app.core.database import get_db
from app.core.logging import log_event, Actions
from app.core.security import get_current_teacher
from app.models.enrollment import Enrollment
from app.models.teacher import Teacher
from app.jobs.class_generator import (
    generate_classes_for_enrollment,
    regenerate_classes_manual
)

router = APIRouter()

# Endpoints retirados por seguridad (sin clientes; los jobs automáticos corren in-process
# con APScheduler en core/scheduler.py y check_and_run_missed_job se invoca desde main.py).
GONE_DETAIL = "Este endpoint fue retirado."


# ============================================
# MODELOS DE REQUEST/RESPONSE
# ============================================

class RegenerateClassesRequest(BaseModel):
    """Request para regenerar clases manualmente"""
    from_date: str  # Formato: YYYY-MM-DD
    
    class Config:
        json_schema_extra = {
            "example": {
                "from_date": "2026-02-15"
            }
        }





# ============================================
# GENERACIÓN MANUAL DE CLASES
# ============================================

@router.post("/generate-classes")
async def trigger_monthly_class_generation(
    current_teacher: Teacher = Depends(get_current_teacher)
):
    """
    RETIRADO (410 Gone). Generaba clases para TODAS las organizaciones.

    El job mensual corre automáticamente (APScheduler, día 1 a las 02:00).
    """
    raise HTTPException(status_code=410, detail=GONE_DETAIL)


@router.post("/check-missed-job")
async def check_missed_job_endpoint(
    current_teacher: Teacher = Depends(get_current_teacher)
):
    """
    RETIRADO (410 Gone). La verificación de jobs perdidos se ejecuta en el startup
    del servidor (main.py), sin pasar por HTTP.
    """
    raise HTTPException(status_code=410, detail=GONE_DETAIL)


@router.post("/generate-classes/{enrollment_id}")
async def generate_for_specific_enrollment(
    enrollment_id: int,
    months: int = Query(default=2, ge=0, le=6, description="Meses adelante a generar (0-6)"),
    from_date: str = Query(default=None, description="Fecha desde la cual generar (YYYY-MM-DD)"),
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(get_current_teacher)
):
    """
    Genera clases para una inscripción específica (ONBOARDING o RELLENO)

    Genera clases para los próximos N meses desde from_date (o hoy por defecto).

    Args:
        enrollment_id: ID de la inscripción
        months: Cuántos meses generar (default: 2, máximo: 6)
        from_date: Fecha desde la cual generar (opcional)

    Returns:
        Estadísticas de generación:
        - created: Clases creadas
        - skipped: Clases saltadas
        - errors: Lista de errores

    Raises:
        400: Si el enrollment está inactivo o hay un error de generación
        403: Si la inscripción es de otro profesor y no se tiene alcance organizacional
        404: Si el enrollment no existe
    """
    # Control de acceso: la inscripción debe ser propia o de un profesor al que se
    # tenga alcance (org.access_all_teachers, misma organización)
    enrollment_obj = await db.get(Enrollment, enrollment_id)
    if enrollment_obj is None:
        raise HTTPException(status_code=404, detail="Inscripción no encontrada")
    await ensure_teacher_access(
        db,
        current_teacher,
        enrollment_obj.teacher_id,
        detail="No tienes permiso para generar clases de esta inscripción",
    )

    # Parsear from_date si se envía
    from_date_obj = None
    if from_date:
        try:
            from_date_obj = date_type.fromisoformat(from_date)
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail=f"Formato de fecha inválido: {from_date}. Use YYYY-MM-DD"
            )

    result = await generate_classes_for_enrollment(db, enrollment_id, months, from_date_obj)

    if "error" in result:
        raise HTTPException(
            status_code=400,
            detail=result["error"]
        )

    return {
        "message": f"Clases generadas exitosamente para enrollment {enrollment_id}",
        "enrollment_id": enrollment_id,
        "months_generated": months,
        "created": result["created"],
        "skipped": result["skipped"],
        "errors": result.get("errors", [])
    }


# ============================================
# REGENERACIÓN MANUAL DE CLASES (FRONTEND)
# ============================================

@router.post("/regenerate-classes")
async def regenerate_classes_endpoint(
    http_request: Request,
    request: RegenerateClassesRequest,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(get_current_teacher)
):
    """
    Regenera clases manualmente desde una fecha específica hacia 3 meses exactos.
    
    (RESET TOTAL - elimina TODAS las clases futuras scheduled >= from_date)
    
    VALIDACIONES DE SEGURIDAD:
    ✅ Elimina TODAS las clases futuras scheduled (pierde asistencias futuras)
    ✅ No toca recuperaciones (type='recovery')
    ✅ Solo procesa enrollments activos
    ✅ Respeta vigencia de schedules
    ✅ Transacción segura (rollback si hay error)
    
    FLUJO:
    - Usuario selecciona fecha inicio (ej: 2026-03-01)
    - Se eliminan TODAS las clases scheduled >= from_date
    - Se generan clases nuevas exactamente 3 meses: 1-mar → 1-jun
    - Solo se crean clases según schedules activos
    
    Args:
        request: Body contiene from_date en formato YYYY-MM-DD
    
    Returns:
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
    
    Raises:
        400: Formato de fecha inválido
        
    Example:
        POST /api/v1/jobs/regenerate-classes
        Body: { "from_date": "2026-03-01" }
    """
    # Validar formato de fecha
    try:
        from_date_obj = date_type.fromisoformat(request.from_date)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail=f"Formato de fecha inválido: {request.from_date}. Use YYYY-MM-DD"
        )

    # Ejecutar regeneración con manejo adicional de errores
    try:
        result = await regenerate_classes_manual(db, from_date_obj, current_teacher.id)
    except Exception as exc:
        import traceback
        tb = traceback.format_exc()
        # registrar en logs de servidor
        print("[jobs] excepción no capturada en regenerate_classes_manual:\n", tb)
        raise HTTPException(status_code=500, detail=str(exc))

    # Loguear el reset total (exitoso o fallido) — es la operación más destructiva
    stats = result.get("stats", {})
    await log_event(
        db, http_request,
        action=Actions.RESET_TOTAL,
        teacher_id=current_teacher.id,
        success=result.get("success", False),
        detail=(
            f"from_date={request.from_date} | "
            f"deleted={stats.get('classes_deleted', 0)} | "
            f"created={stats.get('classes_created', 0)}"
        ),
    )

    if not result.get("success", False):
        print(f"[jobs] regeneración manual fallida: {result.get('message')}")

    return result


# ============================================
# ELIMINACIÓN DE CLASES (CAMBIO DE HORARIO)
# ============================================

@router.delete("/schedules/{schedule_id}/future-classes")
async def delete_schedule_future_classes(
    schedule_id: int,
    current_teacher: Teacher = Depends(get_current_teacher)
):
    """
    RETIRADO (410 Gone). Borraba físicamente clases futuras de cualquier horario sin
    validar dueño. El cambio de horario se resuelve en PUT /schedules/change.
    """
    raise HTTPException(status_code=410, detail=GONE_DETAIL)


# ============================================
# CANCELACIÓN DE CLASES (SUSPENSIÓN/RETIRO)
# ============================================

@router.post("/enrollments/{enrollment_id}/cancel-future-classes")
async def cancel_enrollment_future_classes(
    enrollment_id: int,
    current_teacher: Teacher = Depends(get_current_teacher)
):
    """
    RETIRADO (410 Gone). Cancelaba clases futuras de cualquier inscripción sin validar
    dueño. La suspensión/retiro se resuelve en /enrollments/{id}/suspend y /withdraw.
    """
    raise HTTPException(status_code=410, detail=GONE_DETAIL)
