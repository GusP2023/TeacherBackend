"""
Módulo de seguridad - Autenticación y autorización

Funcionalidades:
- Hash y verificación de passwords con bcrypt
- Generación y validación de tokens JWT
- Dependency para proteger rutas (get_current_teacher)

Uso:
    from app.core.security import get_password_hash, verify_password, create_access_token
    
    # Hash password
    hashed = get_password_hash("mi_password")
    
    # Verificar password
    is_valid = verify_password("mi_password", hashed)
    
    # Crear JWT
    token = create_access_token({"sub": user_email})
"""

from datetime import datetime, timedelta, timezone
from typing import Optional
import secrets
import bcrypt
from jose import JWTError, jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.ext.asyncio import AsyncSession

from .config import settings
from .database import get_db

# Security scheme para Swagger UI
security = HTTPBearer()

TEMP_PASSWORD_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz"
TEMP_PASSWORD_LENGTH = 12

ALLOWED_MUST_CHANGE_PASSWORD_ROUTES = {
    ("GET", "/api/v1/teachers/me"),
    ("POST", "/api/v1/teachers/me/change-password"),
}


# POST que solo leen (o que deben funcionar siempre): permitidos con la suscripción vencida
READ_ONLY_ALLOWED_ROUTES = ALLOWED_MUST_CHANGE_PASSWORD_ROUTES | {
    ("POST", "/api/v1/auth/refresh"),
    ("POST", "/api/v1/sync/initial"),
    ("POST", "/api/v1/sync/verify-operations"),
    ("POST", "/api/v1/admin/personnel-payments/preview"),
    ("POST", "/api/v1/admin/academic-years/{year_id}/breaks/{break_id}/preview"),
}


def generate_temporary_password(length: int = TEMP_PASSWORD_LENGTH) -> str:
    """Genera una contraseña temporal aleatoria sin caracteres ambiguos."""
    return "".join(secrets.choice(TEMP_PASSWORD_ALPHABET) for _ in range(length))


# ========================================
# PASSWORD HASHING (con bcrypt directo)
# ========================================

def get_password_hash(password: str) -> str:
    """
    Hashea un password usando bcrypt.
    
    Args:
        password: Password en texto plano
        
    Returns:
        Password hasheado (string)
        
    Example:
        hashed = get_password_hash("mypassword123")
    """
    # bcrypt necesita bytes
    password_bytes = password.encode('utf-8')
    # gensalt() genera el salt automáticamente
    salt = bcrypt.gensalt()
    # hashpw retorna bytes, lo convertimos a string
    hashed = bcrypt.hashpw(password_bytes, salt)
    return hashed.decode('utf-8')


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """
    Verifica si un password coincide con su hash.
    
    Args:
        plain_password: Password en texto plano
        hashed_password: Password hasheado
        
    Returns:
        True si coinciden, False si no
        
    Example:
        is_valid = verify_password("mypassword123", hashed)
    """
    # Convertir a bytes
    password_bytes = plain_password.encode('utf-8')
    hashed_bytes = hashed_password.encode('utf-8')
    # Verificar
    return bcrypt.checkpw(password_bytes, hashed_bytes)


# ========================================
# JWT TOKEN
# ========================================

def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    """
    Crea un token JWT con sliding window (renovación automática).

    Args:
        data: Datos a incluir en el token (ej: {"sub": "user@email.com"})
        expires_delta: Tiempo de expiración (opcional, default: 30 días)

    Returns:
        Token JWT (string)

    Example:
        token = create_access_token({"sub": "user@example.com"})

    Note:
        Con sliding window, el token se renueva automáticamente si tiene
        menos de 25 días de vida restante cuando se usa (ver middleware).
    """
    to_encode = data.copy()

    if expires_delta:
        expire = datetime.now(timezone.utc) + expires_delta
    else:
        # Default: 30 días (43200 minutos) para sliding window
        expire = datetime.now(timezone.utc) + timedelta(
            minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES
        )

    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(
        to_encode,
        str(settings.SECRET_KEY),
        algorithm=str(settings.ALGORITHM)
    )
    return encoded_jwt


def create_user_token(user) -> str:
    """Token de sesión de un usuario, atado a la versión actual de su contraseña."""
    return create_access_token({"sub": user.email, "ver": getattr(user, "token_version", 0) or 0})


def ensure_token_current(payload: dict, user) -> None:
    """401 si la contraseña cambió después de emitido el token."""
    if payload.get("ver", 0) != (getattr(user, "token_version", 0) or 0):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="La sesión se cerró porque cambió la contraseña. Volvé a iniciar sesión.",
            headers={"WWW-Authenticate": "Bearer"},
        )


