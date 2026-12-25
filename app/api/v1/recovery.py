"""
Pedidos de recuperación (profesor propone, secretaría resuelve), verificación de recuperaciones
armadas con parciales y avisos del profesor.
"""
from datetime import date as dt_date, datetime, time as dt_time, timedelta, timezone
from types import SimpleNamespace

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.v1.websocket import notify_data_change
from app.core.database import get_db
from app.core.security import get_current_teacher, require_permission
from app.crud import class_crud
from app.models.class_model import Class, ClassStatus, ClassType
from app.models.enrollment import Enrollment
from app.models.recovery import RecoveryRequest, TeacherNotice
from app.models.room import Room
from app.models.teacher import Teacher
from app.schemas.class_schema import ClassCreate
from app.services import lead_guard, recovery, room_periods
from app.services.academic_calendar import load_calendar

router = APIRouter()          # profesor
admin_router = APIRouter()    # secretaría (montado bajo /admin)


class Slot(BaseModel):
    date: dt_date
    time: dt_time
    duration: int = Field(..., gt=0, le=240)


class RequestCreate(Slot):
    enrollment_id: int


class Approve(BaseModel):
    date: dt_date | None = None
    time: dt_time | None = None
    duration: int | None = Field(None, gt=0, le=240)
    room_id: int | None = None


class Reject(BaseModel):
    reason: str | None = Field(None, max_length=500)


class DirectCreate(Slot):
    enrollment_id: int
    room_id: int | None = None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _secretary(current_teacher: Teacher = Depends(require_permission(recovery.APPROVE_PERMISSION))) -> Teacher:
    if not recovery.can_approve(current_teacher):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Solo secretaría o dirección puede resolver recuperaciones.")
    return current_teacher


async def _enrollment(db: AsyncSession, enrollment_id: int, org_id: int | None) -> Enrollment:
    found = (await db.execute(
        select(Enrollment).join(Teacher, Teacher.id == Enrollment.teacher_id)
        .where(Enrollment.id == enrollment_id, Teacher.organization_id == org_id)
    )).scalars().first()
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Inscripción no encontrada.")
    return found


async def _room(db: AsyncSession, room_id: int | None, org_id: int, enrollment: Enrollment) -> None:
    if room_id is None:
        return
    room = await db.get(Room, room_id, options=[selectinload(Room.instruments)])
    if room is None or room.organization_id != org_id or not room.active:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Sala no encontrada.")
    if not room_periods.fits({i.id for i in room.instruments}, enrollment):
        raise HTTPException(status.HTTP_409_CONFLICT, f"{room.name}: {room_periods.NOT_FOR_SUBJECT}.")


def _out(item: RecoveryRequest, enrollment: Enrollment | None, teacher: Teacher | None = None) -> dict:
    student = enrollment.student if enrollment else None
    return {
        "id": item.id, "enrollment_id": item.enrollment_id, "teacher_id": item.teacher_id,
        "teacher_name": teacher.name if teacher else None,
        "student_name": student.name if student else None,
        "subject": enrollment.instrument.name if enrollment and enrollment.instrument else None,
        "credits": enrollment.credits if enrollment else 0,
        "date": item.date, "time": item.time, "duration": item.duration,
        "status": item.status, "response_note": item.response_note,
        "expired": item.status == "pending" and item.date < dt_date.today(),
    }


async def _warnings(
    db: AsyncSession, org_id: int, enrollment: Enrollment, slot: Slot, room_id: int | None = None
) -> list[str]:
    """Avisos que no bloquean: receso, feriado y lo que ya ocupa la sala, al profesor o al alumno."""
    from app.api.v1.admin import _event_conflicts

    found: list[str] = []
    calendar = await load_calendar(db, org_id)
    if calendar.is_holiday(slot.date):
        found.append("Ese día es feriado.")
    academic_break = calendar.break_for(slot.date)
    if academic_break:
        admin_off = (academic_break.admin_start_date is not None
                     and academic_break.admin_start_date <= slot.date <= academic_break.admin_end_date)
        kind = "receso ADMINISTRATIVO" if admin_off else "receso de clases"
        found.append(f"Ese día está dentro del {kind} «{academic_break.name}».")
    draft = SimpleNamespace(
        organization_id=org_id, date=slot.date, time_start=slot.time, duration=slot.duration, room_id=room_id,
        teachers=[enrollment.teacher], students=[enrollment.student],
    )
    conflicts = await _event_conflicts(db, draft)
    leading = await lead_guard.lead_conflict(db, enrollment.teacher_id, slot.date, slot.time, slot.duration)
    if leading:
        # Ese evento no permite guardar: no decir además que "se puede guardar igual"
        conflicts = [leading] + [c for c in conflicts
                                 if not (c.startswith(f"{enrollment.teacher.name} también está") and "el evento" in c)]
    return found + conflicts


