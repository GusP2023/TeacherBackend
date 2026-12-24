import unittest
from datetime import time
from types import SimpleNamespace

from app.services import institution


def row(day, mo=None, mc=None, ao=None, ac=None, closed=False):
    t = lambda v: time.fromisoformat(v) if v else None
    return SimpleNamespace(day_of_week=day, morning_open=t(mo), morning_close=t(mc),
                           afternoon_open=t(ao), afternoon_close=t(ac), is_closed=closed)


class BranchHoursTests(unittest.TestCase):
    def test_blocks_by_turn(self):
        hours = [row("tuesday", ao="14:00", ac="20:00"), row("monday", "08:00", "12:00", "14:00", "20:00"),
                 row("sunday", "08:00", "12:00", closed=True)]
        self.assertEqual(institution.branch_blocks(hours), [
            ("monday", "08:00", "12:00"), ("monday", "14:00", "20:00"), ("tuesday", "14:00", "20:00")])

    def test_teacher_limited_to_opening(self):
        opening = [("monday", "14:00", "20:00")]
        available = [("monday", "08:00", "16:00"), ("tuesday", "08:00", "16:00")]
        self.assertEqual(institution.intersect_blocks(available, opening), [("monday", "14:00", "16:00")])

    def test_general_hours_pause_only_if_nobody_opens(self):
        central = [("monday", "08:00", "12:00"), ("monday", "14:00", "20:00")]
        general = institution.general_hours(central + [("monday", "14:00", "19:00")])
        self.assertEqual((general["day_start"], general["day_end"], general["break_start"], general["break_end"]),
                         ("08:00", "20:00", "12:00", "14:00"))
        covered = institution.general_hours(central + [("saturday", "09:00", "15:00")])
        self.assertIsNone(covered["break_start"])
        self.assertEqual(covered["work_days"], ["monday", "saturday"])

    def test_outside_hours(self):
        blocks = [("monday", "08:00", "12:00"), ("monday", "12:00", "14:00"), ("monday", "16:00", "20:00")]
        self.assertIsNone(institution.outside_hours(blocks, "monday", "11:30", 60))
        self.assertIn("16:00 a 20:00", institution.outside_hours(blocks, "monday", "15:00", 45))
        self.assertIn("16:00", institution.outside_hours(blocks, "monday", "19:30", 45))
        self.assertIn("cerrado", institution.outside_hours(blocks, "sunday", "10:00", 45))


if __name__ == "__main__":
    unittest.main()
