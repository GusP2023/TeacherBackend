"""Perfil de la institución, plantillas por tipo y materias propias."""
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.websocket import notify_data_change
from app.core.database import get_db
from app.core.security import get_current_teacher, require_permission
from app.models.branch import Branch
from app.models.enrollment import Enrollment
from app.models.instrument import Instrument
from app.models.organization import Organization
from app.models.room import Room, room_instruments
from app.models.teacher import Teacher, teacher_instruments
from app.schemas.instrument import InstrumentResponse
from app.schemas.institution import (
    ApplyTemplate, InstitutionProfile, InstitutionProfileUpdate, PriceList, SubjectCreate, TemplateItem,
)
from app.services import class_start, institution
from app.services.academic_calendar import load_calendar

router = APIRouter()
manage = require_permission("org.manage_organization")


async def _org(db: AsyncSession, current_teacher: Teacher) -> Organization:
    org = (
        await db.get(Organization, current_teacher.organization_id)
        if current_teacher.organization_id is not None else None
    )
    if org is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Sin organización asociada.")
    return org


async def _tell_apps(db: AsyncSession, org_id: int) -> None:
    """Las apps conectadas vuelven a leer las reglas de la escuela (licencias, aprobación, horarios)."""
    ids = (await db.execute(
        select(Teacher.id).where(Teacher.organization_id == org_id, Teacher.active.is_(True))
    )).scalars().all()
    for teacher_id in ids:
        await notify_data_change(teacher_id, "institution", "update")


async def _own_subject_names(db: AsyncSession, org_id: int) -> set[str]:
    rows = await db.execute(select(Instrument.name).where(Instrument.organization_id == org_id))
    return {name.lower() for name in rows.scalars().all()}


@router.get("/templates", response_model=list[TemplateItem], summary="Tipos de institución")
async def list_templates(current_teacher: Teacher = Depends(get_current_teacher)):
    return [{"institution_type": key, **value} for key, value in institution.TEMPLATES.items()]


@router.get("/profile", response_model=InstitutionProfile, summary="Perfil de mi institución")
async def get_profile(
    db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(get_current_teacher)
):
    return await institution.get_profile(db, current_teacher.organization_id)


DEFAULT_DISCOUNT_REASONS = ["Beca", "Familiar", "Recomendación", "Otro"]


def _price_list(profile: dict | None) -> dict:
    stored = profile or {}
    return {
        "rules": stored.get("price_list") or [],
        "discount_reasons": stored.get("discount_reasons") or DEFAULT_DISCOUNT_REASONS,
    }


@router.get("/price-list", response_model=PriceList, summary="Lista de precios y motivos de descuento")
async def get_price_list(
    db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(get_current_teacher)
):
    return _price_list((await _org(db, current_teacher)).profile)


@router.put("/price-list", response_model=PriceList, summary="Guardar la lista de precios")
async def save_price_list(
    data: PriceList, db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(manage)
):
    """No toca las cuotas de quienes ya están inscritos."""
    org = await _org(db, current_teacher)
    org.profile = {
        **(org.profile or {}),
        "price_list": [rule.model_dump() for rule in data.rules],
        "discount_reasons": data.discount_reasons,
    }
    await db.commit()
    return _price_list(org.profile)


@router.get("/class-start", summary="Fecha mínima de inicio de clases para una inscripción nueva")
async def get_class_start(
    db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(get_current_teacher)
):
    """Para quien inscribe aunque no administre gestiones. annual_fee es la matrícula general;
    days_off son los feriados y recesos."""
    year = (
        await class_start.open_year(db, current_teacher.organization_id)
        if current_teacher.organization_id is not None else None
    )
    settings = (year.settings or {}) if year else {}
    today = date.today()
    minimum = class_start.earliest(year, today)
    calendar = await load_calendar(db, current_teacher.organization_id)
    return {
        "minimum": minimum,
        "days_off": class_start.days_off(calendar, minimum, today),
        "annual_fee": float(settings.get("annual_fee_amount") or 0),
    }


@router.get("/pending-credits", summary="Créditos sin usar de la escuela")
async def pending_credits(db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(manage)):
    """Para avisar al cambiar la regla de licencias. Esos créditos se conservan."""
    org = await _org(db, current_teacher)
    credits, students = (await db.execute(
        select(func.coalesce(func.sum(Enrollment.credits), 0), func.count(func.distinct(Enrollment.student_id)))
        .join(Teacher, Teacher.id == Enrollment.teacher_id)
        .where(Teacher.organization_id == org.id, Enrollment.credits > 0)
    )).one()
    return {"credits": credits, "students": students}


