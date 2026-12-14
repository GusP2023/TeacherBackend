"""Tests con mocks: autoría de cobros (created_by_teacher_id) y su exposición."""

from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
import sys
import unittest
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import select  # noqa: E402
from sqlalchemy.orm import configure_mappers, joinedload  # noqa: E402

from app.api.v1.admin import (  # noqa: E402
    create_payment,
    get_cash_account_ledger,
    list_payments,
    void_payment,
)
from app.models.payment import Payment, PaymentConcept, PaymentMethod  # noqa: E402
from app.models.teacher import Teacher  # noqa: E402
from app.schemas.billing import PaymentCreate, PaymentVoidRequest  # noqa: E402

NOW = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)


class _Res:
    def __init__(self, rows):
        self._rows = rows

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None

    def scalars(self):
        return SimpleNamespace(all=lambda: list(self._rows))


class _FakeDB:
    """execute() devuelve, en orden, las listas de filas dadas."""

    def __init__(self, results):
        self._results = list(results)
        self.added = []

    async def execute(self, stmt):
        return _Res(self._results.pop(0))

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        for i, o in enumerate(self.added, start=1):
            if getattr(o, "id", None) is None:
                o.id = i

    async def commit(self):
        for o in self.added:
            if getattr(o, "created_at", None) is None:
                o.created_at = NOW
            if getattr(o, "updated_at", None) is None:
                o.updated_at = NOW

    async def refresh(self, obj):
        return None


def _user(uid=7, name="Ana Cajera"):
    return SimpleNamespace(id=uid, name=name, organization_id=10, role="administrative")


def _enrollment():
    return SimpleNamespace(
        id=5,
        student=SimpleNamespace(name="Alumno Uno"),
        instrument=SimpleNamespace(name="Piano"),
    )


def _fake_payment(pid, creator, *, voided=False, batch=None, day=1):
    return SimpleNamespace(
        id=pid,
        enrollment_id=5,
        billing_period_id=None,
        billing_period=None,
        account_id=1,
        account=SimpleNamespace(name="Caja"),
        amount=Decimal("50.00"),
        concept=PaymentConcept.EXTRA,
        payment_date=date(2026, 1, day),
        payment_method=PaymentMethod.EFECTIVO,
        notes=None,
        reference=None,
        payment_batch_id=batch,
        enrollment=_enrollment(),
        voided_at=NOW if voided else None,
        voided_by=SimpleNamespace(name="Anulador") if voided else None,
        voided_by_teacher_id=1 if voided else None,
        void_reason="x" if voided else None,
        created_by=SimpleNamespace(name=creator) if creator else None,
        created_at=NOW.replace(day=day),
        updated_at=NOW,
    )


class CreatePaymentTests(unittest.IsolatedAsyncioTestCase):
    def _data(self, **extra):
        return PaymentCreate(
            enrollment_id=5,
            amount=Decimal("50.00"),
            concept="extra",
            payment_date=date(2026, 1, 5),
            payment_method="efectivo",
            account_id=1,
            **extra,
        )

    async def test_saves_authenticated_user_as_author(self):
        db = _FakeDB([[SimpleNamespace(id=1, name="Caja")], [_enrollment()]])
        user = _user(uid=7, name="Ana Cajera")
        res = await create_payment(data=self._data(), db=db, current_teacher=user)
        self.assertEqual(db.added[0].created_by_teacher_id, 7)
        self.assertEqual(res.created_by_teacher_name, "Ana Cajera")

    def test_client_cannot_send_author(self):
        self.assertNotIn("created_by_teacher_id", PaymentCreate.model_fields)
        data = PaymentCreate(
            enrollment_id=5, amount=Decimal("1.00"), concept="extra",
            payment_date=date(2026, 1, 5), account_id=1, created_by_teacher_id=999,
        )
        self.assertFalse(hasattr(data, "created_by_teacher_id"))

    async def test_forged_author_is_ignored_end_to_end(self):
        db = _FakeDB([[SimpleNamespace(id=1, name="Caja")], [_enrollment()]])
        data = PaymentCreate(
            enrollment_id=5, amount=Decimal("50.00"), concept="extra",
            payment_date=date(2026, 1, 5), account_id=1, created_by_teacher_id=999,
        )
        await create_payment(data=data, db=db, current_teacher=_user(uid=7))
        self.assertEqual(db.added[0].created_by_teacher_id, 7)


class PaymentResponseTests(unittest.IsolatedAsyncioTestCase):
    async def test_list_includes_author_and_none_for_null(self):
        db = _FakeDB([[_fake_payment(1, "Ana Cajera"), _fake_payment(2, None)]])
        res = await list_payments(db=db, current_teacher=_user())
        self.assertEqual([r.created_by_teacher_name for r in res], ["Ana Cajera", None])

    async def test_void_includes_author_and_none_for_null(self):
        for creator, expected in (("Ana Cajera", "Ana Cajera"), (None, None)):
            p = _fake_payment(1, creator)
            db = _FakeDB([[p]])
            res = await void_payment(
                payment_id=1, body=PaymentVoidRequest(reason="error"),
                db=db, current_teacher=_user(uid=9, name="Anulador"),
            )
            self.assertEqual(res.created_by_teacher_name, expected)
            self.assertEqual(res.voided_by_teacher_name, "Anulador")


class LedgerTests(unittest.IsolatedAsyncioTestCase):
    async def test_ledger_author_grouped_and_missing(self):
        account = SimpleNamespace(id=1, opening_balance=Decimal("0.00"))
        # Lote de 2 pagos (autor del primero = Ana) + un pago histórico sin autor
        p1 = _fake_payment(1, "Ana Cajera", batch="B1", day=1)
        p2 = _fake_payment(2, "Otro", batch="B1", day=2)
        p3 = _fake_payment(3, None, day=3)
        db = _FakeDB([[account], [p1, p2, p3], [], [], [], [], []])
        res = await get_cash_account_ledger(
            account_id=1, from_date=None, to_date=None, page=1, page_size=25,
            db=db, current_teacher=_user(),
        )
        by_group = {i.is_grouped: i for i in res.items if i.type == "cobro" and (i.is_grouped or i.created_by_name is None)}
        self.assertEqual(by_group[True].created_by_name, "Ana Cajera")
        self.assertEqual(by_group[True].group_count, 2)
        self.assertEqual(sorted(s.created_by_name for s in by_group[True].sub_items), ["Ana Cajera", "Otro"])
        self.assertIsNone(by_group[False].created_by_name)


class MappingTests(unittest.TestCase):
    def test_no_ambiguous_foreign_keys(self):
        configure_mappers()  # lanzaría AmbiguousForeignKeysError
        stmt = (
            select(Payment)
            .options(
                joinedload(Payment.created_by),
                joinedload(Payment.voided_by),
            )
            .join(Teacher, Teacher.id == Payment.created_by_teacher_id)
        )
        sql = str(stmt)
        self.assertIn("payments.created_by_teacher_id", sql)

    def test_relationships_use_distinct_fks(self):
        configure_mappers()
        cb = Payment.created_by.property.local_columns
        vb = Payment.voided_by.property.local_columns
        self.assertEqual({c.name for c in cb}, {"created_by_teacher_id"})
        self.assertEqual({c.name for c in vb}, {"voided_by_teacher_id"})


if __name__ == "__main__":
    unittest.main()
