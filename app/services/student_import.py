"""
Carga de alumnos con su inscripción desde una planilla (una fila = una inscripción).

Reutiliza el alta normal (alumno, inscripción, horarios, clases). Esas funciones hacen commit por
dentro, así que cada fila corre en una sesión cuyos commit son puntos de guardado: si algo falla,
la fila entera se deshace. La vista previa es la misma carga, deshecha al final.
"""
import logging
import re
import unicodedata
from contextlib import asynccontextmanager
from datetime import date, time
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import func, insert, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import generate_temporary_password, get_password_hash
from app.crud import enrollment as enrollment_crud
from app.crud import schedule as schedule_crud
from app.crud import student as student_crud
from app.models.academic import AcademicYear
from app.models.billing_period import BillingPeriod, BillingPeriodStatus
from app.models.branch import Branch
from app.models.class_model import Class
from app.models.enrollment import Enrollment
from app.models.fee_discount import DiscountType, FeeDiscount
from app.models.instrument import Instrument
from app.models.organization import Organization
from app.models.room import Room
from app.models.student import Student
from app.models.teacher import Teacher, teacher_instruments
from app.schemas.enrollment import EnrollmentCreate
from app.schemas.schedule import ScheduleCreate
from app.schemas.student import StudentCreate
from app.services import class_start, institution, schedule_rules, subscriptions
from app.services.enrollment_change import has_rooms

logger = logging.getLogger(__name__)

MONTHS = ["enero", "febrero", "marzo", "abril", "mayo", "junio",
          "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre"]
DAYS = {"lunes": "monday", "martes": "tuesday", "miercoles": "wednesday", "jueves": "thursday",
        "viernes": "friday", "sabado": "saturday", "domingo": "sunday"}


class RowError(Exception):
    """Motivo, para mostrar tal cual, por el que una fila no se carga."""


def normalize(text: str) -> str:
    plain = unicodedata.normalize("NFD", text or "")
    return " ".join("".join(c for c in plain if not unicodedata.combining(c)).lower().split())


# ── Lectura de celdas ────────────────────────────────────────────────────────

def parse_day(text: str) -> str:
    key = normalize(text).rstrip(".")
    for name, value in DAYS.items():
        if key == name or (len(key) >= 3 and name.startswith(key)):
            return value
    raise RowError(f"Día no reconocido: «{text}».")


def parse_time(text: str) -> time:
    match = re.fullmatch(r"(\d{1,2})(?:[:.h](\d{2}))?(?::\d{2})?\s*([ap])?\.?\s*(?:m\.?)?", normalize(text))
    if match:
        hour, minute, half = int(match[1]), int(match[2] or 0), match[3]
        if half:
            hour = hour % 12 + (12 if half == "p" else 0)
        if hour < 24 and minute < 60:
            return time(hour, minute)
    raise RowError(f"Hora no reconocida: «{text}» (ejemplo: 16:00).")


def parse_slots(days_text: str, time_text: str, work_days: list[str]) -> list[tuple[str, time]]:
    """«lunes, miércoles», «lunes a viernes» o «todos»; un día puede llevar su hora: «viernes 17:00»."""
    week = list(DAYS.values())
    general = parse_time(time_text) if time_text else None
    found: dict[str, time | None] = {}
    text = re.sub(r"\s+a\s+las?\s+(?=\d)", " ", normalize(days_text))
    for token in re.split(r"[,;/]|\sy\s", text):
        token = token.strip(". ")
        if not token:
            continue
        match = re.fullmatch(r"(\D*?)\s*(\d.*)?", token)
        name, own = match[1].strip(), match[2]
        at = parse_time(own) if own else general
        if at is None:
            raise RowError(f"Falta la hora de «{token}»: completá «Hora».")
        if name in ("todos", "todos los dias"):
            days = [d for d in week if d in work_days]
        elif " a " in name:
            first, last = (week.index(parse_day(part)) for part in name.split(" a ", 1))
            if first > last:
                raise RowError(f"Días: «{name}» está al revés.")
            days = week[first:last + 1]
        else:
            days = [parse_day(name)]
        for day in days:
            found[day] = at  # el último gana: «todos, viernes 17:00»
    if not found:
        raise RowError("Falta «Días».")
    return sorted(found.items(), key=lambda item: week.index(item[0]))


