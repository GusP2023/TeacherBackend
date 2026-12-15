"""Tests unitarios con mocks para manejo de emails sin distinción de mayúsculas (Paso 8e)."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import sys
import unittest

from starlette.requests import Request
from starlette.responses import Response

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.api.v1.admin import create_org_staff  # noqa: E402
from app.api.v1.auth import accept_invite, login, refresh_token, register  # noqa: E402
from app.core.security import (  # noqa: E402
    create_access_token,
    decode_token,
    get_current_teacher,
    get_password_hash,
)
from app.crud import teacher as teacher_crud  # noqa: E402
from app.schemas.auth import Login  # noqa: E402
from app.schemas.invitation import AcceptInviteRequest  # noqa: E402
from app.schemas.teacher import StaffCreate, TeacherCreate  # noqa: E402


class _FakeResult:
    def __init__(self, scalar=None):
        self._scalar = scalar

    def scalar_one_or_none(self):
        return self._scalar


class _FakeDB:
    def __init__(self, results: list[_FakeResult] | None = None):
        self._results = list(results or [])
        self.executed_sql: list[str] = []
        self.added: list[object] = []

    async def execute(self, stmt):
        compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
        self.executed_sql.append(compiled)
        if not self._results:
            return _FakeResult(None)
        return self._results.pop(0)

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        for i, o in enumerate(self.added, start=1):
            if getattr(o, "id", None) is None:
                o.id = i

    async def commit(self):
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        for i, o in enumerate(self.added, start=1):
            if getattr(o, "id", None) is None:
                o.id = i
            if getattr(o, "created_at", None) is None:
                o.created_at = now
            if getattr(o, "updated_at", None) is None:
                o.updated_at = now

    async def rollback(self):
        return None

    async def refresh(self, obj):
        return None


def _make_request() -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/auth/test",
            "headers": [],
            "client": ("127.0.0.1", 12345),
            "scheme": "http",
            "server": ("testserver", 80),
        }
    )


def _make_teacher(email: str, password: str = "Secret123!", *, tid: int = 7, role: str = "teacher") -> SimpleNamespace:
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return SimpleNamespace(
        id=tid,
        email=email,
        password_hash=get_password_hash(password),
        name="Docente Test",
        phone=None,
        birthdate=None,
        bio=None,
        avatar_url=None,
        tariff_individual=Decimal("50.00"),
        tariff_group=Decimal("30.00"),
        active=True,
        is_instructor=True,
        created_at=now,
        updated_at=now,
        role=role,
        organization_id=10,
        instruments=[],
        permissions={},
        custom_permissions=None,
        payment_mode="per_class",
        monthly_salary=None,
        must_change_password=False,
    )


class EmailCaseInsensitiveTests(unittest.IsolatedAsyncioTestCase):
    async def test_get_by_email_uses_lower_and_strips(self) -> None:
        existing = _make_teacher("Profe@Escuela.COM")
        db = _FakeDB([_FakeResult(existing)])

        found = await teacher_crud.get_by_email(db, "  PROFE@escuela.com  ")

        self.assertIs(found, existing)
        self.assertEqual(len(db.executed_sql), 1)
        sql = db.executed_sql[0].lower()
        self.assertIn("lower(teachers.email)", sql)
        self.assertIn("'profe@escuela.com'", sql)

    async def test_login_with_different_casing_succeeds(self) -> None:
        stored = _make_teacher("profe@escuela.com", "Clave1234!")
        db = _FakeDB([_FakeResult(stored)])

        with patch("app.api.v1.auth.log_event", new_callable=AsyncMock):
            token = await login(
                request=_make_request(),
                credentials=Login(email="  PROFE@Escuela.COM  ", password="Clave1234!"),
                db=db,
            )

        payload = decode_token(token.access_token)
        self.assertEqual(payload["sub"], "profe@escuela.com")
        self.assertIn("lower(teachers.email)", db.executed_sql[0].lower())

    async def test_existing_uppercase_account_login_and_existing_session_keep_working(self) -> None:
        stored = _make_teacher("Directora@Escuela.COM", "Clave1234!", role="org_admin")
        db_login = _FakeDB([_FakeResult(stored)])

        with patch("app.api.v1.auth.log_event", new_callable=AsyncMock):
            token = await login(
                request=_make_request(),
                credentials=Login(email="directora@escuela.com", password="Clave1234!"),
                db=db_login,
            )

        # JWT sub preserves the stored email casing
        payload = decode_token(token.access_token)
        self.assertEqual(payload["sub"], "Directora@Escuela.COM")

        # Existing session issued with stored uppercase email still authenticates via get_current_teacher
        db_me = _FakeDB([_FakeResult(stored)])
        creds = SimpleNamespace(credentials=token.access_token)
        resolved = await get_current_teacher(request=_make_request(), credentials=creds, db=db_me)
        self.assertIs(resolved, stored)
        self.assertIn("lower(teachers.email)", db_me.executed_sql[0].lower())

    async def test_refresh_with_uppercase_sub_succeeds(self) -> None:
        stored = _make_teacher("Profe.Mayus@Escuela.COM")
        old_token = create_access_token({"sub": "PROFE.MAYUS@ESCUELA.COM"})
        creds = SimpleNamespace(credentials=old_token)
        db = _FakeDB([_FakeResult(stored)])

        refreshed = await refresh_token(credentials=creds, db=db)

        payload = decode_token(refreshed.access_token)
        self.assertEqual(payload["sub"], "Profe.Mayus@Escuela.COM")
        self.assertIn("lower(teachers.email)", db.executed_sql[0].lower())

    async def test_teacher_crud_create_stores_lowercase_email(self) -> None:
        db = _FakeDB()
        data = TeacherCreate(
            email="Nuevo.Profe@Escuela.COM",
            name="Nuevo Profe",
            password="Password123!",
        )
        created = await teacher_crud.create(db, data)
        self.assertEqual(created.email, "nuevo.profe@escuela.com")

    async def test_register_stores_lowercase_email(self) -> None:
        db = _FakeDB([_FakeResult(None)])
        fake_org = SimpleNamespace(id=55, name="Escuela", slug="escuela")
        data = TeacherCreate(
            email="Owner@Escuela.COM",
            name="Owner",
            password="Password123!",
        )

        with (
            patch("app.api.v1.auth.org_crud.create", new_callable=AsyncMock, return_value=fake_org),
            patch("app.api.v1.auth.log_event", new_callable=AsyncMock),
        ):
            token = await register(
                request=_make_request(),
                teacher_data=data,
                org_name="Escuela",
                db=db,
            )

        self.assertEqual(db.added[0].email, "owner@escuela.com")
        self.assertEqual(decode_token(token.access_token)["sub"], "owner@escuela.com")

    async def test_accept_invite_stores_lowercase_email(self) -> None:
        inv = SimpleNamespace(
            id=12,
            organization_id=10,
            email="Invitado@Escuela.COM",
            name="Invitado",
            role="teacher",
            is_instructor=True,
            payment_mode="per_class",
            monthly_salary=None,
            tariff_individual=Decimal("50.00"),
            tariff_group=Decimal("30.00"),
            is_valid=True,
            expires_at=datetime.now(timezone.utc) + timedelta(hours=24),
        )
        db = _FakeDB([_FakeResult(None)])  # get_by_email returns None

        with (
            patch("app.api.v1.auth.invitation_crud.get_by_token", new_callable=AsyncMock, return_value=inv),
            patch("app.api.v1.auth.invitation_crud.claim_for_use", new_callable=AsyncMock, return_value=True),
            patch("app.api.v1.auth.log_event", new_callable=AsyncMock),
        ):
            token = await accept_invite(
                request=_make_request(),
                data=AcceptInviteRequest(
                    token="ABCDE-23456",
                    email="INVITADO@ESCUELA.COM",
                    name="Invitado",
                    password="Password123!",
                ),
                db=db,
            )

        self.assertEqual(db.added[0].email, "invitado@escuela.com")
        self.assertEqual(decode_token(token.access_token)["sub"], "invitado@escuela.com")

    async def test_admin_create_staff_stores_lowercase_email(self) -> None:
        admin = _make_teacher("admin@escuela.com", tid=1, role="org_admin")
        db = _FakeDB([
            _FakeResult(None),  # existing teacher check
            _FakeResult(None),  # existing invite check
        ])
        response = Response()

        with patch("app.api.v1.admin.log_event", new_callable=AsyncMock):
            res = await create_org_staff(
                request=_make_request(),
                response=response,
                data=StaffCreate(
                    email="Staff.Nuevo@Escuela.COM",
                    name="Staff Nuevo",
                    role="teacher",
                    is_instructor=True,
                    payment_mode="per_class",
                    tariff_individual=Decimal("50.00"),
                    tariff_group=Decimal("30.00"),
                ),
                db=db,
                current_teacher=admin,
            )

        self.assertEqual(db.added[0].email, "staff.nuevo@escuela.com")
        self.assertEqual(res.teacher.email, "staff.nuevo@escuela.com")


if __name__ == "__main__":
    unittest.main()
