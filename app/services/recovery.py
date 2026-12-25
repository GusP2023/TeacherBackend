"""
Quién puede crear una recuperación directamente, cuántos créditos hay reservados y avisos al profesor.
"""
import logging
from datetime import date, time

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.access_scope import has_org_scope
from app.core.permissions import resolve_permissions
from app.models.enrollment import Enrollment
from app.models.recovery import RecoveryRequest, TeacherNotice
from app.models.student import Student
from app.services import institution, subscriptions

logger = logging.getLogger(__name__)

APPROVE_PERMISSION = "students.edit_schedule"


def can_approve(teacher) -> bool:
    """Secretaría o dirección: ve a todos los profesores y puede cambiar horarios."""
    if not has_org_scope(teacher):
        return False
    perms = resolve_permissions(teacher.role, teacher.organization_id, teacher.custom_permissions)
    return bool(perms.get(APPROVE_PERMISSION))


async def needs_approval(db: AsyncSession, teacher) -> bool:
    """En una institución, el profesor propone. El independiente crea directo."""
    if teacher.organization_id is None or can_approve(teacher):
        return False
    sub = await subscriptions.get(db, teacher.organization_id)
    if sub is not None and sub.plan != subscriptions.PLAN_SCHOOL:
        return False
    # La escuela puede apagarlo (por ejemplo, mientras nadie use el panel)
    return (await institution.get_profile(db, teacher.organization_id))["recovery_needs_approval"]


async def reserved_credits(db: AsyncSession, enrollment_id: int) -> int:
    return (await db.execute(
        select(func.count()).select_from(RecoveryRequest)
        .where(RecoveryRequest.enrollment_id == enrollment_id, RecoveryRequest.status == "pending",
               RecoveryRequest.date >= date.today())  # el vencido ya no retiene el crédito
    )).scalar_one()


def when(day: date, at: time) -> str:
    return f"{day:%d/%m} a las {at:%H:%M}"


def add_notice(db: AsyncSession, teacher_ids, actor_id: int | None, title: str, body: str) -> list[int]:
    """Agrega el aviso (sin commit) a cada profesor menos a quien hizo el cambio. Devuelve a quiénes."""
    targets = [t for t in dict.fromkeys(teacher_ids) if t is not None and t != actor_id]
    for teacher_id in targets:
        db.add(TeacherNotice(teacher_id=teacher_id, title=title[:200], body=body))
    return targets


async def supersede_event_notices(db: AsyncSession, teacher_ids, title: str, old_when: str) -> set[int]:
    """
    Quita los avisos sin leer del mismo evento (mismo nombre y fecha anterior), para que quede uno solo.
    Devuelve quiénes todavía no habían leído que el evento era nuevo.
    """
    if not teacher_ids:
        return set()
    rows = (await db.execute(
        delete(TeacherNotice)
        .where(TeacherNotice.teacher_id.in_(list(teacher_ids)), TeacherNotice.read_at.is_(None),
               TeacherNotice.title.in_((f"Nuevo evento: {title}"[:200], f"Cambió el evento: {title}"[:200])),
               TeacherNotice.body.contains(old_when, autoescape=True))
        .returning(TeacherNotice.teacher_id, TeacherNotice.title)
    )).all()
    return {teacher_id for teacher_id, found in rows if found.startswith("Nuevo evento")}


WEEKDAYS = {"monday": "lunes", "tuesday": "martes", "wednesday": "miércoles", "thursday": "jueves",
            "friday": "viernes", "saturday": "sábado", "sunday": "domingo"}


def slot_text(day_name, at: time | str) -> str:
    key = str(getattr(day_name, "value", day_name)).lower()
    hour = at[:5] if isinstance(at, str) else f"{at:%H:%M}"
    return f"{WEEKDAYS.get(key, key)} a las {hour}"


async def notify_schedule(
    db: AsyncSession, teacher_id: int, actor_id: int, enrollment_id: int, title: str, detail: str
) -> None:
    """Avisa al profesor que otra persona tocó un horario fijo. Va después del commit y nunca lo rompe."""
    if teacher_id == actor_id:
        return
    try:
        name = (await db.execute(
            select(Student.name).join(Enrollment, Enrollment.student_id == Student.id)
            .where(Enrollment.id == enrollment_id)
        )).scalar_one_or_none()
        targets = add_notice(db, [teacher_id], actor_id, title, f"{name or 'Alumno'}: {detail}.")
        await db.commit()
        await push(targets)
    except Exception as e:
        await db.rollback()
        logger.warning(f"[Avisos] No se pudo avisar el cambio de horario: {e}")


async def notify_new_schedule(db: AsyncSession, schedule, actor_id: int) -> None:
    if schedule.teacher_id == actor_id or getattr(schedule, "enrollment_id", None) is None:
        return
    await notify_schedule(
        db, schedule.teacher_id, actor_id, schedule.enrollment_id,
        "Nuevo horario fijo", slot_text(schedule.day, schedule.time),
    )


async def push(teacher_ids: list[int], tag: str | None = None) -> None:
    """Después del commit: despierta las apps conectadas y manda el push a los teléfonos."""
    from app.api.v1.websocket import notify_data_change
    from app.services import push_notifications

    for teacher_id in teacher_ids:
        await notify_data_change(teacher_id, "notice", "create")
    push_notifications.schedule(teacher_ids, tag)
