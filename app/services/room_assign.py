"""Cambiar la sala de un horario fijo. Un grupo es una sola clase: se mueve entero."""
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.room import Room
from app.models.room_period import RoomPeriod
from app.models.schedule import Schedule
from app.services import room_periods


async def assign(db: AsyncSession, organization_id: int, schedule: Schedule, room: Room | None,
                 from_date: date | None = None) -> None:
    """Lanza ValueError si la sala no sirve o está ocupada. No hace commit."""
    from app.crud.schedule import group_of

    today = date.today()
    start = max(from_date or today, today)
    targets = [schedule] + await group_of(db, schedule)
    ids = {item.id for item in targets}

    if room is not None:
        occupancy = await room_periods.Occupancy.load(db, organization_id, start, None)
        for target in targets:
            item = next((other for other in occupancy.schedules if other.id == target.id), target)
            problem = occupancy.conflict(
                room.id, item, room_periods.occurrences(item, start, None), ignore_schedules=ids
            )
            if problem:
                raise ValueError(f"{room.name}: {problem}.")

    room_id = room.id if room else None
    for target in targets:
        # Un cambio nuevo reemplaza los "desde tal fecha en adelante" anteriores
        open_periods = (await db.execute(
            select(RoomPeriod).where(
                RoomPeriod.schedule_id == target.id, RoomPeriod.end_date.is_(None), RoomPeriod.outage_id.is_(None),
            )
        )).scalars().all()
        for period in open_periods:
            if period.start_date >= start:
                await db.delete(period)
            else:
                period.end_date = start - timedelta(days=1)

        if start > today:
            db.add(RoomPeriod(
                organization_id=organization_id, schedule_id=target.id, room_id=room_id, start_date=start,
            ))
        else:
            target.room_id = room_id
        await db.flush()
        await room_periods.apply_to_classes(db, target, start)
