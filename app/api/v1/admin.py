"""
Admin endpoints — Gestión de la organización y sus teachers.

Solo accesibles por teachers con permisos administrativos reales de la organización.

Endpoints:
    POST   /admin/invite                         → Crear invitación para un nuevo teacher
    GET    /admin/invitations                    → Listar invitaciones de la organización
    PATCH  /admin/invitations/{id}               → Corregir email de invitación pendiente
    DELETE /admin/invitations/{id}               → Revocar/eliminar invitación pendiente
    GET    /admin/teachers                       → Listar teachers de la organización
    POST   /admin/teachers                       → Crear personal con contraseña temporal
    PATCH  /admin/teachers/{id}                  → Cambiar rol o desactivar un teacher
    PATCH  /admin/teachers/{id}/profile          → Editar perfil de un teacher
    POST   /admin/teachers/{id}/reset-password   → Restablecer contraseña temporal de un teacher
    GET    /admin/teachers/{id}/permissions      → Ver permisos efectivos de un teacher
    PATCH  /admin/teachers/{id}/permissions      → Configurar permisos individuales de un teacher
    GET    /admin/permissions/schema             → Ver qué permisos son configurables (con labels)
"""

from datetime import date, date as datetime_date, time as time_module, datetime as datetime_type, timedelta, time as time_type, timezone, datetime
from decimal import Decimal
from typing import Optional, Literal

# pyrefly: ignore [missing-import]
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
# pyrefly: ignore [missing-import]
from sqlalchemy.ext.asyncio import AsyncSession
# pyrefly: ignore [missing-import]
from sqlalchemy import select, or_, func, update, and_, case, delete
from sqlalchemy.exc import IntegrityError
# pyrefly: ignore [missing-import]
from sqlalchemy.orm import selectinload, joinedload
# pyrefly: ignore [missing-import]
from types import SimpleNamespace
from pydantic import BaseModel, Field, ConfigDict, model_validator

# pyrefly: ignore [missing-import]
from app.core.database import get_db
# pyrefly: ignore [missing-import]
from app.core.limiter import limiter
from app.core.logging import log_event, Actions
from app.core.access_scope import ensure_teacher_access, has_org_scope
from app.core.security import (
    require_role,
    require_permission,
    require_any_permission,
    require_panel_member,
    generate_temporary_password,
    get_password_hash,
)
from app.core.permissions import (
    PERMISSION_DEFAULTS,
    resolve_permissions,
)
from app.models.attendance import Attendance, AttendanceStatus
from app.models.branch import Branch
from app.models.branch_hours import BranchHours
from app.models.class_model import Class, ClassFormat, ClassType, ClassStatus
from app.models.event import Event, EVENT_TYPES, event_teachers, event_students
from app.models.room import Room
from app.models.schedule import DayOfWeek, Schedule
from app.models.student import Student
from app.models.teacher import Teacher, VALID_ROLES
from app.models.teacher_availability import TeacherAvailability
from app.models.enrollment import Enrollment, EnrollmentStatus
from app.services import recovery, license_guard, lead_guard
from app.services import institution, room_periods, staff_email
from sqlalchemy import delete as sql_delete
from app.models.room_period import RoomPeriod
from app.models.enrollment_note import EnrollmentNote
from app.models.billing_period import BillingPeriod, BillingPeriodStatus
from app.models.payment import Payment, PaymentConcept, PaymentMethod
from app.services import credit_service, license_service, single_class_credits
from app.models.credit_transaction import CreditTransaction, CreditTransactionSource, CreditTransactionReferenceType
from app.models.personnel_payment import PersonnelPayment, PersonnelPaymentStatus
from app.models.personnel_payment_audit import PersonnelPaymentAudit
from app.models.fee_discount import FeeDiscount, DiscountType
from app.models.expense import Expense, ExpenseCategory, ExpenseStatus
from app.models.expense_audit import ExpenseAudit, ExpenseAuditAction
from app.models.cash_account import CashAccount
from app.models.account_movement import AccountMovement, AccountMovementType
from app.models.recurring_expense_template import RecurringExpenseTemplate
from app.schemas.cash_account import (
    CashAccountCreate,
    CashAccountUpdate,
    CashAccountResponse,
    CashAccountOption,
    LedgerItem,
    LedgerSubItem,
    AccountLedgerResponse,
)
from app.schemas.account_movement import AccountMovementCreate, AccountTransferCreate, AccountMovementResponse
from app.schemas.recurring_expense_template import (
    RecurringExpenseTemplateCreate,
    RecurringExpenseTemplateUpdate,
    RecurringExpenseTemplateResponse,
)
from app.models.organization import Organization
from app.models.invitation import Invitation
from app.schemas.organization import OrganizationResponse, OrganizationUpdate
from app.schemas.invitation import InvitationCreate, InvitationResponse, InvitationUpdateEmail
from app.schemas.student import StudentResponse
from app.schemas.teacher import (
    TeacherResponse,
    TeacherDirectoryItem,
    TeacherUpdate,
    StaffCreate,
    StaffCreateResponse,
    ResetPasswordResponse,
)
from app.schemas.billing import (
    BillingPeriodResponse, BillingPeriodUpdate, BillingPeriodCreate,
    GenerateBillingPeriodsResponse, StudentBillingSummary,
    StudentBrief as BillingStudentBrief,
    EnrollmentBrief,
    PaymentCreate, PaymentResponse, PaymentVoidRequest,
    BillingPeriodWaiveRequest, BillingPeriodUnwaiveRequest,
)
from app.schemas.personnel_payment import (
    PersonnelPaymentPreviewRequest, PersonnelPaymentPreviewResponse,
    PersonnelPaymentCreate, PersonnelPaymentUpdate,
    PersonnelPaymentPayRequest, PersonnelPaymentRevertRequest,
    PersonnelPaymentResponse, PersonnelPaymentAuditResponse,
    PendingAlertTeacher, PendingMonth,
)
from app.api.v1.websocket import notify_data_change
import logging

from app.crud import invitation as invitation_crud
from app.crud import teacher as teacher_crud
from app.models.instrument import Instrument
from app.jobs.financial_jobs import generate_billing_periods
from app.services.financial_generator import calculate_teacher_payment

logger = logging.getLogger(__name__)

from app.services import subscriptions

router = APIRouter()


# ────────────────────────────────────────────────────
# INVITACIONES
# ────────────────────────────────────────────────────

async def _validate_invitation_email(
    db: AsyncSession,
    organization_id: int,
    raw_email: str,
    exclude_invitation_id: int | None = None,
) -> str:
    """
    Normaliza el email (strip + lower) y valida que no exista cuenta docente
    ni otra invitación pendiente en la misma organización.
    """
    normalized_email = raw_email.strip().lower()

    existing_teacher = await db.execute(
        select(Teacher.id).where(func.lower(Teacher.email) == normalized_email)
    )
    if existing_teacher.scalar_one_or_none() is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Ya existe una cuenta con ese email.",
        )

    now = datetime.now(timezone.utc)
    dup_query = select(Invitation.id).where(
        Invitation.organization_id == organization_id,
        func.lower(Invitation.email) == normalized_email,
        Invitation.used_at.is_(None),
        Invitation.expires_at > now,
    )
    if exclude_invitation_id is not None:
        dup_query = dup_query.where(Invitation.id != exclude_invitation_id)

    existing_invite = await db.execute(dup_query)
    if existing_invite.scalar_one_or_none() is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Ya hay una invitación pendiente para ese email. Podés corregirla o revocarla.",
        )

    return normalized_email


@router.post(
    "/invite",
    response_model=InvitationResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Crear invitación para un nuevo teacher",
)
async def create_invitation(
    data: InvitationCreate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.invite_teacher")),
):
    """
    Crea una invitación de 48h para que un nuevo usuario se una a la organización.

    El token generado se envía (manualmente por ahora) al invitado.
    El invitado lo usa en POST /auth/accept-invite para registrarse.
    """
    if not current_teacher.organization_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tu cuenta no está asociada a ninguna organización.",
        )

    await subscriptions.ensure_can_add_staff(db, current_teacher.organization_id)

    normalized_email = await _validate_invitation_email(
        db=db,
        organization_id=current_teacher.organization_id,
        raw_email=data.email,
    )

    invitation = await invitation_crud.create(
        db=db,
        data=data.model_copy(update={"email": normalized_email}),
        organization_id=current_teacher.organization_id,
        invited_by_id=current_teacher.id,
    )
    return invitation


@router.get(
    "/invitations",
    response_model=list[InvitationResponse],
    summary="Listar invitaciones de la organización",
)
async def list_invitations(
    only_pending: bool = False,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.invite_teacher")),
):
    """Lista todas las invitaciones de la organización. Filtrar pendientes con ?only_pending=true."""
    if not current_teacher.organization_id:
        return []
    return await invitation_crud.list_by_org(
        db, current_teacher.organization_id, only_pending=only_pending
    )


@router.patch(
    "/invitations/{invitation_id}",
    response_model=InvitationResponse,
    summary="Corregir el email de una invitación pendiente",
)
async def update_invitation_email(
    invitation_id: int,
    data: InvitationUpdateEmail,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.invite_teacher")),
):
    """
    Corrige el email de una invitación pendiente de la organización.
    No modifica token ni expires_at.
    """
    if not current_teacher.organization_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tu cuenta no está asociada a ninguna organización.",
        )

    invitation = await invitation_crud.get_by_id_and_org(
        db=db,
        invitation_id=invitation_id,
        organization_id=current_teacher.organization_id,
    )
    if not invitation:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Invitación no encontrada.",
        )

    if invitation.used_at is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="No se puede modificar una invitación que ya fue usada.",
        )

    normalized_email = await _validate_invitation_email(
        db=db,
        organization_id=current_teacher.organization_id,
        raw_email=data.email,
        exclude_invitation_id=invitation.id,
    )

    return await invitation_crud.update_email(db=db, invitation=invitation, email=normalized_email)


@router.delete(
    "/invitations/{invitation_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Revocar y eliminar una invitación pendiente",
)
async def delete_invitation(
    invitation_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.invite_teacher")),
):
    """Elimina una invitación de la organización si aún no fue usada."""
    if not current_teacher.organization_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tu cuenta no está asociada a ninguna organización.",
        )

    invitation = await invitation_crud.get_by_id_and_org(
        db=db,
        invitation_id=invitation_id,
        organization_id=current_teacher.organization_id,
    )
    if not invitation:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Invitación no encontrada.",
        )

    if invitation.used_at is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="No se puede eliminar una invitación que ya fue usada.",
        )

    await invitation_crud.delete_invitation(db=db, invitation=invitation)
    return None


# ────────────────────────────────────────────────────
# GESTIÓN DE TEACHERS DE LA ORGANIZACIÓN
# ────────────────────────────────────────────────────

@router.get(
    "/teachers",
    response_model=list[TeacherResponse],
    summary="Listar teachers de la organización",
)
async def list_org_teachers(
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.manage_users")),
):
    """Lista todos los teachers de la misma organización."""
    if not current_teacher.organization_id:
        return [current_teacher]

    result = await db.execute(
        select(Teacher).where(
            Teacher.organization_id == current_teacher.organization_id
        ).order_by(Teacher.name)
    )
    return result.scalars().all()


@router.get(
    "/teachers/directory",
    response_model=list[TeacherDirectoryItem],
    summary="Listar directorio básico de personal de la organización",
)
async def list_teachers_directory(
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_panel_member),
):
    """Lista los miembros de la organización con solo campos no sensibles para el panel."""
    result = await db.execute(
        select(Teacher)
        .options(selectinload(Teacher.instruments))
        .where(Teacher.organization_id == current_teacher.organization_id)
        .order_by(Teacher.name)
    )
    return result.scalars().all()


@router.post(
    "/teachers",
    response_model=StaffCreateResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Dar de alta personal directamente desde el panel con contraseña temporal",
)
@limiter.limit("10/minute")
async def create_org_staff(
    request: Request,
    response: Response,
    data: StaffCreate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.invite_teacher")),
):
    """
    Crea una cuenta de personal (teacher, coordinator o administrative) dentro de
    la organización del administrador con una contraseña temporal aleatoria y
    must_change_password=True.
    """
    if not current_teacher.organization_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tu cuenta no está asociada a ninguna organización.",
        )

    organization_id = current_teacher.organization_id
    admin_id = current_teacher.id

    normalized_email = await _validate_invitation_email(
        db=db,
        organization_id=organization_id,
        raw_email=data.email,
    )

    await subscriptions.ensure_can_add_staff(db, organization_id)

    temporary_password = generate_temporary_password()
    new_teacher = Teacher(
        email=normalized_email,
        password_hash=get_password_hash(temporary_password),
        name=data.name,
        phone=data.phone,
        organization_id=organization_id,
        role=data.role,
        active=True,
        must_change_password=True,
        is_superadmin=False,
        is_instructor=data.is_instructor,
        payment_mode=data.payment_mode,
        monthly_salary=data.monthly_salary,
        tariff_individual=data.tariff_individual,
        tariff_group=data.tariff_group,
        instruments=[],
    )

    db.add(new_teacher)
    try:
        await db.commit()
        await db.refresh(new_teacher)
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Ya existe una cuenta con ese email.",
        )

    permissions = resolve_permissions(
        role=new_teacher.role,
        organization_id=new_teacher.organization_id,
        custom_permissions=new_teacher.custom_permissions,
    )
    teacher_response = TeacherResponse.model_validate(new_teacher)
    teacher_response.permissions = permissions

    new_teacher_id = new_teacher.id
    try:
        await log_event(
            db,
            request,
            action=Actions.STAFF_CREATED,
            teacher_id=admin_id,
            resource="teacher",
            resource_id=new_teacher_id,
            detail=f"admin_id={admin_id}, teacher_id={new_teacher_id}, organization_id={organization_id}",
        )
    except Exception:
        pass

    email_sent = await staff_email.send_temporary_password(new_teacher, temporary_password, created=True)

    response.headers["Cache-Control"] = "no-store"
    return StaffCreateResponse(
        teacher=teacher_response,
        temporary_password=temporary_password,
        email_sent=email_sent,
    )


class AdminStudentResponse(StudentResponse):
    enrollments_count: int
    total_credits: int


@router.get(
    "/students",
    response_model=list[AdminStudentResponse],
    summary="Listar alumnos de la organización",
)
async def list_org_students(
    search: str | None = Query(None, description="Buscar por nombre"),
    teacher_id: int | None = Query(None, description="Filtrar por teacher_id"),
    active: bool | None = Query(None, description="Filtrar por estado activo"),
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("students.view_enrollment")),
):
    """Lista todos los alumnos de la organización."""
    # Sin alcance organizacional (org.access_all_teachers) solo se ve lo propio
    if not has_org_scope(current_teacher):
        if teacher_id is not None and teacher_id != current_teacher.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Solo podés ver tus propios alumnos.",
            )
        teacher_id = current_teacher.id

    if not current_teacher.organization_id:
        return []

    query = select(Student).join(Teacher).where(
        Teacher.organization_id == current_teacher.organization_id,
        Teacher.is_instructor == True,
    )

    if search:
        query = query.where(Student.name.ilike(f"%{search}%"))

    if teacher_id is not None:
        query = query.where(Student.teacher_id == teacher_id)

    if active is not None:
        query = query.where(Student.active == active)

    query = query.order_by(Student.name)
    result = await db.execute(query)
    students = result.scalars().all()

    if not students:
        return []

    student_ids = [student.id for student in students]
    enrollments_result = await db.execute(
        select(
            Enrollment.student_id,
            func.count(Enrollment.id),
            func.sum(Enrollment.credits),
        )
        .where(
            Enrollment.student_id.in_(student_ids),
            Enrollment.status == EnrollmentStatus.ACTIVE,
        )
        .group_by(Enrollment.student_id)
    )

    enrollment_stats = {
        row[0]: {
            "count": row[1],
            "sum": row[2] or 0,
        }
        for row in enrollments_result.all()
    }

    return [
        AdminStudentResponse(
            id=student.id,
            teacher_id=student.teacher_id,
            name=student.name,
            phone=student.phone,
            email=student.email,
            birthdate=student.birthdate,
            member_since=student.member_since,
            notes=student.notes,
            sync_id=str(student.sync_id) if student.sync_id is not None else None,
            active=enrollment_stats.get(student.id, {"count": 0})["count"] > 0,
            created_at=student.created_at,
            updated_at=student.updated_at,
            enrollments_count=enrollment_stats.get(student.id, {"count": 0})["count"],
            total_credits=enrollment_stats.get(student.id, {"sum": 0})["sum"],
        )
        for student in students
    ]


_HINT_ACADEMIC_REASSIGN = "Reasigná cada inscripción a otro profesor desde Alumnos (Editar inscripción) o desactivá a esta persona."
_HINT_CLASSES = "Es el historial de clases de esta persona y no se puede eliminar. Desactivala."
_HINT_HISTORICAL = "Es un registro histórico y no se puede eliminar. Desactivá a esta persona."

# (key, label, resolvable, hint)
TEACHER_DELETION_BLOCKERS_META: list[tuple[str, str, bool, str]] = [
    ("students", "Alumnos", True, _HINT_ACADEMIC_REASSIGN),
    ("enrollments", "Inscripciones", True, _HINT_ACADEMIC_REASSIGN),
    ("schedules", "Horarios", True, _HINT_ACADEMIC_REASSIGN),
    ("classes", "Clases", False, _HINT_CLASSES),
    ("enrollment_notes", "Notas de inscripción", True, _HINT_ACADEMIC_REASSIGN),
    ("event_teachers", "Eventos asignados", True, "Quitá a esta persona de los eventos asignados desde Agenda, o desactivala."),
    ("events", "Eventos creados", True, "Eliminá los eventos creados por esta persona desde Agenda, o desactivala."),
    ("invitations", "Invitaciones enviadas", True, "Revocá las invitaciones pendientes desde Profesores → Invitaciones, o desactivá a esta persona."),
    ("personnel_payments", "Pagos de personal", True, "Eliminá las liquidaciones pendientes desde Finanzas → Personal (si está pagada, revertila a pendiente primero)."),
    ("payments_created", "Cobros registrados por esta persona", False, _HINT_HISTORICAL),
    ("payments_voided", "Cobros anulados por esta persona", False, _HINT_HISTORICAL),
    ("account_movements", "Movimientos de caja registrados por esta persona", False, _HINT_HISTORICAL),
    ("expense_audit", "Pagos o reversiones de gastos realizados por esta persona", False, _HINT_HISTORICAL),
    ("personnel_payment_audit", "Pagos o reversiones de nómina realizados por esta persona", False, _HINT_HISTORICAL),
    ("credit_transactions", "Movimientos de créditos", False, _HINT_HISTORICAL),
    ("billing_periods", "Cuotas exoneradas", False, _HINT_HISTORICAL),
]

TEACHER_DELETION_BLOCKER_LABELS: list[tuple[str, str]] = [
    (key, label) for key, label, _, _ in TEACHER_DELETION_BLOCKERS_META
]


async def _get_teacher_deletion_blockers(
    db: AsyncSession,
    teacher_id: int,
) -> list[dict[str, str | int | bool]]:
    """
    Cuenta en una sola consulta todas las referencias que bloquean la eliminación
    de un usuario y devuelve únicamente aquellas con conteo > 0, incluyendo si son
    resolubles desde el panel y una pista accionable en español.
    """
    stmt = select(
        select(func.count()).select_from(Student).where(Student.teacher_id == teacher_id).scalar_subquery().label("students"),
        select(func.count()).select_from(Enrollment).where(Enrollment.teacher_id == teacher_id).scalar_subquery().label("enrollments"),
        select(func.count()).select_from(Schedule).where(Schedule.teacher_id == teacher_id).scalar_subquery().label("schedules"),
        select(func.count()).select_from(Class).where(Class.teacher_id == teacher_id).scalar_subquery().label("classes"),
        select(func.count()).select_from(EnrollmentNote).where(EnrollmentNote.teacher_id == teacher_id).scalar_subquery().label("enrollment_notes"),
        select(func.count()).select_from(event_teachers).where(event_teachers.c.teacher_id == teacher_id).scalar_subquery().label("event_teachers"),
        select(func.count()).select_from(Event).where(Event.created_by_id == teacher_id).scalar_subquery().label("events"),
        select(func.count()).select_from(Invitation).where(Invitation.invited_by_id == teacher_id).scalar_subquery().label("invitations"),
        select(func.count()).select_from(PersonnelPayment).where(PersonnelPayment.teacher_id == teacher_id).scalar_subquery().label("personnel_payments"),
        select(func.count()).select_from(Payment).where(Payment.created_by_teacher_id == teacher_id).scalar_subquery().label("payments_created"),
        select(func.count()).select_from(Payment).where(Payment.voided_by_teacher_id == teacher_id).scalar_subquery().label("payments_voided"),
        select(func.count()).select_from(AccountMovement).where(AccountMovement.created_by_teacher_id == teacher_id).scalar_subquery().label("account_movements"),
        select(func.count()).select_from(ExpenseAudit).where(ExpenseAudit.performed_by_teacher_id == teacher_id).scalar_subquery().label("expense_audit"),
        select(func.count()).select_from(PersonnelPaymentAudit).where(PersonnelPaymentAudit.performed_by_teacher_id == teacher_id).scalar_subquery().label("personnel_payment_audit"),
        select(func.count()).select_from(CreditTransaction).where(CreditTransaction.created_by == teacher_id).scalar_subquery().label("credit_transactions"),
        select(func.count()).select_from(BillingPeriod).where(BillingPeriod.waived_by_teacher_id == teacher_id).scalar_subquery().label("billing_periods"),
    )
    result = await db.execute(stmt)
    counts = result.mappings().one()
    return [
        {
            "key": key,
            "label": label,
            "count": int(counts[key]),
            "resolvable": resolvable,
            "hint": hint,
        }
        for key, label, resolvable, hint in TEACHER_DELETION_BLOCKERS_META
        if int(counts.get(key) or 0) > 0
    ]


class TeacherAdminUpdate(BaseModel):
    role: str | None = None
    active: bool | None = None


def _ensure_has_organization(current_teacher: Teacher) -> None:
    """
    403 si el usuario no pertenece a ninguna organización.

    Evita el cruce `Teacher.organization_id == None` (SQL: IS NULL) que permitiría a un
    usuario sin organización operar sobre otros usuarios también sin organización.
    """
    if current_teacher.organization_id is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Esta acción requiere pertenecer a una organización.",
        )


@router.patch(
    "/teachers/{teacher_id}",
    response_model=TeacherResponse,
    summary="Cambiar rol o desactivar un teacher de la organización",
)
async def update_org_teacher(
    request: Request,
    teacher_id: int,
    data: TeacherAdminUpdate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.change_teacher_role")),
):
    """
    Permite al org_admin:
    - Cambiar el rol de un teacher (teacher → coordinator, etc.)
    - Desactivar/reactivar una cuenta

    Restricciones:
    - No puede modificar su propia cuenta por este endpoint
    - El teacher debe pertenecer a la misma organización
    """
    _ensure_has_organization(current_teacher)

    if teacher_id == current_teacher.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No puedes modificar tu propia cuenta desde este endpoint. Usa /teachers/me.",
        )

    result = await db.execute(
        select(Teacher).where(
            Teacher.id == teacher_id,
            Teacher.organization_id == current_teacher.organization_id,
        )
    )
    target = result.scalar_one_or_none()

    if not target:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Teacher no encontrado en tu organización.",
        )

    if data.role is not None and data.role not in VALID_ROLES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Rol inválido. Opciones válidas: {', '.join(VALID_ROLES)}",
        )

    deactivating_admin = data.active is False and target.role == "org_admin"
    demoting_admin = (
        data.role is not None
        and data.role != "org_admin"
        and target.role == "org_admin"
    )
    if deactivating_admin or demoting_admin:
        other_admins_result = await db.execute(
            select(func.count(Teacher.id)).where(
                Teacher.organization_id == current_teacher.organization_id,
                Teacher.role == "org_admin",
                Teacher.active.is_(True),
                Teacher.id != target.id,
            )
        )
        if (other_admins_result.scalar_one() or 0) == 0:
            detail_msg = (
                "No se puede cambiar el rol del último administrador activo de la institución."
                if demoting_admin
                else "No se puede desactivar al último administrador de la institución."
            )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=detail_msg,
            )

    old_role = target.role
    old_active = target.active

    if data.role is not None:
        target.role = data.role

    if data.active is not None:
        target.active = data.active

    await db.commit()
    await db.refresh(target)

    admin_id = current_teacher.id
    organization_id = current_teacher.organization_id
    target_id = target.id

    if data.role is not None and target.role != old_role:
        try:
            await log_event(
                db,
                request,
                action=Actions.TEACHER_ROLE_CHANGED,
                teacher_id=admin_id,
                resource="teacher",
                resource_id=target_id,
                detail=f"admin_id={admin_id}, target_teacher_id={target_id}, old_role={old_role}, new_role={target.role}, organization_id={organization_id}",
            )
        except Exception:
            pass

    if data.active is not None and target.active != old_active:
        try:
            await log_event(
                db,
                request,
                action=Actions.TEACHER_ACTIVATED if target.active else Actions.TEACHER_DEACTIVATED,
                teacher_id=admin_id,
                resource="teacher",
                resource_id=target_id,
                detail=f"admin_id={admin_id}, target_teacher_id={target_id}, active={target.active}, organization_id={organization_id}",
            )
        except Exception:
            pass

    return target


@router.delete(
    "/teachers/{teacher_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Eliminar un usuario sin historial de la organización",
)
async def delete_org_teacher(
    request: Request,
    teacher_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_role("org_admin")),
):
    """
    Elimina permanentemente un usuario de la organización únicamente si no tiene
    historial académico, financiero ni de auditoría.

    Solo accesible por org_admin. No permite auto-eliminación ni eliminación de
    otros org_admin (deben degradarse primero).
    """
    if current_teacher.role != "org_admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Solo un administrador principal puede eliminar usuarios.",
        )

    if not current_teacher.organization_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tu cuenta no está asociada a ninguna organización.",
        )

    if teacher_id == current_teacher.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No podés eliminar tu propia cuenta.",
        )

    result = await db.execute(
        select(Teacher).where(
            Teacher.id == teacher_id,
            Teacher.organization_id == current_teacher.organization_id,
        )
    )
    target = result.scalar_one_or_none()
    if not target:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Usuario no encontrado en tu organización.",
        )

    if target.role == "org_admin":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No se puede eliminar un administrador. Cambiá su rol primero.",
        )

    blockers = await _get_teacher_deletion_blockers(db, target.id)
    if blockers:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": "Este usuario tiene historial y no se puede eliminar. Podés desactivarlo.",
                "references": blockers,
            },
        )

    admin_id = current_teacher.id
    organization_id = current_teacher.organization_id
    target_id = target.id
    target_email = target.email
    target_role = target.role

    try:
        await db.execute(
            delete(Teacher).where(
                Teacher.id == target_id,
                Teacher.organization_id == organization_id,
            )
        )
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": "Este usuario tiene historial y no se puede eliminar. Podés desactivarlo.",
                "references": [],
            },
        )

    try:
        await log_event(
            db,
            request,
            action=Actions.TEACHER_DELETED,
            teacher_id=admin_id,
            resource="teacher",
            resource_id=target_id,
            detail=f"teacher_id={target_id}, email={target_email}, role={target_role}, organization_id={organization_id}",
        )
    except Exception:
        pass

    return None


# Admin: actualizar perfil de otro teacher (campos personales)
@router.patch(
    "/teachers/{teacher_id}/profile",
    response_model=TeacherResponse,
    summary="Actualizar datos personales de un teacher (admin)",
)
async def admin_update_teacher_profile(
    request: Request,
    teacher_id: int,
    data: TeacherUpdate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.manage_users")),
):
    """
    Permite a un admin con permiso `org.manage_users` actualizar campos personales
    de otro teacher (name, email, phone, birthdate, bio, tarifas, etc.).
    Cambiar el email de otra persona requiere rol org_admin y no está permitido
    sobre otro org_admin.
    """
    _ensure_has_organization(current_teacher)

    try:
        result = await db.execute(
            select(Teacher).where(
                Teacher.id == teacher_id,
                Teacher.organization_id == current_teacher.organization_id,
            )
        )
        target = result.scalar_one_or_none()

        if not target:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Teacher no encontrado en tu organización.",
            )

        if "password" in data.model_fields_set:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Para cambiar la contraseña de otra persona usá 'Resetear contraseña'.",
            )

        effective_data = (
            teacher_crud.filter_protected_financial_fields(target, data)
            if teacher_id == current_teacher.id and current_teacher.role != "org_admin"
            else data
        )

        old_email = target.email
        normalized_email: str | None = None
        email_changed = False

        if "email" in effective_data.model_fields_set:
            if effective_data.email is None or not str(effective_data.email).strip():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="El email no puede estar vacío.",
                )
            normalized_email = str(effective_data.email).strip().lower()
            email_changed = normalized_email != (old_email or "").strip().lower()

            if email_changed:
                if teacher_id != current_teacher.id and current_teacher.role != "org_admin":
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Solo un administrador principal puede cambiar el email de otra persona.",
                    )
                if teacher_id != current_teacher.id and target.role == "org_admin":
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="No se puede cambiar el email de otro administrador.",
                    )

                dup_res = await db.execute(
                    select(Teacher.id).where(
                        func.lower(Teacher.email) == normalized_email,
                        Teacher.id != target.id,
                    )
                )
                if dup_res.scalar_one_or_none() is not None:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="Ese email ya está en uso.",
                    )

            effective_data = effective_data.model_copy(update={"email": normalized_email})

        # Reutilizar CRUD update para aplicar cambios parciales
        try:
            updated = await teacher_crud.update(db=db, teacher_id=teacher_id, teacher_data=effective_data)
        except IntegrityError:
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Ese email ya está en uso.",
            )

        if not updated:
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Error al actualizar teacher")

        if email_changed and normalized_email is not None:
            try:
                await log_event(
                    db,
                    request,
                    action=Actions.TEACHER_EMAIL_CHANGED,
                    teacher_id=current_teacher.id,
                    resource="teacher",
                    resource_id=target.id,
                    detail=(
                        f"admin_id={current_teacher.id}, target_teacher_id={target.id}, "
                        f"old_email={old_email}, new_email={normalized_email}, "
                        f"organization_id={current_teacher.organization_id}"
                    ),
                )
            except Exception:
                pass

        permissions = resolve_permissions(
            role=updated.role,
            organization_id=updated.organization_id,
            custom_permissions=updated.custom_permissions,
        )
        response = TeacherResponse.model_validate(updated)
        response.permissions = permissions
        return response
    except HTTPException:
        raise
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Ese email ya está en uso.",
        )
    except Exception as e:
        await db.rollback()
        logger.exception("Error updating teacher profile (admin) %s by %s: %s", teacher_id, getattr(current_teacher, 'id', None), e)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))


