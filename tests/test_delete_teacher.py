"""Tests unitarios con mocks para DELETE /admin/teachers/{teacher_id} y PATCH /admin/teachers/{teacher_id}."""

from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import sys
import unittest

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.api.v1.admin import (  # noqa: E402
    TEACHER_DELETION_BLOCKER_LABELS,
    TeacherAdminUpdate,
    _get_teacher_deletion_blockers,
    admin_update_teacher_profile,
    delete_org_teacher,
    router,
    update_org_teacher,
)
from app.core.logging import Actions  # noqa: E402
from app.schemas.teacher import TeacherUpdate  # noqa: E402


def _zero_counts(**overrides: int) -> dict[str, int]:
    counts = {key: 0 for key, _ in TEACHER_DELETION_BLOCKER_LABELS}
    counts.update(overrides)
    return counts


class _FakeMappingsResult:
    def __init__(self, row: dict[str, int]):
        self._row = row

    def one(self) -> dict[str, int]:
        return self._row


class _FakeResult:
    def __init__(self, *, scalar=None, mapping: dict[str, int] | None = None):
        self._scalar = scalar
        self._mapping = mapping

    def scalar_one_or_none(self):
        return self._scalar

    def scalar_one(self):
        return self._scalar

    def mappings(self) -> _FakeMappingsResult:
        return _FakeMappingsResult(self._mapping or {})


class _FakeDB:
    def __init__(self, results: list[_FakeResult], *, commit_error: Exception | None = None):
        self._results = list(results)
        self._commit_error = commit_error
        self.executed_sql: list[str] = []
        self.commit_called = 0
        self.rollback_called = 0
        self.orm_delete_called = 0

    async def execute(self, stmt):
        compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
        self.executed_sql.append(compiled)
        if not self._results:
            return _FakeResult()
        return self._results.pop(0)

    async def delete(self, obj):
        self.orm_delete_called += 1

    async def commit(self):
        self.commit_called += 1
        if self._commit_error is not None:
            raise self._commit_error

    async def rollback(self):
        self.rollback_called += 1

    async def refresh(self, obj):
        return None


def _make_teacher(
    tid: int = 2,
    *,
    email: str = "profe@escuela.com",
    role: str = "teacher",
    organization_id: int | None = 10,
    active: bool = True,
    custom_permissions: dict | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=tid,
        email=email,
        name=f"User {tid}",
        role=role,
        organization_id=organization_id,
        active=active,
        custom_permissions=custom_permissions,
    )


def _make_request() -> SimpleNamespace:
    return SimpleNamespace(headers={}, client=SimpleNamespace(host="127.0.0.1"))


