"""Mensualidad del independiente: quién la ve, cuota, cobro del mes, pagos sin duplicar y anulación."""
import unittest
from datetime import date
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import select

import test_academic_calendar as base  # reutiliza la base SQLite

from app.api.v1 import tuition as T
from app.models import CashAccount, Subscription

TODAY = date.today()


class TuitionTests(base.CalendarTests):
    def _prepare(self) -> None:
        self._save(Subscription(organization_id=self.org.id, plan="independent_free", status="active"))
        self.enrollment.enrolled_date = date(TODAY.year, TODAY.month, 1)
        self.s.commit()
        self.me.name = self.teacher.name

    async def _rows(self) -> list:
        return (await T.month_fees(TODAY.year, TODAY.month, db=self.db, current_teacher=self.me))["rows"]

    async def test_only_independents(self) -> None:
        self._save(Subscription(organization_id=self.org.id, plan="school", status="active"))
        with self.assertRaises(HTTPException) as ctx:
            await T._independent(db=self.db, current_teacher=self.me)
        self.assertEqual(ctx.exception.status_code, 403)

    async def test_per_class_until_chosen(self) -> None:
        self._prepare()
        self.assertEqual(await T.get_status(db=self.db, current_teacher=self.me),
                         {"available": True, "monthly": False})
        self.assertIsNone((await self._rows())[0]["period_id"])

    async def test_fee_charge_payments_and_void(self) -> None:
        self._prepare()
        await T.set_mode(T.Mode(monthly=True), db=self.db, current_teacher=self.me)
        await self._rows()  # genera el mes con cuota 0
        await T.set_fee(self.enrollment.id, T.Fee(fee=Decimal("200")), db=self.db, current_teacher=self.me)
        row = (await self._rows())[0]
        self.assertEqual((row["amount"], row["paid"]), (200.0, 0.0))

        payment = T.TuitionPayment(amount=Decimal("150"), payment_date=TODAY, request_id="abcdefgh1")
        first = await T.pay(row["period_id"], payment, db=self.db, current_teacher=self.me)
        again = await T.pay(row["period_id"], payment, db=self.db, current_teacher=self.me)
        self.assertEqual(first, again)
        self.assertEqual((await self._rows())[0]["paid"], 150.0)
        self.assertEqual(len(self.s.execute(select(CashAccount)).scalars().all()), 1)

        with self.assertRaises(HTTPException) as ctx:
            await T.pay(row["period_id"], payment.model_copy(update={"request_id": "abcdefgh2"}),
                        db=self.db, current_teacher=self.me)
        self.assertEqual(ctx.exception.status_code, 400)

        await T.void(first["payment_id"], db=self.db, current_teacher=self.me)
        self.assertEqual((await self._rows())[0]["paid"], 0.0)


# Las pruebas heredadas ya corren en su propio archivo
for _name in [n for n in vars(base.CalendarTests) if n.startswith("test_")]:
    setattr(TuitionTests, _name, None)


if __name__ == "__main__":
    unittest.main()
