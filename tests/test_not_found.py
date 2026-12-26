"""Un 404 propio llega con su motivo; una ruta inexistente, con el aviso genérico."""
import json
import unittest
from types import SimpleNamespace

from fastapi import HTTPException

from app.main import not_found_handler

REQUEST = SimpleNamespace(url="http://test/x")


async def body(detail):
    response = await not_found_handler(REQUEST, HTTPException(404, detail))
    return json.loads(response.body)


class NotFoundTests(unittest.IsolatedAsyncioTestCase):
    async def test_own_reason_is_kept(self):
        answer = await body("Sala no encontrada.")
        self.assertEqual((answer["detail"], answer["message"]), ("Sala no encontrada.", "Sala no encontrada."))

    async def test_unknown_route_gets_the_generic_text(self):
        self.assertEqual((await body("Not Found"))["detail"], "El recurso solicitado no existe")


if __name__ == "__main__":
    unittest.main()
