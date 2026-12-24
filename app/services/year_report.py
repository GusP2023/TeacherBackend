"""Datos y PDF del cierre de una gestión."""
from datetime import date

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.academic import AcademicYear
from app.models.attendance import Attendance, AttendanceStatus
from app.models.billing_period import BillingPeriod, BillingPeriodStatus
from app.models.class_model import Class, ClassStatus, ClassType
from app.models.enrollment import Enrollment, EnrollmentStatus
from app.models.expense import Expense, ExpenseStatus
from app.models.organization import Organization
from app.models.payment import Payment
from app.models.personnel_payment import PersonnelPayment, PersonnelPaymentStatus
from app.models.student import Student
from app.models.teacher import Teacher
from app.services.pdf import Document, money


def covered_date(period_year: int | None, period_month: int | None, due_date: date) -> date:
    """La fecha que ubica un cobro en una gestión: su mes, o el vencimiento si no tiene mes."""
    return date(period_year, period_month, 1) if period_year and period_month else due_date


async def debtors(db: AsyncSession, org_id: int, until: date, covered_until: date | None = None) -> list[dict]:
    """Alumnos con cobros vencidos hasta `until`, con lo que falta pagar."""
    paid = (
        select(Payment.billing_period_id, func.sum(Payment.amount).label("paid"))
        .where(Payment.voided_at.is_(None))
        .group_by(Payment.billing_period_id)
        .subquery()
    )
    rows = (await db.execute(
        select(Student.id, Student.name, Student.phone, Student.tutor_name, BillingPeriod.due_date,
               BillingPeriod.final_amount, func.coalesce(paid.c.paid, 0),
               BillingPeriod.period_year, BillingPeriod.period_month)
        .join(Enrollment, Enrollment.id == BillingPeriod.enrollment_id)
        .join(Student, Student.id == Enrollment.student_id)
        .join(Teacher, Teacher.id == Enrollment.teacher_id)
        .outerjoin(paid, paid.c.billing_period_id == BillingPeriod.id)
        .where(
            Teacher.organization_id == org_id,
            BillingPeriod.status != BillingPeriodStatus.WAIVED,
            BillingPeriod.due_date < until,
        )
    )).all()
    found: dict[int, dict] = {}
    for student_id, name, phone, tutor, due, amount, already, year, month in rows:
        if covered_until and covered_date(year, month, due) > covered_until:
            continue
        owed = float(amount) - float(already)
        if owed <= 0.005:
            continue
        entry = found.setdefault(student_id, {
            "student_id": student_id, "name": name, "phone": phone, "tutor": tutor,
            "amount": 0.0, "charges": 0, "since": due.isoformat(),
        })
        entry["amount"] = round(entry["amount"] + owed, 2)
        entry["charges"] += 1
        entry["since"] = min(entry["since"], due.isoformat())
    return sorted(found.values(), key=lambda e: e["name"])