class DeleteTeacherTests(unittest.IsolatedAsyncioTestCase):
    async def test_delete_success_without_references_uses_direct_sql_and_logs(self) -> None:
        admin = _make_teacher(1, email="admin@escuela.com", role="org_admin")
        target = _make_teacher(2, email="nuevo@escuela.com", role="teacher")
        db = _FakeDB([
            _FakeResult(scalar=target),
            _FakeResult(mapping=_zero_counts()),
            _FakeResult(),  # DELETE FROM teachers
        ])
        req = _make_request()

        with patch("app.api.v1.admin.log_event", new_callable=AsyncMock) as mock_log:
            res = await delete_org_teacher(request=req, teacher_id=2, db=db, current_teacher=admin)

        self.assertIsNone(res)
        self.assertEqual(db.orm_delete_called, 0)
        self.assertEqual(db.commit_called, 1)
        self.assertEqual(db.rollback_called, 0)
        self.assertTrue(any("DELETE FROM teachers" in sql for sql in db.executed_sql))

        mock_log.assert_awaited_once()
        kwargs = mock_log.await_args.kwargs
        self.assertEqual(kwargs["action"], Actions.TEACHER_DELETED)
        self.assertEqual(kwargs["teacher_id"], 1)
        self.assertEqual(kwargs["resource"], "teacher")
        self.assertEqual(kwargs["resource_id"], 2)
        self.assertIn("nuevo@escuela.com", kwargs["detail"])
        self.assertIn("role=teacher", kwargs["detail"])
        self.assertIn("organization_id=10", kwargs["detail"])

    async def test_delete_409_with_academic_references(self) -> None:
        admin = _make_teacher(1, role="org_admin")
        target = _make_teacher(2, role="teacher")
        db = _FakeDB([
            _FakeResult(scalar=target),
            _FakeResult(mapping=_zero_counts(students=3, enrollments=4, schedules=2, classes=10)),
        ])

        with patch("app.api.v1.admin.log_event", new_callable=AsyncMock) as mock_log:
            with self.assertRaises(HTTPException) as ctx:
                await delete_org_teacher(request=_make_request(), teacher_id=2, db=db, current_teacher=admin)

        self.assertEqual(ctx.exception.status_code, 409)
        detail = ctx.exception.detail
        self.assertIsInstance(detail, dict)
        self.assertIn("historial", detail["message"].lower())
        refs = {r["key"]: r for r in detail["references"]}
        self.assertEqual(set(refs.keys()), {"students", "enrollments", "schedules", "classes"})
        self.assertEqual(refs["students"]["count"], 3)
        self.assertEqual(refs["classes"]["count"], 10)
        self.assertEqual(db.commit_called, 0)
        mock_log.assert_not_awaited()

    async def test_delete_409_with_financial_and_audit_references(self) -> None:
        admin = _make_teacher(1, role="org_admin")
        target = _make_teacher(3, role="administrative")
        db = _FakeDB([
            _FakeResult(scalar=target),
            _FakeResult(mapping=_zero_counts(
                payments_created=5,
                payments_voided=1,
                personnel_payments=2,
                account_movements=7,
                expense_audit=1,
                personnel_payment_audit=3,
                credit_transactions=4,
                billing_periods=2,
            )),
        ])

        with self.assertRaises(HTTPException) as ctx:
            await delete_org_teacher(request=_make_request(), teacher_id=3, db=db, current_teacher=admin)

        self.assertEqual(ctx.exception.status_code, 409)
        refs = {r["key"]: r["count"] for r in ctx.exception.detail["references"]}
        self.assertEqual(
            refs,
            {
                "personnel_payments": 2,
                "payments_created": 5,
                "payments_voided": 1,
                "account_movements": 7,
                "expense_audit": 1,
                "personnel_payment_audit": 3,
                "credit_transactions": 4,
                "billing_periods": 2,
            },
        )
        self.assertEqual(db.commit_called, 0)

    async def test_delete_409_includes_resolvable_and_hint_for_every_key(self) -> None:
        admin = _make_teacher(1, role="org_admin")
        target = _make_teacher(4, role="teacher")
        all_ones = {key: 1 for key, _ in TEACHER_DELETION_BLOCKER_LABELS}
        db = _FakeDB([
            _FakeResult(scalar=target),
            _FakeResult(mapping=all_ones),
        ])

        with self.assertRaises(HTTPException) as ctx:
            await delete_org_teacher(request=_make_request(), teacher_id=4, db=db, current_teacher=admin)

        self.assertEqual(ctx.exception.status_code, 409)
        refs = {r["key"]: r for r in ctx.exception.detail["references"]}
        self.assertEqual(set(refs.keys()), set(all_ones.keys()))

        expected_resolvable_true = {
            "students",
            "enrollments",
            "schedules",
            "enrollment_notes",
            "event_teachers",
            "events",
            "invitations",
            "personnel_payments",
        }
        expected_resolvable_false = {
            "classes",
            "payments_created",
            "payments_voided",
            "account_movements",
            "expense_audit",
            "personnel_payment_audit",
            "credit_transactions",
            "billing_periods",
        }

        for key, ref in refs.items():
            self.assertIsInstance(ref["resolvable"], bool)
            self.assertIsInstance(ref["hint"], str)
            self.assertTrue(ref["hint"].strip())
            if key in expected_resolvable_true:
                self.assertTrue(ref["resolvable"], f"{key} should be resolvable")
            else:
                self.assertIn(key, expected_resolvable_false)
                self.assertFalse(ref["resolvable"], f"{key} should not be resolvable")

        # Verify updated non-technical labels & hints (8d)
        self.assertEqual(refs["classes"]["hint"], "Es el historial de clases de esta persona y no se puede eliminar. Desactivala.")
        for key in ("students", "enrollments", "schedules"):
            self.assertEqual(
                refs[key]["hint"],
                "Reasigná cada inscripción a otro profesor desde Alumnos (Editar inscripción) o desactivá a esta persona.",
            )
        self.assertEqual(refs["personnel_payment_audit"]["label"], "Pagos o reversiones de nómina realizados por esta persona")
        self.assertEqual(refs["expense_audit"]["label"], "Pagos o reversiones de gastos realizados por esta persona")
        self.assertEqual(refs["account_movements"]["label"], "Movimientos de caja registrados por esta persona")
        self.assertEqual(refs["payments_created"]["label"], "Cobros registrados por esta persona")
        self.assertEqual(refs["payments_voided"]["label"], "Cobros anulados por esta persona")

    async def test_delete_409_mixed_resolvable_and_non_resolvable(self) -> None:
        admin = _make_teacher(1, role="org_admin")
        target = _make_teacher(5, role="teacher")
        db = _FakeDB([
            _FakeResult(scalar=target),
            _FakeResult(mapping=_zero_counts(personnel_payments=1, students=2, payments_created=3, classes=4)),
        ])

        with self.assertRaises(HTTPException) as ctx:
            await delete_org_teacher(request=_make_request(), teacher_id=5, db=db, current_teacher=admin)

        self.assertEqual(ctx.exception.status_code, 409)
        refs = {r["key"]: r for r in ctx.exception.detail["references"]}
        self.assertEqual(set(refs.keys()), {"personnel_payments", "students", "payments_created", "classes"})
        self.assertTrue(refs["personnel_payments"]["resolvable"])
        self.assertIn("Finanzas", refs["personnel_payments"]["hint"])
        self.assertTrue(refs["students"]["resolvable"])
        self.assertFalse(refs["classes"]["resolvable"])
        self.assertFalse(refs["payments_created"]["resolvable"])
        self.assertIn("histórico", refs["payments_created"]["hint"].lower())

    async def test_non_blocking_tables_are_not_queried_as_blockers(self) -> None:
        db = _FakeDB([_FakeResult(mapping=_zero_counts())])
        blockers = await _get_teacher_deletion_blockers(db, teacher_id=99)
        self.assertEqual(blockers, [])
        self.assertEqual(len(db.executed_sql), 1)
        sql = db.executed_sql[0]

        # Non-blocking and nonexistent-in-prod tables must NOT appear in the blocker query
        for excluded in (
            "teacher_instruments",
            "teacher_availability",
            "security_logs",
            "room_assignments",
            "room_overrides",
        ):
            self.assertNotIn(excluded, sql)

        # Blocking tables (real Neon schema) must appear
        for expected in (
            "students",
            "enrollments",
            "schedules",
            "classes",
            "enrollment_notes",
            "event_teachers",
            "events",
            "invitations",
            "personnel_payments",
            "payments",
            "account_movements",
            "expense_audit",
            "personnel_payment_audit",
            "credit_transactions",
            "billing_periods",
        ):
            self.assertIn(expected, sql)

    async def test_non_org_admin_gets_403_in_route_and_handler(self) -> None:
        # 1) Direct handler call
        for role in ("teacher", "coordinator", "administrative"):
            non_admin = _make_teacher(
                1,
                role=role,
                custom_permissions={"org.manage_users": True, "org.change_teacher_role": True},
            )
            with self.assertRaises(HTTPException) as ctx:
                await delete_org_teacher(
                    request=_make_request(),
                    teacher_id=2,
                    db=_FakeDB([]),
                    current_teacher=non_admin,
                )
            self.assertEqual(ctx.exception.status_code, 403)

        # 2) Route dependency uses require_role("org_admin"), NOT require_permission
        delete_route = next(
            r for r in router.routes
            if getattr(r, "path", None) == "/teachers/{teacher_id}"
            and "DELETE" in getattr(r, "methods", set())
        )
        role_dep = delete_route.dependant.dependencies[-1].call
        for role in ("teacher", "coordinator", "administrative"):
            with self.assertRaises(HTTPException) as ctx:
                await role_dep(current_teacher=_make_teacher(1, role=role))
            self.assertEqual(ctx.exception.status_code, 403)

    async def test_null_organization_returns_400(self) -> None:
        admin = _make_teacher(1, role="org_admin", organization_id=None)
        with self.assertRaises(HTTPException) as ctx:
            await delete_org_teacher(request=_make_request(), teacher_id=2, db=_FakeDB([]), current_teacher=admin)
        self.assertEqual(ctx.exception.status_code, 400)

    async def test_self_delete_returns_400(self) -> None:
        admin = _make_teacher(1, role="org_admin")
        with self.assertRaises(HTTPException) as ctx:
            await delete_org_teacher(request=_make_request(), teacher_id=1, db=_FakeDB([]), current_teacher=admin)
        self.assertEqual(ctx.exception.status_code, 400)

    async def test_target_org_admin_returns_400(self) -> None:
        admin = _make_teacher(1, role="org_admin")
        other_admin = _make_teacher(2, role="org_admin")
        db = _FakeDB([_FakeResult(scalar=other_admin)])
        with self.assertRaises(HTTPException) as ctx:
            await delete_org_teacher(request=_make_request(), teacher_id=2, db=db, current_teacher=admin)
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("rol", ctx.exception.detail.lower())

    async def test_other_organization_returns_404(self) -> None:
        admin = _make_teacher(1, role="org_admin", organization_id=10)
        db = _FakeDB([_FakeResult(scalar=None)])
        with self.assertRaises(HTTPException) as ctx:
            await delete_org_teacher(request=_make_request(), teacher_id=99, db=db, current_teacher=admin)
        self.assertEqual(ctx.exception.status_code, 404)

    async def test_integrity_error_rolls_back_and_returns_409(self) -> None:
        admin = _make_teacher(1, role="org_admin")
        target = _make_teacher(2, role="teacher")
        db = _FakeDB(
            [
                _FakeResult(scalar=target),
                _FakeResult(mapping=_zero_counts()),
                _FakeResult(),
            ],
            commit_error=IntegrityError("DELETE", {}, Exception("fk violation")),
        )

        with patch("app.api.v1.admin.log_event", new_callable=AsyncMock) as mock_log:
            with self.assertRaises(HTTPException) as ctx:
                await delete_org_teacher(request=_make_request(), teacher_id=2, db=db, current_teacher=admin)

        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(db.rollback_called, 1)
        self.assertEqual(ctx.exception.detail["references"], [])
        mock_log.assert_not_awaited()


