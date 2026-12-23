"""Feriados sobre clases generadas y salas preparadas por materia."""
import unittest
from datetime import date, time, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.api.v1.office import calendar_marks
from app.services import holiday_sync, room_periods
from app.services.academic_calendar import OrgCalendar


class _Result:
    def __init__(self, rows):
        self.rows = rows

    def scalars(self):
        return self

    def all(self):
        return self.rows


class HolidaySyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_future_holiday_removes_the_class_and_past_ones_are_kept(self):
        tomorrow = date.today() + timedelta(days=1)
        yesterday = date.today() - timedelta(days=1)
        calendar = OrgCalendar(
            years=[(yesterday, tomorrow)], holidays={yesterday: "Pasado", tomorrow: "Feriado"}
        )
        db = AsyncMock()
        cls = SimpleNamespace(id=5, teacher_id=2)
        db.execute.return_value = _Result([cls])
        with patch.object(holiday_sync, "load_calendar", AsyncMock(return_value=calendar)):
            result = await holiday_sync.sync(db, 1)
        db.delete.assert_awaited_once_with(cls)
        self.assertEqual((result["removed"], result["teachers"]), (1, {2: 5}))

    async def test_without_holidays_nothing_is_touched(self):
        db = AsyncMock()
        with patch.object(holiday_sync, "load_calendar", AsyncMock(return_value=OrgCalendar())):
            result = await holiday_sync.sync(db, 1)
        db.delete.assert_not_called()
        self.assertEqual(result["removed"], 0)

    def test_horizon_is_the_end_of_the_second_month_ahead(self):
        self.assertEqual(holiday_sync.horizon(date(2026, 12, 22)), date(2027, 2, 28))


class CalendarMarksTests(unittest.TestCase):
    def test_holiday_wins_over_break(self):
        item = SimpleNamespace(name="Invierno", start_date=date(2027, 7, 5), end_date=date(2027, 7, 6))
        calendar = OrgCalendar(
            years=[(date(2027, 1, 1), date(2027, 12, 31))],
            holidays={date(2027, 7, 6): "Asueto"}, breaks=[item],
        )
        marks = calendar_marks(calendar, date(2027, 7, 4), date(2027, 7, 6))
        self.assertEqual([(m["kind"], m["name"]) for m in marks], [("break", "Invierno"), ("holiday", "Asueto")])


class RoomSubjectTests(unittest.TestCase):
    def test_room_accepts_its_subjects_and_a_room_without_subjects_accepts_all(self):
        piano = SimpleNamespace(instrument_id=1)
        self.assertTrue(room_periods.fits(set(), piano))
        self.assertTrue(room_periods.fits({1, 2}, piano))
        self.assertFalse(room_periods.fits({2}, piano))

    def test_occupancy_rejects_an_unprepared_room(self):
        occupancy = room_periods.Occupancy([], [], [], [], {7: {2}})
        item = SimpleNamespace(
            id=1, time=time(10), duration=45, teacher_id=1, format="individual",
            enrollment=SimpleNamespace(instrument_id=1, format="individual"),
        )
        self.assertEqual(occupancy.conflict(7, item, [date.today()]), room_periods.NOT_FOR_SUBJECT)
        self.assertIsNone(occupancy.conflict(8, item, [date.today()]))


if __name__ == "__main__":
    unittest.main()
