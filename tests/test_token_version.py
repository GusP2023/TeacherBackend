"""Cambiar la contraseña invalida los tokens anteriores."""
import unittest
from types import SimpleNamespace

from fastapi import HTTPException

from app.core import security


class TokenVersionTests(unittest.TestCase):
    def test_token_dies_when_password_changes(self):
        user = SimpleNamespace(email="a@b.com", token_version=0)
        payload = security.decode_token(security.create_user_token(user))
        security.ensure_token_current(payload, user)

        user.token_version = 1
        with self.assertRaises(HTTPException) as caught:
            security.ensure_token_current(payload, user)
        self.assertEqual(caught.exception.status_code, 401)
        security.ensure_token_current(security.decode_token(security.create_user_token(user)), user)

    def test_old_tokens_stay_valid_and_refresh_keeps_the_version(self):
        old = security.create_access_token({"sub": "a@b.com"})
        security.ensure_token_current(security.decode_token(old), SimpleNamespace(token_version=0))

        token = security.create_user_token(SimpleNamespace(email="a@b.com", token_version=3))
        self.assertEqual(security.decode_token(security.refresh_access_token(token))["ver"], 3)


if __name__ == "__main__":
    unittest.main()
