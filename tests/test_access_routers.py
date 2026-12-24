"""
Tests con mocks (sin Neon) del Paso 4/5 del control de acceso por ID: attendances, classes,
schedules, enrollments y students usan `ensure_teacher_access`; `/admin/students` y
`/admin/agenda` fuerzan lo propio cuando falta `org.access_all_teachers`.

Matriz por endpoint:
- propio -> ok (sin consultar la base)
- ajeno sin alcance (rol teacher) -> 403
- ajeno con alcance, misma organización -> ok
- ajeno con alcance, otra organización -> 403
Además: lectura de alumno por inscripción compartida, listados con teacher_id ajeno y
corrección de check-schedule.
"""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Awaitable, Callable
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.api.v1 import admin as admin_module  # noqa: E402
from app.api.v1 import attendances as A  # noqa: E402
from app.api.v1 import classes as C  # noqa: E402
from app.api.v1 import enrollments as E  # noqa: E402
from app.api.v1 import schedules as S  # noqa: E402
from app.api.v1 import students as ST  # noqa: E402

ORG = 10
OTHER_ORG = 77
ME = 1
OWNER = 2


class _Reached(Exception):
    """Se lanzó al llegar a la primera consulta: el endpoint pasó el control de acceso."""


class _FakeResult:
    def __init__(self, scalar: Any = None) -> None:
        self._scalar = scalar

    def scalar_one_or_none(self) -> Any:
        return self._scalar

    def scalars(self) -> "_FakeResult":
        return self

    def all(self) -> list[Any]:
        return []


class _FakeDB:
    def __init__(self, results: list[Any] | None = None, reach_on_execute: bool = False) -> None:
        self._results = list(results or [])
        self.reach_on_execute = reach_on_execute
        self.statements: list[Any] = []

    async def execute(self, stmt: Any) -> _FakeResult:
        self.statements.append(stmt)
        if self.reach_on_execute:
            raise _Reached()
        if self._results:
            return _FakeResult(self._results.pop(0))
        return _FakeResult()


def _me(role: str = "teacher", organization_id: int | None = ORG, tid: int = ME) -> Any:
    return SimpleNamespace(id=tid, role=role, organization_id=organization_id, custom_permissions=None)


def _owner_org(org: int) -> Any:
    return SimpleNamespace(organization_id=org)


# (nombre, rol, id del dueño, resultados de la base, ¿debe pasar?)
CASES = [
    ("propio", "teacher", ME, [], True),
    ("ajeno_sin_alcance", "teacher", OWNER, [], False),
    ("ajeno_con_alcance_misma_org", "administrative", OWNER, [_owner_org(ORG)], True),
    ("ajeno_con_alcance_otra_org", "administrative", OWNER, [_owner_org(OTHER_ORG)], False),
]

Invoke = Callable[[_FakeDB, Any, int], Awaitable[Any]]


class MatrixMixin:
    async def run_matrix(self, invoke: Invoke, prefix_results: list[Any] | None = None) -> None:
        for name, role, owner, results, ok in CASES:
            with self.subTest(case=name):  # type: ignore[attr-defined]
                db = _FakeDB(results=(prefix_results or []) + list(results))
                me = _me(role)
                if ok:
                    await invoke(db, me, owner)
                else:
                    with self.assertRaises(HTTPException) as ctx:  # type: ignore[attr-defined]
                        await invoke(db, me, owner)
                    self.assertEqual(ctx.exception.status_code, 403)  # type: ignore[attr-defined]


