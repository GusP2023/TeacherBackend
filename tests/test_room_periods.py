"""Salas por período y salas no disponibles (SQLite en memoria)."""
import unittest
from datetime import date, time, timedelta

from fastapi import HTTPException
from sqlalchemy import select

from test_academic_calendar import CalendarTests
from app.api.v1 import room_periods as R
from app.crud import schedule as schedule_crud
from app.jobs import class_generator
from app.models.schedule import DayOfWeek
from app.models import Branch, Class, Enrollment, Room, Schedule, Student
from app.schemas.room_period import OutageAssignment, OutageCreate, OutageRequest, RoomPeriodCreate


def _monday(weeks: int) -> date:
    today = date.today()
    return today + timedelta(days=(7 - today.weekday()) + 7 * (weeks - 1))


class RoomPeriodTests(CalendarTests):
    async def _setup(self):
        self.teacher.organization_id = self.org.id
        branch = self._save(Branch(name="Central", organization_id=self.org.id))
        self.a = self._save(Room(name="A", branch_id=branch.id, organization_id=self.org.id, capacity=4))
        self.b = self._save(Room(name="B", branch_id=branch.id, organization_id=self.org.id, capacity=4))
        self.c = self._save(Room(name="C", branch_id=branch.id, organization_id=self.org.id, capacity=4))
        enrollment = self.s.execute(select(Enrollment)).scalars().first()
        self.schedule = self._save(Schedule(
            enrollment_id=enrollment.id, teacher_id=self.teacher.id, day="monday", time=time(15, 0),
            duration=45, valid_from=date.today(), room_id=self.a.id, active=True,
        ))
        await self._generate()

    async def _generate(self):
        await class_generator.generate_classes_for_enrollment(
            self.db, self.schedule.enrollment_id, months_ahead=2, from_date=date.today()
        )

    def _rooms(self) -> dict:
        self.s.expire_all()
        return {c.date: c.room_id for c in self.s.execute(select(Class)).scalars().all()}

    def _busy_schedule(self, room):
        student = self._save(Student(name="Beto", teacher_id=self.teacher.id))
        first = self.s.execute(select(Enrollment)).scalars().first()
        enrollment = self._save(Enrollment(
            student_id=student.id, teacher_id=self.teacher.id, instrument_id=first.instrument_id,
            enrolled_date=date.today(),
        ))
        return self._save(Schedule(
            enrollment_id=enrollment.id, teacher_id=self.teacher.id, day="monday", time=time(15, 15),
            duration=45, valid_from=date.today(), room_id=room.id, active=True,
        ))

    async def test_period_changes_only_its_dates_and_generation_follows(self) -> None:
        await self._setup()
        start, end = _monday(2), _monday(3)
        await R.create_period(RoomPeriodCreate(
            schedule_id=self.schedule.id, room_id=self.b.id, start_date=start, end_date=end
        ), db=self.db, current_teacher=self.teacher)
        rooms = self._rooms()
        self.assertEqual((rooms[_monday(1)], rooms[start], rooms[end], rooms[_monday(4)]),
                         (self.a.id, self.b.id, self.b.id, self.a.id))
        # Una clase regenerada dentro del período nace en la sala del período
        self.s.delete(self.s.execute(select(Class).where(Class.date == start)).scalars().one())
        self.s.commit()
        await self._generate()
        self.assertEqual(self._rooms()[start], self.b.id)

    async def test_period_conflict_409(self) -> None:
        await self._setup()
        self._busy_schedule(self.b)
        with self.assertRaises(HTTPException) as ctx:
            await R.create_period(RoomPeriodCreate(
                schedule_id=self.schedule.id, room_id=self.b.id, start_date=_monday(1)
            ), db=self.db, current_teacher=self.teacher)
        self.assertEqual(ctx.exception.status_code, 409)

    async def test_outage_preview_reassign_and_undo(self) -> None:
        await self._setup()
        self._busy_schedule(self.b)
        start, end = _monday(2), _monday(3)
        request = OutageRequest(room_id=self.a.id, start_date=start, end_date=end)
        preview = await R.preview_outage(request, db=self.db, current_teacher=self.teacher)
        self.assertEqual(len(preview["items"]), 1)
        options = {o["name"]: o["conflict"] for o in preview["items"][0]["options"]}
        self.assertIsNotNone(options["B"])
        self.assertIsNone(options["C"])

        def body(room):
            return OutageCreate(**request.model_dump(), assignments=[
                OutageAssignment(schedule_ids=[self.schedule.id], room_id=room.id)
            ])

        with self.assertRaises(HTTPException):
            await R.create_outage(body(self.b), db=self.db, current_teacher=self.teacher)
        outage = await R.create_outage(body(self.c), db=self.db, current_teacher=self.teacher)
        rooms = self._rooms()
        self.assertEqual((rooms[_monday(1)], rooms[start], rooms[_monday(4)]), (self.a.id, self.c.id, self.a.id))

        await R.delete_outage(outage.id, db=self.db, current_teacher=self.teacher)
        self.assertEqual(self._rooms()[start], self.a.id)

    async def test_outage_without_replacement_leaves_no_room(self) -> None:
        await self._setup()
        start = _monday(2)
        await R.create_outage(
            OutageCreate(room_id=self.a.id, start_date=start, end_date=start),
            db=self.db, current_teacher=self.teacher,
        )
        rooms = self._rooms()
        self.assertEqual((rooms[start], rooms[_monday(3)]), (None, self.a.id))


    async def test_schedule_change_keeps_room(self) -> None:
        await self._setup()
        await schedule_crud.change_schedule(
            self.db, self.schedule.id, DayOfWeek.FRIDAY, time(16, 0), date.today()
        )
        self.s.expire_all()
        new = self.s.execute(select(Schedule).where(Schedule.day == DayOfWeek.FRIDAY)).scalars().one()
        self.assertEqual(new.room_id, self.a.id)


# Los tests heredados ya corren en su módulo
for _name in [n for n in vars(CalendarTests) if n.startswith("test_")]:
    setattr(RoomPeriodTests, _name, None)
del CalendarTests

if __name__ == "__main__":
    unittest.main()
