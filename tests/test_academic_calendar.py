"""
Paso 2 de la gestión académica: calendario por escuela, recesos en el generador, licencias
automáticas, "aplicar receso" y reversiones. Sin Neon: consultas reales sobre SQLite en memoria.
"""
import json
import sqlite3
import sys
import unittest
from contextlib import asynccontextmanager
from datetime import date, time, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

from sqlalchemy import create_engine, event, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.types import ARRAY

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.api.v1 import academic as API  # noqa: E402
from app.api.v1 import sync as SYNC  # noqa: E402
from app.crud import enrollment as enrollment_crud  # noqa: E402
from app.crud import schedule as schedule_crud  # noqa: E402
from app.jobs.class_generator import generate_classes_for_enrollment  # noqa: E402
from app.services import class_start  # noqa: E402
from app.services.academic_calendar import OrgCalendar  # noqa: E402
from app.models import (  # noqa: E402
    AcademicBreak, AcademicHoliday, AcademicYear, Attendance, AttendanceStatus, Base, Class,
    ClassStatus, ClassType, CreditTransaction, CreditTransactionSource, DayOfWeek, Enrollment,
    Instrument, Organization, Schedule, Student, Teacher,
)
from app.schemas.academic import BreakApplyRequest  # noqa: E402
from app.scripts import manage_org  # noqa: E402
from app.services import license_service  # noqa: E402
from app.services.break_licenses import apply_due_break_licenses  # noqa: E402
from app.services.academic_calendar import load_calendar  # noqa: E402


@compiles(JSONB, "sqlite")
def _jsonb(element: Any, compiler: Any, **kw: Any) -> str:
    return "JSON"


@compiles(ARRAY, "sqlite")
def _array(element: Any, compiler: Any, **kw: Any) -> str:
    return "JSON"


class _AsyncSession:
    def __init__(self, session: Session) -> None:
        self.s = session

    async def execute(self, *a: Any, **kw: Any) -> Any:
        return self.s.execute(*a, **kw)

    async def get(self, *a: Any) -> Any:
        return self.s.get(*a)

    def add(self, obj: Any) -> None:
        self.s.add(obj)

    async def delete(self, obj: Any) -> None:
        self.s.delete(obj)

    async def flush(self) -> None:
        self.s.flush()

    async def commit(self) -> None:
        self.s.commit()

    async def rollback(self) -> None:
        self.s.rollback()

    async def refresh(self, obj: Any, attrs: Any = None) -> None:
        self.s.refresh(obj, attrs)

    @asynccontextmanager
    async def begin_nested(self) -> Any:
        with self.s.begin_nested():
            yield


# La columna ARRAY de Enrollment no existe en SQLite: las listas se guardan como texto
sqlite3.register_adapter(list, json.dumps)

# Lunes futuro lejano: el generador solo otorga licencias desde hoy
MONDAY = date(2031, 3, 3)
WEEKS = [MONDAY + timedelta(weeks=i) for i in range(5)]


class CalendarTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite://")

        @event.listens_for(self.engine, "connect")
        def _connect(dbapi: Any, _record: Any) -> None:
            dbapi.isolation_level = None  # necesario para SAVEPOINT en pysqlite
            dbapi.create_function("pg_try_advisory_xact_lock", 1, lambda _key: 1)
            dbapi.create_function("pg_try_advisory_xact_lock", 2, lambda _ns, _key: 1)

        @event.listens_for(self.engine, "begin")
        def _begin(conn: Any) -> None:
            conn.exec_driver_sql("BEGIN")

        Base.metadata.create_all(self.engine)
        # Igual que en producción: sin autoflush
        self.s = Session(self.engine, expire_on_commit=False, autoflush=False)
        self.db: Any = _AsyncSession(self.s)

        self.org = self._save(Organization(name="Escuela", slug="escuela"))
        self.teacher = self._save(Teacher(
            name="Profe", email="p@x.com", password_hash="x", role="org_admin", organization_id=self.org.id
        ))
        instrument = self._save(Instrument(name="Piano"))
        student = self._save(Student(name="Ana", teacher_id=self.teacher.id))
        self.enrollment = self._save(Enrollment(
            student_id=student.id, teacher_id=self.teacher.id, instrument_id=instrument.id,
            enrolled_date=MONDAY, credits=0,
        ))
        self.schedule = self._schedule(DayOfWeek.MONDAY, time(15, 0))
        self.me = SimpleNamespace(
            id=self.teacher.id, organization_id=self.org.id, role="org_admin", custom_permissions=None
        )

    def tearDown(self) -> None:
        self.s.close()
        self.engine.dispose()

    def _save(self, obj: Any) -> Any:
        self.s.add(obj)
        self.s.commit()
        return obj

    def _schedule(self, day: DayOfWeek, at: time) -> Schedule:
        return self._save(Schedule(
            enrollment_id=self.enrollment.id, teacher_id=self.teacher.id, day=day, time=at,
            duration=45, valid_from=MONDAY, active=True,
        ))

    def _year(self, start: date = date(2031, 1, 1), end: date = date(2031, 12, 31)) -> AcademicYear:
        return self._save(AcademicYear(
            organization_id=self.org.id, name=str(start), start_date=start, end_date=end,
            # Ventana enorme: las fechas de prueba están lejos en el futuro
            settings={"license_advance_days": 36500}
        ))

    def _break(self, year: AcademicYear, mode: str, start: date = WEEKS[1], end: date = WEEKS[2]) -> AcademicBreak:
        return self._save(AcademicBreak(
            organization_id=self.org.id, academic_year_id=year.id, name="Receso",
            start_date=start, end_date=end, break_class_mode=mode,
        ))

    def _holiday(self, day: date) -> None:
        self._save(AcademicHoliday(organization_id=self.org.id, date=day, name="Propio"))

    async def _generate(self) -> dict:
        stats = await generate_classes_for_enrollment(self.db, self.enrollment.id, 1, MONDAY)
        self.assertEqual(stats["errors"], [])
        return stats

    def _classes(self) -> dict[date, Class]:
        self.s.expire_all()
        return {c.date: c for c in self.s.execute(select(Class)).scalars().all()}

    def _licenses(self) -> list[date]:
        return sorted(self.s.execute(
            select(Class.date).join(Attendance, Attendance.class_id == Class.id)
            .where(Attendance.status == AttendanceStatus.LICENSE)
        ).scalars().all())

    def _credits(self) -> int:
        self.s.expire_all()
        return self.s.get(Enrollment, self.enrollment.id).credits

    # ── Calendario ───────────────────────────────────────────────────────
    async def test_fallback_without_year_or_organization(self) -> None:
        self._holiday(WEEKS[0])
        for org in (None, self.org.id):
            calendar = await load_calendar(self.db, org)
            self.assertFalse(calendar.is_holiday(WEEKS[0]))
            self.assertTrue(calendar.is_holiday(date(2027, 1, 1)))

    async def test_org_holidays_replace_national_ones(self) -> None:
        self._year(date(2027, 1, 1), date(2027, 12, 31))
        self.assertTrue((await load_calendar(self.db, self.org.id)).is_holiday(date(2027, 1, 1)))
        self._holiday(date(2027, 3, 15))
        calendar = await load_calendar(self.db, self.org.id)
        self.assertTrue(calendar.is_holiday(date(2027, 3, 15)))
        self.assertFalse(calendar.is_holiday(date(2027, 1, 1)))

    # ── Generador ────────────────────────────────────────────────────────
    async def test_no_generate_skips_break_and_holiday(self) -> None:
        self._break(self._year(), "no_generate")
        self._holiday(WEEKS[3])
        await self._generate()
        dates = set(self._classes())
        self.assertTrue({WEEKS[0], WEEKS[4]} <= dates)
        self.assertFalse({WEEKS[1], WEEKS[2], WEEKS[3]} & dates)
        self.assertEqual(self._credits(), 0)

    async def test_license_mode_grants_once_and_holiday_wins(self) -> None:
        self._break(self._year(), "license")
        self._holiday(WEEKS[2])
        await self._generate()
        self.assertEqual(self._licenses(), [WEEKS[1]])
        self.assertNotIn(WEEKS[2], self._classes())
        self.assertEqual(self._classes()[WEEKS[1]].status, ClassStatus.COMPLETED)
        tx = self.s.execute(select(CreditTransaction)).scalars().one()
        self.assertEqual((tx.source_type, tx.note), (CreditTransactionSource.LICENSE, "Receso: Receso"))
        await self._generate()  # regenerar no duplica
        self.assertEqual((self._credits(), self._licenses()), (1, [WEEKS[1]]))

    async def test_time_change_does_not_grant_second_credit(self) -> None:
        self._break(self._year(), "license")
        await self._generate()
        self.assertEqual(self._credits(), 2)
        self.schedule.active = False
        self._schedule(DayOfWeek.WEDNESDAY, time(17, 0))
        await self._generate()
        self.assertEqual(self._credits(), 2)

    # Receso de martes a viernes: 2 lunes y 3 viernes
    async def _change(self, day: DayOfWeek, change_from: date = MONDAY) -> None:
        current = self.s.execute(select(Schedule).where(Schedule.active == True)).scalars().one()
        await schedule_crud.change_schedule(self.db, current.id, day, time(15, 0), change_from)

    async def test_schedule_change_recalculates_licenses(self) -> None:
        self._break(self._year(), "license", WEEKS[1] + timedelta(days=1), WEEKS[3] + timedelta(days=4))
        await self._generate()
        self.assertEqual(self._credits(), 2)
        fridays = [w + timedelta(days=4) for w in WEEKS[1:4]]
        await self._change(DayOfWeek.FRIDAY)
        self.assertEqual((self._credits(), self._licenses()), (3, fridays))
        self.assertNotIn(WEEKS[2], self._classes())
        await self._change(DayOfWeek.MONDAY)
        self.assertEqual((self._credits(), self._licenses()), (2, [WEEKS[2], WEEKS[3]]))

    async def test_schedule_change_keeps_used_license(self) -> None:
        self._break(self._year(), "license", WEEKS[1], WEEKS[2] + timedelta(days=4))
        await self._generate()
        first = self.s.execute(select(CreditTransaction).order_by(CreditTransaction.id)).scalars().first()
        self._save(CreditTransaction(
            enrollment_id=self.enrollment.id, amount=-1,
            source_type=CreditTransactionSource.RECOVERY_CLASS, consumed_credit_tx_id=first.id,
        ))
        self.enrollment.credits = 1
        self.s.commit()
        used_day = self.s.get(Class, self.s.get(Attendance, first.reference_id).class_id).date
        other = next(d for d in (WEEKS[1], WEEKS[2]) if d != used_day)
        await self._change(DayOfWeek.FRIDAY)
        self.assertEqual(self._licenses(), sorted([used_day, other + timedelta(days=4)]))
        self.assertEqual(self._credits(), 1)
        self.assertNotIn(used_day + timedelta(days=4), self._classes())

    async def test_backdated_change_leaves_no_unmarked_class_in_covered_week(self) -> None:
        self._break(self._year(), "license", WEEKS[1], WEEKS[2] + timedelta(days=4))
        await self._generate()

        class _Today(date):
            @classmethod
            def today(cls) -> date:
                return WEEKS[2]

        with patch("app.crud.schedule.date", _Today), patch("app.jobs.class_generator.date", _Today):
            await self._change(DayOfWeek.FRIDAY, WEEKS[1])
        classes = self._classes()
        self.assertNotIn(WEEKS[1] + timedelta(days=4), classes)  # ya tiene la licencia del lunes
        self.assertEqual(self._licenses(), [WEEKS[1], WEEKS[2] + timedelta(days=4)])
        self.assertEqual(self._credits(), 2)

    async def test_two_schedules_grant_two_per_week(self) -> None:
        self._schedule(DayOfWeek.THURSDAY, time(10, 0))
        self._break(self._year(), "license", WEEKS[1], WEEKS[1] + timedelta(days=6))
        await self._generate()
        self.assertEqual(self._credits(), 2)

    async def test_past_dates_are_not_licensed(self) -> None:
        start = date(2020, 3, 2)
        self.schedule.valid_from = start
        self.s.commit()
        self._break(self._year(date(2020, 1, 1), date(2020, 12, 31)), "license", start, start)
        await generate_classes_for_enrollment(self.db, self.enrollment.id, 0, start)
        self.assertEqual((self._licenses(), self._credits()), ([], 0))
        self.assertIn(start, self._classes())

    # ── Reversión ────────────────────────────────────────────────────────
    async def test_suspension_reverts_unused_auto_licenses(self) -> None:
        self._break(self._year(), "license")
        await self._generate()
        self.assertEqual(await enrollment_crud.validate_suspension(self.db, self.enrollment.id, MONDAY), [])
        await enrollment_crud.suspend_enrollment(self.db, self.enrollment.id, MONDAY)
        self.assertEqual((self._credits(), self._licenses(), self._classes()), (0, [], {}))

    async def test_used_credit_keeps_its_license(self) -> None:
        self._break(self._year(), "license")
        await self._generate()
        first = self.s.execute(select(CreditTransaction).order_by(CreditTransaction.id)).scalars().first()
        self._save(CreditTransaction(
            enrollment_id=self.enrollment.id, amount=-1,
            source_type=CreditTransactionSource.RECOVERY_CLASS, consumed_credit_tx_id=first.id,
        ))
        self.enrollment = self.s.get(Enrollment, self.enrollment.id)
        self.enrollment.credits = 1
        self.s.commit()
        await enrollment_crud.suspend_enrollment(self.db, self.enrollment.id, MONDAY)
        self.assertEqual((self._credits(), self._licenses()), (0, [WEEKS[1]]))

    async def test_revert_ignores_manual_licenses(self) -> None:
        await self._generate()
        cls = self._classes()[WEEKS[1]]
        self._save(Attendance(class_id=cls.id, status=AttendanceStatus.LICENSE))
        self.assertEqual(await license_service.revert_break_licenses(self.db, self.enrollment.id, MONDAY), 0)

    # ── Aplicar receso a clases ya generadas ─────────────────────────────
    async def _apply_setup(self, mode: str) -> tuple[AcademicYear, AcademicBreak]:
        await self._generate()
        classes = self._classes()
        self._save(Attendance(class_id=classes[WEEKS[1]].id, status=AttendanceStatus.PRESENT))
        year = self._year()
        return year, self._break(year, mode, WEEKS[1], WEEKS[3])

    async def _preview(self, year: AcademicYear, item: AcademicBreak) -> dict:
        return await API.preview_break(year_id=year.id, break_id=item.id, db=self.db, current_teacher=self.me)

    async def _apply(self, year: AcademicYear, item: AcademicBreak, ids: list[int]) -> dict:
        with patch.object(API, "notify_data_change", new=AsyncMock()):
            return await API.apply_break(
                year_id=year.id, break_id=item.id, data=BreakApplyRequest(class_ids=ids),
                db=self.db, current_teacher=self.me,
            )

    async def test_apply_license_with_preview(self) -> None:
        year, item = await self._apply_setup("license")
        self._holiday(WEEKS[3])
        preview = await self._preview(year, item)
        self.assertEqual([i["action"] for i in preview["items"]], ["skip", "license", "skip"])
        self.assertEqual(self._credits(), 0)  # la vista previa no escribe
        ids = [i["class_id"] for i in preview["items"]]
        result = await self._apply(year, item, ids)
        self.assertEqual((len(result["licensed"]), len(result["ignored"])), (1, 2))
        self.assertEqual((await self._apply(year, item, ids))["licensed"], [])
        self.assertEqual((self._credits(), self._licenses()), (1, [WEEKS[2]]))
        # Con licencias generadas, el receso no se puede borrar
        with self.assertRaises(API.HTTPException) as ctx:
            await API.delete_academic_break(year_id=year.id, break_id=item.id, db=self.db, current_teacher=self.me)
        self.assertEqual(ctx.exception.status_code, 409)

    async def test_apply_no_generate_deletes_only_confirmed(self) -> None:
        year, item = await self._apply_setup("no_generate")
        preview = await self._preview(year, item)
        self.assertEqual([i["action"] for i in preview["items"]], ["skip", "delete", "delete"])
        result = await self._apply(year, item, [preview["items"][1]["class_id"]])
        self.assertEqual(len(result["deleted"]), 1)
        dates = set(self._classes())
        self.assertNotIn(WEEKS[2], dates)
        self.assertTrue({WEEKS[1], WEEKS[3]} <= dates)

    async def test_apply_leaves_recovery_classes(self) -> None:
        year, item = await self._apply_setup("license")
        cls = self._classes()[WEEKS[2]]
        cls.type = ClassType.RECOVERY
        self.s.commit()
        actions = {i["date"]: i["action"] for i in (await self._preview(year, item))["items"]}
        self.assertEqual(actions[WEEKS[2]], "manual")

    async def test_other_organization_cannot_preview(self) -> None:
        year, item = await self._apply_setup("license")
        self.me = SimpleNamespace(id=99, organization_id=999, role="org_admin", custom_permissions=None)
        with self.assertRaises(API.HTTPException) as ctx:
            await self._preview(year, item)
        self.assertEqual(ctx.exception.status_code, 404)

    # ── Anticipación ─────────────────────────────────────────────────────
    async def test_no_credit_before_window_then_job_grants_once(self) -> None:
        year = self._year()
        year.settings = {"license_advance_days": 60}
        self.s.commit()
        item = self._break(year, "license")
        await self._generate()  # la ventana todavía no abrió
        self.assertEqual((self._credits(), self._licenses()), (0, []))
        self.assertIn(WEEKS[1], self._classes())
        preview = await self._preview(year, item)
        self.assertEqual({i["action"] for i in preview["items"]}, {"skip"})
        self.assertIn("se crean desde", preview["items"][0]["reason"])

        opens = WEEKS[1] - timedelta(days=60)
        year.status = "closed"
        self.s.commit()
        self.assertEqual((await apply_due_break_licenses(self.db, opens))["licenses"], 0)
        year.status = "draft"
        self.s.commit()
        self.assertEqual((await apply_due_break_licenses(self.db, opens - timedelta(days=1)))["licenses"], 0)

        class _Today(date):
            @classmethod
            def today(cls) -> date:
                return opens

        with patch("app.services.break_licenses.date", _Today):
            self.assertEqual((await apply_due_break_licenses(self.db))["licenses"], 2)
            self.assertEqual(self._credits(), 2)
            # Una licencia quitada a mano no reaparece
            att = self.s.execute(select(Attendance)).scalars().first()
            cls = self.s.get(Class, att.class_id)
            self.s.delete(att)
            cls.status = ClassStatus.SCHEDULED
            self.s.commit()
            self.assertEqual((await apply_due_break_licenses(self.db))["licenses"], 0)

    # ── Alta de escuela por script ───────────────────────────────────────
    async def test_create_school(self) -> None:
        _, password = await manage_org.create_school(self.db, " Nueva ", "Dire@X.com", "Dora")
        admin = self.s.execute(select(Teacher).where(Teacher.email == "dire@x.com")).scalars().one()
        self.assertEqual((admin.role, admin.must_change_password), ("org_admin", True))
        self.assertNotEqual(admin.organization_id, self.org.id)
        self.assertGreaterEqual(len(password), 8)
        with self.assertRaises(ValueError):
            await manage_org.create_school(self.db, "Otra", "dire@x.com", "Dora")

    # ── Reactivación ─────────────────────────────────────────────────────
    async def test_reactivation_keeps_classes_with_attendance(self) -> None:
        await self._generate()
        kept = self._classes()[WEEKS[1]]
        self._save(Attendance(class_id=kept.id, status=AttendanceStatus.LICENSE))
        self.enrollment.status = "suspended"
        self.schedule.active = False
        self.s.commit()
        result = await enrollment_crud.reactivate_enrollment(
            self.db, self.enrollment.id, MONDAY, [{"day": "friday", "time": "09:00"}],
        )
        self.assertTrue(result["success"], result)
        self.assertIn(WEEKS[1], self._classes())
        self.assertNotIn(WEEKS[2], self._classes())
        self.assertEqual(self._licenses(), [WEEKS[1]])

    # ── Sync ─────────────────────────────────────────────────────────────
    async def test_sync_calendar(self) -> None:
        self.assertIsNone(await SYNC._sync_calendar(self.db, None))
        self.assertIsNone(await SYNC._sync_calendar(self.db, self.org.id))
        self._break(self._year(), "license")
        payload = await SYNC._sync_calendar(self.db, self.org.id)
        self.assertEqual(payload["breaks"][0]["break_class_mode"], "license")
        SYNC.InitialSyncResponse.model_fields["calendar"]


class ClassStartDaysOffTest(unittest.TestCase):
    def test_holidays_and_breaks_from_the_first_month(self):
        calendar = OrgCalendar(
            years=[(date(2027, 1, 1), date(2027, 12, 31))], holidays={date(2027, 3, 10): "Feriado"},
            breaks=[SimpleNamespace(start_date=date(2027, 3, 22), end_date=date(2027, 3, 23))],
        )
        days = class_start.days_off(calendar, date(2027, 3, 15), date(2027, 3, 1))
        self.assertEqual(days[:3], [date(2027, 3, 10), date(2027, 3, 22), date(2027, 3, 23)])


if __name__ == "__main__":
    unittest.main()
