"""
Perfil de la institución: cómo llama a sus materias, qué niveles usa, cuánto dura una clase
y en qué horario atiende. Sin perfil guardado se comporta como una escuela de música.

Catálogo de materias (tabla instruments): las filas sin organización son el catálogo de música,
visible para las escuelas de música; cada escuela puede sumar las suyas y ocultar las comunes.
"""
from calendar import monthrange
from datetime import date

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

DEFAULT_GROUP_SIZE = 4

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
        "recovery_needs_approval": stored.get("recovery_needs_approval", True),
        "subject_durations": dict(stored.get("subject_durations") or {}),
        # Alumnos por grupo: el de la escuela, y las materias que difieren
        "max_group_size": int(stored.get("max_group_size") or DEFAULT_GROUP_SIZE),
        "subject_group_sizes": dict(stored.get("subject_group_sizes") or {}),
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


def branch_blocks(hours) -> list[tuple[str, str, str]]:
    """(día, desde, hasta) en que abre una sucursal, a partir de sus filas de branch_hours."""
    blocks = []
    for row in sorted(hours, key=lambda r: WEEK.index(r.day_of_week)):
        if row.is_closed:
            continue
        for start, end in ((row.morning_open, row.morning_close), (row.afternoon_open, row.afternoon_close)):
            if start and end and start < end:
                blocks.append((row.day_of_week, f"{start:%H:%M}", f"{end:%H:%M}"))
    return blocks


def intersect_blocks(available, opening) -> list[tuple[str, str, str]]:
    """Lo disponible del profesor que cae dentro del horario en que la sucursal está abierta."""
    result = []
    for day, start, end in available:
        for open_day, opens, closes in opening:
            if day == open_day and max(start, opens) < min(end, closes):
                result.append((day, max(start, opens), min(end, closes)))
    return sorted(result, key=lambda b: (WEEK.index(b[0]), b[1]))


def general_hours(blocks) -> dict:
    """Horario general de la escuela a partir de lo que abren sus sucursales."""
    merged: list[list[str]] = []
    for start, end in sorted((start, end) for _, start, end in blocks):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    # Solo hay pausa si a esa hora no atiende ninguna sucursal ningún día
    pause = (merged[0][1], merged[1][0]) if len(merged) == 2 else (None, None)
    return {
        "work_days": [d for d in WEEK if any(b[0] == d for b in blocks)],
        "day_start": merged[0][0], "day_end": merged[-1][1],
        "break_start": pause[0], "break_end": pause[1],
    }


async def apply_branch_hours(db: AsyncSession, organization_id: int) -> None:
    """
    Las sucursales son la fuente de los horarios. A las que no tengan se les copia el general,
    y el general (que usa el calendario del móvil) se recalcula desde ellas. No hace commit.
    """
    from datetime import time

    from app.models.branch import Branch
    from app.models.branch_hours import BranchHours

    org = await db.get(Organization, organization_id)
    branch_ids = (await db.execute(
        select(Branch.id).where(Branch.organization_id == organization_id, Branch.active == True)  # noqa: E712
    )).scalars().all()
    rows = (await db.execute(select(BranchHours).where(BranchHours.branch_id.in_(branch_ids)))).scalars().all()

    missing = [b for b in branch_ids if not any(r.branch_id == b for r in rows)]
    if missing:
        previous: dict[str, list] = {}
        for day, start, end in opening_blocks(resolve(org.profile)):
            previous.setdefault(day, []).append((time.fromisoformat(start), time.fromisoformat(end)))
        for branch_id in missing:
            for day in WEEK:
                turns = previous.get(day, [])
                # Un solo turno que empieza después del mediodía va en la tarde
                if len(turns) == 1 and turns[0][0].hour >= 12:
                    turns = [(None, None), turns[0]]
                (mo, mc), (ao, ac) = (turns + [(None, None), (None, None)])[:2]
                row = BranchHours(branch_id=branch_id, day_of_week=day, morning_open=mo, morning_close=mc,
                                  afternoon_open=ao, afternoon_close=ac, is_closed=day not in previous)
                db.add(row)
                rows = [*rows, row]

    blocks = [block for b in branch_ids for block in branch_blocks([r for r in rows if r.branch_id == b])]
    if blocks:
        org.profile = {**(org.profile or {}), **general_hours(blocks)}


