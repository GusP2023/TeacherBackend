"""
Perfil de la institución: cómo llama a sus materias, qué niveles usa, cuánto dura una clase
y en qué horario atiende. Sin perfil guardado se comporta como una escuela de música.

Catálogo de materias (tabla instruments): las filas sin organización son el catálogo de música,
visible para las escuelas de música; cada escuela puede sumar las suyas y ocultar las comunes.
"""
from fastapi import HTTPException
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.instrument import Instrument
from app.models.organization import Organization

MUSIC = "music"
DEFAULT_MAX_SCHEDULES = 2
PALETTES = ("oro", "azul")
WEEK = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
DEFAULT_WORK_DAYS = WEEK[:6]


def _template(label, subjects, levels, duration, start, end, break_start=None, break_end=None, name="",
              license_mode="recovery"):
    return {
        "name": name, "subject_label": label, "subjects": subjects, "levels": levels,
        "class_duration": duration, "day_start": start, "day_end": end,
        "break_start": break_start, "break_end": break_end, "license_mode": license_mode,
    }


TEMPLATES: dict[str, dict] = {
    MUSIC: _template(
        "Instrumento", [], ["Elemental"] + [f"Nivel{n}" for n in range(1, 9)],
        45, "08:30", "19:45", "13:45", "14:30", name="Música",
    ),
    "languages": _template(
        "Idioma", ["Inglés", "Francés", "Portugués", "Alemán", "Italiano", "Quechua", "Aymara"],
        ["A1", "A2", "B1", "B2", "C1", "C2"], 60, "08:00", "21:00", name="Idiomas",
    ),
    "tutoring": _template(
        "Materia", ["Matemáticas", "Lenguaje", "Física", "Química", "Biología", "Inglés"],
        ["Primaria", "Secundaria"], 60, "08:00", "19:00", "12:30", "14:00", name="Apoyo escolar",
    ),
    "preuniversity": _template(
        "Materia", ["Matemáticas", "Física", "Química", "Biología", "Lenguaje"],
        ["Nivelación", "Intensivo", "Repaso"], 90, "08:00", "20:00", "12:30", "14:00", name="Preuniversitario",
    ),
    "arts": _template(
        "Disciplina", ["Ballet", "Danza moderna", "Folklore", "Teatro", "Pintura", "Dibujo"],
        ["Inicial", "Intermedio", "Avanzado"], 60, "09:00", "20:00", "13:00", "14:30", name="Danza y arte",
    ),
    "sports": _template(
        "Disciplina", ["Fútbol", "Básquet", "Natación", "Taekwondo", "Ajedrez"],
        ["Iniciación", "Intermedio", "Competitivo"], 60, "07:00", "21:00", name="Deportes", license_mode="none",
    ),
    "generic": _template(
        "Materia", [], ["Inicial", "Intermedio", "Avanzado"], 60, "08:00", "20:00", name="Otra institución",
    ),
}

# recovery: la licencia da un crédito · record: solo queda anotada · none: no hay licencias
LICENSE_MODES = ("recovery", "record", "none")

PROFILE_KEYS = (
    "subject_label", "levels", "class_duration", "day_start", "day_end", "break_start", "break_end",
)


def resolve(stored: dict | None) -> dict:
    """Perfil completo: la plantilla del tipo elegido pisada por lo que la escuela cambió."""
    stored = stored or {}
    kind = stored.get("institution_type") if stored.get("institution_type") in TEMPLATES else MUSIC
    profile = {key: TEMPLATES[kind][key] for key in PROFILE_KEYS}
    profile.update({key: stored[key] for key in PROFILE_KEYS if key in stored})
    return {
        "institution_type": kind,
        **profile,
        "hidden_subject_ids": list(stored.get("hidden_subject_ids") or []),
        # Lo elegido a mano manda sobre la plantilla; las escuelas anteriores siguen con recuperación
        "license_mode": stored.get("license_mode") or stored.get("template_license_mode") or "recovery",
        "license_pays_teacher": bool(stored.get("license_pays_teacher")),
        "subject_durations": dict(stored.get("subject_durations") or {}),
        # Qué se cobra y cuántos horarios admite cada inscripción
        "charges_monthly_fee": stored.get("charges_monthly_fee", True),
        "charges_enrollment_fee": stored.get("charges_enrollment_fee", True),
        "offers_single_classes": stored.get("offers_single_classes", True),
        "max_schedules": int(stored.get("max_schedules") or DEFAULT_MAX_SCHEDULES),
        "palette": stored.get("palette") if stored.get("palette") in PALETTES else "oro",
        "work_days": [d for d in WEEK if d in (stored.get("work_days") or DEFAULT_WORK_DAYS)],
        "configured": "institution_type" in stored,
    }


