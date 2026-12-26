"""
Gestión académica (montado bajo /admin): gestiones, recesos y feriados propios.

Todo se filtra por `organization_id`; un recurso de otra organización responde 404.
Todavía no está conectado al generador de clases ni a los cobros.
"""
from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.office import AcademicYearReport
from app.services import holiday_sync, year_report
from app.core.database import get_db
from app.core.security import require_permission
from app.models.academic import (
    AcademicBreak, AcademicHoliday, AcademicYear, AcademicYearStatus, HolidayScope, HolidayTemplate,
)
from app.models.attendance import Attendance, AttendanceStatus
from app.models.organization import Organization
from app.models.teacher import Teacher
from app.services import license_service
from app.services.break_licenses import break_rows
from app.api.v1.websocket import notify_data_change
from app.schemas.academic import (
    AcademicBreakCreate, AcademicBreakResponse, AcademicBreakUpdate,
    AcademicHolidayCreate, AcademicHolidayResponse, AcademicHolidayUpdate,
    AcademicSettings, BreakApplyPreview, BreakApplyRequest, BreakApplyResult, AcademicYearCreate, AcademicYearResponse, AcademicYearUpdate,
    NationalHolidaysCopyRequest, NationalHolidaysCopyResponse,
)

router = APIRouter()

PERMISSION = "org.manage_academic_years"

# ── Helpers ──────────────────────────────────────────────────────────────────

def _org_id(current_teacher: Teacher) -> int:
    # Un independiente resuelve todos los permisos, por eso se exige organización
    if current_teacher.organization_id is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Tu cuenta no está asociada a ninguna organización.")
    return current_teacher.organization_id


def _conflict(detail: str) -> HTTPException:
    return HTTPException(status.HTTP_409_CONFLICT, detail)


def _unprocessable(detail: Any) -> HTTPException:
    return HTTPException(422, detail)


async def _commit(db: AsyncSession, conflict_detail: str) -> None:
    """Commit que traduce las restricciones únicas (carreras) a 409."""
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise _conflict(conflict_detail)


async def _get_owned(db: AsyncSession, model: Any, obj_id: int, org_id: int, detail: str) -> Any:
    result = await db.execute(select(model).where(model.id == obj_id, model.organization_id == org_id))
    obj = result.scalar_one_or_none()
    if obj is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail)
    return obj


async def _get_year(db: AsyncSession, year_id: int, org_id: int) -> AcademicYear:
    return await _get_owned(db, AcademicYear, year_id, org_id, "Gestión no encontrada en tu organización.")


def _ensure_not_closed(year: AcademicYear) -> None:
    if year.status == AcademicYearStatus.CLOSED:
        raise _conflict("La gestión está cerrada. Reábrela para modificarla.")


def _validate_settings(base: dict[str, Any], changes: dict[str, Any] | None) -> dict[str, Any]:
    try:
        merged = AcademicSettings.model_validate({**base, **(changes or {})})
    except ValidationError as exc:
        raise _unprocessable([{"loc": list(e["loc"]), "msg": e["msg"]} for e in exc.errors()])
    return merged.model_dump(mode="json")


async def _apply_enrollment_fee(db: AsyncSession, org_id: int, changes: dict[str, Any] | None) -> None:
    """
    «Se cobra matrícula» es un solo dato: el del perfil de la institución, que leen el panel y la app.
    La casilla de la gestión lo escribe solo cuando viene en el pedido (sin commit).
    """
    if not changes or "annual_fee_enabled" not in changes:
        return
    org = await db.get(Organization, org_id)
    if org is not None:
        org.profile = {**(org.profile or {}), "charges_enrollment_fee": bool(changes["annual_fee_enabled"])}


async def _ensure_no_year_overlap(
    db: AsyncSession, org_id: int, start: date, end: date, exclude_id: int | None = None
) -> None:
    query = select(AcademicYear).where(
        AcademicYear.organization_id == org_id,
        AcademicYear.start_date <= end,
        AcademicYear.end_date >= start,
    )
    if exclude_id is not None:
        query = query.where(AcademicYear.id != exclude_id)
    rows = (await db.execute(query.order_by(AcademicYear.start_date))).scalars().all()
    if rows:
        ranges = "; ".join(f"{y.name} ({y.start_date:%d/%m/%Y} a {y.end_date:%d/%m/%Y})" for y in rows)
        raise _conflict(f"Las fechas se superponen con otra gestión: {ranges}.")