# ── Profesor ─────────────────────────────────────────────────────────────────

@router.post("/recovery-requests", status_code=status.HTTP_201_CREATED, summary="Proponer una recuperación")
async def create_request(
    data: RequestCreate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("classes.create_recovery")),
):
    org_id = current_teacher.organization_id
    enrollment = await _enrollment(db, data.enrollment_id, org_id)
    if enrollment.teacher_id != current_teacher.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Solo podés proponer recuperaciones de tus alumnos.")

    # La app reintenta cuando se corta la conexión: el mismo pedido no se duplica
    existing = (await db.execute(
        select(RecoveryRequest).where(
            RecoveryRequest.enrollment_id == enrollment.id, RecoveryRequest.date == data.date,
            RecoveryRequest.time == data.time, RecoveryRequest.status.in_(("pending", "approved")),
        )
    )).scalars().first()
    if existing:
        return _out(existing, enrollment)

    leading = await lead_guard.lead_conflict(db, current_teacher.id, data.date, data.time, data.duration)
    if leading:
        raise HTTPException(status.HTTP_409_CONFLICT, leading)

    free = enrollment.credits - await recovery.reserved_credits(db, enrollment.id)
    if free < 1:
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            "No hay créditos disponibles: los que quedan ya están reservados en pedidos pendientes.")
    item = RecoveryRequest(
        organization_id=org_id, enrollment_id=enrollment.id, teacher_id=current_teacher.id,
        date=data.date, time=data.time, duration=data.duration, status="pending",
    )
    db.add(item)
    await db.commit()
    await db.refresh(item)
    return _out(item, enrollment)


@router.get("/teachers/me/recovery-requests", summary="Mis pedidos de recuperación")
async def my_requests(db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(get_current_teacher)):
    rows = (await db.execute(
        select(RecoveryRequest, Enrollment).join(Enrollment, Enrollment.id == RecoveryRequest.enrollment_id)
        .where(RecoveryRequest.teacher_id == current_teacher.id,
               RecoveryRequest.status != "withdrawn",
               # Los pendientes siempre; los resueltos, los de las últimas semanas
               (RecoveryRequest.status == "pending") | (RecoveryRequest.date >= dt_date.today() - timedelta(days=14)))
        .order_by(RecoveryRequest.date, RecoveryRequest.time)
    )).all()
    return [_out(item, enrollment) for item, enrollment in rows]


@router.delete("/recovery-requests/{request_id}", summary="Retirar un pedido pendiente o descartar uno rechazado")
async def withdraw_request(
    request_id: int, db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(get_current_teacher)
):
    result = await db.execute(
        update(RecoveryRequest)
        .where(RecoveryRequest.id == request_id, RecoveryRequest.teacher_id == current_teacher.id,
               RecoveryRequest.status.in_(("pending", "rejected")))
        .values(status="withdrawn", resolved_at=_now())
    )
    if not result.rowcount:
        raise HTTPException(status.HTTP_409_CONFLICT, "El pedido ya fue resuelto.")
    await db.commit()
    return {"withdrawn": True}


@router.get("/teachers/me/notices", summary="Mis avisos")
async def my_notices(db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(get_current_teacher)):
    rows = (await db.execute(
        select(TeacherNotice).where(TeacherNotice.teacher_id == current_teacher.id)
        .order_by(TeacherNotice.id.desc()).limit(30)
    )).scalars().all()
    return [{"id": n.id, "title": n.title, "body": n.body, "created_at": n.created_at, "read": n.read_at is not None}
            for n in rows]


