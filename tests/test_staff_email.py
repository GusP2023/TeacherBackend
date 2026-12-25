import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.services import staff_email


def teacher(is_instructor=True):
    return SimpleNamespace(name="Ana <b>", email="ana@escuela.com", is_instructor=is_instructor)


class StaffEmailTest(unittest.IsolatedAsyncioTestCase):
    async def test_not_configured_returns_false(self):
        with patch.object(staff_email.email, "enabled", return_value=False):
            self.assertFalse(await staff_email.send_temporary_password(teacher(), "Clave123", created=True))

    async def test_sends_password_and_escapes_name(self):
        send = AsyncMock(return_value=True)
        with patch.object(staff_email.email, "enabled", return_value=True), \
                patch.object(staff_email.email, "send_quietly", send), \
                patch.object(staff_email.settings, "PANEL_URL", "https://panel.ejemplo"):
            self.assertTrue(await staff_email.send_temporary_password(teacher(False), "Clave123", created=False))
        to, _, html = send.await_args.args
        self.assertEqual(to, ["ana@escuela.com"])
        self.assertIn("Clave123", html)
        self.assertIn("https://panel.ejemplo", html)
        self.assertIn("Ana &lt;b&gt;", html)


if __name__ == "__main__":
    unittest.main()