async def _ensure_name_free(db: AsyncSession, org_id: int, name: str, exclude_id: int | None = None) -> None:
    query = select(AcademicYear.id).where(AcademicYear.organization_id == org_id, AcademicYear.name == name)
    if exclude_id is not None:
        query = query.where(AcademicYear.id != exclude_id)
    if (await db.execute(query)).scalars().first() is not None:
        raise _conflict("Ya existe una gestión con ese nombre.")


def _ensure_break_dates(
    year: AcademicYear, start: date, end: date, admin_start: date | None, admin_end: date | None
) -> None:
    if start > end:
        raise _unprocessable("La fecha de inicio del receso no puede ser posterior a la de fin.")
    if (admin_start is None) != (admin_end is None):
        raise _unprocessable("El receso administrativo necesita fecha de inicio y de fin, o ninguna.")
    if admin_start and admin_end and admin_start > admin_end:
        raise _unprocessable("La fecha de inicio administrativa no puede ser posterior a la de fin.")
    days = [d for d in (start, end, admin_start, admin_end) if d is not None]
    if min(days) < year.start_date or max(days) > year.end_date:
        raise _unprocessable(
            f"El receso debe estar dentro de la gestión "
            f"({year.start_date:%d/%m/%Y} a {year.end_date:%d/%m/%Y})."
        )


async def _ensure_holiday_free(db: AsyncSession, org_id: int, day: date, exclude_id: int | None = None) -> None:
    query = select(AcademicHoliday.id).where(
        AcademicHoliday.organization_id == org_id, AcademicHoliday.date == day
    )
    if exclude_id is not None:
        query = query.where(AcademicHoliday.id != exclude_id)
    if (await db.execute(query)).scalars().first() is not None:
        raise _conflict(f"Ya existe un feriado el {day:%d/%m/%Y}.")


async def _ensure_no_break_overlap(
    db: AsyncSession, year_id: int, start: date, end: date, exclude_id: int | None = None
) -> None:
    query = select(AcademicBreak).where(
        AcademicBreak.academic_year_id == year_id,
        AcademicBreak.start_date <= end,
        AcademicBreak.end_date >= start,
    )
    if exclude_id is not None:
        query = query.where(AcademicBreak.id != exclude_id)
    rows = (await db.execute(query.order_by(AcademicBreak.start_date))).scalars().all()
    if rows:
        ranges = "; ".join(f"{b.name} ({b.start_date:%d/%m/%Y} a {b.end_date:%d/%m/%Y})" for b in rows)
        raise _conflict(f"El receso se superpone con otro de la gestión: {ranges}.")


async def _ensure_no_licenses(db: AsyncSession, break_ids: list[int]) -> None:
    if not break_ids:
        return
    found = (await db.execute(
        select(Attendance.id).where(
            Attendance.academic_break_id.in_(break_ids), Attendance.status == AttendanceStatus.LICENSE
        ).limit(1)
    )).scalars().first()
    if found is not None:
        raise _conflict("Hay licencias generadas por este receso. Elimínalas antes de borrarlo.")


async def _copy_template_holidays(
    db: AsyncSession, org_id: int, start: date, end: date, include_departmental: bool
) -> tuple[list[AcademicHoliday], list[date]]:
    """
    Agrega a la organización los feriados de la plantilla dentro del rango (sin commit).
    Las fechas que ya tiene no se tocan. Devuelve (creados, fechas omitidas por existir).
    """
    query = select(HolidayTemplate).where(HolidayTemplate.date >= start, HolidayTemplate.date <= end)
    if not include_departmental:
        query = query.where(HolidayTemplate.scope == HolidayScope.NATIONAL)
    templates = (await db.execute(query.order_by(HolidayTemplate.date))).scalars().all()
    if not templates:
        return [], []

    existing = set((await db.execute(
        select(AcademicHoliday.date).where(
            AcademicHoliday.organization_id == org_id,
            AcademicHoliday.date.in_([t.date for t in templates]),
        )
    )).scalars().all())

    created: list[AcademicHoliday] = []
    for item in templates:
        if item.date in existing:
            continue
        holiday = AcademicHoliday(organization_id=org_id, date=item.date, name=item.name, scope=item.scope)
        db.add(holiday)
        created.append(holiday)
    return created, sorted(existing)