# ======================================================================
# attendances
# ======================================================================
class AttendancesTests(MatrixMixin, unittest.IsolatedAsyncioTestCase):
    async def test_get_class_attendance(self) -> None:
        async def invoke(db: _FakeDB, me: Any, owner: int) -> Any:
            with patch.object(A.class_crud, "get", new=AsyncMock(return_value=SimpleNamespace(teacher_id=owner))), \
                 patch.object(A.attendance, "get_by_class", new=AsyncMock(return_value=SimpleNamespace(id=1))):
                return await A.get_class_attendance(class_id=5, db=db, current_teacher=me)  # type: ignore[arg-type]
        await self.run_matrix(invoke)

    async def test_mark_attendance(self) -> None:
        async def invoke(db: _FakeDB, me: Any, owner: int) -> Any:
            with patch.object(A.class_crud, "get", new=AsyncMock(return_value=SimpleNamespace(teacher_id=owner))), \
                 patch.object(A.attendance, "create", new=AsyncMock(return_value=SimpleNamespace(id=9))), \
                 patch.object(A, "notify_data_change", new=AsyncMock()):
                return await A.mark_attendance(
                    attendance_data=SimpleNamespace(class_id=5), db=db, current_teacher=me  # type: ignore[arg-type]
                )
        await self.run_matrix(invoke)

    async def test_get_attendance(self) -> None:
        async def invoke(db: _FakeDB, me: Any, owner: int) -> Any:
            obj = SimpleNamespace(id=3, class_=SimpleNamespace(teacher_id=owner))
            with patch.object(A.attendance, "get", new=AsyncMock(return_value=obj)):
                return await A.get_attendance(attendance_id=3, db=db, current_teacher=me)  # type: ignore[arg-type]
        await self.run_matrix(invoke)

    async def test_update_attendance(self) -> None:
        async def invoke(db: _FakeDB, me: Any, owner: int) -> Any:
            obj = SimpleNamespace(id=3, class_=SimpleNamespace(teacher_id=owner))
            with patch.object(A.attendance, "get", new=AsyncMock(return_value=obj)), \
                 patch.object(A.attendance, "update", new=AsyncMock(return_value=SimpleNamespace(id=3))), \
                 patch.object(A, "notify_data_change", new=AsyncMock()):
                return await A.update_attendance(
                    attendance_id=3, attendance_data=MagicMock(), db=db, current_teacher=me  # type: ignore[arg-type]
                )
        await self.run_matrix(invoke)

    async def test_delete_attendance(self) -> None:
        async def invoke(db: _FakeDB, me: Any, owner: int) -> Any:
            obj = SimpleNamespace(id=3, class_=SimpleNamespace(teacher_id=owner))
            with patch.object(A.attendance, "get", new=AsyncMock(return_value=obj)), \
                 patch.object(A.attendance, "delete", new=AsyncMock(return_value=True)), \
                 patch.object(A, "notify_data_change", new=AsyncMock()):
                return await A.delete_attendance(attendance_id=3, db=db, current_teacher=me)  # type: ignore[arg-type]
        await self.run_matrix(invoke)


# ======================================================================
# classes
# ======================================================================
class ClassesTests(MatrixMixin, unittest.IsolatedAsyncioTestCase):
    def _cls(self, owner: int) -> Any:
        return SimpleNamespace(id=1, teacher_id=owner)

    async def test_get_class(self) -> None:
        async def invoke(db: _FakeDB, me: Any, owner: int) -> Any:
            with patch.object(C.class_crud, "get", new=AsyncMock(return_value=self._cls(owner))):
                return await C.get_class(class_id=1, db=db, current_teacher=me)  # type: ignore[arg-type]
        await self.run_matrix(invoke)

    async def test_update_class(self) -> None:
        async def invoke(db: _FakeDB, me: Any, owner: int) -> Any:
            with patch.object(C.class_crud, "get", new=AsyncMock(return_value=self._cls(owner))), \
                 patch.object(C.class_crud, "update", new=AsyncMock(return_value=self._cls(owner))), \
                 patch.object(C, "notify_data_change", new=AsyncMock()):
                return await C.update_class(class_id=1, class_data=MagicMock(), db=db, current_teacher=me)  # type: ignore[arg-type]
        await self.run_matrix(invoke)

    async def test_cancel_class(self) -> None:
        async def invoke(db: _FakeDB, me: Any, owner: int) -> Any:
            with patch.object(C.class_crud, "get", new=AsyncMock(return_value=self._cls(owner))), \
                 patch.object(C.class_crud, "cancel", new=AsyncMock(return_value=self._cls(owner))), \
                 patch.object(C, "notify_data_change", new=AsyncMock()):
                return await C.cancel_class(class_id=1, db=db, current_teacher=me)  # type: ignore[arg-type]
        await self.run_matrix(invoke)

    async def test_delete_recovery_class(self) -> None:
        async def invoke(db: _FakeDB, me: Any, owner: int) -> Any:
            with patch.object(C.class_crud, "get", new=AsyncMock(return_value=self._cls(owner))), \
                 patch.object(C.class_crud, "delete_recovery", new=AsyncMock(return_value=True)), \
                 patch.object(C, "notify_data_change", new=AsyncMock()):
                return await C.delete_recovery_class(class_id=1, db=db, current_teacher=me)  # type: ignore[arg-type]
        await self.run_matrix(invoke)

    async def test_create_class_for_teacher(self) -> None:
        async def invoke(db: _FakeDB, me: Any, owner: int) -> Any:
            data = SimpleNamespace(teacher_id=owner, enrollment_id=None)
            with patch.object(C.class_crud, "create", new=AsyncMock(return_value=self._cls(owner))), \
                 patch.object(C, "notify_data_change", new=AsyncMock()):
                return await C.create_class(class_data=data, db=db, current_teacher=me)  # type: ignore[arg-type]
        await self.run_matrix(invoke)

    async def test_create_recovery_for_teacher(self) -> None:
        async def invoke(db: _FakeDB, me: Any, owner: int) -> Any:
            data = SimpleNamespace(teacher_id=owner, enrollment_id=4, partial_sessions=[])
            with patch.object(C.enrollment, "get", new=AsyncMock(return_value=SimpleNamespace(teacher_id=owner))), \
                 patch.object(C.class_crud, "create_recovery", new=AsyncMock(return_value=self._cls(owner))), \
                 patch.object(C, "notify_data_change", new=AsyncMock()), \
                 patch.object(C.recovery, "needs_approval", new=AsyncMock(return_value=False)):
                return await C.create_recovery_class(class_data=data, db=db, current_teacher=me)  # type: ignore[arg-type]
        await self.run_matrix(invoke)


