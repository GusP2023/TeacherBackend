"""
Endpoints del dueño del SaaS: escuelas, suscripciones y pagos manuales.
Solo para teachers.is_superadmin (se marca por script, nunca por la API).
"""
from datetime import date, datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import require_superadmin
from app.jobs.class_generator import generate_classes_for_enrollment
from app.models.enrollment import Enrollment, EnrollmentStatus
from app.models.organization import Organization
from app.models.student import Student
from app.models.subscription import Subscription, SubscriptionPayment
from app.models.teacher import Teacher
from app.schemas.subscription import (
    ArchiveRequest, OrganizationRow, PaymentCreate, PaymentOut, SchoolCreate, SchoolCreated,
    SubscriptionOut, SubscriptionUpdate,
)
from app.scripts.manage_org import create_school
from app.services import subscriptions

router = APIRouter(dependencies=[Depends(require_superadmin)])


def _out(sub: Subscription | None) -> SubscriptionOut | None:
    if sub is None:
        return None
    return SubscriptionOut(
        plan=sub.plan, status=sub.status, state=subscriptions.compute_state(sub),
        trial_ends_at=sub.trial_ends_at, period_ends_at=sub.period_ends_at, grace_days=sub.grace_days,
        student_limit=sub.student_limit, archived_at=sub.archived_at, notes=sub.notes,
    )


async def _rows(db: AsyncSession, organization_id: int | None = None) -> list[OrganizationRow]:
    query = select(Organization).order_by(Organization.name)
    if organization_id is not None:
        query = query.where(Organization.id == organization_id)
    orgs = (await db.execute(query)).scalars().all()
    teachers = dict((await db.execute(
        select(Teacher.organization_id, func.count()).where(Teacher.active == True)
        .group_by(Teacher.organization_id)
    )).all())
    students = dict((await db.execute(
        select(Teacher.organization_id, func.count()).select_from(Student)
        .join(Teacher, Teacher.id == Student.teacher_id)
        .where(Student.active == True).group_by(Teacher.organization_id)
    )).all())
    subs = {s.organization_id: s for s in (await db.execute(select(Subscription))).scalars().all()}
    return [
        OrganizationRow(
            id=o.id, name=o.name, created_at=o.created_at, teachers=teachers.get(o.id, 0),
            students=students.get(o.id, 0), subscription=_out(subs.get(o.id)),
        )
        for o in orgs
    ]


async def _organization(db: AsyncSession, organization_id: int) -> Organization:
    org = await db.get(Organization, organization_id)
    if org is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Organización no encontrada.")
    return org


def _blocked(sub: Subscription | None) -> bool:
    return sub is not None and subscriptions.compute_state(sub) in subscriptions.READ_ONLY_STATES


async def _catch_up(db: AsyncSession, organization_id: int, was_blocked: bool) -> None:
    """Al reactivar, genera las clases que la escuela dejó de recibir (idempotente)."""
    sub = await subscriptions.get(db, organization_id)
    if not was_blocked or _blocked(sub):
        return
    ids = (await db.execute(
        select(Enrollment.id).join(Teacher, Teacher.id == Enrollment.teacher_id).where(
            Teacher.organization_id == organization_id, Enrollment.status == EnrollmentStatus.ACTIVE
        )
    )).scalars().all()
    for enrollment_id in ids:
        await generate_classes_for_enrollment(db, enrollment_id, months_ahead=2, from_date=date.today())


@router.get("/organizations", response_model=list[OrganizationRow])
async def list_organizations(db: AsyncSession = Depends(get_db)):
    return await _rows(db)


@router.post("/organizations", response_model=SchoolCreated, status_code=status.HTTP_201_CREATED)
async def create_organization(data: SchoolCreate, db: AsyncSession = Depends(get_db)):
    try:
        org_id, password = await create_school(
            db, data.name, data.admin_email, data.admin_name, data.trial_months
        )
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e))
    return SchoolCreated(organization=(await _rows(db, org_id))[0], temporary_password=password)


@router.put("/organizations/{organization_id}/subscription", response_model=SubscriptionOut)
async def put_subscription(organization_id: int, data: SubscriptionUpdate, db: AsyncSession = Depends(get_db)):
    await _organization(db, organization_id)
    sub = await subscriptions.get(db, organization_id)
    was_blocked = _blocked(sub)
    if sub is None:
        sub = Subscription(organization_id=organization_id)
        db.add(sub)
    for field, value in data.model_dump().items():
        setattr(sub, field, value)
    await db.commit()
    await _catch_up(db, organization_id, was_blocked)
    return _out(sub)


@router.post("/organizations/{organization_id}/archive", response_model=OrganizationRow)
async def archive_organization(organization_id: int, data: ArchiveRequest, db: AsyncSession = Depends(get_db)):
    """Archivar deja la escuela en solo lectura. No borra datos y se puede deshacer."""
    await _organization(db, organization_id)
    sub = await subscriptions.get(db, organization_id)
    was_blocked = _blocked(sub)
    if sub is None:
        sub = Subscription(organization_id=organization_id, plan="school", status="active", grace_days=7)
        db.add(sub)
    sub.archived_at = datetime.now(timezone.utc) if data.archived else None
    await db.commit()
    await _catch_up(db, organization_id, was_blocked)
    return (await _rows(db, organization_id))[0]


@router.get("/organizations/{organization_id}/payments", response_model=list[PaymentOut])
async def list_payments(organization_id: int, db: AsyncSession = Depends(get_db)):
    await _organization(db, organization_id)
    result = await db.execute(
        select(SubscriptionPayment).where(SubscriptionPayment.organization_id == organization_id)
        .order_by(SubscriptionPayment.paid_at.desc(), SubscriptionPayment.id.desc())
    )
    return result.scalars().all()


@router.post(
    "/organizations/{organization_id}/payments", response_model=PaymentOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_payment(
    organization_id: int,
    data: PaymentCreate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_superadmin),
):
    """Registra un pago manual y extiende la suscripción. Sin `period_to` queda sin vencimiento."""
    await _organization(db, organization_id)
    sub = await subscriptions.get(db, organization_id)
    was_blocked = _blocked(sub)
    if sub is None:
        sub = Subscription(organization_id=organization_id, plan="school", status="trial", grace_days=7)
        db.add(sub)
    unlimited = sub.status == "active" and sub.period_ends_at is None
    if data.period_to is None:
        sub.period_ends_at = None
    elif not unlimited:
        sub.period_ends_at = max(filter(None, (sub.period_ends_at, data.period_to)))
    sub.status = "active"
    if sub.plan == subscriptions.PLAN_FREE:
        sub.plan = "independent_paid"
    payment = SubscriptionPayment(
        organization_id=organization_id, recorded_by=current_teacher.id, **data.model_dump()
    )
    db.add(payment)
    await db.commit()
    await db.refresh(payment)
    await _catch_up(db, organization_id, was_blocked)
    return payment