@router.post(
    "/teachers/{teacher_id}/reset-password",
    response_model=ResetPasswordResponse,
    summary="Restablecer contraseña temporal de un miembro de la organización",
)
@limiter.limit("10/minute")
async def reset_teacher_password(
    request: Request,
    response: Response,
    teacher_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.manage_users")),
):
    """
    Genera una nueva contraseña temporal para otro miembro de la organización y
    activa must_change_password=True.
    """
    if teacher_id == current_teacher.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Para cambiar tu propia contraseña usá 'Cambiar contraseña'.",
        )

    if not current_teacher.organization_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tu cuenta no está asociada a ninguna organización.",
        )

    result = await db.execute(
        select(Teacher).where(
            Teacher.id == teacher_id,
            Teacher.organization_id == current_teacher.organization_id,
        )
    )
    target = result.scalar_one_or_none()
    if not target:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Teacher no encontrado en tu organización.",
        )

    if target.role == "org_admin" and current_teacher.role != "org_admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Solo un administrador principal puede restablecer la contraseña de otro administrador.",
        )

    temporary_password = generate_temporary_password()
    target.password_hash = get_password_hash(temporary_password)
    target.token_version = (target.token_version or 0) + 1  # cierra sus sesiones
    target.must_change_password = True
    await db.commit()

    admin_id = current_teacher.id
    organization_id = current_teacher.organization_id
    target_id = target.id
    try:
        await log_event(
            db,
            request,
            action=Actions.PASSWORD_RESET,
            teacher_id=admin_id,
            resource="teacher",
            resource_id=target_id,
            detail=f"admin_id={admin_id}, target_teacher_id={target_id}, organization_id={organization_id}",
        )
    except Exception:
        pass

    email_sent = await staff_email.send_temporary_password(target, temporary_password, created=False)

    response.headers["Cache-Control"] = "no-store"
    return ResetPasswordResponse(temporary_password=temporary_password, email_sent=email_sent)


class InstrumentsUpdate(BaseModel):
    instrument_ids: list[int]


@router.put(
    "/teachers/{teacher_id}/instruments",
    response_model=TeacherResponse,
    summary="Reemplazar instrumentos de un teacher (admin)",
)
async def admin_update_teacher_instruments(
    teacher_id: int,
    data: InstrumentsUpdate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.manage_users")),
):
    """
    Reemplaza la lista completa de instrumentos asignados a otro teacher.
    """
    _ensure_has_organization(current_teacher)

    try:
        result = await db.execute(
            select(Teacher).where(
                Teacher.id == teacher_id,
                Teacher.organization_id == current_teacher.organization_id,
            )
        )
        target = result.scalar_one_or_none()
        if not target:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Teacher no encontrado en tu organización.")

        await institution.ensure_subjects_usable(db, current_teacher.organization_id, data.instrument_ids)
        instr_res = await db.execute(select(Instrument).where(Instrument.id.in_(data.instrument_ids)))
        instruments = instr_res.scalars().all()
        if len(instruments) != len(data.instrument_ids):
            found_ids = {i.id for i in instruments}
            missing = [i for i in data.instrument_ids if i not in found_ids]
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Instrumentos no encontrados: {missing}")

        target.instruments = list(instruments)
        await db.commit()
        await db.refresh(target)

        permissions = resolve_permissions(
            role=target.role,
            organization_id=target.organization_id,
            custom_permissions=target.custom_permissions,
        )
        response = TeacherResponse.model_validate(target)
        response.permissions = permissions
        return response
    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        logger.exception("Error updating teacher instruments (admin) %s by %s: %s", teacher_id, getattr(current_teacher, 'id', None), e)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))


async def _recalculate_billing_status(db: AsyncSession, billing_period_id: int) -> None:
    """Recalcula el status de un BillingPeriod según la suma de pagos recibidos."""
    bp_result = await db.execute(
        select(BillingPeriod).where(BillingPeriod.id == billing_period_id)
    )
    bp = bp_result.scalar_one_or_none()
    if not bp or bp.status == BillingPeriodStatus.WAIVED:
        return

    sum_result = await db.execute(
        select(func.coalesce(func.sum(Payment.amount), 0)).where(
            Payment.billing_period_id == billing_period_id,
            Payment.voided_at.is_(None),
        )
    )
    amount_paid = Decimal(str(sum_result.scalar_one()))

    if amount_paid <= 0:
        bp.status = BillingPeriodStatus.PENDING
    elif amount_paid < bp.final_amount:
        bp.status = BillingPeriodStatus.PARTIAL
    else:
        bp.status = BillingPeriodStatus.PAID

    await single_class_credits.sync(db, bp)


def _build_bp_response(bp: BillingPeriod, amount_paid: Decimal,
                        teacher_name: str = "—") -> BillingPeriodResponse:
    """Construye BillingPeriodResponse a partir de un BillingPeriod cargado."""
    enrollment = bp.enrollment
    student    = enrollment.student if enrollment else None
    instrument = enrollment.instrument if enrollment else None
    return BillingPeriodResponse(
        id=bp.id,
        enrollment_id=bp.enrollment_id,
        student=BillingStudentBrief(
            id=student.id if student else 0,
            name=student.name if student else "—",
        ),
        enrollment=EnrollmentBrief(
            id=enrollment.id if enrollment else 0,
            instrument_name=instrument.name if instrument else "—",
            format=enrollment.format.value if enrollment else "—",
            teacher_name=teacher_name,
        ),
        charge_type=bp.charge_type,
        description=bp.description,
        quantity=bp.quantity,
        period_year=bp.period_year,
        period_month=bp.period_month,
        base_amount=bp.base_amount,
        discount_applied=bp.discount_applied,
        final_amount=bp.final_amount,
        amount_paid=amount_paid,
        status=bp.status.value if hasattr(bp.status, 'value') else bp.status,
        due_date=bp.due_date,
        notes=bp.notes,
        waived_reason=bp.waived_reason,
        waived_by_teacher_id=bp.waived_by_teacher_id,
        waived_by_teacher_name=bp.waived_by_teacher_name,
        waived_at=bp.waived_at,
        created_at=bp.created_at,
        updated_at=bp.updated_at,
    )


# ════════════════════════════════════════════════════════════════════
# REVERT PERSONNEL PAYMENT
# ════════════════════════════════════════════════════════════════════

@router.post(
    "/personnel-payments/{payment_id}/revert",
    response_model=PersonnelPaymentResponse,
    summary="Revertir un pago pagado a pendiente",
)
async def revert_personnel_payment(
    payment_id: int,
    body: PersonnelPaymentRevertRequest,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.manage_payroll")),
):
    """
    Revierte un PersonnelPayment de status=paid a status=pending.
    Limpia los datos de factura. Usar cuando se registró un pago por error.
    """
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    result = await db.execute(
        select(PersonnelPayment)
        .join(Teacher, Teacher.id == PersonnelPayment.teacher_id)
        .where(
            PersonnelPayment.id == payment_id,
            Teacher.organization_id == current_teacher.organization_id,
        )
    )
    payment = result.scalar_one_or_none()
    if not payment:
        raise HTTPException(status_code=404, detail="Liquidación no encontrada.")
    if payment.status != PersonnelPaymentStatus.PAID:
        raise HTTPException(status_code=409, detail="Solo se pueden revertir liquidaciones pagadas.")

    # Registrar auditoría con snapshot de los valores previos ANTES de limpiarlos
    audit = PersonnelPaymentAudit(
        payment_id=payment.id,
        action="reverted",
        performed_by_teacher_id=current_teacher.id,
        account_id=payment.account_id,
        invoice_number=payment.invoice_number,
        invoice_date=payment.invoice_date,
        invoice_notes=payment.invoice_notes,
        reason=body.reason,
    )
    db.add(audit)

    payment.status         = PersonnelPaymentStatus.PENDING
    payment.account_id     = None
    payment.account        = None
    payment.invoice_number = None
    payment.invoice_date   = None
    payment.invoice_notes  = None

    await db.commit()
    await db.refresh(payment)
    return payment


# ════════════════════════════════════════════════════════════════════
# BILLING PERIODS
# ════════════════════════════════════════════════════════════════════

@router.get(
    "/billing-summary",
    response_model=list[StudentBillingSummary],
    summary="Resumen de cobros agrupado por alumno",
)
async def get_billing_summary(
    teacher_id: int | None = Query(None),
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.view_all")),
):
    """
    Devuelve un resumen por alumno activo: saldo total pendiente,
    si tiene cobros vencidos, y cantidad de cobros pendientes.
    Ordenado: vencidos → pendientes → al día, luego alfabético.
    """
    if not current_teacher.organization_id:
        return []

    # 1. Enrollments activos de la org
    enr_query = (
        select(Enrollment)
        .join(Teacher, Teacher.id == Enrollment.teacher_id)
        .where(
            Teacher.organization_id == current_teacher.organization_id,
            Enrollment.status == "active",
        )
        .options(
            selectinload(Enrollment.student),
            selectinload(Enrollment.teacher),
        )
    )
    if teacher_id is not None:
        enr_query = enr_query.where(Enrollment.teacher_id == teacher_id)

    enr_result = await db.execute(enr_query)
    enrollments = enr_result.scalars().all()
    if not enrollments:
        return []

    enr_ids = [e.id for e in enrollments]

    # 2. Mapa estudiante → info
    student_map: dict[int, dict] = {}
    for e in enrollments:
        sid = e.student_id
        if sid not in student_map:
            student_map[sid] = {
                "name": e.student.name if e.student else "—",
                "teacher_name": e.teacher.name if e.teacher else "—",
                "enrollment_ids": [],
            }
        student_map[sid]["enrollment_ids"].append(e.id)

    # 3. BillingPeriods pendientes / parciales
    bp_result = await db.execute(
        select(BillingPeriod)
        .where(
            BillingPeriod.enrollment_id.in_(enr_ids),
            BillingPeriod.status.in_(["pending", "partial"]),
        )
    )
    pending_bps = bp_result.scalars().all()

    # 4. Mapa de pagos
    paid_map: dict[int, Decimal] = {}
    bp_ids = [bp.id for bp in pending_bps]
    if bp_ids:
        paid_rows = await db.execute(
            select(Payment.billing_period_id, func.sum(Payment.amount))
            .where(
                Payment.billing_period_id.in_(bp_ids),
                Payment.voided_at.is_(None),
            )
            .group_by(Payment.billing_period_id)
        )
        paid_map = {row[0]: Decimal(str(row[1])) for row in paid_rows.all()}

    # 5. Agrupar BPs por student_id
    enr_to_student = {e.id: e.student_id for e in enrollments}
    today = date.today()
    student_bps: dict[int, list[dict]] = {sid: [] for sid in student_map}
    for bp in pending_bps:
        sid = enr_to_student.get(bp.enrollment_id)
        if sid:
            amount_paid = paid_map.get(bp.id, Decimal("0"))
            student_bps[sid].append({
                "saldo": bp.final_amount - amount_paid,
                "due_date": bp.due_date,
            })

    # 6. Construir resumen
    summaries = []
    for sid, info in student_map.items():
        bps = student_bps.get(sid, [])
        total_pending = Decimal(str(sum(b["saldo"] for b in bps)))
        has_overdue = any(
            b["due_date"] and b["due_date"] < today for b in bps
        )
        if has_overdue:
            billing_status = "overdue"
        elif total_pending > 0:
            billing_status = "pending"
        else:
            billing_status = "current"

        summaries.append(StudentBillingSummary(
            student_id=sid,
            student_name=info["name"],
            teacher_name=info["teacher_name"],
            enrollment_count=len(info["enrollment_ids"]),
            total_pending=total_pending,
            pending_count=len(bps),
            has_overdue=has_overdue,
            billing_status=billing_status,
        ))

    order = {"overdue": 0, "pending": 1, "current": 2}
    summaries.sort(key=lambda s: (order[s.billing_status], s.student_name.lower()))
    return summaries


@router.post(
    "/billing-periods/generate",
    response_model=GenerateBillingPeriodsResponse,
    summary="Generar cobros mensuales para todos los enrollments activos",
)
async def generate_billing_periods_endpoint(
    year:  int | None = Query(None, description="Año del período. Default: año actual"),
    month: int | None = Query(None, description="Mes del período (1-12). Default: mes actual"),
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.manage_billing")),
):
    """
    Genera un BillingPeriod por cada Enrollment activo de la organización
    para el mes indicado. Idempotente: no duplica si ya existe.
    """
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    today = date.today()
    target_year  = year  if year  is not None else today.year
    target_month = month if month is not None else today.month

    if not (1 <= target_month <= 12):
        raise HTTPException(status_code=400, detail="Mes inválido (1-12).")

    stats = await generate_billing_periods(
        db=db,
        target_date=date(target_year, target_month, 1),
        organization_id=current_teacher.organization_id,
    )
    return stats


@router.get(
    "/billing-periods",
    response_model=list[BillingPeriodResponse],
    summary="Listar períodos de cobro de la organización",
)
async def list_billing_periods(
    year:         int | None = Query(None),
    month:        int | None = Query(None),
    status_filter: str | None = Query(None, alias="status"),
    student_id:   int | None = Query(None),
    teacher_id:   int | None = Query(None),
    charge_type:  str | None = Query(None),
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.view_all")),
):
    if not current_teacher.organization_id:
        return []

    query = (
        select(BillingPeriod)
        .join(Enrollment, Enrollment.id == BillingPeriod.enrollment_id)
        .join(Teacher, Teacher.id == Enrollment.teacher_id)
        .where(Teacher.organization_id == current_teacher.organization_id)
        .order_by(BillingPeriod.period_year.desc(), BillingPeriod.period_month.desc())
        .options(
            selectinload(BillingPeriod.enrollment).selectinload(Enrollment.teacher)
        )
    )

    if year is not None:
        query = query.where(BillingPeriod.period_year == year)
    if month is not None:
        query = query.where(BillingPeriod.period_month == month)
    if status_filter is not None:
        query = query.where(BillingPeriod.status == status_filter)
    if student_id is not None:
        query = query.where(Enrollment.student_id == student_id)
    if teacher_id is not None:
        query = query.where(Enrollment.teacher_id == teacher_id)
    if charge_type is not None:
        query = query.where(BillingPeriod.charge_type == charge_type)

    result = await db.execute(query)
    billing_periods = result.scalars().all()

    bp_ids = [bp.id for bp in billing_periods]
    paid_map: dict[int, Decimal] = {}
    if bp_ids:
        paid_result = await db.execute(
            select(Payment.billing_period_id, func.sum(Payment.amount))
            .where(
                Payment.billing_period_id.in_(bp_ids),
                Payment.voided_at.is_(None),
            )
            .group_by(Payment.billing_period_id)
        )
        paid_map = {row[0]: Decimal(str(row[1])) for row in paid_result.all()}

    responses = []
    for bp in billing_periods:
        enrollment = bp.enrollment
        student    = enrollment.student if enrollment else None
        instrument = enrollment.instrument if enrollment else None
        teacher_name = (
            enrollment.teacher.name
            if enrollment and enrollment.teacher
            else "—"
        )
        responses.append(_build_bp_response(
            bp,
            paid_map.get(bp.id, Decimal("0.00")),
            teacher_name,
        ))
    return responses


@router.post(
    "/billing-periods",
    response_model=BillingPeriodResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Crear un cobro manual (matrícula, extra, clase suelta, cuota adelantada)",
)
async def create_billing_period(
    data: BillingPeriodCreate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.manage_billing")),
):
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    # Verificar ownership del enrollment
    enr_result = await db.execute(
        select(Enrollment)
        .join(Teacher, Teacher.id == Enrollment.teacher_id)
        .where(
            Enrollment.id == data.enrollment_id,
            Teacher.organization_id == current_teacher.organization_id,
        )
        .options(selectinload(Enrollment.student), selectinload(Enrollment.teacher))
    )
    enrollment = enr_result.scalar_one_or_none()
    if not enrollment:
        raise HTTPException(status_code=404, detail="Enrollment no encontrado.")

    # Validaciones por charge_type
    if data.charge_type == "cuota":
        if not data.period_year or not data.period_month:
            raise HTTPException(
                status_code=400,
                detail="Para cuotas es obligatorio especificar period_year y period_month."
            )
        
        existing_cuota = await db.execute(
            select(BillingPeriod).where(
                BillingPeriod.enrollment_id == data.enrollment_id,
                BillingPeriod.period_year == data.period_year,
                BillingPeriod.period_month == data.period_month,
            )
        )
        if existing_cuota.scalar_one_or_none():
            raise HTTPException(
                status_code=409,
                detail=f"Ya existe un cobro para el período {data.period_month}/{data.period_year} en esta inscripción."
            )

    if data.charge_type == "matricula":
        # Solo una matrícula por enrollment
        existing = await db.execute(
            select(BillingPeriod).where(
                BillingPeriod.enrollment_id == data.enrollment_id,
                BillingPeriod.charge_type == "matricula",
            )
        )
        if existing.scalar_one_or_none():
            raise HTTPException(
                status_code=409,
                detail="Ya existe un cobro de matrícula para esta inscripción."
            )

    if data.charge_type == "clase_suelta" and not data.quantity:
        raise HTTPException(
            status_code=400,
            detail="Para clases sueltas es obligatorio especificar la cantidad de créditos."
        )

    # Calcular final_amount
    final_amount = data.base_amount - data.discount_applied
    if final_amount < 0:
        raise HTTPException(status_code=400, detail="El descuento no puede superar el monto base.")

    bp = BillingPeriod(
        enrollment_id=data.enrollment_id,
        charge_type=data.charge_type,
        description=data.description,
        quantity=data.quantity,
        period_year=data.period_year,
        period_month=data.period_month,
        base_amount=data.base_amount,
        discount_applied=data.discount_applied,
        final_amount=final_amount,
        status=BillingPeriodStatus.PENDING,
        due_date=data.due_date or date.today(),
        notes=data.notes,
    )
    db.add(bp)
    await db.commit()
    await db.refresh(bp)

    teacher_name = enrollment.teacher.name if enrollment.teacher else "—"
    return _build_bp_response(bp, Decimal("0.00"), teacher_name)


@router.patch(
    "/billing-periods/{billing_period_id}",
    response_model=BillingPeriodResponse,
    summary="Editar o condonar un período de cobro",
)
async def update_billing_period(
    billing_period_id: int,
    data: BillingPeriodUpdate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.manage_billing")),
):
    """
    Edita due_date o notas de un BillingPeriod.
    No permite modificar montos (son snapshot histórico).
    """
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    result = await db.execute(
        select(BillingPeriod)
        .join(Enrollment, Enrollment.id == BillingPeriod.enrollment_id)
        .join(Teacher, Teacher.id == Enrollment.teacher_id)
        .where(
            BillingPeriod.id == billing_period_id,
            Teacher.organization_id == current_teacher.organization_id,
        )
    )
    bp = result.scalar_one_or_none()
    if not bp:
        raise HTTPException(status_code=404, detail="Período de cobro no encontrado.")

    if data.due_date is not None:
        bp.due_date = data.due_date
    if data.notes is not None:
        bp.notes = data.notes
    if data.description is not None:
        bp.description = data.description
    if data.quantity is not None:
        bp.quantity = data.quantity
    if data.base_amount is not None:
        bp.base_amount = data.base_amount
    if data.discount_applied is not None:
        bp.discount_applied = data.discount_applied
    if data.base_amount is not None or data.discount_applied is not None:
        bp.final_amount = bp.base_amount - bp.discount_applied
        if bp.final_amount < 0:
            raise HTTPException(
                status_code=400,
                detail="El descuento no puede superar el monto base."
            )

    await db.commit()
    await db.refresh(bp)

    paid_result = await db.execute(
        select(func.coalesce(func.sum(Payment.amount), 0))
        .where(
            Payment.billing_period_id == bp.id,
            Payment.voided_at.is_(None),
        )
    )
    amount_paid = Decimal(str(paid_result.scalar_one()))

    teacher_name = (
        bp.enrollment.teacher.name
        if bp.enrollment and bp.enrollment.teacher
        else "—"
    )
    return _build_bp_response(bp, amount_paid, teacher_name)


@router.post(
    "/billing-periods/{billing_period_id}/waive",
    response_model=BillingPeriodResponse,
    summary="Condonar un período de cobro",
)
async def waive_billing_period(
    billing_period_id: int,
    body: BillingPeriodWaiveRequest,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.manage_billing")),
):
    """
    Marca un BillingPeriod como waived (condonado).
    Solo aplica si está en pending o partial.
    """
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    result = await db.execute(
        select(BillingPeriod)
        .join(Enrollment, Enrollment.id == BillingPeriod.enrollment_id)
        .join(Teacher, Teacher.id == Enrollment.teacher_id)
        .where(
            BillingPeriod.id == billing_period_id,
            Teacher.organization_id == current_teacher.organization_id,
        )
    )
    bp = result.scalar_one_or_none()
    if not bp:
        raise HTTPException(status_code=404, detail="Período de cobro no encontrado.")
    if bp.status == BillingPeriodStatus.PAID:
        raise HTTPException(status_code=409, detail="No se puede condonar un período ya pagado.")
    if bp.status == BillingPeriodStatus.WAIVED:
        raise HTTPException(status_code=409, detail="Este período ya fue condonado.")

    bp.status = BillingPeriodStatus.WAIVED
    bp.waived_reason = body.reason
    bp.waived_by_teacher_id = current_teacher.id
    bp.waived_at = datetime.utcnow()
    bp.waived_by = current_teacher

    await db.commit()
    await db.refresh(bp)

    paid_result = await db.execute(
        select(func.coalesce(func.sum(Payment.amount), 0))
        .where(
            Payment.billing_period_id == bp.id,
            Payment.voided_at.is_(None),
        )
    )
    amount_paid = Decimal(str(paid_result.scalar_one()))

    teacher_name = (
        bp.enrollment.teacher.name
        if bp.enrollment and bp.enrollment.teacher
        else "—"
    )
    return _build_bp_response(bp, amount_paid, teacher_name)


@router.post(
    "/billing-periods/{billing_period_id}/unwaive",
    response_model=BillingPeriodResponse,
    summary="Revertir la condonación de un período de cobro",
)
async def unwaive_billing_period(
    billing_period_id: int,
    body: BillingPeriodUnwaiveRequest,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.manage_billing")),
):
    """
    Revierte la condonación de un BillingPeriod (status=waived).
    Limpia los datos de condonación y recalcula el status según pagos existentes.
    """
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    result = await db.execute(
        select(BillingPeriod)
        .join(Enrollment, Enrollment.id == BillingPeriod.enrollment_id)
        .join(Teacher, Teacher.id == Enrollment.teacher_id)
        .where(
            BillingPeriod.id == billing_period_id,
            Teacher.organization_id == current_teacher.organization_id,
        )
    )
    bp = result.scalar_one_or_none()
    if not bp:
        raise HTTPException(status_code=404, detail="Período de cobro no encontrado.")
    if bp.status != BillingPeriodStatus.WAIVED:
        raise HTTPException(
            status_code=409,
            detail="Solo se puede revertir la condonación de un período con estado waived."
        )

    bp.waived_reason = None
    bp.waived_by_teacher_id = None
    bp.waived_at = None
    bp.waived_by = None
    bp.status = BillingPeriodStatus.PENDING

    await _recalculate_billing_status(db, bp.id)
    await db.commit()
    await db.refresh(bp)

    paid_result = await db.execute(
        select(func.coalesce(func.sum(Payment.amount), 0))
        .where(
            Payment.billing_period_id == bp.id,
            Payment.voided_at.is_(None),
        )
    )
    amount_paid = Decimal(str(paid_result.scalar_one()))

    teacher_name = (
        bp.enrollment.teacher.name
        if bp.enrollment and bp.enrollment.teacher
        else "—"
    )
    return _build_bp_response(bp, amount_paid, teacher_name)


@router.delete(
    "/billing-periods/{billing_period_id}",
    summary="Eliminar un período de cobro",
)
async def delete_billing_period(
    billing_period_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.manage_billing")),
):
    """
    Elimina un BillingPeriod sin pagos asociados.
    No se puede eliminar si tiene pagos registrados (incluso anulados).
    Usar cuando la cuota fue generada por error.
    """
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    result = await db.execute(
        select(BillingPeriod)
        .options(selectinload(BillingPeriod.payments))
        .join(Enrollment, Enrollment.id == BillingPeriod.enrollment_id)
        .join(Teacher, Teacher.id == Enrollment.teacher_id)
        .where(
            BillingPeriod.id == billing_period_id,
            Teacher.organization_id == current_teacher.organization_id,
        )
    )
    bp = result.scalar_one_or_none()
    if not bp:
        raise HTTPException(status_code=404, detail="Período de cobro no encontrado.")

    if bp.payments:
        raise HTTPException(
            status_code=409,
            detail="No se puede eliminar un período de cobro con pagos registrados (incluso anulados). Usa 'Condonar' para el saldo restante, o anulá el pago individual si fue un error."
        )

    payments_deleted = len(bp.payments)

    await db.delete(bp)
    await db.commit()

    return {
        "deleted": True,
        "billing_period_id": billing_period_id,
        "payments_deleted": payments_deleted
    }


# ════════════════════════════════════════════════════════════════════
# PAYMENTS
# ════════════════════════════════════════════════════════════════════

@router.post(
    "/payments",
    response_model=PaymentResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Registrar un pago de alumno",
)
async def create_payment(
    data: PaymentCreate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.manage_billing")),
):
    """
    Registra un pago recibido de una familia.
    Conceptos: cuota (vinculado a BillingPeriod), matricula, extra (montos libres).
    Si concept=cuota y billing_period_id es None → error.
    Si hay billing_period_id → recalcula el status del BillingPeriod automáticamente.
    """
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    acc_result = await db.execute(
        select(CashAccount).where(
            CashAccount.id == data.account_id,
            CashAccount.organization_id == current_teacher.organization_id,
        )
    )
    cash_account = acc_result.scalar_one_or_none()
    if not cash_account:
        raise HTTPException(status_code=404, detail="Cuenta no encontrada en tu organización")

    enr_result = await db.execute(
        select(Enrollment)
        .join(Teacher, Teacher.id == Enrollment.teacher_id)
        .where(
            Enrollment.id == data.enrollment_id,
            Teacher.organization_id == current_teacher.organization_id,
        )
    )
    enrollment = enr_result.scalar_one_or_none()
    if not enrollment:
        raise HTTPException(status_code=404, detail="Enrollment no encontrado en tu organización.")

    if data.concept == "cuota" and data.billing_period_id is None:
        raise HTTPException(
            status_code=400,
            detail="Para pagos de cuota es obligatorio especificar billing_period_id."
        )
    if data.concept == "clase_suelta" and data.billing_period_id is None:
        raise HTTPException(
            status_code=400,
            detail="Para clases sueltas es obligatorio especificar billing_period_id."
        )

    bp = None
    if data.billing_period_id is not None:
        bp_result = await db.execute(
            select(BillingPeriod).where(
                BillingPeriod.id == data.billing_period_id,
                BillingPeriod.enrollment_id == data.enrollment_id,
            )
        )
        bp = bp_result.scalar_one_or_none()
        if not bp:
            raise HTTPException(status_code=404, detail="Período de cobro no encontrado.")
        if bp.status == BillingPeriodStatus.WAIVED:
            raise HTTPException(status_code=409, detail="Este período fue condonado, no acepta pagos.")

    payment = Payment(
        enrollment_id=data.enrollment_id,
        billing_period_id=data.billing_period_id,
        account_id=data.account_id,
        amount=data.amount,
        concept=PaymentConcept(data.concept),
        payment_date=data.payment_date,
        payment_method=PaymentMethod(data.payment_method),
        notes=data.notes,
        reference=data.reference,
        payment_batch_id=data.batch_id,
        created_by_teacher_id=current_teacher.id,
    )
    payment.account = cash_account
    db.add(payment)
    await db.flush()

    if data.billing_period_id is not None:
        await _recalculate_billing_status(db, data.billing_period_id)

    await db.commit()
    await db.refresh(payment)
    payment.account = cash_account

    billing_period_response = None
    if data.billing_period_id is not None:
        bp_result = await db.execute(
            select(BillingPeriod)
            .where(BillingPeriod.id == data.billing_period_id)
            .options(
                selectinload(BillingPeriod.enrollment).selectinload(Enrollment.teacher),
                selectinload(BillingPeriod.enrollment).selectinload(Enrollment.student),
                selectinload(BillingPeriod.enrollment).selectinload(Enrollment.instrument),
            )
        )
        bp = bp_result.scalar_one_or_none()
        if bp:
            paid_result = await db.execute(
                select(func.coalesce(func.sum(Payment.amount), 0))
                .where(
                    Payment.billing_period_id == bp.id,
                    Payment.voided_at.is_(None),
                )
            )
            amount_paid = Decimal(str(paid_result.scalar_one()))
            teacher_name = (
                bp.enrollment.teacher.name
                if bp.enrollment and bp.enrollment.teacher
                else "—"
            )
            billing_period_response = _build_bp_response(bp, amount_paid, teacher_name)

    student    = enrollment.student
    instrument = enrollment.instrument

    return PaymentResponse(
        id=payment.id,
        enrollment_id=payment.enrollment_id,
        billing_period_id=payment.billing_period_id,
        account_id=payment.account_id,
        account_name=cash_account.name if cash_account else (payment.account.name if getattr(payment, "account", None) else None),
        amount=payment.amount,
        concept=payment.concept.value if hasattr(payment.concept, 'value') else payment.concept,
        payment_date=payment.payment_date,
        payment_method=payment.payment_method.value if hasattr(payment.payment_method, 'value') else payment.payment_method,
        notes=payment.notes,
        reference=payment.reference,
        batch_id=payment.payment_batch_id,
        student_name=student.name if student else "—",
        instrument_name=instrument.name if instrument else "—",
        voided_at=payment.voided_at,
        voided_by_teacher_name=None,
        void_reason=payment.void_reason,
        created_by_teacher_name=current_teacher.name,
        created_at=payment.created_at,
        updated_at=payment.updated_at,
        billing_period=billing_period_response,
    )