# ======================================================================
# schedules
# ======================================================================
class SchedulesTests(MatrixMixin, unittest.IsolatedAsyncioTestCase):
    def _sch(self, owner: int) -> Any:
        return SimpleNamespace(id=1, teacher_id=owner)

    async def test_get_schedule(self) -> None:
        async def invoke(db: _FakeDB, me: Any, owner: int) -> Any:
            with patch.object(S.schedule, "get", new=AsyncMock(return_value=self._sch(owner))):
                return await S.get_schedule(schedule_id=1, db=db, current_teacher=me)  # type: ignore[arg-type]
        await self.run_matrix(invoke)

    async def test_update_schedule(self) -> None:
        async def invoke(db: _FakeDB, me: Any, owner: int) -> Any:
            with patch.object(S.schedule, "get", new=AsyncMock(return_value=self._sch(owner))), \
                 patch.object(S.schedule, "update", new=AsyncMock(return_value=self._sch(owner))), \
                 patch.object(S, "notify_data_change", new=AsyncMock()):
                return await S.update_schedule(
                    schedule_id=1, schedule_data=MagicMock(), db=db, current_teacher=me  # type: ignore[arg-type]
                )
        await self.run_matrix(invoke)

    async def test_get_enrollment_schedules(self) -> None:
        async def invoke(db: _FakeDB, me: Any, owner: int) -> Any:
            with patch.object(S.enrollment, "get", new=AsyncMock(return_value=SimpleNamespace(teacher_id=owner))), \
                 patch.object(S.schedule, "get_by_enrollment", new=AsyncMock(return_value=[])):
                return await S.get_enrollment_schedules(enrollment_id=4, db=db, current_teacher=me)  # type: ignore[arg-type]
        await self.run_matrix(invoke)

    async def test_create_schedule_assigns_enrollment_owner(self) -> None:
        rules = patch("app.services.schedule_rules.ensure_can_add", AsyncMock())
        rules.start()
        self.addCleanup(rules.stop)
        async def invoke(db: _FakeDB, me: Any, owner: int) -> Any:
            data = SimpleNamespace(enrollment_id=4, teacher_id=None)
            with patch.object(S.enrollment, "get", new=AsyncMock(return_value=SimpleNamespace(teacher_id=owner))), \
                 patch.object(S.schedule, "create", new=AsyncMock(return_value=self._sch(owner))), \
                 patch.object(S, "notify_data_change", new=AsyncMock()):
                result = await S.create_schedule(schedule_data=data, db=db, current_teacher=me)  # type: ignore[arg-type]
            self.assertEqual(data.teacher_id, owner)
            return result
        await self.run_matrix(invoke)

    async def test_list_schedules_other_teacher_requires_scope(self) -> None:
        async def invoke(db: _FakeDB, me: Any, owner: int) -> Any:
            with patch.object(S.schedule, "get_multi", new=AsyncMock(return_value=[])) as gm:
                result = await S.list_schedules(
                    skip=0, limit=100, teacher_id=owner, db=db, current_teacher=me  # type: ignore[arg-type]
                )
            self.assertEqual(gm.await_args.kwargs["teacher_id"], owner)
            return result
        await self.run_matrix(invoke)

    async def test_list_schedules_without_teacher_id_is_own(self) -> None:
        with patch.object(S.schedule, "get_multi", new=AsyncMock(return_value=[])) as gm:
            await S.list_schedules(skip=0, limit=100, teacher_id=None, db=_FakeDB(), current_teacher=_me())  # type: ignore[arg-type]
        self.assertEqual(gm.await_args.kwargs["teacher_id"], ME)


