"""Envío por Resend. Si no está configurado, `enabled()` es False y quien llama lo avisa."""
import asyncio
import base64
import json
import logging
import urllib.error
import urllib.request

from app.core.config import settings

logger = logging.getLogger(__name__)

DISABLED_MESSAGE = "El envío por correo todavía no está configurado. Podés descargar el PDF."


def enabled() -> bool:
    return bool(settings.RESEND_API_KEY and settings.EMAIL_FROM)


def links_enabled() -> bool:
    """Los correos con enlace necesitan además la dirección del panel."""
    return enabled() and bool(settings.PANEL_URL)


def link(path: str) -> str:
    return settings.PANEL_URL.rstrip("/") + path


def _post(payload: dict) -> None:
    request = urllib.request.Request(
        "https://api.resend.com/emails",
        data=json.dumps(payload).encode(),
        headers={
            "Authorization": f"Bearer {settings.RESEND_API_KEY}",
            "Content-Type": "application/json",
            "User-Agent": "VirtuosoSuite",
        },
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        response.read()


async def send(to: list[str], subject: str, html: str, attachments: list[tuple[str, bytes]] | None = None) -> None:
    """Lanza RuntimeError si no se pudo enviar."""
    if not enabled():
        raise RuntimeError(DISABLED_MESSAGE)
    payload = {"from": settings.EMAIL_FROM, "to": to, "subject": subject, "html": html}
    if attachments:
        payload["attachments"] = [
            {"filename": name, "content": base64.b64encode(content).decode()} for name, content in attachments
        ]
    try:
        await asyncio.to_thread(_post, payload)
    except urllib.error.HTTPError as exc:
        logger.error(f"Resend {exc.code}: {exc.read()[:300]!r}")
        raise RuntimeError("El proveedor de correo rechazó el envío. Revisá el dominio y la clave.") from exc
    except OSError as exc:
        logger.error(f"Resend: {exc}")
        raise RuntimeError("No se pudo conectar con el proveedor de correo.") from exc


async def send_quietly(to: list[str], subject: str, html: str) -> bool:
    """Para avisos que no deben romper la operación principal."""
    try:
        await send(to, subject, html)
        return True
    except RuntimeError as exc:
        logger.warning(f"Correo no enviado ({subject}): {exc}")
        return False
