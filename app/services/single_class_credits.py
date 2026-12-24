"""
Créditos de las clases sueltas pagadas. Solo en escuelas cuyas licencias dan crédito
(`license_mode == "recovery"`). No hace commit.

Se crea un registro de +1 por clase: cada registro puede consumirlo una sola recuperación.
"""
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.billing_period import BillingPeriod, BillingPeriodStatus
from app.models.credit_transaction import (
    CreditTransaction, CreditTransactionReferenceType, CreditTransactionSource,
)
from app.models.enrollment import Enrollment
from app.services import credit_service, license_service

_SOURCES = (
    CreditTransactionSource.CLASE_SUELTA_PAYMENT,
    CreditTransactionSource.CLASE_SUELTA_PAYMENT_REVERTED,
)


async def sync(db: AsyncSession, bp: BillingPeriod) -> None:
    """Deja otorgados los créditos que corresponden al estado actual del cobro."""
    if bp.charge_type != "clase_suelta" or not bp.quantity:
        return
    enrollment = await db.get(Enrollment, bp.enrollment_id)
    if enrollment is None:
        return
    granted = int((await db.execute(
        select(func.coalesce(func.sum(CreditTransaction.amount), 0)).where(
            CreditTransaction.enrollment_id == bp.enrollment_id,
            CreditTransaction.source_type.in_(_SOURCES),
            CreditTransaction.reference_type == CreditTransactionReferenceType.BILLING_PERIOD,
            CreditTransaction.reference_id == bp.id,
        )
    )).scalar_one())

    paid = bp.status == BillingPeriodStatus.PAID
    if paid and granted < bp.quantity:
        if (await license_service.policy(db, enrollment))["license_mode"] != "recovery":
            return
        for _ in range(bp.quantity - granted):
            await credit_service.apply(
                db, enrollment, 1, CreditTransactionSource.CLASE_SUELTA_PAYMENT,
                reference_id=bp.id, reference_type=CreditTransactionReferenceType.BILLING_PERIOD,
            )
    elif not paid and granted > 0:
        # Lo que ya se usó en recuperaciones no puede dejar el saldo en negativo
        amount = min(granted, enrollment.credits)
        if amount:
            await credit_service.apply(
                db, enrollment, -amount, CreditTransactionSource.CLASE_SUELTA_PAYMENT_REVERTED,
                reference_id=bp.id, reference_type=CreditTransactionReferenceType.BILLING_PERIOD,
            )