@router.get(
    "/payments",
    response_model=list[PaymentResponse],
    summary="Listar pagos de alumnos",
)
async def list_payments(
    enrollment_id:     int | None = Query(None),
    billing_period_id: int | None = Query(None),
    concept:           str | None = Query(None),
    from_date:         date | None = Query(None),
    to_date:           date | None = Query(None),
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.view_all")),
):
    if not current_teacher.organization_id:
        return []

    query = (
        select(Payment)
        .join(Enrollment, Enrollment.id == Payment.enrollment_id)
        .join(Teacher, Teacher.id == Enrollment.teacher_id)
        .where(Teacher.organization_id == current_teacher.organization_id)
        .order_by(Payment.payment_date.desc())
    )

    if enrollment_id is not None:
        query = query.where(Payment.enrollment_id == enrollment_id)
    if billing_period_id is not None:
        query = query.where(Payment.billing_period_id == billing_period_id)
    if concept is not None:
        query = query.where(Payment.concept == concept)
    if from_date is not None:
        query = query.where(Payment.payment_date >= from_date)
    if to_date is not None:
        query = query.where(Payment.payment_date <= to_date)

    result = await db.execute(query)
    payments = result.scalars().all()

    responses = []
    for p in payments:
        enrollment = p.enrollment
        student    = enrollment.student if enrollment else None
        instrument = enrollment.instrument if enrollment else None
        account    = getattr(p, "account", None)
        responses.append(PaymentResponse(
            id=p.id,
            enrollment_id=p.enrollment_id,
            billing_period_id=p.billing_period_id,
            account_id=p.account_id,
            account_name=account.name if account else None,
            amount=p.amount,
            concept=p.concept.value if hasattr(p.concept, 'value') else p.concept,
            payment_date=p.payment_date,
            payment_method=p.payment_method.value if hasattr(p.payment_method, 'value') else p.payment_method,
            notes=p.notes,
            reference=p.reference,
            student_name=student.name if student else "—",
            instrument_name=instrument.name if instrument else "—",
            voided_at=p.voided_at,
            voided_by_teacher_name=p.voided_by.name if p.voided_by else None,
            void_reason=p.void_reason,
            created_by_teacher_name=p.created_by.name if p.created_by else None,
            created_at=p.created_at,
            updated_at=p.updated_at,
        ))
    return responses


@router.post(
    "/payments/{payment_id}/void",
    response_model=PaymentResponse,
    summary="Anular un pago de alumno",
)
async def void_payment(
    payment_id: int,
    body: PaymentVoidRequest,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.manage_billing")),
):
    """
    Anula un pago registrado previamente.
    Si el pago estaba vinculado a un BillingPeriod, recalcula su status automáticamente.
    """
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    result = await db.execute(
        select(Payment)
        .join(Enrollment, Enrollment.id == Payment.enrollment_id)
        .join(Teacher, Teacher.id == Enrollment.teacher_id)
        .where(
            Payment.id == payment_id,
            Teacher.organization_id == current_teacher.organization_id,
        )
    )
    payment = result.scalar_one_or_none()
    if not payment:
        raise HTTPException(status_code=404, detail="Pago no encontrado.")

    if payment.voided_at is not None:
        raise HTTPException(status_code=409, detail="Este pago ya fue anulado.")

    payment.voided_at = datetime.now(timezone.utc)
    payment.voided_by_teacher_id = current_teacher.id
    payment.void_reason = body.reason

    await db.flush()

    billing_period_id = payment.billing_period_id
    if billing_period_id is not None:
        await _recalculate_billing_status(db, billing_period_id)

    await db.commit()
    await db.refresh(payment)

    billing_period_response = None
    if billing_period_id is not None:
        bp_result = await db.execute(
            select(BillingPeriod)
            .where(BillingPeriod.id == billing_period_id)
            .options(
                selectinload(BillingPeriod.enrollment).selectinload(Enrollment.teacher),
                selectinload(BillingPeriod.enrollment).selectinload(Enrollment.student),
                selectinload(BillingPeriod.enrollment).selectinload(Enrollment.instrument),
            )
        )
        bp = bp_result.scalar_one_or_none()
        if bp:
            paid_result = await db.execute(
                select(func.coalesce(func.sum(Payment.amount), 0))
                .where(
                    Payment.billing_period_id == bp.id,
                    Payment.voided_at.is_(None),
                )
            )
            amount_paid = Decimal(str(paid_result.scalar_one()))
            teacher_name = (
                bp.enrollment.teacher.name
                if bp.enrollment and bp.enrollment.teacher
                else "—"
            )
            billing_period_response = _build_bp_response(bp, amount_paid, teacher_name)

    enrollment = payment.enrollment
    student    = enrollment.student if enrollment else None
    instrument = enrollment.instrument if enrollment else None
    account    = getattr(payment, "account", None)

    return PaymentResponse(
        id=payment.id,
        enrollment_id=payment.enrollment_id,
        billing_period_id=payment.billing_period_id,
        account_id=payment.account_id,
        account_name=account.name if account else None,
        amount=payment.amount,
        concept=payment.concept.value if hasattr(payment.concept, 'value') else payment.concept,
        payment_date=payment.payment_date,
        payment_method=payment.payment_method.value if hasattr(payment.payment_method, 'value') else payment.payment_method,
        notes=payment.notes,
        reference=payment.reference,
        student_name=student.name if student else "—",
        instrument_name=instrument.name if instrument else "—",
        voided_at=payment.voided_at,
        voided_by_teacher_name=current_teacher.name,
        void_reason=payment.void_reason,
        created_by_teacher_name=payment.created_by.name if payment.created_by else None,
        created_at=payment.created_at,
        updated_at=payment.updated_at,
        billing_period=billing_period_response,
    )


# ── DASHBOARD ──

class DashboardKpis(BaseModel):
    active_students: int
    active_teachers: int
    classes_today: int
    classes_today_unmarked: int
    monthly_income: float
    monthly_income_pct_marked: int
    # Cobrado efectivamente a alumnos en el mes actual (suma de Payment vigentes por payment_date).
    # Opcional: clientes anteriores lo ignoran. `monthly_income` sigue siendo el valor de clases
    # dictadas por tarifa del profesor (NO es lo cobrado).
    monthly_collected: float | None = None


class DashboardAlert(BaseModel):
    type: str
    severity: str
    count: int
    label: str


class DashboardTeacher(BaseModel):
    id: int
    name: str
    active_students: int
    instruments: list[str]
    unmarked_today: int
    has_alerts: bool


class DashboardResponse(BaseModel):
    kpis: DashboardKpis
    alerts: list[DashboardAlert]
    teachers: list[DashboardTeacher]


async def _calculate_monthly_collected(db: AsyncSession, org_id: int, month_start: date) -> float:
    """
    Suma de lo cobrado a alumnos en el mes de `month_start` para la organización:
    `Payment.amount` con `Payment.payment_date` dentro del mes calendario, excluyendo pagos
    anulados (`voided_at` no nulo). La organización se resuelve por Payment → Enrollment → Teacher.
    """
    next_month_start = (month_start.replace(day=28) + timedelta(days=4)).replace(day=1)
    result = await db.execute(
        select(func.coalesce(func.sum(Payment.amount), 0))
        .select_from(Payment)
        .join(Enrollment, Enrollment.id == Payment.enrollment_id)
        .join(Teacher, Teacher.id == Enrollment.teacher_id)
        .where(
            Teacher.organization_id == org_id,
            Payment.voided_at.is_(None),
            Payment.payment_date >= month_start,
            Payment.payment_date < next_month_start,
        )
    )
    return float(result.scalar_one() or 0)


@router.get(
    "/dashboard",
    response_model=DashboardResponse,
    summary="Datos del dashboard administrativo",
)
async def get_dashboard(
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.view_all")),
):
    if not current_teacher.organization_id:
        return DashboardResponse(
            kpis=DashboardKpis(
                active_students=0,
                active_teachers=0,
                classes_today=0,
                classes_today_unmarked=0,
                monthly_income=0.0,
                monthly_income_pct_marked=0,
                monthly_collected=0.0,
            ),
            alerts=[],
            teachers=[],
        )

    org_id = current_teacher.organization_id
    today = date.today()
    month_start = today.replace(day=1)

    active_students_result = await db.execute(
        select(func.count(func.distinct(Enrollment.student_id)))
        .join(Teacher, Enrollment.teacher_id == Teacher.id)
        .where(
            Teacher.organization_id == org_id,
            Enrollment.status == EnrollmentStatus.ACTIVE,
        )
    )
    active_students = active_students_result.scalar_one() or 0

    active_teachers_result = await db.execute(
        select(func.count())
        .select_from(Teacher)
        .where(
            Teacher.organization_id == org_id,
            Teacher.active == True,
            Teacher.is_instructor == True,
        )
    )
    active_teachers = active_teachers_result.scalar_one() or 0

    classes_today_result = await db.execute(
        select(func.count())
        .select_from(Class)
        .join(Teacher, Class.teacher_id == Teacher.id)
        .where(
            Teacher.organization_id == org_id,
            Class.date == today,
            Class.status != ClassStatus.CANCELLED,
        )
    )
    classes_today = classes_today_result.scalar_one() or 0

    classes_today_unmarked_result = await db.execute(
        select(func.count())
        .select_from(Class)
        .join(Teacher, Class.teacher_id == Teacher.id)
        .where(
            Teacher.organization_id == org_id,
            Class.date == today,
            Class.status == ClassStatus.SCHEDULED,
        )
    )
    classes_today_unmarked = classes_today_unmarked_result.scalar_one() or 0

    income_rows = await db.execute(
        select(
            Class.format,
            Teacher.tariff_individual,
            Teacher.tariff_group,
        )
        .select_from(Class)
        .join(Teacher, Class.teacher_id == Teacher.id)
        .join(Attendance, Attendance.class_id == Class.id)
        .where(
            Teacher.organization_id == org_id,
            Class.date >= month_start,
            Class.date <= today,
            Class.status == ClassStatus.COMPLETED,
            license_service.payable_clause(
                (await institution.get_profile(db, org_id))["license_pays_teacher"]
            ),
        )
    )

    monthly_income = 0.0
    for class_format, tariff_individual, tariff_group in income_rows.all():
        if class_format == ClassFormat.INDIVIDUAL:
            monthly_income += float(tariff_individual or 0)
        else:
            monthly_income += float(tariff_group or 0)

    total_month_classes_result = await db.execute(
        select(func.count())
        .select_from(Class)
        .join(Teacher, Class.teacher_id == Teacher.id)
        .where(
            Teacher.organization_id == org_id,
            Class.date >= month_start,
            Class.date <= today,
            Class.status != ClassStatus.CANCELLED,
        )
    )
    total_month_classes = total_month_classes_result.scalar_one() or 0

    marked_month_classes_result = await db.execute(
        select(func.count())
        .select_from(Class)
        .join(Teacher, Class.teacher_id == Teacher.id)
        .where(
            Teacher.organization_id == org_id,
            Class.date >= month_start,
            Class.date <= today,
            Class.status == ClassStatus.COMPLETED,
        )
    )
    marked_month_classes = marked_month_classes_result.scalar_one() or 0

    monthly_income_pct_marked = (
        int(marked_month_classes / total_month_classes * 100)
        if total_month_classes > 0
        else 0
    )

    overdue_classes_result = await db.execute(
        select(func.count())
        .select_from(Class)
        .join(Teacher, Class.teacher_id == Teacher.id)
        .where(
            Teacher.organization_id == org_id,
            Class.date < today,
            Class.status == ClassStatus.SCHEDULED,
        )
    )
    overdue_classes = overdue_classes_result.scalar_one() or 0

    pending_credits_result = await db.execute(
        select(func.count())
        .select_from(Enrollment)
        .join(Teacher, Enrollment.teacher_id == Teacher.id)
        .where(
            Teacher.organization_id == org_id,
            Enrollment.credits > 0,
        )
    )
    pending_credits = pending_credits_result.scalar_one() or 0

    monthly_collected = await _calculate_monthly_collected(db, org_id, month_start)

    alerts: list[DashboardAlert] = []
    if overdue_classes > 0:
        alerts.append(DashboardAlert(
            type="overdue_classes",
            severity="error",
            count=overdue_classes,
            label=f"{overdue_classes} clase{'s' if overdue_classes != 1 else ''} sin marcar de días anteriores",
        ))
    if classes_today_unmarked > 0:
        alerts.append(DashboardAlert(
            type="unmarked_today",
            severity="warning",
            count=classes_today_unmarked,
            label=f"{classes_today_unmarked} clase{'s' if classes_today_unmarked != 1 else ''} sin marcar hoy",
        ))
    if pending_credits > 0:
        alerts.append(DashboardAlert(
            type="pending_credits",
            severity="warning",
            count=pending_credits,
            label=f"{pending_credits} alumno{'s' if pending_credits != 1 else ''} con créditos de recuperación sin usar",
        ))

    teachers_result = await db.execute(
        select(Teacher)
        .options(selectinload(Teacher.instruments))
        .where(
            Teacher.organization_id == org_id,
            Teacher.active == True,
            Teacher.is_instructor == True,
        )
        .order_by(Teacher.name)
    )
    teachers = teachers_result.scalars().all()

    teacher_ids = [teacher.id for teacher in teachers]
    active_students_by_teacher = {}
    unmarked_today_by_teacher = {}

    if teacher_ids:
        active_students_rows = await db.execute(
            select(
                Enrollment.teacher_id,
                func.count(func.distinct(Enrollment.student_id)),
            )
            .where(
                Enrollment.teacher_id.in_(teacher_ids),
                Enrollment.status == EnrollmentStatus.ACTIVE,
            )
            .group_by(Enrollment.teacher_id)
        )
        active_students_by_teacher = {
            row[0]: row[1] or 0
            for row in active_students_rows.all()
        }

        unmarked_today_rows = await db.execute(
            select(
                Class.teacher_id,
                func.count(),
            )
            .where(
                Class.teacher_id.in_(teacher_ids),
                Class.date == today,
                Class.status == ClassStatus.SCHEDULED,
            )
            .group_by(Class.teacher_id)
        )
        unmarked_today_by_teacher = {
            row[0]: row[1] or 0
            for row in unmarked_today_rows.all()
        }

    teacher_summaries = [
        DashboardTeacher(
            id=teacher.id,
            name=teacher.name,
            active_students=active_students_by_teacher.get(teacher.id, 0),
            instruments=[instrument.name for instrument in teacher.instruments],
            unmarked_today=unmarked_today_by_teacher.get(teacher.id, 0),
            has_alerts=(unmarked_today_by_teacher.get(teacher.id, 0) > 0),
        )
        for teacher in teachers
    ]

    return DashboardResponse(
        kpis=DashboardKpis(
            active_students=active_students,
            active_teachers=active_teachers,
            classes_today=classes_today,
            classes_today_unmarked=classes_today_unmarked,
            monthly_income=monthly_income,
            monthly_income_pct_marked=monthly_income_pct_marked,
            monthly_collected=monthly_collected,
        ),
        alerts=alerts,
        teachers=teacher_summaries,
    )


# ────────────────────────────────────────────────────
# PERMISOS POR TEACHER
# ────────────────────────────────────────────────────

class PermissionKeyLabel(BaseModel):
    """Descripción de una clave de permiso para mostrar en la UI."""
    key: str
    default: bool
    protected: bool
    label: str
    description: str


# Labels legibles para la App Admin web
_PERMISSION_LABELS: dict[str, tuple[str, str]] = {
    "students.create":            ("Crear alumnos",            "Puede registrar nuevos alumnos en el sistema"),
    "students.view_enrollment":   ("Ver inscripción",           "Puede ver instrumento, nivel, créditos y estado de la inscripción (sin modificar)"),
    "students.edit_personal":     ("Editar datos personales",  "Puede editar nombre, teléfono, email, cumpleaños y notas del alumno"),
    "students.edit_enrollment":   ("Editar inscripción",       "Puede cambiar el instrumento, nivel y estado de la inscripción"),
    "students.edit_schedule":     ("Editar horarios",          "Puede modificar los horarios de clase del alumno"),
    "students.suspend":           ("Suspender/reactivar",      "Puede suspender o reactivar a un alumno"),
    "students.delete":            ("Eliminar alumnos",         "Puede eliminar alumnos del sistema (acción irreversible)"),
    "students.manage_enrollment": ("Gestión administrativa de inscripciones", "Puede suspender, reactivar, retirar y generar matrículas de inscripciones"),
    "classes.mark_attendance":    ("Marcar asistencia",        "Puede registrar asistencia, ausencias y licencias en las clases"),
    "classes.create_recovery":    ("Crear recuperaciones",     "Puede programar clases de recuperación"),
    "classes.delete":             ("Eliminar clases",          "Puede eliminar clases del calendario"),
    "finances.view_own":          ("Ver sus finanzas",         "Puede ver sus propias tarifas y resumen financiero"),
    "finances.view_all":          ("Ver finanzas globales",    "Puede ver las finanzas de todos los profesores"),
    "finances.view_accounts":     ("Ver saldos y movimientos de cuentas", "Puede ver saldos, historial de cuentas de caja/banco y movimientos de capital"),
    "finances.manage_billing":    ("Gestionar facturación y cobros", "Puede generar cuotas, registrar cobros, condonar y anular pagos"),
    "finances.manage_payroll":    ("Gestionar liquidaciones de personal", "Puede calcular, generar, pagar y revertir liquidaciones de sueldos"),
    "finances.manage_expenses":   ("Gestionar gastos operativos", "Puede registrar, editar y eliminar gastos de la institución"),
    "finances.manage_accounts":   ("Gestionar cuentas y movimientos", "Puede crear y editar cuentas de caja/banco y registrar movimientos de capital y transferencias"),
    "finances.manage_discounts":  ("Gestionar descuentos",     "Puede crear, editar y anular descuentos y becas en inscripciones"),
    "org.manage_users":           ("Gestionar usuarios",       "Puede ver y modificar las cuentas de otros miembros"),
    "org.invite_teacher":         ("Invitar miembros",         "Puede enviar invitaciones para unirse a la organización"),
    "org.change_teacher_role":    ("Cambiar roles",            "Puede cambiar el rol de otros miembros"),
    "org.configure_permissions":  ("Configurar permisos",      "Puede modificar los permisos de los roles"),
    "org.reset_total":            ("Reset total",              "Puede ejecutar un reset completo de datos (acción extrema)"),
    "org.manage_branches":        ("Gestionar sucursales y salas", "Puede crear, editar y configurar sucursales, horarios comerciales y salas"),
    "org.manage_events":          ("Gestionar eventos",        "Puede crear, editar y eliminar eventos institucionales y recitales"),
    "org.manage_availability":    ("Gestionar disponibilidad docente", "Puede configurar los bloques de disponibilidad horaria de los profesores"),
    "org.manage_room_assignments": ("Asignar salas a horarios", "Puede asignar y reasignar salas físicas a los horarios de clases"),
    "org.manage_organization":    ("Gestionar organización",   "Puede ver y modificar la configuración general de la institución"),
    "org.access_all_teachers":    ("Acceso a datos de todos los profesores", "Permite acceder (según los demás permisos) a alumnos, inscripciones, horarios, clases y asistencias de otros profesores de la organización. Sin este permiso, solo se accede a lo propio."),
    "org.close_academic_year":    ("Cerrar la gestión", "Puede cerrar la gestión y enviar su reporte de cierre"),
    "org.manage_academic_years":  ("Gestionar año académico",  "Puede crear, abrir y cerrar gestiones y configurar recesos y feriados de la institución"),
}


@router.get(
    "/permissions/schema",
    summary="Ver el esquema de permisos configurables por rol",
)
async def get_permissions_schema(
    current_teacher: Teacher = Depends(require_permission("org.configure_permissions")),
) -> dict[str, list[PermissionKeyLabel]]:
    """
    Retorna la lista de permisos configurables para cada rol, con sus
    valores default y etiquetas para mostrar en la UI de la App Admin.

    No incluye 'org_admin' ya que sus permisos nunca se configuran.
    Los permisos marcados como `protected: true` no pueden ser desactivados.
    """
    # Todos los roles son configurables — el admin decide
    result = {}
    for role, defaults in PERMISSION_DEFAULTS.items():
        keys = []
        for key, default_value in defaults.items():
            label, description = _PERMISSION_LABELS.get(key, (key, ""))
            keys.append(PermissionKeyLabel(
                key=key,
                default=default_value,
                protected=False,
                label=label,
                description=description,
            ))
        result[role] = keys
    return result


@router.get(
    "/teachers/{teacher_id}/permissions",
    summary="Ver permisos efectivos de un teacher",
)
async def get_teacher_permissions(
    teacher_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.configure_permissions")),
) -> dict:
    """
    Retorna los permisos efectivos del teacher indicado.

    La respuesta incluye:
    - `custom_permissions`: overrides individuales guardados en BD (o null)
    - `resolved`: permisos efectivos completos (defaults del rol + custom_permissions)
    """
    _ensure_has_organization(current_teacher)

    result = await db.execute(
        select(Teacher).where(
            Teacher.id == teacher_id,
            Teacher.organization_id == current_teacher.organization_id,
        )
    )
    target = result.scalar_one_or_none()
    if not target:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Teacher no encontrado en tu organización.",
        )

    resolved = resolve_permissions(target.role, target.organization_id, target.custom_permissions)

    return {
        "teacher_id": target.id,
        "name": target.name,
        "role": target.role,
        "custom_permissions": target.custom_permissions,
        "resolved": resolved,
    }


# ────────────────────────────────────────────────────
# ORGANIZACIÓN / CONFIGURACIÓN
# ────────────────────────────────────────────────────


@router.get(
    "/organization",
    response_model=OrganizationResponse,
    summary="Obtener datos de la organización",
)
async def get_organization(
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.manage_organization")),
):
    """
    Retorna los datos de la organización del teacher autenticado.
    """
    if not current_teacher.organization_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tu cuenta no está asociada a ninguna organización.",
        )

    result = await db.execute(
        select(Organization).where(Organization.id == current_teacher.organization_id)
    )
    org = result.scalar_one_or_none()
    if not org:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Organización no encontrada.",
        )
    return org


@router.patch(
    "/organization",
    response_model=OrganizationResponse,
    summary="Actualizar datos de la organización",
)
async def update_organization(
    data: OrganizationUpdate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.manage_organization")),
):
    """
    Actualiza datos de la organización.
    """
    if not current_teacher.organization_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tu cuenta no está asociada a ninguna organización.",
        )

    # Excepción de seguridad no delegable: el cambio de nombre de la escuela
    # afecta la identidad institucional y solo puede ser realizado por el org_admin,
    # independientemente de que otros roles (como administrative) tengan el permiso
    # general 'org.manage_organization' habilitado.
    if data.name is not None:
        if current_teacher.role != "org_admin":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Solo el administrador de la organización puede cambiar el nombre de la escuela.",
            )

    result = await db.execute(
        select(Organization).where(Organization.id == current_teacher.organization_id)
    )
    org = result.scalar_one_or_none()
    if not org:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Organización no encontrada.",
        )

    if data.name is not None:
        stripped_name = data.name.strip()
        if not stripped_name:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="El nombre de la organización no puede estar vacío.",
            )
        org.name = stripped_name

    await db.commit()
    await db.refresh(org)
    return org


# ────────────────────────────────────────────────────
# SUCURSALES, SALAS Y ASIGNACIONES DE SALA
# ────────────────────────────────────────────────────


DAY_OF_WEEK_ORDER = ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday']

class BranchHourItem(BaseModel):
    day_of_week: Literal['monday','tuesday','wednesday','thursday','friday','saturday','sunday']
    morning_open: time_type | None = None
    morning_close: time_type | None = None
    afternoon_open: time_type | None = None
    afternoon_close: time_type | None = None
    is_closed: bool = False

    @model_validator(mode='after')
    def validate_turns(self):
        if self.is_closed:
            return self
        for opens, closes in ((self.morning_open, self.morning_close), (self.afternoon_open, self.afternoon_close)):
            if (opens is None) != (closes is None):
                raise ValueError("Cada turno necesita hora de apertura y de cierre.")
            if opens and opens >= closes:
                raise ValueError("La apertura debe ser anterior al cierre.")
        if self.morning_close and self.afternoon_open and self.morning_close > self.afternoon_open:
            raise ValueError("El turno de la tarde no puede empezar antes de que cierre el de la mañana.")
        return self

class BranchHourResponse(BranchHourItem):
    id: int
    branch_id: int
    model_config = ConfigDict(from_attributes=True)

class BranchCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    address: str | None = Field(None, max_length=255)
    slot_duration: int = Field(45, ge=15, le=120)


class BranchResponse(BaseModel):
    id: int
    organization_id: int
    name: str
    address: str | None = None
    active: bool
    slot_duration: int
    hours: list[BranchHourResponse] = []
    created_at: datetime_type
    updated_at: datetime_type

    model_config = ConfigDict(from_attributes=True)


class BranchUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=100)
    address: str | None = Field(None, max_length=255)
    active: bool | None = None
    slot_duration: int | None = Field(None, ge=15, le=120)


@router.post(
    "/branches",
    response_model=BranchResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Crear sucursal",
)
async def create_branch(
    data: BranchCreate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.manage_branches")),
):
    if not current_teacher.organization_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tu cuenta no está asociada a ninguna organización.",
        )

    branch = Branch(
        organization_id=current_teacher.organization_id,
        name=data.name,
        address=data.address,
        slot_duration=data.slot_duration,
    )
    db.add(branch)
    await db.commit()
    await db.refresh(branch)
    return branch


@router.get(
    "/branches",
    response_model=list[BranchResponse],
    summary="Listar sucursales de la organización",
)
async def list_branches(
    include_inactive: bool = False,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_panel_member),
):
    if not current_teacher.organization_id:
        return []

    query = select(Branch).where(
        Branch.organization_id == current_teacher.organization_id
    ).options(selectinload(Branch.hours))
    if not include_inactive:
        query = query.where(Branch.active.is_(True))
    query = query.order_by(Branch.name)

    result = await db.execute(query)
    return result.scalars().all()


@router.patch(
    "/branches/{branch_id}",
    response_model=BranchResponse,
    summary="Editar sucursal",
)
async def update_branch(
    branch_id: int,
    data: BranchUpdate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.manage_branches")),
):
    if not current_teacher.organization_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tu cuenta no está asociada a ninguna organización.",
        )

    result = await db.execute(
        select(Branch).where(
            Branch.id == branch_id,
            Branch.organization_id == current_teacher.organization_id,
        )
    )
    branch = result.scalar_one_or_none()
    if not branch:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Sucursal no encontrada en tu organización.",
        )

    if data.name is not None:
        branch.name = data.name
    if data.address is not None:
        branch.address = data.address
    if data.active is not None:
        branch.active = data.active
    if data.slot_duration is not None:
        branch.slot_duration = data.slot_duration

    await db.commit()
    await db.refresh(branch)
    return branch


@router.get(
    "/branches/{branch_id}/hours",
    response_model=list[BranchHourResponse],
    summary="Obtener horarios de apertura de una sucursal",
)
async def get_branch_hours(
    branch_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.manage_users")),
):
    result = await db.execute(
        select(Branch).where(
            Branch.id == branch_id,
            Branch.organization_id == current_teacher.organization_id,
        )
    )
    branch = result.scalar_one_or_none()
    if not branch:
        raise HTTPException(status_code=404, detail="Sucursal no encontrada.")

    result = await db.execute(
        select(BranchHours)
        .where(BranchHours.branch_id == branch_id)
        .order_by(
            case(
                *((BranchHours.day_of_week == d, i) for i, d in enumerate(DAY_OF_WEEK_ORDER)),
                else_=99,
            )
        )
    )
    return result.scalars().all()


@router.put(
    "/branches/{branch_id}/hours",
    response_model=list[BranchHourResponse],
    summary="Reemplazar horarios de apertura de una sucursal (upsert completo)",
)
async def upsert_branch_hours(
    branch_id: int,
    data: list[BranchHourItem],
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.manage_branches")),
):
    result = await db.execute(
        select(Branch).where(
            Branch.id == branch_id,
            Branch.organization_id == current_teacher.organization_id,
        )
    )
    branch = result.scalar_one_or_none()
    if not branch:
        raise HTTPException(status_code=404, detail="Sucursal no encontrada.")

    # Eliminar registros existentes y reemplazar
    await db.execute(
        delete(BranchHours).where(BranchHours.branch_id == branch_id)
    )

    new_hours = [
        BranchHours(branch_id=branch_id, **item.model_dump())
        for item in data
    ]
    db.add_all(new_hours)
    await db.flush()
    await institution.apply_branch_hours(db, current_teacher.organization_id)
    await db.commit()

    result = await db.execute(
        select(BranchHours)
        .where(BranchHours.branch_id == branch_id)
        .order_by(
            case(
                *((BranchHours.day_of_week == d, i) for i, d in enumerate(DAY_OF_WEEK_ORDER)),
                else_=99,
            )
        )
    )
    return result.scalars().all()


class RoomCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    description: str | None = Field(None, max_length=255)
    capacity: int = Field(default=1, ge=1)
    instrument_ids: list[int] = Field(default_factory=list)


class RoomResponse(BaseModel):
    id: int
    branch_id: int
    organization_id: int
    name: str
    description: str | None = None
    capacity: int
    active: bool
    instrument_ids: list[int] = Field(default_factory=list)
    created_at: datetime_type
    updated_at: datetime_type

    model_config = ConfigDict(from_attributes=True)


class RoomUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=100)
    description: str | None = Field(None, max_length=255)
    capacity: int | None = Field(None, ge=1)
    active: bool | None = None
    instrument_ids: list[int] | None = None