@router.put("/profile", response_model=InstitutionProfile, summary="Editar el perfil")
async def update_profile(
    data: InstitutionProfileUpdate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(manage),
):
    org = await _org(db, current_teacher)
    changes = data.model_dump(exclude_unset=True)
    if changes.get("subject_durations") is not None:
        changes["subject_durations"] = {str(k): v for k, v in changes["subject_durations"].items()}
    if changes.get("subject_group_sizes") is not None:
        changes["subject_group_sizes"] = {str(k): v for k, v in changes["subject_group_sizes"].items()}
    for key in ("subject_label", "levels", "class_duration", "day_start", "day_end",
                "license_mode", "license_pays_teacher", "recovery_needs_approval", "subject_durations", "max_group_size", "subject_group_sizes", "palette", "work_days"):
        if key in changes and changes[key] is None:
            del changes[key]
    merged = {**institution.resolve(org.profile), **changes}
    if merged["day_start"] >= merged["day_end"]:
        raise HTTPException(status_code=422, detail="La hora de cierre debe ser posterior a la de apertura.")
    start, end = merged["break_start"], merged["break_end"]
    if (start is None) != (end is None) or (start and not merged["day_start"] <= start < end <= merged["day_end"]):
        raise HTTPException(status_code=422, detail="La pausa necesita inicio y fin dentro del horario de atención.")
    # Elegir solo los colores no cuenta como haber configurado la institución
    stamp = {} if set(changes) <= {"palette"} else {"institution_type": merged["institution_type"]}
    org.profile = {**(org.profile or {}), **stamp, **changes}
    await db.commit()
    await _tell_apps(db, org.id)
    return institution.resolve(org.profile)


@router.post("/apply-template", response_model=InstitutionProfile, summary="Cargar la plantilla de un tipo")
async def apply_template(
    data: ApplyTemplate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(manage),
):
    """Reemplaza nombre, niveles, duración y horario; las materias propias existentes se conservan."""
    template = institution.TEMPLATES.get(data.institution_type)
    if template is None:
        raise HTTPException(status_code=422, detail="Tipo de institución desconocido.")
    org = await _org(db, current_teacher)
    existing = await _own_subject_names(db, org.id)
    for name in template["subjects"]:
        if name.lower() not in existing:
            db.add(Instrument(name=name, organization_id=org.id, active=True))
    # La regla de licencias elegida a mano y las duraciones por materia se conservan
    kept = {
        key: value for key, value in (org.profile or {}).items()
        if key in ("hidden_subject_ids", "license_mode", "license_pays_teacher", "recovery_needs_approval", "subject_durations", "max_group_size", "subject_group_sizes", "logo",
                   "charges_monthly_fee", "charges_enrollment_fee", "offers_single_classes", "max_schedules", "palette",
                   "work_days", "recovery_needs_approval", "price_list", "discount_reasons")
    }
    org.profile = {
        **kept,
        "institution_type": data.institution_type,
        "template_license_mode": template["license_mode"],
    }
    await db.commit()
    await _tell_apps(db, org.id)
    return institution.resolve(org.profile)


class Logo(BaseModel):
    # data URL JPEG o PNG (el panel la achica antes de enviar); null lo quita
    data_url: str | None = Field(None, max_length=400_000, pattern=r"^data:image/(png|jpeg);base64,[A-Za-z0-9+/=]+$")


@router.get("/logo", summary="Logo de la escuela")
async def get_logo(db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(get_current_teacher)):
    org = await _org(db, current_teacher)
    return {"data_url": (org.profile or {}).get("logo")}


@router.put("/logo", summary="Cambiar el logo")
async def set_logo(data: Logo, db: AsyncSession = Depends(get_db), current_teacher: Teacher = Depends(manage)):
    org = await _org(db, current_teacher)
    profile = {key: value for key, value in (org.profile or {}).items() if key != "logo"}
    if data.data_url:
        profile["logo"] = data.data_url
    org.profile = profile
    await db.commit()
    return {"data_url": data.data_url}