@router.post("/teachers/me/notices/read", summary="Marcar avisos como leídos")
async def read_notices(db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(get_current_teacher)):
    await db.execute(
        update(TeacherNotice)
        .where(TeacherNotice.teacher_id == current_teacher.id, TeacherNotice.read_at.is_(None))
        .values(read_at=_now())
    )
    await db.commit()
    return {"ok": True}


@router.post("/teachers/me/notices/{notice_id}/read", summary="Marcar un aviso como leído")
async def read_notice(
    notice_id: int, db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(get_current_teacher)
):
    await db.execute(
        update(TeacherNotice)
        .where(TeacherNotice.id == notice_id, TeacherNotice.teacher_id == current_teacher.id,
               TeacherNotice.read_at.is_(None))
        .values(read_at=_now())
    )
    await db.commit()
    return {"ok": True}


# ── Secretaría ───────────────────────────────────────────────────────────────

@admin_router.get("/recovery-requests", summary="Pedidos pendientes")
async def pending_requests(db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(_secretary)):
    org_id = current_teacher.organization_id
    rows = (await db.execute(
        select(RecoveryRequest, Enrollment, Teacher)
        .join(Enrollment, Enrollment.id == RecoveryRequest.enrollment_id)
        .join(Teacher, Teacher.id == Enrollment.teacher_id)
        .where(RecoveryRequest.organization_id == org_id, RecoveryRequest.status == "pending")
        .order_by(RecoveryRequest.date, RecoveryRequest.time)
    )).all()
    return [
        {**_out(item, enrollment, teacher),
         "warnings": await _warnings(db, org_id, enrollment, Slot(date=item.date, time=item.time, duration=item.duration))}
        for item, enrollment, teacher in rows
    ]


@admin_router.post("/recovery-requests/warnings/{enrollment_id}", summary="Avisos de un horario antes de guardarlo")
async def slot_warnings(
    enrollment_id: int, data: DirectCreate,
    db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(_secretary),
):
    enrollment = await _enrollment(db, enrollment_id, current_teacher.organization_id)
    return {"warnings": await _warnings(db, current_teacher.organization_id, enrollment, data, data.room_id)}


async def _pending(db: AsyncSession, request_id: int, org_id: int) -> RecoveryRequest:
    item = (await db.execute(
        select(RecoveryRequest)
        .where(RecoveryRequest.id == request_id, RecoveryRequest.organization_id == org_id)
        .with_for_update()
    )).scalars().first()
    if item is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Pedido no encontrado.")
    if item.status != "pending":
        raise HTTPException(status.HTTP_409_CONFLICT, "El pedido ya fue resuelto.")
    return item


async def _create_class(db: AsyncSession, enrollment: Enrollment, slot: Slot, room_id: int | None) -> Class:
    """Crea la recuperación y descuenta el crédito. No toca los minutos parciales que sigan acumulándose."""
    data = ClassCreate(
        enrollment_id=enrollment.id, teacher_id=enrollment.teacher_id, date=slot.date, time=slot.time,
        duration=slot.duration, format=enrollment.format.value, type=ClassType.RECOVERY, room_id=room_id,
    )
    try:
        created = await class_crud.create_recovery(db, data, take_partials=False)
    except ValueError as e:
        await db.rollback()
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e))
    return created


@admin_router.post("/recovery-requests/{request_id}/approve", summary="Aprobar, con o sin cambios")
async def approve_request(
    request_id: int, data: Approve,
    db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(_secretary),
):
    org_id = current_teacher.organization_id
    item = await _pending(db, request_id, org_id)
    enrollment = await _enrollment(db, item.enrollment_id, org_id)
    await _room(db, data.room_id, org_id, enrollment)
    slot = Slot(date=data.date or item.date, time=data.time or item.time, duration=data.duration or item.duration)
    moved = (slot.date, slot.time) != (item.date, item.time)

    # Se guarda junto con la clase: create_recovery hace el commit
    item.status, item.resolved_by_id, item.resolved_at = "approved", current_teacher.id, _now()
    item.date, item.time, item.duration = slot.date, slot.time, slot.duration
    created = await _create_class(db, enrollment, slot, data.room_id)

    item.class_id = created.id
    name = enrollment.student.name
    targets = recovery.add_notice(
        db, [enrollment.teacher_id], current_teacher.id,
        "Recuperación aprobada con otro horario" if moved else "Recuperación aprobada",
        f"{name}: {recovery.when(slot.date, slot.time)}.",
    )
    await db.commit()
    await notify_data_change(enrollment.teacher_id, "class", "create", created.id)
    await recovery.push(targets)
    return {"class_id": created.id}


