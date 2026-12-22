"""
Tests con mocks (sin Neon) para el bloqueo de liquidaciones de personal superpuestas:
POST /admin/personnel-payments, PATCH /admin/personnel-payments/{id} y el aviso del preview.

El FakeDB evalúa la cláusula WHERE real del helper contra filas en memoria, de modo que
la superposición (parcial / exacta / contigua) se prueba con la consulta verdadera.
"""

import sys
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.sql.elements import BinaryExpression, BooleanClauseList

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.api.v1 import admin as admin_module  # noqa: E402
from app.models.personnel_payment import PersonnelPayment, PersonnelPaymentStatus  # noqa: E402
from app.models.teacher import Teacher  # noqa: E402
from app.schemas.personnel_payment import (  # noqa: E402
    PersonnelPaymentCreate,
    PersonnelPaymentPreviewRequest,
    PersonnelPaymentUpdate,
)

TEACHER_ID = 5
ORG_ID = 10


def _eval_clause(clause: Any, row: Any) -> bool:
    """Evalúa un WHERE simple (and_ de comparaciones columna-valor) contra una fila en memoria."""
    if isinstance(clause, BooleanClauseList):
        return all(_eval_clause(c, row) for c in clause.clauses)
    if isinstance(clause, BinaryExpression):
        column = clause.left.name
        value = clause.right.value
        return bool(clause.operator(getattr(row, column), value))
    raise AssertionError(f"Cláusula no soportada por el FakeDB: {clause!r}")


class _FakeResult:
    def __init__(self, scalar: Any = None, rows: list[Any] | None = None) -> None:
        self._scalar = scalar
        self._rows = rows or []

    def scalar_one_or_none(self) -> Any:
        return self._scalar

    def scalars(self) -> "_FakeResult":
        return self

    def all(self) -> list[Any]:
        return list(self._rows)


class _FakeDB:
    def __init__(
        self,
        payments: list[Any] | None = None,
        patch_target: Any = None,
    ) -> None:
        self.payments = payments or []
        self.patch_target = patch_target
        self.teacher = SimpleNamespace(id=TEACHER_ID, name="Prof Test", organization_id=ORG_ID)
        self.overlap_queries = 0
        self.last_overlap_stmt: Any = None
        self.add = MagicMock()
        self.commit = AsyncMock()
        self.refresh = AsyncMock()
        self.flush = AsyncMock()
        self.rollback = AsyncMock()

    async def execute(self, stmt: Any) -> _FakeResult:
        entity = stmt.column_descriptions[0]["entity"]
        if entity is Teacher:
            return _FakeResult(scalar=self.teacher)
        if entity is PersonnelPayment:
            if "JOIN" in str(stmt):  # búsqueda inicial del PATCH (con join a Teacher)
                return _FakeResult(scalar=self.patch_target)
            self.overlap_queries += 1
            self.last_overlap_stmt = stmt
            rows = sorted(
                (r for r in self.payments if _eval_clause(stmt.whereclause, r)),
                key=lambda r: r.period_from,
            )
            return _FakeResult(rows=rows)
        raise AssertionError(f"Consulta inesperada sobre {entity!r}")


def _payment(
    pid: int,
    period_from: date,
    period_to: date,
    *,
    teacher_id: int = TEACHER_ID,
    status: PersonnelPaymentStatus = PersonnelPaymentStatus.PENDING,
) -> Any:
    return SimpleNamespace(
        id=pid,
        teacher_id=teacher_id,
        period_from=period_from,
        period_to=period_to,
        status=status,
    )


_CALC = {
    "payment_mode_snapshot": "per_class",
    "tariff_individual_snapshot": Decimal("50"),
    "tariff_group_snapshot": Decimal("30"),
    "fixed_amount_snapshot": None,
    "classes_individual_count": 4,
    "classes_group_count": 0,
    "amount_calculated": Decimal("200.00"),
}

_ADMIN = SimpleNamespace(id=1, organization_id=ORG_ID)


