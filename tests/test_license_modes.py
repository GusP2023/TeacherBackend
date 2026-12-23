"""Modos de licencia: cuánto crédito da, qué se descuenta al revertir y cuánto dura una clase."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.services import institution, license_service


class ResolveTests(unittest.TestCase):
    def test_existing_schools_keep_recovery(self):
        self.assertEqual(institution.resolve(None)["license_mode"], "recovery")
        self.assertEqual(institution.resolve({"institution_type": "sports"})["license_mode"], "recovery")

    def test_template_default_and_manual_choice(self):
        stored = {"institution_type": "sports", "template_license_mode": "none"}
        self.assertEqual(institution.resolve(stored)["license_mode"], "none")
        self.assertEqual(institution.resolve({**stored, "license_mode": "record"})["license_mode"], "record")

    def test_duration_by_subject(self):
        profile = institution.resolve({"class_duration": 60, "subject_durations": {"3": 90}})
        self.assertEqual(institution.duration_for(profile, 3), 90)
        self.assertEqual(institution.duration_for(profile, 4), 60)


class CreditTests(unittest.IsolatedAsyncioTestCase):
    async def _granted(self, mode):
        with patch.object(license_service, "policy", AsyncMock(return_value={"license_mode": mode})), \
                patch.object(license_service.credit_service, "apply", AsyncMock()) as apply:
            await license_service.add_license_credit(None, 1, SimpleNamespace(id=2))
        return apply.await_args.kwargs["amount"]

    async def test_only_recovery_mode_gives_credit(self):
        self.assertEqual(await self._granted("recovery"), 1)
        self.assertEqual(await self._granted("record"), 0)

    async def test_revert_undoes_what_was_given(self):
        # tx de 1 crédito, de 0, y licencia anterior al libro de créditos
        for tx, expected in ((SimpleNamespace(amount=1), -1), (SimpleNamespace(amount=0), 0), (None, -1)):
            with patch.object(license_service, "_license_tx", AsyncMock(return_value=tx)), \
                    patch.object(license_service.credit_service, "apply", AsyncMock()) as apply:
                await license_service.revert_license_credit(None, 1, SimpleNamespace(id=2))
            self.assertEqual(apply.await_args.kwargs["amount"], expected)

    async def test_none_mode_rejects_new_licenses(self):
        with patch.object(license_service, "policy", AsyncMock(return_value={"license_mode": "none"})):
            with self.assertRaises(ValueError):
                await license_service.ensure_license_allowed(None, SimpleNamespace(id=2))


class PayTests(unittest.TestCase):
    def test_licenses_only_count_when_the_school_pays_them(self):
        self.assertNotIn("credit_transactions", str(license_service.payable_clause(False)))
        sql = str(license_service.payable_clause(True))
        self.assertIn("credit_transactions", sql)
        self.assertIn("academic_break_id IS NULL", sql)


if __name__ == "__main__":
    unittest.main()