# ── Gestiones ────────────────────────────────────────────────────────────────

_NAME_CONFLICT = "Ya existe una gestión con ese nombre."
_OPEN_CONFLICT = "Ya hay una gestión abierta. Ciérrala antes de abrir otra."


@router.get("/academic-years", response_model=list[AcademicYearResponse], summary="Listar gestiones")
async def list_academic_years(
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission(PERMISSION)),
):
    org_id = _org_id(current_teacher)
    result = await db.execute(
        select(AcademicYear).where(AcademicYear.organization_id == org_id)
        .order_by(AcademicYear.start_date.desc())
    )
    return result.scalars().all()


@router.get("/academic-years/{year_id}", response_model=AcademicYearResponse, summary="Ver gestión")
async def get_academic_year(
    year_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission(PERMISSION)),
):
    return await _get_year(db, year_id, _org_id(current_teacher))


@router.post(
    "/academic-years", response_model=AcademicYearResponse,
    status_code=status.HTTP_201_CREATED, summary="Crear gestión (borrador)",
)
async def create_academic_year(
    data: AcademicYearCreate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission(PERMISSION)),
):
    org_id = _org_id(current_teacher)
    await _ensure_name_free(db, org_id, data.name)
    await _ensure_no_year_overlap(db, org_id, data.start_date, data.end_date)

    previous = (await db.execute(
        select(AcademicYear).where(AcademicYear.organization_id == org_id)
        .order_by(AcademicYear.start_date.desc()).limit(1)
    )).scalars().first()

    year = AcademicYear(
        organization_id=org_id,
        name=data.name,
        start_date=data.start_date,
        end_date=data.end_date,
        status=AcademicYearStatus.DRAFT,
        settings=_validate_settings(dict(previous.settings or {}) if previous else {}, data.settings),
    )
    db.add(year)
    await _apply_enrollment_fee(db, org_id, data.settings)
    await _copy_template_holidays(db, org_id, data.start_date, data.end_date, data.include_departmental)
    changes = await holiday_sync.sync(db, org_id)
    await _commit(db, "No se pudo crear la gestión: el nombre o un feriado ya existe.")
    await db.refresh(year)
    await _notify_classes(changes)
    year.classes_removed = changes["removed"]
    return year


@router.patch("/academic-years/{year_id}", response_model=AcademicYearResponse, summary="Editar gestión")
async def update_academic_year(
    year_id: int,
    data: AcademicYearUpdate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission(PERMISSION)),
):
    org_id = _org_id(current_teacher)
    year = await _get_year(db, year_id, org_id)
    _ensure_not_closed(year)

    name = data.name or year.name
    start = data.start_date or year.start_date
    end = data.end_date or year.end_date
    if start > end:
        raise _unprocessable("La fecha de inicio no puede ser posterior a la fecha de fin.")

    if name != year.name:
        await _ensure_name_free(db, org_id, name, exclude_id=year.id)

    if (start, end) != (year.start_date, year.end_date):
        await _ensure_no_year_overlap(db, org_id, start, end, exclude_id=year.id)
        breaks = (await db.execute(
            select(AcademicBreak).where(
                AcademicBreak.academic_year_id == year.id, AcademicBreak.organization_id == org_id
            )
        )).scalars().all()
        for item in breaks:
            days = [d for d in (item.start_date, item.end_date, item.admin_start_date, item.admin_end_date) if d]
            if min(days) < start or max(days) > end:
                raise _conflict(f"El receso «{item.name}» quedaría fuera de las nuevas fechas.")

    if data.settings is not None:
        year.settings = _validate_settings(dict(year.settings or {}), data.settings)
        await _apply_enrollment_fee(db, org_id, data.settings)
    year.name, year.start_date, year.end_date = name, start, end

    await _commit(db, _NAME_CONFLICT)
    await db.refresh(year)
    return year


@router.delete("/academic-years/{year_id}", summary="Eliminar gestión en borrador")
async def delete_academic_year(
    year_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission(PERMISSION)),
):
    year = await _get_year(db, year_id, _org_id(current_teacher))
    if year.status != AcademicYearStatus.DRAFT:
        raise _conflict("Solo se puede eliminar una gestión en borrador.")
    await _ensure_no_licenses(db, list((await db.execute(
        select(AcademicBreak.id).where(AcademicBreak.academic_year_id == year.id)
    )).scalars().all()))
    await db.delete(year)  # los recesos caen por ON DELETE CASCADE
    await db.commit()
    return {"deleted": True, "academic_year_id": year_id}


