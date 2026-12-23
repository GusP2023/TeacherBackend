"""Recibos de cobro numerados por escuela. No son factura fiscal."""
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enrollment import Enrollment
from app.models.instrument import Instrument
from app.models.office import Receipt
from app.models.organization import Organization
from app.models.payment import Payment
from app.models.student import Student
from app.models.teacher import Teacher
from app.services.pdf import Document, money

_CONCEPTS = {"monthly": "Mensualidad", "enrollment": "Matrícula", "extra": "Extra"}
_METHODS = {"cash": "Efectivo", "transfer": "Transferencia", "qr": "QR", "card": "Tarjeta"}


def _value(item) -> str:
    return getattr(item, "value", item) or ""


async def payments_of(db: AsyncSession, org_id: int, payment_id: int) -> list[tuple]:
    """El cobro y, si fue combinado, los de su mismo lote: (pago, alumno, materia)."""
    base = (
        select(Payment, Student.name, Instrument.name)
        .join(Enrollment, Enrollment.id == Payment.enrollment_id)
        .join(Student, Student.id == Enrollment.student_id)
        .join(Instrument, Instrument.id == Enrollment.instrument_id)
        .join(Teacher, Teacher.id == Enrollment.teacher_id)
        .where(Teacher.organization_id == org_id)
        .order_by(Payment.id)
    )
    first = (await db.execute(base.where(Payment.id == payment_id))).first()
    if first is None:
        return []
    batch = first[0].payment_batch_id
    if not batch:
        return [first]
    return (await db.execute(base.where(Payment.payment_batch_id == batch))).all()


async def number_for(db: AsyncSession, org_id: int, payment_id: int) -> int:
    """El número ya asignado, o el siguiente. Hace commit."""
    existing = (await db.execute(select(Receipt).where(Receipt.payment_id == payment_id))).scalar_one_or_none()
    if existing:
        return existing.number
    # Uno a la vez por escuela, para no repetir números
    await db.execute(text("SELECT pg_advisory_xact_lock(:ns, :org)"), {"ns": 724003, "org": org_id})
    existing = (await db.execute(select(Receipt).where(Receipt.payment_id == payment_id))).scalar_one_or_none()
    if existing:
        return existing.number
    last = (await db.execute(
        select(func.max(Receipt.number)).where(Receipt.organization_id == org_id)
    )).scalar_one_or_none() or 0
    db.add(Receipt(organization_id=org_id, payment_id=payment_id, number=last + 1))
    await db.commit()
    return last + 1


async def render(db: AsyncSession, org_id: int, payment_id: int) -> tuple[int, bytes] | None:
    rows = await payments_of(db, org_id, payment_id)
    if not rows:
        return None
    number = await number_for(db, org_id, rows[0][0].id)
    org = await db.get(Organization, org_id)
    payment, student = rows[0][0], rows[0][1]
    voided = all(p.voided_at for p, _s, _i in rows)
    doc = Document(
        org.name, f"Recibo N° {number:06d}" + (" - ANULADO" if voided else ""),
        f"Fecha de pago: {payment.payment_date:%d/%m/%Y}", (org.profile or {}).get("logo"),
    )
    doc.section("Recibimos de")
    doc.paragraph(student)
    doc.section("Detalle")
    doc.grid(
        ["Concepto", "Materia", "Forma de pago", "Monto"],
        [[_CONCEPTS.get(_value(p.concept), _value(p.concept)) + (" (anulado)" if p.voided_at and not voided else ""),
          subject, _METHODS.get(_value(p.payment_method), _value(p.payment_method)), money(p.amount)]
         for p, _s, subject in rows],
        [60, 50, 35, 35],
    )
    doc.ln(3)
    doc.pairs([("Total", money(sum(float(p.amount) for p, _s, _i in rows if voided or not p.voided_at)))])
    doc.ln(12)
    doc.paragraph("Este recibo no es una factura fiscal.")
    return number, doc.render()