def decode_token(token: str) -> dict:
    """
    Decodifica y valida un token JWT.

    Args:
        token: Token JWT a decodificar

    Returns:
        Payload del token (dict)

    Raises:
        HTTPException: Si el token es inválido o expirado

    Example:
        payload = decode_token(token)
        email = payload.get("sub")
    """
    try:
        payload = jwt.decode(
            token,
            str(settings.SECRET_KEY),
            algorithms=[str(settings.ALGORITHM)]
        )
        return payload
    except JWTError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="No se pudo validar las credenciales",
            headers={"WWW-Authenticate": "Bearer"},
        )


def should_refresh_token(token: str, refresh_threshold_days: int = 25) -> bool:
    """
    Determina si un token debe ser refrescado basándose en su tiempo de vida restante.

    Args:
        token: Token JWT a verificar
        refresh_threshold_days: Días mínimos de vida restante para NO refrescar (default: 25)
                               Si le quedan menos de 25 días, se debe refrescar.

    Returns:
        True si el token debe ser refrescado, False si aún es válido por suficiente tiempo

    Example:
        if should_refresh_token(token):
            new_token = refresh_access_token(token)

    Note:
        Configurado para tokens de 30 días:
        - Si tiene 26-30 días restantes: NO refrescar
        - Si tiene 0-25 días restantes: SÍ refrescar (se emitirá nuevo token de 30 días)
    """
    try:
        payload = jwt.decode(
            token,
            settings.SECRET_KEY,
            algorithms=[settings.ALGORITHM],
            options={"verify_exp": False}  # No validar expiración aquí
        )

        exp_timestamp = payload.get("exp")
        if not exp_timestamp:
            return True  # Si no tiene exp, refrescar

        expire_datetime = datetime.fromtimestamp(exp_timestamp, tz=timezone.utc)
        now = datetime.now(timezone.utc)

        time_remaining = expire_datetime - now

        # Si le quedan menos de X días, refrescar
        return time_remaining < timedelta(days=refresh_threshold_days)

    except JWTError:
        return False  # Si el token es inválido, no intentar refrescar


def refresh_access_token(token: str) -> str:
    """
    Refresca un token JWT válido, emitiendo uno nuevo con 30 días adicionales.

    Args:
        token: Token JWT actual (debe ser válido)

    Returns:
        Nuevo token JWT con 30 días de expiración

    Raises:
        HTTPException: Si el token actual es inválido o expirado

    Example:
        new_token = refresh_access_token(old_token)

    Note:
        Esta función valida que el token sea legítimo antes de emitir uno nuevo.
        Solo refresca el timestamp de expiración, mantiene el mismo payload (sub, etc).
    """
    # Validar y extraer payload del token actual
    payload = decode_token(token)  # Esto valida que sea legítimo

    email = payload.get("sub")
    if not email:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token inválido - sin email"
        )

    # Crear nuevo token con el mismo email pero nueva expiración
    new_token = create_access_token({"sub": email, "ver": payload.get("ver", 0)})
    return new_token


# ========================================
# DEPENDENCY PARA FASTAPI
# ========================================

async def get_current_teacher(
    request: Request,
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: AsyncSession = Depends(get_db)
):
    """
    Dependency para proteger rutas - obtiene el teacher autenticado.
    
    Verifica el token JWT y retorna el objeto Teacher.
    
    Usage:
        @app.get("/protected")
        async def protected_route(
            current_teacher: Teacher = Depends(get_current_teacher)
        ):
            return {"teacher": current_teacher.name}
    
    Raises:
        HTTPException 401: Si el token es inválido o el teacher no existe
    """
    # Extraer token
    token = credentials.credentials
    
    # Decodificar token
    payload = decode_token(token)
    email: str | None = payload.get("sub")
    
    if email is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="No se pudo validar las credenciales",
            headers={"WWW-Authenticate": "Bearer"},
        )
    
    # Buscar teacher en BD
    from app.crud import teacher as teacher_crud
    teacher_obj = await teacher_crud.get_by_email(db, email)
    
    if teacher_obj is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Teacher no encontrado",
            headers={"WWW-Authenticate": "Bearer"},
        )

    ensure_token_current(payload, teacher_obj)

    if not teacher_obj.active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Cuenta desactivada.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if teacher_obj.must_change_password:
        route = request.scope.get("route")
        route_path = getattr(route, "path", None)
        method = (request.method or "").upper()
        if (method, route_path) not in ALLOWED_MUST_CHANGE_PASSWORD_ROUTES:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Debés cambiar tu contraseña para continuar.",
            )

    # Suscripción vencida o suspendida: solo lectura (el superadmin y el cambio de contraseña no)
    method = (request.method or "").upper()
    if method not in ("GET", "HEAD", "OPTIONS") and not getattr(teacher_obj, "is_superadmin", False):
        route_path = getattr(request.scope.get("route"), "path", None)
        if (method, route_path) not in READ_ONLY_ALLOWED_ROUTES:
            from app.services import subscriptions
            await subscriptions.ensure_writable(db, teacher_obj.organization_id)

    return teacher_obj


