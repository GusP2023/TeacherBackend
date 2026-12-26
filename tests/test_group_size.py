"""Máximo de alumnos por grupo (escuela y materia) y validación de un horario con fecha de inicio."""
import unittest
from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

from app.crud import schedule
from app.models.enrollment import ClassFormat
from app.schemas.institution import InstitutionProfileUpdate
from app.services import institution


class GroupSizeTests(unittest.TestCase):
    def test_subject_value_wins_over_the_school_one(self):
        profile = institution.resolve({"max_group_size": 12, "subject_group_sizes": {"3": 25}})
        self.assertEqual(institution.group_size_for(profile, 3), 25)
        self.assertEqual(institution.group_size_for(profile, 4), 12)

    def test_schools_without_the_setting_keep_four(self):
        self.assertEqual(institution.group_size_for(institution.resolve(None), 1), 4)

    def test_values_out_of_range_are_rejected(self):
        for data in ({"max_group_size": 1}, {"subject_group_sizes": {1: 101}}):
            with self.assertRaises(ValueError):
                InstitutionProfileUpdate(**data)

    def test_events_are_compared_until_the_end_of_the_start_month(self):
        self.assertEqual(institution.end_of_month(date(2027, 2, 10)), date(2027, 2, 28))


class ValidateSlotTests(unittest.IsolatedAsyncioTestCase):
    async def test_free_slot_with_start_date(self):
        db = AsyncMock()
        result = MagicMock()
        result.scalars.return_value.all.return_value = []
        db.execute.return_value = result
        profile = institution.resolve({"max_group_size": 12})
        with patch.object(schedule.institution, "get_profile", AsyncMock(return_value=profile)), \
                patch.object(schedule, "dated_conflicts", AsyncMock(return_value=[])) as dated:
            answer = await schedule.validate_slot_availability(
                db, 1, "monday", "10:00", ClassFormat.GROUP, from_date=date(2027, 3, 10),
            )
        self.assertEqual((answer["available"], answer["max_students"]), (True, 12))
        self.assertEqual(dated.await_args.kwargs["to_date"], date(2027, 3, 31))


if __name__ == "__main__":
    unittest.main()