@router.post("/academic-years/{year_id}/open", response_model=AcademicYearResponse, summary="Abrir gestión")
async def open_academic_year(
    year_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission(PERMISSION)),
):
    """Abre una gestión en borrador o reabre una cerrada."""
    org_id = _org_id(current_teacher)
    year = await _get_year(db, year_id, org_id)
    if year.status == AcademicYearStatus.OPEN:
        raise _conflict("La gestión ya está abierta.")
    other = (await db.execute(
        select(AcademicYear.id).where(
            AcademicYear.organization_id == org_id,
            AcademicYear.status == AcademicYearStatus.OPEN,
        )
    )).scalars().first()
    if other is not None:
        raise _conflict(_OPEN_CONFLICT)
    year.status = AcademicYearStatus.OPEN
    await _commit(db, _OPEN_CONFLICT)
    await db.refresh(year)
    return year


@router.post("/academic-years/{year_id}/close", response_model=AcademicYearResponse, summary="Cerrar gestión")
async def close_academic_year(
    year_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.close_academic_year")),
):
    """Cierra y guarda la foto de la gestión para su reporte."""
    year = await _get_year(db, year_id, _org_id(current_teacher))
    if year.status != AcademicYearStatus.OPEN:
        raise _conflict("Solo se puede cerrar una gestión abierta.")
    data = await year_report.build(db, year.organization_id, year)
    year.status = AcademicYearStatus.CLOSED
    db.add(AcademicYearReport(
        organization_id=year.organization_id, academic_year_id=year.id,
        data=data, created_by=current_teacher.id,
    ))
    await db.commit()
    await db.refresh(year)
    return year


# ── Recesos ──────────────────────────────────────────────────────────────────

async def _get_break(db: AsyncSession, year_id: int, break_id: int, org_id: int) -> AcademicBreak:
    item = await _get_owned(db, AcademicBreak, break_id, org_id, "Receso no encontrado en tu organización.")
    if item.academic_year_id != year_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Receso no encontrado en esta gestión.")
    return item


@router.get(
    "/academic-years/{year_id}/breaks", response_model=list[AcademicBreakResponse], summary="Listar recesos",
)
async def list_academic_breaks(
    year_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission(PERMISSION)),
):
    org_id = _org_id(current_teacher)
    await _get_year(db, year_id, org_id)
    result = await db.execute(
        select(AcademicBreak).where(
            AcademicBreak.academic_year_id == year_id, AcademicBreak.organization_id == org_id
        ).order_by(AcademicBreak.start_date)
    )
    return result.scalars().all()


@router.post(
    "/academic-years/{year_id}/breaks", response_model=AcademicBreakResponse,
    status_code=status.HTTP_201_CREATED, summary="Crear receso",
)
async def create_academic_break(
    year_id: int,
    data: AcademicBreakCreate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission(PERMISSION)),
):
    org_id = _org_id(current_teacher)
    year = await _get_year(db, year_id, org_id)
    _ensure_not_closed(year)
    _ensure_break_dates(year, data.start_date, data.end_date, data.admin_start_date, data.admin_end_date)
    await _ensure_no_break_overlap(db, year.id, data.start_date, data.end_date)
    item = AcademicBreak(organization_id=org_id, academic_year_id=year.id, **data.model_dump())
    db.add(item)
    await db.commit()
    await db.refresh(item)
    return item


@router.patch(
    "/academic-years/{year_id}/breaks/{break_id}", response_model=AcademicBreakResponse, summary="Editar receso",
)
async def update_academic_break(
    year_id: int,
    break_id: int,
    data: AcademicBreakUpdate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission(PERMISSION)),
):
    org_id = _org_id(current_teacher)
    year = await _get_year(db, year_id, org_id)
    _ensure_not_closed(year)
    item = await _get_break(db, year_id, break_id, org_id)

    changes = data.model_dump(exclude_unset=True)
    for required in ("name", "start_date", "end_date", "break_class_mode"):
        if changes.get(required) is None:
            changes.pop(required, None)

    _ensure_break_dates(
        year,
        changes.get("start_date", item.start_date),
        changes.get("end_date", item.end_date),
        changes.get("admin_start_date", item.admin_start_date),
        changes.get("admin_end_date", item.admin_end_date),
    )
    await _ensure_no_break_overlap(
        db, year.id,
        changes.get("start_date", item.start_date),
        changes.get("end_date", item.end_date),
        exclude_id=item.id,
    )
    for field, value in changes.items():
        setattr(item, field, value)
    await db.commit()
    await db.refresh(item)
    return item