DAY_NAMES = dict(zip(WEEK, ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")))


def outside_hours(blocks, day: str, start: str, duration: int) -> str | None:
    """Por qué la clase queda fuera de esos bloques, o None si entra entera."""
    turns: list[list[str]] = []
    for opens, closes in sorted((o, c) for d, o, c in blocks if d == day):
        if turns and opens <= turns[-1][1]:
            turns[-1][1] = max(turns[-1][1], closes)
        else:
            turns.append([opens, closes])
    if not turns:
        return f"el {DAY_NAMES.get(day, day)} está cerrado"
    hour, minute = int(start[:2]), int(start[3:5])
    total = hour * 60 + minute + duration
    end = f"{total // 60:02d}:{total % 60:02d}"
    if any(opens <= start[:5] and end <= closes for opens, closes in turns):
        return None
    return f"el {DAY_NAMES.get(day, day)} atiende de " + " y de ".join(f"{o} a {c}" for o, c in turns)


async def hours_warning(db: AsyncSession, organization_id: int | None, day: str, start: str, duration: int,
                        branch_id: int | None = None) -> str | None:
    """Aviso (no bloquea) si la clase cae fuera del horario de la sucursal, o de todas si no se eligió."""
    from app.models.branch import Branch
    from app.models.branch_hours import BranchHours

    org = await db.get(Organization, organization_id) if organization_id is not None else None
    if org is None:
        return None
    branches = (await db.execute(
        select(Branch.id, Branch.name).where(Branch.organization_id == organization_id,
                                             Branch.active == True)  # noqa: E712
    )).all()
    chosen = [b for b in branches if b[0] == branch_id] or branches
    rows = (await db.execute(
        select(BranchHours).where(BranchHours.branch_id.in_([b[0] for b in chosen]))
    )).scalars().all()
    # Sin horarios cargados en ningún lado no hay contra qué comparar
    general = opening_blocks(resolve(org.profile)) if "day_start" in (org.profile or {}) else []
    blocks = []
    for bid, _ in chosen:
        own = [r for r in rows if r.branch_id == bid]
        blocks += branch_blocks(own) if own else general
    if not chosen:
        blocks = general
    if not blocks and not rows:
        return None
    reason = outside_hours(blocks, day, start, duration)
    if not reason:
        return None
    where = f" de {chosen[0][1]}" if len(chosen) == 1 and len(branches) > 1 else ""
    return f"Fuera del horario de atención{where}: {reason}."


def end_of_month(day: date) -> date:
    return day.replace(day=monthrange(day.year, day.month)[1])


async def event_warning(db: AsyncSession, organization_id: int | None, day: str, start: str, duration: int,
                        teacher_id: int, room_id: int | None = None, from_date=None) -> str | None:
    """
    Aviso si un evento que viene ocupa ese día de semana y hora, con la sala o el profesor.
    Con fecha de inicio de clases solo se miran los eventos del mes que arranca ahí.
    """
    from datetime import date

    from sqlalchemy.orm import selectinload

    from app.models.event import Event

    if organization_id is None:
        return None
    events = (await db.execute(
        select(Event).options(selectinload(Event.teachers))
        .where(Event.organization_id == organization_id, Event.date >= (from_date or date.today()),
               *([Event.date <= end_of_month(from_date)] if from_date else []))
        .order_by(Event.date)
    )).scalars().all()
    begin = int(start[:2]) * 60 + int(start[3:5])
    for event in events:
        at = event.time_start.hour * 60 + event.time_start.minute
        if WEEK[event.date.weekday()] != day or not (begin < at + event.duration and at < begin + duration):
            continue
        room = room_id is not None and event.room_id == room_id
        if room or any(t.id == teacher_id for t in event.teachers):
            what = "la sala" if room else "al profesor"
            return f"El {event.date:%d/%m} el evento «{event.title}» ocupa {what} a esa hora."
    return None


def duration_for(profile: dict, instrument_id: int | None) -> int:
    """Minutos de una clase de esa materia."""
    return int(profile["subject_durations"].get(str(instrument_id)) or profile["class_duration"])


def group_size_for(profile: dict, instrument_id: int | None) -> int:
    """Cuántos alumnos admite un grupo de esa materia."""
    return int(profile["subject_group_sizes"].get(str(instrument_id)) or profile["max_group_size"])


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
