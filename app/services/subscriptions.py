"""
Estado de las suscripciones y lo que permiten. Con SUBSCRIPTION_ENFORCEMENT apagado no se
restringe nada (se enciende cuando el móvil con cola tolerante a 402 ya esté publicado).
"""
from calendar import monthrange
from datetime import date, timedelta

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.student import Student
from app.models.subscription import Subscription
from app.models.teacher import Teacher

PLAN_SCHOOL = "school"
PLAN_FREE = "independent_free"
FREE_STUDENT_LIMIT = 20
SCHOOL_TRIAL_MONTHS = 6
READ_ONLY_STATES = ("expired", "suspended", "archived")


def add_months(day: date, months: int) -> date:
    year, month = divmod(day.year * 12 + day.month - 1 + months, 12)
    return date(year, month + 1, min(day.day, monthrange(year, month + 1)[1]))


def ends_on(sub: Subscription) -> date | None:
    if sub.plan == PLAN_FREE:
        return None
    return sub.trial_ends_at if sub.status == "trial" else sub.period_ends_at


def compute_state(sub: Subscription, today: date | None = None) -> str:
    """trial | active | grace | expired | suspended | archived"""
    today = today or date.today()
    if sub.archived_at is not None:
        return "archived"
    if sub.status == "suspended":
        return "suspended"
    end = ends_on(sub)
    if end is None or today <= end:
        return "active" if sub.plan == PLAN_FREE else sub.status
    return "grace" if today <= end + timedelta(days=sub.grace_days) else "expired"


def student_limit(sub: Subscription) -> int | None:
    if sub.student_limit is not None:
        return sub.student_limit
    return FREE_STUDENT_LIMIT if sub.plan == PLAN_FREE else None


async def get(db: AsyncSession, organization_id: int | None) -> Subscription | None:
    if organization_id is None:
        return None
    return (await db.execute(
        select(Subscription).where(Subscription.organization_id == organization_id)
    )).scalars().first()


async def enforced(db: AsyncSession, organization_id: int | None) -> Subscription | None:
    """La suscripción a aplicar, o None si no hay restricciones que aplicar."""
    if not settings.SUBSCRIPTION_ENFORCEMENT:
        return None
    return await get(db, organization_id)


async def profile(db: AsyncSession, organization_id: int | None) -> dict | None:
    """Lo que ven el móvil y el panel en /teachers/me."""
    sub = await enforced(db, organization_id)
    if sub is None:
        return None
    state = compute_state(sub)
    end = ends_on(sub)
    return {
        "plan": sub.plan,
        "state": state,
        "ends_on": end,
        "read_only_from": end + timedelta(days=sub.grace_days + 1) if end else None,
        "read_only": state in READ_ONLY_STATES,
        "student_limit": student_limit(sub),
        "panel_enabled": sub.plan != PLAN_FREE,
    }


async def ensure_writable(db: AsyncSession, organization_id: int | None) -> None:
    sub = await enforced(db, organization_id)
    if sub is not None and compute_state(sub) in READ_ONLY_STATES:
        raise HTTPException(
            status_code=402,
            detail="La suscripción de tu escuela no está vigente. Por ahora solo se puede consultar.",
        )


async def ensure_can_add_staff(db: AsyncSession, organization_id: int | None) -> None:
    sub = await enforced(db, organization_id)
    if sub is not None and sub.plan == PLAN_FREE:
        raise HTTPException(status_code=403, detail="El plan gratuito admite un solo profesor.")


async def ensure_can_add_student(db: AsyncSession, teacher_id: int) -> None:
    if not settings.SUBSCRIPTION_ENFORCEMENT:
        return
    teacher = await db.get(Teacher, teacher_id)
    sub = await enforced(db, teacher.organization_id if teacher else None)
    limit = student_limit(sub) if sub is not None else None
    if limit is None:
        return
    current = (await db.execute(
        select(func.count()).select_from(Student)
        .join(Teacher, Teacher.id == Student.teacher_id)
        .where(Teacher.organization_id == teacher.organization_id, Student.active == True)
    )).scalar_one()
    if current >= limit:
        raise HTTPException(status_code=403, detail=f"Tu plan permite hasta {limit} alumnos.")


async def read_only_org_ids(db: AsyncSession, today: date | None = None) -> set[int]:
    """Organizaciones sin generación automática (vencidas, suspendidas o archivadas)."""
    if not settings.SUBSCRIPTION_ENFORCEMENT:
        return set()
    subs = (await db.execute(select(Subscription))).scalars().all()
    return {s.organization_id for s in subs if compute_state(s, today) in READ_ONLY_STATES}
