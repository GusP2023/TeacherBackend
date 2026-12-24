"""Encargado de evento: tiene que ser uno de sus profesores y define el rol que ve cada uno."""
import unittest
from datetime import date, time
from types import SimpleNamespace

from fastapi import HTTPException

from app.api.v1.admin import _ensure_lead_in_event
from app.api.v1.teachers import event_for_teacher


class EventLeadTests(unittest.TestCase):
    def test_lead_must_be_in_the_event(self):
        teachers = [SimpleNamespace(id=1)]
        _ensure_lead_in_event(None, teachers)
        _ensure_lead_in_event(1, teachers)
        with self.assertRaises(HTTPException):
            _ensure_lead_in_event(2, teachers)

    def test_role_shown_to_each_teacher(self):
        event = SimpleNamespace(id=1, title="Ensayo", date=date(2027, 1, 5), time_start=time(16), duration=60,
                                room=None, lead_teacher_id=1)
        self.assertEqual(event_for_teacher(event, 1)["role"], "Encargado")
        self.assertEqual(event_for_teacher(event, 2)["role"], "Asistente")
        event.lead_teacher_id = None
        self.assertIsNone(event_for_teacher(event, 1)["role"])


if __name__ == "__main__":
    unittest.main()
