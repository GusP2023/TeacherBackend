"""Retención de alumnos y textos de recordatorio."""
import re
from collections import Counter
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.academic import AcademicYear
from app.models.attendance import Attendance, AttendanceStatus
from app.models.class_model import Class, ClassStatus
from app.models.enrollment import Enrollment, EnrollmentStatus
from app.models.instrument import Instrument
from app.models.organization import Organization
from app.models.payment import Payment, PaymentConcept
from app.models.student import Student
from app.models.teacher import Teacher
from app.services.year_report import debtors

# La matrícula de la gestión siguiente suele cobrarse antes de que empiece
_EARLY_DAYS = 60


async def _attended(db: AsyncSession, org_id: int, start: date, end: date) -> set[int]:
    rows = await db.execute(
        select(Enrollment.student_id).distinct()
        .join(Class, Class.enrollment_id == Enrollment.id)
        .join(Attendance, Attendance.class_id == Class.id)
        .join(Teacher, Teacher.id == Enrollment.teacher_id)
        .where(Teacher.organization_id == org_id, Class.date >= start, Class.date <= end,
               Attendance.status.in_([AttendanceStatus.PRESENT, AttendanceStatus.ABSENT]))
    )
    return set(rows.scalars().all())


async def build(db: AsyncSession, org_id: int, year: AcademicYear) -> dict:
    rows = (await db.execute(
        select(Student.name, Instrument.name, Teacher.name, Enrollment.withdrawn_date, Enrollment.withdrawn_reason)
        .select_from(Enrollment)
        .join(Student, Student.id == Enrollment.student_id)
        .join(Instrument, Instrument.id == Enrollment.instrument_id)
        .join(Teacher, Teacher.id == Enrollment.teacher_id)
        .where(Teacher.organization_id == org_id, Enrollment.withdrawn_date >= year.start_date,
               Enrollment.withdrawn_date <= year.end_date)
        .order_by(Enrollment.withdrawn_date)
    )).all()
    withdrawals = [
        {"student": s, "subject": i, "teacher": t, "date": d.isoformat(), "reason": r} for s, i, t, d, r in rows
    ]

    # Suspendidos hoy (es un estado actual, no depende de la gestión elegida)
    paused = (await db.execute(
        select(Student.name, Instrument.name, Teacher.name, Enrollment.suspended_at,
               Enrollment.suspended_until, Enrollment.suspended_reason, Student.phone, Student.tutor_name)
        .select_from(Enrollment)
        .join(Student, Student.id == Enrollment.student_id)
        .join(Instrument, Instrument.id == Enrollment.instrument_id)
        .join(Teacher, Teacher.id == Enrollment.teacher_id)
        .where(Teacher.organization_id == org_id, Enrollment.status == EnrollmentStatus.SUSPENDED)
        .order_by(Enrollment.suspended_at, Student.name)
    )).all()
    suspended = [
        {"student": s, "subject": i, "teacher": t, "since": since.isoformat() if since else None,
         "until": until.isoformat() if until else None, "reason": reason, "phone": phone, "tutor": tutor}
        for s, i, t, since, until, reason, phone, tutor in paused
    ]

    previous = (await db.execute(
        select(AcademicYear).where(AcademicYear.organization_id == org_id, AcademicYear.end_date < year.start_date)
        .order_by(AcademicYear.end_date.desc()).limit(1)
    )).scalars().first()
    not_returned: list[dict] = []
    if previous:
        before = await _attended(db, org_id, previous.start_date, previous.end_date)
        returned = await _attended(db, org_id, year.start_date, year.end_date)
        returned |= set((await db.execute(
            select(Enrollment.student_id).distinct()
            .join(Payment, Payment.enrollment_id == Enrollment.id)
            .join(Teacher, Teacher.id == Enrollment.teacher_id)
            .where(Teacher.organization_id == org_id, Payment.voided_at.is_(None),
                   Payment.concept == PaymentConcept.MATRICULA,
                   Payment.payment_date >= year.start_date - timedelta(days=_EARLY_DAYS),
                   Payment.payment_date <= year.end_date)
        )).scalars().all())
        missing = before - returned
        if missing:
            found = await db.execute(
                select(Student.name, Student.phone, Student.tutor_name).where(Student.id.in_(missing))
                .order_by(Student.name)
            )
            not_returned = [{"student": n, "phone": p, "tutor": t} for n, p, t in found.all()]

    def counts(key) -> list[dict]:
        return [{"label": k, "count": v} for k, v in sorted(Counter(key(w) for w in withdrawals).items())]

    return {
        "year": year.name,
        "previous_year": previous.name if previous else None,
        "withdrawals": withdrawals,
        "by_month": counts(lambda w: w["date"][:7]),
        "by_subject": counts(lambda w: w["subject"]),
        "by_teacher": counts(lambda w: w["teacher"]),
        "not_returned": not_returned,
        "suspended": suspended,
    }


def whatsapp_phone(phone: str | None) -> str | None:
    """Solo dígitos con código de país; un número de 8 dígitos se toma como boliviano."""
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 8:
        return "591" + digits
    return digits if len(digits) >= 10 else None


async def overdue_reminders(db: AsyncSession, org_id: int, today: date) -> list[dict]:
    org = await db.get(Organization, org_id)
    result = []
    for d in await debtors(db, org_id, today):
        greeting = f"Hola {d['tutor']}" if d["tutor"] else "Hola"
        result.append({
            "name": d["name"], "phone": whatsapp_phone(d["phone"]),
            "detail": f"Bs {d['amount']:.2f} vencidos ({d['charges']})",
            "message": f"{greeting}, te escribimos de {org.name}. Queda pendiente Bs {d['amount']:.2f} "
                       f"de {d['name']}, vencido desde el {date.fromisoformat(d['since']):%d/%m/%Y}. ¡Gracias!",
        })
    return result


async def class_reminders(db: AsyncSession, org_id: int, day: date) -> list[dict]:
    org = await db.get(Organization, org_id)
    rows = (await db.execute(
        select(Student.name, Student.phone, Student.tutor_name, Class.time, Instrument.name, Teacher.name)
        .select_from(Class)
        .join(Enrollment, Enrollment.id == Class.enrollment_id)
        .join(Student, Student.id == Enrollment.student_id)
        .join(Instrument, Instrument.id == Enrollment.instrument_id)
        .join(Teacher, Teacher.id == Class.teacher_id)
        .where(Teacher.organization_id == org_id, Class.date == day, Class.status == ClassStatus.SCHEDULED)
        .order_by(Class.time, Student.name)
    )).all()
    return [{
        "name": name, "phone": whatsapp_phone(phone), "detail": f"{at:%H:%M} · {subject} con {teacher}",
        "message": f"{'Hola ' + tutor if tutor else 'Hola'}, te recordamos la clase de {subject} de {name} "
                   f"mañana {day:%d/%m} a las {at:%H:%M} en {org.name}.",
    } for name, phone, tutor, at, subject, teacher in rows]