async def build(db: AsyncSession, org_id: int, year: AcademicYear) -> dict:
    """Foto completa de la gestión, serializable."""
    start, end = year.start_date, year.end_date
    today = date.today()
    org = await db.get(Organization, org_id)

    enrollments = (await db.execute(
        select(Enrollment.student_id, Enrollment.status, Enrollment.enrolled_date, Enrollment.withdrawn_date,
               Enrollment.credits, Student.name)
        .join(Student, Student.id == Enrollment.student_id)
        .join(Teacher, Teacher.id == Enrollment.teacher_id)
        .where(Teacher.organization_id == org_id, Enrollment.enrolled_date <= end)
    )).all()
    active = {e.student_id for e in enrollments if e.status == EnrollmentStatus.ACTIVE}
    first_enrollment: dict[int, date] = {}
    for e in enrollments:
        first_enrollment[e.student_id] = min(e.enrolled_date, first_enrollment.get(e.student_id, e.enrolled_date))
    suspended = {e.student_id for e in enrollments if e.status == EnrollmentStatus.SUSPENDED} - active
    withdrawn = {
        e.student_id for e in enrollments if e.withdrawn_date and start <= e.withdrawn_date <= end
    } - active - suspended

    classes = {"dictated": 0, "absent": 0, "licenses": 0, "break_licenses": 0, "recoveries": 0, "unmarked": 0}
    rows = await db.execute(
        select(Class.type, Class.status, Class.date, Attendance.status, Attendance.academic_break_id)
        .join(Teacher, Teacher.id == Class.teacher_id)
        .outerjoin(Attendance, Attendance.class_id == Class.id)
        .where(Teacher.organization_id == org_id, Class.date >= start, Class.date <= end)
    )
    for class_type, class_status, day, attendance, break_id in rows.all():
        if attendance is None:
            if class_status == ClassStatus.SCHEDULED and day < today:
                classes["unmarked"] += 1
        elif attendance == AttendanceStatus.LICENSE:
            classes["break_licenses" if break_id else "licenses"] += 1
        else:
            classes["dictated" if attendance == AttendanceStatus.PRESENT else "absent"] += 1
            if class_type == ClassType.RECOVERY:
                classes["recoveries"] += 1

    async def total(query) -> float:
        return float((await db.execute(query)).scalar_one() or 0)

    belongs = (BillingPeriod.period_year, BillingPeriod.period_month, BillingPeriod.due_date)
    charges = (await db.execute(
        select(*belongs, BillingPeriod.final_amount)
        .join(Enrollment, Enrollment.id == BillingPeriod.enrollment_id)
        .join(Teacher, Teacher.id == Enrollment.teacher_id)
        .where(Teacher.organization_id == org_id, BillingPeriod.status != BillingPeriodStatus.WAIVED)
    )).all()
    charged = sum(float(amount) for y, m, due, amount in charges if start <= covered_date(y, m, due) <= end)
    # Lo cobrado va a la gestión de lo que se cobra, aunque se haya pagado antes o después
    payments = (await db.execute(
        select(*belongs, Payment.payment_date, Payment.amount)
        .select_from(Payment)
        .join(Enrollment, Enrollment.id == Payment.enrollment_id)
        .join(Teacher, Teacher.id == Enrollment.teacher_id)
        .outerjoin(BillingPeriod, BillingPeriod.id == Payment.billing_period_id)
        .where(Teacher.organization_id == org_id, Payment.voided_at.is_(None))
    )).all()
    collected = sum(
        float(amount) for y, m, due, paid_on, amount in payments
        if start <= (covered_date(y, m, due) if due else paid_on) <= end
    )
    expenses = await total(
        select(func.sum(Expense.amount)).where(
            Expense.organization_id == org_id, Expense.status == ExpenseStatus.PAID,
            Expense.expense_date >= start, Expense.expense_date <= end)
    )
    payroll_query = (
        select(Teacher.name, PersonnelPayment.status, PersonnelPayment.amount_calculated, PersonnelPayment.adjustment)
        .join(Teacher, Teacher.id == PersonnelPayment.teacher_id)
        .where(Teacher.organization_id == org_id, PersonnelPayment.period_from >= start,
               PersonnelPayment.period_from <= end)
    )
    payroll, unpaid_staff = 0.0, []
    for name, status, amount, adjustment in (await db.execute(payroll_query)).all():
        value = float(amount or 0) + float(adjustment or 0)
        if status == PersonnelPaymentStatus.PAID:
            payroll += value
        else:
            unpaid_staff.append({"name": name, "amount": round(value, 2)})

    credits: dict[str, int] = {}
    for e in enrollments:
        if e.credits > 0:
            credits[e.name] = credits.get(e.name, 0) + e.credits

    return {
        "organization": org.name if org else "",
        "year": {"name": year.name, "start": start.isoformat(), "end": end.isoformat()},
        "generated_on": today.isoformat(),
        "students": {
            "active": len(active),
            "new": sum(1 for d in first_enrollment.values() if start <= d <= end),
            "suspended": len(suspended),
            "withdrawn": len(withdrawn),
        },
        "classes": classes,
        "money": {
            "charged": round(charged, 2), "collected": round(collected, 2), "expenses": round(expenses, 2),
            "payroll": round(payroll, 2), "balance": round(collected - expenses - payroll, 2),
        },
        "pending": {
            "debtors": await debtors(db, org_id, min(end, today), covered_until=end),
            "unpaid_staff": unpaid_staff,
            "credits": [{"name": n, "credits": c} for n, c in sorted(credits.items())],
        },
    }


def _day(value: str) -> str:
    return date.fromisoformat(value).strftime("%d/%m/%Y")


def render(data: dict, logo: str | None = None) -> bytes:
    year, students, classes, cash, pending = (
        data["year"], data["students"], data["classes"], data["money"], data["pending"]
    )
    doc = Document(
        data["organization"], f"Cierre de {year['name']}",
        f"Del {_day(year['start'])} al {_day(year['end'])}. Datos al {_day(data['generated_on'])}.", logo,
    )
    doc.section("Alumnos")
    doc.pairs([("Activos", students["active"]), ("Nuevos en la gestión", students["new"]),
               ("Suspendidos", students["suspended"]), ("Retirados", students["withdrawn"])])
    doc.section("Clases")
    doc.pairs([("Dictadas", classes["dictated"]), ("Faltas del alumno", classes["absent"]),
               ("Licencias pedidas", classes["licenses"]), ("Licencias por receso", classes["break_licenses"]),
               ("Recuperaciones tomadas", classes["recoveries"]), ("Sin marcar", classes["unmarked"])])
    doc.section("Dinero")
    doc.pairs([("Cargado a alumnos", money(cash["charged"])), ("Cobrado", money(cash["collected"])),
               ("Gastos pagados", money(cash["expenses"])), ("Pagos a profesores", money(cash["payroll"])),
               ("Saldo (cobrado - gastos - profesores)", money(cash["balance"]))])
    doc.section("Deudas de alumnos")
    doc.grid(["Alumno", "Cobros", "Desde", "Debe"],
             [[d["name"], d["charges"], _day(d["since"]), money(d["amount"])] for d in pending["debtors"]],
             [90, 20, 35, 35], empty="Nadie debe.")
    doc.section("Pagos pendientes a profesores")
    doc.grid(["Profesor", "Monto"], [[p["name"], money(p["amount"])] for p in pending["unpaid_staff"]],
             [120, 60], empty="No hay liquidaciones pendientes.")
    doc.section("Créditos sin usar")
    doc.grid(["Alumno", "Créditos"], [[c["name"], c["credits"]] for c in pending["credits"]],
             [150, 30], empty="Nadie tiene créditos pendientes.")
    return doc.render()