# ========================================
# CONTROL DE ROLES
# ========================================

def require_role(*allowed_roles: str):
    """
    Dependency que verifica que el teacher autenticado tenga uno de los roles permitidos.

    Uso en endpoints:
        @router.post("/admin/invite")
        async def invite(teacher = Depends(require_role('org_admin'))):
            ...

        @router.post("/jobs/regenerate")
        async def regen(teacher = Depends(require_role('org_admin', 'teacher'))):
            ...

    Raises:
        403: Si el teacher no tiene el rol requerido
    """
    async def _check(
        current_teacher = Depends(get_current_teacher)
    ):
        if current_teacher.role not in allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    f"Permisos insuficientes. "
                    f"Se requiere uno de: {', '.join(allowed_roles)}. "
                    f"Tu rol actual: {current_teacher.role}"
                ),
            )
        return current_teacher
    return _check


def require_permission(permission: str):
    """
    Dependency que verifica que el teacher autenticado tenga un permiso específico
    según sus permisos resueltos (defaults del rol + custom_permissions).
    Reemplaza require_role() como mecanismo principal de autorización.
    """
    async def _check(current_teacher=Depends(get_current_teacher)):
        from app.core.permissions import resolve_permissions
        perms = resolve_permissions(
            current_teacher.role,
            current_teacher.organization_id,
            current_teacher.custom_permissions,
        )
        if not perms.get(permission, False):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Permiso requerido: {permission}",
            )
        return current_teacher
    return _check


def require_any_permission(*permissions: str):
    """
    Dependency que verifica que el teacher autenticado tenga al menos uno de los
    permisos indicados según sus permisos resueltos (defaults del rol + custom_permissions).
    """
    async def _check(current_teacher=Depends(get_current_teacher)):
        from app.core.permissions import resolve_permissions
        perms = resolve_permissions(
            current_teacher.role,
            current_teacher.organization_id,
            current_teacher.custom_permissions,
        )
        if not any(perms.get(perm, False) for perm in permissions):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Permiso requerido (uno de): {', '.join(permissions)}",
            )
        return current_teacher
    return _check


async def require_superadmin(current_teacher=Depends(get_current_teacher)):
    """Solo el dueño del SaaS."""
    if not getattr(current_teacher, "is_superadmin", False):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Solo para el superadmin.")
    return current_teacher


async def require_panel_member(
    current_teacher=Depends(require_role("org_admin", "coordinator", "administrative")),
):
    """
    Dependency que permite el acceso a miembros del panel administrativo
    (org_admin, coordinator, administrative) pertenecientes a una organización.
    """
    if not current_teacher.organization_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tu cuenta no está asociada a ninguna organización.",
        )
    return current_teacher


async def get_current_teacher_ws(
    token: str,
    db: AsyncSession = Depends(get_db)
):
    """
    Autenticación para WebSocket connections

    Similar a get_current_teacher pero recibe el token directamente
    en lugar de usar HTTPBearer (que no funciona con WebSockets)

    Args:
        token: JWT token from query parameter
        db: Database session

    Returns:
        Teacher object if valid

    Raises:
        Exception: Si el token es inválido o el teacher no existe
    """
    # Decodificar token
    payload = decode_token(token)
    email: str | None = payload.get("sub")

    if email is None:
        raise Exception("Token inválido - sin email")

    # Buscar teacher en BD
    from app.crud import teacher as teacher_crud
    from app.core.database import async_session_maker

    async with async_session_maker() as session:
        teacher_obj = await teacher_crud.get_by_email(session, email)

    if teacher_obj is None:
        raise Exception("Teacher no encontrado")

    ensure_token_current(payload, teacher_obj)

    if not teacher_obj.active:
        raise Exception("Cuenta desactivada.")

    if teacher_obj.must_change_password:
        raise Exception("Debés cambiar tu contraseña para continuar.")

    return teacher_obj