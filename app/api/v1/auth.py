"""
Authentication endpoints - Login & Register
"""

from decimal import Decimal
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.compensation import DEFAULT_TARIFF_GROUP, DEFAULT_TARIFF_INDIVIDUAL
from app.core.database import get_db
from app.core.limiter import limiter
from app.core.logging import log_event, Actions
from app.core.security import create_access_token, security, should_refresh_token, refresh_access_token, decode_token
from app.crud import teacher
from app.crud import organization as org_crud
from app.crud import invitation as invitation_crud
from app.schemas.auth import Login, Token
from app.schemas.teacher import TeacherCreate, TeacherResponse
from app.schemas.organization import OrganizationCreate
from app.schemas.invitation import AcceptInviteRequest, InviteInfoRequest, InviteInfoResponse
from app.models.teacher import Teacher

from app.models.subscription import Subscription
from app.services import subscriptions

router = APIRouter()


@router.post("/login", response_model=Token)
@limiter.limit("10/minute")  # Máx 10 intentos por minuto por IP
async def login(
    request: Request,          # requerido por slowapi
    credentials: Login,
    db: AsyncSession = Depends(get_db)
):
    """
    Login endpoint con rate limiting (10 intentos/min por IP).
    Registra en security_logs tanto éxitos como fallos.
    """
    normalized_email = credentials.email.strip().lower()
    teacher_obj = await teacher.authenticate(
        db,
        email=normalized_email,
        password=credentials.password
    )

    if not teacher_obj:
        # Loguear intento fallido (sin teacher_id porque no sabemos quién es)
        await log_event(
            db, request,
            action=Actions.LOGIN_FAILED,
            success=False,
            detail=f"email: {credentials.email}",
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Email o contraseña incorrectos",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not teacher_obj.active:
        await log_event(
            db, request,
            action=Actions.LOGIN_FAILED,
            teacher_id=teacher_obj.id,
            success=False,
            detail=f"cuenta desactivada: {teacher_obj.email}",
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tu cuenta está desactivada. Contactá a tu institución.",
        )

    access_token = create_access_token(data={"sub": teacher_obj.email})

    # Loguear login exitoso
    await log_event(
        db, request,
        action=Actions.LOGIN_SUCCESS,
        teacher_id=teacher_obj.id,
        detail=teacher_obj.email,
    )

    return Token(access_token=access_token, token_type="bearer")


@router.post("/register", response_model=Token, status_code=status.HTTP_201_CREATED)
@limiter.limit("5/minute")
async def register(
    request: Request,
    teacher_data: TeacherCreate,
    org_name: str = "Mi Escuela",
    db: AsyncSession = Depends(get_db)
):
    """
    Registro de nueva escuela.

    Crea:
    1. Una Organization nueva con el nombre indicado (default: "Mi Escuela")
    2. El teacher con rol org_admin, asociado a esa organización

    Uso: POST /auth/register?org_name=Escuela+Armonía

    El teacher queda como administrador de su propia escuela y puede
    invitar a otros teachers desde /admin/invite.

    Raises:
        400: Si el email ya está registrado
    """
    # Verificar email único (normalizado a minúsculas)
    normalized_email = teacher_data.email.strip().lower()
    existing_teacher = await teacher.get_by_email(db, email=normalized_email)
    if existing_teacher:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"El email {normalized_email} ya está registrado",
        )

    # 1. Crear la organización
    org = await org_crud.create(db, OrganizationCreate(name=org_name))

    # 2. Crear el teacher como org_admin de esa organización
    new_teacher = await teacher.create(
        db,
        teacher_data.model_copy(update={"email": normalized_email}),
    )

    # 3. Asociar teacher → organización con rol org_admin
    new_teacher.organization_id = org.id
    new_teacher.role = "org_admin"
    # El registro independiente nace en el plan gratuito
    db.add(Subscription(organization_id=org.id, plan="independent_free", status="active", grace_days=7))
    await db.commit()
    await db.refresh(new_teacher)

    await log_event(
        db, request,
        action=Actions.REGISTER,
        teacher_id=new_teacher.id,
        detail=f"org: {org.name} ({org.slug})",
    )

    access_token = create_access_token(data={"sub": new_teacher.email})
    return Token(access_token=access_token, token_type="bearer")


@router.post("/invite-info", response_model=InviteInfoResponse)
@limiter.limit("10/minute")
async def invite_info(
    request: Request,
    data: InviteInfoRequest,
    db: AsyncSession = Depends(get_db),
):
    """
    Consulta pública (sin consumir ni modificar) la información mínima de una
    invitación válida a partir de su token normalizado.
    """
    invitation = await invitation_crud.get_by_token(db, data.token)

    if not invitation:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Token de invitación inválido.",
        )

    if not invitation.is_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Esta invitación ya fue usada o expiró. Solicita una nueva al administrador.",
        )

    return InviteInfoResponse(
        organization_name=invitation.organization.name if invitation.organization else "",
        role=invitation.role,
        email=invitation.email,
        name=invitation.name,
        expires_at=invitation.expires_at,
    )


