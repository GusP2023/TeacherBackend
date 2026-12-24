"""Choques de un evento: de qué es cada uno y la sala que la clase toma de su horario."""
import unittest
from datetime import time, timedelta
from types import SimpleNamespace

import test_academic_calendar as base  # reutiliza la base SQLite

from app.api.v1 import admin as A
from app.models import Branch, Class, Event, Room


class EventConflictTests(base.CalendarTests):
    async def test_teacher_and_room_are_told_apart(self) -> None:
        day = base.MONDAY + timedelta(days=2)
        branch = self._save(Branch(organization_id=self.org.id, name="Central"))
        rooms = [self._save(Room(organization_id=self.org.id, branch_id=branch.id, name=n))
                 for n in ("Sala 2", "Sala 3")]
        self.schedule.room_id = rooms[0].id
        self._save(Class(teacher_id=self.teacher.id, enrollment_id=self.enrollment.id,
                         schedule_id=self.schedule.id, date=day, time=time(16, 0), duration=45))
        other = Event(organization_id=self.org.id, title="Ensayo", event_type="rehearsal", date=day,
                      time_start=time(16, 0), duration=60, room_id=rooms[1].id, created_by_id=self.teacher.id)
        other.teachers = [self.teacher]
        self._save(other)

        draft = SimpleNamespace(organization_id=self.org.id, date=day, time_start=time(16, 0), duration=60,
                                room_id=rooms[0].id, teachers=[self.teacher], students=[])
        found = await A._event_conflict_details(self.db, draft)
        kinds = sorted(c["kind"] for c in found)
        self.assertEqual(kinds, ["room", "teacher", "teacher"], found)
        self.assertIn("Sala 2 ya está ocupada", " ".join(c["message"] for c in found))
        self.assertIn("«Ensayo» (Sala 3)", " ".join(c["message"] for c in found))


# Las pruebas heredadas ya corren en su propio archivo
for _name in [n for n in vars(base.CalendarTests) if n.startswith("test_")]:
    setattr(EventConflictTests, _name, None)


if __name__ == "__main__":
    unittest.main()
