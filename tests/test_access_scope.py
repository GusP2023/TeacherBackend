"""Tests unitarios con mocks para el permiso org.access_all_teachers y app.core.access_scope."""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.access_scope import (  # noqa: E402
    SCOPE_PERMISSION,
    TeacherScopeSubject,
    ensure_teacher_access,
    has_org_scope,
)
from app.core.permissions import PERMISSION_DEFAULTS, resolve_permissions  # noqa: E402


class _FakeResult:
    def __init__(self, scalar: Any = None) -> None:
        self._scalar = scalar

    def scalar_one_or_none(self) -> Any:
        return self._scalar


class _FakeDB:
    def __init__(self, results: list[_FakeResult] | None = None) -> None:
        self._results: list[_FakeResult] = list(results or [])
        self.execute_calls: int = 0
        self.executed_sql: list[str] = []

    async def execute(self, stmt: Any) -> _FakeResult:
        self.execute_calls += 1
        self.executed_sql.append(
            str(stmt.compile(compile_kwargs={"literal_binds": True}))
        )
        if not self._results:
            return _FakeResult()
        return self._results.pop(0)


def _make_teacher(
    tid: int = 1,
    *,
    role: str = "teacher",
    organization_id: int | None = 10,
    custom_permissions: dict[str, Any] | None = None,
) -> TeacherScopeSubject:
    return cast(
        TeacherScopeSubject,
        SimpleNamespace(
            id=tid,
            role=role,
            organization_id=organization_id,
            custom_permissions=custom_permissions,
        ),
    )


