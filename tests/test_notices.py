"""Avisos: uno solo por evento mientras no se lea, y marcar leídos de a uno."""
import unittest
from datetime import date
from typing import Any

from sqlalchemy import select

import test_academic_calendar as base  # reutiliza la base SQLite

from app.api.v1 import recovery as R
from app.models import Teacher, TeacherNotice
from app.services import recovery


class NoticeTests(base.CalendarTests):
    def _teacher(self) -> Any:
        return self._save(Teacher(
            name="Luis", email="l@x.com", password_hash="x", role="teacher", organization_id=self.org.id
        ))

    def _rows(self) -> list:
        return list(self.s.execute(select(TeacherNotice).order_by(TeacherNotice.id)).scalars())

    async def test_event_notices_collapse_into_one(self) -> None:
        profe = self._teacher()
        old = recovery.when(date(2026, 12, 24), __import__("datetime").time(16, 0))
        recovery.add_notice(self.db, [profe.id], None, "Nuevo evento: Taller", f"{old}.")
        # Otro evento con el mismo nombre en otra fecha no se toca
        recovery.add_notice(self.db, [profe.id], None, "Nuevo evento: Taller", "31/12 a las 16:00.")
        await self.db.commit()

        unseen = await recovery.supersede_event_notices(self.db, [profe.id], "Taller", old)

        self.assertEqual(unseen, {profe.id})
        self.assertEqual([n.body for n in self._rows()], ["31/12 a las 16:00."])

    async def test_mark_one_as_read(self) -> None:
        profe = self._teacher()
        recovery.add_notice(self.db, [profe.id], None, "Uno", "a")
        recovery.add_notice(self.db, [profe.id], None, "Dos", "b")
        await self.db.commit()
        first, second = self._rows()

        await R.read_notice(first.id, db=self.db, current_teacher=profe)

        self.s.expire_all()
        self.assertIsNotNone(first.read_at)
        self.assertIsNone(second.read_at)


# Las pruebas heredadas ya corren en su propio archivo
for _name in [n for n in dir(base.CalendarTests) if n.startswith("test_")]:
    setattr(NoticeTests, _name, None)


if __name__ == "__main__":
    unittest.main()
