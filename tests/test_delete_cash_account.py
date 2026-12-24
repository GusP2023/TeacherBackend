"""Solo se pueden eliminar cuentas de dinero que nunca se usaron."""
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

from fastapi import HTTPException

from app.api.v1.admin import delete_cash_account


def db_with(account, counts):
    result = MagicMock()
    result.scalar_one_or_none.return_value = account
    return NS(execute=AsyncMock(return_value=result), scalar=AsyncMock(side_effect=counts),
              delete=AsyncMock(), commit=AsyncMock(), rollback=AsyncMock())


ADMIN = NS(organization_id=1)


class DeleteCashAccountTests(unittest.IsolatedAsyncioTestCase):
    async def test_unused_account_is_deleted(self):
        db = db_with(NS(id=4), [0] * 6)
        self.assertEqual((await delete_cash_account(4, db, ADMIN))["account_id"], 4)
        db.delete.assert_awaited_once()

    async def test_used_account_is_kept(self):
        for position in range(6):
            db = db_with(NS(id=4), [0] * position + [1])
            with self.assertRaises(HTTPException) as error:
                await delete_cash_account(4, db, ADMIN)
            self.assertEqual(error.exception.status_code, 409)
            db.delete.assert_not_awaited()

    async def test_other_organization_is_not_found(self):
        with self.assertRaises(HTTPException) as error:
            await delete_cash_account(4, db_with(None, []), ADMIN)
        self.assertEqual(error.exception.status_code, 404)