@router.post("/subjects", response_model=InstrumentResponse, status_code=201, summary="Agregar una materia")
async def create_subject(
    data: SubjectCreate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(manage),
):
    org = await _org(db, current_teacher)
    visible = await institution.catalog(db, org.id)
    if data.name.lower() in {s.name.lower() for s in visible}:
        raise HTTPException(status_code=409, detail="Ya existe una materia con ese nombre.")
    # Una propia desactivada o una común oculta con ese nombre se recupera
    previous = (await db.execute(
        select(Instrument).where(
            func.lower(Instrument.name) == data.name.lower(), Instrument.organization_id == org.id
        )
    )).scalars().first()
    if previous is None and institution.resolve(org.profile)["institution_type"] == institution.MUSIC:
        previous = (await db.execute(
            select(Instrument).where(
                func.lower(Instrument.name) == data.name.lower(), Instrument.organization_id.is_(None)
            )
        )).scalars().first()
    if previous is not None:
        if previous.organization_id == org.id:
            previous.active = True
        hidden = [i for i in (org.profile or {}).get("hidden_subject_ids") or [] if i != previous.id]
        org.profile = {**(org.profile or {}), "hidden_subject_ids": hidden}
        await db.commit()
        await db.refresh(previous)
        return previous
    subject = Instrument(name=data.name, organization_id=org.id, active=True)
    db.add(subject)
    await db.commit()
    await db.refresh(subject)
    return subject


@router.patch("/subjects/{subject_id}", response_model=InstrumentResponse, summary="Renombrar una materia")
async def rename_subject(
    subject_id: int,
    data: SubjectCreate,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(manage),
):
    """
    Las propias cambian de nombre. Las comunes son de todas las escuelas: se crea una copia propia
    con el nombre nuevo, pasan a ella las inscripciones, profesores y salas de esta escuela y la común se oculta.
    """
    org = await _org(db, current_teacher)
    subject = await db.get(Instrument, subject_id)
    if subject is None or subject.organization_id not in (None, org.id):
        raise HTTPException(status_code=404, detail="Materia no encontrada.")
    if data.name == subject.name:
        return subject
    taken = {s.name.lower() for s in await institution.catalog(db, org.id) if s.id != subject_id}
    taken |= {name.lower() for name in (await db.execute(select(Instrument.name).where(
        Instrument.organization_id == org.id, Instrument.id != subject_id
    ))).scalars().all()}
    if data.name.lower() in taken:
        raise HTTPException(status_code=409, detail="Ya existe (o existió) una materia con ese nombre.")

    if subject.organization_id == org.id:
        subject.name = data.name
    else:
        old_id = subject.id
        subject = Instrument(name=data.name, organization_id=org.id, active=True)
        db.add(subject)
        await db.flush()
        teachers = select(Teacher.id).where(Teacher.organization_id == org.id)
        rooms = select(Room.id).join(Branch, Branch.id == Room.branch_id).where(Branch.organization_id == org.id)
        await db.execute(update(Enrollment)
                         .where(Enrollment.instrument_id == old_id, Enrollment.teacher_id.in_(teachers))
                         .values(instrument_id=subject.id).execution_options(synchronize_session=False))
        await db.execute(update(teacher_instruments)
                         .where(teacher_instruments.c.instrument_id == old_id,
                                teacher_instruments.c.teacher_id.in_(teachers))
                         .values(instrument_id=subject.id))
        await db.execute(update(room_instruments)
                         .where(room_instruments.c.instrument_id == old_id, room_instruments.c.room_id.in_(rooms))
                         .values(instrument_id=subject.id))
        profile = dict(org.profile or {})
        profile["hidden_subject_ids"] = [*(profile.get("hidden_subject_ids") or []), old_id]
        durations = dict(profile.get("subject_durations") or {})
        if str(old_id) in durations:
            durations[str(subject.id)] = durations.pop(str(old_id))
            profile["subject_durations"] = durations
        sizes = dict(profile.get("subject_group_sizes") or {})
        if str(old_id) in sizes:
            sizes[str(subject.id)] = sizes.pop(str(old_id))
            profile["subject_group_sizes"] = sizes
        org.profile = profile
    await db.commit()
    await db.refresh(subject)
    return subject


@router.delete("/subjects/{subject_id}", summary="Quitar una materia del catálogo")
async def remove_subject(
    subject_id: int,
    db: AsyncSession = Depends(get_db),
    current_teacher: Teacher = Depends(manage),
):
    """Las propias se desactivan y las comunes se ocultan; las inscripciones existentes no cambian."""
    org = await _org(db, current_teacher)
    subject = await db.get(Instrument, subject_id)
    if subject is None or subject.organization_id not in (None, org.id):
        raise HTTPException(status_code=404, detail="Materia no encontrada.")
    if subject.organization_id == org.id:
        subject.active = False
    else:
        hidden = list((org.profile or {}).get("hidden_subject_ids") or [])
        if subject_id not in hidden:
            hidden.append(subject_id)
        org.profile = {**(org.profile or {}), "hidden_subject_ids": hidden}
    await db.commit()
    return {"removed": True, "subject_id": subject_id}
