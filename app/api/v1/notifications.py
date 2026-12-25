"""Registro de teléfonos para las notificaciones push."""
import logging

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import get_current_teacher
from app.models.push_token import PushToken
from app.models.teacher import Teacher

router = APIRouter()
logger = logging.getLogger(__name__)


class Device(BaseModel):
    token: str = Field(..., min_length=10, max_length=255, pattern=r"^Expo(nent)?PushToken\[.+\]$")
    platform: str = Field("android", max_length=10)


@router.post("/push-token", summary="Registrar este teléfono")
async def register_device(
    data: Device, db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(get_current_teacher)
):
    device = (await db.execute(select(PushToken).where(PushToken.token == data.token))).scalars().first()
    if device is None:
        db.add(PushToken(teacher_id=current_teacher.id, token=data.token, platform=data.platform))
    else:
        # El teléfono pasó a otra cuenta: deja de recibir lo de la anterior
        device.teacher_id, device.platform = current_teacher.id, data.platform
    await db.commit()
    logger.info(f"[Push] Teléfono registrado: profesor {current_teacher.id}")
    return {"ok": True}


class Failure(BaseModel):
    reason: str = Field(..., max_length=500)


@router.post("/push-error", summary="La app no pudo registrar el teléfono")
async def report_failure(data: Failure, current_teacher: Teacher = Depends(get_current_teacher)):
    logger.warning(f"[Push] Profesor {current_teacher.id} sin registrar: {data.reason!r}")
    return {"ok": True}


@router.delete("/push-token", summary="Dejar de recibir en este teléfono")
async def unregister_device(
    token: str, db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(get_current_teacher)
):
    await db.execute(delete(PushToken).where(PushToken.token == token, PushToken.teacher_id == current_teacher.id))
    await db.commit()
    return {"ok": True}
