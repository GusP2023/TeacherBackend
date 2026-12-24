"""
Mensualidad fija del profesor independiente, manejada entera desde la app (no tiene panel).
Usa los mismos cobros y pagos que Finanzas del panel.
"""
from datetime import date
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1 import admin
from app.core.database import get_db
from app.core.security import get_current_teacher
from app.jobs.financial_jobs import generate_billing_periods
from app.models.billing_period import BillingPeriod, BillingPeriodStatus
from app.models.cash_account import CashAccount
from app.models.enrollment import Enrollment, EnrollmentStatus
from app.models.organization import Organization
from app.models.payment import Payment
from app.models.teacher import Teacher
from app.schemas.billing import PaymentCreate, PaymentVoidRequest
from app.services import subscriptions

router = APIRouter()

CASH_ACCOUNT_NAME = "Caja"


class Mode(BaseModel):
    monthly: bool


class Fee(BaseModel):
    fee: Decimal = Field(..., ge=0, decimal_places=2)


class TuitionPayment(BaseModel):
    amount: Decimal = Field(..., gt=0, decimal_places=2)
    method: Literal["efectivo", "transferencia", "tarjeta", "otro"] = "efectivo"
    payment_date: date
    # Lo genera la app: si se corta la conexión y reintenta, no se cobra dos veces
    request_id: str = Field(..., min_length=8, max_length=36)


async def _available(db: AsyncSession, teacher) -> bool:
    """Solo para quien administra su propia cuenta: independiente, sin escuela detrás."""
    if teacher.organization_id is None or teacher.role != "org_admin":
        return False
    sub = await subscriptions.get(db, teacher.organization_id)
    if sub is not None:
        return sub.plan != subscriptions.PLAN_SCHOOL
    # Cuentas anteriores a las suscripciones: independiente = está solo
    members = (await db.execute(
        select(func.count()).select_from(Teacher)
        .where(Teacher.organization_id == teacher.organization_id, Teacher.active.is_(True))
    )).scalar_one()
    return members == 1


async def _independent(
    db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(get_current_teacher)
) -> Teacher:
    if not await _available(db, current_teacher):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Las mensualidades desde la app son para profesores independientes.")
    return current_teacher


async def _monthly(db: AsyncSession, org_id: int) -> bool:
    """Elegido a propósito: el valor por defecto del perfil no cuenta (hasta elegirlo se cobra por clase)."""
    org = await db.get(Organization, org_id)
    return bool(org and (org.profile or {}).get("charges_monthly_fee") is True)


async def _enrollment(db: AsyncSession, enrollment_id: int, org_id: int) -> Enrollment:
    found = (await db.execute(
        select(Enrollment).join(Teacher, Teacher.id == Enrollment.teacher_id)
        .where(Enrollment.id == enrollment_id, Teacher.organization_id == org_id)
    )).scalars().first()
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Inscripción no encontrada.")
    return found


@router.get("/status", summary="Si puedo cobrar mensualidad desde la app y si está activada")
async def get_status(db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(get_current_teacher)):
    available = await _available(db, current_teacher)
    return {"available": available,
            "monthly": available and await _monthly(db, current_teacher.organization_id)}


@router.put("/mode", summary="Elegir cómo cobro")
async def set_mode(data: Mode, db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(_independent)):
    org = await db.get(Organization, current_teacher.organization_id)
    org.profile = {**(org.profile or {}), "charges_monthly_fee": data.monthly}
    await db.commit()
    return {"available": True, "monthly": data.monthly}


