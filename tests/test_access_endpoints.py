"""
Tests de aislamiento (con mocks, sin conexión a Neon) para el Paso 2 y 3 de la auditoría
de control de acceso por ID:

- 403 si `organization_id` es nulo en los 5 endpoints `/admin/teachers/{id}*` (cruce None == None).
- `GET /schedules/validate-slot` usa `ensure_teacher_access`.
- `/jobs/*`: 410 en los 4 endpoints retirados; `generate-classes/{id}` valida dueño; `regenerate-classes` sin cambios.
- `/batch`: solo las 7 operaciones del syncWorker, con validación de dueño por operación
  (error por operación) y rechazo del resto.
"""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.api.v1 import jobs as jobs_module  # noqa: E402
from app.api.v1.admin import (  # noqa: E402
    admin_update_teacher_instruments,
    admin_update_teacher_profile,
    get_teacher_permissions,
    update_org_teacher,
    update_teacher_permissions,
)
from app.api.v1.schedules import validate_slot  # noqa: E402
from app.crud import batch as batch_module  # noqa: E402
from app.crud.batch import ALLOWED_BATCH_OPS, BatchProcessor  # noqa: E402
from app.schemas.batch import BatchOperation, OperationType  # noqa: E402


class _FakeResult:
    def __init__(self, scalar: Any = None) -> None:
        self._scalar = scalar

    def scalar_one_or_none(self) -> Any:
        return self._scalar


class _FakeDB:
    """execute() devuelve resultados en orden; get() devuelve `get_value`."""

    def __init__(self, results: list[Any] | None = None, get_value: Any = None) -> None:
        self._results = [_FakeResult(r) for r in (results or [])]
        self.execute_calls = 0
        self.get = AsyncMock(return_value=get_value)

    async def execute(self, _stmt: Any) -> _FakeResult:
        self.execute_calls += 1
        if not self._results:
            return _FakeResult()
        return self._results.pop(0)


def _teacher(
    tid: int = 1,
    *,
    role: str = "teacher",
    organization_id: int | None = 10,
    custom_permissions: dict[str, Any] | None = None,
) -> Any:
    return SimpleNamespace(
        id=tid,
        role=role,
        organization_id=organization_id,
        custom_permissions=custom_permissions,
    )


# =====================================================================
# Paso 2 — admin.py: organización nula => 403
# =====================================================================
class AdminNullOrganizationTests(unittest.IsolatedAsyncioTestCase):
    async def _assert_403_without_db(self, coro_factory: Any) -> None:
        db = _FakeDB()
        with self.assertRaises(HTTPException) as ctx:
            await coro_factory(db)
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(db.execute_calls, 0)

    async def test_update_org_teacher_null_org_403(self) -> None:
        await self._assert_403_without_db(
            lambda db: update_org_teacher(
                request=MagicMock(),
                teacher_id=2,
                data=MagicMock(),
                db=db,
                current_teacher=_teacher(organization_id=None, role="org_admin"),
            )
        )

    async def test_update_profile_null_org_403(self) -> None:
        await self._assert_403_without_db(
            lambda db: admin_update_teacher_profile(
                request=MagicMock(),
                teacher_id=2,
                data=MagicMock(),
                db=db,
                current_teacher=_teacher(organization_id=None, role="org_admin"),
            )
        )

    async def test_update_instruments_null_org_403(self) -> None:
        await self._assert_403_without_db(
            lambda db: admin_update_teacher_instruments(
                teacher_id=2,
                data=MagicMock(),
                db=db,
                current_teacher=_teacher(organization_id=None, role="org_admin"),
            )
        )

    async def test_get_permissions_null_org_403(self) -> None:
        await self._assert_403_without_db(
            lambda db: get_teacher_permissions(
                teacher_id=2,
                db=db,
                current_teacher=_teacher(organization_id=None, role="org_admin"),
            )
        )

    async def test_update_permissions_null_org_403(self) -> None:
        await self._assert_403_without_db(
            lambda db: update_teacher_permissions(
                teacher_id=2,
                data=MagicMock(),
                db=db,
                current_teacher=_teacher(organization_id=None, role="org_admin"),
            )
        )

    async def test_get_permissions_with_org_still_reaches_db(self) -> None:
        """Con organización válida no se corta: llega a la consulta (404 si no existe)."""
        db = _FakeDB(results=[None])
        with self.assertRaises(HTTPException) as ctx:
            await get_teacher_permissions(
                teacher_id=2,
                db=db,
                current_teacher=_teacher(organization_id=10, role="org_admin"),
            )
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(db.execute_calls, 1)