@router.delete("/academic-years/{year_id}/breaks/{break_id}", summary="Eliminar receso")
async def delete_academic_break(
    year_id: int,
    break_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission(PERMISSION)),
):
    org_id = _org_id(current_teacher)
    _ensure_not_closed(await _get_year(db, year_id, org_id))
    item = await _get_break(db, year_id, break_id, org_id)
    await _ensure_no_licenses(db, [item.id])
    await db.delete(item)
    await db.commit()
    return {"deleted": True, "academic_break_id": break_id}


# ── Aplicar un receso a clases ya generadas ──────────────────────────────────

@router.post(
    "/academic-years/{year_id}/breaks/{break_id}/preview", response_model=BreakApplyPreview,
    summary="Vista previa de aplicar un receso a clases ya generadas",
)
async def preview_break(
    year_id: int,
    break_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission(PERMISSION)),
):
    org_id = _org_id(current_teacher)
    await _get_year(db, year_id, org_id)
    item = await _get_break(db, year_id, break_id, org_id)
    today = date.today()
    items = [
        {"class_id": cls.id, "date": cls.date, "time": cls.time, "teacher_id": cls.teacher_id,
         "student_name": name, "action": action, "reason": reason, "past": cls.date < today}
        for cls, _att, _enr, name, action, reason in await break_rows(db, org_id, item)
    ]
    totals = {key: sum(i["action"] == key for i in items) for key in ("license", "delete", "skip", "manual")}
    return {"break_class_mode": item.break_class_mode, "items": items, "totals": totals}


@router.post(
    "/academic-years/{year_id}/breaks/{break_id}/apply", response_model=BreakApplyResult,
    summary="Aplicar un receso a clases ya generadas",
)
async def apply_break(
    year_id: int,
    break_id: int,
    data: BreakApplyRequest,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission(PERMISSION)),
):
    """Actúa solo sobre las clases confirmadas y vuelve a evaluar cada una (repetirlo no duplica)."""
    org_id = _org_id(current_teacher)
    year = await _get_year(db, year_id, org_id)
    _ensure_not_closed(year)
    item = await _get_break(db, year_id, break_id, org_id)

    wanted = set(data.class_ids)
    licensed: list[int] = []
    deleted: list[int] = []
    teachers: dict[int, int] = {}  # teacher_id -> una clase afectada
    try:
        for cls, _att, enr, _name, action, _reason in await break_rows(db, org_id, item):
            if cls.id not in wanted or action not in ("license", "delete"):
                continue
            teachers[cls.teacher_id] = cls.id
            if action == "license":
                await license_service.grant_break_license(db, cls, enr, item)
                licensed.append(cls.id)
            else:
                deleted.append(cls.id)
                await db.delete(cls)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise _conflict("Las clases cambiaron mientras se aplicaba el receso. Vuelve a generar la vista previa.")

    for teacher_id, class_id in teachers.items():
        await notify_data_change(teacher_id, "class", "update", class_id)
    return {"licensed": licensed, "deleted": deleted, "ignored": sorted(wanted - set(licensed) - set(deleted))}


# ── Feriados ─────────────────────────────────────────────────────────────────

_HOLIDAY_CONFLICT = "Ya existe un feriado en esa fecha."


async def _notify_classes(changes: dict) -> None:
    for teacher_id, class_id in changes["teachers"].items():
        await notify_data_change(teacher_id, "class", "update", class_id)


def _with_counts(item: AcademicHoliday, changes: dict) -> AcademicHoliday:
    # Atributos solo para la respuesta (no son columnas)
    item.classes_removed, item.classes_restored = changes["removed"], changes["restored"]
    return item


