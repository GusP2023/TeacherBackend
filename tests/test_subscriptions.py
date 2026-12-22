"""Suscripciones: estados, solo lectura, plan gratuito, automatismos y endpoints del superadmin."""
import unittest
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy import select

from test_academic_calendar import CalendarTests, MONDAY  # reutiliza la base SQLite

from app.api.v1 import superadmin as SA
from app.core import security
from app.core.config import settings
from app.core.security import require_superadmin
from app.crud import student as student_crud
from app.jobs.class_generator import generate_monthly_classes
from app.models import Class, Student, Subscription, Teacher
from app.schemas.student import StudentCreate
from app.schemas.subscription import ArchiveRequest, PaymentCreate, SchoolCreate, SubscriptionUpdate
from app.services import subscriptions

TODAY = date.today()


class SubscriptionTests(CalendarTests):
    def setUp(self) -> None:
        super().setUp()
        patcher = patch.object(settings, "SUBSCRIPTION_ENFORCEMENT", True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _sub(self, **kw: Any) -> Subscription:
        data: dict[str, Any] = dict(organization_id=self.org.id, plan="school", status="trial", grace_days=7)
        data.update(kw)
        return self._save(Subscription(**data))

    async def _request(self, method: str, path: str = "/api/v1/students/", **teacher: Any) -> Any:
        request = SimpleNamespace(method=method, scope={"route": SimpleNamespace(path=path)})
        obj = SimpleNamespace(
            active=True, must_change_password=False, organization_id=self.org.id,
            is_superadmin=False, **teacher
        )

        async def by_email(_db: Any, _email: str) -> Any:
            return obj

        with patch.object(security, "decode_token", return_value={"sub": "a@x.com"}), \
                patch("app.crud.teacher.get_by_email", by_email):
            return await security.get_current_teacher(
                request, SimpleNamespace(credentials="t"), self.db
            )

    def test_states(self) -> None:
        sub = Subscription(plan="school", status="trial", grace_days=7, trial_ends_at=TODAY)
        for days, state in ((0, "trial"), (1, "grace"), (7, "grace"), (8, "expired")):
            self.assertEqual(subscriptions.compute_state(sub, TODAY + timedelta(days=days)), state)
        sub.status, sub.period_ends_at = "active", None  # pago único
        self.assertEqual(subscriptions.compute_state(sub, TODAY + timedelta(days=999)), "active")
        sub.status = "suspended"
        self.assertEqual(subscriptions.compute_state(sub), "suspended")
        self.assertEqual(subscriptions.add_months(date(2026, 8, 31), 6), date(2027, 2, 28))

    async def test_expired_school_is_read_only(self) -> None:
        self._sub(trial_ends_at=TODAY - timedelta(days=30))
        await self._request("GET")
        with self.assertRaises(HTTPException) as ctx:
            await self._request("POST")
        self.assertEqual(ctx.exception.status_code, 402)
        for path in ("/api/v1/teachers/me/change-password", "/api/v1/sync/initial"):
            await self._request("POST", path)
        # Las rutas permitidas tienen que existir tal cual en la app
        from app.main import app
        real = {(m, r.path) for r in app.routes for m in getattr(r, "methods", None) or ()}
        self.assertLessEqual(security.READ_ONLY_ALLOWED_ROUTES, real)
        with patch.object(settings, "SUBSCRIPTION_ENFORCEMENT", False):
            await self._request("POST")
            self.assertIsNone(await subscriptions.profile(self.db, self.org.id))

    async def test_grace_and_missing_subscription_can_write(self) -> None:
        await self._request("POST")
        self._sub(trial_ends_at=TODAY - timedelta(days=3))
        await self._request("POST")
        self.assertEqual((await subscriptions.profile(self.db, self.org.id))["state"], "grace")

    async def test_expired_school_gets_no_automatic_classes(self) -> None:
        sub = self._sub(trial_ends_at=TODAY - timedelta(days=30))
        await generate_monthly_classes(self.db, from_date=MONDAY)
        self.assertEqual(self.s.execute(select(Class)).scalars().all(), [])
        sub.trial_ends_at = TODAY
        self.s.commit()
        await generate_monthly_classes(self.db, from_date=MONDAY)
        self.assertTrue(self.s.execute(select(Class)).scalars().all())

    async def test_free_plan_limits(self) -> None:
        self._sub(plan="independent_free", status="active", student_limit=2)
        data = StudentCreate(name="Beto", teacher_id=self.teacher.id)
        await student_crud.create(self.db, data)  # segundo alumno: entra
        with self.assertRaises(HTTPException) as ctx:
            await student_crud.create(self.db, data)
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(len(self.s.execute(select(Student)).scalars().all()), 2)
        with self.assertRaises(HTTPException):
            await subscriptions.ensure_can_add_staff(self.db, self.org.id)
        profile = await subscriptions.profile(self.db, self.org.id)
        self.assertEqual((profile["panel_enabled"], profile["student_limit"]), (False, 2))

    async def test_superadmin_only(self) -> None:
        with self.assertRaises(HTTPException) as ctx:
            await require_superadmin(SimpleNamespace(is_superadmin=False))
        self.assertEqual(ctx.exception.status_code, 403)

    async def test_superadmin_creates_school_pays_and_archives(self) -> None:
        created = await SA.create_organization(
            SchoolCreate(name="Nueva", admin_email="d@x.com", admin_name="Dora"), db=self.db
        )
        org = created.organization
        self.assertEqual((org.teachers, org.subscription.state), (1, "trial"))
        self.assertEqual(org.subscription.trial_ends_at, subscriptions.add_months(TODAY, 6))

        me = SimpleNamespace(id=self.teacher.id)
        end = TODAY + timedelta(days=30)
        await SA.create_payment(
            org.id, PaymentCreate(amount=Decimal("100"), paid_at=TODAY, period_from=TODAY, period_to=end),
            db=self.db, current_teacher=me,
        )
        sub = await subscriptions.get(self.db, org.id)
        self.assertEqual((sub.status, sub.period_ends_at), ("active", end))
        self.assertEqual(len(await SA.list_payments(org.id, db=self.db)), 1)

        row = await SA.archive_organization(org.id, ArchiveRequest(archived=True), db=self.db)
        self.assertEqual(row.subscription.state, "archived")
        row = await SA.archive_organization(org.id, ArchiveRequest(archived=False), db=self.db)
        self.assertEqual(row.subscription.state, "active")

    async def test_reactivation_generates_classes(self) -> None:
        self._sub(status="suspended")
        await SA.put_subscription(
            self.org.id, SubscriptionUpdate(plan="school", status="active"), db=self.db
        )
        self.assertTrue(self.s.execute(select(Class)).scalars().all())

    async def test_create_superadmin(self) -> None:
        from app.scripts.manage_org import create_superadmin
        await create_superadmin(self.db, "yo@x.com", "Yo")
        me = self.s.execute(select(Teacher).where(Teacher.email == "yo@x.com")).scalars().one()
        self.assertEqual((me.is_superadmin, me.organization_id), (True, None))
        # Sin tarifas cargadas (0) el perfil debe poder responderse: sin esto el login del panel da 500
        from app.schemas.teacher import TeacherResponse
        self.assertEqual(TeacherResponse.model_validate(me).tariff_individual, 0)


# Los tests heredados ya corren en su módulo
for _name in [n for n in vars(CalendarTests) if n.startswith("test_")]:
    setattr(SubscriptionTests, _name, None)
del CalendarTests

if __name__ == "__main__":
    unittest.main()
