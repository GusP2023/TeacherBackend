"""Carga desde planilla sobre SQLite: la misma alta real, con puntos de guardado por fila."""
import unittest
from contextlib import asynccontextmanager
from datetime import date, time, timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

import test_academic_calendar as base

from app.jobs.class_generator import months_to_cover
from app.models import Class, Enrollment, Instrument, Student, Teacher
from app.models.academic import AcademicYear, AcademicYearStatus
from app.models.billing_period import BillingPeriod
from app.models.branch import Branch
from app.models.fee_discount import FeeDiscount
from app.models.room import Room
from app.services import student_import as S

TODAY = date.today()


def row(**values):
    return {"student": "Luis Gómez", "subject": "Guitarra", "teacher": "Marta Ruiz",
            "days": "martes", "time": "16:00",
            "start": f"{TODAY:%d/%m/%Y}", **values}


class ImportTests(base.CalendarTests):
    async def _load(self, rows, preview=False, emails=None):
        self.s.commit()
        with self.engine.connect() as connection:
            outer = connection.begin()

            @asynccontextmanager
            async def open_row():
                point = connection.begin_nested()
                session = Session(bind=connection, expire_on_commit=False, autoflush=False,
                                  join_transaction_mode="create_savepoint")
                try:
                    yield base._AsyncSession(session)
                    session.commit()
                except BaseException:
                    session.close()
                    point.rollback()
                    raise
                session.close()
                point.commit()

            emails = {"Marta Ruiz": "marta@x.com"} if emails is None else emails
            report = await S.run(open_row, self.org.id, rows, emails, preview)
            outer.rollback() if preview else outer.commit()
        self.s.expire_all()
        return report

    def _count(self, model) -> int:
        return self.s.execute(select(func.count()).select_from(model)).scalar_one()

    def _branch(self) -> None:
        self._save(Branch(organization_id=self.org.id, name="Centro"))

    async def test_preview_writes_nothing(self) -> None:
        self._branch()
        before = [self._count(m) for m in (Student, Teacher, Instrument, Enrollment, Room, Class)]
        report = await self._load([row(room="Sala 1", level="Avanzado X", fee="250")], preview=True, emails={})
        self.assertTrue(report["rows"][0]["ok"], report["rows"][0]["error"])
        self.assertEqual(report["new_subjects"], ["Guitarra"])
        self.assertEqual(report["new_levels"], ["Avanzado X"])
        self.assertEqual(report["new_teachers"][0]["name"], "Marta Ruiz")
        self.assertEqual(report["new_rooms"], ["Sala 1 (Centro)"])
        self.assertEqual([self._count(m) for m in (Student, Teacher, Instrument, Enrollment, Room, Class)], before)

    async def test_loads_everything_with_debts_and_discount(self) -> None:
        month = (TODAY.replace(day=1) - timedelta(days=1))
        report = await self._load([row(
            fee="250", enrollment_fee="50", discount="10%", reason="Beca", discount_duration="único",
            debts=f"{month.month}/{month.year}", member_since="03/2019",
        )])
        self.assertTrue(report["rows"][0]["ok"], report["rows"][0]["error"])
        charges = {(c.charge_type, c.period_month): c for c in self.s.execute(select(BillingPeriod)).scalars()}
        self.assertEqual(charges[("cuota", TODAY.month)].final_amount, Decimal("225.00"))
        self.assertEqual(charges[("cuota", month.month)].final_amount, Decimal("250.00"))
        self.assertEqual(charges[("matricula", None)].final_amount, Decimal("50.00"))
        discount = self.s.execute(select(FeeDiscount)).scalars().one()
        self.assertEqual((discount.reason, discount.valid_until_month), ("Beca", TODAY.month))
        student = self.s.execute(select(Student).where(Student.name == "Luis Gómez")).scalar_one()
        self.assertEqual(student.member_since, date(2019, 3, 1))
        self.assertGreater(self._count(Class), 0)
        self.assertGreaterEqual(min(c.date for c in self.s.execute(select(Class)).scalars()
                                    if c.enrollment_id != self.enrollment.id), TODAY)

    async def test_failed_row_leaves_nothing_behind(self) -> None:
        clash = row(student="Otra Persona", subject="Violín", teacher="Marta Ruiz")
        report = await self._load([row(), clash])
        self.assertEqual([r["ok"] for r in report["rows"]], [True, False], report["rows"])
        self.assertIsNone(self.s.execute(select(Student).where(Student.name == "Otra Persona")).first())
        self.assertIsNone(self.s.execute(select(Instrument).where(Instrument.name == "Violín")).first())
        self.assertEqual(report["new_subjects"], ["Guitarra"])

    async def test_second_subject_reuses_student_and_repeat_is_rejected(self) -> None:
        second = row(subject="Canto", days="jue", time="5 pm")
        report = await self._load([row(), second, row(days="viernes")])
        self.assertEqual([r["ok"] for r in report["rows"]], [True, True, False], report["rows"])
        self.assertIn("Ya está inscrito", report["rows"][2]["error"])
        self.assertEqual(self._count(Student), 2)  # Ana (base) y Luis

    async def test_needs_teacher_email_and_required_cells(self) -> None:
        report = await self._load([row(), row(student="")], emails={})
        self.assertIn("correo", report["rows"][0]["error"])
        self.assertIn("Falta", report["rows"][1]["error"])

    def _open_year(self, start: date) -> None:
        self._save(AcademicYear(
            organization_id=self.org.id, name="G", start_date=start, end_date=date(TODAY.year + 1, 12, 31),
            status=AcademicYearStatus.OPEN, settings={},
        ))

    async def test_past_start_inside_open_year_has_no_gap(self) -> None:
        start = TODAY - timedelta(weeks=26)
        self._open_year(start)
        report = await self._load([row(fee="200", start=f"{start:%d/%m/%Y}")])
        self.assertTrue(report["rows"][0]["ok"], report["rows"][0]["error"])
        days = sorted(c.date for c in self.s.execute(select(Class)).scalars()
                      if c.enrollment_id != self.enrollment.id)
        self.assertLess(days[0], start + timedelta(days=14))
        self.assertGreater(days[-1], TODAY + timedelta(days=40))
        # Solo faltan feriados: nunca un hueco de meses
        self.assertLessEqual(max((b - a).days for a, b in zip(days, days[1:])), 14)
        months = [c.period_month for c in self.s.execute(select(BillingPeriod)).scalars()]
        self.assertEqual(sorted(months), sorted(m for _, m in S.months_between(
            (start.year, start.month), (TODAY.year + TODAY.month // 12, TODAY.month % 12 + 1))))

    async def test_future_start_bills_from_that_month(self) -> None:
        start = (TODAY.replace(day=1) + timedelta(days=40)).replace(day=5)
        report = await self._load([row(fee="200", enrollment_fee="50", start=f"{start:%d/%m/%Y}")])
        self.assertTrue(report["rows"][0]["ok"], report["rows"][0]["error"])
        charges = sorted((c.charge_type, c.period_month, c.due_date) for c in self.s.execute(select(BillingPeriod)).scalars())
        self.assertEqual(charges, [("cuota", start.month, start), ("matricula", None, start)])
        self.assertGreaterEqual(min(c.date for c in self.s.execute(select(Class)).scalars()
                                    if c.enrollment_id != self.enrollment.id), start)

    async def test_start_is_mandatory(self) -> None:
        report = await self._load([row(start="")])
        self.assertIn("Inicio de clases", report["rows"][0]["error"])

    async def test_start_before_open_year_is_rejected(self) -> None:
        self._open_year(TODAY - timedelta(days=10))
        old = TODAY - timedelta(days=400)
        report = await self._load([row(start=f"{old:%d/%m/%Y}")])
        self.assertIn("anterior", report["rows"][0]["error"])

    def test_past_dates_reach_two_months_ahead(self) -> None:
        self.assertEqual(months_to_cover(TODAY), 2)
        self.assertEqual(months_to_cover(TODAY + timedelta(days=60)), 2)
        self.assertEqual(months_to_cover(TODAY.replace(year=TODAY.year - 1, day=1)), 14)

    def test_variable_days(self) -> None:
        week = ["monday", "tuesday", "wednesday", "thursday", "friday"]
        four, five = time(16), time(17)
        self.assertEqual(S.parse_slots("lunes, miércoles y viernes 17:00", "16:00", week),
                         [("monday", four), ("wednesday", four), ("friday", five)])
        self.assertEqual(S.parse_slots("todos, viernes a las 17:00", "4 pm", week),
                         [(d, four) for d in week[:4]] + [("friday", five)])
        self.assertEqual(len(S.parse_slots("lunes a viernes", "16:00", week)), 5)
        for days, at in (("lunes", ""), ("viernes a lunes", "16:00"), ("feriado", "16:00")):
            with self.assertRaises(S.RowError):
                S.parse_slots(days, at, week)

    async def test_past_start_creates_every_month(self) -> None:
        start = date(TODAY.year, TODAY.month, 1) - timedelta(days=70)
        self._open_year(start)
        report = await self._load([row(fee="200", discount="10%", reason="Familiar", start=f"{start:%d/%m/%Y}")])
        self.assertTrue(report["rows"][0]["ok"], report["rows"][0]["error"])
        cuotas = sorted((c.period_year, c.period_month, c.final_amount) for c in
                        self.s.execute(select(BillingPeriod).where(BillingPeriod.charge_type == "cuota")).scalars())
        self.assertEqual([c[:2] for c in cuotas], S.months_between(
            (start.year, start.month), (TODAY.year + TODAY.month // 12, TODAY.month % 12 + 1)))
        self.assertEqual({c[2] for c in cuotas}, {Decimal("180.00")})

    def test_parsers(self) -> None:
        self.assertEqual(S.parse_debts("enero, febrero y nov", (2027, 3)), [(2026, 11), (2027, 1), (2027, 2)])
        with self.assertRaises(S.RowError):
            S.parse_debts("3/2027", (2027, 3))
        self.assertEqual(str(S.parse_time("4:30 p.m.")), "16:30:00")
        self.assertEqual(S.parse_day("Miércoles"), "wednesday")
        self.assertEqual(S.parse_amount("Bs 1.250,50", "Cuota"), Decimal("1250.50"))
        rules = [{"monthly_fee": 1}, {"instrument_id": 1, "monthly_fee": 2}, {"level": "A", "format": "group", "monthly_fee": 3}]
        self.assertEqual(S.find_price(rules, 1, "A", "group")["monthly_fee"], 3)
        self.assertEqual(S.find_price(rules, 1, "B", "group")["monthly_fee"], 2)


for _name in [n for n in vars(base.CalendarTests) if n.startswith("test_")]:
    setattr(ImportTests, _name, None)

if __name__ == "__main__":
    unittest.main()
