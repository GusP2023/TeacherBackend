"""
Authentication endpoints - Login & Register
"""

from datetime import date
from decimal import Decimal
from html import escape
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.compensation import DEFAULT_TARIFF_GROUP, DEFAULT_TARIFF_INDIVIDUAL
from app.core.database import get_db
from app.core.limiter import limiter
from app.core.logging import log_event, Actions
from app.core.security import create_access_token, create_user_token, ensure_token_current, get_password_hash, security, should_refresh_token, refresh_access_token, decode_token
from app.crud import teacher
from app.crud import organization as org_crud
from app.crud import invitation as invitation_crud
from app.schemas.auth import Login, Token
from app.schemas.teacher import TeacherCreate, TeacherResponse
from app.schemas.organization import OrganizationCreate
from app.schemas.invitation import AcceptInviteRequest, InviteInfoRequest, InviteInfoResponse
from app.models.teacher import Teacher

from app.models.subscription import Subscription
from app.services import auth_tokens, email, subscriptions

router = APIRouter()

_LINK_SENT = {"detail": "Si ese correo tiene una cuenta, te enviamos un enlace."}


class VerificationPending(BaseModel):
    verification_required: bool = True
    email: str
    sent: bool = True


class EmailOnly(BaseModel):
    email: EmailStr


class TokenOnly(BaseModel):
    token: str = Field(..., min_length=20, max_length=200)


class ResetPassword(TokenOnly):
    password: str = Field(..., min_length=8, max_length=100)


async def _send_verification(db: AsyncSession, user: Teacher) -> bool:
    token = await auth_tokens.issue(db, user.id, auth_tokens.VERIFY)
    await db.commit()
    url = email.link(f"/verificar?token={token}")
    return await email.send_quietly(
        [user.email], "Verificá tu correo - Virtuoso Suite",
        f'<p>Hola {escape(user.name)},</p><p><a href="{url}">Tocá acá para activar tu cuenta</a>. '
        "El enlace vale 48 horas.</p>",
    )


async def _notify_superadmins(db: AsyncSession, org_name: str, kind: str, owner: str) -> None:
    if not email.enabled():
        return
    admins = (await db.execute(
        select(Teacher.email).where(Teacher.is_superadmin == True, Teacher.active == True)  # noqa: E712
    )).scalars().all()
    if admins:
        label = "escuela" if kind == "school" else "profesor independiente"
        await email.send_quietly(
            list(admins), f"Cuenta nueva: {org_name}",
            f"<p>Se registró un {label}: <b>{escape(org_name)}</b> ({escape(owner)}).</p>",
        )


@router.get("/options", summary="Qué permite el registro")
async def auth_options():
    return {"email_enabled": email.links_enabled()}


@router.post("/verify-email", response_model=Token)
@limiter.limit("10/minute")
async def verify_email(request: Request, data: TokenOnly, db: AsyncSession = Depends(get_db)):
    user_id = await auth_tokens.consume(db, data.token, auth_tokens.VERIFY)
    user = await db.get(Teacher, user_id) if user_id else None
    if user is None or not user.active:
        raise HTTPException(status_code=400, detail="El enlace no vale o ya se usó. Pedí uno nuevo.")
    user.email_verified = True
    await db.commit()
    return Token(access_token=create_user_token(user))


@router.post("/resend-verification")
@limiter.limit("3/minute")
async def resend_verification(request: Request, data: EmailOnly, db: AsyncSession = Depends(get_db)):
    if email.links_enabled():
        user = await teacher.get_by_email(db, email=data.email.strip().lower())
        if user and user.active and user.email_verified is False:
            await _send_verification(db, user)
    return _LINK_SENT


@router.post("/forgot-password")
@limiter.limit("3/minute")
async def forgot_password(request: Request, data: EmailOnly, db: AsyncSession = Depends(get_db)):
    if not email.links_enabled():
        raise HTTPException(
            status_code=409,
            detail="La recuperación por correo todavía no está disponible. Pedile a tu administrador una contraseña temporal.",
        )
    user = await teacher.get_by_email(db, email=data.email.strip().lower())
    if user and user.active:
        token = await auth_tokens.issue(db, user.id, auth_tokens.RESET)
        await db.commit()
        url = email.link(f"/restablecer?token={token}")
        await email.send_quietly(
            [user.email], "Cambiar contraseña - Virtuoso Suite",
            f'<p><a href="{url}">Tocá acá para elegir una contraseña nueva</a>. El enlace vale 1 hora. '
            "Si no lo pediste, ignorá este correo.</p>",
        )
    return _LINK_SENT


@router.post("/reset-password", response_model=Token)
@limiter.limit("10/minute")
async def reset_password(request: Request, data: ResetPassword, db: AsyncSession = Depends(get_db)):
    user_id = await auth_tokens.consume(db, data.token, auth_tokens.RESET)
    user = await db.get(Teacher, user_id) if user_id else None
    if user is None or not user.active:
        raise HTTPException(status_code=400, detail="El enlace no vale o ya se usó. Pedí uno nuevo.")
    user.password_hash = get_password_hash(data.password)
    user.must_change_password = False
    user.email_verified = True  # abrió el enlace en ese correo
    user.token_version = (user.token_version or 0) + 1  # cierra las sesiones anteriores
    await db.commit()
    return Token(access_token=create_user_token(user))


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

    if getattr(teacher_obj, "email_verified", True) is False:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Todavía no verificaste tu correo. Revisá tu bandeja o pedí el enlace de nuevo desde el panel.",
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

    access_token = create_user_token(teacher_obj)

    # Loguear login exitoso
    await log_event(
        db, request,
        action=Actions.LOGIN_SUCCESS,
        teacher_id=teacher_obj.id,
        detail=teacher_obj.email,
    )

    return Token(access_token=access_token, token_type="bearer")


@router.post("/register", response_model=Token | VerificationPending, status_code=status.HTTP_201_CREATED)
@limiter.limit("5/minute")
async def register(
    request: Request,
    teacher_data: TeacherCreate,
    org_name: str = "Mi Escuela",
    kind: str = Query("independent", pattern="^(independent|school)$"),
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
    # Escuela: prueba gratis. Profesor independiente: plan gratuito sin vencimiento
    if kind == "school":
        db.add(Subscription(
            organization_id=org.id, plan=subscriptions.PLAN_SCHOOL, status="trial", grace_days=7,
            trial_ends_at=subscriptions.add_months(date.today(), subscriptions.SCHOOL_TRIAL_MONTHS),
        ))
    else:
        db.add(Subscription(organization_id=org.id, plan="independent_free", status="active", grace_days=7))
    # Sin correo configurado no hay forma de verificar: la cuenta queda activa
    verify = email.links_enabled()
    new_teacher.email_verified = not verify
    await db.commit()
    await db.refresh(new_teacher)

    await log_event(
        db, request,
        action=Actions.REGISTER,
        teacher_id=new_teacher.id,
        detail=f"org: {org.name} ({org.slug})",
    )

    await _notify_superadmins(db, org.name, kind, normalized_email)
    if verify:
        sent = await _send_verification(db, new_teacher)
        return VerificationPending(email=normalized_email, sent=sent)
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

        # Un token vencido se puede renovar, uno de una contraseña anterior no
        ensure_token_current(payload, teacher_obj)

        # Crear nuevo token con 30 días de validez manteniendo el email guardado en sub
        new_token = create_user_token(teacher_obj)
        return Token(access_token=new_token, token_type="bearer")
        
    except JWTError as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Token inválido o corrupto: {str(e)}",
            headers={"WWW-Authenticate": "Bearer"}
        )