# ======================================================================
# enrollments
# ======================================================================
class EnrollmentsTests(MatrixMixin, unittest.IsolatedAsyncioTestCase):
    def _enr(self, owner: int) -> Any:
        return SimpleNamespace(id=4, teacher_id=owner)

    async def test_get_enrollment(self) -> None:
        async def invoke(db: _FakeDB, me: Any, owner: int) -> Any:
            with patch.object(E.enrollment, "get", new=AsyncMock(return_value=self._enr(owner))), \
                 patch.object(E, "enrich_enrollment", new=AsyncMock(return_value={"id": 4})):
                return await E.get_enrollment(enrollment_id=4, db=db, current_teacher=me)  # type: ignore[arg-type]
        await self.run_matrix(invoke)

    async def test_list_enrollments_other_teacher_requires_scope(self) -> None:
        async def invoke(db: _FakeDB, me: Any, owner: int) -> Any:
            with patch.object(E.enrollment, "get_multi", new=AsyncMock(return_value=[])) as gm:
                result = await E.list_enrollments(
                    skip=0, limit=100, teacher_id=owner, db=db, current_teacher=me  # type: ignore[arg-type]
                )
            self.assertEqual(gm.await_args.kwargs["teacher_id"], owner)
            return result
        await self.run_matrix(invoke)

    async def test_get_student_enrollments_uses_student_owner(self) -> None:
        async def invoke(db: _FakeDB, me: Any, owner: int) -> Any:
            with patch.object(E.enrollment, "get_by_student", new=AsyncMock(return_value=[])):
                return await E.get_student_enrollments(student_id=5, db=db, current_teacher=me)  # type: ignore[arg-type]
        # la primera consulta es el alumno (dueño variable): se antepone por caso
        for name, role, owner, results, ok in CASES:
            with self.subTest(case=name):
                db = _FakeDB(results=[SimpleNamespace(teacher_id=owner)] + list(results))
                me = _me(role)
                if ok:
                    await invoke(db, me, owner)
                else:
                    with self.assertRaises(HTTPException) as ctx:
                        await invoke(db, me, owner)
                    self.assertEqual(ctx.exception.status_code, 403)

    async def test_create_enrollment_checks_student_owner_and_teacher(self) -> None:
        async def invoke(db: _FakeDB, me: Any, owner: int) -> Any:
            data = SimpleNamespace(student_id=5, teacher_id=None, instrument_id=2, level="Elemental")
            with patch.object(E.student, "get", new=AsyncMock(return_value=SimpleNamespace(teacher_id=owner))), \
                 patch.object(E.instrument, "get", new=AsyncMock(return_value=SimpleNamespace(active=True, name="Piano"))), \
                 patch.object(E.enrollment, "create", new=AsyncMock(return_value=SimpleNamespace(id=1))), \
                 patch.object(E, "notify_data_change", new=AsyncMock()):
                result = await E.create_enrollment(enrollment_data=data, db=db, current_teacher=me)  # type: ignore[arg-type]
            self.assertEqual(data.teacher_id, owner)
            return result
        await self.run_matrix(invoke)

    async def test_check_schedule_uses_enrollment_owner(self) -> None:
        """Bug corregido: los conflictos se evalúan contra el dueño de la inscripción, no contra quien llama."""
        db = _FakeDB(results=[_owner_org(ORG)])
        me = _me("administrative")
        with patch.object(E.enrollment, "get", new=AsyncMock(return_value=self._enr(OWNER))), \
             patch.object(E.enrollment, "check_schedule_availability", new=AsyncMock(return_value=[])) as chk:
            await E.check_schedule_availability(enrollment_id=4, db=db, current_teacher=me)  # type: ignore[arg-type]
        self.assertEqual(chk.await_args.args[1], OWNER)
        self.assertNotEqual(chk.await_args.args[1], ME)

    async def test_check_schedule_foreign_without_scope_403(self) -> None:
        with patch.object(E.enrollment, "get", new=AsyncMock(return_value=self._enr(OWNER))):
            with self.assertRaises(HTTPException) as ctx:
                await E.check_schedule_availability(enrollment_id=4, db=_FakeDB(), current_teacher=_me())  # type: ignore[arg-type]
        self.assertEqual(ctx.exception.status_code, 403)


