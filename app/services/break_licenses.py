"""
Aplicación de un receso a clases ya generadas: a mano (con vista previa) o sola, cuando se abre
la ventana de anticipación de un receso en modo licencia.
"""
import logging
from datetime import date, datetime, timezone

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.academic import AcademicBreak, AcademicYear, AcademicYearStatus, BreakClassMode
from app.models.attendance import Attendance, AttendanceStatus
from app.models.class_model import Class, ClassStatus, ClassType
from app.models.enrollment import Enrollment, EnrollmentStatus
from app.models.job_run_log import JobRunLog
from app.models.student import Student
from app.models.teacher import Teacher
from app.services import institution, license_service, subscriptions
from app.services.academic_calendar import OrgCalendar, load_calendar

logger = logging.getLogger(__name__)


def classify(
    class_obj: Class, attendance: Attendance | None, enrollment: Enrollment | None,
    item: AcademicBreak, calendar: OrgCalendar, today: date, gives_credit: bool = True,
) -> tuple[str, str]:
    """(acción, motivo) que corresponde a una clase dentro del receso."""
    if attendance is not None:
        if attendance.status == AttendanceStatus.LICENSE:
            return "skip", "Ya tiene licencia"
        return "skip", "Ya tiene asistencia"
    if class_obj.status != ClassStatus.SCHEDULED:
        return "skip", "Cancelada, reprogramada o completada"
    if class_obj.type != ClassType.REGULAR:
        return "manual", "Recuperación o extra: decidir a mano"
    if enrollment is None or enrollment.status != EnrollmentStatus.ACTIVE:
        return "skip", "Inscripción suspendida o retirada"
    if item.break_class_mode == BreakClassMode.LICENSE:
        if calendar.is_holiday(class_obj.date):
            return "skip", "Es feriado: no genera crédito"
        if not calendar.license_open(item, today):
            return "skip", f"Las licencias se crean desde el {calendar.license_opens_on(item):%d/%m/%Y}"
        return "license", "Licencia y +1 crédito" if gives_credit else "Licencia sin crédito"
    if class_obj.date < today:
        return "skip", "Clase pasada"
    return "delete", "Se elimina (receso sin clases)"


async def break_rows(db: AsyncSession, org_id: int, item: AcademicBreak) -> list[tuple]:
    """(clase, asistencia, inscripción, alumno, acción, motivo) del rango del receso."""
    calendar = await load_calendar(db, org_id)
    result = await db.execute(
        select(Class, Attendance, Enrollment, Student.name)
        .join(Teacher, Teacher.id == Class.teacher_id)
        .outerjoin(Attendance, Attendance.class_id == Class.id)
        .outerjoin(Enrollment, Enrollment.id == Class.enrollment_id)
        .outerjoin(Student, Student.id == Enrollment.student_id)
        .where(
            Teacher.organization_id == org_id,
            Class.date >= item.start_date,
            Class.date <= item.end_date,
        )
        .order_by(Class.date, Class.time, Class.id)
    )
    today = date.today()
    gives_credit = (await institution.get_profile(db, org_id))["license_mode"] == "recovery"
    return [
        (cls, att, enr, name, *classify(cls, att, enr, item, calendar, today, gives_credit))
        for cls, att, enr, name in result.all()
    ]


def _marker(item: AcademicBreak) -> str:
    # Incluye las fechas: si el receso cambia, se vuelve a evaluar
    return f"break_licenses:{item.id}:{item.start_date}:{item.end_date}"


async def apply_due_break_licenses(db: AsyncSession, today: date | None = None) -> dict:
    """
    Crea las licencias de los recesos cuya ventana ya abrió. Cada receso se procesa una sola vez
    (así una licencia que la escuela elimina a mano no reaparece); las clases que se generen
    después reciben la suya desde el generador. No toca clases pasadas.
    """
    today = today or date.today()
    breaks = (await db.execute(
        select(AcademicBreak)
        .join(AcademicYear, AcademicYear.id == AcademicBreak.academic_year_id)
        .where(
            AcademicYear.status != AcademicYearStatus.CLOSED,
            AcademicBreak.break_class_mode == BreakClassMode.LICENSE,
            AcademicBreak.end_date >= today,
        )
    )).scalars().all()

    blocked = await subscriptions.read_only_org_ids(db, today)
    breaks = [b for b in breaks if b.organization_id not in blocked]

    stats = {"breaks": 0, "licenses": 0, "errors": []}
    for item_id in [b.id for b in breaks]:
        try:
            # Con varios workers, solo uno procesa cada receso (se libera en el commit/rollback)
            locked = (await db.execute(
                text("SELECT pg_try_advisory_xact_lock(:ns, :id)"), {"ns": 724002, "id": item_id}
            )).scalar()
            if not locked:
                await db.rollback()
                continue
            item = await db.get(AcademicBreak, item_id)
            calendar = await load_calendar(db, item.organization_id)
            if not calendar.license_open(item, today) or await db.get(JobRunLog, _marker(item)):
                continue
            granted = 0
            for cls, _att, enr, _name, action, _reason in await break_rows(db, item.organization_id, item):
                if action == "license" and cls.date >= today:
                    await license_service.grant_break_license(db, cls, enr, item)
                    granted += 1
            db.add(JobRunLog(
                job_name=_marker(item),
                last_run_year_month=today.strftime("%Y-%m"),
                last_run_at=datetime.now(timezone.utc),
            ))
            await db.commit()
            stats["breaks"] += 1
            stats["licenses"] += granted
        except Exception as e:  # un receso con error no frena a los demás
            await db.rollback()
            logger.error(f"apply_due_break_licenses: receso {item_id}: {e}")
            stats["errors"].append(f"Receso {item_id}: {e}")
    return stats