@router.post("/accept-invite", response_model=Token, status_code=status.HTTP_201_CREATED)
@limiter.limit("10/minute")
async def accept_invite(
    request: Request,
    data: AcceptInviteRequest,
    db: AsyncSession = Depends(get_db),
):
    """
    Aceptar una invitación y crear cuenta.

    El token de invitación es generado por el org_admin desde POST /admin/invite.
    El invitado recibe el token (por email o WhatsApp) y lo usa aquí para
    crear su cuenta con el rol pre-asignado.

    Raises:
        400: Token inválido, expirado, ya usado o email distinto al invitado
        409: El email del invitado ya tiene cuenta
    """
    # Buscar la invitación
    invitation = await invitation_crud.get_by_token(db, data.token)

    if not invitation:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Token de invitación inválido.",
        )

    if not invitation.is_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Esta invitación ya fue usada o expiró. Solicita una nueva al administrador.",
        )

    # Verificar que el email coincida con el de la invitación (sin distinguir mayúsculas)
    normalized_email = data.email.strip().lower()
    if normalized_email != (invitation.email or "").strip().lower():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Este código fue emitido para otro email. Pedile a tu institución que lo corrija.",
        )

    # Verificar que el email elegido por el profesor no tenga cuenta
    existing = await teacher.get_by_email(db, email=normalized_email)
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"El email {normalized_email} ya está registrado. Usa otro email.",
        )

    resolved_name = (data.name or "").strip() or (invitation.name or "").strip()
    if not resolved_name:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El nombre es obligatorio.",
        )

    invitation_id = invitation.id
    organization_id = invitation.organization_id
    role = invitation.role
    inv_is_instructor = True if invitation.is_instructor is None else bool(invitation.is_instructor)
    inv_payment_mode = invitation.payment_mode or "per_class"
    inv_monthly_salary = None if inv_payment_mode == "per_class" else invitation.monthly_salary
    inv_tariff_individual = (
        invitation.tariff_individual
        if invitation.tariff_individual is not None
        else DEFAULT_TARIFF_INDIVIDUAL
    )
    inv_tariff_group = (
        invitation.tariff_group
        if invitation.tariff_group is not None
        else DEFAULT_TARIFF_GROUP
    )

    await subscriptions.ensure_writable(db, organization_id)
    await subscriptions.ensure_can_add_staff(db, organization_id)

    try:
        # Reclamar la invitación de forma atómica antes de crear el Teacher (sin commit)
        claimed = await invitation_crud.claim_for_use(db, invitation_id)
        if not claimed:
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Esta invitación ya fue usada o expiró. Solicita una nueva al administrador.",
            )

        # La ficha de remuneración sale de la invitación (se ignoran tariff_* del body)
        teacher_data = TeacherCreate(
            email=normalized_email,
            name=resolved_name,
            phone=data.phone,
            password=data.password,
            tariff_individual=inv_tariff_individual,
            tariff_group=inv_tariff_group,
        )
        new_teacher = await teacher.create(db, teacher_data, commit=False)

        # Asociar organización, rol y ficha completa en la misma transacción
        new_teacher.organization_id = organization_id
        new_teacher.role = role
        new_teacher.is_instructor = inv_is_instructor
        new_teacher.payment_mode = inv_payment_mode
        new_teacher.monthly_salary = inv_monthly_salary

        await db.commit()
        await db.refresh(new_teacher)
    except HTTPException:
        raise
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"El email {data.email} ya está registrado. Usa otro email.",
        )
    except Exception:
        await db.rollback()
        raise

    teacher_email = new_teacher.email
    teacher_id = new_teacher.id

    try:
        await log_event(
            db,
            request,
            action=Actions.INVITE_ACCEPTED,
            teacher_id=teacher_id,
            resource="invitation",
            resource_id=invitation_id,
            detail=f"teacher_id={teacher_id}, organization_id={organization_id}, invitation_id={invitation_id}",
        )
    except Exception:
        # El logging nunca debe afectar una respuesta ya confirmada
        pass

    access_token = create_access_token(data={"sub": teacher_email})
    return Token(access_token=access_token, token_type="bearer")


# ========================================
# FIX 2: ENDPOINT DE REFRESH DE TOKEN
# ========================================
@router.post("/refresh", response_model=Token)
async def refresh_token(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: AsyncSession = Depends(get_db),
):
    """
    Refresh endpoint - Refrescar token JWT expirado o próximo a expirar
    
    CRÍTICO: Este endpoint debe aceptar tokens expirados para poder refrescarlos.
    Por eso NO usa decode_token() que valida expiración, sino jwt.decode()
    con options={"verify_exp": False}.
    
    Esta es la base del auto-refresh en el frontend (Fix 2).
    El interceptor de client.ts llama a este endpoint cuando recibe 401,
    permitiendo que el usuario continúe sin desconectarse.
    
    Args:
        credentials: Bearer token del usuario (puede estar expirado)
    
    Returns:
        Token JWT nuevo con 30 días de validez
    
    Raises:
        401: Si el token es inválido sintácticamente, está corrupto, o la cuenta fue desactivada
        
    Example:
        POST /auth/refresh
        Authorization: Bearer {expired_token}
        
        Response:
        {
            "access_token": "{new_token}",
            "token_type": "bearer"
        }
    """
    from jose import jwt, JWTError
    from app.core.config import settings
    
    token = credentials.credentials
    
    # Decodificar token SIN validar expiración (aceptar tokens expirados)
    try:
        payload = jwt.decode(
            token,
            settings.SECRET_KEY,
            algorithms=[settings.ALGORITHM],
            options={"verify_exp": False}  # ← CRÍTICO: Permitir tokens expirados
        )
        
        email = payload.get("sub")
        if not email:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Token inválido - sin email",
                headers={"WWW-Authenticate": "Bearer"}
            )

        teacher_obj = await teacher.get_by_email(db, email)
        if not teacher_obj:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Teacher no encontrado",
                headers={"WWW-Authenticate": "Bearer"},
            )
        if not teacher_obj.active:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Cuenta desactivada.",
                headers={"WWW-Authenticate": "Bearer"},
            )

        # Crear nuevo token con 30 días de validez manteniendo el email guardado en sub
        new_token = create_access_token({"sub": teacher_obj.email})
        return Token(access_token=new_token, token_type="bearer")
        
    except JWTError as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Token inválido o corrupto: {str(e)}",
            headers={"WWW-Authenticate": "Bearer"}
        )
