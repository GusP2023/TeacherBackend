"""El profesor no puede estar en dos lugares: los horarios fijos se comparan por rango, no por hora de inicio."""
import unittest
from datetime import date, time, timedelta
from types import SimpleNamespace

from fastapi import HTTPException

import test_academic_calendar as base  # reutiliza la base SQLite

from app.api.v1 import admin as A
from app.api.v1 import notifications as N
from app.crud import schedule as S
from app.models import Branch, Room, Class, DayOfWeek, Event, RecoveryRequest, Teacher
from app.services import push_notifications, recovery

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


class NewRulesTests(base.CalendarTests):
    """Bloquea lo que se repite cada semana; lo puntual solo avisa."""

    async def test_one_off_things_only_warn(self) -> None:
        self._save(Class(teacher_id=self.teacher.id, enrollment_id=self.enrollment.id, date=TUESDAY,
                         time=time(16, 0), duration=45, type="recovery"))
        await S.ensure_slot_free(self.db, self.teacher.id, "tuesday", time(16, 0), 45, self.enrollment.id)

    async def test_student_cannot_be_in_two_classes(self) -> None:
        other = self._save(Teacher(name="Otra", email="o@x.com", password_hash="x", role="teacher",
                                   organization_id=self.org.id))
        with self.assertRaises(ValueError) as ctx:
            # el alumno ya tiene los lunes 15:00 con su profesor
            await S.ensure_slot_free(self.db, other.id, "monday", time(15, 15), 45, self.enrollment.id)
        self.assertIn("alumno", str(ctx.exception))

    async def test_event_over_own_class_warns_and_saves(self) -> None:
        self._save(Class(teacher_id=self.teacher.id, enrollment_id=self.enrollment.id, date=TUESDAY,
                         time=time(16, 45), duration=45))
        draft = SimpleNamespace(organization_id=self.org.id, date=TUESDAY, time_start=time(17, 0), duration=25,
                                room_id=None, teachers=[self.teacher], students=[])
        found = await A._event_conflict_details(self.db, draft)
        self.assertEqual([(c["kind"], c["blocking"]) for c in found], [("teacher", False)])
        await A._ensure_no_event_clash(self.db, draft)


class RoomTwiceTests(base.CalendarTests):
    async def test_moving_a_class_into_a_busy_room_is_rejected(self) -> None:
        branch = self._save(Branch(organization_id=self.org.id, name="Central"))
        room = self._save(Room(organization_id=self.org.id, branch_id=branch.id, name="Sala 2"))
        self._save(Class(teacher_id=self.teacher.id, enrollment_id=self.enrollment.id, date=TUESDAY,
                         time=time(16, 0), duration=45, room_id=room.id))
        moved = self._save(Class(teacher_id=self.teacher.id, enrollment_id=self.enrollment.id, date=TUESDAY,
                                 time=time(18, 0), duration=45, room_id=room.id))
        moved.time = time(16, 30)
        with self.assertRaises(HTTPException) as ctx:
            await A._ensure_room_free_for_class(self.db, moved, self.org.id)
        self.assertIn("Sala 2", ctx.exception.detail)
        moved.time = time(16, 45)
        await A._ensure_room_free_for_class(self.db, moved, self.org.id)


class PushTests(base.CalendarTests):
    async def test_latest_unread_notice_goes_to_each_phone(self) -> None:
        for token in ("ExponentPushToken[a]", "ExponentPushToken[b]"):
            await N.register_device(N.Device(token=token), db=self.db, current_teacher=self.teacher)
        recovery.add_notice(self.db, [self.teacher.id], None, "Viejo", "x")
        recovery.add_notice(self.db, [self.teacher.id], None, "Recuperación aprobada", "Ana: 05/03.")
        await self.db.commit()
        messages = await push_notifications.build_messages(self.db, [self.teacher.id])
        self.assertEqual({m["title"] for m in messages}, {"Recuperación aprobada"})
        self.assertEqual(len(messages), 2)

        await N.unregister_device("ExponentPushToken[a]", db=self.db, current_teacher=self.teacher)
        self.assertEqual(len(await push_notifications.build_messages(self.db, [self.teacher.id])), 1)


# Las pruebas heredadas ya corren en su propio archivo
for _name in [n for n in vars(base.CalendarTests) if n.startswith("test_")]:
    for _case in (TeacherBusyTests, NewRulesTests, RoomTwiceTests, PushTests):
        setattr(_case, _name, None)


if __name__ == "__main__":
    unittest.main()