# ======================================================================
# students
# ======================================================================
class StudentsTests(MatrixMixin, unittest.IsolatedAsyncioTestCase):
    def _stu(self, owner: int) -> Any:
        return SimpleNamespace(id=5, teacher_id=owner)

    async def test_create_student_for_teacher(self) -> None:
        async def invoke(db: _FakeDB, me: Any, owner: int) -> Any:
            data = SimpleNamespace(teacher_id=owner)
            with patch.object(ST.student, "create", new=AsyncMock(return_value=self._stu(owner))), \
                 patch.object(ST, "notify_data_change", new=AsyncMock()):
                return await ST.create_student(student_data=data, db=db, current_teacher=me)  # type: ignore[arg-type]
        await self.run_matrix(invoke)

    async def test_create_student_without_teacher_id_is_own(self) -> None:
        data = SimpleNamespace(teacher_id=None)
        with patch.object(ST.student, "create", new=AsyncMock(return_value=self._stu(ME))), \
             patch.object(ST, "notify_data_change", new=AsyncMock()):
            await ST.create_student(student_data=data, db=_FakeDB(), current_teacher=_me())  # type: ignore[arg-type]
        self.assertEqual(data.teacher_id, ME)

    async def test_update_student(self) -> None:
        async def invoke(db: _FakeDB, me: Any, owner: int) -> Any:
            with patch.object(ST.student, "get", new=AsyncMock(return_value=self._stu(owner))), \
                 patch.object(ST.student, "update", new=AsyncMock(return_value=self._stu(owner))), \
                 patch.object(ST, "notify_data_change", new=AsyncMock()):
                return await ST.update_student(student_id=5, student_data=MagicMock(), db=db, current_teacher=me)  # type: ignore[arg-type]
        await self.run_matrix(invoke)

    async def test_delete_student(self) -> None:
        for name, role, owner, results, ok in CASES:
            with self.subTest(case=name):
                db = _FakeDB(results=[self._stu(owner)] + list(results))  # 1ª consulta: el alumno
                me = _me(role)
                with patch.object(ST.student, "remove", new=AsyncMock(return_value=True)), \
                     patch.object(ST, "notify_data_change", new=AsyncMock()):
                    if ok:
                        await ST.delete_student(student_id=5, db=db, current_teacher=me)  # type: ignore[arg-type]
                    else:
                        with self.assertRaises(HTTPException) as ctx:
                            await ST.delete_student(student_id=5, db=db, current_teacher=me)  # type: ignore[arg-type]
                        self.assertEqual(ctx.exception.status_code, 403)

    # ---- lectura (get_student) con la regla de inscripción compartida ----
    async def _get_student(self, role: str, owner: int, results: list[Any]) -> Any:
        db = _FakeDB(results=results)
        with patch.object(ST.student, "get", new=AsyncMock(return_value=self._stu(owner))):
            return await ST.get_student(student_id=5, db=db, current_teacher=_me(role))  # type: ignore[arg-type]

    async def test_get_student_matrix(self) -> None:
        await self._get_student("teacher", ME, [])  # propio
        await self._get_student("administrative", OWNER, [_owner_org(ORG)])  # alcance misma org
        with self.assertRaises(HTTPException) as c1:  # ajeno sin alcance y sin inscripción propia
            await self._get_student("teacher", OWNER, [None])
        self.assertEqual(c1.exception.status_code, 403)
        with self.assertRaises(HTTPException) as c2:  # alcance pero otra org y sin inscripción propia
            await self._get_student("administrative", OWNER, [_owner_org(OTHER_ORG), None])
        self.assertEqual(c2.exception.status_code, 403)

    async def test_get_student_shared_enrollment_allows_read(self) -> None:
        # ajeno sin alcance, pero con una inscripción propia del alumno (id 77)
        await self._get_student("teacher", OWNER, [77])

    async def test_get_student_shared_enrollment_with_scope_other_org(self) -> None:
        await self._get_student("administrative", OWNER, [_owner_org(OTHER_ORG), 77])

    # ---- historial: acceso por inscripción compartida limita a sus inscripciones ----
    async def test_history_shared_enrollment_restricts_to_own_enrollments(self) -> None:
        db = _FakeDB(results=[self._stu(OWNER), 77])  # alumno ajeno; inscripción propia encontrada
        await ST.get_student_history(student_id=5, limit=30, skip=0, db=db, current_teacher=_me())  # type: ignore[arg-type]
        sql = str(db.statements[-1].compile(compile_kwargs={"literal_binds": True}))
        self.assertIn("enrollments.teacher_id = 1", sql)

    async def test_history_owner_or_scope_is_not_restricted(self) -> None:
        db = _FakeDB(results=[self._stu(OWNER), _owner_org(ORG)])
        await ST.get_student_history(student_id=5, limit=30, skip=0, db=db, current_teacher=_me("administrative"))  # type: ignore[arg-type]
        sql = str(db.statements[-1].compile(compile_kwargs={"literal_binds": True}))
        self.assertNotIn("enrollments.teacher_id = 1", sql)

    async def _history_sql(self, me: Any, results: list[Any]) -> str:
        db = _FakeDB(results=results)
        await ST.get_student_history(student_id=5, limit=30, skip=0, db=db, current_teacher=me)  # type: ignore[arg-type]
        return str(db.statements[-1].compile(compile_kwargs={"literal_binds": True}))

    async def test_history_owner_without_scope_only_sees_own_enrollments(self) -> None:
        """Regla de Gustavo: el profesor, aunque sea dueño del alumno, no ve las clases de otras cátedras."""
        sql = await self._history_sql(_me("teacher"), [self._stu(ME)])
        self.assertIn("enrollments.teacher_id = 1", sql)

    async def test_history_org_admin_owner_with_scope_sees_all(self) -> None:
        sql = await self._history_sql(_me("org_admin"), [self._stu(ME)])
        self.assertNotIn("enrollments.teacher_id = 1", sql)

    async def test_history_secretary_and_coordinator_see_all(self) -> None:
        for role in ("administrative", "coordinator"):
            with self.subTest(role=role):
                sql = await self._history_sql(_me(role), [self._stu(OWNER), _owner_org(ORG)])
                self.assertNotIn("enrollments.teacher_id =", sql)

    async def test_history_teacher_with_scope_override_sees_all(self) -> None:
        me = SimpleNamespace(
            id=ME, role="teacher", organization_id=ORG,
            custom_permissions={"org.access_all_teachers": True},
        )
        sql = await self._history_sql(me, [self._stu(ME)])
        self.assertNotIn("enrollments.teacher_id =", sql)

    async def test_history_org_admin_without_scope_override_is_restricted(self) -> None:
        me = SimpleNamespace(
            id=ME, role="org_admin", organization_id=ORG,
            custom_permissions={"org.access_all_teachers": False},
        )
        sql = await self._history_sql(me, [self._stu(ME)])
        self.assertIn("enrollments.teacher_id = 1", sql)

    async def test_history_independent_owner_restricted_to_own(self) -> None:
        sql = await self._history_sql(_me("org_admin", organization_id=None), [self._stu(ME)])
        self.assertIn("enrollments.teacher_id = 1", sql)

    async def test_history_foreign_without_scope_or_enrollment_403(self) -> None:
        db = _FakeDB(results=[self._stu(OWNER), None])
        with self.assertRaises(HTTPException) as ctx:
            await ST.get_student_history(student_id=5, limit=30, skip=0, db=db, current_teacher=_me())  # type: ignore[arg-type]
        self.assertEqual(ctx.exception.status_code, 403)