class AccessScopeTests(unittest.IsolatedAsyncioTestCase):
    def test_permission_defaults_contain_scope_permission_for_all_roles(self) -> None:
        expected_roles = ("org_admin", "administrative", "coordinator", "teacher")
        for role in expected_roles:
            self.assertIn(SCOPE_PERMISSION, PERMISSION_DEFAULTS[role])

        self.assertTrue(PERMISSION_DEFAULTS["org_admin"][SCOPE_PERMISSION])
        self.assertTrue(PERMISSION_DEFAULTS["administrative"][SCOPE_PERMISSION])
        self.assertTrue(PERMISSION_DEFAULTS["coordinator"][SCOPE_PERMISSION])
        self.assertFalse(PERMISSION_DEFAULTS["teacher"][SCOPE_PERMISSION])

    def test_resolve_permissions_overrides_and_unknown_keys(self) -> None:
        teacher_with_override = resolve_permissions(
            "teacher",
            10,
            {SCOPE_PERMISSION: True},
        )
        self.assertTrue(teacher_with_override[SCOPE_PERMISSION])

        coordinator_with_override = resolve_permissions(
            "coordinator",
            10,
            {SCOPE_PERMISSION: False},
        )
        self.assertFalse(coordinator_with_override[SCOPE_PERMISSION])

        with_unknown_key = resolve_permissions(
            "teacher",
            10,
            {"org.nonexistent_permission": True},
        )
        self.assertNotIn("org.nonexistent_permission", with_unknown_key)
        self.assertFalse(with_unknown_key[SCOPE_PERMISSION])

    def test_has_org_scope(self) -> None:
        # Independiente (organization_id=None) -> False aun cuando resolve_permissions da todo True
        independent_perms = resolve_permissions("org_admin", None, None)
        self.assertTrue(independent_perms[SCOPE_PERMISSION])
        independent = _make_teacher(1, role="org_admin", organization_id=None)
        self.assertFalse(has_org_scope(independent))

        # Teacher sin override -> False
        teacher_default = _make_teacher(2, role="teacher", organization_id=10)
        self.assertFalse(has_org_scope(teacher_default))

        # Teacher con override True -> True
        teacher_override = _make_teacher(
            3,
            role="teacher",
            organization_id=10,
            custom_permissions={SCOPE_PERMISSION: True},
        )
        self.assertTrue(has_org_scope(teacher_override))

        # Administrative por defecto -> True
        admin_staff = _make_teacher(4, role="administrative", organization_id=10)
        self.assertTrue(has_org_scope(admin_staff))

    async def test_ensure_teacher_access_same_owner_skips_db(self) -> None:
        db = _FakeDB()
        teacher = _make_teacher(5, role="teacher", organization_id=10)

        await ensure_teacher_access(cast(AsyncSession, db), teacher, owner_teacher_id=5)

        self.assertEqual(db.execute_calls, 0)

    async def test_ensure_teacher_access_other_teacher_same_org_without_scope_403(
        self,
    ) -> None:
        db = _FakeDB()
        teacher = _make_teacher(5, role="teacher", organization_id=10)

        with self.assertRaises(HTTPException) as ctx:
            await ensure_teacher_access(
                cast(AsyncSession, db),
                teacher,
                owner_teacher_id=6,
            )

        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(db.execute_calls, 0)

    async def test_ensure_teacher_access_other_teacher_same_org_with_scope_allows(
        self,
    ) -> None:
        owner = _make_teacher(6, role="teacher", organization_id=10)
        db = _FakeDB([_FakeResult(scalar=owner)])
        admin_staff = _make_teacher(1, role="administrative", organization_id=10)

        await ensure_teacher_access(
            cast(AsyncSession, db),
            admin_staff,
            owner_teacher_id=6,
        )

        self.assertEqual(db.execute_calls, 1)

    async def test_ensure_teacher_access_with_scope_other_org_403(self) -> None:
        owner_other_org = _make_teacher(6, role="teacher", organization_id=99)
        db = _FakeDB([_FakeResult(scalar=owner_other_org)])
        admin_staff = _make_teacher(1, role="org_admin", organization_id=10)

        with self.assertRaises(HTTPException) as ctx:
            await ensure_teacher_access(
                cast(AsyncSession, db),
                admin_staff,
                owner_teacher_id=6,
            )

        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(db.execute_calls, 1)

    async def test_ensure_teacher_access_with_scope_missing_owner_403(self) -> None:
        db = _FakeDB([_FakeResult(scalar=None)])
        admin_staff = _make_teacher(1, role="org_admin", organization_id=10)

        with self.assertRaises(HTTPException) as ctx:
            await ensure_teacher_access(
                cast(AsyncSession, db),
                admin_staff,
                owner_teacher_id=999,
            )

        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(db.execute_calls, 1)

    async def test_ensure_teacher_access_independent_different_owner_403(self) -> None:
        db = _FakeDB()
        independent = _make_teacher(1, role="org_admin", organization_id=None)

        with self.assertRaises(HTTPException) as ctx:
            await ensure_teacher_access(
                cast(AsyncSession, db),
                independent,
                owner_teacher_id=2,
            )

        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(db.execute_calls, 0)

    async def test_ensure_teacher_access_propagates_custom_detail(self) -> None:
        custom_detail = "No tienes permiso para ver este alumno"

        # Caso sin alcance
        db_no_scope = _FakeDB()
        teacher = _make_teacher(5, role="teacher", organization_id=10)
        with self.assertRaises(HTTPException) as ctx1:
            await ensure_teacher_access(
                cast(AsyncSession, db_no_scope),
                teacher,
                owner_teacher_id=6,
                detail=custom_detail,
            )
        self.assertEqual(ctx1.exception.status_code, 403)
        self.assertEqual(ctx1.exception.detail, custom_detail)

        # Caso con alcance pero otra org
        owner_other_org = _make_teacher(6, role="teacher", organization_id=99)
        db_other_org = _FakeDB([_FakeResult(scalar=owner_other_org)])
        admin = _make_teacher(1, role="org_admin", organization_id=10)
        with self.assertRaises(HTTPException) as ctx2:
            await ensure_teacher_access(
                cast(AsyncSession, db_other_org),
                admin,
                owner_teacher_id=6,
                detail=custom_detail,
            )
        self.assertEqual(ctx2.exception.status_code, 403)
        self.assertEqual(ctx2.exception.detail, custom_detail)


if __name__ == "__main__":
    unittest.main()
