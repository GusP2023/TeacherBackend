"""El profesor no puede estar en dos lugares: los horarios fijos se comparan por rango, no por hora de inicio."""
import unittest
from datetime import date, time, timedelta

import test_academic_calendar as base  # reutiliza la base SQLite

from app.crud import schedule as S
from app.models import Class, DayOfWeek, Event, RecoveryRequest

TUESDAY = base.MONDAY + timedelta(days=1)


class TeacherBusyTests(base.CalendarTests):
    async def _find(self, start: time, duration: int = 45, **kw) -> list:
        return await S.dated_conflicts(self.db, self.teacher.id, "tuesday", start, duration, base.MONDAY, **kw)

    def _recovery(self, day: date = TUESDAY) -> None:
        self._save(Class(teacher_id=self.teacher.id, enrollment_id=self.enrollment.id, date=day,
                         time=time(16, 0), duration=45, type="recovery"))

    async def test_overlap_without_same_start(self) -> None:
        self._recovery()
        self.assertEqual(len(await self._find(time(15, 30))), 1)   # termina 16:15
        self.assertEqual(len(await self._find(time(16, 30))), 1)   # empieza antes de que termine
        self.assertEqual(await self._find(time(15, 15)), [])       # termina justo a las 16:00
        self.assertEqual(await self._find(time(16, 45)), [])       # empieza justo al terminar

    async def test_events_and_requests_count(self) -> None:
        event = Event(organization_id=self.org.id, title="Ensayo", event_type="rehearsal", date=TUESDAY,
                      time_start=time(10, 0), duration=60, created_by_id=self.teacher.id)
        event.teachers = [self.teacher]
        self._save(event)
        self._save(RecoveryRequest(organization_id=self.org.id, enrollment_id=self.enrollment.id,
                                   teacher_id=self.teacher.id, date=TUESDAY, time=time(11, 30),
                                   duration=45, status="pending"))
        found = await self._find(time(10, 30), 90)
        self.assertEqual([c["type"] for c in found], ["event", "request"])
        self.assertIn("«Ensayo»", S.busy_message(found))

    async def test_other_weekday_and_past_do_not_block(self) -> None:
        self._recovery(TUESDAY + timedelta(days=1))
        self._recovery(TUESDAY - timedelta(days=7))
        self.assertEqual(await self._find(time(16, 0)), [])

    async def test_change_schedule_sees_other_schedules(self) -> None:
        other = self._schedule(DayOfWeek.TUESDAY, time(16, 0))
        with self.assertRaises(ValueError) as ctx:
            await S.change_schedule(self.db, self.schedule.id, DayOfWeek.TUESDAY, time(16, 30), base.MONDAY)
        self.assertIn("dos lugares", str(ctx.exception))
        self.assertTrue(other.active)


# Las pruebas heredadas ya corren en su propio archivo
for _name in [n for n in vars(base.CalendarTests) if n.startswith("test_")]:
    setattr(TeacherBusyTests, _name, None)


if __name__ == "__main__":
    unittest.main()
