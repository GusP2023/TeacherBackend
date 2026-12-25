"""Correo con el acceso de una cuenta de personal nueva o restablecida."""
from html import escape

from app.core.config import settings
from app.services import email


async def send_temporary_password(teacher, temporary_password: str, *, created: bool) -> bool:
    """No rompe el alta si falla: devuelve False y el panel muestra la contraseña para entregarla a mano."""
    if not email.enabled():
        return False
    url = settings.APP_URL if teacher.is_instructor else settings.PANEL_URL
    label = "la app de profesores" if teacher.is_instructor else "el panel de administración"
    intro = "Te dimos de alta en Virtuoso Suite." if created else "Se restableció tu contraseña de Virtuoso Suite."
    access = f'<p>Entrá a {label}: <a href="{escape(url)}">{escape(url)}</a></p>' if url else ""
    html = (
        f"<p>Hola {escape(teacher.name)}:</p><p>{intro}</p>{access}"
        f"<p>Correo: <b>{escape(teacher.email)}</b><br>"
        f"Contraseña temporal: <b>{escape(temporary_password)}</b></p>"
        "<p>Al entrar te va a pedir cambiarla por una propia.</p>"
    )
    subject = "Tu acceso a Virtuoso Suite" if created else "Tu nueva contraseña temporal"
    return await email.send_quietly([teacher.email], subject, html)