# =====================================================================
# Paso 2 — GET /schedules/validate-slot
# =====================================================================
class ValidateSlotTests(unittest.IsolatedAsyncioTestCase):
    async def _call(self, db: Any, current: Any, teacher_id: int | None) -> Any:
        return await validate_slot(
            day="monday",
            time="15:00",
            format="individual",
            teacher_id=teacher_id,
            duration=45,
            db=db,
            current_teacher=current,
        )

    async def test_null_org_other_teacher_403(self) -> None:
        db = _FakeDB()
        with patch("app.api.v1.schedules.schedule.validate_slot_availability", new=AsyncMock()) as v:
            with self.assertRaises(HTTPException) as ctx:
                await self._call(db, _teacher(1, organization_id=None, role="org_admin"), 99)
        self.assertEqual(ctx.exception.status_code, 403)
        v.assert_not_awaited()

    async def test_null_org_own_teacher_allowed(self) -> None:
        db = _FakeDB()
        expected = {"available": True}
        with patch(
            "app.api.v1.schedules.schedule.validate_slot_availability",
            new=AsyncMock(return_value=expected),
        ) as v:
            result = await self._call(db, _teacher(1, organization_id=None), 1)
        self.assertEqual(result, expected)
        v.assert_awaited_once()

    async def test_teacher_without_scope_other_teacher_403(self) -> None:
        db = _FakeDB()
        with patch("app.api.v1.schedules.schedule.validate_slot_availability", new=AsyncMock()) as v:
            with self.assertRaises(HTTPException) as ctx:
                await self._call(db, _teacher(1, role="teacher"), 2)
        self.assertEqual(ctx.exception.status_code, 403)
        v.assert_not_awaited()

    async def test_scope_same_org_allowed(self) -> None:
        db = _FakeDB(results=[SimpleNamespace(organization_id=10)])
        with patch(
            "app.api.v1.schedules.schedule.validate_slot_availability",
            new=AsyncMock(return_value={"available": True}),
        ) as v:
            await self._call(db, _teacher(1, role="administrative"), 2)
        v.assert_awaited_once()

    async def test_scope_other_org_403(self) -> None:
        db = _FakeDB(results=[SimpleNamespace(organization_id=77)])
        with patch("app.api.v1.schedules.schedule.validate_slot_availability", new=AsyncMock()) as v:
            with self.assertRaises(HTTPException) as ctx:
                await self._call(db, _teacher(1, role="administrative"), 2)
        self.assertEqual(ctx.exception.status_code, 403)
        v.assert_not_awaited()

    async def test_org_without_teacher_id_still_400(self) -> None:
        with self.assertRaises(HTTPException) as ctx:
            await self._call(_FakeDB(), _teacher(1, role="org_admin"), None)
        self.assertEqual(ctx.exception.status_code, 400)