@router.get("", summary="Mensualidades de un mes")
async def month_fees(
    year: int, month: int,
    db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(_independent),
):
    if not (1 <= month <= 12 and 2000 <= year <= 2100):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Mes inválido.")
    org_id = current_teacher.organization_id
    today = date.today()
    # Solo el mes en curso: generar meses pasados inventaría deudas
    if (year, month) == (today.year, today.month) and await _monthly(db, org_id):
        await generate_billing_periods(db, target_date=date(year, month, 1), organization_id=org_id)

    enrollments = (await db.execute(
        select(Enrollment).join(Teacher, Teacher.id == Enrollment.teacher_id).where(Teacher.organization_id == org_id)
    )).scalars().all()
    ids = [e.id for e in enrollments]
    periods = {
        p.enrollment_id: p for p in (await db.execute(
            select(BillingPeriod).where(
                BillingPeriod.enrollment_id.in_(ids), BillingPeriod.period_year == year,
                BillingPeriod.period_month == month, BillingPeriod.charge_type == "cuota",
            )
        )).scalars().all()
    }
    payments: dict[int, list[Payment]] = {}
    for payment in (await db.execute(
        select(Payment).where(
            Payment.billing_period_id.in_([p.id for p in periods.values()]), Payment.voided_at.is_(None)
        ).order_by(Payment.id)
    )).scalars().all():
        payments.setdefault(payment.billing_period_id, []).append(payment)

    rows = []
    for enrollment in enrollments:
        period = periods.get(enrollment.id)
        if period is not None and (period.final_amount <= 0 or period.status == BillingPeriodStatus.WAIVED):
            period = None
        active = enrollment.status == EnrollmentStatus.ACTIVE
        if period is None and not active:
            continue
        paid_list = payments.get(period.id, []) if period else []
        rows.append({
            "enrollment_id": enrollment.id,
            "student_name": enrollment.student.name,
            "tutor_name": enrollment.student.tutor_name,
            "phone": enrollment.student.phone,
            "subject": enrollment.instrument.name if enrollment.instrument else None,
            "fee": float(enrollment.base_monthly_fee or 0),
            "period_id": period.id if period else None,
            "amount": float(period.final_amount) if period else 0,
            "paid": float(sum((p.amount for p in paid_list), Decimal("0"))),
            "payments": [{"id": p.id, "amount": float(p.amount), "date": p.payment_date,
                          "method": getattr(p.payment_method, "value", p.payment_method)} for p in paid_list],
        })
    rows.sort(key=lambda r: r["student_name"].lower())
    return {"monthly": await _monthly(db, org_id), "rows": rows}


@router.put("/enrollments/{enrollment_id}/fee", summary="Cambiar la cuota de un alumno")
async def set_fee(
    enrollment_id: int, data: Fee,
    db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(_independent),
):
    org_id = current_teacher.organization_id
    enrollment = await _enrollment(db, enrollment_id, org_id)
    enrollment.base_monthly_fee = data.fee
    today = date.today()
    # La cuota del mes en curso se ajusta solo si todavía no pagó nada de ella
    period = (await db.execute(
        select(BillingPeriod).where(
            BillingPeriod.enrollment_id == enrollment.id, BillingPeriod.period_year == today.year,
            BillingPeriod.period_month == today.month, BillingPeriod.charge_type == "cuota",
        )
    )).scalars().first()
    if period is not None and period.status == BillingPeriodStatus.PENDING:
        discount = min(period.discount_applied or Decimal("0"), data.fee)
        period.base_amount, period.discount_applied, period.final_amount = data.fee, discount, data.fee - discount
    await db.commit()
    return {"fee": float(data.fee)}


async def _cash_account(db: AsyncSession, org_id: int) -> CashAccount:
    account = (await db.execute(
        select(CashAccount).where(CashAccount.organization_id == org_id, CashAccount.active.is_(True))
        .order_by(CashAccount.id)
    )).scalars().first()
    if account is None:
        account = CashAccount(organization_id=org_id, name=CASH_ACCOUNT_NAME, opening_balance=Decimal("0"), active=True)
        db.add(account)
        await db.flush()
    return account


@router.post("/periods/{period_id}/payments", status_code=status.HTTP_201_CREATED, summary="Registrar un pago")
async def pay(
    period_id: int, data: TuitionPayment,
    db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(_independent),
):
    org_id = current_teacher.organization_id
    # Bloquea el período: dos toques seguidos no pasan el control de abajo a la vez
    period = (await db.execute(
        select(BillingPeriod).where(BillingPeriod.id == period_id).with_for_update()
    )).scalars().first()
    if period is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Cobro no encontrado.")
    await _enrollment(db, period.enrollment_id, org_id)

    repeated = (await db.execute(
        select(Payment.id).where(Payment.billing_period_id == period.id, Payment.payment_batch_id == data.request_id)
    )).scalars().first()
    if repeated:
        return {"payment_id": repeated}

    paid = (await db.execute(
        select(func.coalesce(func.sum(Payment.amount), 0))
        .where(Payment.billing_period_id == period.id, Payment.voided_at.is_(None))
    )).scalar_one()
    pending = period.final_amount - Decimal(str(paid))
    if data.amount > pending:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Debe solo {max(pending, Decimal('0'))}.")

    account = await _cash_account(db, org_id)
    result = await admin.create_payment(
        PaymentCreate(
            enrollment_id=period.enrollment_id, billing_period_id=period.id, amount=data.amount,
            concept="cuota", payment_date=data.payment_date, payment_method=data.method,
            account_id=account.id, batch_id=data.request_id,
        ),
        db=db, current_teacher=current_teacher,
    )
    return {"payment_id": result.id}


@router.post("/payments/{payment_id}/void", summary="Anular un pago cargado por error")
async def void(payment_id: int, db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(_independent)):
    await admin.void_payment(
        payment_id=payment_id, body=PaymentVoidRequest(reason="Anulado desde la app"),
        db=db, current_teacher=current_teacher,
    )
    return {"voided": True}
