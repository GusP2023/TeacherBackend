"""Pedidos de recuperación: quién propone, créditos reservados, resolución, parciales y avisos."""
import unittest
from datetime import date, time, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from sqlalchemy import select

import test_academic_calendar as base  # reutiliza la base SQLite

from app.api.v1 import classes as C
from app.api.v1 import recovery as R
from app.models import Class, RecoveryRequest, Subscription, Teacher, TeacherNotice
from app.schemas.class_schema import ClassCreate
from app.services import recovery

DAY = base.MONDAY + timedelta(days=2)
PART = {"date": str(DAY), "time": "10:00", "minutes": 15}


class RecoveryRequestTests(base.CalendarTests):
    def setUp(self) -> None:
        super().setUp()
        for target in (R, C):
            patcher = patch.object(target, "notify_data_change", AsyncMock())
            patcher.start()
            self.addCleanup(patcher.stop)
        push = patch.object(recovery, "push", AsyncMock())
        push.start()
        self.addCleanup(push.stop)

    def _prepare(self) -> None:
        self.profe = self._save(Teacher(
            name="Luis", email="l@x.com", password_hash="x", role="teacher", organization_id=self.org.id
        ))
        self.enrollment.teacher_id = self.profe.id
        self.enrollment.credits = 1
        self.s.commit()

    async def _propose(self, at: time = time(10, 0)) -> Any:
        data = R.RequestCreate(enrollment_id=self.enrollment.id, date=DAY, time=at, duration=45)
        return await R.create_request(data, db=self.db, current_teacher=self.profe)

    def _data(self, **kw: Any) -> ClassCreate:
        return ClassCreate(enrollment_id=self.enrollment.id, teacher_id=self.profe.id, date=DAY,
                           time=time(10, 0), duration=45, **kw)

    async def test_who_needs_approval(self) -> None:
        self._prepare()
        self.assertTrue(await recovery.needs_approval(self.db, self.profe))
        self.assertFalse(await recovery.needs_approval(self.db, self.me))  # dirección
        self._save(Subscription(organization_id=self.org.id, plan="independent_paid", status="active"))
        self.assertFalse(await recovery.needs_approval(self.db, self.profe))

    async def test_school_can_turn_approval_off(self) -> None:
        self._prepare()
        self.org.profile = {"recovery_needs_approval": False}
        self.s.commit()
        self.assertFalse(await recovery.needs_approval(self.db, self.profe))
        await C.create_recovery_class(self._data(), db=self.db, current_teacher=self.profe)

    async def test_teacher_cannot_create_directly_except_from_partials(self) -> None:
        self._prepare()
        with self.assertRaises(HTTPException) as ctx:
            await C.create_recovery_class(self._data(), db=self.db, current_teacher=self.profe)
        self.assertEqual(ctx.exception.status_code, 403)
        created = await C.create_recovery_class(
            self._data(partial_sessions=[PART]), db=self.db, current_teacher=self.profe
        )
        rows = await R.unverified_partials(db=self.db, current_teacher=self.me)
        self.assertEqual([r["class_id"] for r in rows], [created.id])
        await R.verify_partials(created.id, db=self.db, current_teacher=self.me)
        self.assertEqual(await R.unverified_partials(db=self.db, current_teacher=self.me), [])

    async def test_request_reserves_credit_and_is_not_duplicated(self) -> None:
        self._prepare()
        first = await self._propose()
        self.assertEqual((await self._propose())["id"], first["id"])  # reintento sin conexión
        with self.assertRaises(HTTPException) as ctx:
            await self._propose(time(11, 0))
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(self.s.execute(select(Class)).scalars().all(), [])
        self.assertEqual(self.enrollment.credits, 1)

    async def test_approve_creates_class_and_keeps_pending_partials(self) -> None:
        self._prepare()
        self.enrollment.partial_sessions = [PART]
        self.s.commit()
        item = await self._propose()
        await R.approve_request(item["id"], R.Approve(time=time(17, 0)), db=self.db, current_teacher=self.me)
        created = self.s.execute(select(Class)).scalars().one()
        self.assertEqual((created.time, created.partial_sessions), (time(17, 0), []))
        self.s.refresh(self.enrollment)
        self.assertEqual((self.enrollment.credits, self.enrollment.partial_sessions), (0, [PART]))
        notice = self.s.execute(select(TeacherNotice)).scalars().one()
        self.assertEqual(notice.teacher_id, self.profe.id)
        self.assertIn("otro horario", notice.title)
        with self.assertRaises(HTTPException) as ctx:
            await R.reject_request(item["id"], R.Reject(), db=self.db, current_teacher=self.me)
        self.assertEqual(ctx.exception.status_code, 409)

    async def test_reject_frees_the_credit(self) -> None:
        self._prepare()
        item = await self._propose()
        await R.reject_request(item["id"], R.Reject(reason="No hay sala"), db=self.db, current_teacher=self.me)
        self.assertEqual(await recovery.reserved_credits(self.db, self.enrollment.id), 0)
        self.assertIn("No hay sala", self.s.execute(select(TeacherNotice)).scalars().one().body)

    async def test_only_secretary_resolves(self) -> None:
        self._prepare()
        with self.assertRaises(HTTPException) as ctx:
            R._secretary(self.profe)
        self.assertEqual(ctx.exception.status_code, 403)


# Las pruebas heredadas ya corren en su propio archivo
for _name in [n for n in vars(base.CalendarTests) if n.startswith("test_")]:
    setattr(RecoveryRequestTests, _name, None)


if __name__ == "__main__":
    unittest.main()
