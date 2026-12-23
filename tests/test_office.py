"""Cierre de gestión (datos y PDF), recibos, teléfonos, correo y enlaces de un solo uso."""
import unittest
from datetime import date, datetime, time, timezone
from decimal import Decimal
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.core.permissions import resolve_permissions
from app.models.attendance import Attendance, AttendanceStatus
from app.models.office import AuthToken
from app.services import auth_tokens, email, retention, year_report
from app.services.pdf import Document


class CloseReportTests(unittest.TestCase):
    DATA = {
        "organization": "Escuela ñandú 🎵", "year": {"name": "2026", "start": "2026-02-01", "end": "2026-12-20"},
        "generated_on": "2026-12-22",
        "students": {"active": 3, "new": 1, "suspended": 0, "withdrawn": 1},
        "classes": {"dictated": 10, "absent": 1, "licenses": 2, "break_licenses": 0, "recoveries": 1, "unmarked": 0},
        "money": {"charged": 1000, "collected": 800, "expenses": 100, "payroll": 300, "balance": 400},
        "pending": {
            "debtors": [{"name": "Ana " * 30, "charges": 2, "since": "2026-11-05", "amount": 200}],
            "unpaid_staff": [],
            "credits": [{"name": f"Alumno {n}", "credits": 1} for n in range(80)],
        },
    }

    def test_pdf_handles_long_lists_and_unsupported_characters(self):
        content = year_report.render(self.DATA, logo="data:image/png;base64,esto-no-es-imagen")
        self.assertTrue(content.startswith(b"%PDF"))
        self.assertTrue(Document("x", "y").render().startswith(b"%PDF"))

    def test_only_the_admin_closes_by_default(self):
        self.assertTrue(resolve_permissions("org_admin", 1, None)["org.close_academic_year"])
        for role in ("teacher", "coordinator", "administrative"):
            self.assertFalse(resolve_permissions(role, 1, None)["org.close_academic_year"])


class PhoneAndEmailTests(unittest.IsolatedAsyncioTestCase):
    def test_whatsapp_numbers(self):
        self.assertEqual(retention.whatsapp_phone("7012 3456"), "59170123456")
        self.assertEqual(retention.whatsapp_phone("+591 70123456"), "59170123456")
        self.assertIsNone(retention.whatsapp_phone("123"))
        self.assertIsNone(retention.whatsapp_phone(None))

    async def test_without_key_nothing_is_sent(self):
        with patch.object(email.settings, "RESEND_API_KEY", ""), patch.object(email, "_post") as post:
            self.assertFalse(await email.send_quietly(["a@b.com"], "x", "y"))
        post.assert_not_called()


class _Db:
    def __init__(self, session):
        self.s = session

    async def execute(self, stmt):
        return self.s.execute(stmt)

    def add(self, obj):
        self.s.add(obj)


class TokenTests(unittest.IsolatedAsyncioTestCase):
    async def test_link_works_once_and_a_new_one_cancels_the_old(self):
        engine = create_engine("sqlite://")
        AuthToken.__table__.create(engine)
        # SQLite no guarda zona horaria: se compara con la hora UTC sin zona
        naive = datetime.now(timezone.utc).replace(tzinfo=None)
        with Session(engine) as session, patch.object(auth_tokens, "datetime") as clock:
            clock.now.return_value = naive
            db = _Db(session)
            old = await auth_tokens.issue(db, 7, auth_tokens.RESET)
            session.flush()
            new = await auth_tokens.issue(db, 7, auth_tokens.RESET)
            session.flush()
            self.assertIsNone(await auth_tokens.consume(db, old, auth_tokens.RESET))
            self.assertIsNone(await auth_tokens.consume(db, new, auth_tokens.VERIFY))
            self.assertEqual(await auth_tokens.consume(db, new, auth_tokens.RESET), 7)
            session.flush()
            self.assertIsNone(await auth_tokens.consume(db, new, auth_tokens.RESET))


if __name__ == "__main__":
    unittest.main()
