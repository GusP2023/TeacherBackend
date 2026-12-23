"""Cierre de gestión, recibos, retención y recordatorios. Se monta bajo /admin."""
from datetime import date, timedelta
from html import escape

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import get_current_teacher, require_permission
from app.models.academic import AcademicYear, AcademicYearStatus
from app.models.office import AcademicYearReport
from app.models.organization import Organization
from app.models.teacher import Teacher
from app.services import email, receipts, retention, year_report
from app.services.academic_calendar import OrgCalendar, load_calendar

router = APIRouter()
closer = require_permission("org.close_academic_year")


def _org(current_teacher: Teacher) -> int:
    if current_teacher.organization_id is None:
        raise HTTPException(status_code=403, detail="Sin organización asociada.")
    return current_teacher.organization_id


async def _year(db: AsyncSession, year_id: int, org_id: int) -> AcademicYear:
    year = await db.get(AcademicYear, year_id)
    if year is None or year.organization_id != org_id:
        raise HTTPException(status_code=404, detail="Gestión no encontrada.")
    return year


async def _report(db: AsyncSession, report_id: int, org_id: int) -> AcademicYearReport:
    report = await db.get(AcademicYearReport, report_id)
    if report is None or report.organization_id != org_id:
        raise HTTPException(status_code=404, detail="Reporte no encontrado.")
    return report


def _pdf(content: bytes, filename: str) -> Response:
    return Response(content, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


async def _render_report(db: AsyncSession, report: AcademicYearReport) -> bytes:
    org = await db.get(Organization, report.organization_id)
    return year_report.render(report.data, (org.profile or {}).get("logo") if org else None)


@router.get("/calendar-days", summary="Feriados y recesos de un rango, para la agenda")
async def calendar_days(
    from_date: date, to_date: date,
    db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(get_current_teacher),
):
    if not 0 <= (to_date - from_date).days <= 62:
        raise HTTPException(status_code=422, detail="El rango debe ser de hasta dos meses.")
    return calendar_marks(await load_calendar(db, _org(current_teacher)), from_date, to_date)


def calendar_marks(calendar: OrgCalendar, from_date: date, to_date: date) -> list[dict]:
    """La misma regla que usa el generador de clases."""
    marks = []
    day = from_date
    while day <= to_date:
        academic_break = calendar.break_for(day)
        if calendar.is_holiday(day):
            marks.append({"date": day, "kind": "holiday", "name": calendar.holidays.get(day) or "Feriado"})
        elif academic_break:
            marks.append({"date": day, "kind": "break", "name": academic_break.name})
        day += timedelta(days=1)
    return marks


@router.get("/closed-years", summary="Gestiones cerradas (para avisar al cobrar)")
async def closed_years(db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(get_current_teacher)):
    rows = (await db.execute(
        select(AcademicYear.name, AcademicYear.start_date, AcademicYear.end_date).where(
            AcademicYear.organization_id == _org(current_teacher), AcademicYear.status == AcademicYearStatus.CLOSED)
    )).all()
    return [{"name": name, "start_date": start, "end_date": end} for name, start, end in rows]


@router.get("/academic-years/{year_id}/close-preview", summary="Qué queda pendiente antes de cerrar")
async def close_preview(year_id: int, db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(closer)):
    org_id = _org(current_teacher)
    return await year_report.build(db, org_id, await _year(db, year_id, org_id))


@router.get("/academic-years/{year_id}/reports", summary="Reportes de cierre guardados")
async def list_reports(year_id: int, db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(closer)):
    org_id = _org(current_teacher)
    await _year(db, year_id, org_id)
    rows = (await db.execute(
        select(AcademicYearReport.id, AcademicYearReport.created_at)
        .where(AcademicYearReport.academic_year_id == year_id, AcademicYearReport.organization_id == org_id)
        .order_by(AcademicYearReport.id.desc())
    )).all()
    return [{"id": i, "created_at": created} for i, created in rows]


@router.post("/academic-years/{year_id}/reports", status_code=201, summary="Generar el reporte de una gestión cerrada")
async def create_report(year_id: int, db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(closer)):
    """Para gestiones cerradas antes de que existieran los reportes."""
    org_id = _org(current_teacher)
    year = await _year(db, year_id, org_id)
    if year.status != AcademicYearStatus.CLOSED:
        raise HTTPException(status_code=409, detail="La gestión todavía no está cerrada.")
    report = AcademicYearReport(organization_id=org_id, academic_year_id=year.id, created_by=current_teacher.id,
                                data=await year_report.build(db, org_id, year))
    db.add(report)
    await db.commit()
    return {"id": report.id}


@router.get("/reports/{report_id}/pdf", summary="Descargar el reporte")
async def report_pdf(report_id: int, db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(closer)):
    report = await _report(db, report_id, _org(current_teacher))
    return _pdf(await _render_report(db, report), f"cierre-{report.id}.pdf")


class SendReport(BaseModel):
    emails: list[EmailStr] = Field(..., min_length=1, max_length=10)


@router.post("/reports/{report_id}/send", summary="Enviar el reporte por correo")
async def send_report(
    report_id: int, data: SendReport,
    db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(closer),
):
    report = await _report(db, report_id, _org(current_teacher))
    if not email.enabled():
        raise HTTPException(status_code=409, detail=email.DISABLED_MESSAGE)
    name = report.data["year"]["name"]
    try:
        await email.send(
            [str(e) for e in data.emails], f"Cierre de {name} - {report.data['organization']}",
            f"<p>Adjunto el reporte de cierre de <b>{escape(name)}</b>.</p>",
            [(f"cierre-{report.id}.pdf", await _render_report(db, report))],
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return {"sent": len(data.emails)}


@router.get("/email-status", summary="Si el envío por correo está disponible")
async def email_status(current_teacher: Teacher = Depends(get_current_teacher)):
    return {"enabled": email.enabled()}


@router.get("/payments/{payment_id}/receipt", summary="Recibo en PDF de un cobro")
async def payment_receipt(
    payment_id: int, db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.view_all")),
):
    result = await receipts.render(db, _org(current_teacher), payment_id)
    if result is None:
        raise HTTPException(status_code=404, detail="Cobro no encontrado.")
    number, content = result
    return _pdf(content, f"recibo-{number:06d}.pdf")


@router.get("/retention", summary="Bajas y alumnos que no volvieron")
async def retention_report(
    year_id: int, db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.access_all_teachers")),
):
    org_id = _org(current_teacher)
    return await retention.build(db, org_id, await _year(db, year_id, org_id))


@router.get("/reminders", summary="Mensajes de WhatsApp listos para enviar")
async def reminders(
    kind: str = Query(..., pattern="^(overdue|classes)$"),
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(get_current_teacher),
):
    permission = "finances.view_all" if kind == "overdue" else "org.access_all_teachers"
    await require_permission(permission)(current_teacher)
    org_id = _org(current_teacher)
    if kind == "overdue":
        return await retention.overdue_reminders(db, org_id, date.today())
    return await retention.class_reminders(db, org_id, date.today() + timedelta(days=1))