class PatchTeacherAdminFixesTests(unittest.IsolatedAsyncioTestCase):
    async def test_patch_demoting_last_active_org_admin_returns_400(self) -> None:
        admin = _make_teacher(1, role="org_admin")
        target_admin = _make_teacher(2, role="org_admin", active=True)
        db = _FakeDB([
            _FakeResult(scalar=target_admin),
            _FakeResult(scalar=0),  # 0 other active org_admins
        ])

        with self.assertRaises(HTTPException) as ctx:
            await update_org_teacher(
                request=_make_request(),
                teacher_id=2,
                data=TeacherAdminUpdate(role="teacher"),
                db=db,
                current_teacher=admin,
            )

        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(db.commit_called, 0)

    async def test_patch_logs_role_change_and_deactivation_and_activation(self) -> None:
        admin = _make_teacher(1, role="org_admin")
        target = _make_teacher(2, role="teacher", active=True)
        db = _FakeDB([_FakeResult(scalar=target)])

        with patch("app.api.v1.admin.log_event", new_callable=AsyncMock) as mock_log:
            await update_org_teacher(
                request=_make_request(),
                teacher_id=2,
                data=TeacherAdminUpdate(role="coordinator", active=False),
                db=db,
                current_teacher=admin,
            )

        actions = [call.kwargs["action"] for call in mock_log.await_args_list]
        self.assertEqual(actions, [Actions.TEACHER_ROLE_CHANGED, Actions.TEACHER_DEACTIVATED])

        # Reactivation logs TEACHER_ACTIVATED
        db2 = _FakeDB([_FakeResult(scalar=target)])
        with patch("app.api.v1.admin.log_event", new_callable=AsyncMock) as mock_log2:
            await update_org_teacher(
                request=_make_request(),
                teacher_id=2,
                data=TeacherAdminUpdate(active=True),
                db=db2,
                current_teacher=admin,
            )

        actions2 = [call.kwargs["action"] for call in mock_log2.await_args_list]
        self.assertEqual(actions2, [Actions.TEACHER_ACTIVATED])