# =====================================================================
# Paso 2 — /jobs/*
# =====================================================================
class JobsTests(unittest.IsolatedAsyncioTestCase):
    async def test_retired_endpoints_return_410(self) -> None:
        me = _teacher()
        calls = [
            jobs_module.trigger_monthly_class_generation(current_teacher=me),
            jobs_module.check_missed_job_endpoint(current_teacher=me),
            jobs_module.delete_schedule_future_classes(schedule_id=1, current_teacher=me),
            jobs_module.cancel_enrollment_future_classes(enrollment_id=1, current_teacher=me),
        ]
        for coro in calls:
            with self.assertRaises(HTTPException) as ctx:
                await coro
            self.assertEqual(ctx.exception.status_code, 410)

    async def test_generate_for_enrollment_not_found_404(self) -> None:
        db = _FakeDB(get_value=None)
        with self.assertRaises(HTTPException) as ctx:
            await jobs_module.generate_for_specific_enrollment(
                enrollment_id=5, months=2, from_date=None, db=db, current_teacher=_teacher()
            )
        self.assertEqual(ctx.exception.status_code, 404)

    async def test_generate_for_enrollment_other_teacher_403(self) -> None:
        db = _FakeDB(get_value=SimpleNamespace(teacher_id=2))
        with patch.object(jobs_module, "generate_classes_for_enrollment", new=AsyncMock()) as gen:
            with self.assertRaises(HTTPException) as ctx:
                await jobs_module.generate_for_specific_enrollment(
                    enrollment_id=5, months=2, from_date=None, db=db, current_teacher=_teacher(1)
                )
        self.assertEqual(ctx.exception.status_code, 403)
        gen.assert_not_awaited()

    async def test_generate_for_enrollment_own_allowed(self) -> None:
        db = _FakeDB(get_value=SimpleNamespace(teacher_id=1))
        with patch.object(
            jobs_module,
            "generate_classes_for_enrollment",
            new=AsyncMock(return_value={"created": 3, "skipped": 1}),
        ) as gen:
            result = await jobs_module.generate_for_specific_enrollment(
                enrollment_id=5, months=2, from_date=None, db=db, current_teacher=_teacher(1)
            )
        gen.assert_awaited_once()
        self.assertEqual(result["created"], 3)

    async def test_generate_for_enrollment_scope_same_org_allowed(self) -> None:
        db = _FakeDB(
            results=[SimpleNamespace(organization_id=10)],
            get_value=SimpleNamespace(teacher_id=2),
        )
        with patch.object(
            jobs_module,
            "generate_classes_for_enrollment",
            new=AsyncMock(return_value={"created": 0, "skipped": 0}),
        ) as gen:
            await jobs_module.generate_for_specific_enrollment(
                enrollment_id=5,
                months=2,
                from_date=None,
                db=db,
                current_teacher=_teacher(1, role="administrative"),
            )
        gen.assert_awaited_once()

    async def test_generate_for_enrollment_null_org_other_teacher_403(self) -> None:
        db = _FakeDB(get_value=SimpleNamespace(teacher_id=2))
        with patch.object(jobs_module, "generate_classes_for_enrollment", new=AsyncMock()) as gen:
            with self.assertRaises(HTTPException) as ctx:
                await jobs_module.generate_for_specific_enrollment(
                    enrollment_id=5,
                    months=2,
                    from_date=None,
                    db=db,
                    current_teacher=_teacher(1, role="org_admin", organization_id=None),
                )
        self.assertEqual(ctx.exception.status_code, 403)
        gen.assert_not_awaited()

    async def test_regenerate_classes_unchanged_uses_current_teacher(self) -> None:
        """regenerate-classes sigue filtrando por el profesor autenticado."""
        db = _FakeDB()
        request = SimpleNamespace(from_date="2027-01-01")
        with patch.object(
            jobs_module,
            "regenerate_classes_manual",
            new=AsyncMock(return_value={"success": True, "stats": {}}),
        ) as regen, patch.object(jobs_module, "log_event", new=AsyncMock()):
            await jobs_module.regenerate_classes_endpoint(
                http_request=MagicMock(), request=request, db=db, current_teacher=_teacher(7)
            )
        self.assertEqual(regen.await_args.args[2], 7)


# =====================================================================
# Paso 3 — /batch
# =====================================================================
def _op(type_: str, *, op_id: int | None = None, payload: dict[str, Any] | None = None) -> BatchOperation:
    return BatchOperation(type=type_, id=op_id, payload=payload or {})


