"""Créditos por clases sueltas pagadas y gestión a la que pertenece un cobro."""
import unittest
from datetime import date
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

from app.models.billing_period import BillingPeriodStatus
from app.services import single_class_credits
from app.services.year_report import covered_date


class CoveredDateTests(unittest.TestCase):
    def test_a_fee_belongs_to_its_month_even_if_due_before(self):
        self.assertEqual(covered_date(2027, 1, date(2026, 12, 23)), date(2027, 1, 1))

    def test_without_month_the_due_date_decides(self):
        self.assertEqual(covered_date(None, None, date(2027, 1, 5)), date(2027, 1, 5))


class SingleClassCreditTests(unittest.IsolatedAsyncioTestCase):
    async def run_sync(self, status, granted=0, mode="recovery", balance=0, kind="clase_suelta"):
        bp = NS(id=1, enrollment_id=2, charge_type=kind, quantity=3, status=status)
        result = MagicMock()
        result.scalar_one.return_value = granted
        db = NS(get=AsyncMock(return_value=NS(id=2, credits=balance)), execute=AsyncMock(return_value=result))
        with patch.object(single_class_credits.license_service, "policy", AsyncMock(return_value={"license_mode": mode})), \
             patch.object(single_class_credits.credit_service, "apply", AsyncMock()) as apply:
            await single_class_credits.sync(db, bp)
        return [call.args[2] for call in apply.await_args_list]

    async def test_paying_grants_one_record_per_class(self):
        self.assertEqual(await self.run_sync(BillingPeriodStatus.PAID), [1, 1, 1])

    async def test_nothing_twice_nor_in_schools_without_credits(self):
        self.assertEqual(await self.run_sync(BillingPeriodStatus.PAID, granted=3), [])
        for mode in ("none", "record"):
            self.assertEqual(await self.run_sync(BillingPeriodStatus.PAID, mode=mode), [])
        self.assertEqual(await self.run_sync(BillingPeriodStatus.PAID, kind="extra"), [])
        self.assertEqual(await self.run_sync(BillingPeriodStatus.PARTIAL), [])

    async def test_voiding_only_takes_back_unused_credits(self):
        self.assertEqual(await self.run_sync(BillingPeriodStatus.PENDING, granted=3, balance=1), [-1])
        self.assertEqual(await self.run_sync(BillingPeriodStatus.PENDING, granted=3, balance=0), [])


if __name__ == "__main__":
    unittest.main()