def _make_full_teacher(
    tid: int = 2,
    *,
    email: str = "profe@escuela.com",
    role: str = "teacher",
    organization_id: int = 10,
    active: bool = True,
) -> SimpleNamespace:
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return SimpleNamespace(
        id=tid,
        email=email,
        name=f"User {tid}",
        phone=None,
        birthdate=None,
        bio=None,
        avatar_url=None,
        tariff_individual=Decimal("50.00"),
        tariff_group=Decimal("30.00"),
        active=active,
        is_instructor=True,
        created_at=now,
        updated_at=now,
        role=role,
        organization_id=organization_id,
        instruments=[],
        permissions={},
        custom_permissions=None,
        payment_mode="per_class",
        monthly_salary=None,
        must_change_password=False,
    )


class AdminEditTeacherEmailTests(unittest.IsolatedAsyncioTestCase):
    async def test_email_uppercase_and_spaces_normalized_and_logged(self) -> None:
        admin = _make_full_teacher(1, email="admin@escuela.com", role="org_admin")
        target = _make_full_teacher(2, email="viejo@escuela.com", role="teacher")
        updated_teacher = _make_full_teacher(2, email="nuevo@escuela.com", role="teacher")
        db = _FakeDB([
            _FakeResult(scalar=target),
            _FakeResult(scalar=None),  # no duplicate
        ])
        req = _make_request()

        payload = TeacherUpdate(email="  Nuevo@Escuela.COM  ")
        self.assertEqual(payload.email, "nuevo@escuela.com")

        with (
            patch("app.api.v1.admin.teacher_crud.update", new_callable=AsyncMock, return_value=updated_teacher) as mock_update,
            patch("app.api.v1.admin.log_event", new_callable=AsyncMock) as mock_log,
        ):
            res = await admin_update_teacher_profile(
                request=req,
                teacher_id=2,
                data=payload,
                db=db,
                current_teacher=admin,
            )

        self.assertEqual(res.email, "nuevo@escuela.com")
        passed_data = mock_update.await_args.kwargs["teacher_data"]
        self.assertEqual(passed_data.email, "nuevo@escuela.com")
        mock_log.assert_awaited_once()
        log_kwargs = mock_log.await_args.kwargs
        self.assertEqual(log_kwargs["action"], Actions.TEACHER_EMAIL_CHANGED)
        self.assertIn("old_email=viejo@escuela.com", log_kwargs["detail"])
        self.assertIn("new_email=nuevo@escuela.com", log_kwargs["detail"])

    async def test_duplicate_email_returns_409(self) -> None:
        admin = _make_full_teacher(1, email="admin@escuela.com", role="org_admin")
        target = _make_full_teacher(2, email="viejo@escuela.com", role="teacher")
        db = _FakeDB([
            _FakeResult(scalar=target),
            _FakeResult(scalar=99),  # duplicate found
        ])

        with self.assertRaises(HTTPException) as ctx:
            await admin_update_teacher_profile(
                request=_make_request(),
                teacher_id=2,
                data=TeacherUpdate(email="OTRO@escuela.com"),
                db=db,
                current_teacher=admin,
            )

        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.detail, "Ese email ya está en uso.")

    async def test_integrity_error_on_email_update_returns_409_not_500(self) -> None:
        admin = _make_full_teacher(1, email="admin@escuela.com", role="org_admin")
        target = _make_full_teacher(2, email="viejo@escuela.com", role="teacher")
        db = _FakeDB([
            _FakeResult(scalar=target),
            _FakeResult(scalar=None),
        ])

        with patch(
            "app.api.v1.admin.teacher_crud.update",
            new_callable=AsyncMock,
            side_effect=IntegrityError("UPDATE", {}, Exception("unique violation")),
        ):
            with self.assertRaises(HTTPException) as ctx:
                await admin_update_teacher_profile(
                    request=_make_request(),
                    teacher_id=2,
                    data=TeacherUpdate(email="nuevo@escuela.com"),
                    db=db,
                    current_teacher=admin,
                )

        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.detail, "Ese email ya está en uso.")
        self.assertEqual(db.rollback_called, 1)

    async def test_non_org_admin_cannot_change_another_users_email(self) -> None:
        non_admin = _make_full_teacher(1, email="sec@escuela.com", role="administrative")
        target = _make_full_teacher(2, email="viejo@escuela.com", role="teacher")
        db = _FakeDB([_FakeResult(scalar=target)])

        with self.assertRaises(HTTPException) as ctx:
            await admin_update_teacher_profile(
                request=_make_request(),
                teacher_id=2,
                data=TeacherUpdate(email="nuevo@escuela.com"),
                db=db,
                current_teacher=non_admin,
            )

        self.assertEqual(ctx.exception.status_code, 403)

    async def test_org_admin_cannot_change_another_org_admins_email(self) -> None:
        admin = _make_full_teacher(1, email="admin1@escuela.com", role="org_admin")
        other_admin = _make_full_teacher(2, email="admin2@escuela.com", role="org_admin")
        db = _FakeDB([_FakeResult(scalar=other_admin)])

        with self.assertRaises(HTTPException) as ctx:
            await admin_update_teacher_profile(
                request=_make_request(),
                teacher_id=2,
                data=TeacherUpdate(email="nuevo@escuela.com"),
                db=db,
                current_teacher=admin,
            )

        self.assertEqual(ctx.exception.status_code, 403)


if __name__ == "__main__":
    unittest.main()