def _calc_patch() -> Any:
    return patch.object(admin_module, "calculate_teacher_payment", new=AsyncMock(return_value=dict(_CALC)))


def _create_body(d_from: date, d_to: date) -> PersonnelPaymentCreate:
    return PersonnelPaymentCreate(teacher_id=TEACHER_ID, period_from=d_from, period_to=d_to)


class HelperTests(unittest.IsolatedAsyncioTestCase):
    async def test_helper_sql_conditions_and_exclusion(self) -> None:
        db = _FakeDB()
        await admin_module._find_overlapping_personnel_payments(
            db, TEACHER_ID, date(2027, 3, 10), date(2027, 3, 31), exclude_payment_id=7  # type: ignore[arg-type]
        )
        sql = str(db.last_overlap_stmt.compile(compile_kwargs={"literal_binds": True}))
        self.assertIn("personnel_payments.teacher_id = 5", sql)
        self.assertIn("personnel_payments.period_from <= '2027-03-31'", sql)
        self.assertIn("personnel_payments.period_to >= '2027-03-10'", sql)
        self.assertIn("personnel_payments.id != 7", sql)

    async def test_helper_without_exclusion_has_no_id_condition(self) -> None:
        db = _FakeDB()
        await admin_module._find_overlapping_personnel_payments(
            db, TEACHER_ID, date(2027, 3, 1), date(2027, 3, 15)  # type: ignore[arg-type]
        )
        sql = str(db.last_overlap_stmt.compile(compile_kwargs={"literal_binds": True}))
        self.assertNotIn("personnel_payments.id !=", sql)


class CreateTests(unittest.IsolatedAsyncioTestCase):
    async def _create(self, db: _FakeDB, d_from: date, d_to: date) -> Any:
        with _calc_patch():
            return await admin_module.create_personnel_payment(
                body=_create_body(d_from, d_to), db=db, current_teacher=_ADMIN  # type: ignore[arg-type]
            )

    async def test_partial_overlap_409_names_dates(self) -> None:
        db = _FakeDB(payments=[_payment(1, date(2027, 3, 1), date(2027, 3, 15))])
        with self.assertRaises(HTTPException) as ctx:
            await self._create(db, date(2027, 3, 10), date(2027, 3, 31))
        self.assertEqual(ctx.exception.status_code, 409)
        detail = ctx.exception.detail
        self.assertIn("01/03/2027 al 15/03/2027", detail)
        self.assertIn("10/03/2027 al 31/03/2027", detail)
        self.assertIn("pendiente", detail)
        db.add.assert_not_called()
        db.commit.assert_not_awaited()

    async def test_exact_duplicate_409(self) -> None:
        db = _FakeDB(
            payments=[
                _payment(1, date(2027, 3, 1), date(2027, 3, 31), status=PersonnelPaymentStatus.PAID)
            ]
        )
        with self.assertRaises(HTTPException) as ctx:
            await self._create(db, date(2027, 3, 1), date(2027, 3, 31))
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertIn("01/03/2027 al 31/03/2027", ctx.exception.detail)
        self.assertIn("pagada", ctx.exception.detail)
        db.add.assert_not_called()

    async def test_contiguous_periods_are_allowed(self) -> None:
        """01–15 ya liquidado y nuevo 16–31: contiguos, se permite."""
        db = _FakeDB(payments=[_payment(1, date(2027, 3, 1), date(2027, 3, 15))])
        created = await self._create(db, date(2027, 3, 16), date(2027, 3, 31))
        db.add.assert_called_once()
        db.commit.assert_awaited_once()
        self.assertEqual(created.period_from, date(2027, 3, 16))
        self.assertEqual(created.period_to, date(2027, 3, 31))

    async def test_sharing_one_boundary_day_overlaps(self) -> None:
        """01–15 y 15–31 comparten el día 15: es superposición."""
        db = _FakeDB(payments=[_payment(1, date(2027, 3, 1), date(2027, 3, 15))])
        with self.assertRaises(HTTPException) as ctx:
            await self._create(db, date(2027, 3, 15), date(2027, 3, 31))
        self.assertEqual(ctx.exception.status_code, 409)

    async def test_new_period_containing_existing_one_overlaps(self) -> None:
        db = _FakeDB(payments=[_payment(1, date(2027, 3, 10), date(2027, 3, 12))])
        with self.assertRaises(HTTPException) as ctx:
            await self._create(db, date(2027, 3, 1), date(2027, 3, 31))
        self.assertEqual(ctx.exception.status_code, 409)

    async def test_other_teachers_payments_do_not_block(self) -> None:
        db = _FakeDB(payments=[_payment(1, date(2027, 3, 1), date(2027, 3, 31), teacher_id=99)])
        await self._create(db, date(2027, 3, 1), date(2027, 3, 31))
        db.add.assert_called_once()

    async def test_multiple_overlaps_are_all_listed(self) -> None:
        db = _FakeDB(
            payments=[
                _payment(1, date(2027, 3, 1), date(2027, 3, 10)),
                _payment(2, date(2027, 3, 20), date(2027, 3, 25), status=PersonnelPaymentStatus.PAID),
            ]
        )
        with self.assertRaises(HTTPException) as ctx:
            await self._create(db, date(2027, 3, 5), date(2027, 3, 22))
        detail = ctx.exception.detail
        self.assertIn("01/03/2027 al 10/03/2027 (pendiente)", detail)
        self.assertIn("20/03/2027 al 25/03/2027 (pagada)", detail)