@router.post(
    "/branches/{branch_id}/rooms",
    response_model=RoomResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Crear sala en una sucursal",
)
async def create_room(
    branch_id: int,
    data: RoomCreate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.manage_branches")),
):
    if not current_teacher.organization_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tu cuenta no está asociada a ninguna organización.",
        )

    result = await db.execute(
        select(Branch).where(
            Branch.id == branch_id,
            Branch.organization_id == current_teacher.organization_id,
        )
    )
    branch = result.scalar_one_or_none()
    if not branch:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Sucursal no encontrada en tu organización.",
        )

    room = Room(
        branch_id=branch_id,
        organization_id=current_teacher.organization_id,
        name=data.name,
        description=data.description,
        capacity=data.capacity,
    )
    db.add(room)
    if data.instrument_ids:
        unique_instrument_ids = list(dict.fromkeys(data.instrument_ids))
        await institution.ensure_subjects_usable(db, current_teacher.organization_id, unique_instrument_ids)
        instr_res = await db.execute(select(Instrument).where(Instrument.id.in_(unique_instrument_ids)))
        instruments = instr_res.scalars().all()
        if len(instruments) != len(unique_instrument_ids):
            found_ids = {i.id for i in instruments}
            missing = [i for i in unique_instrument_ids if i not in found_ids]
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Instrumentos no encontrados: {missing}")
        room.instruments = list(instruments)

    await db.commit()
    await db.refresh(room)
    return _build_room_response(room)


def _build_room_response(room: Room) -> dict:
    return {
        "id": room.id,
        "branch_id": room.branch_id,
        "organization_id": room.organization_id,
        "name": room.name,
        "description": room.description,
        "capacity": room.capacity,
        "active": room.active,
        "instrument_ids": [instrument.id for instrument in getattr(room, "instruments", [])],
        "created_at": room.created_at,
        "updated_at": room.updated_at,
    }


async def _load_instruments_by_ids(db: AsyncSession, instrument_ids: list[int]) -> list[Instrument]:
    if not instrument_ids:
        return []
    unique_instrument_ids = list(dict.fromkeys(instrument_ids))
    result = await db.execute(select(Instrument).where(Instrument.id.in_(unique_instrument_ids)))
    instruments = result.scalars().all()
    if len(instruments) != len(unique_instrument_ids):
        found_ids = {i.id for i in instruments}
        missing = [i for i in unique_instrument_ids if i not in found_ids]
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Instrumentos no encontrados: {missing}")
    return list(instruments)


async def _list_org_rooms_filtered(
    db: AsyncSession,
    current_teacher: Teacher,
    include_inactive: bool,
    branch_id: Optional[int] = None,
) -> list[RoomResponse]:
    if not current_teacher.organization_id:
        return []

    can_manage_branches = resolve_permissions(
        current_teacher.role,
        current_teacher.organization_id,
        current_teacher.custom_permissions,
    ).get("org.manage_branches", False)

    conditions = [Room.organization_id == current_teacher.organization_id]
    if branch_id is not None:
        conditions.append(Room.branch_id == branch_id)
    if not (include_inactive and can_manage_branches):
        conditions.append(Room.active.is_(True))

    result = await db.execute(
        select(Room)
        .options(selectinload(Room.instruments))
        .where(*conditions)
        .order_by(Room.name)
    )
    return [_build_room_response(room) for room in result.scalars().all()]


@router.get(
    "/branches/{branch_id}/rooms",
    response_model=list[RoomResponse],
    summary="Listar salas de una sucursal",
)
async def list_branch_rooms(
    branch_id: int,
    include_inactive: bool = False,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_panel_member),
):
    return await _list_org_rooms_filtered(
        db=db,
        current_teacher=current_teacher,
        include_inactive=include_inactive,
        branch_id=branch_id,
    )


@router.get(
    "/rooms",
    response_model=list[RoomResponse],
    summary="Listar todas las salas de la organización",
)
async def list_org_rooms(
    include_inactive: bool = False,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_panel_member),
):
    return await _list_org_rooms_filtered(
        db=db,
        current_teacher=current_teacher,
        include_inactive=include_inactive,
    )


@router.patch(
    "/rooms/{room_id}",
    response_model=RoomResponse,
    summary="Editar sala",
)
async def update_room(
    room_id: int,
    data: RoomUpdate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.manage_branches")),
):
    if not current_teacher.organization_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tu cuenta no está asociada a ninguna organización.",
        )

    result = await db.execute(
        select(Room).options(selectinload(Room.instruments)).where(
            Room.id == room_id,
            Room.organization_id == current_teacher.organization_id,
        )
    )
    room = result.scalar_one_or_none()
    if not room:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Sala no encontrada en tu organización.",
        )

    if data.name is not None:
        room.name = data.name
    if data.description is not None:
        room.description = data.description
    if data.capacity is not None:
        room.capacity = data.capacity

    if data.instrument_ids is not None:
        await institution.ensure_subjects_usable(db, current_teacher.organization_id, data.instrument_ids)
        room.instruments = await _load_instruments_by_ids(db, data.instrument_ids)

    if data.active is not None and data.active is False:
        today = datetime_date.today()
        active_schedules_count = await db.scalar(
            select(func.count()).select_from(Schedule).where(
                Schedule.room_id == room.id,
                Schedule.active.is_(True),
            )
        )
        future_classes_count = await db.scalar(
            select(func.count()).select_from(Class).where(
                Class.room_id == room.id,
                Class.date >= today,
                Class.status == ClassStatus.SCHEDULED,
            )
        )

        await db.execute(sql_delete(RoomPeriod).where(RoomPeriod.room_id == room.id))
        if active_schedules_count or future_classes_count:
            await db.execute(
                update(Schedule)
                .where(Schedule.room_id == room.id, Schedule.active.is_(True))
                .values(room_id=None)
            )
            await db.execute(
                update(Class)
                .where(
                    Class.room_id == room.id,
                    Class.date >= today,
                    Class.status == ClassStatus.SCHEDULED,
                )
                .values(room_id=None)
            )
        room.active = False
    elif data.active is not None:
        room.active = data.active

    await db.commit()
    await db.refresh(room)
    return _build_room_response(room)


@router.delete(
    "/rooms/{room_id}",
    response_model=dict,
    summary="Eliminar sala",
)
async def delete_room(
    room_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.manage_branches")),
):
    if not current_teacher.organization_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tu cuenta no está asociada a ninguna organización.",
        )

    result = await db.execute(
        select(Room).where(
            Room.id == room_id,
            Room.organization_id == current_teacher.organization_id,
        )
    )
    room = result.scalar_one_or_none()
    if not room:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Sala no encontrada en tu organización.",
        )

    active_schedules_count = await db.scalar(
        select(func.count()).select_from(Schedule).where(
            Schedule.room_id == room.id,
            Schedule.active.is_(True),
        )
    )
    if active_schedules_count:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Esta sala tiene {active_schedules_count} horario(s) asignado(s). Reasigná los horarios antes de eliminar la sala.",
        )

    today = datetime_date.today()
    future_classes_count = await db.scalar(
        select(func.count()).select_from(Class).where(
            Class.room_id == room.id,
            Class.date >= today,
            Class.status == ClassStatus.SCHEDULED,
        )
    )
    if future_classes_count:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Esta sala tiene {future_classes_count} clase(s) futura(s) asignada(s).",
        )

    await db.delete(room)
    await db.commit()
    return {"deleted": True, "room_id": room_id}


@router.delete(
    "/branches/{branch_id}",
    response_model=dict,
    summary="Eliminar sucursal",
)
async def delete_branch(
    branch_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.manage_branches")),
):
    if not current_teacher.organization_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tu cuenta no está asociada a ninguna organización.",
        )

    branch_result = await db.execute(
        select(Branch).options(selectinload(Branch.rooms)).where(
            Branch.id == branch_id,
            Branch.organization_id == current_teacher.organization_id,
        )
    )
    branch = branch_result.scalar_one_or_none()
    if not branch:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Sucursal no encontrada en tu organización.",
        )

    today = datetime_date.today()
    for room in branch.rooms or []:
        active_schedules_count = await db.scalar(
            select(func.count()).select_from(Schedule).where(
                Schedule.room_id == room.id,
                Schedule.active.is_(True),
            )
        )
        future_classes_count = await db.scalar(
            select(func.count()).select_from(Class).where(
                Class.room_id == room.id,
                Class.date >= today,
                Class.status == ClassStatus.SCHEDULED,
            )
        )
        if active_schedules_count or future_classes_count:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="La sucursal tiene salas con horarios asignados. Reasigná los horarios antes de eliminar la sucursal.",
            )

    await db.delete(branch)
    await db.commit()
    return {"deleted": True, "branch_id": branch_id}


class AdminScheduleRoomItem(BaseModel):
    id: int
    teacher_id: int
    teacher_name: str
    day: str
    time: time_module
    duration: int
    room_id: int | None = None
    room_name: str | None = None
    student_name: str | None = None
    instrument_name: str | None = None
    instrument_id: int | None = None
    next_room_name: str | None = None
    next_room_from: datetime_date | None = None

    model_config = ConfigDict(from_attributes=True)


class ScheduleRoomAssign(BaseModel):
    room_id: int | None
    from_date: datetime_date | None = None  # vacío = desde hoy


async def _room_items(db: AsyncSession, schedules: list[Schedule]) -> list[AdminScheduleRoomItem]:
    """Horarios con su sala habitual y el próximo cambio programado, si hay."""
    upcoming: dict[int, tuple] = {}
    ids = [schedule.id for schedule in schedules]
    if ids:
        rows = await db.execute(
            select(RoomPeriod.schedule_id, RoomPeriod.start_date, Room.name)
            .outerjoin(Room, Room.id == RoomPeriod.room_id)
            .where(
                RoomPeriod.schedule_id.in_(ids), RoomPeriod.end_date.is_(None), RoomPeriod.outage_id.is_(None),
                RoomPeriod.start_date > datetime_date.today(),
            )
        )
        upcoming = {schedule_id: (start, name or "Sin sala") for schedule_id, start, name in rows.all()}

    items = []
    for schedule in schedules:
        enrollment = schedule.enrollment
        start, name = upcoming.get(schedule.id, (None, None))
        items.append(AdminScheduleRoomItem(
            id=schedule.id,
            teacher_id=schedule.teacher_id,
            teacher_name=schedule.teacher.name if schedule.teacher else "",
            day=schedule.day.value if schedule.day else "",
            time=schedule.time,
            duration=schedule.duration,
            room_id=schedule.room_id,
            room_name=schedule.room.name if schedule.room else None,
            student_name=enrollment.student.name if enrollment and enrollment.student else None,
            instrument_name=enrollment.instrument.name if enrollment and enrollment.instrument else None,
            instrument_id=enrollment.instrument_id if enrollment else None,
            next_room_name=name,
            next_room_from=start,
        ))
    return items


@router.get(
    "/schedules",
    response_model=list[AdminScheduleRoomItem],
    summary="Listar horarios activos de la organización",
)
async def list_org_schedules(
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.manage_room_assignments")),
):
    if not current_teacher.organization_id:
        return []

    query = select(Schedule).options(
        selectinload(Schedule.teacher),
        selectinload(Schedule.enrollment).selectinload(Enrollment.student),
        selectinload(Schedule.enrollment).selectinload(Enrollment.instrument),
        selectinload(Schedule.room),
    ).join(Teacher).where(
        Teacher.organization_id == current_teacher.organization_id,
        Teacher.is_instructor == True,
        Schedule.active.is_(True),
    ).order_by(Teacher.name, Schedule.day, Schedule.time)

    result = await db.execute(query)
    schedules = result.scalars().all()

    return await _room_items(db, list(schedules))


@router.patch(
    "/schedules/{schedule_id}/room",
    response_model=AdminScheduleRoomItem,
    summary="Asignar o desasignar una sala a un horario recurrente",
)
async def update_schedule_room(
    schedule_id: int,
    data: ScheduleRoomAssign,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.manage_room_assignments")),
):
    if not current_teacher.organization_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tu cuenta no está asociada a ninguna organización.",
        )

    query = select(Schedule).options(
        selectinload(Schedule.teacher),
        selectinload(Schedule.enrollment).selectinload(Enrollment.student),
        selectinload(Schedule.enrollment).selectinload(Enrollment.instrument),
        selectinload(Schedule.room),
    ).join(Teacher).where(
        Schedule.id == schedule_id,
        Teacher.organization_id == current_teacher.organization_id,
    )

    result = await db.execute(query)
    schedule = result.scalar_one_or_none()

    if not schedule:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Horario no encontrado en tu organización.",
        )

    today = datetime_date.today()
    start = max(data.from_date or today, today)
    if data.room_id is not None:
        room_result = await db.execute(
            select(Room).where(
                Room.id == data.room_id,
                Room.organization_id == current_teacher.organization_id,
                Room.active.is_(True),
            )
        )
        room = room_result.scalar_one_or_none()
        if not room:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Sala no encontrada en tu organización.",
            )
        occupancy = await room_periods.Occupancy.load(db, current_teacher.organization_id, start, None)
        item = next((other for other in occupancy.schedules if other.id == schedule.id), schedule)
        problem = occupancy.conflict(
            room.id, item, room_periods.occurrences(item, start, None), ignore_schedules={schedule.id}
        )
        if problem:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"{room.name}: {problem}.")

    # Un cambio nuevo reemplaza los "desde tal fecha en adelante" anteriores
    open_periods = (await db.execute(
        select(RoomPeriod).where(
            RoomPeriod.schedule_id == schedule.id, RoomPeriod.end_date.is_(None), RoomPeriod.outage_id.is_(None),
        )
    )).scalars().all()
    for period in open_periods:
        if period.start_date >= start:
            await db.delete(period)
        else:
            period.end_date = start - timedelta(days=1)

    if start > today:
        db.add(RoomPeriod(
            organization_id=current_teacher.organization_id, schedule_id=schedule.id,
            room_id=data.room_id, start_date=start,
        ))
    else:
        schedule.room_id = data.room_id
    await db.flush()
    await room_periods.apply_to_classes(db, schedule, start)

    await db.commit()
    await db.refresh(schedule, ["room"])

    return (await _room_items(db, [schedule]))[0]


class TeacherPermissionsUpdate(BaseModel):
    """
    Body para actualizar permisos individuales de un teacher.

    - Enviar null en custom_permissions resetea al default del rol.
    - Solo se aceptan claves conocidas para el rol del teacher.
    - Las claves protegidas (ALWAYS_ALLOWED_KEYS) se ignoran silenciosamente.

    Ejemplo:
    {
        "custom_permissions": {
            "students.create": true,
            "classes.delete": false
        }
    }
    """
    custom_permissions: dict[str, bool] | None


@router.patch(
    "/teachers/{teacher_id}/permissions",
    summary="Configurar permisos individuales de un teacher",
)
async def update_teacher_permissions(
    teacher_id: int,
    data: TeacherPermissionsUpdate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.configure_permissions")),
) -> dict:
    """
    Actualiza los custom_permissions de un teacher específico.

    Reglas:
    - No puedes modificar tus propios permisos.
    - No se pueden configurar permisos de un org_admin.
    - Claves desconocidas para el rol devuelven error 400.
    - Claves protegidas (ALWAYS_ALLOWED_KEYS) se ignoran silenciosamente.
    - Enviar null resetea al default del rol (elimina todos los overrides).
    """
    _ensure_has_organization(current_teacher)

    if teacher_id == current_teacher.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No puedes modificar tus propios permisos.",
        )

    result = await db.execute(
        select(Teacher).where(
            Teacher.id == teacher_id,
            Teacher.organization_id == current_teacher.organization_id,
        )
    )
    target = result.scalar_one_or_none()
    if not target:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Teacher no encontrado en tu organización.",
        )

    if data.custom_permissions is None:
        target.custom_permissions = None
    else:
        known_keys = set(PERMISSION_DEFAULTS.get(target.role, {}).keys())
        clean: dict[str, bool] = {}
        for key, value in data.custom_permissions.items():
            if key not in known_keys:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Clave de permiso desconocida: '{key}' para rol '{target.role}'.",
                )
            clean[key] = value
        # Asignar con flag_modified para forzar que SQLAlchemy detecte el cambio en JSONB
        # pyrefly: ignore [missing-import]
        from sqlalchemy.orm.attributes import flag_modified
        target.custom_permissions = clean if clean else None
        flag_modified(target, "custom_permissions")

    await db.commit()
    await db.refresh(target)

    resolved = resolve_permissions(target.role, target.organization_id, target.custom_permissions)
    return {
        "teacher_id": target.id,
        "name": target.name,
        "role": target.role,
        "custom_permissions": target.custom_permissions,
        "resolved": resolved,
    }


# ────────────────────────────────────────────────────
# EVENTOS
# ────────────────────────────────────────────────────


class EventCreate(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    description: str | None = Field(None)
    event_type: str = Field(default="other")
    date: datetime_date
    time_start: time_module
    duration: int = Field(..., gt=0)
    room_id: int | None = None
    guest_name: str | None = Field(None, max_length=200)
    guest_email: str | None = Field(None, max_length=255)
    notes: str | None = None
    teacher_ids: list[int] = Field(default_factory=list)
    student_ids: list[int] = Field(default_factory=list)
    lead_teacher_id: int | None = None


class EventUpdate(BaseModel):
    title: str | None = Field(None, min_length=1, max_length=200)
    description: str | None = None
    event_type: str | None = None
    date: datetime_date | None = None
    time_start: time_module | None = None
    duration: int | None = Field(None, gt=0)
    room_id: int | None = None
    guest_name: str | None = None
    guest_email: str | None = None
    notes: str | None = None
    teacher_ids: list[int] | None = None
    student_ids: list[int] | None = None
    lead_teacher_id: int | None = None


class TeacherBrief(BaseModel):
    id: int
    name: str
    email: str
    model_config = ConfigDict(from_attributes=True)


class StudentBrief(BaseModel):
    id: int
    name: str
    model_config = ConfigDict(from_attributes=True)


class RoomBrief(BaseModel):
    id: int
    name: str
    branch_id: int
    model_config = ConfigDict(from_attributes=True)


class EventResponse(BaseModel):
    id: int
    organization_id: int
    room_id: int | None
    room: RoomBrief | None
    title: str
    description: str | None
    event_type: str
    date: datetime_date
    time_start: time_module
    duration: int
    guest_name: str | None
    guest_email: str | None
    notes: str | None
    created_by_id: int | None
    created_by: TeacherBrief | None
    teachers: list[TeacherBrief]
    lead_teacher_id: int | None = None
    students: list[StudentBrief]
    calendar_emails: list[str]
    created_at: str
    updated_at: str
    model_config = ConfigDict(from_attributes=True)


def build_event_response(event: Event) -> dict:
    emails: set[str] = set()
    for teacher in event.teachers or []:
        if teacher.email:
            emails.add(teacher.email)
    for student in event.students or []:
        if student.email:
            emails.add(student.email)
    if event.guest_email:
        emails.add(event.guest_email)

    return {
        "id": event.id,
        "organization_id": event.organization_id,
        "room_id": event.room_id,
        "room": event.room,
        "title": event.title,
        "description": event.description,
        "event_type": event.event_type,
        "date": event.date,
        "time_start": event.time_start,
        "duration": event.duration,
        "guest_name": event.guest_name,
        "guest_email": event.guest_email,
        "notes": event.notes,
        "created_by_id": event.created_by_id,
        "created_by": event.created_by,
        "teachers": event.teachers,
        "lead_teacher_id": event.lead_teacher_id,
        "students": event.students,
        "calendar_emails": sorted(emails),
        "created_at": event.created_at.isoformat() if event.created_at else None,
        "updated_at": event.updated_at.isoformat() if event.updated_at else None,
    }


def _validate_email_format(email: str) -> None:
    if "@" not in email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email inválido. Debe contener '@'.",
        )


async def _load_teachers_for_organization(db: AsyncSession, teacher_ids: list[int], org_id: int) -> list[Teacher]:
    if not teacher_ids:
        return []

    unique_teacher_ids = list(dict.fromkeys(teacher_ids))
    result = await db.execute(
        select(Teacher).where(
            Teacher.id.in_(unique_teacher_ids),
            Teacher.organization_id == org_id,
        )
    )
    teachers = result.scalars().all()
    missing = [teacher_id for teacher_id in unique_teacher_ids if teacher_id not in {t.id for t in teachers}]
    if missing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Teacher no encontrado en tu organización: {missing[0]}.",
        )
    return list(teachers)


async def _load_students_for_organization(db: AsyncSession, student_ids: list[int], org_id: int) -> list[Student]:
    if not student_ids:
        return []

    unique_student_ids = list(dict.fromkeys(student_ids))
    result = await db.execute(
        select(Student).join(Teacher).where(
            Student.id.in_(unique_student_ids),
            Teacher.organization_id == org_id,
        )
    )
    students = result.scalars().all()
    missing = [student_id for student_id in unique_student_ids if student_id not in {s.id for s in students}]
    if missing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Student no encontrado en tu organización: {missing[0]}.",
        )
    return list(students)


def _ensure_lead_in_event(lead_teacher_id: int | None, teachers: list) -> None:
    if lead_teacher_id is not None and lead_teacher_id not in {t.id for t in teachers}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El encargado tiene que ser uno de los profesores del evento.",
        )


def _event_slot(event: Event) -> tuple:
    """Lo que puede hacer chocar un evento con otro."""
    return (event.date, event.time_start, event.duration, event.room_id,
            {t.id for t in event.teachers}, {s.id for s in event.students})


def _hours(at, minutes: int) -> str:
    end = at.hour * 60 + at.minute + minutes
    return f"de {at:%H:%M} a {end // 60 % 24:02d}:{end % 60:02d}"


async def _event_conflict_details(db: AsyncSession, event, exclude_id: int | None = None) -> list[dict]:
    """
    Eventos y clases que se pisan con este y comparten sala, profesores o alumnos.
    Cada choque dice de qué es (room, teacher, student) para mostrarlo junto a ese campo.
    """
    start = event.time_start.hour * 60 + event.time_start.minute
    teacher_ids = {t.id for t in event.teachers}
    student_ids = {s.id for s in event.students}

    def overlaps(at, minutes) -> bool:
        other_start = at.hour * 60 + at.minute
        return start < other_start + minutes and other_start < start + event.duration

    def place(item) -> str:
        room = getattr(item, "room", None)
        return f" ({room.name})" if room else ""

    def room_of(item) -> str:
        room = getattr(item, "room", None)
        return room.name if room else "La sala"

    found: dict[str, str] = {}  # mensaje -> tipo, sin repetidos
    allowed: set[str] = set()   # avisan pero dejan guardar
    # Solo al encargado no se lo puede tener en dos lugares; los demás participantes solo reciben aviso
    lead_id = getattr(event, "lead_teacher_id", None)

    events = await db.execute(
        select(Event).options(selectinload(Event.room))
        .where(Event.organization_id == event.organization_id, Event.date == event.date)
    )
    for other in events.scalars().all():
        if other.id == exclude_id or not overlaps(other.time_start, other.duration):
            continue
        hours = _hours(other.time_start, other.duration)
        what = f"el evento «{other.title}»"
        if event.room_id is not None and other.room_id == event.room_id:
            found[f"{room_of(other)} ya está ocupada {hours} por {what}."] = "room"
        for t in other.teachers:
            if t.id not in teacher_ids:
                continue
            if t.id == lead_id and getattr(other, "lead_teacher_id", None) == t.id:
                found[f"{t.name} no puede estar en dos lugares a la vez: {hours} ya es el encargado de "
                      f"{what}{place(other)}."] = "teacher"
            else:
                message = f"{t.name} también está {hours} en {what}{place(other)}. Se puede guardar igual."
                found[message] = "teacher"
                allowed.add(message)
        for s in other.students:
            if s.id in student_ids:
                found[f"{s.name} ya está {hours} en {what}{place(other)}."] = "student"

    classes = await db.execute(
        select(Class)
        .options(selectinload(Class.teacher), selectinload(Class.schedule), selectinload(Class.attendance),
                 selectinload(Class.enrollment).selectinload(Enrollment.student))
        .join(Teacher, Teacher.id == Class.teacher_id)
        .where(Teacher.organization_id == event.organization_id, Class.date == event.date,
               Class.status != ClassStatus.CANCELLED)
        .order_by(Class.time)
    )
    for cls in classes.scalars().all():
        # Con licencia el alumno no viene: profesor, sala y alumno quedan libres
        attendance = getattr(cls, "attendance", None)
        if not overlaps(cls.time, cls.duration) or (attendance and attendance.status == AttendanceStatus.LICENSE):
            continue
        hours = _hours(cls.time, cls.duration)
        student = cls.enrollment.student if cls.enrollment else None
        who = student.name if student else "otro alumno"
        # La sala de una clase es la propia o, si no tiene, la de su horario
        source = cls if cls.room_id else getattr(cls, "schedule", None)
        room_id = source.room_id if source else None
        if event.room_id is not None and room_id == event.room_id:
            found[f"{room_of(source)} ya está ocupada {hours} por la clase de {who} "
                  f"(con {cls.teacher.name})."] = "room"
        if cls.teacher_id in teacher_ids and cls.teacher_id == lead_id:
            found[f"{cls.teacher.name} es el encargado del evento y {hours} tiene clase con {who}{place(source)}. "
                  f"Elegí otro horario u otro encargado."] = "teacher"
        elif cls.teacher_id in teacher_ids:
            # Puede salir un momento de su clase (ej. ver un ensayo): se avisa, no se bloquea
            message = f"{cls.teacher.name} también tiene clase {hours} con {who}{place(source)}. Se puede guardar igual."
            found[message] = "teacher"
            allowed.add(message)
        if student and student.id in student_ids:
            found[f"{student.name} ya tiene clase {hours} con {cls.teacher.name}{place(source)}."] = "student"
    return [{"kind": kind, "message": message, "blocking": message not in allowed} for message, kind in found.items()]


async def _event_conflicts(db: AsyncSession, event, exclude_id: int | None = None) -> list[str]:
    return [c["message"] for c in await _event_conflict_details(db, event, exclude_id)]


async def _ensure_no_event_clash(db: AsyncSession, event: Event, exclude_id: int | None = None) -> None:
    conflicts = [c["message"] for c in await _event_conflict_details(db, event, exclude_id) if c["blocking"]]
    if conflicts:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=" ".join(conflicts))


async def _ensure_room_free_for_class(db: AsyncSession, class_obj: Class, organization_id: int) -> None:
    """La misma sala no se ocupa dos veces. Los alumnos de una clase grupal la comparten."""
    draft = SimpleNamespace(
        organization_id=organization_id, date=class_obj.date, time_start=class_obj.time,
        duration=class_obj.duration, room_id=class_obj.room_id, teachers=[], students=[],
    )
    room = await db.get(Room, class_obj.room_id)
    occupancy = await room_periods.Occupancy.load(db, organization_id, class_obj.date, class_obj.date)
    problem = occupancy.conflict(class_obj.room_id, class_obj, [class_obj.date], ignore_schedules={class_obj.schedule_id}
                                 if class_obj.schedule_id else (), ignore_classes={class_obj.id})
    events = [c["message"] for c in await _event_conflict_details(db, draft)
              if c["kind"] == "room" and "evento" in c["message"]]
    if problem or events:
        name = room.name if room else "La sala"
        detail = f"{name}: {problem}." if problem else " ".join(events)
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)


class EventCheck(BaseModel):
    date: datetime_date
    time_start: time_module
    duration: int = Field(..., gt=0)
    room_id: int | None = None
    teacher_ids: list[int] = Field(default_factory=list)
    student_ids: list[int] = Field(default_factory=list)
    lead_teacher_id: int | None = None


@router.post("/events/check", summary="Avisar choques de un evento antes de guardarlo")
async def check_event(
    data: EventCheck,
    exclude_id: int | None = None,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.manage_events")),
):
    org_id = current_teacher.organization_id
    if not org_id:
        return {"conflicts": [], "details": []}
    draft = SimpleNamespace(
        organization_id=org_id, date=data.date, time_start=data.time_start, duration=data.duration,
        room_id=data.room_id, lead_teacher_id=data.lead_teacher_id,
        teachers=await _load_teachers_for_organization(db, data.teacher_ids, org_id),
        students=await _load_students_for_organization(db, data.student_ids, org_id),
    )
    details = await _event_conflict_details(db, draft, exclude_id)
    return {"conflicts": [c["message"] for c in details], "details": details}


@router.post(
    "/events",
    response_model=EventResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Crear evento",
)
async def create_event(
    data: EventCreate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.manage_events")),
):
    if not current_teacher.organization_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tu cuenta no está asociada a ninguna organización.",
        )

    if data.event_type not in EVENT_TYPES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Tipo de evento inválido. Opciones válidas: {', '.join(EVENT_TYPES)}.",
        )

    if data.duration <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="La duración debe ser mayor a 0.",
        )

    if data.guest_email is not None:
        _validate_email_format(data.guest_email)

    room = None
    if data.room_id is not None:
        room_result = await db.execute(
            select(Room).where(
                Room.id == data.room_id,
                Room.organization_id == current_teacher.organization_id,
            )
        )
        room = room_result.scalar_one_or_none()
        if not room:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Sala no encontrada en tu organización.",
            )
        if not room.active:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Sala inactiva. No se puede asignar a un evento.",
            )

    validated_teachers = await _load_teachers_for_organization(
        db, data.teacher_ids, current_teacher.organization_id
    )
    validated_students = await _load_students_for_organization(
        db, data.student_ids, current_teacher.organization_id
    )

    event = Event(
        organization_id=current_teacher.organization_id,
        room_id=data.room_id,
        title=data.title,
        description=data.description,
        event_type=data.event_type,
        date=data.date,
        time_start=data.time_start,
        duration=data.duration,
        guest_name=data.guest_name,
        guest_email=data.guest_email,
        notes=data.notes,
        created_by_id=current_teacher.id,
    )
    _ensure_lead_in_event(data.lead_teacher_id, validated_teachers)
    event.lead_teacher_id = data.lead_teacher_id
    event.teachers = validated_teachers
    event.students = validated_students
    await _ensure_no_event_clash(db, event)
    db.add(event)
    targets = recovery.add_notice(
        db, [t.id for t in validated_teachers], current_teacher.id, f"Nuevo evento: {event.title}",
        f"{recovery.when(event.date, event.time_start)}.",
    )
    await db.commit()
    await db.refresh(event)
    await recovery.push(targets, f"event-{event.id}")
    return build_event_response(event)