@admin_router.post("/recovery-requests/{request_id}/reject", summary="Rechazar")
async def reject_request(
    request_id: int, data: Reject,
    db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(_secretary),
):
    org_id = current_teacher.organization_id
    item = await _pending(db, request_id, org_id)
    enrollment = await _enrollment(db, item.enrollment_id, org_id)
    item.status, item.resolved_by_id, item.resolved_at = "rejected", current_teacher.id, _now()
    item.response_note = (data.reason or "").strip() or None
    reason = f" Motivo: {item.response_note}" if item.response_note else ""
    targets = recovery.add_notice(
        db, [enrollment.teacher_id], current_teacher.id, "Recuperación rechazada",
        f"{enrollment.student.name}: {recovery.when(item.date, item.time)}. El crédito sigue disponible.{reason}",
    )
    await db.commit()
    await recovery.push(targets)
    return {"rejected": True}


@admin_router.get("/recovery-enrollments", summary="Inscripciones con créditos, para crear una recuperación")
async def enrollments_with_credits(db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(_secretary)):
    rows = (await db.execute(
        select(Enrollment, Teacher).join(Teacher, Teacher.id == Enrollment.teacher_id)
        .where(Teacher.organization_id == current_teacher.organization_id, Enrollment.credits > 0)
    )).all()
    result = [
        {"enrollment_id": e.id, "student_name": e.student.name, "teacher_name": t.name,
         "subject": e.instrument.name if e.instrument else None, "credits": e.credits,
         "reserved": await recovery.reserved_credits(db, e.id)}
        for e, t in rows
    ]
    return sorted(result, key=lambda r: r["student_name"].lower())


@admin_router.post("/recoveries", status_code=status.HTTP_201_CREATED, summary="Crear una recuperación")
async def create_direct(
    data: DirectCreate,
    db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(_secretary),
):
    org_id = current_teacher.organization_id
    enrollment = await _enrollment(db, data.enrollment_id, org_id)
    await _room(db, data.room_id, org_id, enrollment)
    created = await _create_class(db, enrollment, data, data.room_id)
    targets = recovery.add_notice(
        db, [enrollment.teacher_id], current_teacher.id, "Nueva recuperación",
        f"Secretaría agendó a {enrollment.student.name}: {recovery.when(data.date, data.time)}.",
    )
    await db.commit()
    await notify_data_change(enrollment.teacher_id, "class", "create", created.id)
    await recovery.push(targets)
    return {"class_id": created.id}


@admin_router.get("/recovery-partials", summary="Recuperaciones armadas con parciales, sin verificar")
async def unverified_partials(db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(_secretary)):
    rows = (await db.execute(
        select(Class, Enrollment, Teacher)
        .join(Enrollment, Enrollment.id == Class.enrollment_id)
        .join(Teacher, Teacher.id == Class.teacher_id)
        .where(Teacher.organization_id == current_teacher.organization_id, Class.type == ClassType.RECOVERY,
               Class.status != ClassStatus.CANCELLED, Class.partials_verified_at.is_(None))
        .order_by(Class.date)
    )).all()
    return [
        {"class_id": c.id, "student_name": e.student.name, "teacher_name": t.name,
         "date": c.date, "time": c.time, "duration": c.duration, "parts": c.partial_sessions}
        for c, e, t in rows if c.partial_sessions
    ]


@admin_router.post("/recovery-partials/{class_id}/verify", summary="Confirmar que las partes son una recuperación")
async def verify_partials(
    class_id: int, db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(_secretary)
):
    item = (await db.execute(
        select(Class).join(Teacher, Teacher.id == Class.teacher_id)
        .where(Class.id == class_id, Teacher.organization_id == current_teacher.organization_id,
               Class.type == ClassType.RECOVERY)
    )).scalars().first()
    if item is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Recuperación no encontrada.")
    item.partials_verified_at, item.partials_verified_by = _now(), current_teacher.id
    await db.commit()
    return {"verified": True}
