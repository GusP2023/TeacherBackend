"""
Utilidades puras para códigos de invitación.

Centraliza la generación y normalización de tokens de invitación para
reutilizarlas en CRUD, schemas Pydantic y endpoints sin dependencias circulares.
"""
import re
import secrets

# Alfabeto legible sin caracteres ambiguos (sin 0, O, 1, I, L)
INVITE_TOKEN_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
INVITE_TOKEN_LENGTH = 10
LEGACY_INVITE_TOKEN_LENGTH = 8
MAX_TOKEN_GENERATION_ATTEMPTS = 5


def generate_invite_token() -> str:
    """
    Genera un código de invitación de 10 caracteres del alfabeto legible
    en formato XXXXX-XXXXX (11 caracteres con el guion).
    """
    raw = "".join(secrets.choice(INVITE_TOKEN_ALPHABET) for _ in range(INVITE_TOKEN_LENGTH))
    return f"{raw[:5]}-{raw[5:]}"


def normalize_invite_token(raw: str) -> str:
    """
    Normaliza un código de invitación a su forma canónica.

    - Aplica strip y convierte a mayúsculas.
    - Elimina espacios, guiones y cualquier carácter no alfanumérico ASCII.
    - Longitud 10 -> "XXXXX-XXXXX"
    - Longitud 8  -> "XXXX-XXXX" (formato legado)
    - Cualquier otra longitud -> ValueError("Código de invitación inválido.")
    """
    if not isinstance(raw, str):
        raise ValueError("Código de invitación inválido.")

    cleaned = re.sub(r"[^A-Za-z0-9]", "", raw.strip()).upper()

    if len(cleaned) == INVITE_TOKEN_LENGTH:
        return f"{cleaned[:5]}-{cleaned[5:]}"
    if len(cleaned) == LEGACY_INVITE_TOKEN_LENGTH:
        return f"{cleaned[:4]}-{cleaned[4:]}"

    raise ValueError("Código de invitación inválido.")