@router.get(
    "/events",
    response_model=list[EventResponse],
    summary="Listar eventos de la organización",
)
async def list_events(
    date_from: datetime_date | None = None,
    date_to: datetime_date | None = None,
    event_type: str | None = None,
    room_id: int | None = None,
    teacher_id: int | None = None,
    upcoming_only: bool = False,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.manage_users")),
):
    if not current_teacher.organization_id:
        return []

    if date_from is not None and date_to is not None and date_from > date_to:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El filtro date_from no puede ser mayor que date_to.",
        )

    if event_type is not None and event_type not in EVENT_TYPES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Tipo de evento inválido. Opciones válidas: {', '.join(EVENT_TYPES)}.",
        )

    query = select(Event).where(Event.organization_id == current_teacher.organization_id)

    if date_from is not None:
        query = query.where(Event.date >= date_from)
    if date_to is not None:
        query = query.where(Event.date <= date_to)
    if event_type is not None:
        query = query.where(Event.event_type == event_type)
    if room_id is not None:
        query = query.where(Event.room_id == room_id)
    if upcoming_only:
        query = query.where(Event.date >= datetime_date.today())
    if teacher_id is not None:
        query = query.join(Event.teachers).where(Teacher.id == teacher_id).distinct()

    query = query.order_by(Event.date, Event.time_start)
    result = await db.execute(query)
    events = result.scalars().unique().all()
    return [build_event_response(event) for event in events]


@router.get(
    "/events/{event_id}",
    response_model=EventResponse,
    summary="Obtener un evento",
)
async def get_event(
    event_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.manage_events")),
):
    if not current_teacher.organization_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tu cuenta no está asociada a ninguna organización.",
        )

    result = await db.execute(
        select(Event).where(
            Event.id == event_id,
            Event.organization_id == current_teacher.organization_id,
        )
    )
    event = result.scalar_one_or_none()
    if not event:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Evento no encontrado en tu organización.",
        )
    return build_event_response(event)


@router.patch(
    "/events/{event_id}",
    response_model=EventResponse,
    summary="Actualizar un evento",
)
async def update_event(
    event_id: int,
    data: EventUpdate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.manage_events")),
):
    if not current_teacher.organization_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tu cuenta no está asociada a ninguna organización.",
        )

    result = await db.execute(
        select(Event).where(
            Event.id == event_id,
            Event.organization_id == current_teacher.organization_id,
        )
    )
    event = result.scalar_one_or_none()
    if not event:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Evento no encontrado en tu organización.",
        )

    data_dict = data.model_dump(exclude_unset=True)
    before = _event_slot(event)
    old_lead = event.lead_teacher_id
    old_title = event.title

    if "event_type" in data_dict and data.event_type is not None:
        if data.event_type not in EVENT_TYPES:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Tipo de evento inválido. Opciones válidas: {', '.join(EVENT_TYPES)}.",
            )

    if "duration" in data_dict and data.duration is not None and data.duration <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="La duración debe ser mayor a 0.",
        )

    if "guest_email" in data_dict and data.guest_email is not None:
        _validate_email_format(data.guest_email)

    if "room_id" in data_dict:
        if data.room_id is not None:
            room_result = await db.execute(
                select(Room).where(
                    Room.id == data.room_id,
                    Room.organization_id == current_teacher.organization_id,
                )
            )
            room = room_result.scalar_one_or_none()
            if not room:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Sala no encontrada en tu organización.",
                )
            if not room.active:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Sala inactiva. No se puede asignar a un evento.",
                )
            event.room_id = data.room_id
        else:
            event.room_id = None

    if "title" in data_dict and data.title is not None:
        event.title = data.title
    if "description" in data_dict:
        event.description = data.description
    if "event_type" in data_dict and data.event_type is not None:
        event.event_type = data.event_type
    if "date" in data_dict and data.date is not None:
        event.date = data.date
    if "time_start" in data_dict and data.time_start is not None:
        event.time_start = data.time_start
    if "duration" in data_dict and data.duration is not None:
        event.duration = data.duration
    if "guest_name" in data_dict:
        event.guest_name = data.guest_name
    if "guest_email" in data_dict:
        event.guest_email = data.guest_email
    if "notes" in data_dict:
        event.notes = data.notes

    if "teacher_ids" in data_dict:
        event.teachers = await _load_teachers_for_organization(
            db, data.teacher_ids or [], current_teacher.organization_id
        )

    if "lead_teacher_id" in data_dict:
        _ensure_lead_in_event(data.lead_teacher_id, event.teachers)
        event.lead_teacher_id = data.lead_teacher_id
    elif event.lead_teacher_id not in {t.id for t in event.teachers}:
        event.lead_teacher_id = None  # se quitó al encargado de los profesores

    if "student_ids" in data_dict:
        event.students = await _load_students_for_organization(
            db, data.student_ids or [], current_teacher.organization_id
        )

    # Cambiar solo el título o las notas no revisa choques (puede haber eventos viejos superpuestos)
    if _event_slot(event) != before or event.lead_teacher_id != old_lead:
        await _ensure_no_event_clash(db, event, exclude_id=event.id)

    targets: list[int] = []
    now_ids = {t.id for t in event.teachers}
    # Sumar o quitar participantes no le cambia nada a los que ya estaban: no se les vuelve a avisar
    if _event_slot(event)[:4] != before[:4]:
        stayed = [t for t in now_ids if t in before[4]]
        # Un solo aviso por evento: si todavía no leyó que era nuevo, sigue siendo "Nuevo"
        unseen = await recovery.supersede_event_notices(db, stayed, old_title, recovery.when(before[0], before[1]))
        targets += recovery.add_notice(
            db, [t for t in stayed if t in unseen], current_teacher.id, f"Nuevo evento: {event.title}",
            f"{recovery.when(event.date, event.time_start)}.",
        )
        targets += recovery.add_notice(
            db, [t for t in stayed if t not in unseen], current_teacher.id, f"Cambió el evento: {event.title}",
            f"Ahora es el {recovery.when(event.date, event.time_start)}.",
        )
    targets += recovery.add_notice(
        db, now_ids - before[4], current_teacher.id, f"Nuevo evento: {event.title}",
        f"{recovery.when(event.date, event.time_start)}.",
    )
    targets += recovery.add_notice(
        db, before[4] - now_ids, current_teacher.id, f"Ya no participás: {event.title}",
        f"El evento del {recovery.when(before[0], before[1])}.",
    )

    await db.commit()
    await db.refresh(event)
    await recovery.push(targets, f"event-{event.id}")
    return build_event_response(event)


@router.delete(
    "/events/{event_id}",
    summary="Eliminar un evento",
)
async def delete_event(
    event_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.manage_events")),
):
    if not current_teacher.organization_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tu cuenta no está asociada a ninguna organización.",
        )

    result = await db.execute(
        select(Event).where(
            Event.id == event_id,
            Event.organization_id == current_teacher.organization_id,
        )
    )
    event = result.scalar_one_or_none()
    if not event:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Evento no encontrado en tu organización.",
        )

    targets = recovery.add_notice(
        db, [t.id for t in event.teachers], current_teacher.id, f"Evento cancelado: {event.title}",
        f"Era el {recovery.when(event.date, event.time_start)}.",
    )
    await db.delete(event)
    await db.commit()
    await recovery.push(targets, f"event-{event.id}")
    return {"deleted": True, "event_id": event_id}


@router.get(
    "/events/{event_id}/calendar-emails",
    summary="Obtener emails del evento para Google Calendar",
)
async def get_event_calendar_emails(
    event_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.manage_users")),
):
    if not current_teacher.organization_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tu cuenta no está asociada a ninguna organización.",
        )

    result = await db.execute(
        select(Event).where(
            Event.id == event_id,
            Event.organization_id == current_teacher.organization_id,
        )
    )
    event = result.scalar_one_or_none()
    if not event:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Evento no encontrado en tu organización.",
        )

    emails: list[str] = []
    for teacher in event.teachers or []:
        if teacher.email:
            emails.append(teacher.email)
    for student in event.students or []:
        if student.email:
            emails.append(student.email)
    if event.guest_email:
        emails.append(event.guest_email)

    unique_emails = sorted(set(emails))
    return {
        "event_id": event.id,
        "title": event.title,
        "emails": unique_emails,
        "total": len(unique_emails),
    }


# ────────────────────────────────────────────────────
# GESTIÓN ADMIN DE CLASES
# ────────────────────────────────────────────────────

class AdminClassResponse(BaseModel):
    id: int
    teacher_id: int
    room_id: int | None = None
    enrollment_id: int | None = None
    schedule_id: int | None = None
    date: datetime_date
    time: time_module
    duration: int
    status: str
    type: str
    format: str
    notes: str | None = None
    attendance_status: str | None = None
    attendance_notes: str | None = None
    warning: str | None = None

    model_config = ConfigDict(from_attributes=True)


def _class_student(class_obj: Class) -> str:
    enrollment = class_obj.enrollment
    return enrollment.student.name if enrollment and enrollment.student else "Clase"


class AdminClassUpdate(BaseModel):
    """
    Campos editables de una clase desde el panel admin.
    No permite cambiar el tipo de clase.
    """
    date: datetime_date | None = None
    time: time_module | None = None
    duration: int | None = Field(None, gt=0, le=240)
    notes: str | None = None
    status: ClassStatus | None = None
    room_id: int | None = None


class AdminAttendanceUpdate(BaseModel):
    """
    Body para crear o actualizar la asistencia de una clase desde admin.
    Maneja automáticamente la lógica de créditos por licencia.
    """
    status: AttendanceStatus
    notes: str | None = None


def _build_admin_class_response(class_obj: Class) -> dict:
    return {
        "id": class_obj.id,
        "teacher_id": class_obj.teacher_id,
        "room_id": class_obj.room_id,
        "enrollment_id": class_obj.enrollment_id,
        "schedule_id": class_obj.schedule_id,
        "date": class_obj.date,
        "time": class_obj.time,
        "duration": class_obj.duration,
        "status": class_obj.status,
        "type": class_obj.type,
        "format": class_obj.format,
        "notes": class_obj.notes,
        "attendance_status": class_obj.attendance.status if class_obj.attendance else None,
        "attendance_notes": class_obj.attendance.notes if class_obj.attendance else None,
    }


async def _get_class_for_org(db: AsyncSession, class_id: int, org_id: int) -> Class:
    """
    Obtiene una clase verificando que pertenezca a la organización.
    Lanza 404 si no existe o no corresponde a la org.
    """
    result = await db.execute(
        select(Class).join(Teacher, Teacher.id == Class.teacher_id).where(
            Class.id == class_id,
            Teacher.organization_id == org_id,
        )
    )
    class_obj = result.scalar_one_or_none()
    if not class_obj:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Clase no encontrada en tu organización.",
        )
    return class_obj


@router.delete(
    "/classes/{class_id}",
    summary="Eliminar una clase (admin)",
)
async def admin_delete_class(
    class_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("classes.delete")),
):
    """
    Elimina una clase del calendario.

    Lógica de créditos:
    - Si la clase es de tipo 'recovery', devuelve +1 crédito al enrollment,
      independientemente de si tiene asistencia marcada o no.
    - Si es 'regular' o 'extra', se elimina sin ajuste de créditos.
    """
    if not current_teacher.organization_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tu cuenta no está asociada a ninguna organización.",
        )

    class_obj = await _get_class_for_org(db, class_id, current_teacher.organization_id)

    # Bloquear eliminación si la clase tiene asistencia registrada
    if class_obj.attendance:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Esta clase tiene asistencia registrada. Eliminá primero la asistencia antes de borrar la clase.",
        )

    # Devolver crédito si es recuperación
    if class_obj.type == ClassType.RECOVERY and class_obj.enrollment_id:
        enrollment_result = await db.execute(
            select(Enrollment).where(Enrollment.id == class_obj.enrollment_id)
        )
        enrollment = enrollment_result.scalar_one_or_none()
        if enrollment:
            # Liberar el origen que usó esta recuperación (igual que al borrarla desde la app)
            consumed = (await db.execute(
                select(CreditTransaction).where(
                    CreditTransaction.enrollment_id == enrollment.id,
                    CreditTransaction.source_type == CreditTransactionSource.RECOVERY_CLASS,
                    CreditTransaction.reference_id == class_obj.id,
                )
            )).scalars().first()
            if consumed:
                consumed.consumed_credit_tx_id = None
            await credit_service.apply(
                db=db, enrollment=enrollment, amount=1,
                source_type=CreditTransactionSource.RECOVERY_CLASS_DELETED,
                reference_id=class_obj.id,
                reference_type=CreditTransactionReferenceType.CLASS,
            )
            await db.flush()

    teacher_id = class_obj.teacher_id
    targets = recovery.add_notice(
        db, [teacher_id], current_teacher.id, "Se quitó una clase de tu agenda",
        f"{_class_student(class_obj)}: {recovery.when(class_obj.date, class_obj.time)}.",
    )
    await db.delete(class_obj)
    await db.commit()
    await notify_data_change(teacher_id, "class", "delete", class_id)
    await recovery.push(targets)
    return {"deleted": True, "class_id": class_id}


@router.patch(
    "/classes/{class_id}",
    response_model=AdminClassResponse,
    summary="Editar datos de una clase (admin)",
)
async def admin_update_class(
    class_id: int,
    data: AdminClassUpdate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("students.edit_schedule")),
):
    """
    Edita los datos de una clase existente: fecha, hora, duración, notas y/o estado.
    No permite cambiar el tipo de clase.
    """
    if not current_teacher.organization_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tu cuenta no está asociada a ninguna organización.",
        )

    class_obj = await _get_class_for_org(db, class_id, current_teacher.organization_id)

    def placed() -> tuple:
        return (class_obj.date, class_obj.time, class_obj.duration, class_obj.room_id, class_obj.status)

    before = placed()
    for field, value in data.model_dump(exclude_unset=True).items():
        setattr(class_obj, field, value)
    if placed()[:3] != before[:3] and class_obj.status != ClassStatus.CANCELLED:
        try:
            await lead_guard.ensure_not_leading(
                db, class_obj.teacher_id, class_obj.date, class_obj.time, class_obj.duration
            )
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    if placed()[:4] != before[:4] and class_obj.room_id is not None and class_obj.status != ClassStatus.CANCELLED:
        await _ensure_room_free_for_class(db, class_obj, current_teacher.organization_id)
    targets = [] if placed() == before else recovery.add_notice(
        db, [class_obj.teacher_id], current_teacher.id, "Cambió una clase",
        f"{_class_student(class_obj)}: era el {recovery.when(before[0], before[1])}, "
        f"queda el {recovery.when(class_obj.date, class_obj.time)}"
        + (" en otra sala." if class_obj.room_id != before[3] else "."),
    )

    await db.commit()
    await db.refresh(class_obj)
    await notify_data_change(class_obj.teacher_id, "class", "update", class_obj.id)
    await recovery.push(targets)
    return _build_admin_class_response(class_obj)


@router.patch(
    "/classes/{class_id}/attendance",
    response_model=AdminClassResponse,
    summary="Crear o actualizar asistencia de una clase (admin)",
)
async def admin_update_class_attendance(
    class_id: int,
    data: AdminAttendanceUpdate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("classes.mark_attendance")),
):
    """
    Crea o actualiza el registro de asistencia de una clase desde el panel admin.

    Lógica de créditos:
    - Marcar como 'license' o 'excused' → +1 crédito al enrollment.
    - Cambiar de 'license'/'excused' a 'present'/'absent' → -1 crédito (se revoca).
    - Siempre marca la clase como 'completed' al registrar asistencia.
    """
    if not current_teacher.organization_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tu cuenta no está asociada a ninguna organización.",
        )

    class_obj = await _get_class_for_org(db, class_id, current_teacher.organization_id)
    await ensure_teacher_access(db, current_teacher, class_obj.teacher_id)

    _LICENSE = {AttendanceStatus.LICENSE}

    # Obtener enrollment para ajuste de créditos
    enrollment = None
    if class_obj.enrollment_id:
        enr_result = await db.execute(
            select(Enrollment).where(Enrollment.id == class_obj.enrollment_id)
        )
        enrollment = enr_result.scalar_one_or_none()

    already = class_obj.attendance is not None and class_obj.attendance.status in _LICENSE
    if enrollment and data.status in _LICENSE and not already:
        try:
            await license_service.ensure_license_allowed(db, enrollment)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))

    warning = None
    if already and data.status not in _LICENSE:
        try:
            warning = await license_guard.ensure_can_remove(db, class_obj.id)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))

    if class_obj.attendance:
        # Actualizar asistencia existente con ajuste de crédito delta
        prev_is_license = class_obj.attendance.status in _LICENSE
        new_is_license = data.status in _LICENSE

        if enrollment:
            if prev_is_license and not new_is_license:
                # Buscar la transacción LICENSE original para liberar el consumed_credit_tx_id
                from app.models.credit_transaction import CreditTransaction
                license_tx_result = await db.execute(
                    select(CreditTransaction).where(
                        CreditTransaction.enrollment_id == class_obj.enrollment_id,
                        CreditTransaction.source_type == CreditTransactionSource.LICENSE,
                        CreditTransaction.reference_id == class_obj.attendance.id
                    ).order_by(CreditTransaction.id.desc()).limit(1)
                )
                license_tx = license_tx_result.scalars().first()

                # Liberar el consumed_credit_tx_id si existe (algun RECOVERY_CLASS consumió esta licencia)
                if license_tx:
                    # Buscar RECOVERY_CLASS que consumió esta licencia y liberarla
                    recovery_tx_result = await db.execute(
                        select(CreditTransaction).where(
                            CreditTransaction.consumed_credit_tx_id == license_tx.id,
                            CreditTransaction.source_type == CreditTransactionSource.RECOVERY_CLASS
                        )
                    )
                    recovery_tx = recovery_tx_result.scalar_one_or_none()
                    if recovery_tx:
                        recovery_tx.consumed_credit_tx_id = None

                await license_service.revert_license_credit(db, class_obj.attendance.id, enrollment)
            elif not prev_is_license and new_is_license:
                await license_service.add_license_credit(db, class_obj.attendance.id, enrollment)

        class_obj.attendance.status = data.status
        class_obj.attendance.notes = data.notes
    else:
        # Crear registro de asistencia nuevo
        new_attendance = Attendance(
            class_id=class_obj.id,
            status=data.status,
            notes=data.notes,
        )
        db.add(new_attendance)
        await db.flush()

        if enrollment and data.status in _LICENSE:
            await license_service.add_license_credit(db, new_attendance.id, enrollment)

    class_obj.status = ClassStatus.COMPLETED

    await db.commit()
    await db.refresh(class_obj)

    if class_obj.attendance:
        await notify_data_change(class_obj.teacher_id, "attendance", "update", class_obj.attendance.id)

    response = _build_admin_class_response(class_obj)
    return {**response, "warning": warning} if warning else response


@router.delete(
    "/classes/{class_id}/attendance",
    summary="Eliminar asistencia de una clase (admin)",
)
async def admin_delete_class_attendance(
    class_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("classes.mark_attendance")),
):
    """
    Elimina el registro de asistencia de una clase y la regresa a estado 'scheduled'.

    Lógica de créditos:
    - Si la asistencia eliminada era 'license' o 'excused', se revoca el crédito
      otorgado originalmente (-1 al enrollment).
    - Para cualquier otro status no se ajustan créditos.
    """
    if not current_teacher.organization_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tu cuenta no está asociada a ninguna organización.",
        )

    class_obj = await _get_class_for_org(db, class_id, current_teacher.organization_id)
    await ensure_teacher_access(db, current_teacher, class_obj.teacher_id)

    if not class_obj.attendance:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Esta clase no tiene asistencia registrada.",
        )

    _LICENSE = {AttendanceStatus.LICENSE}

    warning = None
    if class_obj.attendance.status in _LICENSE:
        try:
            warning = await license_guard.ensure_can_remove(db, class_obj.id)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))

    # Revertir crédito si corresponde
    if class_obj.attendance.status in _LICENSE and class_obj.enrollment_id:
        enr_result = await db.execute(
            select(Enrollment).where(Enrollment.id == class_obj.enrollment_id)
        )
        enrollment = enr_result.scalar_one_or_none()
        if enrollment:
            # Buscar la transacción LICENSE original para liberar el consumed_credit_tx_id
            from app.models.credit_transaction import CreditTransaction
            license_tx_result = await db.execute(
                select(CreditTransaction).where(
                    CreditTransaction.enrollment_id == class_obj.enrollment_id,
                    CreditTransaction.source_type == CreditTransactionSource.LICENSE,
                    CreditTransaction.reference_id == class_obj.attendance.id
                ).order_by(CreditTransaction.id.desc()).limit(1)
            )
            license_tx = license_tx_result.scalars().first()

            # Liberar el consumed_credit_tx_id si existe (algun RECOVERY_CLASS consumió esta licencia)
            if license_tx:
                # Buscar RECOVERY_CLASS que consumió esta licencia y liberarla
                recovery_tx_result = await db.execute(
                    select(CreditTransaction).where(
                        CreditTransaction.consumed_credit_tx_id == license_tx.id,
                        CreditTransaction.source_type == CreditTransactionSource.RECOVERY_CLASS
                    )
                )
                recovery_tx = recovery_tx_result.scalar_one_or_none()
                if recovery_tx:
                    recovery_tx.consumed_credit_tx_id = None

            await license_service.revert_license_credit(db, class_obj.attendance.id, enrollment)

    teacher_id = class_obj.teacher_id
    attendance_id = class_obj.attendance.id

    # Eliminar asistencia y regresar clase a scheduled
    await db.delete(class_obj.attendance)
    class_obj.status = ClassStatus.SCHEDULED

    await db.commit()
    await notify_data_change(teacher_id, "attendance", "delete", attendance_id)
    return {"deleted": True, "class_id": class_id}


# ────────────────────────────────────────────────────
# DISPONIBILIDAD DE PROFESORES
# ────────────────────────────────────────────────────

class AvailabilityCreate(BaseModel):
    day: str = Field(..., pattern="^(monday|tuesday|wednesday|thursday|friday|saturday|sunday)$")
    time_start: time_module
    time_end: time_module
    branch_id: int | None = None

    @model_validator(mode='after')
    def validate_range(self):
        if self.time_start >= self.time_end:
            raise ValueError("time_start debe ser anterior a time_end")
        return self


class AvailabilityUpdate(BaseModel):
    day: str | None = Field(None, pattern="^(monday|tuesday|wednesday|thursday|friday|saturday|sunday)$")
    time_start: time_module | None = None
    time_end: time_module | None = None
    active: bool | None = None
    branch_id: int | None = None

    @model_validator(mode='after')
    def validate_range(self):
        if self.time_start and self.time_end:
            if self.time_start >= self.time_end:
                raise ValueError("time_start debe ser anterior a time_end")
        return self


class AvailabilityResponse(BaseModel):
    id: int
    teacher_id: int
    teacher_name: str = ""
    day: str
    time_start: time_module
    time_end: time_module
    active: bool
    branch_id: int | None = None
    created_at: datetime_type
    updated_at: datetime_type

    model_config = ConfigDict(from_attributes=True)


async def _ensure_own_branch(db: AsyncSession, branch_id: int | None, organization_id: int) -> None:
    if branch_id is None:
        return
    branch = await db.get(Branch, branch_id)
    if not branch or branch.organization_id != organization_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Sucursal no encontrada.")


# Función auxiliar para verificar que un teacher pertenece a la organización
async def _get_teacher_for_org(db: AsyncSession, teacher_id: int, org_id: int) -> Teacher:
    """Verifica que teacher_id pertenece a la organización org_id."""
    result = await db.execute(
        select(Teacher).where(
            Teacher.id == teacher_id,
            Teacher.organization_id == org_id,
            Teacher.is_instructor == True,
        )
    )
    teacher = result.scalar_one_or_none()
    if not teacher:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Profesor no encontrado en tu organización."
        )
    return teacher


async def _get_staff_for_org(db: AsyncSession, teacher_id: int, org_id: int) -> Teacher:
    """Verifica que teacher_id pertenece a la organización org_id (incluye no instructores e inactivos)."""
    result = await db.execute(
        select(Teacher).where(
            Teacher.id == teacher_id,
            Teacher.organization_id == org_id,
        )
    )
    staff = result.scalar_one_or_none()
    if not staff:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Miembro del personal no encontrado en tu organización.",
        )
    return staff


# ────────────────────────────────────────────────────
# GET /admin/teachers/{teacher_id}/availability
# ────────────────────────────────────────────────────
@router.get(
    "/teachers/{teacher_id}/availability",
    response_model=list[AvailabilityResponse],
    summary="Listar disponibilidad de un profesor",
)
async def list_teacher_availability(
    teacher_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.manage_users")),
):
    """
    Lista todos los bloques de disponibilidad de un profesor.
    Incluye bloques activos e inactivos, ordenados por día y hora.
    """
    if not current_teacher.organization_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tu cuenta no está asociada a ninguna organización.",
        )

    await _get_teacher_for_org(db, teacher_id, current_teacher.organization_id)

    result = await db.execute(
        select(TeacherAvailability)
        .where(TeacherAvailability.teacher_id == teacher_id)
        .order_by(
            # Ordenar por día de la semana (lunes→domingo)
            case(
                *( (TeacherAvailability.day == day, i) for i, day in enumerate(
                    ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday']
                ) ),
                else_=99
            ),
            TeacherAvailability.time_start
        )
    )
    return result.scalars().all()


# ────────────────────────────────────────────────────
# POST /admin/teachers/{teacher_id}/availability
# ────────────────────────────────────────────────────
@router.post(
    "/teachers/{teacher_id}/availability",
    response_model=AvailabilityResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Crear bloque de disponibilidad",
)
async def create_teacher_availability(
    teacher_id: int,
    data: AvailabilityCreate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.manage_availability")),
):
    """
    Crea un nuevo bloque de disponibilidad para un profesor.
    Verifica que no haya solapamiento con otros bloques activos del mismo día.
    """
    if not current_teacher.organization_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tu cuenta no está asociada a ninguna organización.",
        )

    await _get_teacher_for_org(db, teacher_id, current_teacher.organization_id)

    # Verificar solapamiento con disponibilidades activas del mismo día
    overlap_result = await db.execute(
        select(TeacherAvailability).where(
            TeacherAvailability.teacher_id == teacher_id,
            TeacherAvailability.day == data.day,
            TeacherAvailability.active == True,
            TeacherAvailability.time_start < data.time_end,
            TeacherAvailability.time_end > data.time_start
        )
    )
    if overlap_result.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Ya existe un bloque de disponibilidad en ese día que se solapa con el horario indicado."
        )

    await _ensure_own_branch(db, data.branch_id, current_teacher.organization_id)

    availability = TeacherAvailability(
        teacher_id=teacher_id,
        branch_id=data.branch_id,
        day=data.day,
        time_start=data.time_start,
        time_end=data.time_end,
        active=True
    )

    db.add(availability)
    await db.commit()
    await db.refresh(availability)

    return availability


# ────────────────────────────────────────────────────
# PATCH /admin/teachers/{teacher_id}/availability/{availability_id}
# ────────────────────────────────────────────────────
@router.patch(
    "/teachers/{teacher_id}/availability/{availability_id}",
    response_model=AvailabilityResponse,
    summary="Actualizar bloque de disponibilidad",
)
async def update_teacher_availability(
    teacher_id: int,
    availability_id: int,
    data: AvailabilityUpdate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.manage_availability")),
):
    """
    Actualiza un bloque de disponibilidad.
    Si se modifican day/time_start/time_end, verifica que no haya solapamiento.
    """
    if not current_teacher.organization_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tu cuenta no está asociada a ninguna organización.",
        )

    await _get_teacher_for_org(db, teacher_id, current_teacher.organization_id)

    result = await db.execute(
        select(TeacherAvailability).where(
            TeacherAvailability.id == availability_id,
            TeacherAvailability.teacher_id == teacher_id
        )
    )
    availability = result.scalar_one_or_none()
    if not availability:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Bloque de disponibilidad no encontrado."
        )

    # Si se modifican day/time_start/time_end, verificar solapamiento
    if data.day or data.time_start or data.time_end:
        new_day = data.day if data.day is not None else availability.day
        new_time_start = data.time_start if data.time_start is not None else availability.time_start
        new_time_end = data.time_end if data.time_end is not None else availability.time_end

        overlap_result = await db.execute(
            select(TeacherAvailability).where(
                TeacherAvailability.teacher_id == teacher_id,
                TeacherAvailability.day == new_day,
                TeacherAvailability.active == True,
                TeacherAvailability.time_start < new_time_end,
                TeacherAvailability.time_end > new_time_start,
                TeacherAvailability.id != availability_id  # Excluir el registro actual
            )
        )
        if overlap_result.scalar_one_or_none():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Ya existe un bloque de disponibilidad en ese día que se solapa con el horario indicado."
            )

    await _ensure_own_branch(db, data.branch_id, current_teacher.organization_id)

    # Aplicar cambios
    for field, value in data.model_dump(exclude_unset=True).items():
        setattr(availability, field, value)

    await db.commit()
    await db.refresh(availability)

    return availability


# ────────────────────────────────────────────────────
# DELETE /admin/teachers/{teacher_id}/availability/{availability_id}
# ────────────────────────────────────────────────────
@router.delete(
    "/teachers/{teacher_id}/availability/{availability_id}",
    summary="Eliminar bloque de disponibilidad",
)
async def delete_teacher_availability(
    teacher_id: int,
    availability_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.manage_availability")),
):
    """
    Elimina un bloque de disponibilidad.
    """
    if not current_teacher.organization_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tu cuenta no está asociada a ninguna organización.",
        )

    await _get_teacher_for_org(db, teacher_id, current_teacher.organization_id)

    result = await db.execute(
        select(TeacherAvailability).where(
            TeacherAvailability.id == availability_id,
            TeacherAvailability.teacher_id == teacher_id
        )
    )
    availability = result.scalar_one_or_none()
    if not availability:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Bloque de disponibilidad no encontrado."
        )

    await db.delete(availability)
    await db.commit()

    return {"deleted": True, "availability_id": availability_id}


