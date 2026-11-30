import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx
from fastapi import HTTPException

from app.auth import CurrentUser
from app.services.chat_store import complete_identification_turn


AsyncClient = httpx.AsyncClient


class IdentificationStoreTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.user = CurrentUser(id=uuid4(), access_token="offline-jwt")
        for module, value in (("SUPABASE_URL", "https://offline.supabase.co"),
                              ("SUPABASE_PUBLISHABLE_KEY", "offline-publishable")):
            patcher = patch(f"app.services.chat_store.{module}", value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def call(self, upstream):
        def client(**kwargs):
            self.assertEqual(kwargs, {"timeout": 10})
            return AsyncClient(transport=httpx.MockTransport(upstream))
        with patch("app.services.chat_store.httpx.AsyncClient", side_effect=client):
            return await complete_identification_turn(
                self.user, session_id=str(uuid4()), expected_revision=2, pending=None, messages=[],
            )

    async def test_safe_status_mapping(self):
        for upstream, expected in ((401, 401), (403, 403), (404, 404), (409, 409), (500, 502)):
            with self.subTest(upstream=upstream), self.assertRaises(HTTPException) as raised:
                await self.call(lambda request: httpx.Response(upstream, text="private storage details"))
            self.assertEqual(raised.exception.status_code, expected)
            self.assertNotIn("private", raised.exception.detail)

    async def test_network_and_invalid_response_are_safe_502(self):
        def network(request):
            raise httpx.ReadTimeout("private details", request=request)
        for upstream in (network, lambda req: httpx.Response(200, text="not json"),
                         lambda req: httpx.Response(200, json={}),
                         lambda req: httpx.Response(200, json=[None])):
            with self.subTest(upstream=upstream), self.assertRaises(HTTPException) as raised:
                await self.call(upstream)
            self.assertEqual(raised.exception.status_code, 502)

    async def test_missing_config_fails_before_io(self):
        with patch("app.services.chat_store.SUPABASE_URL", ""), patch(
            "app.services.chat_store.httpx.AsyncClient",
        ) as client:
            with self.assertRaises(HTTPException) as raised:
                await complete_identification_turn(
                    self.user, session_id=str(uuid4()), expected_revision=0, pending=None, messages=[],
                )
            self.assertEqual(raised.exception.status_code, 503)
            client.assert_not_called()
