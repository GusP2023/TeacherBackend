"""
Licencias y sus créditos. Ninguna función hace commit; el crédito pasa siempre por credit_service.

Una licencia "automática" es la que genera un receso en modo `license`
(`attendances.academic_break_id` no nulo).
"""
from datetime import date

from sqlalchemy import and_, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.academic import AcademicBreak
from app.models.attendance import Attendance, AttendanceStatus
from app.models.class_model import Class, ClassStatus
from app.models.credit_transaction import (
    CreditTransaction, CreditTransactionReferenceType, CreditTransactionSource,
)
from app.models.enrollment import Enrollment
from app.models.teacher import Teacher
from app.services import credit_service, institution


async def policy(db: AsyncSession, enrollment: Enrollment) -> dict:
    """Perfil de la escuela de la inscripción (define qué hace una licencia)."""
    org_id = (await db.execute(
        select(Teacher.organization_id).where(Teacher.id == enrollment.teacher_id)
    )).scalar_one_or_none()
    return await institution.get_profile(db, org_id)


async def ensure_license_allowed(db: AsyncSession, enrollment: Enrollment) -> None:
    """Se llama antes de que una persona marque una licencia."""
    if (await policy(db, enrollment))["license_mode"] == "none":
        raise ValueError("Esta escuela no usa licencias: marcá presente o ausente")


def payable_clause(license_pays_teacher: bool):
    """
    Asistencias que cuentan para pagar al profesor. Una licencia cuenta solo si la escuela lo
    paga, no dio crédito (si lo dio, se paga la recuperación) y no viene de un receso.
    """
    base = Attendance.status.in_([AttendanceStatus.PRESENT, AttendanceStatus.ABSENT])
    if not license_pays_teacher:
        return base

    def granted(condition):
        return exists().where(
            CreditTransaction.reference_id == Attendance.id,
            CreditTransaction.reference_type == CreditTransactionReferenceType.ATTENDANCE,
            CreditTransaction.source_type == CreditTransactionSource.LICENSE,
            condition,
        ).correlate(Attendance)

    return or_(base, and_(
        Attendance.status == AttendanceStatus.LICENSE,
        Attendance.academic_break_id.is_(None),
        granted(CreditTransaction.amount == 0),
        ~granted(CreditTransaction.amount > 0),
    ))


async def _license_tx(db: AsyncSession, attendance_id: int, enrollment_id: int) -> CreditTransaction | None:
    return (await db.execute(
        select(CreditTransaction).where(
            CreditTransaction.enrollment_id == enrollment_id,
            CreditTransaction.source_type == CreditTransactionSource.LICENSE,
            CreditTransaction.reference_id == attendance_id,
        ).order_by(CreditTransaction.id.desc()).limit(1)
    )).scalars().first()


async def revert_license_credit(db: AsyncSession, attendance_id: int, enrollment: Enrollment):
    """
    Deshace exactamente lo que dio la licencia (1 o 0), sin importar el modo actual de la
    escuela. Las licencias anteriores al libro de créditos dieron 1.
    """
    tx = await _license_tx(db, attendance_id, enrollment.id)
    return await credit_service.apply(
        db=db,
        enrollment=enrollment,
        amount=-tx.amount if tx else -1,
        source_type=CreditTransactionSource.LICENSE_REVERSAL,
        reference_id=attendance_id,
        reference_type=CreditTransactionReferenceType.ATTENDANCE,
    )


async def add_license_credit(
    db: AsyncSession, attendance_id: int, enrollment: Enrollment, note: str | None = None
) -> None:
    # Sin recuperación se anota con monto 0, para saber después que no hay nada que descontar
    credit = 1 if (await policy(db, enrollment))["license_mode"] == "recovery" else 0
    await credit_service.apply(
        db=db,
        enrollment=enrollment,
        amount=credit,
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
        license_tx = await _license_tx(db, attendance.id, enrollment_id)
        given = license_tx.amount if license_tx else 1
        used = license_tx is not None and given and (await db.execute(
            select(CreditTransaction.id).where(
                CreditTransaction.consumed_credit_tx_id == license_tx.id
            ).limit(1)
        )).scalars().first() is not None
        if used or enrollment.credits < given:
            continue

        await revert_license_credit(db, attendance.id, enrollment)
        await db.delete(attendance)
        class_obj.status = ClassStatus.SCHEDULED
        await db.flush()
        await db.refresh(class_obj, ["attendance"])
        reverted += 1
    return reverted
