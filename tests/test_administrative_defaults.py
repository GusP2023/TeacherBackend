"""Tests con mocks: defaults del rol administrative (sin tocar BD)."""

import sys
import unittest
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.permissions import PERMISSION_DEFAULTS, resolve_permissions  # noqa: E402


class AdministrativeDefaultsTest(unittest.TestCase):
    def test_defaults_without_custom_permissions(self):
        for custom in (None, {}):
            perms = resolve_permissions("administrative", 10, custom)
            self.assertFalse(perms["finances.manage_payroll"])
            self.assertFalse(perms["org.manage_organization"])
            # Otros permisos intactos
            self.assertTrue(perms["finances.manage_billing"])
            self.assertTrue(perms["org.manage_branches"])
            self.assertFalse(perms["classes.mark_attendance"])

    def test_custom_permissions_reactivate(self):
        perms = resolve_permissions(
            "administrative",
            10,
            {"finances.manage_payroll": True, "org.manage_organization": True},
        )
        self.assertTrue(perms["finances.manage_payroll"])
        self.assertTrue(perms["org.manage_organization"])

    def test_other_roles_unchanged(self):
        self.assertTrue(PERMISSION_DEFAULTS["org_admin"]["finances.manage_payroll"])
        self.assertTrue(PERMISSION_DEFAULTS["org_admin"]["org.manage_organization"])
        self.assertFalse(PERMISSION_DEFAULTS["teacher"]["finances.manage_payroll"])
        self.assertFalse(PERMISSION_DEFAULTS["coordinator"]["org.manage_organization"])


if __name__ == "__main__":
    unittest.main()