# ======================================================================
# Profesor independiente (organización nula): solo lo propio
# ======================================================================
class IndependentTeacherTests(unittest.IsolatedAsyncioTestCase):
    def _indep(self) -> Any:
        return _me("org_admin", organization_id=None)

    async def test_own_resources_ok_and_foreign_403(self) -> None:
        for owner, ok in ((ME, True), (OWNER, False)):
            with self.subTest(owner=owner):
                with patch.object(C.class_crud, "get", new=AsyncMock(return_value=SimpleNamespace(id=1, teacher_id=owner))):
                    if ok:
                        await C.get_class(class_id=1, db=_FakeDB(), current_teacher=self._indep())  # type: ignore[arg-type]
                    else:
                        with self.assertRaises(HTTPException) as ctx:
                            await C.get_class(class_id=1, db=_FakeDB(), current_teacher=self._indep())  # type: ignore[arg-type]
                        self.assertEqual(ctx.exception.status_code, 403)

    async def test_independent_student_foreign_403_even_with_org_admin_role(self) -> None:
        db = _FakeDB(results=[None])  # sin inscripción propia
        with patch.object(ST.student, "get", new=AsyncMock(return_value=SimpleNamespace(id=5, teacher_id=OWNER))):
            with self.assertRaises(HTTPException) as ctx:
                await ST.get_student(student_id=5, db=db, current_teacher=self._indep())  # type: ignore[arg-type]
        self.assertEqual(ctx.exception.status_code, 403)

    async def test_independent_cannot_list_other_teacher_schedules(self) -> None:
        with self.assertRaises(HTTPException) as ctx:
            await S.list_schedules(skip=0, limit=100, teacher_id=OWNER, db=_FakeDB(), current_teacher=self._indep())  # type: ignore[arg-type]
        self.assertEqual(ctx.exception.status_code, 403)