@router.post("/academic-holidays/apply", summary="Quitar las clases futuras que caen en feriado")
async def apply_holidays(
    db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(require_permission(PERMISSION))
):
    """Para feriados cargados antes de que las clases se ajustaran solas."""
    changes = await holiday_sync.sync(db, _org_id(current_teacher))
    await db.commit()
    await _notify_classes(changes)
    return {"removed": changes["removed"]}


@router.get("/academic-holidays", response_model=list[AcademicHolidayResponse], summary="Listar feriados")
async def list_academic_holidays(
    year: int | None = Query(None, ge=2000, le=2100),
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission(PERMISSION)),
):
    org_id = _org_id(current_teacher)
    query = select(AcademicHoliday).where(AcademicHoliday.organization_id == org_id)
    if year is not None:
        query = query.where(AcademicHoliday.date >= date(year, 1, 1), AcademicHoliday.date <= date(year, 12, 31))
    result = await db.execute(query.order_by(AcademicHoliday.date))
    return result.scalars().all()


@router.post(
    "/academic-holidays", response_model=AcademicHolidayResponse,
    status_code=status.HTTP_201_CREATED, summary="Crear feriado",
)
async def create_academic_holiday(
    data: AcademicHolidayCreate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission(PERMISSION)),
):
    org_id = _org_id(current_teacher)
    await _ensure_holiday_free(db, org_id, data.date)
    item = AcademicHoliday(organization_id=org_id, **data.model_dump())
    db.add(item)
    changes = await holiday_sync.sync(db, org_id)
    await _commit(db, _HOLIDAY_CONFLICT)
    await db.refresh(item)
    await _notify_classes(changes)
    return _with_counts(item, changes)


@router.post(
    "/academic-holidays/copy-national", response_model=NationalHolidaysCopyResponse,
    summary="Copiar feriados de la plantilla de un año",
)
async def copy_national_holidays(
    data: NationalHolidaysCopyRequest,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission(PERMISSION)),
):
    """
    Idempotente: las fechas que la organización ya tiene no se tocan.
    Vuelve a agregar los feriados de la plantilla que la organización haya quitado.
    """
    org_id = _org_id(current_teacher)
    created, skipped = await _copy_template_holidays(
        db, org_id, date(data.year, 1, 1), date(data.year, 12, 31), data.include_departmental
    )
    if not created and not skipped:
        dates = (await db.execute(select(HolidayTemplate.date))).scalars().all()
        years = ", ".join(str(y) for y in sorted({d.year for d in dates})) or "ningún año"
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            f"No hay feriados en la plantilla para {data.year}. La plantilla tiene {years}: "
            "cambiá de año con las flechas o agregalos a mano.",
        )

    changes = await holiday_sync.sync(db, org_id)
    await _commit(db, _HOLIDAY_CONFLICT)
    for item in created:
        await db.refresh(item)
    await _notify_classes(changes)
    return {"created": created, "skipped_existing": skipped}


@router.patch(
    "/academic-holidays/{holiday_id}", response_model=AcademicHolidayResponse, summary="Editar feriado",
)
async def update_academic_holiday(
    holiday_id: int,
    data: AcademicHolidayUpdate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission(PERMISSION)),
):
    org_id = _org_id(current_teacher)
    item = await _get_owned(db, AcademicHoliday, holiday_id, org_id, "Feriado no encontrado en tu organización.")
    if data.date is not None and data.date != item.date:
        await _ensure_holiday_free(db, org_id, data.date, exclude_id=item.id)
    previous = item.date
    for field, value in data.model_dump(exclude_unset=True).items():
        if value is not None:
            setattr(item, field, value)
    changes = await holiday_sync.sync(db, org_id, {previous} if item.date != previous else None)
    await _commit(db, _HOLIDAY_CONFLICT)
    await db.refresh(item)
    await _notify_classes(changes)
    return _with_counts(item, changes)


@router.delete("/academic-holidays/{holiday_id}", summary="Eliminar feriado")
async def delete_academic_holiday(
    holiday_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission(PERMISSION)),
):
    org_id = _org_id(current_teacher)
    item = await _get_owned(db, AcademicHoliday, holiday_id, org_id, "Feriado no encontrado en tu organización.")
    day = item.date
    await db.delete(item)
    changes = await holiday_sync.sync(db, org_id, {day})
    await db.commit()
    await _notify_classes(changes)
    return {"deleted": True, "holiday_id": holiday_id, "classes_restored": changes["restored"]}
