"""
CRUD operations for Teacher model
"""

from decimal import Decimal, InvalidOperation
from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func
from app.models.teacher import Teacher
from app.schemas.teacher import TeacherCreate, TeacherUpdate
from app.core.security import verify_password, get_password_hash

PROTECTED_FINANCIAL_FIELDS = (
    "tariff_individual",
    "tariff_group",
    "payment_mode",
    "monthly_salary",
    "is_instructor",
)


def _normalize_decimal(value: object) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(str(value)).normalize()
    except (InvalidOperation, ValueError):
        return None


def _protected_values_equal(field: str, new_value: object, current_value: object) -> bool:
    if new_value is None or current_value is None:
        return new_value is None and current_value is None
    if field in ("tariff_individual", "tariff_group", "monthly_salary"):
        return _normalize_decimal(new_value) == _normalize_decimal(current_value)
    if field == "is_instructor":
        return bool(new_value) is bool(current_value)
    return str(new_value) == str(current_value)


def filter_protected_financial_fields(
    current_teacher: Teacher,
    teacher_data: TeacherUpdate,
) -> TeacherUpdate:
    """
    Para usuarios sin rol org_admin, verifica campos financieros protegidos:
    - Si un campo protegido viene en el payload con valor distinto al actual -> 403.
    - Si viene con el mismo valor actual -> se ignora (se excluye del update).
    """
    sent_fields = teacher_data.model_fields_set
    for field in PROTECTED_FINANCIAL_FIELDS:
        if field not in sent_fields:
            continue
        new_val = getattr(teacher_data, field)
        curr_val = getattr(current_teacher, field)
        if not _protected_values_equal(field, new_val, curr_val):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Esos datos los define tu institución. Pedile el cambio a un administrador.",
            )

    allowed_data = teacher_data.model_dump(
        exclude_unset=True,
        exclude=set(PROTECTED_FINANCIAL_FIELDS),
    )
    return TeacherUpdate(**allowed_data)


async def get(db: AsyncSession, teacher_id: int) -> Teacher | None:
    """
    Obtener un profesor por ID
    
    Args:
        db: Sesión de base de datos
        teacher_id: ID del profesor
    
    Returns:
        Teacher si existe, None si no
    """
    result = await db.execute(
        select(Teacher).where(Teacher.id == teacher_id)
    )
    return result.scalar_one_or_none()


async def get_by_email(db: AsyncSession, email: str) -> Teacher | None:
    """
    Obtener un profesor por email (sin distinguir mayúsculas/minúsculas).
    
    Args:
        db: Sesión de base de datos
        email: Email del profesor
    
    Returns:
        Teacher si existe, None si no
    """
    normalized_email = email.strip().lower()
    result = await db.execute(
        select(Teacher).where(func.lower(Teacher.email) == normalized_email)
    )
    return result.scalar_one_or_none()


async def create(
    db: AsyncSession,
    teacher_data: TeacherCreate,
    commit: bool = True,
) -> Teacher:
    """
    Crear un profesor nuevo
    
    Args:
        db: Sesión de base de datos
        teacher_data: Datos del profesor a crear
        commit: Si True hace commit; si False hace flush para transacciones compuestas
    
    Returns:
        Teacher creado con id asignado
    """
    # Hashear el password antes de guardar y normalizar email a minúsculas
    teacher_dict = teacher_data.model_dump()
    if "email" in teacher_dict and isinstance(teacher_dict["email"], str):
        teacher_dict["email"] = teacher_dict["email"].strip().lower()
    teacher_dict['password_hash'] = get_password_hash(teacher_dict.pop('password'))
    
    # Crear el objeto Teacher
    teacher = Teacher(**teacher_dict)
    
    db.add(teacher)
    if commit:
        await db.commit()
    else:
        await db.flush()
    await db.refresh(teacher)
    
    return teacher


async def update(
    db: AsyncSession,
    teacher_id: int,
    teacher_data: TeacherUpdate
) -> Teacher | None:
    """
    Actualizar un profesor existente
    
    Args:
        db: Sesión de base de datos
        teacher_id: ID del profesor a actualizar
        teacher_data: Datos a actualizar (solo campos no None)
    
    Returns:
        Teacher actualizado si existe, None si no
    """
    # Obtener el profesor
    result = await db.execute(
        select(Teacher).where(Teacher.id == teacher_id)
    )
    teacher = result.scalar_one_or_none()
    
    if not teacher:
        return None
    
    # Actualizar solo campos que no sean None
    update_data = teacher_data.model_dump(exclude_unset=True)

    if 'email' in update_data and isinstance(update_data['email'], str):
        update_data['email'] = update_data['email'].strip().lower()
    
    # Si se actualiza el password, hashearlo
    if 'password' in update_data:
        update_data['password_hash'] = get_password_hash(update_data.pop('password'))
    
    for field, value in update_data.items():
        setattr(teacher, field, value)
    
    await db.commit()
    await db.refresh(teacher)
    
    return teacher


async def authenticate(
    db: AsyncSession,
    email: str,
    password: str
) -> Teacher | None:
    """
    Autenticar un profesor (para login)
    
    Args:
        db: Sesión de base de datos
        email: Email del profesor
        password: Password en texto plano
    
    Returns:
        Teacher si las credenciales son correctas, None si no
    """
    # Buscar profesor por email (normalizado)
    teacher = await get_by_email(db, email.strip().lower())
    
    if not teacher:
        return None
    
    # Verificar password
    if not verify_password(password, teacher.password_hash):
        return None
    
    return teacher