class PreviewTests(unittest.IsolatedAsyncioTestCase):
    async def _preview(self, db: _FakeDB, d_from: date, d_to: date) -> Any:
        body = PersonnelPaymentPreviewRequest(teacher_id=TEACHER_ID, period_from=d_from, period_to=d_to)
        with _calc_patch():
            return await admin_module.preview_personnel_payment(
                body=body, db=db, current_teacher=_ADMIN  # type: ignore[arg-type]
            )

    async def test_preview_returns_warning_on_partial_overlap(self) -> None:
        db = _FakeDB(payments=[_payment(1, date(2027, 3, 1), date(2027, 3, 15))])
        resp = await self._preview(db, date(2027, 3, 10), date(2027, 3, 31))
        self.assertIsNotNone(resp.overlap_warning)
        self.assertIn("01/03/2027 al 15/03/2027", resp.overlap_warning)
        self.assertEqual(resp.amount_calculated, Decimal("200.00"))

    async def test_preview_no_warning_when_contiguous(self) -> None:
        db = _FakeDB(payments=[_payment(1, date(2027, 3, 1), date(2027, 3, 15))])
        resp = await self._preview(db, date(2027, 3, 16), date(2027, 3, 31))
        self.assertIsNone(resp.overlap_warning)

    async def test_preview_no_warning_without_payments(self) -> None:
        resp = await self._preview(_FakeDB(), date(2027, 3, 1), date(2027, 3, 31))
        self.assertIsNone(resp.overlap_warning)