# ────────────────────────────────────────────────────
# GET /admin/availability (endpoint de lectura para la Agenda)
# ────────────────────────────────────────────────────
@router.get(
    "/availability",
    response_model=list[AvailabilityResponse],
    summary="Listar disponibilidad de profesores (para Agenda)",
)
async def list_availability(
    teacher_id: int | None = Query(None, description="Filtrar por teacher_id"),
    instrument_id: int | None = Query(None, description="Filtrar por instrumento (cátedra)"),
    day: str | None = Query(None, description="Filtrar por día de la semana"),
    active_only: bool = Query(True, description="Solo bloques activos"),
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_panel_member),
):
    """
    Lista disponibilidad de profesores con filtros opcionales.
    Útil para la Agenda para mostrar disponibilidad de profesores.
    """
    if not current_teacher.organization_id:
        return []

    query = select(TeacherAvailability).options(
        selectinload(TeacherAvailability.teacher)
    ).join(Teacher).where(
        Teacher.organization_id == current_teacher.organization_id,
        Teacher.is_instructor == True,
    )

    if teacher_id is not None:
        query = query.where(TeacherAvailability.teacher_id == teacher_id)

    if instrument_id is not None:
        query = (
            query
            .join(
                Enrollment,
                (Enrollment.teacher_id == TeacherAvailability.teacher_id) &
                (Enrollment.instrument_id == instrument_id) &
                (Enrollment.status == EnrollmentStatus.ACTIVE)
            )
            .distinct()
        )

    if day is not None:
        query = query.where(TeacherAvailability.day == day)

    if active_only:
        query = query.where(TeacherAvailability.active == True)

    # Add CASE expression to SELECT for DISTINCT compatibility
    day_order_case = case(
        *( (TeacherAvailability.day == d, i) for i, d in enumerate(
            ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday']
        ) ),
        else_=99
    )
    query = query.add_columns(day_order_case.label('day_order'))

    query = query.order_by(
        TeacherAvailability.teacher_id,
        day_order_case,
        TeacherAvailability.time_start
    )

    result = await db.execute(query)
    return result.scalars().all()


@router.get("/teachers/{teacher_id}/week", summary="Semana de un profesor: disponibilidad y horas ocupadas")
async def teacher_week(
    teacher_id: int,
    branch_id: int | None = None,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_panel_member),
):
    teacher = await db.get(Teacher, teacher_id)
    if not teacher or teacher.organization_id != current_teacher.organization_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Profesor no encontrado.")
    await _ensure_own_branch(db, branch_id, current_teacher.organization_id)
    availability = (await db.execute(
        select(TeacherAvailability.day, TeacherAvailability.time_start, TeacherAvailability.time_end,
               TeacherAvailability.branch_id)
        .where(TeacherAvailability.teacher_id == teacher_id, TeacherAvailability.active == True)
    )).all()
    busy = (await db.execute(
        select(Schedule.day, Schedule.time, Schedule.duration, Enrollment.format)
        .join(Enrollment, Enrollment.id == Schedule.enrollment_id)
        .where(
            Schedule.teacher_id == teacher_id,
            Schedule.active == True,
            or_(Schedule.valid_until.is_(None), Schedule.valid_until >= date.today()),
            Enrollment.status == EnrollmentStatus.ACTIVE,
        )
    )).all()
    value = lambda item: getattr(item, "value", item)
    blocks = [(value(day), f"{start:%H:%M}", f"{end:%H:%M}") for day, start, end, branch in availability
              if branch_id is None or branch in (None, branch_id)]
    from_institution = not availability  # sin disponibilidad propia: vale el horario de atención
    if branch_id is not None:
        hours = (await db.execute(select(BranchHours).where(BranchHours.branch_id == branch_id))).scalars().all()
        opening = (institution.branch_blocks(hours) if hours else institution.opening_blocks(
            await institution.get_profile(db, current_teacher.organization_id)))
        blocks = opening if from_institution else institution.intersect_blocks(blocks, opening)
    elif from_institution:
        blocks = institution.opening_blocks(await institution.get_profile(db, current_teacher.organization_id))
    return {
        "from_institution": from_institution,
        "availability": [{"day": day, "time_start": start, "time_end": end} for day, start, end in blocks],
        # Los alumnos de un grupo comparten la misma hora: se muestra una sola vez
        "busy": [
            {"day": day, "time": at, "duration": minutes, "format": kind}
            for day, at, minutes, kind in sorted({
                (value(day), f"{at:%H:%M}", minutes, value(kind)) for day, at, minutes, kind in busy
            })
        ],
    }


# ════════════════════════════════════════════════════════════
# PERSONNEL PAYMENTS
# ════════════════════════════════════════════════════════════

async def _find_overlapping_personnel_payments(
    db: AsyncSession,
    teacher_id: int,
    period_from: date,
    period_to: date,
    exclude_payment_id: int | None = None,
) -> list[PersonnelPayment]:
    """
    Liquidaciones del mismo profesor cuyo período se superpone con [period_from, period_to].

    Superposición: `existing.period_from <= period_to AND existing.period_to >= period_from`
    (extremos inclusivos: 01–15 y 16–31 son contiguos y NO se superponen; 01–15 y 15–31 sí).
    Cuenta liquidaciones en cualquier estado (pending y paid). `exclude_payment_id` deja fuera
    el propio registro al editar.
    """
    conditions = [
        PersonnelPayment.teacher_id == teacher_id,
        PersonnelPayment.period_from <= period_to,
        PersonnelPayment.period_to >= period_from,
    ]
    if exclude_payment_id is not None:
        conditions.append(PersonnelPayment.id != exclude_payment_id)

    result = await db.execute(
        select(PersonnelPayment).where(*conditions).order_by(PersonnelPayment.period_from)
    )
    return list(result.scalars().all())


def _format_overlap_message(
    period_from: date,
    period_to: date,
    overlaps: list[PersonnelPayment],
) -> str:
    """Mensaje en español que nombra las fechas ya liquidadas (dd/mm/aaaa)."""
    fmt = lambda d: d.strftime("%d/%m/%Y")  # noqa: E731
    status_labels = {"pending": "pendiente", "paid": "pagada"}
    parts = []
    for p in overlaps:
        raw_status = getattr(p.status, "value", p.status)
        label = status_labels.get(str(raw_status), str(raw_status))
        parts.append(f"{fmt(p.period_from)} al {fmt(p.period_to)} ({label})")
    return (
        f"El período {fmt(period_from)} al {fmt(period_to)} se superpone con fechas ya "
        f"liquidadas de este profesor: {'; '.join(parts)}."
    )


# ────────────────────────────────────────────────────
# POST /admin/personnel-payments/preview
# ────────────────────────────────────────────────────
@router.post(
    "/personnel-payments/preview",
    response_model=PersonnelPaymentPreviewResponse,
    summary="Calcular pago de personal sin guardar",
)
async def preview_personnel_payment(
    body: PersonnelPaymentPreviewRequest,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.manage_payroll")),
):
    """
    Calcula clases cobrables y monto para un teacher en el período indicado.
    No escribe nada en la base de datos. Usar antes de crear el pago.
    """
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    teacher = await _get_staff_for_org(db, body.teacher_id, current_teacher.organization_id)

    if body.period_from > body.period_to:
        raise HTTPException(status_code=400, detail="period_from debe ser anterior o igual a period_to.")

    calc = await calculate_teacher_payment(db, teacher, body.period_from, body.period_to)

    # Aviso de superposición con liquidaciones existentes (el panel impide confirmar si viene)
    overlaps = await _find_overlapping_personnel_payments(
        db, teacher.id, body.period_from, body.period_to
    )
    overlap_warning = (
        _format_overlap_message(body.period_from, body.period_to, overlaps) if overlaps else None
    )

    return PersonnelPaymentPreviewResponse(
        teacher_id=teacher.id,
        teacher_name=teacher.name,
        overlap_warning=overlap_warning,
        **calc,
    )


# ────────────────────────────────────────────────────
# POST /admin/personnel-payments
# ────────────────────────────────────────────────────
@router.post(
    "/personnel-payments",
    response_model=PersonnelPaymentResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Crear liquidación de pago de personal",
)
async def create_personnel_payment(
    body: PersonnelPaymentCreate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.manage_payroll")),
):
    """
    Crea un PersonnelPayment con status=pending.
    El monto se calcula automáticamente en base al período y las clases marcadas.
    El campo adjustment permite agregar bono (+) o descuento (-) manual.
    """
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    teacher = await _get_staff_for_org(db, body.teacher_id, current_teacher.organization_id)

    if body.period_from > body.period_to:
        raise HTTPException(status_code=400, detail="period_from debe ser anterior o igual a period_to.")

    # Bloquear períodos superpuestos (incluye el período exacto duplicado)
    overlaps = await _find_overlapping_personnel_payments(
        db, teacher.id, body.period_from, body.period_to
    )
    if overlaps:
        raise HTTPException(
            status_code=409,
            detail=_format_overlap_message(body.period_from, body.period_to, overlaps),
        )

    calc = await calculate_teacher_payment(db, teacher, body.period_from, body.period_to)

    total = calc["amount_calculated"] + body.adjustment

    initial_status = PersonnelPaymentStatus.PAID if body.mark_as_paid else PersonnelPaymentStatus.PENDING
    invoice_num = body.invoice_number.strip() if (body.mark_as_paid and body.invoice_number) else None
    invoice_dt  = body.invoice_date if body.mark_as_paid else None
    invoice_nts = body.invoice_notes if body.mark_as_paid else None

    cash_account = None
    account_id = None
    if body.mark_as_paid:
        acc_result = await db.execute(
            select(CashAccount).where(
                CashAccount.id == body.account_id,
                CashAccount.organization_id == current_teacher.organization_id,
            )
        )
        cash_account = acc_result.scalar_one_or_none()
        if not cash_account:
            raise HTTPException(status_code=404, detail="Cuenta no encontrada en tu organización")
        account_id = body.account_id

    payment = PersonnelPayment(
        teacher_id=teacher.id,
        period_from=body.period_from,
        period_to=body.period_to,
        adjustment=body.adjustment,
        notes=body.notes,
        total_amount=total,
        status=initial_status,
        account_id=account_id,
        invoice_number=invoice_num,
        invoice_date=invoice_dt,
        invoice_notes=invoice_nts,
        **calc,
    )
    if cash_account:
        payment.account = cash_account
    db.add(payment)

    if body.mark_as_paid:
        await db.flush()
        audit = PersonnelPaymentAudit(
            payment_id=payment.id,
            action="paid",
            performed_by_teacher_id=current_teacher.id,
            invoice_number=payment.invoice_number,
            invoice_date=payment.invoice_date,
            invoice_notes=payment.invoice_notes,
            account_id=account_id,
        )
        db.add(audit)

    await db.commit()
    await db.refresh(payment)
    if cash_account:
        payment.account = cash_account
    return payment


# ────────────────────────────────────────────────────
# GET /admin/personnel-payments
# ────────────────────────────────────────────────────
@router.get(
    "/personnel-payments",
    response_model=list[PersonnelPaymentResponse],
    summary="Listar liquidaciones de personal",
)
async def list_personnel_payments(
    teacher_id: int | None = Query(None),
    status_filter: str | None = Query(None, alias="status"),
    from_date: date | None = Query(None, description="Filtrar period_from >= from_date"),
    to_date: date | None = Query(None, description="Filtrar period_to <= to_date"),
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.manage_payroll")),
):
    if not current_teacher.organization_id:
        return []

    query = (
        select(PersonnelPayment)
        .join(Teacher, Teacher.id == PersonnelPayment.teacher_id)
        .where(Teacher.organization_id == current_teacher.organization_id)
        .order_by(PersonnelPayment.period_from.desc(), Teacher.name)
    )

    if teacher_id is not None:
        query = query.where(PersonnelPayment.teacher_id == teacher_id)
    if status_filter is not None:
        query = query.where(PersonnelPayment.status == status_filter)
    if from_date is not None:
        query = query.where(PersonnelPayment.period_from >= from_date)
    if to_date is not None:
        query = query.where(PersonnelPayment.period_to <= to_date)

    result = await db.execute(query)
    return result.scalars().all()


# ────────────────────────────────────────────────────
# PATCH /admin/personnel-payments/{payment_id}
# ────────────────────────────────────────────────────
@router.patch(
    "/personnel-payments/{payment_id}",
    response_model=PersonnelPaymentResponse,
    summary="Editar liquidación pendiente (y opcionalmente recalcular)",
)
async def update_personnel_payment(
    payment_id: int,
    body: PersonnelPaymentUpdate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.manage_payroll")),
):
    """
    Edita adjustment y/o notes de un pago en status=pending.
    Si se envía period_from o period_to, recalcula las clases y amount_calculated.
    Solo funciona mientras el pago esté en status=pending.
    """
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    result = await db.execute(
        select(PersonnelPayment)
        .join(Teacher, Teacher.id == PersonnelPayment.teacher_id)
        .where(
            PersonnelPayment.id == payment_id,
            Teacher.organization_id == current_teacher.organization_id,
        )
    )
    payment = result.scalar_one_or_none()
    if not payment:
        raise HTTPException(status_code=404, detail="Liquidación no encontrada.")
    if payment.status != PersonnelPaymentStatus.PENDING:
        raise HTTPException(status_code=409, detail="Solo se pueden editar liquidaciones en estado pending.")

    # Si cambia el período, recalcular
    recalculate = body.period_from is not None or body.period_to is not None
    new_period_from = body.period_from or payment.period_from
    new_period_to   = body.period_to   or payment.period_to

    if new_period_from > new_period_to:
        raise HTTPException(status_code=400, detail="period_from debe ser anterior o igual a period_to.")

    # Solo si el período realmente cambia: editar notas/ajuste (o reenviar el mismo período) no
    # debe bloquearse por superposiciones históricas ya existentes.
    period_changed = (
        new_period_from != payment.period_from or new_period_to != payment.period_to
    )
    if period_changed:
        overlaps = await _find_overlapping_personnel_payments(
            db,
            payment.teacher_id,
            new_period_from,
            new_period_to,
            exclude_payment_id=payment.id,
        )
        if overlaps:
            raise HTTPException(
                status_code=409,
                detail=_format_overlap_message(new_period_from, new_period_to, overlaps),
            )

    if recalculate:
        teacher = await _get_staff_for_org(db, payment.teacher_id, current_teacher.organization_id)
        calc = await calculate_teacher_payment(db, teacher, new_period_from, new_period_to)
        for field, value in calc.items():
            setattr(payment, field, value)
        payment.period_from = new_period_from
        payment.period_to   = new_period_to

    if body.adjustment is not None:
        payment.adjustment = body.adjustment
    if body.notes is not None:
        payment.notes = body.notes

    payment.total_amount = payment.amount_calculated + payment.adjustment

    try:
        await db.commit()
    except IntegrityError:
        # UniqueConstraint(teacher_id, period_from, period_to): carrera con otra edición/creación
        await db.rollback()
        raise HTTPException(
            status_code=409,
            detail="Ya existe una liquidación de este profesor para ese período.",
        )
    await db.refresh(payment)
    return payment


# ────────────────────────────────────────────────────
# POST /admin/personnel-payments/{payment_id}/pay
# ────────────────────────────────────────────────────
@router.post(
    "/personnel-payments/{payment_id}/pay",
    response_model=PersonnelPaymentResponse,
    summary="Marcar liquidación como pagada",
)
async def pay_personnel_payment(
    payment_id: int,
    body: PersonnelPaymentPayRequest,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.manage_payroll")),
):
    """
    Marca un pago pending como paid y registra los datos de la factura emitida
    por el profesor: número, fecha y notas opcionales.
    """
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    result = await db.execute(
        select(PersonnelPayment)
        .join(Teacher, Teacher.id == PersonnelPayment.teacher_id)
        .where(
            PersonnelPayment.id == payment_id,
            Teacher.organization_id == current_teacher.organization_id,
        )
    )
    payment = result.scalar_one_or_none()
    if not payment:
        raise HTTPException(status_code=404, detail="Liquidación no encontrada.")
    if payment.status != PersonnelPaymentStatus.PENDING:
        raise HTTPException(status_code=409, detail="La liquidación ya fue pagada.")

    acc_result = await db.execute(
        select(CashAccount).where(
            CashAccount.id == body.account_id,
            CashAccount.organization_id == current_teacher.organization_id,
        )
    )
    cash_account = acc_result.scalar_one_or_none()
    if not cash_account:
        raise HTTPException(status_code=404, detail="Cuenta no encontrada en tu organización")

    payment.status         = PersonnelPaymentStatus.PAID
    payment.account_id     = body.account_id
    payment.account        = cash_account
    payment.invoice_number = body.invoice_number
    payment.invoice_date   = body.invoice_date
    payment.invoice_notes  = body.invoice_notes

    audit = PersonnelPaymentAudit(
        payment_id=payment.id,
        action="paid",
        performed_by_teacher_id=current_teacher.id,
        invoice_number=payment.invoice_number,
        invoice_date=payment.invoice_date,
        invoice_notes=payment.invoice_notes,
        account_id=body.account_id,
    )
    db.add(audit)

    await db.commit()
    await db.refresh(payment)
    payment.account = cash_account
    return payment


# ────────────────────────────────────────────────────
# DELETE /admin/personnel-payments/{payment_id}
# ────────────────────────────────────────────────────
@router.delete(
    "/personnel-payments/{payment_id}",
    summary="Eliminar liquidación pendiente",
)
async def delete_personnel_payment(
    payment_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.manage_payroll")),
):
    """
    Elimina una liquidación SOLO si está en status=pending.
    Usar para corregir errores antes de confirmar el pago.
    """
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    result = await db.execute(
        select(PersonnelPayment)
        .join(Teacher, Teacher.id == PersonnelPayment.teacher_id)
        .where(
            PersonnelPayment.id == payment_id,
            Teacher.organization_id == current_teacher.organization_id,
        )
    )
    payment = result.scalar_one_or_none()
    if not payment:
        raise HTTPException(status_code=404, detail="Liquidación no encontrada.")
    if payment.status != PersonnelPaymentStatus.PENDING:
        raise HTTPException(status_code=409, detail="Solo se pueden eliminar liquidaciones en estado pending.")

    await db.delete(payment)
    await db.commit()
    return {"deleted": True, "payment_id": payment_id}


# ────────────────────────────────────────────────────
# GET /admin/personnel-payments/{payment_id}/audit
# ────────────────────────────────────────────────────
@router.get(
    "/personnel-payments/{payment_id}/audit",
    response_model=list[PersonnelPaymentAuditResponse],
    summary="Historial de auditoría de una liquidación",
)
async def get_personnel_payment_audit(
    payment_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.manage_payroll")),
):
    """
    Devuelve el historial de auditoría de una liquidación (pagos y reversiones),
    ordenado cronológicamente por created_at ascendente.
    Requiere permiso finances.manage_payroll.
    """
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    result = await db.execute(
        select(PersonnelPayment)
        .join(Teacher, Teacher.id == PersonnelPayment.teacher_id)
        .where(
            PersonnelPayment.id == payment_id,
            Teacher.organization_id == current_teacher.organization_id,
        )
    )
    payment = result.scalar_one_or_none()
    if not payment:
        raise HTTPException(status_code=404, detail="Liquidación no encontrada.")

    audit_result = await db.execute(
        select(PersonnelPaymentAudit)
        .options(
            selectinload(PersonnelPaymentAudit.performed_by),
            selectinload(PersonnelPaymentAudit.account),
        )
        .where(PersonnelPaymentAudit.payment_id == payment_id)
        .order_by(PersonnelPaymentAudit.created_at.asc())
    )
    audit_entries = audit_result.scalars().all()

    return [
        PersonnelPaymentAuditResponse(
            id=entry.id,
            action=entry.action,
            performed_by_teacher_id=entry.performed_by_teacher_id,
            performed_by_teacher_name=entry.performed_by.name if entry.performed_by else "",
            invoice_number=entry.invoice_number,
            invoice_date=entry.invoice_date,
            invoice_notes=entry.invoice_notes,
            reason=entry.reason,
            account_id=entry.account_id,
            account_name=entry.account_name,
            created_at=entry.created_at,
        )
        for entry in audit_entries
    ]


# ────────────────────────────────────────────────────
# GET /admin/personnel-payments/pending-alert
# ────────────────────────────────────────────────────
@router.get(
    "/personnel-payments/pending-alert",
    response_model=list[PendingAlertTeacher],
    summary="Teachers activos con meses pendientes de liquidación",
)
async def personnel_payments_pending_alert(
    months_back: int = Query(3, description="Meses hacia atrás a revisar: 3, 6 o 12"),
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.manage_payroll")),
):
    """
    Devuelve los teachers activos que tienen meses sin PersonnelPayment en la ventana
    de months_back meses anteriores al mes actual.
    Diferencia el motivo según payment_mode:
    - monthly_fixed: 'unpaid'
    - per_class / mixed: 'no_classes' si tuvo 0 clases cobrables, 'unpaid' si tuvo >0 clases cobrables.
    """
    if not current_teacher.organization_id:
        return []

    if months_back not in (3, 6, 12):
        raise HTTPException(status_code=400, detail="months_back debe ser 3, 6 o 12")

    today = date.today()
    cur_year = today.year
    cur_month = today.month

    # Ventana de meses: desde months_back meses atrás hasta el mes anterior al actual
    months_to_check: list[tuple[int, int]] = []
    for i in range(months_back, 0, -1):
        month_idx = (cur_year * 12 + cur_month - 1) - i
        y = month_idx // 12
        m = (month_idx % 12) + 1
        months_to_check.append((y, m))

    if not months_to_check:
        return []

    first_y, first_m = months_to_check[0]
    last_y, last_m = months_to_check[-1]
    window_start = date(first_y, first_m, 1)
    if last_m == 12:
        window_end = date(last_y + 1, 1, 1) - timedelta(days=1)
    else:
        window_end = date(last_y, last_m + 1, 1) - timedelta(days=1)

    # Teachers activos de la organización
    teachers_result = await db.execute(
        select(Teacher).where(
            Teacher.organization_id == current_teacher.organization_id,
            Teacher.active == True,
        )
    )
    all_teachers = teachers_result.scalars().all()
    if not all_teachers:
        return []

    teacher_ids = [t.id for t in all_teachers]

    # Pagos existentes en el rango de fechas
    paid_result = await db.execute(
        select(PersonnelPayment.teacher_id, PersonnelPayment.period_from).where(
            PersonnelPayment.teacher_id.in_(teacher_ids),
            PersonnelPayment.period_from >= window_start,
            PersonnelPayment.period_from <= window_end,
        )
    )
    existing_payments = {
        (row.teacher_id, row.period_from.year, row.period_from.month)
        for row in paid_result.all()
    }

    results: list[PendingAlertTeacher] = []
    for t in all_teachers:
        pending_months: list[PendingMonth] = []
        for y, m in months_to_check:
            if (t.id, y, m) in existing_payments:
                continue

            month_start = date(y, m, 1)
            if m == 12:
                month_end = date(y + 1, 1, 1) - timedelta(days=1)
            else:
                month_end = date(y, m + 1, 1) - timedelta(days=1)

            if t.payment_mode == "monthly_fixed":
                reason = "unpaid"
            else:
                # per_class o mixed: verificar si tuvo clases cobrables con calculate_teacher_payment
                calc = await calculate_teacher_payment(db, t, month_start, month_end)
                classes_ind = calc.get("classes_individual_count") or 0
                classes_grp = calc.get("classes_group_count") or 0
                total_classes = classes_ind + classes_grp
                reason = "no_classes" if total_classes == 0 else "unpaid"

            pending_months.append(PendingMonth(year=y, month=m, reason=reason))

        if pending_months:
            results.append(
                PendingAlertTeacher(
                    id=t.id,
                    name=t.name,
                    payment_mode=t.payment_mode,
                    pending_months=pending_months,
                )
            )

    return results


# ────────────────────────────────────────────────────
# FEE DISCOUNTS (Descuentos de cuota por enrollment)
# ────────────────────────────────────────────────────

class FeeDiscountCreate(BaseModel):
    discount_type: str = Field(..., pattern="^(percentage|fixed)$")
    discount_value: Decimal = Field(..., gt=0)
    valid_from_year: int
    valid_from_month: int = Field(..., ge=1, le=12)
    valid_until_year: int | None = None
    valid_until_month: int | None = Field(None, ge=1, le=12)
    reason: str | None = Field(None, max_length=255)
    active: bool = True


class FeeDiscountUpdate(BaseModel):
    discount_type: str | None = Field(None, pattern="^(percentage|fixed)$")
    discount_value: Decimal | None = Field(None, gt=0)
    valid_from_year: int | None = None
    valid_from_month: int | None = Field(None, ge=1, le=12)
    valid_until_year: int | None = None
    valid_until_month: int | None = Field(None, ge=1, le=12)
    reason: str | None = None
    active: bool | None = None


class FeeDiscountResponse(BaseModel):
    id: int
    enrollment_id: int
    discount_type: str
    discount_value: Decimal
    valid_from_year: int
    valid_from_month: int
    valid_until_year: int | None
    valid_until_month: int | None
    reason: str | None
    active: bool
    created_at: datetime_type
    updated_at: datetime_type
    model_config = ConfigDict(from_attributes=True)


@router.post(
    "/enrollments/{enrollment_id}/discounts",
    response_model=FeeDiscountResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Crear descuento de cuota para un enrollment",
)
async def create_fee_discount(
    enrollment_id: int,
    data: FeeDiscountCreate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.manage_discounts")),
):
    """Crea un descuento de cuota (porcentaje o fijo) para un enrollment específico."""
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    result = await db.execute(
        select(Enrollment)
        .join(Teacher, Teacher.id == Enrollment.teacher_id)
        .where(
            Enrollment.id == enrollment_id,
            Teacher.organization_id == current_teacher.organization_id,
        )
    )
    enrollment = result.scalar_one_or_none()
    if not enrollment:
        raise HTTPException(status_code=404, detail="Enrollment no encontrado en tu organización.")

    discount = FeeDiscount(
        enrollment_id=enrollment_id,
        discount_type=DiscountType(data.discount_type),
        discount_value=data.discount_value,
        valid_from_year=data.valid_from_year,
        valid_from_month=data.valid_from_month,
        valid_until_year=data.valid_until_year,
        valid_until_month=data.valid_until_month,
        reason=data.reason,
        active=data.active,
    )
    db.add(discount)
    await db.commit()
    await db.refresh(discount)
    return discount


@router.get(
    "/enrollments/{enrollment_id}/discounts",
    response_model=list[FeeDiscountResponse],
    summary="Listar descuentos de un enrollment",
)
async def list_fee_discounts(
    enrollment_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.view_all")),
):
    """Lista todos los descuentos de cuota de un enrollment, ordenados por fecha de vigencia."""
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    result = await db.execute(
        select(Enrollment)
        .join(Teacher, Teacher.id == Enrollment.teacher_id)
        .where(
            Enrollment.id == enrollment_id,
            Teacher.organization_id == current_teacher.organization_id,
        )
    )
    enrollment = result.scalar_one_or_none()
    if not enrollment:
        raise HTTPException(status_code=404, detail="Enrollment no encontrado en tu organización.")

    discounts_result = await db.execute(
        select(FeeDiscount)
        .where(FeeDiscount.enrollment_id == enrollment_id)
        .order_by(FeeDiscount.valid_from_year.desc(), FeeDiscount.valid_from_month.desc())
    )
    discounts = discounts_result.scalars().all()
    return discounts


@router.patch(
    "/fee-discounts/{discount_id}",
    response_model=FeeDiscountResponse,
    summary="Actualizar un descuento de cuota",
)
async def update_fee_discount(
    discount_id: int,
    data: FeeDiscountUpdate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.manage_discounts")),
):
    """Actualiza campos de un descuento de cuota existente."""
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    result = await db.execute(
        select(FeeDiscount)
        .join(Enrollment, Enrollment.id == FeeDiscount.enrollment_id)
        .join(Teacher, Teacher.id == Enrollment.teacher_id)
        .where(
            FeeDiscount.id == discount_id,
            Teacher.organization_id == current_teacher.organization_id,
        )
    )
    discount = result.scalar_one_or_none()
    if not discount:
        raise HTTPException(status_code=404, detail="Descuento no encontrado en tu organización.")

    update_data = data.model_dump(exclude_unset=True)
    for field, value in update_data.items():
        if field == "discount_type" and value is not None:
            discount.discount_type = DiscountType(value)
        else:
            setattr(discount, field, value)

    await db.commit()
    await db.refresh(discount)
    return discount


@router.delete(
    "/fee-discounts/{discount_id}",
    summary="Eliminar un descuento de cuota",
)
async def delete_fee_discount(
    discount_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.manage_discounts")),
):
    """Elimina un descuento de cuota."""
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    result = await db.execute(
        select(FeeDiscount)
        .join(Enrollment, Enrollment.id == FeeDiscount.enrollment_id)
        .join(Teacher, Teacher.id == Enrollment.teacher_id)
        .where(
            FeeDiscount.id == discount_id,
            Teacher.organization_id == current_teacher.organization_id,
        )
    )
    discount = result.scalar_one_or_none()
    if not discount:
        raise HTTPException(status_code=404, detail="Descuento no encontrado en tu organización.")

    await db.delete(discount)
    await db.commit()
    return {"deleted": True, "discount_id": discount_id}


# ────────────────────────────────────────────────────
# EXPENSES (Gastos operativos)
# ────────────────────────────────────────────────────

class ExpenseCreate(BaseModel):
    amount: Decimal = Field(..., gt=0)
    category: str = Field(..., pattern="^(alquiler|servicios|materiales|marketing|mantenimiento|otro)$")
    description: str = Field(..., min_length=1, max_length=500)
    expense_date: datetime_date
    mark_as_paid: bool = False
    account_id: int | None = None
    paid_date: datetime_date | None = None
    receipt_note: str | None = Field(None, max_length=255)

    @model_validator(mode="after")
    def validate_mark_as_paid(self) -> "ExpenseCreate":
        if self.mark_as_paid:
            if not self.account_id:
                raise ValueError("account_id es requerido cuando mark_as_paid=True")
            if not self.paid_date:
                raise ValueError("paid_date es requerido cuando mark_as_paid=True")
        return self


class ExpenseUpdate(BaseModel):
    amount: Decimal | None = Field(None, gt=0)
    category: str | None = Field(None, pattern="^(alquiler|servicios|materiales|marketing|mantenimiento|otro)$")
    description: str | None = Field(None, min_length=1, max_length=500)
    expense_date: datetime_date | None = None
    receipt_note: str | None = None


class ExpenseResponse(BaseModel):
    id: int
    organization_id: int
    amount: Decimal
    category: str
    description: str
    expense_date: datetime_date
    status: str
    account_id: int | None = None
    paid_date: datetime_date | None = None
    recurring_template_id: int | None = None
    receipt_note: str | None = None
    revision_count: int = 0
    created_at: datetime_type
    updated_at: datetime_type
    model_config = ConfigDict(from_attributes=True)


class ExpensePayRequest(BaseModel):
    account_id: int
    paid_date: datetime_date


class ExpenseRevertRequest(BaseModel):
    reason: str = Field(..., min_length=1, max_length=500)


