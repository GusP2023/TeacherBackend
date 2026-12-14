"""Importar la configuración no debe escribir la DATABASE_URL con credenciales."""

import contextlib
import importlib
import io
import logging
import os
import sys
import unittest
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

USER, PASSWORD = "mock_user", "mock_p@ss_w0rd"
URL = f"postgresql+asyncpg://{USER}:{PASSWORD}@db.example.com:5432/mockdb?sslmode=require"


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


class ConfigNoSecretLogsTest(unittest.TestCase):
    def test_import_does_not_leak_credentials(self):
        old = os.environ.get("DATABASE_URL")
        os.environ["DATABASE_URL"] = URL
        handler = _Capture()
        root = logging.getLogger()
        root.addHandler(handler)
        old_level = root.level
        root.setLevel(logging.DEBUG)
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                sys.modules.pop("app.core.config", None)
                cfg = importlib.import_module("app.core.config")
                masked = cfg.mask_database_url(URL)
        finally:
            root.removeHandler(handler)
            root.setLevel(old_level)
            if old is None:
                os.environ.pop("DATABASE_URL", None)
            else:
                os.environ["DATABASE_URL"] = old
        output = buf.getvalue() + "\n".join(handler.lines)
        for secret in (PASSWORD, USER, "ss_w0rd", "sslmode"):
            self.assertNotIn(secret, output)
        self.assertEqual(masked, "db.example.com:5432/mockdb")

    def test_mask_is_safe(self):
        from app.core.config import mask_database_url
        self.assertEqual(mask_database_url("postgresql://u:p@h/db"), "h/db")
        self.assertEqual(mask_database_url("postgresql://u:p@ss@h:1/db?x=1"), "h:1/db")


if __name__ == "__main__":
    unittest.main()
