"""Con licencia el turno queda libre; el encargado de un evento no puede tener un choque real."""
import unittest
from datetime import time
from types import SimpleNamespace as NS

from fastapi import HTTPException

from app.api.v1.admin import _event_conflict_details, _ensure_no_event_clash
from app.models.attendance import AttendanceStatus
from tests.test_event_clash import db_with, event, lesson


def licensed(**kwargs):
    item = lesson(**kwargs)
    item.attendance = NS(status=AttendanceStatus.LICENSE)
    return item


def led(item, teacher_id):
    item.lead_teacher_id = teacher_id
    return item


class LicenseFreeSlotTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_licensed_class_frees_room_teacher_and_student(self):
        new = led(event(None, room=2, teachers=[5], students=[9]), 5)
        self.assertEqual(await _event_conflict_details(db_with(classes=[licensed(room=2)]), new), [])

    async def test_lead_with_a_class_is_rejected(self):
        with self.assertRaises(HTTPException) as error:
            await _ensure_no_event_clash(db_with(classes=[lesson()]), led(event(None, teachers=[5]), 5))
        self.assertIn("encargado", error.exception.detail)

    async def test_participant_with_a_class_is_only_warned(self):
        new = event(None, teachers=[5, 6])
        details = await _event_conflict_details(db_with(classes=[lesson()]), led(new, 6))
        self.assertEqual([d["blocking"] for d in details], [False])

    async def test_lead_of_two_events_is_rejected(self):
        with self.assertRaises(HTTPException):
            await _ensure_no_event_clash(db_with(led(event(1, teachers=[5]), 5)), led(event(None, teachers=[5]), 5))


if __name__ == "__main__":
    unittest.main()