class PatchTests(unittest.IsolatedAsyncioTestCase):
    def _target(self, pid: int = 7, d_from: date = date(2027, 3, 1), d_to: date = date(2027, 3, 31)) -> Any:
        return SimpleNamespace(
            id=pid,
            teacher_id=TEACHER_ID,
            period_from=d_from,
            period_to=d_to,
            status=PersonnelPaymentStatus.PENDING,
            amount_calculated=Decimal("100.00"),
            adjustment=Decimal("0.00"),
            total_amount=Decimal("100.00"),
            notes=None,
        )

    async def _patch(self, db: _FakeDB, body: PersonnelPaymentUpdate, payment_id: int = 7) -> Any:
        with _calc_patch():
            return await admin_module.update_personnel_payment(
                payment_id=payment_id, body=body, db=db, current_teacher=_ADMIN  # type: ignore[arg-type]
            )

    async def test_patch_into_other_payment_409(self) -> None:
        target = self._target(7, date(2027, 3, 1), date(2027, 3, 15))
        other = _payment(8, date(2027, 3, 16), date(2027, 3, 31))
        db = _FakeDB(payments=[target, other], patch_target=target)
        with self.assertRaises(HTTPException) as ctx:
            await self._patch(db, PersonnelPaymentUpdate(period_to=date(2027, 3, 20)))
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertIn("16/03/2027 al 31/03/2027", ctx.exception.detail)
        db.commit.assert_not_awaited()
        self.assertEqual(target.period_to, date(2027, 3, 15))  # no se modificó

    async def test_patch_same_record_excludes_itself(self) -> None:
        """Achicar el período del propio registro no choca consigo mismo."""
        target = self._target(7, date(2027, 3, 1), date(2027, 3, 31))
        db = _FakeDB(payments=[target], patch_target=target)
        result = await self._patch(
            db, PersonnelPaymentUpdate(period_from=date(2027, 3, 5), period_to=date(2027, 3, 20))
        )
        self.assertEqual(result.period_from, date(2027, 3, 5))
        self.assertEqual(result.period_to, date(2027, 3, 20))
        db.commit.assert_awaited_once()
        self.assertEqual(db.overlap_queries, 1)
        sql = str(db.last_overlap_stmt.compile(compile_kwargs={"literal_binds": True}))
        self.assertIn("personnel_payments.id != 7", sql)

    async def test_patch_to_contiguous_period_allowed(self) -> None:
        target = self._target(7, date(2027, 3, 16), date(2027, 3, 31))
        other = _payment(8, date(2027, 3, 1), date(2027, 3, 15))
        db = _FakeDB(payments=[target, other], patch_target=target)
        result = await self._patch(db, PersonnelPaymentUpdate(period_to=date(2027, 4, 5)))
        self.assertEqual(result.period_to, date(2027, 4, 5))
        db.commit.assert_awaited_once()

    async def test_patch_notes_only_ignores_legacy_overlaps(self) -> None:
        """Sin cambiar el período no se revisa superposición (no se toca el histórico)."""
        target = self._target(7, date(2027, 3, 1), date(2027, 3, 20))
        legacy = _payment(8, date(2027, 3, 10), date(2027, 3, 31))  # ya superpuesto de antes
        db = _FakeDB(payments=[target, legacy], patch_target=target)
        result = await self._patch(db, PersonnelPaymentUpdate(notes="ajuste", adjustment=Decimal("10")))
        self.assertEqual(result.notes, "ajuste")
        self.assertEqual(db.overlap_queries, 0)
        db.commit.assert_awaited_once()

    async def test_patch_resending_same_period_is_not_blocked(self) -> None:
        target = self._target(7, date(2027, 3, 1), date(2027, 3, 20))
        legacy = _payment(8, date(2027, 3, 10), date(2027, 3, 31))
        db = _FakeDB(payments=[target, legacy], patch_target=target)
        await self._patch(
            db, PersonnelPaymentUpdate(period_from=date(2027, 3, 1), period_to=date(2027, 3, 20))
        )
        self.assertEqual(db.overlap_queries, 0)
        db.commit.assert_awaited_once()

    async def test_patch_integrity_error_becomes_409(self) -> None:
        target = self._target(7, date(2027, 3, 1), date(2027, 3, 15))
        db = _FakeDB(payments=[target], patch_target=target)
        db.commit = AsyncMock(side_effect=IntegrityError("stmt", {}, Exception("uq_personnel_payment_teacher_period")))
        with self.assertRaises(HTTPException) as ctx:
            await self._patch(db, PersonnelPaymentUpdate(period_to=date(2027, 3, 20)))
        self.assertEqual(ctx.exception.status_code, 409)
        db.rollback.assert_awaited_once()
        db.refresh.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
