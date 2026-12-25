"""Quitar una licencia: no se puede si el turno ya se ocupó."""
import unittest
from datetime import date, time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

from app.models.class_model import ClassFormat, ClassType
from app.services import license_guard

DAY = date(2027, 1, 6)


def lesson(id=1, teacher=5, student=9, room=2, at=time(16, 0), duration=60):
    return NS(id=id, teacher_id=teacher, teacher=NS(name=f"Profe {teacher}"), room_id=room, schedule=None,
              date=DAY, time=at, duration=duration, format=ClassFormat.INDIVIDUAL, type=ClassType.REGULAR,
              attendance=None, enrollment=NS(student_id=student, student=NS(name=f"Alumno {student}")))


def event(lead, teachers=(5,), at=time(16, 30)):
    return NS(title="Ensayo", room_id=None, time_start=at, duration=30, lead_teacher_id=lead,
              teachers=[NS(id=t) for t in teachers])


def db_with(others=(), events=()):
    def result(items):
        mock = MagicMock()
        mock.scalars.return_value.all.return_value = list(items)
        mock.scalars.return_value.first.return_value = items[0] if items else None
        return mock
    # clase, otras clases, pedidos, inscripciones, eventos
    results = [result([lesson()]), result(others), result([]), result([]), result(events)]
    return NS(execute=AsyncMock(side_effect=results), get=AsyncMock(return_value=NS(organization_id=1)))


class LicenseRemovalTests(unittest.IsolatedAsyncioTestCase):
    async def test_another_class_on_top_blocks(self):
        other = lesson(id=2, student=7, duration=45)
        with self.assertRaisesRegex(ValueError, "Alumno 7"):
            await license_guard.ensure_can_remove(db_with(others=[other]), 1)

    async def test_an_event_in_charge_blocks(self):
        with self.assertRaisesRegex(ValueError, "encargado"):
            await license_guard.ensure_can_remove(db_with(events=[event(lead=5)]), 1)

    async def test_an_event_as_participant_only_warns(self):
        self.assertIn("Ensayo", await license_guard.ensure_can_remove(db_with(events=[event(lead=None)]), 1))

    async def test_free_slot_allows(self):
        other = lesson(id=2, at=time(17, 0))
        self.assertIsNone(await license_guard.ensure_can_remove(db_with(others=[other]), 1))


if __name__ == "__main__":
    unittest.main()