# ======================================================================
# /admin/students y /admin/agenda: sin alcance => solo lo propio
# ======================================================================
class AdminScopeTests(unittest.IsolatedAsyncioTestCase):
    async def _students(self, role: str, teacher_id: int | None, org: int | None = ORG) -> _FakeDB:
        db = _FakeDB(reach_on_execute=True)
        try:
            await admin_module.list_org_students(
                search=None, teacher_id=teacher_id, active=None, db=db, current_teacher=_me(role, org)  # type: ignore[arg-type]
            )
        except _Reached:
            pass
        return db

    async def test_students_no_scope_other_teacher_403(self) -> None:
        with self.assertRaises(HTTPException) as ctx:
            await self._students("teacher", OWNER)
        self.assertEqual(ctx.exception.status_code, 403)

    async def test_students_no_scope_forces_own(self) -> None:
        db = await self._students("teacher", None)
        sql = str(db.statements[0].compile(compile_kwargs={"literal_binds": True}))
        self.assertIn("students.teacher_id = 1", sql)

    async def test_students_scope_can_filter_other_teacher(self) -> None:
        db = await self._students("administrative", OWNER)
        sql = str(db.statements[0].compile(compile_kwargs={"literal_binds": True}))
        self.assertIn("students.teacher_id = 2", sql)

    async def test_students_scope_without_filter_sees_organization(self) -> None:
        db = await self._students("coordinator", None)
        sql = str(db.statements[0].compile(compile_kwargs={"literal_binds": True}))
        self.assertNotIn("students.teacher_id =", sql)

    async def test_students_org_admin_without_scope_override_is_forced_own(self) -> None:
        """El permiso manda, no el rol: un org_admin con el override en False ve solo lo propio."""
        me = SimpleNamespace(
            id=ME, role="org_admin", organization_id=ORG,
            custom_permissions={"org.access_all_teachers": False},
        )
        db = _FakeDB(reach_on_execute=True)
        with self.assertRaises(HTTPException) as ctx:
            await admin_module.list_org_students(
                search=None, teacher_id=OWNER, active=None, db=db, current_teacher=me  # type: ignore[arg-type]
            )
        self.assertEqual(ctx.exception.status_code, 403)

    async def test_students_teacher_role_with_scope_override_sees_organization(self) -> None:
        me = SimpleNamespace(
            id=ME, role="teacher", organization_id=ORG,
            custom_permissions={"org.access_all_teachers": True},
        )
        db = _FakeDB(reach_on_execute=True)
        with self.assertRaises(_Reached):
            await admin_module.list_org_students(
                search=None, teacher_id=OWNER, active=None, db=db, current_teacher=me  # type: ignore[arg-type]
            )

    async def _agenda(self, role: str, teacher_id: int | None) -> _FakeDB:
        from datetime import date
        db = _FakeDB(reach_on_execute=True)
        try:
            await admin_module.get_admin_agenda(
                from_date=date(2027, 3, 1), to_date=date(2027, 3, 7), teacher_id=teacher_id,
                room_id=None, instrument_id=None, branch_id=None,
                db=db, current_teacher=_me(role),  # type: ignore[arg-type]
            )
        except _Reached:
            pass
        return db

    async def test_agenda_no_scope_other_teacher_403(self) -> None:
        with self.assertRaises(HTTPException) as ctx:
            await self._agenda("teacher", OWNER)
        self.assertEqual(ctx.exception.status_code, 403)

    async def test_agenda_no_scope_forces_own(self) -> None:
        db = await self._agenda("teacher", None)
        sql = str(db.statements[0].compile(compile_kwargs={"literal_binds": True}))
        self.assertIn("classes.teacher_id = 1", sql)

    async def test_agenda_scope_can_see_other_teacher_and_all(self) -> None:
        db = await self._agenda("administrative", OWNER)
        self.assertIn("classes.teacher_id = 2", str(db.statements[0].compile(compile_kwargs={"literal_binds": True})))
        db = await self._agenda("administrative", None)
        self.assertNotIn("classes.teacher_id =", str(db.statements[0].compile(compile_kwargs={"literal_binds": True})))


