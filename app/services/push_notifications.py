"""
Envía al teléfono el aviso recién creado, por el servicio de Expo (que entrega con la clave FCM
cargada en EAS). Nunca demora ni rompe la operación que lo originó.
"""
import asyncio
import json
import logging
import urllib.request

from sqlalchemy import delete, select

from app.core.database import async_session_maker
from app.models.push_token import PushToken
from app.models.recovery import TeacherNotice

logger = logging.getLogger(__name__)

EXPO_URL = "https://exp.host/--/api/v2/push/send"
# El mismo canal que crea la app (classNotifications.ANDROID_CHANNEL_ID)
CHANNEL = "profesorsys_classes_v2"

_running: set[asyncio.Task] = set()


def schedule(teacher_ids, tag: str | None = None) -> None:
    """Lanza el envío sin esperarlo."""
    ids = list(dict.fromkeys(teacher_ids))
    if not ids:
        return
    task = asyncio.create_task(send(ids, tag))
    _running.add(task)
    task.add_done_callback(_running.discard)


async def build_messages(db, teacher_ids: list[int], tag: str | None = None) -> list[dict]:
    """
    Un mensaje por teléfono con el último aviso sin leer de su profesor.
    Con `tag`, el push nuevo reemplaza al anterior del mismo asunto (Android: tag; iOS: collapseId).
    """
    replace = {"tag": tag, "collapseId": tag} if tag else {}
    messages: list[dict] = []
    for teacher_id in teacher_ids:
        tokens = (await db.execute(
            select(PushToken.token).where(PushToken.teacher_id == teacher_id)
        )).scalars().all()
        if not tokens:
            continue
        notice = (await db.execute(
            select(TeacherNotice)
            .where(TeacherNotice.teacher_id == teacher_id, TeacherNotice.read_at.is_(None))
            .order_by(TeacherNotice.id.desc()).limit(1)
        )).scalars().first()
        if notice is None:
            continue
        messages += [
            {"to": token, "title": notice.title, "body": notice.body, "sound": "default",
             "priority": "high", "channelId": CHANNEL, "data": {"noticeId": notice.id}, **replace}
            for token in tokens
        ]
    return messages


def _post(messages: list[dict]) -> list[dict]:
    request = urllib.request.Request(
        EXPO_URL, data=json.dumps(messages).encode(),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.load(response).get("data", [])


async def send(teacher_ids: list[int], tag: str | None = None) -> None:
    try:
        async with async_session_maker() as db:
            messages = await build_messages(db, teacher_ids, tag)
        for start in range(0, len(messages), 100):
            batch = messages[start:start + 100]
            results = await asyncio.to_thread(_post, batch)
            dead = []
            for message, result in zip(batch, results):
                if result.get("status") != "error":
                    continue
                error = (result.get("details") or {}).get("error")
                logger.warning(f"[Push] No entregado: {error or result.get('message')}")
                if error == "DeviceNotRegistered":
                    dead.append(message["to"])
            if dead:
                async with async_session_maker() as db:
                    await db.execute(delete(PushToken).where(PushToken.token.in_(dead)))
                    await db.commit()
        if messages:
            logger.info(f"[Push] {len(messages)} enviado(s) a {len(teacher_ids)} profesor(es)")
    except Exception as e:
        logger.warning(f"[Push] No se pudo enviar: {e}")
