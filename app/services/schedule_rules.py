"""Reglas al agregar un horario a una inscripción."""
from datetime import date
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.room import Room
from app.models.schedule import Schedule
from app.models.teacher import Teacher
from app.services import institution, room_periods


async def ensure_can_add(db: AsyncSession, enrollment, data) -> None:
    org_id = (await db.execute(
        select(Teacher.organization_id).where(Teacher.id == enrollment.teacher_id)
    )).scalar_one_or_none()
    limit = (await institution.get_profile(db, org_id))["max_schedules"]
    current = (await db.execute(
        select(func.count()).select_from(Schedule).where(
            Schedule.enrollment_id == enrollment.id, Schedule.active == True,  # noqa: E712
            or_(Schedule.valid_until.is_(None), Schedule.valid_until >= data.valid_from),
        )
    )).scalar_one()
    if current >= limit:
        raise HTTPException(
            status_code=409,
            detail=f"Cada inscripción admite hasta {limit} horario(s). Se cambia en Configuración.",
        )
    if data.room_id is None:
        return
    room = (await db.execute(
        select(Room).options(selectinload(Room.instruments)).where(Room.id == data.room_id)
    )).scalar_one_or_none()
    if room is None or room.organization_id != org_id:
        raise HTTPException(status_code=404, detail="Sala no encontrada en tu organización.")
    if not room_periods.fits({i.id for i in room.instruments}, enrollment):
        raise HTTPException(status_code=409, detail=f"{room.name}: {room_periods.NOT_FOR_SUBJECT}.")
    # La misma sala no se puede ocupar dos veces
    start = max(data.valid_from, date.today())
    item = SimpleNamespace(
        id=None, day=data.day, time=data.time, duration=data.duration, valid_from=data.valid_from,
        valid_until=data.valid_until, teacher_id=enrollment.teacher_id, enrollment=enrollment, format=None,
    )
    occupancy = await room_periods.Occupancy.load(db, org_id, start, None)
    problem = occupancy.conflict(room.id, item, room_periods.occurrences(item, start, None))
    if problem:
        raise HTTPException(status_code=409, detail=f"{room.name}: {problem}.")
