"""
Tests con mocks (sin Neon):
- GET /admin/dashboard: nuevo KPI opcional `monthly_collected` (lo efectivamente cobrado a alumnos
  en el mes actual) sin quitar `monthly_income` (valor de clases dictadas).
- GET /enrollments/student/{id}: sin alcance solo las inscripciones propias; con alcance todas.

El FakeDB del cálculo de cobrado evalúa el WHERE real contra pagos en memoria.
"""

import sys
import unittest
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import BinaryExpression, BooleanClauseList

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.api.v1 import admin as admin_module  # noqa: E402
from app.api.v1 import enrollments as E  # noqa: E402

ORG = 10
OTHER_ORG = 77


def _eval_clause(clause: Any, row: Any) -> bool:
    if isinstance(clause, BooleanClauseList):
        return all(_eval_clause(c, row) for c in clause.clauses)
    if isinstance(clause, BinaryExpression):
        column = clause.left.name
        actual = getattr(row, column)
        if clause.operator is operators.is_:  # `col IS NULL`
            return actual is None
        return bool(clause.operator(actual, clause.right.value))
    raise AssertionError(f"Cláusula no soportada: {clause!r}")


class _ScalarResult:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalar_one(self) -> Any:
        return self._value

    def scalar_one_or_none(self) -> Any:
        return self._value

    def all(self) -> list[Any]:
        return []

    def scalars(self) -> "_ScalarResult":
        return self

    # scalars().all() ya devuelve []


def _payment(
    amount: str,
    payment_date: date,
    *,
    voided: bool = False,
    org: int = ORG,
) -> Any:
    return SimpleNamespace(
        amount=Decimal(amount),
        payment_date=payment_date,
        voided_at=datetime(2027, 3, 20) if voided else None,
        organization_id=org,
    )


class _PaymentsDB:
    """Suma los pagos en memoria que cumplen el WHERE real de la consulta."""

    def __init__(self, payments: list[Any]) -> None:
        self.payments = payments
        self.last_stmt: Any = None

    async def execute(self, stmt: Any) -> _ScalarResult:
        self.last_stmt = stmt
        total = sum(
            (p.amount for p in self.payments if _eval_clause(stmt.whereclause, p)),
            Decimal("0"),
        )
        return _ScalarResult(total)


class MonthlyCollectedCalculationTests(unittest.IsolatedAsyncioTestCase):
    async def _collected(self, payments: list[Any], month_start: date = date(2027, 3, 1)) -> float:
        db = _PaymentsDB(payments)
        return await admin_module._calculate_monthly_collected(db, ORG, month_start)  # type: ignore[arg-type]

    async def test_sums_payments_of_the_month(self) -> None:
        total = await self._collected([
            _payment("100.00", date(2027, 3, 1)),
            _payment("250.50", date(2027, 3, 15)),
            _payment("49.50", date(2027, 3, 31)),
        ])
        self.assertEqual(total, 400.0)

    async def test_excludes_other_months_by_payment_date(self) -> None:
        total = await self._collected([
            _payment("100.00", date(2027, 2, 28)),   # mes anterior
            _payment("200.00", date(2027, 3, 10)),   # mes actual
            _payment("999.00", date(2027, 4, 1)),    # mes siguiente
        ])
        self.assertEqual(total, 200.0)

    async def test_excludes_voided_payments(self) -> None:
        total = await self._collected([
            _payment("300.00", date(2027, 3, 5)),
            _payment("500.00", date(2027, 3, 6), voided=True),
        ])
        self.assertEqual(total, 300.0)

    async def test_excludes_other_organizations(self) -> None:
        total = await self._collected([
            _payment("300.00", date(2027, 3, 5)),
            _payment("700.00", date(2027, 3, 5), org=OTHER_ORG),
        ])
        self.assertEqual(total, 300.0)

    async def test_no_payments_is_zero(self) -> None:
        self.assertEqual(await self._collected([]), 0.0)

    async def test_december_range_ends_at_january_first(self) -> None:
        total = await self._collected(
            [
                _payment("10.00", date(2026, 12, 31)),
                _payment("99.00", date(2027, 1, 1)),
            ],
            month_start=date(2026, 12, 1),
        )
        self.assertEqual(total, 10.0)

    async def test_february_leap_year(self) -> None:
        total = await self._collected(
            [
                _payment("5.00", date(2028, 2, 29)),
                _payment("50.00", date(2028, 3, 1)),
            ],
            month_start=date(2028, 2, 1),
        )
        self.assertEqual(total, 5.0)

    async def test_query_uses_payment_amount_and_date_columns(self) -> None:
        db = _PaymentsDB([])
        await admin_module._calculate_monthly_collected(db, ORG, date(2027, 3, 1))  # type: ignore[arg-type]
        sql = str(db.last_stmt.compile(compile_kwargs={"literal_binds": True}))
        self.assertIn("sum(payments.amount)", sql)
        self.assertIn("payments.payment_date >= '2027-03-01'", sql)
        self.assertIn("payments.payment_date < '2027-04-01'", sql)
        self.assertIn("payments.voided_at IS NULL", sql)
        self.assertIn("teachers.organization_id = 10", sql)


