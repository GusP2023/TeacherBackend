import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from pydantic import ValidationError

from app.api.v1 import institution as api
from app.schemas.institution import PriceList


class PriceListTest(unittest.IsolatedAsyncioTestCase):
    def test_rejects_repeated_and_negative(self):
        with self.assertRaises(ValidationError):
            PriceList(rules=[{"instrument_id": 1}, {"instrument_id": 1, "monthly_fee": 5}])
        with self.assertRaises(ValidationError):
            PriceList(rules=[{"monthly_fee": -1}])
        with self.assertRaises(ValidationError):
            PriceList(discount_reasons=["Beca: total"])

    def test_cleans_reasons(self):
        self.assertEqual(PriceList(discount_reasons=[" Beca ", "beca", ""]).discount_reasons, ["Beca"])

    async def test_save_keeps_the_rest_of_the_profile(self):
        org = SimpleNamespace(profile={"logo": "x"})
        db = SimpleNamespace(get=AsyncMock(return_value=org), commit=AsyncMock())
        data = PriceList(rules=[{"level": "Inicial", "monthly_fee": 250, "enrollment_fee": 50}])
        saved = await api.save_price_list(data, db, SimpleNamespace(organization_id=1))
        self.assertEqual(org.profile["logo"], "x")
        self.assertEqual(saved["rules"][0]["monthly_fee"], 250)
        self.assertEqual(saved["discount_reasons"], api.DEFAULT_DISCOUNT_REASONS)


if __name__ == "__main__":
    unittest.main()
