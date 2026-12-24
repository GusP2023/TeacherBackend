"""
Tests de la gestión académica sin Neon: las consultas reales corren sobre SQLite en memoria.
"""

import sys
import unittest
from unittest.mock import AsyncMock, patch
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.api.v1 import academic as M  # noqa: E402
from app.core.holidays import ALL_HOLIDAYS  # noqa: E402
from app.core.permissions import PERMISSION_DEFAULTS  # noqa: E402
from app.models import Base  # noqa: E402
from app.models.academic import AcademicBreak, AcademicHoliday, AcademicYear, HolidayTemplate  # noqa: E402
from app.models.organization import Organization  # noqa: E402
from app.schemas import academic as S  # noqa: E402
from app.scripts import manage_holidays as H  # noqa: E402


@compiles(JSONB, "sqlite")
def _jsonb_sqlite(element: Any, compiler: Any, **kw: Any) -> str:
    return "JSON"


from app.models.office import AcademicYearReport


class _AsyncSession:
    """Envuelve una Session síncrona con la interfaz async que usa el router."""

    def __init__(self, session: Session) -> None:
        self.s = session

    async def execute(self, stmt: Any) -> Any:
        return self.s.execute(stmt)

    def add(self, obj: Any) -> None:
        self.s.add(obj)

    async def get(self, model: Any, ident: Any) -> Any:
        return self.s.get(model, ident)

    async def delete(self, obj: Any) -> None:
        self.s.delete(obj)

    async def commit(self) -> None:
        self.s.commit()

    async def rollback(self) -> None:
        self.s.rollback()

    async def refresh(self, obj: Any) -> None:
        self.s.refresh(obj)


ME = SimpleNamespace(id=1, organization_id=10, role="org_admin", custom_permissions=None)
OTHER = SimpleNamespace(id=2, organization_id=77, role="org_admin", custom_permissions=None)


class AcademicTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        # La foto del cierre se prueba aparte (necesita todas las tablas)
        report = patch("app.services.year_report.build", AsyncMock(return_value={}))
        report.start()
        self.addCleanup(report.stop)
        sync = patch(
            "app.services.holiday_sync.sync", AsyncMock(return_value={"removed": 0, "restored": 0, "teachers": {}})
        )
        sync.start()
        self.addCleanup(sync.stop)
        self.engine = create_engine("sqlite://")
        Base.metadata.create_all(
            self.engine,
            tables=[AcademicYearReport.__table__, AcademicYear.__table__, AcademicBreak.__table__, AcademicHoliday.__table__,
                    HolidayTemplate.__table__, Organization.__table__],
        )
        self.session = Session(self.engine, expire_on_commit=False)
        self.db: Any = _AsyncSession(self.session)

    def tearDown(self) -> None:
        self.session.close()
        self.engine.dispose()

    async def _year(self, name: str = "2027", start: date = date(2027, 1, 1),
                    end: date = date(2027, 12, 31), me: Any = ME, **kw: Any) -> Any:
        data = S.AcademicYearCreate(name=name, start_date=start, end_date=end, **kw)
        return await M.create_academic_year(data=data, db=self.db, current_teacher=me)

    async def _break(self, year_id: int, start: date, end: date, me: Any = ME, **kw: Any) -> Any:
        data = S.AcademicBreakCreate(name="Receso", start_date=start, end_date=end, **kw)
        return await M.create_academic_break(year_id=year_id, data=data, db=self.db, current_teacher=me)

    async def _holiday(self, day: date, me: Any = ME) -> Any:
        data = S.AcademicHolidayCreate(date=day, name="Feriado")
        return await M.create_academic_holiday(data=data, db=self.db, current_teacher=me)

    async def assert_status(self, code: int, awaitable: Any) -> str:
        with self.assertRaises(HTTPException) as ctx:
            await awaitable
        self.assertEqual(ctx.exception.status_code, code, ctx.exception.detail)
        return str(ctx.exception.detail)

    # ── Permiso y organización ───────────────────────────────────────────
    def test_permission_only_org_admin_by_default(self) -> None:
        granted = [r for r, p in PERMISSION_DEFAULTS.items() if p["org.manage_academic_years"]]
        self.assertEqual(granted, ["org_admin"])

    async def test_without_organization_403(self) -> None:
        indep = SimpleNamespace(id=3, organization_id=None, role="teacher", custom_permissions=None)
        await self.assert_status(403, M.list_academic_years(db=self.db, current_teacher=indep))

    # ── Settings ─────────────────────────────────────────────────────────
    async def test_annual_fee_checkbox_writes_the_institution_flag(self) -> None:
        org = Organization(id=10, name="Escuela", slug="escuela", profile={"palette": "azul"})
        self.session.add(org)
        self.session.commit()
        year = await self._year(settings={"credit_expiry_warning_days": 45})
        self.assertNotIn("charges_enrollment_fee", org.profile)  # sin tocar la casilla no cambia nada

        for value in (False, True):
            await M.update_academic_year(
                year_id=year.id, data=S.AcademicYearUpdate(settings={"annual_fee_enabled": value}),
                db=self.db, current_teacher=ME,
            )
            self.assertEqual(org.profile, {"palette": "azul", "charges_enrollment_fee": value})

    async def test_defaults_and_copy_from_previous_year(self) -> None:
        first = await self._year("2026", date(2026, 1, 1), date(2026, 12, 31))
        self.assertEqual(first.status, "draft")
        self.assertEqual(first.settings["credit_expiry_warning_days"], 30)
        self.assertNotIn("break_class_mode", first.settings)

        await M.update_academic_year(
            year_id=first.id,
            data=S.AcademicYearUpdate(settings={"charge_fees_during_break": True, "annual_fee_amount": "350.00"}),
            db=self.db, current_teacher=ME,
        )
        second = await self._year(settings={"credit_expiry_warning_days": 45})
        self.assertTrue(second.settings["charge_fees_during_break"])
        self.assertEqual(second.settings["annual_fee_amount"], "350.00")
        self.assertEqual(second.settings["credit_expiry_warning_days"], 45)
        S.AcademicYearResponse.model_validate(second)

        other = await self._year(me=OTHER)
        self.assertFalse(other.settings["charge_fees_during_break"])

    async def test_invalid_settings_422(self) -> None:
        for bad in ({"break_class_mode": "license"}, {"unknown": 1}, {"annual_fee_amount": -1},
                    {"credit_expiry_warning_days": 0}):
            with self.subTest(bad=bad):
                await self.assert_status(422, self._year(settings=bad))

    # ── Gestiones ────────────────────────────────────────────────────────
    async def test_overlap_409_with_dates(self) -> None:
        await self._year()
        detail = await self.assert_status(409, self._year("B", date(2027, 12, 31), date(2028, 6, 1)))
        self.assertIn("01/01/2027 a 31/12/2027", detail)
        await self._year("2028", date(2028, 1, 1), date(2028, 12, 31))  # contigua
        await self._year(me=OTHER)  # otra organización

    async def test_update_overlap_and_duplicate_name_409(self) -> None:
        await self._year()
        y2 = await self._year("2028", date(2028, 1, 1), date(2028, 12, 31))
        for data in (S.AcademicYearUpdate(start_date=date(2027, 6, 1)), S.AcademicYearUpdate(name="2027")):
            await self.assert_status(
                409, M.update_academic_year(year_id=y2.id, data=data, db=self.db, current_teacher=ME)
            )

    def test_inverted_dates_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            S.AcademicYearCreate(name="x", start_date=date(2027, 2, 1), end_date=date(2027, 1, 1))

    async def test_single_open_year_and_status_flow(self) -> None:
        y1 = await self._year()
        y2 = await self._year("2028", date(2028, 1, 1), date(2028, 12, 31))
        call = dict(db=self.db, current_teacher=ME)
        await self.assert_status(409, M.close_academic_year(year_id=y1.id, **call))
        await M.open_academic_year(year_id=y1.id, **call)
        await self.assert_status(409, M.open_academic_year(year_id=y2.id, **call))
        await self.assert_status(409, M.delete_academic_year(year_id=y1.id, **call))
        await M.close_academic_year(year_id=y1.id, **call)
        await self.assert_status(
            409, M.update_academic_year(year_id=y1.id, data=S.AcademicYearUpdate(name="z"), **call)
        )
        await self.assert_status(409, self._break(y1.id, date(2027, 7, 1), date(2027, 7, 15)))
        await M.open_academic_year(year_id=y2.id, **call)
        await self.assert_status(409, M.open_academic_year(year_id=y1.id, **call))

    async def test_partial_unique_index_blocks_second_open(self) -> None:
        y1 = await self._year()
        y2 = await self._year("2028", date(2028, 1, 1), date(2028, 12, 31))
        y1.status = y2.status = "open"
        await self.assert_status(409, M._commit(self.db, "dup"))

    async def test_other_organization_404(self) -> None:
        y = await self._year()
        call = dict(db=self.db, current_teacher=OTHER)
        await self.assert_status(404, M.get_academic_year(year_id=y.id, **call))
        await self.assert_status(404, M.open_academic_year(year_id=y.id, **call))
        await self.assert_status(404, M.delete_academic_year(year_id=y.id, **call))
        await self.assert_status(404, self._break(y.id, date(2027, 7, 1), date(2027, 7, 15), me=OTHER))

    # ── Recesos ──────────────────────────────────────────────────────────
    async def test_break_must_be_inside_year(self) -> None:
        y = await self._year()
        await self.assert_status(422, self._break(y.id, date(2026, 12, 20), date(2027, 1, 17)))
        await self.assert_status(422, self._break(y.id, date(2027, 7, 2), date(2027, 7, 1)))
        await self.assert_status(
            422, self._break(y.id, date(2027, 7, 1), date(2027, 7, 15), admin_start_date=date(2027, 7, 5))
        )
        await self.assert_status(
            422, self._break(y.id, date(2027, 12, 20), date(2027, 12, 31),
                             admin_start_date=date(2027, 12, 25), admin_end_date=date(2028, 1, 12))
        )
        item = await self._break(y.id, date(2027, 7, 1), date(2027, 7, 15))
        await self.assert_status(409, M.update_academic_year(
            year_id=y.id, data=S.AcademicYearUpdate(end_date=date(2027, 7, 10)),
            db=self.db, current_teacher=ME,
        ))
        await self.assert_status(422, M.update_academic_break(
            year_id=y.id, break_id=item.id, data=S.AcademicBreakUpdate(end_date=date(2028, 1, 1)),
            db=self.db, current_teacher=ME,
        ))

    async def test_break_of_another_year_404(self) -> None:
        y1 = await self._year()
        y2 = await self._year("2028", date(2028, 1, 1), date(2028, 12, 31))
        item = await self._break(y1.id, date(2027, 7, 1), date(2027, 7, 15))
        await self.assert_status(
            404, M.delete_academic_break(year_id=y2.id, break_id=item.id, db=self.db, current_teacher=ME)
        )

    # ── Feriados ─────────────────────────────────────────────────────────
    async def test_duplicate_holiday_409(self) -> None:
        await self._holiday(date(2027, 1, 1))
        await self.assert_status(409, self._holiday(date(2027, 1, 1)))
        await self._holiday(date(2027, 1, 1), me=OTHER)
        second = await self._holiday(date(2027, 1, 2))
        await self.assert_status(409, M.update_academic_holiday(
            holiday_id=second.id, data=S.AcademicHolidayUpdate(date=date(2027, 1, 1)),
            db=self.db, current_teacher=ME,
        ))

    # ── Modo y superposición de recesos ──────────────────────────────────
    async def test_break_mode_per_break(self) -> None:
        y = await self._year("2026", date(2026, 1, 1), date(2026, 12, 31))
        first = await self._break(y.id, date(2026, 7, 1), date(2026, 7, 15))
        end = await self._break(y.id, date(2026, 12, 20), date(2026, 12, 31), break_class_mode="license")
        self.assertEqual((first.break_class_mode, end.break_class_mode), ("no_generate", "license"))
        S.AcademicBreakResponse.model_validate(end)
        updated = await M.update_academic_break(
            year_id=y.id, break_id=first.id, data=S.AcademicBreakUpdate(break_class_mode="license"),
            db=self.db, current_teacher=ME,
        )
        self.assertEqual(updated.break_class_mode, "license")
        with self.assertRaises(ValidationError):
            S.AcademicBreakUpdate(break_class_mode="x")

    async def test_break_overlap_409(self) -> None:
        y = await self._year()
        first = await self._break(y.id, date(2027, 1, 1), date(2027, 1, 17))
        detail = await self.assert_status(409, self._break(y.id, date(2027, 1, 17), date(2027, 1, 20)))
        self.assertIn("01/01/2027 a 17/01/2027", detail)
        second = await self._break(y.id, date(2027, 1, 18), date(2027, 1, 20))  # contiguo
        call = dict(db=self.db, current_teacher=ME)
        await self.assert_status(409, M.update_academic_break(
            year_id=y.id, break_id=second.id,
            data=S.AcademicBreakUpdate(start_date=date(2027, 1, 10)), **call
        ))
        # Editarse a sí mismo no cuenta como superposición
        await M.update_academic_break(
            year_id=y.id, break_id=first.id, data=S.AcademicBreakUpdate(end_date=date(2027, 1, 16)), **call
        )

    # ── Plantilla global de feriados ─────────────────────────────────────
    async def _holidays(self, me: Any = ME) -> list[Any]:
        rows = await M.list_academic_holidays(year=None, db=self.db, current_teacher=me)
        return [(h.date, h.scope) for h in rows]

    async def test_template_load_add_remove(self) -> None:
        self.assertEqual(await H.load_year(self.db, 2027), 12)
        self.assertEqual(await H.load_year(self.db, 2027), 0)
        rows = await H.list_year(self.db, 2027)
        self.assertEqual(sum(r.scope == "national" for r in rows), 11)
        self.assertEqual([r.date for r in rows if r.scope == "departmental"], [date(2027, 9, 24)])
        decree = date(2027, 3, 15)
        self.assertTrue(await H.add_date(self.db, decree, "Decreto", H.HolidayScope.NATIONAL))
        self.assertFalse(await H.add_date(self.db, decree, "Otra vez", H.HolidayScope.NATIONAL))
        self.assertTrue(await H.remove_date(self.db, decree))
        self.assertFalse(await H.remove_date(self.db, decree))

    async def test_new_year_receives_national_holidays(self) -> None:
        await H.load_year(self.db, 2026)
        await H.load_year(self.db, 2027)
        await self._holiday(date(2027, 1, 1))  # ya cargado por la escuela: no se duplica ni se pisa
        await self._year()
        mine = await self._holidays()
        self.assertEqual(len(mine), 11)
        self.assertTrue(all(d.year == 2027 and scope == "national" for d, scope in mine))

        await self._year(me=OTHER, include_departmental=True)
        theirs = await self._holidays(OTHER)
        self.assertEqual(len(theirs), 12)
        self.assertIn((date(2027, 9, 24), "departmental"), theirs)

    async def test_year_without_template_still_created(self) -> None:
        self.assertEqual((await self._year()).status, "draft")
        self.assertEqual(await self._holidays(), [])

    async def test_copy_reads_template(self) -> None:
        async def copy(**kw: Any) -> Any:
            return await M.copy_national_holidays(
                data=S.NationalHolidaysCopyRequest(year=2027, **kw), db=self.db, current_teacher=ME
            )

        # holidays.py tiene 2027, pero la plantilla está vacía
        await self.assert_status(404, copy())
        await H.add_date(self.db, date(2027, 3, 15), "Decreto", H.HolidayScope.NATIONAL)
        await H.add_date(self.db, date(2027, 9, 24), "Santa Cruz", H.HolidayScope.DEPARTMENTAL)
        first = await copy()
        self.assertEqual([h.name for h in first["created"]], ["Decreto"])
        again = await copy()
        self.assertEqual((again["created"], again["skipped_existing"]), ([], [date(2027, 3, 15)]))
        dept = await copy(include_departmental=True)
        self.assertEqual([(h.date, h.scope) for h in dept["created"]], [(date(2027, 9, 24), "departmental")])

    def test_every_holiday_has_a_name(self) -> None:
        self.assertEqual([d for d in ALL_HOLIDAYS if H.holiday_info(d)[0] == "Feriado"], [])


if __name__ == "__main__":
    unittest.main()
