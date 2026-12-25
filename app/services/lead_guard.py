"""El encargado de un evento no puede tener a esa hora una clase o recuperación puesta a propósito."""
from datetime import date, time

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.event import Event


async def lead_conflict(db: AsyncSession, teacher_id: int, day: date, at: time, duration: int) -> str | None:
    start = at.hour * 60 + at.minute
    events = (await db.execute(
        select(Event).where(Event.lead_teacher_id == teacher_id, Event.date == day)
    )).scalars().all()
    for event in events:
        begin = event.time_start.hour * 60 + event.time_start.minute
        if start < begin + event.duration and begin < start + duration:
            end = begin + event.duration
            return (f"A esa hora el profesor es el encargado del evento «{event.title}» "
                    f"(de {event.time_start:%H:%M} a {end // 60 % 24:02d}:{end % 60:02d}).")
    return None


async def ensure_not_leading(db: AsyncSession, teacher_id: int, day: date, at: time, duration: int) -> None:
    message = await lead_conflict(db, teacher_id, day, at, duration)
    if message:
        raise ValueError(message)
