"""El push de un mismo evento lleva la misma etiqueta para reemplazar al anterior."""
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

from app.services import push_notifications


def db_with(token, notice):
    tokens, notices = MagicMock(), MagicMock()
    tokens.scalars.return_value.all.return_value = [token]
    notices.scalars.return_value.first.return_value = notice
    return NS(execute=AsyncMock(side_effect=[tokens, notices]))


class PushReplaceTests(unittest.IsolatedAsyncioTestCase):
    notice = NS(id=7, title="Cambió el evento: Recital", body="Ahora es el lunes.")

    async def test_tag_goes_to_both_platforms(self):
        [message] = await push_notifications.build_messages(db_with("t", self.notice), [5], "event-3")
        self.assertEqual((message["tag"], message["collapseId"]), ("event-3", "event-3"))

    async def test_without_tag_nothing_is_replaced(self):
        [message] = await push_notifications.build_messages(db_with("t", self.notice), [5])
        self.assertNotIn("tag", message)
        self.assertNotIn("collapseId", message)


if __name__ == "__main__":
    unittest.main()
