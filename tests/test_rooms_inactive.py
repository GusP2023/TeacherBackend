"""Tests unitarios con mocks para GET /admin/rooms y GET /admin/branches/{branch_id}/rooms."""

from datetime import datetime, timezone
from types import SimpleNamespace
import sys
import unittest
from pathlib import Path

from fastapi import HTTPException

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.api.v1.admin import list_branch_rooms, list_org_rooms, router  # noqa: E402
from app.core.security import require_panel_member  # noqa: E402


def _make_room(room_id: int, branch_id: int, active: bool, name: str) -> SimpleNamespace:
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return SimpleNamespace(
        id=room_id,
        branch_id=branch_id,
        organization_id=10,
        name=name,
        description=None,
        capacity=2,
        active=active,
        instruments=[],
        created_at=now,
        updated_at=now,
    )


class _FakeScalarResult:
    def __init__(self, rows: list[SimpleNamespace]):
        self._rows = rows

    def all(self) -> list[SimpleNamespace]:
        return self._rows


class _FakeExecuteResult:
    def __init__(self, rows: list[SimpleNamespace]):
        self._rows = rows

    def scalars(self) -> _FakeScalarResult:
        return _FakeScalarResult(self._rows)


class _FakeAsyncSession:
    def __init__(self, rooms: list[SimpleNamespace]):
        self._rooms = rooms
        self.queries: list[str] = []

    async def execute(self, stmt):
        compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
        self.queries.append(compiled)

        rows = [r for r in self._rooms if r.organization_id == 10]
        if "rooms.branch_id =" in compiled:
            # Extraer branch_id literal de la cláusula SQL compilada
            for candidate_branch in (1, 2):
                if f"rooms.branch_id = {candidate_branch}" in compiled:
                    rows = [r for r in rows if r.branch_id == candidate_branch]
                    break
        if "rooms.active IS true" in compiled:
            rows = [r for r in rows if r.active]

        return _FakeExecuteResult(rows)


def _make_teacher(role: str, custom_permissions: dict[str, bool] | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        id=1,
        role=role,
        organization_id=10,
        custom_permissions=custom_permissions,
    )


class RoomsIncludeInactiveTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.rooms = [
            _make_room(1, branch_id=1, active=True, name="Sala A"),
            _make_room(2, branch_id=1, active=False, name="Sala B (inactiva)"),
            _make_room(3, branch_id=2, active=True, name="Sala C"),
            _make_room(4, branch_id=2, active=False, name="Sala D (inactiva)"),
        ]

    async def test_org_rooms_with_manage_branches_and_param(self) -> None:
        db = _FakeAsyncSession(self.rooms)
        user = _make_teacher("administrative", {"org.manage_branches": True})

        res_default = await list_org_rooms(include_inactive=False, db=db, current_teacher=user)
        self.assertEqual([r["id"] for r in res_default], [1, 3])

        res_all = await list_org_rooms(include_inactive=True, db=db, current_teacher=user)
        self.assertEqual([r["id"] for r in res_all], [1, 2, 3, 4])

    async def test_org_rooms_without_manage_branches_ignores_param(self) -> None:
        db = _FakeAsyncSession(self.rooms)
        user = _make_teacher("administrative", {"org.manage_branches": False})

        res_default = await list_org_rooms(include_inactive=False, db=db, current_teacher=user)
        self.assertEqual([r["id"] for r in res_default], [1, 3])

        res_param = await list_org_rooms(include_inactive=True, db=db, current_teacher=user)
        self.assertEqual([r["id"] for r in res_param], [1, 3])

    async def test_branch_rooms_with_manage_branches_and_param(self) -> None:
        db = _FakeAsyncSession(self.rooms)
        user = _make_teacher("org_admin")

        res_default = await list_branch_rooms(branch_id=1, include_inactive=False, db=db, current_teacher=user)
        self.assertEqual([r["id"] for r in res_default], [1])

        res_all = await list_branch_rooms(branch_id=1, include_inactive=True, db=db, current_teacher=user)
        self.assertEqual([r["id"] for r in res_all], [1, 2])

    async def test_branch_rooms_without_manage_branches_ignores_param(self) -> None:
        db = _FakeAsyncSession(self.rooms)
        user = _make_teacher("coordinator", {"org.manage_branches": False})

        res_default = await list_branch_rooms(branch_id=2, include_inactive=False, db=db, current_teacher=user)
        self.assertEqual([r["id"] for r in res_default], [3])

        res_param = await list_branch_rooms(branch_id=2, include_inactive=True, db=db, current_teacher=user)
        self.assertEqual([r["id"] for r in res_param], [3])

    async def test_routes_expose_include_inactive_and_panel_member_dep(self) -> None:
        matched = {
            (route.path, tuple(sorted(route.methods))): route
            for route in router.routes
            if getattr(route, "path", None) in {"/rooms", "/branches/{branch_id}/rooms"}
            and "GET" in getattr(route, "methods", set())
        }
        self.assertIn(("/rooms", ("GET",)), matched)
        self.assertIn(("/branches/{branch_id}/rooms", ("GET",)), matched)

        for route in matched.values():
            query_names = [p.name for p in route.dependant.query_params]
            self.assertIn("include_inactive", query_names)
            dep_calls = [d.call for d in route.dependant.dependencies]
            self.assertIn(require_panel_member, dep_calls)

            panel_dep = next(d for d in route.dependant.dependencies if d.call is require_panel_member)
            role_check = panel_dep.dependencies[0].call
            with self.assertRaises(HTTPException) as ctx_role:
                await role_check(current_teacher=SimpleNamespace(role="teacher", organization_id=10))
            self.assertEqual(ctx_role.exception.status_code, 403)

        with self.assertRaises(HTTPException) as ctx_org:
            await require_panel_member(current_teacher=SimpleNamespace(role="administrative", organization_id=None))
        self.assertEqual(ctx_org.exception.status_code, 400)


if __name__ == "__main__":
    unittest.main()
