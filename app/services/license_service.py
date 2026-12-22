"""
Licencias y sus créditos. Ninguna función hace commit; el crédito pasa siempre por credit_service.

Una licencia "automática" es la que genera un receso en modo `license`
(`attendances.academic_break_id` no nulo).
"""
from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.academic import AcademicBreak
from app.models.attendance import Attendance, AttendanceStatus
from app.models.class_model import Class, ClassStatus
from app.models.credit_transaction import (
    CreditTransaction, CreditTransactionReferenceType, CreditTransactionSource,
)
from app.models.enrollment import Enrollment
from app.services import credit_service


async def add_license_credit(
    db: AsyncSession, attendance_id: int, enrollment: Enrollment, note: str | None = None
) -> None:
    await credit_service.apply(
        db=db,
        enrollment=enrollment,
        amount=1,
        source_type=CreditTransactionSource.LICENSE,
        reference_id=attendance_id,
        reference_type=CreditTransactionReferenceType.ATTENDANCE,
        note=note,
    )


async def grant_break_license(
    db: AsyncSession, class_obj: Class, enrollment: Enrollment, academic_break: AcademicBreak
) -> None:
    """Registra la licencia de un receso sobre una clase sin asistencia y otorga el crédito."""
    note = f"Receso: {academic_break.name}"
    attendance = Attendance(
        class_id=class_obj.id,
        status=AttendanceStatus.LICENSE,
        notes=note,
        academic_break_id=academic_break.id,
    )
    db.add(attendance)
    class_obj.status = ClassStatus.COMPLETED
    await db.flush()
    await add_license_credit(db, attendance.id, enrollment, note)


async def revert_break_licenses(
    db: AsyncSession, enrollment_id: int, from_date: date, schedule_id: int | None = None
) -> int:
    """
    Deshace las licencias automáticas desde `from_date` (al suspender, retirar o quitar un horario):
    revoca el crédito y devuelve la clase a `scheduled`. Las que ya tienen el crédito usado quedan.
    Devuelve cuántas revirtió.
    """
    query = (
        select(Attendance, Class)
        .join(Class, Class.id == Attendance.class_id)
        .where(
            Class.enrollment_id == enrollment_id,
            Class.date >= from_date,
            Attendance.status == AttendanceStatus.LICENSE,
            Attendance.academic_break_id.is_not(None),
        )
        .order_by(Class.date)
    )
    if schedule_id is not None:
        query = query.where(Class.schedule_id == schedule_id)
    rows = (await db.execute(query)).all()
    if not rows:
        return 0

    enrollment = (await db.execute(
        select(Enrollment).where(Enrollment.id == enrollment_id)
    )).scalar_one_or_none()
    if enrollment is None:
        return 0

    reverted = 0
    for attendance, class_obj in rows:
        license_tx = (await db.execute(
            select(CreditTransaction).where(
                CreditTransaction.enrollment_id == enrollment_id,
                CreditTransaction.source_type == CreditTransactionSource.LICENSE,
                CreditTransaction.reference_id == attendance.id,
            ).limit(1)
        )).scalars().first()
        used = license_tx is not None and (await db.execute(
            select(CreditTransaction.id).where(
                CreditTransaction.consumed_credit_tx_id == license_tx.id
            ).limit(1)
        )).scalars().first() is not None
        if used or enrollment.credits < 1:
            continue

        await credit_service.apply(
            db=db,
            enrollment=enrollment,
            amount=-1,
            source_type=CreditTransactionSource.LICENSE_REVERSAL,
            reference_id=attendance.id,
            reference_type=CreditTransactionReferenceType.ATTENDANCE,
        )
        await db.delete(attendance)
        class_obj.status = ClassStatus.SCHEDULED
        await db.flush()
        await db.refresh(class_obj, ["attendance"])
        reverted += 1
    return reverted
