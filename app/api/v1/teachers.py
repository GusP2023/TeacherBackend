"""
Teachers endpoints - Perfil del profesor (solo su propia información)
"""

from datetime import date, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.core.database import get_db
from app.core.limiter import limiter
from app.core.logging import log_event, Actions
from app.core.security import create_user_token, get_current_teacher, get_password_hash, verify_password
from app.core.permissions import resolve_permissions
from app.crud import teacher
from app.services import institution
from app.models.event import Event
from app.models.teacher import Teacher
from app.models.instrument import Instrument
from app.schemas.teacher import TeacherUpdate, TeacherResponse, ChangePasswordRequest

from app.schemas.subscription import SubscriptionProfile
from app.services import subscriptions

router = APIRouter()


@router.get("/me", response_model=TeacherResponse)
async def get_my_profile(
    current_teacher: Teacher = Depends(get_current_teacher),
    db: AsyncSession = Depends(get_db),
):
    """
    Obtener el perfil del profesor logueado, incluyendo sus permisos efectivos.

    Los permisos se resuelven en el servidor combinando:
    - Los defaults del sistema para su rol
    - Los overrides configurados por su organización (si los hay)

    El cliente (Mobile o Admin web) solo necesita leer el campo `permissions`
    sin conocer la lógica de resolución.
    """
    # Resolver permisos efectivos con nuevo sistema (custom_permissions por teacher)
    permissions = resolve_permissions(
        role=current_teacher.role,
        organization_id=current_teacher.organization_id,
        custom_permissions=current_teacher.custom_permissions,
    )

    # Construir respuesta manualmente para incluir el campo calculado
    response = TeacherResponse.model_validate(current_teacher)
    response.permissions = permissions
    response.subscription = SubscriptionProfile.model_validate(
        await subscriptions.profile(db, current_teacher.organization_id)
    )
    return response


@router.patch("/me", response_model=TeacherResponse)
async def update_my_profile(
    teacher_data: TeacherUpdate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(get_current_teacher)
):
    """
    Actualizar el perfil del profesor logueado
    
    Solo actualiza los campos enviados (parcial)
    Si se actualiza el password, se hashea automáticamente
    
    Args:
        teacher_data: Datos a actualizar (solo campos no None)
        db: Sesión de base de datos
        current_teacher: Profesor autenticado (desde JWT)
    
    Returns:
        Profesor actualizado (sin password)
    
    Raises:
        500: Si ocurre un error al actualizar
    """
    # Cerrar cambio directo de contraseña sin verificar la actual
    if "password" in teacher_data.model_fields_set:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Para cambiar tu contraseña usá 'Cambiar contraseña'.",
        )

    # Proteger campos financieros si no es org_admin
    effective_data = (
        teacher_data
        if current_teacher.role == "org_admin"
        else teacher.filter_protected_financial_fields(current_teacher, teacher_data)
    )

    # Actualizar usando el CRUD
    updated_teacher = await teacher.update(
        db,
        teacher_id=current_teacher.id,
        teacher_data=effective_data
    )
    
    if not updated_teacher:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Error al actualizar el perfil"
        )

    # Incluir permisos resueltos en la respuesta
    permissions = resolve_permissions(
        role=updated_teacher.role,
        organization_id=updated_teacher.organization_id,
        custom_permissions=updated_teacher.custom_permissions,
    )
    response = TeacherResponse.model_validate(updated_teacher)
    response.permissions = permissions
    response.subscription = SubscriptionProfile.model_validate(
        await subscriptions.profile(db, updated_teacher.organization_id)
    )
    return response


@router.post(
    "/me/change-password",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Cambiar la contraseña del profesor autenticado",
)
@limiter.limit("5/minute")
async def change_my_password(
    request: Request,
    response: Response,
    data: ChangePasswordRequest,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(get_current_teacher),
):
    """
    Cambia la contraseña verificando la actual.
    Permitido también cuando must_change_password es True; al finalizar lo limpia.
    """
    if not verify_password(data.current_password, current_teacher.password_hash):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="La contraseña actual no es correcta.",
        )

    if data.new_password == data.current_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="La nueva contraseña debe ser distinta.",
        )

    current_teacher.password_hash = get_password_hash(data.new_password)
    current_teacher.must_change_password = False
    current_teacher.token_version = (current_teacher.token_version or 0) + 1
    # Las demás sesiones quedan cerradas; esta sigue con el token nuevo
    response.headers["X-New-Token"] = create_user_token(current_teacher)
    await db.commit()

    teacher_id = current_teacher.id
    organization_id = current_teacher.organization_id
    try:
        await log_event(
            db,
            request,
            action=Actions.PASSWORD_CHANGED,
            teacher_id=teacher_id,
            resource="teacher",
            resource_id=teacher_id,
            detail=f"teacher_id={teacher_id}, organization_id={organization_id}",
        )
    except Exception:
        pass

    return None


# ── Instrumentos ─────────────────────────────────────────────────────────────

class InstrumentsUpdate(BaseModel):
    instrument_ids: list[int]


@router.put(
    "/me/instruments",
    response_model=TeacherResponse,
    summary="Reemplazar los instrumentos del profesor logueado",
)
async def update_my_instruments(
    data: InstrumentsUpdate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(get_current_teacher),
):
    """
    Reemplaza la lista completa de instrumentos del profesor.
    Enviar lista vacía [] quita todos los instrumentos.
    """
    await institution.ensure_subjects_usable(db, current_teacher.organization_id, data.instrument_ids)
    result = await db.execute(
        select(Instrument).where(Instrument.id.in_(data.instrument_ids))
    )
    instruments = result.scalars().all()

    # Validar que todos los ids existan
    if len(instruments) != len(data.instrument_ids):
        found_ids = {i.id for i in instruments}
        missing = [i for i in data.instrument_ids if i not in found_ids]
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Instrumentos no encontrados: {missing}",
        )

    current_teacher.instruments = list(instruments)
    await db.commit()
    await db.refresh(current_teacher)

    permissions = resolve_permissions(
        role=current_teacher.role,
        organization_id=current_teacher.organization_id,
        custom_permissions=current_teacher.custom_permissions,
    )
    response = TeacherResponse.model_validate(current_teacher)
    response.permissions = permissions
    return response


# ── Eventos de la escuela ────────────────────────────────────────────────────

@router.get("/me/events", summary="Próximos eventos donde participa el profesor")
async def my_events(
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(get_current_teacher),
):
    rows = await db.execute(
        select(Event)
        .join(Event.teachers)
        .where(
            Teacher.id == current_teacher.id,
            Event.organization_id == current_teacher.organization_id,
            # También los recientes: el calendario de la app muestra semanas pasadas
            Event.date >= date.today() - timedelta(days=90),
        )
        .order_by(Event.date, Event.time_start)
        .limit(300)
    )
    return [event_for_teacher(event, current_teacher.id) for event in rows.scalars().unique().all()]


def event_for_teacher(event: Event, teacher_id: int) -> dict:
    role = None
    if event.lead_teacher_id is not None:
        role = "Encargado" if event.lead_teacher_id == teacher_id else "Asistente"
    return {
        "id": event.id,
        "title": event.title,
        "date": event.date,
        "time_start": event.time_start,
        "duration": event.duration,
        "room_name": event.room.name if event.room else None,
        "role": role,
        "students": sorted(student.name for student in getattr(event, "students", None) or []),
        "guest_name": getattr(event, "guest_name", None),
    }