class ExpenseAuditResponse(BaseModel):
    id: int
    action: Literal["paid", "reverted"]
    performed_by_teacher_name: str
    reason: str | None = None
    account_name: str | None = None
    paid_date: datetime_date | None = None
    created_at: datetime_type
    model_config = ConfigDict(from_attributes=True)


class ExpenseGenerateRecurringRequest(BaseModel):
    year: int = Field(..., ge=2000, le=2100)
    month: int = Field(..., ge=1, le=12)


@router.post(
    "/expenses",
    response_model=ExpenseResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Crear un gasto operativo",
)
async def create_expense(
    data: ExpenseCreate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.manage_expenses")),
):
    """Registra un gasto operativo de la organización."""
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    if data.mark_as_paid:
        acc_result = await db.execute(
            select(CashAccount).where(
                CashAccount.id == data.account_id,
                CashAccount.organization_id == current_teacher.organization_id,
            )
        )
        if not acc_result.scalar_one_or_none():
            raise HTTPException(status_code=400, detail="Cuenta no encontrada en tu organización.")
        initial_status = ExpenseStatus.PAID
        acc_id = data.account_id
        p_date = data.paid_date
    else:
        initial_status = ExpenseStatus.PENDING
        acc_id = None
        p_date = None

    expense = Expense(
        organization_id=current_teacher.organization_id,
        amount=data.amount,
        category=ExpenseCategory(data.category),
        description=data.description,
        expense_date=data.expense_date,
        status=initial_status,
        account_id=acc_id,
        paid_date=p_date,
        receipt_note=data.receipt_note,
    )
    db.add(expense)

    if data.mark_as_paid:
        await db.flush()
        audit = ExpenseAudit(
            expense_id=expense.id,
            action="paid",
            performed_by_teacher_id=current_teacher.id,
            account_id=acc_id,
            paid_date=p_date,
            reason=None,
        )
        db.add(audit)

    await db.commit()
    await db.refresh(expense)
    return expense


@router.post(
    "/expenses/{expense_id}/pay",
    response_model=ExpenseResponse,
    summary="Marcar gasto operativo como pagado",
)
async def pay_expense(
    expense_id: int,
    body: ExpensePayRequest,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.manage_expenses")),
):
    """Marca un gasto operativo pendiente como pagado, asociándolo a una cuenta y fecha de pago."""
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    result = await db.execute(
        select(Expense).where(
            Expense.id == expense_id,
            Expense.organization_id == current_teacher.organization_id,
        )
    )
    expense = result.scalar_one_or_none()
    if not expense:
        raise HTTPException(status_code=404, detail="Gasto no encontrado en tu organización.")
    if expense.status == ExpenseStatus.PAID:
        raise HTTPException(status_code=409, detail="El gasto ya fue pagado.")

    acc_result = await db.execute(
        select(CashAccount).where(
            CashAccount.id == body.account_id,
            CashAccount.organization_id == current_teacher.organization_id,
        )
    )
    if not acc_result.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="Cuenta no encontrada en tu organización.")

    expense.status = ExpenseStatus.PAID
    expense.account_id = body.account_id
    expense.paid_date = body.paid_date

    audit = ExpenseAudit(
        expense_id=expense.id,
        action="paid",
        performed_by_teacher_id=current_teacher.id,
        account_id=body.account_id,
        paid_date=body.paid_date,
        reason=None,
    )
    db.add(audit)

    await db.commit()
    await db.refresh(expense)
    return expense


# ────────────────────────────────────────────────────
# POST /admin/expenses/{expense_id}/revert
# ────────────────────────────────────────────────────
@router.post(
    "/expenses/{expense_id}/revert",
    response_model=ExpenseResponse,
    summary="Revertir un gasto pagado a pendiente",
)
async def revert_expense(
    expense_id: int,
    body: ExpenseRevertRequest,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.manage_expenses")),
):
    """
    Revierte un Expense de status=paid a status=pending.
    Limpia los datos de cuenta y fecha de pago.
    Crea registro de auditoría con motivo obligatorio y snapshot previo.
    """
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    result = await db.execute(
        select(Expense).where(
            Expense.id == expense_id,
            Expense.organization_id == current_teacher.organization_id,
        )
    )
    expense = result.scalar_one_or_none()
    if not expense:
        raise HTTPException(status_code=404, detail="Gasto no encontrado en tu organización.")
    if expense.status != ExpenseStatus.PAID:
        raise HTTPException(status_code=409, detail="Solo se pueden revertir gastos pagados.")

    audit = ExpenseAudit(
        expense_id=expense.id,
        action="reverted",
        performed_by_teacher_id=current_teacher.id,
        account_id=expense.account_id,
        paid_date=expense.paid_date,
        reason=body.reason,
    )
    db.add(audit)

    expense.status     = ExpenseStatus.PENDING
    expense.account_id = None
    expense.account    = None
    expense.paid_date  = None

    await db.commit()
    await db.refresh(expense)
    return expense


# ────────────────────────────────────────────────────
# GET /admin/expenses/{expense_id}/audit
# ────────────────────────────────────────────────────
@router.get(
    "/expenses/{expense_id}/audit",
    response_model=list[ExpenseAuditResponse],
    summary="Historial de auditoría de un gasto",
)
async def get_expense_audit(
    expense_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.view_all")),
):
    """
    Devuelve el historial de auditoría de un gasto operativo (pagos y reversiones),
    ordenado cronológicamente por created_at ascendente.
    Requiere permiso finances.view_all.
    """
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    result = await db.execute(
        select(Expense).where(
            Expense.id == expense_id,
            Expense.organization_id == current_teacher.organization_id,
        )
    )
    expense = result.scalar_one_or_none()
    if not expense:
        raise HTTPException(status_code=404, detail="Gasto no encontrado en tu organización.")

    audit_result = await db.execute(
        select(ExpenseAudit)
        .options(
            selectinload(ExpenseAudit.performed_by),
            selectinload(ExpenseAudit.account),
        )
        .where(ExpenseAudit.expense_id == expense_id)
        .order_by(ExpenseAudit.created_at.asc())
    )
    audit_entries = audit_result.scalars().all()

    return [
        ExpenseAuditResponse(
            id=entry.id,
            action=entry.action,
            performed_by_teacher_name=entry.performed_by.name if entry.performed_by else "",
            reason=entry.reason,
            account_name=entry.account.name if entry.account else None,
            paid_date=entry.paid_date,
            created_at=entry.created_at,
        )
        for entry in audit_entries
    ]


@router.get(
    "/expenses",
    response_model=list[ExpenseResponse],
    summary="Listar gastos operativos",
)
async def list_expenses(
    category: str | None = Query(None),
    status: str | None = Query(None),
    from_date: datetime_date | None = Query(None),
    to_date: datetime_date | None = Query(None),
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.view_all")),
):
    """Lista gastos operativos de la organización con filtros opcionales."""
    if not current_teacher.organization_id:
        return []

    query = select(Expense).where(
        Expense.organization_id == current_teacher.organization_id
    ).order_by(Expense.expense_date.desc())

    if category is not None:
        query = query.where(Expense.category == ExpenseCategory(category))
    if status is not None:
        query = query.where(Expense.status == ExpenseStatus(status))
    if from_date is not None:
        query = query.where(Expense.expense_date >= from_date)
    if to_date is not None:
        query = query.where(Expense.expense_date <= to_date)

    result = await db.execute(query)
    return result.scalars().all()


@router.patch(
    "/expenses/{expense_id}",
    response_model=ExpenseResponse,
    summary="Actualizar un gasto operativo",
)
async def update_expense(
    expense_id: int,
    data: ExpenseUpdate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.manage_expenses")),
):
    """Actualiza campos de un gasto operativo existente."""
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    result = await db.execute(
        select(Expense).where(
            Expense.id == expense_id,
            Expense.organization_id == current_teacher.organization_id,
        )
    )
    expense = result.scalar_one_or_none()
    if not expense:
        raise HTTPException(status_code=404, detail="Gasto no encontrado en tu organización.")

    update_data = data.model_dump(exclude_unset=True)
    for field, value in update_data.items():
        if field == "category" and value is not None:
            expense.category = ExpenseCategory(value)
        else:
            setattr(expense, field, value)

    await db.commit()
    await db.refresh(expense)
    return expense


@router.delete(
    "/expenses/{expense_id}",
    summary="Eliminar un gasto operativo",
)
async def delete_expense(
    expense_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.manage_expenses")),
):
    """Elimina un gasto operativo."""
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    result = await db.execute(
        select(Expense).where(
            Expense.id == expense_id,
            Expense.organization_id == current_teacher.organization_id,
        )
    )
    expense = result.scalar_one_or_none()
    if not expense:
        raise HTTPException(status_code=404, detail="Gasto no encontrado en tu organización.")
    if expense.status == ExpenseStatus.PAID:
        raise HTTPException(status_code=409, detail="No se puede eliminar un gasto pagado, primero hay que revertirlo.")

    await db.delete(expense)
    await db.commit()
    return {"deleted": True, "expense_id": expense_id}


@router.post(
    "/expenses/generate-recurring",
    response_model=list[ExpenseResponse],
    summary="Generar gastos a partir de plantillas recurrentes para un mes",
)
async def generate_recurring_expenses(
    body: ExpenseGenerateRecurringRequest,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.manage_expenses")),
):
    """
    Por cada RecurringExpenseTemplate activo de la organización, verifica si ya existe
    un Expense con ese recurring_template_id y expense_date = date(year, month, 1).
    Si no existe, crea un Expense en status='pending' con default_amount, category y
    description de la plantilla.
    """
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    target_date = datetime_date(body.year, body.month, 1)

    templates_result = await db.execute(
        select(RecurringExpenseTemplate).where(
            RecurringExpenseTemplate.organization_id == current_teacher.organization_id,
            RecurringExpenseTemplate.active == True,
        )
    )
    templates = templates_result.scalars().all()

    existing_expenses_result = await db.execute(
        select(Expense.recurring_template_id).where(
            Expense.organization_id == current_teacher.organization_id,
            Expense.expense_date == target_date,
            Expense.recurring_template_id.is_not(None),
        )
    )
    existing_template_ids = set(existing_expenses_result.scalars().all())

    created_expenses: list[Expense] = []
    for tmpl in templates:
        if tmpl.id not in existing_template_ids:
            exp = Expense(
                organization_id=current_teacher.organization_id,
                amount=tmpl.default_amount,
                category=tmpl.category,
                description=tmpl.description,
                expense_date=target_date,
                status=ExpenseStatus.PENDING,
                recurring_template_id=tmpl.id,
            )
            db.add(exp)
            created_expenses.append(exp)

    if created_expenses:
        await db.commit()
        for exp in created_expenses:
            await db.refresh(exp)

    return created_expenses


# ────────────────────────────────────────────────────
# RECURRING EXPENSE TEMPLATES (Plantillas de gastos)
# ────────────────────────────────────────────────────

@router.post(
    "/recurring-expense-templates",
    response_model=RecurringExpenseTemplateResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Crear plantilla de gasto recurrente",
)
async def create_recurring_expense_template(
    data: RecurringExpenseTemplateCreate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.manage_expenses")),
):
    """Crea una plantilla de gasto recurrente para la organización."""
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    template = RecurringExpenseTemplate(
        organization_id=current_teacher.organization_id,
        category=ExpenseCategory(data.category),
        description=data.description,
        default_amount=data.default_amount,
        active=data.active,
    )
    db.add(template)
    await db.commit()
    await db.refresh(template)
    return template


@router.get(
    "/recurring-expense-templates",
    response_model=list[RecurringExpenseTemplateResponse],
    summary="Listar plantillas de gasto recurrente",
)
async def list_recurring_expense_templates(
    active: bool | None = Query(None),
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.view_all")),
):
    """Lista las plantillas de gastos recurrentes de la organización."""
    if not current_teacher.organization_id:
        return []

    query = select(RecurringExpenseTemplate).where(
        RecurringExpenseTemplate.organization_id == current_teacher.organization_id
    ).order_by(RecurringExpenseTemplate.id)

    if active is not None:
        query = query.where(RecurringExpenseTemplate.active == active)

    result = await db.execute(query)
    return result.scalars().all()


@router.patch(
    "/recurring-expense-templates/{template_id}",
    response_model=RecurringExpenseTemplateResponse,
    summary="Actualizar plantilla de gasto recurrente",
)
async def update_recurring_expense_template(
    template_id: int,
    data: RecurringExpenseTemplateUpdate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.manage_expenses")),
):
    """Actualiza una plantilla de gasto recurrente."""
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    result = await db.execute(
        select(RecurringExpenseTemplate).where(
            RecurringExpenseTemplate.id == template_id,
            RecurringExpenseTemplate.organization_id == current_teacher.organization_id,
        )
    )
    template = result.scalar_one_or_none()
    if not template:
        raise HTTPException(status_code=404, detail="Plantilla no encontrada en tu organización.")

    update_data = data.model_dump(exclude_unset=True)
    for field, value in update_data.items():
        if field == "category" and value is not None:
            template.category = ExpenseCategory(value)
        else:
            setattr(template, field, value)

    await db.commit()
    await db.refresh(template)
    return template


@router.delete(
    "/recurring-expense-templates/{template_id}",
    summary="Eliminar plantilla de gasto recurrente",
)
async def delete_recurring_expense_template(
    template_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.manage_expenses")),
):
    """Elimina una plantilla de gasto recurrente."""
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    result = await db.execute(
        select(RecurringExpenseTemplate).where(
            RecurringExpenseTemplate.id == template_id,
            RecurringExpenseTemplate.organization_id == current_teacher.organization_id,
        )
    )
    template = result.scalar_one_or_none()
    if not template:
        raise HTTPException(status_code=404, detail="Plantilla no encontrada en tu organización.")

    await db.delete(template)
    await db.commit()
    return {"deleted": True, "template_id": template_id}


# ────────────────────────────────────────────────────
# CASH ACCOUNTS (Cuentas financieras de caja y banco)
# ────────────────────────────────────────────────────

async def _calculate_cash_account_balance(
    db: AsyncSession,
    account_id: int,
    opening_balance: Decimal,
) -> Decimal:
    """
    Calcula el balance actual de una cuenta financiera:
    opening_balance
    - SUM(expenses donde account_id y status='paid')
    + SUM(account_movements donde account_id y movement_type IN ('aporte_capital','transferencia_entrada'))
    - SUM(account_movements donde account_id y movement_type IN ('retiro_capital','transferencia_salida'))
    + SUM(Payment.amount WHERE Payment.account_id = esta cuenta)
    - SUM(PersonnelPayment.total_amount WHERE PersonnelPayment.account_id = esta cuenta AND status = 'paid')
    """
    exp_res = await db.execute(
        select(func.coalesce(func.sum(Expense.amount), Decimal("0.00"))).where(
            Expense.account_id == account_id,
            Expense.status == ExpenseStatus.PAID,
        )
    )
    total_expenses = exp_res.scalar_one()

    inflow_res = await db.execute(
        select(func.coalesce(func.sum(AccountMovement.amount), Decimal("0.00"))).where(
            AccountMovement.account_id == account_id,
            AccountMovement.movement_type.in_([
                AccountMovementType.APORTE_CAPITAL,
                AccountMovementType.TRANSFERENCIA_ENTRADA,
            ]),
        )
    )
    total_inflow = inflow_res.scalar_one()

    outflow_res = await db.execute(
        select(func.coalesce(func.sum(AccountMovement.amount), Decimal("0.00"))).where(
            AccountMovement.account_id == account_id,
            AccountMovement.movement_type.in_([
                AccountMovementType.RETIRO_CAPITAL,
                AccountMovementType.TRANSFERENCIA_SALIDA,
            ]),
        )
    )
    total_outflow = outflow_res.scalar_one()

    pay_res = await db.execute(
        select(func.coalesce(func.sum(Payment.amount), Decimal("0.00"))).where(
            Payment.account_id == account_id,
            Payment.voided_at.is_(None),
        )
    )
    total_payments = pay_res.scalar_one()

    ajuste_res = await db.execute(
        select(func.coalesce(func.sum(AccountMovement.amount), Decimal("0.00"))).where(
            AccountMovement.account_id == account_id,
            AccountMovement.movement_type == AccountMovementType.AJUSTE,
        )
    )
    total_ajustes = ajuste_res.scalar_one()

    pers_res = await db.execute(
        select(func.coalesce(func.sum(PersonnelPayment.total_amount), Decimal("0.00"))).where(
            PersonnelPayment.account_id == account_id,
            PersonnelPayment.status == PersonnelPaymentStatus.PAID,
        )
    )
    total_personnel = pers_res.scalar_one()

    return (
        opening_balance
        - total_expenses
        + total_inflow
        - total_outflow
        + total_ajustes
        + total_payments
        - total_personnel
    )


@router.post(
    "/cash-accounts",
    response_model=CashAccountResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Crear cuenta de caja o banco",
)
async def create_cash_account(
    data: CashAccountCreate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.manage_accounts")),
):
    """Crea una nueva cuenta de caja o banco en la organización."""
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    account = CashAccount(
        organization_id=current_teacher.organization_id,
        name=data.name,
        opening_balance=data.opening_balance,
        active=True,
    )
    db.add(account)
    await db.commit()
    await db.refresh(account)

    return CashAccountResponse(
        id=account.id,
        organization_id=account.organization_id,
        name=account.name,
        opening_balance=account.opening_balance,
        active=account.active,
        created_at=account.created_at,
        updated_at=account.updated_at,
        current_balance=account.opening_balance,
    )


@router.get(
    "/cash-accounts/options",
    response_model=list[CashAccountOption],
    summary="Listar opciones de cuentas financieras sin saldos",
)
async def list_cash_account_options(
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(
        require_any_permission(
            "finances.view_accounts",
            "finances.manage_billing",
            "finances.manage_expenses",
            "finances.manage_payroll",
        )
    ),
):
    """Lista cuentas de la organización con solo id, name y active para selectores."""
    if not current_teacher.organization_id:
        return []

    result = await db.execute(
        select(CashAccount)
        .where(CashAccount.organization_id == current_teacher.organization_id)
        .order_by(CashAccount.id)
    )
    return result.scalars().all()


@router.get(
    "/cash-accounts",
    response_model=list[CashAccountResponse],
    summary="Listar cuentas de caja o banco",
)
async def list_cash_accounts(
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.view_accounts")),
):
    """Lista todas las cuentas (activas e inactivas) con su balance actual calculado."""
    if not current_teacher.organization_id:
        return []

    result = await db.execute(
        select(CashAccount)
        .where(CashAccount.organization_id == current_teacher.organization_id)
        .order_by(CashAccount.id)
    )
    accounts = result.scalars().all()
    if not accounts:
        return []

    # Gastos pagados agrupados por cuenta
    exp_stmt = (
        select(Expense.account_id, func.sum(Expense.amount))
        .where(
            Expense.organization_id == current_teacher.organization_id,
            Expense.status == ExpenseStatus.PAID,
            Expense.account_id.is_not(None),
        )
        .group_by(Expense.account_id)
    )
    exp_map = dict((await db.execute(exp_stmt)).all())

    # Inflows agrupados por cuenta
    inflow_stmt = (
        select(AccountMovement.account_id, func.sum(AccountMovement.amount))
        .where(
            AccountMovement.organization_id == current_teacher.organization_id,
            AccountMovement.movement_type.in_([
                AccountMovementType.APORTE_CAPITAL,
                AccountMovementType.TRANSFERENCIA_ENTRADA,
            ]),
        )
        .group_by(AccountMovement.account_id)
    )
    inflow_map = dict((await db.execute(inflow_stmt)).all())

    # Outflows agrupados por cuenta
    outflow_stmt = (
        select(AccountMovement.account_id, func.sum(AccountMovement.amount))
        .where(
            AccountMovement.organization_id == current_teacher.organization_id,
            AccountMovement.movement_type.in_([
                AccountMovementType.RETIRO_CAPITAL,
                AccountMovementType.TRANSFERENCIA_SALIDA,
            ]),
        )
        .group_by(AccountMovement.account_id)
    )
    outflow_map = dict((await db.execute(outflow_stmt)).all())

    # Ajustes agrupados por cuenta (conserva el signo tal cual está guardado en DB)
    ajuste_stmt = (
        select(AccountMovement.account_id, func.sum(AccountMovement.amount))
        .where(
            AccountMovement.organization_id == current_teacher.organization_id,
            AccountMovement.movement_type == AccountMovementType.AJUSTE,
        )
        .group_by(AccountMovement.account_id)
    )
    ajuste_map = dict((await db.execute(ajuste_stmt)).all())

    # Pagos de alumnos agrupados por cuenta
    pay_stmt = (
        select(Payment.account_id, func.sum(Payment.amount))
        .where(
            Payment.account_id.in_([a.id for a in accounts]),
            Payment.voided_at.is_(None),
        )
        .group_by(Payment.account_id)
    )
    pay_map = dict((await db.execute(pay_stmt)).all())

    # Pagos de personal pagados agrupados por cuenta
    pers_stmt = (
        select(PersonnelPayment.account_id, func.sum(PersonnelPayment.total_amount))
        .where(
            PersonnelPayment.account_id.in_([a.id for a in accounts]),
            PersonnelPayment.status == PersonnelPaymentStatus.PAID,
        )
        .group_by(PersonnelPayment.account_id)
    )
    pers_map = dict((await db.execute(pers_stmt)).all())

    responses: list[CashAccountResponse] = []
    for acc in accounts:
        balance = (
            acc.opening_balance
            - exp_map.get(acc.id, Decimal("0.00"))
            + inflow_map.get(acc.id, Decimal("0.00"))
            - outflow_map.get(acc.id, Decimal("0.00"))
            + ajuste_map.get(acc.id, Decimal("0.00"))
            + pay_map.get(acc.id, Decimal("0.00"))
            - pers_map.get(acc.id, Decimal("0.00"))
        )
        responses.append(
            CashAccountResponse(
                id=acc.id,
                organization_id=acc.organization_id,
                name=acc.name,
                opening_balance=acc.opening_balance,
                active=acc.active,
                created_at=acc.created_at,
                updated_at=acc.updated_at,
                current_balance=balance,
            )
        )
    return responses


@router.patch(
    "/cash-accounts/{account_id}",
    response_model=CashAccountResponse,
    summary="Actualizar cuenta de caja o banco",
)
async def update_cash_account(
    account_id: int,
    data: CashAccountUpdate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.manage_accounts")),
):
    """Actualiza name y/o active de una cuenta. Nunca permite modificar opening_balance."""
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    result = await db.execute(
        select(CashAccount).where(
            CashAccount.id == account_id,
            CashAccount.organization_id == current_teacher.organization_id,
        )
    )
    account = result.scalar_one_or_none()
    if not account:
        raise HTTPException(status_code=404, detail="Cuenta no encontrada en tu organización.")

    if data.name is not None:
        account.name = data.name
    if data.active is not None:
        account.active = data.active

    await db.commit()
    await db.refresh(account)

    current_balance = await _calculate_cash_account_balance(db, account.id, account.opening_balance)

    return CashAccountResponse(
        id=account.id,
        organization_id=account.organization_id,
        name=account.name,
        opening_balance=account.opening_balance,
        active=account.active,
        created_at=account.created_at,
        updated_at=account.updated_at,
        current_balance=current_balance,
    )


@router.delete(
    "/cash-accounts/{account_id}",
    summary="Eliminar una cuenta que nunca se usó",
)
async def delete_cash_account(
    account_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.manage_accounts")),
):
    """Solo borra cuentas sin ningún registro asociado; las usadas se desactivan."""
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    result = await db.execute(
        select(CashAccount).where(
            CashAccount.id == account_id,
            CashAccount.organization_id == current_teacher.organization_id,
        )
    )
    account = result.scalar_one_or_none()
    if not account:
        raise HTTPException(status_code=404, detail="Cuenta no encontrada en tu organización.")

    in_use = HTTPException(
        status_code=409,
        detail="Esta cuenta ya tiene cobros, pagos o movimientos y no se puede eliminar. Desactivala.",
    )
    # Incluye registros anulados y auditorías: son historial.
    references = (
        Payment.account_id == account.id,
        Expense.account_id == account.id,
        ExpenseAudit.account_id == account.id,
        PersonnelPayment.account_id == account.id,
        PersonnelPaymentAudit.account_id == account.id,
        or_(AccountMovement.account_id == account.id, AccountMovement.related_account_id == account.id),
    )
    for condition in references:
        if await db.scalar(select(func.count()).where(condition)):
            raise in_use

    try:
        await db.delete(account)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise in_use
    return {"deleted": True, "account_id": account_id}


@router.get(
    "/cash-accounts/{account_id}/ledger",
    response_model=AccountLedgerResponse,
    summary="Estado de cuenta combinado (ledger) de una cuenta financiera",
)
async def get_cash_account_ledger(
    account_id: int,
    from_date: date | None = Query(None, description="Filtrar movimientos desde esta fecha"),
    to_date: date | None = Query(None, description="Filtrar movimientos hasta esta fecha"),
    page: int = Query(1, ge=1, description="Número de página"),
    page_size: int = Query(25, ge=1, le=100, description="Cantidad de elementos por página"),
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.view_accounts")),
):
    """
    Obtiene el estado de cuenta combinado y cronológico de una cuenta de caja o banco.
    Combina:
    - Cobros de alumnos (Payment)
    - Gastos operativos pagados (Expense)
    - Liquidaciones de profesores pagadas (PersonnelPayment)
    - Movimientos manuales y transferencias (AccountMovement)

    Calcula el saldo acumulado (running_balance) a partir del opening_balance
    y devuelve los movimientos en orden descendente (más reciente primero), paginados.
    """
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    acc_result = await db.execute(
        select(CashAccount).where(
            CashAccount.id == account_id,
            CashAccount.organization_id == current_teacher.organization_id,
        )
    )
    account = acc_result.scalar_one_or_none()
    if not account:
        raise HTTPException(status_code=404, detail="Cuenta no encontrada en tu organización.")

    MONTH_NAMES_ES = [
        "enero", "febrero", "marzo", "abril", "mayo", "junio",
        "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre"
    ]

    # 1. Payments (Cobros de alumnos)
    pay_result = await db.execute(
        select(Payment)
        .options(
            selectinload(Payment.enrollment).selectinload(Enrollment.student),
            selectinload(Payment.billing_period),
            selectinload(Payment.created_by),
        )
        .where(
            Payment.account_id == account_id,
        )
    )
    payments = pay_result.scalars().all()

    # 2. Expenses pagados directamente (mismo criterio que list_cash_accounts)
    exp_result = await db.execute(
        select(Expense).where(
            Expense.account_id == account_id,
            Expense.status == ExpenseStatus.PAID,
        )
    )
    expenses = exp_result.scalars().all()

    # 2b. Expenses revertidos (ExpenseAudit con action='reverted')
    exp_rev_result = await db.execute(
        select(ExpenseAudit)
        .options(selectinload(ExpenseAudit.expense))
        .where(
            ExpenseAudit.account_id == account_id,
            ExpenseAudit.action == "reverted",
        )
    )
    reverted_expense_audits = exp_rev_result.scalars().all()

    # 3. PersonnelPayments pagados directamente (mismo criterio que list_cash_accounts)
    pers_result = await db.execute(
        select(PersonnelPayment)
        .options(selectinload(PersonnelPayment.teacher))
        .where(
            PersonnelPayment.account_id == account_id,
            PersonnelPayment.status == PersonnelPaymentStatus.PAID,
        )
    )
    personnel_payments = pers_result.scalars().all()

    # 3b. PersonnelPayments revertidos (PersonnelPaymentAudit con action='reverted')
    pers_rev_result = await db.execute(
        select(PersonnelPaymentAudit)
        .options(
            selectinload(PersonnelPaymentAudit.payment).selectinload(PersonnelPayment.teacher)
        )
        .where(
            PersonnelPaymentAudit.account_id == account_id,
            PersonnelPaymentAudit.action == "reverted",
        )
    )
    reverted_personnel_audits = pers_rev_result.scalars().all()

    # 4. AccountMovements
    mov_result = await db.execute(
        select(AccountMovement)
        .options(selectinload(AccountMovement.related_account))
        .where(AccountMovement.account_id == account_id)
    )
    movements = mov_result.scalars().all()

    # Consolidar todos los movimientos
    raw_entries: list[dict] = []

    for p in payments:
        raw_entries.append({
            "date": p.payment_date,
            "type": "cobro",
            "description": p.concept.value if hasattr(p.concept, "value") else str(p.concept),
            "counterpart_name": p.enrollment.student.name if (p.enrollment and p.enrollment.student) else None,
            "amount": Decimal(str(p.amount)),
            "created_at": p.created_at.replace(tzinfo=None) if p.created_at else datetime_type.min,
            "id_sort": p.id,
            "is_voided": p.voided_at is not None,
            "reason": p.void_reason if p.voided_at else None,
            "batch_id": p.payment_batch_id,
            "created_by_name": p.created_by.name if p.created_by else None,
            "period_year": p.billing_period.period_year if p.billing_period else None,
            "period_month": p.billing_period.period_month if p.billing_period else None,
        })

    for e in expenses:
        raw_entries.append({
            "date": e.paid_date or e.expense_date,
            "type": "gasto",
            "description": e.description,
            "counterpart_name": None,
            "amount": -Decimal(str(e.amount)),
            "created_at": e.created_at.replace(tzinfo=None) if e.created_at else datetime_type.min,
            "id_sort": e.id,
            "is_voided": False,
            "reason": None,
        })

    for ea in reverted_expense_audits:
        e = ea.expense
        if not e:
            continue
        item_date = ea.paid_date or e.expense_date or (ea.created_at.date() if ea.created_at else date.today())
        desc = e.description or "Gasto"
        if ea.reason:
            desc = f"{desc} ({ea.reason})"
        raw_entries.append({
            "date": item_date,
            "type": "gasto",
            "description": desc,
            "counterpart_name": None,
            "amount": -Decimal(str(e.amount)),
            "created_at": ea.created_at.replace(tzinfo=None) if ea.created_at else datetime_type.min,
            "id_sort": ea.id,
            "is_voided": True,
            "reason": ea.reason,
        })

    for pp in personnel_payments:
        item_date = pp.invoice_date or (pp.created_at.date() if pp.created_at else pp.period_to)
        raw_entries.append({
            "date": item_date,
            "type": "liquidacion",
            "description": f"Liquidación {pp.period_from}–{pp.period_to}",
            "counterpart_name": pp.teacher.name if pp.teacher else None,
            "amount": -Decimal(str(pp.total_amount)),
            "created_at": pp.created_at.replace(tzinfo=None) if pp.created_at else datetime_type.min,
            "id_sort": pp.id,
            "is_voided": False,
            "reason": None,
        })

    for pa in reverted_personnel_audits:
        pp = pa.payment
        if not pp:
            continue
        item_date = pa.invoice_date or pp.invoice_date or (pa.created_at.date() if pa.created_at else pp.period_to)
        desc = f"Liquidación {pp.period_from}–{pp.period_to}"
        if pa.reason:
            desc = f"{desc} ({pa.reason})"
        raw_entries.append({
            "date": item_date,
            "type": "liquidacion",
            "description": desc,
            "counterpart_name": pp.teacher.name if pp.teacher else None,
            "amount": -Decimal(str(pp.total_amount)),
            "created_at": pa.created_at.replace(tzinfo=None) if pa.created_at else datetime_type.min,
            "id_sort": pa.id,
            "is_voided": True,
            "reason": pa.reason,
        })

    for m in movements:
        amt = Decimal(str(m.amount))
        m_type = m.movement_type.value if hasattr(m.movement_type, "value") else str(m.movement_type)
        if m_type in ("aporte_capital", "transferencia_entrada"):
            signed_amount = abs(amt)
        elif m_type in ("retiro_capital", "transferencia_salida"):
            signed_amount = -abs(amt)
        else:  # ajuste
            signed_amount = amt

        raw_entries.append({
            "date": m.movement_date,
            "type": m_type,
            "description": m.description,
            "counterpart_name": m.related_account.name if m.related_account else None,
            "amount": signed_amount,
            "created_at": m.created_at.replace(tzinfo=None) if m.created_at else datetime_type.min,
            "id_sort": m.id,
            "is_voided": False,
            "reason": None,
        })

    # Ordenar cronológicamente ascendente para cálculo del running_balance
    raw_entries.sort(key=lambda x: (x["date"], x["created_at"], x["id_sort"]))

    running = account.opening_balance
    for item in raw_entries:
        if not item.get("is_voided"):
            running += item["amount"]
        item["running_balance"] = running

    from collections import OrderedDict

    grouped: OrderedDict[str, dict] = OrderedDict()
    result_entries: list[dict] = []
    for item in raw_entries:
        bid = item.get("batch_id")
        if item["type"] != "cobro" or not bid:
            result_entries.append(item)
            continue
        if bid not in grouped:
            merged = dict(item)
            merged["sub_items"] = [item]
            merged["group_count"] = 1
            merged["amount"] = Decimal("0.00") if item.get("is_voided") else item["amount"]
            grouped[bid] = merged
            result_entries.append(merged)
        else:
            g = grouped[bid]
            g["sub_items"].append(item)
            g["group_count"] += 1
            # Solo suma al total visible los activos (no anulados)
            if not item.get("is_voided"):
                g["amount"] += item["amount"]
            # El running_balance mostrado es el del ÚLTIMO evento del grupo
            # (ya refleja el acumulado real a esa altura)
            g["running_balance"] = item["running_balance"]
            g["is_voided"] = all(si.get("is_voided") for si in g["sub_items"])
            g["counterpart_name"] = item.get("counterpart_name") or g.get("counterpart_name")

    for g in grouped.values():
        if g.get("is_voided"):
            g["amount"] = sum((si["amount"] for si in g["sub_items"]), Decimal("0.00"))

    raw_entries = result_entries

    # Filtrar por rango de fechas si fue solicitado
    if from_date is not None:
        raw_entries = [item for item in raw_entries if item["date"] >= from_date]
    if to_date is not None:
        raw_entries = [item for item in raw_entries if item["date"] <= to_date]

    # Invertir a orden descendente (más reciente primero)
    raw_entries.reverse()

    total_count = len(raw_entries)
    start = (page - 1) * page_size
    paged_slice = raw_entries[start : start + page_size]

    items = [
        LedgerItem(
            date=item["date"],
            type=item["type"],
            description=item["description"],
            counterpart_name=item["counterpart_name"],
            created_by_name=item.get("created_by_name"),
            amount=item["amount"],
            running_balance=item["running_balance"],
            is_voided=item.get("is_voided", False),
            reason=item.get("reason"),
            is_grouped=item.get("group_count", 1) > 1,
            group_count=item.get("group_count"),
            sub_items=[
                LedgerSubItem(
                    description=(
                        f"{si['description']} · "
                        f"{MONTH_NAMES_ES[si['period_month']-1]} {si['period_year']}"
                        if si.get("period_month") else si["description"]
                    ),
                    amount=si["amount"],
                    is_voided=si.get("is_voided", False),
                    reason=si.get("reason"),
                    created_by_name=si.get("created_by_name"),
                )
                for si in item.get("sub_items", [])
            ] if item.get("group_count", 1) > 1 else None,
        )
        for item in paged_slice
    ]

    return AccountLedgerResponse(
        items=items,
        total_count=total_count,
        page=page,
        page_size=page_size,
    )