class _DashboardDB:
    async def get(self, *_args):
        return None  # organización sin perfil guardado

    """Todas las consultas del dashboard devuelven 0 / listas vacías."""

    async def execute(self, _stmt: Any) -> _ScalarResult:
        return _ScalarResult(0)


class DashboardEndpointTests(unittest.IsolatedAsyncioTestCase):
    def _admin(self, org: int | None = ORG) -> Any:
        return SimpleNamespace(id=1, role="org_admin", organization_id=org, custom_permissions=None)

    async def test_dashboard_includes_monthly_collected_and_keeps_class_value(self) -> None:
        with patch.object(
            admin_module, "_calculate_monthly_collected", new=AsyncMock(return_value=1500.5)
        ) as calc:
            resp = await admin_module.get_dashboard(db=_DashboardDB(), current_teacher=self._admin())  # type: ignore[arg-type]
        self.assertEqual(resp.kpis.monthly_collected, 1500.5)
        # el valor de clases dictadas sigue presente (y distinto de lo cobrado)
        self.assertEqual(resp.kpis.monthly_income, 0.0)
        self.assertEqual(calc.await_args.args[1], ORG)
        self.assertEqual(calc.await_args.args[2], date.today().replace(day=1))

    async def test_dashboard_without_organization_has_zero_collected(self) -> None:
        resp = await admin_module.get_dashboard(db=_DashboardDB(), current_teacher=self._admin(None))  # type: ignore[arg-type]
        self.assertEqual(resp.kpis.monthly_collected, 0.0)
        self.assertEqual(resp.kpis.monthly_income, 0.0)

    def test_monthly_collected_is_optional_for_old_payloads(self) -> None:
        kpis = admin_module.DashboardKpis(
            active_students=1, active_teachers=1, classes_today=0, classes_today_unmarked=0,
            monthly_income=10.0, monthly_income_pct_marked=50,
        )
        self.assertIsNone(kpis.monthly_collected)


# ======================================================================
# GET /enrollments/student/{id}
# ======================================================================
class _StudentDB:
    def __init__(self, student_owner: int, owner_org: int | None = ORG) -> None:
        self.student = SimpleNamespace(id=5, teacher_id=student_owner)
        self.owner_org = owner_org
        self.calls = 0

    async def execute(self, stmt: Any) -> _ScalarResult:
        self.calls += 1
        if self.calls == 1:  # el alumno
            return _ScalarResult(self.student)
        return _ScalarResult(SimpleNamespace(organization_id=self.owner_org))  # dueño (ensure_teacher_access)


def _me(role: str, tid: int = 1, org: int | None = ORG) -> Any:
    return SimpleNamespace(id=tid, role=role, organization_id=org, custom_permissions=None)


class StudentEnrollmentsScopeTests(unittest.IsolatedAsyncioTestCase):
    ENROLLMENTS = [
        SimpleNamespace(id=1, teacher_id=1),
        SimpleNamespace(id=2, teacher_id=2),
        SimpleNamespace(id=3, teacher_id=3),
        SimpleNamespace(id=4, teacher_id=1),
    ]

    async def _call(self, me: Any, student_owner: int) -> list[Any]:
        db = _StudentDB(student_owner)
        with patch.object(E.enrollment, "get_by_student", new=AsyncMock(return_value=list(self.ENROLLMENTS))), \
             patch.object(E, "enrich_enrollment", new=AsyncMock(side_effect=lambda _db, e: e)):
            return await E.get_student_enrollments(student_id=5, db=db, current_teacher=me)  # type: ignore[arg-type]

    async def test_without_scope_only_own_enrollments(self) -> None:
        result = await self._call(_me("teacher", tid=1), student_owner=1)
        self.assertEqual([e.id for e in result], [1, 4])
        self.assertTrue(all(e.teacher_id == 1 for e in result))

    async def test_with_scope_all_enrollments(self) -> None:
        result = await self._call(_me("administrative", tid=9), student_owner=1)
        self.assertEqual([e.id for e in result], [1, 2, 3, 4])

    async def test_org_admin_with_scope_sees_all(self) -> None:
        result = await self._call(_me("org_admin", tid=9), student_owner=1)
        self.assertEqual(len(result), 4)

    async def test_without_scope_and_no_own_enrollments_is_empty(self) -> None:
        # dueña del alumno (id 7) sin inscripciones propias: lista vacía, no error
        result = await self._call(_me("teacher", tid=7), student_owner=7)
        self.assertEqual(result, [])

    async def test_independent_teacher_only_own(self) -> None:
        result = await self._call(_me("org_admin", tid=1, org=None), student_owner=1)
        self.assertEqual([e.id for e in result], [1, 4])


if __name__ == "__main__":
    unittest.main()