def parse_date(text: str, label: str, month_only: bool = False) -> date:
    """dd/mm/aaaa o aaaa-mm-dd; con month_only también mm/aaaa."""
    value = text.strip()
    local = re.fullmatch(r"(\d{1,2})[/-](\d{1,2})[/-](\d{4})", value)
    iso = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", value)
    short = re.fullmatch(r"(\d{1,2})[/-](\d{4})", value) if month_only else None
    try:
        if local:
            return date(int(local[3]), int(local[2]), int(local[1]))
        if iso:
            return date(int(iso[1]), int(iso[2]), int(iso[3]))
        if short:
            return date(int(short[2]), int(short[1]), 1)
    except ValueError:
        pass
    raise RowError(f"{label}: fecha inválida «{text}» (usá día/mes/año).")


def parse_amount(text: str, label: str) -> Decimal:
    value = normalize(text).replace("bs", "").strip(". ").replace(" ", "")
    if "," in value:
        value = value.replace(".", "").replace(",", ".")
    try:
        amount = Decimal(value)
    except InvalidOperation:
        raise RowError(f"{label}: monto inválido «{text}».")
    if not 0 <= amount <= 1_000_000:
        raise RowError(f"{label}: monto inválido «{text}».")
    return amount.quantize(Decimal("0.01"))


def parse_debts(text: str, first: tuple[int, int]) -> list[tuple[int, int]]:
    """«enero, febrero» o «11/2026». Sin año: la última vez que pasó ese mes antes del primer cobro."""
    found: set[tuple[int, int]] = set()
    for token in re.split(r"[,;]|\sy\s", normalize(text)):
        token = token.strip(". ")
        if not token:
            continue
        match = re.fullmatch(r"([a-z]+|\d{1,2})(?:\s*(?:/|-|de\s|\s)\s*(\d{4}))?", token)
        month = 0
        if match:
            name = match[1]
            if name.isdigit():
                month = int(name)
            elif len(name) >= 3:
                month = next((i + 1 for i, m in enumerate(MONTHS) if m.startswith(name)), 0)
                if name == "setiembre":
                    month = 9
        if not 1 <= month <= 12:
            raise RowError(f"Meses que debe: no se entiende «{token}».")
        year = int(match[2]) if match[2] else (first[0] if month < first[1] else first[0] - 1)
        if (year, month) >= first:
            raise RowError(f"Meses que debe: {MONTHS[month - 1]} {year} todavía no está atrasado.")
        if year < first[0] - 3:
            raise RowError(f"Meses que debe: {year} es demasiado antiguo.")
        found.add((year, month))
    return sorted(found)


