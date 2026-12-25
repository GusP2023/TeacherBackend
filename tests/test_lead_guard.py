"""El encargado de un evento no puede recibir una clase o recuperación a esa hora."""
import unittest
from datetime import date, time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

from app.services import lead_guard

DAY = date(2027, 1, 6)


def db_with(*events):
    result = MagicMock()
    result.scalars.return_value.all.return_value = list(events)
    return NS(execute=AsyncMock(return_value=result))


class LeadGuardTests(unittest.IsolatedAsyncioTestCase):
    event = NS(title="Recital", time_start=time(16, 0), duration=120)

    async def test_overlap_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "Recital"):
            await lead_guard.ensure_not_leading(db_with(self.event), 5, DAY, time(17, 30), 45)

    async def test_back_to_back_is_allowed(self):
        await lead_guard.ensure_not_leading(db_with(self.event), 5, DAY, time(18, 0), 45)


if __name__ == "__main__":
    unittest.main()
