"""Salas por período y reasignación cuando una sala no está disponible (bajo /api/v1/admin)."""
from datetime import date

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import require_permission
from app.models.class_model import Class
from app.models.room import Room
from app.models.room_period import RoomOutage, RoomPeriod
from app.models.schedule import Schedule
from app.models.teacher import Teacher
from app.schemas.room_period import (
    OutageCreate, OutagePreview, OutageRequest, OutageResponse, RoomPeriodCreate, RoomPeriodResponse,
)
from app.services import room_periods as service

router = APIRouter()
manage = require_permission("org.manage_room_assignments")


def _org_id(current_teacher: Teacher) -> int:
    if current_teacher.organization_id is None:
        raise HTTPException(status_code=403, detail="Sin organización asociada.")
    return current_teacher.organization_id


async def _room(db: AsyncSession, room_id: int, org_id: int) -> Room:
    room = await db.get(Room, room_id)
    if room is None or room.organization_id != org_id or not room.active:
        raise HTTPException(status_code=404, detail="Sala no encontrada en tu organización.")
    return room


@router.get("/room-periods", response_model=list[RoomPeriodResponse], summary="Salas por período")
async def list_periods(
    schedule_id: int | None = None,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(manage),
):
    query = select(RoomPeriod).where(RoomPeriod.organization_id == _org_id(current_teacher))
    if schedule_id is not None:
        query = query.where(RoomPeriod.schedule_id == schedule_id)
    return (await db.execute(query.order_by(RoomPeriod.start_date, RoomPeriod.id))).scalars().all()


@router.post("/room-periods", response_model=RoomPeriodResponse, status_code=201, summary="Asignar sala por fechas")
async def create_period(
    data: RoomPeriodCreate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(manage),
):
    org_id = _org_id(current_teacher)
    occupancy = await service.Occupancy.load(db, org_id, data.start_date, data.end_date)
    schedule = next((s for s in occupancy.schedules if s.id == data.schedule_id), None)
    if schedule is None:
        raise HTTPException(status_code=404, detail="Horario no encontrado en tu organización.")
    if data.room_id is not None:
        room = await _room(db, data.room_id, org_id)
        # Las fechas pasadas solo corrigen el registro: no se revisan choques ahí
        days = [d for d in service.occurrences(schedule, data.start_date, data.end_date) if d >= date.today()]
        problem = occupancy.conflict(room.id, schedule, days, ignore_schedules={schedule.id})
        if problem:
            raise HTTPException(status_code=409, detail=f"{room.name}: {problem}.")
    period = RoomPeriod(organization_id=org_id, **data.model_dump())
    db.add(period)
    await db.flush()
    await service.apply_to_classes(db, schedule, data.start_date)
    await db.commit()
    await db.refresh(period)
    return period


@router.delete("/room-periods/{period_id}", summary="Quitar una sala por período")
async def delete_period(
    period_id: int, db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(manage)
):
    period = await db.get(RoomPeriod, period_id)
    if period is None or period.organization_id != _org_id(current_teacher):
        raise HTTPException(status_code=404, detail="Período no encontrado.")
    schedule = await db.get(Schedule, period.schedule_id)
    start = max(period.start_date, date.today())
    await db.delete(period)
    await db.flush()
    await service.apply_to_classes(db, schedule, start)
    await db.commit()
    return {"deleted": True, "period_id": period_id}


@router.get("/room-outages", response_model=list[OutageResponse], summary="Salas no disponibles")
async def list_outages(db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(manage)):
    query = select(RoomOutage).where(RoomOutage.organization_id == _org_id(current_teacher))
    return (await db.execute(query.order_by(RoomOutage.start_date.desc()))).scalars().all()


def _affected(occupancy: service.Occupancy, data: OutageRequest) -> list[dict]:
    """Horarios y clases sueltas que usan la sala en esas fechas (una clase grupal es un solo ítem)."""
    groups: dict[str, dict] = {}

    def add(item, days, schedule_id=None, class_id=None):
        key = occupancy._group_key(item) + (f":{item.day}" if schedule_id else f":{days[0]}")
        entry = groups.setdefault(
            key, {"item": item, "schedule_ids": [], "class_ids": [], "students": [], "dates": set()}
        )
        if schedule_id:
            entry["schedule_ids"].append(schedule_id)
        if class_id:
            entry["class_ids"].append(class_id)
        enrollment = item.enrollment
        if enrollment and enrollment.student:
            entry["students"].append(enrollment.student.name)
        entry["dates"].update(days)

    for schedule in occupancy.schedules:
        days = [
            d for d in service.occurrences(schedule, data.start_date, data.end_date)
            if d >= date.today() and occupancy.room_for(schedule, d) == data.room_id
        ]
        if days:
            add(schedule, days, schedule_id=schedule.id)
    covered = {sid for g in groups.values() for sid in g["schedule_ids"]}
    for cls in occupancy.classes:
        if cls.room_id == data.room_id and cls.date >= date.today() and cls.schedule_id not in covered:
            add(cls, [cls.date], class_id=cls.id)
    return sorted(groups.values(), key=lambda g: (min(g["dates"]), g["item"].time))