class BatchTests(unittest.IsolatedAsyncioTestCase):
    def test_allowed_ops_are_the_seven_of_the_sync_worker(self) -> None:
        self.assertEqual(
            set(ALLOWED_BATCH_OPS),
            {
                "CREATE_ATTENDANCE",
                "UPDATE_ATTENDANCE",
                "DELETE_ATTENDANCE",
                "UPDATE_CLASS",
                "CANCEL_CLASS",
                "UPDATE_STUDENT",
                "DELETE_STUDENT",
            },
        )
        self.assertEqual(len(OperationType) - len(ALLOWED_BATCH_OPS), 17)

    async def test_other_17_ops_rejected_as_operation_error(self) -> None:
        me = _teacher(1)
        db = _FakeDB()
        processor = BatchProcessor(db, me.id, me)
        for op_type in OperationType:
            if op_type.value in ALLOWED_BATCH_OPS:
                continue
            result = await processor.process_operation(_op(op_type.value, op_id=1))
            self.assertEqual(result.status, "error", op_type.value)
            self.assertIn("no permitida", result.error or "")
        self.assertEqual(db.execute_calls, 0)

    # ---- UPDATE_STUDENT / DELETE_STUDENT -------------------------------
    async def test_update_student_own_ok(self) -> None:
        me = _teacher(1)
        db = _FakeDB()
        with patch.object(batch_module.student, "update", new=AsyncMock()) as upd:
            result = await BatchProcessor(db, 1, me).process_operation(
                _op("UPDATE_STUDENT", op_id=5, payload={"name": "X"})
            )
        self.assertEqual(result.status, "success")
        upd.assert_awaited_once()

    async def test_update_student_other_teacher_without_scope_error(self) -> None:
        me = _teacher(1, role="teacher")
        db = _FakeDB(results=[2])  # dueño del alumno = 2
        with patch.object(batch_module.student, "update", new=AsyncMock()) as upd:
            result = await BatchProcessor(db, 1, me).process_operation(
                _op("UPDATE_STUDENT", op_id=5, payload={"name": "X"})
            )
        self.assertEqual(result.status, "error")
        upd.assert_not_awaited()

    async def test_update_student_other_teacher_with_scope_same_org_ok(self) -> None:
        me = _teacher(1, role="administrative")
        db = _FakeDB(results=[2, SimpleNamespace(organization_id=10)])
        with patch.object(batch_module.student, "update", new=AsyncMock()) as upd:
            result = await BatchProcessor(db, 1, me).process_operation(
                _op("UPDATE_STUDENT", op_id=5, payload={"name": "X"})
            )
        self.assertEqual(result.status, "success")
        upd.assert_awaited_once()

    async def test_update_student_other_org_error_even_with_scope(self) -> None:
        me = _teacher(1, role="administrative")
        db = _FakeDB(results=[2, SimpleNamespace(organization_id=99)])
        with patch.object(batch_module.student, "update", new=AsyncMock()) as upd:
            result = await BatchProcessor(db, 1, me).process_operation(
                _op("UPDATE_STUDENT", op_id=5, payload={"name": "X"})
            )
        self.assertEqual(result.status, "error")
        upd.assert_not_awaited()

    async def test_update_student_missing_is_idempotent_success(self) -> None:
        """Si el alumno ya no existe el CRUD es no-op (reintentos tras borrado): sigue siendo éxito."""
        me = _teacher(1)
        db = _FakeDB(results=[None])
        with patch.object(batch_module.student, "update", new=AsyncMock(return_value=None)) as upd:
            result = await BatchProcessor(db, 1, me).process_operation(
                _op("UPDATE_STUDENT", op_id=5, payload={"name": "X"})
            )
        self.assertEqual(result.status, "success")
        upd.assert_awaited_once()

    async def test_delete_student_other_teacher_without_scope_error(self) -> None:
        me = _teacher(1)
        db = _FakeDB(results=[2])
        with patch.object(batch_module.student, "remove", new=AsyncMock()) as rm:
            result = await BatchProcessor(db, 1, me).process_operation(
                _op("DELETE_STUDENT", op_id=5)
            )
        self.assertEqual(result.status, "error")
        rm.assert_not_awaited()

    async def test_delete_student_independent_other_owner_error(self) -> None:
        me = _teacher(1, role="org_admin", organization_id=None)
        db = _FakeDB(results=[2])
        with patch.object(batch_module.student, "remove", new=AsyncMock()) as rm:
            result = await BatchProcessor(db, 1, me).process_operation(
                _op("DELETE_STUDENT", op_id=5)
            )
        self.assertEqual(result.status, "error")
        rm.assert_not_awaited()

    # ---- UPDATE_CLASS / CANCEL_CLASS -----------------------------------
    async def test_cancel_class_own_ok_and_other_error(self) -> None:
        me = _teacher(1)
        with patch.object(batch_module.class_crud, "cancel", new=AsyncMock()) as cancel:
            ok = await BatchProcessor(_FakeDB(results=[1]), 1, me).process_operation(
                _op("CANCEL_CLASS", op_id=8)
            )
            bad = await BatchProcessor(_FakeDB(results=[2]), 1, me).process_operation(
                _op("CANCEL_CLASS", op_id=8)
            )
        self.assertEqual(ok.status, "success")
        self.assertEqual(bad.status, "error")
        cancel.assert_awaited_once()

    async def test_update_class_other_teacher_without_scope_error(self) -> None:
        me = _teacher(1)
        db = _FakeDB(results=[2])
        with patch.object(batch_module.class_crud, "update", new=AsyncMock()) as upd:
            result = await BatchProcessor(db, 1, me).process_operation(
                _op("UPDATE_CLASS", op_id=8, payload={"notes": "x"})
            )
        self.assertEqual(result.status, "error")
        upd.assert_not_awaited()

    # ---- Attendance -----------------------------------------------------
    async def test_create_attendance_on_foreign_class_error(self) -> None:
        me = _teacher(1)
        db = _FakeDB(results=[2])  # la clase es del profesor 2
        with patch.object(batch_module.attendance, "create", new=AsyncMock()) as create, patch.object(
            batch_module.attendance, "get_by_class", new=AsyncMock(return_value=None)
        ):
            result = await BatchProcessor(db, 1, me).process_operation(
                _op("CREATE_ATTENDANCE", payload={"class_id": 30, "status": "present"})
            )
        self.assertEqual(result.status, "error")
        create.assert_not_awaited()

    async def test_create_attendance_on_own_class_ok(self) -> None:
        me = _teacher(1)
        db = _FakeDB(results=[1])
        with patch.object(
            batch_module.attendance, "create", new=AsyncMock(return_value=SimpleNamespace(id=55))
        ) as create, patch.object(
            batch_module.attendance, "get_by_class", new=AsyncMock(return_value=None)
        ):
            result = await BatchProcessor(db, 1, me).process_operation(
                _op("CREATE_ATTENDANCE", payload={"class_id": 30, "status": "present"})
            )
        self.assertEqual(result.status, "success")
        self.assertEqual(result.real_id, 55)
        create.assert_awaited_once()

    async def test_update_and_delete_attendance_foreign_error(self) -> None:
        me = _teacher(1)
        with patch.object(batch_module.attendance, "update", new=AsyncMock()) as upd, patch.object(
            batch_module.attendance, "delete", new=AsyncMock()
        ) as dele:
            r_upd = await BatchProcessor(_FakeDB(results=[2]), 1, me).process_operation(
                _op("UPDATE_ATTENDANCE", op_id=9, payload={"status": "absent"})
            )
            r_del = await BatchProcessor(_FakeDB(results=[2]), 1, me).process_operation(
                _op("DELETE_ATTENDANCE", op_id=9)
            )
        self.assertEqual(r_upd.status, "error")
        self.assertEqual(r_del.status, "error")
        upd.assert_not_awaited()
        dele.assert_not_awaited()

    async def test_attendance_with_scope_same_org_ok(self) -> None:
        me = _teacher(1, role="coordinator")
        db = _FakeDB(results=[2, SimpleNamespace(organization_id=10)])
        with patch.object(batch_module.attendance, "delete", new=AsyncMock()) as dele:
            result = await BatchProcessor(db, 1, me).process_operation(
                _op("DELETE_ATTENDANCE", op_id=9)
            )
        self.assertEqual(result.status, "success")
        dele.assert_awaited_once()

    async def test_processor_without_current_teacher_only_allows_own(self) -> None:
        db = _FakeDB(results=[2])
        with patch.object(batch_module.student, "update", new=AsyncMock()) as upd:
            result = await BatchProcessor(db, 1).process_operation(
                _op("UPDATE_STUDENT", op_id=5, payload={"name": "X"})
            )
        self.assertEqual(result.status, "error")
        upd.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