def months_between(start: tuple[int, int], end: tuple[int, int]) -> list[tuple[int, int]]:
    """Meses desde start hasta antes de end."""
    a, b = (year * 12 + month - 1 for year, month in (start, end))
    return [(n // 12, n % 12 + 1) for n in range(a, b)]


def find_price(rules: list[dict], instrument_id: int, level: str, class_format: str) -> dict | None:
    """Misma regla que el panel: más campos definidos; empate: materia, nivel, modalidad."""
    best, best_score = None, -1
    for rule in rules:
        target = (rule.get("instrument_id"), rule.get("level"), rule.get("format"))
        if any(t is not None and t != v for t, v in zip(target, (instrument_id, level, class_format))):
            continue
        subject, lvl, fmt = (int(t is not None) for t in target)
        score = (subject + lvl + fmt) * 8 + subject * 4 + lvl * 2 + fmt
        if score > best_score:
            best, best_score = rule, score
    return best


# ── Altas que la planilla puede necesitar (dentro de la transacción de la fila) ──

async def _subject(db, org: Organization, name: str, found: dict) -> Instrument:
    hidden = set((org.profile or {}).get("hidden_subject_ids") or [])
    rows = (await db.execute(
        select(Instrument).where((Instrument.organization_id == org.id) | Instrument.organization_id.is_(None))
    )).scalars().all()
    same = [i for i in rows if normalize(i.name) == normalize(name) and i.id not in hidden]
    same.sort(key=lambda i: i.organization_id is None)
    if same:
        if not same[0].active:
            raise RowError(f"La materia «{same[0].name}» está desactivada.")
        return same[0]
    subject = Instrument(name=name, organization_id=org.id, active=True)
    db.add(subject)
    await db.flush()
    found["new_subjects"].append(name)
    return subject


async def _level(db, org: Organization, text: str, found: dict) -> str:
    levels = institution.resolve(org.profile)["levels"]
    if not text:
        return levels[0]
    for level in levels:
        if normalize(level) == normalize(text):
            return level
    if len(text) > 50 or len(levels) >= 30:
        raise RowError(f"No se puede agregar el nivel «{text}».")
    org.profile = {**(org.profile or {}), "levels": [*levels, text]}
    await db.flush()
    found["new_levels"].append(text)
    return text


async def _teacher(db, org_id: int, name: str, subject: Instrument, emails: dict, preview: bool, found: dict) -> Teacher:
    staff = (await db.execute(
        select(Teacher).where(Teacher.organization_id == org_id, Teacher.active.is_(True))
    )).scalars().all()
    same = [t for t in staff if normalize(t.name) == normalize(name)]
    instructors = [t for t in same if t.is_instructor]
    if len(instructors) > 1:
        raise RowError(f"Hay más de un profesor llamado «{name}».")
    if same and not instructors:
        raise RowError(f"«{name}» es parte del personal pero no da clases.")
    if instructors:
        teacher = instructors[0]
    else:
        key = normalize(name)
        email = (emails.get(key) or "").strip().lower()
        if not email:
            if not preview:
                raise RowError(f"Falta el correo del profesor nuevo «{name}».")
            email = f"{key.replace(' ', '.')}@pendiente.invalid"
        elif not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
            raise RowError(f"Correo inválido para «{name}».")
        taken = (await db.execute(select(Teacher.id).where(func.lower(Teacher.email) == email))).first()
        if taken:
            raise RowError(f"Ya existe una cuenta con el correo {email}.")
        await subscriptions.ensure_can_add_staff(db, org_id)
        password = generate_temporary_password()
        teacher = Teacher(
            name=name, email=email, password_hash=get_password_hash(password), organization_id=org_id,
            role="teacher", active=True, is_instructor=True, must_change_password=True, is_superadmin=False,
        )
        db.add(teacher)
        await db.flush()
        found["new_teachers"].append({"key": key, "name": name})
        found["credentials"].append({"teacher": teacher, "password": password})
    has = (await db.execute(select(teacher_instruments.c.instrument_id).where(
        teacher_instruments.c.teacher_id == teacher.id, teacher_instruments.c.instrument_id == subject.id,
    ))).first()
    if not has:
        await db.execute(insert(teacher_instruments).values(teacher_id=teacher.id, instrument_id=subject.id))
    return teacher


async def _room(db, org_id: int, branch_name: str, room_name: str, found: dict) -> int | None:
    if not room_name:
        if await has_rooms(db, org_id):
            raise RowError("Completá la sala: cada horario necesita una.")
        return None
    branches = (await db.execute(select(Branch).where(Branch.organization_id == org_id))).scalars().all()
    branch = None
    if branch_name:
        branch = next((b for b in branches if normalize(b.name) == normalize(branch_name)), None)
        if branch is None:
            raise RowError(f"No existe la sucursal «{branch_name}».")
    elif len(branches) == 1:
        branch = branches[0]
    rooms = (await db.execute(
        select(Room).where(Room.organization_id == org_id, Room.active.is_(True))
    )).scalars().all()
    same = [r for r in rooms if normalize(r.name) == normalize(room_name) and (branch is None or r.branch_id == branch.id)]
    if len(same) > 1:
        raise RowError(f"Hay varias salas «{room_name}»: completá la sucursal.")
    if same:
        return same[0].id
    if branch is None:
        raise RowError(f"Para crear la sala «{room_name}» completá la sucursal (y creala antes si no existe).")
    room = Room(name=room_name, branch_id=branch.id, organization_id=org_id)
    db.add(room)
    await db.flush()
    found["new_rooms"].append(f"{room_name} ({branch.name})")
    return room.id


# ── Una fila ─────────────────────────────────────────────────────────────────

async def _row(db, org_id: int, row: dict, emails: dict, preview: bool, today: date, found: dict) -> dict:
    cell = {key: str(value or "").strip() for key, value in row.items()}
    get = lambda key: cell.get(key, "")  # noqa: E731
    for key, label in (("student", "Alumno"), ("subject", "Materia"), ("teacher", "Profesor"),
                       ("days", "Días"),
                       ("start", "Inicio de clases con este horario")):
        if not get(key):
            raise RowError(f"Falta «{label}».")
    if max(len(get("student")), len(get("subject")), len(get("teacher")), len(get("room"))) > 100:
        raise RowError("Hay un texto demasiado largo.")

    kind = normalize(get("format"))
    if kind not in ("", "individual", "grupal", "grupo"):
        raise RowError(f"Modalidad no reconocida: «{get('format')}».")
    class_format = "group" if kind.startswith("grup") else "individual"

    notes: list[str] = []
    minimum = class_start.earliest(await class_start.open_year(db, org_id), today)
    start = parse_date(get("start"), "Inicio de clases")
    if start < minimum:
        raise RowError(
            f"Inicio de clases: no puede ser anterior al {minimum:%d/%m/%Y}. La antigüedad va en «Alumno desde»."
        )
    # El primer cobro es el de este mes, o el del mes de inicio si todavía no llegó
    billed_from = max(start, today)
    birthdate = parse_date(get("birthdate"), "Nacimiento") if get("birthdate") else None
    member_since = parse_date(get("member_since"), "Alumno desde", month_only=True) if get("member_since") else None
    if any(d and d > today for d in (birthdate, member_since)):
        raise RowError("Nacimiento y «alumno desde» no pueden ser fechas futuras.")

    org = await db.get(Organization, org_id)
    slots = parse_slots(get("days"), get("time"), institution.resolve(org.profile).get("work_days") or list(DAYS.values())[:6])
    subject = await _subject(db, org, get("subject"), found)
    level = await _level(db, org, get("level"), found)
    teacher = await _teacher(db, org_id, get("teacher"), subject, emails, preview, found)
    room_id = await _room(db, org_id, get("branch"), get("room"), found)
    profile = institution.resolve(org.profile)

    # Precios: lo escrito manda; vacío toma la lista y, para la matrícula, el monto general de la gestión
    rule = find_price((org.profile or {}).get("price_list") or [], subject.id, level, class_format)
    years = (await db.execute(select(AcademicYear).where(AcademicYear.organization_id == org_id))).scalars().all()
    year = next((y for y in years if y.start_date <= start <= y.end_date),
                next((y for y in years if str(getattr(y.status, "value", y.status)) == "open"), None))
    general = Decimal(str((year.settings or {}).get("annual_fee_amount") or 0)) if year else Decimal(0)
    fee = Decimal(0)
    if profile["charges_monthly_fee"]:
        fee = parse_amount(get("fee"), "Cuota") if get("fee") else Decimal(str(rule["monthly_fee"] if rule else 0))
        if fee == 0:
            notes.append("Sin cuota mensual.")
    signup = Decimal(0)
    if profile["charges_enrollment_fee"]:
        signup = (parse_amount(get("enrollment_fee"), "Matrícula") if get("enrollment_fee")
                  else Decimal(str(rule["enrollment_fee"])) if rule else general)

    first = (billed_from.year, billed_from.month)
    debts = parse_debts(get("debts"), first) if get("debts") else []
    if debts and fee == 0:
        raise RowError("Debe meses pero no tiene cuota: completá «Cuota» o la lista de precios.")

    discount = None
    if get("discount"):
        if fee == 0:
            raise RowError("Tiene descuento pero no tiene cuota.")
        percent = get("discount").endswith("%")
        value = parse_amount(get("discount").rstrip("% "), "Descuento")
        if value <= 0 or (percent and value > 100):
            raise RowError(f"Descuento inválido: «{get('discount')}».")
        if not get("reason"):
            raise RowError("El descuento necesita un motivo.")
        duration = normalize(get("discount_duration"))
        if duration not in ("", "siempre", "regular", "todos", "unico", "una vez"):
            raise RowError("Duración del descuento: escribí «único» o «siempre».")
        discount = (percent, value, duration in ("unico", "una vez"))

    # Alumno: si ya existe con ese nombre se le agrega la inscripción
    everyone = (await db.execute(
        select(Student).join(Teacher, Teacher.id == Student.teacher_id).where(Teacher.organization_id == org_id)
    )).scalars().all()
    same = [s for s in everyone if normalize(s.name) == normalize(get("student"))]
    if len(same) > 1:
        raise RowError("Hay varios alumnos con ese nombre: inscribilo desde «Alumnos».")
    if same:
        student = same[0]
        if birthdate and student.birthdate and birthdate != student.birthdate:
            raise RowError("Ya hay un alumno con ese nombre y otra fecha de nacimiento.")
        exists = (await db.execute(select(Enrollment.id).where(
            Enrollment.student_id == student.id, Enrollment.instrument_id == subject.id))).first()
        if exists:
            raise RowError(f"Ya está inscrito en {subject.name}.")
        notes.append("Alumno ya cargado: se agrega la inscripción.")
    else:
        student = await student_crud.create(db, StudentCreate(
            name=get("student"), phone=get("phone") or None, email=get("email") or None, birthdate=birthdate,
            tutor_name=get("tutor") or None, notes=get("notes") or None, teacher_id=teacher.id,
        ))
    if member_since and not student.member_since:
        student.member_since = member_since
        await db.commit()

    created = await enrollment_crud.create(db, EnrollmentCreate(
        student_id=student.id, instrument_id=subject.id, teacher_id=teacher.id, level=level,
        format=class_format, enrolled_date=start, base_monthly_fee=fee, enrollment_fee=signup,
    ))
    enrollment = (await db.execute(select(Enrollment).where(Enrollment.id == created.id))).scalar_one()
    durations = profile["subject_durations"]
    for day, at in slots:
        data = ScheduleCreate(
            enrollment_id=enrollment.id, teacher_id=teacher.id, day=day, time=at, valid_from=start,
            duration=durations.get(str(subject.id)) or profile["class_duration"], room_id=room_id,
        )
        await schedule_rules.ensure_can_add(db, enrollment, data)
        await schedule_crud.create(db, data)

    charges: list[str] = []

    def charge(kind: str, amount: Decimal, off: Decimal, due: date, period: tuple[int, int] | None = None) -> None:
        db.add(BillingPeriod(
            enrollment_id=enrollment.id, charge_type=kind, base_amount=amount, discount_applied=off,
            final_amount=amount - off, status=BillingPeriodStatus.PENDING, due_date=due,
            period_year=period[0] if period else None, period_month=period[1] if period else None,
        ))

    if signup > 0:
        charge("matricula", signup, Decimal(0), max(today, start))
        charges.append(f"Matrícula Bs {signup}")
    # Con inicio pasado, las cuotas salen desde el mes de inicio como si ya hubiera estado en la aplicación
    started = (start.year, start.month)
    past = months_between(started, first)
    off = Decimal(0)
    if discount:
        percent, value, once = discount
        off = min((fee * value / 100 if percent else value).quantize(Decimal("0.01"), ROUND_HALF_UP), fee)
        db.add(FeeDiscount(
            enrollment_id=enrollment.id, discount_type=DiscountType.PERCENTAGE if percent else DiscountType.FIXED,
            discount_value=value, valid_from_year=started[0], valid_from_month=started[1],
            valid_until_year=started[0] if once else None, valid_until_month=started[1] if once else None,
            reason=get("reason")[:255], active=True,
        ))
    once = bool(discount and discount[2])
    if fee > 0:
        for index, (y, m) in enumerate(past):
            charge("cuota", fee, off if index == 0 or not once else Decimal(0), max(date(y, m, 5), start), (y, m))
        if past:
            months = ", ".join(MONTHS[m - 1] for _, m in past)
            charges.append(f"Cuotas pendientes desde el inicio: {months}")
        current_off = Decimal(0) if once and past else off
        charge("cuota", fee, current_off, billed_from, first)
        charges.append(f"Cuota {MONTHS[first[1] - 1]} Bs {fee - current_off}")
    # Los meses que ya salen por la fecha de inicio no se repiten
    debts = [d for d in debts if d not in past]
    for year_owed, month_owed in debts:
        charge("cuota", fee, Decimal(0), date(year_owed, month_owed, 5), (year_owed, month_owed))
    if debts:
        owed = ", ".join(f"{MONTHS[m - 1]} {y}" for y, m in debts)
        charges.append(f"Deuda: {owed} (Bs {fee} c/u)")
    await db.commit()

    classes = (await db.execute(
        select(func.count()).select_from(Class).where(Class.enrollment_id == enrollment.id)
    )).scalar_one()
    return {
        "student": student.name,
        "summary": [f"{subject.name} con {teacher.name}", f"{classes} clases", *charges],
        "notes": notes,
    }


# ── Planilla completa ────────────────────────────────────────────────────────

_NEW = ("new_subjects", "new_levels", "new_rooms", "new_teachers", "credentials")


def _message(error: Exception) -> str:
    if isinstance(error, HTTPException):
        detail = error.detail
        return str(detail.get("message", detail)) if isinstance(detail, dict) else str(detail)
    if isinstance(error, ValidationError):
        return "Dato inválido en " + ", ".join(sorted({str(e["loc"][0]) for e in error.errors() if e["loc"]})) + "."
    if isinstance(error, IntegrityError):
        return "Choca con un dato que ya existe."
    return str(error)


async def run(open_row, org_id: int, rows: list[dict], emails: dict, preview: bool, today: date | None = None) -> dict:
    """open_row() da una sesión para una fila: la confirma si termina bien y la deshace si lanza."""
    today = today or date.today()
    emails = {normalize(name): email for name, email in emails.items()}
    report: dict = {key: [] for key in _NEW}
    report["rows"] = []
    for index, row in enumerate(rows):
        found = {key: [] for key in _NEW}
        try:
            async with open_row() as db:
                result = await _row(db, org_id, row, emails, preview, today, found)
        except Exception as error:  # la fila ya se deshizo
            if not isinstance(error, (RowError, HTTPException, ValueError, IntegrityError)):
                logger.exception("Importación: error inesperado en la fila %s", index)
                error = RowError("Error inesperado al cargar la fila.")
            report["rows"].append({"index": index, "ok": False, "student": str(row.get("student") or ""),
                                   "summary": [], "notes": [], "error": _message(error)})
            continue
        report["rows"].append({"index": index, "ok": True, "error": None, **result})
        for key in _NEW:
            report[key].extend(found[key])
    return report


@asynccontextmanager
async def sandbox(engine, keep: bool):
    """Transacción que envuelve toda la carga; con keep=False no queda nada escrito."""
    async with engine.connect() as connection:
        outer = await connection.begin()

        @asynccontextmanager
        async def open_row():
            point = await connection.begin_nested()
            try:
                async with AsyncSession(bind=connection, expire_on_commit=False, autoflush=False,
                                        join_transaction_mode="create_savepoint") as session:
                    yield session
                    await session.commit()
            except BaseException:
                await point.rollback()
                raise
            await point.commit()

        try:
            yield open_row
        except BaseException:
            await outer.rollback()
            raise
        await (outer.commit() if keep else outer.rollback())