async def get_profile(db: AsyncSession, organization_id: int | None) -> dict:
    org = await db.get(Organization, organization_id) if organization_id is not None else None
    return resolve(org.profile if org else None)


def opening_blocks(profile: dict) -> list[tuple[str, str, str]]:
    """(día, desde, hasta) en que atiende la institución, sin la pausa."""
    hours = [(profile["day_start"], profile["day_end"])]
    if profile["break_start"] and profile["break_end"]:
        hours = [(profile["day_start"], profile["break_start"]), (profile["break_end"], profile["day_end"])]
    return [(day, start, end) for day in profile["work_days"] for start, end in hours if start < end]


def duration_for(profile: dict, instrument_id: int | None) -> int:
    """Minutos de una clase de esa materia."""
    return int(profile["subject_durations"].get(str(instrument_id)) or profile["class_duration"])


async def enrollment_duration(db: AsyncSession, enrollment) -> int:
    """Minutos de una clase de esa inscripción: su horario activo, o la materia, o la escuela."""
    from app.models.schedule import Schedule
    from app.models.teacher import Teacher

    scheduled = (await db.execute(
        select(func.max(Schedule.duration)).where(
            Schedule.enrollment_id == enrollment.id, Schedule.active == True  # noqa: E712
        )
    )).scalar_one_or_none()
    if scheduled:
        return scheduled
    org_id = (await db.execute(
        select(Teacher.organization_id).where(Teacher.id == enrollment.teacher_id)
    )).scalar_one_or_none()
    return duration_for(await get_profile(db, org_id), enrollment.instrument_id)


async def catalog(db: AsyncSession, organization_id: int | None, include_inactive: bool = False) -> list[Instrument]:
    """Las materias que la escuela ofrece."""
    profile = await get_profile(db, organization_id)
    scopes = []
    if profile["institution_type"] == MUSIC:
        scopes.append(Instrument.organization_id.is_(None))
    if organization_id is not None:
        scopes.append(Instrument.organization_id == organization_id)
    if not scopes:
        return []
    query = select(Instrument).where(or_(*scopes)).order_by(Instrument.name)
    if not include_inactive:
        query = query.where(Instrument.active == True)  # noqa: E712
    hidden = set(profile["hidden_subject_ids"])
    return [s for s in (await db.execute(query)).scalars().all() if include_inactive or s.id not in hidden]


async def sync_payload(db: AsyncSession, organization_id: int | None) -> tuple[dict, list[Instrument]]:
    """
    Perfil y materias para el móvil. Incluye las ocultas, inactivas y de otro tipo que todavía
    usan inscripciones de la escuela, para que no queden sin nombre.
    """
    from app.models.enrollment import Enrollment
    from app.models.teacher import Teacher

    subjects = {s.id: s for s in await catalog(db, organization_id)}
    if organization_id is not None:
        used = (await db.execute(
            select(Instrument).where(Instrument.id.in_(
                select(Enrollment.instrument_id)
                .join(Teacher, Teacher.id == Enrollment.teacher_id)
                .where(Teacher.organization_id == organization_id)
            ))
        )).scalars().all()
        for subject in used:
            subjects.setdefault(subject.id, subject)
    return await get_profile(db, organization_id), sorted(subjects.values(), key=lambda s: s.name)


async def ensure_subjects_usable(db: AsyncSession, organization_id: int | None, subject_ids: list[int]) -> None:
    """Rechaza materias propias de otra escuela."""
    if not subject_ids:
        return
    foreign = (await db.execute(
        select(Instrument.id).where(
            Instrument.id.in_(subject_ids),
            Instrument.organization_id.is_not(None),
            Instrument.organization_id != (organization_id or 0),
        )
    )).scalars().all()
    if foreign:
        raise HTTPException(status_code=400, detail=f"Materias no encontradas: {sorted(foreign)}")
