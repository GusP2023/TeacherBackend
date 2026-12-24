"""Choques entre eventos: mismo día y horario con sala, profesor o alumno repetido."""
import unittest
from datetime import date, time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

from fastapi import HTTPException

from app.api.v1.admin import _ensure_no_event_clash


def event(id, at=time(16, 0), duration=60, room=None, teachers=(), students=()):
    return NS(id=id, title=f"Evento {id}", organization_id=1, date=date(2027, 1, 6), time_start=at,
              duration=duration, room_id=room,
              teachers=[NS(id=t, name=f"Profe {t}") for t in teachers],
              students=[NS(id=s, name=f"Alumno {s}") for s in students])


def db_with(*others):
    result = MagicMock()
    result.scalars.return_value.all.return_value = list(others)
    return NS(execute=AsyncMock(return_value=result))


class EventClashTests(unittest.IsolatedAsyncioTestCase):
    async def test_same_teacher_overlapping_is_rejected(self):
        with self.assertRaises(HTTPException) as error:
            await _ensure_no_event_clash(db_with(event(1, teachers=[5])), event(None, at=time(16, 30), teachers=[5]))
        self.assertEqual(error.exception.status_code, 409)
        self.assertIn("Profe 5", error.exception.detail)

    async def test_room_and_student_are_checked(self):
        for other, new in ((event(1, room=3), event(None, room=3)), (event(1, students=[9]), event(None, students=[9]))):
            with self.assertRaises(HTTPException):
                await _ensure_no_event_clash(db_with(other), new)

    async def test_back_to_back_and_unrelated_events_are_allowed(self):
        await _ensure_no_event_clash(db_with(event(1, teachers=[5])), event(None, at=time(17, 0), teachers=[5]))
        await _ensure_no_event_clash(db_with(event(1, teachers=[5])), event(None, teachers=[6]))

    async def test_an_event_does_not_clash_with_itself(self):
        await _ensure_no_event_clash(db_with(event(1, teachers=[5])), event(1, teachers=[5]), exclude_id=1)


if __name__ == "__main__":
    unittest.main()
