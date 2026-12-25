"""Guarda qué recorridos del panel ya vio cada persona, para no ofrecerlos en cada computadora."""
from fastapi import APIRouter, Depends, Path
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import get_current_teacher
from app.models.teacher import Teacher
from app.models.tour_view import TourView

router = APIRouter()


@router.get("", summary="Recorridos que ya vi")
async def list_seen(db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(get_current_teacher)):
    rows = await db.execute(select(TourView.tour_id).where(TourView.teacher_id == current_teacher.id))
    return list(rows.scalars().all())


@router.post("/{tour_id}", summary="Marcar un recorrido como visto")
async def mark_seen(
    tour_id: str = Path(..., max_length=40, pattern=r"^[a-z_]+$"),
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(get_current_teacher),
):
    if await db.get(TourView, (current_teacher.id, tour_id)) is None:
        db.add(TourView(teacher_id=current_teacher.id, tour_id=tour_id))
        await db.commit()
    return {"ok": True}