@router.post("/room-outages/preview", response_model=OutagePreview, summary="Qué clases afecta")
async def preview_outage(
    data: OutageRequest, db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(manage)
):
    org_id = _org_id(current_teacher)
    await _room(db, data.room_id, org_id)
    occupancy = await service.Occupancy.load(db, org_id, data.start_date, data.end_date)
    rooms = (await db.execute(
        select(Room).where(Room.organization_id == org_id, Room.active == True, Room.id != data.room_id)  # noqa: E712
        .order_by(Room.name)
    )).scalars().all()
    items = []
    for group in _affected(occupancy, data):
        item, days = group["item"], sorted(group["dates"])
        items.append({
            "schedule_ids": group["schedule_ids"], "class_ids": group["class_ids"],
            "teacher_name": item.teacher.name if item.teacher else "",
            "students": group["students"], "time": item.time, "duration": item.duration, "dates": days,
            "options": [
                {"room_id": r.id, "name": r.name, "conflict": occupancy.conflict(
                    r.id, item, days, ignore_schedules=set(group["schedule_ids"]), ignore_classes=set(group["class_ids"])
                )}
                for r in rooms
            ],
        })
    return {"items": items}


@router.post("/room-outages", response_model=OutageResponse, status_code=201, summary="Marcar sala no disponible")
async def create_outage(
    data: OutageCreate, db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(manage)
):
    """Cada ítem afectado pasa a la sala elegida; lo que no se asigne queda sin sala en esas fechas."""
    org_id = _org_id(current_teacher)
    room = await _room(db, data.room_id, org_id)
    occupancy = await service.Occupancy.load(db, org_id, data.start_date, data.end_date)
    affected = _affected(occupancy, data)
    chosen: dict[tuple, int] = {}
    for assignment in data.assignments:
        if assignment.room_id is None:
            continue
        key = (tuple(sorted(assignment.schedule_ids)), tuple(sorted(assignment.class_ids)))
        chosen[key] = assignment.room_id

    plan = []
    for group in affected:
        key = (tuple(sorted(group["schedule_ids"])), tuple(sorted(group["class_ids"])))
        target = chosen.pop(key, None)
        if target is not None:
            other = await _room(db, target, org_id)
            days = sorted(group["dates"])
            problem = None if other.id == room.id else occupancy.conflict(
                other.id, group["item"], days,
                ignore_schedules=set(group["schedule_ids"]), ignore_classes=set(group["class_ids"]),
            )
            if other.id == room.id or problem:
                raise HTTPException(status_code=409, detail=f"{other.name}: {problem or 'es la sala no disponible'}.")
            occupancy.reserve(other.id, group["item"], days)
        plan.append((group, target))
    if chosen:
        raise HTTPException(status_code=409, detail="Las clases afectadas cambiaron. Volvé a revisar la vista previa.")

    outage = RoomOutage(
        organization_id=org_id, room_id=room.id, start_date=data.start_date, end_date=data.end_date,
        reason=data.reason, class_ids=[c for group, _ in plan for c in group["class_ids"]],
    )
    db.add(outage)
    await db.flush()
    touched: list[int] = []
    for group, target in plan:
        for schedule_id in group["schedule_ids"]:
            if target is not None:
                db.add(RoomPeriod(
                    organization_id=org_id, schedule_id=schedule_id, room_id=target,
                    start_date=data.start_date, end_date=data.end_date, outage_id=outage.id,
                ))
            touched.append(schedule_id)
        for class_id in group["class_ids"]:
            (await db.get(Class, class_id)).room_id = target
    await db.flush()
    for schedule_id in touched:
        await service.apply_to_classes(db, await db.get(Schedule, schedule_id), max(data.start_date, date.today()))
    await db.commit()
    await db.refresh(outage)
    return outage


@router.delete("/room-outages/{outage_id}", summary="Anular una sala no disponible")
async def delete_outage(
    outage_id: int, db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(manage)
):
    org_id = _org_id(current_teacher)
    outage = await db.get(RoomOutage, outage_id)
    if outage is None or outage.organization_id != org_id:
        raise HTTPException(status_code=404, detail="Registro no encontrado.")
    today = date.today()
    occupancy = await service.Occupancy.load(db, org_id, max(outage.start_date, today), outage.end_date)
    schedule_ids = {
        s.id for s in occupancy.schedules
        if any(
            (p.outage_id == outage.id and p.schedule_id == s.id) or s.room_id == outage.room_id
            for p in occupancy.periods
        ) or s.room_id == outage.room_id
    }
    loose, room_id, start = list(outage.class_ids or []), outage.room_id, max(outage.start_date, today)
    for period in [p for p in occupancy.periods if p.outage_id == outage.id]:
        await db.delete(period)
    await db.delete(outage)
    await db.flush()
    for schedule_id in schedule_ids:
        await service.apply_to_classes(db, await db.get(Schedule, schedule_id), start)
    for class_id in loose:
        cls = await db.get(Class, class_id)
        if cls is not None and cls.date >= today:
            cls.room_id = room_id
    await db.commit()
    return {"deleted": True, "outage_id": outage_id}
