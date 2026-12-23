"""Enlaces de un solo uso. En la base solo queda el hash."""
import hashlib
import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.office import AuthToken

VERIFY = "verify"
RESET = "reset"
_HOURS = {VERIFY: 48, RESET: 1}


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def issue(db: AsyncSession, teacher_id: int, purpose: str) -> str:
    """Anula los enlaces anteriores del mismo tipo y devuelve uno nuevo. No hace commit."""
    now = datetime.now(timezone.utc)
    await db.execute(update(AuthToken).where(
        AuthToken.teacher_id == teacher_id, AuthToken.purpose == purpose, AuthToken.used_at.is_(None)
    ).values(used_at=now))
    token = secrets.token_urlsafe(32)
    db.add(AuthToken(teacher_id=teacher_id, purpose=purpose, token_hash=_hash(token),
                     expires_at=now + timedelta(hours=_HOURS[purpose])))
    return token


async def consume(db: AsyncSession, token: str, purpose: str) -> int | None:
    """Id del usuario si el enlace vale; queda usado. No hace commit."""
    row = (await db.execute(
        select(AuthToken).where(AuthToken.token_hash == _hash(token), AuthToken.purpose == purpose)
        .with_for_update()
    )).scalar_one_or_none()
    now = datetime.now(timezone.utc)
    if row is None or row.used_at is not None or row.expires_at < now:
        return None
    row.used_at = now
    return row.teacher_id
