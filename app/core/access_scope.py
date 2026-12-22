# pyright: strict
"""
Helpers de alcance organizacional para control de acceso por ID.

Regla de alcance:
- Con alcance (`org.access_all_teachers`): puede acceder a recursos de cualquier
  profesor perteneciente a la misma organización.
- Sin alcance: solo puede acceder a sus propios recursos (`owner_teacher_id == current_teacher.id`).
- Independientes (`organization_id is None`): nunca tienen alcance sobre otros
  profesores; solo pueden acceder a sus propios recursos.
"""

from typing import Any, Protocol

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import resolve_permissions  # pyright: ignore[reportUnknownVariableType]
from app.models.teacher import Teacher

SCOPE_PERMISSION: str = "org.access_all_teachers"
DEFAULT_FORBIDDEN_DETAIL: str = "No tienes permiso para realizar esta acción"


class TeacherScopeSubject(Protocol):
    """Protocolo mínimo que satisface `Teacher` y mocks (`SimpleNamespace`) en tests."""

    id: int
    role: str
    organization_id: int | None
    custom_permissions: dict[str, Any] | None


def has_org_scope(current_teacher: TeacherScopeSubject) -> bool:
    """
    Indica si `current_teacher` tiene alcance organizacional sobre otros profesores.

    Regla:
    - Independientes (`organization_id is None`): siempre `False`, incluso cuando
      `resolve_permissions` les otorgue todos los permisos como `org_admin`.
    - Miembros de una organización: reutiliza `resolve_permissions` (misma
      resolución que `require_permission`) y consulta `org.access_all_teachers`.
    """
    if current_teacher.organization_id is None:
        return False

    perms = resolve_permissions(
        current_teacher.role,
        current_teacher.organization_id,
        current_teacher.custom_permissions,
    )
    return bool(perms.get(SCOPE_PERMISSION, False))


async def ensure_teacher_access(
    db: AsyncSession,
    current_teacher: TeacherScopeSubject,
    owner_teacher_id: int,
    detail: str = DEFAULT_FORBIDDEN_DETAIL,
) -> None:
    """
    Verifica que `current_teacher` pueda acceder a un recurso cuyo dueño es `owner_teacher_id`.

    Regla:
    - Con alcance: cualquier profesor de la misma organización.
    - Sin alcance: solo lo propio (`owner_teacher_id == current_teacher.id`).
    - Independientes (org nula): solo lo propio.

    Lanza `HTTPException(403)` con `detail` si el acceso no está permitido.
    """
    if owner_teacher_id == current_teacher.id:
        return

    if not has_org_scope(current_teacher):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=detail,
        )

    result = await db.execute(
        select(Teacher).where(Teacher.id == owner_teacher_id)
    )
    owner_teacher = result.scalar_one_or_none()

    if (
        owner_teacher is None
        or owner_teacher.organization_id != current_teacher.organization_id
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=detail,
        )