class AdminAttendanceOwnershipTests(unittest.IsolatedAsyncioTestCase):
    """PATCH y DELETE /admin/classes/{id}/attendance validan el dueño de la clase."""

    def _cls(self, owner: int) -> Any:
        return SimpleNamespace(id=1, teacher_id=owner, enrollment_id=None, attendance=None, status=None)

    def _db(self, results: list[Any]) -> Any:
        db = _FakeDB(results=results)
        for name in ("flush", "commit", "refresh", "delete"):
            setattr(db, name, AsyncMock())
        db.add = MagicMock()  # type: ignore[attr-defined]
        return db

    async def _run(self, endpoint: str, me: Any, owner: int, results: list[Any]) -> Any:
        db = self._db(results)
        cls = self._cls(owner)
        with patch.object(admin_module, "_get_class_for_org", new=AsyncMock(return_value=cls)), \
             patch.object(admin_module, "_build_admin_class_response", new=MagicMock(return_value="ok")), \
             patch.object(admin_module, "notify_data_change", new=AsyncMock()):
            try:
                if endpoint == "patch":
                    await admin_module.admin_update_class_attendance(
                        class_id=1, data=SimpleNamespace(status="present", notes=None),  # type: ignore[arg-type]
                        db=db, current_teacher=me,
                    )
                    db.commit.assert_awaited_once()
                else:
                    await admin_module.admin_delete_class_attendance(class_id=1, db=db, current_teacher=me)
            except HTTPException as exc:
                if exc.status_code == 403:
                    db.commit.assert_not_awaited()
                    db.add.assert_not_called()
                # DELETE: pasado el control de acceso, la clase sin asistencia responde 404
                if not (endpoint == "delete" and exc.status_code == 404):
                    raise

    async def _matrix(self, endpoint: str) -> None:
        for name, _role, owner, results, ok in CASES:
            # `administrative` no trae `classes.mark_attendance` por defecto, pero el permiso lo
            # exige la dependencia de la ruta; aquí solo se prueba el control de dueño.
            with self.subTest(case=name):
                me = _me(_role)
                if ok:
                    await self._run(endpoint, me, owner, list(results))
                else:
                    with self.assertRaises(HTTPException) as ctx:
                        await self._run(endpoint, me, owner, list(results))
                    self.assertEqual(ctx.exception.status_code, 403)

    async def test_patch_attendance(self) -> None:
        await self._matrix("patch")

    async def test_delete_attendance(self) -> None:
        await self._matrix("delete")


if __name__ == "__main__":
    unittest.main()