# ────────────────────────────────────────────────────
# ACCOUNT MOVEMENTS (Movimientos de cuenta y transferencias)
# ────────────────────────────────────────────────────

@router.post(
    "/account-movements",
    response_model=AccountMovementResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Registrar un movimiento de cuenta (aporte/retiro/ajuste)",
)
async def create_account_movement(
    data: AccountMovementCreate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.manage_accounts")),
):
    """Registra un aporte de capital, retiro de capital o ajuste manual."""
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    acc_result = await db.execute(
        select(CashAccount).where(
            CashAccount.id == data.account_id,
            CashAccount.organization_id == current_teacher.organization_id,
        )
    )
    if not acc_result.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Cuenta no encontrada en tu organización.")

    movement = AccountMovement(
        organization_id=current_teacher.organization_id,
        account_id=data.account_id,
        related_account_id=None,
        movement_type=AccountMovementType(data.movement_type),
        amount=data.amount,
        description=data.description,
        movement_date=data.movement_date,
        created_by_teacher_id=current_teacher.id,
    )
    db.add(movement)
    await db.commit()
    await db.refresh(movement)
    return movement


@router.post(
    "/account-movements/transfer",
    response_model=list[AccountMovementResponse],
    status_code=status.HTTP_201_CREATED,
    summary="Registrar una transferencia entre cuentas",
)
async def create_account_transfer(
    data: AccountTransferCreate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.manage_accounts")),
):
    """
    Crea dos registros AccountMovement atómicamente en una sola transacción:
    - transferencia_salida en from_account con related_account_id = to_account_id
    - transferencia_entrada en to_account con related_account_id = from_account_id
    """
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    from_acc_res = await db.execute(
        select(CashAccount).where(
            CashAccount.id == data.from_account_id,
            CashAccount.organization_id == current_teacher.organization_id,
        )
    )
    from_acc = from_acc_res.scalar_one_or_none()
    if not from_acc:
        raise HTTPException(status_code=404, detail="Cuenta de origen no encontrada en tu organización.")

    to_acc_res = await db.execute(
        select(CashAccount).where(
            CashAccount.id == data.to_account_id,
            CashAccount.organization_id == current_teacher.organization_id,
        )
    )
    to_acc = to_acc_res.scalar_one_or_none()
    if not to_acc:
        raise HTTPException(status_code=404, detail="Cuenta de destino no encontrada en tu organización.")

    mov_out = AccountMovement(
        organization_id=current_teacher.organization_id,
        account_id=data.from_account_id,
        related_account_id=data.to_account_id,
        movement_type=AccountMovementType.TRANSFERENCIA_SALIDA,
        amount=data.amount,
        description=data.description,
        movement_date=data.movement_date,
        created_by_teacher_id=current_teacher.id,
    )
    mov_in = AccountMovement(
        organization_id=current_teacher.organization_id,
        account_id=data.to_account_id,
        related_account_id=data.from_account_id,
        movement_type=AccountMovementType.TRANSFERENCIA_ENTRADA,
        amount=data.amount,
        description=data.description,
        movement_date=data.movement_date,
        created_by_teacher_id=current_teacher.id,
    )
    db.add(mov_out)
    db.add(mov_in)
    await db.commit()
    await db.refresh(mov_out)
    await db.refresh(mov_in)

    return [mov_out, mov_in]


@router.get(
    "/account-movements",
    response_model=list[AccountMovementResponse],
    summary="Listar movimientos de cuenta",
)
async def list_account_movements(
    account_id: int | None = Query(None),
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.view_accounts")),
):
    """Lista los movimientos de cuentas de la organización, con filtro opcional por account_id."""
    if not current_teacher.organization_id:
        return []

    query = select(AccountMovement).where(
        AccountMovement.organization_id == current_teacher.organization_id
    ).order_by(AccountMovement.movement_date.desc(), AccountMovement.id.desc())

    if account_id is not None:
        query = query.where(AccountMovement.account_id == account_id)

    result = await db.execute(query)
    return result.scalars().all()


# ────────────────────────────────────────────────────
# ENROLLMENT ADMIN (Gestión admin de inscripciones)
# ────────────────────────────────────────────────────

class AdminEnrollmentResponse(BaseModel):
    id: int
    student_id: int
    student_name: str
    instrument_id: int
    instrument_name: str
    teacher_id: int
    teacher_name: str
    status: str
    level: str | None
    format: str
    enrolled_date: datetime_date
    suspended_until: datetime_date | None
    suspended_at: datetime_date | None
    suspended_reason: str | None
    withdrawn_date: datetime_date | None
    credits: int
    base_monthly_fee: Decimal
    enrollment_fee: Decimal
    created_at: datetime_type
    updated_at: datetime_type
    model_config = ConfigDict(from_attributes=True)


class AdminEnrollmentUpdate(BaseModel):
    """Solo los campos que admin puede editar directamente."""
    level: str | None = None
    base_monthly_fee: Decimal | None = Field(None, ge=0)
    enrollment_fee: Decimal | None = Field(None, ge=0)
    credits: int | None = Field(None, ge=0)
    notes: str | None = None


class AdminEnrollmentSuspend(BaseModel):
    suspended_until: datetime_date
    suspended_reason: str | None = Field(None, max_length=255)


class AdminEnrollmentWithdraw(BaseModel):
    withdrawn_date: datetime_date
    reason: str | None = Field(None, max_length=255)


def _build_admin_enrollment_response(enrollment, student, instrument, teacher) -> dict:
    return {
        "id": enrollment.id,
        "student_id": enrollment.student_id,
        "student_name": student.name if student else "—",
        "instrument_id": enrollment.instrument_id,
        "instrument_name": instrument.name if instrument else "—",
        "teacher_id": enrollment.teacher_id,
        "teacher_name": teacher.name if teacher else "—",
        "status": enrollment.status.value if hasattr(enrollment.status, 'value') else enrollment.status,
        "level": enrollment.level.value if enrollment.level and hasattr(enrollment.level, 'value') else enrollment.level,
        "format": enrollment.format.value if hasattr(enrollment.format, 'value') else enrollment.format,
        "enrolled_date": enrollment.enrolled_date,
        "suspended_until": enrollment.suspended_until,
        "suspended_at": enrollment.suspended_at,
        "suspended_reason": enrollment.suspended_reason,
        "withdrawn_date": enrollment.withdrawn_date,
        "credits": enrollment.credits,
        "base_monthly_fee": enrollment.base_monthly_fee,
        "enrollment_fee": enrollment.enrollment_fee,
        "created_at": enrollment.created_at,
        "updated_at": enrollment.updated_at,
    }


@router.get(
    "/enrollments",
    response_model=list[AdminEnrollmentResponse],
    summary="Listar inscripciones (admin)",
)
async def list_admin_enrollments(
    student_id: int | None = Query(None),
    teacher_id: int | None = Query(None),
    status: str | None = Query(None, alias="status"),
    instrument_id: int | None = Query(None),
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("finances.view_all")),
):
    """Lista inscripciones de la organización con filtros opcionales."""
    if not current_teacher.organization_id:
        return []

    query = (
        select(Enrollment)
        .join(Teacher, Teacher.id == Enrollment.teacher_id)
        .join(Student, Student.id == Enrollment.student_id)
        .options(
            selectinload(Enrollment.student),
            selectinload(Enrollment.instrument),
            selectinload(Enrollment.teacher),
        )
        .where(Teacher.organization_id == current_teacher.organization_id)
    )

    if student_id is not None:
        query = query.where(Enrollment.student_id == student_id)
    if teacher_id is not None:
        query = query.where(Enrollment.teacher_id == teacher_id)
    if status is not None:
        query = query.where(Enrollment.status == EnrollmentStatus(status))
    if instrument_id is not None:
        query = query.where(Enrollment.instrument_id == instrument_id)

    query = query.order_by(Teacher.name, Student.name)
    result = await db.execute(query)
    enrollments = result.scalars().all()

    return [
        AdminEnrollmentResponse.model_validate(_build_admin_enrollment_response(
            e, e.student, e.instrument, e.teacher
        ))
        for e in enrollments
    ]


@router.get(
    "/enrollments/{enrollment_id}",
    response_model=AdminEnrollmentResponse,
    summary="Obtener inscripción (admin)",
)
async def get_admin_enrollment(
    enrollment_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("org.manage_users")),
):
    """Obtiene detalles de una inscripción específica."""
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    result = await db.execute(
        select(Enrollment)
        .join(Teacher, Teacher.id == Enrollment.teacher_id)
        .options(
            selectinload(Enrollment.student),
            selectinload(Enrollment.instrument),
            selectinload(Enrollment.teacher),
        )
        .where(
            Enrollment.id == enrollment_id,
            Teacher.organization_id == current_teacher.organization_id,
        )
    )
    enrollment = result.scalar_one_or_none()
    if not enrollment:
        raise HTTPException(status_code=404, detail="Enrollment no encontrado en tu organización.")

    return AdminEnrollmentResponse.model_validate(_build_admin_enrollment_response(
        enrollment, enrollment.student, enrollment.instrument, enrollment.teacher
    ))


@router.patch(
    "/enrollments/{enrollment_id}",
    response_model=AdminEnrollmentResponse,
    summary="Actualizar inscripción (admin)",
)
async def update_admin_enrollment(
    enrollment_id: int,
    data: AdminEnrollmentUpdate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("students.manage_enrollment")),
):
    """Actualiza campos editables de una inscripción (level, fees, credits)."""
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    result = await db.execute(
        select(Enrollment)
        .join(Teacher, Teacher.id == Enrollment.teacher_id)
        .options(
            selectinload(Enrollment.student),
            selectinload(Enrollment.instrument),
            selectinload(Enrollment.teacher),
        )
        .where(
            Enrollment.id == enrollment_id,
            Teacher.organization_id == current_teacher.organization_id,
        )
    )
    enrollment = result.scalar_one_or_none()
    if not enrollment:
        raise HTTPException(status_code=404, detail="Enrollment no encontrado en tu organización.")

    update_data = data.model_dump(exclude_unset=True)
    for field, value in update_data.items():
        if field == "level" and value is not None:
            enrollment.level = value.strip()[:50]
        elif field == "credits":
            pass  # se maneja abajo
        elif field != "notes":
            setattr(enrollment, field, value)

    # Ajuste manual de créditos con nota obligatoria
    if "credits" in update_data and update_data["credits"] is not None:
        note = update_data.get("notes") or data.notes
        if not note:
            raise HTTPException(
                status_code=400,
                detail="Se requiere el campo 'notes' como motivo al modificar créditos manualmente.",
            )
        await credit_service.apply_manual(
            db=db,
            enrollment=enrollment,
            new_credits=update_data["credits"],
            note=note,
            created_by=current_teacher.id,
        )

    await db.commit()
    await db.refresh(enrollment)

    return AdminEnrollmentResponse.model_validate(_build_admin_enrollment_response(
        enrollment, enrollment.student, enrollment.instrument, enrollment.teacher
    ))


@router.post(
    "/enrollments/{enrollment_id}/suspend",
    response_model=AdminEnrollmentResponse,
    summary="Suspender inscripción (admin)",
)
async def suspend_admin_enrollment(
    enrollment_id: int,
    data: AdminEnrollmentSuspend,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("students.manage_enrollment")),
):
    """Suspende una inscripción activa. No elimina clases futuras."""
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    result = await db.execute(
        select(Enrollment)
        .join(Teacher, Teacher.id == Enrollment.teacher_id)
        .options(
            selectinload(Enrollment.student),
            selectinload(Enrollment.instrument),
            selectinload(Enrollment.teacher),
        )
        .where(
            Enrollment.id == enrollment_id,
            Teacher.organization_id == current_teacher.organization_id,
        )
    )
    enrollment = result.scalar_one_or_none()
    if not enrollment:
        raise HTTPException(status_code=404, detail="Enrollment no encontrado en tu organización.")

    if enrollment.status != EnrollmentStatus.ACTIVE:
        raise HTTPException(status_code=409, detail="Solo se pueden suspender inscripciones activas.")

    enrollment.status = EnrollmentStatus.SUSPENDED
    enrollment.suspended_until = data.suspended_until
    enrollment.suspended_at = date.today()
    enrollment.suspended_reason = data.suspended_reason
    await license_service.revert_break_licenses(db, enrollment.id, date.today())

    await db.commit()
    await db.refresh(enrollment)

    return AdminEnrollmentResponse.model_validate(_build_admin_enrollment_response(
        enrollment, enrollment.student, enrollment.instrument, enrollment.teacher
    ))


@router.post(
    "/enrollments/{enrollment_id}/reactivate",
    response_model=AdminEnrollmentResponse,
    summary="Reactivar inscripción (admin)",
)
async def reactivate_admin_enrollment(
    enrollment_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("students.manage_enrollment")),
):
    """Reactiva una inscripción suspendida. No regenera clases."""
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    result = await db.execute(
        select(Enrollment)
        .join(Teacher, Teacher.id == Enrollment.teacher_id)
        .options(
            selectinload(Enrollment.student),
            selectinload(Enrollment.instrument),
            selectinload(Enrollment.teacher),
        )
        .where(
            Enrollment.id == enrollment_id,
            Teacher.organization_id == current_teacher.organization_id,
        )
    )
    enrollment = result.scalar_one_or_none()
    if not enrollment:
        raise HTTPException(status_code=404, detail="Enrollment no encontrado en tu organización.")

    if enrollment.status != EnrollmentStatus.SUSPENDED:
        raise HTTPException(status_code=409, detail="Solo se pueden reactivar inscripciones suspendidas.")

    enrollment.status = EnrollmentStatus.ACTIVE
    enrollment.suspended_until = None
    enrollment.suspended_at = None
    enrollment.suspended_reason = None

    await db.commit()
    await db.refresh(enrollment)

    return AdminEnrollmentResponse.model_validate(_build_admin_enrollment_response(
        enrollment, enrollment.student, enrollment.instrument, enrollment.teacher
    ))


@router.post(
    "/enrollments/{enrollment_id}/withdraw",
    response_model=AdminEnrollmentResponse,
    summary="Retirar inscripción (admin)",
)
async def withdraw_admin_enrollment(
    enrollment_id: int,
    data: AdminEnrollmentWithdraw,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("students.manage_enrollment")),
):
    """Retira una inscripción (cambia estado a withdrawn)."""
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    result = await db.execute(
        select(Enrollment)
        .join(Teacher, Teacher.id == Enrollment.teacher_id)
        .options(
            selectinload(Enrollment.student),
            selectinload(Enrollment.instrument),
            selectinload(Enrollment.teacher),
        )
        .where(
            Enrollment.id == enrollment_id,
            Teacher.organization_id == current_teacher.organization_id,
        )
    )
    enrollment = result.scalar_one_or_none()
    if not enrollment:
        raise HTTPException(status_code=404, detail="Enrollment no encontrado en tu organización.")

    if enrollment.status == EnrollmentStatus.WITHDRAWN:
        raise HTTPException(status_code=409, detail="La inscripción ya está retirada.")

    enrollment.status = EnrollmentStatus.WITHDRAWN
    enrollment.withdrawn_date = data.withdrawn_date
    enrollment.withdrawn_reason = (data.reason or "").strip() or None
    await license_service.revert_break_licenses(db, enrollment.id, data.withdrawn_date or date.today())

    await db.commit()
    await db.refresh(enrollment)

    return AdminEnrollmentResponse.model_validate(_build_admin_enrollment_response(
        enrollment, enrollment.student, enrollment.instrument, enrollment.teacher
    ))


@router.post(
    "/enrollments/{enrollment_id}/generate-matricula",
    response_model=BillingPeriodResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Generar cobro de matrícula para una inscripción",
)
async def generate_matricula(
    enrollment_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("students.manage_enrollment")),
):
    """
    Genera un BillingPeriod de tipo 'matricula' para la inscripción indicada.
    Idempotente: devuelve error si ya existe uno.
    Solo aplica si enrollment_fee > 0.
    """
    if not current_teacher.organization_id:
        raise HTTPException(status_code=400, detail="Sin organización asociada.")

    enr_result = await db.execute(
        select(Enrollment)
        .join(Teacher, Teacher.id == Enrollment.teacher_id)
        .where(
            Enrollment.id == enrollment_id,
            Teacher.organization_id == current_teacher.organization_id,
        )
        .options(selectinload(Enrollment.teacher))
    )
    enrollment = enr_result.scalar_one_or_none()
    if not enrollment:
        raise HTTPException(status_code=404, detail="Inscripción no encontrada.")

    if not enrollment.enrollment_fee or enrollment.enrollment_fee <= 0:
        raise HTTPException(
            status_code=400,
            detail="Esta inscripción no tiene matrícula configurada."
        )

    existing = await db.execute(
        select(BillingPeriod).where(
            BillingPeriod.enrollment_id == enrollment_id,
            BillingPeriod.charge_type == "matricula",
        )
    )
    if existing.scalar_one_or_none():
        raise HTTPException(
            status_code=409,
            detail="Ya existe un cobro de matrícula para esta inscripción."
        )

    bp = BillingPeriod(
        enrollment_id=enrollment_id,
        charge_type="matricula",
        description=None,
        quantity=None,
        period_year=None,
        period_month=None,
        base_amount=enrollment.enrollment_fee,
        discount_applied=Decimal("0.00"),
        final_amount=enrollment.enrollment_fee,
        status=BillingPeriodStatus.PENDING,
        due_date=max(date.today(), enrollment.enrolled_date),
        notes=None,
    )
    db.add(bp)
    await db.commit()
    await db.refresh(bp)

    teacher_name = enrollment.teacher.name if enrollment.teacher else "—"
    return _build_bp_response(bp, Decimal("0.00"), teacher_name)


class AgendaClassItem(BaseModel):
    """Clase individual con contexto completo para la agenda."""
    id: int
    date: datetime_date
    time: str
    duration: int
    type: str
    format: str
    status: str
    notes: str | None
    student_id: int | None
    student_name: str | None
    teacher_id: int
    teacher_name: str
    instrument_id: int | None
    instrument_name: str | None
    room_id: int | None
    room_name: str | None
    branch_id: int | None
    branch_name: str | None
    schedule_id: int | None
    attendance_status: str | None
    group_class_ids: list[int] | None = None
    model_config = ConfigDict(from_attributes=True)


class AgendaEventTeacher(BaseModel):
    id: int
    name: str
    model_config = ConfigDict(from_attributes=True)


class AgendaEventItem(BaseModel):
    """Evento institucional con contexto para la agenda."""
    id: int
    title: str
    date: datetime_date
    time_start: str
    duration: int
    event_type: str
    room_id: int | None
    room_name: str | None
    description: str | None
    guest_name: str | None
    notes: str | None
    teachers: list[AgendaEventTeacher]
    lead_teacher_id: int | None = None
    student_count: int
    model_config = ConfigDict(from_attributes=True)


class AgendaResponse(BaseModel):
    """Respuesta completa del endpoint de agenda."""
    from_date: datetime_date
    to_date: datetime_date
    classes: list[AgendaClassItem]
    events: list[AgendaEventItem]


@router.get(
    "/agenda",
    response_model=AgendaResponse,
    summary="Obtener datos de agenda (clases y eventos)",
)
async def get_admin_agenda(
    from_date: datetime_date = Query(..., description="Fecha inicial del rango"),
    to_date: datetime_date = Query(..., description="Fecha final del rango"),
    teacher_id: int | None = Query(None, description="Filtrar por teacher_id"),
    room_id: int | None = Query(None, description="Filtrar por room_id"),
    instrument_id: int | None = Query(None, description="Filtrar por instrument_id"),
    branch_id: int | None = Query(None, description="Filtrar por branch_id de la sala"),
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(require_permission("students.view_enrollment")),
):
    # Sin alcance organizacional (org.access_all_teachers) solo se ve lo propio
    if not has_org_scope(current_teacher):
        if teacher_id is not None and teacher_id != current_teacher.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Solo podés ver tus propias clases.",
            )
        teacher_id = current_teacher.id

    if not current_teacher.organization_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Sin organización asociada.")

    if to_date < from_date:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="to_date debe ser mayor o igual a from_date.",
        )

    if (to_date - from_date).days > 60:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El rango máximo es 60 días.",
        )

    classes_stmt = (
        select(
            Class,
            Student.id.label("student_id"),
            Student.name.label("student_name"),
            Teacher.name.label("teacher_name"),
            Instrument.id.label("instrument_id"),
            Instrument.name.label("instrument_name"),
            Room.name.label("room_name"),
            Branch.id.label("branch_id"),
            Branch.name.label("branch_name"),
            Attendance.status.label("attendance_status"),
        )
        .join(Teacher, Teacher.id == Class.teacher_id)
        .join(Enrollment, Enrollment.id == Class.enrollment_id, isouter=True)
        .join(Student, Student.id == Enrollment.student_id, isouter=True)
        .join(Instrument, Instrument.id == Enrollment.instrument_id, isouter=True)
        .join(Room, Room.id == Class.room_id, isouter=True)
        .join(Branch, Branch.id == Room.branch_id, isouter=True)
        .join(Attendance, Attendance.class_id == Class.id, isouter=True)
        .where(
            Teacher.organization_id == current_teacher.organization_id,
            Class.date >= from_date,
            Class.date <= to_date,
            Class.status != ClassStatus.CANCELLED,
        )
    )

    if teacher_id is not None:
        classes_stmt = classes_stmt.where(Class.teacher_id == teacher_id)
    if room_id is not None:
        classes_stmt = classes_stmt.where(Class.room_id == room_id)
    if instrument_id is not None:
        classes_stmt = classes_stmt.where(Enrollment.instrument_id == instrument_id)
    if branch_id is not None:
        classes_stmt = classes_stmt.where(
            or_(Class.room_id.is_(None), Room.branch_id == branch_id)
        )

    classes_stmt = classes_stmt.order_by(Class.date, Class.time)
    class_rows = (await db.execute(classes_stmt)).all()

    classes: list[AgendaClassItem] = []
    grouped_groups = {}

    for row in class_rows:
        cls = row[0]
        cls_format = cls.format.value if hasattr(cls.format, 'value') else cls.format
        
        if cls_format == 'group':
            key = (cls.date, cls.time, cls.room_id, cls.teacher_id)
            if key not in grouped_groups:
                grouped_groups[key] = {
                    "base_row": row,
                    "class_ids": [],
                    "count": 0
                }
            grouped_groups[key]["class_ids"].append(cls.id)
            grouped_groups[key]["count"] += 1
        else:
            classes.append(AgendaClassItem(
                id=cls.id,
                date=cls.date,
                time=cls.time.strftime("%H:%M"),
                duration=cls.duration,
                type=cls.type.value if hasattr(cls.type, 'value') else cls.type,
                format=cls_format,
                status=cls.status.value if hasattr(cls.status, 'value') else cls.status,
                notes=cls.notes,
                student_id=row.student_id,
                student_name=row.student_name,
                teacher_id=cls.teacher_id,
                teacher_name=row.teacher_name,
                instrument_id=row.instrument_id,
                instrument_name=row.instrument_name,
                room_id=cls.room_id,
                room_name=row.room_name,
                branch_id=row.branch_id,
                branch_name=row.branch_name,
                schedule_id=cls.schedule_id,
                attendance_status=(
                    row.attendance_status.value
                    if row.attendance_status and hasattr(row.attendance_status, 'value')
                    else row.attendance_status
                ),
            ))

    for key, data in grouped_groups.items():
        row = data["base_row"]
        cls = row[0]
        count = data["count"]
        classes.append(AgendaClassItem(
            id=data["class_ids"][0],
            date=cls.date,
            time=cls.time.strftime("%H:%M"),
            duration=cls.duration,
            type=cls.type.value if hasattr(cls.type, 'value') else cls.type,
            format='group',
            status=cls.status.value if hasattr(cls.status, 'value') else cls.status,
            notes=cls.notes,
            student_id=None,
            student_name=f"Clase Grupal ({count} alumnos)",
            teacher_id=cls.teacher_id,
            teacher_name=row.teacher_name,
            instrument_id=None,
            instrument_name=None,
            room_id=cls.room_id,
            room_name=row.room_name,
            branch_id=row.branch_id,
            branch_name=row.branch_name,
            schedule_id=cls.schedule_id,
            attendance_status=None,
            group_class_ids=data["class_ids"]
        ))

    events_stmt = (
        select(Event)
        .where(
            Event.organization_id == current_teacher.organization_id,
            Event.date >= from_date,
            Event.date <= to_date,
        )
        .options(
            selectinload(Event.teachers),
            selectinload(Event.students),
            selectinload(Event.room),
        )
        .order_by(Event.date, Event.time_start)
    )

    if room_id is not None:
        events_stmt = events_stmt.where(Event.room_id == room_id)

    event_rows = (await db.execute(events_stmt)).scalars().all()

    events: list[AgendaEventItem] = []
    for ev in event_rows:
        events.append(AgendaEventItem(
            id=ev.id,
            title=ev.title,
            date=ev.date,
            time_start=ev.time_start.strftime("%H:%M"),
            duration=ev.duration,
            event_type=ev.event_type,
            room_id=ev.room_id,
            room_name=ev.room.name if ev.room else None,
            description=ev.description,
            guest_name=ev.guest_name,
            notes=ev.notes,
            teachers=[AgendaEventTeacher(id=t.id, name=t.name) for t in ev.teachers],
            lead_teacher_id=ev.lead_teacher_id,
            student_count=len(ev.students or []),
        ))

    return AgendaResponse(
        from_date=from_date,
        to_date=to_date,
        classes=classes,
        events=events,
    )
